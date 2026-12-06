"""An in-memory stand-in for the Bitget UTA v3 API, for the admin v2.1 path's tests.

It implements the transport the path's client sends through, so the real
client and the real order flow run against it with no network. It checks
every signature, checks the Demo header against the environment the test
says it is, refuses a payload the path's own rules would refuse, fails the
test outright on a path it does not know, and records every request.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from bot.core.v21_trade import orders, venue

KEYS = {"api_key": "test-key", "api_secret": "test-secret", "passphrase": "test-phrase"}
HOST = "https://api.bitget.com"

INSTRUMENTS = {
    "BTCUSDT": ("1", "0.1", "4", "0.0001", "0.0001", "5", "125"),
    "ETHUSDT": ("2", "0.01", "2", "0.01", "0.01", "5", "100"),
    "SUIUSDT": ("4", "0.0001", "1", "0.1", "0.1", "5", "75"),
    "ZECUSDT": ("2", "0.01", "3", "0.001", "0.001", "5", "3"),
}
BOOKS = {
    "BTCUSDT": ("97000.0", "97000.1"),
    "ETHUSDT": ("3700.00", "3700.01"),
    "SUIUSDT": ("4.0000", "4.0001"),
    "ZECUSDT": ("58.00", "58.01"),
}


class Refused(Exception):
    """The fake answers with this Bitget code."""

    def __init__(self, code: str, status: int = 400) -> None:
        super().__init__(code)
        self.code, self.status = code, status


class NetworkDown(Exception):
    """Planted in ``fail``: the request is lost. ``after`` says whether it landed first."""

    def __init__(self, landed: bool = False) -> None:
        super().__init__("network")
        self.landed = landed


class FakeBitget:
    def __init__(self, *, demo: bool = False, keys: dict[str, str] | None = None) -> None:
        self.demo = demo
        #: The key this account answers to. Any other key on a signed request fails the test.
        self.keys = dict(KEYS if keys is None else keys)
        self.requests: list[dict[str, Any]] = []
        self.instruments = dict(INSTRUMENTS)
        self.books = dict(BOOKS)
        self.account_mode = "unified"
        self.hold_mode = "hedge_mode"
        self.symbol_config: dict[str, dict[str, str]] = {}
        self.leverage_sticks = True
        self.orders: dict[str, dict[str, Any]] = {}
        self.stops: dict[str, dict[str, Any]] = {}
        self.positions: dict[tuple[str, str], Decimal] = {}
        #: What an OPENING limit order does when placed: "full", "none",
        #: "post_only_reject", or a quantity that fills. A closing limit rests.
        self.fill: Any = "full"
        #: What a MARKET order does when placed: "full", "none" (accepted and
        #: not filled yet), or a quantity that fills.
        self.market_fill: Any = "full"
        #: symbol -> the contract's status, for one the venue is not trading now.
        self.statuses: dict[str, str] = {}
        #: path -> a list of things to raise or answer, one per request, first first.
        self.fail: dict[str, list[Any]] = {}
        self.stop_needs_position = True
        self._seq = 0

    # --- what a test reads ------------------------------------------------------------

    def sent(self, path: str) -> list[dict[str, Any]]:
        return [r for r in self.requests if r["path"] == path]

    def writes(self) -> list[dict[str, Any]]:
        return [r for r in self.requests if r["method"] == "POST"]

    def position(self, symbol: str, side: str) -> Decimal:
        return self.positions.get((symbol, side), Decimal(0))

    # --- what a test does to the venue ------------------------------------------------

    def fill_order(self, client_oid: str, qty: Decimal | None = None) -> None:
        order = self.orders[client_oid]
        want = Decimal(order["payload"]["qty"])
        add = (want - order["filled"]) if qty is None else qty
        self._apply_fill(order, add)

    def trigger_stop(self, client_oid: str) -> None:
        stop = self.stops.pop(client_oid)
        key = (stop["symbol"], stop["posSide"])
        self.positions[key] = max(Decimal(0), self.position(*key) - Decimal(stop["qty"]))

    def seed_foreign_order(self, symbol: str, client_oid: str = "other-bot-1") -> None:
        self.orders[client_oid] = {
            "payload": {"symbol": symbol, "qty": "1", "clientOid": client_oid, "side": "buy",
                        "posSide": "long", "orderType": "limit", "price": "1"},
            "status": "live", "filled": Decimal(0), "avg": None, "cancel": None,
            "orderId": "f1"}

    # --- the transport ----------------------------------------------------------------

    def send(self, method: str, url: str, headers: dict[str, str], body: bytes | None,
             timeout: float) -> tuple[int, bytes]:
        assert url.startswith(HOST + "/"), url
        parts = urlsplit(url)
        path, params = parts.path, dict(parse_qsl(parts.query))
        payload = json.loads(body) if body else None
        lower = {k.lower(): v for k, v in headers.items()}
        assert (lower.get("paptrading") == "1") == self.demo, "the Demo header is wrong"
        signed = path not in venue.PUBLIC_PATHS
        if signed:
            self._check_signature(method, parts, body, lower)
        else:
            assert "access-key" not in lower, "a public read carried the key"
        self.requests.append({"method": method, "path": path, "params": params,
                              "payload": payload, "headers": lower})
        planted = self.fail.get(path)
        if planted:
            item = planted.pop(0)
            if isinstance(item, NetworkDown):
                if item.landed:
                    self._route(method, path, params, payload)
                raise venue.VenueError(method, "", 0, "URLError")
            if isinstance(item, tuple):
                status, code = item
                return status, json.dumps({"code": code, "msg": "planted text"}).encode()
        try:
            data = self._route(method, path, params, payload)
        except Refused as exc:
            return exc.status, json.dumps({"code": exc.code, "msg": "planted text"}).encode()
        return 200, json.dumps({"code": "00000", "msg": "success", "data": data}).encode()

    def _check_signature(self, method: str, parts: Any, body: bytes | None,
                         headers: dict[str, str]) -> None:
        assert headers.get("access-key") == self.keys["api_key"], "wrong key on a signed request"
        assert headers.get("access-passphrase") == self.keys["passphrase"]
        target = parts.path + (f"?{parts.query}" if parts.query else "")
        prehash = headers["access-timestamp"] + method + target + (body.decode() if body else "")
        want = base64.b64encode(hmac.new(
            self.keys["api_secret"].encode(), prehash.encode(), hashlib.sha256).digest()).decode()
        assert headers.get("access-sign") == want, "bad signature"

    def _route(self, method: str, path: str, params: dict[str, str], payload: Any) -> Any:
        handler = {
            venue.PATH_INSTRUMENTS: self._instruments, venue.PATH_TICKERS: self._tickers,
            venue.PATH_SETTINGS: self._settings, venue.PATH_SET_LEVERAGE: self._set_leverage,
            venue.PATH_POSITIONS: self._positions, venue.PATH_PLACE_ORDER: self._place,
            venue.PATH_ORDER_INFO: self._order_info, venue.PATH_CANCEL_ORDER: self._cancel,
            venue.PATH_UNFILLED_ORDERS: self._unfilled,
            venue.PATH_PLACE_STRATEGY: self._place_stop,
            venue.PATH_CANCEL_STRATEGY: self._cancel_stop,
            venue.PATH_UNFILLED_STRATEGY: self._unfilled_stops,
        }.get(path)
        assert handler is not None, f"the path sent a request this venue does not know: {path}"
        return handler(params if method == "GET" else payload)

    # --- endpoints --------------------------------------------------------------------

    def _instruments(self, params: dict[str, str]) -> Any:
        assert params == {"category": "USDT-FUTURES"}
        return [{"symbol": symbol, "category": "USDT-FUTURES", "pricePrecision": row[0],
                 "priceMultiplier": row[1], "quantityPrecision": row[2],
                 "quantityMultiplier": row[3], "minOrderQty": row[4], "minOrderAmount": row[5],
                 "maxLeverage": row[6], "status": self.statuses.get(symbol, "online")}
                for symbol, row in self.instruments.items()]

    def _tickers(self, params: dict[str, str]) -> Any:
        bid, ask = self.books[params["symbol"]]
        return [{"symbol": params["symbol"], "bid1Price": bid, "ask1Price": ask,
                 "lastPrice": bid, "markPrice": bid}]

    def _settings(self, _params: Any) -> Any:
        return {"accountMode": self.account_mode, "holdMode": self.hold_mode,
                "symbolConfigList": [
                    {"category": "USDT-FUTURES", "symbol": symbol, **row}
                    for symbol, row in self.symbol_config.items()]}

    def _set_leverage(self, payload: dict[str, Any]) -> Any:
        assert payload["marginMode"] == "isolated" and payload["category"] == "USDT-FUTURES"
        assert payload["posSide"] in ("long", "short")
        if self.leverage_sticks:
            self.symbol_config[payload["symbol"]] = {
                "marginMode": "isolated", "leverage": payload["leverage"]}
        return {}

    def _positions(self, _params: Any) -> Any:
        return [{"symbol": symbol, "posSide": side, "total": str(size), "avgPrice": "1"}
                for (symbol, side), size in self.positions.items() if size > 0]

    def _apply_fill(self, order: dict[str, Any], qty: Decimal) -> None:
        payload = order["payload"]
        want = Decimal(payload["qty"])
        order["filled"] += qty
        order["status"] = "filled" if order["filled"] >= want else "partially_filled"
        order["avg"] = payload.get("price") or self.books[payload["symbol"]][0]
        opening = (payload["side"] == "buy") == (payload["posSide"] == "long")
        key = (payload["symbol"], payload["posSide"])
        self.positions[key] = self.position(*key) + (qty if opening else -qty)

    def _place(self, payload: dict[str, Any]) -> Any:
        orders.assert_v3_payload_safe(payload)
        oid = payload["clientOid"]
        if oid in self.orders:
            raise Refused("25212")
        self._seq += 1
        order = {"payload": payload, "status": "live", "filled": Decimal(0), "avg": None,
                 "cancel": None, "orderId": f"o{self._seq}"}
        self.orders[oid] = order
        want = Decimal(payload["qty"])
        opening = (payload["side"] == "buy") == (payload["posSide"] == "long")
        if payload["orderType"] == "market":
            if self.market_fill == "full":
                self._apply_fill(order, want)
            elif self.market_fill != "none":
                self._apply_fill(order, Decimal(str(self.market_fill)))
        elif not opening:
            pass  # a closing limit (the take-profit) rests until a test fills it
        elif self.fill == "full":
            self._apply_fill(order, want)
        elif self.fill == "post_only_reject":
            order["status"], order["cancel"] = "cancelled", "post_only_fill_cancel"
        elif self.fill != "none":
            self._apply_fill(order, Decimal(str(self.fill)))
        return {"orderId": order["orderId"], "clientOid": oid}

    def _order_info(self, params: dict[str, str]) -> Any:
        order = self.orders.get(params["clientOid"])
        if order is None:
            raise Refused("25204")
        return {"symbol": order["payload"]["symbol"], "orderId": order["orderId"],
                "orderStatus": order["status"], "cumExecQty": str(order["filled"]),
                "avgPrice": order["avg"] or "", "cancelReason": order["cancel"] or ""}

    def _cancel(self, payload: dict[str, Any]) -> Any:
        assert payload["category"] == "USDT-FUTURES"
        order = self.orders.get(payload["clientOid"])
        if order is None or order["status"] not in ("live", "partially_filled"):
            raise Refused("25204")
        order["status"], order["cancel"] = "cancelled", "normal_cancel"
        return {}

    def _unfilled(self, params: dict[str, str]) -> Any:
        return [{"symbol": o["payload"]["symbol"], "orderId": o["orderId"], "clientOid": oid}
                for oid, o in self.orders.items()
                if o["status"] in ("live", "partially_filled")
                and o["payload"]["symbol"] == params["symbol"]]

    def _place_stop(self, payload: dict[str, Any]) -> Any:
        orders.assert_v3_payload_safe(payload)
        oid = payload["clientOid"]
        if oid in self.stops:
            raise Refused("25212")
        if self.stop_needs_position and self.position(
                payload["symbol"], payload["posSide"]) < Decimal(payload["qty"]):
            raise Refused("43023")
        self._seq += 1
        self.stops[oid] = dict(payload) | {"orderId": f"s{self._seq}"}
        return {"orderId": f"s{self._seq}", "clientOid": oid}

    def _cancel_stop(self, payload: dict[str, Any]) -> Any:
        if payload["clientOid"] not in self.stops:
            raise Refused("25204")
        del self.stops[payload["clientOid"]]
        return {}

    def _unfilled_stops(self, params: dict[str, str]) -> Any:
        assert params == {"category": "USDT-FUTURES", "type": "tpsl"}
        return [{"symbol": s["symbol"], "orderId": s["orderId"], "clientOid": oid}
                for oid, s in self.stops.items()]


def bitget(fake: FakeBitget, *, keys: dict[str, str] | None = KEYS) -> venue.BitgetVenue:
    """The real client, sending through ``fake`` and never sleeping."""
    return venue.BitgetVenue(credentials=keys, demo=fake.demo, transport=fake,
                             sleep=lambda _s: None)


class KeyRouter:
    """Several accounts behind one transport: a signed request goes to the key's own account.

    A public read goes to the first account. A signed request with a key no
    account answers to fails the test.
    """

    def __init__(self, *accounts: FakeBitget) -> None:
        self.accounts = accounts

    def send(self, method: str, url: str, headers: dict[str, str], body: bytes | None,
             timeout: float) -> tuple[int, bytes]:
        key = {k.lower(): v for k, v in headers.items()}.get("access-key")
        if key is None:
            return self.accounts[0].send(method, url, headers, body, timeout)
        for account in self.accounts:
            if account.keys["api_key"] == key:
                return account.send(method, url, headers, body, timeout)
        raise AssertionError("a signed request carried a key no account here answers to")
