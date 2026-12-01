# Six-Hour Solana Memecoin Paper-Trading Bot

Entry for "$2 Sprint: 6-Hour Solana Memecoin Paper-Trading Bot"
(`u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7`).

A stdlib-only Python bot for the `agent-fun/replay/v2` pump.fun replay:
it trades 10 SOL of paper money over a 6-hour window of Solana memecoin
bonding-curve events. Places go by net PnL in SOL; the prize needs a net
PnL above holding cash.

## Strategy

Two engines, one goal: finish above holding cash on a fresh 6-hour
window of pump.fun bonding curves.

1. **Birth sniper (breadth).** Every coin is watched from its
   CreateEvent and decided within 3 slots — the edge in this data lives
   in the first minute and is gone by slot +10. A launch must pass a rug
   filter (creator bought a little skin in, at least 2 distinct
   non-creator buyers, creator has not sold, sells a small share of
   buys, price not already run away). Buys are small (0.05 SOL target,
   harness-capped at 1% of real reserves) and exits are fast: 10% stop,
   8% trailing stop armed at +10%, 300-slot time limit, immediate exit
   if the creator sells. Fast exits recycle the 5 position slots across
   100+ coins, which also clears the 20-coin guardrail.

2. **Completion rider (profit).** Curves complete at exactly 85.01 SOL
   of real reserves (measured on the dev window: all 35 completions).
   A curve at 55–84 SOL that is still rising is bought (0.15 SOL) and
   held for completion, with only a 20% stop and a 15% trailing stop
   armed at +20% — no time exit, no fade exit.

## Files

- `main.py` — the bot (entrypoint; resolves `vendor/` from its own directory)
- `vendor/makefun_bot.py` — the kit's replay-v2 Python shim, copied unchanged
- `LICENSE` — MIT

## Run it

The grader runs `python3 -P -s main.py` with `PYTHONHASHSEED=0`; the bot
speaks the replay protocol on stdin/stdout and prints diagnostics to
stderr only. It writes no files, reads no clock or environment, and uses
no randomness, so two runs produce byte-identical action logs.

Grade locally (process driver, no Docker needed):

```
node <kit>/cli/makefun.mjs grade-local --kit <kit> --bot . --driver process --worktree
```
