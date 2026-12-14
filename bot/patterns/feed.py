"""The pattern-signal store: the contract, the validator, and the one read.

The strategy-lab ``chart_ict`` producer writes two files under
``${RUNECLAW_STATE_DIR:-data}/patterns/``, each atomically:

* ``signals.json`` -- the feed: the gate's status, the last closed 4H candle,
  and one entry per signal with its levels and its last closed candles.
* ``results.json`` -- forward paper trades of those signals, and nothing else.

This module only reads them. ``docs/patterns-feed.md`` is the contract in
prose and ``tests/fixtures/patterns/*.schema.json`` its structural half.

THREE OUTCOMES, NOT TWO. A missing file is ``absent`` ("no signals yet", "no
results yet"): nothing has been written, which is a fact and not a failure.
A file that does not meet the contract is ``invalid`` and is refused WHOLE:
the reading carries no signal and no trade, and every surface says the feed
is unreadable and names the rule. A valid feed older than :data:`STALE_AFTER_MS` is ``stale`` and
carries no signal either. A refusal names the rule and the field, never a
value from the file.

What a schema cannot say and this module checks:

* every candle close it reads had closed when the file was written (no
  forming candle), on a 4H boundary in UTC, and none is in the future;
* the stop and the targets are on the right side of the entry, and
  ``targets_r`` are three increasing positives that agree with the prices;
* ids are unique, a direction is one the rulebook defines, the rulebook is v3;
* no key anywhere looks like an order instruction (the feed carries levels to
  draw, never a size, a side to send or a key);
* a paper trade was opened after the forward run began, so a backtest replay
  or a test #77 row cannot be counted as one.
"""
from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from bot.patterns.families import FAMILIES, name_for

SCHEMA_VERSION = 1
SIGNALS_FILE = "signals.json"
RESULTS_FILE = "results.json"

H4_MS = 4 * 3600 * 1000
#: Timeframes the rulebook allows (4h and up). Each closes on a 4H boundary.
TIMEFRAMES: Dict[str, int] = {
    "4h": H4_MS, "8h": 2 * H4_MS, "12h": 3 * H4_MS, "1d": 6 * H4_MS, "1w": 42 * H4_MS,
}
#: A weekly candle opens on Monday 00:00 UTC; 1970-01-01 was a Thursday.
_WEEK_OFFSET_MS = 4 * 24 * 3600 * 1000

#: A valid feed older than this shows "feed stale" and no card.
STALE_AFTER_MS = 9 * 3600 * 1000
#: Clock skew tolerated between the producer and this host for ``generated_at``.
FUTURE_SKEW_MS = 5 * 60 * 1000
#: Forward paper trades only: the run began on this UTC day (2026-12-13).
FORWARD_SINCE_MS = 1797120000000
#: Bytes read at most from one file; a larger file is refused unparsed.
MAX_FILE_BYTES = 8 * 1024 * 1024

MIN_CANDLES = 5
MAX_CANDLES = 40
MAX_SIGNALS = 200
MAX_LINES = 12
MAX_PIVOTS = 16
MAX_TRADES = 100000

#: Pattern rulebook v3 (j 1.5, ZigZag 1.5 x ATR, 4h and up, all flags off).
#: The brief this contract was written from gives the digest's first and last
#: eight hex digits; the rest is not pinned here.
RULES_SHA256_PREFIX = "3e55ae68"
RULES_SHA256_SUFFIX = "0becf748"

DIRECTIONS = ("long", "short")
ENTRY_KINDS = ("breakout", "entry_zone")
SIGNAL_STATUSES = ("open", "closed")
GATE_STATUSES = ("pending", "passed", "failed")
OUTCOMES = ("tp1", "tp2", "tp3", "stop", "time_stop", "expired")
LINE_STYLES = ("solid", "dash")
LINE_TONES = ("cyan", "amber", "muted")
PIVOT_LABELS = frozenset({
    "LS", "HEAD", "RS", "NECKLINE", "LOW 1", "LOW 2", "LOW 3", "HIGH 1", "HIGH 2", "HIGH 3",
    "MIDDLE PEAK", "MIDDLE TROUGH", "FLAT TOP", "FLAT BOTTOM", "POLE", "CUP", "HANDLE", "RIM",
    "MID-RANGE", "W/M KEY LEVEL", "LIQUIDITY GRAB", "H4 CISD", "SWING HIGH", "SWING LOW",
    "H1 FVG · OTE",
})

SIGNALS_KEYS = ("schema_version", "generated_at", "rules_sha256", "gate", "candle_close_ts", "signals")
GATE_KEYS = ("status", "report_ref", "checked_at")
SIGNAL_KEYS = ("id", "pattern", "direction", "symbol", "timeframe", "decision_close_ts", "entry_kind",
               "entry", "stop", "targets", "targets_r", "volume_confirmed", "candles", "lines",
               "pivots", "status")
LINE_KEYS = ("points", "style", "tone")
PIVOT_KEYS = ("ts", "price", "label")
RESULTS_KEYS = ("schema_version", "trades")
TRADE_KEYS = ("signal_id", "pattern", "direction", "symbol", "opened_ts", "closed_ts", "outcome", "net_r")
_CONTRACT_KEYS = frozenset(SIGNALS_KEYS + GATE_KEYS + SIGNAL_KEYS + LINE_KEYS + PIVOT_KEYS
                           + RESULTS_KEYS + TRADE_KEYS)

#: A key that names an order, its size, a venue or a credential. The feed
#: carries levels to draw; any of these anywhere refuses the whole file.
_ORDER_WORDS = re.compile(
    r"order|qty|quantity|size|leverage|margin|execut|place|confirm|side|reduce|"
    r"client_?oid|notional|amount|usd|pnl|api|key|secret|wallet|webhook|url|venue|exchange",
    re.IGNORECASE)
_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
_SYMBOL = re.compile(r"^[A-Z0-9]{2,20}/USDT$")
_SHA = re.compile(r"^[0-9a-f]{64}$")
_REF = re.compile(r"^[A-Za-z0-9_./:#-]{1,200}$")
#: How far ``targets_r`` may sit from |target - entry| / |entry - stop|.
_R_TOLERANCE = 0.05


class FeedRefused(ValueError):
    """The file does not meet the contract. ``code`` names the rule."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


# ── small readers ──────────────────────────────────────────────────────────

def _is_num(x: Any) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _is_int(x: Any) -> bool:
    return isinstance(x, int) and not isinstance(x, bool)


def _pos(x: Any) -> bool:
    return _is_num(x) and x > 0


def _aligned(ts: int, step: int) -> bool:
    if step == TIMEFRAMES["1w"]:
        return (ts - _WEEK_OFFSET_MS) % step == 0
    return ts % step == 0


def _keys_ok(obj: Any, allowed: Iterable[str], where: str) -> Dict[str, Any]:
    if not isinstance(obj, dict):
        raise FeedRefused("not_object", where)
    allowed = tuple(allowed)
    extra = [k for k in obj if k not in allowed]
    if extra:
        raise FeedRefused("unknown_field", where)
    missing = [k for k in allowed if k not in obj]
    if missing:
        raise FeedRefused("missing_field", f"{where}.{missing[0]}")
    return obj


def _scan_order_words(obj: Any, where: str = "file") -> None:
    """Refuse the file if any key, at any depth, names an order instruction.

    The contract's own keys are exempt by name (``volume_confirmed`` says
    whether the breakout bar's volume was high, not that anything was
    confirmed); every other key is read for the words."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if not isinstance(k, str) or (k not in _CONTRACT_KEYS and _ORDER_WORDS.search(k)):
                raise FeedRefused("order_instruction", where)
            _scan_order_words(v, where)
    elif isinstance(obj, list):
        for v in obj:
            _scan_order_words(v, where)


# ── signals.json ───────────────────────────────────────────────────────────

def validate_signals(doc: Any, *, now_ms: int) -> Dict[str, Any]:
    """The feed, checked against the contract. Raises :class:`FeedRefused`.

    Returns ``doc`` itself (never modified) once every rule holds.
    """
    _scan_order_words(doc, "signals")
    checked = _keys_ok(doc, SIGNALS_KEYS, "signals")
    v = doc["schema_version"]
    if not _is_int(v) or v != SCHEMA_VERSION:
        raise FeedRefused("schema_version", "signals.schema_version")
    gen = doc["generated_at"]
    if not _is_int(gen) or gen <= 0:
        raise FeedRefused("generated_at", "signals.generated_at")
    if gen > now_ms + FUTURE_SKEW_MS:
        raise FeedRefused("generated_in_future", "signals.generated_at")
    sha = doc["rules_sha256"]
    if not isinstance(sha, str) or not _SHA.match(sha) \
            or not sha.startswith(RULES_SHA256_PREFIX) or not sha.endswith(RULES_SHA256_SUFFIX):
        raise FeedRefused("rules_mismatch", "signals.rules_sha256")
    _check_gate(doc["gate"], gen)
    close = doc["candle_close_ts"]
    if not _is_int(close) or close <= 0 or close % H4_MS != 0:
        raise FeedRefused("candle_close_not_4h", "signals.candle_close_ts")
    if close > now_ms:
        raise FeedRefused("candle_close_in_future", "signals.candle_close_ts")
    if close > gen:
        raise FeedRefused("candle_close_after_generated", "signals.candle_close_ts")
    signals = doc["signals"]
    if not isinstance(signals, list) or len(signals) > MAX_SIGNALS:
        raise FeedRefused("signals", "signals.signals")
    seen: set = set()
    for i, sig in enumerate(signals):
        _check_signal(sig, f"signals[{i}]", gen=gen, candle_close=close, now_ms=now_ms)
        if sig["id"] in seen:
            raise FeedRefused("duplicate_id", f"signals[{i}].id")
        seen.add(sig["id"])
    return checked


def _check_gate(gate: Any, gen: int) -> None:
    _keys_ok(gate, GATE_KEYS, "gate")
    if gate["status"] not in GATE_STATUSES:
        raise FeedRefused("gate", "gate.status")
    ref = gate["report_ref"]
    if ref is not None and (not isinstance(ref, str) or not _REF.match(ref)):
        raise FeedRefused("gate", "gate.report_ref")
    at = gate["checked_at"]
    if at is not None and (not _is_int(at) or at <= 0 or at > gen):
        raise FeedRefused("gate", "gate.checked_at")


def _check_signal(sig: Any, where: str, *, gen: int, candle_close: int, now_ms: int) -> None:
    _keys_ok(sig, SIGNAL_KEYS, where)
    if not isinstance(sig["id"], str) or not _ID.match(sig["id"]):
        raise FeedRefused("id", f"{where}.id")
    pattern, direction = sig["pattern"], sig["direction"]
    if pattern not in FAMILIES:
        raise FeedRefused("unknown_pattern", f"{where}.pattern")
    if direction not in DIRECTIONS:
        raise FeedRefused("direction", f"{where}.direction")
    if name_for(pattern, direction) is None:
        raise FeedRefused("direction_not_in_rulebook", f"{where}.direction")
    if not isinstance(sig["symbol"], str) or not _SYMBOL.match(sig["symbol"]):
        raise FeedRefused("symbol", f"{where}.symbol")
    tf = sig["timeframe"]
    if not isinstance(tf, str) or tf not in TIMEFRAMES:
        raise FeedRefused("timeframe", f"{where}.timeframe")
    step = TIMEFRAMES[tf]
    decision = sig["decision_close_ts"]
    if not _is_int(decision) or decision <= 0 or decision % H4_MS != 0:
        raise FeedRefused("decision_close_not_4h", f"{where}.decision_close_ts")
    if not _aligned(decision, step):
        raise FeedRefused("decision_close_not_timeframe", f"{where}.decision_close_ts")
    if decision > now_ms:
        raise FeedRefused("decision_close_in_future", f"{where}.decision_close_ts")
    if decision > gen:
        raise FeedRefused("decision_close_after_generated", f"{where}.decision_close_ts")
    if decision > candle_close:
        raise FeedRefused("decision_close_after_candle_close", f"{where}.decision_close_ts")
    if sig["entry_kind"] not in ENTRY_KINDS:
        raise FeedRefused("entry_kind", f"{where}.entry_kind")
    if sig["status"] not in SIGNAL_STATUSES:
        raise FeedRefused("status", f"{where}.status")
    if not isinstance(sig["volume_confirmed"], bool):
        raise FeedRefused("volume_confirmed", f"{where}.volume_confirmed")
    _check_levels(sig, where)
    first_ts, last_ts = _check_candles(sig["candles"], where, step=step, gen=gen, decision=decision)
    _check_lines(sig["lines"], where, first_ts=first_ts, last_close=last_ts + step)
    _check_pivots(sig["pivots"], where, candle_ts={row[0] for row in sig["candles"]})


def _check_levels(sig: Dict[str, Any], where: str) -> None:
    entry, stop, targets, targets_r = sig["entry"], sig["stop"], sig["targets"], sig["targets_r"]
    if not (isinstance(targets_r, list) and len(targets_r) == 3 and all(_pos(r) for r in targets_r)
            and targets_r[0] < targets_r[1] < targets_r[2]):
        raise FeedRefused("targets_r", f"{where}.targets_r")
    if not (_pos(entry) and _pos(stop) and isinstance(targets, list) and len(targets) == 3
            and all(_pos(t) for t in targets)):
        raise FeedRefused("levels", f"{where}.entry")
    if sig["direction"] == "long":
        right = stop < entry < targets[0] < targets[1] < targets[2]
    else:
        right = stop > entry > targets[0] > targets[1] > targets[2]
    if not right:
        raise FeedRefused("wrong_side", f"{where}.stop")
    unit = abs(entry - stop)
    for t, r in zip(targets, targets_r):
        if abs(abs(t - entry) / unit - r) > _R_TOLERANCE:
            raise FeedRefused("targets_r_mismatch", f"{where}.targets_r")


def _check_candles(rows: Any, where: str, *, step: int, gen: int, decision: int) -> Tuple[int, int]:
    if not isinstance(rows, list) or not (MIN_CANDLES <= len(rows) <= MAX_CANDLES):
        raise FeedRefused("candle_count", f"{where}.candles")
    prev: Optional[int] = None
    for j, row in enumerate(rows):
        at = f"{where}.candles[{j}]"
        if not (isinstance(row, list) and len(row) == 6 and _is_int(row[0])
                and all(_is_num(x) for x in row[1:])):
            raise FeedRefused("bad_candle", at)
        ts, o, h, lo, c, vol = row
        if not (lo > 0 and lo <= min(o, c) and max(o, c) <= h and vol >= 0):
            raise FeedRefused("bad_candle", at)
        if not _aligned(ts, step) or (prev is not None and ts <= prev):
            raise FeedRefused("bad_candle", at)
        if ts + step > gen:
            raise FeedRefused("forming_candle", at)
        if ts + step > decision:
            raise FeedRefused("candle_after_decision", at)
        prev = ts
    if rows[-1][0] + step != decision:
        raise FeedRefused("decision_candle_missing", f"{where}.candles")
    return rows[0][0], rows[-1][0]


def _check_lines(lines: Any, where: str, *, first_ts: int, last_close: int) -> None:
    if not isinstance(lines, list) or len(lines) > MAX_LINES:
        raise FeedRefused("bad_line", f"{where}.lines")
    for k, line in enumerate(lines):
        at = f"{where}.lines[{k}]"
        _keys_ok(line, LINE_KEYS, at)
        pts = line["points"]
        ok = (isinstance(pts, list) and len(pts) == 2
              and all(isinstance(p, list) and len(p) == 2 and _is_int(p[0]) and _pos(p[1]) for p in pts))
        if not ok or line["style"] not in LINE_STYLES or line["tone"] not in LINE_TONES:
            raise FeedRefused("bad_line", at)
        if any(not (first_ts <= p[0] <= last_close) for p in pts):
            raise FeedRefused("bad_line", at)


def _check_pivots(pivots: Any, where: str, *, candle_ts: set) -> None:
    if not isinstance(pivots, list) or len(pivots) > MAX_PIVOTS:
        raise FeedRefused("bad_pivot", f"{where}.pivots")
    for k, piv in enumerate(pivots):
        at = f"{where}.pivots[{k}]"
        _keys_ok(piv, PIVOT_KEYS, at)
        if not (_is_int(piv["ts"]) and piv["ts"] in candle_ts and _pos(piv["price"])
                and piv["label"] in PIVOT_LABELS):
            raise FeedRefused("bad_pivot", at)


# ── results.json ───────────────────────────────────────────────────────────

def validate_results(doc: Any, *, now_ms: int) -> List[Dict[str, Any]]:
    """The forward paper trades, checked. Raises :class:`FeedRefused`."""
    _scan_order_words(doc, "results")
    _keys_ok(doc, RESULTS_KEYS, "results")
    v = doc["schema_version"]
    if not _is_int(v) or v != SCHEMA_VERSION:
        raise FeedRefused("schema_version", "results.schema_version")
    trades = doc["trades"]
    if not isinstance(trades, list) or len(trades) > MAX_TRADES:
        raise FeedRefused("trades", "results.trades")
    seen: set = set()
    for i, t in enumerate(trades):
        at = f"trades[{i}]"
        _keys_ok(t, TRADE_KEYS, at)
        if not isinstance(t["signal_id"], str) or not _ID.match(t["signal_id"]):
            raise FeedRefused("id", f"{at}.signal_id")
        if t["pattern"] not in FAMILIES:
            raise FeedRefused("unknown_pattern", f"{at}.pattern")
        if t["direction"] not in DIRECTIONS or name_for(t["pattern"], t["direction"]) is None:
            raise FeedRefused("direction_not_in_rulebook", f"{at}.direction")
        if not isinstance(t["symbol"], str) or not _SYMBOL.match(t["symbol"]):
            raise FeedRefused("symbol", f"{at}.symbol")
        if t["outcome"] not in OUTCOMES:
            raise FeedRefused("outcome", f"{at}.outcome")
        if not _is_num(t["net_r"]):
            raise FeedRefused("net_r", f"{at}.net_r")
        opened, closed = t["opened_ts"], t["closed_ts"]
        if not (_is_int(opened) and _is_int(closed)):
            raise FeedRefused("trade_times", f"{at}.opened_ts")
        if opened < FORWARD_SINCE_MS:
            raise FeedRefused("not_forward", f"{at}.opened_ts")
        if closed < opened or closed > now_ms:
            raise FeedRefused("trade_times", f"{at}.closed_ts")
        if t["signal_id"] in seen:
            raise FeedRefused("duplicate_trade", f"{at}.signal_id")
        seen.add(t["signal_id"])
    return trades


# ── the one read ───────────────────────────────────────────────────────────

ABSENT, OK, STALE, INVALID = "absent", "ok", "stale", "invalid"


@dataclass(frozen=True)
class FeedReading:
    """``state`` is ok | absent | stale | invalid. ``signals`` is empty unless ok."""
    state: str
    reason: Optional[str] = None
    detail: str = ""
    signals: Tuple[Dict[str, Any], ...] = ()
    gate_status: Optional[str] = None
    generated_at: Optional[int] = None
    candle_close_ts: Optional[int] = None


@dataclass(frozen=True)
class ResultsReading:
    """``state`` is ok | absent | invalid. ``trades`` is empty unless ok."""
    state: str
    reason: Optional[str] = None
    detail: str = ""
    trades: Tuple[Dict[str, Any], ...] = ()


@dataclass(frozen=True)
class StoreReading:
    feed: FeedReading
    results: ResultsReading


def store_dir(env: Optional[Mapping[str, str]] = None) -> Path:
    """``${RUNECLAW_STATE_DIR:-data}/patterns``. A relative state dir is
    anchored at the repository root, as the bot's other stores anchor it."""
    from bot.utils.paths import state_path
    src = env if env is not None else os.environ
    raw = (src.get("RUNECLAW_STATE_DIR") or "").strip()
    return state_path(raw or "data") / "patterns"


def _load(path: Path) -> Any:
    """The parsed file, or raises FeedRefused. A missing file raises
    FileNotFoundError, which the caller reads as absent."""
    size = path.stat().st_size
    if size > MAX_FILE_BYTES:
        raise FeedRefused("too_large", path.name)
    raw = path.read_bytes()
    if len(raw) > MAX_FILE_BYTES:
        raise FeedRefused("too_large", path.name)

    def _no_constant(name: str) -> Any:
        raise ValueError(name)
    try:
        doc = json.loads(raw.decode("utf-8"), parse_constant=_no_constant)
    except (ValueError, UnicodeDecodeError):
        raise FeedRefused("not_json", path.name) from None
    if not isinstance(doc, dict):
        raise FeedRefused("not_object", path.name)
    return doc


def _now_ms() -> int:
    import time
    return int(time.time() * 1000)


def read_feed(directory: Path, now_ms: int) -> FeedReading:
    path = directory / SIGNALS_FILE
    try:
        doc = _load(path)
        validate_signals(doc, now_ms=now_ms)
    except FileNotFoundError:
        return FeedReading(state=ABSENT)
    except FeedRefused as refused:
        return FeedReading(state=INVALID, reason=refused.code, detail=refused.detail)
    except OSError as exc:
        return FeedReading(state=INVALID, reason="unreadable", detail=type(exc).__name__)
    gen = doc["generated_at"]
    common = dict(gate_status=doc["gate"]["status"], generated_at=gen,
                  candle_close_ts=doc["candle_close_ts"])
    if now_ms - gen > STALE_AFTER_MS:
        return FeedReading(state=STALE, reason="stale", **common)
    return FeedReading(state=OK, signals=tuple(doc["signals"]), **common)


def read_results(directory: Path, now_ms: int) -> ResultsReading:
    path = directory / RESULTS_FILE
    try:
        doc = _load(path)
        trades = validate_results(doc, now_ms=now_ms)
    except FileNotFoundError:
        return ResultsReading(state=ABSENT)
    except FeedRefused as refused:
        return ResultsReading(state=INVALID, reason=refused.code, detail=refused.detail)
    except OSError as exc:
        return ResultsReading(state=INVALID, reason="unreadable", detail=type(exc).__name__)
    return ResultsReading(state=OK, trades=tuple(trades))


def read_store(root: Optional[Path] = None, *, now_ms: Optional[int] = None) -> StoreReading:
    """Both files, read and checked. ``root`` is a state dir (the store is its
    ``patterns/``); None is the bot's own. Never writes."""
    directory = (Path(root) / "patterns") if root is not None else store_dir()
    now = _now_ms() if now_ms is None else now_ms
    return StoreReading(feed=read_feed(directory, now), results=read_results(directory, now))
