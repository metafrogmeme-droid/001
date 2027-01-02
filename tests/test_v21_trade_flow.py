"""One ticket's orders, driven against an in-memory Bitget and on paper.

The real client and the real flow, no network. What is pinned: the entry is
one post-only attempt; whatever fills is under a stop of exactly its size
before anything else happens; no stop means flatten, and failing that an
``unprotected`` record; an order that did not fill gives its margin back;
the kill switch is asked between the OK and the order and while the order
rests; a close leaves the stop on until the position is flat; the reconcile
pass follows a take-profit and a stop-out.
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from bot.core.v21 import recipe
from bot.core.v21_trade import book, flags, flow, orders, paper, venue
from tests.v21_trade_fakes import FakeBitget, NetworkDown, bitget

CAPS = flags.read_caps({})
ADMIN = "1001"
DAY = "2026-12-06"
ATR = "800"


def target(entry: str, sign: int = 1) -> Decimal:
    """The take-profit of an entry on the tick: the recipe's multiple of ATR away."""
    return Decimal(entry) + sign * recipe.TP_ATR_MULT * Decimal(ATR)


class FakeClock:
    def __init__(self) -> None:
        self.ms = 1_796_515_200_000
        self.slept: list[float] = []

    def now_ms(self) -> int:
        return self.ms

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.ms += int(seconds * 1000)


@pytest.fixture()
def path(tmp_path):
    return tmp_path / "book.json"


@pytest.fixture()
def clock():
    return FakeClock()


def _reserve(path, ticket="abcd2345", symbol="BTCUSDT", side="long", margin="12", leverage=5,
             mode=flags.DEMO, atr=ATR):
    record = {"ticket": ticket, "mode": mode, "day": DAY, "symbol": symbol, "side": side,
              "margin": margin, "leverage": leverage, "atr": atr, "bar_ts": 1,
              "updated_ms": 1_796_515_200_000}
    assert book.reserve(ADMIN, record, CAPS, path=path) is None
    return dict(book.records(ADMIN, path=path)[ticket])


def _open(fake, path, clock, refusal=lambda: None, **kwargs):
    record = _reserve(path, **kwargs)
    v = bitget(fake)
    outcome = flow.open_position(v, ADMIN, record, refusal=refusal,
                                 clock=flow.Clock(clock.now_ms, clock.sleep), path=path)
    return outcome, book.records(ADMIN, path=path)[record["ticket"]], v


def _clock(clock):
    return flow.Clock(clock.now_ms, clock.sleep)


def _usage(path, mode=flags.DEMO):
    return book.day_usage(book.records(ADMIN, path=path), mode, DAY)


def _posts(fake):
    return [(r["path"], r["payload"]) for r in fake.writes()
            if r["path"] != venue.PATH_SET_LEVERAGE]


# --- the entry --------------------------------------------------------------------------


def test_a_long_fills_and_gets_its_stop_then_its_take_profit(path, clock):
    fake = FakeBitget(demo=True)
    outcome, record, _ = _open(fake, path, clock)
    assert outcome == {"result": flow.RESULT_OPENED}
    posts = _posts(fake)
    assert [p for p, _ in posts] == [venue.PATH_PLACE_ORDER, venue.PATH_PLACE_STRATEGY,
                                     venue.PATH_PLACE_ORDER]
    entry, stop, tp = (payload for _, payload in posts)
    # 12 USDT at 5x joins the bid of 97000.0: 0.0006 contracts.
    assert (entry["side"], entry["posSide"], entry["price"], entry["qty"]) == (
        "buy", "long", "97000.0", "0.0006")
    assert (entry["orderType"], entry["timeInForce"]) == ("limit", "post_only")
    assert (stop["qty"], stop["stopLoss"], stop["slTriggerBy"]) == ("0.0006", "94600.0", "mark")
    assert (tp["side"], tp["qty"], tp["timeInForce"]) == ("sell", "0.0003", "post_only")
    assert Decimal(tp["price"]) == target("97000.0")
    assert all(p["marginMode"] == "isolated" for p in (entry, stop, tp))
    assert record["state"] == book.STATE_OPEN and record["stop_resting"] is True
    assert (record["filled"], record["size"], record["avg_price"]) == (
        "0.0006", "0.0006", "97000.0")
    # 0.0006 x 97000 / 5 = 11.64 was used; the other 0.36 goes back to the day.
    assert _usage(path) == (Decimal("11.64"), 1)
    assert fake.position("BTCUSDT", "long") == Decimal("0.0006")
    assert list(fake.stops) == [record["stop_oid"]] and record["tp_oid"] in fake.orders


def test_a_short_is_the_mirror_image(path, clock):
    fake = FakeBitget(demo=True)
    outcome, record, _ = _open(fake, path, clock, side="short")
    assert outcome["result"] == flow.RESULT_OPENED
    entry, stop, tp = (payload for _, payload in _posts(fake))
    # A sell joins the ask of 97000.1.
    assert (entry["side"], entry["posSide"], entry["price"]) == ("sell", "short", "97000.1")
    assert stop["stopLoss"] == "99400.1" and stop["posSide"] == "short"
    assert tp["side"] == "buy" and Decimal(tp["price"]) == target("97000.1", -1)
    assert fake.position("BTCUSDT", "short") == Decimal("0.0006")


def test_leverage_is_set_isolated_before_the_entry_and_read_back(path, clock):
    fake = FakeBitget(demo=True)
    _open(fake, path, clock, leverage=10)
    order = [r["path"] for r in fake.requests if r["method"] == "POST"]
    assert order[:3] == [venue.PATH_SET_LEVERAGE, venue.PATH_SET_LEVERAGE,
                         venue.PATH_PLACE_ORDER]
    assert fake.symbol_config["BTCUSDT"] == {"marginMode": "isolated", "leverage": "10"}
    # A symbol already at isolated 10x is not set again.
    fake2 = FakeBitget(demo=True)
    fake2.symbol_config["BTCUSDT"] = {"marginMode": "isolated", "leverage": "10"}
    _open(fake2, path.with_name("another-account.json"), clock, leverage=10)
    assert fake2.sent(venue.PATH_SET_LEVERAGE) == []


def test_an_entry_that_does_not_fill_is_cancelled_once_the_wait_is_over(path, clock):
    fake = FakeBitget(demo=True)
    fake.fill = "none"
    outcome, record, _ = _open(fake, path, clock)
    assert outcome["result"] == flow.RESULT_NOT_FILLED
    assert sum(clock.slept) >= flow.ENTRY_WAIT_S
    assert len(fake.sent(venue.PATH_CANCEL_ORDER)) == 1
    assert fake.sent(venue.PATH_PLACE_STRATEGY) == [] and len(fake.sent(venue.PATH_PLACE_ORDER)) == 1
    assert (record["state"], record["margin"]) == (book.STATE_UNFILLED, "0")
    assert _usage(path) == (Decimal(0), 0)
    assert fake.position("BTCUSDT", "long") == 0


def test_a_post_only_rejection_is_not_filled_and_says_why(path, clock):
    fake = FakeBitget(demo=True)
    fake.fill = "post_only_reject"
    outcome, record, _ = _open(fake, path, clock)
    assert (outcome["result"], outcome["cancel_reason"]) == (
        flow.RESULT_NOT_FILLED, "post_only_fill_cancel")
    assert clock.slept == [] and _usage(path) == (Decimal(0), 0)
    assert len(fake.sent(venue.PATH_PLACE_ORDER)) == 1  # nothing chases the price


def test_a_partial_fill_is_protected_at_its_own_size_and_the_rest_is_cancelled(path, clock):
    fake = FakeBitget(demo=True)
    fake.fill = "0.0004"
    outcome, record, _ = _open(fake, path, clock)
    assert outcome["result"] == flow.RESULT_OPENED
    assert len(fake.sent(venue.PATH_CANCEL_ORDER)) == 1
    stop = fake.sent(venue.PATH_PLACE_STRATEGY)[0]["payload"]
    assert stop["qty"] == "0.0004" and record["size"] == "0.0004"
    # 0.0004 x 97000 / 5 = 7.76: the day keeps what was used, not the 12 reserved.
    assert _usage(path) == (Decimal("7.76"), 1)
    assert fake.orders[record["tp_oid"]]["payload"]["qty"] == "0.0002"


def test_a_take_profit_under_the_venue_minimum_is_skipped_and_the_stop_stays(path, clock):
    fake = FakeBitget(demo=True)
    fake.fill = "0.0001"
    outcome, record, _ = _open(fake, path, clock)
    assert outcome["result"] == flow.RESULT_OPENED
    assert record["tp_skip"] == "tp_below_min_trade_num" and not record.get("tp_oid")
    assert len(fake.stops) == 1 and len(fake.sent(venue.PATH_PLACE_ORDER)) == 1


def test_a_refused_take_profit_leaves_the_position_open_under_its_stop(path, clock):
    fake = FakeBitget(demo=True)
    fake.fail[venue.PATH_PLACE_ORDER] = [None, (400, "40762")]
    outcome, record, _ = _open(fake, path, clock)
    assert outcome["result"] == flow.RESULT_OPENED
    assert record["state"] == book.STATE_OPEN and record["tp_skip"] == "refused VenueError 40762"
    assert record["tp_oid"] is None and len(fake.stops) == 1


# --- the kill switch --------------------------------------------------------------------


def test_the_kill_switch_between_the_ok_and_the_order_sends_nothing(path, clock):
    fake = FakeBitget(demo=True)
    outcome, record, _ = _open(fake, path, clock, refusal=lambda: "the v2.1 kill switch is engaged")
    assert outcome == {"result": flow.RESULT_BLOCKED, "reason": "the v2.1 kill switch is engaged"}
    assert _posts(fake) == []
    assert record["state"] == book.STATE_UNFILLED and _usage(path) == (Decimal(0), 0)


def test_the_kill_switch_takes_a_resting_entry_off_the_venue_at_once(path, clock):
    """A halt that left the resting order on the venue is the 2026 lesson."""
    fake = FakeBitget(demo=True)
    fake.fill = "none"
    calls = {"n": 0}

    def refusal():
        calls["n"] += 1
        return None if calls["n"] <= 2 else "the v2.1 kill switch is engaged"

    outcome, record, _ = _open(fake, path, clock, refusal=refusal)
    assert outcome["result"] == flow.RESULT_NOT_FILLED
    assert sum(clock.slept) < flow.ENTRY_WAIT_S
    assert len(fake.sent(venue.PATH_CANCEL_ORDER)) == 1
    assert fake.orders[record["entry_oid"]]["status"] == "cancelled"


def test_a_fill_that_landed_before_the_kill_is_still_protected(path, clock):
    fake = FakeBitget(demo=True)
    fake.fill = "0.0004"
    calls = {"n": 0}

    def refusal():
        calls["n"] += 1
        return None if calls["n"] <= 1 else "the v2.1 kill switch is engaged"

    outcome, record, _ = _open(fake, path, clock, refusal=refusal)
    assert outcome["result"] == flow.RESULT_OPENED
    assert fake.stops[record["stop_oid"]]["qty"] == "0.0004"


# --- the account ------------------------------------------------------------------------


@pytest.mark.parametrize("setup,word", [
    (lambda f: setattr(f, "account_mode", "classic"), "unified"),
    (lambda f: setattr(f, "hold_mode", "one_way_mode"), "hedge"),
    (lambda f: f.positions.__setitem__(("BTCUSDT", "short"), Decimal("1")), "already holds"),
    (lambda f: f.seed_foreign_order("BTCUSDT"), "resting"),
    (lambda f: setattr(f, "leverage_sticks", False), "could not be confirmed"),
])
def test_an_account_that_is_not_ready_gets_no_order(path, clock, setup, word):
    fake = FakeBitget(demo=True)
    setup(fake)
    outcome, record, _ = _open(fake, path, clock)
    assert outcome["result"] == flow.RESULT_BLOCKED and word in outcome["reason"]
    assert _posts(fake) == []
    assert record["state"] == book.STATE_UNFILLED and _usage(path) == (Decimal(0), 0)


@pytest.mark.parametrize("status", ["maintain", "limit_open", "restrictedAPI", "off", ""])
def test_a_contract_the_venue_is_not_trading_gets_no_order(path, clock, status):
    """Online is the one status an entry is sent on. Anything else, a status
    this build has never heard of included, is no order."""
    fake = FakeBitget(demo=True)
    fake.statuses["BTCUSDT"] = status
    outcome, record, _ = _open(fake, path, clock)
    assert outcome == {"result": flow.RESULT_BLOCKED,
                       "reason": "the venue is not trading this contract now"}
    assert _posts(fake) == []
    assert record["state"] == book.STATE_UNFILLED and _usage(path) == (Decimal(0), 0)
    # The other arm: the market next to it is online and takes its order.
    other, _, _ = _open(fake, path, clock, ticket="bcde3456", symbol="ETHUSDT", atr="40")
    assert other["result"] == flow.RESULT_OPENED


def test_cross_margin_on_the_symbol_is_replaced_by_isolated_or_refused(path, clock):
    fake = FakeBitget(demo=True)
    fake.symbol_config["BTCUSDT"] = {"marginMode": "crossed", "leverage": "5"}
    outcome, _, _ = _open(fake, path, clock)
    assert outcome["result"] == flow.RESULT_OPENED
    assert fake.symbol_config["BTCUSDT"]["marginMode"] == "isolated"
    stuck = FakeBitget(demo=True)
    stuck.symbol_config["BTCUSDT"] = {"marginMode": "crossed", "leverage": "5"}
    stuck.leverage_sticks = False
    outcome, _, _ = _open(stuck, path.with_name("another-account.json"), clock)
    assert outcome["result"] == flow.RESULT_BLOCKED and _posts(stuck) == []


def test_leverage_above_the_instrument_maximum_is_blocked_before_any_order(path, clock):
    fake = FakeBitget(demo=True)
    outcome, record, _ = _open(fake, path, clock, symbol="ZECUSDT", leverage=5, atr="2")
    assert outcome == {
        "result": flow.RESULT_BLOCKED,
        "reason": "the order is outside the venue's limits (leverage_above_instrument_max)"}
    assert _posts(fake) == [] and _usage(path) == (Decimal(0), 0)


def test_a_venue_that_cannot_be_read_before_the_order_gives_the_margin_back(path, clock):
    fake = FakeBitget(demo=True)
    fake.fail[venue.PATH_SETTINGS] = [(400, "40037")]
    outcome, record, _ = _open(fake, path, clock)
    assert outcome == {"result": flow.RESULT_FAILED, "reason": "VenueError 40037"}
    assert _posts(fake) == [] and _usage(path) == (Decimal(0), 0)


def test_a_refused_entry_gives_the_margin_back(path, clock):
    fake = FakeBitget(demo=True)
    fake.fail[venue.PATH_PLACE_ORDER] = [(400, "40762")]
    outcome, record, _ = _open(fake, path, clock)
    assert outcome == {"result": flow.RESULT_REFUSED, "reason": "VenueError 40762"}
    assert record["state"] == book.STATE_UNFILLED and _usage(path) == (Decimal(0), 0)


# --- no stop ----------------------------------------------------------------------------


def test_a_fill_whose_stop_is_refused_is_closed_at_market(path, clock):
    fake = FakeBitget(demo=True)
    fake.fail[venue.PATH_PLACE_STRATEGY] = [(400, "43011")]
    outcome, record, _ = _open(fake, path, clock)
    assert outcome == {"result": flow.RESULT_FLATTENED, "reason": "VenueError 43011"}
    close = fake.sent(venue.PATH_PLACE_ORDER)[-1]["payload"]
    assert (close["orderType"], close["side"], close["posSide"], close["qty"]) == (
        "market", "sell", "long", "0.0006")
    assert fake.position("BTCUSDT", "long") == 0
    assert (record["state"], record["close_reason"], record["size"]) == (
        book.STATE_CLOSED, "no_stop", "0")
    # It was an order: it stays on the day's ledger.
    assert _usage(path) == (Decimal("11.64"), 1)


def test_no_stop_and_no_close_is_recorded_unprotected_and_the_keeper_retries(path, clock):
    fake = FakeBitget(demo=True)
    fake.fail[venue.PATH_PLACE_STRATEGY] = [(400, "43011")]
    fake.fail[venue.PATH_PLACE_ORDER] = [None, (400, "40762")]
    outcome, record, v = _open(fake, path, clock)
    assert outcome == {"result": flow.RESULT_UNPROTECTED, "reason": "VenueError 43011"}
    assert record["state"] == book.STATE_UNPROTECTED
    assert fake.position("BTCUSDT", "long") == Decimal("0.0006") and fake.stops == {}
    assert book.admins_with_live_records(path=path) == [ADMIN]
    word = flow.reconcile(v, ADMIN, record, clock=_clock(clock), path=path)
    assert word == "unprotected_opened"
    after = book.records(ADMIN, path=path)[record["ticket"]]
    assert after["state"] == book.STATE_OPEN and after["stop_seq"] == 2
    assert fake.stops[after["stop_oid"]]["qty"] == "0.0006"


# --- doubt ------------------------------------------------------------------------------


def test_an_entry_that_could_be_neither_placed_nor_found_stays_on_the_journal(path, clock):
    fake = FakeBitget(demo=True)
    fake.fail[venue.PATH_PLACE_ORDER] = [NetworkDown(), NetworkDown(), NetworkDown()]
    outcome, record, v = _open(fake, path, clock)
    assert outcome["result"] == flow.RESULT_DOUBT
    assert record["state"] == book.STATE_ENTRY_SENT and record["entry_oid"]
    # The margin stays held: an order of unknown outcome is not "no order".
    assert _usage(path) == (Decimal("12"), 1)
    assert flow.reconcile(v, ADMIN, record, clock=_clock(clock), path=path) is None
    clock.ms += flow.ENTRY_GRACE_MS
    assert flow.reconcile(v, ADMIN, record, clock=_clock(clock), path=path) == "entry_given_back"
    assert _usage(path) == (Decimal(0), 0)


def test_an_entry_whose_fill_was_never_read_is_found_and_protected_by_the_keeper(path, clock):
    fake = FakeBitget(demo=True)
    fake.fail[venue.PATH_ORDER_INFO] = [(500, "50000")] * 200
    outcome, record, v = _open(fake, path, clock)
    assert outcome["result"] == flow.RESULT_DOUBT
    assert fake.position("BTCUSDT", "long") == Decimal("0.0006") and fake.stops == {}
    fake.fail[venue.PATH_ORDER_INFO] = []
    assert flow.reconcile(v, ADMIN, record, clock=_clock(clock), path=path) == "entry_opened"
    after = book.records(ADMIN, path=path)[record["ticket"]]
    assert after["state"] == book.STATE_OPEN
    assert fake.stops[after["stop_oid"]]["qty"] == "0.0006"


def _lost_entry(fake, path, clock):
    """An entry that rests on the venue and whose outcome this process never learned."""
    fake.fill = "none"
    fake.fail[venue.PATH_ORDER_INFO] = [(500, "50000")] * 400
    fake.fail[venue.PATH_CANCEL_ORDER] = [(500, "50000")] * 400
    outcome, record, v = _open(fake, path, clock)
    assert outcome["result"] == flow.RESULT_DOUBT
    fake.fail.clear()
    assert fake.orders[record["entry_oid"]]["status"] == "live", "the fixture: it still rests"
    return record, v


def test_the_keeper_takes_a_lost_entry_that_still_rests_off_the_venue(path, clock):
    """Nobody is waiting on it any more. Left resting, it could fill hours later
    at a price the signal no longer stands behind, with no stop behind it."""
    fake = FakeBitget(demo=True)
    record, v = _lost_entry(fake, path, clock)
    assert flow.reconcile(v, ADMIN, record, clock=_clock(clock), path=path) == "entry_not_filled"
    assert fake.orders[record["entry_oid"]]["status"] == "cancelled"
    after = book.records(ADMIN, path=path)[record["ticket"]]
    assert (after["state"], after["margin"]) == (book.STATE_UNFILLED, "0")
    assert _usage(path) == (Decimal(0), 0) and fake.stops == {}


def test_the_keeper_cancels_the_rest_of_a_lost_entry_and_protects_what_filled(path, clock):
    fake = FakeBitget(demo=True)
    record, v = _lost_entry(fake, path, clock)
    fake.fill_order(record["entry_oid"], Decimal("0.0002"))
    assert flow.reconcile(v, ADMIN, record, clock=_clock(clock), path=path) == "entry_opened"
    assert fake.orders[record["entry_oid"]]["status"] == "cancelled"
    after = book.records(ADMIN, path=path)[record["ticket"]]
    assert (after["state"], after["size"]) == (book.STATE_OPEN, "0.0002")
    assert fake.stops[after["stop_oid"]]["qty"] == "0.0002"
    assert fake.position("BTCUSDT", "long") == Decimal("0.0002")


def test_a_reservation_that_was_never_sent_is_given_back_after_the_grace(path, clock):
    record = _reserve(path)
    v = bitget(FakeBitget(demo=True))
    assert flow.reconcile(v, ADMIN, record, clock=_clock(clock), path=path) is None
    clock.ms += flow.ENTRY_GRACE_MS
    assert flow.reconcile(v, ADMIN, record, clock=_clock(clock), path=path) == "entry_given_back"
    assert _usage(path) == (Decimal(0), 0)


@pytest.mark.parametrize("stamp", ["absent", None, "yesterday", "1796515200000", True, 1.5])
@pytest.mark.parametrize("sent", [False, True])
def test_an_entry_whose_age_nobody_can_read_is_never_given_back(path, clock, stamp, sent):
    """Giving back says "there is no order". If the order is on the venue after
    all, it fills with no stop and nobody watching, so an age that cannot be
    read is not taken for an old one."""
    record = _reserve(path)
    if sent:
        record["entry_oid"] = orders.make_client_oid(
            record["symbol"], orders.KIND_ENTRY, record["ticket"], 0)
    if stamp == "absent":
        record.pop("updated_ms")
    else:
        record["updated_ms"] = stamp
    v = bitget(FakeBitget(demo=True))
    clock.ms += 50 * flow.ENTRY_GRACE_MS
    assert flow.reconcile(v, ADMIN, record, clock=_clock(clock), path=path) is None
    assert _usage(path) == (Decimal("12"), 1), "the margin stays held"
    assert book.records(ADMIN, path=path)[record["ticket"]]["state"] == book.STATE_ENTRY_SENT


def test_an_entry_stamped_in_the_future_waits(path, clock):
    record = _reserve(path)
    record["updated_ms"] = clock.ms + 10 * flow.ENTRY_GRACE_MS
    v = bitget(FakeBitget(demo=True))
    assert flow.reconcile(v, ADMIN, record, clock=_clock(clock), path=path) is None
    assert _usage(path) == (Decimal("12"), 1)


def test_the_grace_ends_exactly_at_its_length(path, clock):
    record = _reserve(path)
    v = bitget(FakeBitget(demo=True))
    clock.ms += flow.ENTRY_GRACE_MS - 1
    assert flow.reconcile(v, ADMIN, record, clock=_clock(clock), path=path) is None
    clock.ms += 1
    assert flow.reconcile(v, ADMIN, record, clock=_clock(clock), path=path) == "entry_given_back"


def test_each_order_of_a_kind_on_one_record_gets_the_next_number(path, clock):
    """The first stop is number one, a replacement is number two, and a record
    that carries no number yet starts at one."""
    fake = FakeBitget(demo=True)
    outcome, record, v = _open(fake, path, clock)
    assert outcome["result"] == flow.RESULT_OPENED and record["stop_seq"] == 1
    first = record["stop_oid"]
    fake.stops.clear()
    assert flow.reconcile(v, ADMIN, record, clock=_clock(clock), path=path) == "stop_replaced"
    after = book.records(ADMIN, path=path)[record["ticket"]]
    assert after["stop_seq"] == 2 and after["stop_oid"] != first
    assert "close_seq" not in after
    done = flow.close_position(v, ADMIN, after, reason="admin", clock=_clock(clock), path=path)
    assert done["result"] == flow.RESULT_CLOSED
    assert book.records(ADMIN, path=path)[record["ticket"]]["close_seq"] == 1


# --- closing ----------------------------------------------------------------------------


def test_a_close_takes_the_take_profit_off_first_and_the_stop_off_last(path, clock):
    fake = FakeBitget(demo=True)
    _, record, v = _open(fake, path, clock)
    before = len(fake.requests)
    outcome = flow.close_position(v, ADMIN, record, reason="admin", clock=_clock(clock),
                                  path=path)
    assert outcome == {"result": flow.RESULT_CLOSED, "qty": "0.0006"}
    writes = [(r["path"], r["payload"]) for r in fake.requests[before:] if r["method"] == "POST"]
    assert [p for p, _ in writes] == [venue.PATH_CANCEL_ORDER, venue.PATH_PLACE_ORDER,
                                      venue.PATH_CANCEL_STRATEGY]
    close = writes[1][1]
    assert (close["orderType"], close["side"], close["qty"]) == ("market", "sell", "0.0006")
    assert fake.position("BTCUSDT", "long") == 0 and fake.stops == {}
    after = book.records(ADMIN, path=path)[record["ticket"]]
    assert (after["state"], after["close_reason"], after["size"]) == (
        book.STATE_CLOSED, "admin", "0")


def test_a_close_after_half_was_taken_closes_only_what_is_left(path, clock):
    fake = FakeBitget(demo=True)
    _, record, v = _open(fake, path, clock)
    fake.fill_order(record["tp_oid"])
    outcome = flow.close_position(v, ADMIN, record, reason="admin", clock=_clock(clock),
                                  path=path)
    assert outcome == {"result": flow.RESULT_CLOSED, "qty": "0.0003"}
    assert fake.position("BTCUSDT", "long") == 0


def test_a_close_that_the_venue_refuses_leaves_the_stop_resting(path, clock):
    fake = FakeBitget(demo=True)
    _, record, v = _open(fake, path, clock)
    fake.fail[venue.PATH_PLACE_ORDER] = [(400, "40762")]
    outcome = flow.close_position(v, ADMIN, record, reason="admin", clock=_clock(clock),
                                  path=path)
    assert outcome == {"result": flow.RESULT_FAILED, "reason": "VenueError 40762"}
    assert list(fake.stops) == [record["stop_oid"]]
    assert fake.position("BTCUSDT", "long") == Decimal("0.0006")
    after = book.records(ADMIN, path=path)[record["ticket"]]
    assert after["state"] == book.STATE_CLOSING
    # The keeper finishes it.
    assert flow.reconcile(v, ADMIN, after, clock=_clock(clock), path=path) == "closing_closed"
    assert fake.position("BTCUSDT", "long") == 0 and fake.stops == {}


@pytest.mark.parametrize("fills", ["none", "0.0002"])
def test_a_close_the_venue_has_not_filled_yet_is_not_booked_closed(path, clock, fills):
    """Booked closed, the stop would come off a position that is still there."""
    fake = FakeBitget(demo=True)
    _, record, v = _open(fake, path, clock)
    fake.market_fill = fills
    outcome = flow.close_position(v, ADMIN, record, reason="admin", clock=_clock(clock),
                                  path=path)
    assert outcome == {"result": flow.RESULT_FAILED, "reason": "the close is not filled yet"}
    assert list(fake.stops) == [record["stop_oid"]], "the stop stays until the position is flat"
    assert fake.position("BTCUSDT", "long") > 0
    after = book.records(ADMIN, path=path)[record["ticket"]]
    assert (after["state"], after["size"]) == (book.STATE_CLOSING, "0.0006")
    # The keeper closes what is still held, and only then takes the stop off.
    fake.market_fill = "full"
    assert flow.reconcile(v, ADMIN, after, clock=_clock(clock), path=path) == "closing_closed"
    assert fake.position("BTCUSDT", "long") == 0 and fake.stops == {}
    assert book.records(ADMIN, path=path)[record["ticket"]]["state"] == book.STATE_CLOSED


def test_closing_a_position_that_is_already_flat_places_no_order(path, clock):
    fake = FakeBitget(demo=True)
    _, record, v = _open(fake, path, clock)
    fake.positions[("BTCUSDT", "long")] = Decimal(0)
    before = len(fake.sent(venue.PATH_PLACE_ORDER))
    outcome = flow.close_position(v, ADMIN, record, reason="admin", clock=_clock(clock),
                                  path=path)
    assert outcome == {"result": flow.RESULT_CLOSED, "qty": "0"}
    assert len(fake.sent(venue.PATH_PLACE_ORDER)) == before and fake.stops == {}


def test_a_close_never_touches_more_than_this_paths_own_quantity(path, clock):
    fake = FakeBitget(demo=True)
    _, record, v = _open(fake, path, clock)
    fake.positions[("BTCUSDT", "long")] += Decimal("0.0100")  # the admin added by hand
    flow.close_position(v, ADMIN, record, reason="admin", clock=_clock(clock), path=path)
    assert fake.position("BTCUSDT", "long") == Decimal("0.0100")


# --- the keeper -------------------------------------------------------------------------


def test_a_filled_take_profit_resizes_the_stop_cancel_first(path, clock):
    fake = FakeBitget(demo=True)
    _, record, v = _open(fake, path, clock)
    assert flow.reconcile(v, ADMIN, record, clock=_clock(clock), path=path) is None
    fake.fill_order(record["tp_oid"])
    before = len(fake.requests)
    assert flow.reconcile(v, ADMIN, record, clock=_clock(clock), path=path) == "stop_resized"
    writes = [r["path"] for r in fake.requests[before:] if r["method"] == "POST"]
    assert writes == [venue.PATH_CANCEL_STRATEGY, venue.PATH_PLACE_STRATEGY]
    after = book.records(ADMIN, path=path)[record["ticket"]]
    assert (after["size"], after["stop_qty"], after["stop_seq"], after["tp_done"]) == (
        "0.0003", "0.0003", 2, True)
    assert after["stop_trigger"] == record["stop_trigger"]
    assert [s["qty"] for s in fake.stops.values()] == ["0.0003"]
    assert flow.reconcile(v, ADMIN, after, clock=_clock(clock), path=path) is None


def test_a_stop_out_is_booked_and_the_take_profit_is_taken_off(path, clock):
    fake = FakeBitget(demo=True)
    _, record, v = _open(fake, path, clock)
    fake.trigger_stop(record["stop_oid"])
    assert flow.reconcile(v, ADMIN, record, clock=_clock(clock), path=path) == "closed_by_stop"
    after = book.records(ADMIN, path=path)[record["ticket"]]
    assert (after["state"], after["close_reason"]) == (book.STATE_CLOSED, "stop")
    assert fake.orders[record["tp_oid"]]["status"] == "cancelled"
    assert book.admins_with_live_records(path=path) == []


def test_a_missing_stop_on_a_position_that_is_still_there_is_replaced(path, clock):
    fake = FakeBitget(demo=True)
    _, record, v = _open(fake, path, clock)
    fake.stops.clear()
    assert flow.reconcile(v, ADMIN, record, clock=_clock(clock), path=path) == "stop_replaced"
    after = book.records(ADMIN, path=path)[record["ticket"]]
    assert fake.stops[after["stop_oid"]]["qty"] == "0.0006" and after["stop_seq"] == 2


def test_a_position_closed_by_hand_on_the_venue_is_booked_and_its_orders_removed(path, clock):
    fake = FakeBitget(demo=True)
    _, record, v = _open(fake, path, clock)
    fake.positions[("BTCUSDT", "long")] = Decimal(0)
    assert flow.reconcile(v, ADMIN, record, clock=_clock(clock), path=path) == "closed_flat"
    assert fake.stops == {} and fake.orders[record["tp_oid"]]["status"] == "cancelled"
    after = book.records(ADMIN, path=path)[record["ticket"]]
    assert (after["state"], after["close_reason"]) == (book.STATE_CLOSED, "flat_on_venue")


def test_a_venue_that_cannot_be_read_leaves_the_record_as_it_is(path, clock):
    fake = FakeBitget(demo=True)
    _, record, v = _open(fake, path, clock)
    fake.fail[venue.PATH_UNFILLED_STRATEGY] = [(400, "40037")]
    assert flow.reconcile(v, ADMIN, record, clock=_clock(clock), path=path) == \
        "unread VenueError 40037"
    assert book.records(ADMIN, path=path)[record["ticket"]]["state"] == book.STATE_OPEN
    assert len(fake.stops) == 1


def test_nothing_this_path_sends_touches_another_bots_orders(path, clock):
    fake = FakeBitget(demo=True)
    fake.seed_foreign_order("ETHUSDT")
    fake.stops["rc21-ETHUSDT-sl-xyz-1"] = {"symbol": "ETHUSDT", "orderId": "s9", "qty": "1",
                                          "posSide": "long"}
    _, record, v = _open(fake, path, clock)
    fake.fill_order(record["tp_oid"])
    flow.reconcile(v, ADMIN, record, clock=_clock(clock), path=path)
    flow.close_position(v, ADMIN, book.records(ADMIN, path=path)[record["ticket"]],
                        reason="admin", clock=_clock(clock), path=path)
    assert fake.orders["other-bot-1"]["status"] == "live"
    assert "rc21-ETHUSDT-sl-xyz-1" in fake.stops
    for request in fake.writes():
        oid = (request["payload"] or {}).get("clientOid")
        assert oid is None or oid.startswith("rca1-BTCUSDT-")


# --- paper ------------------------------------------------------------------------------


def test_paper_runs_the_same_flow_and_sends_no_signed_request(path, clock):
    fake = FakeBitget()
    record = _reserve(path, mode=flags.PAPER)
    venue_on_paper = paper.PaperVenue([], transport=fake, sleep=lambda _s: None)
    outcome = flow.open_position(venue_on_paper, ADMIN, record, refusal=lambda: None,
                                 clock=_clock(clock), path=path)
    assert outcome == {"result": flow.RESULT_OPENED}
    assert {r["path"] for r in fake.requests} == venue.PUBLIC_PATHS
    assert all(r["method"] == "GET" for r in fake.requests)
    assert all("access-key" not in r["headers"] for r in fake.requests)
    after = book.records(ADMIN, path=path)[record["ticket"]]
    assert (after["state"], after["size"], after["avg_price"]) == (
        book.STATE_OPEN, "0.0006", "97000.0")
    assert after["stop_trigger"] == "94600.0"
    assert Decimal(after["tp_price"]) == target("97000.0")
    assert _usage(path, flags.PAPER) == (Decimal("11.64"), 1) and _usage(path) == (Decimal(0), 0)
    # A later call rebuilds the paper venue from the book and can close it.
    again = paper.PaperVenue(book.records(ADMIN, path=path).values(), transport=fake,
                             sleep=lambda _s: None)
    assert [(p.symbol, p.side, p.size) for p in again.positions()] == [
        ("BTCUSDT", "long", Decimal("0.0006"))]
    closed = flow.close_position(again, ADMIN, after, reason="admin", clock=_clock(clock),
                                 path=path)
    assert closed == {"result": flow.RESULT_CLOSED, "qty": "0.0006"}
    assert again.positions() == [] and again.open_stops() == {}
    assert {r["path"] for r in fake.requests} == venue.PUBLIC_PATHS


def test_paper_holds_its_payloads_to_the_same_rules(path, clock):
    fake = FakeBitget()
    on_paper = paper.PaperVenue([], transport=fake, sleep=lambda _s: None)
    good = orders.build_entry_order(
        spec=on_paper.spec("BTCUSDT"), side="long", price=Decimal("97000.0"),
        size=Decimal("0.0010"), client_oid=orders.make_client_oid("BTCUSDT", "en", "abcd2345", 0))
    crossed = orders.OrderRequest(**{**good.__dict__,
                                     "payload": good.payload | {"marginMode": "crossed"}})
    with pytest.raises(orders.PayloadViolation):
        on_paper.place(crossed)
    with pytest.raises(venue.VenueError):
        on_paper.set_leverage("BTCUSDT", 11)
    foreign = orders.OrderRequest(**{**good.__dict__, "client_oid": "rc21-BTCUSDT-en-x-0",
                                     "payload": good.payload | {
                                         "clientOid": "rc21-BTCUSDT-en-x-0"}})
    with pytest.raises(orders.PayloadViolation):
        on_paper.place(foreign)
    assert on_paper.positions() == [] and fake.writes() == []
    on_paper.place(good)
    assert [(p.symbol, p.side, p.size) for p in on_paper.positions()] == [
        ("BTCUSDT", "long", Decimal("0.0010"))]
    assert fake.writes() == [], "a paper order goes nowhere"


def test_paper_is_the_client_itself_with_only_private_parts_replaced():
    """Paper must run the client's own rules and parsing, so it overrides no public method.

    It also keeps the method sweep honest: a second class with the client's
    method names would make every one of them a name the sweep cannot resolve.
    """
    assert issubclass(paper.PaperVenue, venue.BitgetVenue)
    public = [name for name in vars(paper.PaperVenue) if not name.startswith("_")]
    assert public == []


def test_paper_answers_every_signed_path_from_memory_and_no_other(path, clock):
    fake = FakeBitget()
    on_paper = paper.PaperVenue([], transport=fake, sleep=lambda _s: None)
    signed = venue.ALLOWED_PATHS - venue.PUBLIC_PATHS
    for route in sorted(signed):
        method = "GET" if route in (venue.PATH_SETTINGS, venue.PATH_POSITIONS,
                                    venue.PATH_ORDER_INFO, venue.PATH_UNFILLED_ORDERS,
                                    venue.PATH_UNFILLED_STRATEGY) else "POST"
        try:
            on_paper._call(method, route, params={"symbol": "BTCUSDT", "clientOid": "x"},
                           payload={"symbol": "BTCUSDT", "clientOid": "x", "leverage": "5",
                                    "posSide": "long", "side": "sell", "orderType": "limit",
                                    "qty": "1"}, signed=True)
        except venue.VenueError as exc:
            assert exc.code in venue.ORDER_NOT_FOUND_CODES, (route, exc.code)
    with pytest.raises(venue.VenueError) as caught:
        on_paper._call("POST", "/api/v3/account/withdraw", payload={}, signed=True)
    assert caught.value.code == "path_not_allowed" and caught.value.sent is False
    assert fake.requests == [], "no signed path reached the transport"
