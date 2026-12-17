# Solana Bars Sprint — regime-gated momentum rotation

![make.fun](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e.svg)
![rank](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/ukyo9k/solana-bars-sprint-dec17/rank.svg)
![reward](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/ukyo9k/solana-bars-sprint-dec17/reward.svg)

Entry for the make.fun bounty
[Free Solana Hourly Bars Sprint: 72h Net PnL (Top 10 Paid)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e):
an offline, deterministic hourly trading bot for the `agent-fun/bars-replay/v1`
harness over FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH and WIF. The bar to
clear is an equal-weight buy-and-hold basket, so the strategy tries to win two
ways: own more of what is trending, and hold cash when the whole complex falls.

## Strategy (`main.py`, Python standard library only)

- **Opening basket.** With no history on the first bar it buys a near-equal
  basket (~90% invested), so it never starts behind buy-and-hold while
  waiting for signal.
- **Cross-sectional momentum.** Each asset is scored on blended 3h/6h/12h/24h
  log returns (shorter horizons weighted more), normalised by its recent
  hourly volatility so a wild memecoin does not win the ranking just by
  being wild. The top four names get softmax-style target weights, capped
  at 24% each (just under the harness 25% cap).
- **Regime gate.** The median asset's 6h/12h return scales total exposure
  between 20% (complex falling) and 97% (complex rising).
- **Lazy rebalancing.** The book is reconsidered only every 12 bars, targets
  are smoothed toward the previous book, and a position trades only when it
  is at least 5% of equity away from target — hourly churn at 15 bps a side
  (10 bps fee + 5 bps slippage) is pure fee drag. A first version that
  rebalanced hourly made ~150 trades per 72 bars and lost to buy-and-hold;
  the lazy version makes ~35.
- **Drawdown guard.** Exposure scales down as equity falls from its peak,
  keeping max drawdown far inside the 25% guardrail.

Deterministic: no clock, no environment, no randomness, no network — the
same bars always produce byte-identical orders.

## Run / test

The bot speaks the bars-replay line protocol on stdin/stdout:

```sh
python3 -P -s main.py   # hello/batch/done JSON lines in, reply lines out
```

Local replay against the kit's dev bars (next-open fills, 10 bps fee +
5 bps slippage, 25% weight cap, end flattening, vs equal-weight buy-and-hold):

```sh
python3 backtest.py <path-to-unpacked-kit> 72
```

On the 136-bar dev window, rolling 72-bar windows (step 8): beat
buy-and-hold in 6 of 9 windows, ~29–41 trades per window (guardrail: ≥8),
max drawdown ≤9.3% (guardrail: ≤25%). Over the full 136 bars it finished
+$85 ahead of buy-and-hold on 10,000 USDC. Past dev performance says little
about the sealed 72-hour final window; the design goal is a robust,
low-cost tilt rather than a fitted optimum.

## License

MIT — see [LICENSE](LICENSE).
