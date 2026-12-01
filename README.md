# Disciplined Two-Mode cbBTC Bot

A long-only cbBTC/USDC trading bot for the make.fun bars-replay race,
written in pure Python (standard library only) for the
`agent-fun/bars-replay/v1` protocol: NDJSON on stdin/stdout, one reply
per batch, echoing the batch `seq`.

[![make.fun](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)
[![rank](https://make.fun/badge/btc-race-4h-20261201-1000/reyxnal/makefun-btc-race-4h-20261201-1000/rank.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)
[![reward](https://make.fun/badge/btc-race-4h-20261201-1000/reyxnal/makefun-btc-race-4h-20261201-1000/reward.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)

## Strategy

Discipline first: every entry must pass a market-direction check before
any order is placed.

- **Direction check.** Each bar is classified CLEAR_UP, CLEAR_DOWN or
  UNCLEAR from EMA21/EMA55 alignment, EMA55 slope and the 60-bar return.
  When the direction is unclear or against a long, the bot waits.
- **Core trend ride.** Longs only in CLEAR_UP, with no chasing: price
  must not be extended above EMA21, there must be no vertical 10-bar
  move, the 60-bar return must confirm, and price must not be far above
  the window start. Exits are a stop-loss, a trend-break exit and a
  trailing stop, all without exception. After a stop-out the core stays
  blocked for the rest of the window.
- **Washout snapback.** A smaller long only on a stabilized washout
  (deep 120-bar drop, oversold z-score, stabilizing closes) that is not
  a strong downtrend, with its own stop-loss, take-profit and time-stop.
- **Pacing.** Minimum-size trades only on micro-dips aligned with the
  regime, stricter against the regime, so the trade-count guardrail is
  met without overtrading.
- **Anti-greed sizing.** Fixed caps (core 630, snapback 350, pacing
  100 USDC); size only ever scales down after losses, never up after
  wins. A 2.5% equity-drawdown kill-switch flattens the position and
  halts entries. No order is placed on the last bar of a window.

## Run

The bot is a single file, `main.py`. It reads the harness `hello` and
`batch` lines from stdin and writes one `reply` line per batch to
stdout. It is deterministic: no wall clock, no network, no files.

## License

MIT. See [LICENSE](LICENSE).
