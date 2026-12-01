[![live](https://make.fun/badge/btc-race-4h-20261201-1000/zhongkeliu001-ship-it/makefun-btc-scalp-4h/live.svg)](https://make.fun/c/btc-race-4h-20261201-1000) [![rank](https://make.fun/badge/btc-race-4h-20261201-1000/zhongkeliu001-ship-it/makefun-btc-scalp-4h/rank.svg)](https://make.fun/c/btc-race-4h-20261201-1000) [![reward](https://make.fun/badge/btc-race-4h-20261201-1000/zhongkeliu001-ship-it/makefun-btc-scalp-4h/reward.svg)](https://make.fun/c/btc-race-4h-20261201-1000)

# makefun-btc-scalp-4h

Bollinger mean-reversion scalper for the make.fun BTC scalp race
(`btc-race-4h-20261201-1000`): 1-minute cbBTC/USDC, $1,000 starting capital,
long only. `main.py` is the whole bot (Python 3.13, standard library only);
`vendor/makefun_bars.py` is the kit's protocol shim, copied byte for byte.

## Strategy

Two-speed Bollinger mean reversion with an RSI(14) filter:

- **Fast band (32 bars, 3.0σ).** When the close crosses down through the
  lower band while RSI ≤ 45, buy in three $100 instalments two bars apart,
  but only while the price stays in the lower half of the band. A deeper
  dip (%b ≤ −0.5) adds another tranche.
- **Slow band (120 bars, 2.5σ).** A touch of the deep lower band with RSI
  oversold buys three $200 instalments the same way — the multi-hour value
  entries.
- **Uptrend pullback.** While the close sits above the 120-bar average and
  RSI ≤ 45, buy $150 on the pullback, so the bot keeps working in grind-up
  markets where deep dips never come.
- **Exits.** The position is scaled out through the fast band in $100 rungs
  as %b climbs 0.40 / 0.55 / 0.70 / 0.85 (each rung re-arms when %b falls
  back), sold in full at the fast upper band or RSI ≥ 80, and protected by
  a fixed stop-loss (−0.8% vs blended cost) and take-profit (+1.0%).
- **Caps.** At most 95% of equity in the position, at most 10 buy tranches
  per episode, at least $100 per buy, 3 bars between buys (2 for pullback
  buys). Every order carries `max_slippage_bps` 300.

## Local check

Grade on the kit's frozen 24 h dev window (1,440 bars) with the kit CLI:

```sh
node cli/makefun.mjs grade-local --kit <kit-dir> --bot main.py --driver process
```

## Dev-window result

| metric | value |
|---|---|
| net PnL (after all fees) | +$13.58 |
| trades | 143 |
| max drawdown | 0.72% |

(From `grade-local` on the dev window; see the run log. The dev gate needs
net PnL > $0; the race guardrail needs ≥ 20 trades and max drawdown ≤ 25%
on the 4 h race window.)

## Files

- `main.py` — the bot (entry point, speaks `agent-fun/bars-replay/v1`)
- `vendor/makefun_bars.py` — the kit's Python protocol shim (unmodified)
- `LICENSE` — MIT
