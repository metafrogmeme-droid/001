"""Send the "Why this trade" card after a signal, without making it wait.

``offer_why_card`` is called by the Telegram code that has JUST sent a
signal. It copies the signal's facts out (``bot.why_this_trade.facts``),
starts a task, and returns at once; the task asks for the card and, when
there is one, sends it as a message of its own. With ``WHY_THIS_TRADE`` off
it does nothing at all.

IT CANNOT HOLD A SIGNAL UP OR CHANGE ONE. It runs after the signal's own
sends, it is not awaited, and every failure inside it ends in no card. The
task is handed a dict of text and numbers, the reader's language and a send
function: not the idea, not the engine. It reads the idea and the engine
once, here, and writes to neither.

A CALL SITE READS NOTHING. ``host`` is the object that holds the engine and
``lang`` may be a function that returns the language: both are read inside
this module's own guard, after the flag. So a host without an engine, or a
language lookup that raises, costs the card and cannot raise into the code
that sent the signal; and with the flag off neither is read at all.

WHAT THE RISK DESK IS TOLD is what the bot already holds when a signal is
shown: the ATR the engine kept for the idea, the funding rate the analysis
cached for its market, the configured margin mode, and the venue leverage
standard an order starts from. No fetch is made for a card.
"""
from __future__ import annotations

import asyncio
import html
import logging
from typing import Any, Awaitable, Callable, Optional, Union

from bot.why_this_trade.card import render_card
from bot.why_this_trade.facts import is_reoffer, signal_facts, signal_key
from bot.why_this_trade.service import CAP_ENV, SERVICE, WhyThisTrade

logger = logging.getLogger(__name__)

#: The kind a sent card is recorded under in a chat's transcript.
ALERT_KIND = "WHY_THIS_TRADE"

#: The tasks still running, held so none is collected mid-flight.
_TASKS: set[asyncio.Task] = set()


def _atr_on_file(engine: Any, idea: Any) -> Any:
    try:
        kept = getattr(engine, "_pending_atr", None)
        return kept.get(getattr(idea, "id", None)) if isinstance(kept, dict) else None
    except Exception:  # noqa: BLE001 -- not on record
        return None


def _funding_on_file(engine: Any, idea: Any) -> Any:
    try:
        flow = getattr(engine, "exchange_flow", None)
        read = getattr(flow, "funding_on_record", None)
        return read(getattr(idea, "asset", "")) if callable(read) else None
    except Exception:  # noqa: BLE001 -- not on record
        return None


def _leverage_and_mode() -> tuple[Any, Any]:
    """The venue leverage standard an order starts from, and the configured
    margin mode. ``(None, None)`` when the configuration cannot say."""
    try:
        from bot.config import CONFIG, RUNTIME
        from bot.core.leverage import order_standards

        return (order_standards(CONFIG.exchange, RUNTIME.leverage_override).venue,
                CONFIG.exchange.margin_mode)
    except Exception:  # noqa: BLE001 -- not on record
        return None, None


def facts_for(idea: Any, engine: Any) -> Optional[dict]:
    """The facts of ``idea`` as the bot holds them now. Reads only."""
    leverage, mode = _leverage_and_mode()
    return signal_facts(idea, atr=_atr_on_file(engine, idea),
                        funding_rate=_funding_on_file(engine, idea),
                        leverage=leverage, margin_mode=mode)


def costs_lines(service: Optional[WhyThisTrade] = None) -> list[str]:
    """The card's own section of the operator's /costs card. Never raises.

    The card's spend is kept apart from the analysis budget so that it
    cannot use it up, and it is in USDT where that budget is in dollars. So
    it is shown apart too, and none of it is in the figures above it. This
    reads the ledger and writes nothing: looking at yesterday's file does
    not start a new day.

    Three sentences for three facts. A ledger that reads gives a figure. No
    ledger on file is nothing booked, said in words. One that will not read
    is an unknown spend, never a zero.
    """
    head = '\n\U0001f4a1 <b>"Why this trade" card</b> \u00b7 its own ledger, in USDT'
    try:
        r = (service or SERVICE).spend_today()
        if not r["enabled"]:
            switch = "off"
        elif r["not_ready"]:
            switch = f"on, but no card is written: {html.escape(str(r['not_ready']))}"
        else:
            switch = "on"
        cap = r["cap_usdt"]
        cap_text = (f"<code>{cap:,.2f} USDT</code>" if cap is not None
                    else f"a cap that is not readable ({CAP_ENV})")
        if r["state"] == "read":
            booked = (f"<code>{r['spent_usdt']:,.4f} USDT</code> of {cap_text} "
                      f"\u00b7 {r['signals']} signal(s)")
        elif r["state"] == "fresh":
            booked = f"no ledger on file, so nothing has been booked. Cap {cap_text}."
        else:
            booked = ("the card's ledger could not be read, so today's card "
                      "spend is unknown. Nothing more is booked until it reads.")
        provider = ([f"- Provider: {html.escape(str(r['provider']))} "
                     f"(<code>{html.escape(str(r['model']))}</code>)"]
                    if r["provider"] and r["model"] else [])
        return [
            head,
            f"- Switch: {switch}",
            *provider,
            f"- Booked today (UTC): {booked}",
            "<i>Booked before a signal's calls at the most they can cost, then "
            "lowered to the measured cost. Not counted in the dollar figures "
            "above.</i>",
        ]
    except Exception as exc:  # noqa: BLE001 -- the rest of /costs still reads
        return [head, "- Today's card spend could not be read "
                      f"({type(exc).__name__}), so it is unknown."]


async def _deliver(service: WhyThisTrade, key: str, facts: dict, may_write: bool,
                   send: Callable[[str], Awaitable[Any]], lang: str) -> None:
    try:
        card = await service.card_for(key, facts, may_write=may_write)
        if card is None:
            return
        await send(render_card(card["lines"], pair=card["pair"],
                               side=card["side"], lang=lang))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 -- the signal already went out
        logger.debug("why-this-trade card not sent (%s)", type(exc).__name__)


def offer_why_card(idea: Any, *, send: Callable[[str], Awaitable[Any]],
                   lang: Union[str, Callable[[], str]], host: Any = None,
                   may_write: bool = True,
                   service: Optional[WhyThisTrade] = None) -> Optional[asyncio.Task]:
    """Start the card for a signal that has just been sent. Returns the task,
    or None when no card is offered. Never raises and never waits.

    ``send(text)`` delivers one HTML message to the chat the signal went to.
    ``host`` is whatever holds the engine (``host.engine``); ``lang`` is the
    reader's language or a function that returns it.
    ``may_write=False`` shows a card already kept for the signal and writes
    none (a list of signals sent before). A re-offer of an earlier call never
    writes one either: the call's own card was offered when it was made.
    """
    try:
        svc = service or SERVICE
        if not svc.enabled():
            return None
        key = signal_key(idea)
        facts = facts_for(idea, getattr(host, "engine", None))
        if key is None or facts is None:
            return None
        language = lang() if callable(lang) else lang
        task = asyncio.get_running_loop().create_task(_deliver(
            svc, key, facts, may_write and not is_reoffer(idea), send,
            str(language or "en")))
        _TASKS.add(task)
        task.add_done_callback(_TASKS.discard)
        return task
    except Exception as exc:  # noqa: BLE001 -- no card; the signal is untouched
        logger.debug("why-this-trade card not offered (%s)", type(exc).__name__)
        return None
