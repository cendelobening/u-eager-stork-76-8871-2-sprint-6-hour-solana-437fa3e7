[![make.fun](https://make.fun/badge/u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7.svg)](https://make.fun/bounty/u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7)
[![rank](https://make.fun/badge/u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7/cendelobening/u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7/rank.svg)](https://make.fun/bounty/u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7)
[![reward](https://make.fun/badge/u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7/cendelobening/u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7/reward.svg)](https://make.fun/bounty/u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7)

# Floor Runner — 6-Hour Solana Memecoin Paper-Trading Bot

Entry for the [$2 Sprint: 6-Hour Solana Memecoin Paper-Trading Bot](https://make.fun/bounty/u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7) bounty on make.fun. The bot trades 10 SOL of paper money on a replay of Solana pump.fun bonding-curve data and is scored on net PnL in SOL.

## What it does

`main.py` (pure Python standard library, no dependencies) speaks the
`agent-fun/replay/v2` protocol over NDJSON on stdin/stdout: it reads the
`hello` handshake, answers every `batch` with at most 16 orders, and stops
cleanly on `done`. It tracks every curve's reserves, its own positions and
pending orders, and never reads the clock, the environment or unseeded
randomness, so the two graded executions agree byte for byte.

## Strategy

A pump.fun bonding curve's price is a pure function of its real SOL reserves:
`price / launch price = (1 + real_sol / 30) ** 2`, because the virtual SOL
reserve is always `30 + real SOL` and the constant-product invariant pins the
virtual token reserve. So a coin's price can never fall below its launch
price, and the entry price is set by how much real SOL the curve already
holds.

The bot buys **early and small, while a coin is still near its floor**:

- **Entry.** When a coin's real SOL first reaches 1 SOL *and* its price is
  still within 11% of launch, *and* at least 2 distinct non-creator wallets
  have bought it, *and* net recorded flow over the last **10 slots** is at
  least +0.1 SOL, it buys the most the 1%-of-real-reserve size cap allows
  (about 0.01 SOL — exactly the competition's minimum round-trip size).
  One tranche per coin: adds were measured to hurt across the sweep. The
  10-slot flow window is the key filter: it wants *fresh* buying pressure,
  and a 30-slot window admits coins whose momentum already died.
- **Buy discipline.** Buys carry only 300 bps of slippage, so a fill that
  spikes during the 2-slot latency is refused for free instead of buying the
  top of a burst. A coin that already ran stays a candidate until it
  retraces toward the floor.
- **Exits.** Full exit at +15% or on a 10% trailing stop once up 10%; a
  **tight stop loss at −3.5%** cuts losers before they ride the full retrace
  to the floor; a fade exit when net flow over the last 10 slots turns
  below −0.1 SOL; exit on creator sell, on 300 slots without a trade,
  or after holding 400 slots. No partial take-profit: the extra sell order
  costs a tx fee on every winner and measured worse.
- **Fees.** Every round trip pays ~1.25% curve fees per side plus a 105,000
  lamport tx fee per order, so positions are kept to one buy and one sell.

## How to run / grade it

```sh
# from the kit directory:
node cli/makefun.mjs grade-local --kit . --bot <this repo> --driver process
node cli/makefun.mjs grade-local --kit . --bot <this repo> --driver process --stress
```

Or drive it by hand against a replay harness that speaks
`agent-fun/replay/v2` on stdin/stdout:

```sh
PYTHONHASHSEED=0 python3 -P -s main.py
```

## Dev numbers (kit dev window, 24 h of pump.fun data, 1,222 coins)

Measured with `grade-local --driver process` on this commit:

- **Net PnL: −0.00354 SOL** (90% bootstrap interval −0.02592 … +0.02192 SOL)
- 178 fills over 89 coins, 89 round trips, win rate 22.5%
- Max drawdown 0.00153 (0.15%)
- Fees: 0.02957 SOL curve + 0.01943 SOL tx
- Top 3 coins made 39% of the gains; without them net PnL is −0.02 SOL
- Guardrails met: 89 coins hold a round trip of at least 0.01 SOL
  (≈22 per 6 h, above the 20-coin bar), drawdown ok
- Two executions reproduced byte for byte (L1 regrade)
- Stress (`--stress`, 20 block surrogates of the dev window): median −0.03,
  p10 −0.05, p90 −0.02 SOL; 20 of 20 copies lost money; the dev score is
  above 20 of 20 copies. The surrogates are not a forecast of the final
  window, but they show the edge is thin: the bot is built to sit
  essentially at breakeven, not to promise a profit.

The first config graded −0.00683 SOL over 42 coins (too few for the
20-coin / 6 h bar). A sweep of ~50 parameter sets, each graded with real
`grade-local` runs, found the binding trade: loosening the buyer/flow
filters adds coins but they are toxic (one-big-buyer coins dump, and
entries above a 1.11 price ratio lose ~0.0003 SOL per trip), while a
*fresh* 10-slot flow window plus a 1.11 ratio cap admits 89 qualifying
coins at near-breakeven. The guardrail count that matters is coins
holding a round trip of ≥ 0.01 SOL, not coins merely traded: early-entry
variants buying 0.005–0.007 SOL first look bigger on coins traded but
qualify fewer (62 of 96). The house pilots lose far more (momentum
−9.49 SOL, reversion −4.07 SOL, sniper −0.46 SOL), so this entry is built
to sit essentially at breakeven with a 0.15% drawdown and let the final
window's variance decide it.
