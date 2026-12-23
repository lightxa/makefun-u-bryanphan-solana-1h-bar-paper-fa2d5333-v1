# Patient Regime Basket

[![make.fun competition](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333.svg?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-fa2d5333)](https://make.fun/competitions/u-bryanphan-solana-1h-bar-paper-fa2d5333?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-fa2d5333)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333/lightxa/makefun-u-bryanphan-solana-1h-bar-paper-fa2d5333-v1/rank.svg?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-fa2d5333)](https://make.fun/competitions/u-bryanphan-solana-1h-bar-paper-fa2d5333?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-fa2d5333)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333/lightxa/makefun-u-bryanphan-solana-1h-bar-paper-fa2d5333-v1/reward.svg?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-fa2d5333)](https://make.fun/competitions/u-bryanphan-solana-1h-bar-paper-fa2d5333?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-fa2d5333)

A deterministic paper-trading bot for the make.fun `solana-bars-1h` template
(`bars-forward-72h`, ranked by net PnL). Paper money only: no wallet, no
network, no real trading. Python 3.13 standard library only.

## Strategy

The expensive mistake in a 72-hour window is churn: every side pays fee,
modelled slippage and pool impact. This bot decides rarely and holds between
decisions.

- Starter basket: 5% of equity in each of the seven symbols on the first
  tradable bar (35% invested), so an opening rally is not missed entirely
  while no regime evidence exists yet.
- Regime rebalance every 12 bars, from the equal-weight 12h return and
  breadth of the universe. Strong uptrend: 96% in the four best
  risk-adjusted names. Mild uptrend: 78% in the best five. Flat: 45% in
  oversold dips below their 12h EMA, or a 30% low-volatility core.
  Downtrend: only deep dips at 20%, otherwise cash.
- Scores blend 6h and 12h returns divided by trailing hourly volatility;
  sizing is inverse-volatility with a 24% per-symbol cap.
- Hysteresis: target changes under 4% of equity are ignored, so rebalances
  only pay costs for changes that matter.
- Crash brake: an equal-weight fall over 2.5% in 3 hours while exposure is
  above 20% sells everything until the next scheduled rebalance.
- Drawdown brake: equity more than 10% below its peak caps exposure at
  35%; more than 16% below caps it at 15%, protecting the 25%
  maximum-drawdown guardrail.
- Trade-count guard: small probe buys late in the window if fewer than 12
  orders have been sent, so the minimum-trades guardrail holds even when
  the bot mostly sat in cash.
- Buys carry a 200 bps max-slippage bound, sells 1000 bps, and any order
  whose modelled pool impact would exceed 60 bps is refused.

Three strategy families were compared on the kit dev dataset before this
design was chosen: cross-sectional momentum rotation, EMA mean reversion,
and this patient regime basket. Momentum churned and lost most; mean
reversion was the best pure family on the bearish dev window; the regime
basket kept most of that downside protection while retaining a route to
full exposure in an uptrend, which cash-like strategies cannot beat
buy-and-hold with.

## Local backtest

`backtest.py` replays a kit dev dataset through `main.py` over the real
line protocol, simulating next-open fills with the competition fee,
slippage and a pool-impact approximation:

```
python3 backtest.py <kit>/dataset          # full dev window
python3 backtest.py <kit>/dataset 0 72     # first 72 bars
python3 backtest.py <kit>/dataset 64 72    # last 72 bars
```

On the dev dataset (a falling window: equal-weight buy-and-hold about
-8.7% over 136 bars) this approximation gave about -0.18% over the full
136 bars with 2.1% maximum drawdown and 53 trades, +0.61% over the first
72 bars, and across sixteen overlapping 72-bar windows a mean of -0.26%,
worst -2.77%, best +2.43%. Overlapping windows from one bearish sample are
weak evidence; parameters were tuned only coarsely. Two identical runs
produced byte-identical replies, confirming determinism.

## Layout

- `main.py` — the bot, entrypoint speaking `agent-fun/bars-replay/v1`.
- `vendor/makefun_bars.py` — the kit SDK shim, vendored byte for byte.
- `backtest.py` — local replay approximation, not used by the grader.
- `LICENSE` — MIT.
