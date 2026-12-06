"""The book and the kill switch of the admin v2.1 path.

The book is the journal, the admin's own positions and the day's ledger in
one file. The caps are checked and the record written under one lock; an
order that did not fill gives its room back; one admin never reads another's
records; an unreadable book raises instead of reading as empty.
"""
from __future__ import annotations

import json
import threading
from decimal import Decimal

import pytest

from bot.core.v21 import recipe
from bot.core.v21_trade import book, flags, kill
from bot.utils.json_store import StoreUnreadable

CAPS = flags.read_caps({})  # 12 / 18 per order, 60 a day, 6 orders
DAY_MS = 1_796_515_200_000  # 2026-12-06T00:00:00Z
DAY = "2026-12-06"
ALICE, BOB = "1001", "2002"


_MARKET_OF: dict[str, str] = {}


def _record(ticket, margin="12", mode=flags.DEMO, day=DAY, symbol=None):
    """A record on a market of its own: within one test, each ticket gets a different one."""
    if symbol is None:
        markets = recipe.CRYPTO_SYMBOLS
        symbol = _MARKET_OF.setdefault(ticket, markets[len(_MARKET_OF) % len(markets)])
    return {"ticket": ticket, "mode": mode, "day": day, "symbol": symbol, "side": "long",
            "margin": margin}


@pytest.fixture(autouse=True)
def _fresh_markets():
    _MARKET_OF.clear()


@pytest.fixture()
def path(tmp_path):
    return tmp_path / "book.json"


def test_the_day_is_a_utc_day():
    assert book.utc_day(DAY_MS) == DAY
    assert book.utc_day(DAY_MS - 1) == "2026-12-05"
    assert book.utc_day(DAY_MS + 86_399_999) == DAY


def test_a_reserved_record_holds_its_margin_and_counts_as_an_order(path):
    assert book.reserve(ALICE, _record("aaaaaaaa"), CAPS, path=path) is None
    held = book.records(ALICE, path=path)
    assert held["aaaaaaaa"]["state"] == book.STATE_ENTRY_SENT
    assert book.day_usage(held, flags.DEMO, DAY) == (Decimal("12"), 1)


def test_the_daily_margin_cap_refuses_the_order_that_would_pass_it(path):
    for ticket in ("aaaaaaaa", "bbbbbbbb", "cccccccc", "dddddddd"):
        assert book.reserve(ALICE, _record(ticket, "14"), CAPS, path=path) is None
    refusal = book.reserve(ALICE, _record("eeeeeeee", "5"), CAPS, path=path)
    assert refusal is not None and "60" in refusal and "4" in refusal
    # Exactly at the cap is inside it.
    assert book.reserve(ALICE, _record("ffffffff", "4"), CAPS, path=path) is None
    assert book.day_usage(book.records(ALICE, path=path), flags.DEMO, DAY) == (Decimal("60"), 5)
    assert "eeeeeeee" not in book.records(ALICE, path=path)


def test_the_daily_order_cap_refuses_the_seventh_order(path):
    for index in range(6):
        assert book.reserve(ALICE, _record(f"aaaaaaa{index + 2}", "1"), CAPS, path=path) is None
    refusal = book.reserve(ALICE, _record("bbbbbbbb", "1"), CAPS, path=path)
    assert refusal is not None and "6 orders" in refusal


def test_the_per_order_cap_is_asked_at_the_book_too(path):
    refusal = book.reserve(ALICE, _record("aaaaaaaa", "18.01"), CAPS, path=path)
    assert refusal is not None and "per-order cap" in refusal
    assert book.reserve(ALICE, _record("bbbbbbbb", "18"), CAPS, path=path) is None


def test_a_ticket_goes_on_the_book_once_even_after_its_order_is_over(path):
    """While its record is live a second one is refused as the same market
    anyway. Once it is over that no longer holds, and a second record under
    the same ticket would replace the first and what it holds against the day."""
    assert book.reserve(ALICE, _record("aaaaaaaa", "18", symbol="BTCUSDT"), CAPS,
                        path=path) is None
    book.amend(ALICE, "aaaaaaaa", {"state": book.STATE_CLOSED}, path=path)
    again = book.reserve(ALICE, _record("aaaaaaaa", "5", symbol="ETHUSDT"), CAPS, path=path)
    assert again == "this ticket is already on the book"
    held = book.records(ALICE, path=path)
    assert (held["aaaaaaaa"]["symbol"], held["aaaaaaaa"]["state"]) == (
        "BTCUSDT", book.STATE_CLOSED)
    assert book.day_usage(held, flags.DEMO, DAY) == (Decimal("18"), 1)
    # The other arm: the same order under a ticket of its own goes on.
    assert book.reserve(ALICE, _record("bbbbbbbb", "5", symbol="ETHUSDT"), CAPS,
                        path=path) is None


def test_an_order_that_did_not_fill_gives_its_room_back(path):
    """A refused or unfilled order must not spend the day (the 15 October lesson)."""
    for ticket in ("aaaaaaaa", "bbbbbbbb", "cccccccc", "dddddddd", "eeeeeeee"):
        assert book.reserve(ALICE, _record(ticket, "12"), CAPS, path=path) is None
    assert book.reserve(ALICE, _record("ffffffff", "12"), CAPS, path=path) is not None
    book.amend(ALICE, "eeeeeeee", {"state": book.STATE_UNFILLED, "margin": "0"}, path=path)
    assert book.day_usage(book.records(ALICE, path=path), flags.DEMO, DAY) == (Decimal("48"), 4)
    assert book.reserve(ALICE, _record("ffffffff", "12"), CAPS, path=path) is None


def test_a_partial_fill_keeps_only_the_margin_it_used(path):
    assert book.reserve(ALICE, _record("aaaaaaaa", "12"), CAPS, path=path) is None
    book.amend(ALICE, "aaaaaaaa", {"state": book.STATE_OPEN, "margin": "4.85"}, path=path)
    assert book.day_usage(book.records(ALICE, path=path), flags.DEMO, DAY) == (Decimal("4.85"), 1)


def test_a_closed_position_still_counts_toward_its_day(path):
    """The cap is on what was committed today, not on what is open now."""
    assert book.reserve(ALICE, _record("aaaaaaaa", "18"), CAPS, path=path) is None
    book.amend(ALICE, "aaaaaaaa", {"state": book.STATE_CLOSED}, path=path)
    assert book.day_usage(book.records(ALICE, path=path), flags.DEMO, DAY) == (Decimal("18"), 1)


def test_each_mode_and_each_day_has_its_own_ledger(path):
    assert book.reserve(ALICE, _record("aaaaaaaa", "18", flags.PAPER), CAPS, path=path) is None
    assert book.reserve(ALICE, _record("bbbbbbbb", "18", flags.DEMO, "2026-12-05"), CAPS,
                        path=path) is None
    held = book.records(ALICE, path=path)
    assert book.day_usage(held, flags.DEMO, DAY) == (Decimal(0), 0)
    assert book.day_usage(held, flags.PAPER, DAY) == (Decimal("18"), 1)
    assert book.day_usage(held, flags.LIVE, DAY) == (Decimal(0), 0)


def test_one_admin_never_reads_or_spends_another_admins_book(path):
    for ticket in ("aaaaaaaa", "bbbbbbbb", "cccccccc", "dddddddd", "eeeeeeee"):
        assert book.reserve(ALICE, _record(ticket, "12"), CAPS, path=path) is None
    assert book.records(BOB, path=path) == {}
    assert book.reserve(BOB, _record("aaaaaaaa", "12"), CAPS, path=path) is None
    assert set(book.records(BOB, path=path)) == {"aaaaaaaa"}
    assert len(book.records(ALICE, path=path)) == 5
    with pytest.raises(KeyError):
        book.amend(BOB, "bbbbbbbb", {"state": book.STATE_CLOSED}, path=path)
    assert book.records(ALICE, path=path)["bbbbbbbb"]["state"] == book.STATE_ENTRY_SENT


@pytest.mark.parametrize("nobody", [None, "", " ", "0x1", "web:5", "12a", "auto", "１２"])
def test_no_id_is_no_book_and_never_somebody_elses(path, nobody):
    book.reserve(ALICE, _record("aaaaaaaa"), CAPS, path=path)
    with pytest.raises(ValueError):
        book.records(nobody, path=path)
    with pytest.raises(ValueError):
        book.reserve(nobody, _record("bbbbbbbb"), CAPS, path=path)
    with pytest.raises(ValueError):
        book.amend(nobody, "aaaaaaaa", {"state": book.STATE_CLOSED}, path=path)


def test_the_same_ticket_is_not_reserved_twice(path):
    assert book.reserve(ALICE, _record("aaaaaaaa"), CAPS, path=path) is None
    assert "already" in book.reserve(ALICE, _record("aaaaaaaa"), CAPS, path=path)
    assert book.day_usage(book.records(ALICE, path=path), flags.DEMO, DAY) == (Decimal("12"), 1)


def test_one_market_holds_one_live_record_per_admin_and_mode(path):
    assert book.reserve(ALICE, _record("aaaaaaaa", symbol="BTCUSDT"), CAPS, path=path) is None
    refusal = book.reserve(ALICE, _record("bbbbbbbb", symbol="BTCUSDT"), CAPS, path=path)
    assert refusal is not None and "already hold" in refusal
    assert "bbbbbbbb" not in book.records(ALICE, path=path)
    # Another market, another mode and another admin each have their own slot.
    assert book.reserve(ALICE, _record("cccccccc", symbol="ETHUSDT"), CAPS, path=path) is None
    assert book.reserve(ALICE, _record("dddddddd", mode=flags.PAPER, symbol="BTCUSDT"), CAPS,
                        path=path) is None
    assert book.reserve(BOB, _record("aaaaaaaa", symbol="BTCUSDT"), CAPS, path=path) is None
    # Every state with exposure or an unknown outcome holds the slot; a finished one frees it.
    for state in (book.STATE_OPEN, book.STATE_UNPROTECTED, book.STATE_CLOSING):
        book.amend(ALICE, "aaaaaaaa", {"state": state}, path=path)
        assert book.reserve(ALICE, _record("eeeeeeee", symbol="BTCUSDT"), CAPS,
                            path=path) is not None
    book.amend(ALICE, "aaaaaaaa", {"state": book.STATE_CLOSED}, path=path)
    assert book.reserve(ALICE, _record("eeeeeeee", symbol="BTCUSDT"), CAPS, path=path) is None


def test_two_confirms_at_once_cannot_both_open_one_market(path):
    results: list = []
    start = threading.Barrier(8)

    def confirm(index):
        start.wait()
        results.append(book.reserve(
            ALICE, _record(f"eeeeeee{index + 2}", "1", symbol="BTCUSDT"), CAPS, path=path))

    threads = [threading.Thread(target=confirm, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results.count(None) == 1
    assert len(book.records(ALICE, path=path)) == 1


def test_two_confirms_at_once_cannot_both_pass_a_cap_with_room_for_one(path):
    for ticket in ("aaaaaaaa", "bbbbbbbb", "cccccccc", "dddddddd"):
        assert book.reserve(ALICE, _record(ticket, "12"), CAPS, path=path) is None
    results: list = []
    start = threading.Barrier(8)

    def confirm(index):
        start.wait()
        results.append(book.reserve(ALICE, _record(f"eeeeeee{index + 2}", "12"), CAPS, path=path))

    threads = [threading.Thread(target=confirm, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results.count(None) == 1
    assert book.day_usage(book.records(ALICE, path=path), flags.DEMO, DAY) == (Decimal("60"), 5)


@pytest.mark.parametrize("content", [
    "{not json", "[]", '{"v": 99, "admins": {}}', '{"admins": []}',
    '{"admins": {"1001": []}}', '{"admins": {"1001": {"records": []}}}'])
def test_an_unreadable_book_raises_and_is_never_an_empty_book(path, content):
    path.write_text(content, encoding="utf-8")
    with pytest.raises(StoreUnreadable):
        book.records(ALICE, path=path)
    with pytest.raises(StoreUnreadable):
        book.reserve(ALICE, _record("aaaaaaaa"), CAPS, path=path)
    with pytest.raises(StoreUnreadable):
        book.admins_with_live_records(path=path)
    assert path.read_text(encoding="utf-8") == content


def test_a_missing_book_is_a_fresh_one(path):
    assert book.records(ALICE, path=path) == {}
    assert book.admins_with_live_records(path=path) == []


def test_only_admins_with_exposure_or_an_unknown_outcome_are_listed(path):
    book.reserve(ALICE, _record("aaaaaaaa"), CAPS, path=path)
    book.reserve(BOB, _record("bbbbbbbb"), CAPS, path=path)
    book.amend(BOB, "bbbbbbbb", {"state": book.STATE_CLOSED}, path=path)
    assert book.admins_with_live_records(path=path) == [ALICE]
    for state in (book.STATE_OPEN, book.STATE_UNPROTECTED, book.STATE_CLOSING):
        book.amend(BOB, "bbbbbbbb", {"state": state}, path=path)
        assert book.admins_with_live_records(path=path) == [ALICE, BOB]
    book.amend(BOB, "bbbbbbbb", {"state": book.STATE_UNFILLED}, path=path)
    assert book.admins_with_live_records(path=path) == [ALICE]


def test_old_finished_records_are_dropped_and_open_ones_never(path):
    book.reserve(ALICE, _record("aaaaaaaa", day="2026-11-01"), CAPS, path=path)
    book.reserve(ALICE, _record("bbbbbbbb", day="2026-11-01"), CAPS, path=path)
    book.amend(ALICE, "aaaaaaaa", {"state": book.STATE_CLOSED}, path=path)
    book.amend(ALICE, "bbbbbbbb", {"state": book.STATE_OPEN}, path=path)
    book.reserve(ALICE, _record("cccccccc", day="2026-11-25"), CAPS, path=path)
    book.amend(ALICE, "cccccccc", {"state": book.STATE_CLOSED}, path=path)
    book.reserve(ALICE, _record("dddddddd"), CAPS, path=path)
    assert set(book.records(ALICE, path=path)) == {"bbbbbbbb", "cccccccc", "dddddddd"}


def test_the_book_holds_decimals_as_text_and_no_key_material(path):
    book.reserve(ALICE, _record("aaaaaaaa", "12.5"), CAPS, path=path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    record = raw["admins"][ALICE]["records"]["aaaaaaaa"]
    assert record["margin"] == "12.5" and raw["v"] == book.BOOK_VERSION
    assert not any(word in json.dumps(raw).lower() for word in ("secret", "passphrase", "api_key"))


def test_the_book_and_the_kill_file_live_in_the_bots_state_directory():
    import pathlib

    import conftest
    root = pathlib.Path(__file__).resolve().parent.parent
    assert book.book_path() == root / conftest._runtime_state_path(
        "data/admin_v21_trade_book.json")
    assert kill.kill_path() == root / conftest._runtime_state_path("data/admin_v21_trade.KILL")
    listed = conftest._STATE_FILES
    for name in ("data/admin_v21_trade_book.json", "data/admin_v21_trade_book.json.tmp",
                 "data/admin_v21_trade.KILL"):
        assert name in listed


# --- the kill switch --------------------------------------------------------------------


def test_the_kill_switch_is_off_until_engaged_and_survives_a_second_engage(tmp_path):
    target = tmp_path / "KILL"
    assert kill.engaged(target) is False
    assert kill.opening_refusal(path=target) is None
    assert kill.engage(ALICE, DAY_MS, path=target) is True
    assert kill.engaged(target) is True
    assert kill.opening_refusal(path=target) == kill.REASON_KILL
    first = target.read_text(encoding="utf-8")
    assert json.loads(first) == {"at_ms": DAY_MS, "by": ALICE}
    assert kill.engage(BOB, DAY_MS + 5, path=target) is False
    assert target.read_text(encoding="utf-8") == first
    assert (target.stat().st_mode & 0o777) == 0o600
    assert kill.release(path=target) is True
    assert kill.release(path=target) is False
    assert kill.opening_refusal(path=target) is None


def test_a_kill_location_that_cannot_be_read_counts_as_engaged(tmp_path, monkeypatch):
    def unreadable(_path):
        raise PermissionError("no")

    monkeypatch.setattr(kill.os.path, "lexists", unreadable)
    assert kill.engaged(tmp_path / "KILL") is True
    assert kill.opening_refusal(path=tmp_path / "KILL") == kill.REASON_KILL


def test_the_bot_wide_halt_refuses_too_and_an_unreadable_halt_counts_as_one(tmp_path):
    from bot.core import live_executor

    target = tmp_path / "KILL"
    live_executor.set_halt_check(lambda: True)
    assert kill.opening_refusal(path=target) == kill.REASON_HALT
    live_executor.set_halt_check(lambda: False)
    assert kill.opening_refusal(path=target) is None

    def broken():
        raise RuntimeError("state unreadable")

    live_executor.set_halt_check(broken)
    assert kill.opening_refusal(path=target) == kill.REASON_HALT
