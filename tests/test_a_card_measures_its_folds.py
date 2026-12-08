"""A card's "Folds" line is measured on the card's own window.

Every card printed "Folds unmeasured": the generator ran one backtest per
preset and never a walk-forward. It now runs a 6-fold walk-forward whose
folds tile the card's own window. `--wf-start` is set to the window's first
bar, and each fold gets the benchmark method's fold history from the bars
before it. The card records how many folds ran, how many were profitable and
how many took a trade, so a fold that never traded is not read as a losing
one. A walk-forward the runner did not run as asked is refused, not
recorded.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

import pytest

import scripts.gen_agent_scorecards as gen
from bot.backtest import snapshot as snap
from bot.backtest.models import BacktestBar
from bot.core import strategy_catalog as sc
from bot.skills.skill_registry import RunStrategySkill

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
START = T0 + timedelta(hours=400)


def _wf(**over) -> dict:
    """A runner walk-forward JSON, as `_run_portfolio` writes it."""
    folds = [{"fold": k, "trades": t, "return_pct": r}
             for k, (t, r) in enumerate([(5, 1.2), (0, 0.0), (3, -0.4),
                                         (0, 0.0), (2, 0.3), (0, 0.0)])]
    base = {"mode": "portfolio_walk_forward", "folds_requested": 6, "folds_run": 6,
            "profitable_folds": 2, "wf_start": START.isoformat(), "until": None,
            "fold_history_bars": gen.CARD_FOLD_HISTORY_BARS, "folds": folds}
    base.update(over)
    return base


# ── the block the card records ────────────────────────────────────────────

def test_the_block_counts_folds_run_profitable_and_traded():
    assert gen.folds_block(_wf(), requested=6, wf_start=START) == {
        "requested": 6, "run": 6, "profitable": 2, "traded": 3,
        "wf_start": START.isoformat(),
        "fold_history_bars": gen.CARD_FOLD_HISTORY_BARS,
    }


def test_a_fold_the_runner_skipped_is_not_counted_as_run():
    wf = _wf(folds_run=5, folds=_wf()["folds"][:5])
    block = gen.folds_block(wf, requested=6, wf_start=START)
    assert (block["requested"], block["run"], block["traded"]) == (6, 5, 3)


@pytest.mark.parametrize("over", [
    {"mode": "portfolio"},
    {"folds_requested": 4},
    {"wf_start": None},
    {"wf_start": (START + timedelta(hours=1)).isoformat()},
    {"fold_history_bars": 0},
    {"folds_run": None},
    {"folds_run": 6.0},
    {"profitable_folds": True},
    {"profitable_folds": 7},
    {"profitable_folds": 4},     # more profitable folds than folds that traded
    {"folds_run": 5},
])
def test_a_walk_forward_not_run_as_asked_is_refused(over):
    with pytest.raises(ValueError):
        gen.folds_block(_wf(**over), requested=6, wf_start=START)


@pytest.mark.parametrize("trades", [None, "3", 2.0, True, -1])
def test_a_fold_whose_trade_count_cannot_be_read_is_refused(trades):
    """An unreadable fold is not one that took no trade."""
    wf = _wf()
    wf["folds"][4]["trades"] = trades
    with pytest.raises(ValueError):
        gen.folds_block(wf, requested=6, wf_start=START)


# ── the window and the command ────────────────────────────────────────────

def _bars(sym: str, first: int, n: int) -> list[BacktestBar]:
    return [BacktestBar(timestamp=T0 + timedelta(hours=first + i), open=1, high=1, low=1,
                        close=1, volume=1, symbol=sym) for i in range(n)]


@pytest.fixture
def two_symbols(monkeypatch):
    """A has 1000 bars from T0; B starts 500 hours later with 500 bars."""
    data = {"A/USDT:USDT": _bars("A/USDT:USDT", 0, 1000),
            "B/USDT:USDT": _bars("B/USDT:USDT", 500, 500)}
    monkeypatch.setattr(snap, "load_manifest_multi", lambda d: {"dataset_hash": "a" * 64})
    monkeypatch.setattr(snap, "load_symbol_multi", lambda d, s, m=None: data[s])
    return list(data)


def test_the_window_starts_at_the_first_bar_the_card_reads(two_symbols):
    # The card reads each symbol's newest 600 bars: A from hour 400, and all
    # of B (from hour 500). The window starts at the earlier of the two.
    assert gen.card_window_start("ds", two_symbols, 600) == T0 + timedelta(hours=400)
    assert gen.card_window_start("ds", two_symbols, 300) == T0 + timedelta(hours=700)
    # No bar limit: the whole of the longest symbol.
    assert gen.card_window_start("ds", two_symbols, 0) == T0


def test_the_folds_run_on_the_whole_dataset_from_the_window_start(monkeypatch, tmp_path):
    seen = {}

    def _record(cmd, **kw):
        seen["cmd"] = cmd
        out = cmd[cmd.index("-o") + 1]
        with open(out, "w", encoding="utf-8") as fh:
            json.dump(_wf(), fh)
        return type("P", (), {"returncode": 0})()
    monkeypatch.setattr(gen.subprocess, "run", _record)
    cfg = RunStrategySkill.PRESETS["dip sniper"]
    wf = gen._run_folds("dip sniper", cfg, "benchmark/majors_1h", "BTC/USDT:USDT", START,
                        breaker_reset_bars=24)
    assert wf["folds_run"] == 6
    cmd = seen["cmd"]
    flag = {name: cmd[cmd.index(name) + 1] for name in
            ("--dataset", "--symbols", "--walk-forward", "--fold-history-bars", "--wf-start",
             "--breaker-reset-bars")}
    assert flag == {"--dataset": "benchmark/majors_1h", "--symbols": "BTC/USDT:USDT",
                    "--walk-forward": str(gen.CARD_FOLDS),
                    "--fold-history-bars": str(gen.CARD_FOLD_HISTORY_BARS),
                    "--wf-start": START.isoformat(), "--breaker-reset-bars": "24"}
    # The folds tile the window by date, so the run reads the whole dataset:
    # cutting it to the window would leave the first fold no history.
    assert "--last-bars" not in cmd
    assert {"--honest", "--strict-data"} <= set(cmd)
    for gate in gen._gate_args(cfg):
        assert gate in cmd


def test_the_card_carries_the_block_and_a_card_without_one_has_none():
    runner = {"total_trades": 0, "trade_breakdown": [], "breaker_reset_bars": 24,
              "breaker_trips": 0}
    kw = dict(preset_key="dip sniper", cfg=RunStrategySkill.PRESETS["dip sniper"],
              runner=runner, dataset_name="majors_1h", dataset_hash="a" * 64,
              symbols=["BTC/USDT:USDT"], last_bars=1500, code_sha_value=None,
              recorded_at="2026-12-07T00:00:00+00:00")
    block = gen.folds_block(_wf(), requested=6, wf_start=START)
    assert gen.build_card(**kw, folds=block)["folds"] == block
    assert "folds" not in gen.build_card(**kw)


# ── what the catalogue serves ─────────────────────────────────────────────

def test_the_catalogue_serves_the_traded_count():
    card = {"folds": {"requested": 6, "run": 6, "profitable": 2, "traded": 3}}
    assert sc._folds(card) == {"requested": 6, "run": 6, "profitable": 2, "traded": 3}


@pytest.mark.parametrize("traded", [None, "3", 7, -1, 1, True])
def test_a_traded_count_that_is_not_one_is_left_out(traded):
    """The run and profitable counts still stand: they were read."""
    card = {"folds": {"requested": 6, "run": 6, "profitable": 2, "traded": traded}}
    assert sc._folds(card) == {"requested": 6, "run": 6, "profitable": 2, "traded": None}


# ── the committed cards ──────────────────────────────────────────────────

def _published():
    for key, cfg in RunStrategySkill.PRESETS.items():
        dataset, window, bars = gen.card_window(cfg)
        if gen.publishes_scorecard(cfg) and gen.preset_universe_covered(cfg, window):
            yield key, cfg, dataset, window, bars


def _card(key: str) -> dict:
    path = os.path.join(str(gen._scorecard_dir()), f"{sc._slug(key)}.json")
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def test_every_committed_card_measures_its_folds():
    keys = []
    for key, _cfg, dataset, window, bars in _published():
        folds = _card(key)["folds"]
        assert folds["requested"] == gen.CARD_FOLDS, key
        assert folds["fold_history_bars"] == gen.CARD_FOLD_HISTORY_BARS, key
        assert folds["wf_start"] == gen.card_window_start(dataset, window, bars).isoformat(), key
        assert 0 <= folds["profitable"] <= folds["traded"] <= folds["run"] <= folds["requested"]
        keys.append(key)
    assert keys


# Reruns every published card's walk-forward in a subprocess, one after
# another: the same work as the card rerun beside it, once more.
@pytest.mark.timeout(900)
def test_committed_card_folds_are_the_rerun_of_these_rules():
    for key, cfg, dataset, window, bars in _published():
        card = _card(key)
        start = gen.card_window_start(dataset, window, bars)
        wf = gen._run_folds(key, cfg, dataset, ",".join(window), start,
                            breaker_reset_bars=card["breaker"]["reset_bars"])
        assert gen.folds_block(wf, requested=gen.CARD_FOLDS, wf_start=start) == card["folds"], key
