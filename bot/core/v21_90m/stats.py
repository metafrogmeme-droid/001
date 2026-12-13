"""The shadow record: what the 90m strategy did, from a file, or "pending".

No figure about how the strategy did is written in this repository. Dev
delivers ``${RUNECLAW_STATE_DIR:-data}/v21_90m/stats.json``; this module
reads it, holds it to the contract below, and decides what may be shown.
Nothing here writes the file.

The contract (``schema_version`` 1)::

    {"schema_version": 1, "as_of": "<ISO time with zone>", "sleeve": "<text>",
     "differences_from_live": ["<text>", ...],
     "windows": [{"id", "label", "from", "to", "basis", "closed_trades",
                  "profit_factor", "net_return_pct", "max_drawdown_pct",
                  "verdict", "source"}, ...]}

``basis`` is ``mark_to_market`` or ``realized``; ``max_drawdown_pct`` and
``verdict`` may be null. Keys starting with ``_`` are notes and are ignored.
Anything else is refused, whole: an unknown schema, an ``as_of`` in the
future, fewer than two windows or more than six, a window without dates or a
source, a count that is not a whole number at or above zero, a figure that is
not finite, a key the contract does not name, free text with a forbidden
word or a money amount.

Four answers, and three of them carry no number:

* ``pending``: there is no file (or an empty one). Never a zero.
* ``unreadable``: a file is there and will not read, or breaks the contract.
  Shown as pending, with the reason's code.
* ``stale``: the record is more than seven days old.
* ``read``: every window, and :data:`shown` names two to put side by side:
  the gate window (the one with a verdict) and the most recent other one.
  Without a verdict, the two most recent. Never the favourable one alone.
"""
from __future__ import annotations

import math
import os
import re
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from bot.utils.json_store import FRESH, READ, read_json_store
from bot.utils.paths import state_path

SCHEMA_VERSION = 1
MIN_WINDOWS = 2
MAX_WINDOWS = 6
STALE_AFTER_MS = 7 * 24 * 3600 * 1000
FUTURE_TOLERANCE_MS = 5 * 60 * 1000
BASES = ("mark_to_market", "realized")

STATUS_PENDING = "pending"
STATUS_UNREADABLE = "unreadable"
STATUS_STALE = "stale"
STATUS_READ = "read"

TOP_KEYS = ("schema_version", "as_of", "sleeve", "differences_from_live", "windows")
WINDOW_KEYS = ("id", "label", "from", "to", "basis", "closed_trades", "profit_factor",
               "net_return_pct", "max_drawdown_pct", "verdict", "source")
#: A window as it crosses the wire: times in milliseconds, figures as text.
WIRE_WINDOW_KEYS = ("id", "label", "from_ms", "to_ms", "basis", "closed_trades", "profit_factor",
                    "net_return_pct", "max_drawdown_pct", "verdict", "source")
RECORD_KEYS = ("status", "reason", "as_of_ms", "sleeve", "differences", "windows", "shown")

_TEXT_LIMITS = {"id": 40, "label": 120, "source": 200, "sleeve": 120, "difference": 160}
_MAX_DIFFERENCES = 6
_ID_SHAPE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_VERDICT_SHAPE = re.compile(r"^[A-Za-z][A-Za-z0-9 _-]{0,23}$")
#: Words no surface of this view may carry, and money amounts.
FORBIDDEN_TEXT = re.compile(
    r"\b(safe|safely|safety|scam|scams)\b|\bai[\s-]+(generated|signal)", re.IGNORECASE)
MONEY_TEXT = re.compile(r"\$\s*\d|\d\s*(usd|usdt|usdc)\b", re.IGNORECASE)
_FOUR_PLACES = Decimal("0.0001")


class StatsRefused(ValueError):
    """The file breaks the contract; ``reason`` is the code a surface may show."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def stats_file() -> Path:
    """Where Dev puts the record: the bot's state directory, else ``data``."""
    named = os.environ.get("RUNECLAW_STATE_DIR", "").strip()
    base = state_path(named) if named else state_path("data")
    return base / "v21_90m" / "stats.json"


def _time_ms(value: Any, reason: str) -> int:
    """An ISO time with a zone, in milliseconds. A date alone or a naive time is refused."""
    if not isinstance(value, str) or "T" not in value:
        raise StatsRefused(reason)
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        at = datetime.fromisoformat(text)
    except ValueError as exc:
        raise StatsRefused(reason) from exc
    if at.tzinfo is None or at.utcoffset() is None:
        raise StatsRefused(reason)
    return int(at.timestamp() * 1000)


def _text(value: Any, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise StatsRefused("text")
    if FORBIDDEN_TEXT.search(value) or MONEY_TEXT.search(value):
        raise StatsRefused("text")
    return value.strip()


def _number(value: Any) -> Decimal | None:
    """A finite JSON number, ``None`` for anything else."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return Decimal(repr(value)) if isinstance(value, float) else Decimal(value)


def _figure_text(value: Decimal) -> str:
    return format(value.quantize(_FOUR_PLACES), "f")


def _window(raw: Any, as_of_ms: int) -> dict:
    if not isinstance(raw, dict) or set(raw) != set(WINDOW_KEYS):
        raise StatsRefused("window_keys")
    wid = raw["id"]
    if not isinstance(wid, str) or len(wid) > _TEXT_LIMITS["id"] or not _ID_SHAPE.match(wid):
        raise StatsRefused("window_id")
    label = _text(raw["label"], _TEXT_LIMITS["label"])
    source = _text(raw["source"], _TEXT_LIMITS["source"])
    start = _time_ms(raw["from"], "window_dates")
    end = _time_ms(raw["to"], "window_dates")
    if start > end or end > as_of_ms:
        raise StatsRefused("window_dates")
    if raw["basis"] not in BASES:
        raise StatsRefused("window_basis")
    trades = raw["closed_trades"]
    if isinstance(trades, bool) or not isinstance(trades, int) or trades < 0:
        raise StatsRefused("closed_trades")
    profit_factor = _number(raw["profit_factor"])
    if profit_factor is None or profit_factor < 0:
        raise StatsRefused("profit_factor")
    net_return = _number(raw["net_return_pct"])
    if net_return is None:
        raise StatsRefused("net_return_pct")
    drawdown: Decimal | None = None
    if raw["max_drawdown_pct"] is not None:
        drawdown = _number(raw["max_drawdown_pct"])
        if drawdown is None or drawdown > 0:
            raise StatsRefused("max_drawdown_pct")
    verdict = raw["verdict"]
    if verdict is not None and (not isinstance(verdict, str) or not _VERDICT_SHAPE.match(verdict)
                                or FORBIDDEN_TEXT.search(verdict)):
        raise StatsRefused("verdict")
    return {
        "id": wid,
        "label": label,
        "from_ms": start,
        "to_ms": end,
        "basis": raw["basis"],
        "closed_trades": trades,
        "profit_factor": _figure_text(profit_factor),
        "net_return_pct": _figure_text(net_return),
        "max_drawdown_pct": None if drawdown is None else _figure_text(drawdown),
        "verdict": verdict,
        "source": source,
    }


def check_stats(doc: Any, now_ms: int) -> dict:
    """The record held to the contract: ``as_of_ms``, ``sleeve``, ``differences``, ``windows``.

    Raises :class:`StatsRefused` with the code of the first rule it breaks.
    """
    if not isinstance(doc, dict):
        raise StatsRefused("shape")
    version = doc.get("schema_version")
    if isinstance(version, bool) or not isinstance(version, int) or version != SCHEMA_VERSION:
        raise StatsRefused("schema_version")
    if {k for k in doc if not k.startswith("_")} != set(TOP_KEYS):
        raise StatsRefused("keys")
    as_of_ms = _time_ms(doc["as_of"], "as_of")
    if as_of_ms > now_ms + FUTURE_TOLERANCE_MS:
        raise StatsRefused("as_of_future")
    sleeve = _text(doc["sleeve"], _TEXT_LIMITS["sleeve"])
    differences = doc["differences_from_live"]
    if not isinstance(differences, list) or len(differences) > _MAX_DIFFERENCES:
        raise StatsRefused("differences")
    notes = [_text(item, _TEXT_LIMITS["difference"]) for item in differences]
    raw_windows = doc["windows"]
    if not isinstance(raw_windows, list) or not MIN_WINDOWS <= len(raw_windows) <= MAX_WINDOWS:
        raise StatsRefused("windows_count")
    windows = [_window(raw, as_of_ms) for raw in raw_windows]
    if len({w["id"] for w in windows}) != len(windows):
        raise StatsRefused("window_id")
    return {"as_of_ms": as_of_ms, "sleeve": sleeve, "differences": notes, "windows": windows}


def shown_windows(windows: list[dict]) -> list[str]:
    """The two windows put side by side: the gate window and the most recent other one.

    The gate window is the most recent one with a verdict. Most recent means
    the latest end, then the latest start. Without a verdict anywhere, the
    two most recent, older first. The pick reads dates and verdicts only, so
    it cannot follow whichever window looks better.
    """
    by_recent = sorted(windows, key=lambda w: (w["to_ms"], w["from_ms"]), reverse=True)
    gate = next((w for w in by_recent if w["verdict"] is not None), None)
    if gate is None:
        return [by_recent[1]["id"], by_recent[0]["id"]]
    recent = next(w for w in by_recent if w["id"] != gate["id"])
    return [gate["id"], recent["id"]]


def _record(status: str, *, reason: str | None = None, as_of_ms: int | None = None,
            sleeve: str | None = None, differences: list[str] | None = None,
            windows: list[dict] | None = None, shown: list[str] | None = None) -> dict:
    return {
        "status": status,
        "reason": reason,
        "as_of_ms": as_of_ms,
        "sleeve": sleeve,
        "differences": differences or [],
        "windows": windows or [],
        "shown": shown or [],
    }


def read_record(now_ms: int, path: Path | None = None) -> dict:
    """The record at ``now_ms``, as one of the four answers. Never raises for the file."""
    store = read_json_store(path if path is not None else stats_file(), shape=dict)
    if store.state == FRESH:
        return _record(STATUS_PENDING)
    if store.state != READ:
        return _record(STATUS_UNREADABLE, reason=store.detail or "unreadable")
    try:
        checked = check_stats(store.data, now_ms)
    except StatsRefused as exc:
        return _record(STATUS_UNREADABLE, reason=exc.reason)
    if now_ms - checked["as_of_ms"] > STALE_AFTER_MS:
        return _record(STATUS_STALE, as_of_ms=checked["as_of_ms"], sleeve=checked["sleeve"])
    return _record(STATUS_READ, as_of_ms=checked["as_of_ms"], sleeve=checked["sleeve"],
                   differences=checked["differences"], windows=checked["windows"],
                   shown=shown_windows(checked["windows"]))
