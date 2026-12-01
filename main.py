"""Six-hour Solana memecoin paper-trading bot (agent-fun/replay/v2).

Two engines, one goal: finish above holding cash on a fresh 6-hour window
of pump.fun bonding curves.

1. Birth sniper (the breadth engine). Every coin is watched from its
   CreateEvent and decided within 3 slots, before the opening tape goes
   stale: the edge in this data lives in the first minute and is gone by
   slot +10, while entries a few slots later lose after fees. A launch
   must pass a rug filter -- the creator bought a little skin in (not
   nothing, not a giant bundle), at least 2 distinct non-creator buyers
   piled in, the creator has not sold, sells are a small share of buys,
   and the price has not already run away. Buys are small (0.05 SOL
   target, capped at 1% of real reserves by the harness) and exits are
   fast: a 10% stop, an 8% trailing stop armed at +10%, a 300-slot time
   limit, and an immediate exit if the creator sells. Fast exits recycle
   the 5 position slots across 100+ coins, which also clears the
   20-coin guardrail.

2. Completion rider (the profit engine). Curves complete at exactly
   85.01 SOL of real reserves (measured on the dev window: all 35
   completions). A curve at 55-84 SOL that is still rising has survived
   the selection that kills most coins; riders buy 0.15 SOL and hold for
   completion, with only a 20% stop and a 15% trailing stop armed at
   +20% -- no time exit, no fade exit.

Deterministic by construction: no clock, no environment reads, no unseeded
randomness; every iteration follows insertion-ordered dicts fed by the
batch stream, and every float comes from the same replayed inputs, so two
runs produce byte-identical action logs.

Capital: 10 SOL. At most 5 open positions. Fees run about 1.25% per leg
plus 105,000 lamports per order, so entries smaller than 0.01 SOL are
never worth sending.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script directory off sys.path)

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- birth sniper -----------------------------------------------------------
MAX_AGE = 3                 # slots since CreateEvent in which a first buy may be decided
STAKE_SOL = int(0.05 * SOL)  # SOL to aim for per sniper coin (harness caps at 1% of real SOL)
MIN_BUY_SOL = int(0.01 * SOL)  # guardrail round-trip floor; smaller buys are waste
BUY_SLIP_BPS = 500
SELL_SLIP_BPS = 10_000
# Rug filter, judged on the opening tape (create slot through decision slot).
MIN_DEV_BUY = int(0.01 * SOL)  # creator must have bought at least this much skin in
MAX_DEV_BUY = int(10 * SOL)    # ... but not a giant bundle waiting to dump
MIN_BUYERS = 2              # distinct non-creator buyers before entry
MAX_BUYERS = 12             # a launch bundled by many wallets is a dump in waiting
MAX_SELL_RATIO = 0.25       # lamports sold by others / lamports bought, at most
MIN_REAL_SOL = int(0.05 * SOL)  # curve must hold at least this much real SOL
MAX_RUNUP = 0.40            # price now over the create price, at most
# Sniper exits.
SNIPER_STOP = 0.10          # sell when value falls to cost * (1 - SNIPER_STOP)
SNIPER_TRAIL_ARM = 0.10     # trailing stop arms once value reaches cost * (1 + arm)
SNIPER_TRAIL = 0.08         # ... then sell when value falls this far below its peak
SNIPER_MAX_HOLD = 300       # slots held before a time exit

# --- ride-to-completion -----------------------------------------------------
RIDE_MIN_SOL = int(55 * SOL)
RIDE_MAX_SOL = int(84 * SOL)
RIDE_NET_SOL = int(0.25 * SOL)  # net inflow over the entry window for a rider
RIDE_BUY_SOL = int(0.15 * SOL)
RIDE_WINDOW = 120           # slots of tape behind each rider decision
RIDE_STOP = 0.20
RIDE_TRAIL_ARM = 0.20
RIDE_TRAIL = 0.15


def price_of(curve):
    """SOL per raw token unit, from the curve's virtual reserves."""
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


class Tape:
    """A curve's recorded trades, in slot order, plus its creation facts."""

    __slots__ = ("created_slot", "create_price", "creator", "trades")

    def __init__(self, created_slot, create_price, creator):
        self.created_slot = created_slot
        self.create_price = create_price
        self.creator = creator
        # (slot, is_buy, sol_lamports, user, price_after)
        self.trades = []

    def add(self, slot, is_buy, sol, user, price_after):
        self.trades.append((slot, is_buy, sol, user, price_after))

    def prune(self, floor_slot):
        trades = self.trades
        i = 0
        n = len(trades)
        while i < n and trades[i][0] < floor_slot:
            i += 1
        if i:
            del trades[:i]

    def launch_stats(self):
        """Opening-tape facts for the rug filter.

        Returns (creator_buy, creator_sold, distinct_buyers, buy_sol, sell_sol)
        over every trade recorded so far.
        """
        creator_buy = 0
        creator_sold = False
        buyers = {}
        buy_sol = 0
        sell_sol = 0
        for _slot, is_buy, sol, user, _price in self.trades:
            if user == self.creator:
                if is_buy:
                    creator_buy += sol
                else:
                    creator_sold = True
            elif is_buy:
                buy_sol += sol
                buyers[user] = buyers.get(user, 0) + sol
            else:
                sell_sol += sol
        return creator_buy, creator_sold, len(buyers), buy_sol, sell_sol

    def window_net(self, now_slot, window):
        """Net SOL (buys minus sells) over the last `window` slots, or None."""
        start = now_slot - window
        net = 0
        seen = False
        for slot, is_buy, sol, _user, _price in self.trades:
            if slot >= start:
                seen = True
                net += sol if is_buy else -sol
        return net if seen else None


class Bot:
    def __init__(self):
        self.tapes = {}          # mint -> Tape, first-seen order
        self.positions = {}      # mint -> position dict (ours, richer than state's)
        self.cooldown_until = {}  # mint -> slot when re-entry is allowed again
        self.entries = {}        # mint -> entries used so far
        self.round_trips = 0     # mints with a buy and a later sell sent
        self.bought = set()      # mints we have ever bought
        self._counted = set()    # mints already counted as a round trip
        self.first_slot = None

    # -- tape maintenance ----------------------------------------------------
    def note_batch(self, state, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        for e in batch["events"]:
            mint = e["mint"]
            kind = e["event"]
            if kind == "CreateEvent":
                vt = int(e["virtual_token_reserves"])
                vq = int(e["virtual_quote_reserves"])
                create_price = vq / vt if vt > 0 else 0.0
                tape = self.tapes.get(mint)
                if tape is None:
                    self.tapes[mint] = Tape(e["slot"], create_price, e["creator"])
                else:
                    tape.created_slot = e["slot"]
                    tape.create_price = create_price
                    tape.creator = e["creator"]
            elif kind == "TradeEvent":
                tape = self.tapes.get(mint)
                if tape is None:
                    tape = Tape(None, 0.0, e.get("creator"))
                    self.tapes[mint] = tape
                curve = state.curves.get(mint)
                price = price_of(curve) if curve is not None else 0.0
                tape.add(e["slot"], bool(e["is_buy"]), int(e["sol_amount"]),
                         e["user"], price)

    # -- entry signals ---------------------------------------------------------
    def sniper_signal(self, state, mint, slot):
        """True when a newborn coin passes the rug filter and is young enough."""
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            return False
        tape = self.tapes.get(mint)
        if tape is None or tape.created_slot is None:
            return False
        age = slot - tape.created_slot
        if age < 0 or age > MAX_AGE:
            return False
        if self.entries.get(mint, 0) >= 1:
            return False
        if slot < self.cooldown_until.get(mint, 0):
            return False
        if curve.real_quote_reserves < MIN_REAL_SOL:
            return False
        creator_buy, creator_sold, buyers, buy_sol, sell_sol = tape.launch_stats()
        if creator_sold:
            return False
        if creator_buy < MIN_DEV_BUY or creator_buy > MAX_DEV_BUY:
            return False
        if buyers < MIN_BUYERS or buyers > MAX_BUYERS:
            return False
        if buy_sol <= 0 or sell_sol > MAX_SELL_RATIO * buy_sol:
            return False
        price = price_of(curve)
        if tape.create_price > 0 and price > tape.create_price * (1.0 + MAX_RUNUP):
            return False
        return True

    def rider_signal(self, state, mint, slot):
        """True when a near-completion curve is still rising."""
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            return False
        tape = self.tapes.get(mint)
        if tape is None:
            return False
        if self.entries.get(mint, 0) >= 1:
            return False
        if slot < self.cooldown_until.get(mint, 0):
            return False
        rq = curve.real_quote_reserves
        if rq < RIDE_MIN_SOL or rq > RIDE_MAX_SOL:
            return False
        net = tape.window_net(slot, RIDE_WINDOW)
        if net is None or net < RIDE_NET_SOL:
            return False
        price = price_of(curve)
        if tape.create_price > 0 and price < tape.create_price:
            return False
        return True

    # -- exits ----------------------------------------------------------------
    def exit_reason(self, state, mint, pos, slot):
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            return None  # the replay closes completed curves itself
        price = price_of(curve)
        if price <= 0:
            return None
        holding = state.positions.get(mint)
        if holding is None:
            return None
        value = holding.token_amount * price
        cost = pos["cost"]
        if cost <= 0:
            return None
        ratio = value / cost
        if ratio > pos["peak"]:
            pos["peak"] = ratio
        if pos.get("ride"):
            if ratio <= 1.0 - RIDE_STOP:
                return "stop"
            if (pos["peak"] >= 1.0 + RIDE_TRAIL_ARM
                    and ratio <= pos["peak"] * (1.0 - RIDE_TRAIL)):
                return "trail"
            return None
        if ratio <= 1.0 - SNIPER_STOP:
            return "stop"
        if (pos["peak"] >= 1.0 + SNIPER_TRAIL_ARM
                and ratio <= pos["peak"] * (1.0 - SNIPER_TRAIL)):
            return "trail"
        if slot - pos["entry_slot"] >= SNIPER_MAX_HOLD:
            return "time"
        tape = self.tapes.get(mint)
        if tape is not None and tape.creator is not None:
            for _slot, is_buy, _sol, user, _price in tape.trades:
                if not is_buy and user == tape.creator:
                    return "devsell"
        return None

    # -- main decision --------------------------------------------------------
    def on_batch(self, state, batch):
        slot = batch["slot"]
        self.note_batch(state, batch)
        caps = state.hello["caps"]
        tx = state.tx_fee_lamports()
        free = state.free_cash_lamports()
        slots_open = caps["max_open_positions"] - state.committed_position_count()
        orders = []

        # 1. Sync our position book with the account the harness reports.
        for mint in list(self.positions):
            if mint not in state.positions:
                del self.positions[mint]
        for mint, holding in state.positions.items():
            pos = self.positions.get(mint)
            if pos is None:
                self.positions[mint] = {
                    "cost": holding.cost_lamports,
                    "entry_slot": slot,
                    "peak": 1.0,
                    "ride": False,
                }
            else:
                pos["cost"] = holding.cost_lamports

        # 2. Exits first: free a slot before any new entry takes it.
        for mint in list(state.positions):
            pos = self.positions.get(mint)
            if pos is None:
                continue
            if self.exit_reason(state, mint, pos, slot) is None:
                continue
            holding = state.positions[mint]
            if len(orders) >= caps["max_orders_per_batch"]:
                break
            if free < tx:
                break
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SELL_SLIP_BPS})
            self._note_sell(mint)
            self.cooldown_until[mint] = slot + 600
            free -= tx
            slots_open += 1
            del self.positions[mint]

        # 3. Fresh entries on coins that traded or were created in this batch.
        seen = []
        for e in batch["events"]:
            if e["mint"] not in seen:
                seen.append(e["mint"])
        for mint in seen:
            if len(orders) >= caps["max_orders_per_batch"]:
                break
            if slots_open <= 0:
                break
            if mint in state.positions or mint in self.positions:
                continue
            curve = state.curves.get(mint)
            if curve is None:
                continue
            ride = RIDE_MIN_SOL <= curve.real_quote_reserves <= RIDE_MAX_SOL
            if ride:
                if not self.rider_signal(state, mint, slot):
                    continue
                amount = min(RIDE_BUY_SOL, state.max_buy_lamports(mint))
            else:
                if not self.sniper_signal(state, mint, slot):
                    continue
                amount = min(STAKE_SOL, state.max_buy_lamports(mint))
            if amount < MIN_BUY_SOL or free < amount + tx:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIP_BPS})
            self.positions[mint] = {
                "cost": amount,
                "entry_slot": slot,
                "peak": 1.0,
                "ride": ride,
            }
            self.entries[mint] = self.entries.get(mint, 0) + 1
            self.bought.add(mint)
            free -= amount + tx
            slots_open -= 1

        # 4. Prune old tape so memory stays bounded (only touched mints).
        floor = slot - RIDE_WINDOW
        for mint in seen:
            tape = self.tapes.get(mint)
            if tape is not None:
                tape.prune(floor)
        return orders

    def _note_sell(self, mint):
        if mint in self.bought and mint not in self._counted:
            self._counted.add(mint)
            self.round_trips += 1


BOT = Bot()


def on_batch(state, batch):
    return BOT.on_batch(state, batch)


def on_done(state, done):
    print(f"done: cash={state.cash} positions={len(state.positions)} "
          f"round_trips={BOT.round_trips}",
          file=sys.stderr)


if __name__ == "__main__":
    makefun_bot.run(on_batch, on_done=on_done)
