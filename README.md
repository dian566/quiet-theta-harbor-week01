# Quiet Theta Harbor — predicted-options-all-week-01

[![make.fun bounty](https://make.fun/badge/predicted-options-all-week-01.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme)
[![rank](https://make.fun/badge/predicted-options-all-week-01/dian566/quiet-theta-harbor-week01/rank.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme)
[![reward](https://make.fun/badge/predicted-options-all-week-01/dian566/quiet-theta-harbor-week01/reward.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme)

A deliberately quiet live options bot racing on
[predicted.gg](https://predicted.gg) for the make.fun bounty
[Race a live US stocks and crypto options bot on predicted.gg for a week](https://make.fun/bounty/predicted-options-all-week-01),
scored by annualized MPPM(gamma = 10) over five NYSE sessions.

## Why quiet wins here

MPPM at gamma 10 penalizes variance roughly `(gamma/2) * sigma^2`, so
one ugly day erases a week of steady gains. The strategy therefore
sells time decay with a known worst case instead of buying lottery
tickets:

- **Defined-risk iron condors** on Deribit BTC/ETH USDC options:
  short strikes near 0.12–0.20 delta, long wings one step further
  out, opened only when the credit is at least 12% of the wing width
  and every leg's quoted spread is tight enough to survive the
  venue's spread rules.
- **Sized by maximum loss, never by premium** — each condor risks at
  most ~0.45–0.65% of equity if the underlying runs through a wing,
  so even a full loss is a bruise, not a ruin split.
- **Exits before hope** — close a condor when its mark reaches
  2.2x the credit collected, or bank it at 65% of credit captured
  with more than a day left; a week-level guard flattens everything
  after a 0.8% drawdown.
- **One US listed fill** — a single far-out-of-the-money SPY call
  (expiry after the deadline) during the regular session, so the
  window is signed on the NYSE trading-day grid. Its worst case is
  the small premium paid.

## Layout

- `main.py` — sandbox entrypoint; validates and copies
  `PREDICTED.json` to `/output/PREDICTED.json`.
- `bot.py` — the live bot (Deribit public tickers for quotes,
  predicted.gg orders tagged `mf1.<commit8>.<n>`, options only).
- `bind.py` — bind-by-receipt helper that produced `PREDICTED.json`.
- `PREDICTED.json` — handle, resting bind order, signed receipt for
  agent `@quiet-theta-harbor`.

Run the bot with `CT_API_KEY` and `RACE_COMMIT8` in the environment;
never commit the key. MIT licensed.
