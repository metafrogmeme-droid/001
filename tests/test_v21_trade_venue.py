"""The Bitget requests of the admin v2.1 path, driven against an in-memory venue.

No network: the real client sends through ``FakeBitget``, which checks every
signature and the Demo header. What is pinned here: whose keys sign, where a
request may go, which paths exist at all, and that a doubtful write is looked
up before it is ever sent twice.
"""
from __future__ import annotations

import ast
import pathlib
from decimal import Decimal

import pytest

from bot.core.v21_trade import flags, orders, venue
from tests.source_scan import code_only
from tests.v21_trade_fakes import KEYS, FakeBitget, NetworkDown, bitget

ROOT = pathlib.Path(__file__).resolve().parent.parent
PACKAGE = ROOT / "bot" / "core" / "v21_trade"
SPEC_BTC = "BTCUSDT"
TICKET = "abcd2345"


def _entry(v, symbol=SPEC_BTC, size="0.0010", price="97000.0", seq=0):
    return orders.build_entry_order(
        spec=v.spec(symbol), side=orders.LONG, price=Decimal(price), size=Decimal(size),
        client_oid=orders.make_client_oid(symbol, orders.KIND_ENTRY, TICKET, seq))


def _stop(v, symbol=SPEC_BTC, size="0.0010"):
    return orders.build_stop_order(
        spec=v.spec(symbol), side=orders.LONG, size=Decimal(size), trigger=Decimal("94600.0"),
        reference_price=Decimal("97000.0"),
        client_oid=orders.make_client_oid(symbol, orders.KIND_STOP, TICKET, 0))


# --- whose keys, and where ------------------------------------------------------------


def test_public_reads_need_no_key_and_carry_none():
    fake = FakeBitget()
    v = bitget(fake, keys=None)
    spec = v.spec("BTCUSDT")
    assert (spec.tick, spec.size_multiplier, spec.contract_max_leverage) == (
        Decimal("0.1"), Decimal("0.0001"), 125)
    ticker = v.ticker("BTCUSDT")
    assert (ticker.bid, ticker.ask) == (Decimal("97000.0"), Decimal("97000.1"))
    assert all("access-key" not in r["headers"] for r in fake.requests)


def test_a_signed_call_without_credentials_is_refused_and_sends_nothing():
    fake = FakeBitget()
    v = bitget(fake, keys=None)
    for call in (v.account_settings, v.positions, v.open_stops,
                 lambda: v.open_orders("BTCUSDT"), lambda: v.set_leverage("BTCUSDT", 5)):
        with pytest.raises(venue.VenueError) as caught:
            call()
        assert caught.value.code == "no_credentials"
        assert caught.value.ambiguous is False
    assert fake.requests == []


@pytest.mark.parametrize("missing", ["api_key", "api_secret", "passphrase"])
def test_half_a_key_builds_no_client(missing):
    with pytest.raises(venue.VenueError) as caught:
        venue.BitgetVenue(credentials=KEYS | {missing: ""}, demo=False, transport=FakeBitget())
    assert caught.value.code == "incomplete_credentials"


def test_demo_is_stated_by_the_caller_and_never_guessed():
    with pytest.raises(TypeError):
        venue.BitgetVenue(credentials=None, demo=None, transport=FakeBitget())  # type: ignore[arg-type]


@pytest.mark.parametrize("demo", [True, False])
def test_every_request_carries_the_demo_header_on_demo_and_never_on_live(demo):
    fake = FakeBitget(demo=demo)
    v = bitget(fake)
    v.spec("BTCUSDT"), v.ticker("BTCUSDT"), v.account_settings(), v.positions()
    v.place(_entry(v))
    assert len(fake.requests) == 5
    assert all(("paptrading" in r["headers"]) is demo for r in fake.requests)


def test_a_live_client_sent_to_a_demo_venue_is_caught_by_the_fake():
    """The fake's own check has both arms: it fails a request in the wrong environment."""
    fake = FakeBitget(demo=True)
    wrong = venue.BitgetVenue(credentials=KEYS, demo=False, transport=fake, sleep=lambda _s: None)
    with pytest.raises(AssertionError):
        wrong.positions()


def test_the_client_never_reads_the_operators_keys():
    """Keys are handed in or absent. Nothing here falls back to the configuration."""
    for path in sorted(PACKAGE.glob("*.py")):
        code = code_only(path.read_text(encoding="utf-8"))
        for forbidden in ("from_config", "for_account", "CONFIG.exchange", "_operator_bitget"):
            assert forbidden not in code, f"{path.name} names {forbidden}"


# --- which paths exist ----------------------------------------------------------------


def test_there_is_no_withdrawal_transfer_or_wallet_path():
    assert len(venue.ALLOWED_PATHS) == 12
    for path in venue.ALLOWED_PATHS:
        lowered = path.lower()
        for word in ("withdraw", "transfer", "wallet", "asset", "sub-account", "apikey",
                     "close-positions", "cancel-all", "batch"):
            assert word not in lowered, path
        assert path.startswith("/api/v3/")


def test_every_api_path_in_the_package_is_on_the_allow_list():
    """A path added to the code without the list is found here, not on the venue."""
    found = set()
    for path in sorted(PACKAGE.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) \
                    and node.value.startswith("/api/"):
                found.add(node.value)
    assert found == set(venue.ALLOWED_PATHS)


def test_a_path_off_the_list_is_refused_before_anything_is_sent():
    fake = FakeBitget()
    v = bitget(fake)
    for path in ("/api/v3/account/withdrawal", "/api/v2/spot/wallet/transfer",
                 "/api/v3/trade/cancel-symbol-order"):
        with pytest.raises(venue.VenueError) as caught:
            v._call("POST", path, payload={}, signed=True)
        assert caught.value.code == "path_not_allowed" and caught.value.sent is False
    with pytest.raises(venue.VenueError) as caught:
        v._call("GET", venue.PATH_POSITIONS, signed=False)
    assert caught.value.code == "wrong_door"
    with pytest.raises(venue.VenueError):
        v._call("GET", venue.PATH_TICKERS, signed=True)
    assert fake.requests == []


def test_the_real_transport_goes_to_the_bitget_host_only_and_follows_no_redirect():
    transport = venue.PinnedTransport()
    for url in ("https://api.bitget.com.evil.example/api/v3/x", "http://api.bitget.com/api",
                "https://evil.example/api/v3/trade/place-order", "https://api.bitget.com"):
        with pytest.raises(venue.VenueError) as caught:
            transport.send("GET", url, {}, None, 1.0)
        assert caught.value.code == "not_the_bitget_host" and caught.value.sent is False
    handler = venue._NoRedirect()
    assert handler.redirect_request(None, None, 302, "Found", {}, "https://evil.example") is None
    assert any(isinstance(h, venue._NoRedirect) for h in transport._opener.handlers)


# --- leverage -------------------------------------------------------------------------


def test_leverage_is_set_isolated_on_both_sides_and_never_above_ten():
    fake = FakeBitget()
    v = bitget(fake)
    v.set_leverage("BTCUSDT", 10)
    sent = [r["payload"] for r in fake.sent(venue.PATH_SET_LEVERAGE)]
    assert [(p["posSide"], p["marginMode"], p["leverage"]) for p in sent] == [
        ("long", "isolated", "10"), ("short", "isolated", "10")]
    assert v.account_settings().symbols["BTCUSDT"] == ("isolated", Decimal("10"))
    before = len(fake.requests)
    for bad in (11, 125, 0, -1, True, 5.0, "5"):
        with pytest.raises(venue.VenueError) as caught:
            v.set_leverage("BTCUSDT", bad)  # type: ignore[arg-type]
        assert caught.value.code == "leverage_above_ceiling"
    with pytest.raises(venue.VenueError):
        v.set_leverage("DOGEUSDT", 5)
    assert len(fake.requests) == before
    assert flags.HARD_MAX_LEVERAGE == 10


# --- placing --------------------------------------------------------------------------


def test_an_order_is_placed_once_and_read_back():
    fake = FakeBitget()
    v = bitget(fake)
    request = _entry(v)
    v.place(request)
    assert len(fake.sent(venue.PATH_PLACE_ORDER)) == 1
    status = v.order_status("BTCUSDT", request.client_oid)
    assert (status.state, status.filled, status.avg_price) == (
        venue.STATE_FILLED, Decimal("0.0010"), Decimal("97000.0"))
    assert fake.position("BTCUSDT", "long") == Decimal("0.0010")


def test_a_lost_answer_is_looked_up_and_the_order_is_not_sent_twice():
    fake = FakeBitget()
    fake.fail[venue.PATH_PLACE_ORDER] = [NetworkDown(landed=True)]
    v = bitget(fake)
    v.place(_entry(v))
    assert len(fake.sent(venue.PATH_PLACE_ORDER)) == 1
    assert len(fake.sent(venue.PATH_ORDER_INFO)) == 1
    assert fake.position("BTCUSDT", "long") == Decimal("0.0010")


def test_a_lost_request_that_never_landed_is_sent_again_after_the_lookup():
    fake = FakeBitget()
    fake.fail[venue.PATH_PLACE_ORDER] = [NetworkDown(landed=False), (503, "50000")]
    v = bitget(fake)
    v.place(_entry(v))
    assert len(fake.sent(venue.PATH_PLACE_ORDER)) == 3
    assert len(fake.sent(venue.PATH_ORDER_INFO)) == 2
    assert fake.position("BTCUSDT", "long") == Decimal("0.0010")


def test_an_order_that_can_neither_be_placed_nor_found_raises_as_doubtful():
    fake = FakeBitget()
    fake.fail[venue.PATH_PLACE_ORDER] = [NetworkDown(), NetworkDown(), NetworkDown()]
    v = bitget(fake)
    with pytest.raises(venue.VenueError) as caught:
        v.place(_entry(v))
    assert caught.value.ambiguous is True
    assert len(fake.sent(venue.PATH_PLACE_ORDER)) == venue.MAX_RETRIES + 1


def test_a_refused_order_is_not_retried_and_not_doubtful():
    fake = FakeBitget()
    fake.fail[venue.PATH_PLACE_ORDER] = [(400, "40762")]
    v = bitget(fake)
    with pytest.raises(venue.VenueError) as caught:
        v.place(_entry(v))
    assert (caught.value.code, caught.value.ambiguous) == ("40762", False)
    assert len(fake.sent(venue.PATH_PLACE_ORDER)) == 1
    assert fake.sent(venue.PATH_ORDER_INFO) == []


def test_a_duplicate_client_order_id_is_resolved_by_the_lookup():
    fake = FakeBitget()
    v = bitget(fake)
    request = _entry(v)
    v.place(request)
    v.place(request)
    assert len(fake.sent(venue.PATH_PLACE_ORDER)) == 2
    assert fake.position("BTCUSDT", "long") == Decimal("0.0010")


def test_a_throttled_request_is_retried_and_a_server_error_on_a_read_too():
    fake = FakeBitget()
    fake.fail[venue.PATH_PLACE_ORDER] = [(429, "429")]
    fake.fail[venue.PATH_POSITIONS] = [(500, "50000"), NetworkDown()]
    v = bitget(fake)
    v.place(_entry(v))
    assert len(fake.sent(venue.PATH_PLACE_ORDER)) == 2
    assert [p.size for p in v.positions()] == [Decimal("0.0010")]
    assert len(fake.sent(venue.PATH_POSITIONS)) == 3


def test_a_stop_is_a_strategy_order_and_its_lookup_reads_the_pending_stops():
    fake = FakeBitget()
    v = bitget(fake)
    v.place(_entry(v))
    fake.fail[venue.PATH_PLACE_STRATEGY] = [NetworkDown(landed=True)]
    stop = _stop(v)
    v.place(stop)
    assert len(fake.sent(venue.PATH_PLACE_STRATEGY)) == 1
    assert list(v.open_stops()) == [stop.client_oid]
    assert v.cancel("BTCUSDT", stop.client_oid, strategy=True) is True
    assert v.cancel("BTCUSDT", stop.client_oid, strategy=True) is False
    assert v.open_stops() == {}


def test_a_payload_that_breaks_the_rules_or_is_not_this_paths_never_leaves():
    fake = FakeBitget()
    v = bitget(fake)
    good = _entry(v)
    before = len(fake.requests)
    crossed = orders.OrderRequest(**{**good.__dict__, "payload": good.payload | {
        "marginMode": "crossed"}})
    foreign = orders.OrderRequest(**{**good.__dict__, "payload": good.payload | {
        "clientOid": "rc21-BTCUSDT-en-abc-1"}})
    reduce = orders.OrderRequest(**{**good.__dict__, "payload": good.payload | {
        "reduceOnly": "YES"}})
    for bad in (crossed, foreign, reduce):
        with pytest.raises(orders.PayloadViolation):
            v.place(bad)
    for call in (lambda: v.cancel("BTCUSDT", "rc21-BTCUSDT-en-abc-1"),
                 lambda: v.order_status("BTCUSDT", "someone-elses"),
                 lambda: v.cancel("ETHUSDT", good.client_oid)):
        with pytest.raises(orders.PayloadViolation):
            call()
    assert len(fake.requests) == before


# --- reading --------------------------------------------------------------------------


def test_an_order_nobody_placed_reads_not_found_and_a_cancel_of_it_is_false():
    fake = FakeBitget()
    v = bitget(fake)
    oid = orders.make_client_oid("BTCUSDT", orders.KIND_ENTRY, TICKET, 3)
    assert v.order_status("BTCUSDT", oid).state == venue.STATE_NOT_FOUND
    assert v.cancel("BTCUSDT", oid) is False


def test_a_resting_order_reads_live_and_a_cancelled_one_keeps_what_filled():
    fake = FakeBitget()
    fake.fill = "0.0004"
    v = bitget(fake)
    request = _entry(v)
    v.place(request)
    assert v.order_status("BTCUSDT", request.client_oid).state == venue.STATE_PARTIAL
    assert [o.client_oid for o in v.open_orders("BTCUSDT")] == [request.client_oid]
    assert v.cancel("BTCUSDT", request.client_oid) is True
    status = v.order_status("BTCUSDT", request.client_oid)
    assert (status.state, status.filled, status.cancel_reason) == (
        venue.STATE_CANCELED, Decimal("0.0004"), "normal_cancel")


def test_a_final_order_with_no_executed_quantity_is_unreadable_not_zero():
    fake = FakeBitget()
    v = bitget(fake)
    request = _entry(v)
    v.place(request)
    real = fake._order_info

    def no_quantity(params):
        row = real(params)
        del row["cumExecQty"]
        return row

    fake._order_info = no_quantity
    with pytest.raises(venue.VenueError) as caught:
        v.order_status("BTCUSDT", request.client_oid)
    assert caught.value.code == "bad_payload"
    fake.orders[request.client_oid]["status"] = "live"
    assert v.order_status("BTCUSDT", request.client_oid).filled == 0


def test_an_unusable_ticker_or_an_unknown_instrument_is_an_error_not_a_price():
    fake = FakeBitget()
    fake.books["BTCUSDT"] = ("97000.1", "97000.0")
    v = bitget(fake, keys=None)
    with pytest.raises(venue.VenueError) as caught:
        v.ticker("BTCUSDT")
    assert caught.value.code == "bad_payload"
    fake.books["ETHUSDT"] = ("0", "1")
    with pytest.raises(venue.VenueError):
        v.ticker("ETHUSDT")
    del fake.instruments["SUIUSDT"]
    with pytest.raises(venue.VenueError) as caught:
        v.spec("SUIUSDT")
    assert caught.value.code == "no_such_instrument"


def test_foreign_stops_are_dropped_and_foreign_orders_are_only_listed():
    fake = FakeBitget()
    fake.seed_foreign_order("BTCUSDT")
    fake.stops["rc21-BTCUSDT-sl-xyz-1"] = {"symbol": "BTCUSDT", "orderId": "s9", "qty": "1",
                                          "posSide": "long"}
    v = bitget(fake)
    assert v.open_stops() == {}
    assert [o.client_oid for o in v.open_orders("BTCUSDT")] == ["other-bot-1"]


def test_an_error_names_a_code_and_never_the_venues_message():
    fake = FakeBitget()
    fake.fail[venue.PATH_POSITIONS] = [(400, "40037")]
    v = bitget(fake)
    with pytest.raises(venue.VenueError) as caught:
        v.positions()
    assert venue.describe(caught.value) == "VenueError 40037"
    assert "planted text" not in str(caught.value)
    assert KEYS["api_secret"] not in str(caught.value)
    assert venue.describe(ValueError("the secret is hunter2")) == "ValueError"
