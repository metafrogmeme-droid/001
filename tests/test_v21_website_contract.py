"""The block the website is tested against is one the bot's own code makes.

``app/test/fixtures/v21_snapshot.json`` is what the Node suite reads as "the
v2.1 block the bot pushed". It is not written by hand: the feed makes it here,
from the seeded market of the parity suite, through two readings so that a
flip is on the record. This test fails when the feed no longer makes that
file, so a changed key, a changed recipe line or a changed number format
reaches the website's tests in the same commit, instead of a hand-written
fixture going on passing against a shape the bot stopped sending.

Beside the snapshot the file holds ``judgements``: what the snapshot's own
readers (``is_current_at``, ``entry_state_at``, ``waits_for_next_bar``) answer
about those rows at named times. The website answers the same three questions
with its own clock, in JavaScript, and ``app/test/v21_signals.test.js`` holds
its answers to these. A Telegram card and a web page that disagreed about
whether an entry is open would be two strategies.

The website keeps its own list of the keys it will republish
(``app/lib/v21_signals.js``), because it must not echo whatever it is sent.
The last part of this file holds that list to the snapshot's.

Regenerate the fixture with::

    python3 tests/test_v21_website_contract.py

and run both suites.
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if __name__ == "__main__":
    sys.path.insert(0, str(REPO))

from bot.core.v21 import feed, recipe  # noqa: E402 - the path line above comes first when run by hand
from bot.core.v21.snapshot import (  # noqa: E402
    READ_ROW_KEYS,
    SNAPSHOT_KEYS,
    STATE_READ,
    UNREAD_ROW_KEYS,
    entry_state_at,
    is_current_at,
    waits_for_next_bar,
)
from tests.test_v21_feed import CandleOnlyExchange, golden_time, read_at, seeded_paths  # noqa: E402

FIXTURE = REPO / "app" / "test" / "fixtures" / "v21_snapshot.json"
READER = REPO / "app" / "lib" / "v21_signals.js"

NOTE = (
    "Made by tests/test_v21_website_contract.py from the seeded market of the v2.1 parity "
    "suite: two readings by bot/core/v21/feed.py, one symbol whose candles could not be "
    "fetched and one whose newest candle was missing. Synthetic prices. Do not edit by hand."
)
JUDGEMENTS_NOTE = (
    "What bot/core/v21/snapshot.py answers about the rows above. `current`: is_current_at for "
    "a snapshot with that fresh_until_ms at at_ms. `rows`: the named row with `patch` laid "
    "over it, entry_state_at at at_ms and waits_for_next_bar. The website's own readers "
    "must give the same answers."
)

#: The symbol whose candles the stand-in venue refuses (third on the board, so
#: inside the rows a visitor is shown), and the one it serves late.
FAILING = "SOLUSDT"
LAGGING = "DOTUSDT"


async def _two_readings(record: Path) -> dict:
    # The fourth golden time is one at which two flips are minutes old, so
    # the fixture holds an entry window that is still open.
    first, second = golden_time(2), golden_time(3)
    exchange = CandleOnlyExchange(seeded_paths(), first)
    exchange.failing = {FAILING: ConnectionError("down")}
    exchange.lagging = {LAGGING}
    state = feed.FeedState()
    await read_at(state, exchange, first, record)
    return await read_at(state, exchange, second, record)


def contract_snapshot() -> dict:
    """The snapshot of the second of two readings of the seeded market."""
    with tempfile.TemporaryDirectory() as folder:
        return asyncio.run(_two_readings(Path(folder) / "flips.json"))


MINUTE = recipe.MINUTE_MS
#: A market with an entry window still open at the reading, one whose window
#: has closed, a non-crypto one, and the one that could not be read.
OPEN, CLOSED, NON_CRYPTO = "ARBUSDT", "BTCUSDT", "XAUUSDT"


def judgements(snapshot: dict) -> dict:
    """The snapshot's own readers, asked about its rows at named times."""
    rows = {row["symbol"]: row for row in snapshot["rows"]}
    now, until = snapshot["now_ms"], snapshot["fresh_until_ms"]
    deadline = rows[OPEN]["entry_open_until_ms"]
    other = {recipe.LONG: recipe.SHORT, recipe.SHORT: recipe.LONG}

    current = [
        ("at the reading", until, now),
        ("at its deadline", until, until),
        ("one millisecond after its deadline", until, until + 1),
        ("ten hours on", until, now + 600 * MINUTE),
        ("no deadline", None, now),
        ("a deadline that is a word", "soon", now),
        ("a deadline that is a flag", True, now),
        # True is the integer 1 to a bare comparison, in both runtimes.
        ("a deadline that is a flag, asked at the epoch", True, 1),
        ("the integer one, asked at the epoch", 1, 1),
        ("a deadline between two milliseconds", until + 0.5, now),
    ]
    cases: list[tuple[str, str, dict, int]] = [
        (f"{symbol} at the reading", symbol, {}, now) for symbol in rows]
    cases += [
        ("an open window at its deadline", OPEN, {}, deadline),
        ("one millisecond after its deadline", OPEN, {}, deadline + 1),
        ("a closed window ten hours on", CLOSED, {}, now + 600 * MINUTE),
        ("non-crypto ten hours on", NON_CRYPTO, {}, now + 600 * MINUTE),
        ("a flip nobody could date", OPEN,
         {"entry_rule": "age_unknown", "entry_open_until_ms": None,
          "flip_first_close_ms": None}, now + 600 * MINUTE),
        ("an entry rule this build does not know", OPEN, {"entry_rule": "anything"}, now),
        ("no entry rule", OPEN, {"entry_rule": None}, now),
        ("no deadline", OPEN, {"entry_open_until_ms": None}, now),
        ("a deadline that is a word", OPEN, {"entry_open_until_ms": "soon"}, now),
        ("a deadline that is a flag", OPEN, {"entry_open_until_ms": True}, now),
        ("a deadline between two milliseconds", OPEN,
         {"entry_open_until_ms": deadline + 0.5}, now),
        ("a row marked unread", OPEN, {"state": "unread"}, now),
        ("a row marked unread with the other side on record", OPEN,
         {"state": "unread", "acted_side": other[rows[OPEN]["side"]]}, now),
        ("a change held for the next bar", CLOSED,
         {"acted_side": other[rows[CLOSED]["side"]]}, now),
        ("a held change on an open window", OPEN,
         {"acted_side": other[rows[OPEN]["side"]]}, now),
        ("nothing on the flip record", CLOSED, {"acted_side": None}, now),
        ("a record that holds no side", CLOSED, {"acted_side": "flat"}, now),
        ("a record that holds a flag", CLOSED, {"acted_side": True}, now),
        ("an unread row with a side on record", FAILING, {"acted_side": "long"}, now),
    ]
    return {
        "_note": JUDGEMENTS_NOTE,
        "current": [
            {"name": name, "fresh_until_ms": value, "at_ms": at,
             "current": is_current_at({**snapshot, "fresh_until_ms": value}, at)}
            for name, value, at in current],
        "rows": [
            {"name": name, "symbol": symbol, "patch": patch, "at_ms": at,
             "entry": entry_state_at({**rows[symbol], **patch}, at),
             "waits": waits_for_next_bar({**rows[symbol], **patch})}
            for name, symbol, patch, at in cases],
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
        "the feed no longer makes app/test/fixtures/v21_snapshot.json; regenerate it with "
        "python3 tests/test_v21_website_contract.py and run the Node suite")


def test_the_fixture_holds_every_state_the_website_is_asked_to_draw():
    """A fixture where every row was read could not tell a drawn reason from a
    blank, and one with no flip on record could not show a side that waits."""
    snapshot = json.loads(FIXTURE.read_text(encoding="utf-8"))["snapshot"]
    rows = {row["symbol"]: row for row in snapshot["rows"]}

    assert tuple(snapshot) == SNAPSHOT_KEYS
    assert tuple(rows) == recipe.universe()
    assert snapshot["counts"] == {"symbols": 26, "read": 24, "unread": 2}
    assert (rows[FAILING]["state"], rows[FAILING]["reason"], rows[FAILING]["detail"]) == (
        "unread", "read_failed", "ConnectionError")
    assert (rows[LAGGING]["state"], rows[LAGGING]["reason"]) == ("unread", "stale_data")

    read = [row for row in rows.values() if row["state"] == STATE_READ]
    assert {row["side"] for row in read} == {"long", "short"}
    assert {row["tier"] for row in read} == {recipe.TIER_CRYPTO, recipe.TIER_NON_CRYPTO}
    assert {row["trend_multiplier"] for row in read} >= {"1.0", "0.5"}
    assert all(row["acted_side"] in ("long", "short") for row in read), "the reading was recorded"
    assert {row["entry_rule"] for row in read} >= {"window", "non_crypto_close_only"}
    windows = [row for row in read if row["entry_rule"] == "window"]
    still_open = [row["symbol"] for row in windows if row["entry_open_until_ms"] >= snapshot["now_ms"]]
    assert still_open == ["ARBUSDT", "UNIUSDT"], "an entry window that is open at the reading"
    assert len(windows) > len(still_open), "and ones that have closed"
    assert any(row["flip_age_floor"] for row in windows), "and a flip older than the candles reach"
    assert rows["ARBUSDT"]["side"] != rows["ARBUSDT"]["prev_side"], "a flip inside the forming bar"
    for row in read:
        assert tuple(row) == READ_ROW_KEYS
    for symbol in (FAILING, LAGGING):
        assert tuple(rows[symbol]) == UNREAD_ROW_KEYS


def test_the_judgements_cover_every_answer_the_readers_can_give():
    """A table in which every entry were closed could not tell a reader that
    always says "closed" from one that reads the clock."""
    held = json.loads(FIXTURE.read_text(encoding="utf-8"))["judgements"]
    assert {case["current"] for case in held["current"]} == {True, False}
    assert {case["entry"] for case in held["rows"]} == {
        "entry_open", "close_only_stale_flip", "close_only_non_crypto",
        "entry_open_age_unknown", None}
    assert {case["waits"] for case in held["rows"]} == {True, False}

    by_name = {case["name"]: case for case in held["rows"]}
    assert len(by_name) == len(held["rows"]), "every case has its own name"
    # The boundary, on both sides of it.
    assert by_name["an open window at its deadline"]["entry"] == "entry_open"
    assert by_name["one millisecond after its deadline"]["entry"] == "close_only_stale_flip"
    at = {case["name"]: case["current"] for case in held["current"]}
    assert (at["at its deadline"], at["one millisecond after its deadline"]) == (True, False)
    # An open window whose change is held: both facts at once, so a page that
    # drew the window without asking about the hold would be caught.
    held_open = by_name["a held change on an open window"]
    assert (held_open["entry"], held_open["waits"]) == ("entry_open", True)


# --- the website republishes the keys the snapshot publishes, and no others --------


def test_the_website_keeps_the_key_lists_the_snapshot_publishes():
    source = READER.read_text(encoding="utf-8")
    assert js_string_list(source, "READ_ROW_KEYS") == READ_ROW_KEYS
    assert js_string_list(source, "UNREAD_ROW_KEYS") == UNREAD_ROW_KEYS
    assert js_string_list(source, "BLOCK_KEYS") == SNAPSHOT_KEYS
    assert js_string_list(source, "RECIPE_KEYS") == tuple(recipe.describe_recipe())


def test_the_list_reader_finds_what_is_there_and_refuses_what_is_not():
    """Driven, so a reader that silently returned nothing could not pass."""
    script = "const A = [\n  'x', 'y',\n  'z',\n];\nconst B = ['q'];\n"
    assert js_string_list(script, "A") == ("x", "y", "z")
    assert js_string_list(script, "B") == ("q",)
    for missing in ("C", "AB"):
        try:
            js_string_list(script, missing)
        except AssertionError:
            continue
        raise AssertionError(f"{missing} was found")


if __name__ == "__main__":
    FIXTURE.parent.mkdir(parents=True, exist_ok=True)
    FIXTURE.write_text(fixture_text(contract_snapshot()), encoding="utf-8")
    print(f"wrote {FIXTURE.relative_to(REPO)}")
