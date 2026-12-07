"""v2.1 receipts: each flip sealed on the website before it is sent, and how
its delivery went (Provable Calls v12, ``app/lib/v21_receipts.js``).

Behind ``V21_RECEIPTS_ENABLED`` in the bot's environment, off unless it is
"1" or "true". Off, nothing here asks the website anything and a flip's
message is what it was. The website has a switch of the same name in its
own environment; with this one on and that one off, the website answers
404 and each message says its flips were not sealed.

The order is the point. The feed puts a reading on its flip record and
hands its flips to :func:`on_record` before it holds them for the
announcer, so the seals exist before the message is built, and the message
carries them (:func:`receipt_lines`). After the send, the monitor hands the
outcome per chat to :func:`report_delivery`, which tells the website how
many chats the message went to and Telegram's own timestamp on each one
that landed. The website keeps the first report.

A flip that could not be sealed is still announced, and its message says
it was not sealed and why. A seal is never claimed for a flip that has
none, and a delivery report carries counts and times, never a chat.
"""
from __future__ import annotations

import asyncio
import html
import logging
import os
import threading
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any

from bot.core.v21.cards import is_announced
from bot.utils import website_sync

logger = logging.getLogger(__name__)

FLAG = "V21_RECEIPTS_ENABLED"
SEAL_PATH = "/api/bot/sync/v21/seal"
DELIVERED_PATH = "/api/bot/sync/v21/delivered"
#: One seal request. It runs while the feed holds its reading, so it is short
#: and is not retried: a flip that waits for a cold website is late news.
SEAL_TIMEOUT_S = 8.0
#: How many hex characters of a seal a message prints.
SHORT_SEAL = 12

#: Why a flip has no seal, in the words its message uses.
NOT_SEALED = {
    "receipts_off": "receipts are off on the website",
    "conflict": "the website holds another seal for this market and bar",
    "late": "the website seals a flip only within an hour of its close",
    "unreachable": "the website could not be reached",
    "unanswered": "the website did not answer for it",
    "refused": "the website refused the request",
    "no_answer": "no seal came back in time",
}


def receipts_on(env: Mapping[str, str] | None = None) -> bool:
    """The bot's switch, read on each call: "1" or "true", nothing else."""
    raw = (os.environ if env is None else env).get(FLAG, "")
    return str(raw).strip().lower() in ("1", "true")


def wire_flip(flip: Mapping) -> dict:
    """What the website seals of one flip: decision-time facts, no size, no order."""
    row = flip.get("row") or {}
    return {
        "symbol": flip["symbol"],
        "base": flip["base"],
        "tier": flip["tier"],
        "from_side": flip["from_side"],
        "side": flip["side"],
        "bar_ts": flip["bar_ts"],
        "as_of_ms": flip["as_of_ms"],
        "close": row.get("close"),
        "stop_ref": row.get("stop_ref"),
        "take_profit_ref": row.get("take_profit_ref"),
    }


def _stamp(flips: Sequence[dict], answer: website_sync.SyncAnswer) -> None:
    """Put the website's answer on each flip as ``receipt``: a seal, or why not."""
    if not answer.ok:
        if answer.status == 404:
            why = "receipts_off"
        elif answer.status is None:
            why = "unreachable"
        else:
            why = "refused"
        for flip in flips:
            flip["receipt"] = {"error": why}
        return
    got = answer.body.get("receipts") if answer.body else None
    by_flip: dict[tuple[Any, Any], Mapping] = {}
    if isinstance(got, list):
        for item in got:
            if isinstance(item, Mapping):
                by_flip[(item.get("symbol"), item.get("bar_ts"))] = item
    for flip in flips:
        item = by_flip.get((flip["symbol"], flip["bar_ts"]))
        if item is None:
            flip["receipt"] = {"error": "unanswered"}
        elif item.get("error") in ("conflict", "late"):
            flip["receipt"] = {"error": item["error"]}
        elif (isinstance(item.get("key"), str) and isinstance(item.get("seal"), str)
              and item["key"] == "v21:" + item["seal"] and len(item["seal"]) == 64):
            flip["receipt"] = {"key": item["key"], "seal": item["seal"],
                               "sealed_at": item.get("sealed_at")}
        else:
            flip["receipt"] = {"error": "unanswered"}


async def on_record(close_ms: int, rows: list[dict], flips: list[dict]) -> None:
    """The feed's record hook: seal the flips it is about to hold for the announcer.

    Only the flips a message announces are sealed. Each gets ``receipt``:
    ``{key, seal, sealed_at}`` or ``{error}``. With the switch off this does
    nothing at all.
    """
    if not receipts_on():
        return
    announced = [flip for flip in flips if is_announced(flip)]
    if not announced:
        return
    answer = await asyncio.to_thread(
        website_sync.post_answer, SEAL_PATH, {"flips": [wire_flip(f) for f in announced]},
        timeout=SEAL_TIMEOUT_S)
    _stamp(announced, answer)


def receipt_keys(flips: Iterable[Mapping]) -> tuple[str, ...]:
    """The receipt keys a message carries, in the order of its flips."""
    keys: list[str] = []
    for flip in flips:
        receipt = flip.get("receipt")
        if isinstance(receipt, Mapping) and isinstance(receipt.get("key"), str):
            keys.append(receipt["key"])
    return tuple(keys)


def receipt_lines(flips: Sequence[Mapping]) -> list[str]:
    """The lines a flip message ends with: each flip's seal, or why it has none.

    Nothing when the switch is off. With it on, an announced flip that holds
    no receipt was not answered in time, and says so.
    """
    if not receipts_on():
        return []
    sealed: list[str] = []
    unsealed: dict[str, list[str]] = {}
    for flip in flips:
        if not is_announced(flip):
            continue
        name = html.escape(str(flip.get("base", "")))
        receipt = flip.get("receipt")
        if isinstance(receipt, Mapping) and isinstance(receipt.get("seal"), str):
            sealed.append(f"{name} <code>{receipt['seal'][:SHORT_SEAL]}</code>")
            continue
        why = receipt.get("error") if isinstance(receipt, Mapping) else None
        unsealed.setdefault(NOT_SEALED.get(str(why), NOT_SEALED["no_answer"]), []).append(name)
    lines: list[str] = []
    if sealed:
        lines.append("\U0001f50f Sealed before sending: " + " · ".join(sealed))
        lines.append(f"Receipts: {website_sync.WEBSITE_URL}/v21-receipts")
    for why, names in unsealed.items():
        lines.append(f"⚠️ Not sealed ({why}): {', '.join(names)}")
    return lines


def telegram_time_s(message: Any) -> int | None:
    """The epoch second Telegram stamped on a message it accepted; None when unreadable."""
    date = getattr(message, "date", None)
    if not isinstance(date, datetime) or date.tzinfo is None:
        return None
    return int(date.timestamp())


def delivery_report(keys: Sequence[str], results: Sequence[tuple[bool, Any]]) -> dict:
    """The report for one message: ``results`` holds, per chat it was sent to,
    whether the send landed and what Telegram answered."""
    times: list[int] = []
    unclocked = failed = 0
    for landed, message in results:
        if not landed:
            failed += 1
            continue
        at = telegram_time_s(message)
        if at is None:
            unclocked += 1
        else:
            times.append(at)
    return {"keys": list(keys), "recipients": len(results), "delivered_s": times,
            "unclocked": unclocked, "failed": failed}


def _send_report(report: dict) -> None:
    # The website keeps the first report for a receipt, so a retry through a
    # cold start cannot count one delivery twice.
    answer = website_sync.post_answer_through_cold_start(DELIVERED_PATH, report)
    if not answer.ok:
        logger.warning("v2.1 delivery report not recorded: %s",
                       answer.status if answer.status is not None else answer.fault)


def report_delivery(keys: Sequence[str], results: Sequence[tuple[bool, Any]]) -> threading.Thread | None:
    """Tell the website how one message's delivery went, on a thread of its own.

    Nothing to report without receipt keys or with the switch off. Returns the
    thread, so a caller (a test) can wait for it.
    """
    if not keys or not receipts_on():
        return None
    thread = threading.Thread(target=_send_report, args=(delivery_report(keys, results),),
                              name="v21-delivery", daemon=True)
    thread.start()
    return thread
