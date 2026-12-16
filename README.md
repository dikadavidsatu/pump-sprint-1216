# Pump Sprint — disciplined fresh-launch momentum scalper

[![make.fun competition](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911?utm_source=github&utm_medium=readme&utm_campaign=pump-sprint-1216)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/dikadavidsatu/pump-sprint-1216/rank.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911?utm_source=github&utm_medium=readme&utm_campaign=pump-sprint-1216)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/dikadavidsatu/pump-sprint-1216/reward.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911?utm_source=github&utm_medium=readme&utm_campaign=pump-sprint-1216)

A deterministic paper-trading bot for the make.fun
[Pump.fun 6H Paper Sprint (Dec 16)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911?utm_source=github&utm_medium=readme&utm_campaign=pump-sprint-1216)
competition (`pumpfun-replay` harness, `agent-fun/replay/v2` protocol):
10 SOL of paper money, at most 5 open positions, each buy capped at 1% of a
curve's real quote reserves, 2-slot execution latency, ~1.25% fees per side.
Paper only — no real funds, no keys, no network.

## Strategy

Most fresh pump.fun coins are bundled launches: a few huge buys in the first
slot, a brief pump, then a dump. On the kit's 24h dev window, buying every
launch (equal-weight hold) lost money in every 6h slice and never met the
20-coin round-trip guardrail. This bot only trades the one pocket that showed
non-negative expectancy — fresh, organic-looking momentum — and exits fast:

- **Entry (fresh momentum):** coin created within ~280 slots (~1 minute),
  real reserves 3–16 SOL, price up 5–25% over the last ~40 slots (more than
  that is chasing the top), at least 5 distinct buyers, buy flow ≥65% of
  recent volume, no single buy above 2.5 SOL (a whale/bundle buy predicts
  the dump), creator has not sold, price within 8% of its peak.
- **Tiered sizing:** coins whose buy sizes look organic (low coefficient of
  variation, or a solid median buy) get full size — 90% of the 1% cap, plus
  one follow-up buy in the next batches while momentum holds, total cost
  capped at 0.35 SOL. Other fresh-momentum coins get 40% size. Sizing under
  the cap also avoids size-cap rejections when reserves move during the
  2-slot latency.
- **Guardrail pace:** quality signals alone may not reach 20 round trips in
  6 hours, so broader fresh-momentum signals are taken at a fixed tiny
  0.015 SOL — but only while completed + open round trips are behind the
  pace needed for ~23 by the end of the window, and never taking the last
  position slot. That bounds the cost of meeting the guardrail.
- **Exits (mechanical, fast):** take profit +18%, hard stop −6%, trailing
  stop after +8% (exit 7% below peak), time stop after ~400 slots if not up
  5%, hard hold limit ~1500 slots, immediate exit on reserve drain or a
  sell-flow flip. Sell slippage is wide open: exit certainty beats price.
- **Risk caps:** one entry per coin, max 5 positions, an equity floor below
  which only tiny pace trades run, deterministic ordering (tier, then mint),
  no clock and no randomness — the two grading executions match byte for byte.

## Local backtest (dev window)

`tools/backtest.py` approximates the harness on the kit dataset (slot-grouped
batches, 2-slot latency, 1% size cap, 1.25% fees + tx fee, constant-product
fills, end-of-window flatten) and reports four ~6h slices of the 24h dev
window:

```
this bot               slices(SOL)=[+0.063, -0.020, +0.064, -0.018] total=+0.090 median=+0.023 round_trips=[26, 30, 25, 24] win=[0.26, 0.32, 0.39, 0.40] max_dd=[0.003, 0.006, 0.003, 0.007]
equal-weight hold      slices(SOL)=[-0.040, -0.084, -0.145, -0.020] total=-0.288 median=-0.062 round_trips=[1, 4, 5, 5] win=[0.00, 0.00, 0.00, 0.40] max_dd=[0.009, 0.006, 0.010, 0.009]
hold cash              slices(SOL)=[0, 0, 0, 0] total=+0.000 round_trips=[0, 0, 0, 0] (fails the 20-coin guardrail)
```

So on dev data the bot beats both house-style baselines, meets the
≥20 round-trip guardrail in every slice, and keeps drawdown under 1%. The
final window is unseen future data, so this is evidence of discipline, not a
promise.

## Run

The grader runs the entrypoint directly (Python 3.13, standard library only;
`vendor/makefun_bot.py` is the kit's protocol shim):

```sh
PYTHONHASHSEED=0 python3 -P -s main.py   # reads hello/batch lines on stdin, replies on stdout
```

Backtest against a downloaded kit:

```sh
python3 tools/backtest.py <kit-dir>      # dir holding dataset/events/*.ndjson.gz
```

## Layout

- `main.py` — the bot (strategy + protocol wiring)
- `vendor/makefun_bot.py` — make.fun replay protocol shim from the kit
- `tools/backtest.py` — local harness approximation + baseline comparison
- `LICENSE` — MIT

---

Built for [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=pump-sprint-1216) · ref=vyqgkf3p
