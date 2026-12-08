"""scripts/preset_revision_study.py: the sealed acceptance rule of
docs/research/prereg/preset_revision_2026-12, both arms, and the report's
figures read from the study's own runs rather than typed."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
STUDY = ROOT / "docs/research/prereg/preset_revision_2026-12"


def _load(name):
    """A script as a module, registered before it runs: a dataclass in it
    looks its module up while it is being defined."""
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def study():
    return _load("preset_revision_study")


def _row(trades=123, pf=0.9, dd=1.0):
    return {"trades": trades, "profit_factor": pf, "worst_fold_dd_pct": dd}


# ── the sealed rule ──────────────────────────────────────────────────────────

class TestTheAcceptanceRule:
    def test_better_on_both_is_accepted(self, study):
        v = study.accept(_row(pf=0.9, dd=1.0), _row(pf=0.7, dd=2.0))
        assert v == {"trades_30": True, "pf_no_lower": True, "dd_no_higher": True,
                     "strictly_better": True, "accepted": True}

    def test_better_on_one_and_equal_on_the_other_is_accepted(self, study):
        assert study.accept(_row(pf=0.7, dd=1.0), _row(pf=0.7, dd=2.0))["accepted"] is True
        assert study.accept(_row(pf=0.9, dd=2.0), _row(pf=0.7, dd=2.0))["accepted"] is True

    def test_equal_on_both_is_not_strictly_better(self, study):
        v = study.accept(_row(pf=0.7, dd=2.0), _row(pf=0.7, dd=2.0))
        assert v["pf_no_lower"] and v["dd_no_higher"]
        assert v["strictly_better"] is False and v["accepted"] is False

    def test_a_lower_profit_factor_fails_even_with_a_lower_drawdown(self, study):
        v = study.accept(_row(pf=0.69, dd=0.5), _row(pf=0.7, dd=2.0))
        assert v["pf_no_lower"] is False and v["strictly_better"] is True
        assert v["accepted"] is False

    def test_a_higher_drawdown_fails_even_with_a_higher_profit_factor(self, study):
        v = study.accept(_row(pf=2.0, dd=2.01), _row(pf=0.7, dd=2.0))
        assert v["dd_no_higher"] is False and v["strictly_better"] is True
        assert v["accepted"] is False

    def test_thirty_trades_is_enough_and_twenty_nine_is_not(self, study):
        assert study.MIN_TRADES == 30
        assert study.accept(_row(trades=30), _row(pf=0.7, dd=2.0))["accepted"] is True
        v = study.accept(_row(trades=29), _row(pf=0.7, dd=2.0))
        assert v["trades_30"] is False and v["accepted"] is False

    def test_an_unreadable_trade_count_fails(self, study):
        for n in (None, True, 30.0):
            assert study.accept(_row(trades=n), _row(pf=0.7, dd=2.0))["trades_30"] is False, n

    def test_an_unreadable_profit_factor_fails_on_either_side(self, study):
        for cand, base in ((None, 0.7), (0.9, None), (None, None)):
            v = study.accept(_row(pf=cand), _row(pf=base, dd=2.0))
            assert v["pf_no_lower"] is False and v["accepted"] is False, (cand, base)

    def test_an_unreadable_drawdown_fails_on_either_side(self, study):
        for cand, base in ((None, 2.0), (1.0, None)):
            v = study.accept(_row(dd=cand), _row(pf=0.7, dd=base))
            assert v["dd_no_higher"] is False and v["accepted"] is False, (cand, base)


# ── one run, summarised ──────────────────────────────────────────────────────

def _fold(trades, ret, dd, sharpe, controls=None):
    return {"trades": trades, "return_pct": ret, "max_dd_pct": dd, "sharpe": sharpe,
            "lesson_controls": controls or {}}


def _run(folds, pooled=None):
    return {"folds": folds, "folds_run": len(folds),
            "profitable_folds": sum(1 for f in folds
                                    if isinstance(f["return_pct"], float) and f["return_pct"] > 0),
            "pooled": pooled or {"trades": sum(f["trades"] for f in folds), "pf": 0.8,
                                 "win_rate": 0.4}}


class TestAWalkForwardSummary:
    def test_the_worst_fold_and_the_sharpe_of_the_folds_that_traded(self, study):
        s = study.walk_forward(_run([
            _fold(10, -1.0, 2.5, -4.0, {"trend_4h": 7}),
            _fold(0, 0.0, 0.0, 0.0),
            _fold(20, 2.0, 1.0, 2.0, {"trend_4h": 3, "stop_capped": 1}),
        ]))
        assert s["worst_fold_dd_pct"] == 2.5
        assert s["mean_sharpe_traded"] == -1.0, "the untraded fold's 0.0 is not a Sharpe"
        assert s["folds_traded"] == 2 and s["folds_run"] == 3 and s["profitable_folds"] == 1
        assert s["sum_fold_return_pct"] == 1.0
        assert s["controls"] == {"trend_4h": 10, "stop_capped": 1}
        assert (s["trades"], s["profit_factor"], s["win_rate"]) == (30, 0.8, 0.4)

    def test_a_fold_whose_drawdown_is_unreadable_leaves_the_worst_unreadable(self, study):
        s = study.walk_forward(_run([_fold(10, -1.0, None, -4.0), _fold(5, 1.0, 1.0, 1.0)]))
        assert s["worst_fold_dd_pct"] is None

    def test_a_traded_fold_whose_sharpe_is_unreadable_leaves_the_mean_unreadable(self, study):
        s = study.walk_forward(_run([_fold(10, -1.0, 1.0, None), _fold(5, 1.0, 1.0, 1.0)]))
        assert s["mean_sharpe_traded"] is None

    def test_a_run_with_no_trade_has_no_profit_factor_and_says_so(self, study):
        s = study.walk_forward(_run([_fold(0, 0.0, 0.0, 0.0)] * 4,
                                    pooled={"trades": 0, "pf": None, "win_rate": None}))
        assert s["profit_factor"] is None and s["mean_sharpe_traded"] is None
        assert s["folds_traded"] == 0
        line = study.oos_line("a preset", s)
        assert "none (no trade)" in line
        assert "0.000" not in line

    def test_the_same_absence_with_trades_reads_unreadable(self, study):
        s = study.walk_forward(_run([_fold(10, -1.0, 1.0, -2.0)],
                                    pooled={"trades": 10, "pf": None, "win_rate": 0.3}))
        assert "| unreadable |" in study.oos_line("a preset", s)

    def test_a_run_with_no_folds_is_refused(self, study):
        with pytest.raises(ValueError):
            study.walk_forward({"folds": [], "pooled": {}})

    def test_a_control_count_that_is_not_a_count_is_refused_not_zero(self, study):
        with pytest.raises(ValueError):
            study.walk_forward(_run([_fold(10, -1.0, 1.0, -2.0, {"trend_4h": None})]))


class TestAWholeWindowRun:
    RUN = {"total_trades": 0, "profit_factor": 0.0, "win_rate": 0.0, "sharpe_ratio": 0.0,
           "max_drawdown_pct": 0.0, "total_return_pct": 0.0, "breaker_trips": 0}

    def test_no_trade_has_no_profit_factor_win_rate_or_sharpe_whatever_was_stored(self, study):
        s = study.single(self.RUN)
        assert (s["profit_factor"], s["win_rate"], s["sharpe"]) == (None, None, None)
        assert (s["max_dd_pct"], s["return_pct"], s["breaker_trips"]) == (0.0, 0.0, 0)
        line = study.card_line("a variant", s)
        assert line.count("none (no trade)") == 3 and "0.00 |" not in line

    def test_a_run_that_traded_keeps_what_it_stored(self, study):
        s = study.single({**self.RUN, "total_trades": 5, "profit_factor": 0.5, "win_rate": 0.4,
                          "sharpe_ratio": -1.5, "lesson_controls": {"stop_capped": 2}})
        assert (s["profit_factor"], s["win_rate"], s["sharpe"]) == (0.5, 0.4, -1.5)
        assert s["controls"] == {"stop_capped": 2}
        assert study.card_line("a variant", s, True).endswith("| 2 stops capped |")


# ── the recorded study ───────────────────────────────────────────────────────

class TestTheRecordedStudy:
    def test_the_candidate_is_the_sealed_one_against_its_baseline(self, study):
        res = study.result()
        assert res["candidate"]["run"] == "oos_limit_trend"
        assert res["candidate"]["baseline"] == "oos_limit_base"

    def test_result_json_is_what_the_runs_say(self, study):
        stored = json.loads((STUDY / "result.json").read_text(encoding="utf-8"))
        assert stored == study.result(), (
            "result.json is not what runs/ derives: run "
            "python3 scripts/preset_revision_study.py --write")

    def test_the_report_s_tables_are_what_the_runs_say(self, study):
        text = (STUDY / "REPORT.md").read_text(encoding="utf-8")
        start = text.index(study.BLOCK_START)
        end = text.index(study.BLOCK_END, start) + len(study.BLOCK_END)
        assert text[start:end] == study.report_block(study.result()), (
            "REPORT.md's tables are not what runs/ derives: run "
            "python3 scripts/preset_revision_study.py --write")

    def test_the_report_names_the_pre_registration_it_was_judged_under(self, study):
        digest = hashlib.sha256((STUDY / "PREREGISTRATION.md").read_bytes()).hexdigest()
        assert study.result()["prereg_sha256"] == digest
        sidecar = (STUDY / "PREREGISTRATION.sha256").read_text(encoding="utf-8").split()[0]
        assert digest == sidecar, "the pre-registration changed after its seal"

    def test_no_dollar_figure_is_in_the_result(self, study):
        forbidden = _load("verify_evidence").FORBIDDEN_KEYS

        def keys(obj):
            if isinstance(obj, dict):
                for k, v in obj.items():
                    yield k
                    yield from keys(v)
            elif isinstance(obj, list):
                for v in obj:
                    yield from keys(v)
        found = set(keys(study.result()))
        assert "profit_factor" in found, "the walk reached the figures"
        assert not found & set(forbidden)
        assert not [k for k in found if k.endswith("_usd")]
