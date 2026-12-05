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

``judgements.words`` is what the Telegram cards (``bot/core/v21/cards.py``)
print for a value: a price, a time, a percent, why a row was not read, a
trend, the entry sentence, and the sentences both surfaces carry. The page
model (``app/public/js/v21-board-model.js``) prints the same values, and
``app/test/v21_board_model.test.js`` holds its text to these, so the board on
the website and the card in Telegram show one row in the same words.

The website keeps its own list of the keys it will republish
(``app/lib/v21_signals.js``), because it must not echo whatever it is sent.
The last part of this file holds that list to the snapshot's.

Regenerate the fixture with::

    python3 tests/test_v21_website_contract.py

and run both suites.
"""
from __future__ import annotations

import asyncio
import html
import json
import re
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if __name__ == "__main__":
    sys.path.insert(0, str(REPO))

from bot.core.signal_sources import CONFLUENCE_LABEL  # noqa: E402 - the path line above comes first when run by hand
from bot.core.v21 import cards, feed, recipe  # noqa: E402
from bot.core.v21.snapshot import (  # noqa: E402
    READ_ROW_KEYS,
    SNAPSHOT_KEYS,
    STATE_READ,
    UNREAD_ROW_KEYS,
    entry_state_at,
    is_current_at,
    waits_for_next_bar,
)
from bot.formatters.price_text import fmt_price  # noqa: E402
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
WORDS_NOTE = (
    "What bot/core/v21/cards.py prints. `price`: fmt_price of a value as the snapshot writes "
    "it, a missing one, and text that is not a number. `percent`, `clock`, `unread`, `trend`: "
    "percent_text, clock_text and day_clock_text, unread_reason, trend_word. `entry`: "
    "entry_line for the named row with `patch` laid over it at at_ms, on a reading that is "
    "current or not, without its `- Entry: ` lead; `entry` is entry_state_at for the same "
    "row and time. `sentences`: the card's own lines with their tags taken off, and the "
    "label every surface gives the confluence scan. The website's page model must print "
    "the same text."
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


def row_cases(snapshot: dict) -> list[tuple[str, str, dict, int]]:
    """Rows of the snapshot, as they are and altered, each with a time to ask at."""
    rows = {row["symbol"]: row for row in snapshot["rows"]}
    now = snapshot["now_ms"]
    deadline = rows[OPEN]["entry_open_until_ms"]
    other = {recipe.LONG: recipe.SHORT, recipe.SHORT: recipe.LONG}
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
    return cases


def judgements(snapshot: dict) -> dict:
    """The snapshot's own readers, asked about its rows at named times."""
    rows = {row["symbol"]: row for row in snapshot["rows"]}
    now, until = snapshot["now_ms"], snapshot["fresh_until_ms"]
    cases = row_cases(snapshot)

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
        "words": words(snapshot),
    }


#: Prices beside the snapshot's own: each side of every change of precision,
#: values that sit exactly half way between two printed digits (the formatter
#: rounds those to the even digit), a missing value, and text that is not a
#: number. All as the snapshot writes a number: plain decimal text.
PRICE_EDGES = (
    "100", "99.99995", "99.999949", "1", "0.999995", "0.99999", "0.01", "0.0099999",
    "0.0001", "0.00009999", "0.0000102", "0.0000098", "0", "-0", "-0.0000000001", "-5", "-0.5",
    "43250.5", "1000", "999.995", "1234567.891", "990000000000000000000",
    "100.125", "100.375", "2.03125", "2.09375", "0.015625", "0.046875", "0.0078125",
    "0.0000000049", "0.000000005", None, "", "abc", "nan",
)
PERCENT_EDGES = ("0", "1.79", "0.125", "0.375", "100", "12.345", "0.005", "-0.5", None, "", "abc", "nan")
REASONS = (
    {"reason": "stale_data"}, {"reason": "insufficient_history"}, {"reason": "no_signal"},
    {"reason": "not_read"}, {"reason": "read_failed"},
    {"reason": "read_failed", "detail": "ConnectionError"},
    {"reason": "read_failed", "detail": ""}, {"reason": "read_failed", "detail": None},
    {"reason": "read_failed", "detail": 5},
    {"reason": "anything"}, {"reason": None}, {},
)
TRENDS = ({"trend": "long"}, {"trend": "short"}, {"trend": None}, {"trend": "flat"},
          {"trend": True}, {})

ENTRY_LEAD = "- Entry: "


def plain(text: str) -> str:
    """A card line as the words a person reads: tags off, entities back."""
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def words(snapshot: dict) -> dict:
    """What the Telegram cards print for the values a page prints too."""
    rows = {row["symbol"]: row for row in snapshot["rows"]}
    read = [row for row in snapshot["rows"] if row["state"] == STATE_READ]
    minutes = snapshot["recipe"]["stale_flip_max_age_minutes"]

    prices = list(dict.fromkeys(
        [row[key] for row in read
         for key in ("close", "atr", "ut_trail", "stop_ref", "take_profit_ref")]
        + list(PRICE_EDGES)))
    percents = list(dict.fromkeys([row["atr_pct"] for row in read] + list(PERCENT_EDGES)))
    times = list(dict.fromkeys(
        [snapshot["as_of_ms"], snapshot["now_ms"], snapshot["fresh_until_ms"]]
        + [row["entry_open_until_ms"] for row in read if row["entry_open_until_ms"] is not None]
        # Midnight, a day of one digit, the end of a month, a leap day.
        + [0, 1701388800000, 1704067199999, 1709164800000, 1765030500000]))

    closed = next(row for row in read if row["entry_rule"] == "window" and row["flip_age_floor"])
    entry_cases = row_cases(snapshot) + [
        ("a closed window whose side is dated", closed["symbol"], {"flip_age_floor": False},
         snapshot["now_ms"]),
        ("a closed window whose side is not dated", closed["symbol"],
         {"flip_first_close_ms": None}, snapshot["now_ms"]),
        ("a closed window dated with a flag", closed["symbol"],
         {"flip_first_close_ms": True}, snapshot["now_ms"]),
        # Only the flag itself says "or earlier": a one is not it.
        ("a closed window whose floor is a number", closed["symbol"],
         {"flip_age_floor": 1}, snapshot["now_ms"]),
    ]
    entry = []
    for name, symbol, patch, at in entry_cases:
        row = {**rows[symbol], **patch}
        for current in (True, False):
            line = cards.entry_line(row, at, current, minutes)
            assert line.startswith(ENTRY_LEAD), line
            entry.append({
                "name": f"{name}, {'current' if current else 'not current'}",
                "symbol": symbol, "patch": patch, "at_ms": at, "current": current,
                "minutes": minutes, "entry": entry_state_at(row, at),
                "text": plain(line[len(ENTRY_LEAD):])})

    banner = plain(cards.not_current_line(snapshot))
    lead = "\u26a0\ufe0f "
    assert banner.startswith(lead), banner
    return {
        "_note": WORDS_NOTE,
        "price": [{"value": value, "text": fmt_price(value)} for value in prices],
        "percent": [{"value": value, "text": cards.percent_text(value)} for value in percents],
        "clock": [{"ms": ms, "clock": cards.clock_text(ms), "day_clock": cards.day_clock_text(ms)}
                  for ms in times],
        "unread": [{"row": row, "text": plain(cards.unread_reason(row))} for row in REASONS],
        "trend": [{"row": row, "text": cards.trend_word(row)} for row in TRENDS],
        "entry": entry,
        "sentences": {
            "places_nothing": plain(cards.PLACES_NOTHING),
            "reference_levels": plain(cards.REFERENCE_LEVELS),
            "not_current": {"as_of_ms": snapshot["as_of_ms"], "text": banner[len(lead):]},
            "confluence_label": CONFLUENCE_LABEL,
        },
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


def test_the_words_cover_every_kind_of_text_a_card_prints():
    """A table of round prices could not tell a formatter that rounds half way
    values to the even digit from one that rounds them up, and one where every
    entry were closed could not tell the sentences apart."""
    held = json.loads(FIXTURE.read_text(encoding="utf-8"))["judgements"]["words"]
    price = {case["value"]: case["text"] for case in held["price"]}
    assert len(price) == len(held["price"]), "every value is asked once"
    dash = "\u2014"

    # Every precision the formatter has, the separator, and a value that is not one.
    assert {len(text.split(".")[1]) for text in price.values() if "." in text} == {2, 4, 5, 6, 8}
    assert price["1234567.891"] == "$1,234,567.89"
    assert price[None] == price["abc"] == price[""] == dash
    # Each side of each change of precision.
    assert (price["100"], price["99.99995"]) == ("$100.00", "$99.9999")
    assert (price["1"], price["0.999995"]) == ("$1.0000", "$0.99999")
    assert (price["0.01"], price["0.0099999"]) == ("$0.01000", "$0.010000")
    assert (price["0.0001"], price["0.00009999"]) == ("$0.000100", "$0.00009999")
    # Exactly half way: to the even digit, down and up, at each precision that can meet one.
    assert (price["100.125"], price["100.375"]) == ("$100.12", "$100.38")
    assert (price["2.03125"], price["2.09375"]) == ("$2.0312", "$2.0938")
    assert (price["0.015625"], price["0.046875"]) == ("$0.01562", "$0.04688")
    assert price["0.0078125"] == "$0.007812"
    # Zero and below are printed as they are, sign included.
    assert (price["0"], price["-0"], price["-5"]) == ("$0.000000", "$-0.000000", "$-5.000000")

    percent = {case["value"]: case["text"] for case in held["percent"]}
    assert (percent["0.125"], percent["0.375"], percent[None]) == ("0.12%", "0.38%", dash)

    clocks = {case["ms"]: case for case in held["clock"]}
    assert clocks[1765030500000] == {
        "ms": 1765030500000, "clock": "14:15 UTC", "day_clock": "6 Dec 14:15 UTC"}
    assert clocks[1709164800000]["day_clock"] == "29 Feb 00:00 UTC"
    assert clocks[1704067199999]["day_clock"] == "31 Dec 23:59 UTC"

    assert len({case["text"] for case in held["unread"]}) == 7, "five reasons, a detail, none"
    assert {case["text"] for case in held["trend"]} == {"up", "down", "unread"}

    entry = {case["text"] for case in held["entry"]}
    starts = ("open until ", "not offered ", "closed. ", "none. ", "the flip could not be dated",
              "not on record.")
    for start in starts:
        assert any(text.startswith(start) for text in entry), start
    assert all(text.startswith(starts) for text in entry), "and no sentence beside those"
    closed = {text for text in entry if text.startswith("closed. ")}
    assert any(text.endswith(" or earlier.") for text in closed), "a side older than the candles"
    assert any(" has shown since " in text and not text.endswith(" or earlier.") for text in closed)
    assert any(" has shown since " not in text for text in closed), "and one nobody dated"
    # The same row and time, on a reading that is current and one that is not.
    by_name = {case["name"]: case for case in held["entry"]}
    assert len(by_name) == len(held["entry"])
    assert by_name["an open window at its deadline, current"]["text"].startswith("open until ")
    assert by_name["an open window at its deadline, not current"]["text"].startswith("not offered ")
    assert {case["entry"] for case in held["entry"]} == {
        "entry_open", "close_only_stale_flip", "close_only_non_crypto",
        "entry_open_age_unknown", None}

    sentences = held["sentences"]
    assert sentences["confluence_label"] == "Deep scan (confluence)"
    assert sentences["places_nothing"] == "Signals only: no order is placed from this."
    assert "<" not in "".join(text for text in sentences.values() if isinstance(text, str))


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
