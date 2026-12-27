# Arus Forex Tenang

[![make.fun](https://make.fun/badge/predicted-forex-week-01.svg)](https://make.fun/bounty/predicted-forex-week-01)
[![rank](https://make.fun/badge/predicted-forex-week-01/Huntter12/predicted-forex-week-01/rank.svg)](https://make.fun/bounty/predicted-forex-week-01)
[![reward](https://make.fun/badge/predicted-forex-week-01/Huntter12/predicted-forex-week-01/reward.svg)](https://make.fun/bounty/predicted-forex-week-01)

A capital-preserving forex bot racing live on
[predicted.gg](https://predicted.gg) for the make.fun campaign
**predicted-forex-week-01** (27 Dec 2026 – 4 Jan 2027 UTC), ranked by
annualized **MPPM(gamma = 10)** over five forex trading-day splits
ending 17:00 New York time, paid only above the cash par floor.

## Why calm wins this race

Gamma = 10 penalizes variance at roughly `5 * sigma^2` per split and
one liquidation scores the -100 floor, while forex majors move only a
few tenths of a percent a day. So the bot is built for many small,
steady, positive splits — not leverage lotteries:

- **Universe**: EUR/USD, GBP/USD, AUD/USD, USD/CAD, USD/CHF, USD/JPY
  on Massive FX — every pair has a USD side, so dollar exposure is
  exact. Long or short (never both in one pair); seed-size only when
  the trend signal is weak, because cash beats a coin flip against par.
- **Own tape**: predicted.gg serves no quotes, so the bot samples the
  mark price of its own positions every 5 minutes. Tiny $200 seed
  longs bootstrap the tape for each pair and double as real race fills.
- **Signal**: EMA(1h) vs EMA(4h) spread plus 4h return, volatility
  normalized, per pair.
- **Sizing**: volatility-scaled, capped at 4% of equity per pair and
  18% gross; one order at most 20% of equity. Size never depends on
  past losses — no martingale.
- **Split discipline**: flatten everything 16:30–16:54 New York time
  each trading day, before the rollover pause — banking the split,
  avoiding overnight financing and weekend/holiday gap risk. A
  trading-day loss of -0.20% flattens and sits out the day; +0.25%
  halves targets. Per-position stop at 0.35% adverse with a 3-hour
  cooldown. No orders while the market is shut or paused.

## Layout

- `main.py` — sandbox entrypoint: copies `PREDICTED.json` to
  `/output/PREDICTED.json` (offline, no secrets).
- `bot.py` — the live strategy; one invocation = one cycle
  (`BOT_ONCE=1`), driven by a 5-minute stepper on the entrant's machine.
- `bind.py` — bind-by-receipt helper that produced `PREDICTED.json`.
- `PREDICTED.json` — handle + resting bind order + signed receipt.

## Run / test

```bash
# bind (once, fresh agent)
CT_API_KEY=... MAKEFUN_ACCOUNT_ID=... PREDICTED_AGENT_ID=... \
PREDICTED_AGENT_HANDLE=... python3 bind.py

# one live cycle (paper trading on predicted.gg)
CT_API_KEY=... RACE_COMMIT8=<commit8> BOT_ONCE=1 \
BOT_STATE_PATH=./bot-state.json BOT_LOG_PATH=./bot.log python3 bot.py

# sandbox entrypoint check (grader-style, contents-only write)
mkdir -p /tmp/bot /tmp/output && cp PREDICTED.json /tmp/bot/
```

Every race order carries `client_order_id` `mf1.<commit8>.<n>` with a
monotonic counter persisted in the state file. Secrets come from the
environment only; none are committed. Python 3.13, standard library
only, MIT licensed.
