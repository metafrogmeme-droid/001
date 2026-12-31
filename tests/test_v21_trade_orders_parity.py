"""The admin path's order primitives return what the live v2.1 daemon's return.

``tests/fixtures/v21_trade_orders_golden.json`` holds the answers of
``runeclaw-bitget-bot``'s own ``orders.py`` (recorded by
``tests/build_v21_trade_golden.py``, never run here). Sizes, stop and
take-profit prices, the passive entry price and all four payloads must match
them exactly, including which orders are skipped and why.
"""
from __future__ import annotations

import json
import pathlib
from decimal import Decimal

import pytest

from bot.core.v21 import recipe
from bot.core.v21_trade import orders
from tests import build_v21_trade_golden as build

FIXTURE = pathlib.Path(__file__).resolve().parent / "fixtures" / "v21_trade_orders_golden.json"
GOLDEN = json.loads(FIXTURE.read_text(encoding="utf-8"))
SPECS = {
    row[0]: orders.ContractSpec(
        symbol=row[0], price_place=row[1], tick=Decimal(row[2]), volume_place=row[3],
        size_multiplier=Decimal(row[4]), min_trade_num=Decimal(row[5]),
        min_trade_usdt=Decimal(row[6]), status="online", contract_max_leverage=row[7])
    for row in GOLDEN["specs"]
}
CASES = GOLDEN["cases"]


def _id(case):
    return "{symbol}-{side}-{price}-{margin}x{leverage}".format(**case)


def _oid(symbol, kind):
    return orders.make_client_oid(symbol, kind, "abcd2345", 0)


def test_the_fixture_was_recorded_under_the_recipe_this_repo_pins():
    note = GOLDEN["_note"]
    assert note["source_commit"].startswith("93d6c5dd")
    assert Decimal(note["stop_atr_mult"]) == recipe.STOP_ATR_MULT
    assert Decimal(note["tp_atr_mult"]) == recipe.TP_ATR_MULT
    assert Decimal(note["tp_fraction"]) == recipe.TP_FRACTION
    assert len(CASES) == 120


def test_the_builder_reads_its_multiples_from_the_recipe(monkeypatch):
    """The builder types no multiple: the live code is asked at the numbers
    this repo's recipe holds when the fixture is built, and the note says
    where they came from. A recipe that moves without a rebuild fails the
    test above."""
    note = GOLDEN["_note"]
    assert {name: note[name] for name in build.multiples()} == build.multiples()
    assert note["multiples_from"] == build.MULTIPLES_FROM
    assert (build.REPO / build.MULTIPLES_FROM).resolve() == pathlib.Path(
        recipe.__file__).resolve()
    monkeypatch.setattr(recipe, "TP_ATR_MULT", Decimal("7.5"))
    monkeypatch.setattr(recipe, "STOP_ATR_MULT", Decimal("2.5"))
    monkeypatch.setattr(recipe, "TP_FRACTION", Decimal("0.25"))
    assert build.multiples() == {
        "stop_atr_mult": "2.5", "tp_atr_mult": "7.5", "tp_fraction": "0.25"}


def test_the_fixture_reaches_every_outcome_it_is_read_for():
    """A grid where nothing is skipped could not tell a skip from an order."""
    skips = {case["sizing"]["skip"] for case in CASES}
    assert {None, "below_min_trade_num", "leverage_above_instrument_max"} <= skips
    tp = [case["tp_payload"] for case in CASES if "tp_payload" in case]
    assert any("skip" in payload for payload in tp)
    assert any("price" in payload for payload in tp)
    assert {case["side"] for case in CASES} == {"long", "short"}


@pytest.mark.parametrize("case", CASES, ids=_id)
def test_sizes_and_levels_match_the_live_code(case):
    spec = SPECS[case["symbol"]]
    price, atr = Decimal(case["price"]), Decimal(case["atr"])
    sizing = orders.size_entry(price=price, margin=Decimal(case["margin"]),
                               leverage=case["leverage"], spec=spec)
    assert {"size": str(sizing.size), "notional": str(sizing.notional),
            "skip": sizing.skip_reason} == case["sizing"]
    assert sizing.margin == Decimal(case["margin"])
    assert str(orders.stop_price(case["side"], price, atr, recipe.STOP_ATR_MULT, spec)) \
        == case["stop"]
    assert str(orders.take_profit_price(case["side"], price, atr, recipe.TP_ATR_MULT, spec)) \
        == case["take_profit"]
    book = case["book"]
    assert str(orders.passive_entry_price(
        is_buy=case["side"] == "long", bid=Decimal(book["bid"]), ask=Decimal(book["ask"]),
        spec=spec)) == case["passive"]


@pytest.mark.parametrize("case", [c for c in CASES if "entry_payload" in c], ids=_id)
def test_payloads_match_the_live_code(case):
    spec, side, symbol = SPECS[case["symbol"]], case["side"], case["symbol"]
    size, entry, atr = (Decimal(case["sizing"]["size"]), Decimal(case["passive"]),
                        Decimal(case["atr"]))
    assert orders.build_entry_order(
        spec=spec, side=side, price=entry, size=size,
        client_oid=_oid(symbol, orders.KIND_ENTRY)).payload == case["entry_payload"]
    assert orders.build_stop_order(
        spec=spec, side=side, size=size,
        trigger=orders.stop_price(side, entry, atr, recipe.STOP_ATR_MULT, spec),
        reference_price=entry,
        client_oid=_oid(symbol, orders.KIND_STOP)).payload == case["stop_payload"]
    built = orders.build_partial_tp_order(
        spec=spec, side=side, position_size=size, entry_price=entry, atr=atr,
        client_oid=_oid(symbol, orders.KIND_TAKE_PROFIT))
    got = {"skip": built.reason} if isinstance(built, orders.Skip) else built.payload
    assert got == case["tp_payload"]
    assert orders.build_market_close_order(
        spec=spec, side=side, size=size,
        client_oid=_oid(symbol, orders.KIND_CLOSE)).payload == case["close_payload"]
