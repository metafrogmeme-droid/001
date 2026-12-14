"""The 90m block the website is tested against is one the bot's own code makes.

``tests/fixtures/v21_90m/web_snapshot.json`` is what the Node suite reads as
"the 90m block the bot pushed". It is not written by hand: the 90m feed makes
it here, from the seeded market of the feed suite, with one pair whose
candles could not be fetched and the shadow record read from the measured
stats fixture. This test fails when the feed no longer makes that file, so a
changed key or a changed number format reaches the website's tests in the
same commit.

The file sits under ``tests/fixtures`` and not beside the 4h one in
``app/test/fixtures``: its record carries the stats fixture's figures, and a
stat-shaped number belongs nowhere outside ``tests/fixtures``.

Beside the snapshot the file holds ``judgements``: what the snapshot's own
readers (``snapshot_current_at``, ``row_state_at``) answer about its rows at
named times. The website asks the same two questions with its own clock
(``app/lib/v21_90m_board.js``), and ``app/test/v21_90m_web.test.js`` holds
its answers to these, so a Telegram card and a page cannot disagree about
whether a flip is still fresh.

The website keeps its own lists of the keys it will republish, because it
must not echo whatever it is sent. The last part of this file holds those
lists to the bot's.

Regenerate the fixture with::

    python3 tests/test_v21_90m_website_contract.py

and run both suites.
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if __name__ == "__main__":
    sys.path.insert(0, str(REPO))

from bot.core.v21_90m import feed, recipe  # noqa: E402 - the path line above comes first when run by hand
from bot.core.v21_90m.signal import (  # noqa: E402
    SIGNAL_STATES,
    STATE_FRESH,
    STATE_HELD,
    STATE_STALE,
    STATE_WAITS,
)
from bot.core.v21_90m.snapshot import (  # noqa: E402
    CHART_KEYS,
    READ_ROW_KEYS,
    SNAPSHOT_KEYS,
    STATE_READ,
    UNREAD_ROW_KEYS,
    row_state_at,
    snapshot_current_at,
)
from bot.core.v21_90m.stats import (  # noqa: E402
    RECORD_KEYS,
    STATUS_PENDING,
    STATUS_READ,
    STATUS_STALE,
    STATUS_UNREADABLE,
    WIRE_WINDOW_KEYS,
)
from tests.test_v21_90m_feed import NOW, CandleOnlyExchange, getter  # noqa: E402
from tests.test_v21_90m_stats import FIXTURE as STATS_FIXTURE  # noqa: E402

FIXTURE = REPO / "tests" / "fixtures" / "v21_90m" / "web_snapshot.json"
READER = REPO / "app" / "lib" / "v21_90m_board.js"

Q = recipe.CHECK_MS
#: Thirteen closes after the feed suite's time: the seeded market has a fresh
#: flip, a stale one, one the chop gate holds and one that waits for the next
#: bar, all at once.
CONTRACT_NOW = NOW + 13 * Q
#: The pair the stand-in venue refuses: fourth on the board, just past the
#: rows a visitor is shown, which then hold a stale, a held and a fresh row.
FAILING = "BNBUSDT"

NOTE = (
    "Made by tests/test_v21_90m_website_contract.py: one reading by bot/core/v21_90m/feed.py "
    "of the seeded market of tests/test_v21_90m_feed.py, one pair whose candles could not be "
    "fetched, and the shadow record read from tests/fixtures/v21_90m/"
    "stats.measured.fixture.json. Synthetic candles; the record's figures are the fixture's. "
    "Do not edit by hand."
)
JUDGEMENTS_NOTE = (
    "What bot/core/v21_90m/snapshot.py answers about the rows above. `current`: "
    "snapshot_current_at for a snapshot with that fresh_until_ms at at_ms. `rows`: "
    "row_state_at for the named row with `patch` laid over it at at_ms. The website's own "
    "readers must give the same answers."
)


def contract_snapshot() -> dict:
    exchange = CandleOnlyExchange(CONTRACT_NOW)
    exchange.failing = {FAILING: ConnectionError("down")}
    return asyncio.run(feed.refresh_feed90(
        feed.Feed90State(), getter(exchange), now_ms=CONTRACT_NOW, stats_path=STATS_FIXTURE))


def _first(rows: list[dict], state: str) -> dict:
    return next(row for row in rows if row.get("signal_state") == state)


def row_cases(snapshot: dict) -> list[tuple[str, str, dict, int]]:
    rows = snapshot["rows"]
    now = snapshot["now_ms"]
    fresh = _first(rows, STATE_FRESH)
    held = _first(rows, STATE_HELD)
    deadline = fresh["fresh_until_ms"]
    cases: list[tuple[str, str, dict, int]] = [
        (f"{row['symbol']} at the reading", row["symbol"], {}, now) for row in rows]
    cases += [
        ("a fresh flip at its deadline", fresh["symbol"], {}, deadline),
        ("one millisecond after its deadline", fresh["symbol"], {}, deadline + 1),
        ("a held flip ten hours on", held["symbol"], {}, now + 40 * Q),
        ("a state this build does not know", fresh["symbol"], {"signal_state": "maybe"}, now),
        ("no state", fresh["symbol"], {"signal_state": None}, now),
        ("a state that is a flag", fresh["symbol"], {"signal_state": True}, now),
        ("a fresh flip with no deadline", fresh["symbol"], {"fresh_until_ms": None}, now),
        ("a deadline that is a word", fresh["symbol"], {"fresh_until_ms": "soon"}, now),
        ("a deadline that is a flag", fresh["symbol"], {"fresh_until_ms": True}, now),
        ("a deadline between two milliseconds", fresh["symbol"],
         {"fresh_until_ms": deadline + 0.5}, now),
        ("a row marked unread", fresh["symbol"], {"state": "unread"}, now),
        ("a held row marked fresh with no deadline", held["symbol"],
         {"signal_state": STATE_FRESH}, now),
    ]
    return cases


def judgements(snapshot: dict) -> dict:
    rows = {row["symbol"]: row for row in snapshot["rows"]}
    now, until = snapshot["now_ms"], snapshot["fresh_until_ms"]
    current = [
        ("at the reading", until, now),
        ("at its deadline", until, until),
        ("one millisecond after its deadline", until, until + 1),
        ("ten hours on", until, now + 40 * Q),
        ("no deadline", None, now),
        ("a deadline that is a word", "soon", now),
        ("a deadline that is a flag", True, now),
        ("a deadline that is a flag, asked at the epoch", True, 1),
        ("the integer one, asked at the epoch", 1, 1),
        ("a deadline between two milliseconds", until + 0.5, now),
    ]
    return {
        "_note": JUDGEMENTS_NOTE,
        "current": [
            {"name": name, "fresh_until_ms": value, "at_ms": at,
             "current": snapshot_current_at({**snapshot, "fresh_until_ms": value}, at)}
            for name, value, at in current],
        "rows": [
            {"name": name, "symbol": symbol, "patch": patch, "at_ms": at,
             "state": row_state_at({**rows[symbol], **patch}, at)}
            for name, symbol, patch, at in row_cases(snapshot)],
    }


def fixture_text(snapshot: dict) -> str:
    return json.dumps(
        {"_note": NOTE, "snapshot": snapshot, "judgements": judgements(snapshot)},
        indent=1, sort_keys=False) + "\n"


def js_string_list(source: str, name: str) -> tuple[str, ...]:
    """The string literals of ``const NAME = [ ... ];`` in a script."""
    found = re.findall(rf"^const {name} = \[(.*?)\];", source, flags=re.DOTALL | re.MULTILINE)
    assert len(found) == 1, f"{name} is declared {len(found)} times in {READER.name}"
    return tuple(re.findall(r"'([^']*)'", found[0]))


# --- the fixture is what the feed makes -------------------------------------------


def test_the_fixture_is_the_snapshot_the_feed_makes():
    assert FIXTURE.read_text(encoding="utf-8") == fixture_text(contract_snapshot()), (
        "the feed no longer makes tests/fixtures/v21_90m/web_snapshot.json; regenerate it with "
        "python3 tests/test_v21_90m_website_contract.py and run the Node suite")


def test_the_fixture_holds_every_state_the_website_is_asked_to_draw():
    """A fixture where every row was read could not tell a drawn reason from a
    blank, and one with no fresh flip could not show a window closing."""
    snapshot = json.loads(FIXTURE.read_text(encoding="utf-8"))["snapshot"]
    rows = {row["symbol"]: row for row in snapshot["rows"]}

    assert tuple(snapshot) == SNAPSHOT_KEYS
    assert tuple(rows) == recipe.SYMBOLS
    assert snapshot["counts"] == {"symbols": 18, "read": 17, "unread": 1}
    assert rows[FAILING] == {"symbol": FAILING, "base": "BNB", "state": "unread",
                             "reason": "read_failed", "detail": "ConnectionError"}
    read = [row for row in rows.values() if row["state"] == STATE_READ]
    assert {row["signal_state"] for row in read} == set(SIGNAL_STATES)
    assert {row["side"] for row in read} == {recipe.LONG, recipe.SHORT}
    assert {row["trend_multiplier"] for row in read} == {"1.0", "0.5"}
    waits = _first(read, STATE_WAITS)
    assert waits["ut_side"] != waits["side"], "a change that waits for the next bar"
    assert _first(read, STATE_HELD)["gate_holds"] is True
    assert any(row["since_ms"] is not None for row in read), "a side older than the replay"
    assert set(snapshot["charts"]) == {row["symbol"] for row in read}

    record = snapshot["record"]
    assert record["status"] == STATUS_READ
    assert len(record["windows"]) == 3
    assert len(record["shown"]) == 2


def test_the_judgements_reach_every_answer():
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))["judgements"]
    assert {case["current"] for case in data["current"]} == {True, False}
    answers = {case["state"] for case in data["rows"]}
    assert answers == {STATE_FRESH, STATE_STALE, STATE_HELD, STATE_WAITS, None}


# --- the website republishes only the bot's keys -----------------------------------


def test_the_websites_key_lists_are_the_snapshots():
    source = READER.read_text(encoding="utf-8")
    snapshot = json.loads(FIXTURE.read_text(encoding="utf-8"))["snapshot"]
    assert js_string_list(source, "READ_ROW_KEYS") == READ_ROW_KEYS
    assert js_string_list(source, "UNREAD_ROW_KEYS") == UNREAD_ROW_KEYS
    assert js_string_list(source, "BLOCK_KEYS") == SNAPSHOT_KEYS
    assert js_string_list(source, "CHART_KEYS") == CHART_KEYS
    assert js_string_list(source, "RECORD_KEYS") == RECORD_KEYS
    assert js_string_list(source, "WINDOW_KEYS") == WIRE_WINDOW_KEYS
    assert js_string_list(source, "RECIPE_KEYS") == tuple(snapshot["recipe"])
    assert js_string_list(source, "SIGNAL_STATES") == SIGNAL_STATES
    assert js_string_list(source, "RECORD_STATUSES") == (
        STATUS_PENDING, STATUS_UNREADABLE, STATUS_STALE, STATUS_READ)


if __name__ == "__main__":
    FIXTURE.write_text(fixture_text(contract_snapshot()), encoding="utf-8")
    print(f"wrote {FIXTURE.relative_to(REPO)}")
