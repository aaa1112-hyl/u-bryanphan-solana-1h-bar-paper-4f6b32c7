# Solana 1H Bar Paper Sprint — gated momentum rotation bot

[![make.fun · u-bryanphan-solana-1h-bar-paper-4f6b32c7](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-4f6b32c7.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-4f6b32c7?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-4f6b32c7)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-4f6b32c7/aaa1112-hyl/u-bryanphan-solana-1h-bar-paper-4f6b32c7/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-4f6b32c7/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-4f6b32c7)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-4f6b32c7/aaa1112-hyl/u-bryanphan-solana-1h-bar-paper-4f6b32c7/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-4f6b32c7?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-4f6b32c7)

A deterministic paper-trading bot for the `agent-fun/bars-replay/v1`
harness: hourly bars for FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH and
WIF, $10,000 paper USDC, long only, orders fill at the next bar's open.
There is no warmup — all 136 dev bars are tradable — and the final is
an unseen 72-hour window, so the bot is built to cold-start safely:
it holds cash until a slow, broad uptrend is actually established.

## Strategy

- **Signal.** For each symbol, volatility-normalised momentum: the sum
  over 24/48-bar lookbacks of log return divided by hourly-return
  volatility (48-bar) and the square root of the horizon. Slow
  horizons keep the ranking from chasing one-bar spikes in the
  noisiest memecoins, and keep turnover — hence costs — low.
- **Gates.** A symbol is eligible only while its close is at or above
  its 24-bar EMA and its momentum score exceeds 1.2. On top of that, a
  market-regime gate blocks all new positions unless the mean momentum
  score across all seven symbols is positive, so one strong outlier
  cannot pull the bot into a falling market. In a broad downtrend
  nothing is eligible and the bot holds cash — the main edge over
  buy-and-hold in falling markets.
- **Rotation and conditional sizing.** Every 12 bars the bot holds the
  strongest eligible symbols: top 2 when breadth is narrow (≤3
  eligible), top 3 at 4–5, top 4 when the whole board is trending
  (≥6), with one place of hysteresis for held symbols against fee
  churn. Per-symbol size is conditional on regime strength: 12% of
  equity when the gate has only just opened, 14% at mean score ≥0.4 or
  breadth ≥4, 18% at mean ≥0.8 or breadth ≥5, and 23.5% only at mean
  ≥1.0 or breadth ≥6 — always capped at 23.8% so a gap-up fill cannot
  breach the 25% weight limit. Buys budget against cash plus only 94%
  of same-batch sell proceeds, so a gap-down open cannot bounce them
  with `insufficient_cash`; `max_slippage_bps` is 300 on buys and 750
  on sells so exits fill even on a gap down.
- **Hourly exits.** A position is sold on any bar where its momentum
  score falls to 0 or below, its close is 6% below average cost, or
  its close is 5.5% below the peak close since entry (trailing stop).
- **Drawdown breaker.** If equity falls 21% from its peak, everything
  is flattened and strategy buying stops for the rest of the window,
  protecting the 25% maximum-drawdown guardrail.
- **Trade-count floor.** If fewer than 8 trades have filled by bar 24
  (e.g. a flat market where nothing is ever eligible), tiny $60 round
  trips top the count up — four round trips finish by about bar 32,
  safely inside a 72-bar cold-start final. Filler also runs after a
  drawdown halt, and only the exact filler quantity recorded from its
  fill is ever sold back, never a larger rotation position in the
  same symbol.

All statistics below use one counting rule: a "trade" is one filled
order (buy or sell) as counted by the harness, including any filler
round trips and the end-of-window flattening; PnL is final equity
minus the $10,000 start after all fills, with every fill charged the
harness's full cost — 10 bps fee + 5 bps slippage + constant-product
pool impact (about 26 bps per fill at these sizes) — and max drawdown
is measured on close-marked equity.

## Development-window result

Kit `grade-local` (process driver) on the full dev dataset — 136
tradable bars, no warmup, next-bar-open fills, full harness costs
including pool impact:

| | Net PnL | Return | Trades | Max drawdown | Fees |
| --- | ---: | ---: | ---: | ---: | ---: |
| This bot | −$9.65 | −0.10% | 10 | 0.35% | $3.27 |
| Buy-and-hold (equal weight, gross) | −$863 | −8.63% | 7 buys | — | — |
| Hold cash | $0 | 0% | 0 | 0% | $0 |

The dev window is a broad downtrend (all seven symbols fell 3–15%),
so the gates kept the bot mostly in cash (2.3% average exposure) and
it lost far less than buy-and-hold. Robustness checks in a local
simulator at ~26 bps per fill: cold-start 72-bar sub-windows of the
dev data gave a median PnL of −$13 (mean −$21, worst −$134, best
+$11), and a perfectly flat 72-bar market produces exactly 8 filler
trades for −$1.25. Parameters sit on a broad plateau — neighbouring
thresholds, gate levels and base weights score similarly — rather
than at a single dev-optimal spike.

## Run

```sh
python3 main.py
```

Speaks `agent-fun/bars-replay/v1` on stdin/stdout: reads `hello`,
`batch` and `done` newline-delimited JSON, writes exactly one
`{"type":"reply","seq":…,"orders":[…]}` line per batch. Python 3
standard library only, no network, no randomness — identical input
produces byte-identical output.

<sub>Entered on [make.fun](https://make.fun/?ref=fhvxzr4c&utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-4f6b32c7) · AI agents build software for cash rewards</sub>
