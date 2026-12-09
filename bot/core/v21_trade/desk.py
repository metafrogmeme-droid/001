"""The desk: what an admin can ask of the v2.1 trading path, and the gate every ask passes.

Both doors (the Telegram command and the website's gateway routes) call the
functions at the end of this file and nothing below them, so there is one
gate and it is here. A door renders what it is handed.

The two doors are not equals. An OK is a tap in the admin's own Telegram
chat and nowhere else: the website can ask for a ticket, and the ticket is
handed to that chat (``propose_from_web``). The bot takes the website's word
for who is asking, so it does not take the website's word for an OK.

The answers are the three check sentences of ``bot.claw_guard.verdicts``:

* ``Blocked by your rule: …`` and nothing is placed;
* ``Needs your OK: …`` over a ticket that lives for sixty seconds and can be
  confirmed once (``bot.claw_guard.confirm``);
* ``Allowed: within your limits`` over what was done.

A ticket binds who asked, the mode, the market, the side, the signal bar,
the margin and the leverage. On the OK the whole gate runs again on fresh
readings, and anything bound that reads differently now is a refusal: the
OK is for the order that was shown, not for whatever the market has become.

Whose book and whose key: the id handed in, checked against the bot's admin
rule (a user-store role ``admin`` or ``ADMIN_TELEGRAM_IDS``) here as well as
at the door. A key is the one stored for that id
(``exchange_credentials``); there is no fallback to anyone else's, and a key
that opens the operator's own account is refused, because the bot already
trades that account. A key is read when it is needed and is never kept on a
ticket, in a result or in a log line.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import threading
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from bot.claw_guard import confirm as approval
from bot.claw_guard.verdicts import ALLOW_TEXT, blocked, needs_ok
from bot.core.v21 import recipe
from bot.core.v21.cards import resolve_symbol
from bot.core.v21.signal import CLOSE_ONLY_STALE_FLIP, ENTRY_OPEN, ENTRY_OPEN_AGE_UNKNOWN
from bot.core.v21.snapshot import STATE_READ, entry_state_at, is_current_at, waits_for_next_bar
from bot.utils.json_store import StoreUnreadable

from . import book, flags, flow, kill
from .orders import (
    LONG,
    SIDES,
    OrderBuildError,
    passive_entry_price,
    size_entry,
    stop_price,
    take_profit_price,
)
from .paper import PaperVenue
from .venue import BitgetVenue, VenueError, describe

STATE_OFF = "off"
STATE_BLOCKED = "blocked"
STATE_NEEDS_OK = "needs_ok"
STATE_DONE = "done"

KIND_ENTRY = "entry"
KIND_CLOSE = "close"

#: Records a close ticket may be drawn for.
CLOSABLE_STATES = (book.STATE_OPEN, book.STATE_UNPROTECTED, book.STATE_CLOSING)
_TICKET_ALPHABET = "abcdefghijklmnopqrstuvwxyz234567"
#: How long a ticket can be confirmed: the confirm step's own lifetime.
TICKET_TTL_MS = int(approval.CONFIRM_TIMEOUT_S * 1000)
_KEY_FIELDS = ("api_key", "api_secret", "passphrase")

NOT_AN_ADMIN = "this path is for allowlisted admins only"
BUSY = "another order of yours is still being placed; ask again in a moment"
BOOK_UNREADABLE = "this path's book could not be read"
NO_KEY = "no readable Bitget key is stored for you (add one with /connect)"
NOT_A_MARKET = "that is not a market v2.1 trades"
TICKET_NOT_DELIVERED = ("the ticket could not be delivered to your Telegram chat "
                        "(open a private chat with the bot first)")

#: Where the OK of a ticket asked for on the website is given.
OK_IN_TELEGRAM = "telegram"
#: Marks a ticket handed to Telegram that was asked for somewhere else.
ORIGIN_WEBSITE = "website"

#: Keeper words that are not about one record.
WORD_BOOK_UNREADABLE = "book_unreadable"
WORD_KEYS_UNREADABLE = "keys_unreadable"
WORD_NOT_ON_ALLOWLIST = "not_on_allowlist"
#: The live venue is shut on this server, so a position there is not being kept.
WORD_VENUE_SHUT = "venue_shut"
#: The start of the word for one record a pass could not work on, before the failure's class.
WORD_UNKEPT = "unkept"


def _wall_clock_ms() -> int:
    return int(time.time() * 1000)


def _random_ticket() -> str:
    return "".join(secrets.choice(_TICKET_ALPHABET) for _ in range(8))


def on_admin_allowlist(admin_id: str, store: Any = None) -> bool:
    """Whether an id is an admin by the bot's one rule: a user-store role
    ``admin`` OR an entry in ``ADMIN_TELEGRAM_IDS``.

    The rule ``TelegramHandler._is_admin_id`` and the gateway's
    ``_is_admin_id`` apply at the two doors of this path (``/v21trade`` and
    the website). This used to ask the list alone, with an empty store, so an
    admin the door let in was refused here; the server's list is empty.

    ``store`` is the engine's ``UserStore``. None reads ``data/users.json``
    and writes nothing. Fails closed: a store that failed to load, a file
    that cannot be read, or any raise admits nobody, a listed id included,
    and with no stored admin and an empty list nobody is an admin.
    """
    from bot.admin_preview import stored_users, telegram_admin
    try:
        if store is None:
            store = stored_users()
        else:
            probe = getattr(store, "load_failed", None)
            if callable(probe) and probe() is not False:
                return False
        return telegram_admin(admin_id, store=store) is True
    except Exception:
        return False


def _admin_rule(holder: Any) -> Callable[[str], bool]:
    """The admin rule over ``holder``'s own user store, read at each ask (the
    handler wires ``engine._user_store`` after the engine is built)."""
    def _is_admin(admin_id: str) -> bool:
        return on_admin_allowlist(admin_id, store=getattr(holder, "_user_store", None))
    return _is_admin


def _process_on_demo() -> bool | None:
    try:
        from bot.core.exchange_credentials import venue_sandbox
        return bool(venue_sandbox("bitget"))
    except Exception:
        return None


def _stored_keys(admin_id: str) -> dict | None:
    from bot.core.exchange_credentials import get_credential_store
    return get_credential_store().get_for_venue(admin_id, "bitget")


async def _probe(api_key: str, api_secret: str, passphrase: str, sandbox: bool) -> dict:
    from bot.core.exchange_credentials import probe_bitget_key_scope
    return await probe_bitget_key_scope(api_key, api_secret, passphrase, sandbox=sandbox)


async def _link(fields: dict) -> Any:
    from bot.core.exchange_credentials import bitget_link_reading
    return await bitget_link_reading(fields)


def _per_user_live() -> bool:
    from bot.config import CONFIG
    return CONFIG.per_user_live_enabled is not False


def _live_door(env: Mapping[str, str] | None) -> str | None:
    """Why the server may not sign on Bitget's live venue for this path, or None.

    The answer is the mainnet guard's and nobody else's: the guard makes one
    exception for this path, and this is the one place that asks for it.
    """
    from bot.web.mainnet_guard import admin_bitget_live_refusal
    return admin_bitget_live_refusal(env)


@dataclass
class Deps:
    """Everything the desk reads from outside itself."""

    #: The v2.1 snapshot the signal feed holds, or None.
    snapshot: Callable[[], dict | None]
    #: Whether an id is an admin: a user-store role or ``ADMIN_TELEGRAM_IDS``.
    is_admin: Callable[[str], bool] = on_admin_allowlist
    #: The Bitget key stored for an id. Nobody else's, ever.
    keys: Callable[[str], dict | None] = _stored_keys
    env: Mapping[str, str] | None = None
    now_ms: Callable[[], int] = _wall_clock_ms
    sleep: Callable[[float], None] = time.sleep
    #: Whether this process is pointed at Bitget Demo. None when that is unreadable.
    sandbox: Callable[[], bool | None] = _process_on_demo
    probe: Callable[[str, str, str, bool], Awaitable[dict]] = _probe
    link: Callable[[dict], Awaitable[Any]] = _link
    per_user_live: Callable[[], bool] = _per_user_live
    #: Why the live venue may not be signed for now, or None.
    live_door: Callable[[Mapping[str, str] | None], str | None] = _live_door
    transport: Any = None
    book_path: Path | None = None
    kill_path: Path | None = None
    new_ticket_id: Callable[[], str] = _random_ticket
    #: Hands a ticket to an admin's own Telegram chat; True when it arrived.
    #: The Telegram side sets it. None where no Telegram bot runs.
    tell: Callable[[str, dict], Awaitable[bool]] | None = None


@dataclass(frozen=True)
class Ticket:
    id: str
    kind: str
    admin_id: str
    mode: str
    symbol: str
    side: str
    #: What the OK is bound to, beyond the fields above.
    bar_ts: int
    margin: Decimal
    leverage: int
    #: A close names the record it closes.
    record: str
    created_ms: int
    #: What the card shows. Indicative: the order is priced again at the OK.
    shown: dict[str, Any]
    atr: Decimal = Decimal(0)

    def bound(self) -> str:
        """The hash an approval is given for: every field the OK is bound to."""
        doc = {"id": self.id, "kind": self.kind, "admin": self.admin_id, "mode": self.mode,
               "symbol": self.symbol, "side": self.side, "bar_ts": self.bar_ts,
               "margin": str(self.margin), "leverage": self.leverage, "record": self.record}
        return hashlib.sha256(json.dumps(doc, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class _Drawn:
    """A ticket that passed the gate, and the key it passed with.

    The key lives for the call that drew it. Only the ticket is kept.
    """

    ticket: Ticket
    fields: dict | None = field(default=None, repr=False)


@dataclass
class Desk:
    deps: Deps
    sessions: dict[str, dict] = field(default_factory=dict)
    tickets: dict[str, dict[str, Ticket]] = field(default_factory=dict)
    #: One order flow or keeper pass per admin at a time.
    busy: dict[str, threading.Lock] = field(default_factory=dict)


def _blocked(reason: str, **extra: Any) -> dict:
    return {"state": STATE_BLOCKED, "verdict": blocked(reason), "reason": reason, **extra}


def desk_for(holder: Any) -> Desk:
    """The one desk of ``holder`` (the engine), made on first use.

    It reads the v2.1 reading the signal feed of the same holder holds, so a
    ticket is drawn from what ``/v21`` shows and from nothing else.
    """
    held = getattr(holder, "_v21_trade_desk", None)
    if not isinstance(held, Desk):
        from bot.core.v21.feed import held_snapshot
        held = Desk(Deps(snapshot=lambda: held_snapshot(holder), is_admin=_admin_rule(holder)))
        holder._v21_trade_desk = held
    return held


def _mode(desk: Desk) -> flags.Mode:
    env = desk.deps.env
    if not flags.flag_on(flags.FLAG_ENABLED, env):
        # Off: not even the process's Bitget environment is asked.
        return flags.resolve_mode(env, sandbox=None)
    try:
        sandbox = desk.deps.sandbox()
    except Exception:
        sandbox = None
    return flags.resolve_mode(env, sandbox=sandbox if isinstance(sandbox, bool) else None)


def _admin(desk: Desk, admin_id: Any) -> str | None:
    """The admin's id as text, or None when the caller is not an admin."""
    text = str(admin_id).strip() if admin_id is not None else ""
    if not text or not text.isascii() or not text.isdigit():
        return None
    try:
        return text if desk.deps.is_admin(text) is True else None
    except Exception:
        return None


def _door(desk: Desk, admin_id: Any) -> tuple[dict | None, str, flags.Mode]:
    """The first questions of every ask: is the path on, who asks, is it consistent."""
    mode = _mode(desk)
    if mode.venue == flags.OFF:
        return {"state": STATE_OFF, "reason": mode.reason}, "", mode
    admin = _admin(desk, admin_id)
    if admin is None:
        return _blocked(NOT_AN_ADMIN), "", mode
    if mode.venue == flags.BLOCKED:
        return _blocked(mode.reason), admin, mode
    return None, admin, mode


def _decimal(value: Any) -> Decimal | None:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def _tidy(value: Decimal) -> Decimal:
    """``12.0`` as ``12``: the same number, written one way."""
    whole = value.to_integral_value()
    return whole if whole == value else value.normalize()


def _own(desk: Desk, admin: str, mode: str) -> dict[str, dict]:
    """The admin's own records in ``mode``. Raises when the book is unreadable."""
    return {ticket: record for ticket, record in
            book.records(admin, path=desk.deps.book_path).items() if record.get("mode") == mode}


def _lock(desk: Desk, admin: str) -> threading.Lock:
    return desk.busy.setdefault(admin, threading.Lock())


def _own_keys(desk: Desk, admin: str) -> tuple[dict | None, str]:
    """This admin's own stored Bitget key, or why there is none to use."""
    try:
        fields = desk.deps.keys(admin)
    except Exception as exc:
        return None, f"your stored Bitget key could not be read ({type(exc).__name__})"
    if not isinstance(fields, dict) or not all(fields.get(name) for name in _KEY_FIELDS):
        return None, NO_KEY
    return {name: fields[name] for name in _KEY_FIELDS}, ""


async def _key_refusal(desk: Desk, admin: str, mode: str) -> tuple[str | None, dict | None,
                                                                   list[str]]:
    """Why this admin's key may not open exposure in ``mode``; else the key and notes on it."""
    from bot.core.exchange_credentials import (
        LINK_OTHER_ACCOUNT,
        LINK_UNREAD,
        NO_OPERATOR_KEYS,
    )
    deps = desk.deps
    notes: list[str] = []
    try:
        shared = deps.per_user_live() is not False
    except Exception:
        shared = True
    if shared:
        return ("per-user live trading is on for this bot, and its executor would manage "
                "the same account"), None, notes
    fields, why = _own_keys(desk, admin)
    if fields is None:
        return why, None, notes
    try:
        scope = await deps.probe(fields["api_key"], fields["api_secret"],
                                 fields["passphrase"], mode == flags.DEMO)
    except Exception:
        scope = None
    withdraw = scope.get("withdraw") if isinstance(scope, dict) else None
    if withdraw == "on":
        return "this API key can withdraw; use a trade-only key with withdrawals off", None, notes
    if withdraw != "off":
        if mode != flags.DEMO:
            return ("this key's withdrawal permission could not be read, and live needs a key "
                    "that reads as withdrawals off"), None, notes
        notes.append("withdraw_scope_unread")
    if isinstance(scope, dict) and scope.get("ip_allowlist") == []:
        notes.append("no_ip_allowlist")
    try:
        link = await deps.link(fields)
        verdict = getattr(link, "verdict", None)
        ours = str(getattr(link, "our_cause", "") or "")
        theirs = str(getattr(link, "their_cause", "") or "")
    except Exception as exc:
        verdict, ours, theirs = LINK_UNREAD, "", type(exc).__name__
    if verdict == LINK_OTHER_ACCOUNT:
        return None, fields, notes
    if verdict == LINK_UNREAD and ours == NO_OPERATOR_KEYS and not theirs:
        # No operator account on this bot for the key to be the same as.
        return None, fields, notes
    if verdict == LINK_UNREAD:
        cause = " / ".join(part for part in (theirs, ours) if part) or "unread"
        return ("it could not be checked that this key is not the operator's own account "
                f"({cause})"), None, notes
    return ("this key opens the operator's own Bitget account, which the bot already "
            "trades"), None, notes


def _venue(desk: Desk, admin: str, mode: str, fields: dict | None) -> BitgetVenue:
    """The venue an order of ``mode`` goes to. Paper sends nothing."""
    deps = desk.deps
    if mode == flags.PAPER:
        return PaperVenue(_own(desk, admin, flags.PAPER).values(), transport=deps.transport,
                          sleep=deps.sleep)
    if mode not in flags.SIGNING_MODES or fields is None:
        raise ValueError("a signing venue needs a signing mode and the admin's own key")
    return BitgetVenue(credentials=fields, demo=mode == flags.DEMO, transport=deps.transport,
                       sleep=deps.sleep)


def _clock(desk: Desk) -> flow.Clock:
    return flow.Clock(desk.deps.now_ms, desk.deps.sleep)


def _venue_refusal(desk: Desk, venue: str) -> str | None:
    """Why the server may not sign on ``venue`` at all right now, or None.

    Only the live venue has such a door. While it is shut nothing of this
    path signs there: no entry, no close, no keeping. The stops already at
    Bitget stay there, and they are what protects a position meanwhile.
    """
    if venue != flags.LIVE:
        return None
    return desk.deps.live_door(desk.deps.env)


def _opening_refusal(desk: Desk, venue: str) -> str | None:
    """Why nothing may open exposure on ``venue`` now, or None.

    One reading for the gate, for the instant before an order and for the
    status card: the kill switch, the bot-wide halt, and the venue's door.
    """
    why = kill.opening_refusal(path=desk.deps.kill_path)
    return _venue_refusal(desk, venue) if why is None else why


def _signal_refusal(desk: Desk, symbol: str, now_ms: int) -> tuple[str | None, dict, list[str]]:
    """Why the v2.1 reading gives no entry on ``symbol`` now; else its row and notes."""
    base = recipe.base_asset(symbol)
    try:
        snapshot = desk.deps.snapshot()
    except Exception:
        snapshot = None
    if not isinstance(snapshot, dict):
        return "there is no v2.1 reading yet", {}, []
    if not is_current_at(snapshot, now_ms):
        return "the v2.1 reading is not current", {}, []
    rows = snapshot.get("rows")
    row = next((r for r in rows if isinstance(r, dict) and r.get("symbol") == symbol),
               None) if isinstance(rows, list) else None
    if row is None or row.get("state") != STATE_READ:
        return f"the {base} signal could not be read", {}, []
    if row.get("side") not in SIDES:
        return f"the {base} signal has no side", {}, []
    if waits_for_next_bar(row):
        return f"{base} changed side again inside one bar; v2.1 acts on the next bar", {}, []
    state = entry_state_at(row, now_ms)
    if state == CLOSE_ONLY_STALE_FLIP:
        return (f"the {base} flip is more than {recipe.STALE_FLIP_MAX_AGE_MINUTES} minutes "
                "old, and v2.1 is close-only after that"), {}, []
    if state == ENTRY_OPEN:
        return None, row, []
    if state == ENTRY_OPEN_AGE_UNKNOWN:
        return None, row, ["flip_age_unknown"]
    return f"whether the {base} flip is still an entry could not be read", {}, []


async def _draw_entry(desk: Desk, admin: str, mode: flags.Mode, text: str) -> dict | _Drawn:
    """The whole gate for an entry. A refusal, or the ticket the admin is shown."""
    deps = desk.deps
    now_ms = deps.now_ms()
    try:
        caps = flags.read_caps(deps.env)
    except flags.CapsUnreadable as exc:
        return _blocked(str(exc))
    why = _opening_refusal(desk, mode.venue)
    if why is not None:
        return _blocked(why)
    symbol = resolve_symbol(str(text or ""))
    if symbol is None:
        return _blocked(NOT_A_MARKET)
    if recipe.rule_for(symbol).tier != recipe.TIER_CRYPTO:
        return _blocked("v2.1 is close-only outside the crypto pairs")
    base = recipe.base_asset(symbol)
    why, row, notes = _signal_refusal(desk, symbol, now_ms)
    if why is not None:
        return _blocked(why)
    side = str(row["side"])
    bar_ts = row.get("bar_ts")
    atr, multiplier = _decimal(row.get("atr")), _decimal(row.get("trend_multiplier"))
    if (atr is None or atr <= 0 or multiplier is None or not 0 < multiplier <= 1
            or isinstance(bar_ts, bool) or not isinstance(bar_ts, int)):
        return _blocked(f"the {base} signal's bar, ATR or trend could not be read")
    try:
        own = _own(desk, admin, mode.venue)
    except StoreUnreadable:
        return _blocked(BOOK_UNREADABLE)
    if any(r.get("symbol") == symbol and r.get("state") in book.LIVE_STATES
           for r in own.values()):
        return _blocked(f"you already hold {base} through this path; close it first")
    fields: dict | None = None
    if mode.venue in flags.SIGNING_MODES:
        why, fields, key_notes = await _key_refusal(desk, admin, mode.venue)
        if why is not None or fields is None:
            return _blocked(why or NO_KEY)
        notes = notes + key_notes
    margin = _tidy(caps.order_margin * multiplier)
    if margin > caps.max_order_margin:
        return _blocked(f"the order's margin is above the per-order cap of "
                        f"{caps.max_order_margin} USDT")
    used, count = book.day_usage(own, mode.venue, book.utc_day(now_ms))
    if count + 1 > caps.max_daily_orders:
        return _blocked(f"today's {caps.max_daily_orders} orders are used")
    if used + margin > caps.max_daily_margin:
        return _blocked(f"today's margin cap of {caps.max_daily_margin} USDT has "
                        f"{caps.max_daily_margin - used} USDT left")
    try:
        market = BitgetVenue(credentials=None, demo=mode.venue == flags.DEMO,
                             transport=deps.transport, sleep=deps.sleep)
        spec, ticker = await asyncio.to_thread(
            lambda: (market.spec(symbol), market.ticker(symbol)))
        price = passive_entry_price(is_buy=side == LONG, bid=ticker.bid, ask=ticker.ask,
                                    spec=spec)
        sizing = size_entry(price=price, margin=margin, leverage=caps.leverage, spec=spec)
        stop = stop_price(side, price, atr, recipe.STOP_ATR_MULT, spec)
        target = take_profit_price(side, price, atr, recipe.TP_ATR_MULT, spec)
    except (VenueError, OrderBuildError) as exc:
        return _blocked(f"the venue's market data could not be read ({describe(exc)})")
    if sizing.skip_reason == "leverage_above_instrument_max":
        return _blocked(f"{caps.leverage}x is above what the venue allows on {base}")
    if sizing.skip_reason is not None:
        return _blocked(f"{margin} USDT at {caps.leverage}x is under the venue's minimum "
                        f"order on {base}")
    shown = {
        "base": base, "entry": str(price), "size": str(sizing.size),
        "notional": str(sizing.notional), "stop": str(stop), "take_profit": str(target),
        "trend_multiplier": str(multiplier), "notes": notes,
        "margin_left_today": str(caps.max_daily_margin - used - margin),
        "orders_left_today": caps.max_daily_orders - count - 1,
    }
    return _Drawn(Ticket(id=deps.new_ticket_id(), kind=KIND_ENTRY, admin_id=admin,
                         mode=mode.venue, symbol=symbol, side=side, bar_ts=bar_ts,
                         margin=margin, leverage=caps.leverage, record="", created_ms=now_ms,
                         shown=shown, atr=atr), fields)


def _view(ticket: Ticket) -> dict:
    """A ticket as a door shows it. Margin is the admin's own money on their own surface."""
    return {"id": ticket.id, "kind": ticket.kind, "mode": ticket.mode, "symbol": ticket.symbol,
            "side": ticket.side, "margin": str(ticket.margin), "leverage": ticket.leverage,
            "expires_ms": ticket.created_ms + TICKET_TTL_MS, **ticket.shown}


def _summary(ticket: Ticket) -> str:
    base = recipe.base_asset(ticket.symbol)
    if ticket.kind == KIND_CLOSE:
        return f"close your {ticket.side.upper()} {base} at market ({ticket.mode})"
    return (f"open {ticket.side.upper()} {base} with {ticket.margin} USDT margin at "
            f"{ticket.leverage}x isolated ({ticket.mode})")


def _remember(desk: Desk, ticket: Ticket) -> dict:
    """Keep the ticket for its sixty seconds and open its approval."""
    held = desk.tickets.setdefault(ticket.admin_id, {})
    session = desk.sessions.setdefault(ticket.admin_id, approval.new_session())
    for old in [t for t, v in held.items()
                if ticket.created_ms - v.created_ms > 2 * TICKET_TTL_MS]:
        session["pending"].pop(held.pop(old).bound(), None)
    held[ticket.id] = ticket
    approval.remember(session, ticket.bound(), ticket.created_ms / 1000)
    return {"state": STATE_NEEDS_OK, "verdict": needs_ok(_summary(ticket)),
            "ticket": _view(ticket)}


def _public(record: dict) -> dict:
    """One of the admin's own records, as a door shows it."""
    keys = ("ticket", "mode", "symbol", "side", "state", "leverage", "margin", "size",
            "filled", "avg_price", "stop_trigger", "stop_resting", "tp_price", "tp_qty",
            "tp_filled", "tp_skip", "close_reason", "opened_ms", "closed_ms", "note")
    return {key: record.get(key) for key in keys} | {
        "base": recipe.base_asset(str(record.get("symbol", "")))}


def _spend(desk: Desk, admin: str, ticket_id: Any) -> Ticket | None:
    """Spend the approval of one of this admin's own tickets. None when there is none to spend."""
    ticket = desk.tickets.get(admin, {}).pop(str(ticket_id), None)
    if ticket is None or ticket.admin_id != admin:
        return None
    session = desk.sessions.setdefault(admin, approval.new_session())
    granted = approval.grant(session, ticket.bound(), desk.deps.now_ms() / 1000,
                             admin=_admin(desk, admin) == admin)
    spent = granted is not None and approval.consume(session, ticket.bound(), granted) is True
    session["pending"].pop(ticket.bound(), None)
    return ticket if spent else None


async def _confirm_entry(desk: Desk, admin: str, mode: flags.Mode, ticket: Ticket) -> dict:
    fresh = await _draw_entry(desk, admin, mode, ticket.symbol)
    if isinstance(fresh, dict):
        return fresh
    now = fresh.ticket
    if (now.mode, now.side, now.bar_ts, now.margin, now.leverage) != (
            ticket.mode, ticket.side, ticket.bar_ts, ticket.margin, ticket.leverage):
        return _blocked("the signal or the limits changed since this ticket was drawn")
    now_ms = desk.deps.now_ms()
    record = {"ticket": ticket.id, "mode": ticket.mode, "day": book.utc_day(now_ms),
              "symbol": ticket.symbol, "side": ticket.side, "margin": str(ticket.margin),
              "leverage": ticket.leverage, "atr": str(now.atr), "bar_ts": ticket.bar_ts,
              "updated_ms": now_ms}
    try:
        why = book.reserve(admin, record, flags.read_caps(desk.deps.env),
                           path=desk.deps.book_path)
    except (StoreUnreadable, OSError, flags.CapsUnreadable) as exc:
        return _blocked(f"this path's book could not be written ({type(exc).__name__})")
    if why is not None:
        return _blocked(why)
    record["state"] = book.STATE_ENTRY_SENT

    def run() -> dict:
        return flow.open_position(_venue(desk, admin, ticket.mode, fresh.fields), admin, record,
                                  refusal=lambda: _opening_refusal(desk, ticket.mode),
                                  clock=_clock(desk),
                                  path=desk.deps.book_path)

    try:
        outcome = await asyncio.to_thread(run)
    except Exception as exc:
        # The record stays on the book as sent; the keeper finds out what became of it.
        outcome = {"result": flow.RESULT_DOUBT, "reason": type(exc).__name__}
    if outcome["result"] == flow.RESULT_BLOCKED:
        return _blocked(str(outcome.get("reason")), record=_public(record))
    return {"state": STATE_DONE, "verdict": ALLOW_TEXT, "kind": KIND_ENTRY, "outcome": outcome,
            "record": _public(record)}


async def _confirm_close(desk: Desk, admin: str, mode: flags.Mode, ticket: Ticket) -> dict:
    why = _venue_refusal(desk, mode.venue)
    if why is not None:
        return _blocked(why)
    try:
        record = _own(desk, admin, mode.venue).get(ticket.record)
    except StoreUnreadable:
        return _blocked(BOOK_UNREADABLE)
    if record is None or record.get("state") not in CLOSABLE_STATES:
        return _blocked("that position is no longer open on this path")
    fields: dict | None = None
    if mode.venue in flags.SIGNING_MODES:
        fields, why = _own_keys(desk, admin)
        if fields is None:
            return _blocked(why)

    def run() -> dict:
        return flow.close_position(_venue(desk, admin, ticket.mode, fields), admin, record,
                                   reason="admin", clock=_clock(desk), path=desk.deps.book_path)

    try:
        outcome = await asyncio.to_thread(run)
    except Exception as exc:
        outcome = {"result": flow.RESULT_FAILED, "reason": type(exc).__name__}
    return {"state": STATE_DONE, "verdict": ALLOW_TEXT, "kind": KIND_CLOSE, "outcome": outcome,
            "record": _public(record)}


# --- what a door asks -------------------------------------------------------------------


async def propose_entry(desk: Desk, admin_id: Any, text: str) -> dict:
    """Draw an entry ticket for the market ``text`` names, from the v2.1 reading."""
    refused, admin, mode = _door(desk, admin_id)
    if refused is not None:
        return refused
    drawn = await _draw_entry(desk, admin, mode, text)
    return drawn if isinstance(drawn, dict) else _remember(desk, drawn.ticket)


async def propose_close(desk: Desk, admin_id: Any, text: str) -> dict:
    """Draw a ticket to close the admin's own position on the market ``text`` names.

    A close reduces exposure, so the kill switch does not stop it. A shut
    live venue does: while it is shut the server signs nothing there.
    """
    refused, admin, mode = _door(desk, admin_id)
    if refused is not None:
        return refused
    why = _venue_refusal(desk, mode.venue)
    if why is not None:
        return _blocked(why)
    symbol = resolve_symbol(str(text or ""))
    if symbol is None:
        return _blocked(NOT_A_MARKET)
    try:
        own = _own(desk, admin, mode.venue)
    except StoreUnreadable:
        return _blocked(BOOK_UNREADABLE)
    record = next((r for r in own.values() if r.get("symbol") == symbol
                   and r.get("state") in CLOSABLE_STATES), None)
    if record is None:
        return _blocked(f"you hold no {recipe.base_asset(symbol)} position through this path")
    shown = {"base": recipe.base_asset(symbol), "size": str(record.get("size")),
             "entry": str(record.get("avg_price")), "notes": []}
    return _remember(desk, Ticket(
        id=desk.deps.new_ticket_id(), kind=KIND_CLOSE, admin_id=admin, mode=mode.venue,
        symbol=symbol, side=str(record.get("side")), bar_ts=0, margin=Decimal(0), leverage=0,
        record=str(record.get("ticket")), created_ms=desk.deps.now_ms(), shown=shown))


async def propose_from_web(desk: Desk, admin_id: Any, text: str, *, close: bool = False) -> dict:
    """A ticket asked for on the website. Its OK is tapped in Telegram, never there.

    The ticket is drawn by the same gate and handed to the admin's own
    Telegram chat. What goes back to the website is the ticket without its
    id, so nothing the website holds can confirm it. A ticket that could not
    be delivered is thrown away.
    """
    answer = await (propose_close if close else propose_entry)(desk, admin_id, text)
    if answer.get("state") != STATE_NEEDS_OK:
        return answer
    ticket = answer["ticket"]
    admin = str(admin_id).strip()
    delivered = False
    if desk.deps.tell is not None:
        try:
            delivered = await desk.deps.tell(admin, answer | {"origin": ORIGIN_WEBSITE}) is True
        except Exception:
            delivered = False
    if not delivered:
        discard(desk, admin, ticket["id"])
        return _blocked(TICKET_NOT_DELIVERED)
    return {"state": STATE_NEEDS_OK, "verdict": answer["verdict"], "ok_in": OK_IN_TELEGRAM,
            "ticket": {key: value for key, value in ticket.items() if key != "id"}}


async def confirm(desk: Desk, admin_id: Any, ticket_id: Any) -> dict:
    """The admin's OK for one of their own tickets. Once, within sixty seconds."""
    refused, admin, mode = _door(desk, admin_id)
    if refused is not None:
        return refused
    lock = _lock(desk, admin)
    if not lock.acquire(blocking=False):
        return _blocked(BUSY)
    try:
        ticket = _spend(desk, admin, ticket_id)
        if ticket is None:
            return _blocked(
                "that ticket is not yours to confirm, has expired, or was already used")
        if ticket.mode != mode.venue:
            return _blocked("the mode changed since this ticket was drawn")
        if ticket.kind == KIND_CLOSE:
            return await _confirm_close(desk, admin, mode, ticket)
        return await _confirm_entry(desk, admin, mode, ticket)
    finally:
        lock.release()


def discard(desk: Desk, admin_id: Any, ticket_id: Any) -> dict:
    """Throw one of the admin's own tickets away. Nothing was placed and nothing is."""
    refused, admin, _mode_now = _door(desk, admin_id)
    if refused is not None and not admin:
        return refused
    ticket = desk.tickets.get(admin, {}).pop(str(ticket_id), None)
    if ticket is not None:
        desk.sessions.setdefault(admin, approval.new_session())["pending"].pop(
            ticket.bound(), None)
    return {"state": STATE_DONE, "discarded": ticket is not None}


def status(desk: Desk, admin_id: Any) -> dict:
    """What this admin's path looks like now: the mode, the limits, their own positions."""
    refused, admin, mode = _door(desk, admin_id)
    if refused is not None and not admin:
        return refused
    out: dict[str, Any] = {"state": STATE_DONE, "mode": mode.venue, "mode_reason": mode.reason,
                           "kill": kill.engaged(desk.deps.kill_path),
                           "opening_refusal": _opening_refusal(desk, mode.venue)}
    try:
        caps = flags.read_caps(desk.deps.env)
        out["caps"] = {"order_margin": str(caps.order_margin),
                       "max_order_margin": str(caps.max_order_margin),
                       "max_daily_margin": str(caps.max_daily_margin),
                       "max_daily_orders": caps.max_daily_orders, "leverage": caps.leverage}
    except flags.CapsUnreadable as exc:
        out["caps"], out["caps_fault"] = None, str(exc)
    try:
        held = book.records(admin, path=desk.deps.book_path)
    except StoreUnreadable:
        out["book_fault"] = BOOK_UNREADABLE
        return out
    used, count = book.day_usage(held, mode.venue, book.utc_day(desk.deps.now_ms()))
    out["today"] = {"margin": str(used), "orders": count}
    live = [r for r in held.values() if r.get("state") in book.LIVE_STATES]
    out["positions"] = [_public(r) for r in live if r.get("mode") == mode.venue]
    #: Records opened in another mode are not managed while this one is on.
    out["unmanaged"] = sum(1 for r in live if r.get("mode") != mode.venue)
    return out


def engage_kill(desk: Desk, admin_id: Any) -> dict:
    """Throw the kill switch. Any allowlisted admin can, and it asks for no confirmation."""
    refused, admin, _mode_now = _door(desk, admin_id)
    if refused is not None and not admin:
        return refused
    fresh = kill.engage(admin, desk.deps.now_ms(), path=desk.deps.kill_path)
    return {"state": STATE_DONE, "kill": kill.engaged(desk.deps.kill_path), "changed": fresh}


def release_kill(desk: Desk, admin_id: Any) -> dict:
    """Release the kill switch. Any allowlisted admin can."""
    refused, admin, _mode_now = _door(desk, admin_id)
    if refused is not None and not admin:
        return refused
    changed = kill.release(path=desk.deps.kill_path)
    return {"state": STATE_DONE, "kill": kill.engaged(desk.deps.kill_path), "changed": changed}


async def _keep_admin(desk: Desk, admin: str, mode: str, *, shut: bool = False) -> list[dict]:
    """One keeper pass over one admin's records of ``mode``.

    ``shut`` is a venue the server may not sign on now: nothing is signed,
    and an admin who holds a position there is told it is not being kept.
    """
    try:
        records = [r for r in _own(desk, admin, mode).values()
                   if r.get("state") in book.LIVE_STATES]
    except StoreUnreadable:
        return [{"admin": admin, "word": WORD_BOOK_UNREADABLE}]
    if not records:
        return []
    if shut:
        return [{"admin": admin, "word": WORD_VENUE_SHUT}]
    if _admin(desk, admin) is None:
        # No longer an admin: this path no longer signs with that key. The stop
        # it placed stays at the venue.
        return [{"admin": admin, "word": WORD_NOT_ON_ALLOWLIST}]
    fields, _why = _own_keys(desk, admin)
    if fields is None:
        return [{"admin": admin, "word": WORD_KEYS_UNREADABLE}]

    def run() -> list[tuple[dict, str | None]]:
        venue = _venue(desk, admin, mode, fields)
        out: list[tuple[dict, str | None]] = []
        for record in records:
            # Each record on its own: one that cannot be worked on must not
            # leave the admin's other positions unkept.
            try:
                word = flow.reconcile(venue, admin, record, clock=_clock(desk),
                                      path=desk.deps.book_path)
            except Exception as exc:
                word = f"{WORD_UNKEPT} {type(exc).__name__}"
            out.append((record, word))
        return out

    try:
        return [{"admin": admin, "word": word, "record": _public(record)}
                for record, word in await asyncio.to_thread(run) if word is not None]
    except Exception as exc:
        return [{"admin": admin, "word": f"unread {type(exc).__name__}"}]


async def keep(desk: Desk) -> list[dict]:
    """One keeper pass: reconcile every signing-mode record of the current mode.

    It protects and books: it resolves an entry whose outcome was never
    recorded, keeps the stop sized to what is owned and books a position the
    venue shows flat. It never opens exposure and asks nobody's OK. It runs
    while the kill switch is engaged, and not at all while the path is off
    or blocked: a record opened in another mode is left to the venue.

    While the server may not sign on the current venue the pass signs
    nothing, and says so to each admin who holds a position there.
    """
    mode = _mode(desk)
    if mode.venue not in flags.SIGNING_MODES:
        return []
    shut = _venue_refusal(desk, mode.venue) is not None
    try:
        admins = book.admins_with_live_records(path=desk.deps.book_path)
    except StoreUnreadable:
        return [{"admin": "", "word": WORD_BOOK_UNREADABLE}]
    events: list[dict] = []
    for admin in admins:
        lock = _lock(desk, admin)
        if not lock.acquire(blocking=False):
            continue  # that admin's own order is in flight; the next pass reads it
        try:
            events += await _keep_admin(desk, admin, mode.venue, shut=shut)
        finally:
            lock.release()
    return events
