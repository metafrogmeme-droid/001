#!/usr/bin/env python3
"""The agent presets against the trade record's lessons, as sealed: judge the candidate.

Design and rule: docs/research/prereg/preset_revision_2026-12/PREREGISTRATION.md. The runs
are the commands in its ``runs/commands.txt``. Every figure in its ``result.json`` and in
the generated tables of its ``REPORT.md`` is read here from ``runs/``; none is typed, and
tests/test_preset_revision_study.py fails when either differs from what the runs say.

    python3 scripts/preset_revision_study.py           # print the report's tables
    python3 scripts/preset_revision_study.py --write   # write result.json and those tables
"""
from __future__ import annotations

import argparse
import hashlib
import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parent.parent
STUDY = ROOT / "docs/research/prereg/preset_revision_2026-12"

#: condition 1 of the sealed rule: pooled out-of-sample trades
MIN_TRADES = 30

#: (label, run, sets a counted lesson control): every carded preset's
#: out-of-sample baseline, the one candidate, and the cost bound
OOS_RUNS: tuple[tuple[str, str, bool], ...] = (
    ("dip sniper", "oos_dip_base", False),
    ("momentum hunter", "oos_mom_base", False),
    ("the scalper preset", "oos_scalp_base", False),
    ("full scan", "oos_full_base", False),
    ("full scan, maker entries (a bound, never adopted)", "oos_full_maker", False),
    ("eth ma trend", "oos_ethma_base", False),
    ("limit scanner", "oos_limit_base", False),
    ("limit scanner with the 4h trend (the candidate)", "oos_limit_trend", True),
)
CANDIDATE, BASELINE = "oos_limit_trend", "oos_limit_base"

#: the limit scanner's card window, once per variant, after the out-of-sample stage
CARD_RUNS: tuple[tuple[str, str, bool], ...] = (
    ("as it was (the committed card)", "card_limit_base", False),
    ("4h trend", "card_limit_trend", True),
    ("pairs up over 120 days", "card_limit_pair", True),
    ("stop capped at min(3 ATR, 8%)", "card_limit_cap", True),
    ("three stops a day", "card_limit_stops3", True),
    ("7% drawdown halt", "card_limit_dd7", False),
)

#: the engine's count names (bot/backtest/engine.py: _lesson_refusal, _apply_stop_cap)
CONTROL_WORDS = {
    "trend_4h": "entries refused by the 4h trend",
    "pair_trend_days": "entries refused by the 120-day rule",
    "stops_per_day": "entries refused by the day's stop count",
    "stop_capped": "stops capped",
}

BLOCK_START = ("<!-- preset-revision:start. Generated from runs/ by "
               "python3 scripts/preset_revision_study.py --write; "
               "tests/test_preset_revision_study.py fails when it differs -->")
BLOCK_END = "<!-- preset-revision:end -->"


def _num(x: Any) -> Optional[float]:
    """A finite number, else None. A bool is not a number here."""
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    v = float(x)
    return v if v == v and abs(v) != float("inf") else None


def _count(x: Any) -> Optional[int]:
    return x if isinstance(x, int) and not isinstance(x, bool) else None


def _controls(items: Iterable[Any]) -> dict[str, int]:
    """Each lesson control's count, summed. A count that is not an integer
    raises: a corrupt run is not a run where nothing acted."""
    out: dict[str, int] = {}
    for d in items:
        if d is None:
            continue
        for k, v in dict(d).items():
            n = _count(v)
            if n is None:
                raise ValueError(f"lesson control {k!r} has no count: {v!r}")
            out[k] = out.get(k, 0) + n
    return out


def walk_forward(run: dict) -> dict:
    """One walk-forward run as the sealed tables read it: pooled trades, profit
    factor and win rate; the worst fold's maximum drawdown; the mean Sharpe over
    the folds that traded; the profitable and traded folds; the sum of the fold
    returns; and how often each lesson control acted. A figure that cannot be
    read is None, never zero."""
    folds = run.get("folds")
    if not isinstance(folds, list) or not folds:
        raise ValueError("a walk-forward run with no folds")
    pooled = run.get("pooled") if isinstance(run.get("pooled"), dict) else {}
    counts = [_count(f.get("trades")) for f in folds]
    traded = [f for f, n in zip(folds, counts) if n is not None and n > 0]
    dds = [_num(f.get("max_dd_pct")) for f in folds]
    sharpes = [_num(f.get("sharpe")) for f in traded]
    rets = [_num(f.get("return_pct")) for f in folds]
    dd_read = [x for x in dds if x is not None]
    sharpe_read = [x for x in sharpes if x is not None]
    ret_read = [x for x in rets if x is not None]
    return {
        "trades": _count(pooled.get("trades")),
        "profit_factor": _num(pooled.get("pf")),
        "win_rate": _num(pooled.get("win_rate")),
        "worst_fold_dd_pct": max(dd_read) if len(dd_read) == len(dds) else None,
        "mean_sharpe_traded": (sum(sharpe_read) / len(sharpe_read)
                               if sharpe_read and len(sharpe_read) == len(sharpes) else None),
        "profitable_folds": _count(run.get("profitable_folds")),
        "folds_run": _count(run.get("folds_run")),
        "folds_traded": len(traded) if None not in counts else None,
        "sum_fold_return_pct": sum(ret_read) if len(ret_read) == len(rets) else None,
        "controls": _controls(f.get("lesson_controls") for f in folds),
    }


def single(run: dict) -> dict:
    """One run over a whole window, as a card reads it. A run with no trade
    has no profit factor, win rate or Sharpe, whatever the runner stored."""
    trades = _count(run.get("total_trades"))
    return {
        "trades": trades,
        "profit_factor": None if trades == 0 else _num(run.get("profit_factor")),
        "win_rate": None if trades == 0 else _num(run.get("win_rate")),
        "max_dd_pct": _num(run.get("max_drawdown_pct")),
        "sharpe": None if trades == 0 else _num(run.get("sharpe_ratio")),
        "return_pct": _num(run.get("total_return_pct")),
        "breaker_trips": _count(run.get("breaker_trips")),
        "controls": _controls([run.get("lesson_controls")]),
    }


def accept(candidate: dict, baseline: dict) -> dict:
    """The sealed acceptance rule. All four must hold: 30 or more pooled
    trades; a pooled profit factor no lower than the baseline's; a worst-fold
    maximum drawdown no higher; and strictly better on one of the two. An
    unreadable figure on either side fails its condition."""
    n = _count(candidate.get("trades"))
    pf_c, pf_b = _num(candidate.get("profit_factor")), _num(baseline.get("profit_factor"))
    dd_c, dd_b = _num(candidate.get("worst_fold_dd_pct")), _num(baseline.get("worst_fold_dd_pct"))
    trades_ok = n is not None and n >= MIN_TRADES
    pf_ok = pf_c is not None and pf_b is not None and pf_c >= pf_b
    dd_ok = dd_c is not None and dd_b is not None and dd_c <= dd_b
    better = ((pf_c is not None and pf_b is not None and pf_c > pf_b)
              or (dd_c is not None and dd_b is not None and dd_c < dd_b))
    return {"trades_30": trades_ok, "pf_no_lower": pf_ok, "dd_no_higher": dd_ok,
            "strictly_better": better, "accepted": trades_ok and pf_ok and dd_ok and better}


def _read(study: Path, name: str) -> dict:
    return json.loads((study / "runs" / f"{name}.json").read_text(encoding="utf-8"))


def result(study: Path = STUDY) -> dict:
    oos: dict[str, dict] = {}
    for label, name, _ in OOS_RUNS:
        run = _read(study, name)
        oos[name] = {"label": label, **walk_forward(run), "code_sha": run.get("code_sha"),
                     "data_source": run.get("data_source"), "wf_start": run.get("wf_start")}
    cards: dict[str, dict] = {}
    for label, name, _ in CARD_RUNS:
        run = _read(study, name)
        cards[name] = {"label": label, **single(run), "data_source": run.get("data_source")}
    return {
        "prereg_sha256": hashlib.sha256((study / "PREREGISTRATION.md").read_bytes()).hexdigest(),
        "out_of_sample": oos,
        "candidate": {"run": CANDIDATE, "baseline": BASELINE,
                      **accept(oos[CANDIDATE], oos[BASELINE])},
        "card_window": cards,
    }


# ── the report's tables ──────────────────────────────────────────────────────

def _absent(trades: Optional[int]) -> str:
    return "none (no trade)" if trades == 0 else "unreadable"


def _pf(trades: Optional[int], pf: Optional[float], places: int = 3) -> str:
    if trades == 0:
        return _absent(trades)
    return "unreadable" if pf is None else f"{pf:.{places}f}"


def _win(trades: Optional[int], w: Optional[float]) -> str:
    if trades == 0:
        return _absent(trades)
    return "unreadable" if w is None else f"{w * 100:.1f}%"


def _sharpe(traded: Optional[int], s: Optional[float]) -> str:
    if s is None:
        return _absent(traded)
    return f"{s:.2f}"


def _pct(x: Optional[float], signed: bool = False) -> str:
    if x is None:
        return "unreadable"
    return f"{x:+.2f}%" if signed else f"{x:.2f}%"


def _n(x: Optional[int]) -> str:
    return "unreadable" if x is None else f"{x:,}"


def _controls_text(controls: dict[str, int], controlled: bool) -> str:
    if not controls:
        return "none acted" if controlled else ""
    return "; ".join(f"{n:,} {CONTROL_WORDS.get(k, k)}" for k, n in sorted(controls.items()))


def _yes(ok: bool) -> str:
    return "yes" if ok else "**no**"


OOS_HEADER = ("| preset | trades | PF | win rate | worst-fold DD | Sharpe | profitable folds "
              "| folds traded | sum of fold returns | lesson controls |")
OOS_RULE = "|---|---|---|---|---|---|---|---|---|---|"


def oos_line(label: str, s: dict, controlled: bool = False) -> str:
    return (f"| {label} | {_n(s['trades'])} | {_pf(s['trades'], s['profit_factor'])} "
            f"| {_win(s['trades'], s['win_rate'])} | {_pct(s['worst_fold_dd_pct'])} "
            f"| {_sharpe(s['folds_traded'], s['mean_sharpe_traded'])} "
            f"| {_n(s['profitable_folds'])} of {_n(s['folds_run'])} | {_n(s['folds_traded'])} "
            f"| {_pct(s['sum_fold_return_pct'], signed=True)} "
            f"| {_controls_text(s['controls'], controlled)} |")


CARD_HEADER = ("| variant | trades | PF | win rate | max DD | Sharpe | return | breaker trips "
               "| lesson controls |")
CARD_RULE = "|---|---|---|---|---|---|---|---|---|"


def card_line(label: str, s: dict, controlled: bool = False) -> str:
    # A whole-window run records its profit factor to two places.
    return (f"| {label} | {_n(s['trades'])} | {_pf(s['trades'], s['profit_factor'], 2)} "
            f"| {_win(s['trades'], s['win_rate'])} | {_pct(s['max_dd_pct'])} "
            f"| {_sharpe(s['trades'], s['sharpe'])} | {_pct(s['return_pct'], signed=True)} "
            f"| {_n(s['breaker_trips'])} | {_controls_text(s['controls'], controlled)} |")


def report_block(res: dict) -> str:
    c = res["candidate"]
    oos = res["out_of_sample"]
    cand, base = oos[c["run"]], oos[c["baseline"]]
    verdict = ("**Accepted.** The limit scanner takes the 4h trend filter." if c["accepted"]
               else "**Not accepted.** The limit scanner keeps its configuration.")
    lines = [
        BLOCK_START, "",
        "### The candidate against its baseline, out of sample", "",
        verdict, "",
        "| condition | with the 4h trend | as it was | holds |",
        "|---|---|---|---|",
        f"| 1. pooled trades, {MIN_TRADES} or more | {_n(cand['trades'])} | {_n(base['trades'])} "
        f"| {_yes(c['trades_30'])} |",
        f"| 2. pooled profit factor no lower | {_pf(cand['trades'], cand['profit_factor'])} "
        f"| {_pf(base['trades'], base['profit_factor'])} | {_yes(c['pf_no_lower'])} |",
        f"| 3. worst-fold maximum drawdown no higher | {_pct(cand['worst_fold_dd_pct'])} "
        f"| {_pct(base['worst_fold_dd_pct'])} | {_yes(c['dd_no_higher'])} |",
        f"| 4. strictly better on 2 or 3 | | | {_yes(c['strictly_better'])} |",
        "",
        "### Every carded preset, out of sample", "",
        "Pooled over the folds. The worst-fold DD is the largest fold's maximum drawdown. Sharpe "
        "is the mean over the folds that traded. Only the candidate's row decides anything; every "
        "other row is a baseline, reported and not judged.", "",
        OOS_HEADER, OOS_RULE,
        *(oos_line(oos[name]["label"], oos[name], controlled) for _, name, controlled in OOS_RUNS),
        "",
        "### The limit scanner's card window, for the breaker count", "",
        "One run per variant over the card's own window (the scanner's whole snapshot, 6,000 "
        "bars), at the card's settings. Reported, deciding nothing: these runs read the "
        "out-of-sample months.", "",
        CARD_HEADER, CARD_RULE,
        *(card_line(res["card_window"][name]["label"], res["card_window"][name], controlled)
          for _, name, controlled in CARD_RUNS),
        "",
        BLOCK_END,
    ]
    return "\n".join(lines)


def write(study: Path = STUDY) -> dict:
    """Write result.json and replace the generated block in REPORT.md. The
    report must already hold both markers."""
    res = result(study)
    (study / "result.json").write_text(json.dumps(res, indent=1, sort_keys=True) + "\n",
                                       encoding="utf-8")
    report = study / "REPORT.md"
    text = report.read_text(encoding="utf-8")
    start = text.index(BLOCK_START)
    end = text.index(BLOCK_END, start) + len(BLOCK_END)
    report.write_text(text[:start] + report_block(res) + text[end:], encoding="utf-8")
    return res


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--write", action="store_true",
                    help="write result.json and REPORT.md's generated tables")
    args = ap.parse_args(argv)
    res = write() if args.write else result()
    print(report_block(res))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
