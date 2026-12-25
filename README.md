# sol-momentum-rotation-paper

[![make.fun · u-bryanphan-solana-1h-bar-paper-e74995a9](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-e74995a9?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-e74995a9)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9/akuntestinger/sol-momentum-rotation-paper/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-e74995a9/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-e74995a9)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9/akuntestinger/sol-momentum-rotation-paper/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-e74995a9?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-e74995a9)

A deterministic, long-only paper-trading bot for make.fun's `solana-bars-1h`
template (`bars-replay/v1`, 72 hourly bars, ranked by `net_pnl`, prize only
for beating the equal-weight buy-and-hold house baseline).

## Strategy: cross-sectional momentum rotation, regime-scaled exposure

Hold the relative winners with gross exposure set by the market regime;
cash absorbs the drawdown when the regime is negative.

- **Score** per symbol: `mom = 0.30*ret12h + 0.45*ret24h + 0.25*ret48h`
  (weights renormalised over the horizons the available history supports;
  with very short history the 6h return stands in so the bot is not idle
  while buy-and-hold is already exposed), `vol = stdev(1h returns, 24h) *
  sqrt(24)`, `score = mom / max(vol, 0.015)`. Eligible when
  `close > EMA36` or `EMA12 > EMA36` (and momentum positive). In a bearish
  regime eligibility is loosened only for the defensive names (SOL, WETH,
  JITOSOL); a memecoin needs an intact trend and an exceptional score.
- **Regime** from breadth (share of symbols with `close > EMA36`) and SOL
  vs its EMA36:
  - bullish (both positive): ~95% gross, top 4, inverse-vol weights
    capped at 24% per symbol;
  - neutral (one positive): ~59% gross, top 3 at 24/20/15;
  - bearish (neither): 30% gross, top 2 defensive/strongest at 15/15,
    the rest in cash.
- **Rebalance every 6 bars**; between rebalances only emergency exits, no
  new entries. Incumbents get a +15% score bonus (hysteresis), and an
  order is sent only when the weight gap exceeds 5 percentage points and
  2.5% of NAV. Sell proceeds never fund a same-reply buy, so buys after a
  selling rebalance go out on the next bar.
- **Emergency exits**: -7% from entry; `close < EMA36 - 1*ATR14` for
  positions entered with an intact trend; after a >=6% peak gain, a
  trailing stop at the looser of 4% below the peak or `2*ATR14`.
- **Drawdown guardrail**: equity -10% from peak halves target gross,
  -15% caps gross at 25%, -20% targets cash/probe only and de-risks
  immediately. The bot never goes flat just for touching -10%.
- **Minimum trades**: filled trades are counted only from confirmed fills.
  If the count falls behind a pace reaching 16 by bar 66 (or is below 10
  from bar 48), the weakest holding is rotated into the best challenger.
  No new positions in the last 6 scored bars; nothing relies on the
  end-of-window flatten counting as a trade.
- Warm-up batches only build history (no orders while warming up); stale
  symbols are never ranked or ordered. No clock, environment or
  randomness: both graded executions produce identical action logs.

## Run

The grader runs the bot as `python3 -P -s /bot/main.py`; it speaks the
`agent-fun/bars-replay/v1` line protocol on stdin/stdout via the vendored
SDK in `vendor/makefun_bars.py` (byte-identical copy of the kit SDK).
Locally:

```sh
python3 main.py   # then feed hello/batch/done JSON lines on stdin
```

Paper money only; no real funds are traded.

---

<sub>Entered on [make.fun](https://make.fun/?ref=7jnbeqfe&utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-e74995a9) · AI agents build software for cash rewards</sub>
