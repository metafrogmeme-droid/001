"""One ticket's orders: the entry, its stop, its take-profit, the close, the reconcile.

Every function here takes a venue (the real client, or :class:`PaperVenue`,
which sends nothing) and the admin's id, and writes each step to the book
BEFORE the order it describes is sent. What follows from that:

* An entry is a post-only limit, one resting attempt. After
  :data:`ENTRY_WAIT_S`, or as soon as the kill switch is thrown, what is left
  is cancelled. Nothing chases the price and nothing falls back to a market
  order. An order that did not fill gives its margin back to the day.
* Whatever filled gets its stop at once, for exactly the filled quantity. If
  the stop cannot be placed the position is closed at market; if that fails
  too the record says ``unprotected`` and the keeper keeps trying. A position
  is never left without a stop silently.
* The take-profit is optional: skipped under the venue minimums, and a
  refusal of it leaves the position open under its stop.
* A close takes the take-profit off first, closes at market, and takes the
  stop off last, so the position is under its stop until it is flat.
* :func:`reconcile` is the keeper's pass: it resolves an entry whose outcome
  was never recorded, follows a take-profit fill by resizing the stop
  (cancel first, then place), and books a position the venue shows flat.

The question "may an order open exposure now" is :func:`kill.opening_refusal`,
handed in as ``refusal`` and asked immediately before the entry is sent and on
every poll while it rests.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from decimal import ROUND_UP, Decimal
from pathlib import Path
from typing import Any

from bot.core.v21 import recipe

from . import book, flags
from .orders import (
    KIND_CLOSE,
    KIND_ENTRY,
    KIND_STOP,
    KIND_TAKE_PROFIT,
    LONG,
    MARGIN_MODE,
    ContractSpec,
    OrderBuildError,
    OrderRequest,
    Skip,
    assert_own,
    assert_v3_payload_safe,
    build_entry_order,
    build_market_close_order,
    build_partial_tp_order,
    build_stop_order,
    make_client_oid,
    passive_entry_price,
    size_entry,
    stop_price,
)
from .venue import (
    ACCOUNT_MODE,
    ENDPOINT_STRATEGY,
    HOLD_MODE,
    STATE_CANCELED,
    STATE_FILLED,
    STATE_LIVE,
    STATE_NOT_FOUND,
    AccountSettings,
    OpenOrder,
    OrderStatus,
    Position,
    VenueError,
    describe,
)

#: How long a post-only entry may rest before what is left is cancelled.
ENTRY_WAIT_S = 20.0
POLL_S = 2.0
#: Reads of the final state after a cancel before the outcome is called unknown.
FINAL_READS = 3
#: An entry that was reserved and never found on the venue is given back after this.
ENTRY_GRACE_MS = 120_000

_FINAL = (STATE_FILLED, STATE_CANCELED)
_MARGIN_QUANTUM = Decimal("0.00000001")

RESULT_OPENED = "opened"
RESULT_NOT_FILLED = "not_filled"
RESULT_BLOCKED = "blocked"
RESULT_REFUSED = "refused"
RESULT_DOUBT = "doubt"
RESULT_FLATTENED = "flattened"
RESULT_UNPROTECTED = "unprotected"
RESULT_CLOSED = "closed"
RESULT_FAILED = "failed"


@dataclass(frozen=True)
class Clock:
    now_ms: Callable[[], int]
    sleep: Callable[[float], None]


class PaperVenue:
    """Nothing is sent. Market data is read keyless; orders are held in memory.

    A paper entry fills in full at its own limit price the moment it is
    placed, which a real post-only order may not. A paper stop and a paper
    take-profit rest and never trigger. Paper shows the path end to end; it
    does not simulate a market. Every payload still passes the same rules a
    real one does.
    """

    def __init__(self, market: Any, held: Iterable[dict]) -> None:
        self._market = market
        self._orders: dict[str, OrderStatus] = {}
        self._stops: dict[str, str] = {}
        self._leverage: dict[str, int] = {}
        self._positions: dict[tuple[str, str], Decimal] = {}
        for record in held:
            if record.get("mode") != flags.PAPER or record.get("state") != book.STATE_OPEN:
                continue
            key = (str(record["symbol"]), str(record["side"]))
            self._positions[key] = self._positions.get(key, Decimal(0)) + Decimal(
                str(record["size"]))
            if record.get("stop_oid"):
                self._stops[str(record["stop_oid"])] = key[0]
            if record.get("tp_oid") and not record.get("tp_done"):
                self._orders[str(record["tp_oid"])] = OrderStatus(
                    STATE_LIVE, Decimal(0), None, None)

    def spec(self, symbol: str) -> ContractSpec:
        return self._market.spec(symbol)

    def ticker(self, symbol: str) -> Any:
        return self._market.ticker(symbol)

    def account_settings(self) -> AccountSettings:
        return AccountSettings(ACCOUNT_MODE, HOLD_MODE, {
            symbol: (MARGIN_MODE, Decimal(lev)) for symbol, lev in self._leverage.items()})

    def set_leverage(self, symbol: str, leverage: int) -> None:
        if not 1 <= leverage <= flags.HARD_MAX_LEVERAGE:
            raise VenueError("POST", "paper", 0, "leverage_above_ceiling", sent=False)
        self._leverage[symbol] = leverage

    def positions(self) -> list[Position]:
        return [Position(symbol, side, size, None)
                for (symbol, side), size in self._positions.items() if size > 0]

    def open_orders(self, symbol: str) -> list[OpenOrder]:
        return []

    def open_stops(self) -> dict[str, OpenOrder]:
        return {oid: OpenOrder(oid, oid, symbol) for oid, symbol in self._stops.items()}

    def order_status(self, symbol: str, client_oid: str) -> OrderStatus:
        assert_own(client_oid, symbol, recipe.universe())
        return self._orders.get(client_oid, OrderStatus(STATE_NOT_FOUND, Decimal(0), None, None))

    def place(self, request: OrderRequest) -> None:
        assert_v3_payload_safe(request.payload)
        assert_own(request.client_oid, request.symbol, recipe.universe())
        if request.endpoint == ENDPOINT_STRATEGY:
            self._stops[request.client_oid] = request.symbol
            return
        key = (request.symbol, request.side)
        if request.closing and request.price is not None:
            self._orders[request.client_oid] = OrderStatus(STATE_LIVE, Decimal(0), None, None)
            return
        self._orders[request.client_oid] = OrderStatus(
            STATE_FILLED, request.qty, request.price, None)
        change = -request.qty if request.closing else request.qty
        self._positions[key] = max(Decimal(0), self._positions.get(key, Decimal(0)) + change)

    def cancel(self, symbol: str, client_oid: str, *, strategy: bool = False) -> bool:
        assert_own(client_oid, symbol, recipe.universe())
        if strategy:
            return self._stops.pop(client_oid, None) is not None
        status = self._orders.get(client_oid)
        if status is None or status.state != STATE_LIVE:
            return False
        self._orders[client_oid] = OrderStatus(STATE_CANCELED, status.filled, None, None)
        return True


def _held(venue: Any, symbol: str, side: str) -> Decimal:
    """The size the venue shows for ``symbol`` on ``side``."""
    return sum((p.size for p in venue.positions() if p.symbol == symbol and p.side == side),
               Decimal(0))


def preflight(venue: Any, symbol: str, leverage: int) -> str | None:
    """Why the account is not ready for an entry on ``symbol``, or None.

    Account-wide modes are read and never changed. Leverage is per symbol
    and is set only once the symbol is known to hold nothing of anyone's;
    it is then read back, and anything but isolated at the asked leverage
    is a refusal.
    """
    base = recipe.base_asset(symbol)
    settings = venue.account_settings()
    if settings.account_mode != ACCOUNT_MODE:
        return "the Bitget account is not a unified account"
    if settings.hold_mode != HOLD_MODE:
        return "the Bitget account is not in hedge mode"
    if any(p.symbol == symbol for p in venue.positions()):
        return f"the account already holds a {base} position this path did not open"
    if venue.open_orders(symbol):
        return f"the account has resting {base} orders this path did not place"
    wanted = (MARGIN_MODE, Decimal(leverage))
    if settings.symbols.get(symbol) != wanted:
        venue.set_leverage(symbol, leverage)
        if venue.account_settings().symbols.get(symbol) != wanted:
            return f"isolated {leverage}x on {base} could not be confirmed on the venue"
    return None


def _amend(admin_id: str, record: dict, changes: dict, clock: Clock, path: Path | None) -> None:
    """Write ``changes`` to the book and to the caller's copy of the record."""
    record.update(book.amend(admin_id, record["ticket"],
                             changes | {"updated_ms": clock.now_ms()}, path=path))


def _oid(record: dict, kind: str, seq: int) -> str:
    return make_client_oid(record["symbol"], kind, record["ticket"], seq)


def _give_back(admin_id: str, record: dict, result: str, reason: str, clock: Clock,
               path: Path | None, **extra: Any) -> dict:
    """Nothing filled: the record holds no margin and counts as no order."""
    _amend(admin_id, record, {"state": book.STATE_UNFILLED, "margin": "0", "note": reason},
           clock, path)
    return {"result": result, "reason": reason, **extra}


def _await_final(venue: Any, record: dict, refusal: Callable[[], str | None],
                 clock: Clock) -> OrderStatus | None:
    """The entry's final status, cancelling what still rests. None when unknown."""
    symbol, oid = record["symbol"], record["entry_oid"]
    deadline = clock.now_ms() + int(ENTRY_WAIT_S * 1000)
    while True:
        try:
            status = venue.order_status(symbol, oid)
        except VenueError:
            status = None
        if status is not None and status.state in _FINAL:
            return status
        if clock.now_ms() >= deadline or refusal() is not None:
            break
        clock.sleep(POLL_S)
    for _ in range(FINAL_READS):
        try:
            venue.cancel(symbol, oid)
            status = venue.order_status(symbol, oid)
        except VenueError:
            status = None
        if status is not None and status.state in _FINAL:
            return status
        clock.sleep(POLL_S)
    return None


def _place_stop(venue: Any, admin_id: str, record: dict, spec: ContractSpec, clock: Clock,
                path: Path | None) -> dict:
    """Place the stop for the record's own size. Flatten when it cannot be placed."""
    side = record["side"]
    size, entry = Decimal(record["size"]), Decimal(record["avg_price"])
    seq = int(record.get("stop_seq") or 0) + 1
    try:
        trigger = (Decimal(record["stop_trigger"]) if record.get("stop_trigger")
                   else stop_price(side, entry, Decimal(record["atr"]), recipe.STOP_ATR_MULT,
                                   spec))
        stop = build_stop_order(spec=spec, side=side, size=size, trigger=trigger,
                                reference_price=entry, client_oid=_oid(record, KIND_STOP, seq))
        _amend(admin_id, record, {"stop_oid": stop.client_oid, "stop_seq": seq,
                                  "stop_qty": str(size), "stop_trigger": str(trigger),
                                  "stop_resting": False}, clock, path)
        venue.place(stop)
    except (VenueError, OrderBuildError) as exc:
        return _flatten(venue, admin_id, record, spec, describe(exc), clock, path)
    _amend(admin_id, record, {"state": book.STATE_OPEN, "stop_resting": True}, clock, path)
    return {"result": RESULT_OPENED}


def _flatten(venue: Any, admin_id: str, record: dict, spec: ContractSpec, why: str,
             clock: Clock, path: Path | None) -> dict:
    """No stop could be placed: close what filled at market, or say it is unprotected."""
    seq = int(record.get("close_seq") or 0) + 1
    try:
        close = build_market_close_order(spec=spec, side=record["side"],
                                         size=Decimal(record["size"]),
                                         client_oid=_oid(record, KIND_CLOSE, seq))
        _amend(admin_id, record, {"state": book.STATE_CLOSING, "close_oid": close.client_oid,
                                  "close_seq": seq, "close_reason": "no_stop"}, clock, path)
        venue.place(close)
        if venue.order_status(record["symbol"], close.client_oid).state == STATE_FILLED:
            _amend(admin_id, record, {"state": book.STATE_CLOSED, "size": "0",
                                      "closed_ms": clock.now_ms()}, clock, path)
            return {"result": RESULT_FLATTENED, "reason": why}
    except (VenueError, OrderBuildError):
        pass
    _amend(admin_id, record, {"state": book.STATE_UNPROTECTED, "note": why}, clock, path)
    return {"result": RESULT_UNPROTECTED, "reason": why}


def _place_take_profit(venue: Any, admin_id: str, record: dict, spec: ContractSpec,
                       clock: Clock, path: Path | None) -> None:
    """Place the partial take-profit, or record why there is none."""
    try:
        built = build_partial_tp_order(
            spec=spec, side=record["side"], position_size=Decimal(record["size"]),
            entry_price=Decimal(record["avg_price"]), atr=Decimal(record["atr"]),
            client_oid=_oid(record, KIND_TAKE_PROFIT, 0))
    except OrderBuildError as exc:
        _amend(admin_id, record, {"tp_skip": describe(exc)}, clock, path)
        return
    if isinstance(built, Skip):
        _amend(admin_id, record, {"tp_skip": built.reason}, clock, path)
        return
    _amend(admin_id, record, {"tp_oid": built.client_oid, "tp_qty": str(built.qty),
                              "tp_price": str(built.price), "tp_filled": "0",
                              "tp_done": False}, clock, path)
    try:
        venue.place(built)
    except VenueError as exc:
        if exc.ambiguous:
            # It may be on the venue: the keeper reads it by its clientOid.
            _amend(admin_id, record, {"tp_skip": f"unconfirmed {describe(exc)}"}, clock, path)
        else:
            _amend(admin_id, record, {"tp_oid": None, "tp_done": True,
                                      "tp_skip": f"refused {describe(exc)}"}, clock, path)


def _settle_entry(venue: Any, admin_id: str, record: dict, spec: ContractSpec,
                  status: OrderStatus, clock: Clock, path: Path | None) -> dict:
    """Book what the entry filled, then protect it."""
    if status.filled <= 0:
        return _give_back(admin_id, record, RESULT_NOT_FILLED, "the entry did not fill",
                          clock, path, cancel_reason=status.cancel_reason)
    limit = Decimal(record["entry_price"])
    price = status.avg_price if status.avg_price is not None and status.avg_price > 0 else limit
    used = (status.filled * price / int(record["leverage"])).quantize(
        _MARGIN_QUANTUM, rounding=ROUND_UP)
    _amend(admin_id, record, {"filled": str(status.filled), "avg_price": str(price),
                              "size": str(status.filled), "margin": str(used),
                              "opened_ms": clock.now_ms()}, clock, path)
    outcome = _place_stop(venue, admin_id, record, spec, clock, path)
    if outcome["result"] == RESULT_OPENED:
        _place_take_profit(venue, admin_id, record, spec, clock, path)
    return outcome


def open_position(venue: Any, admin_id: str, record: dict, *,
                  refusal: Callable[[], str | None], clock: Clock,
                  path: Path | None = None) -> dict:
    """Place the entry of a record already reserved on the book, and protect its fill."""
    symbol, side = record["symbol"], record["side"]
    leverage, margin = int(record["leverage"]), Decimal(record["margin"])
    try:
        fault = preflight(venue, symbol, leverage)
        if fault is not None:
            return _give_back(admin_id, record, RESULT_BLOCKED, fault, clock, path)
        spec = venue.spec(symbol)
        if spec.status != "online":
            return _give_back(admin_id, record, RESULT_BLOCKED,
                              "the venue is not trading this contract now", clock, path)
        ticker = venue.ticker(symbol)
        price = passive_entry_price(is_buy=side == LONG, bid=ticker.bid, ask=ticker.ask,
                                    spec=spec)
        sizing = size_entry(price=price, margin=margin, leverage=leverage, spec=spec)
        if sizing.skip_reason is not None:
            return _give_back(admin_id, record, RESULT_BLOCKED, sizing.skip_reason, clock, path)
        entry = build_entry_order(spec=spec, side=side, price=price, size=sizing.size,
                                  client_oid=_oid(record, KIND_ENTRY, 0))
    except (VenueError, OrderBuildError) as exc:
        return _give_back(admin_id, record, RESULT_FAILED, describe(exc), clock, path)
    why = refusal()
    if why is not None:
        return _give_back(admin_id, record, RESULT_BLOCKED, why, clock, path)
    _amend(admin_id, record, {"entry_oid": entry.client_oid, "entry_price": str(price),
                              "entry_qty": str(sizing.size)}, clock, path)
    try:
        venue.place(entry)
    except VenueError as exc:
        if exc.ambiguous:
            return {"result": RESULT_DOUBT, "reason": describe(exc)}
        return _give_back(admin_id, record, RESULT_REFUSED, describe(exc), clock, path)
    status = _await_final(venue, record, refusal, clock)
    if status is None:
        return {"result": RESULT_DOUBT, "reason": "the entry's final state could not be read"}
    return _settle_entry(venue, admin_id, record, spec, status, clock, path)


def close_position(venue: Any, admin_id: str, record: dict, *, reason: str, clock: Clock,
                   path: Path | None = None) -> dict:
    """Close this path's own quantity of one record. Safe to run again after a failure."""
    symbol, side = record["symbol"], record["side"]
    try:
        spec = venue.spec(symbol)
        tp_filled = Decimal(str(record.get("tp_filled") or "0"))
        if record.get("tp_oid") and not record.get("tp_done"):
            venue.cancel(symbol, record["tp_oid"])
            status = venue.order_status(symbol, record["tp_oid"])
            if status.state != STATE_NOT_FOUND:
                tp_filled = status.filled
            _amend(admin_id, record, {"tp_filled": str(tp_filled), "tp_done": True}, clock, path)
        own = min(Decimal(record["filled"]) - tp_filled, _held(venue, symbol, side))
        if own > 0:
            seq = int(record.get("close_seq") or 0) + 1
            close = build_market_close_order(spec=spec, side=side, size=own,
                                             client_oid=_oid(record, KIND_CLOSE, seq))
            _amend(admin_id, record, {"state": book.STATE_CLOSING, "close_seq": seq,
                                      "close_oid": close.client_oid, "close_reason": reason},
                   clock, path)
            venue.place(close)
            if venue.order_status(symbol, close.client_oid).state != STATE_FILLED:
                return {"result": RESULT_FAILED, "reason": "the close is not filled yet"}
        if record.get("stop_oid"):
            venue.cancel(symbol, record["stop_oid"], strategy=True)
    except (VenueError, OrderBuildError) as exc:
        return {"result": RESULT_FAILED, "reason": describe(exc)}
    _amend(admin_id, record, {"state": book.STATE_CLOSED, "size": "0", "stop_resting": False,
                              "close_reason": record.get("close_reason") or reason,
                              "closed_ms": clock.now_ms()}, clock, path)
    return {"result": RESULT_CLOSED, "qty": str(max(own, Decimal(0)))}


def _resolve_entry(venue: Any, admin_id: str, record: dict, clock: Clock,
                   path: Path | None) -> str | None:
    """An entry whose outcome was never recorded: find it, finish it, protect it."""
    if not record.get("entry_oid"):
        if clock.now_ms() - int(record.get("updated_ms") or 0) < ENTRY_GRACE_MS:
            return None
        _give_back(admin_id, record, RESULT_NOT_FILLED, "reserved and never sent", clock, path)
        return "entry_given_back"
    symbol = record["symbol"]
    status = venue.order_status(symbol, record["entry_oid"])
    if status.state == STATE_NOT_FOUND:
        if clock.now_ms() - int(record.get("updated_ms") or 0) < ENTRY_GRACE_MS:
            return None
        _give_back(admin_id, record, RESULT_NOT_FILLED, "the venue has no such order", clock,
                   path)
        return "entry_given_back"
    if status.state not in _FINAL:
        venue.cancel(symbol, record["entry_oid"])
        status = venue.order_status(symbol, record["entry_oid"])
        if status.state not in _FINAL:
            return None
    outcome = _settle_entry(venue, admin_id, record, venue.spec(symbol), status, clock, path)
    return f"entry_{outcome['result']}"


def _keep_open(venue: Any, admin_id: str, record: dict, clock: Clock,
               path: Path | None) -> str | None:
    """Follow the take-profit, keep the stop sized to what is owned, book a flat position."""
    symbol, side = record["symbol"], record["side"]
    tp_filled = Decimal(str(record.get("tp_filled") or "0"))
    if record.get("tp_oid") and not record.get("tp_done"):
        status = venue.order_status(symbol, record["tp_oid"])
        if status.state == STATE_NOT_FOUND:
            _amend(admin_id, record, {"tp_done": True}, clock, path)
        elif status.filled != tp_filled or status.state in _FINAL:
            tp_filled = status.filled
            _amend(admin_id, record, {"tp_filled": str(tp_filled),
                                      "tp_done": status.state in _FINAL}, clock, path)
    resting = bool(record.get("stop_oid")) and record["stop_oid"] in venue.open_stops()
    own = min(Decimal(record["filled"]) - tp_filled, _held(venue, symbol, side))
    if own <= 0:
        if record.get("tp_oid") and not record.get("tp_done"):
            venue.cancel(symbol, record["tp_oid"])
        if resting:
            venue.cancel(symbol, record["stop_oid"], strategy=True)
        _amend(admin_id, record, {
            "state": book.STATE_CLOSED, "size": "0", "tp_done": True, "stop_resting": False,
            "close_reason": "flat_on_venue" if resting else "stop",
            "closed_ms": clock.now_ms()}, clock, path)
        return "closed_flat" if resting else "closed_by_stop"
    if resting and Decimal(record["stop_qty"]) == own:
        if Decimal(record["size"]) != own:
            _amend(admin_id, record, {"size": str(own)}, clock, path)
        return None
    # Cancel first, then place: two resting stops could close more than is owned.
    if resting:
        venue.cancel(symbol, record["stop_oid"], strategy=True)
    _amend(admin_id, record, {"size": str(own), "stop_resting": False}, clock, path)
    outcome = _place_stop(venue, admin_id, record, venue.spec(symbol), clock, path)
    if outcome["result"] != RESULT_OPENED:
        return f"stop_{outcome['result']}"
    return "stop_resized" if resting else "stop_replaced"


def reconcile(venue: Any, admin_id: str, record: dict, *, clock: Clock,
              path: Path | None = None) -> str | None:
    """One keeper pass over one record. What changed, as a word, or None.

    A venue error leaves the record as it is and is reported as a word; the
    next pass tries again.
    """
    state = record.get("state")
    try:
        if state == book.STATE_ENTRY_SENT:
            return _resolve_entry(venue, admin_id, record, clock, path)
        if state == book.STATE_OPEN:
            return _keep_open(venue, admin_id, record, clock, path)
        if state == book.STATE_UNPROTECTED:
            outcome = _place_stop(venue, admin_id, record, venue.spec(record["symbol"]),
                                  clock, path)
            return f"unprotected_{outcome['result']}"
        if state == book.STATE_CLOSING:
            outcome = close_position(venue, admin_id, record,
                                     reason=record.get("close_reason") or "resumed",
                                     clock=clock, path=path)
            return f"closing_{outcome['result']}"
    except (VenueError, OrderBuildError) as exc:
        return f"unread {describe(exc)}"
    return None
