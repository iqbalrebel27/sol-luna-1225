# LUNA GAUGE — Reversion Gauge + Trend Confirm

[![make.fun bounty](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc)
[![rank](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc/iqbalrebel27/sol-luna-1225/rank.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc)
[![reward](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc/iqbalrebel27/sol-luna-1225/reward.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc)

Paper-trading bot for the make.fun hourly SOL/USDC basket bounty
(`solana-bars-1h`, `bars-forward-72h`, $10,000, long-only, 7 symbols:
FARTCOIN / JITOSOL / POPCAT / RAY / SOL / WETH / WIF).

## Strategy

- **Reversion gauge** — each name is scored by its z-score deviation
  below EMA36 (best when deeply negative but already recovering), an
  RSI band that rewards washed-out-but-not-collapsing momentum, and
  12h relative strength versus the basket median.
- **Trend-confirm gate** — dips are only bought inside an intact
  longer trend (price near/above EMA72, EMA36 not in free-fall).
- **Concentration** — only the best 3–4 names are held, target weight
  up to 24.5% each (inside the 25% per-name cap).
- **Volatility exposure gauge** — total exposure follows basket
  volatility: calm tape ≈ 98% invested, exploding vol cuts to ~32%
  (cash-when-weak).
- **Exits** — mean-reversion target (z ≥ +1.3 or +12%), tight −5.5%
  hard stop, 4.5% trailing stop armed at +8%, 6-bar re-entry cooldown
  after a full exit.
- **Cadence** — rebalance every 3 bars (stops checked every bar),
  min-trades pacer for the ≥8-trade guardrail, no new buys after
  bar 66.

Deterministic, stdlib-only Python. Wire protocol is bars-replay/v1:
hello carries per-symbol price/qty scales, capital and fee limits;
batch bars and account balances are scaled integer units; every
batch (warm-up included) gets a reply, and order `qty` /
`notional_quote_units` are sent as strings of integer units.

## Risk note: cash drag

The volatility gauge deliberately holds cash when basket volatility
explodes, so in a calm, steadily rising tape the bot can lag a fully
invested basket — that cash drag is the price of the drawdown cut.
Mitigation is built into the gauge itself: exposure scales back up
toward ~98% as soon as realised volatility normalises, the
trend-confirm gate keeps dip-buys flowing in intact uptrends instead
of waiting for a perfect washout, and concentration in the best
3–4 names means the invested portion works harder per dollar. The
trade-off is intentional: a small, bounded drag in quiet rallies in
exchange for not being fully exposed when the gauge reads stress.

## Run

```sh
python3 main.py   # reads NDJSON batches on stdin, replies on stdout
```

MIT licensed.
