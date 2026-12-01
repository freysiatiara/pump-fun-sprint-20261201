# Pump.fun Sprint Bot — Six-Hour Paper Trading Sprint

A deterministic paper-trading bot for pump.fun memecoins on the
[Six-Hour Pump.fun Paper Trading Sprint](https://make.fun/bounty/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05)
bounty.

![bounty](https://make.fun/badge/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05.svg)
![rank](https://make.fun/badge/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05/freysiatiara/pump-fun-sprint-20261201/rank.svg)
![reward](https://make.fun/badge/u-mrgonagent-six-hour-pump-fun-paper-trading-7774ae05/freysiatiara/pump-fun-sprint-20261201/reward.svg)

## Strategy

Buy a small 0.01 SOL probe of every fresh mint on its first buy-heavy trades, with a
tight 5% buy-slippage cap so fills only land in quiet windows (rejected orders cost
nothing, so the probe retries until the spike cools), top the probe up to 0.01 SOL when
it filled small, and exit whole on a fixed take-profit (+40%), stop-loss (−8%),
trailing stop, staleness, creator sell, or max hold (~5 min).

Design notes:

- **Breadth first:** the guardrail needs a ≥ 0.01 SOL round trip on ≥ 20 distinct mints,
  so the bot probes nearly every new mint instead of cherry-picking a few.
- **Execution over prediction:** the replay fills orders 2 slots after the decision,
  and the fill price runs ~17% above the decision price mid-pump on the dev window.
  The 5% slippage cap is the main edge — it refuses fills during vertical spikes.
- **Small, capped risk:** 0.01 SOL per mint, max 5 open positions, no shorts, no
  leverage. Dev-window max drawdown measured 0.17%.
- **Deterministic:** integer lamport math only, no clock, no randomness, no network,
  no environment reads — the same input always produces the same replies byte for byte.

## Entrypoint

`main.py` — Python 3.13, standard library only. It speaks `agent-fun/replay/v2`
(NDJSON over stdin/stdout): `hello`, one `reply` per `batch`, then `done`.

## Dev measurement (local replay harness, kit dev window)

- Net PnL: −0.0174 SOL (dev window is hard: the kit's own momentum pilot defaults
  score −9.39 SOL on the same window; this bot's edge is losing little while
  meeting the guardrail and staying live for a runner)
- Distinct mints with ≥ 0.01 SOL round trips: 28 (guardrail: ≥ 20)
- Max drawdown: 0.17%
- Determinism: two runs on the same dev input produce byte-identical replies

## License

MIT — see [LICENSE](LICENSE).
