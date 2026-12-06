"""The keeper loop of the admin v2.1 path: what it repeats, and what it says once.

``desk.keep`` is the pass and the desk suite drives it. Here: the loop
around it and the filter that decides what is worth a message.

* an event is told once while it stays the same, and again when it changes
  or comes back;
* a position without a stop is told again every ten minutes for as long as
  it has none;
* a failed pass or a failed delivery does not end the loop;
* with the switch unset a pass reads nothing at all.
"""
from __future__ import annotations

import asyncio

import pytest

from bot.core.v21_trade import book, desk, keeper
from tests.test_v21_trade_desk import ALICE, BOB, DEMO_ENV, World


def event(word: str, admin: str = ALICE, ticket: str = "t1", state: str = book.STATE_OPEN,
          base: str = "BTC") -> dict:
    return {"admin": admin, "word": word,
            "record": {"ticket": ticket, "base": base, "size": "0.0003", "state": state}}


def told(events: list[dict], said: dict) -> list[tuple[str, str]]:
    return [(admin, line.split(":", 1)[1].strip()[:24])
            for admin, line in keeper.fresh_lines(events, said)]


# --- what is worth saying ----------------------------------------------------------------------


def test_an_event_is_told_once_while_it_stays_the_same():
    said: dict = {}
    first = keeper.fresh_lines([event("closing_failed")], said)
    assert [admin for admin, _ in first] == [ALICE]
    assert first[0][1].startswith("v2.1: the BTC close is still not confirmed")
    for _ in range(5):
        assert keeper.fresh_lines([event("closing_failed")], said) == []


def test_a_changed_word_is_told():
    said: dict = {}
    assert len(keeper.fresh_lines([event("closing_failed")], said)) == 1
    assert len(keeper.fresh_lines([event("closing_closed")], said)) == 1


def test_trouble_that_went_away_and_came_back_is_told_again():
    said: dict = {}
    assert len(keeper.fresh_lines([event("closing_failed")], said)) == 1
    assert keeper.fresh_lines([], said) == []
    assert said == {}, "what a pass no longer reports is forgotten"
    assert len(keeper.fresh_lines([event("closing_failed")], said)) == 1


def test_each_admin_and_each_position_is_told_its_own():
    said: dict = {}
    events = [event("stop_replaced", ALICE, "t1"), event("stop_replaced", ALICE, "t2", base="ETH"),
              event("stop_replaced", BOB, "t3")]
    lines = keeper.fresh_lines(events, said)
    assert [admin for admin, _ in lines] == [ALICE, ALICE, BOB]
    assert "ETH" in lines[1][1] and "BTC" in lines[0][1]
    assert keeper.fresh_lines(events, said) == []


def test_a_position_without_a_stop_is_told_again_every_ten_minutes():
    """One message can be missed. A position with no stop is the one state not to miss."""
    assert keeper.REMIND_PASSES * keeper.KEEP_EVERY_S == 600
    said: dict = {}
    unprotected = [event("unprotected_unprotected", state=book.STATE_UNPROTECTED)]
    passes = [len(keeper.fresh_lines(unprotected, said))
              for _ in range(2 * keeper.REMIND_PASSES + 1)]
    assert passes[0] == 1
    assert [i for i, n in enumerate(passes) if n] == [0, keeper.REMIND_PASSES,
                                                      2 * keeper.REMIND_PASSES]


def test_a_word_that_is_not_about_a_missing_stop_is_not_repeated():
    said: dict = {}
    for word, state in (("closing_failed", book.STATE_CLOSING),
                        (desk.WORD_NOT_ON_ALLOWLIST, None)):
        ev = [event(word, state=state)] if state else [{"admin": ALICE, "word": word}]
        passes = [len(keeper.fresh_lines(ev, said)) for _ in range(3 * keeper.REMIND_PASSES)]
        assert sum(passes) == 1, word
        said.clear()


def test_an_event_with_nobody_to_tell_is_logged_and_not_delivered(caplog):
    said: dict = {}
    with caplog.at_level("WARNING", logger=keeper.log.name):
        assert keeper.fresh_lines([{"admin": "", "word": desk.WORD_BOOK_UNREADABLE}], said) == []
        assert keeper.fresh_lines([{"admin": "", "word": desk.WORD_BOOK_UNREADABLE}], said) == []
    assert [r.getMessage() for r in caplog.records] == [
        "v2.1 keeper: book_unreadable (no one to tell)"], "and it is logged once, not every pass"


def test_a_word_this_build_cannot_put_into_words_is_logged_not_sent(caplog):
    with caplog.at_level("WARNING", logger=keeper.log.name):
        assert keeper.fresh_lines([event("something_new")], {}) == []
    assert "something_new" in caplog.records[0].getMessage()


def test_an_admin_whose_book_cannot_be_read_is_told_so():
    lines = keeper.fresh_lines([{"admin": ALICE, "word": desk.WORD_BOOK_UNREADABLE}], {})
    assert len(lines) == 1 and lines[0][0] == ALICE
    assert "book could not be read" in lines[0][1]


# --- the loop ----------------------------------------------------------------------------------


class _Stop(Exception):
    pass


def _pauses(n: int):
    """A pause that lets ``n`` passes run and then cancels the loop."""
    seen: list[float] = []

    async def pause(seconds: float) -> None:
        seen.append(seconds)
        if len(seen) >= n:
            raise asyncio.CancelledError
    return pause, seen


async def test_the_loop_passes_tells_and_waits_half_a_minute(tmp_path):
    w = World(tmp_path, env=DEMO_ENV, demo=True)
    done = await w.open()
    w.fake.stops.clear()                      # the stop is gone at the venue
    delivered: list[tuple[str, str]] = []

    async def deliver(admin: str, line: str) -> None:
        delivered.append((admin, line))

    pause, seen = _pauses(3)
    with pytest.raises(asyncio.CancelledError):
        await keeper.run_keeper(w.desk, deliver, pause=pause)

    assert seen == [keeper.KEEP_EVERY_S] * 3
    assert delivered == [(ALICE, "v2.1: the BTC stop was missing at Bitget and was placed again.")]
    assert len(w.fake.stops) == 1, "and it was placed again once, not three times"
    assert w.records()[done["record"]["ticket"]]["state"] == book.STATE_OPEN


async def test_a_pass_that_fails_is_logged_by_its_class_and_the_loop_goes_on(
        tmp_path, monkeypatch, caplog):
    w = World(tmp_path, env=DEMO_ENV, demo=True)
    calls: list[int] = []

    async def keep(_held):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("the reason, with a secret in it")
        return []

    monkeypatch.setattr(desk, "keep", keep)
    pause, _ = _pauses(3)
    with caplog.at_level("WARNING", logger=keeper.log.name), pytest.raises(
            asyncio.CancelledError):
        await keeper.run_keeper(w.desk, lambda *_: None, pause=pause)  # type: ignore[arg-type]

    assert len(calls) == 3
    said = [r.getMessage() for r in caplog.records]
    assert said == ["v2.1 keeper pass failed: RuntimeError"]
    assert "secret" not in " ".join(said)


async def test_a_notice_that_cannot_be_delivered_does_not_stop_the_others(tmp_path, monkeypatch):
    w = World(tmp_path, env=DEMO_ENV, demo=True)

    async def keep(_held):
        return [event("stop_replaced", ALICE, "t1"), event("stop_replaced", BOB, "t2")]

    monkeypatch.setattr(desk, "keep", keep)
    got: list[str] = []

    async def deliver(admin: str, line: str) -> None:
        if admin == ALICE:
            raise ConnectionError("telegram is down")
        got.append(admin)

    pause, _ = _pauses(1)
    with pytest.raises(asyncio.CancelledError):
        await keeper.run_keeper(w.desk, deliver, pause=pause)
    assert got == [BOB]


async def test_cancelling_during_a_pass_ends_the_loop(tmp_path, monkeypatch):
    w = World(tmp_path, env=DEMO_ENV, demo=True)

    async def keep(_held):
        raise asyncio.CancelledError

    monkeypatch.setattr(desk, "keep", keep)

    async def never(_seconds: float) -> None:
        raise AssertionError("a cancelled pass went on to wait")

    with pytest.raises(asyncio.CancelledError):
        await keeper.run_keeper(w.desk, lambda *_: None, pause=never)  # type: ignore[arg-type]


async def test_with_the_switch_unset_a_pass_reads_nothing_at_all(tmp_path):
    """Off is off for the keeper too: no venue, no key, no book, not even the
    process's Bitget environment."""
    w = World(tmp_path, env={}, demo=True)
    asked: list[str] = []

    def sandbox():
        asked.append("sandbox")
        return True

    w.desk.deps.sandbox = sandbox
    pause, _ = _pauses(4)
    with pytest.raises(asyncio.CancelledError):
        await keeper.run_keeper(w.desk, lambda *_: None, pause=pause)  # type: ignore[arg-type]

    assert asked == [] and w.read == []
    assert not w.book_path.exists() and not w.kill_path.exists()
    assert [r for fake in w.fakes for r in fake.requests] == []


async def test_with_the_switch_set_the_same_pass_does_ask(tmp_path):
    """The other arm: the pass above is quiet because of the switch, not because it never asks."""
    w = World(tmp_path, env=DEMO_ENV, demo=True)
    asked: list[str] = []

    def sandbox():
        asked.append("sandbox")
        return True

    w.desk.deps.sandbox = sandbox
    pause, _ = _pauses(2)
    with pytest.raises(asyncio.CancelledError):
        await keeper.run_keeper(w.desk, lambda *_: None, pause=pause)  # type: ignore[arg-type]
    assert asked == ["sandbox", "sandbox"]
