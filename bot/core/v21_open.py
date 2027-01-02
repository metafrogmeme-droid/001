"""Open a v2.1 signal from Telegram: the rules behind the board's Open buttons,
``/v21open`` and the card that asks for the OK.

The owner asked for it on 7 December 2026 ("We need to be able to open these
trades in telegram"), and on 19 December 2026 for every admitted user to open
the same signals on paper. It is off unless ``V21_OPEN_ENABLED`` is set and
works only in a private chat. An admin gets the card of whichever mode their
confirm lands in. Everyone else who may trade (the ``trade`` permission: the
``paper`` and ``trader`` roles) gets a PAPER card or no card at all
(``card_refusal``): a LIVE card is drawn and placed for an admin who holds the
live permission and for nobody else. ``bot/skills/v21_open_commands.py`` is the
door; this module holds the rules, and it places nothing. The order is
placed, or refused, by ``engine.confirm_trade``, the call the existing Confirm
button makes, so the risk re-check, the compliance locks, the SIMULATION_MODE
veto and the executor's own checks all decide it.

What a card binds, and what the OK is for:

* **Which rows.** Only a row v2.1 itself would enter now: a crypto flip inside
  its entry window (or one whose age could not be read, which ``/v21trade``
  takes too), on a current reading, that does not wait for the next bar.
  A stale flip and every non-crypto row are close-only on v2.1, and the board
  says so; they get no button. Bitget must also list the USDT-M perpetual
  (``LiveExecutor.futures_market_listed``, the execute gate's own reading).
* **The levels.** The stop is the nearer of 3 ATR and 8% of the entry; the
  take-profit is the recipe's multiple of ATR (``recipe.TP_ATR_MULT``). The
  ATR is the row's 4h ATR.
* **The size.** The engine sizes the order at the confirm, as it sizes every
  confirm, and v2.1's trend multiplier (x0.5 against the 4h trend) multiplies
  that size (``register_manual_idea``'s ``size_factor``). No figure on the card
  is a second reading of the engine's sizing.
* **The mode.** LIVE while the engine would place live (``/golive`` armed and
  this person an operator), PAPER while the engine's one reading
  (``confirm_is_practice``) makes the confirm a paper fill (``/golive OFF``).
  Neither is refused up front: that confirm would place nothing. The engine
  is asked again at the confirm with the card's mode, and refuses a confirm
  that would land in the other one.
* **Who.** PAPER: anyone the door admitted. LIVE: an admin who holds the
  live permission, asked at the board, at the draw and again at the moment of
  placing (``card_refusal``). A caller who is not an admin and whose confirm
  would not be a paper fill gets no card: this door never places a live order
  for them, whatever ``LIVE_ADMIN_ONLY`` says.
* **Sixty seconds, once.** A card lives as long as a v2.1 ticket
  (``CONFIRM_TIMEOUT_S``) and is taken once, by the person who drew it. A
  drift past 0.5% or a mode that moved draws a new card instead of placing.
"""
from __future__ import annotations

import base64
import html
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Mapping, NamedTuple, Optional

from bot.claw_guard.confirm import CONFIRM_TIMEOUT_S
from bot.claw_guard.verdicts import ALLOW_TEXT, blocked, needs_ok
from bot.config import CONFIG
from bot.core.confirm_result import outcome_unverified, placed_nothing, refusal_words
from bot.core.v21 import recipe
from bot.core.v21 import snapshot as v21_snapshot
from bot.core.v21.cards import clock_text
from bot.core.v21.signal import CLOSE_ONLY_STALE_FLIP, ENTRY_OPEN, ENTRY_OPEN_AGE_UNKNOWN
from bot.formatters.price_text import fmt_price
from bot.utils.logger import audit, trade_log

FLAG = "V21_OPEN_ENABLED"
ORIGIN = "v21_open"
CALLBACK_PREFIX = "v21o:"
CARD_TTL_S = CONFIRM_TIMEOUT_S
#: The stop is never further from the entry than this share of it.
STOP_MAX_FRACTION = Decimal("0.08")
#: A price that moved more than this share of the card's since the card
#: re-quotes rather than places.
DRIFT_MAX_FRACTION = Decimal("0.005")

ADMIN_FOOTER = "<i>Tap Open to place a trade.</i>"
#: Under a board whose buttons open PAPER cards. The button says PAPER too
#: (``open_label``): the mode is on the button, the footer and the card.
PAPER_FOOTER = ("<i>Tap a Paper button to open a practice position on your own paper "
                "book. Nothing reaches the exchange.</i>")
NO_ENTRY_FOOTER = (
    "<i>No signal is open for entry now: Open appears on a crypto signal for "
    f"{recipe.describe_recipe()['stale_flip_max_age_minutes']} minutes after its flip.</i>")
OFF_TEXT = blocked(f"v2.1 Open is off on this bot (<code>{FLAG}</code>).")
PRIVATE_ONLY_TEXT = blocked("v2.1 Open works only in a private chat with the bot.")
#: A caller who is not an admin, whose confirm would not be a paper fill.
MEMBER_LIVE_TEXT = blocked(
    "a LIVE v2.1 open is for admins only, and a confirm of yours would not be a "
    "paper fill right now, so no card is drawn and nothing is placed.")
NEITHER_TEXT = blocked(
    "live is not armed and your confirms are not paper, so a confirm would place "
    "nothing. <code>/golive CONFIRM</code> arms live; <code>/golive OFF</code> makes "
    "every confirm paper.")
LIVE_NOT_PERMITTED_TEXT = blocked(
    "this account does not hold the live permission (the operator allowlist and "
    "<code>/grant_live</code>), so no LIVE card is drawn or placed for it.")
NO_READING_TEXT = blocked("no v2.1 reading is held here now, so there is no signal to open.")
GONE_TEXT = blocked("that card is not yours, has expired, or was already used.")
EXPIRED_TEXT = blocked(f"that card expired after {CARD_TTL_S:g} seconds. Tap Open again.")
CANCELLED_TEXT = "Cancelled. Nothing was placed."
PLACING_TEXT = "Sent to the engine's checks…"
USAGE_TEXT = "Usage: <code>/v21open BTC</code> draws a card for one v2.1 signal."

GONE = "gone"
EXPIRED = "expired"

_LONG, _SHORT = recipe.LONG, recipe.SHORT
_OPEN_STATES = (ENTRY_OPEN, ENTRY_OPEN_AGE_UNKNOWN)
_TAP = re.compile(r"^v21o:(?:(o):([A-Z0-9]{1,15})|([yn]):([a-z2-7]{8}))$")


def _clock() -> float:
    return time.time()


def flag_on(env: Optional[Mapping[str, str]] = None) -> bool:
    """``V21_OPEN_ENABLED``; only ``1``, ``true`` and ``True`` turn it on."""
    raw = (os.environ if env is None else env).get(FLAG, "")
    return raw in ("1", "true", "True")


# ── which rows v2.1 would enter now ─────────────────────────────────────────

def find_row(snapshot: Optional[Mapping], text: Any) -> Optional[Mapping]:
    """The snapshot's row for ``BTC``, ``btc``, ``BTCUSDT`` or ``BTC/USDT``."""
    if not snapshot or not isinstance(text, str):
        return None
    name = text.strip().upper().split(":", 1)[0].replace("/", "")
    if name.endswith("USDT") and len(name) > 4:
        name = name[:-4]
    for row in snapshot.get("rows") or ():
        if isinstance(row, Mapping) and str(row.get("base", "")).upper() == name:
            return row
    return None


def entry_refusal(snapshot: Mapping, row: Mapping, now_ms: int) -> Optional[str]:
    """Why v2.1 would not enter ``row`` at ``now_ms``, or None when it would."""
    base = str(row.get("base") or row.get("symbol") or "?")
    if not v21_snapshot.is_current_at(snapshot, now_ms):
        return "the v2.1 reading is not current."
    if row.get("tier") != recipe.TIER_CRYPTO:
        return f"{base} is close-only on v2.1: it is read, never opened."
    if row.get("state") != v21_snapshot.STATE_READ:
        return f"{base} was not read on the last close."
    if row.get("side") not in (_LONG, _SHORT):
        return f"{base} has no side on the last close."
    if v21_snapshot.waits_for_next_bar(row):
        return f"{base} flipped and waits for the next bar."
    state = v21_snapshot.entry_state_at(row, now_ms)
    if state in _OPEN_STATES:
        return None
    if state == CLOSE_ONLY_STALE_FLIP:
        minutes = recipe.describe_recipe()["stale_flip_max_age_minutes"]
        return (f"{base}'s entry closed at {clock_text(row['entry_open_until_ms'])}: "
                f"v2.1 enters within {minutes} minutes of a flip.")
    return f"{base}'s entry window could not be read."


def pair_of(row: Mapping) -> str:
    """The perpetual the engine trades for ``row``: ``BTC/USDT:USDT``."""
    return f"{row['base']}/USDT:USDT"


# ── the levels ──────────────────────────────────────────────────────────────

class Levels(NamedTuple):
    stop: Decimal
    take_profit: Decimal
    stop_basis: str


def _usable(value: Decimal) -> bool:
    return isinstance(value, Decimal) and value.is_finite() and value > 0


def _plain(value: Decimal) -> str:
    """``3`` for ``3.0``, ``8`` for ``8.00``: a figure as a person writes it."""
    return format(value.normalize(), "f")


def levels(side: str, entry: Decimal, atr: Decimal) -> Levels:
    """Stop at the nearer of 3 ATR and 8% of ``entry``; take-profit at the
    recipe's multiple of ATR.

    Raises ValueError for a side that is not one, or a price or ATR that is
    not a positive finite number: no level is drawn from a number nobody read.
    """
    if side not in (_LONG, _SHORT):
        raise ValueError(f"no side: {side!r}")
    if not _usable(entry) or not _usable(atr):
        raise ValueError("the entry and the ATR must be positive and finite")
    by_atr = recipe.STOP_ATR_MULT * atr
    cap = STOP_MAX_FRACTION * entry
    if by_atr <= cap:
        distance, basis = by_atr, f"{_plain(recipe.STOP_ATR_MULT)} ATR"
    else:
        distance, basis = cap, f"{_plain(STOP_MAX_FRACTION * 100)}%"
    reach = recipe.TP_ATR_MULT * atr
    sign = 1 if side == _LONG else -1
    stop = entry - sign * distance
    take_profit = entry + sign * reach
    if take_profit <= 0:
        raise ValueError("the take-profit would be at or below zero")
    return Levels(stop, take_profit, basis)


# ── the card ────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Card:
    id: str
    owner: str
    symbol: str
    base: str
    side: str
    bar_ts: Any
    ref_price: Decimal
    atr: Decimal
    stop: Decimal
    take_profit: Decimal
    stop_basis: str
    multiplier: Decimal
    trend: str
    mode: str
    sized: int
    venue: int
    margin_mode: str
    created_s: float


class Taken(NamedTuple):
    card: Optional[Card]
    why: Optional[str]


def new_card_id() -> str:
    """Eight characters of a-z and 2-7."""
    return base64.b32encode(secrets.token_bytes(5)).decode("ascii").lower()


def open_data(base: str) -> str:
    return f"{CALLBACK_PREFIX}o:{base}"


def confirm_data(card_id: str) -> str:
    return f"{CALLBACK_PREFIX}y:{card_id}"


def cancel_data(card_id: str) -> str:
    return f"{CALLBACK_PREFIX}n:{card_id}"


def parse_tap(data: Any) -> Optional[tuple[str, str]]:
    """``("open", BASE)``, ``("confirm", id)`` or ``("cancel", id)``; None otherwise."""
    if not isinstance(data, str):
        return None
    match = _TAP.match(data)
    if match is None:
        return None
    if match.group(1):
        return "open", match.group(2)
    return ("confirm" if match.group(3) == "y" else "cancel"), match.group(4)


class CardBook:
    """Cards by owner and id: each is taken once, by its owner, inside its time.

    Taking is a pop under a lock, so two taps on one card cannot both get it.
    """

    def __init__(self, clock: Optional[Callable[[], float]] = None) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._cards: dict[tuple[str, str], Card] = {}

    def now(self) -> float:
        return self._clock() if self._clock is not None else _clock()

    def _expired(self, card: Card, now: float) -> bool:
        return now - card.created_s >= CARD_TTL_S

    def put(self, card: Card) -> None:
        now = self.now()
        with self._lock:
            for key, held in list(self._cards.items()):
                if self._expired(held, now):
                    del self._cards[key]
            self._cards[(card.owner, card.id)] = card

    def take(self, owner: str, card_id: str) -> Taken:
        now = self.now()
        with self._lock:
            card = self._cards.pop((str(owner), str(card_id)), None)
        if card is None:
            return Taken(None, GONE)
        if self._expired(card, now):
            return Taken(None, EXPIRED)
        return Taken(card, None)

    def discard(self, owner: str, card_id: str) -> bool:
        with self._lock:
            return self._cards.pop((str(owner), str(card_id)), None) is not None


def book_for(engine: Any) -> CardBook:
    """The card book held on ``engine``, made on first use."""
    book = getattr(engine, "_v21_open_book", None)
    if not isinstance(book, CardBook):
        book = CardBook()
        engine._v21_open_book = book
    return book


def _decimal(value: Any) -> Optional[Decimal]:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return number if _usable(number) else None


def draw(row: Mapping, owner: str, price: Decimal, mode: str) -> Card:
    """A card for ``row`` at ``price`` in ``mode``. Raises ValueError when the
    row's ATR or multiplier, or the price, cannot be used."""
    from bot.config import RUNTIME
    from bot.core.leverage import order_standards

    atr = _decimal(row.get("atr"))
    multiplier = _decimal(row.get("trend_multiplier"))
    if atr is None or multiplier is None or multiplier > 1:
        raise ValueError("the row's ATR or trend multiplier cannot be used")
    lv = levels(row["side"], price, atr)
    pair = order_standards(CONFIG.exchange, RUNTIME.leverage_override)
    return Card(
        id=new_card_id(), owner=str(owner), symbol=str(row["symbol"]), base=str(row["base"]),
        side=row["side"], bar_ts=row.get("bar_ts"), ref_price=price, atr=atr,
        stop=lv.stop, take_profit=lv.take_profit, stop_basis=lv.stop_basis,
        multiplier=multiplier, trend=str(row.get("trend") or "unread"), mode=mode,
        sized=int(pair.sized), venue=int(pair.venue),
        margin_mode=str(getattr(CONFIG.exchange, "margin_mode", "isolated")),
        created_s=_clock())


# ── what is read at the draw and again at the confirm ───────────────────────

def mode_for(engine: Any, user_id: str) -> Optional[str]:
    """``LIVE``, ``PAPER``, or None when a confirm would be neither.

    The engine's own reading: ``confirm_is_practice`` makes it PAPER, and
    ``is_live`` without it makes it LIVE (``_confirm_trade_inner``'s
    ``_live_fill``). Anything that cannot be read is None.
    """
    try:
        if engine.confirm_is_practice(user_id) is True:
            return "PAPER"
        return "LIVE" if CONFIG.is_live() is True else None
    except Exception:
        return None


def card_refusal(mode: Optional[str], *, admin: object,
                 may_trade_live: object) -> Optional[str]:
    """Why no card of ``mode`` is drawn or placed for this caller, or None.

    THE ONE RULE OF WHO GETS WHICH CARD, asked at the board, at the draw and
    at the moment of placing. PAPER is refused to nobody the door admitted. A
    LIVE card needs an admin (a real ``True`` from the handler's admin check)
    AND the live permission (a real ``True`` from ``_can_trade_live``): either
    one missing, unread or merely truthy is a refusal. No mode is a refusal
    for everyone, since that confirm would place nothing.
    """
    if mode == "PAPER":
        return None
    if mode != "LIVE":
        return NEITHER_TEXT
    if admin is not True:
        return MEMBER_LIVE_TEXT
    if may_trade_live is not True:
        return LIVE_NOT_PERMITTED_TEXT
    return None


def open_label(row: Mapping, mode: str) -> str:
    """The board button for ``row``: a PAPER open says so on the button."""
    words = f"{row['base']} {str(row['side']).upper()}"
    return f"📝 Paper {words}" if mode == "PAPER" else f"Open {words}"


def board_footer(mode: str) -> str:
    """The line under a board that carries buttons of ``mode``."""
    return PAPER_FOOTER if mode == "PAPER" else ADMIN_FOOTER


async def listing(engine: Any, pair: str) -> Optional[bool]:
    """Whether Bitget lists ``pair``'s perpetual; None when it cannot be read."""
    reader = getattr(getattr(engine, "live_executor", None), "futures_market_listed", None)
    if not callable(reader):
        return None
    try:
        answer = await reader(pair)
    except Exception:
        return None
    return answer if isinstance(answer, bool) else None


async def price_of(engine: Any, pair: str) -> Optional[Decimal]:
    """The engine's perp price for ``pair`` (``market_price``), or None."""
    try:
        return _decimal(await engine.market_price(pair))
    except Exception:
        return None


def requote_reason(card: Card, price: Decimal, mode: str) -> Optional[str]:
    """Why the card must be drawn again before anything is placed, or None."""
    if mode != card.mode:
        return f"the mode is {mode} now, not {card.mode}."
    moved = abs(price - card.ref_price) / card.ref_price
    if moved > DRIFT_MAX_FRACTION:
        return (f"the price moved {moved * 100:.1f}% since the last card "
                f"({fmt_price(card.ref_price)} to {fmt_price(price)}).")
    return None


# ── the words ───────────────────────────────────────────────────────────────

_MODE_WORDS = {
    "LIVE": "an order on the bot's live Bitget account (<code>/golive</code> is armed)",
    "PAPER": "a position on your paper book; nothing reaches the exchange",
}


def card_text(card: Card, note: Optional[str] = None) -> str:
    """The card: what the OK places, and for how long it may be given."""
    side = card.side.upper()
    leverage = (f"sized at {card.sized}x" if card.sized == card.venue
                else f"sized at {card.sized}x ({card.venue}x venue leverage)")
    lines = [f"<b>v2.1 Open · {card.mode}</b>"]
    if note:
        lines.append(f"<i>Re-quoted: {note}</i>")
    lines += [
        needs_ok(f"open {side} {card.base} at the market, {card.mode}."),
        f"Signal: {side} · trend {card.trend} · ×{card.multiplier}",
        f"Entry ref: <code>{fmt_price(card.ref_price)}</code>",
        f"Stop: <code>{fmt_price(card.stop)}</code> ({card.stop_basis}: the nearer of "
        f"{_plain(recipe.STOP_ATR_MULT)} ATR and {_plain(STOP_MAX_FRACTION * 100)}%)",
        f"Take-profit: <code>{fmt_price(card.take_profit)}</code> "
        f"({_plain(recipe.TP_ATR_MULT)} ATR)",
        f"Size: the bot's own sizing at the confirm ×{card.multiplier}, and every cap "
        f"of the bot still applies; {leverage}, {card.margin_mode}",
        f"Mode: {card.mode}: {_MODE_WORDS.get(card.mode, card.mode)}",
        f"<i>This card lasts {CARD_TTL_S:g} seconds and can be used once.</i>",
    ]
    return "\n".join(lines)


#: The tags the engine's answers are written in: the executor's fill card is
#: bold and code. The existing Confirm doors send an answer as HTML, so a fill
#: reads the same from this door.
_ANSWER_TAG = re.compile(r"&lt;(/?)(b|i|code)&gt;")


def answer_html(text: str) -> str:
    """``text`` as Telegram HTML: its own bold, italic and code kept, the rest
    escaped, so a refusal reading ``5 >= 5`` or ``size < min`` is shown as the
    gate wrote it and is not refused by Telegram's parser."""
    return _ANSWER_TAG.sub(r"<\1\2>", html.escape(text, quote=False))


def outcome_text(result: Any) -> str:
    """The engine's answer under its verdict, as Telegram HTML: a refusal is
    the gate's own sentence after "Blocked by your rule: "; anything placed,
    or sent and not yet confirmed either way, follows "Allowed: within your
    limits"."""
    text = answer_html(result if isinstance(result, str) else repr(result))
    if outcome_unverified(result):
        return f"{ALLOW_TEXT}\n{text}"
    if placed_nothing(result):
        return blocked(text)
    return f"{ALLOW_TEXT}\n{text}"


def record_open(card: Card, result: Any, *, raised: Optional[BaseException] = None) -> None:
    """One audit line per confirm that reached the engine, a confirm that
    raised included. Card fields, the refusal's table words and an exception's
    class: never the answer itself, an exception's message or a key."""
    why: Optional[str] = None
    if raised is not None:
        kind, why = "ERROR", type(raised).__name__
    elif outcome_unverified(result):
        kind = "UNVERIFIED"
    elif placed_nothing(result):
        kind, why = "REFUSED", refusal_words(result)
    else:
        kind = "PLACED"
    audit(trade_log,
          f"v2.1 Open {card.side.upper()} {card.base} ({card.mode}): {kind.lower()}",
          action="v21_open", result=kind,
          data={"card": card.id, "user_id": card.owner, "symbol": card.symbol,
                "side": card.side, "mode": card.mode, "ref_price": str(card.ref_price),
                "stop": str(card.stop), "take_profit": str(card.take_profit),
                "stop_basis": card.stop_basis, "multiplier": str(card.multiplier),
                "why": why})


def stage(engine: Any, card: Card) -> str:
    """Put the card's idea on the engine's book for its confirm; its id.

    A market idea at the card's levels (``build_manual_idea``, origin
    ``v21_open``), registered as every ticket is (``register_manual_idea``),
    with the card's multiplier as the size factor when it is below 1. The
    card's ATR goes beside it for the re-check's volatility guard, as the
    swarm ticket door stores its own (``_swarm_enqueue_ticket``): left out,
    the engine derives one from the stop distance, which here is 3 ATR or
    8% of the entry, and the guard would read three times the volatility.
    """
    from bot.skills.manual_trade import build_manual_idea, register_manual_idea

    idea = build_manual_idea(
        card.side.upper(), card.base, float(card.ref_price), float(card.stop),
        float(card.take_profit), order_type="market", origin=ORIGIN)
    idea = idea.model_copy(update={"id": f"TI-{card.id}"})
    factor = float(card.multiplier)
    register_manual_idea(engine, idea, None, size_factor=factor if factor < 1 else None)
    engine._pending_atr[idea.id] = float(card.atr)
    return idea.id


def withdraw(engine: Any, idea_id: str) -> None:
    """Take an idea this door registered off the engine's book, if it is still
    there: a card is good once, and the engine leaves a refused or unverified
    confirm's idea pending. Left there, it would be listed (``/latest_signal``)
    with the regular Confirm button, which asks none of the card's re-quote
    rules. An unverified order loses nothing by it: the executor reconciles it
    by client id from its own record (``_reconcile_unverified_submissions``),
    and refuses a new order on the symbol until then."""
    if idea_id in getattr(engine, "_pending_ideas", {}):
        engine._drop_pending_idea(idea_id)
    for name in ("_pending_atr", "_pending_pyramid"):
        held = getattr(engine, name, None)
        if isinstance(held, dict):
            held.pop(idea_id, None)
