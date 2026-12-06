"""Bitget UTA v3 requests of the admin v2.1 path.

Request rules ported from ``runeclaw-bitget-bot`` @ ``93d6c5dd``
(``bitget_client.py``; proprietary, same owner): one host, no redirects, a
bounded retry, and an order that is looked up by its ``clientOid`` before it
is ever sent a second time.

What this client can name is :data:`ALLOWED_PATHS` and nothing else. There
is no withdrawal, transfer or wallet path in it, no category-wide cancel and
no close-all. Account-wide settings (account mode, hold mode) are read and
never changed; the one setting it writes is a symbol's isolated leverage,
and never above :data:`flags.HARD_MAX_LEVERAGE`.

Whose keys: the ones handed in, or none. With none, only the public market
reads work; a signed call raises. This client never reads the operator's
keys from the configuration. Signing is ``BitgetV3Client``'s, the one
signing block this repository has, with ``demo`` always stated by the
caller.

An error carries Bitget's own code or a short word, never Bitget's message
and never a request detail.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol
from urllib.parse import urlencode

from bot.core.bitget_v3_client import BITGET_BASE_URL, BitgetV3Client
from bot.core.v21 import recipe

from . import flags
from .orders import (
    CATEGORY,
    ENDPOINT_STRATEGY,
    MARGIN_MODE,
    SIDES,
    ContractSpec,
    OrderRequest,
    Ticker,
    assert_own,
    assert_v3_payload_safe,
    own_prefix,
)

SUCCESS_CODE = "00000"

PATH_INSTRUMENTS = "/api/v3/market/instruments"
PATH_TICKERS = "/api/v3/market/tickers"
PATH_PLACE_ORDER = "/api/v3/trade/place-order"
PATH_CANCEL_ORDER = "/api/v3/trade/cancel-order"
PATH_ORDER_INFO = "/api/v3/trade/order-info"
PATH_UNFILLED_ORDERS = "/api/v3/trade/unfilled-orders"
PATH_PLACE_STRATEGY = "/api/v3/trade/place-strategy-order"
PATH_CANCEL_STRATEGY = "/api/v3/trade/cancel-strategy-order"
PATH_UNFILLED_STRATEGY = "/api/v3/trade/unfilled-strategy-orders"
PATH_SETTINGS = "/api/v3/account/settings"
PATH_SET_LEVERAGE = "/api/v3/account/set-leverage"
PATH_POSITIONS = "/api/v3/position/current-position"

PUBLIC_PATHS = frozenset({PATH_INSTRUMENTS, PATH_TICKERS})
#: Every path this client can send. Anything else is refused before a request is built.
ALLOWED_PATHS = PUBLIC_PATHS | frozenset({
    PATH_PLACE_ORDER, PATH_CANCEL_ORDER, PATH_ORDER_INFO, PATH_UNFILLED_ORDERS,
    PATH_PLACE_STRATEGY, PATH_CANCEL_STRATEGY, PATH_UNFILLED_STRATEGY,
    PATH_SETTINGS, PATH_SET_LEVERAGE, PATH_POSITIONS,
})

#: Bitget codes for "no such order". UNVERIFIED for v3 (carried from the source).
ORDER_NOT_FOUND_CODES = frozenset({"24056", "25204", "40109", "43001", "43020", "43025"})
#: Codes after which the outcome of a write is unknown.
AMBIGUOUS_CODES = frozenset({"40010", "40725", "45001"})
DUPLICATE_OID_CODES = frozenset({"25212"})

ACCOUNT_MODE = "unified"
HOLD_MODE = "hedge_mode"

MAX_RETRIES = 2
BACKOFF_BASE_S = 0.5
TIMEOUT_S = 10.0

STATE_LIVE = "live"
STATE_PARTIAL = "partially_filled"
STATE_FILLED = "filled"
STATE_CANCELED = "canceled"
STATE_NOT_FOUND = "not_found"
OPEN_STATES = (STATE_LIVE, STATE_PARTIAL)
_ORDER_STATES = {
    "live": STATE_LIVE, "new": STATE_LIVE, "partially_filled": STATE_PARTIAL,
    "filled": STATE_FILLED, "cancelled": STATE_CANCELED, "canceled": STATE_CANCELED,
}


class VenueError(Exception):
    """A request did not succeed. ``code`` is Bitget's code or a short word."""

    def __init__(self, method: str, path: str, status: int, code: str, *,
                 sent: bool = True) -> None:
        super().__init__(f"{method} {path}: http {status}, code {code}")
        self.status = status
        self.code = code
        #: False when this client refused before anything left the process.
        self.sent = sent
        #: Whether a write may have happened although this was raised: a
        #: network error (status 0), a 5xx, or one of Bitget's doubtful codes.
        self.ambiguous = sent and (status >= 500 or status == 0 or code in AMBIGUOUS_CODES)


def describe(exc: BaseException) -> str:
    """What a card may say about a failure: the class, and a venue code when there is one."""
    code = getattr(exc, "code", None)
    name = type(exc).__name__
    return f"{name} {code}" if isinstance(exc, VenueError) and code else name


class Transport(Protocol):
    def send(self, method: str, url: str, headers: Mapping[str, str],
             body: bytes | None, timeout: float) -> tuple[int, bytes]: ...


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:
        return None


class PinnedTransport:
    """HTTPS to the Bitget API host and nowhere else, following no redirect."""

    def __init__(self) -> None:
        self._opener = urllib.request.build_opener(_NoRedirect)

    def send(self, method: str, url: str, headers: Mapping[str, str],
             body: bytes | None, timeout: float) -> tuple[int, bytes]:
        if not url.startswith(BITGET_BASE_URL + "/"):
            raise VenueError(method, "", 0, "not_the_bitget_host", sent=False)
        req = urllib.request.Request(url, data=body, headers=dict(headers), method=method)
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            # Only the class is kept: a reason string can echo request details.
            raise VenueError(method, "", 0, type(exc).__name__) from None


@dataclass(frozen=True)
class OrderStatus:
    state: str
    filled: Decimal
    avg_price: Decimal | None
    cancel_reason: str | None


@dataclass(frozen=True)
class Position:
    symbol: str
    side: str
    size: Decimal
    avg_price: Decimal | None


@dataclass(frozen=True)
class OpenOrder:
    client_oid: str
    order_id: str
    symbol: str


@dataclass(frozen=True)
class AccountSettings:
    account_mode: str
    hold_mode: str
    #: symbol -> (margin mode, leverage)
    symbols: dict[str, tuple[str, Decimal]]


def _bad(path: str) -> VenueError:
    return VenueError("GET", path, 200, "bad_payload")


def _get(row: Any, key: str, path: str) -> Any:
    if not isinstance(row, dict) or row.get(key) is None:
        raise _bad(path)
    return row[key]


def _num(row: Any, key: str, path: str) -> Decimal:
    try:
        value = Decimal(str(_get(row, key, path)))
    except InvalidOperation:
        raise _bad(path) from None
    if not value.is_finite():
        raise _bad(path)
    return value


def _num_or_none(row: Any, key: str, path: str) -> Decimal | None:
    if not isinstance(row, dict) or row.get(key) in (None, ""):
        return None
    return _num(row, key, path)


def _rows(data: Any, path: str) -> list[Any]:
    """Bitget list endpoints return a list, or an object wrapping ``list``."""
    if isinstance(data, dict):
        data = data.get("list")
    if data is None:
        return []
    if not isinstance(data, list):
        raise _bad(path)
    return data


class BitgetVenue:
    """One account's requests (or, with no credentials, the public reads only)."""

    def __init__(self, *, credentials: Mapping[str, str] | None, demo: bool,
                 transport: Transport | None = None,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        if not isinstance(demo, bool):
            raise TypeError("demo is stated, never guessed")
        self._demo = demo
        self._transport: Transport = transport if transport is not None else PinnedTransport()
        self._sleep = sleep
        self._universe = recipe.universe()
        self._specs: dict[str, ContractSpec] | None = None
        self._signer: BitgetV3Client | None = None
        if credentials is not None:
            key, secret, phrase = (str(credentials.get(field) or "") for field in (
                "api_key", "api_secret", "passphrase"))
            if not (key and secret and phrase):
                raise VenueError("SIGN", "", 0, "incomplete_credentials", sent=False)
            self._signer = BitgetV3Client(key, secret, phrase, demo=demo)

    # --- transport --------------------------------------------------------------------

    def _send_once(self, method: str, path: str, params: Mapping[str, str] | None,
                   payload: Mapping[str, Any] | None, signed: bool) -> tuple[int, bytes]:
        if path not in ALLOWED_PATHS:
            raise VenueError(method, path, 0, "path_not_allowed", sent=False)
        if signed == (path in PUBLIC_PATHS):
            raise VenueError(method, path, 0, "wrong_door", sent=False)
        target = path + (f"?{urlencode(params)}" if params else "")
        if signed:
            if self._signer is None:
                raise VenueError(method, path, 0, "no_credentials", sent=False)
            req = self._signer.build_request(
                method, target, dict(payload) if payload is not None else None)
            body = req.data if isinstance(req.data, bytes) else None
            return self._transport.send(method, req.full_url, dict(req.header_items()),
                                        body, TIMEOUT_S)
        headers = {"Content-Type": "application/json", "locale": "en-US"}
        if self._demo:
            headers["paptrading"] = "1"
        return self._transport.send(method, BITGET_BASE_URL + target, headers, None, TIMEOUT_S)

    @staticmethod
    def _decode(method: str, path: str, status: int, body: bytes) -> Any:
        try:
            doc = json.loads(body.decode("utf-8", errors="replace"))
        except ValueError:
            raise VenueError(method, path, status, "bad_json") from None
        code = str(doc.get("code", "")) if isinstance(doc, dict) else ""
        if status != 200 or code != SUCCESS_CODE:
            raise VenueError(method, path, status, code or "no_code")
        return doc.get("data")

    def _call(self, method: str, path: str, *, params: Mapping[str, str] | None = None,
              payload: Mapping[str, Any] | None = None, signed: bool = False,
              retry_ambiguous: bool = True) -> Any:
        """Send with bounded retries.

        HTTP 429 is always retried: the request was rejected and nothing
        happened. A network error or a 5xx is retried only when
        ``retry_ambiguous`` is true; placing an order turns that off and
        resolves the doubt by looking the order up instead.
        """
        for attempt in range(MAX_RETRIES + 1):
            last = attempt == MAX_RETRIES
            try:
                status, body = self._send_once(method, path, params, payload, signed)
            except VenueError as exc:
                if not exc.ambiguous or last or not retry_ambiguous:
                    raise VenueError(method, path, exc.status, exc.code,
                                     sent=exc.sent) from None
                self._sleep(BACKOFF_BASE_S * (2 ** attempt))
                continue
            if (status == 429 or (status >= 500 and retry_ambiguous)) and not last:
                self._sleep(BACKOFF_BASE_S * (2 ** attempt))
                continue
            return self._decode(method, path, status, body)
        raise AssertionError("unreachable")  # pragma: no cover

    def _own(self, client_oid: str, symbol: str) -> None:
        assert_own(client_oid, symbol, self._universe)

    # --- public market data -----------------------------------------------------------

    def spec(self, symbol: str) -> ContractSpec:
        """The contract specification of ``symbol``."""
        path = PATH_INSTRUMENTS
        if self._specs is None:
            specs: dict[str, ContractSpec] = {}
            for row in _rows(self._call("GET", path, params={"category": CATEGORY}), path):
                name = str(row.get("symbol", "")) if isinstance(row, dict) else ""
                if name not in self._universe:
                    continue
                specs[name] = ContractSpec(
                    symbol=name,
                    price_place=int(_num(row, "pricePrecision", path)),
                    tick=_num(row, "priceMultiplier", path),
                    volume_place=int(_num(row, "quantityPrecision", path)),
                    size_multiplier=_num(row, "quantityMultiplier", path),
                    min_trade_num=_num(row, "minOrderQty", path),
                    min_trade_usdt=_num(row, "minOrderAmount", path),
                    status=str(_get(row, "status", path)),
                    contract_max_leverage=int(_num(row, "maxLeverage", path)),
                )
            self._specs = specs
        if symbol not in self._specs:
            raise VenueError("GET", path, 200, "no_such_instrument")
        return self._specs[symbol]

    def ticker(self, symbol: str) -> Ticker:
        path = PATH_TICKERS
        data = self._call("GET", path, params={"category": CATEGORY, "symbol": symbol})
        rows = [r for r in _rows(data, path) if isinstance(r, dict) and r.get("symbol") == symbol]
        if not rows:
            raise _bad(path)
        row = rows[0]
        ticker = Ticker(symbol=symbol, bid=_num(row, "bid1Price", path),
                        ask=_num(row, "ask1Price", path), last=_num(row, "lastPrice", path),
                        mark=_num(row, "markPrice", path))
        if ticker.bid <= 0 or ticker.ask < ticker.bid or ticker.mark <= 0:
            raise _bad(path)
        return ticker

    # --- account ----------------------------------------------------------------------

    def account_settings(self) -> AccountSettings:
        """Account mode, hold mode, and each symbol's margin mode and leverage."""
        path = PATH_SETTINGS
        data = self._call("GET", path, signed=True)
        symbols: dict[str, tuple[str, Decimal]] = {}
        config = data.get("symbolConfigList") if isinstance(data, dict) else None
        for row in _rows(config, path):
            if not isinstance(row, dict) or row.get("category") != CATEGORY:
                continue
            name = str(row.get("symbol", ""))
            if name in self._universe:
                symbols[name] = (str(_get(row, "marginMode", path)), _num(row, "leverage", path))
        return AccountSettings(account_mode=str(_get(data, "accountMode", path)),
                               hold_mode=str(_get(data, "holdMode", path)), symbols=symbols)

    def set_leverage(self, symbol: str, leverage: int) -> None:
        """Set isolated leverage for both sides of ``symbol``. Never above the ceiling."""
        if symbol not in self._universe:
            raise VenueError("POST", PATH_SET_LEVERAGE, 0, "not_a_recipe_symbol", sent=False)
        if (isinstance(leverage, bool) or not isinstance(leverage, int)
                or not 1 <= leverage <= flags.HARD_MAX_LEVERAGE):
            raise VenueError("POST", PATH_SET_LEVERAGE, 0, "leverage_above_ceiling", sent=False)
        for side in SIDES:
            self._call("POST", PATH_SET_LEVERAGE, signed=True, payload={
                "category": CATEGORY, "symbol": symbol, "marginMode": MARGIN_MODE,
                "posSide": side, "leverage": str(leverage)})

    def positions(self) -> list[Position]:
        """Open positions on the recipe's symbols."""
        path = PATH_POSITIONS
        out: list[Position] = []
        for row in _rows(self._call("GET", path, params={"category": CATEGORY}, signed=True),
                         path):
            name = str(row.get("symbol", "")) if isinstance(row, dict) else ""
            if name not in self._universe:
                continue
            size = _num(row, "total", path)
            if size <= 0:
                continue
            side = str(_get(row, "posSide", path))
            if side not in SIDES:
                raise _bad(path)
            out.append(Position(symbol=name, side=side, size=size,
                                avg_price=_num_or_none(row, "avgPrice", path)))
        return out

    # --- orders -----------------------------------------------------------------------

    def open_orders(self, symbol: str) -> list[OpenOrder]:
        """Every resting (non-strategy) order on ``symbol``, own and foreign."""
        if symbol not in self._universe:
            raise VenueError("GET", PATH_UNFILLED_ORDERS, 0, "not_a_recipe_symbol", sent=False)
        path = PATH_UNFILLED_ORDERS
        data = self._call("GET", path, params={"category": CATEGORY, "symbol": symbol},
                          signed=True)
        return [OpenOrder(client_oid=str(row.get("clientOid") or ""),
                          order_id=str(_get(row, "orderId", path)), symbol=symbol)
                for row in _rows(data, path)
                if isinstance(row, dict) and row.get("symbol", symbol) == symbol]

    def open_stops(self) -> dict[str, OpenOrder]:
        """This path's pending stops, keyed by ``clientOid``. Foreign rows are dropped."""
        path = PATH_UNFILLED_STRATEGY
        data = self._call("GET", path, params={"category": CATEGORY, "type": "tpsl"},
                          signed=True)
        own: dict[str, OpenOrder] = {}
        for row in _rows(data, path):
            if not isinstance(row, dict):
                continue
            name, oid = str(row.get("symbol", "")), str(row.get("clientOid") or "")
            if name in self._universe and oid.startswith(own_prefix(name)):
                own[oid] = OpenOrder(oid, str(_get(row, "orderId", path)), name)
        return own

    def order_status(self, symbol: str, client_oid: str) -> OrderStatus:
        """The status of one of this path's orders, looked up by its ``clientOid``."""
        self._own(client_oid, symbol)
        path = PATH_ORDER_INFO
        missing = OrderStatus(STATE_NOT_FOUND, Decimal(0), None, None)
        try:
            data = self._call("GET", path, params={"clientOid": client_oid}, signed=True)
        except VenueError as exc:
            if exc.code in ORDER_NOT_FOUND_CODES:
                return missing
            raise
        if not data:
            return missing
        if str(_get(data, "symbol", path)) != symbol:
            raise _bad(path)
        state = _ORDER_STATES.get(str(_get(data, "orderStatus", path)))
        if state is None:
            raise _bad(path)
        filled = _num_or_none(data, "cumExecQty", path)
        if filled is None:
            # Only an order that is still resting may leave its executed
            # quantity out. A final order with no quantity is not "nothing
            # filled": it is a fill nobody read.
            if state != STATE_LIVE:
                raise _bad(path)
            filled = Decimal(0)
        return OrderStatus(state=state, filled=filled,
                           avg_price=_num_or_none(data, "avgPrice", path),
                           cancel_reason=str(data.get("cancelReason") or "") or None)

    def place(self, request: OrderRequest) -> None:
        """POST an order. On a doubtful outcome, look it up before sending it again.

        Returns when the order is known to exist on the venue. Raises when it
        was refused, or when it could neither be placed nor found.
        """
        payload = request.payload
        assert_v3_payload_safe(payload)
        symbol, client_oid = str(payload["symbol"]), str(payload["clientOid"])
        self._own(client_oid, symbol)
        strategy = request.endpoint == ENDPOINT_STRATEGY
        path = PATH_PLACE_STRATEGY if strategy else PATH_PLACE_ORDER

        def exists() -> bool:
            if strategy:
                return client_oid in self.open_stops()
            return self.order_status(symbol, client_oid).state != STATE_NOT_FOUND

        for attempt in range(MAX_RETRIES + 1):
            try:
                self._call("POST", path, payload=payload, signed=True, retry_ambiguous=False)
                return
            except VenueError as exc:
                duplicate = exc.code in DUPLICATE_OID_CODES
                if not (exc.ambiguous or duplicate):
                    raise
                if exists():
                    return
                if attempt == MAX_RETRIES or duplicate:
                    raise
                self._sleep(BACKOFF_BASE_S * (2 ** attempt))
        raise AssertionError("unreachable")  # pragma: no cover

    def cancel(self, symbol: str, client_oid: str, *, strategy: bool = False) -> bool:
        """Cancel one own order by ``clientOid``. False when it was already gone."""
        self._own(client_oid, symbol)
        try:
            if strategy:
                self._call("POST", PATH_CANCEL_STRATEGY, signed=True,
                           payload={"clientOid": client_oid})
            else:
                self._call("POST", PATH_CANCEL_ORDER, signed=True,
                           payload={"category": CATEGORY, "clientOid": client_oid})
        except VenueError as exc:
            if exc.code in ORDER_NOT_FOUND_CODES:
                return False
            raise
        return True
