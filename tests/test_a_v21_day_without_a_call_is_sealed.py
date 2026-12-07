"""A v2.1 day without a call is sealed too, so a track record cannot drop a
day and pass the gap off as a quiet one (bot/core/v21_receipts.py, Provable
Calls v13 on the website).

Driven, not scanned. The day is what the real feed hands its record hook over
2023-12-01 in the shaped market the feed suite uses (every market climbs,
nothing flips), recorded once and replayed into the real hook, so every row is
one the feed made and every side is the one its flip record held:

* the switch: off, nothing is tallied and nothing is asked;
* a day read in full, every market on one side throughout and at the close
  before it, with no flip announced, is claimed once, an hour after it ends,
  when no flip of it can still be sealed;
* a day with an announced flip, a close not read in full, a side that changed
  with no flip on the tally, or no reading of the close before it, is not
  claimed; a market a message never announces neither blocks nor counts;
* a flip the tally lost to a failed write is not lost: its side change
  blocks the day even when the website holds no seal for it either;
* the website's answer settles the day (sealed, or refused for good) or it
  is asked again at the next reading, and only inside the window it opens;
* the tally is the bot's own state file: written through the store that
  never writes over a file it cannot read, kept for three days, and cleaned
  by the harness; a tally that cannot be written costs no flip its seal; the
  claim runs on a thread of its own and never holds the feed.

Nothing here reaches the network: the website is a stand-in.
"""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from bot.core import v21_receipts
from bot.core.v21 import feed, recipe, snapshot
from bot.utils import website_sync
from bot.utils.json_store import StoreUnreadable
from bot.utils.paths import state_path
from tests.test_a_v21_flip_is_sealed_before_it_is_sent import SEAL, Website, sealed_for
from tests.test_v21_signal_rules import T_CRASH, T_UP

CHECK = recipe.CHECK_MS
DAY_MS = 24 * 60 * 60 * 1000
DAY_D = "2023-12-01"
#: The close at 00:00 that ends the day: its last.
END_D = int(datetime(2023, 12, 2, tzinfo=UTC).timestamp() * 1000)
#: The close before the day: 00:00 on the day, the day before's last.
FIRST = END_D - 96 * CHECK
#: The first close an hour after the day ended: no flip of it can still be sealed.
CLAIM_AT = END_D + 4 * CHECK
NO_CALL_SEAL = "cd" * 32
SEALED_AT = "2023-12-02T01:00:21.000Z"


@pytest.fixture(scope="module")
def quiet_day() -> list[tuple[int, list[dict], list[dict]]]:
    """What the real feed hands its record hook from the close before
    2023-12-01 to an hour and a half after it: ``(close_ms, rows, flips)``."""
    from tests.test_v21_feed import CandleOnlyExchange, shaped_paths

    seen: list[tuple[int, list[dict], list[dict]]] = []

    async def hook(close_ms, rows, flips):
        seen.append((close_ms, copy.deepcopy(rows), copy.deepcopy(flips)))

    async def run(exchange, record):
        state = feed.FeedState()

        async def get():
            return exchange

        for close in range(FIRST, END_D + 7 * CHECK, CHECK):
            exchange.now_ms = close + 20_000
            await feed.refresh_feed(state, get, now_ms=close + 20_000, record_path=record,
                                    on_record=hook)

    with pytest.MonkeyPatch.context() as mp, tempfile.TemporaryDirectory() as tmp:
        mp.setattr(recipe, "CRYPTO_SYMBOLS", ("BTCUSDT", "ETHUSDT"))
        mp.setattr(recipe, "NON_CRYPTO_SYMBOLS", ("XAUUSDT",))
        exchange = CandleOnlyExchange(shaped_paths(("BTCUSDT", "ETHUSDT", "XAUUSDT")), FIRST)
        asyncio.run(run(exchange, Path(tmp) / "flips.json"))
    return seen


def test_the_recorded_day_is_the_state_the_tests_name(quiet_day):
    """A fixture must be able to produce the state it names: every close of
    the day and the one before it, every market read, all long, no flip."""
    closes = [close for close, _rows, _flips in quiet_day]
    assert closes == list(range(FIRST, END_D + 7 * CHECK, CHECK))
    for _close, rows, flips in quiet_day:
        assert flips == []
        assert [(r["symbol"], r["tier"], r["state"], r["acted_side"]) for r in rows] == [
            ("BTCUSDT", "crypto", "read", "long"), ("ETHUSDT", "crypto", "read", "long"),
            ("XAUUSDT", "non_crypto", "read", "long")]


@pytest.fixture
def tally(monkeypatch, tmp_path) -> Path:
    path = tmp_path / "v21_receipts.json"
    monkeypatch.setattr(v21_receipts, "tally_path", lambda: path)
    return path


def settle_claims() -> None:
    """Wait for every claim a reading started: each runs on a thread of its own."""
    for thread in threading.enumerate():
        if thread.name.startswith("v21-no-call-"):
            thread.join(10)
            assert not thread.is_alive(), f"{thread.name} did not finish"


async def replay(readings, *, upto: int | None = None) -> None:
    """Hand each reading to the real hook, in order, as the feed does."""
    for close_ms, rows, flips in readings:
        if upto is not None and close_ms > upto:
            break
        await v21_receipts.on_record(close_ms, copy.deepcopy(rows), copy.deepcopy(flips))
        settle_claims()


def at(readings, close_ms):
    """The readings of one close."""
    return [r for r in readings if r[0] == close_ms]


def moved(reading, close_ms):
    """One reading's rows handed in as another close's."""
    return (close_ms, reading[1], reading[2])


def edited(readings, close_ms, edit):
    """``readings`` with the reading of ``close_ms`` changed by ``edit(rows, flips)``."""
    out = []
    for close, rows, flips in readings:
        rows, flips = copy.deepcopy(rows), copy.deepcopy(flips)
        if close == close_ms:
            edit(rows, flips)
        out.append((close, rows, flips))
    return out


def turned(readings, from_close, symbol="BTCUSDT", *, announced=True):
    """``symbol`` goes short at ``from_close`` and stays short. With
    ``announced`` the flip is on that reading, as the feed hands it over."""
    out = []
    for close, rows, flips in readings:
        rows, flips = copy.deepcopy(rows), copy.deepcopy(flips)
        if close >= from_close:
            for row in rows:
                if row["symbol"] == symbol:
                    row["side"] = row["acted_side"] = recipe.SHORT
        if close == from_close and announced:
            row = next(r for r in rows if r["symbol"] == symbol)
            flips.append({"symbol": symbol, "base": row["base"], "tier": row["tier"],
                          "from_side": recipe.LONG, "side": recipe.SHORT, "bar_ts": row["bar_ts"],
                          "as_of_ms": close, "row": dict(row)})
        out.append((close, rows, flips))
    return out


def unread(symbol):
    def edit(rows, _flips):
        i = next(i for i, r in enumerate(rows) if r["symbol"] == symbol)
        rows[i] = snapshot.unread_row(symbol, snapshot.REASON_READ_FAILED, "TimeoutError")
    return edit


def sealed_day(data) -> website_sync.SyncAnswer:
    return website_sync.SyncAnswer(200, {"ok": True, "claim": {
        "day": data["day"], "key": "nocall:" + data["day"], "seal": NO_CALL_SEAL,
        "sealed_at": SEALED_AT, "existing": False}})


def claimed(site) -> list[dict]:
    return [body for path, body, _held in site.calls if path == v21_receipts.NO_CALL_PATH]


def held(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def verdict(path: Path, day: str = DAY_D, close_ms: int = CLAIM_AT) -> str | None:
    return v21_receipts.day_verdict(held(path)["days"], day, close_ms)


SEALED = {"state": "sealed", "key": "nocall:" + DAY_D, "seal": NO_CALL_SEAL, "sealed_at": SEALED_AT}


# ── where a close falls ──────────────────────────────────────────────────────


def test_a_close_belongs_to_the_day_its_candle_opened_on():
    """The website's rule (dayOfClose): the close at 00:00 ends the day before."""
    assert (v21_receipts.day_of_close(END_D), v21_receipts.close_index(END_D)) == (DAY_D, 95)
    assert (v21_receipts.day_of_close(END_D + CHECK), v21_receipts.close_index(END_D + CHECK)) == ("2023-12-02", 0)
    assert (v21_receipts.day_of_close(FIRST), v21_receipts.close_index(FIRST)) == ("2023-11-30", 95)
    assert v21_receipts.end_of_day_ms(DAY_D) == END_D


def test_the_tally_is_a_state_file_the_harness_cleans():
    import conftest

    assert v21_receipts.tally_path() == state_path("data/v21_receipts.json")
    assert "data/v21_receipts.json" in conftest._STATE_FILES


# ── the switch ───────────────────────────────────────────────────────────────


async def test_off_nothing_is_tallied_and_nothing_is_asked(quiet_day, tally, monkeypatch):
    monkeypatch.delenv(v21_receipts.FLAG, raising=False)
    site = Website(monkeypatch)
    await replay(quiet_day)
    assert site.calls == []
    assert not tally.exists()


# ── a quiet day ──────────────────────────────────────────────────────────────


async def test_a_day_read_in_full_without_a_flip_is_claimed_an_hour_after_it_ends(
        quiet_day, tally, monkeypatch):
    monkeypatch.setenv(v21_receipts.FLAG, "1")
    site = Website(monkeypatch, **{"no-call": sealed_day})
    await replay(quiet_day, upto=CLAIM_AT - CHECK)
    assert claimed(site) == [], "not while a flip of the day could still be sealed"
    assert verdict(tally, close_ms=CLAIM_AT - CHECK) == "too_early"
    assert verdict(tally) is None, "complete, one side throughout, no flip"

    await replay(at(quiet_day, CLAIM_AT))
    assert claimed(site) == [{"day": DAY_D, "closes_read": 96}]
    assert claimed(site) == [v21_receipts.no_call_request(DAY_D)]
    assert held(tally)["days"][DAY_D]["claim"] == SEALED

    await replay([r for r in quiet_day if r[0] > CLAIM_AT])
    assert len(claimed(site)) == 1, "a settled day is not asked again"
    assert verdict(tally) == "settled"
    # The day before was read at its last close only.
    assert verdict(tally, "2023-11-30", END_D - DAY_MS + 4 * CHECK) == "incomplete"


async def test_an_announced_flip_blocks_the_day_and_a_close_only_market_does_not(
        quiet_day, tally, monkeypatch):
    monkeypatch.setenv(v21_receipts.FLAG, "1")
    site = Website(monkeypatch, seal=sealed_for, **{"no-call": sealed_day})
    await replay(turned(quiet_day, FIRST + 40 * CHECK))
    assert claimed(site) == []
    assert verdict(tally) == "calls"
    assert held(tally)["days"][DAY_D]["flips"] == 1
    assert [p for p, _b, _h in site.calls] == [v21_receipts.SEAL_PATH], "the flip itself was sealed"

    # Gold is close-only: its flip is on the board, never in a message, and a
    # day without a message is a day without a call.
    tally.unlink()
    site.calls.clear()
    await replay(turned(quiet_day, FIRST + 40 * CHECK, "XAUUSDT"))
    assert claimed(site) == [{"day": DAY_D, "closes_read": 96}]
    assert held(tally)["days"][DAY_D]["flips"] == 0


async def test_a_close_not_read_in_full_blocks_the_day(quiet_day, tally, monkeypatch):
    monkeypatch.setenv(v21_receipts.FLAG, "1")
    site = Website(monkeypatch, **{"no-call": sealed_day})
    await replay(edited(quiet_day, FIRST + 50 * CHECK, unread("BTCUSDT")))
    assert claimed(site) == []
    assert verdict(tally) == "incomplete"
    missing = str(v21_receipts.close_index(FIRST + 50 * CHECK))
    assert missing not in held(tally)["days"][DAY_D]["closes"], "the close not read in full is not on the tally"
    assert len(held(tally)["days"][DAY_D]["closes"]) == 95

    tally.unlink()
    await replay(edited(quiet_day, FIRST + 50 * CHECK, unread("XAUUSDT")))
    assert claimed(site) == [{"day": DAY_D, "closes_read": 96}], "a market no message announces is not one it read"


async def test_a_retry_that_reads_the_rest_of_a_close_completes_it(quiet_day, tally, monkeypatch):
    monkeypatch.setenv(v21_receipts.FLAG, "1")
    site = Website(monkeypatch, **{"no-call": sealed_day})
    close = FIRST + 50 * CHECK
    (complete,) = at(quiet_day, close)
    (partial,) = at(edited(quiet_day, close, unread("ETHUSDT")), close)
    i = quiet_day.index(complete)
    # Read in part, then in full on the retry; or in full, then in part after a
    # restart inside the same close: a partial reading never undoes a full one.
    for order, words in (([partial, complete], "in part, then in full"),
                         ([complete, partial], "in full, then in part")):
        if tally.exists():
            tally.unlink()
        site.calls.clear()
        await replay([*quiet_day[:i], *order, *quiet_day[i + 1:]])
        assert claimed(site) == [{"day": DAY_D, "closes_read": 96}], words


async def test_a_side_that_changed_with_no_flip_on_the_tally_blocks_the_day(
        quiet_day, tally, monkeypatch):
    monkeypatch.setenv(v21_receipts.FLAG, "1")
    site = Website(monkeypatch, **{"no-call": sealed_day})
    for changed_at in (FIRST + 30 * CHECK, FIRST + CHECK):
        if tally.exists():
            tally.unlink()
        await replay(turned(quiet_day, changed_at, announced=False))
        assert verdict(tally) == "sides_changed", changed_at
    # The close before the day is what its first close is compared with.
    tally.unlink()
    await replay([r for r in quiet_day if r[0] != FIRST])
    assert verdict(tally) == "no_close_before"
    assert claimed(site) == []


async def test_a_close_read_in_full_twice_on_two_sets_of_sides_is_taken_as_neither(
        quiet_day, tally, monkeypatch):
    """The flip record replaced inside a close: the close's later reading
    matches its neighbours, and the earlier one still counts against the day."""
    monkeypatch.setenv(v21_receipts.FLAG, "1")
    site = Website(monkeypatch, **{"no-call": sealed_day})
    close = FIRST + 70 * CHECK
    (full,) = at(quiet_day, close)
    (other,) = at(turned(quiet_day, close, announced=False), close)
    i = quiet_day.index(full)
    await replay([*quiet_day[:i], other, *quiet_day[i:]])
    assert held(tally)["days"][DAY_D]["closes"][str(v21_receipts.close_index(close))] == v21_receipts.MIXED
    assert verdict(tally) == "sides_changed"
    assert claimed(site) == []


async def test_a_flip_the_tally_lost_to_a_failed_write_still_blocks_the_day(
        quiet_day, tally, monkeypatch, caplog):
    """The flip's reading could not be written, the website was unreachable
    for its seal, and the close was read again after a restart, which finds
    no flip: the flip record already holds it. The day has no flip on the
    tally and none on the website, and is still not claimed, because the
    side on record changed."""
    monkeypatch.setenv(v21_receipts.FLAG, "1")
    site = Website(monkeypatch, seal=website_sync.SyncAnswer(None, fault="URLError"),
                   **{"no-call": sealed_day})
    close = FIRST + 60 * CHECK
    flipped = turned(quiet_day, close)
    (with_flip,) = at(flipped, close)
    real = v21_receipts.update_json_store

    def fails(*a, **kw):
        raise OSError("disk")

    i = flipped.index(with_flip)
    await replay(flipped[:i])
    monkeypatch.setattr(v21_receipts, "update_json_store", fails)
    with caplog.at_level(logging.WARNING, logger=v21_receipts.logger.name):
        await replay([with_flip])
    assert "v2.1 no-call tally not written: OSError" in caplog.text
    monkeypatch.setattr(v21_receipts, "update_json_store", real)
    await replay([(close, with_flip[1], []), *flipped[i + 1:]])

    days = held(tally)["days"]
    assert days[DAY_D]["flips"] == 0, "the flip is not on the tally"
    assert all(str(n) in days[DAY_D]["closes"] for n in range(96)), "every close was read in full"
    assert verdict(tally) == "sides_changed"
    assert claimed(site) == []


# ── the website's answer ─────────────────────────────────────────────────────


def no_call(claim):
    return website_sync.SyncAnswer(200, {"ok": True, "claim": claim})


@pytest.mark.parametrize("first, settled", [
    (sealed_day, SEALED),
    (no_call({"day": DAY_D, "error": "day_has_calls", "calls": 1}), {"state": "refused", "why": "day_has_calls"}),
    (no_call({"day": DAY_D, "error": "late"}), {"state": "refused", "why": "late"}),
    (website_sync.SyncAnswer(400), {"state": "refused", "why": "bad_request"}),
    (no_call({"day": DAY_D, "error": "too_early"}), None),
    (website_sync.SyncAnswer(404), None),
    (website_sync.SyncAnswer(503), None),
    (website_sync.SyncAnswer(None, fault="URLError"), None),
    (no_call({"day": DAY_D, "key": "nocall:2023-11-30", "seal": NO_CALL_SEAL, "sealed_at": SEALED_AT}), None),
    (no_call({"day": DAY_D, "key": "nocall:" + DAY_D, "seal": NO_CALL_SEAL[:12], "sealed_at": SEALED_AT}), None),
    (no_call({"day": DAY_D, "key": "nocall:" + DAY_D, "seal": NO_CALL_SEAL.upper(), "sealed_at": SEALED_AT}), None),
    (no_call({"day": "2023-11-30", "key": "nocall:" + DAY_D, "seal": NO_CALL_SEAL, "sealed_at": SEALED_AT}), None),
    (no_call({"day": DAY_D, "key": "nocall:" + DAY_D, "seal": NO_CALL_SEAL}), None),
    (website_sync.SyncAnswer(200, {"ok": True}), None),
], ids=["sealed", "day_has_calls", "late", "bad_request", "too_early", "receipts_off", "cold",
        "unreachable", "another-days-key", "short-seal", "not-hex", "another-day", "no-time", "no-claim"])
async def test_the_answer_settles_the_day_or_it_is_asked_again(
        quiet_day, tally, monkeypatch, caplog, first, settled):
    monkeypatch.setenv(v21_receipts.FLAG, "1")
    answers = [first, sealed_day]

    def answer(data):
        nxt = answers.pop(0) if len(answers) > 1 else answers[0]
        return nxt(data) if callable(nxt) else nxt

    site = Website(monkeypatch, **{"no-call": answer})
    with caplog.at_level(logging.INFO, logger=v21_receipts.logger.name):
        await replay(quiet_day, upto=CLAIM_AT)
    assert held(tally)["days"][DAY_D]["claim"] == settled
    await replay(at(quiet_day, CLAIM_AT + CHECK))
    if settled is None:
        assert len(claimed(site)) == 2, "asked again at the next reading"
        assert held(tally)["days"][DAY_D]["claim"] == SEALED
        assert f"v2.1 no-call for {DAY_D} not settled" in caplog.text
    else:
        assert len(claimed(site)) == 1, "a settled day is asked nothing more"
        if settled["state"] == "refused":
            assert f"v2.1 no-call for {DAY_D} refused: {settled['why']}" in caplog.text


async def test_the_first_answer_for_a_day_is_the_one_kept(quiet_day, tally, monkeypatch):
    """A second claim thread for the same day (a reading while the first one
    waits) cannot write over the answer already on the tally."""
    monkeypatch.setenv(v21_receipts.FLAG, "1")
    Website(monkeypatch, **{"no-call": sealed_day})
    await replay(quiet_day, upto=CLAIM_AT)
    before = tally.read_text(encoding="utf-8")
    assert v21_receipts._record_claim(DAY_D, {"state": "refused", "why": "late"}) is False
    assert held(tally)["days"][DAY_D]["claim"] == SEALED
    assert tally.read_text(encoding="utf-8") == before, "nothing was written"
    assert v21_receipts._record_claim("2023-11-01", {"state": "refused", "why": "late"}) is False, (
        "a day no longer kept is not made again for an answer")


async def test_a_day_is_claimed_only_inside_the_window_the_website_opens(quiet_day, tally, monkeypatch):
    """The bot was down from the end of the day: back in time, or too late."""
    monkeypatch.setenv(v21_receipts.FLAG, "1")
    site = Website(monkeypatch, **{"no-call": sealed_day})
    last = quiet_day[-1]
    await replay(quiet_day, upto=END_D)
    await replay([moved(last, END_D + DAY_MS)])
    assert claimed(site) == [] and verdict(tally, close_ms=END_D + DAY_MS) == "late"
    await replay([moved(last, END_D + DAY_MS - CHECK)])
    assert claimed(site) == [{"day": DAY_D, "closes_read": 96}], "the last close inside the window"


async def test_the_tally_keeps_three_days(quiet_day, tally, monkeypatch):
    monkeypatch.setenv(v21_receipts.FLAG, "1")
    Website(monkeypatch, **{"no-call": sealed_day})
    last = quiet_day[-1]
    await replay(quiet_day[:3])
    assert sorted(held(tally)["days"]) == ["2023-11-30", DAY_D]
    await replay([moved(last, END_D + CHECK)])
    assert sorted(held(tally)["days"]) == ["2023-11-30", DAY_D, "2023-12-02"]
    await replay([moved(last, END_D + DAY_MS + CHECK)])
    assert sorted(held(tally)["days"]) == [DAY_D, "2023-12-02", "2023-12-03"], (
        "a reading on 2023-12-03 keeps that day and the two before it")


# ── the tally's own failures ─────────────────────────────────────────────────


async def test_an_unreadable_tally_claims_nothing_and_is_never_written_over(
        quiet_day, tally, monkeypatch, caplog):
    monkeypatch.setenv(v21_receipts.FLAG, "1")
    site = Website(monkeypatch, **{"no-call": sealed_day})
    for text in ("{not json", json.dumps({"v": 99, "days": {}}),
                 json.dumps({"v": 1, "days": {DAY_D: {"closes": {}, "flips": "0", "claim": None}}})):
        tally.write_text(text, encoding="utf-8")
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=v21_receipts.logger.name):
            await replay(quiet_day)
        assert tally.read_text(encoding="utf-8") == text, "never written over"
        assert "v2.1 no-call tally not written: StoreUnreadable" in caplog.text
        assert claimed(site) == []
    with pytest.raises(StoreUnreadable):
        v21_receipts.claim_days(CLAIM_AT)


async def test_a_tally_that_cannot_be_written_costs_no_flip_its_seal(monkeypatch, tally):
    monkeypatch.setenv(v21_receipts.FLAG, "1")

    def fails(*a, **kw):
        raise OSError("disk")

    monkeypatch.setattr(v21_receipts, "update_json_store", fails)
    site = Website(monkeypatch, seal=sealed_for)
    flip = {"symbol": "BTCUSDT", "base": "BTC", "tier": recipe.TIER_CRYPTO, "from_side": "long",
            "side": "short", "bar_ts": T_UP, "as_of_ms": T_CRASH, "row": {}}
    await v21_receipts.on_record(T_CRASH, [], [flip])
    assert [p for p, _b, _h in site.calls] == [v21_receipts.SEAL_PATH]
    assert flip["receipt"]["seal"] == SEAL


async def test_the_claim_runs_on_its_own_thread_and_never_holds_the_feed(quiet_day, tally, monkeypatch):
    monkeypatch.setenv(v21_receipts.FLAG, "1")
    release = threading.Event()

    def slow(data):
        release.wait(30)
        return sealed_day(data)

    site = Website(monkeypatch, **{"no-call": slow})
    await replay(quiet_day, upto=CLAIM_AT - CHECK)
    started = time.monotonic()
    (reading,) = at(quiet_day, CLAIM_AT)
    await asyncio.wait_for(v21_receipts.on_record(*copy.deepcopy(reading)), 5)
    assert time.monotonic() - started < 5
    names = [t.name for t in threading.enumerate() if t.name.startswith("v21-no-call-")]
    assert names == [f"v21-no-call-{DAY_D}"]
    release.set()
    settle_claims()
    assert claimed(site) == [{"day": DAY_D, "closes_read": 96}]
    assert held(tally)["days"][DAY_D]["claim"] == SEALED


# ── the real feed ────────────────────────────────────────────────────────────


async def test_the_feed_hands_the_tally_what_it_read_and_what_it_announced(monkeypatch, tmp_path, tally):
    """Through ``refresh_feed`` itself: the rows carry the side the flip record
    holds after the reading, and the crash's flip is on its day."""
    from tests.test_v21_feed import CandleOnlyExchange, shaped_paths

    monkeypatch.setenv(v21_receipts.FLAG, "1")
    monkeypatch.setattr(recipe, "CRYPTO_SYMBOLS", ("BTCUSDT", "ETHUSDT"))
    monkeypatch.setattr(recipe, "NON_CRYPTO_SYMBOLS", ("XAUUSDT",))
    Website(monkeypatch, seal=sealed_for)
    exchange = CandleOnlyExchange(shaped_paths(("BTCUSDT", "ETHUSDT", "XAUUSDT")), T_UP + 15_000)
    state = feed.FeedState()

    async def get():
        return exchange

    for close in (T_UP, T_CRASH):
        exchange.now_ms = close + 15_000
        await feed.refresh_feed(state, get, now_ms=close + 15_000, record_path=tmp_path / "flips.json",
                                on_record=v21_receipts.on_record)
    day = held(tally)["days"][v21_receipts.day_of_close(T_CRASH)]
    assert day["flips"] == 1
    up, crash = (day["closes"][str(v21_receipts.close_index(c))] for c in (T_UP, T_CRASH))
    assert up != crash, "BTC's side on record changed between the two closes"
