"""The LIVE CONTEXT block chat is handed while `LLM_CHAT_LIVE_CONTEXT` is on.

A bounded, read-only snapshot the app supplies to the chat model, so it can
describe the v2.1 board instead of guessing at it. Off by default; off, this
module answers "" and the prompt is what it was.

What the block may hold, and nothing else:

* the v2.1 board held by the feed (`bot/core/v21/feed.py::held_snapshot`):
  when it is as of, until when it is current, and per market the side, the
  4h trend, the entry rule and when the entry window closes. Market facts,
  so the public preview gets them too;
* for the operator only, the ROE ladder state (rung, locked ROE, current
  stop) from a state file another process exports, named by
  `LLM_CHAT_ROE_LADDER_FILE`. This module only reads it;
* for a signed-in caller, their own Claw Guard receipt when the caller of
  `_llm_chat` hands one in: kind, verdict, codes, sequence number and the
  first characters of its hash.

No key, no order id, no balance and nobody else's data is read here, and
every value is rebuilt from an allowlist of shapes; a value that is not the
shape expected is written as unreadable, never passed through.

A snapshot that is missing, stale or unreadable is SAID to be so in the
block and its rows are left out: the model is told what is not known, so it
does not fill the gap.
"""

from __future__ import annotations

import math
import os
import re
from typing import Any, Mapping, Optional, TypeGuard

from bot.claw_guard.verdicts import ALLOW_TEXT, BLOCK_PREFIX, CONFIRM_PREFIX
from bot.core.v21 import recipe
from bot.core.v21.cards import clock_text, day_clock_text, trend_word
from bot.core.v21.feed import feed_started, held_snapshot
from bot.core.v21.snapshot import (
    ENTRY_RULE_AGE_UNKNOWN,
    ENTRY_RULE_NON_CRYPTO,
    ENTRY_RULE_WINDOW,
    FRESH_FOR_MS,
    STATE_READ,
    is_current_at,
)
from bot.llm.flags import CHAT_LIVE_CONTEXT, flag_on
from bot.utils.json_store import FRESH, READ, read_json_store

#: The whole block, its leading blank line included, is never longer.
MAX_CHARS = 1200

HEADER = "LIVE CONTEXT (read-only snapshot supplied by the app)"

#: What the model may do with the block. The three verdict forms are Claw
#: Guard's own (`bot/claw_guard/verdicts.py`), quoted from there.
RULES = (
    "Describe only what is in this block. Never give a trade call, a "
    "recommendation or a prediction. For a Claw Guard verdict use only "
    f'"{ALLOW_TEXT}", "{CONFIRM_PREFIX}..." and "{BLOCK_PREFIX}...". '
    "If the block says something is missing, stale or unreadable, say that; "
    "do not guess.")

#: The environment variable naming the exported ROE ladder state file.
ROE_LADDER_FILE_ENV = "LLM_CHAT_ROE_LADDER_FILE"
#: A ladder file larger than this is not this file.
ROE_LADDER_MAX_BYTES = 64 * 1024
#: Ladder positions drawn before the rest are counted instead.
ROE_LADDER_ROWS = 4
_LADDER = "ROE ladder (v2.1.14, yours)"

_ENTRY_WORD = {
    ENTRY_RULE_WINDOW: "window",
    ENTRY_RULE_AGE_UNKNOWN: "age_unknown",
    ENTRY_RULE_NON_CRYPTO: "close_only",
}
_BOARD_LEGEND = "market side trend(4h) entry_rule entry_open_until"

_BASE_RE = re.compile(r"[A-Za-z0-9]{1,12}")
_KIND_RE = re.compile(r"[A-Za-z0-9_.:-]{1,32}")
_CODE_RE = re.compile(r"[A-Za-z0-9_.-]{1,40}")
_HEX_RE = re.compile(r"(?:0x)?([0-9a-fA-F]{12,128})")
#: Characters of a receipt's hash that are shown. Enough to match one
#: receipt against another by eye; not the hash.
HASH_PREFIX_CHARS = 12
#: Codes of a receipt that are drawn.
RECEIPT_CODES = 4


def _is_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _number(value: Any) -> Optional[float]:
    """A finite number, or None for anything that is not one."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        out = float(value)
    elif isinstance(value, str):
        try:
            out = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    return out if math.isfinite(out) else None


def _base(value: Any) -> str:
    """A market's base asset (``BTC`` from ``BTC``, ``BTCUSDT`` or
    ``BTC/USDT:USDT``), or ``?`` for anything that is not one."""
    if not isinstance(value, str):
        return "?"
    text = value.strip().upper().split("/")[0].split(":")[0]
    if text.endswith("USDT") and len(text) > 4:
        text = text[:-4]
    return text if _BASE_RE.fullmatch(text) else "?"


# ── the v2.1 board ──────────────────────────────────────────────────────────

def _board_row(row: Mapping) -> str:
    side = row.get("side")
    side_word = side if side in (recipe.LONG, recipe.SHORT) else "unread"
    rule_key = row.get("entry_rule")
    rule = _ENTRY_WORD.get(rule_key, "unknown") if isinstance(rule_key, str) else "unknown"
    until = row.get("entry_open_until_ms")
    until_word = clock_text(until).replace(" UTC", "") if _is_int(until) else "-"
    return f"{_base(row.get('base'))} {side_word} {trend_word(row)} {rule} {until_word}"


def _board(engine: Any, now_ms: int) -> tuple[str, list[str], str]:
    """(headline, market rows, the not-read line). Rows are empty whenever the
    board is not a current reading."""
    snapshot = held_snapshot(engine)
    if snapshot is None:
        why = ("The feed has started and has made no reading yet."
               if feed_started(engine) else
               "No board feed is running in this process.")
        return (f"v2.1 board: MISSING. {why} Say the board is not available; "
                "do not describe any market from it."), [], ""
    as_of = snapshot.get("as_of_ms") if isinstance(snapshot, Mapping) else None
    until = snapshot.get("fresh_until_ms") if isinstance(snapshot, Mapping) else None
    rows = snapshot.get("rows") if isinstance(snapshot, Mapping) else None
    if not (_is_int(as_of) and _is_int(until) and isinstance(rows, list)):
        return ("v2.1 board: UNREADABLE. Say the board could not be read; "
                "do not describe any market from it."), [], ""
    if not is_current_at(snapshot, now_ms):
        return (f"v2.1 board: STALE. Its last reading is as of "
                f"{day_clock_text(as_of)} and stopped being current at "
                f"{day_clock_text(until)}; its rows are not shown. Say the "
                "board is stale; do not describe any market from it."), [], ""
    read = [r for r in rows if isinstance(r, Mapping) and r.get("state") == STATE_READ]
    unread = [_base(r.get("base")) if isinstance(r, Mapping) else "?"
              for r in rows if not (isinstance(r, Mapping) and r.get("state") == STATE_READ)]
    head = (f"v2.1 board: as of {day_clock_text(as_of)}, current until "
            f"{clock_text(until)}. {len(read)} of {len(rows)} markets read. "
            "Times are UTC.")
    not_read = ""
    if unread:
        shown = unread[:6]
        more = len(unread) - len(shown)
        not_read = ("Not read: " + ", ".join(shown)
                    + (f" (+{more} more)" if more else "") + ".")
    return head, [_board_row(r) for r in read], not_read


# ── the operator's ROE ladder ───────────────────────────────────────────────

def _ladder_position(entry: Any) -> Optional[str]:
    if not isinstance(entry, Mapping):
        return None
    base = _base(entry.get("symbol"))
    if base == "?":
        return None
    rung = entry.get("rung")
    locked = _number(entry.get("locked_roe_pct"))
    stop = _number(entry.get("stop"))
    return (f"{base} rung {rung if _is_int(rung) and rung >= 0 else 'unreadable'}, "
            f"locked ROE {f'{locked:.10g}%' if locked is not None else 'unreadable'}, "
            f"stop {f'{stop:.10g}' if stop is not None else 'unreadable'}")


def roe_ladder_lines(path: str, now_ms: int) -> list[str]:
    """The operator's ROE ladder section, from the exported state file.

    The file is another process's export and is only read. Expected: an
    object with ``as_of_ms`` (int), optionally ``fresh_until_ms`` (int; when
    absent the state is current for the board's own lifetime after
    ``as_of_ms``), and ``positions``: a list of objects with ``symbol``,
    ``rung`` (int), ``locked_roe_pct`` and ``stop`` (numbers). Any other key
    is ignored: an order id or a balance in the file never reaches the block.
    """
    try:
        if os.path.getsize(path) > ROE_LADDER_MAX_BYTES:
            return [f"{_LADDER}: UNREADABLE (TooLarge). Say so; do not guess it."]
    except OSError:
        pass  # a missing file is answered by the read below
    got = read_json_store(path, shape=dict)
    if got.state == FRESH:
        return [f"{_LADDER}: MISSING. No exported state was found. "
                "Say so; do not guess it."]
    if got.state != READ:
        detail = got.detail if re.fullmatch(r"[A-Za-z_]{1,40}", got.detail or "") else "Error"
        return [f"{_LADDER}: UNREADABLE ({detail}). Say so; do not guess it."]
    data = got.data
    as_of, positions = data.get("as_of_ms"), data.get("positions")
    if not _is_int(as_of) or not isinstance(positions, list):
        return [f"{_LADDER}: UNREADABLE (Shape). Say so; do not guess it."]
    until = data.get("fresh_until_ms")
    if not _is_int(until):
        until = as_of + FRESH_FOR_MS
    if now_ms > until:
        return [f"{_LADDER}: STALE. Its last export is as of "
                f"{day_clock_text(as_of)}; it is not shown. Say it is stale; "
                "do not guess it."]
    drawn = [line for line in map(_ladder_position, positions) if line is not None]
    unreadable = len(positions) - len(drawn)
    out = [f"{_LADDER}: as of {day_clock_text(as_of)}. "
           + ("No position on the ladder." if not positions else
              f"{len(positions)} position{'s' if len(positions) != 1 else ''}.")]
    out.extend(drawn[:ROE_LADDER_ROWS])
    if len(drawn) > ROE_LADDER_ROWS:
        out.append(f"(+{len(drawn) - ROE_LADDER_ROWS} more not shown)")
    if unreadable:
        out.append(f"({unreadable} unreadable, not shown)")
    return out


# ── the caller's own Claw Guard receipt ─────────────────────────────────────

def guard_receipt_line(receipt: Any) -> str:
    """One line for the caller's own receipt, or "" when none was handed in.

    Five fields are read and nothing else is: ``kind``, ``verdict``,
    ``codes``, ``seq`` and ``hash``. The verdict is written in Claw Guard's
    own sentence forms, with the codes as its reason.
    """
    if receipt is None:
        return ""
    head = "Claw Guard receipt (yours)"
    if not isinstance(receipt, Mapping):
        return f"{head}: UNREADABLE. Say so; do not guess it."
    kind = receipt.get("kind")
    kind_word = kind if isinstance(kind, str) and _KIND_RE.fullmatch(kind) else "unreadable"
    raw_codes = receipt.get("codes")
    codes = [c for c in (raw_codes if isinstance(raw_codes, (list, tuple)) else [])
             if isinstance(c, str) and _CODE_RE.fullmatch(c)]
    reason = ", ".join(codes[:RECEIPT_CODES]) or "codes not on the receipt"
    if len(codes) > RECEIPT_CODES:
        reason += f" (+{len(codes) - RECEIPT_CODES} more)"
    verdict = str(receipt.get("verdict") or "").strip().upper()
    if verdict == "ALLOW":
        verdict_text = ALLOW_TEXT
    elif verdict == "CONFIRM":
        verdict_text = CONFIRM_PREFIX + reason
    elif verdict == "BLOCK":
        verdict_text = BLOCK_PREFIX + reason
    else:
        verdict_text = "verdict unreadable"
    seq = receipt.get("seq")
    seq_word = str(seq) if _is_int(seq) and seq >= 0 else "unreadable"
    digest = receipt.get("hash")
    match = _HEX_RE.fullmatch(digest.strip()) if isinstance(digest, str) else None
    hash_word = match.group(1)[:HASH_PREFIX_CHARS].lower() if match else "unreadable"
    return (f"{head}: kind {kind_word}; {verdict_text}; seq {seq_word}; "
            f"hash prefix {hash_word}.")


# ── the block ───────────────────────────────────────────────────────────────

def live_context_block(engine: Any, *, now_ms: int, public: bool, operator: bool,
                       guard_receipt: Any = None,
                       env: Optional[Mapping[str, str]] = None) -> str:
    """The block to append to chat's system prompt, or "" with the switch off.

    ``public`` is the anonymous preview: it gets the board and nothing else.
    ``operator`` is the admin on their own surface: the only caller the ROE
    ladder is read for. ``guard_receipt`` is the caller's OWN receipt, handed
    in by whoever holds it; this module never looks one up, so it cannot
    hand one person another's.
    """
    source = os.environ if env is None else env
    if not flag_on(CHAT_LIVE_CONTEXT, source):
        return ""
    head, rows, not_read = _board(engine, now_ms)
    tail: list[str] = []
    ladder_path = str(source.get(ROE_LADDER_FILE_ENV, "") or "").strip()
    if operator and not public and ladder_path:
        tail.extend(roe_ladder_lines(ladder_path, now_ms))
    if not public:
        line = guard_receipt_line(guard_receipt)
        if line:
            tail.append(line)

    lines = [HEADER, RULES, head]
    if rows:
        lines.append(_BOARD_LEGEND)
    if not_read:
        tail.insert(0, not_read)

    def _size(parts: list[str]) -> int:
        return 2 + sum(len(p) + 1 for p in parts) - 1

    # The sections after the board are short and bounded by construction; the
    # market rows take what is left, and the ones that do not fit are counted.
    shown: list[str] = []
    for index, row in enumerate(rows):
        left = len(rows) - index - 1
        marker = [f"(+{left} more markets not shown)"] if left else []
        if _size(lines + shown + [row] + marker + tail) > MAX_CHARS:
            break
        shown.append(row)
    hidden = len(rows) - len(shown)
    body = lines + shown + ([f"(+{hidden} more markets not shown)"] if hidden else []) + tail
    # A tail too long for the block gives way a line at a time, and says so.
    dropped = 0
    while _size(body + (["(more not shown)"] if dropped else [])) > MAX_CHARS and len(body) > 3:
        body.pop()
        dropped += 1
    if dropped:
        body.append("(more not shown)")
    return "\n\n" + "\n".join(body)
