# The agent presets against the trade record's lessons. Pre-registration (2026-12-07)

Sealed after the in-sample stage and before any out-of-sample run below. The rule that decides
each preset is fixed here, and nothing in it changes after an out-of-sample result is seen.

## Why

The owner asked on 7 Dec 2026 to revise every agent preset on the Agents tab using what the trade
record taught. The scope is website presets and backtests only. A lesson is kept only where it
helps that preset. Out-of-sample profit factor and maximum drawdown must both be no worse, and the
trade count must stay meaningful (30 or more). Otherwise the preset stays as it is, and the reason
is written down. Nothing here reaches the live bot, the v2.1 bot, its configuration or its keys.

## The lessons and the controls that test them

The controls are in `bot/backtest/engine.py` and `bot/backtest/portfolio_engine.py`. They were
added for this study (commit 934b85b5) and are off unless set. Each run and each fold records how
often each control refused an entry or capped a stop (`lesson_controls`).

| lesson (the owner's list) | control | note |
|---|---|---|
| With-trend only | `--trend-4h` | Entries are allowed only on the side of the market's own 4h trend, as the v2.1 recipe reads it (`bot/core/v21/indicators.py::trend_side`, EMA20/EMA50 over closed 4h candles). An unknown trend means no entry. |
| Only pairs whose last 120 days are positive | `--pair-trend-days 120` | Entries on either side are allowed only while the last closed daily close is above the close 120 days earlier. |
| Exclude DOT and WIF | none needed | No carded preset trades either. The house cards trade three majors, and the limit scanner's 34 markets hold neither. |
| Stop capped at min(3 ATR, 8%) | `--stop-cap-atr 3 --stop-cap-pct 8` | A stop farther than either limit is moved to the nearer one. An unreadable ATR means no entry. |
| Maker entries (post-only, about 45 s), stops at market | `--maker-at-open` | Reported as a bound and never adopted. An hourly bar cannot show whether a 45-second post-only order would fill, so this control fills every queued entry at the open, at the maker rate, with no slippage. That is the most a maker entry could save. The repository's own study of resting limits (`maker_orders_2026-10`) found they change how often the bot trades, not its profit factor. |
| Breaker like the live bot: a per-day stop count | `--max-stops-per-day 3` | After three positions close at their original stop in one UTC day, no entry is allowed for the rest of that day. Three is this study's own number, because the repository holds no per-day stop rule to copy. |
| Halt like the live bot: the drawdown halt | `MAX_DRAWDOWN_PCT=7` | Uses the live limit (`CONFIG.risk.live_max_drawdown_pct`, 7% by default) in place of the backtest's 10% (`CONFIG.risk.max_drawdown_pct`). |
| Leverage never above 10x | a constraint, not a test | Every run below is at 5x (`--honest`), and the moving-average book runs at its preset's 1x. One preset recorded more: multi trend copied 20x from its source page, a figure no engine applies. It now records 10x (commit 44caf163), and its card names both figures. |

The v2.1 trade journal is not in this repository, so the lessons above are the owner's reading of
it. The repository's nearest sealed evidence is `maker_orders_2026-10` (above) and
`risk_settings_2026-10`, where streak breakers, stop floors, wider stops and a fee gate all failed
on their holdout. Neither study names another lesson for these presets.

## The presets

The study covers six carded presets, each on its own card's markets and gate flags
(`scripts/gen_agent_scorecards.py::_gate_args`):
- dip sniper, momentum hunter, the scalper preset and full scan, all on the house book;
- eth ma trend, on the moving-average book;
- the limit scanner, on its own scanner.

Four presets have no card, so no frozen backtest measures them. Each is kept as it is, for these
reasons:
- **Daily vol rotation:** no backtest evaluates it.
- **Alt sweep:** a zero-trade book with no card. Its markets include WIF, the owner's exclusion,
  which this study cannot measure. The owner is told.
- **Multi trend:** no backtest evaluates it. Its leverage is now recorded at 10x (above).
- **Daily trend:** its sixteen markets, DOT among them, come from the sealed
  `daily_trend_paper_forward_2026-11`, which a later edit would break. The owner is told.

## Windows and commands

| book | in-sample | out-of-sample |
|---|---|---|
| house (5 presets) | `benchmark/majors_1h` (dataset hash ccc3f70b7ed7…), the cards' three markets. 6 walk-forward folds after the first 40% of bars: 2026-02-04 15:00 to 2026-07-04 14:00 UTC, 600 bars each | `benchmark/majors_1h_tf` (d12d70e00b6b…), `--wf-start 2026-07-04T15:00:00+00:00` (the first hour after `majors_1h` ends). 4 folds to its last bar, 2026-10-30 10:00 UTC |
| limit scanner | `benchmark/limit_scanner_1h` (d0c01b8b0cc4…), the card's 34 markets, `--until 2026-07-01T00:00:00+00:00`. 6 folds: 2026-04-03 01:00 to 2026-06-30 23:00 UTC | the same snapshot, `--wf-start 2026-07-01T00:00:00+00:00`. 4 folds to its last bar, 2026-10-10 17:00 UTC |

Every run uses the runner with these settings:
```
python3 -m bot.backtest.runner <window> --symbols <the card's> --honest --strict-data \
    --fold-history-bars 4824 --breaker-reset-bars 24 <the preset's gate flags> <the variant's flags>
```
- **Costs:** `--honest` means a 0.06% commission a side, 0.05% slippage, and fills at the next
  bar's open. These are the cards' own costs.
- **Fold history:** each fold gets up to 4,824 earlier bars as context, never traded.
- **Breaker:** the breaker resets after 24 bars, as on the cards.

`runs/commands.txt` lists the exact command of every run. The out-of-sample windows use
`--until` and `--wf-start` (commit 4b47cb16). The moving-average book reads the fold history it is
handed since commit 1e65a3e5. Before that it took no trade in any fold.

## What was seen before this seal

- **The six committed cards.** This includes the limit scanner's card: profit factor 0.60 on 268
  trades, maximum drawdown 10.03%, and 41 breaker trips. Its window is the scanner's whole
  snapshot, so the scanner's out-of-sample months were seen once, in aggregate, for the baseline
  only and never under a lesson control.
- **Exploratory runs** made while building the controls (`runs/exploratory.txt`). They read the
  cards' own windows, the whole of `majors_1h`, and the scanner's bars before 2026-07-01.
- **The 36 in-sample walk-forwards** below (`runs/`). The moving-average book's two were run
  twice. The first pair, made before commit 1e65a3e5, took no trade in any fold and was
  replaced.
- **The 120-day changes of the three majors** during the in-sample folds: 6% to 61% below the
  close 120 days earlier, throughout.

No run of these presets has read a bar of `benchmark/majors_1h_tf`. Earlier sealed studies ran
other configurations on these two snapshots (`timeframes_2026-10`, `signal_edge_stage2_2026-10`,
`limit_scanner_forward`), but none ran these presets with these controls.

## The in-sample stage (done)

A variant became a candidate when all of these held:
- 30 or more pooled trades;
- a pooled profit factor no lower than the baseline's;
- a worst-fold maximum drawdown no higher than the baseline's;
- strictly better on at least one of profit factor and drawdown (the owner's "keep only what
  helps").

If one preset had several candidates, they would be combined and the combination checked
in-sample. If the combination failed, the candidate with the higher in-sample profit factor would
go forward. `--maker-at-open` is never a candidate.

This screen was written after the in-sample table below was read. It is the owner's bar, applied
in-sample. It chooses what the out-of-sample stage tests, and the out-of-sample stage decides.

Pooled over every in-sample fold. "Worst DD" is the largest fold's maximum drawdown. Sharpe is the
mean over the folds that traded. "Folds +" counts the profitable folds of six.

| preset | variant | trades | PF | win rate | worst DD | Sharpe | folds + | screen |
|---|---|---|---|---|---|---|---|---|
| dip sniper | base | 7 | 0.86 | 71% | 1.17% | -2.23 | 3 | |
| dip sniper | trend, cap, stops3, dd7, maker | 7 | 0.86 | 71% | 1.17% | -2.23 | 3 | no: 7 trades, the figures equal the base's |
| dip sniper | pair | 0 | none | none | 0% | none | 0 | no: no trade (47 entries refused) |
| momentum hunter | base | 1 | 0.00 | 0% | 0.11% | -14.07 | 0 | |
| momentum hunter | every variant | 0 or 1 | | | | | | no: under 30 trades |
| the scalper preset | base | 1 | none (no loss) | 100% | 0.18% | -1.40 | 1 | |
| the scalper preset | every variant | 0 or 1 | | | | | | no: under 30 trades |
| full scan | base | 110 | 0.959 | 51% | 5.36% | -0.96 | 2 | |
| full scan | trend | 94 | 0.933 | 51% | 5.29% | -1.01 | 2 | no: lower PF (230 entries refused) |
| full scan | pair | 0 | none | none | 0% | none | 0 | no: no trade (807 entries refused) |
| full scan | cap | 110 | 0.959 | 51% | 5.36% | -0.96 | 2 | no: the figures equal the base's (7 stops capped) |
| full scan | stops3 | 108 | 0.956 | 51% | 5.36% | -0.97 | 2 | no: lower PF (14 entries refused) |
| full scan | dd7 | 110 | 0.959 | 51% | 5.36% | -0.96 | 2 | no: the figures equal the base's |
| full scan | maker (bound) | 110 | 1.109 | 52% | 4.46% | -0.43 | 3 | never a candidate |
| eth ma trend | base | 10 | 1.87 | 60% | 16.18% | 1.23 | 3 | |
| eth ma trend | all lessons at once | 10 | 1.87 | 60% | 16.18% | 1.23 | 3 | no: 10 trades, no control acted |
| limit scanner | base | 97 | 0.279 | 26% | 1.22% | -9.44 | 0 | |
| limit scanner | **trend** | **93** | **0.455** | **32%** | **1.14%** | **-6.86** | **0** | **candidate** (2,910 entries refused) |
| limit scanner | pair | 9 | 0.737 | 44% | 0.93% | -2.20 | 1 | no: 9 trades (6,916 entries refused) |
| limit scanner | cap | 95 | 0.238 | 26% | 2.56% | -9.69 | 0 | no: lower PF, higher DD (1,491 stops capped) |
| limit scanner | stops3 | 97 | 0.279 | 26% | 1.22% | -9.44 | 0 | no: the figures equal the base's |
| limit scanner | dd7 | 97 | 0.279 | 26% | 1.22% | -9.44 | 0 | no: the figures equal the base's |

The pair rule refused every house entry because the three majors stayed below their closes of 120
days earlier throughout. That is a reading of the data, not a fault in the control.

**One candidate goes forward: the limit scanner with `--trend-4h`.**

## The out-of-sample stage (fixed here, run once after this seal)

The jobs run once each, on the windows above:
- `oos_dip_base`, `oos_mom_base`, `oos_scalp_base`, `oos_full_base`, `oos_ethma_base` and
  `oos_limit_base`: every carded preset's baseline;
- `oos_limit_trend`: the candidate;
- `oos_full_maker`: the cost bound, reported only.

**Acceptance rule for the candidate.** All four must hold:
1. The candidate has 30 or more pooled out-of-sample trades.
2. Its pooled out-of-sample profit factor (the runner's `pooled.pf`) is no lower than the
   baseline's. An unreadable profit factor fails.
3. Its worst out-of-sample fold maximum drawdown is no higher than the baseline's.
4. It is strictly better on 2 or 3.

If any of these fails, the limit scanner keeps its configuration. Every preset without a candidate
keeps its configuration. Its out-of-sample baseline is reported, not judged.

Each out-of-sample run is reported with the same columns as the in-sample table: pooled trades,
profit factor and win rate, worst-fold maximum drawdown, mean Sharpe over the folds that traded,
profitable folds, and the sum of the fold returns. All are percent and ratio only.

**What acceptance changes.**
- The limit scanner preset records the 4h trend filter.
- Every surface that runs or describes the rule (its card, the Lab's reproduction, `/limitscan`)
  applies the filter or says it does not.
- Its card is re-run with the filter over its own window.

**What happens either way.**
- Every card is regenerated with its walk-forward folds measured: six folds from the first bar of
  the card's own window, at the card's own settings. This replaces "Folds unmeasured".
- Follow offers stay driven by each card's own metrics, under the existing rules.
- No figure is edited by hand.

**After the out-of-sample stage, for reporting only.** The card shows "Breaker tripped 41 times".
To see whether tighter filters cut that, the limit scanner's card window (its whole snapshot) is
run once for each of base, trend, pair, cap, stops3 and dd7, and the trip counts are reported.
These runs read the out-of-sample months, which is why they come after.
