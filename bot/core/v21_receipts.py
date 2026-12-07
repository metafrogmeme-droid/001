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

A day without a call is sealed too (Provable Calls v13), so a track record
cannot drop a day and pass the gap off as a quiet one. Each reading the
feed records is put on a tally (:func:`tally_reading`, the bot's own state
file): per UTC day, the closes at which every market a message announces
was read, the sides its flip record held after each of them, and the flips
announced. A day is claimed (:func:`claim_days`) once it is over, when all
96 of its closes were read in full, the sides at every one of them are the
sides at the close before the day, and no flip was announced. The website
opens the claim an hour after the day ends, when no flip of the day can
still be sealed, and closes it a day after the day ended; it refuses a day
that holds a flip receipt.

The sides are what keep a lost flip from passing as no flip. A flip changes
its market's side on the record, so a flip the tally missed (a write that
did not land, a restart inside the close that found it) still shows as a
side that changed with no flip to account for it, and the day is not
claimed. A tally that cannot be read is never written over and claims
nothing; a tally that cannot be written costs no flip its seal.
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import os
import re
import threading
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from bot.core.v21 import recipe
from bot.core.v21.cards import is_announced
from bot.core.v21.snapshot import STATE_READ
from bot.utils import website_sync
from bot.utils.json_store import load_json_store, update_json_store
from bot.utils.paths import state_path

logger = logging.getLogger(__name__)

FLAG = "V21_RECEIPTS_ENABLED"
SEAL_PATH = "/api/bot/sync/v21/seal"
DELIVERED_PATH = "/api/bot/sync/v21/delivered"
#: One seal request. It runs while the feed holds its reading, so it is short
#: and is not retried: a flip that waits for a cold website is late news.
SEAL_TIMEOUT_S = 8.0
#: How many hex characters of a seal a message prints.
SHORT_SEAL = 12

NO_CALL_PATH = "/api/bot/sync/v21/no-call"
DAY_MS = 24 * 60 * 60 * 1000
#: Every 15m close of a UTC day: 00:15 is the first, the 00:00 that ends it the last.
CLOSES_PER_DAY = DAY_MS // recipe.CHECK_MS
#: The website opens a day's claim this long after the day ends, when no flip
#: of the day can still be sealed (a flip is sealed within an hour of its
#: close). The bot asks no sooner. The wire fixture carries it to the
#: website's suite, which checks it against the website's own bound.
CLAIM_AFTER_MS = 60 * 60 * 1000
#: The website closes the claim a day after the day ended.
CLAIM_UNTIL_MS = DAY_MS
#: The days the tally keeps: the one being read, the one that may be claimed,
#: and the one whose last close the claimed day's first is compared with.
TALLY_DAYS = 3
TALLY_VERSION = 1
#: A close read in full twice, on two different sets of sides.
MIXED = "mixed"
_SEAL_HEX = re.compile(r"[0-9a-f]{64}")

#: One writer of the tally at a time: the feed's readings and the claims'
#: threads both read, change and write it whole.
_tally_lock = threading.Lock()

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
    """The feed's record hook: tally the reading, claim the days it settles,
    and seal the flips it is about to hold for the announcer.

    Only the flips a message announces are sealed. Each gets ``receipt``:
    ``{key, seal, sealed_at}`` or ``{error}``. The tally and the claims come
    first and never stop the seal: a fault in either is logged by its class.
    With the switch off this does nothing at all.
    """
    if not receipts_on():
        return
    if _is_close(close_ms):
        try:
            await asyncio.to_thread(tally_reading, close_ms, rows, flips)
        except Exception as exc:  # noqa: BLE001 - a tally fault is a day not claimed, never a flip
            logger.warning("v2.1 no-call tally not written: %s", type(exc).__name__)
        try:
            await asyncio.to_thread(claim_days, close_ms)
        except Exception as exc:  # noqa: BLE001 - no claim is asked, and the flips still go
            logger.warning("v2.1 no-call claims not asked for: %s", type(exc).__name__)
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


# ── days without a call ──────────────────────────────────────────────────────


def tally_path() -> Path:
    """Where the tally lives: the bot's own state directory."""
    return state_path("data/v21_receipts.json")


def _is_close(close_ms: Any) -> bool:
    return (isinstance(close_ms, int) and not isinstance(close_ms, bool) and close_ms > 0
            and close_ms % recipe.CHECK_MS == 0)


def day_of_close(close_ms: int) -> str:
    """The UTC day a 15m close belongs to: the day its candle opened, so the
    close at 00:00 ends the day before (the website's ``dayOfClose``)."""
    return datetime.fromtimestamp((close_ms - recipe.CHECK_MS) / 1000, UTC).strftime("%Y-%m-%d")


def close_index(close_ms: int) -> int:
    """Where a close falls in its day: 0 for 00:15, 95 for the 00:00 that ends it."""
    return (close_ms - recipe.CHECK_MS) % DAY_MS // recipe.CHECK_MS


def end_of_day_ms(day: str) -> int:
    """The instant ``day`` ends: its last close."""
    start = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=UTC)
    return int(start.timestamp() * 1000) + DAY_MS


def _day_before(day: str) -> str:
    return (datetime.strptime(day, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")


def sides_print(rows: Iterable[Mapping]) -> str | None:
    """The side the flip record holds, after one reading, for every market a
    message announces, as one short fingerprint. None when any of them was
    not read, or holds no side: that close was not read in full."""
    sides: dict[str, str] = {}
    for row in rows:
        if row.get("tier") != recipe.TIER_CRYPTO:
            continue
        side = row.get("acted_side")
        if row.get("state") != STATE_READ or side not in (recipe.LONG, recipe.SHORT):
            return None
        sides[str(row.get("symbol"))] = side
    if not sides:
        return None
    text = json.dumps(sorted(sides.items()), separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _is_count(x: Any) -> bool:
    return isinstance(x, int) and not isinstance(x, bool) and x >= 0


def _tally_fault(data: Any) -> str:
    """Why a parsed file is not the tally; "" when it is. Every day holds its
    closes, its flips and its claim, so a reader never supplies a default."""
    version = data.get("v")
    if version is not None and version != TALLY_VERSION:
        return "unknown tally version"
    days = data.get("days")
    if days is None:
        return ""
    if not isinstance(days, dict):
        return "days is not a map"
    for entry in days.values():
        if not isinstance(entry, dict) or set(entry) != {"closes", "flips", "claim"}:
            return "a day is not a tally"
        closes, claim = entry["closes"], entry["claim"]
        if not isinstance(closes, dict) or not all(isinstance(v, str) for v in closes.values()):
            return "a day's closes are not prints"
        if not _is_count(entry["flips"]) or not (claim is None or isinstance(claim, dict)):
            return "a day is not a tally"
    return ""


def tally_reading(close_ms: int, rows: Sequence[Mapping], flips: Sequence[Mapping], *,
                  path: Path | None = None) -> bool:
    """Put one reading on the tally and return whether the file was written.

    A close read in full gets the print of its sides; a second reading of
    the same close on other sides marks it ``mixed``, and a reading that was
    not in full changes nothing that one in full recorded. Every flip a
    message announces is counted on its day. Days older than ``TALLY_DAYS``
    are dropped. A file that will not read raises ``StoreUnreadable`` and is
    never written over; a write that did not land raises ``OSError``.
    """
    day, index = day_of_close(close_ms), str(close_index(close_ms))
    seen = sides_print(rows)
    announced = sum(1 for flip in flips if is_announced(flip))
    oldest = day_of_close(close_ms - (TALLY_DAYS - 1) * DAY_MS)

    def change(data: dict) -> bool:
        changed = data.get("v") != TALLY_VERSION
        data["v"] = TALLY_VERSION
        days = data.setdefault("days", {})
        for old in [d for d in days if d < oldest]:
            del days[old]
            changed = True
        if seen is None and announced == 0:
            return changed
        entry = days.setdefault(day, {"closes": {}, "flips": 0, "claim": None})
        entry["flips"] += announced
        if seen is not None:
            before = entry["closes"].get(index)
            entry["closes"][index] = seen if before in (None, seen) else MIXED
        return True

    with _tally_lock:
        _data, written = update_json_store(path or tally_path(), change, check=_tally_fault)
    return written


def day_verdict(days: Mapping[str, Any], day: str, close_ms: int) -> str | None:
    """Why ``day`` is not claimed at the reading of ``close_ms``; None when it is.

    ``too_early`` and ``late``: outside the window the website opens.
    ``not_read``: nothing on the tally. ``settled``: the website answered for
    good. ``calls``: a flip was announced. ``incomplete``: a close was not read
    in full. ``no_close_before``: the close before the day was not, so its
    first close has nothing to be compared with. ``sides_changed``: a side on
    the record changed during the day with no flip on the tally for it.
    """
    since_end = close_ms - end_of_day_ms(day)
    if since_end < CLAIM_AFTER_MS:
        return "too_early"
    if since_end >= CLAIM_UNTIL_MS:
        return "late"
    entry = days.get(day)
    if entry is None:
        return "not_read"
    if entry["claim"] is not None:
        return "settled"
    if entry["flips"] > 0:
        return "calls"
    prints = [entry["closes"].get(str(i)) for i in range(CLOSES_PER_DAY)]
    if None in prints:
        return "incomplete"
    before = days.get(_day_before(day))
    last_before = None if before is None else before["closes"].get(str(CLOSES_PER_DAY - 1))
    if last_before is None:
        return "no_close_before"
    if MIXED in prints or len({*prints, last_before}) != 1:
        return "sides_changed"
    return None


def no_call_request(day: str) -> dict:
    """What the website seals a day without a call from."""
    return {"day": day, "closes_read": CLOSES_PER_DAY}


def claim_days(close_ms: int, *, path: Path | None = None) -> list[threading.Thread]:
    """Ask the website to seal each day the tally says had no call, each on a
    thread of its own, and return the threads.

    The reading of a day's first close in its window logs why a day that is
    not asked for was not. A tally that will not read raises
    ``StoreUnreadable``: nothing is asked from it.
    """
    with _tally_lock:
        data = load_json_store(path or tally_path(), check=_tally_fault)
    days = data.get("days") or {}
    opening = day_of_close(close_ms - CLAIM_AFTER_MS)
    if close_ms - CLAIM_AFTER_MS == end_of_day_ms(opening):
        why = day_verdict(days, opening, close_ms)
        if why is not None and why != "settled":
            logger.info("v2.1 no-call for %s not claimed: %s", opening, why)
    threads: list[threading.Thread] = []
    for day in sorted(days):
        if day_verdict(days, day, close_ms) is not None:
            continue
        thread = threading.Thread(target=_claim, args=(day, path), name=f"v21-no-call-{day}", daemon=True)
        thread.start()
        threads.append(thread)
    return threads


def claim_outcome(day: str, answer: website_sync.SyncAnswer) -> dict | None:
    """What one answer settles for ``day``: ``{state: sealed, key, seal,
    sealed_at}``, ``{state: refused, why}`` (``day_has_calls``, ``late``, or
    ``bad_request`` for a request the website read as wrong), or None when
    nothing is settled and the day is asked for again at the next reading."""
    if answer.status == 400:
        return {"state": "refused", "why": "bad_request"}
    if not answer.ok:
        return None
    claim = answer.body.get("claim") if answer.body else None
    if not isinstance(claim, Mapping) or claim.get("day") != day:
        return None
    error = claim.get("error")
    if error in ("day_has_calls", "late"):
        return {"state": "refused", "why": error}
    seal = claim.get("seal")
    if (error is None and isinstance(seal, str) and _SEAL_HEX.fullmatch(seal)
            and claim.get("key") == "nocall:" + day and isinstance(claim.get("sealed_at"), str)):
        return {"state": "sealed", "key": claim["key"], "seal": seal, "sealed_at": claim["sealed_at"]}
    return None


def _unsettled(answer: website_sync.SyncAnswer) -> str:
    """Why an answer settled nothing, in a word for the log."""
    if answer.ok:
        claim = answer.body.get("claim") if answer.body else None
        error = claim.get("error") if isinstance(claim, Mapping) else None
        return error if isinstance(error, str) else "unreadable answer"
    return str(answer.status) if answer.status is not None else str(answer.fault)


def _record_claim(day: str, outcome: dict, *, path: Path | None = None) -> bool:
    """Put the website's answer on the day: once, and only on a day still kept."""
    def change(data: dict) -> bool:
        entry = (data.get("days") or {}).get(day)
        if entry is None or entry["claim"] is not None:
            return False
        entry["claim"] = outcome
        return True

    with _tally_lock:
        _data, written = update_json_store(path or tally_path(), change, check=_tally_fault)
    return written


def _claim(day: str, path: Path | None) -> None:
    # The website keeps one receipt per day, so a claim asked twice (a retry
    # through a cold start, a second reading while this one waits) is sealed once.
    try:
        answer = website_sync.post_answer_through_cold_start(NO_CALL_PATH, no_call_request(day))
        outcome = claim_outcome(day, answer)
        if outcome is None:
            logger.info("v2.1 no-call for %s not settled (%s); asked again at the next reading",
                        day, _unsettled(answer))
            return
        _record_claim(day, outcome, path=path)
        if outcome["state"] == "sealed":
            logger.info("v2.1 no-call for %s sealed: %s", day, outcome["seal"][:SHORT_SEAL])
        else:
            logger.warning("v2.1 no-call for %s refused: %s", day, outcome["why"])
    except Exception as exc:  # noqa: BLE001 - a thread's fault is logged by its class, never lost
        logger.warning("v2.1 no-call claim for %s failed: %s", day, type(exc).__name__)
