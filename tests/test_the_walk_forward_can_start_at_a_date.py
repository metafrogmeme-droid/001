"""A portfolio walk-forward can be split by date, so the in-sample and the
out-of-sample measurement are two runs of the same command.

The preset revision (docs/research/prereg/preset_revision_2026-12) explores on
the bars before a date and tests once on the bars after it. `--until` cuts the
loaded frozen bars at a date. `--wf-start` starts the first out-of-sample fold
at the first bar at or after a date, and leaves every earlier bar as indicator
warmup and fold history. Without either flag nothing changes: the warmup is
still the first 40% of the timeline.

Driven through the real `portfolio_walk_forward` and the real runner. Only the
fold's backtest run is replaced, by a recorder that returns a real, empty
result, so each test reads which bars each fold was handed.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import pytest

import bot.backtest.runner as runner
from bot.backtest import portfolio_engine as pe
from bot.backtest import snapshot as snap
from bot.backtest.models import BacktestBar, BacktestConfig, BacktestResult

SYM = "AAA/USDT:USDT"
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
N = 1000
LOOKBACK = BacktestConfig(symbol=SYM).lookback_size


def _t(i: int) -> datetime:
    return T0 + timedelta(hours=i)


def _bars(n: int = N) -> list[BacktestBar]:
    return [BacktestBar(timestamp=_t(i), open=1, high=1, low=1, close=1, volume=1, symbol=SYM)
            for i in range(n)]


def _empty_result() -> BacktestResult:
    """A real result with every required field at zero: a hand-written
    stand-in forgets the next attribute the walk-forward reads."""
    return BacktestResult(**{
        name: ("" if field.annotation is str else 0)
        for name, field in BacktestResult.model_fields.items() if field.is_required()})


@pytest.fixture
def handed(monkeypatch):
    """Each fold's (first bar, last bar, fold history), in run order."""
    seen: list[tuple] = []

    async def _record(self, data, context=None):
        seen.append((data[SYM][0].timestamp, data[SYM][-1].timestamp, context))
        return _empty_result()
    monkeypatch.setattr(pe.PortfolioBacktester, "run", _record)
    return seen


def _walk(n_folds: int, fold_history_bars: int = 0, **kw) -> list[dict]:
    cfg = BacktestConfig(symbol=SYM, fold_history_bars=fold_history_bars)
    return asyncio.run(pe.portfolio_walk_forward({SYM: _bars()}, cfg, n_folds=n_folds, **kw))


def _starts(folds: list[dict]) -> list[str]:
    return [f["oos_start"] for f in folds]


# ── portfolio_walk_forward(oos_from=...) ──────────────────────────────────

def test_without_a_date_the_warmup_is_still_the_first_forty_percent(handed):
    assert _starts(_walk(3)) == [str(_t(i)) for i in (400, 600, 800)]


def test_the_first_fold_starts_at_the_bar_on_the_date(handed):
    folds = _walk(4, oos_from=_t(600))
    assert _starts(folds) == [str(_t(i)) for i in (600, 700, 800, 900)]
    assert folds[-1]["oos_end"] == str(_t(N - 1))


def test_a_date_between_bars_starts_at_the_next_bar(handed):
    folds = _walk(4, oos_from=_t(600) + timedelta(minutes=30))
    assert _starts(folds) == [str(_t(i)) for i in (601, 700, 799, 898)]
    assert folds[-1]["oos_end"] == str(_t(N - 1))


def test_each_fold_gets_its_lookback_and_the_earlier_bars_as_history(handed):
    _walk(4, fold_history_bars=150, oos_from=_t(600))
    first, last, context = handed[0]
    # The engine skips `lookback_size` bars as indicator warmup, so the fold's
    # data starts that many bars before the date and trading starts on it.
    assert (first, last) == (_t(600 - LOOKBACK), _t(699))
    history = context[SYM]
    assert len(history) == 150
    assert (history[0].timestamp, history[-1].timestamp) == (
        _t(600 - LOOKBACK - 150), _t(600 - LOOKBACK - 1))


def test_a_date_on_the_last_bar_runs_one_fold_of_that_bar(handed):
    folds = _walk(1, oos_from=_t(N - 1))
    assert [(f["oos_start"], f["oos_end"]) for f in folds] == [(str(_t(N - 1)), str(_t(N - 1)))]


def test_a_date_past_the_last_bar_runs_no_fold(handed):
    assert _walk(4, oos_from=_t(N)) == []
    assert handed == []


def test_only_the_folds_that_fit_after_the_date_are_run(handed):
    """Two bars left and four folds asked: the two that fit run, and no fold
    reads past the end of the timeline."""
    assert _starts(_walk(4, oos_from=_t(N - 2))) == [str(_t(N - 2)), str(_t(N - 1))]


# ── the runner: --until and --wf-start ────────────────────────────────────

def _parse(*argv: str):
    return runner.build_parser().parse_args(list(argv))


@pytest.fixture
def frozen(monkeypatch):
    """A frozen dataset of one symbol with N hourly bars."""
    monkeypatch.setattr(snap, "load_manifest_multi", lambda d: {"dataset_hash": "a" * 64})
    monkeypatch.setattr(snap, "load_symbol_multi", lambda d, s, m: _bars())


def _run_and_read(tmp_path, *argv: str) -> dict:
    out = tmp_path / "wf.json"
    args = _parse("--dataset", "ds", "--symbols", SYM, "-o", str(out), *argv)
    asyncio.run(runner._run_portfolio(args))
    return json.loads(out.read_text(encoding="utf-8"))


def test_wf_start_reaches_the_walk_forward_and_the_record_says_so(frozen, handed, tmp_path):
    saved = _run_and_read(tmp_path, "--walk-forward", "4", "--wf-start", _t(600).isoformat())
    assert _starts(saved["folds"]) == [str(_t(i)) for i in (600, 700, 800, 900)]
    assert (saved["wf_start"], saved["until"]) == (_t(600).isoformat(), None)


def test_until_cuts_the_frozen_bars_before_the_walk_forward_reads_them(frozen, handed, tmp_path):
    saved = _run_and_read(tmp_path, "--walk-forward", "2", "--until", _t(500).isoformat())
    # 500 bars left: the 40% warmup is 200, and two folds of 150 end at bar 499.
    assert _starts(saved["folds"]) == [str(_t(200)), str(_t(350))]
    assert saved["folds"][-1]["oos_end"] == str(_t(499))
    assert (saved["until"], saved["wf_start"]) == (_t(500).isoformat(), None)


def test_a_run_without_the_flags_records_neither(frozen, handed, tmp_path):
    saved = _run_and_read(tmp_path, "--walk-forward", "3")
    assert _starts(saved["folds"]) == [str(_t(i)) for i in (400, 600, 800)]
    assert (saved["until"], saved["wf_start"]) == (None, None)


def test_until_drops_the_bar_at_the_cut():
    kept = runner._tail_bars(_bars(), _parse("--until", _t(600).isoformat()))
    assert (len(kept), kept[-1].timestamp) == (600, _t(599))


def test_until_applies_before_last_bars():
    kept = runner._tail_bars(_bars(), _parse("--until", _t(600).isoformat(), "--last-bars", "100"))
    assert (len(kept), kept[0].timestamp, kept[-1].timestamp) == (100, _t(500), _t(599))


@pytest.fixture
def local_zone_is_not_utc():
    """A local zone nine hours east of UTC, so reading a time with no offset
    as local time gives a different instant from reading it as UTC."""
    old = os.environ.get("TZ")
    os.environ["TZ"] = "JST-9"
    time.tzset()
    try:
        assert time.localtime(0).tm_hour == 9
        yield
    finally:
        if old is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old
        time.tzset()


@pytest.mark.parametrize("text, want", [
    ("2026-07-01", datetime(2026, 7, 1, tzinfo=timezone.utc)),
    ("2026-07-04T15:00:00", datetime(2026, 7, 4, 15, tzinfo=timezone.utc)),
    ("2026-07-04T17:00:00+02:00", datetime(2026, 7, 4, 15, tzinfo=timezone.utc)),
    ("2026-07-04T15:00:00Z", datetime(2026, 7, 4, 15, tzinfo=timezone.utc)),
])
def test_a_date_is_read_as_utc(local_zone_is_not_utc, text, want):
    for flag, dest in (("--until", "until"), ("--wf-start", "wf_start")):
        got = getattr(_parse(flag, text), dest)
        assert got == want and got.utcoffset() == timedelta(0)


@pytest.mark.parametrize("text", ["July", "2026-13-01", "", "nan"])
def test_a_date_that_does_not_parse_is_refused(capsys, text):
    for flag in ("--until", "--wf-start"):
        with pytest.raises(SystemExit):
            _parse(flag, text)
        # Refused by the date check, not as an unknown flag.
        assert "is not an ISO 8601 date or time" in capsys.readouterr().err


def _main(monkeypatch, *argv: str):
    """Run `main()`, recording whether it reached the portfolio run."""
    ran: list = []

    async def _record(args):
        ran.append(args)
    monkeypatch.setattr(runner, "_run_portfolio", _record)
    monkeypatch.setattr(sys, "argv", ["runner", *argv])
    try:
        runner.main()
    except SystemExit as exc:
        return len(ran), exc.code
    return len(ran), None


def test_wf_start_without_a_walk_forward_is_refused(monkeypatch, capsys):
    base = ("--dataset", "ds", "--symbols", SYM, "--wf-start", "2026-07-01")
    assert _main(monkeypatch, *base) == (0, 2)
    assert "--walk-forward" in capsys.readouterr().out
    assert _main(monkeypatch, *base, "--walk-forward", "2") == (1, None)


@pytest.mark.parametrize("flag", ["--until", "--wf-start"])
def test_a_date_without_a_frozen_dataset_is_refused(monkeypatch, capsys, flag):
    """A live fetch never reads the cut, so the flag would claim a split the
    run did not make."""
    base = ("--symbols", SYM, "--walk-forward", "2", flag, "2026-07-01")
    assert _main(monkeypatch, *base) == (0, 2)
    assert "--dataset" in capsys.readouterr().out
    assert _main(monkeypatch, *base, "--dataset", "ds") == (1, None)


def test_a_first_fold_at_or_after_the_cut_is_refused(monkeypatch):
    base = ("--dataset", "ds", "--symbols", SYM, "--walk-forward", "2", "--until", "2026-07-01")
    assert _main(monkeypatch, *base, "--wf-start", "2026-07-01") == (0, 2)
    assert _main(monkeypatch, *base, "--wf-start", "2026-06-30T23:00:00") == (1, None)
