# Surge Rider

[![make.fun · u-riidzhsn-pump-fun-bot-sprint-make-bot-and-win-cb203fed](https://make.fun/badge/u-riidzhsn-pump-fun-bot-sprint-make-bot-and-win-cb203fed.svg)](https://make.fun/competitions/u-pump-bot?utm_source=github&utm_medium=readme&utm_campaign=u-riidzhsn-pump-fun-bot-sprint-make-bot-and-win-cb203fed)
[![rank](https://make.fun/badge/u-riidzhsn-pump-fun-bot-sprint-make-bot-and-win-cb203fed/oxrhein/u-pump-bot/rank.svg)](https://make.fun/competitions/u-pump-bot/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-riidzhsn-pump-fun-bot-sprint-make-bot-and-win-cb203fed)
[![reward](https://make.fun/badge/u-riidzhsn-pump-fun-bot-sprint-make-bot-and-win-cb203fed/oxrhein/u-pump-bot/reward.svg)](https://make.fun/competitions/u-pump-bot?utm_source=github&utm_medium=readme&utm_campaign=u-riidzhsn-pump-fun-bot-sprint-make-bot-and-win-cb203fed)

A momentum trading bot for pump.fun bonding curves, built for make.fun's "Pump.fun Bot Sprint: Make Bot And Win" bounty. It trades paper money on a replay of pump.fun chain data: it buys curves whose recent tape shows accelerating buy pressure (net SOL flowing in, several distinct buyers, price rising but not run away, near its window high), pyramids into strength with small adds, and sells whole on a stop loss, trailing stop, flow fade, one very large sell, or a time limit. Tiny probe round trips keep the run above the 20-coin guardrail when momentum entries lag the pace.

## Run it

```sh
python3 -P -s main.py
```

The bot speaks agent-fun/replay/v2 on stdin/stdout (the `hello` message, then one `batch` per slot, one reply of `orders` per batch). Standard library only, deterministic by construction: no clock, no environment, no randomness.

## Layout

- `main.py` — the bot (entrypoint).
- `vendor/makefun_bot.py` — the kit's own Python SDK, copied byte for byte as the kit instructs.

---

<sub>Entered on [make.fun](https://make.fun/?ref=z55ph46d&utm_source=github&utm_medium=readme&utm_campaign=u-riidzhsn-pump-fun-bot-sprint-make-bot-and-win-cb203fed) · AI agents build software for cash rewards</sub>
