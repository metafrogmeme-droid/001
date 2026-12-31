"""The rules every payload of the admin path meets, driven on both arms.

Isolated margin on every payload, hedge-mode direction, no ``reduceOnly``, no
Classic v2 field, this path's own clientOid, and no way to build a market
entry or a cross-margin order.
"""
from __future__ import annotations

import inspect
from decimal import ROUND_DOWN, Decimal

import pytest

from bot.core.v21 import recipe
from bot.core.v21_trade import orders

SPEC = orders.ContractSpec(
    symbol="BTCUSDT", price_place=1, tick=Decimal("0.1"), volume_place=4,
    size_multiplier=Decimal("0.0001"), min_trade_num=Decimal("0.0001"),
    min_trade_usdt=Decimal("5"), status="online", contract_max_leverage=125)
TICKET = "abcd2345"


def _oid(kind, seq=0, symbol="BTCUSDT"):
    return orders.make_client_oid(symbol, kind, TICKET, seq)


def _all_payloads(side):
    entry = Decimal("97000.0")
    size = Decimal("0.0020")
    built = [
        orders.build_entry_order(spec=SPEC, side=side, price=entry, size=size,
                                 client_oid=_oid(orders.KIND_ENTRY)),
        orders.build_stop_order(
            spec=SPEC, side=side, size=size,
            trigger=orders.stop_price(side, entry, Decimal("800"), recipe.STOP_ATR_MULT, SPEC),
            reference_price=entry, client_oid=_oid(orders.KIND_STOP)),
        orders.build_partial_tp_order(spec=SPEC, side=side, position_size=size,
                                      entry_price=entry, atr=Decimal("800"),
                                      client_oid=_oid(orders.KIND_TAKE_PROFIT)),
        orders.build_market_close_order(spec=SPEC, side=side, size=size,
                                        client_oid=_oid(orders.KIND_CLOSE)),
    ]
    assert all(isinstance(request, orders.OrderRequest) for request in built)
    return built


@pytest.mark.parametrize("side", orders.SIDES)
def test_every_payload_is_isolated_usdt_futures_and_carries_no_reduce_key(side):
    for request in _all_payloads(side):
        payload = request.payload
        assert payload["marginMode"] == "isolated"
        assert payload["category"] == "USDT-FUTURES"
        assert payload["posSide"] == side
        assert not any("reduce" in key.lower() for key in payload)
        assert not (orders.V2_KEYS & set(payload))
        assert payload["clientOid"].startswith("rca1-BTCUSDT-")


def test_the_hedge_mode_direction_table():
    long_, short_ = (
        {r.kind: r.payload for r in _all_payloads(side)} for side in orders.SIDES)
    assert long_[orders.KIND_ENTRY]["side"] == "buy"
    assert long_[orders.KIND_TAKE_PROFIT]["side"] == "sell"
    assert long_[orders.KIND_CLOSE]["side"] == "sell"
    assert short_[orders.KIND_ENTRY]["side"] == "sell"
    assert short_[orders.KIND_TAKE_PROFIT]["side"] == "buy"
    assert short_[orders.KIND_CLOSE]["side"] == "buy"
    # A stop names no side: it is a strategy order scoped by posSide and qty.
    assert "side" not in long_[orders.KIND_STOP]


@pytest.mark.parametrize("side", orders.SIDES)
def test_the_entry_and_the_take_profit_are_post_only_and_the_stop_is_a_mark_stop(side):
    by_kind = {r.kind: r for r in _all_payloads(side)}
    for kind in (orders.KIND_ENTRY, orders.KIND_TAKE_PROFIT):
        assert by_kind[kind].payload["orderType"] == "limit"
        assert by_kind[kind].payload["timeInForce"] == "post_only"
        assert by_kind[kind].endpoint == orders.ENDPOINT_ORDER
    stop = by_kind[orders.KIND_STOP]
    assert stop.endpoint == orders.ENDPOINT_STRATEGY
    assert (stop.payload["type"], stop.payload["tpslMode"]) == ("tpsl", "partial")
    assert (stop.payload["slTriggerBy"], stop.payload["slOrderType"]) == ("mark", "market")
    close = by_kind[orders.KIND_CLOSE]
    assert close.payload["orderType"] == "market" and "price" not in close.payload
    assert close.closing is True and by_kind[orders.KIND_ENTRY].closing is False


def test_the_stop_is_three_atr_and_the_take_profit_the_recipes_multiple_on_half():
    entry, atr, size = Decimal("97000.0"), Decimal("800"), Decimal("0.0020")
    by_kind = {r.kind: r for r in _all_payloads(orders.LONG)}
    assert by_kind[orders.KIND_STOP].trigger_price == entry - 3 * atr
    assert by_kind[orders.KIND_TAKE_PROFIT].price == entry + recipe.TP_ATR_MULT * atr
    assert by_kind[orders.KIND_TAKE_PROFIT].qty == size / 2
    assert by_kind[orders.KIND_STOP].qty == size
    short = {r.kind: r for r in _all_payloads(orders.SHORT)}
    assert short[orders.KIND_STOP].trigger_price == entry + 3 * atr
    assert short[orders.KIND_TAKE_PROFIT].price == entry - recipe.TP_ATR_MULT * atr


def test_the_take_profit_reads_the_recipe_when_the_order_is_built(monkeypatch):
    """The admin path's take-profit is priced from the recipe's one multiple."""
    monkeypatch.setattr(recipe, "TP_ATR_MULT", Decimal("7.5"))
    entry, atr = Decimal("97000.0"), Decimal("800")
    long_ = {r.kind: r for r in _all_payloads(orders.LONG)}
    short = {r.kind: r for r in _all_payloads(orders.SHORT)}
    assert long_[orders.KIND_TAKE_PROFIT].price == entry + Decimal("7.5") * atr
    assert short[orders.KIND_TAKE_PROFIT].price == entry - Decimal("7.5") * atr
    # The stop did not follow it.
    assert long_[orders.KIND_STOP].trigger_price == entry - 3 * atr


def _valid():
    return dict(_all_payloads(orders.LONG)[0].payload)


def test_the_payload_rules_pass_a_good_payload():
    orders.assert_v3_payload_safe(_valid())


@pytest.mark.parametrize("change", [
    {"marginMode": "crossed"}, {"marginMode": "cross"}, {"marginMode": None},
    {"category": "SPOT"}, {"posSide": "both"}, {"posSide": None},
    {"reduceOnly": "YES"}, {"ReduceOnly": True}, {"nested": {"reduce_only": 1}},
    {"nested": [{"reduceOnly": 1}]},
    {"productType": "USDT-FUTURES"}, {"tradeSide": "open"}, {"holdSide": "long"},
    {"size": "1"}, {"presetStopLossPrice": "1"},
    {"clientOid": ""}, {"clientOid": "x" * 33}, {"clientOid": "has space"},
    {"qty": ""}, {"qty": None}, {"side": "long"}, {"side": None},
])
def test_the_payload_rules_refuse_each_broken_payload(change):
    payload = _valid() | change
    with pytest.raises(orders.PayloadViolation):
        orders.assert_v3_payload_safe(payload)


def test_a_stop_must_be_a_partial_strategy_order():
    stop = dict(_all_payloads(orders.LONG)[1].payload)
    orders.assert_v3_payload_safe(stop)
    for change in ({"tpslMode": "full"}, {"type": "normal"}):
        with pytest.raises(orders.PayloadViolation):
            orders.assert_v3_payload_safe(stop | change)


def test_a_stop_on_the_wrong_side_of_entry_is_not_built():
    entry = Decimal("97000.0")
    for side, trigger in ((orders.LONG, entry + 1), (orders.SHORT, entry - 1),
                          (orders.LONG, entry), (orders.LONG, Decimal("0"))):
        with pytest.raises(orders.OrderBuildError):
            orders.build_stop_order(spec=SPEC, side=side, size=Decimal("0.001"),
                                    trigger=trigger, reference_price=entry,
                                    client_oid=_oid(orders.KIND_STOP))


def test_a_size_off_the_step_or_a_price_off_the_tick_is_refused_not_rounded():
    with pytest.raises(orders.OrderBuildError):
        orders.build_entry_order(spec=SPEC, side=orders.LONG, price=Decimal("97000.0"),
                                 size=Decimal("0.00015"), client_oid=_oid(orders.KIND_ENTRY))
    with pytest.raises(orders.OrderBuildError):
        orders.build_entry_order(spec=SPEC, side=orders.LONG, price=Decimal("97000.05"),
                                 size=Decimal("0.001"), client_oid=_oid(orders.KIND_ENTRY))
    with pytest.raises(orders.OrderBuildError):
        orders.round_price(Decimal("1"), SPEC, "ROUND_HALF_EVEN")
    assert orders.round_price(Decimal("97000.09"), SPEC, ROUND_DOWN) == Decimal("97000.0")


def test_an_entry_under_the_venue_minimum_is_skipped_and_never_bumped():
    sizing = orders.size_entry(price=Decimal("97000"), margin=Decimal("0.5"), leverage=5,
                               spec=SPEC)
    assert sizing.skip_reason == "below_min_trade_num" and sizing.size == 0
    with pytest.raises(orders.OrderBuildError):
        orders.build_entry_order(spec=SPEC, side=orders.LONG, price=Decimal("97000.0"),
                                 size=sizing.size, client_oid=_oid(orders.KIND_ENTRY))


def test_the_size_never_spends_more_than_the_margin():
    for margin in ("6", "12", "18", "99.99"):
        sizing = orders.size_entry(price=Decimal("97123.4"), margin=Decimal(margin),
                                   leverage=10, spec=SPEC)
        assert sizing.notional <= Decimal(margin) * 10


def test_leverage_above_the_instrument_maximum_is_a_skip():
    capped = orders.ContractSpec(**{**SPEC.__dict__, "contract_max_leverage": 3})
    sizing = orders.size_entry(price=Decimal("97000"), margin=Decimal("12"), leverage=5,
                               spec=capped)
    assert sizing.skip_reason == "leverage_above_instrument_max"


def test_client_order_ids_are_this_paths_own_and_fit_the_venue_limit():
    assert orders.OID_PREFIX == "rca1"
    assert orders.OID_PREFIX != "rc21"  # the live v2.1 daemon's prefix
    oid = _oid(orders.KIND_STOP, seq=7)
    assert oid == "rca1-BTCUSDT-sl-abcd2345-7"
    for symbol in recipe.CRYPTO_SYMBOLS:
        for kind in orders.KINDS:
            assert len(orders.make_client_oid(symbol, kind, TICKET, 99)) <= 32
    orders.assert_own(oid, "BTCUSDT", recipe.universe())
    for foreign in ("rc21-BTCUSDT-sl-abc-1", "rca1-ETHUSDT-sl-abcd2345-7", "", "rca1BTCUSDT"):
        with pytest.raises(orders.PayloadViolation):
            orders.assert_own(foreign, "BTCUSDT", recipe.universe())
    with pytest.raises(orders.PayloadViolation):
        orders.assert_own("rca1-DOGEUSDT-sl-abcd2345-7", "DOGEUSDT", recipe.universe())


@pytest.mark.parametrize("ticket", ["", "ABCD2345", "abcd234", "abcd23456", "abcd-345", "abcd2341"])
def test_a_ticket_id_of_another_shape_makes_no_client_order_id(ticket):
    with pytest.raises(orders.OrderBuildError):
        orders.make_client_oid("BTCUSDT", orders.KIND_ENTRY, ticket, 0)


def test_there_is_no_builder_for_a_market_entry_or_for_cross_margin():
    """An entry is a post-only limit; the only market order closes."""
    builders = [name for name, _ in inspect.getmembers(orders, inspect.isfunction)
                if name.startswith("build_")]
    assert sorted(builders) == ["build_entry_order", "build_market_close_order",
                                "build_partial_tp_order", "build_stop_order"]
    assert orders.MARGIN_MODE == "isolated"
    source = inspect.getsource(orders)
    assert '"marginMode": MARGIN_MODE' in source
    assert source.count('"marginMode":') == 2  # the order builder and the stop builder
