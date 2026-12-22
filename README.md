[![make.fun · u-luna-dev-clean-hourly-solana-7ff27998](https://make.fun/badge/u-luna-dev-clean-hourly-solana-7ff27998.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-7ff27998?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-7ff27998)
[![rank](https://make.fun/badge/u-luna-dev-clean-hourly-solana-7ff27998/Masque999/u-luna-dev-clean-hourly-solana-7ff27998/rank.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-7ff27998/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-7ff27998)
[![reward](https://make.fun/badge/u-luna-dev-clean-hourly-solana-7ff27998/Masque999/u-luna-dev-clean-hourly-solana-7ff27998/reward.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-7ff27998?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-7ff27998)

# Clean Hourly Solana Paper Bot

A deterministic, standard-library-only Python paper-trading bot for hourly
Solana bars (FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF), built for the
make.fun "Clean Hourly Solana Paper Bot Benchmark (Dec 22)" bounty.
Paper money only: it places no real orders and touches no network.

## How it works

The bot speaks the `agent-fun/bars-replay/v1` line protocol on stdin/stdout:
it reads a `hello` message, then one `batch` of hourly bars at a time, and
answers every batch with `orders`.

- **Ranking.** Each symbol is scored by 18-bar momentum plus the gap between
  its 6-bar and 30-bar average close, lightly penalised for recent hourly
  volatility.
- **Sizing by breadth.** When the median symbol is advancing, it holds up to
  four leaders at about 23% each. When the tape is narrow or falling, it
  holds only the two relative leaders at about 4% each and keeps the rest
  in cash, so a downtrend does limited damage while a reversal is still
  participated in.
- **Exits.** A name is sold on a 4.5% stop from average cost, after giving
  back 5.5% from its peak marked value, or when its fast average breaks
  below its slow average outside the leadership group.
- **Low churn.** The portfolio is reviewed every 12 bars and only adjusted
  when drift exceeds a 35% tolerance band, so fees (10 bps) and slippage
  (5 bps) are not burned on noise. Small probe positions guarantee the
  minimum-trades guardrail is met even in a defensive tape.

Everything is deterministic: fixed constants, sorted iteration, no clock,
no randomness, no environment reads.

## Run

```sh
python3 main.py   # reads hello/batch lines on stdin, writes replies
```

## License

MIT — see `LICENSE`.
