"""Order maths and Bitget UTA v3 hedge-mode payloads for the admin path.

Ported from ``runeclaw-bitget-bot`` @ ``93d6c5dd`` (``orders.py`` and the
payload rules of ``safety.py``; proprietary, same owner).
``tests/test_v21_trade_orders_parity.py`` holds this file to what that code
returns. Everything is ``Decimal`` and rounded to the contract's precision in
a stated direction, and every payload passes :func:`assert_v3_payload_safe`
before it leaves this module.

Hedge-mode direction: ``posSide`` names the position and ``side`` the
economic direction of the order.

=============  ========  ===========
intent         ``side``  ``posSide``
=============  ========  ===========
open long      buy       long
close long     sell      long
open short     sell      short
close short    buy       short
=============  ========  ===========

``reduceOnly`` is never sent (Bitget rejects it together with ``posSide``),
and every payload names ``marginMode: isolated``. There is no builder here
for cross margin, and none for a market entry: this path opens with a
post-only limit and nothing else.
"""
from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from typing import Any

from bot.core.v21 import recipe

LONG = recipe.LONG
SHORT = recipe.SHORT
SIDES = (LONG, SHORT)

CATEGORY = "USDT-FUTURES"
MARGIN_MODE = "isolated"

ENDPOINT_ORDER = "order"
ENDPOINT_STRATEGY = "strategy"

KIND_ENTRY = "en"
KIND_TAKE_PROFIT = "tp"
KIND_STOP = "sl"
KIND_CLOSE = "mc"
KINDS = (KIND_ENTRY, KIND_TAKE_PROFIT, KIND_STOP, KIND_CLOSE)

#: What every order of this path starts with. The live v2.1 daemon's is
#: ``rc21``; the two differ so that neither can take the other's order for
#: its own.
OID_PREFIX = "rca1"
CLIENT_OID_MAX = 32
TICKET_RE = re.compile(r"^[a-z2-7]{8}$")
_CLIENT_OID_RE = re.compile(r"^[A-Za-z0-9_:-]{1,32}$")
#: Classic v2 request fields. Their presence means a payload was built for
#: the wrong API.
V2_KEYS = frozenset({
    "productType", "marginCoin", "tradeSide", "size", "force", "holdSide", "planType",
    "triggerPrice", "triggerType", "presetStopLossPrice", "presetStopSurplusPrice",
})


class OrderBuildError(ValueError):
    """An order cannot be built from the given inputs."""


class PayloadViolation(Exception):
    """A payload breaks a rule every order of this path must meet. Always a bug."""


@dataclass(frozen=True)
class ContractSpec:
    symbol: str
    price_place: int
    tick: Decimal
    volume_place: int
    size_multiplier: Decimal
    min_trade_num: Decimal
    min_trade_usdt: Decimal
    status: str
    contract_max_leverage: int


@dataclass(frozen=True)
class Ticker:
    symbol: str
    bid: Decimal
    ask: Decimal
    last: Decimal
    mark: Decimal


@dataclass(frozen=True)
class Sizing:
    margin: Decimal
    size: Decimal
    notional: Decimal
    skip_reason: str | None


@dataclass(frozen=True)
class Skip:
    """A decision not to place an order, with the reason."""

    reason: str


@dataclass(frozen=True)
class OrderRequest:
    kind: str
    endpoint: str
    symbol: str
    side: str
    client_oid: str
    closing: bool
    qty: Decimal
    price: Decimal | None
    trigger_price: Decimal | None
    payload: dict[str, Any]


# --- payload rules --------------------------------------------------------------------


def assert_hedge_payload_safe(payload: Any) -> None:
    """Refuse any mapping key containing ``reduce``, at any depth."""
    if isinstance(payload, Mapping):
        for key, value in payload.items():
            if "reduce" in str(key).lower():
                raise PayloadViolation("a hedge-mode payload must not carry a reduce key")
            assert_hedge_payload_safe(value)
    elif isinstance(payload, (list, tuple)):
        for item in payload:
            assert_hedge_payload_safe(item)


def assert_v3_payload_safe(payload: Mapping[str, Any]) -> None:
    """The structural rules every order or stop payload of this path meets."""
    assert_hedge_payload_safe(payload)
    if V2_KEYS & set(payload):
        raise PayloadViolation("the payload carries a Classic v2 field")
    if payload.get("category") != CATEGORY:
        raise PayloadViolation(f"the payload category must be {CATEGORY}")
    if payload.get("posSide") not in SIDES:
        raise PayloadViolation("a hedge-mode payload needs posSide long or short")
    if payload.get("marginMode") != MARGIN_MODE:
        raise PayloadViolation("the payload marginMode must be isolated")
    if not _CLIENT_OID_RE.match(str(payload.get("clientOid", ""))):
        raise PayloadViolation("the payload needs a clientOid of at most 32 plain characters")
    if not payload.get("qty"):
        raise PayloadViolation("the payload needs an explicit qty")
    if "stopLoss" in payload:
        # A stop is a quantity-scoped strategy order; its side follows posSide.
        if payload.get("type") != "tpsl" or payload.get("tpslMode") != "partial":
            raise PayloadViolation("a stop must be a partial tpsl strategy order")
    elif payload.get("side") not in ("buy", "sell"):
        raise PayloadViolation("an order payload needs side buy or sell")


def own_prefix(symbol: str) -> str:
    """What every clientOid of this path on ``symbol`` starts with."""
    return f"{OID_PREFIX}-{symbol}-"


def assert_own(client_oid: str, symbol: str, universe: Collection[str]) -> None:
    """Refuse anything that is not this path's order on a symbol of the recipe."""
    if symbol not in universe:
        raise PayloadViolation("not a symbol of the recipe")
    if not client_oid.startswith(own_prefix(symbol)):
        raise PayloadViolation("the order does not carry this path's clientOid")


def make_client_oid(symbol: str, kind: str, ticket: str, seq: int) -> str:
    """``<prefix>-<symbol>-<kind>-<ticket>-<seq>``: unique through the ticket id."""
    if kind not in KINDS:
        raise OrderBuildError("unknown order kind")
    if not TICKET_RE.match(ticket):
        raise OrderBuildError("a ticket id is eight characters of a-z and 2-7")
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
        raise OrderBuildError("the order sequence is a whole number from 0")
    client_oid = f"{own_prefix(symbol)}{kind}-{ticket}-{seq}"
    if len(client_oid) > CLIENT_OID_MAX:
        raise OrderBuildError(f"{symbol}: the clientOid would exceed {CLIENT_OID_MAX} characters")
    return client_oid


# --- rounding -------------------------------------------------------------------------


def round_price(price: Decimal, spec: ContractSpec, rounding: str) -> Decimal:
    """Snap ``price`` to the contract tick, in a direction the caller states."""
    if rounding not in (ROUND_DOWN, ROUND_UP):
        raise OrderBuildError("price rounding must be explicit: ROUND_DOWN or ROUND_UP")
    if spec.tick <= 0:
        raise OrderBuildError(f"{spec.symbol}: invalid price tick")
    return (price / spec.tick).to_integral_value(rounding=rounding) * spec.tick


def floor_size(size: Decimal, spec: ContractSpec) -> Decimal:
    """Floor ``size`` to a multiple of the contract step, within its precision."""
    step = spec.size_multiplier
    if step <= 0:
        raise OrderBuildError(f"{spec.symbol}: invalid quantity step")
    floored = (size / step).to_integral_value(rounding=ROUND_DOWN) * step
    quantum = Decimal(1).scaleb(-spec.volume_place)
    if floored != floored.quantize(quantum, rounding=ROUND_DOWN):
        raise OrderBuildError(f"{spec.symbol}: the quantity step is finer than its precision")
    return floored


def _exact(value: Decimal, places: int, what: str, spec: ContractSpec) -> str:
    """Format at the contract precision, refusing a value that would have to be rounded."""
    quantized = value.quantize(Decimal(1).scaleb(-places))
    if quantized != value:
        raise OrderBuildError(f"{spec.symbol}: {what} is finer than the contract allows")
    return format(quantized, "f")


def fmt_price(price: Decimal, spec: ContractSpec) -> str:
    return _exact(price, spec.price_place, "price", spec)


def fmt_size(size: Decimal, spec: ContractSpec) -> str:
    """Sizes are never rounded here: a quantity off the contract step is a bug or dust."""
    if size % spec.size_multiplier != 0:
        raise OrderBuildError(f"{spec.symbol}: size is not a multiple of the contract step")
    return _exact(size, spec.volume_place, "size", spec)


def below_minimum(size: Decimal, price: Decimal, spec: ContractSpec) -> str | None:
    """The reason ``size`` at ``price`` is under the contract minimums, or None."""
    if size <= 0 or size < spec.min_trade_num:
        return "below_min_trade_num"
    if size * price < spec.min_trade_usdt:
        return "below_min_trade_usdt"
    return None


# --- sizing and price levels ----------------------------------------------------------


def size_entry(*, price: Decimal, margin: Decimal, leverage: int, spec: ContractSpec) -> Sizing:
    """Contracts for ``margin`` at ``leverage``, floored to the contract precision.

    The size is only ever rounded down, so the margin cannot be exceeded. An
    order under the contract minimums is skipped, not bumped.
    """
    if price <= 0 or margin <= 0 or leverage < 1:
        raise OrderBuildError(f"{spec.symbol}: price, margin and leverage must be positive")
    size = floor_size(margin * leverage / price, spec)
    skip = below_minimum(size, price, spec)
    if leverage > spec.contract_max_leverage:
        skip = "leverage_above_instrument_max"
    return Sizing(margin=margin, size=size, notional=size * price, skip_reason=skip)


def stop_price(side: str, entry: Decimal, atr: Decimal, mult: Decimal,
               spec: ContractSpec) -> Decimal:
    """The stop trigger, rounded toward entry so it never sits beyond ``mult`` ATR."""
    if side == LONG:
        price = round_price(entry - mult * atr, spec, ROUND_UP)
    else:
        price = round_price(entry + mult * atr, spec, ROUND_DOWN)
    if price <= 0:
        raise OrderBuildError(f"{spec.symbol}: the stop price would not be positive")
    return price


def take_profit_price(side: str, entry: Decimal, atr: Decimal, mult: Decimal,
                      spec: ContractSpec) -> Decimal:
    """The take-profit limit, rounded away from entry (never closer than ``mult`` ATR)."""
    if side == LONG:
        return round_price(entry + mult * atr, spec, ROUND_UP)
    price = round_price(entry - mult * atr, spec, ROUND_DOWN)
    if price <= 0:
        raise OrderBuildError(f"{spec.symbol}: the take-profit price would not be positive")
    return price


def passive_entry_price(*, is_buy: bool, bid: Decimal, ask: Decimal,
                        spec: ContractSpec) -> Decimal:
    """The top-of-book price of a post-only order: a buy joins the bid, a sell the ask."""
    if bid <= 0 or ask <= 0 or bid > ask:
        raise OrderBuildError(f"{spec.symbol}: unusable top of book")
    return round_price(bid, spec, ROUND_DOWN) if is_buy else round_price(ask, spec, ROUND_UP)


def is_buy_order(side: str, *, closing: bool) -> bool:
    """Opening a long or closing a short buys; the other two sell."""
    return (side == LONG) != closing


# --- payload builders -----------------------------------------------------------------


def _checked(kind: str, endpoint: str, *, spec: ContractSpec, side: str, closing: bool,
             qty: Decimal, price: Decimal | None, trigger_price: Decimal | None,
             client_oid: str, payload: dict[str, Any]) -> OrderRequest:
    assert_v3_payload_safe(payload)
    return OrderRequest(kind=kind, endpoint=endpoint, symbol=spec.symbol, side=side,
                        client_oid=client_oid, closing=closing, qty=qty, price=price,
                        trigger_price=trigger_price, payload=payload)


def _order(kind: str, *, spec: ContractSpec, side: str, closing: bool, size: Decimal,
           price: Decimal | None, client_oid: str) -> OrderRequest:
    """A post-only limit order when ``price`` is given, otherwise a market order."""
    if side not in SIDES:
        raise OrderBuildError(f"{spec.symbol}: the position side is long or short")
    if size <= 0:
        raise OrderBuildError(f"{spec.symbol}: the order size must be positive")
    payload: dict[str, Any] = {
        "category": CATEGORY,
        "symbol": spec.symbol,
        "qty": fmt_size(size, spec),
        "side": "buy" if is_buy_order(side, closing=closing) else "sell",
        "posSide": side,
        "orderType": "market" if price is None else "limit",
        "marginMode": MARGIN_MODE,
        "clientOid": client_oid,
    }
    if price is not None:
        reason = below_minimum(size, price, spec)
        if reason is not None:
            raise OrderBuildError(f"{spec.symbol}: the order is {reason}")
        payload |= {"price": fmt_price(price, spec), "timeInForce": "post_only"}
    return _checked(kind, ENDPOINT_ORDER, spec=spec, side=side, closing=closing, qty=size,
                    price=price, trigger_price=None, client_oid=client_oid, payload=payload)


def build_entry_order(*, spec: ContractSpec, side: str, price: Decimal, size: Decimal,
                      client_oid: str) -> OrderRequest:
    """The post-only limit entry. No stop is attached: see :func:`build_stop_order`."""
    return _order(KIND_ENTRY, spec=spec, side=side, closing=False, size=size, price=price,
                  client_oid=client_oid)


def build_partial_tp_order(*, spec: ContractSpec, side: str, position_size: Decimal,
                           entry_price: Decimal, atr: Decimal,
                           client_oid: str) -> OrderRequest | Skip:
    """A post-only close of the recipe's fraction at entry plus or minus its ATR multiple.

    Skipped when either the closing part or what would be left behind is
    under the contract minimums.
    """
    price = take_profit_price(side, entry_price, atr, recipe.TP_ATR_MULT, spec)
    size = floor_size(position_size * recipe.TP_FRACTION, spec)
    reason = below_minimum(size, price, spec)
    if reason is not None:
        return Skip(f"tp_{reason}")
    remainder_reason = below_minimum(position_size - size, price, spec)
    if remainder_reason is not None:
        return Skip(f"tp_remainder_{remainder_reason}")
    return _order(KIND_TAKE_PROFIT, spec=spec, side=side, closing=True, size=size,
                  price=price, client_oid=client_oid)


def build_stop_order(*, spec: ContractSpec, side: str, size: Decimal, trigger: Decimal,
                     reference_price: Decimal, client_oid: str) -> OrderRequest:
    """The stop: a partial TP/SL strategy order for exactly ``size`` contracts.

    Triggered on the mark price and executed at market. It is sized to this
    path's own quantity, never the whole position.
    """
    if side not in SIDES:
        raise OrderBuildError(f"{spec.symbol}: the position side is long or short")
    if size <= 0:
        raise OrderBuildError(f"{spec.symbol}: the stop size must be positive")
    wrong = trigger >= reference_price if side == LONG else trigger <= reference_price
    if wrong or trigger <= 0:
        raise OrderBuildError(f"{spec.symbol}: the stop is on the wrong side of entry")
    payload: dict[str, Any] = {
        "category": CATEGORY,
        "symbol": spec.symbol,
        "type": "tpsl",
        "tpslMode": "partial",
        "qty": fmt_size(size, spec),
        "posSide": side,
        "marginMode": MARGIN_MODE,
        "stopLoss": fmt_price(trigger, spec),
        "slTriggerBy": "mark",
        "slOrderType": "market",
        "clientOid": client_oid,
    }
    return _checked(KIND_STOP, ENDPOINT_STRATEGY, spec=spec, side=side, closing=True,
                    qty=size, price=None, trigger_price=trigger, client_oid=client_oid,
                    payload=payload)


def build_market_close_order(*, spec: ContractSpec, side: str, size: Decimal,
                             client_oid: str) -> OrderRequest:
    """A market close of this path's own quantity."""
    return _order(KIND_CLOSE, spec=spec, side=side, closing=True, size=size, price=None,
                  client_oid=client_oid)
