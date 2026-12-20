"""The scan replay's arithmetic, on a committed fixture and on drawn bars.

`bot/core/scan_replay.py` replays shadow rows on 15m bars under a fill rule
(`bot/core/limit_shadow.py`'s bar-tied specs at 0.30 / 0.25 / 0.15 ATR, and
a wall-clock control). The fixture is CONSTRUCTED
(`tests/scan_replay_fixture.py`): these tests hold the replay to its stated
method. They are not evidence that 0.15 is the better offset in a market.
"""
from __future__ import annotations

import json

import pytest

from bot.core import limit_shadow as ls
from bot.core.bar_expiry import bar_tied_expiry_ts
from bot.core.limit_scanner import ScannerParams
from bot.core.scan_replay import (
    BAR_15M_SEC,
    CLOSED,
    INVALID,
    NO_BARS,
    OPEN,
    UNFILLED,
    atr_4h,
    deadline_ts,
    ledger_counts,
    replay,
    replay_row,
)
from tests import scan_replay_fixture as fx

DOC = json.loads(fx.PATH.read_text(encoding="utf-8"))
ROWS, BARS = DOC["rows"], DOC["bars"]


# ── the fixture is what its builder builds ──────────────────────────────


def test_the_committed_fixture_is_the_one_the_builder_writes():
    assert fx.PATH.read_text(encoding="utf-8") == fx.dumps(fx.build())


def test_the_fixture_says_it_is_constructed():
    assert "CONSTRUCTED" in DOC["about"]
    assert "not re-derived" in DOC["baseline_19dec2026"]["source"]


# ── the reported baseline parses and adds up ────────────────────────────


def test_the_reported_baseline_counts_add_up():
    b = DOC["baseline_19dec2026"]
    assert (b["closed"], b["never_filled"], b["pending"]) == (877, 1123, 300)
    assert b["closed"] + b["never_filled"] + b["pending"] == b["rows"] == 2300
    assert b["tp"] + b["sl"] == b["closed"]
    assert round(100 * b["tp"] / b["closed"], 1) == b["win_rate_pct"] == 20.5
    r = b["replay_15m"]
    assert r["signals_with_bars"] + r["signals_without_bars"] == b["rows"]
    tied = r["bar_tied"]
    assert tied["0.15"]["fill_rate_pct"] > tied["0.25"]["fill_rate_pct"] > tied["0.30"]["fill_rate_pct"]
    assert tied["0.15"]["avg_r"] > tied["0.25"]["avg_r"] > tied["0.30"]["avg_r"]
    for k, v in tied.items():
        assert round(v["avg_r"] * v["closed"], 0) == pytest.approx(v["total_r"], abs=7), k


def test_ledger_counts_reads_a_ledgers_statuses_three_ways():
    got = ledger_counts(ROWS)
    assert got["rows"] == len(ROWS) == 25
    assert (got["closed"], got["never_filled"], got["pending"], got["open"]) == (9, 15, 1, 0)
    assert got["tp"] + got["sl"] == got["closed"] and got["unreadable"] == 0
    assert got["win_rate"] == pytest.approx(3 / 9)
    # A status the ledger does not write is unreadable, not pending.
    odd = ledger_counts([{"status": "closed", "outcome": "tp", "r": 2.0, "gates": ["A"]},
                         {"status": "limbo"}, {}])
    assert odd["closed"] == 1 and odd["unreadable"] == 2 and odd["pending"] == 0
    assert ledger_counts([])["win_rate"] is None and ledger_counts([])["total_r"] is None


def test_a_row_is_in_every_gate_that_refused_it():
    rows = [{"status": "closed", "outcome": "sl", "r": -1.0, "gates": ["A: x", "B: y"]},
            {"status": "closed", "outcome": "tp", "r": 2.0, "gates": ["B: z"]},
            {"status": "closed", "outcome": "tp", "r": None, "gates": ["A"]},   # unread R
            {"status": "never_filled", "r": None, "gates": ["A"]}]
    gates = ledger_counts(rows)["gates"]
    assert gates == {"A": {"n": 1, "mean_r": -1.0}, "B": {"n": 2, "mean_r": 0.5}}


# ── the replay regression: 0.15 against 0.30 on the fixture ─────────────


def _run(spec):
    return replay(ROWS, BARS, spec)


def test_the_015_limit_fills_more_and_makes_more_per_trade_than_the_030():
    near, mid, far = (_run(ls.bar_tied_spec(o)) for o in (0.15, 0.25, 0.30))
    assert near["with_bars"] == mid["with_bars"] == far["with_bars"] == 24
    assert (near["filled"], far["filled"]) == (21, 9)
    assert near["fill_rate"] == pytest.approx(21 / 24)
    assert far["fill_rate"] == pytest.approx(9 / 24)
    assert near["fill_rate"] > mid["fill_rate"] >= far["fill_rate"]
    assert near["avg_r"] > far["avg_r"] > 0
    assert near["total_r"] > mid["total_r"]
    assert near["avg_r"] == pytest.approx(1.1006, abs=1e-3)
    assert far["avg_r"] == pytest.approx(0.1904, abs=1e-3)
    # A nearer limit fills everything a further one does.
    assert near["filled"] >= mid["filled"] >= far["filled"]


def test_resting_to_the_bar_close_fills_what_the_wall_clock_misses():
    tied, clock = _run(ls.bar_tied_spec(0.15)), _run(ls.wall_clock_spec(0.15))
    assert tied["filled"] - clock["filled"] == 3
    late = [r for r in ROWS if r["kind"] == "late_shallow"]
    assert len(late) == 3
    for row in late:
        bars = BARS[row["symbol"]]
        assert replay_row(row, bars, ls.bar_tied_spec(0.15))["status"] == CLOSED
        assert replay_row(row, bars, ls.wall_clock_spec(0.15))["status"] == UNFILLED


def test_every_kind_of_signal_ends_where_it_was_drawn_to():
    want = {  # kind -> status under (0.15 bar-tied, 0.30 bar-tied)
        "shallow_winner": (CLOSED, UNFILLED), "deep_loser": (CLOSED, CLOSED),
        "deep_winner": (CLOSED, CLOSED), "runaway": (UNFILLED, UNFILLED),
        "late_shallow": (CLOSED, UNFILLED), "no_bars": (NO_BARS, NO_BARS)}
    for row in ROWS:
        bars = BARS.get(row["symbol"])
        got = tuple(replay_row(row, bars, ls.bar_tied_spec(o))["status"] for o in (0.15, 0.30))
        assert got == want[row["kind"]], (row["id"], row["kind"], got)


def test_a_signal_with_no_bars_is_not_an_unfilled_limit():
    got = _run(ls.bar_tied_spec(0.15))
    assert got["signals"] == 25 and got["no_bars"] == 1 and got["unfilled"] == 3
    assert got["with_bars"] == got["closed"] + got["unfilled"] + got["open"]


def test_no_closed_trade_is_no_figure_not_a_zero():
    got = replay([r for r in ROWS if r["kind"] == "runaway"], BARS, ls.bar_tied_spec(0.15))
    assert got["closed"] == 0 and got["fill_rate"] == 0.0
    assert got["win_rate"] is None and got["avg_r"] is None and got["total_r"] is None
    empty = replay([], BARS, ls.bar_tied_spec(0.15))
    assert empty["fill_rate"] is None


# ── the method, on bars drawn for one question each ─────────────────────

T0 = 1_793_491_200                      # on the 4h grid


def _flat(n, px=100.0, start=T0, rng=0.4):
    """`n` 15m bars around `px` with a fixed range: an ATR14(4h) of `rng`."""
    return [[start + i * BAR_15M_SEC, px, px + rng / 2, px - rng / 2, px] for i in range(n)]


def _row(created, side="LONG", entry=99.9, sl=99.0, tp=101.0):
    return {"symbol": "X", "direction": side, "entry": entry, "sl": sl, "tp": tp,
            "created_ts": created}


def _after(bars, *ohlc):
    ts = bars[-1][0] + BAR_15M_SEC
    out = list(bars)
    for o, h, low, c in ohlc:
        out.append([ts, o, h, low, c])
        ts += BAR_15M_SEC
    return out


def test_the_atr_is_of_closed_full_4h_bars_only():
    bars = _flat(16 * 15)                                   # fifteen 4h bars
    upto = bars[-1][0] + BAR_15M_SEC
    assert atr_4h(bars, upto) == pytest.approx(0.4)
    assert atr_4h(bars[:-1], upto) is None                  # the last 4h bar is short a bar
    assert atr_4h(bars, upto - 1) is None                   # ... or had not closed yet
    assert atr_4h([], upto) is None


def test_the_entry_is_the_offset_back_from_the_signal_close_on_either_side():
    bars = _flat(16 * 15 + 2)
    created = bars[-2][0] + BAR_15M_SEC                     # the second-last bar just closed
    long = replay_row(_row(created), bars, ls.bar_tied_spec(0.15))
    short = replay_row(_row(created, "SHORT", sl=101.0, tp=99.0), bars, ls.bar_tied_spec(0.15))
    assert long["entry"] == pytest.approx(100.0 - 0.15 * 0.4)
    assert short["entry"] == pytest.approx(100.0 + 0.15 * 0.4)
    recorded = replay_row(_row(created, entry=99.9), bars, ls.wall_clock_spec(None))
    assert recorded["entry"] == 99.9


def test_the_stop_is_read_before_the_target_and_the_fill_bar_reads_no_target():
    base = _flat(16 * 15 + 1)
    created = base[-1][0] + BAR_15M_SEC
    row = _row(created, entry=99.9, sl=99.0, tp=101.0)
    spec = ls.wall_clock_spec(None)
    # One bar through the entry, the stop AND the target: a stop.
    both = _after(base, (100.0, 101.5, 98.5, 100.0), (100.0, 100.1, 99.95, 100.0))
    # A full stop is -1 R net as well: the risk leg carries its own fees.
    assert replay_row(row, both, spec) == {
        "status": CLOSED, "r": -1.0, "exit": "sl", "entry": 99.9, "entry_liquidity": "maker",
        "net_r": pytest.approx(-1.0), "funding": "unpriced", "funding_r": None}
    # The bar that fills also prints the target: not counted, it may have
    # come first. The next bar's target is.
    fill_then_tp = _after(base, (100.0, 101.5, 99.8, 100.0), (100.0, 101.2, 99.95, 101.0))
    got = replay_row(row, fill_then_tp, spec)
    assert got["status"] == CLOSED and got["exit"] == "tp"
    assert got["r"] == pytest.approx((101.0 - 99.9) / (99.9 - 99.0))
    only_fill_bar = _after(base, (100.0, 101.5, 99.8, 100.0))
    assert replay_row(row, only_fill_bar, spec)["status"] == OPEN


def test_a_trade_the_bars_end_on_is_open_and_an_unresolved_limit_is_no_bars():
    base = _flat(16 * 15 + 1)
    created = base[-1][0] + BAR_15M_SEC
    row = _row(created, entry=99.9)
    filled = _after(base, (100.0, 100.1, 99.85, 100.0), (100.0, 100.1, 99.95, 100.0))
    assert replay_row(row, filled, ls.wall_clock_spec(None))["status"] == OPEN
    resting = _after(base, (100.0, 100.1, 99.95, 100.0))
    assert replay_row(row, resting, ls.wall_clock_spec(None))["status"] == NO_BARS
    assert replay_row(row, None, ls.wall_clock_spec(None))["status"] == NO_BARS
    assert replay_row(row, base, ls.wall_clock_spec(None))["status"] == NO_BARS


def test_the_deadline_is_the_bar_that_opens_at_it():
    """A bar opening exactly at the deadline is too late; the one before is not."""
    base = _flat(16 * 15 + 1)                               # ends one bar into a 4h bar
    assert base[-1][0] % 14400 == 0
    created = base[-1][0] + BAR_15M_SEC                     # as that bar closes
    row = _row(created, entry=99.9)
    quiet = (100.0, 100.1, 99.95, 100.0)
    touch = (100.0, 100.1, 99.85, 100.0)
    clock, tied = ls.wall_clock_spec(None), ls.FillSpec("t", expiry="bar_tied")
    assert deadline_ts(created, clock) == created + 14400
    assert deadline_ts(created, tied) == bar_tied_expiry_ts(created) == base[-1][0] + 2 * 14400
    # Bars after the signal open at +900, +1800 ...; the wall clock covers 16.
    in_time = _after(base, *([quiet] * 15 + [touch, quiet]))
    too_late = _after(base, *([quiet] * 16 + [touch, quiet]))
    assert replay_row(row, in_time, clock)["status"] == OPEN
    assert replay_row(row, too_late, clock)["status"] == UNFILLED
    assert replay_row(row, too_late, tied)["status"] == OPEN        # still resting to the close
    last_tied = int((deadline_ts(created, tied) - base[-1][0]) // 900) - 1
    assert replay_row(row, _after(base, *([quiet] * (last_tied - 1) + [touch, quiet])),
                      tied)["status"] == OPEN
    assert replay_row(row, _after(base, *([quiet] * last_tied + [touch, quiet])),
                      tied)["status"] == UNFILLED


def test_a_replayed_entry_outside_its_own_stop_and_target_is_not_a_trade():
    bars = _flat(16 * 15 + 2)
    created = bars[-2][0] + BAR_15M_SEC
    assert replay_row(_row(created, sl=99.99, tp=101.0), bars,
                      ls.bar_tied_spec(0.15))["status"] == INVALID          # entry under the stop
    assert replay_row(_row(created, tp=99.0), bars, ls.wall_clock_spec(None))["status"] == INVALID
    for broken in ({"direction": "FLAT"}, {"sl": None}, {"created_ts": "x"}, {"tp": float("nan")}):
        assert replay_row({**_row(created), **broken}, bars,
                          ls.wall_clock_spec(None))["status"] == INVALID


def test_seven_days_on_an_open_trade_closes_at_the_mark():
    base = _flat(16 * 15 + 1)
    created = base[-1][0] + BAR_15M_SEC
    row = _row(created, entry=99.9, sl=90.0, tp=110.0)
    drift = [(100.0, 100.1, 99.85, 100.0)] + [(100.5, 100.6, 100.4, 100.5)] * (7 * 96 + 2)
    got = replay_row(row, _after(base, *drift), ls.wall_clock_spec(None))
    assert got["status"] == CLOSED and got["exit"] == "horizon"
    assert got["r"] == pytest.approx((100.5 - 99.9) / (99.9 - 90.0))


# ── the bar-tied specs are a set of their own ───────────────────────────


def test_the_bar_tied_specs_are_the_three_offsets_and_no_other():
    assert ls.BAR_TIED_OFFSETS == (0.30, 0.25, 0.15)
    for o in ls.BAR_TIED_OFFSETS:
        spec = ls.bar_tied_spec(o)
        assert (spec.expiry, spec.offset_atr, spec.name) == ("bar_tied", o, f"bar_tied_{o:.2f}")
        assert spec.through_bp is None and spec.queue_p is None and spec.reclaim is False
    with pytest.raises(KeyError):
        ls.bar_tied_spec(0.20)


def test_the_bar_tied_specs_are_in_neither_forward_test():
    """Chosen after their window was read: not pre-registered, and N stays 4."""
    assert ls.PREREG_VARIANTS == ("V0", "V1", "V2", "V3") and ls.N_PREREGISTERED == 4
    assert ls.RECLAIM_FORWARD_VARIANTS == ("V1", "V3")
    for name in ("bar_tied", "bar_tied_0.15", "BAR_TIED", "BT15"):
        with pytest.raises(KeyError):
            ls.variant_params(ScannerParams(), name)


def test_every_registered_spec_still_means_the_wall_clock_and_the_record():
    for spec in (ls.REALISTIC, ls.CARD_TOUCH, ls.FillSpec()):
        assert spec.expiry == "wall_clock" and spec.offset_atr is None
    for name in ls.PREREG_VARIANTS:
        _, spec = ls.variant_params(ScannerParams(), name)
        assert spec.expiry == "wall_clock" and spec.offset_atr is None


# ── the command line prints the same replay ─────────────────────────────


def test_the_script_reports_the_fixture_as_the_module_does(tmp_path, capsys):
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "scripts" / "scan_replay.py"
    spec = importlib.util.spec_from_file_location("scan_replay_script", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    assert mod.main(["--ledger", str(fx.PATH), "--bars", str(fx.PATH)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ledger"]["rows"] == 25
    assert out["bar_tied"]["0.15"]["filled"] == 21 and out["bar_tied"]["0.30"]["filled"] == 9
    assert out["wall_clock"]["0.15"]["filled"] == 18
    assert out["recorded_entry_wall_clock"]["closed"] == out["ledger"]["closed"] == 9
    assert "forecast" in out["note"]
    # The same offsets filled as REALISTIC fills: a realistic fill is always a
    # touch first, so it can fill no more, and on this fixture it fills fewer.
    real = out["bar_tied_realistic"]
    assert set(real) == set(out["bar_tied"])
    for o in real:
        assert real[o]["fill_model"] == "resting" and out["bar_tied"][o]["fill_model"] == "touch"
        assert real[o]["filled"] <= out["bar_tied"][o]["filled"], o
    assert sum(v["filled"] for v in real.values()) < sum(v["filled"] for v in out["bar_tied"].values())
    # The book's own file shape, and a file that is neither.
    book = tmp_path / "book.json"
    book.write_text(json.dumps({"trades": ROWS[:3]}), encoding="utf-8")
    assert len(mod.load_rows(book)) == 3
    book.write_text(json.dumps({"something": "else"}), encoding="utf-8")
    with pytest.raises(SystemExit):
        mod.load_rows(book)
