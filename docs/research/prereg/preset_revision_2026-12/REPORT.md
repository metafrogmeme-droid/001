# The agent presets against the trade record's lessons: the report (read 2026-12-07)

Pre-registration `PREREGISTRATION.md`, sha256 `9e81ce7b…`, sealed 2026-12-07T18:05:02Z after the
in-sample stage and before any out-of-sample run. Each out-of-sample run ran once, at commit
50d8c5cd; `runs/commands.txt` lists every command. The tables below and `result.json` are generated
from `runs/` by `scripts/preset_revision_study.py`, and `tests/test_preset_revision_study.py` fails
when either differs from the runs. No figure in them is typed.

## Verdict

One preset changes. The limit scanner now enters only on the side of its market's own 4h trend.
That revision passed the sealed rule out of sample, on all four conditions, and is strictly better
on both profit factor and drawdown.

It still loses money. Its profit factor is below 1 out of sample and over its card's window, and
only one of its four out-of-sample folds was profitable. The rule asks for "no worse", not for a
profit, so passing it does not make the scanner profitable, and nothing here says it does. The
card shows the new figures as measured. Its follow offer is still decided by those figures, under
the existing rules.

Every other preset keeps its configuration. The reasons are listed below.

<!-- preset-revision:start. Generated from runs/ by python3 scripts/preset_revision_study.py --write; tests/test_preset_revision_study.py fails when it differs -->

### The candidate against its baseline, out of sample

**Accepted.** The limit scanner takes the 4h trend filter.

| condition | with the 4h trend | as it was | holds |
|---|---|---|---|
| 1. pooled trades, 30 or more | 123 | 132 | yes |
| 2. pooled profit factor no lower | 0.894 | 0.679 | yes |
| 3. worst-fold maximum drawdown no higher | 1.25% | 2.31% | yes |
| 4. strictly better on 2 or 3 | | | yes |

### Every carded preset, out of sample

Pooled over the folds. The worst-fold DD is the largest fold's maximum drawdown. Sharpe is the mean over the folds that traded. Only the candidate's row decides anything; every other row is a baseline, reported and not judged.

| preset | trades | PF | win rate | worst-fold DD | Sharpe | profitable folds | folds traded | sum of fold returns | lesson controls |
|---|---|---|---|---|---|---|---|---|---|
| dip sniper | 0 | none (no trade) | none (no trade) | 0.00% | none (no trade) | 0 of 4 | 0 | +0.00% |  |
| momentum hunter | 8 | 0.000 | 0.0% | 1.76% | -6.81 | 0 of 4 | 3 | -3.10% |  |
| the scalper preset | 2 | 0.000 | 0.0% | 0.14% | -12.32 | 0 of 4 | 2 | -0.27% |  |
| full scan | 91 | 0.365 | 42.9% | 7.01% | -5.57 | 0 of 4 | 4 | -12.40% |  |
| full scan, maker entries (a bound, never adopted) | 95 | 0.445 | 49.5% | 6.68% | -4.74 | 0 of 4 | 4 | -10.27% |  |
| eth ma trend | 8 | 2.466 | 62.5% | 11.31% | 1.62 | 4 of 4 | 4 | +24.34% |  |
| limit scanner | 132 | 0.679 | 43.2% | 2.31% | -4.23 | 0 of 4 | 4 | -2.33% |  |
| limit scanner with the 4h trend (the candidate) | 123 | 0.894 | 39.8% | 1.25% | -3.95 | 1 of 4 | 4 | -0.72% | 3,202 entries refused by the 4h trend |

### The limit scanner's card window, for the breaker count

One run per variant over the card's own window (the scanner's whole snapshot, 6,000 bars), at the card's settings. Reported, deciding nothing: these runs read the out-of-sample months.

| variant | trades | PF | win rate | max DD | Sharpe | return | breaker trips | lesson controls |
|---|---|---|---|---|---|---|---|---|
| as it was (the committed card) | 268 | 0.60 | 38.1% | 10.03% | -2.26 | -6.73% | 41 |  |
| 4h trend | 242 | 0.68 | 39.7% | 4.78% | -3.63 | -3.53% | 16 | 8,118 entries refused by the 4h trend |
| pairs up over 120 days | 70 | 0.67 | 41.4% | 2.09% | -3.84 | -1.59% | 4 | 16,999 entries refused by the 120-day rule |
| stop capped at min(3 ATR, 8%) | 133 | 0.58 | 37.6% | 10.42% | -1.95 | -6.23% | 142 | 4,794 stops capped |
| three stops a day | 268 | 0.60 | 38.1% | 10.03% | -2.26 | -6.73% | 41 | none acted |
| 7% drawdown halt | 95 | 0.62 | 41.0% | 7.08% | -1.56 | -3.68% | 171 |  |

<!-- preset-revision:end -->

## What the numbers say

- **The breaker count.** The card said "Breaker tripped 41 times". Over the same window, the 4h
  trend filter trips it 16 times. The 120-day pair rule trips it 4 times, but it leaves 70 trades
  there and 9 in-sample, so it never reached the out-of-sample stage. The stop cap (142 trips) and
  the 7% halt (171) make the breaker trip more often, not less. The breaker resets after 24 bars,
  as on the card, so one run can trip it many times. The three-stops-a-day control never acted
  over the card's window, so its figures equal the base's.
- **Sharpe** is not in the sealed rule and is reported only. Out of sample, the candidate's mean
  fold Sharpe is higher than the baseline's. Over the card's window it is lower, although the loss
  and the drawdown are both smaller there. The card shows that Sharpe as measured.
- **Maker entries** (the full scan's bound) raised the full scan's out-of-sample profit factor, and
  the book still lost. The bound fills every queued entry at the bar's open, at the maker rate and
  with no slippage. That is the most a post-only entry could save, which is why it is reported and
  never adopted, as sealed.
- **The house presets out of sample** are reported, not judged. The dip sniper took no trade in
  four folds. The momentum hunter and the scalper preset lost every trade they took (8 and 2).
  The full scan lost in all four folds. The eth ma trend book made money in all four folds, but on 8
  trades.

## What acceptance changed

- **The preset and every surface that runs it** (commit 6e96e847). The preset records `trend_4h`,
  and its card's backtest runs with `--trend-4h`. The strategy text says it enters only with its
  market's own 4h trend, the EMA20 against the EMA50 on closed 4h bars, as the v2.1 recipe reads it.
  `/limitscan` and the website's "Scan now" read the 4h trend of each market it can trade (its
  classes' leaders are read for the regime and are never traded). They pass over an
  offer against that trend, or on a market whose trend could not be read or names no side, and
  they name each market passed over and why. The scan board places nothing.
- **One pass-over for the backtest and the board.**
  `bot/core/limit_scanner.py::admit_plan` is the one loop that passes over a refused market for the
  next best. The backtest (`bot/backtest/portfolio_engine.py`, its lesson pass) and the board
  (`bot/core/strategy_scan.py::board_limit_entry`) both call it, so the two cannot pick different
  markets for the same refusals. Two stored runs (`oos_limit_trend` and `card_limit_trend`) were
  re-run after the change and reproduced every figure.
- **"Reproduce in Lab" runs the card's backtest** (commit e9a95dcf). The website's Lab route
  dropped the scanner, its configuration and the trend switch, and cut the markets to four. So for
  this card it ran a different backtest from the one the card records. This was found while wiring
  the filter. It was older than this study.
- **The card was regenerated** over its own window with the filter. Its figures are the
  `card_limit_trend` row above. Its folds are measured, like every other card's.

## Every card's folds

Every card is regenerated with six walk-forward folds from the first bar of its own window, at its
own settings. Each card now says how many folds were profitable and how many took no trade, in
place of "Folds unmeasured". The five house cards' other figures did not change. The cards
themselves are the record, in `benchmark/scorecards/`.

## Presets that keep their configuration

- **Dip sniper:** under 30 trades in-sample (7), and no trade out of sample.
- **Momentum hunter, the scalper preset:** under 30 trades in-sample (one each).
- **Full scan:** no variant passed the in-sample screen. The trend filter and three stops a day
  lowered its profit factor. The 120-day rule refused every entry. The stop cap and the 7% halt
  left its figures unchanged.
- **Eth ma trend:** no control acted on its 10 in-sample trades.
- **No card, so no frozen backtest measures them:**
  - daily vol rotation;
  - alt sweep, whose markets include WIF, which the owner wants excluded;
  - multi trend, whose leverage is now recorded at 10x (commit 44caf163);
  - daily trend, whose sixteen markets include DOT and come from the sealed
    `daily_trend_paper_forward_2026-11`.

  The owner is told about WIF and DOT. Removing either is the owner's decision, made outside this
  study.

## Limits

- **The lessons.** The v2.1 trade journal is not in this repository, so the lessons are the
  owner's reading of it.
- **Maker entries.** Hourly bars cannot show whether a 45-second post-only order fills, so maker
  entries are measured only as a bound.
- **One out-of-sample pass.** Each book had one out-of-sample period, with four folds. The rule was
  applied once, to one candidate. The in-sample screen looked at up to five lesson variants per
  preset before choosing that candidate.
- **The scanner's out-of-sample months were seen once.** They are inside the committed card's
  window, seen in aggregate for the baseline only, as the pre-registration says. The card-window
  runs read them too, and those runs decide nothing.
- **Nothing reaches the live bot.** No change here touches the live bot, the v2.1 bot, its
  configuration or its keys.
