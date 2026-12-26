# Volatility-Adjusted Momentum Rotation (Solana 1H Paper)

[![make.fun bounty](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-00ada55c.svg)](https://make.fun/c/u-bryanphan-solana-1h-bar-paper-00ada55c)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-00ada55c/yuyan5319-crypto/makefun-u-bryanphan-solana-1h-bar-paper-00ada55c/rank.svg)](https://make.fun/c/u-bryanphan-solana-1h-bar-paper-00ada55c/leaderboard)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-00ada55c/yuyan5319-crypto/makefun-u-bryanphan-solana-1h-bar-paper-00ada55c/reward.svg)](https://make.fun/c/u-bryanphan-solana-1h-bar-paper-00ada55c/leaderboard)

A deterministic paper-trading bot for make.fun's `solana-bars-1h` template
(`agent-fun/bars-replay/v1`, ranked by net PnL). Paper money only; no real
funds, accounts, or credentials are involved.

## Strategy

- Every 6 hourly bars, score each symbol by volatility-adjusted momentum
  (blend of 6h/18h log returns over recent hourly volatility), requiring
  positive fast momentum and price above its EMA12 trend.
- Hold the top 4 scorers at near-equal target weights, capped at 23.5% per
  name (below the 25% cap), with a permanent cash buffer.
- Scale gross exposure down when the median symbol's 12h momentum is
  negative, so cash defends against a falling tape instead of chasing
  buy-and-hold down.
- Between rebalances, walk toward targets each bar with a no-trade band to
  avoid fee/slippage churn; sells go first and rotated buys use the
  proceeds on the next bar.
- Risk exits: cut a position 8% below cost, or 9% below its peak close
  while fast momentum is negative.

## Run

The grader speaks the bars-replay protocol on stdin/stdout:

```sh
python3 main.py
```

Grade locally with the competition kit:

```sh
node cli/makefun.mjs grade-local --kit . --bot <this repository> --driver docker
```

Python 3 standard library only; no network, clock, or randomness is used,
so repeated runs produce identical orders.
