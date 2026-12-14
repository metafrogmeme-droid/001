"""Telegram alerts for new pattern signals: opt-in per chat, off by default.

A chat turns them on with ``/patterns alerts on``. Every
:data:`POLL_SECONDS` the bot's monitor runs :func:`alert_pass`, which

* sends nothing while ``PATTERN_SIGNALS_ENABLED`` is off, whatever any chat
  chose;
* sends nothing unless the feed reads ``ok`` (present, valid and fresh);
* sends a chat an open signal decided no earlier than one 4h step before the
  chat opted in, once per signal id, at most :data:`DAILY_CAP` a UTC day.

The choices and the record of what was sent live in the bot's own file,
``${RUNECLAW_STATE_DIR:-data}/pattern_alerts.json``, beside the feed and
never inside its ``patterns/`` directory: the feed files are read here and
never written. An unreadable choices file is three-valued, not empty: it
sends nothing and is not overwritten, because writing over it could turn a
chat's "off" back into nothing at all.

PAPER ONLY: an alert is the same card ``/patterns`` draws, with the same two
buttons, and neither places anything.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Tuple

from bot.patterns import feed, flag, view

PREFS_FILE = "pattern_alerts.json"
DAILY_CAP = 5
POLL_SECONDS = 300
#: Signal ids remembered per chat; a feed holds at most feed.MAX_SIGNALS.
REMEMBER = 2 * feed.MAX_SIGNALS

OK, ABSENT, UNREADABLE = "ok", "absent", "unreadable"


def prefs_path(env: Optional[Mapping[str, str]] = None) -> Path:
    """The choices file, beside the feed's directory in the state dir."""
    return feed.store_dir(env).parent / PREFS_FILE


def _empty() -> Dict[str, Any]:
    return {"schema_version": 1, "chats": {}}


def load_prefs(path: Optional[Path] = None) -> Tuple[str, Dict[str, Any]]:
    """(state, doc): ``ok`` with the file's choices, ``absent`` with none
    saved, ``unreadable`` with an empty doc that must not be written back."""
    p = path or prefs_path()
    try:
        raw = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ABSENT, _empty()
    except OSError:
        return UNREADABLE, _empty()
    try:
        doc = json.loads(raw)
    except ValueError:
        return UNREADABLE, _empty()
    if not (isinstance(doc, dict) and isinstance(doc.get("chats"), dict)):
        return UNREADABLE, _empty()
    return OK, doc


def _save(doc: Dict[str, Any], path: Optional[Path] = None) -> bool:
    from bot.utils.atomic_write import atomic_write_json
    p = path or prefs_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(p, doc)
    except (OSError, TypeError, ValueError):
        return False
    return True


def is_on(chat_id: str, path: Optional[Path] = None) -> Optional[bool]:
    """True or False, or None when the choices file cannot be read."""
    state, doc = load_prefs(path)
    if state == UNREADABLE:
        return None
    entry = doc["chats"].get(str(chat_id))
    return bool(isinstance(entry, dict) and entry.get("on") is True)


def set_alerts(chat_id: str, on: bool, *, now_ms: int, path: Optional[Path] = None) -> bool:
    """Save a chat's choice. False when it could not be saved, including
    when the existing file cannot be read (it is left as it is)."""
    state, doc = load_prefs(path)
    if state == UNREADABLE:
        return False
    entry = doc["chats"].get(str(chat_id))
    if not isinstance(entry, dict):
        entry = {"sent": [], "day": "", "sent_today": 0}
    entry["on"] = bool(on)
    if on:
        entry["since_ms"] = int(now_ms)
    doc["chats"][str(chat_id)] = entry
    return _save(doc, path)


def _day(ms: int) -> str:
    return _dt.datetime.fromtimestamp(ms / 1000, tz=_dt.timezone.utc).strftime("%Y-%m-%d")


def _sent_today(entry: Dict[str, Any], today: str) -> int:
    if entry.get("day") != today:
        return 0
    n = entry.get("sent_today")
    return n if isinstance(n, int) and n >= 0 else DAILY_CAP


def due_alerts(signals, chats: Dict[str, Any], *, now_ms: int) -> List[Tuple[str, Dict[str, Any]]]:
    """(chat id, signal) pairs to send now, newest signals first per chat."""
    today = _day(now_ms)
    newest = sorted((s for s in signals if s.get("status") == "open"),
                    key=lambda s: s["decision_close_ts"], reverse=True)
    out: List[Tuple[str, Dict[str, Any]]] = []
    for chat_id, entry in chats.items():
        if not (isinstance(entry, dict) and entry.get("on") is True):
            continue
        since = entry.get("since_ms")
        if not isinstance(since, int):
            continue
        sent = set(entry.get("sent") or [])
        room = DAILY_CAP - _sent_today(entry, today)
        for sig in newest:
            if room <= 0:
                break
            if sig["id"] in sent or sig["decision_close_ts"] < since - feed.H4_MS:
                continue
            out.append((str(chat_id), sig))
            room -= 1
    return out


def record_sent(chats: Dict[str, Any], chat_id: str, signal_id: str, *, now_ms: int) -> None:
    entry = chats[str(chat_id)]
    today = _day(now_ms)
    entry["sent_today"] = _sent_today(entry, today) + 1
    entry["day"] = today
    sent = list(entry.get("sent") or [])
    sent.append(signal_id)
    entry["sent"] = sent[-REMEMBER:]


Sender = Callable[[str, Dict[str, Any]], Awaitable[bool]]


async def alert_pass(send: Sender, *, now_ms: Optional[int] = None,
                     env: Optional[Mapping[str, str]] = None) -> int:
    """One poll: send what is due through ``send(chat_id, card)``, which
    answers True when the chat received it. Returns how many were sent."""
    src = env if env is not None else os.environ
    if not flag.flag_on(src):
        return 0
    now = feed._now_ms() if now_ms is None else now_ms
    store = feed.read_store(feed.store_dir(src).parent, now_ms=now)
    if store.feed.state != feed.OK:
        return 0
    path = prefs_path(src)
    state, doc = load_prefs(path)
    if state != OK:
        return 0
    chats = doc["chats"]
    sent = 0
    for chat_id, sig in due_alerts(store.feed.signals, chats, now_ms=now):
        card = view.card_view(sig, gate_status=store.feed.gate_status,
                              trades=store.results.trades, results_state=store.results.state)
        try:
            delivered = await send(chat_id, card)
        except Exception:  # noqa: BLE001 - a failed send is retried next pass
            delivered = False
        if delivered is True:
            record_sent(chats, chat_id, sig["id"], now_ms=now)
            sent += 1
    if sent:
        _save(doc, path)
    return sent


__all__ = ["DAILY_CAP", "POLL_SECONDS", "alert_pass", "due_alerts", "is_on", "load_prefs",
           "prefs_path", "record_sent", "set_alerts"]
