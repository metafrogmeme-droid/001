"""Paper: the same client, with the account held in memory.

Nothing is signed and nothing is sent. Market data is read keyless from the
venue, through the client's own reads. Every call that would be signed is
answered here instead, in the shapes Bitget answers in, so on paper the
client's own payload rules and its own parsing run exactly as they do for
real, and a payload the venue's rules refuse is refused on paper too.

What paper does not do is simulate a market. An entry fills in full at its
own limit price the moment it is placed, which a real post-only order may
not. A stop and a take-profit rest and never trigger. Paper shows the path
end to end: the gate, the ticket, the caps, the orders that would be sent.
"""
from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Mapping
from decimal import Decimal
from typing import Any

from . import book, flags
from .orders import CATEGORY, LONG, MARGIN_MODE
from .venue import (
    ACCOUNT_MODE,
    HOLD_MODE,
    ORDER_NOT_FOUND_CODES,
    PATH_CANCEL_ORDER,
    PATH_CANCEL_STRATEGY,
    PATH_ORDER_INFO,
    PATH_PLACE_ORDER,
    PATH_PLACE_STRATEGY,
    PATH_POSITIONS,
    PATH_SET_LEVERAGE,
    PATH_SETTINGS,
    PATH_UNFILLED_ORDERS,
    PATH_UNFILLED_STRATEGY,
    BitgetVenue,
    Transport,
    VenueError,
)

_NOT_FOUND = sorted(ORDER_NOT_FOUND_CODES)[0]
_LIVE, _FILLED, _CANCELLED = "live", "filled", "cancelled"


class PaperVenue(BitgetVenue):
    """A :class:`BitgetVenue` with no key, whose account is a few dictionaries."""

    def __init__(self, held: Iterable[Mapping[str, Any]], *, transport: Transport | None = None,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        super().__init__(credentials=None, demo=False, transport=transport, sleep=sleep)
        self._paper_orders: dict[str, dict[str, str]] = {}
        self._paper_stops: dict[str, str] = {}
        self._paper_leverage: dict[str, str] = {}
        self._paper_positions: dict[tuple[str, str], Decimal] = {}
        for record in held:
            if record.get("mode") != flags.PAPER or record.get("state") != book.STATE_OPEN:
                continue
            symbol, side = str(record["symbol"]), str(record["side"])
            key = (symbol, side)
            self._paper_positions[key] = self._paper_positions.get(key, Decimal(0)) + Decimal(
                str(record["size"]))
            if record.get("stop_oid"):
                self._paper_stops[str(record["stop_oid"])] = symbol
            if record.get("tp_oid") and not record.get("tp_done"):
                self._paper_orders[str(record["tp_oid"])] = self._paper_row(symbol, _LIVE, "0")

    @staticmethod
    def _paper_row(symbol: str, status: str, filled: str, price: str = "",
                   cancel: str = "") -> dict[str, str]:
        return {"symbol": symbol, "orderStatus": status, "cumExecQty": filled,
                "avgPrice": price, "cancelReason": cancel}

    def _call(self, method: str, path: str, *, params: Mapping[str, str] | None = None,
              payload: Mapping[str, Any] | None = None, signed: bool = False,
              retry_ambiguous: bool = True) -> Any:
        """A public read goes to the venue. A signed call is answered from memory."""
        if not signed:
            return super()._call(method, path, params=params, payload=payload, signed=False,
                                 retry_ambiguous=retry_ambiguous)
        body: Mapping[str, Any] = (params if method == "GET" else payload) or {}
        if path == PATH_SETTINGS:
            return {"accountMode": ACCOUNT_MODE, "holdMode": HOLD_MODE, "symbolConfigList": [
                {"category": CATEGORY, "symbol": symbol, "marginMode": MARGIN_MODE,
                 "leverage": leverage} for symbol, leverage in self._paper_leverage.items()]}
        if path == PATH_SET_LEVERAGE:
            self._paper_leverage[str(body["symbol"])] = str(body["leverage"])
            return {}
        if path == PATH_POSITIONS:
            return [{"symbol": symbol, "posSide": side, "total": str(size), "avgPrice": ""}
                    for (symbol, side), size in self._paper_positions.items() if size > 0]
        if path == PATH_PLACE_ORDER:
            return self._paper_place(body)
        if path == PATH_ORDER_INFO:
            row = self._paper_orders.get(str(body.get("clientOid")))
            if row is None:
                raise VenueError(method, path, 400, _NOT_FOUND, sent=False)
            return dict(row)
        if path == PATH_CANCEL_ORDER:
            row = self._paper_orders.get(str(body.get("clientOid")))
            if row is None or row["orderStatus"] != _LIVE:
                raise VenueError(method, path, 400, _NOT_FOUND, sent=False)
            row["orderStatus"], row["cancelReason"] = _CANCELLED, "normal_cancel"
            return {}
        if path == PATH_UNFILLED_ORDERS:
            return [{"symbol": row["symbol"], "orderId": oid, "clientOid": oid}
                    for oid, row in self._paper_orders.items()
                    if row["orderStatus"] == _LIVE and row["symbol"] == body.get("symbol")]
        if path == PATH_PLACE_STRATEGY:
            oid = str(body["clientOid"])
            self._paper_stops[oid] = str(body["symbol"])
            return {"orderId": oid, "clientOid": oid}
        if path == PATH_CANCEL_STRATEGY:
            if self._paper_stops.pop(str(body.get("clientOid")), None) is None:
                raise VenueError(method, path, 400, _NOT_FOUND, sent=False)
            return {}
        if path == PATH_UNFILLED_STRATEGY:
            return [{"symbol": symbol, "orderId": oid, "clientOid": oid}
                    for oid, symbol in self._paper_stops.items()]
        raise VenueError(method, path, 0, "path_not_allowed", sent=False)

    def _paper_place(self, body: Mapping[str, Any]) -> dict[str, str]:
        oid, symbol, side = str(body["clientOid"]), str(body["symbol"]), str(body["posSide"])
        opening = (body["side"] == "buy") == (side == LONG)
        if not opening and body.get("orderType") == "limit":
            # The take-profit: it rests, and on paper nothing ever fills it.
            self._paper_orders[oid] = self._paper_row(symbol, _LIVE, "0")
            return {"orderId": oid, "clientOid": oid}
        qty = Decimal(str(body["qty"]))
        self._paper_orders[oid] = self._paper_row(
            symbol, _FILLED, str(qty), str(body.get("price") or ""))
        key = (symbol, side)
        held = self._paper_positions.get(key, Decimal(0))
        self._paper_positions[key] = max(Decimal(0), held + (qty if opening else -qty))
        return {"orderId": oid, "clientOid": oid}
