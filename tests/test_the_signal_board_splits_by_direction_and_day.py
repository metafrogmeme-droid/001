"""The board's scoreboard splits the ledger by direction, raw and one call a day.

`signal_outcomes.ledger_summary` counted the published calls per pair and in
one total. A LONG book and a SHORT book that lose for different reasons read
as one number, and a setup the scan re-published through the day counted as
many calls as it was re-published. The summary now carries, per direction,
the raw count and the count with one call per symbol, direction and UTC day
(the first published that day), and the `/signals` card prints both beside
the totals it already printed.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime

import bot.core.signal_outcomes as so
from bot.formatters import signal_history_card as card

DAY = datetime(2026, 12, 10, tzinfo=UTC)


def _at(hour: int, minute: int = 0, day: int = 0) -> str:
    ms = int(DAY.timestamp() * 1000) + day * 86_400_000 + (hour * 60 + minute) * 60_000
    return datetime.fromtimestamp(ms / 1000, UTC).isoformat()


def _entry(symbol, direction, created_at, status, r=None):
    return {"row": {"symbol": symbol, "direction": direction, "created_at": created_at},
            "status": status, "r": r}


def _ledger(tmp_path):
    """An asymmetric book: the first call of each day is not its best one, so
    a de-duplication that kept the best call would read differently from one
    that keeps the first."""
    sigs = {
        # BTC LONG, day 0: three calls under two spellings of one market. The
        # first is a STOP; the two re-publications reached the target.
        "L1": _entry("BTC/USDT", "LONG", _at(1), so.STOP, -1.0),
        "L2": _entry("BTC", "LONG", _at(5), so.TARGET, 2.0),
        "L3": _entry("BTC/USDT", "Direction.LONG", _at(23, 59), so.TARGET, 2.0),
        # BTC LONG, day 1, one minute after midnight: its own day.
        "L4": _entry("BTC/USDT", "LONG", _at(0, 1, day=1), so.TARGET, 1.5),
        # ETH LONG, day 0: the first reached the target, the later one stopped.
        "L5": _entry("ETH/USDT", "LONG", _at(2), so.TARGET, 3.0),
        "L6": _entry("ETH/USDT", "LONG", _at(3), so.STOP, -1.0),
        # A LONG whose publication time does not read: raw only.
        "L7": _entry("SOL/USDT", "LONG", "not a time", so.NEW),
        # ETH SHORT, day 0: two calls, one per day kept; the first is pending.
        "S1": _entry("ETH/USDT", "SHORT", _at(4), so.OPEN),
        "S2": _entry("ETH/USDT", "SHORT", _at(6), so.EXPIRED),
        # BTC SHORT the same day as BTC LONG: another direction, another call.
        "S3": _entry("BTC/USDT", "SHORT", _at(7), so.STOP, -1.0),
        # Neither direction.
        "N1": _entry("XRP/USDT", "FLAT", _at(8), so.NEW),
    }
    path = tmp_path / "signal_outcomes.json"
    path.write_text(json.dumps({"signals": sigs}), encoding="utf-8")
    return path


def _closes(p):
    return p["target"] + p["stop"] + p["other"] + p["open"] + p["unknown"] == p["calls"]


def test_each_direction_is_counted_raw(tmp_path):
    s = so.ledger_summary(_ledger(tmp_path))
    long_raw = s["directions"]["LONG"]["raw"]
    short_raw = s["directions"]["SHORT"]["raw"]
    assert (long_raw["calls"], long_raw["target"], long_raw["stop"], long_raw["open"]) == (7, 4, 2, 1)
    assert (long_raw["r_sum"], long_raw["r_n"]) == (6.5, 6)
    assert (short_raw["calls"], short_raw["target"], short_raw["stop"],
            short_raw["other"], short_raw["open"]) == (3, 0, 1, 1, 1)
    assert s["no_direction"] == 1
    # Every call is in exactly one direction or named as in neither.
    assert long_raw["calls"] + short_raw["calls"] + s["no_direction"] == s["total"]["calls"]
    assert _closes(long_raw) and _closes(short_raw)


def test_one_call_per_symbol_direction_and_utc_day_keeps_the_first_published(tmp_path):
    s = so.ledger_summary(_ledger(tmp_path))
    daily = s["directions"]["LONG"]["daily"]
    # BTC day 0 -> L1 (the STOP, not the two later TARGETs); BTC day 1 -> L4;
    # ETH day 0 -> L5 (the TARGET, not the later STOP). L7 has no day.
    assert (daily["calls"], daily["target"], daily["stop"], daily["open"]) == (3, 2, 1, 0)
    assert (daily["r_sum"], daily["r_n"]) == (3.5, 3)
    assert s["directions"]["LONG"]["unplaced"] == 1
    short_daily = s["directions"]["SHORT"]["daily"]
    # ETH SHORT day 0 -> S1 (pending); BTC SHORT day 0 -> S3, a market of its own.
    assert (short_daily["calls"], short_daily["open"], short_daily["stop"],
            short_daily["other"]) == (2, 1, 1, 0)
    assert s["directions"]["SHORT"]["unplaced"] == 0
    assert _closes(daily) and _closes(short_daily)


def test_a_day_holding_one_call_is_that_call(tmp_path):
    path = tmp_path / "l.json"
    sigs = {"A": _entry("BTC/USDT", "LONG", _at(9), so.TARGET, 2.0),
            "B": _entry("BTC/USDT", "LONG", _at(9, day=1), so.STOP, -1.0)}
    path.write_text(json.dumps({"signals": sigs}), encoding="utf-8")
    d = so.ledger_summary(path)["directions"]["LONG"]
    assert d["raw"] == d["daily"]


def test_an_exact_tie_on_the_publication_time_keeps_the_lower_key(tmp_path):
    path = tmp_path / "l.json"
    sigs = {"B": _entry("BTC/USDT", "LONG", _at(9), so.STOP, -1.0),
            "A": _entry("BTC/USDT", "LONG", _at(9), so.TARGET, 2.0)}
    path.write_text(json.dumps({"signals": sigs}), encoding="utf-8")
    daily = so.ledger_summary(path)["directions"]["LONG"]["daily"]
    assert (daily["calls"], daily["target"], daily["stop"]) == (1, 1, 0)


def test_the_pairs_and_the_totals_are_what_they_were(tmp_path):
    s = so.ledger_summary(_ledger(tmp_path))
    assert s["total"]["calls"] == 11
    assert s["pairs"]["BTC/USDT"]["calls"] == 4 and s["pairs"]["BTC"]["calls"] == 1


def test_an_empty_ledger_has_empty_directions(tmp_path):
    path = tmp_path / "l.json"
    s = so.ledger_summary(path)
    for d in so.DIRECTIONS:
        assert s["directions"][d]["raw"]["calls"] == 0
        assert s["directions"][d]["daily"]["calls"] == 0
        assert s["directions"][d]["unplaced"] == 0
    assert s["no_direction"] == 0


# ── the card ──────────────────────────────────────────────────────────────────

def _grouping():
    return (lambda entries, key: {"Crypto": list(entries)}, lambda c: "C", lambda s: "Crypto")


def _line(out, start):
    hits = [line for line in out.splitlines() if line.startswith(start)]
    assert len(hits) == 1, (start, hits)
    return hits[0]


def test_the_card_prints_each_direction_raw_and_one_a_day(tmp_path):
    out = card.render(so.ledger_summary(_ledger(tmp_path)), _grouping())
    assert _line(out, "LONG raw: ").startswith(
        "LONG raw: 7 call(s) · 4 target / 2 stop (hit 67% of the 6 that reached a level)")
    assert "avg R +1.08 over 6" in _line(out, "LONG raw: ")
    assert _line(out, "LONG 1/day: ").startswith(
        "LONG 1/day: 3 call(s) · 2 target / 1 stop (hit 67% of the 3 that reached a level)")
    assert "avg R +1.17 over 3" in _line(out, "LONG 1/day: ")
    assert _line(out, "SHORT raw: ").startswith("SHORT raw: 3 call(s) · 0 target / 1 stop")
    assert _line(out, "SHORT 1/day: ").startswith("SHORT 1/day: 2 call(s) · 0 target / 1 stop")
    assert "1 LONG call(s) have no symbol and UTC day to place them in" in out
    assert "1 call(s) name neither LONG nor SHORT" in out
    assert "the first published that day" in out
    # The totals line is unchanged beside it.
    assert _line(out, "All: ").startswith("All: 11 call(s) · 4 target / 3 stop")


def test_the_free_card_keeps_the_direction_split_and_has_no_table(tmp_path):
    out = card.render(so.ledger_summary(_ledger(tmp_path)), _grouping(), per_pair=False,
                      note="The per-pair breakdown is a Pro feature.")
    assert "<pre>" not in out
    assert _line(out, "LONG raw: ") and _line(out, "SHORT 1/day: ")


def test_a_book_with_nothing_unplaced_says_nothing_about_it(tmp_path):
    path = tmp_path / "l.json"
    sigs = {"A": _entry("BTC/USDT", "LONG", _at(9), so.TARGET, 2.0)}
    path.write_text(json.dumps({"signals": sigs}), encoding="utf-8")
    out = card.render(so.ledger_summary(path), _grouping())
    assert "no symbol and UTC day" not in out and "neither LONG nor SHORT" not in out
    assert _line(out, "SHORT raw: ").startswith("SHORT raw: 0 call(s) · 0 target / 0 stop (hit —")


def test_a_summary_without_the_split_prints_no_split():
    s = {"pairs": {"BTC/USDT": {"calls": 1, "target": 1, "stop": 0, "other": 0, "open": 0,
                                "unknown": 0, "r_sum": 2.0, "r_n": 1}},
         "total": {"calls": 1, "target": 1, "stop": 0, "other": 0, "open": 0,
                   "unknown": 0, "r_sum": 2.0, "r_n": 1},
         "oldest_ms": None, "skipped": 0, "keep_resolved_s": 86400, "max_rows": 10}
    out = card.render(s, _grouping())
    assert "All: 1 call(s)" in out and "LONG raw" not in out and "1/day" not in out
