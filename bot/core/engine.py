"""
RUNECLAW Trading Engine -- the central orchestrator.
FSM States: IDLE -> SCANNING -> ANALYZING -> RISK_CHECK -> CONFIRMING -> EXECUTING -> MONITORING
Fail-closed: any unhandled error aborts the trade pipeline.
Human confirmation is REQUIRED before execution.
"""

from __future__ import annotations

import asyncio
import html
import logging
import os
import math
import time
from datetime import datetime
from bot.compat import UTC
from typing import Any, Callable, NamedTuple, Optional, Tuple

from pathlib import Path

from bot.config import CONFIG
from bot.core.analyzer import Analyzer
from bot.core.black_swan import BlackSwanDetector
from bot.core.cost import SPEND_FILE, CostTracker
from bot.core.margin_clamp import clamp_at_venue
from bot.core.signal_levels import record_idea_levels
from bot.core.size_trace import note_size_step, size_basis
from bot.core.system_health import SystemHealthMonitor
from bot.core.adaptive_threshold import (
    auto_confirm_is_disabled,
    next_auto_confirm_threshold,
)
from bot.core.basis import BasisAnalyzer
from bot.core.exchange_flow import ExchangeFlowProvider
from bot.core.market_cap import MarketCapProvider
from bot.core.macro_events import MacroEventProvider
from bot.core.leverage import LeveragePair, apply_margin_risk_cap, order_standards
from bot.core.live_book import live_book_open
from bot.core.signal_path_errors import note_signal_path_error
from bot.core.live_executor import LiveExecutor, committed_margin, display_symbol, normalize_symbol
from bot.core import live_executor as _live_executor_mod
from bot.core import practice_reset
from bot.core import size_bounds
from bot.core.exchange_sync import sync_portfolio_with_exchange, get_exchange_position_count, invalidate_position_count_cache
from bot.core.limit_entry import levels_as_shown, limit_crosses_market
from bot.core.market_scanner import MarketScanner, _classify_symbol
from bot.core.order_flow import OrderFlowAnalyzer
from bot.core.position_telemetry import entered_at, price_on_record
from bot.core.practice_fill import (
    PRACTICE_FILL,
    admission_unread,
    close_trains_engine,
    practice_book_refusal,
    self_admitted_paper_caller,
)
from bot.core.ws_feed import BitgetWSFeed
from bot.compliance.compliance_engine import ComplianceEngine, Permission, default_demo_profile
from bot.learning.orchestrator import LearningOrchestrator
from bot.macro.calendar import MacroCalendar, build_2026_calendar
from bot.risk.portfolio import PortfolioTracker
from bot.risk.confidence_floor import clears_confidence_floor, min_confidence_for  # noqa: F401
from bot.risk.quality_ladder import auto_confirm_refusal, confidence_basis, quality_reading
from bot.risk.risk_engine import RiskEngine
from bot.risk.multi_portfolio import MultiUserPortfolio
from bot.core.dashboard_pusher import (
    DashboardPusher, is_configured as dashboard_pusher_configured,
)
from bot.utils.audit_chain import AuditChain, DecisionRecord
from bot.utils.durable_io import fsync_dir
from bot.utils.paths import env_repo_path, env_state_path, repo_path, state_path
from bot.utils.logger import audit, risk_log, system_log, trade_log, scan_log

#: Stages of one analysis, in the order they run. Module-level, not a class
#: attribute reached through `self`: _analyze_signals_batched is exercised
#: with lightweight stubs standing in for the engine, and every `self.` lookup
#: for what is really a constant is one more thing those stubs must grow. That
#: has now broken two suites for reasons unrelated to what they test.
ANALYSIS_STAGES = ("fetch", "mtf", "analyze", "refine")
from bot.utils.models import (
    ANALYSIS_LIGHTWEIGHT,
    AgentState,
    MarketSignal,
    RiskVerdict,
    StateTransition,
    TradeIdea,
)
from bot.core.smart_exits import TimeOfDayEdge, AdaptiveLimitDistance

from bot.utils.atomic_write import atomic_write_json

logger = logging.getLogger(__name__)

#: Most entries `RuneClawEngine._pending_atr` and `_pending_pyramid` may each
#: hold. They are written for every analysed idea (and by `/analyze` and the
#: scan cards), and only an idea that reaches `_pending_ideas` is removed by a
#: door that knows them, so every idea dropped before it was queued (the
#: confidence floor, a filter, a timeout) stayed for the life of the process.
#: The bound (`_bound_idea_side_maps`) evicts oldest first and never a key
#: whose idea is still pending, so a pending idea's ATR re-check at confirm is
#: the same.
_IDEA_SIDE_MAP_CAP = 1000

# Exception BASE-CLASS names that mean "we could not reach the exchange", as
# opposed to "the exchange answered and said no". Matched against the whole MRO
# so ccxt's own tree (RequestTimeout, ExchangeNotAvailable and DDoSProtection
# all subclass NetworkError) and the aiohttp/asyncio transport errors beneath it
# are covered by one rule instead of an enumeration that rots.
#
# The distinction is the point. `BadSymbol` is the exchange ANSWERING, and
# reporting it as a connectivity fault would take /ready to 503 over a delisted
# ticker -- a heuristic promoted to a verdict. One failed read of one symbol is
# not a finding about the exchange, so the non-connectivity case deliberately
# leaves `exchange_connected` alone rather than writing False into it. It still
# counts against the error RATE, which is an aggregate and can carry it.
_CONNECTIVITY_ERROR_BASES = frozenset({
    "NetworkError",       # ccxt: transport layer, all timeouts and outages
    "TimeoutError",       # asyncio.TimeoutError is the builtin on 3.11+
    "OSError",            # covers aiohttp ClientOSError/ClientConnectorError
    "ConnectionError",    # subclass of OSError; named for readability
})


def _is_connectivity_error(exc: BaseException) -> bool:
    """True when `exc` says the exchange was UNREACHABLE, not that it refused."""
    return bool(
        {c.__name__ for c in type(exc).__mro__} & _CONNECTIVITY_ERROR_BASES
    )



def _direction_word(direction) -> str:
    """A side as the word ``LONG`` or ``SHORT``, whatever holds it: the paper
    book's enum, a live row's string, a lower-case string. An f-string of the
    enum printed ``Direction.SHORT`` into the flip audit."""
    return str(getattr(direction, "value", direction) or "").upper()


def filter_adopted_messages(sync_msgs: list[str]) -> list[str]:
    """The "Adopted"-labeled subset of sync_portfolio_with_exchange's messages.

    Extracted so the adopt-notify callback (which expects the FULL list, to
    render one consolidated "Found N position(s)..." notification) always
    gets a real list -- passing it a single string one call at a time made
    len()/iteration treat that string as a sequence of characters.
    """
    return [m for m in sync_msgs if "Adopted" in m]


#: The prose shapes exchange_sync emits for an adoption. The callback's
#: parameter is named `adopted_symbols` and for a long time received THESE
#: instead — so the per-position SL/TP detail (#999) looked up
#: "Adopted orphan: UNI" as a symbol, matched nothing, and silently rendered
#: nothing. Observed live on 2026-07-30: the card printed
#: "• Adopted orphan: UNI" with no levels beside it.
_ADOPTED_PREFIXES = ("Adopted orphan limit order:", "Adopted orphan:")


def adopted_symbols_from_messages(sync_msgs: list[str]) -> list[str]:
    """The SYMBOLS in the adoption messages, so the card can look them up.

    Longest prefix first: "Adopted orphan limit order: X" also starts with
    "Adopted orphan", and stripping the shorter one would leave
    "limit order: X" as the "symbol".

    A message in neither shape is passed through unchanged rather than
    dropped — the notification must still name it, even if the position
    lookup then finds nothing. Losing an adoption notice is worse than
    rendering it without levels.
    """
    out: list[str] = []
    for m in filter_adopted_messages(sync_msgs):
        for pre in _ADOPTED_PREFIXES:
            if m.startswith(pre):
                m = m[len(pre):].strip()
                break
        out.append(m)
    return out


def _build_signal_sync_payloads(ideas: list, regime_fn) -> list[dict]:
    """Shape a batch of newly-generated TradeIdeas into website signal-stream rows.

    Extracted from _tick() so the real engine-generated signal stream (as
    opposed to the manual Telegram /scan path's separate lightweight scanner)
    can be verified without driving a full scan cycle.
    """
    from bot.utils.website_sync import build_signal_payload, signal_expires_at

    return [
        build_signal_payload(
            idea.id, idea,
            score=idea.confidence,
            regime=regime_fn(idea.asset),
            status="NEW",
            created_at=idea.timestamp.isoformat(),
            expires_at=signal_expires_at(idea.timestamp),
        )
        for idea in ideas
    ]


def _flight_idea(idea) -> dict:
    """Guardian Flight Recorder: provenance-complete idea dict for the seal.

    Wraps the pure builder so a recorder failure can never touch a trade — on
    any error it falls back to the historic thin shape.
    """
    try:
        from bot.guardian.flight_recorder import decision_idea_payload
        return decision_idea_payload(idea)
    except Exception:
        try:
            return {"direction": idea.direction.value, "confidence": idea.confidence}
        except Exception:
            return {}


def _flight_risk(risk, size_usd=None) -> dict:
    """Guardian Flight Recorder: provenance-complete risk dict for the seal."""
    try:
        from bot.guardian.flight_recorder import decision_risk_payload
        return decision_risk_payload(risk, size_usd=size_usd)
    except Exception:
        try:
            return {"verdict": getattr(risk.verdict, "value", str(risk.verdict))}
        except Exception:
            return {}



def _stage_enter_guarded(engine, symbol, stage) -> None:
    """Module-level, getattr-guarded stage mark.

    _analyze_signal runs under lightweight stubs in several suites; a mark
    that requires the caller to grow a method turns instrumentation into a
    hard dependency, which is how the same hazard broke five suites once
    already this session.
    """
    try:
        _fn = getattr(engine, "_stage_enter", None)
        if _fn is not None:
            _fn(symbol, stage)
    except Exception as _sp_exc:
        note_signal_path_error("engine.stage_enter", _sp_exc)


#: Where the learned timeframe availability survives a restart.
MTF_AVAILABILITY_PATH = str(state_path("data/mtf_availability.json"))


def _mtf_state(engine):
    """The engine's availability state, LOADED from disk on first use.

    In-memory only, every restart re-learned from zero: three consecutive
    failures per pair, each costing up to the per-call timeout, across ~25
    symbols x 4 timeframes. That was paid again on every one of fifteen-plus
    deploys in a single day.
    """
    from bot.core import mtf_availability as _ma
    st = getattr(engine, "_mtf_availability", None)
    if st is None:
        st = engine._mtf_availability = _ma.load(MTF_AVAILABILITY_PATH)
    return st


#: Floor for any multi-timeframe cache entry, matching the original fixed ttl.
MTF_TTL_FLOOR_S = 180


#: Distinct `symbol:timeframe:limit` cache keys ONE symbol produces per sweep:
#: the primary `1h/100` fetch, the four MTF legs (`15m/200`, `1h/200`,
#: `4h/200`, `1d/200`), and `_refine_entry_mtf`'s `15m/48`. `1h/100` and
#: `1h/200` are separate keys on purpose, as are `15m/200` and `15m/48` —
#: `_cached_ohlcv`'s docstring records why the limit is in the key.
#:
#: This said 5 and omitted the refine leg, so the derived cap was 5/6 of the
#: working set and the stated 1.5x headroom was really 1.25x. Counting the
#: keys is the whole job of this constant; a miscount here is the same defect
#: as the constant 200 it replaced, one order of magnitude smaller.
_OHLCV_KEYS_PER_SYMBOL = 6

#: Multiplier over one sweep's working set. A symbol that drops out of the
#: top-N and returns a few ticks later should still find its 4h/1d legs, whose
#: TTLs are hours; sizing to exactly one sweep would evict it in between.
_OHLCV_CACHE_HEADROOM = 1.5


def _ohlcv_cache_capacity() -> int:
    """How many OHLCV entries the cache may hold, DERIVED FROM THE UNIVERSE.

    It was the constant 200, and that number was the entire behaviour of this
    cache. One sweep at `TOP_MOVERS_COUNT=200` asks for 200 x 5 = 1,000
    distinct keys, so the cap could hold a fifth of a single pass — and
    because eviction is oldest-first over a CYCLIC access pattern, the entries
    discarded are exactly the ones the next sweep requests first. Simulated
    over the real pattern the hit rate is not degraded, it is **0%**, at every
    level of universe churn. Every candle fetch in every tick has gone to the
    exchange.

    That silently undid the work above it. `_mtf_ttl` gives a closed 1d candle
    set a six-hour TTL precisely so it is not re-fetched 480 times a day — and
    that entry was evicted within the same tick that created it, 800 entries
    later. A cache smaller than its working set does not degrade gracefully;
    under LRU/FIFO it returns nothing at all.

    The cap read like a memory guard written when the universe was 80 symbols
    (`top_movers_count`'s own comment records the 80 -> 200 raise). The
    universe grew and this did not, which is why it is computed here instead
    of typed: the two cannot drift apart again.

    Roughly 45 KB per entry (200 bars x 6 floats as Python objects), so the
    default lands near 65 MB at a 200-symbol universe. `OHLCV_CACHE_MAX_ENTRIES`
    overrides it for a memory-constrained box; the floor of 200 keeps the old
    behaviour reachable rather than making a smaller value impossible.

    THE HEADROOM IS A STARTING POINT, NOT A MEASUREMENT. Holding more than one
    sweep is what turns 0% into a working cache, and that part needs no
    tuning. How much more is worth holding depends on how fast the top-N
    actually turns over, which this engine already measures — `_stage_report`
    prints the fetch/mtf split every batch. Read that on the running bot
    before moving this number; a simulation of churn will happily produce a
    confident figure about a distribution it invented.

    Eviction stays oldest-by-INSERTION rather than by last use, and that is
    deliberate: the stored timestamp is also the TTL clock, so refreshing it
    on a read would extend the life of a candle set that should expire.
    """
    override = os.getenv("OHLCV_CACHE_MAX_ENTRIES", "").strip()
    if override:
        try:
            return max(200, int(float(override)))
        except (TypeError, ValueError):
            pass
    movers = int(getattr(CONFIG, "top_movers_count", 0) or 0)
    return max(200, int(movers * _OHLCV_KEYS_PER_SYMBOL * _OHLCV_CACHE_HEADROOM))


#: What the Digital Twin reports for a book that was READ and is EMPTY.
#: Distinct from `None`, which now means the book could not be read at all —
#: `risk: "none"` is a true verdict about a flat account and a false one about
#: an unanswered question.
_FLAT_BOOK: dict = {
    "version": 0, "position_count": 0, "equity_usd": None, "equity_known": False,
    "scenarios": [], "worst": None, "risk": "none", "fragile": [],
    "flat_book": True,
}


def _ohlcv_cache_key(exchange, symbol, timeframe, limit) -> str:
    """``{source}|{symbol}:{timeframe}:{limit}`` -- the series AND who served it.

    The key was ``{symbol}:{timeframe}:{limit}``, so two clients asked for
    the same symbol shared one entry: the spot and the perp Bitget clients
    (both ``id == "bitget"``, told apart only by ``defaultType``), and after
    a `/venue` switch -- which does not clear the cache -- the previous
    venue's client, whose candles were then served as the new venue's for up
    to the TTL (six hours on 1d). ``source`` is the client's ccxt id and
    market type; a client with no id (a test's stand-in) is named by its
    class, never left blank. The prefix keeps `bot/nlp/chat_draft.py`'s
    ``rsplit(":", 2)`` reading of the timeframe correct.
    """
    venue = getattr(exchange, "id", None) or type(exchange).__name__
    options = getattr(exchange, "options", None)
    market = options.get("defaultType") if isinstance(options, dict) else None
    return f"{venue}/{market or '-'}|{symbol}:{timeframe}:{limit}"


def _mtf_ttl(timeframe: str) -> int:
    """How long a CLOSED candle set for ``timeframe`` stays valid.

    Every mtf leg used ttl=180 regardless of timeframe, so a 1d candle set was
    re-fetched every three minutes — 480 times a day for data that changes
    once. Production, 2026-08-01: mtf dominant at ~60%, mean 20-23s per
    symbol, max 74.94s, and ticks breaching the 300s cap at 310-314s with
    every signal analysed. The calls were not failing; they were SUCCEEDING
    slowly, and most of them were asking again for a candle that had not
    moved.

    `_cached_ohlcv` removes the still-forming bar BEFORE IT STORES, so the
    set this caches contains CLOSED bars only. That is a precondition of the
    arithmetic below rather than a detail: the three consumers used to apply
    the drop after the cache read, and `drop_forming_candle` answers from the
    wall clock, so a bar fetched while forming and served after it closed was
    kept as the newest closed bar with its partial values. A closed 4h bar
    cannot change until the next one closes, four hours later. A quarter of the
    period is therefore conservative by a wide margin:

        15m -> 225s      1h -> 900s      4h -> 3600s      1d -> 21600s

    Three of the four legs go from "every tick" to "rarely", which is where
    the wall-clock is. Floored at the original 180s so no timeframe is cached
    for LESS than it was before, and an unparseable timeframe falls back to
    exactly the old behaviour rather than to something invented.
    """
    try:
        from bot.utils.candles import timeframe_to_ms
        period_s = int(timeframe_to_ms(timeframe)) // 1000
    except Exception:
        return MTF_TTL_FLOOR_S
    if period_s <= 0:
        return MTF_TTL_FLOOR_S
    return max(MTF_TTL_FLOOR_S, period_s // 4)


def _mtf_filter_specs(engine, symbol, specs):
    """Drop timeframes currently suppressed for ``symbol``. Guarded.

    Returns ``specs`` UNCHANGED on any error. The failure mode of this
    instrumentation must be "fetched something we could have skipped", never
    "silently stopped fetching" — the second one degrades analysis quality
    with nothing to show for it.
    """
    try:
        from bot.core import mtf_availability as _ma
        return _ma.filter_specs(_mtf_state(engine), symbol, specs)
    except Exception:
        return specs


def _mtf_note(engine, symbol, timeframe, *, ok: bool) -> None:
    """Record one timeframe outcome. Guarded like every mark on this path."""
    try:
        from bot.core import mtf_availability as _ma
        st = _mtf_state(engine)
        if ok:
            _ma.record_success(st, symbol, timeframe)
        else:
            # Persist only when a suppression NEWLY latches — record_failure
            # returns True exactly then. Saving on every failure would write
            # on every tick for every thin pair; saving never would lose the
            # learning this exists to keep.
            if _ma.record_failure(st, symbol, timeframe):
                _ma.save(st, MTF_AVAILABILITY_PATH)
    except Exception as _sp_exc:
        note_signal_path_error("engine.mtf_availability_note", _sp_exc)


def _stage_profile_record(engine, stage, symbol, seconds) -> None:
    """Per-symbol duration for ONE stage, guarded like the stage mark above.

    `_stage_add(stage, …)` keeps a SUM. A sum cannot tell 85 symbols at 15s
    apart from 3 symbols at 300s, and those call for opposite fixes — the
    2026-08-01 tick stall was argued from that one number twice.

    Keyed by STAGE because the bottleneck moves: the same day's later data had
    fetch at ~36-41% and mtf at ~59-64%, so a profiler wired to `fetch` alone
    would already have been pointed at the wrong stage.

    Same getattr-guard as _stage_enter_guarded: _analyze_signal runs under
    lightweight stubs in several suites, and instrumentation that requires
    the caller to grow an attribute is how that hazard broke five suites once.
    """
    try:
        from bot.core import stage_profile as _sp
        profs = getattr(engine, "_stage_profiles", None)
        if profs is None:
            profs = engine._stage_profiles = {}
        key = str(stage or "?")
        prof = profs.get(key)
        if prof is None:
            prof = profs[key] = _sp.new_profile()
        _sp.record(prof, symbol, seconds)
    except Exception as _sp_exc:
        note_signal_path_error("engine.stage_profile_record", _sp_exc)

def _of_snapshot_path() -> str:
    """The order-flow snapshot file, repo-root anchored (bot/utils/paths.py).

    ONE DEFINITION FOR BOTH ENDS. The reader (warm_oi_history) and the writer
    (record_snapshot) each spelled out the same relative default, and a
    relative path resolves against the working directory — so the two agreed
    only for as long as every process was launched from the same place. A
    writer and a reader disagreeing about where the history lives looks
    exactly like a cold start, forever.
    """
    return str(env_state_path("OF_SNAPSHOT_PATH",
                              "data/learning/order_flow_snapshots.jsonl"))


#: How far back a close counts as belonging to "this tick".
COOLDOWN_LOOKBACK_SECONDS = 120


def _read_balance_total(bal) -> Optional[float]:
    """The ``total`` of a balance dict as a READING, not a number.

    None when there is no dict, no ``total`` key, a ``None`` value or a value
    that is not a number — and a NaN or an infinity counts as not a number:
    ``float("nan")`` is what ``str`` pollution or a broken parse produces, and
    quoting it to the model as "equity ~$nan (as read 5s ago)" is the exact
    shape this reading exists to remove. ``0.0`` is kept: an empty account is
    a measured $0.00, and ``.get("total", 0.0)`` made an unread one print the
    same. (Not ``_balance_total`` — exchange_credentials already has one of
    those, per currency, and a second function under that name is a second
    answer.)
    """
    if not bal:
        return None
    raw = bal.get("total")
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def loss_cooldown_reason(trades, now, cooldown_seconds) -> "str | None":
    """Why trading should pause after this tick's live closes, or ``None``.

    THREE OUTCOMES, NOT TWO, ON THE CONTROL THAT STOPS TRADING AFTER A LOSS.
    The filter was ``(t.pnl_usd or 0) < 0``, which asks "did it lose" and
    answers **no** for a close nobody could price -- ``0 < 0`` is False.
    ``LivePosition.pnl_usd`` is ``Optional[float]`` and ``live_executor``
    writes ``None`` on purpose (``pos.pnl_usd = None if net_pnl is None``),
    so the one close the bot understood least was the one it declined to
    slow down for, and it went straight back to sizing the next entry.

    Cooling down on an unpriced close is the cheap side of the asymmetry: a
    pause that was not needed costs one cycle, and a missed pause after a real
    loss is the thing ``cooldown_after_loss_seconds`` exists to prevent. The
    reason string says which of the two happened, because "live loss on X" over
    a P&L nobody read would be the same fabrication one layer up.

    A SEAM, because there was none: this was a list comprehension inside a
    ``try`` inside a message loop inside ``_monitor_live_positions``, and
    nothing could plant a ledger and read what the operator is told. A source
    scan of the comprehension would have passed against a mutation that kept
    the literal and inverted the test -- which is exactly what happened twice
    in the credentials work.
    """
    recent = []
    for t in trades or []:
        closed_at = getattr(t, "closed_at", None)
        if closed_at is None:
            continue
        if closed_at.tzinfo is None:
            closed_at = closed_at.replace(tzinfo=UTC)
        if (now - closed_at).total_seconds() <= COOLDOWN_LOOKBACK_SECONDS:
            recent.append(t)

    # `is not None` rather than truthiness, and a mutation swapping it back
    # SURVIVES: an unpriced close falls out of this list either way and the
    # branch below catches it, so the two spellings agree on every input the
    # function can be given today. Kept explicit anyway, because the agreement
    # is a property of the pair -- delete the `unpriced` branch and the
    # truthiness form is silently the original bug again. Same reason
    # `min(losses, ...)` is not `min(recent, ...)`: equivalent today (a loss is
    # below every other key), wrong the moment the guard above it moves.
    losses = [t for t in recent
              if getattr(t, "pnl_usd", None) is not None and t.pnl_usd < 0]
    if losses:
        worst = min(losses, key=lambda t: t.pnl_usd)
        return (f"live loss on {worst.symbol} (PnL=${worst.pnl_usd}), "
                f"cooling down {cooldown_seconds}s")

    unpriced = [t for t in recent if getattr(t, "pnl_usd", None) is None]
    if unpriced:
        syms = ", ".join(sorted({str(getattr(t, "symbol", "?"))
                                 for t in unpriced}))
        return (f"live close on {syms} could not be priced — cooling down "
                f"{cooldown_seconds}s rather than reading an unknown as a win")
    return None


def practice_cooldown_reason(history, now, cooldown_seconds) -> "str | None":
    """Why a PRACTICE book's next entry waits, or ``None``.

    A practice (sim opt-in) close feeds no risk engine -- those engines gate
    live entries -- so the post-loss wait a practice book gets is read here,
    off its own closed trades, where its entries are made. A paper close is
    always priced (``TradeExecution.pnl`` is a float), so there is no unpriced
    outcome to name. A close stamped in the future is read as just now: a
    skewed clock must not shorten a wait.
    """
    newest = None
    for t in history or []:
        closed_at = getattr(t, "closed_at", None)
        pnl = getattr(t, "pnl", None)
        if closed_at is None or pnl is None or not pnl < 0:
            continue
        if closed_at.tzinfo is None:
            closed_at = closed_at.replace(tzinfo=UTC)
        age = max(0.0, (now - closed_at).total_seconds())
        if age < cooldown_seconds and (newest is None or age < newest[0]):
            newest = (age, t)
    if newest is None:
        return None
    age, t = newest
    return (f"practice loss on {getattr(t, 'asset', '?')} {age:.0f}s ago -- "
            f"practice entries wait {cooldown_seconds - age:.0f}s more. "
            "Nothing was opened.")


def _journal_exit_price(pos) -> float:
    """The close price to journal: `close_price` (LivePosition), else
    `exit_price` (the paper Trade's name), else the journal's 0.0 — which the
    post-mortem reader treats as not recorded, never as a fill. Module-level
    so it reads the same for a stub engine as for the real one."""
    for name in ("close_price", "exit_price"):
        v = getattr(pos, name, None)
        if v is not None:
            try:
                return float(v)
            except (TypeError, ValueError):
                continue
    return 0.0


def _tradable_base_symbols() -> Optional[frozenset]:
    """The base symbols this engine can enter — the deep-scan universe plus
    the scanner's, one set — or None when neither could be read. Never an
    empty set: an unreadable universe must not make every symbol an
    operator names look untradable."""
    try:
        from bot.guardian.intent_policy import _base_symbol
        from bot.skills.scan_skill import UNIVERSE as _scan
        from bot.skills.skill_registry import DEEPSCAN_UNIVERSE, TRADFI_PERPETUALS
        syms = {_base_symbol(s) for s in (*DEEPSCAN_UNIVERSE, *TRADFI_PERPETUALS, *_scan)}
        syms.discard("")
        return frozenset(syms) or None
    except Exception:  # noqa: BLE001 - an unreadable universe is None, never []
        return None


def _journal_quantity(pos) -> Optional[float]:
    """The base-currency size to journal, or None when the record has none.
    Both books carry `quantity` (LivePosition and the paper TradeExecution);
    an absent or non-positive one is NOT zero — zero would make the journal's
    R a division by no risk and read as unknown for the wrong reason."""
    v = getattr(pos, "quantity", None)
    if v is None:
        return None
    try:
        q = float(v)
    except (TypeError, ValueError):
        return None
    return q if q > 0 else None


def _positive(v) -> Optional[float]:
    """A positive number, or None — never 0.0 standing in for unreadable.

    `float(x or 0.0)` folds "absent", "unreadable" and "genuinely zero" into
    one value and then asks `<= 0` about it. That works here only because
    every caller refuses on the zero, which is the argument this repo does
    NOT accept for the shape: the next reader adds a branch where 0.0 means
    break-even and the fold becomes a defect. Say `None` and let the caller
    test for it.
    """
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if f > 0 and f == f and f not in (float("inf"),) else None


def give_up_cost_s(gave_up: Optional[int]) -> Optional[float]:
    """Phase-seconds spent on symbols that produced nothing, or None.

    Each give-up burns the full `analysis_timeout_sec`, and concurrency
    decides how many burn at once — so the wall-clock cost to the phase is
    ``gave_up * timeout / concurrency``. On the 2026-09-16 incident that is
    16 x 90 / 12 = 120s of a 300s cap, which is the figure that makes the
    per-symbol cap actionable where a bare count does not.

    MODULE-LEVEL, not a method, and the fixture is why: the forecaster's own
    guard builds a bare `SimpleNamespace` under the comment *"the forecaster
    must not need a live engine"*, and hanging this off `self` would have
    made it need one. Nothing here reads engine state — a count and two
    config values.

    None rather than 0.0 whenever an input is unread: a cost derived from a
    guessed concurrency is exactly the fabricated operator number this module
    refuses elsewhere.
    """
    try:
        n = None if gave_up is None else int(gave_up)
        if not n or n <= 0:
            return None
        # Both live on CONFIG itself, not under a section — the first draft
        # read `CONFIG.execution.*`, which `getattr` answered 0.0 for, so the
        # cost came back None on the one batch it exists to price. Grep the
        # definition, not the section you remember.
        timeout = _positive(getattr(CONFIG, "analysis_timeout_sec", None))
        conc = _positive(getattr(CONFIG, "scan_analysis_concurrency", None))
        if timeout is None or conc is None:
            return None
        return round(n * timeout / conc, 1)
    except (TypeError, ValueError, AttributeError):
        return None


def _placement_pair(executor: Any, idea: Any) -> Optional[LeveragePair]:
    """The two leverages ``executor`` would place ``idea`` at, or None when
    they cannot be read. None compares the free margin with the SIZED margin,
    the larger figure: a clamp that reads too much margin cuts an order the
    venue would have taken, and never places one it would not."""
    try:
        symbol = executor._venue.swap_symbol(idea.asset)
        pair = executor._order_leverages(symbol, idea)
        sized, venue = int(pair.sized), int(pair.venue)
    except Exception:
        return None
    if sized < 1 or venue < 1:
        return None
    return LeveragePair(sized, venue)


def _executor_account(ex) -> str:
    """The account a live executor trades: its venue id, or "" unread."""
    try:
        return str(ex._venue.id or "").strip().lower()
    except Exception:
        return ""


def decision_mode(executor=None, *, live: bool) -> str:
    """The ``mode`` a learning row carries: where this decision's trade lands.

    ``"paper"`` off the live path. On it, ``"demo"`` when the executor's venue
    client trades in its test or demo environment (``venue_sandbox``), else
    ``"live"``. Every engine writer of a decision or outcome row passes this.
    None did, so every live entry, live-mode rejection and live close was
    written ``"paper"`` (the model's default), and the vocabulary had no
    ``"live"`` to write.

    The venue is the EXECUTOR's own, never a default: an executor with no
    readable venue reads ``"live"``, because the order path was live and the
    demo distinction is the one thing an unread venue loses. Guessing the
    operator's venue for it would answer for an account it may not be.
    """
    if not live:
        return "paper"
    venue = getattr(getattr(executor, "_venue", None), "id", None)
    if not venue:
        return "live"
    try:
        from bot.core.exchange_credentials import venue_sandbox
        return "demo" if venue_sandbox(venue) else "live"
    except Exception:  # noqa: BLE001 -- same reasoning as an unread venue
        return "live"


class _LiveRecheck(NamedTuple):
    """What one pre-execution re-check read about one account. NAMED, because
    positions are how readers drift.

    This row grew `available_usd` when the live margin bounds learned to read
    the account, and the nine assertions that unpacked it positionally all
    broke at once -- each asserting a POSITION where it meant a field. Read by
    name and the next figure moves nothing a reader already reads. The
    precedent is `tests/conftest.py`'s `_Reach`, for the same reason.
    """

    equity: Optional[float]        # the account's total, or None: unread
    open_count: Optional[int]      # positions open on it, or None: not live
    available_usd: Optional[float] # free margin off that same payload, or None
    # The positions on that account as the risk gates read them
    # (`live_executor.held_rows`), or None: not live.
    book: Optional[tuple] = None
    # WHICH account (the executor's venue) the equity above was read from, so
    # the live drawdown is measured against that account's own peak. "" is
    # "not named", which keeps whichever peak the engine last measured.
    account: str = ""
    # The venue's own unrealized PnL off that same payload, or None: unread.
    # The drawdown trip reason attributes a drop to open positions with it.
    unrealized_usd: Optional[float] = None
    # The field the equity was read from (`fetch_balance`'s equity_source).
    equity_source: Optional[str] = None


def _live_turned_off() -> bool:
    """`RUNTIME.live_suspended`, read fail-closed: unreadable is turned off."""
    try:
        from bot.config import RUNTIME
        return bool(RUNTIME.live_suspended)
    except Exception:
        return True


class RuneClawEngine:
    """
    Main event loop that ties scanner, analyzer, risk, and execution together.
    Uses a formal FSM via AgentState for every lifecycle transition.
    The engine never executes a trade without explicit human confirmation.
    """

    #: Set in `__init__`; None on an engine a test builds with `__new__`, which
    #: then queues and rebuilds nothing.
    _executors_to_rebind: Optional[set] = None

    def __init__(self) -> None:
        self.portfolio = PortfolioTracker()
        self.scanner = MarketScanner()
        # The day's LLM spend is kept on disk, so a restart does not hand every
        # daily cap its whole budget again (`CostTracker`).
        self.cost = CostTracker(path=str(state_path(f"data/{SPEND_FILE}")))
        self.analyzer = Analyzer(cost_tracker=self.cost)
        # Why this engine did not trade, by symbol and time: the analyzer
        # writes each analysis's outcome, this engine amends the ideas it
        # drops and records the confirms that placed nothing (`/whynot`).
        from bot.core.why_not import WhyNotLog
        self.analyzer.why_not = WhyNotLog()
        # Learning auto-refit: keeps calibration/voter/expectancy learners fresh
        # as closed outcomes accrue (gated by CONFIG.analyzer.learning_auto_refit_*).
        from bot.learning.auto_refit import LearningAutoRefit
        self._auto_refit = LearningAutoRefit(CONFIG.analyzer.learning_auto_refit_interval)
        self.order_flow = OrderFlowAnalyzer()
        # Exchange flow provider: real-time funding rates + OI from Bitget
        self.exchange_flow = ExchangeFlowProvider(
            exchange_factory=self.scanner._get_exchange,
        )
        # Valuation and spot-perp basis CONTEXT. Both were built, tested by
        # nothing, and imported by nothing — the two remaining unwired signal
        # sources on the roadmap's "real-time signal fusion" line. Each carries
        # its own TTL cache (60s basis, 5min market cap), which is what makes
        # them affordable on the scan path; see the fetch gather below.
        self.basis = BasisAnalyzer(exchange_factory=self.scanner._get_exchange)
        self.market_cap = MarketCapProvider()
        self.macro_calendar = MacroCalendar(
            events=build_2026_calendar(),
            fail_closed_when_stale=CONFIG.risk.macro_calendar_fail_closed_when_stale,
        )
        self.macro_provider = MacroEventProvider(
            seed_path=repo_path("config/macro_calendar.seed.json"),
            funding_provider=self.exchange_flow.funding_rate_provider,
        )
        self.risk = RiskEngine(
            self.portfolio,
            macro_calendar=self.macro_calendar,
            macro_provider=self.macro_provider,
        )
        # Wire Gate 2 (taker 3-bar) + Rule 20 (book dominance) — without this
        # both advertised order-flow gates permanently took their fail-open
        # skip branch (set_order_flow_analyzer had zero callers).
        self.risk.set_order_flow_analyzer(self.order_flow)
        self.compliance = ComplianceEngine()
        self.compliance_profile = default_demo_profile()
        # LIVE FIX: if env-level config enables live trading, auto-grant
        # LIVE_TRADE permission so the bot doesn't require /golive CONFIRM
        # after every restart.  The five-lock compliance engine still enforces
        # all other gates (risk, macro, notional cap, human approval).
        if CONFIG.is_live():
            from bot.compliance.compliance_engine import Permission as _Perm
            self.compliance_profile.permissions.add(_Perm.LIVE_TRADE)
            # RC-AUD-018: live mode armed from environment with NO per-session
            # human action. Emit a prominent one-time startup WARNING (not just
            # info) so the operator/audit trail records that Lock 1 (LIVE_TRADE)
            # was granted for the whole process lifetime by env config alone.
            system_log.warning(
                "LIVE ARMED FROM ENV (RC-AUD-018): LIVE_TRADE permission "
                "auto-granted from env config (SIMULATION_MODE=false, "
                "LIVE_TRADING_ENABLED=true) with no per-session human arming. "
                "Lock 1 is satisfied for the entire process lifetime."
            )
        self.audit_chain = AuditChain("logs/audit_chain.jsonl")
        # Guardian Intent Compiler: compile the operator's on-disk strategy-intent
        # policy against the live risk caps and bind it to the operator engine.
        # No-op (and no policy) unless INTENT_POLICY_ENABLED and a policy file
        # exist — fail-open, so a bad/absent file never blocks startup or trading.
        self._load_intent_policy_onto(self.risk, owner="operator")
        self.learning = LearningOrchestrator()
        # WebSocket feed for real-time price monitoring (supplements REST polling)
        self.ws_feed = BitgetWSFeed()
        # Tape CVD: order flow reads true aggressor-side delta from the WS
        # trade channel when fresh (WS_CVD_ENABLED), REST fallback otherwise.
        self.order_flow.set_ws_feed(self.ws_feed)
        # Warm the OI trend/divergence history from recorded snapshots so a
        # restart doesn't blind the OI classifiers for the first N scans.
        # Best-effort: returns 0 (cold start) on any problem.
        try:
            warmed = self.order_flow.warm_oi_history(
                _of_snapshot_path())
            if warmed:
                system_log.info("OI history warmed from snapshots for %d symbols", warmed)
        except Exception:
            pass
        # Live executor for real Bitget orders (micro-test mode). This is the
        # SHARED OPERATOR executor (CONFIG.exchange keys) — the only one used
        # unless per-user live trading is enabled.
        self.live_executor = LiveExecutor()
        # Wire balance cache invalidation + per-symbol SL cooldown
        self.live_executor.on_position_closed = (
            lambda pos, ex=self.live_executor: self._on_live_position_closed(
                pos, executor=ex))
        # Wire risk engine for warning rate circuit breaker
        self.live_executor._risk_engine = self.risk
        # A restart used to lift a governor PAUSE (the window is memory, the record disk). Live only.
        if CONFIG.is_live():
            try:
                _closed_record = self.live_executor.closed_positions
                if self.live_executor.closed_trades_read_failed:
                    logger.warning("Governor window seeded from a closed-trade record that did not read in full")
                _seeded = self.risk.seed_realized_window(
                    _live_executor_mod.realized_close_pnls(_closed_record),
                    returns=_live_executor_mod.realized_close_returns(_closed_record),
                    last_close_at=_live_executor_mod.realized_close_last_at(_closed_record),
                    stamps=_live_executor_mod.realized_close_stamps(_closed_record))
                if _seeded:
                    system_log.info(
                        "Live-performance window seeded from %d recorded closes", _seeded)
            except Exception as _seed_exc:
                logger.warning("Live-performance window not seeded: %s",
                               type(_seed_exc).__name__)

        # Wire the KILL SWITCH into the executor module (once, not per instance —
        # there are four LiveExecutor() sites and a fifth would miss a
        # per-instance hook). Without this the drift market-fallback in
        # live_executor opened NEW exposure on a halted account: /halt and every
        # automatic breaker leave resting limit orders in place, and
        # _check_open_positions keeps running while halted so that exits are
        # still managed. Mirrors the last-mile check on the normal open path.
        def _halted_now() -> bool:
            try:
                if self._halted or self.risk.circuit_breaker_active:
                    return True
            except Exception:
                return True          # unknown halt state -> treat as halted
            return False

        _live_executor_mod.set_halt_check(_halted_now)
        # The strategy hash names the code this process RUNS, so it is taken
        # at start (cached per process), not at the first autonomous confirm:
        # a `git reset --hard` landing new code and its record before that
        # confirm would otherwise let the old code read the new record.
        # A take that fails is KEPT (`take_strategy_hash_at_start`): every
        # later reading refuses rather than hashing the disk at the first
        # autonomous confirm, which is the lazy read this take exists to stop.
        try:
            from bot.core.live_eligibility import take_strategy_hash_at_start
            _hash_fault = take_strategy_hash_at_start()
        except Exception as exc:  # noqa: BLE001 -- the mint's own read refuses
            _hash_fault = type(exc).__name__
        if _hash_fault is not None:
            logger.warning("strategy hash not taken at start (%s): autonomous live "
                           "orders refuse until a restart", _hash_fault)
        # Wire the shared WS feed so degradation reads true price-staleness, not
        # the coarse per-tick shadow clock (avoids false "feed disconnected"
        # pauses during calm-market cycles where the scan tick > pause threshold).
        self.live_executor._ws_feed = self.ws_feed
        # Per-user live executors (PER_USER_LIVE_ENABLED, default OFF): keyed by
        # telegram user_id, each bound to that user's OWN linked Bitget account.
        # Empty + unused while the flag is off, so the operator path is unchanged.
        self._user_executors: dict[str, LiveExecutor] = {}
        # Users whose executors `invalidate_user_executor` dropped, waiting for
        # the next monitor pass to rebuild them (`_rebind_invalidated_executors`).
        # A set, because the website's pull adds to it from a worker thread and
        # the monitor takes from it on the loop.
        self._executors_to_rebind = set()
        self._rebind_warned: set[str] = set()
        # Read-only per-user executors for the /livebalance VIEW only, keyed by
        # telegram user_id. Viewing your own linked account is read-only and must
        # work as soon as you /connect — independent of PER_USER_LIVE_ENABLED
        # (which gates order PLACEMENT). Cached SEPARATELY from _user_executors so
        # a view-only account is never enrolled in the trading monitoring /
        # reconciliation / close loops (all_executors()).
        self._balance_view_executors: dict[str, LiveExecutor] = {}
        # Per-user RiskEngines (PER_USER_LIVE_ENABLED, default OFF): keyed by
        # telegram user_id, each bound to that user's OWN portfolio + persisted
        # to data/risk_state_{user_id}.json.  Isolates the stateful safety
        # breakers (loss streak, circuit breaker, daily-loss, drawdown) so one
        # user's losses can't trip another user's halt.  Empty + unused while the
        # flag is off — risk_for() returns the shared operator engine — so the
        # operator path is byte-identical.  See risk_for().
        self._user_risk: dict[str, "RiskEngine"] = {}
        self.health = SystemHealthMonitor()
        # Multi-user portfolio manager: per-user isolated paper wallets
        self.user_portfolios = MultiUserPortfolio(
            default_balance=CONFIG.paper_balance_usd,
            on_trade_close=None,  # wired after risk engine init
        )
        # Dashboard pusher — the THIRD dashboard generation, and the one
        # nothing deploys: its consumer (`dashboard_api.py`, :9090) is named by
        # no compose service, nginx upstream, Dockerfile or deploy script. It
        # was constructed and started on every boot regardless, where `start()`
        # logged "disabled" and returned — wiring that looked live in the
        # source and did nothing in production, which is the harder direction
        # to notice.
        #
        # None unless an operator has actually configured it. `None` rather
        # than a disabled instance so that "is this running?" has one answer
        # instead of two, and so the snapshot builder — a fourth independent
        # rendering of win rate and P&L — cannot be reached by accident.
        self.dashboard_pusher = (
            DashboardPusher(self) if dashboard_pusher_configured() else None)
        # C1 fix: wire trade-close callback so portfolio closes feed risk streak tracking
        # Also sync trade events to the website dashboard
        def _on_trade_close_composite(net_pnl: float, symbol: str = "") -> None:
            # An equity close, while the bucket is on, stays out of the crypto
            # streak. The portfolio has already added it to the account's
            # daily P&L, which is the daily-loss limit's paper reading.
            try:
                from bot.core.equity_bucket import (
                    crypto_learning_isolated,
                    record_bucket_close,
                )
                if symbol and crypto_learning_isolated(symbol):
                    record_bucket_close(net_pnl, symbol)
                    return
            except Exception:
                logger.debug("equity bucket paper close skipped")
            self.risk.record_trade_result(net_pnl)
            # Auto-sync to website dashboard
            try:
                from bot.utils.website_sync import sync_in_background
                state = self.portfolio.snapshot()
                sync_in_background(
                    # the agent's record: no user id (see `sync_portfolio`)
                    equity=state.equity_usd,
                    positions=list(self.portfolio.open_positions),
                    closed_trades=list(self.portfolio._history[-50:]),
                )
            except Exception as exc:
                # C2-52 FIX: log website sync errors instead of silently swallowing
                logger.warning("Website sync failed: %s", exc)
        self.portfolio._on_trade_close = _on_trade_close_composite
        # A PER-USER PAPER CLOSE FEEDS NO RISK ENGINE. Those books are PRACTICE:
        # the bot places no paper trade of its own (`_confirm_trade_inner` is
        # live-only) and the one writer into them is the sim opt-in fill. They
        # used to route into `risk_for(user_id)` -- which, per-user live off,
        # is the OPERATOR's live engine, and on, is the engine gating that
        # user's LIVE confirms. Driven: ten practice wins took the operator's
        # live-performance governor from PAUSE (x0.00) to OK (x1.00) and the
        # live loss streak from 16 to 6, and one practice loss armed the live
        # cooldown. Both callbacks are None, not only the user-aware one:
        # `MultiUserPortfolio` falls back to the plain callback whenever the
        # user-aware one is unset, so leaving `self.risk.record_trade_result`
        # there is the same door one fallback away.
        self.user_portfolios._on_trade_close = None
        self.user_portfolios._on_trade_close_user = None
        # C2-34: Wire combined state saver for atomic portfolio+risk persistence.
        # Both components delegate their saves to this function, which writes
        # a single combined_state.json via fsync + os.replace.
        self._combined_state_file = os.path.join(
            os.path.dirname(self.portfolio._state_file) or "data",
            "combined_state.json"
        )
        self._wire_combined_state_saver()
        self.state: AgentState = AgentState.IDLE
        self._state_history: list[StateTransition] = []
        self._max_state_history = 1000  # F-13 FIX: cap state history
        self._running = False
        self._confirm_callback: Optional[Callable] = None
        self._close_notify_callback: Optional[Callable] = None
        self._sleeve_call_callback: Optional[Callable] = None
        self._fill_notify_callback: Optional[Callable] = None
        self._sync_notify_callback: Optional[Callable] = None
        self._adopt_notify_callback: Optional[Callable] = None
        self._auto_confirm_notify_callback: Optional[Callable] = None
        # `(owner, kind, msg, close_slot)` for a PER-USER executor's close,
        # fill and sync messages -- see `_announce_executor_message`.
        self._owner_notify_callback: Optional[Callable] = None
        # `(levels)` for the public channel's TRADE OPENED post, and the ids of
        # the operator rows already announced as open -- see
        # `_announce_agent_open`.
        self._public_open_callback: Optional[Callable] = None
        self._agent_open_seen: Optional[tuple[Any, set[str]]] = None
        self._pending_ideas: dict[str, TradeIdea] = {}
        # A hand-typed ticket's margin, keyed by its idea id, for as long as
        # the idea is pending (`_drop_pending_idea` takes both off together).
        self._manual_margin_override: dict[str, float] = {}
        # A reduction the idea's own signal carries, keyed by its idea id, for
        # as long as the idea is pending: v2.1's trend multiplier (x0.5 against
        # the 4h trend) on an idea opened from the v2.1 board
        # (`bot/core/v21_open.py`). It multiplies the size the re-check
        # chose, in (0, 1], so it can lower a size and never raise one
        # (`register_manual_idea` refuses anything else).
        self._signal_size_factor: dict[str, float] = {}
        # The ids in `_pending_ideas` the ENGINE's own scan put there. The dict
        # is shared with every person's ticket, card and analysis, and nothing
        # said whose an entry was: so one stranger's pending ticket paused the
        # autonomous scan for every account, the tick's dedup replaced a
        # person's ticket with the engine's idea for the same asset, and
        # /forcescan destroyed every person's pending Confirm. See
        # `_register_engine_idea`.
        self._engine_idea_ids: set[str] = set()
        # Per-symbol entry lock: serializes confirm_trade for the same symbol so
        # two overlapping auto-confirm cycles can't each pass the (analysis-time)
        # duplicate guard and place two orders for one setup (TOCTOU).
        self._symbol_entry_locks: dict[str, "asyncio.Lock"] = {}
        self._pending_atr: dict[str, Optional[float]] = {}  # H1: store ATR for re-check
        # Entry-timing (auto path): per-idea (allowed, reason) verdict from the
        # sub-degree confirmation gate, computed at analyze-time on the idea's own
        # candles (scoped to ENTRY_TIMING_REGIMES). The auto-confirm loops DEFER
        # an unconfirmed autonomous entry; capped so it can never grow unbounded.
        self._pending_timing: dict[str, tuple] = {}
        # The same check as information for the person deciding, in every
        # regime: `entry_timing.turn_reading` on the analysed timeframe's closed
        # bars, ``(state, reason, timeframe)``, three-valued. The cards read it
        # (`bot/formatters/timing_line.py`); no gate does.
        self._pending_turn: dict[str, tuple] = {}
        self._pending_pyramid: dict[str, bool] = {}  # Track pyramid add flags
        # Single-flight scan lock. With PTB concurrent_updates ON, two Telegram
        # updates (two 'Latest Signal' taps, or a tap + /forcescan) can enter
        # force_scan concurrently; both would clear+repopulate _pending_ideas. This
        # serializes force_scan against itself and against the periodic tick scan.
        self._scan_lock: asyncio.Lock = asyncio.Lock()
        # True for the whole scan+analyze batch, including the stretch where
        # the work is on the scan lane and this lock is NOT held. Gateway
        # reads consult it and return the cache or "not ready"; they do not
        # wait. None of those reads is an empty market.
        self._scan_batch_running: bool = False
        # Monotonic stamp of the last scan heartbeat. None until a batch
        # stamps one. A missing stamp is unknown, not "just scanned".
        self._scan_heartbeat_mono: float | None = None
        # Last scan card a website read can return without exchange I/O.
        self._gateway_scan_cache: dict | None = None
        # Hard kill-switch flag. Set by emergency_halt_all, cleared on resume, and
        # re-checked fail-closed just before executor.execute() so a confirm that
        # passed its risk gate BEFORE /halt tripped can never land an order after
        # the flatten (a race newly reachable once updates run concurrently).
        self._halted: bool = False
        self._user_store = None  # Set by TelegramHandler for role-based execution
        self._cooldown_until: float = 0.0
        # Per-symbol cooldown after SL hit — prevents immediate re-entry
        self._symbol_cooldowns: dict[str, float] = {}  # symbol_key -> monotonic expiry
        self._symbol_cooldown_seconds: float = float(os.environ.get("SYMBOL_SL_COOLDOWN_SEC", "1800"))  # 30 min default
        # A THIRD arming source for the dict above: an analysis that TIMED OUT.
        # Distinct from the two risk cooldowns because it is a fact about us,
        # not about the symbol — we could not read it in time, rather than
        # choosing not to trade it. Same dict and same pre-analysis guard, so
        # resting reuses machinery that already works.
        #
        # Both are in-memory and monotonic-based, so neither is persisted: a
        # monotonic expiry written to disk is meaningless after a restart, and
        # a restart is also the operator's chance to have fixed whatever was
        # hanging. Strikes reset on a clean analysis, not on a skip.
        self._analysis_rest_strikes: dict[str, int] = {}   # symbol_key -> consecutive timeouts
        self._analysis_rest_until: dict[str, float] = {}   # symbol_key -> monotonic expiry
        # Per-symbol loss-streak tracking — a much longer cooldown (see
        # CONFIG.risk.symbol_loss_streak_*) once a symbol has lost repeatedly,
        # reusing _symbol_cooldowns above so the existing pre-analysis check
        # in _analyze_signal blocks it the same way a post-SL cooldown does.
        self._symbol_loss_streaks: dict[str, int] = {}  # symbol_key -> consecutive losses
        self._last_rebalance_check: float = 0.0  # monotonic timestamp
        self._rebalance_interval: float = 4 * 3600  # 4 hours minimum between checks
        # /whynot: store last RiskCheck per symbol when risk rejects a trade
        self._last_rejections: dict[str, dict] = {}
        self._last_scan_signals: list = []
        # The last /deepscan's hits (None: no deep scan has run) and the line a
        # shared result adds to the patterns card (bot/core/scan_flight.py).
        self._last_deepscan_hits: list[dict] | None = None
        self._last_deepscan_note: str = ""
        self._ohlcv_cache: dict[str, tuple[float, list, float]] = {}
        # M-13 FIX: live balance cache as instance attributes (not class-level mutables)
        self._live_balance_cache: dict = {}
        self._live_balance_cache_ts: float = 0.0
        # Per-user live balance caches (PER_USER_LIVE_ENABLED, default OFF):
        # a regular user's confirmed live trade must size against THEIR OWN linked
        # account, not the operator's. Keyed by user_id, same TTL as the operator
        # cache. Empty + unused while the flag is off → operator path unchanged.
        self._user_live_balance_cache: dict[str, dict] = {}
        self._user_live_balance_cache_ts: dict[str, float] = {}
        # Live-auth health per account ("" = operator). When an account's venue
        # authentication is failing (missing passphrase, Bitget 40006/40012), new
        # live ENTRIES on that account are halted — existing positions keep being
        # monitored and closed. Set by the boot credential preflight / per-user
        # auth sweep and cleared when auth is confirmed OK. Unknown → healthy, so
        # nothing is blocked until a probe actually reports a failure.
        self._live_auth_ok: dict[str, bool] = {}
        self._live_auth_detail: dict[str, str] = {}
        # Consecutive engine-tick failures, mirrored from the run loop so the
        # proactive monitor can alert when the main loop is degraded/unmonitored.
        self._tick_consecutive_failures: int = 0
        # Tick-START stamp (monotonic; None = not started) — lets the monitor
        # detect a HUNG tick, which increments no failure counter.
        self._last_tick_started_ts: float | None = None
        # When the NEXT tick is due (monotonic; None = unknown): stamped
        # before every inter-tick sleep so the stall watchdog can tell a
        # PLANNED quiet-market sleep (smart-scan max is 600s — at or beyond
        # the stall threshold itself) from a genuine hang. Root-caused from a
        # production false alarm: 15s tick + 600s planned sleep = 615s since
        # tick start, which tripped the 600s threshold.
        self._next_tick_due_ts: float | None = None
        # {phase, cap_s, at, count} for the most recent phase to exceed its
        # cap — surfaced in /status and in the degraded alert so the cause
        # travels with the symptom. None until one fires.
        self._last_phase_timeout: dict | None = None
        # {outcome, unwatched_streak, at} for the most recent tick's verdict on
        # whether the SL/TP monitor actually ran. The process has always KNOWN
        # this — _backstop_position_monitor audits RAN/INCOMPLETE — but the
        # audit line reached no operator surface, so the degraded alert said
        # open positions "could be" unmonitored, sent the reader to /status,
        # and /status could not answer it either. None until a tick records
        # one: never having looked is not the same as having looked and found
        # the stops watched.
        self._last_position_watch: dict | None = None
        # {skipped, of, cap_s, at} for the most recent batch in which one or
        # more individual analyses exceeded their own cap. Distinct from the
        # phase timeout above: that one says the tick died, this one says a
        # dependency inside it is hanging — which is the thing that KILLS the
        # tick, and the thing an operator can actually act on. None until one
        # fires.
        self._last_analysis_timeout: dict | None = None
        # {phase: {last_s, peak_s, cap_s, at}} for phases that SUCCEEDED —
        # the headroom, not just the breach. Bounded by the phase-name count.
        self._phase_durations: dict[str, dict] = {}
        # {of, done, started} for the analyze batch in flight. Read by the
        # phase-timeout handler, which runs after the batch's frames are gone.
        self._analyze_progress: dict | None = None
        self._analyze_batch_seq: int = 0
        # Effective wall-clock throughput of the LAST analyze batch, and the
        # forecast it produces for the batch in flight. None until measured —
        # a forecast from a guessed rate is a fabricated number, and guessed
        # causes already shipped two wrong fixes for this exact phase.
        self._analyze_throughput: dict | None = None
        self._analyze_capacity: dict | None = None
        # Per-stage seconds summed across the current analyze batch.
        self._stage_totals: dict[str, float] | None = None
        # Reciprocal watch on the proactive monitor loop (attached by the
        # Telegram handler at start_monitor; None when Telegram is off).
        self._proactive_monitor = None
        self._monitor_stale_callback = None
        # None, NOT 0.0 — monotonic's epoch is boot time, so on a freshly
        # booted host `monotonic() - 0.0 < timeout` would silently suppress
        # the first check for a whole window (the documented sentinel trap;
        # caught in CI, whose runners boot seconds before the job).
        self._last_monitor_liveness_check: float | None = None
        # Throttle for the periodic SL/TP self-heal (re-place stops that went
        # missing DURING operation, not just at startup). monotonic seconds.
        self._last_sltp_verify_ts: float = 0.0
        self._SLTP_VERIFY_INTERVAL: float = 300.0  # 5 minutes
        self._LIVE_BALANCE_TTL: float = 30.0  # cache live balance for 30 seconds
        # H-05 FIX: track last known valid prices for WS sanity checks
        self._last_known_prices: dict[str, float] = {}
        # Watchdog: track when the FSM last changed state so _tick() can
        # detect and recover from stuck non-IDLE states.
        self._last_state_change: float = time.time()

        # Cross-asset correlation tracker
        from bot.core.cross_asset import CrossAssetTracker
        self.cross_asset = CrossAssetTracker()
        # Hand the analyzer's dark cross_asset voter its data source (votes
        # only when CROSS_ASSET_VOTER_ENABLED is flipped).
        self.analyzer.cross_asset_tracker = self.cross_asset

        # Slippage tracker. Wire it into the operator executor so realized
        # slippage (intended entry vs actual fill) is actually recorded — the
        # executor's record() call is a no-op until _slippage_tracker is set.
        from bot.core.slippage import SlippageTracker
        self.slippage = SlippageTracker()
        self.live_executor._slippage_tracker = self.slippage

        # Trade journal
        from bot.core.trade_journal import TradeJournal
        self.journal = TradeJournal()

        # Time-of-day edge filter
        self.time_of_day = TimeOfDayEdge()

        # Adaptive limit distance learner
        self.adaptive_limits = AdaptiveLimitDistance()

        # Hold-time analytics tracker
        from bot.core.smart_exits import HoldTimeAnalytics
        self.hold_analytics = HoldTimeAnalytics()
        # In live mode the card reads the operator's live closes, and the ones
        # already on the record are read back so a restart does not empty it.
        try:
            if CONFIG.is_live():
                self.hold_analytics.seed_from_closed(
                    list(self.live_executor._closed_trades))
        except Exception as _hs_exc:
            logger.debug("Hold-time seed from the live record skipped: %s", _hs_exc)

        # Smart scan scheduling
        #
        # _last_scan_time IS READ BY TELEGRAM and was, until now, NEVER WRITTEN.
        # It is the sole input to the interactive freshness gate — the thing
        # that lets a "Latest Signal" tap answer instantly from the background
        # sweep instead of running a 45s re-scan. `_background_scan_is_fresh`
        # returns False for `last_scan_time <= 0`, so the gate took its
        # never-scanned branch on every tap, on every deploy, since it shipped.
        # The feature's own test file calls that case
        # `test_never_scanned_is_not_fresh`; it was the only branch production
        # ever reached. See _record_sweep_complete.
        self._last_scan_time: float = 0.0
        # How long the last COMPLETED sweep took, wall-clock. None until one
        # finishes — the window that reads it must size itself off measurement
        # or fall back honestly, never off a guessed rate.
        self._last_sweep_duration_s: float | None = None
        self._current_scan_interval: float = CONFIG.scan_interval_seconds
        self._recent_atr_values: dict[str, float] = {}  # symbol -> latest ATR

        # Black-swan detector. It was written, unit-tested and referenced by two
        # consumers, and NOTHING EVER CONSTRUCTED IT — `engine.black_swan` did
        # not exist, so `api_bridge.py`'s /blackswan answered "not_initialized"
        # forever and `proactive_monitor._check_black_swan`'s
        # `hasattr(self.engine, 'black_swan')` was always False, returning [] on
        # every pass of the alert pipeline it is registered in. Same shape as the
        # rest of this audit: the code works, nothing reaches it.
        #
        # It OBSERVES ONLY. `halt_recommended` is surfaced, never acted on — no
        # caller halts on it today, and wiring an automatic halt would be a new
        # trading behaviour rather than the fix for a dead reference. Fed from
        # _analyze_signal; every call is wrapped so a detector fault can never
        # block a trade decision.
        self.black_swan = BlackSwanDetector()
        # The optional async swarm (behind its own flag) and the
        # observers `_transition` tells. The observers only READ a transition:
        # `_transition` stays the one place the FSM changes.
        self._swarm: Any = None
        self._transition_observers: list[Callable[[AgentState, AgentState, str], None]] = []

    # -- State management --

    def _compute_smart_scan_interval(self) -> float:
        """Dynamically adjust scan interval based on market volatility.

        High volatility → scan more frequently (min interval)
        Low volatility → scan less frequently (max interval)
        """
        if not CONFIG.adaptive.smart_scan_enabled:
            return CONFIG.scan_interval_seconds

        if not self._recent_atr_values:
            return CONFIG.scan_interval_seconds

        min_interval = CONFIG.adaptive.smart_scan_min_interval
        max_interval = CONFIG.adaptive.smart_scan_max_interval
        base = CONFIG.scan_interval_seconds

        # Count how many symbols have "hot" ATR (above their recent average)
        hot_symbols = 0
        for symbol, atr_pct in self._recent_atr_values.items():
            if atr_pct > 0.03:  # ATR > 3% of price = high vol
                hot_symbols += 1

        if hot_symbols >= 3:
            # Multiple volatile symbols = market-wide event, scan fast
            interval = min_interval
        elif hot_symbols >= 1:
            # Some volatility, moderate speed
            interval = base * 0.5
        else:
            # Quiet market, slow down
            interval = min(max_interval, base * 1.5)

        interval = max(min_interval, min(max_interval, interval))

        if abs(interval - self._current_scan_interval) > 10:
            audit(system_log,
                  f"Smart scan interval: {self._current_scan_interval:.0f}s \u2192 {interval:.0f}s "
                  f"(hot_symbols={hot_symbols})",
                  action="smart_scan", result="ADJUSTED")

        self._current_scan_interval = interval
        return interval

    async def get_exchange(self, category: str = "Crypto"):
        """Public accessor for the exchange instance (for skills that need OHLCV).

        Args:
            category: Asset category — "Crypto" uses spot, anything else uses futures.
        """
        if category != "Crypto":
            return await self.scanner._get_futures_exchange()
        return await self.scanner._get_exchange()

    async def get_futures_exchange(self):
        """Public accessor for the futures exchange instance."""
        return await self.scanner._get_futures_exchange()

    async def market_price(self, asset: str) -> Optional[float]:
        """The last price of the perp an order on ``asset`` is placed on.

        TRADE_MODE accepts "futures" and nothing else, so an order is always
        the perp. The scanner's clients are Bitget clients with spot and swap
        markets loaded, and asked for the recorded ``BTC/USDT`` they answer
        with the SPOT book, so the spelling is Bitget's perp mapping. On an
        executor for another venue this is still Bitget's perp, the market
        the analysis read; the executor reads its own venue again when it
        places. None when the ticker states no price; raises when the read
        failed.
        """
        from bot.core.venues import get_venue
        exchange = await self.get_exchange(_classify_symbol(asset))
        ticker = await exchange.fetch_ticker(get_venue("bitget").order_symbol(asset))
        return price_on_record(ticker.get("last") if isinstance(ticker, dict) else None)

    # -- Live equity cache --

    # _live_balance_cache, _live_balance_cache_ts, and _LIVE_BALANCE_TTL
    # are initialised in __init__() as instance attributes (M-13 fix).

    async def get_live_equity(self) -> Optional[dict]:
        """Fetch real exchange balance in LIVE mode (cached).

        Returns dict with 'equity', 'free', 'used', 'holdings' or None if
        not in live mode or fetch fails.
        """
        if not CONFIG.is_live():
            return None
        now = time.monotonic()
        if (now - self._live_balance_cache_ts) < self._LIVE_BALANCE_TTL and self._live_balance_cache:
            return self._live_balance_cache
        try:
            bal = await self.live_executor.fetch_balance()
            # A fresh authenticated read, not the cache above. A cache filled
            # before the boot preflight marked auth down is not a new check.
            self.note_venue_auth_reading(bal)
            if "error" not in bal or bal.get("total", 0) > 0:
                self._live_balance_cache = bal
                self._live_balance_cache_ts = now
                return bal
        except Exception as exc:
            # C2-55 FIX: log staleness so risk calculation accuracy is visible
            age_s = time.monotonic() - self._live_balance_cache_ts
            if self._live_balance_cache:
                system_log.warning(
                    "Live balance fetch failed (%s) — returning cached value (%.1fs old)",
                    exc, age_s,
                )
                if age_s > 300:
                    system_log.error("Balance cache is >5m stale — risk calculations may be wrong")
            else:
                system_log.debug("Live balance fetch failed (no cache): %s", exc)
        return self._live_balance_cache if self._live_balance_cache else None

    def _record_live_equity_day(self) -> str:
        """One live equity row per UTC day, from a reading fresh enough to
        state as current (`live_balance_cached`); a stale or absent cache
        records nothing. `bot/core/equity_record.py` keeps the file; it is
        what a live Sharpe will read. Returns the recorder's word."""
        from bot.core.equity_record import UNREADABLE, record_daily_equity
        reading = self.live_balance_cached()
        if reading is None:
            return UNREADABLE
        return record_daily_equity(reading, mode="live", source=CONFIG.exchange.venue)

    async def _record_daily_trend_book(self) -> str:
        """One row a UTC day of the book the daily trend sleeve would hold.

        The sleeve is a preset the live bot does not run; its paper record is
        this file, read on the schedule `docs/research/daily_trend_sleeve_prereg.md`
        fixes. A day already recorded is not scanned again; a board that could
        not be read records nothing. Returns the recorder's word.
        """
        from bot.core.daily_trend import NOT_ASKED, book_log_path, record_book
        from bot.core.equity_record import ALREADY, last_recorded_day
        from bot.core.strategy_scan import scan
        if last_recorded_day(book_log_path()) == datetime.now(UTC).date().isoformat():
            return ALREADY
        # The reading rides the futures connection the scan phase already
        # opened and opens none of its own: a tick whose scan reached no venue
        # (a test's stubbed scanner, a boot before the first scan) asks nothing
        # and says so, rather than building a client of its own here.
        if getattr(getattr(self, "scanner", None), "_futures_exchange", None) is None:
            return NOT_ASKED
        board = await scan(self, "daily trend")
        return record_book(board)

    async def _record_sleeve_paper_day(self) -> str:
        """One run a UTC day of the xsmom + BTC regime PAPER sleeve.

        Off unless ``SLEEVE_PAPER_ENABLED``: nothing is read or written. It
        places nothing (``bot/sleeve/paper.py``). A record that already holds
        the newest closed day is not fetched again. Like the daily trend book
        it rides the scan phase's public spot connection and opens none of its
        own, and a failed run is tried again no sooner than half an hour on.
        Returns the runner's word.
        """
        from bot.sleeve.paper import (
            ALREADY,
            DISABLED,
            NOT_ASKED,
            record_is_current,
            run_once,
            sleeve_paper_enabled,
        )
        if not sleeve_paper_enabled():
            return DISABLED
        if record_is_current():
            # The day is already on disk. Queue a call that a timed-out pass
            # never wrote, and retry an approved send that did not land.
            await self._announce_sleeve_call()
            return ALREADY
        now = time.monotonic()
        if now < getattr(self, "_sleeve_paper_next_try", 0.0):
            await self._announce_sleeve_call()
            return NOT_ASKED
        if getattr(getattr(self, "scanner", None), "_exchange", None) is None:
            await self._announce_sleeve_call()
            return NOT_ASKED
        self._sleeve_paper_next_try = now + 1800.0
        exchange = await self.scanner._get_exchange()
        outcome = (await run_once(exchange)).outcome
        await self._announce_sleeve_call()
        return outcome

    async def _announce_sleeve_call(self) -> bool:
        """Queue the sleeve's rebalance, and send calls an admin has approved.

        True when the current call is in the queue and an approved send did
        not fail for every group it tried. Off unless both sleeve switches
        are on. Nothing is posted that an admin has not approved. A group
        already sent is not sent again; a group whose send failed is tried
        on a later call, including after the day was recorded.
        """
        from bot.sleeve.channel_queue import sync_sleeve_calls
        try:
            return await sync_sleeve_calls(getattr(self, "_sleeve_call_callback", None))
        except Exception as exc:  # noqa: BLE001
            system_log.warning("Sleeve call not posted (%s)", type(exc).__name__)
            return False

    def live_balance_cached(self, max_age_s: float = 900.0) -> Optional[dict]:
        """The cached live balance ONLY when fresh enough to state as current.

        Five call sites read ``_live_balance_cache`` directly, and none of
        them consulted ``_live_balance_cache_ts``. get_live_equity() enforces
        its TTL on the FETCH side, but when fetches keep failing the
        timestamp stops advancing while the dict keeps its last value — and
        every direct reader then presents an hours-old number as the live
        account: the website's equity fallback, the /yield free-margin row,
        the admin card's "Available".

        None means "do not know". Downstream surfaces already render that
        honestly (unavailable / row omitted); a stale dollar figure they
        cannot detect at all. 900s default: generous against the ~60s tick
        cadence that refreshes the cache, far below the hours a dead venue
        connection can leave it dark.
        """
        if not self._live_balance_cache:
            return None
        # ts <= 0 means never stamped. This must be its own check: monotonic's
        # epoch is UNSPECIFIED, and on a freshly booted host it starts near
        # zero — so "monotonic() - 0.0" is NOT enormous by construction, it is
        # the host's uptime, and for the first max_age_s of uptime a
        # never-stamped cache would have read as fresh. CI's just-booted
        # runner caught exactly that.
        if self._live_balance_cache_ts <= 0.0:
            return None
        age = time.monotonic() - self._live_balance_cache_ts
        if age > max_age_s:
            return None
        return self._live_balance_cache

    def live_view(self, user_id: str = "", max_age_s: float = 900.0) -> dict:
        """The live account THIS caller may VIEW, with its cached balance — one reading.

        ``{"scope": "operator" | "own" | "none", "executor": LiveExecutor | None,
           "balance": dict | None, "total": float | None, "age_s": float | None}``

        The chat prompt builds its equity sentence, ACTIVE POSITIONS and RECENT
        CLOSED TRADES from this single reading, so the three can never describe
        two accounts. ``viewer_executor`` is the isolation guard: a caller the
        engine does not map to an account of their own, and who is not the
        operator, is ``"none"`` in either mode — never the operator's book,
        which is what ``self.engine.live_executor`` in the prompt builder
        handed every caller. The balance is the balance OF THE
        BOOK BEING DESCRIBED: the operator cache when the executor is the
        operator's, this user's own cache otherwise, each age-gated the way
        ``live_balance_cached`` gates the operator's (never stamped -> None,
        older than ``max_age_s`` -> None). ``total`` is ``_read_balance_total``
        of the balance, so ``{"total": None}`` and a dict with no ``total`` read
        as unavailable, not $0.00. ``age_s`` is set iff ``balance`` is.

        Sync and cache-only, because the prompt builder cannot await. The
        per-user cache is filled only by the async card/confirm paths and cleared
        on every close, so ``"own"`` with ``balance None`` is the ORDINARY state
        for a linked user — callers word it; they do not zero it. The
        system-context exception for ``""``/``"auto"`` lives in
        ``resolve_display_equity_sync``; the prompt builder never asks this
        with an empty id (the portfolio registry refuses one first).
        """
        ex = self.viewer_executor(user_id)
        if ex is None:
            return {"scope": "none", "executor": None, "balance": None,
                    "total": None, "age_s": None}
        if ex is self.live_executor:
            bal = self.live_balance_cached(max_age_s)
            age = (time.monotonic() - self._live_balance_cache_ts
                   if bal is not None else None)
            return {"scope": "operator", "executor": ex, "balance": bal,
                    "total": _read_balance_total(bal), "age_s": age}
        key = str(user_id)
        bal = self._user_live_balance_cache.get(key)
        ts = self._user_live_balance_cache_ts.get(key, 0.0)
        # Mirrors live_balance_cached: ts <= 0 is "never stamped" and must be
        # its own check (monotonic's epoch is unspecified — see that method).
        if not bal or ts <= 0.0:
            return {"scope": "own", "executor": ex, "balance": None,
                    "total": None, "age_s": None}
        age = time.monotonic() - ts
        if age > max_age_s:
            return {"scope": "own", "executor": ex, "balance": None,
                    "total": None, "age_s": None}
        return {"scope": "own", "executor": ex, "balance": bal,
                "total": _read_balance_total(bal), "age_s": age}

    def _invalidate_live_balance_cache(self) -> None:
        """Force a fresh balance fetch on the next equity check."""
        self._live_balance_cache = {}
        self._live_balance_cache_ts = 0.0
        # Per-user caches too: a close on any account may change that user's
        # equity, so drop them all and let the next check refetch.
        self._user_live_balance_cache.clear()
        self._user_live_balance_cache_ts.clear()

    async def get_user_live_equity(self, user_id: str = "") -> Optional[dict]:
        """LIVE exchange balance for the account THIS user's trade executes on.

        Operator/admin/auto/unattended, or per-user live OFF, or a user with no
        own keys (routed to operator) → the shared operator balance (identical to
        get_live_equity). A regular user under per-user live → THEIR OWN linked
        account's balance, fetched via their executor and cached per-user with the
        same TTL. On a failed fetch it returns None -- NOT the last cached value,
        which is past the TTL by construction and would size the next entry on a
        balance the venue stopped confirming. None is "unread", and the live risk
        gate refuses to size on it.
        """
        if not CONFIG.is_live():
            return None
        ex = self._executor_for(user_id)
        if ex is None:
            # A venue no executor is built for: no account to size against.
            return None
        # Operator path: per-user off, or auto/unattended, or the user has no
        # own keys (executor fell back to operator). Decided by EXECUTOR
        # IDENTITY, not by `_is_operator_user`: an operator who linked their
        # own keys trades on their own executor (`_executor_for` says so),
        # and the balance that sizes and describes that order is that
        # account's. The old `or self._is_operator_user(user_id)` clause
        # fetched the operator balance for them while nothing ever wrote
        # their own cache, so `live_view` — which reads the cache OF THE
        # BOOK it describes — answered "equity unavailable" for that operator
        # forever, however fresh the venue read was.
        if (ex is self.live_executor
                or not getattr(CONFIG, "per_user_live_enabled", False)
                or not user_id or user_id in ("auto", "")):
            return await self.get_live_equity()
        key = str(user_id)
        now = time.monotonic()
        ts = self._user_live_balance_cache_ts.get(key, 0.0)
        cached = self._user_live_balance_cache.get(key)
        if cached and (now - ts) < self._LIVE_BALANCE_TTL:
            return cached
        try:
            bal = await ex.fetch_balance()
            self.note_venue_auth_reading(
                bal, user_id=self.auth_account_id(ex, user_id))
            if "error" not in bal or bal.get("total", 0) > 0:
                self._user_live_balance_cache[key] = bal
                self._user_live_balance_cache_ts[key] = now
                return bal
        except Exception as exc:
            # `cached` here is OLDER than the TTL by construction (a fresh one
            # returned above), so handing it back sized the next entry on a
            # stale balance. None means unread, and the risk gate refuses.
            system_log.warning(
                "Per-user live balance fetch failed for %s: %s — balance unread, "
                "live sizing refused until a fresh read", user_id, exc)
        return None

    async def _live_recheck_context(self, user_id: str = "") -> "_LiveRecheck":
        """What the pre-execution re-check knows about the account THIS user's
        confirm will execute on, so it sizes and counts against the RIGHT one.

        Operator/default path is byte-identical to the prior inline logic (shared
        balance cache + operator exchange position count). A regular user under
        per-user live gets their OWN account's balance + open-position count.

        `available_usd` is the AVAILABLE margin off the SAME payload the equity
        came from. It is read here rather than fetched again by the bound: two
        reads of one balance in one confirm are two answers, and `size_bounds`
        is the only thing that consumes it.
        """
        if not CONFIG.is_live():
            return _LiveRecheck(None, None, None)
        ex = self._executor_for(user_id)
        if ex is None:
            # No executor for this caller's venue: nothing was read.
            return _LiveRecheck(None, None, None)
        # Executor identity decides, as in get_user_live_equity: the recheck
        # sizes and counts against the account the order will EXECUTE on.
        per_user = (
            ex is not self.live_executor
            and getattr(CONFIG, "per_user_live_enabled", False)
            and bool(user_id) and user_id not in ("auto", "")
        )
        if not per_user:
            # Operator path — preserves the exact prior behaviour.
            _bal = self.live_balance_cached() or {}
            live_eq = _bal.get("total")
            try:
                exchange_ct = await get_exchange_position_count(self)
                pending_ct = sum(
                    1 for p in self.live_executor.open_positions
                    if p.status == "pending_fill"
                )
                live_open = exchange_ct + pending_ct
            except Exception:
                live_open = len(self.live_executor.open_positions)
            return _LiveRecheck(live_eq, live_open,
                                size_bounds.available_from_balance(_bal),
                                _live_executor_mod.held_rows(
                                    self.live_executor.open_positions),
                                account=_executor_account(self.live_executor),
                                unrealized_usd=_bal.get("unrealized_pnl"),
                                equity_source=_bal.get("equity_source"))
        # Per-user regular path — the user's OWN account.
        bal = await self.get_user_live_equity(user_id)
        live_eq = bal.get("total", 0.0) if bal else None
        # open_positions already filters to open + pending_fill for this account.
        live_open = len(ex.open_positions)
        return _LiveRecheck(live_eq, live_open,
                            size_bounds.available_from_balance(bal or {}),
                            _live_executor_mod.held_rows(ex.open_positions),
                            account=_executor_account(ex),
                            unrealized_usd=(bal or {}).get("unrealized_pnl"),
                            equity_source=(bal or {}).get("equity_source"))

    @staticmethod
    def _critique_book(recheck_engine, rc: "_LiveRecheck", *, practice: bool = False):
        """The book the confirm path's self-critique counts: the one the risk
        re-check just read.

        ``practice`` is a confirm the practice branch will take: the re-check
        read the caller's own practice book through its engine, and so does
        this, in a live bot too. The live count below is read off an account
        a practice fill never touches.

        The critique's heat check ("N open positions, portfolio is hot") read
        `user_portfolios.combined_snapshot()`: every user's PRACTICE book,
        summed, in live mode too. So a live trade on a flat book lost 0.03 of
        confidence to somebody else's practice positions, and an auto-confirm
        that fell under the floor for it was rejected; and four real live
        positions never made the book "hot". Live, the count is the re-check's
        own count for the account this order executes on. A live confirm only
        reaches the critique after the re-check read that account's equity,
        and the count is read beside it, so it is a number here. Paper, it is
        the book the re-check's engine gates read.
        """
        if CONFIG.is_live() and not practice:
            from types import SimpleNamespace
            return SimpleNamespace(open_positions=rc.open_count)
        return recheck_engine.book_snapshot()

    def _own_account_order_authority(self, user_id, trade_id: str, idea, size_usd,
                                     executor):
        """The person's ENFORCE-mode Authority Envelope asked about THIS order,
        or None when the order is not one an envelope bounds.

        Asked on the live execute path for an order executing on a person's
        OWN account: the executor is not the shared operator one (IDENTITY
        decides -- an operator who linked their own keys trades on their own
        executor, and an enforce envelope bound for that id is asked like
        anyone's; an auto confirm and an unattended one resolve to the shared
        executor by `_executor_for`'s first rule, so no clause about the
        caller is needed here and none is written) and the person has an
        envelope bound in enforce mode. A store that cannot say whether one is
        bound REFUSES, by the exception's class: in doubt, deny, which is the
        envelope's own rule. `size_usd` is the final margin, and the venue is
        the executor's own, else the person's active venue. The one call site
        sits past the paper return and past the no-executor refusal, so
        neither is guarded again here.
        """
        if executor is self.live_executor:
            return None
        from bot.guardian.order_authority import OrderAuthorization, authorize_order
        try:
            from bot.guardian.user_authority_store import get_user_authority_store
            enforcing = get_user_authority_store().is_enforcing(user_id)
        except Exception as exc:
            return OrderAuthorization(
                False, [f"the Authority Envelope store could not be read ({type(exc).__name__})"],
                False)
        if enforcing is not True:
            return None
        venue = str(getattr(getattr(executor, "_venue", None), "id", "") or "")
        if not venue:
            try:
                from bot.core.exchange_credentials import get_credential_store
                venue = str(get_credential_store().get_venue(user_id) or "")
            except Exception:
                venue = ""
        return authorize_order(str(user_id), trade_id, idea, margin=size_usd,
                               executor=executor, venue=venue)

    def _per_user_margin_cap(self, user_id) -> Optional[float]:
        """Operator-set max margin (USD) for THIS user's live trade, or None.

        Only applies under per-user live to a regular (non-operator) user — the
        operator/admin trade the operator account under the global micro caps.
        Tighten-only: the caller folds it into the existing position cap with a
        min(), so it can only REDUCE the size the risk engine already sized and
        capped. None (no cap set) → no change.

        FAIL-CLOSED: a store that cannot answer RAISES, and the confirm-time
        re-check that asks first refuses the trade with it. This read
        `except Exception: return None` -- "a store hiccup → None", a cap that
        vanished at DEBUG -- and a user store that failed to load answers
        exactly that way for every cap the file held, under the open live
        policy that ships on. No cap the operator set is read as no cap set.
        """
        if not getattr(CONFIG, "per_user_live_enabled", False):
            return None
        if not user_id or user_id in ("auto", "") or self._is_operator_user(user_id):
            return None
        store = getattr(self, "_user_store", None)
        if store is None:
            return None
        cap = store.max_margin(user_id)
        return cap if (cap is not None and cap > 0) else None

    def _outcome_regime(self, symbol: str) -> str:
        """Best-available market regime to tag a closed-trade outcome with.

        Prefer the analyzer's actual detected regime for this symbol (a real
        value like TREND_UP / RANGE). The risk engine's _current_regime stays
        "UNKNOWN" unless REGIME_SIZING_ENABLED (the regime→sizing bridge is
        gated), so tagging outcomes with it stored "UNKNOWN" for every trade
        while setup-expectancy looks up by the analyzer's real regime — the keys
        never matched and the nudge was permanently zero (deep-audit medium).
        Tolerates symbol-format differences; falls back to _current_regime."""
        try:
            regimes = getattr(getattr(self, "analyzer", None), "_current_regimes", None)
            if regimes:
                reg = regimes.get(symbol)
                if reg is None and symbol:
                    nsym = normalize_symbol(symbol)
                    reg = regimes.get(nsym) or next(
                        # A copy: the analyzer adds symbols on the scan
                        # lane's thread while a close reads here.
                        (v for k, v in list(regimes.items()) if normalize_symbol(k) == nsym),
                        None)
                if reg is not None:
                    val = getattr(reg, "value", reg)
                    if val:
                        return str(val)
        except Exception:
            pass
        return str(getattr(self.risk, "_current_regime", "") or "")

    def _venue_of_closed_position(self, pos, user_id: str = "") -> str:
        """Which venue did this live close happen on?

        Asked in three places, most specific first, because each later source is
        a weaker claim than the one before it:

        1. the position itself, if the executor stamped it;
        2. the executor that owns this caller — it was constructed with its
           venue and is the thing that placed the order;
        3. the venue the credential store calls this user's ACTIVE one.

        Falls back to the default rather than to empty, because every trade this
        bot has actually placed went to Bitget and an unlabelled record would
        make a real trade look like one from an unknown venue. That is a safe
        answer TODAY and stops being one the moment a second venue can trade —
        at which point this must become a stamp on the position, not a guess
        made after the fact. `docs/MULTI_VENUE_RISK_SPLIT.md` §Phase 2.
        """
        v = str(getattr(pos, "venue", "") or "").strip().lower()
        if v:
            return v
        try:
            ex = self._executor_for(user_id)
            v = str(getattr(ex, "venue", "") or "").strip().lower()
            if v:
                return v
        except Exception:
            pass
        try:
            from bot.core.exchange_credentials import get_credential_store
            v = str(get_credential_store().get_venue(user_id) or "").strip().lower()
            if v:
                return v
        except Exception:
            pass
        return "bitget"

    def journal_live_close(self, pos, user_id: str = "") -> None:
        """Write one live close into the trade journal, or write nothing.

        A close the venue could not price (``pnl_usd is None``) is not a
        $0 trade. It stays out of the journal, and the weekly review's gap
        still counts the executor row. The same rule the paper path does
        not need: a paper close always has a pnl.

        Resolved BEFORE the journal write, and guarded separately, because
        the first version called the venue resolver inline — so anything it
        raised was swallowed by the fail-open ``except`` and the whole trade
        went unrecorded. A missing label must never cost the record.

        Does not feed the loss breakers. ``_on_live_position_closed`` does
        that after this returns, and the exchange-direct Close button
        journals through here without starting to.
        """
        try:
            _venue = self._venue_of_closed_position(pos, user_id)
        except Exception:
            _venue = "bitget"
        try:
            _jpnl = getattr(pos, "pnl_usd", None)
            if _jpnl is not None:
                _opened = entered_at(pos)
                _closed = getattr(pos, "closed_at", None)
                _hold = ((_closed - _opened).total_seconds() / 3600.0
                         if _opened and _closed else 0.0)
                self.journal.record_trade(
                    trade_id=getattr(pos, "trade_id", "") or "",
                    symbol=getattr(pos, "symbol", ""),
                    direction=str(getattr(pos, "direction", "") or ""),
                    strategy_type=getattr(pos, "strategy_type", "") or "",
                    entry_price=float(getattr(pos, "entry_price", 0) or 0),
                    # `close_price` is the LivePosition field; `exit_price` is
                    # the paper Trade's name for it. Reading only the second
                    # journaled exit=0.0 for EVERY live close — the attribute
                    # does not exist on a LivePosition, so getattr answered its
                    # default — under a test whose fake carried both names.
                    exit_price=_journal_exit_price(pos),
                    stop_loss=float(getattr(pos, "stop_loss", 0) or 0),
                    take_profit=float(getattr(pos, "take_profit", 0) or 0),
                    quantity=_journal_quantity(pos),
                    pnl=float(_jpnl),
                    regime=self._outcome_regime(getattr(pos, "symbol", "")),
                    holding_hours=_hold,
                    exit_reason=str(getattr(pos, "close_reason", "") or ""),
                    venue=_venue,
                    user_id=str(user_id or ""),
                )
        except Exception as _j_exc:
            logger.debug("Journal record skipped for live close: %s", _j_exc)

    def _on_live_position_closed(self, pos, user_id: str = "",
                                 executor=None) -> None:
        """Handle live position close: invalidate cache + set SL cooldown.

        ``user_id`` identifies the account that closed the trade (the operator
        executor passes "" — the default — so behaviour is unchanged; per-user
        executors pass their own id). It routes the account-level loss breakers
        to the RIGHT risk engine (audit C1): without it, a per-user live trader's
        realized losses were recorded against the operator engine, so their own
        daily-loss / drawdown / streak breakers never tripped and the operator's
        breakers absorbed every user's losses.

        ``executor`` is the executor that closed it, bound at wiring, so the
        learning row's ``mode`` reads that account's venue (a demo close is not
        a live one). Absent, the row reads ``"live"`` and claims no venue.
        """
        self._invalidate_live_balance_cache()
        _eq_iso = False
        _eq_sym = str(getattr(pos, "symbol", "") or "")
        _eq_record: Optional[Callable[[float, str], None]] = None
        try:
            from bot.core.equity_bucket import (
                crypto_learning_isolated as _eq_isolated,
            )
            from bot.core.equity_bucket import (
                record_bucket_close as _eq_record_fn,
            )
            _eq_iso = _eq_isolated(_eq_sym)
            _eq_record = _eq_record_fn
        except Exception:
            _eq_iso = False
            _eq_record = None

        # ── Close the learning loop's WRITE side ──────────────────────────
        # Record the realized outcome as a complete, queryable experience record
        # (symbol + direction + regime + pnl). Done ALWAYS (not gated by the
        # adaptive-confidence flag) so history accumulates and is ready the moment
        # an operator opts in. Cheap append; fail-open.
        _pnl = getattr(pos, "pnl_usd", None)
        _mode = None
        try:
            if _pnl is not None and not _eq_iso:
                # Asked once. A second call would ask the venue sandbox again,
                # and the close tests count that ask. An equity close, while
                # that bucket is on, stays out of this write.
                _mode = decision_mode(executor, live=True)
                _dir = getattr(pos, "direction", "")
                if hasattr(_dir, "value"):
                    _dir = _dir.value
                self.learning.record_closed_outcome(
                    symbol=getattr(pos, "symbol", ""),
                    direction=_dir if isinstance(_dir, str) else "",
                    pnl_result=float(_pnl),
                    market_regime=self._outcome_regime(getattr(pos, "symbol", "")),
                    trade_id=getattr(pos, "trade_id", ""),
                    mode=_mode,
                )
        except Exception as _lo_exc:
            logger.debug("Learning outcome record skipped: %s", _lo_exc)
        # The scorecard record. Separate from decision memory on purpose:
        # record_closed_outcome is what the confidence nudge trains on, and
        # this row is not. It does not refit a learner and it does not propose.
        # The equity bucket stays out of it too, same as the write above.
        try:
            if _pnl is not None and not _eq_iso:
                if _mode is None:
                    _mode = decision_mode(executor, live=True)
                _dir = getattr(pos, "direction", "")
                if hasattr(_dir, "value"):
                    _dir = _dir.value
                _strategy = getattr(pos, "strategy_type", "")
                self.learning.record_scored_outcome(
                    symbol=getattr(pos, "symbol", "") if isinstance(
                        getattr(pos, "symbol", ""), str) else "",
                    direction=_dir if isinstance(_dir, str) else "",
                    pnl_result=_pnl,
                    strategy=_strategy if isinstance(_strategy, str) else "",
                    market_regime=self._outcome_regime(getattr(pos, "symbol", "")),
                    trade_id=getattr(pos, "trade_id", "") if isinstance(
                        getattr(pos, "trade_id", ""), str) else "",
                    mode=_mode,
                    source="demo_outcome" if _mode == "demo" else "live_outcome",
                )
        except Exception as _sc_exc:
            logger.debug("Scored outcome record skipped: %s", _sc_exc)
        # ── Trade journal (audit CRITICAL, same shape as the breakers below)
        # The journal was written from ONE place: the paper portfolio's
        # check_stops loop. In pure-live mode the paper portfolio is never
        # updated — the exchange is the source of truth — so `closed` there is
        # always empty and the journal never received a single entry. The
        # comment beside that call already said "Live closes already record
        # via _on_live_position_closed", and this function did no such thing:
        # a claim the code did not enforce, sitting next to the code that
        # would have had to enforce it.
        #
        # Live effect: /portfolio showed 104 trades and five recent closes
        # while /journal said "No trades in the last 7 days" — two operator
        # surfaces flatly contradicting each other, on 2026-07-30.
        #
        # Fail-open like every other recorder on this path: a journal write
        # must never cost a close its breaker feed below. The class call,
        # not `self.journal_live_close`, so a stub engine the close tests
        # build still reaches the method.
        RuneClawEngine.journal_live_close(self, pos, user_id)
        # ── Hold-time analytics ─────────────────────────────────────────────
        # Fed from the paper book's close loop alone until now, so in live
        # mode `/holdtime` never left "insufficient data". The operator's own
        # closes only: the card is the operator's, and a per-user account's
        # trades are not theirs to read there.
        try:
            if not user_id:
                self.hold_analytics.record_live_close(pos)
        except Exception as _ht_exc:
            logger.debug("Hold-time record skipped for live close: %s", _ht_exc)
        # ── Feed the ACCOUNT-LEVEL loss breakers (audit CRITICAL) ──────────
        # In pure-live mode the paper portfolio is never updated, so the
        # consecutive-loss breaker, live-performance governor, equity throttle
        # and the daily-loss / drawdown gates would never see real losses.
        # Route each live realized close into the OWNING account's risk engine
        # (risk_for(user_id)) so those account-level protections engage on the
        # right account: the operator engine for operator/auto closes ("" id),
        # and the user's OWN engine for a per-user live close (audit C1). With
        # PER_USER_LIVE_ENABLED off, risk_for always returns the operator engine
        # — byte-identical to before.
        #
        # A close nobody could price is not a loss and feeds none of those,
        # but it starts the SAME account's post-loss wait: the engine-wide
        # pause used to cover it for every account at once, and that pause
        # belongs to the operator's book alone now (`_check_open_positions`).
        try:
            _rpnl = getattr(pos, "pnl_usd", None)
            if _rpnl is not None:
                # The stated notional turns the P&L into the per-close return
                # the live VaR proxy reads; an unstated one records no return.
                # That keyword stays the basis expression on every close. An
                # equity close still counts toward the daily-loss accumulator
                # and does not enter the streak or the windows; the flag is
                # passed only when it is on, so a crypto close is the same call
                # it was.
                _eq_flag = {"isolated_equity": True} if _eq_iso else {}
                self.risk_for(user_id).record_live_trade_result(
                    float(_rpnl),
                    notional=_live_executor_mod.position_size_basis(pos)[1],
                    **_eq_flag)
                if _eq_iso and _eq_record is not None:
                    _eq_record(float(_rpnl), _eq_sym)
            elif not _eq_iso:
                self.risk_for(user_id).note_unpriced_close()
        except Exception as _rr_exc:
            logger.debug("Live risk-result record skipped: %s", _rr_exc)
        # ── Guardian Flight Recorder: close the decision→outcome loop ───────
        # Append an OUTCOME event keyed to this position's trade_id (the same id
        # the DecisionRecord was sealed under) so a decision links to its
        # realised fill / PnL / close. Best-effort, fail-open: a recorder error
        # can never affect the close path.
        try:
            from bot.guardian.flight_recorder import outcome_event_payload
            self.audit_chain.append("OUTCOME", outcome_event_payload(pos))
            self._sync_flight_records()
        except Exception as _fo_exc:
            logger.debug("Flight-record outcome append skipped: %s", _fo_exc)
        # Auto-refit the learners every N closed outcomes (gated, fail-open).
        # Keeps calibration/voter/expectancy fresh without a manual /calibration
        # refit. Only updates persisted learner state — never changes a decision
        # unless the learners' own application flags are on.
        try:
            if not _eq_iso and CONFIG.analyzer.learning_auto_refit_enabled:
                self._auto_refit.note_closed_trade(getattr(self, "analyzer", None))
        except Exception as _ar_exc:
            logger.debug("Learning auto-refit skipped: %s", _ar_exc)
        # If closed adversely (SL / stop / liquidation), set a per-symbol cooldown
        # to prevent immediate re-entry.  A liquidation ("LIQUIDATED") is the most
        # adverse close of all, so it must arm the cooldown too.
        close_reason = getattr(pos, "close_reason", "") or ""
        _cr = close_reason.upper()
        if not _eq_iso and ("SL" in _cr or "STOP" in _cr or "LIQUID" in _cr):
            sym_key = normalize_symbol(getattr(pos, "symbol", ""))
            if sym_key:
                self._symbol_cooldowns[sym_key] = (
                    time.monotonic() + self._symbol_cooldown_seconds
                )
                logger.info(
                    "Symbol cooldown set: %s blocked for %ds after SL hit",
                    sym_key, int(self._symbol_cooldown_seconds))

        # ── Per-symbol loss-streak cooldown ────────────────────────────────
        # The account-wide consecutive-loss streak (RiskEngine) decays on ANY
        # win, so a symbol that keeps losing stays fully eligible as long as
        # OTHER symbols occasionally win. This tracks consecutive losses PER
        # SYMBOL (same decay-on-win / no-change-on-breakeven logic) and, once
        # a symbol hits the threshold, arms a much longer cooldown by reusing
        # _symbol_cooldowns — the SAME dict/check the post-SL cooldown above
        # uses, already wired into _analyze_signal's early pre-analysis guard.
        if not _eq_iso and CONFIG.risk.symbol_loss_streak_enabled:
            try:
                _streak_sym = normalize_symbol(getattr(pos, "symbol", ""))
                _streak_pnl = getattr(pos, "pnl_usd", None)
                if _streak_sym and _streak_pnl is not None:
                    _streak_pnl = float(_streak_pnl)
                    if _streak_pnl < 0:
                        streak = self._symbol_loss_streaks.get(_streak_sym, 0) + 1
                        self._symbol_loss_streaks[_streak_sym] = streak
                        if streak >= CONFIG.risk.symbol_loss_streak_threshold:
                            _existing_expiry = self._symbol_cooldowns.get(_streak_sym, 0)
                            _new_expiry = (time.monotonic()
                                           + CONFIG.risk.symbol_loss_streak_cooldown_seconds)
                            self._symbol_cooldowns[_streak_sym] = max(_existing_expiry, _new_expiry)
                            # Reset so it takes a fresh run of losses to re-trip
                            # once this cooldown clears, rather than tripping
                            # again on the very next loss.
                            self._symbol_loss_streaks[_streak_sym] = 0
                            audit(system_log,
                                  f"Symbol loss-streak cooldown armed: {_streak_sym} "
                                  f"({streak} consecutive losses) blocked for "
                                  f"{int(CONFIG.risk.symbol_loss_streak_cooldown_seconds)}s",
                                  action="symbol_loss_streak", result="COOLDOWN_ARMED",
                                  data={"symbol": _streak_sym, "streak": streak})
                    elif _streak_pnl > 0:
                        self._symbol_loss_streaks[_streak_sym] = max(
                            0, self._symbol_loss_streaks.get(_streak_sym, 0) - 1)
                    # pnl == 0 (breakeven): no change, matching the account-wide streak.
            except Exception as _sls_exc:
                logger.debug("Symbol loss-streak tracking skipped: %s", _sls_exc)

        # Public mind-stream: operator-account closes only (user_id "" is the
        # operator executor; per-user closes carry that user's id and stay
        # private). The feed is served to anonymous readers, so the close is
        # told in percent of margin and never in dollars (`close_event`).
        try:
            from bot.core.agent_feed import FEED, close_event
            if not user_id:
                _fev = close_event(
                    getattr(pos, "symbol", ""), getattr(pos, "pnl_usd", None),
                    _live_executor_mod.position_size_basis(pos)[0],
                    getattr(pos, "close_reason", ""))
                if _fev is not None:
                    FEED.emit("trade_close", **_fev)
        except Exception as _feed_exc:
            logger.debug("Agent feed close event skipped: %s", _feed_exc)

        # Push real live state to the website dashboard. The paper portfolio's
        # close callback (_on_trade_close_composite, above) already does this
        # for paper trades; live closes never reached the website at all before
        # this, so the dashboard showed paper/default data for live users.
        try:
            self._sync_live_state_to_website()
        except Exception as _sync_exc:
            logger.debug("Live website sync skipped: %s", _sync_exc)

    def _sync_live_state_to_website(self) -> None:
        """Push the agent's live record to the website (fire-and-forget).

        `/api/bot/sync` REPLACES the agent's rows with what is sent here: the
        open positions, the newest closes (`countable` drops what is not a
        trade) and the equity. A closed-trade record that could not be read
        in full is not sent at all (`record_unreadable`).
        """
        from bot.utils.website_sync import record_unreadable, sync_in_background

        executor = self.live_executor
        if record_unreadable(executor):
            return

        def _open_dict(pos) -> dict:
            return {
                "asset": pos.symbol,
                "direction": pos.direction,
                "entry_price": pos.entry_price,
                "quantity": pos.quantity,
                "commission": pos.commission or 0,
                "pattern": pos.signal_type,
                "stop_loss": pos.stop_loss,
                "take_profit": pos.take_profit,
                # When the POSITION opened: a limit entry that rested before
                # it filled was not held while it rested.
                "opened_at": entered_at(pos),
                # These are the live executor's own rows, so the website's copy
                # (and the share card built from it) may say LIVE. Read by
                # `website_sync._book_of`; the paper book's rows carry the same
                # flag as `TradeExecution.is_paper`.
                "is_paper": False,
            }

        def _closed_dict(pos) -> dict:
            d = _open_dict(pos)
            # None, not `or 0`, for a close nobody priced: live_executor writes
            # None on purpose and the website's `winStats` counts an unpriced
            # close as its own outcome, so `or 0` here published it as a
            # measured break-even. The equity below follows the same rule.
            d["exit_price"] = pos.close_price
            d["pnl"] = pos.pnl_usd
            d["closed_at"] = pos.closed_at
            # Read by `countable` (orphans, unfilled orders); not on the wire.
            d["trade_id"] = pos.trade_id
            d["close_reason"] = pos.close_reason
            return d

        # Positions only. `open_positions` lists resting limit orders too, and
        # the website published one as a held position -- an entry nothing
        # had filled at, with a P&L measured from it.
        positions = [_open_dict(p) for p in executor.open_positions
                     if getattr(p, "status", None) == "open"]
        closed = [_closed_dict(p) for p in executor.closed_positions[-50:]]
        # Truthful equity: in LIVE mode with an empty balance cache this must
        # send None (website renders "unavailable"), never the paper baseline
        # that get_effective_equity() silently falls back to.
        equity, _eq_src = self.resolve_display_equity_sync()
        # No user id: the AGENT's record, and the website decides whose rows.
        sync_in_background(equity, positions, closed)

    def _intent_engine_caps(self) -> dict:
        """The authoritative engine caps a compiled policy is clamped against
        (so a policy can only tighten). Missing caps are simply omitted — except
        the tradable universe, which is ALWAYS present and ``None`` when it
        could not be read, because "not supplied" and "could not read" are
        different answers and only the second should say so on the card."""
        caps = {
            "tradable_symbols": _tradable_base_symbols(),
            "max_position_pct": getattr(CONFIG.risk, "max_position_pct", None),
            "max_symbol_exposure_pct": getattr(CONFIG.risk, "max_symbol_exposure_pct", None),
            "max_portfolio_exposure_pct": getattr(CONFIG.risk, "max_portfolio_exposure_pct", None),
            "max_open_positions": getattr(CONFIG.risk, "max_open_positions", None),
            "min_confidence": getattr(CONFIG.risk, "min_confidence", None),
            "min_risk_reward": getattr(CONFIG.risk, "min_risk_reward", None),
            "max_daily_loss_pct": getattr(CONFIG.risk, "max_daily_loss_pct", None),
            "max_drawdown_pct": getattr(CONFIG.risk, "max_drawdown_pct", None),
        }
        return {k: v for k, v in caps.items() if v is not None}

    def _load_intent_policy_onto(self, engine, owner: str = "operator") -> Optional[dict]:
        """Guardian Intent Compiler: compile the on-disk intent policy against the
        live caps and bind it to ``engine``. Fail-open: any error (flag off,
        missing/invalid file, compile fault) leaves the engine with NO policy, so
        this can never block startup or a trade. Returns the compiled policy (or
        None). Path: INTENT_POLICY_PATH env, default config/intent_policy.json.
        """
        try:
            if not getattr(CONFIG.risk, "intent_policy_enabled", False):
                engine.set_intent_policy(None)
                return None
            import json as _json
            import os as _os
            from bot.guardian import intent_policy as _ip
            path = self._intent_policy_path()
            if not _os.path.exists(path):
                engine.set_intent_policy(None)
                return None
            with open(path, "r", encoding="utf-8") as fh:
                spec = _json.load(fh)
            policy = _ip.compile_policy(spec, self._intent_engine_caps())
            engine.set_intent_policy(policy)
            system_log.info(
                "Guardian intent policy loaded (%s): %s · mode=%s · %d rule(s)%s",
                owner, policy.get("policy_id"), policy.get("mode"),
                len(policy.get("rules", [])),
                (" · warnings: " + "; ".join(policy["warnings"])) if policy.get("warnings") else "")
            return policy
        except Exception as exc:
            logger.debug("Intent policy load skipped (%s): %s", owner, exc)
            try:
                engine.set_intent_policy(None)
            except Exception:
                pass
            return None

    def reload_intent_policy(self) -> Optional[dict]:
        """Re-read + recompile the operator intent policy onto the live engine
        (e.g. after editing the file or flipping shadow→enforce). Fail-open."""
        return self._load_intent_policy_onto(self.risk, owner="operator")

    def _intent_policy_path(self) -> str:
        """The operator's intent policy file: INTENT_POLICY_PATH, else
        config/intent_policy.json, anchored to the repository so the loader,
        the authoring write and the mode flip all read the file the operator
        wrote wherever the process was launched from. The one definition; the
        loader asks it too."""
        return str(env_repo_path("INTENT_POLICY_PATH", "config/intent_policy.json"))

    def write_intent_policy(self, policy: dict) -> Optional[dict]:
        """Guardian Intent authoring: persist a compiled policy to disk and
        reload it onto the live engine. Returns the BOUND policy (what the risk
        gate will actually consult) — ``None`` when nothing bound (e.g. the
        ``INTENT_POLICY_ENABLED`` flag is off, so it is saved-but-dormant until
        the operator enables + restarts). Fail-open: a write/reload fault raises
        so the caller can surface it, but never leaves the engine half-bound.
        """
        path = self._intent_policy_path()
        atomic_write_json(path, policy, indent=2, sort_keys=False)
        return self.reload_intent_policy()

    def set_intent_policy_mode(self, mode: str) -> Optional[dict]:
        """Flip the on-disk policy's mode (off | shadow | enforce) and reload.
        Returns the bound policy (or None). Raises if there is no policy file."""
        import json as _json
        import os as _os
        if mode not in ("off", "shadow", "enforce"):
            raise ValueError(f"invalid mode {mode!r}")
        path = self._intent_policy_path()
        if not _os.path.exists(path):
            raise FileNotFoundError("no intent policy to change")
        with open(path, "r", encoding="utf-8") as fh:
            spec = _json.load(fh)
        spec["mode"] = mode
        return self.write_intent_policy(spec)

    def clear_intent_policy(self) -> bool:
        """Remove the on-disk policy and unbind it from the live engine.
        Returns True if a policy file was removed. Fail-open."""
        import os as _os
        path = self._intent_policy_path()
        removed = False
        try:
            if _os.path.exists(path):
                _os.remove(path)
                removed = True
        finally:
            try:
                self.risk.set_intent_policy(None)
            except Exception:
                pass
        return removed

    def _emit_policy_decision(self, recheck, trade_id: str, symbol: str, user_id: str = "") -> None:
        """Guardian: seal a first-class POLICY_DECISION event (the Policy Decision
        Record) on the tamper-evident chain when a compiled policy was consulted
        for this trade — logged whether the trade executed or was rejected, so the
        policy's verdict is provable independently of the DECISION outcome.
        Best-effort, fail-open — never affects a trade."""
        try:
            pol = getattr(recheck, "intent_policy", None)
            if not pol:
                return
            payload = dict(pol)
            payload["decision_id"] = trade_id
            payload["symbol"] = symbol
            self.audit_chain.append("POLICY_DECISION", payload, actor=str(user_id or "operator"))
        except Exception as exc:
            logger.debug("Policy decision record skipped: %s", exc)

    def firewall_scan(self, text: str, source: str = "chat", user_id: str = "") -> Optional[dict]:
        """Guardian Prompt-Injection & Transaction Firewall: scan inbound
        chat-action text for manipulation shapes and seal a FIREWALL verdict on
        the tamper-evident chain.

        TELEMETRY-FIRST + fail-open. Returns the compact verdict dict (``risk``,
        ``score``, ``categories``, ``excerpt``, …) so the caller can decide whether
        to warn/refuse, or ``None`` when the firewall is disabled or the scan is a
        no-op. The scan itself never raises and never blocks — enforcement is the
        caller's gated choice. Only non-clean verdicts (or hidden-char smuggling)
        are recorded, to keep the chain signal-dense.
        """
        try:
            if not getattr(CONFIG.risk, "guardian_firewall_enabled", False):
                return None
            if not text or not str(text).strip():
                return None
            from bot.guardian import firewall as _fw
            verdict = _fw.verdict_payload(text, source=source, user_id=user_id)
            if verdict.get("risk", "none") != "none" or verdict.get("hidden_chars"):
                try:
                    self.audit_chain.append("FIREWALL", verdict, actor=str(user_id or "chat"))
                except Exception as exc:
                    logger.debug("Firewall verdict record skipped: %s", exc)
            return verdict
        except Exception as exc:
            logger.debug("Firewall scan skipped (%s): %s", source, exc)
            return None

    def _twin_positions(self, user_id: str = "") -> Optional[list]:
        """Normalise the live book into the plain dicts the pure Digital Twin
        consumes: symbol, direction, entry, qty, cost/margin, leverage, and the
        correlation group (for correlated shocks). Operator book by default; a
        specific user's executor when ``user_id`` is given. Fail-open — a bad
        position is skipped, never fatal."""
        ex = self._user_executors.get(user_id) if user_id else self.live_executor
        if ex is None:
            ex = self.live_executor
        # None vs []: "nobody could read the book" and "the book is empty" are
        # different facts, and both callers printed the SECOND one for both.
        # An absent executor, or one whose open_positions raises, is not a
        # flat account — it is an unanswered question, and /twin and /sentinel
        # answered it with "no open positions to stress-test".
        if ex is None:
            return None
        try:
            _raw = getattr(ex, "open_positions", None)
        except Exception:
            return None
        if _raw is None:
            return None
        out: list = []
        for pos in _raw:
            try:
                symbol = getattr(pos, "symbol", "?")
                try:
                    group = self.risk._correlation_group(symbol)
                except Exception:
                    group = "*"
                out.append({
                    "symbol": symbol,
                    "direction": getattr(pos, "direction", "LONG"),
                    "entry": getattr(pos, "entry_price", None),
                    "qty": getattr(pos, "quantity", None),
                    "cost_usd": getattr(pos, "cost_usd", None),
                    "leverage": getattr(pos, "leverage", 1),
                    "group": group,
                })
            except Exception:
                continue
        return out

    def run_digital_twin(self, user_id: str = "") -> Optional[dict]:
        """Guardian Portfolio Digital Twin: stress-test the current book against
        parametric price shocks and (when enabled) seal a TWIN verdict on the
        tamper-evident chain.

        Read-only foresight + fail-open: it never proposes, blocks, or alters a
        trade. Returns the full stress report (``scenarios``, ``worst``, ``risk``,
        ``fragile``) so a caller (e.g. the admin ``/twin`` command) can render it,
        or ``None`` when there is nothing to simulate. The TWIN chain event is
        written only when ``GUARDIAN_DIGITAL_TWIN_ENABLED`` is on — the simulation
        itself always runs, since it is pure and touches nothing."""
        try:
            from bot.guardian import digital_twin as _dt
            positions = self._twin_positions(user_id)
            if positions is None:
                return None          # book unreadable — the caller must say so
            if not positions:
                # Genuinely flat, and a flat book IS assessable. Returning None
                # for it too is what let the card print "no open positions"
                # over a crash.
                return dict(_FLAT_BOOK)
            # None, never 0.0. A zero equity makes every stress scenario a
            # 0% drawdown and the whole run reports risk "none" — the calmest
            # verdict there is, on the screen that exists to say how bad
            # things could get, assembled from a balance nobody read.
            try:
                equity = self.get_effective_equity(user_id)
            except Exception:
                equity = None
            report = _dt.run(positions, equity)
            if getattr(CONFIG.risk, "guardian_digital_twin_enabled", False):
                try:
                    payload = _dt.twin_payload(positions, equity)
                    self.audit_chain.append("TWIN", payload, actor=str(user_id or "operator"))
                except Exception as exc:
                    logger.debug("Twin verdict record skipped: %s", exc)
            return report
        except Exception as exc:
            logger.debug("Digital twin skipped: %s", exc)
            return None

    def run_risk_sentinel(self, user_id: str = "") -> Optional[dict]:
        """Guardian Systemic Risk Sentinel: assess intra-book crowding /
        concentration and (when enabled) seal a SENTINEL verdict on the
        tamper-evident chain.

        Read-only telemetry + fail-open: it never proposes, blocks, or alters a
        trade. Returns the crowding assessment (``concerns``, ``risk``,
        ``top_group``, ``net_bias``) so a caller (e.g. the admin ``/sentinel``
        command) can render it, or ``None`` when there is nothing to assess. The
        SENTINEL chain event is written only when ``GUARDIAN_RISK_SENTINEL_ENABLED``
        is on — the assessment itself always runs, since it is pure."""
        try:
            from bot.guardian import risk_sentinel as _rs
            positions = self._twin_positions(user_id)
            # Same split the escape agent already makes below: None is "could
            # not read the book", [] is "read it, nothing in it". Crowding
            # across an empty book really is no crowding.
            if positions is None:
                return None
            if not positions:
                # Assessed and returned, but NOT sealed — mirroring the twin
                # above. Crowding across an empty book really is none, so the
                # caller gets a real report; there is nothing to attest to the
                # tamper-evident chain, and sealing an empty verdict on every
                # call is noise in the one log that must stay readable.
                return _rs.analyze([])
            report = _rs.analyze(positions)
            if getattr(CONFIG.risk, "guardian_risk_sentinel_enabled", False):
                try:
                    payload = _rs.sentinel_payload(positions)
                    self.audit_chain.append("SENTINEL", payload, actor=str(user_id or "operator"))
                except Exception as exc:
                    logger.debug("Sentinel verdict record skipped: %s", exc)
            return report
        except Exception as exc:
            logger.debug("Risk sentinel skipped: %s", exc)
            return None

    def run_escape_agent(self, user_id: str = "") -> Optional[dict]:
        """Guardian Universal Escape Agent: build a safe, ordered emergency-exit
        PLAN for the current book and (when enabled) seal an ESCAPE plan on the
        tamper-evident chain.

        PLAN-ONLY + read-only + fail-open: this never closes anything. It ranks
        the book by escape urgency (liquidation proximity × exposure) so the most
        dangerous positions are unwound first, and names the existing execution
        primitive to use. Returns the plan (``steps``, ``risk``, ``recommended``)
        so a caller (e.g. the admin ``/escape`` command) can render it, or ``None``
        when there is nothing to unwind. The ESCAPE chain event is written only
        when ``GUARDIAN_ESCAPE_ENABLED`` is on — the planning itself always runs,
        since it is pure. Execution stays with ``flatten_all_positions`` /
        ``close_all_positions`` / ``emergency_halt_all``."""
        try:
            from bot.guardian import escape_agent as _ea
            # FLAT AND FAILED WERE BOTH `None`, and the caller rendered None
            # as "no open positions to unwind" — so a planner fault produced an
            # all-clear. An empty book is now the planner's own flat document
            # (ok=True, "nothing to unwind"); None is reserved for the `except`
            # arm below, i.e. "could not tell", which the card renders as a
            # failure rather than as an empty book.
            positions = self._twin_positions(user_id)
            if positions is None:
                # `_twin_positions` can now say "unreadable" as well as
                # "empty". Falling into plan([]) for it would re-enter the
                # exact defect the note above records as fixed.
                return None
            if not positions:
                return _ea.plan([])
            report = _ea.plan(positions)
            if getattr(CONFIG.risk, "guardian_escape_enabled", False):
                try:
                    payload = _ea.escape_payload(positions)
                    self.audit_chain.append("ESCAPE", payload, actor=str(user_id or "operator"))
                except Exception as exc:
                    logger.debug("Escape plan record skipped: %s", exc)
            return report
        except Exception as exc:
            logger.debug("Escape agent skipped: %s", exc)
            return None

    def guardian_status(self, user_id: str = "") -> dict:
        """Guardian console: one read-only snapshot of the whole safety layer —
        the evidence chain's health, the intent policy's state, the firewall's
        arming, and the live book's foresight (Digital Twin), crowding (Risk
        Sentinel) and unwind urgency (Escape Agent), plus which modules are armed.

        PURE READ + fail-open. Crucially it calls the *pure* Guardian modules
        directly (not the ``run_*`` helpers), so opening the console NEVER seals a
        chain event — a status view has no side effects. Every section degrades to
        a safe default on error, so the console can never raise."""
        status: dict = {
            "flags": {
                "intent_policy": bool(getattr(CONFIG.risk, "intent_policy_enabled", False)),
                "firewall": bool(getattr(CONFIG.risk, "guardian_firewall_enabled", False)),
                "firewall_block": bool(getattr(CONFIG.risk, "guardian_firewall_block_high", False)),
                "digital_twin": bool(getattr(CONFIG.risk, "guardian_digital_twin_enabled", False)),
                "risk_sentinel": bool(getattr(CONFIG.risk, "guardian_risk_sentinel_enabled", False)),
                "escape": bool(getattr(CONFIG.risk, "guardian_escape_enabled", False)),
            },
            "chain": {"length": 0, "ok": None, "tip": ""},
            "policy": None,
            # EVERY FAIL-OPEN DEFAULT ON THIS CONSOLE POINTED AT "SAFE".
            # The book assessment below is wrapped in try/except, and
            # `_twin_positions` returns [] for an unreadable book as well as a
            # flat one — so a console that could assess nothing reported
            # `posture: "none"`, the calmest reading it has, about a book it
            # never read. None means unknown here, and stays unknown all the
            # way to `posture` below.
            "twin": {"risk": None, "position_count": None},
            "sentinel": {"risk": None},
            "escape": {"risk": None},
            "posture": None,
        }
        # Evidence chain — length + tip cheaply; verification is best-effort.
        try:
            status["chain"]["length"] = self.audit_chain.get_chain_length()
            entries = self.audit_chain.get_entries(limit=1)
            status["chain"]["tip"] = entries[-1].entry_hash if entries else ""
            try:
                ok, _problems = self.audit_chain.verify(str(self.audit_chain._path))
                status["chain"]["ok"] = bool(ok)
            except Exception:
                pass
        except Exception:
            pass
        # Intent policy summary (what the risk gate would consult).
        try:
            status["policy"] = self._intent_policy_summary()
        except Exception:
            pass
        # Live-book assessments — the PURE modules, no chain writes.
        try:
            positions = self._twin_positions(user_id)
            if positions:
                from bot.guardian import digital_twin as _dt
                from bot.guardian import escape_agent as _ea
                from bot.guardian import risk_sentinel as _rs
                # See run_digital_twin: 0.0 here manufactured the "none" that
                # the comment below congratulates itself for not defaulting to
                # — one layer lower, in the value rather than in the default.
                try:
                    equity = self.get_effective_equity(user_id)
                except Exception:
                    equity = None
                twin = _dt.run(positions, equity)
                # `.get(k, "none")` turned an assessor that answered nothing
                # into one that answered "calm". `.get(k)` leaves absent absent.
                status["twin"] = {"risk": twin.get("risk"),
                                  "position_count": twin.get("position_count")}
                status["sentinel"] = {"risk": _rs.analyze(positions).get("risk")}
                status["escape"] = {"risk": _ea.plan(positions).get("risk")}
            else:
                # A genuinely flat book IS assessable and its risk really is
                # "none". That is a different fact from the None defaults
                # above, which survive only when the read or the assessment
                # RAISED — the case that used to report the calmest posture
                # there is about a book nobody managed to look at.
                #
                # `_twin_positions` is itself fail-open and returns [] for an
                # unreadable book too, so this branch is not a perfect
                # discriminator. Probing the executor to close that gap was
                # tried and removed: it coupled this to executor internals to
                # buy a case nothing demonstrated, and the try/except already
                # covers every fault that actually raises.
                status["twin"] = {"risk": "none", "position_count": 0}
                status["sentinel"] = {"risk": "none"}
                status["escape"] = {"risk": "none"}
        except Exception as exc:
            logger.debug("Guardian status book assessment skipped: %s", exc)
        # Overall posture = worst live-book risk across the three assessments.
        try:
            # `order.get(r, 0)` ranked anything unrecognised — including a
            # missing assessment — as the SAFEST input, so `max` would discard
            # it in favour of any real reading. An unknown is not a low risk;
            # it is the absence of a reading, and the posture says so rather
            # than quietly reporting the worst of what happened to work.
            order = {"none": 0, "low": 1, "medium": 2, "high": 3}
            reads = [status["twin"]["risk"], status["sentinel"]["risk"],
                     status["escape"]["risk"]]
            known = [r for r in reads if r in order]
            if not known:
                status["posture"] = None
            else:
                worst = max(known, key=lambda r: order[r])
                # A worst-of over a partial set is a partial answer. Say so
                # rather than presenting it as the whole book's posture.
                status["posture"] = worst
                status["posture_partial"] = len(known) < len(reads)
        except Exception:
            pass
        return status

    def _sync_flight_records(self) -> None:
        """Guardian Flight Recorder: push recent joined decision records + the
        engine-verified chain status to the website (fire-and-forget, fail-open).

        Telemetry only — never blocks, delays, or alters a trade. Reads the
        existing audit chain, joins DECISION↔OUTCOME, runs the authoritative
        ``verify()`` (the engine holds the file and the exact canonical hashing),
        and ships the last N records so the web can render and re-check them.
        """
        try:
            from bot.guardian.flight_recorder import (
                assemble_flight_records, assemble_incident_records)
            from bot.utils.website_sync import sync_flight_records_in_background

            entries = self.audit_chain.get_entries(limit=400)
            records = assemble_flight_records(entries, limit=50)
            incidents = assemble_incident_records(entries, limit=40)
            ok, problems = self.audit_chain.verify(str(self.audit_chain._path))
            tip = entries[-1].entry_hash if entries else ""
            chain = {
                "ok": bool(ok),
                "length": self.audit_chain.get_chain_length(),
                "tip_hash": tip,
                "problems": (problems or [])[:5],
            }
            try:
                gstatus = self.guardian_status()
            except Exception:
                gstatus = None
            sync_flight_records_in_background(
                records, chain, self._intent_policy_summary(), gstatus, incidents)
        except Exception as _fr_exc:
            logger.debug("Flight-record sync skipped: %s", _fr_exc)

    def _intent_policy_summary(self) -> Optional[dict]:
        """Compact, read-only view of the active operator intent policy for the
        website (the enforceable artifact is bot-side). None when no policy is
        bound. Fail-open — never raises into the sync path."""
        try:
            pol = self.risk.get_intent_policy()
            if not pol:
                return None
            return {
                "policy_id": pol.get("policy_id"),
                "label": pol.get("label"),
                "mode": pol.get("mode"),
                "compiled_hash": pol.get("compiled_hash"),
                "rules": pol.get("rules", []),
                "warnings": pol.get("warnings", []),
                "source_text": pol.get("source_text", ""),
                "enabled": bool(getattr(CONFIG.risk, "intent_policy_enabled", False)),
            }
        except Exception:
            return None

    def _push_scan_summary_to_website(self, signals: list) -> None:
        """Push a fresh regime/circuit-breaker/key-call summary every
        autonomous scan cycle (fire-and-forget, fail-open).

        _build_scan_payload's circuit_breaker section (equity, net_pnl,
        win_rate, trades, open positions, rules) only ever reads from
        engine.risk / engine.portfolio / live exchange data -- it does not
        actually need the caller's `results` list to be shaped like the
        manual /scan command's own lightweight scanner output. Calling it
        with an empty list still yields an accurate, real circuit-breaker
        section; only regime/entry_cards/key_call would stay placeholder,
        so this derives a real regime + key_call from BTC's own signal in
        the autonomous scanner's output (a different shape: .symbol/.price/
        .change_pct_24h/.momentum_score, not the manual scanner's .sym/.rsi).
        """
        from bot.skills.scan_skill import _build_scan_payload
        from bot.utils.website_sync import sync_scan_in_background

        # `scanned=False`: this push ran NO scan, so the entry cards and the
        # per-symbol tags are omitted rather than sent empty. Sent empty, the
        # ingest's wholesale replace wiped the last manual /scan's cards within
        # a cycle and the panel read the absence as the risk gate screening
        # setups out -- a claim about a control this push never consulted.
        payload = _build_scan_payload([], self, scanned=False)
        btc_sig = next(
            (s for s in (signals or []) if normalize_symbol(getattr(s, "symbol", "")).startswith("BTC")),
            None,
        )
        if btc_sig is not None:
            momentum = getattr(btc_sig, "momentum_score", 0.0) or 0.0
            change = getattr(btc_sig, "change_pct_24h", 0.0) or 0.0
            if momentum > 0.15 or change > 1.5:
                label, score = "BULLISH", min(momentum, 1.0)
            elif momentum < -0.15 or change < -1.5:
                label, score = "BEARISH", max(momentum, -1.0)
            else:
                label, score = "NEUTRAL", momentum
            payload["regime"] = {
                "label": label, "score": round(score, 2),
                "gate": getattr(btc_sig, "price", 0.0) or 0.0,
                "long_short": "", "funding": "",
            }
        # The autonomous scanner returns the strongest movers, not a fixed
        # BTC row. A healthy non-empty cycle can therefore contain no BTC.
        # Leaving _build_scan_payload([], scanned=False)'s placeholder in that
        # case made the live website say "No scan data available" beside a
        # fresh heartbeat and a real 20-symbol scan. Prefer BTC for the market
        # context when present; otherwise describe the first measured result.
        def _finite_measurement(raw: object) -> float | None:
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                return None
            return float(raw)

        reference_sig = btc_sig or next(iter(signals or []), None)
        if reference_sig is not None:
            ref_symbol = (
                getattr(reference_sig, "symbol", "")
                or getattr(reference_sig, "asset", "")
                or "Top signal"
            )
            # A missing figure is not a flat market. 0.0 still prints: that
            # is a measured change. None, or an attribute the row does not
            # carry, is named unread.
            momentum = _finite_measurement(getattr(reference_sig, "momentum_score", None))
            change = _finite_measurement(getattr(reference_sig, "change_pct_24h", None))
            change_text = "24h change unread" if change is None else f"24h change: {change:+.2f}%"
            momentum_text = "momentum unread" if momentum is None else f"momentum {momentum:+.2f}"
            payload["key_call"] = (
                f"<b>Autonomous scan</b> — {len(signals)} pairs scanned this cycle\n"
                f"{ref_symbol} {change_text} | {momentum_text}\n"
                f"Scanned at {datetime.now(UTC).strftime('%H:%M UTC')}"
            )
        payload["config"] = self._build_strategy_config_summary()
        sync_scan_in_background(payload)

    def _build_strategy_config_summary(self) -> dict:
        """Real (not fabricated) strategy/risk knobs for the website's
        STRATEGY / LOGIC page -- every value here reads directly from the
        same CONFIG/RUNTIME the engine itself trades against.
        """
        from bot.config import RUNTIME

        st = CONFIG.strategy_types
        return {
            "mode": "LIVE" if CONFIG.is_live() else "PAPER",
            "min_confidence": CONFIG.risk.min_confidence,
            "max_open_positions": CONFIG.risk.max_open_positions,
            "max_daily_loss_pct": CONFIG.risk.max_daily_loss_pct,
            "max_drawdown_pct": CONFIG.risk.max_drawdown_pct,
            "symbol_loss_streak_enabled": CONFIG.risk.symbol_loss_streak_enabled,
            "adaptive_threshold_enabled": CONFIG.adaptive.adaptive_threshold_enabled,
            "auto_confirm_threshold": round(RUNTIME.auto_confirm_threshold, 2),
            "strategy_types": {
                st_name: {
                    "min_confidence": st.get_min_confidence(st_name),
                    "time_close_hours": st.get_time_close_hours(st_name),
                    "time_warn_hours": st.get_time_warn_hours(st_name),
                }
                for st_name in ("scalp", "intraday", "swing", "position")
            },
        }

    def _executor_for(self, user_id: str = "", venue: str = ""):
        """Return the LiveExecutor that should place THIS caller's live order.

        Default (PER_USER_LIVE_ENABLED off): ALWAYS the shared operator executor
        — byte-identical to before. When per-user live trading is enabled AND the
        caller is a real human user (not '' / 'auto') who has linked + decryptable
        keys, returns that user's OWN executor (created lazily, cached, rebuilt if
        the user's key changes). If per-user is on but the user has no usable
        credentials, falls back to the operator executor so behaviour never
        silently breaks — eligibility enforcement is a Phase 5 access-policy
        concern layered on top, not here.

        A NAMED ``venue`` IS THE VENUE, and it never falls back. This used to
        overwrite its own ``venue`` argument with the user's stored active
        venue before reading it, so every caller that asked for a particular
        venue — the multi-venue router's per-venue margin read and the
        executor it then routes the order to, and ``/venues``' open-position
        check — got the active venue's executor whatever it named. And when
        the user's ACTIVE keys were unusable it returned the OPERATOR's
        executor for a request naming another venue, which is an order routed
        to the operator's account. With a venue named, this answers that
        venue's executor or None; only the unnamed ask keeps the fallback.
        """
        if not getattr(CONFIG, "per_user_live_enabled", False):
            return self.live_executor
        # Auto-trade ('auto') and unattended ('') paths run on the operator
        # account, not an individual user's.
        if not user_id or user_id in ("auto", ""):
            return self.live_executor
        from bot.core.venue_key import is_split, normalize_venue
        requested = str(venue or "").strip()
        active = "bitget"
        try:
            from bot.core.exchange_credentials import get_credential_store
            _store = get_credential_store()
            active = getattr(_store, "get_venue", lambda _u: "bitget")(user_id)
            if requested:
                venue = normalize_venue(requested)
                if not venue:
                    logger.warning("Per-user executor: %r is not a venue this bot "
                                   "trades — no executor for %s", requested, user_id)
                    return None
                creds = _store.get_for_venue(user_id, venue)
            else:
                creds = _store.get(user_id)
                venue = active
        except Exception as exc:
            if requested:
                logger.warning("Per-user executor: %s credentials for %s could not "
                               "be read (%s) — no executor, and never the operator's",
                               requested, user_id, exc)
                return None
            logger.warning("Per-user executor: credential lookup failed for %s: %s "
                           "— using operator executor", user_id, exc)
            creds = None
            venue = "bitget"
        if not creds:
            if requested:
                return None
            return self.live_executor
        # ONE ACCOUNT, ONE EXECUTOR. Keys found to open the operator's own
        # Bitget account (`check_operator_account_links`) build no second
        # executor for it: two executors on one account took each other's
        # orders for strangers, with no stop on record (8 October). The
        # operator's own ask is the operator's book, which IS that account;
        # anyone else's gets none, and never the operator's.
        if venue == "bitget" and str(user_id) in getattr(self, "_operator_account_users", ()):
            return self.live_executor if self._is_operator_user(user_id) else None
        # MULTI-VENUE, Phase 4 (SHADOW). Record where this order WOULD go if
        # the user's venue selection were being routed on, without changing
        # where it actually goes. This is the entire point of a shadow mode —
        # the decision is observable against real traffic before an order
        # reaches a venue it has never reached before — and it is also what
        # makes the selection module REACHABLE. A resolver nothing calls is
        # indistinguishable from one that does not work, and its passing tests
        # say nothing about production (tests/test_no_new_unreachable_modules).
        #
        # Best-effort by construction: an observation must never be able to
        # stop an order that would otherwise have been placed.
        try:
            from bot.core.venue_selection import routing_decision
            _rd = routing_decision(user_id)
            if _rd.get("venues") or _rd.get("dropped"):
                audit(system_log,
                      f"Venue routing ({_rd['mode']}) for user {user_id}: "
                      f"{_rd['reason']}",
                      action="venue_routing", result=_rd["mode"].upper(),
                      data={"user": str(user_id), "mode": _rd["mode"],
                            "selected": list(_rd["venues"]),
                            "dropped": list(_rd["dropped"]),
                            "effective": list(_rd["effective"])})
        except Exception as exc:
            logger.debug("venue routing observation skipped for %s: %s",
                         user_id, exc)
        # MULTI-VENUE: a split venue gets its OWN executor, keyed the same way
        # `_user_risk` is (Phase 2) so `_halt_all_venues_for` can already parse
        # it. Crucially these live in the SAME dict as the single-venue ones,
        # because `_all_live_executors()` iterates `.values()` — so flatten,
        # the emergency kill switch, SL/TP monitoring and reconciliation all
        # cover every venue by construction rather than by remembering to.
        # That is the property §3 calls the safety core; making it structural
        # is the only way it survives someone editing one of those loops.
        try:
            from bot.core.venue_key import is_split
            _rv = str(venue).strip().lower() if is_split(venue) else ""
        except Exception:
            _rv = ""
        if _rv and not requested:
            creds_v = None
            try:
                creds_v = _store.get_for_venue(user_id, _rv)
            except Exception as exc:
                logger.warning("Per-venue executor: %s credentials unreadable "
                               "for %s: %s", _rv, user_id, exc)
            if not creds_v:
                # No usable keys for the venue we were asked to route to. This
                # must NOT quietly become "use the default venue" — that places
                # a trade somewhere the caller did not ask for. The caller
                # checks for None and refuses.
                return None
            creds, venue = creds_v, _rv
        # ONLY A DRIVEN VENUE GETS AN EXECUTOR. /connect stores keys for every
        # venue `exchange_credentials` knows, and this used to build an
        # executor for whichever one the store recorded — OKX, Gate and KuCoin
        # among them, whose adapters send a COIN quantity where those venues
        # count CONTRACTS (3000 DOGE went out as 3,000,000 on OKX). None here,
        # for the named ask and the unnamed one alike: the unnamed ask's
        # fallback is the OPERATOR's executor, and a user's order placed on the
        # operator's account because their own venue was refused is the one
        # answer that cannot be right. Checked before the cache, so no executor
        # built by an older process outlives the rule.
        from bot.core.venues import per_user_execution_refusal
        _refusal = per_user_execution_refusal(venue)
        if _refusal:
            self._note_execution_refusal(user_id, venue, _refusal)
            return None
        key = f"{_rv}/{user_id}" if _rv else str(user_id)
        ex = self._user_executors.get(key)
        # Rebuild if absent or the user's credentials changed (e.g. re-/connect,
        # or switched venue). Full-dict compare is venue-agnostic — Hyperliquid
        # records have no api_key.
        if ex is None or (ex._credentials or {}) != creds:
            from bot.core.venue_key import executor_state_dir
            _reader = bool(getattr(self, "_state_persistence_detached", False))
            # ONE USER, ONE VENUE, ONE BOOK. A split venue's executor keeps its
            # positions and closed trades under data/venue/{venue}/; before
            # this, every venue's executor for a user wrote the SAME two files
            # and the second venue's first save erased the first venue's book.
            # The pre-split file is the ACTIVE venue's (the only executor that
            # ever built without a venue named), so it moves there — before
            # ANY executor for this user is built, whichever venue is asked
            # for, or the default venue's executor would load it first and
            # manage another exchange's positions. A reader moves nothing.
            if not _reader and is_split(active):
                self._move_legacy_executor_book(user_id, normalize_venue(active))
            ex = LiveExecutor(user_id=user_id, credentials=creds, venue=venue,
                              state_dir=executor_state_dir(venue))
            if not _reader:
                ex.claim_loaded_rows()
            # Capture this user's id in the callback (default-arg avoids the
            # late-binding closure trap) so a per-user live close feeds THAT
            # user's risk engine, not the operator's (audit C1).
            ex.on_position_closed = (
                lambda pos, uid=user_id, ex=ex: self._on_live_position_closed(
                    pos, uid, executor=ex))
            # _risk_engine here only forwards INFRASTRUCTURE warnings (feed
            # staleness etc.), which are shared market-level state — keep it on
            # the operator engine. Per-user ACCOUNT breakers are routed via the
            # close callback above (risk_for(uid)), not this handle.
            ex._risk_engine = self.risk
            # Share the same WS feed as the operator executor (market data is not
            # per-user) so degradation uses real price-staleness, not the shadow clock.
            ex._ws_feed = self.ws_feed
            # Record realized slippage into the shared tracker (no-op until set).
            ex._slippage_tracker = getattr(self, "slippage", None)
            # NB3: apply this user's pinned leverage (reduce-only vs the operator
            # cap; None → operator default). Never blocks binding. A store that
            # could not be read binds UNREAD, never None: None is the operator
            # default, the LOOSEST a reduce-only preference resolves to, and
            # the executor that held it kept it for its whole life. UNREAD is
            # read again at order time and sized at the tightest a preference
            # can be while it still cannot be read.
            from bot.core import user_leverage_store as _lev_store
            try:
                ex._user_leverage_pref = _lev_store.get(user_id)
            except Exception:
                ex._user_leverage_pref = _lev_store.UNREAD
            self._user_executors[key] = ex
            audit(system_log, f"Per-user live executor bound for user {user_id}",
                  action="per_user_executor", result="BOUND", data={"user": key})
        return ex

    def _note_execution_refusal(self, user_id: str, venue: str, sentence: str) -> None:
        """Remember why ``user_id`` has no executor, and audit it ONCE per venue.

        `_executor_for` is asked on every confirm, every balance read and every
        rehydrate, and one sentence repeated on each is how a log stops being
        read. The sentence is kept for `execution_refusal`, so the confirm that
        is refused says the venue's reason rather than a re-check crash.
        """
        refusals = self.__dict__.setdefault("_execution_refusals", {})
        said = self.__dict__.setdefault("_execution_refusals_said", set())
        refusals[str(user_id)] = f"{sentence} Nothing was placed."
        if (str(user_id), str(venue)) in said:
            return
        said.add((str(user_id), str(venue)))
        audit(system_log,
              f"No per-user executor for user {user_id} on {venue}: {sentence}",
              action="per_user_executor", result="REFUSED",
              level=logging.WARNING,
              data={"user": str(user_id), "venue": str(venue)})

    def execution_refusal(self, user_id: str = "") -> Optional[str]:
        """Why this caller's live order has no account to go to, or None.

        Asks `_executor_for` — the one place the rule is applied — and hands
        back the sentence it recorded when it answered None.
        """
        if self._executor_for(user_id) is not None:
            return None
        refusals = self.__dict__.get("_execution_refusals", {})
        return refusals.get(str(user_id)) or (
            "no account of yours this bot can place an order on. Nothing was placed.")

    def _move_legacy_executor_book(self, user_id: str, venue: str) -> None:
        """Move ``user_id``'s pre-split executor book to ``venue``'s directory.

        Best-effort and audited: a move that fails leaves the files where they
        were, which is the state every build before this one ran on.
        """
        from bot.core.live_executor import move_legacy_user_book
        from bot.core.venue_key import executor_state_dir
        try:
            moved = move_legacy_user_book(user_id, executor_state_dir(venue))
        except Exception as exc:
            logger.warning("Legacy executor book for %s not moved to %s: %s",
                           user_id, venue, exc)
            return
        if moved:
            audit(system_log,
                  f"Moved user {user_id}'s pre-split live book to {venue}: it was "
                  f"written before the venue was part of the path, by the "
                  f"executor for their active venue",
                  action="per_user_executor", result="BOOK_MOVED",
                  data={"user": str(user_id), "venue": venue, "files": moved})

    def balance_view_executor(self, user_id: str = ""):
        """Return the LiveExecutor for a READ-ONLY balance view of the caller's
        OWN account (used by /livebalance).

        Unlike _executor_for — which gates on PER_USER_LIVE_ENABLED because it
        places orders — viewing your own balance is read-only and must work the
        moment you /connect (it is the very same read-only balance check that
        /connect itself runs to validate the keys). So this resolver ignores the
        live-trading flag:

          - caller has decryptable linked (/connect) credentials -> a per-user
            executor bound to THEIR account (their explicit choice to link it);
          - the OPERATOR otherwise -> the shared operator executor (the global
            CONFIG.exchange account, which is theirs);
          - anybody else -> None, in both modes (`viewer_executor` gives the
            reason the shared account is the operator's alone). This was the
            operator's executor for every caller without readable keys, so under per-user live a viewer's
            /livebalance printed the operator's balance, positions and realized
            P&L in dollars as their own, and in either mode a linked user whose
            keys stopped decrypting (or whose store could not be asked) was
            shown the operator's account under "your balance". The card reads
            `live_account_absence` for None.

        These view-only executors are cached in a dedicated dict, NOT in
        _user_executors, so they are never picked up by all_executors() (the
        monitoring / reconciliation / close loops). A view-only account has no
        bot-placed positions to manage while per-user live trading is off.
        """
        if not user_id or user_id in ("auto", ""):
            return self.live_executor
        operator = self._is_operator_user(user_id)
        try:
            from bot.core.exchange_credentials import get_credential_store
            _store = get_credential_store()
            creds = _store.get(str(user_id))
            venue = getattr(_store, "get_venue", lambda _u: "bitget")(str(user_id))
        except Exception as exc:
            logger.warning("balance_view_executor: credential lookup failed for "
                           "%s: %s", user_id, type(exc).__name__)
            creds, venue = None, "bitget"
        # The shared account is the operator's and nobody else's, in either
        # mode. Keys that will not decrypt, and a store nobody could ask, are
        # not a reason to show anyone the operator's account either: that
        # person may have an account of their own, and showing them somebody
        # else's as theirs is the one answer that cannot be right.
        fallback = self.live_executor if operator else None
        if not creds:
            return fallback
        key = str(user_id)
        from bot.utils.bounded import touch
        touch(self._balance_view_executors, key)   # most recently viewed last (LRU)
        ex = self._balance_view_executors.get(key)
        # Rebuild if absent or the user's credentials changed (venue-agnostic
        # full-dict compare — Hyperliquid records have no api_key).
        if ex is None or (ex._credentials or {}) != creds:
            # The venue's own book, as the trading executor keeps it. A view
            # moves and claims nothing: it is a reader of that book.
            from bot.core.venue_key import executor_state_dir
            try:
                _state_dir = executor_state_dir(venue)
            except ValueError:
                return fallback
            replaced = ex
            ex = LiveExecutor(user_id=user_id, credentials=creds, venue=venue,
                              state_dir=_state_dir)
            # Share the operator WS feed (market data is not per-user). No
            # on_position_closed / risk wiring: this executor never trades.
            ex._ws_feed = self.ws_feed
            self._keep_balance_view(key, ex, replaced)
        return ex

    #: Most view-only executors kept. Each is a full LiveExecutor with its
    #: own exchange client and market table, built for anyone with linked
    #: keys who opens a balance, and the dict had no bound: one per such user
    #: for the life of the process. Sixteen is a choice, not a measurement:
    #: a view evicted is rebuilt on its owner's next look, at the cost of one
    #: more client and market load.
    _BALANCE_VIEW_CAP = 16
    #: Seconds an evicted or replaced view waits before its client is closed,
    #: so a read already holding it finishes on an open client.
    _BALANCE_VIEW_CLOSE_GRACE_S = 120.0

    def _keep_balance_view(self, key: str, ex, replaced=None) -> None:
        """Store ``ex`` as ``key``'s view, hold the views to
        `_BALANCE_VIEW_CAP` (least recently viewed first), and close every
        executor that leaves: the one ``ex`` replaced after a credential
        change, which used to be dropped with its client still open, and any
        the cap evicts."""
        from bot.utils.bounded import evict_oldest
        views = self._balance_view_executors
        views[key] = ex
        leaving = [replaced] if replaced is not None and replaced is not ex else []
        leaving += [old for _k, old in evict_oldest(views, self._BALANCE_VIEW_CAP)]
        for old in leaving:
            self._close_view_later(old)

    def _close_view_later(self, ex) -> None:
        """Close a view executor's client after the grace, off this call.
        With no running loop there is nothing to schedule on; the executor
        is released with its last reference."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        grace = self._BALANCE_VIEW_CLOSE_GRACE_S

        async def _close() -> None:
            await asyncio.sleep(grace)
            try:
                await ex.close()
            except Exception as exc:
                logger.debug("balance view close failed: %s", type(exc).__name__)

        closers: Optional[set] = getattr(self, "_view_closers", None)
        if closers is None:
            closers = set()
            self._view_closers = closers
        task = loop.create_task(_close())
        closers.add(task)
        task.add_done_callback(closers.discard)

    def set_live_auth_status(self, ok: bool, detail: str = "",
                             user_id: str = "") -> None:
        """Record whether ACCOUNT ``user_id`` ("" = operator) currently
        authenticates with its venue.

        When an account is marked NOT ok, new live ENTRIES on it are halted
        (``live_auth_healthy`` returns False and the pre-execute gate refuses to
        open) — but open positions keep being monitored and closed. Set down by
        the boot credential preflight and the per-user auth sweep. A later
        positive balance read clears that latch (``note_venue_auth_reading``);
        a failed read does not. Logs the transition loudly so a
        recovery/regression is visible."""
        key = str(user_id or "")
        prev = self._live_auth_ok.get(key, True)
        self._live_auth_ok[key] = bool(ok)
        self._live_auth_detail[key] = str(detail or "")
        who = key or "operator"
        if prev and not ok:
            logger.critical(
                "Live auth DOWN for account '%s': %s — NEW live entries halted "
                "until authentication is restored (open positions still "
                "monitored).", who, detail)
        elif ok and not prev:
            logger.info("Live auth restored for account '%s' — live entries "
                        "resume.", who)

    def live_auth_healthy(self, user_id: str = "") -> bool:
        """True unless ACCOUNT ``user_id`` has been marked as failing venue auth.
        Unknown accounts default True (allow) so nothing is blocked until a probe
        or a live auth error actually reports a failure — fail-open on detection,
        fail-closed only on a confirmed failure."""
        return self._live_auth_ok.get(str(user_id or ""), True)

    def live_auth_probed(self, user_id: str = "") -> bool:
        """Whether ACCOUNT ``user_id`` has ever had its venue auth CHECKED.

        ``live_auth_healthy`` answers True for an account nobody has probed,
        which is the right default for a DETECTOR (block only on a confirmed
        failure) and the wrong answer for a READINESS question. The boot
        credential preflight returns early when SIMULATION_MODE is set, so on a
        sim-booted bot no key has ever been tried — and 'never tested' read as
        'healthy' is what let /golive announce live trading over credentials
        that had never been near the venue.

        Separating the two is the whole fix: see bot/core/live_readiness.py.
        """
        return str(user_id or "") in self._live_auth_ok

    def auth_account_id(self, executor, user_id: str = "") -> str:
        """The account key venue auth is stored under for this order.

        The operator's executor is ``""``, whatever id the caller carried.
        An unattended confirm passes ``user_id="auto"``. That string is not
        an account: the preflight writes the operator flag under ``""``, and
        ``live_auth_healthy("auto")`` reads a key nobody probes. An unprobed
        key defaults to healthy, so the confirm placed the limit and the
        next monitor pass cancelled it — "venue auth marked down" — on the
        operator book.
        """
        if executor is getattr(self, "live_executor", None):
            return ""
        owned = getattr(executor, "user_id", None)
        if isinstance(owned, str) and owned:
            return owned
        if isinstance(owned, int) and not isinstance(owned, bool):
            return str(owned)
        caller = "" if user_id is None else str(user_id)
        if caller in ("", "auto"):
            return ""
        return caller

    def note_venue_auth_reading(self, bal, user_id: str = "") -> None:
        """Clear a venue-auth halt when THIS account's balance read succeeded.

        The boot preflight is what marks an account down, and nothing in the
        process used to clear that latch except another boot. A later
        ``fetch_balance`` — the same authenticated call — could succeed, and
        the drawdown card could quote live equity, while resting limits were
        still cancelled as "venue auth marked down".

        Only a dict with no error is a success. An error payload and a
        non-dict return without writing: a failed read is not auth up, and
        this method never marks an account down. A cache hit must not call
        it; the caller passes the payload it just fetched.
        """
        # The KEY, as this docstring says: a failure payload always carries
        # one, and a success never does. Its text can be empty.
        if not isinstance(bal, dict) or "error" in bal:
            return
        book = getattr(self, "_live_auth_ok", None)
        if not isinstance(book, dict):
            return
        self.set_live_auth_status(True, user_id=str(user_id or ""))

    def invalidate_user_executor(self, user_id: str) -> None:
        """Drop any cached per-user executor (e.g. after /connect or /disconnect)
        so the next trade — and the next balance view — rebuilds it from the
        current stored credentials. Safe to call when none exists. Never touches
        the shared operator executor."""
        uid = str(user_id)
        # EVERY venue, not just the default key. Once executors are keyed
        # `venue/user`, popping only `user` leaves per-venue executors cached
        # holding credentials the user just revoked — a /disconnect that
        # disconnects nothing, on the path that places orders.
        for k in [k for k in list(self._user_executors)
                  if k == uid or k.endswith(f"/{uid}")]:
            self._user_executors.pop(k, None)
        for k in [k for k in list(self._balance_view_executors)
                  if k == uid or k.endswith(f"/{uid}")]:
            self._balance_view_executors.pop(k, None)
        # And the balance READ THROUGH the executor just dropped: a /connect
        # that swaps keys, or a /disconnect, leaves a cached total that
        # belongs to the previous account, and live_view would quote it —
        # with a fresh-looking age — as this user's equity for up to 900s.
        self._user_live_balance_cache.pop(uid, None)
        self._user_live_balance_cache_ts.pop(uid, None)
        # AND THE OPEN POSITIONS THOSE EXECUTORS HELD STOPPED BEING MONITORED.
        # The monitoring and reconciliation loops walk `_user_executors` and
        # nothing else (`_all_live_executors`), and only the next trade, a card
        # view (the active venue) or a restart rebuilt one. Driven: after one
        # website control change, three monitor passes checked that user's
        # open book zero times. The next monitor pass rebuilds them.
        if self._executors_to_rebind is not None:
            self._executors_to_rebind.add(uid)

    async def switch_venue(self, venue_id: str) -> str:
        """Hot-swap the shared operator executor onto another trading venue.

        Called by the admin /venue command AFTER it has preflighted the
        target venue's credentials. Refuses while any live position or
        pending entry is open — position records carry venue-native
        symbols and the monitoring/close paths would route them to the
        wrong exchange. The override is persisted (data/venue_override.json)
        so the choice survives restarts. It moves the OPERATOR's executor only:
        a per-user executor trades the venue its user linked, when that venue
        is one an executor is built for (`PER_USER_EXECUTION_VENUES`).

        Every consumer reads self.live_executor live (no captured refs —
        verified), so replacing the attribute plus re-running the four
        wiring lines from __init__ is a complete swap. On any failure the
        old executor stays active and the override is rolled back.
        Returns a short human-readable result string.
        """
        from bot.core.venues import get_venue, set_venue_override

        target = get_venue(venue_id)
        old_exec = self.live_executor
        current = old_exec._venue.id
        if target.id == current:
            return f"already trading on {target.display_name}"

        open_positions = [p for p in old_exec.open_positions]
        if open_positions:
            syms = ", ".join(display_symbol(p.symbol) for p in open_positions[:5])
            return (f"REFUSED: {len(open_positions)} open/pending position(s) "
                    f"on {old_exec._venue.display_name} ({syms}). Close them "
                    f"first — venue switch with live positions would orphan "
                    f"their monitoring.")

        prev_override_needed_rollback = False
        try:
            set_venue_override(target.id)
            prev_override_needed_rollback = True
            new_exec = LiveExecutor()  # reads get_venue() -> the new override
            # Re-run the __init__ wiring (see engine startup: on_position_closed,
            # _risk_engine, _ws_feed, _slippage_tracker).
            new_exec.on_position_closed = (
                lambda pos, ex=new_exec: self._on_live_position_closed(
                    pos, executor=ex))
            new_exec._risk_engine = self.risk
            new_exec._ws_feed = self.ws_feed
            new_exec._slippage_tracker = getattr(self, "slippage", None)
            self.live_executor = new_exec
            # The cached balance is the OLD venue's. /setexchange invalidates
            # here; this path did not, so every reader of the operator cache
            # (the chat prompt, /twin, the website sync) quoted the previous
            # venue's total, age-stamped as fresh, until the next fetch.
            self._invalidate_live_balance_cache()
        except Exception as exc:
            if prev_override_needed_rollback:
                try:
                    set_venue_override(current if current != getattr(
                        CONFIG.exchange, "venue", "bitget") else None)
                except Exception:
                    pass
            audit(system_log, f"Venue switch to {target.id} FAILED: {exc}",
                  action="venue_switch", result="FAIL",
                  data={"from": current, "to": target.id, "error": str(exc)[:200]})
            return f"FAILED: {exc} — still trading on {old_exec._venue.display_name}"

        try:
            await old_exec.close()
        except Exception:
            pass  # old connection cleanup is best-effort
        audit(system_log,
              f"Venue switched: {current} -> {target.id} (operator executor)",
              action="venue_switch", result="OK",
              data={"from": current, "to": target.id})
        return f"switched: {current} → {target.id}"

    def _is_operator_user(self, user_id) -> bool:
        """True if this user trades on the OPERATOR account — i.e. an admin or a
        member of the operator/admin env allowlist. A regular user is NOT an
        operator and, under per-user live trading, must link their own keys.
        """
        uid = str(user_id)
        configured = False
        for raw in (CONFIG.telegram.chat_id, CONFIG.telegram.admin_ids):
            ids = {s.strip() for s in str(raw or "").split(",") if s.strip()}
            configured = configured or bool(ids)
            if uid in ids:
                return True
        # api_bridge runs its chat turn under the literal "operator" when no
        # TELEGRAM_CHAT_ID is seeded (its own comment: "a bridge with no
        # seeded operator still needs ONE stable identity"). It is the
        # operator's console, so under per-user live that sentinel must view
        # the operator book — otherwise the bridge is told "no linked live
        # account" for the account the bot is trading. Recognised ONLY when
        # no operator id is configured at all: a Telegram id is numeric and
        # the web admits numeric or `web:` ids, so nothing else can present
        # the word, and a deployment that names its operator never needs it.
        if uid == "operator" and not configured:
            return True
        store = getattr(self, "_user_store", None)
        if store is not None:
            try:
                u = store.get(uid)
                if u and u.get("role") == "admin":
                    return True
            except Exception:
                pass
        return False

    def viewer_executor(self, user_id: str = ""):
        """The LiveExecutor whose positions/closed-trades THIS caller may VIEW —
        the single source of truth for every status/portfolio card so they never
        disagree about which account they describe.

        Mirrors ``_executor_for`` but adds the view-layer isolation guard: a
        non-operator caller whose resolution only *falls back* to the shared
        operator executor gets ``None`` — they must never see another
        account's book — and every card then shows them their own practice
        book instead.

        IN BOTH MODES. With per-user live OFF this used to return the operator
        executor for every caller ("single-account behaviour"), and
        PAPER_AUTO_ACCEPT admits anyone who messages the bot as a paper user,
        so a stranger's /portfolio, /positions and /risk printed the
        operator's live equity, positions and realized P&L in dollars. The
        operator decided on 2026-10-15 that everyone but the operator sees
        only their own book. The one exception is the SYSTEM context (``""``
        or ``"auto"``: the website sync and the dashboard pusher), which
        describes the operator account while per-user live is off, as it
        always has.
        """
        ex = self._executor_for(user_id)
        if ex is self.live_executor and not self._is_operator_user(user_id):
            if (not getattr(CONFIG, "per_user_live_enabled", False)
                    and (not user_id or user_id == "auto")):
                return ex
            return None
        return ex

    def _halt_all_venues_for(self, user_id: str, reason: str) -> int:
        """Trip the breaker on EVERY venue engine belonging to ``user_id``.

        A person-level drawdown breach is a fact about their money, not about
        one venue's book. Halting only the venue that happened to notice leaves
        the same person trading on the other one against a limit already
        breached — the partial kill switch §3 of the scope calls a worse
        product than a single-venue bot.

        Keys in ``_user_risk`` are either ``user_id`` or ``venue/user_id``
        (Phase 2), so both forms are matched. Returns how many were tripped so
        a caller — or a test — can tell a full halt from a partial one.
        """
        tripped = 0
        uid = str(user_id)
        for key, eng in list(self._user_risk.items()):
            owner = key.split("/", 1)[1] if "/" in key else key
            if owner != uid:
                continue
            try:
                eng._trip_circuit_breaker(reason, cause="drawdown")
                tripped += 1
            except Exception as exc:
                # Named, never swallowed: a halt that reached fewer venues than
                # intended must not look like one that reached all of them.
                system_log.error("Could not halt %s for user %s: %s",
                                 key, uid, exc)
        audit(system_log, f"Person-level halt for user {uid}: {reason}",
              action="person_halt", result="TRIPPED",
              data={"user": uid, "engines": tripped})
        return tripped

    def risk_for(self, user_id: str = "", venue: str = ""):
        """Return the RiskEngine whose stateful safety breakers apply to THIS caller.

        ``venue`` is Phase 2 of multi-venue: an ACCOUNT breaker is per
        (user, venue), because a book behaving badly on Bybit says nothing
        about the book on Bitget. Everything the per-user split already
        guarantees holds one dimension over, and the paragraph below about
        market context is the reason — a venue must separate account breakers
        and must never loosen a market gate. BTC's regime does not change
        because you are looking at it from Bybit.

        The empty venue, the default venue, and any venue the credential store
        does not recognise all resolve to the caller's existing engine — so
        every call site that has not been classified yet keeps today's exact
        behaviour rather than quietly acquiring a second set of breakers.

        Default (PER_USER_LIVE_ENABLED off): ALWAYS the shared operator engine —
        byte-identical to before. When per-user live trading is on, a real human
        user (not ''/'auto', and not an operator/admin) gets their OWN RiskEngine
        bound to their OWN portfolio and persisted to data/risk_state_{user}.json,
        so one user's loss streak / circuit breaker / daily-loss / drawdown can't
        trip another user's halt.

        Only ACCOUNT-specific state is isolated. MARKET-wide context (regime,
        order-flow signal, rolling price history) is shared from the operator
        engine via _sync_risk_market_context so every user evaluates against
        identical market conditions — the per-user split must never loosen a
        market gate, only separate the account breakers.
        """
        if not getattr(CONFIG, "per_user_live_enabled", False):
            return self.risk
        # Auto-trade ('auto') and unattended ('') paths run the operator engine.
        if not user_id or user_id in ("auto", ""):
            return self.risk
        # Operators/admins trade the operator account → operator engine.
        if self._is_operator_user(user_id):
            return self.risk
        return self._user_risk_engine(user_id, venue)

    def practice_risk_for(self, user_id: str):
        """The RiskEngine a PRACTICE confirm is sized and gated on: one bound
        to this person's own practice book.

        `risk_for` answers the operator engine while per-user live is off,
        and the operator engine reads the operator's live equity, exchange
        position count and held rows at the re-check. A practice confirm
        was therefore refused when the OPERATOR's balance could not be read
        or the operator's book was at the position cap, and sized on the
        operator's equity before the execution ceiling cut it to the live
        micro cap — a stranger's rehearsal decided by the operator's money.
        Identity decides whose book: the practice book is this person's,
        whatever the live flags say, so its engine is the per-user one
        (`_user_risk_engine`), which the paper sizing and the paper
        breakers read off that book. An unattended caller has no practice
        book and keeps the operator engine, as `risk_for` gives it.
        """
        if not user_id or user_id in ("auto", ""):
            return self.risk
        return self._user_risk_engine(user_id, "", practice=True)

    def _user_risk_engine(self, user_id: str, venue: str = "", *,
                          practice: bool = False):
        """Build (once) and return the per-user RiskEngine for ``user_id`` on
        ``venue``, bound to that person's own portfolio and state file. The
        policy of WHO gets one is `risk_for`'s and `practice_risk_for`'s;
        this is the one construction both share.

        ``practice`` is the engine a PRACTICE confirm runs on, and it is a
        separate engine from the person's live one, under its own key and
        state file: its person-level peak is the practice book's and is
        keyed ``practice:<user>`` so it never meets the live peak of the
        same person once they are vouched (a $10,000 practice peak over a
        $500 live account would read as a 95% drawdown and halt them on
        their first live confirm), its totals are the practice books', and
        a practice-book breach halts nothing but itself — a practice loss
        must never arm a live engine.
        """
        try:
            from bot.core.venue_key import is_split, venue_state_path
            split_venue = str(venue).strip().lower() if is_split(venue) else ""
        except Exception:
            # Fail to the single-venue path: an unreadable venue registry must
            # not hand this caller a fresh, empty set of breakers.
            split_venue = ""
        # The cache key carries the venue. '/' cannot appear in a sanitized
        # user id, so a venue-scoped key can never be mistaken for a plain one.
        # ':' cannot either, so the practice key is its own.
        key = f"{split_venue}/{user_id}" if split_venue else str(user_id)
        if practice:
            key = f"practice:{user_id}"
        eng = self._user_risk.get(key)
        if eng is None:
            try:
                safe = self.user_portfolios._sanitize(user_id)
                if practice:
                    # Anchored here rather than recorded as an exception:
                    # RiskEngine anchors it again, which is a no-op.
                    state_file = str(state_path(f"data/risk_state_{safe}_practice.json"))
                else:
                    state_file = (venue_state_path("risk_state", safe, split_venue)
                                  if split_venue else f"data/risk_state_{safe}.json")
            except Exception:
                return self.risk
            eng = RiskEngine(
                self.user_portfolios.get(user_id, split_venue),
                state_file=state_file,
                macro_calendar=self.macro_calendar,
                macro_provider=self.macro_provider,
            )
            # Phase 3: person-level caps. Bound for EVERY per-user engine, not
            # only the venue-scoped ones — a user with one venue today may add
            # a second tomorrow, and a cap that only starts counting across
            # venues once somebody remembers to rebind it is a cap that was
            # loose for exactly as long as nobody noticed. With one book the
            # total equals that book, so this is a no-op until it is not.
            def _totals(_uid=str(user_id)):
                from bot.risk.venue_aggregate import aggregate, position_totals
                # LIVE, the person's money is on their live venues. The paper
                # books below are practice: driven, a person holding three
                # live positions on bitget and three on bybit against a cap of
                # five read "OPEN_POSITIONS: 3 OK", counted off a practice
                # book of $10,000 and no positions. The PRACTICE engine's
                # total is the practice books', in a live bot too: its
                # confirms never reach a venue, and a count over venues the
                # person never linked would read as a floor.
                if CONFIG.is_live() and not practice:
                    return position_totals(self._live_person_readings(_uid))
                return aggregate(self.user_portfolios.venue_readings(_uid))
            eng.set_person_totals_fn(_totals)
            # Drawdown is per person and measured off ONE shared peak, so this
            # engine needs to know whose it is — and a person-level breach has
            # to reach the person's OTHER venues, not just this one. The
            # practice engine's person is the practice person (its own peak,
            # see the docstring), and a practice breach halts only itself.
            if practice:
                eng.set_person_identity(f"practice:{user_id}", None)
            else:
                eng.set_person_identity(str(user_id),
                                        lambda reason, _uid=str(user_id):
                                            self._halt_all_venues_for(_uid, reason))
            if getattr(self, "_state_persistence_detached", False):
                eng.make_reader()
            self._user_risk[key] = eng
            audit(system_log,
                  f"Per-user risk engine bound for user {user_id}"
                  + (" (practice book)" if practice
                     else (f" on {split_venue}" if split_venue else "")),
                  action="per_user_risk", result="BOUND",
                  data={"user": str(user_id),
                        "venue": "practice" if practice else (split_venue or "default")})
        # Market context is synced onto EVERY engine, venue-scoped included.
        # Skipping it here is precisely how the split turns into a loosening:
        # an engine with no regime evaluates against UNKNOWN and the market
        # gates it should be failing never fire.
        self._sync_risk_market_context(eng)
        return eng

    def _apply_regime_to(self, engine, symbol) -> None:
        """Bridge the analyzer's per-symbol market regime onto ``engine`` so its
        per-regime size multiplier applies during evaluate().

        Gated by REGIME_SIZING_ENABLED (default OFF): when off this is a no-op, so
        the regime stays UNKNOWN and the multiplier is 1.0× — byte-identical to
        before. The analyzer's Regime values are already a subset of the risk
        engine's _REGIME_MULTIPLIERS keys, so regime.value passes straight through;
        volatility overlay is left NORMAL (regime is the lever here). Fail-open:
        any lookup error leaves the engine's regime untouched.
        """
        if not getattr(CONFIG.risk, "regime_sizing_enabled", False):
            return
        try:
            regimes = getattr(self.analyzer, "_current_regimes", None)
            reg = regimes.get(symbol) if regimes else None
            if reg is not None:
                engine.set_regime(reg.value, "NORMAL")
        except Exception as exc:
            logger.debug("Regime bridge skipped for %s: %s", symbol, exc)

    def _sync_risk_market_context(self, eng) -> None:
        """Mirror MARKET-wide (not account-specific) state from the operator
        engine onto a per-user engine so every user's market gates see identical
        conditions. Shares references where the underlying data is global (price
        history, order-flow signal). Fail-open: never block a trade on a sync
        hiccup — the per-user engine just keeps its own (safe-default) context."""
        if eng is self.risk:
            return
        try:
            eng._current_regime = self.risk._current_regime
            eng._current_vol_state = self.risk._current_vol_state
            eng._last_of_signal = self.risk._last_of_signal
            eng._order_flow = self.risk._order_flow
            eng._price_history = self.risk._price_history  # shared global series
        except Exception as exc:
            logger.debug("Per-user risk market-context sync skipped: %s", exc)

    def per_user_live_eligibility(self, user_id) -> tuple:
        """Whether THIS human user's confirmed live trade may execute, and why.

        Returns ``(ok, reason)``. Only meaningful while PER_USER_LIVE_ENABLED is
        on and for a real human confirm (not 'auto'/''). The rule: an operator/
        admin trades on the operator account (always ok); a regular user must
        have their OWN linked, decryptable keys — otherwise their trade is
        REJECTED rather than silently placed on the operator's account.
        """
        if not getattr(CONFIG, "per_user_live_enabled", False):
            return True, "per-user live trading disabled (operator account)"
        if not self._human_confirmed(user_id):
            return True, "operator/auto path"
        if self._is_operator_user(user_id):
            return True, "operator/admin user"
        # A regular user must have their OWN linked, decryptable keys …
        #
        # … and this said "decryptable" while reporting the two cases as one.
        # `get()` is None for a user who never connected AND for one whose
        # stored record will not decrypt, so the second was told "no linked
        # Bitget account" — a flat contradiction of `/exchange`, which read the
        # same record with a presence test and said "connected". Both refuse,
        # which is right; only one of them was true.
        try:
            from bot.core.exchange_credentials import get_credential_store
            _state = get_credential_store().credential_state(user_id)
            if _state == "absent":
                return False, "no linked Bitget account — use /connect to link one"
            if _state != "readable":
                return False, ("your stored keys will not decrypt on this bot — "
                               "re-link with /connect (see /exchange)")
        except Exception as exc:
            return False, f"credential lookup failed: {exc}"
        # … AND clear the live-access policy. Two policies, one switch:
        #
        #   LIVE_OPEN_TO_KEY_HOLDERS on  — linked keys ARE the opt-in. Bringing
        #       your own account is the consent, and nothing of the operator's
        #       is at risk because the keys check above already routed this
        #       order to the user's own executor. An explicit revoke still
        #       denies.
        #   off — the staged rollout: an admin must /grant_live first.
        #
        # Fail-CLOSED for real money either way: if the user store is not
        # available to answer, deny rather than assume permission. That matters
        # more under the open policy, not less — "no store" must never read as
        # "nobody is revoked".
        store = getattr(self, "_user_store", None)
        if store is None:
            return False, "live access policy unavailable — denying (fail-closed)"
        if getattr(CONFIG, "live_open_to_key_holders", False):
            try:
                if store.live_trading_revoked(user_id):
                    return False, "live trading revoked for this account"
            except Exception as exc:
                # The CLASS, never the text, in the sentence a person reads:
                # a store that failed to load is refused here, by name, under
                # the one policy where "not revoked" would have been a live
                # order (the open policy is the shipped default).
                return False, ("your live-access record could not be read "
                               f"({type(exc).__name__}) — refusing rather than "
                               "reading an unreadable store as permission")
            return True, "linked keys (live open to key holders)"
        try:
            if not store.can_trade_live(user_id):
                return False, ("not on the live allowlist — an admin must "
                               "approve you with /grant_live")
        except Exception as exc:
            return False, f"live allowlist check failed: {exc}"
        return True, "linked keys + live-allowlisted"

    async def _venue_margin_candidates(self, user_id: str, venues) -> list:
        """``[{"venue", "free_usd"}]`` — free margin per venue, or ``None``.

        ``None`` is the whole point of the shape. A venue whose balance could
        not be read reports ``free_usd: None`` and ``choose_venue`` drops it,
        because unreadable is not "has margin": routing an order on a number
        nobody read is the §7 failure with an exchange rejection attached.

        Each venue is read INSIDE its own try, so one dead venue costs that
        venue's candidacy and not the whole route — guard-or-omit, the omit
        half. A total failure yields every venue unreadable, which makes
        ``choose_venue`` refuse rather than pick blind.
        """
        out: list = []
        for v in (venues or ()):
            free = None
            try:
                ex = self._executor_for(user_id, v)
                if ex is not None:
                    bal = await ex.fetch_balance()
                    # `fetch_balance` returns {"error": ..., "free": 0, ...} on
                    # failure — a measured-looking ZERO for a balance nobody
                    # read. Taking `free` straight from that would report
                    # "$0.00 < $50.00" about a venue that never answered, and
                    # an order of size 0 would find it eligible. The error key
                    # is what distinguishes the two, so it is checked FIRST.
                    if isinstance(bal, dict) and not bal.get("error"):
                        raw = bal.get("free")
                        free = float(raw) if raw is not None else None
            except Exception as exc:
                logger.warning("venue margin unreadable for %s on %s: %s",
                               user_id, v, exc)
                free = None
            out.append({"venue": v, "free_usd": free})
        return out

    #: Why every entry is refused on a live book that is winding down.
    WIND_DOWN_HALT = "live trading is turned off"

    def _winding_down_executors(self) -> list:
        """The live executors that still hold rows while live is off.

        Turning live off (`/golive OFF`, or an environment that is no longer
        live) stops new live entries. It must not stop the bot managing a
        position already on the venue: on 2026-10-31 an INJ long opened on
        14 October was found 417 hours old, 10% through its stop, with both
        time exits "due now", because every live management path (the
        monitor, the stop self-heal, reconcile, /closeall, the emergency
        flatten) asked `CONFIG.is_live()` and was told no.

        Empty while live (the live path runs instead) and when no live book
        holds anything. A book that cannot be read counts: it may hold one.
        """
        if CONFIG.is_live():
            return []
        executors = [getattr(self, "live_executor", None),
                     *getattr(self, "_user_executors", {}).values()]
        out = []
        for ex in executors:
            if ex is None:
                continue
            held = live_book_open(ex)
            if held is None or held:
                out.append(ex)
        return out

    def _note_wind_down(self, executors: list) -> None:
        """Say once, when a wind-down starts, which book it manages."""
        key = tuple(sorted(str(getattr(ex, "user_id", None) or "operator")
                           for ex in executors))
        if getattr(self, "_wind_down_noted", None) == key:
            return
        self._wind_down_noted: Optional[tuple[str, ...]] = key
        audit(system_log,
              f"Live is off and {len(executors)} live book(s) still hold positions: "
              f"managing them (stops, exits, reconcile), opening nothing",
              action="live_wind_down", result="MANAGING",
              data={"accounts": list(key)})

    def _all_live_executors(self) -> list:
        """The shared operator executor plus every active per-user executor.

        Monitoring/reconciliation loops iterate this so every account's open
        positions get SL/TP enforcement and reconciliation. With per-user live
        trading off (default) ``_user_executors`` is empty, so this is just
        ``[operator]`` and every loop runs exactly as it did before.
        """
        return [self.live_executor, *self._user_executors.values()]

    async def account_risk_overview(self) -> list[dict]:
        """Read-only per-account live risk snapshot for admin observability.

        One row per active account (operator + every per-user executor):
        ``account``, ``user_id``, ``equity_usd``, ``open_positions``,
        ``exposure_usd`` (margin committed), ``exposure_scored``,
        ``circuit_open``, ``consecutive_losses``, ``breaker_read``, ``error``.
        Fail-open per account: an error on one account is captured in its
        ``error`` field instead of aborting the sweep. Default (per-user OFF)
        → just the operator row.

        BREAKER STATE IS READ FROM THE ENGINE THAT OWNS IT, AND THAT ENGINE IS
        BOUND LAZILY. ``_user_risk`` is populated by `risk_for`, so a per-user
        account that has not traded IN THIS PROCESS has no entry in it — which
        after every restart is all of them. The row used to default
        ``circuit_open=False`` and ``consecutive_losses=0``, so the card printed
        `·` in the column whose whole job is to say which accounts are halted,
        and a measured streak of zero, for an account whose persisted state
        nobody had opened. The EQUITY column one over already abstained (`—`)
        for exactly this reason; five fields beside it asserted.

        ``breaker_read`` is the three words, and ``circuit_open`` /
        ``consecutive_losses`` are ``None`` for the two that are not readings:

          ``read``           an engine was resident and answered
          ``not_resident``   no engine is bound for this account in this
                             process; its persisted state has not been opened
          ``unreadable``     the engine was there and the read raised

        THE FIX IS NOT TO CALL `risk_for`, and the reason is stronger than the
        "no side effects" one this docstring used to give. `risk_for`
        CONSTRUCTS a RiskEngine, and `RiskEngine.__init__` runs `_load_state`,
        which is FAIL-CLOSED: a per-user state file that will not parse trips
        THAT ACCOUNT'S BREAKER. A read command that can halt an account is not
        a read command.

        THE STAKES ARE SET ONE MODULE OVER. `proactive_monitor._recipients_for`
        deliberately does NOT add the operator to a user's unprotected-position
        alert, and says why: "Platform-level oversight has its own door in
        `account_risk_overview`". This is that door.
        """
        rows: list[dict] = []
        executors = self._all_live_executors()
        # One concurrent ask of every venue, before the per-account reads:
        # `{}` unless VENUE_ROUTER_ENABLED, and then each row below carries its
        # own venue's answer under `venue_*` keys.
        from bot.core.venue_router import executor_key, router_reads
        venue_reads = await router_reads(executors, CONFIG, full=True)
        for ex in executors:
            uid = getattr(ex, "user_id", None)
            row = {
                "account": str(uid or "operator"), "user_id": uid,
                "equity_usd": None, "open_positions": 0,
                "exposure_usd": None, "exposure_scored": 0,
                "circuit_open": None, "consecutive_losses": None,
                "breaker_read": "unreadable",
                "governor": None, "throttle": None, "cap_usd": None, "error": None,
            }
            try:
                positions = list(getattr(ex, "open_positions", []) or [])
                row["open_positions"] = len(positions)
                # `cost_usd` is the MARGIN, and `position_size_basis` documents
                # what 0.0 there means: "the venue never told us", the orphan
                # case. `sum(float(... or 0.0))` folded those into the total and
                # printed the result as the account's committed margin — a
                # partial total presented as whole, on the row an admin reads to
                # decide whether an account is over-committed. The scored count
                # travels so the card can say when it bit; no readable margin at
                # all is None, never $0.
                #
                # ONE READING, not a second copy of this judgement:
                # `committed_margin` was extracted from the six lines that used
                # to sit here, because a byte-identical copy agrees with every
                # fixture and diverges on the first edit to either. It also
                # keeps a FLAT book (a measured $0) apart from an unreadable
                # one (None) — a distinction this row published only after the
                # card was rendered and every line of it read, which is the
                # only thing that shows it.
                _cm = committed_margin(positions)
                row["exposure_scored"] = _cm.scored
                row["exposure_usd"] = _cm.total
                # Operator-set per-trade margin cap (/setcap), for this user only.
                store = getattr(self, "_user_store", None)
                if uid and store is not None:
                    try:
                        row["cap_usd"] = store.max_margin(uid)
                    except Exception:
                        row["cap_usd"] = None
                bal = await self.get_user_live_equity(str(uid)) if uid else await self.get_live_equity()
                if bal:
                    row["equity_usd"] = round(float(bal.get("total", 0.0) or 0.0), 2)
                eng = self._user_risk.get(str(uid)) if uid else self.risk
                if eng is None:
                    row["breaker_read"] = "not_resident"
                else:
                    # The breaker read gets its OWN handler rather than riding
                    # the row's. A property that raises used to abort the whole
                    # row into `error`, throwing away the equity, position count
                    # and exposure that had already been read — guard where a
                    # composite view is owed omit, which is the table CLAUDE.md
                    # draws. It also made `unreadable` a word no input could
                    # reach, because every path to it set `error` too and the
                    # renderer's ERROR branch won.
                    try:
                        row["circuit_open"] = bool(eng.circuit_breaker_active)
                        row["consecutive_losses"] = int(getattr(eng, "consecutive_losses", 0) or 0)
                        row["breaker_read"] = "read"
                    except Exception as exc:
                        row["circuit_open"] = None
                        row["consecutive_losses"] = None
                        row["breaker_read"] = "unreadable"
                        logger.warning("Account overview: %s breaker read failed: %s",
                                       row["account"], exc)
                    try:
                        row["governor"] = eng.live_performance_state()
                    except Exception:
                        row["governor"] = None
                    try:
                        row["throttle"] = eng.equity_throttle_state()
                    except Exception:
                        row["throttle"] = None
            except Exception as exc:
                row["error"] = str(exc)
                logger.warning("Account overview: %s failed: %s", row["account"], exc)
            if venue_reads:
                row.update(venue_reads.get(executor_key(ex), {}))
            rows.append(row)
        return rows

    async def flatten_all_positions(self, reason: str = "manual_closeall") -> list[dict]:
        """Close every open position on EVERY account (operator + per-user).

        ``/closeall`` and the emergency kill-switch both route through here so a
        flatten can never miss a per-user account. Fail-open per account: one
        account's error is captured in its result and never blocks the others.
        Returns ``[{"account": label, "messages": [...]}, ...]``. Outside live
        it closes only a book still winding down (`_winding_down_executors`),
        and is a no-op when there is none. Default (per-user OFF) → just the
        operator account, as before.
        """
        results: list[dict] = []
        if CONFIG.is_live():
            executors = self._all_live_executors()
        else:
            # Live is off: only a book still winding down has anything to
            # close, and closing it is what live-off is for.
            executors = self._winding_down_executors()
            if not executors:
                return results
        for ex in executors:
            label = getattr(ex, "user_id", None) or "operator"
            try:
                msgs = await ex.close_all_positions(reason=reason)
            except Exception as exc:
                logger.error("Flatten-all: account %s close failed: %s", label, exc)
                msgs = [f"close_all_positions failed: {type(exc).__name__}"]
            # `msgs` reports per-position failures in its TEXT rather than
            # raising, so "we called close" and "it closed" were the same value
            # to every caller. `ok` is the difference, and the emergency card
            # counts it.
            from bot.formatters.drift_offer import flatten_account_ok
            results.append({"account": str(label), "messages": list(msgs),
                            "ok": flatten_account_ok(list(msgs))})
        # ADDITIVE: ask each account's venue what it holds now. The executor's
        # "closed" is its own book's word; this is the venue's. A venue that
        # still holds a position makes the account NOT ok; one that did not
        # answer leaves `ok` as the executor said it and is marked unread, so
        # the card never prints it as verified flat. `{}` when the router is
        # off, and then no row gains a key.
        from bot.core.venue_router import VERDICT_OPEN, executor_key, router_reads
        reads = await router_reads(executors, CONFIG, flatten_reason=reason)
        if reads:
            for ex, row in zip(executors, results):
                extra = reads.get(executor_key(ex))
                if extra is None:
                    continue
                row.update(extra)
                if extra.get("venue_state") == VERDICT_OPEN:
                    row["ok"] = False
        return results

    async def emergency_halt_all(self, reason: str = "emergency") -> dict:
        """GLOBAL KILL-SWITCH: stop NEW trades on every account and flatten ALL.

        1. Trip the circuit breaker on the shared operator engine AND every
           per-user RiskEngine, so no new trade can pass risk on any account.
        2. Clear all queued ideas (pending ideas / ATR / pyramid flags).
        3. Flatten open positions on every live executor (operator + per-user).

        Fail-open per step: an error on one engine/account never blocks halting
        the rest. Default (per-user OFF) → shared engine + operator account only,
        i.e. equivalent to the prior operator-only stop plus no-op per-user loops.
        Returns a structured summary for the caller to render.
        """
        engines_halted = 0
        # Raise the hard kill flag FIRST so any confirm already past its risk gate
        # is rejected at the pre-execute re-check before this flatten completes.
        self._halted = True
        try:
            self.risk.emergency_halt(reason)
            engines_halted += 1
        except Exception as exc:
            logger.error("Kill-switch: shared risk engine halt failed: %s", exc)
        for uid, eng in list(self._user_risk.items()):
            try:
                eng.emergency_halt(reason)
                engines_halted += 1
            except Exception as exc:
                logger.error("Kill-switch: user %s risk engine halt failed: %s", uid, exc)
        pending_cleared = len(self._pending_ideas)
        self._pending_ideas.clear()
        if isinstance(getattr(self, "_manual_margin_override", None), dict):
            self._manual_margin_override.clear()
        if isinstance(getattr(self, "_signal_size_factor", None), dict):
            self._signal_size_factor.clear()
        self._pending_atr.clear()
        self._pending_timing.clear()
        self._pending_turn.clear()
        self._pending_pyramid.clear()
        accounts = await self.flatten_all_positions(reason=reason)
        # `ok` is the executor's word. With the venue router on, an account
        # whose venue was unread, faulted or not routed is flat only by that
        # word: the audit row counts it apart, never as a verified flatten.
        from bot.formatters.drift_offer import flatten_unverified_accounts
        unverified = flatten_unverified_accounts(accounts)
        audit(system_log, f"GLOBAL KILL-SWITCH engaged: {reason}",
              action="emergency_halt_all", result="OK",
              data={"engines_halted": engines_halted,
                    "pending_cleared": pending_cleared,
                    "accounts_attempted": len(accounts),
                    "accounts_flattened": sum(1 for a in accounts if a.get("ok"))
                    - len(unverified),
                    "accounts_unverified": unverified,
                    "accounts_failed": [a.get("account") for a in accounts
                                        if not a.get("ok")]})
        return {
            "reason": reason,
            "engines_halted": engines_halted,
            "pending_cleared": pending_cleared,
            "accounts": accounts,
        }

    def reset_circuit_breaker_all(self) -> int:
        """Resume after a global halt: reset the circuit breaker on the shared
        engine AND every per-user RiskEngine. Returns the number of engines
        reset. Fail-open per engine. Default (per-user OFF) → just the shared
        engine, identical to a bare reset_circuit_breaker()."""
        reset = 0
        self._halted = False  # resume: allow execution again
        _swarm = getattr(self, "_swarm", None)
        if _swarm is not None:
            _swarm.reset()
        try:
            self.risk.reset_circuit_breaker()
            reset += 1
        except Exception as exc:
            logger.error("Resume: shared risk engine reset failed: %s", exc)
        for uid, eng in list(self._user_risk.items()):
            try:
                self._rebaseline_practice_book_before_reset(str(uid), eng)
                eng.reset_circuit_breaker()
                reset += 1
            except Exception as exc:
                logger.error("Resume: user %s risk engine reset failed: %s", uid, exc)
        return reset

    def _rebaseline_practice_book_before_reset(self, key: str, eng) -> None:
        """Make the operator's reset of a PRACTICE drawdown trip hold.

        `reset_circuit_breaker` re-seeds the live peak and the person-level
        one, and the practice gate reads neither first: it reads the paper
        book's own high-water mark, which only rises. So a practice breaker
        the operator reset re-tripped on that person's next confirm (the
        owner's report of 19 December 2026). Before the reset, a practice
        engine that is open for DRAWDOWN has its book's mark moved to the
        balance, and only when that book is flat
        (`PortfolioTracker.rebaseline_peak_when_flat` refuses otherwise).

        Practice engines only (their key is ``practice:<user>``): a live
        engine's peak is re-seeded by the reset itself, from the venue.
        """
        prefix = "practice:"
        if not key.startswith(prefix):
            return
        try:
            if not (eng.circuit_breaker_active and eng.circuit_trip_cause == "drawdown"):
                return
            moved = self.user_portfolios.get(key[len(prefix):]).rebaseline_peak_when_flat()
        except Exception as exc:
            logger.error("Resume: practice book re-baseline failed for %s: %s",
                         key, type(exc).__name__)
            return
        if moved is not None:
            audit(risk_log, f"Practice book re-baselined by operator reset: {key}",
                  action="practice_rebaseline", result="REBASELINED",
                  data={"user": key[len(prefix):], "peak_before": moved[0],
                        "peak_after": moved[1], "by": "operator_reset"})

    def clear_governor_pauses(self) -> dict[str, dict]:
        """Clear the live-performance governor's PAUSE on the shared engine and
        every per-user one, as the operator's /reset does for the breakers.
        Keyed by account: "" is the shared engine, otherwise the user id; an
        engine that was not paused is absent. Fail-open per engine, so one
        engine that raises costs the others nothing."""
        cleared: dict[str, dict] = {}
        for key, eng in [("", self.risk)] + list(self._user_risk.items()):
            try:
                info = eng.clear_governor_pause()
            except Exception as exc:
                logger.error("Governor clear failed for %s: %s", key or "shared", exc)
                continue
            if info is not None:
                cleared[str(key)] = info
        return cleared

    #: How often stored Bitget links are re-checked against the operator's
    #: account (`check_operator_account_links`); also run once at boot.
    OPERATOR_LINK_CHECK_EVERY_S = 6 * 3600.0

    async def check_operator_account_links(self, *, probe=None,
                                           operators_only: bool = False) -> set:
        """Mark stored Bitget keys that open the operator's OWN account.

        Linking is refused for these since 8 October (`/connect`, the website
        pull), but a key linked before that, or before the operator's own
        keys changed, is still in the store, and `_executor_for` would build a
        second executor for the operator's account from it. Each marked user
        has its executor dropped and is said once, as an audit and a log
        line; `_executor_for` then routes the operator to the operator's
        book and refuses anyone else. A UID that could not be read is not a
        match: nothing is marked on a guess. Returns the marked ids.

        AN UNREAD UID KEEPS THE MARK IT HAD. This replaced the marks with
        what one pass could prove, so a proven link that failed one read (a
        Bitget outage at the six-hour re-check) lost its mark, and the next
        ask built the second executor on the operator's account again: the
        8 October failure, from a timeout. A mark is lost only to a verdict
        (the link removed, or its UID read and found to differ).

        Each link's reading is kept (`_operator_link_readings`) so `/duplicates`
        can say why a book was not compared: another account, or whose
        account ID would not read and why. ``operators_only`` re-reads the
        operator ids' links alone, and leaves every other mark and reading as
        it was.
        """
        from bot.core.exchange_credentials import (
            LINK_UNREAD,
            LinkReading,
            bitget_link_reading,
            get_credential_store,
        )
        try:
            store = get_credential_store()
            ids = [str(u) for u in store.user_ids()]
        except Exception as exc:
            logger.warning("operator-account link check skipped: %s", type(exc).__name__)
            return set(getattr(self, "_operator_account_users", set()))

        def _in_scope(uid: str) -> bool:
            if not operators_only:
                return True
            try:
                return bool(self._is_operator_user(uid))
            except Exception:
                return False

        # Account UIDs read, by a digest of the key: a key opens one account
        # for its life, so a re-check asks Bitget about a key it has not read.
        known: Optional[dict[str, str]] = getattr(self, "_bitget_account_uids", None)
        if known is None:
            known = {}
            self._bitget_account_uids = known
        readings: dict[str, LinkReading] = {}
        for uid in ids:
            if not _in_scope(uid):
                continue
            try:
                linked = "bitget" in store.list_venues(uid)
                fields = store.get_for_venue(uid, "bitget") if linked else None
            except Exception as exc:
                readings[uid] = LinkReading(LINK_UNREAD, their_cause=type(exc).__name__)
                continue
            if not linked:
                continue
            if not fields:
                readings[uid] = LinkReading(LINK_UNREAD,
                                            their_cause="the stored keys would not decrypt")
                continue
            kw = {"probe": probe} if probe is not None else {}
            readings[uid] = await bitget_link_reading(fields, known=known, **kw)
        before = set(getattr(self, "_operator_account_users", set()))
        found = {u for u, r in readings.items() if r.same is True}
        held = {u for u in before if u in readings and readings[u].same is None}
        self._operator_account_users = found | held | {u for u in before if not _in_scope(u)}
        self._operator_link_readings = {
            **{u: r for u, r in (getattr(self, "_operator_link_readings", None) or {}).items()
               if not _in_scope(u)},
            **readings}
        for uid in sorted(held):
            logger.warning("Bitget link of %s could not be re-read (%s); it keeps its mark "
                           "as the operator's account", uid, readings[uid].cause)
        for uid in sorted(found - before):
            try:
                self.invalidate_user_executor(uid)
            except Exception:
                pass
            audit(system_log,
                  f"Linked Bitget keys of {uid} open the operator's own account: "
                  f"no second executor is built for them. Remove the link with "
                  f"/disconnect; the operator keys already trade that account.",
                  action="operator_account_link", result="DUPLICATE",
                  data={"user": uid}, level=logging.WARNING)
        return found | held

    def _rehydrate_user_executors(self) -> None:
        """Rebuild per-user executors for all linked users at startup so their
        PERSISTED live positions resume being monitored after a restart (per-user
        executors are otherwise created lazily on the next trade). No-op when
        per-user live trading is off, so the operator path is unchanged.
        """
        if not getattr(CONFIG, "per_user_live_enabled", False):
            return
        try:
            from bot.core.exchange_credentials import get_credential_store
            ids = get_credential_store().user_ids()
        except Exception as exc:
            logger.warning("Per-user executor rehydrate skipped: %s", exc)
            return
        failed = 0
        for uid in ids:
            try:
                # _executor_for builds, caches, and (via __init__) loads that
                # user's persisted positions; skips users with no usable keys.
                self._executor_for(uid)
            except Exception as exc:
                failed += 1
                logger.warning("Rehydrate executor for %s failed: %s", uid, exc)
        unmonitored = self._rehydrate_other_venue_books(ids)
        # A NUMERATOR WITH NO DENOMINATOR, AND SILENCE ON THE WORST OUTCOME.
        #
        # This reported "Rehydrated N executor(s)" and nothing else — so N of
        # M was unknowable, and the case where EVERY user failed audited
        # nothing at all, because `self._user_executors` was empty and the
        # branch did not run. That is the failure this whole file is careful
        # about, at startup: a bot whose linked users all failed to rehydrate
        # looks exactly like a bot with no linked users, while their persisted
        # LIVE positions sit unmonitored — nothing re-arms their stops and
        # nothing closes them.
        # USERS, not executors: one user can hold a book on two venues now, and
        # "3 of 2" is a numerator over the wrong denominator.
        built = sum(1 for uid in ids
                    if any(k == str(uid) or k.endswith(f"/{uid}")
                           for k in self._user_executors))
        if unmonitored:
            audit(system_log,
                  f"{len(unmonitored)} saved live book(s) on a venue that is not "
                  f"the user's active one could not be rebuilt at startup — those "
                  f"positions are NOT being monitored: "
                  f"{', '.join(unmonitored)}",
                  action="per_user_rehydrate", result="WARNING",
                  level=logging.WARNING)
        if failed:
            audit(system_log,
                  f"Rehydrated {built} of {len(ids)} per-user executor(s) at startup — "
                  f"{failed} FAILED; those users' persisted live positions are NOT "
                  f"being monitored",
                  action="per_user_rehydrate", result="WARNING",
                  level=logging.WARNING)
        elif ids:
            audit(system_log,
                  f"Rehydrated {built} of {len(ids)} per-user executor(s) at startup",
                  action="per_user_rehydrate", result="OK")

    def _live_person_readings(self, user_id: str) -> list:
        """One reading per venue this person trades live: its open positions.

        Counted off the executor that holds the venue's book (open and
        resting, `open_positions`). A linked venue with no executor is
        counted off its saved book: nothing saved is zero, and a saved book
        that holds a row is a count nobody read (`None`), because the
        executor that would load it is not built, so the total is a floor.
        A credential store that could not list the venues makes the whole
        set unknown, since the missing venue could be any of them.

        A linked name is NOT passed through `normalize_venue`: that answers
        ``''`` for a venue this build does not know, and ``''`` is the
        default venue's path, so the unknown venue would be counted off
        bitget's book. `executor_state_dir` refuses an unknown name instead,
        which reads here as a count nobody read.
        """
        from bot.core.live_executor import saved_book_holds_positions
        from bot.core.venue_key import executor_state_dir
        from bot.risk.venue_aggregate import VenueReading
        uid = str(user_id)
        held: dict = {}
        for key, executor in list(self._user_executors.items()):
            owner = key.split("/", 1)[1] if "/" in key else key
            if owner == uid:
                held[_executor_account(executor)] = executor
        try:
            from bot.core.exchange_credentials import get_credential_store
            linked = {str(v).strip().lower()
                      for v in get_credential_store().list_venues(uid)}
        except Exception as exc:
            logger.warning("Person-level positions: venues for %s could not "
                           "be listed: %s", uid, exc)
            return [*(VenueReading(venue=v, open_positions=len(ex.open_positions))
                      for v, ex in sorted(held.items())),
                    VenueReading(venue="linked venues",
                                 unreadable_reason="venues_unlisted")]
        readings: list = []
        for venue in sorted(linked | set(held)):
            ex = held.get(venue)
            if ex is not None:
                readings.append(VenueReading(
                    venue=venue, open_positions=len(ex.open_positions)))
                continue
            try:
                holds = saved_book_holds_positions(uid, executor_state_dir(venue))
            except Exception:
                holds = True
            readings.append(
                VenueReading(venue=venue, unreadable_reason="book_not_loaded")
                if holds else VenueReading(venue=venue, open_positions=0))
        return readings

    def _rebind_invalidated_executors(self) -> list:
        """Rebuild the executors `invalidate_user_executor` dropped.

        The same rebuild a restart does (`_rehydrate_user_executors`): the
        active venue's executor, and every other venue whose saved book holds
        a position. Returns what could not be rebuilt, ``venue/user`` for a
        venue's book and ``user`` for a user whose active venue raised, and
        says so, because those positions are not being monitored. A user
        whose rebuild raised is tried again on the next pass.
        """
        pending = self._executors_to_rebind
        if not pending:
            return []
        if not getattr(CONFIG, "per_user_live_enabled", False):
            # No per-user executor trades, so none is monitored either.
            pending.clear()
            return []
        missing: list = []
        for uid in sorted(pending):
            pending.discard(uid)
            try:
                self._executor_for(uid)
            except Exception as exc:
                pending.add(uid)
                missing.append(uid)
                if uid not in self._rebind_warned:
                    self._rebind_warned.add(uid)
                    logger.warning("Rebuilding the executor for %s failed, "
                                   "retried next pass: %s", uid, exc)
                continue
            self._rebind_warned.discard(uid)
            missing += self._rehydrate_other_venue_books([uid])
        unbuilt = [m for m in missing if "/" in m]
        if unbuilt:
            audit(system_log,
                  f"{len(unbuilt)} live book(s) could not be rebuilt after the "
                  f"user's keys or controls changed — those positions are NOT "
                  f"being monitored: {', '.join(unbuilt)}",
                  action="per_user_rebind", result="WARNING",
                  level=logging.WARNING)
        return missing

    def _rehydrate_other_venue_books(self, ids) -> list:
        """Build the executor for every NON-active venue that holds a saved book.

        ``_executor_for(uid)`` rebuilds the active venue's executor, and before
        the venue was part of the executor's path that was the only book there
        was. A user trading two venues keeps two books now, and the one that
        is not active would otherwise wait for the next order routed there
        before anything monitored its open positions. Returns ``venue/user``
        for each saved book whose executor could not be built.
        """
        from bot.core.live_executor import saved_book_holds_positions
        from bot.core.venue_key import executor_state_dir, normalize_venue
        try:
            from bot.core.exchange_credentials import get_credential_store
            store = get_credential_store()
            list_venues = store.list_venues
            get_venue = store.get_venue
        except Exception:
            return []
        unmonitored: list = []
        for uid in ids:
            try:
                active = normalize_venue(get_venue(uid))
                venues = [normalize_venue(v) for v in list_venues(uid)]
            except Exception as exc:
                logger.warning("Rehydrate: venues for %s could not be listed: %s",
                               uid, exc)
                continue
            for v in venues:
                if not v or v == active:
                    continue
                try:
                    if not saved_book_holds_positions(uid, executor_state_dir(v)):
                        continue
                    if self._executor_for(uid, v) is None:
                        unmonitored.append(f"{v}/{uid}")
                except Exception as exc:
                    logger.warning("Rehydrate executor for %s on %s failed: %s",
                                   uid, v, exc)
                    unmonitored.append(f"{v}/{uid}")
        return unmonitored

    def get_effective_equity(self, user_id: str = "") -> Optional[float]:
        """The equity figure to display, or None when it could not be read.

        OPTIONAL, AND THAT IS THE FIX. The body was::

            if CONFIG.is_live() and self._live_balance_cache:
                return self._live_balance_cache.get("total", 0.0)
            portfolio = ...
            return portfolio.snapshot().equity_usd

        — so in LIVE mode with an empty balance cache it fell through and
        returned the PAPER portfolio's equity. That is the documented
        "$10,000 in live mode" trap, and an empty cache is the ordinary state
        after a restart. Callers could not detect it: they got a plausible
        float and had no way to know which account it described.

        `resolve_display_equity_sync` was written to answer this honestly and
        has sat fifty lines below ever since, unused by the three callers that
        needed it. Delegating rather than duplicating means one place decides;
        returning Optional means a caller that forgets is a TYPE error rather
        than a silent paper number on a live surface.

        The docstring used to say "display/use for sizing". Nothing sizes with
        it — every sizing path goes through the risk engine — so that half was
        stale, and dropping it is what makes Optional safe here.
        """
        value, _source = self.resolve_display_equity_sync(user_id)
        return value

    async def get_effective_equity_async(self, user_id: str = "") -> Optional[float]:
        """The equity to display, or None when it could not be read. Async.

        OPTIONAL, AND THAT IS THE FIX — the same fix its sync sibling above
        already carries, and this is the half that was missed. The body was
        the documented "$10,000 in live mode" trap: on a failed live read it
        fell through to `portfolio.snapshot().equity_usd`, the PAPER book, and
        handed back a plausible float with nothing to tell a caller which
        account it described. An empty balance cache is the ordinary state
        after a restart, so this was not an edge case.

        Delegating to resolve_display_equity keeps the balance-mismatch fix
        intact: on the operator path get_user_live_equity routes through
        get_live_equity(), which honours the TTL and refreshes an EXPIRED
        cache — the behaviour the old body's comment was defending.
        """
        value, _source = await self.resolve_display_equity(user_id)
        return value

    async def resolve_display_equity(
        self, user_id: str = ""
    ) -> Tuple[Optional[float], str]:
        """Truthful equity for user-facing status cards.

        Returns ``(equity, source)`` where ``source`` is:
          - ``"live"``        real exchange equity for the account this user's
                              trades execute on (the shared operator account by
                              default), possibly a still-valid cached value.
          - ``"paper"``       genuine paper-mode portfolio equity.
          - ``"unavailable"`` LIVE mode, but the balance could not be read and
                              no cache exists.
          - ``"no_account"``  LIVE mode, and this caller has no live account
                              to view (``viewer_executor``); never the
                              operator's figure.

        The whole point: in LIVE mode a failed balance read returns
        ``(None, "unavailable")`` — callers MUST render "unavailable" and MUST
        NOT substitute the paper $10k baseline (the recurring "bot shows $10,000
        in live mode" bug). A truthful $0.00 for a genuinely empty account is
        preserved because ``get_user_live_equity`` returns a dict (truthy) even
        when its ``total`` is 0.
        """
        if CONFIG.is_live():
            # A caller with no live account to view is never handed the
            # operator's equity. `get_user_live_equity` answers the account a
            # trade would SIZE on, which is the operator's for anybody routed
            # there; the display asks `viewer_executor`, the same reading the
            # sync sibling takes through `live_view`, and says "no_account".
            if (user_id and user_id != "auto"
                    and self.viewer_executor(user_id) is None):
                return None, "no_account"
            bal = await self.get_user_live_equity(user_id)
            if bal:
                return float(bal.get("total", 0.0) or 0.0), "live"
            return None, "unavailable"
        portfolio = self.user_portfolios.get(user_id) if user_id else self.portfolio
        return portfolio.snapshot().equity_usd, "paper"

    def resolve_display_equity_sync(
        self, user_id: str = ""
    ) -> Tuple[Optional[float], str]:
        """Sync counterpart of :meth:`resolve_display_equity` (cache-only).

        ``source`` is ``"live"``, ``"paper"``, ``"unavailable"`` (LIVE, but no
        balance fresh enough to state — an unstamped or stale cache, or a dict
        whose ``total`` is missing or None) or ``"no_account"`` (LIVE, and this
        caller has no account to view — never the operator's figure; in both
        modes, as ``viewer_executor`` says). ``user_id`` ``""``/``"auto"`` is the SYSTEM context
        — the website sync and the dashboard pusher describe the operator
        account — and routes to the operator cache exactly as
        ``get_user_live_equity`` routes those two ids; every other id routes
        through ``live_view``.

        It read ``self._live_balance_cache.get("total", 0.0)``: the operator's
        dict for every caller, no age gate, and absent-is-zero on the one number
        the chat prompt quotes as "equity".
        """
        if CONFIG.is_live():
            total: Optional[float]
            if not user_id or user_id == "auto":
                total = _read_balance_total(self.live_balance_cached())
            else:
                view = self.live_view(user_id)
                if view["scope"] == "none":
                    return None, "no_account"
                total = view["total"]
            if total is None:
                return None, "unavailable"
            return total, "live"
        portfolio = self.user_portfolios.get(user_id) if user_id else self.portfolio
        return portfolio.snapshot().equity_usd, "paper"

    # -- C2-34: Combined State Persistence --

    def _wire_combined_state_saver(self) -> None:
        """Set up atomic combined state persistence.

        On first boot: if combined_state.json exists, load from it.
        Otherwise, if portfolio already loaded from legacy files, write combined.
        Wire both portfolio and risk_engine to use the combined saver.

        Skips loading when persistence is not active (e.g. in tests where
        portfolio is created fresh with no state file on disk).
        """
        import json as _json
        combined_path = Path(self._combined_state_file)

        # Only load/migrate if persistence is active (production mode) or
        # a combined state file exists from a prior run.
        if not self.portfolio._persistence_active and not combined_path.exists():
            # No persistence — just wire the saver for future use
            self.portfolio._combined_saver = self._save_combined_state
            self.risk._combined_saver = self._save_combined_state
            return

        if combined_path.exists():
            # THE COMBINED FILE IS THE ONLY CURRENT RECORD, so a file that
            # cannot be read is an unread risk state and takes the answer
            # `RiskEngine._load_state` gives its own file: the breaker opens.
            # This used to log "Combined state corrupt, using individual
            # files" and go on -- and the individual files have been written
            # by nobody since the migration (every save funnels through
            # `_save_combined_state`), so "using" them restored whatever the
            # breaker read WEEKS ago, closed as often as not, over a combined
            # file whose last good write may have held a trip. Driven: a
            # corrupt file, an EMPTY file (silently) and a portfolio block
            # that would not load beside a risk block saying HALTED each
            # booted with the breaker closed. The two blocks are read
            # INDEPENDENTLY now, because one `try` around both meant an
            # unreadable paper book cost the risk block its read.
            raw: Optional[str] = None
            try:
                raw = combined_path.read_text()
            except OSError as exc:
                self._combined_state_unreadable("could not be read", exc)
            if raw is not None:
                if not raw.strip():
                    self._combined_state_unreadable("is empty", None)
                else:
                    try:
                        combined = _json.loads(raw)
                    except ValueError as exc:
                        self._combined_state_unreadable("will not parse", exc)
                    else:
                        if not isinstance(combined, dict):
                            self._combined_state_unreadable(
                                "is not a state object", None)
                        else:
                            self._load_combined_blocks(combined)
        else:
            # Legacy migration: individual files were already loaded by
            # portfolio.__init__ and risk_engine.__init__. Write the combined
            # file so subsequent boots use it.
            if self.portfolio._persistence_active:
                try:
                    self._save_combined_state()
                    system_log.info(
                        "C2-34: Migrated legacy state files to combined_state.json"
                    )
                except Exception as exc:
                    system_log.warning(
                        "C2-34: Migration write failed (%s), will retry on next save",
                        exc,
                    )

        # Wire both components to use combined saver
        self.portfolio._combined_saver = self._save_combined_state
        self.risk._combined_saver = self._save_combined_state

    def _load_combined_blocks(self, combined: dict) -> None:
        """Restore the operator's paper book and risk state from a combined
        file that parsed, each block on its own.

        The paper book's loader validates its rows and RAISES on a block it
        cannot read; that is its own design and is kept, but it must not cost
        the risk block its read, so the two are separate `try`s. A risk block
        that is absent is an unread risk state (every file this saver writes
        carries one), and a block that is present and unreadable fails closed
        inside `RiskEngine._load_from_state_dict` already.
        """
        if "portfolio" in combined:
            try:
                self.portfolio._load_from_state_dict(combined["portfolio"])
                self.portfolio._persistence_active = True
            except Exception as exc:
                system_log.error(
                    "C2-34: the combined state's portfolio block could not be "
                    "loaded (%s): the paper book is whatever the legacy file "
                    "or a fresh start left, which may be stale -- the risk "
                    "block is read regardless", type(exc).__name__)
        if "risk" in combined:
            self.risk._load_from_state_dict(combined["risk"])
        else:
            self.risk._fail_closed_restore(
                "Combined state file carries no risk block",
                "COMBINED_FILE_FAIL_CLOSED", rescue=False)
        system_log.info(
            "C2-34: Loaded combined state (v%s, saved %s)",
            combined.get("version", "?"), combined.get("written_at", "?"))

    def _combined_state_unreadable(self, what: str,
                                   exc: Optional[BaseException]) -> None:
        """A combined state file that exists and cannot be read.

        Two things, in this order. The file is MOVED ASIDE to `.corrupt`
        (the first rescue only, so a second failure cannot overwrite the good
        copy), because the next save would otherwise copy the unreadable bytes
        over the `.bak` -- the one backup that held the last good state -- and
        then write memory over the file itself, destroying the evidence twice.
        Then the risk engine fails closed with the sentence
        `_fail_closed_restore` already has for an unread risk state; the
        rescue is this engine's, so the risk engine is told not to touch its
        own file. The exception's CLASS travels, never its text.
        """
        detail = type(exc).__name__ if exc is not None else "no exception"
        combined_path = Path(self._combined_state_file)
        damaged = combined_path.with_name(combined_path.name + ".corrupt")
        kept = "not preserved"
        try:
            if not damaged.exists():
                os.replace(str(combined_path), str(damaged))
                kept = f"preserved at {damaged.name}"
            else:
                kept = f"an earlier {damaged.name} is kept instead"
        except OSError as rescue_exc:
            kept = f"could not be preserved ({type(rescue_exc).__name__})"
        system_log.error(
            "C2-34: the combined state file %s (%s); the original is %s. The "
            "risk breaker is opened until /reset, and the paper book is "
            "whatever the legacy file or a fresh start left, which may be "
            "stale.", what, detail, kept)
        self.risk._fail_closed_restore(
            f"Combined state file {what} ({detail}; original {kept})",
            "COMBINED_FILE_FAIL_CLOSED", rescue=False)

    #: How many symbols' last refusals `/whynot` keeps, and how many a prune
    #: keeps once that is passed.
    _REJECTIONS_CAP = 100
    _REJECTIONS_KEEP = 50

    def _remember_rejection(self, symbol_key: str, record: dict) -> None:
        """Keep `record` as `symbol_key`'s last refusal, NEWEST LAST.

        The dict's order is the only recency this store has, and a plain
        assignment kept a re-refused symbol at its FIRST position: after BTC,
        ETH, BTC, `/whynot` with no symbol showed ETH as "the most recent
        rejection", and the cap pruned the symbols refused most often first.
        Removing before inserting makes insertion order refusal order, which
        is what every reader of this store assumes.
        """
        self._last_rejections.pop(symbol_key, None)
        self._last_rejections[symbol_key] = record
        if len(self._last_rejections) > self._REJECTIONS_CAP:
            for k in list(self._last_rejections)[:-self._REJECTIONS_KEEP]:
                self._last_rejections.pop(k, None)

    def _why_not_dropped(self, idea: Any, stage: str, reason: str = "") -> None:
        """The analysis that produced ``idea`` ended at ``stage`` here, not as
        an idea. Never raises: the record is a reading, not a gate."""
        from bot.core.why_not import WhyNotLog
        log = getattr(getattr(self, "analyzer", None), "why_not", None)
        if isinstance(log, WhyNotLog):
            try:
                log.amend(getattr(idea, "id", ""), stage, reason)
            except Exception as exc:
                system_log.debug("why-not amend skipped: %s", type(exc).__name__)

    def _why_not_confirm(self, idea: Any, user_id: str, result: Any) -> None:
        """Keep a confirm that placed nothing, with whose confirm it was.

        The reason is `refusal_words`, never the answer itself: the answer can
        carry a figure about the account it was refused on.
        """
        from bot.core.confirm_result import outcome_unverified, placed_nothing, refusal_words
        from bot.core.why_not import WhyNotLog
        log = getattr(getattr(self, "analyzer", None), "why_not", None)
        if not isinstance(log, WhyNotLog):
            return
        try:
            if outcome_unverified(result) or not placed_nothing(result):
                return
            log.refused_at_confirm(getattr(idea, "asset", "") if idea is not None else "",
                                   user_id, refusal_words(result))
        except Exception as exc:
            system_log.debug("why-not confirm record skipped: %s", type(exc).__name__)

    def detach_state_persistence(self) -> None:
        """Make this engine a READER of the operator's state, never a writer.

        For a second process that builds its own engine over the same data
        directory: `api_bridge.py`'s lifespan does. Every portfolio and risk
        save funnels through `_save_combined_state` below, which writes the
        WHOLE file from THIS instance's memory -- so a second instance's save
        is not a merge, it is its stale copy stamped over the bot's. Driven:
        the bot's streak breaker tripped, a paper close through the bridge
        saved, and a restarted bot came up with the breaker closed and the
        streak at 0. `PortfolioTracker`'s revision guard does not cover it:
        that guards the portfolio's own file, and production saves through
        this one. A revision guard HERE would be worse than none -- after one
        stray write the bot's own copy reads as the stale one and every
        breaker save it makes is refused -- so the fix is one writer.

        Idempotent. Nothing is lost: the bot remains the writer.

        Its RISK ENGINES are readers too (`RiskEngine.make_reader`), because two
        of their writes never pass through the combined saver: the ladder
        ledger, rewritten whole from this process's memory on every sized
        evaluation (the bridge's `/analyze` is one), and a per-user engine's
        own state file. `risk_for` marks every engine it builds after this.
        And its LLM spend ledger (`CostTracker.detach_from_file`), which
        writes the bot's spend file after every booking.
        """
        self._state_persistence_detached = True
        # The spend ledger too: its file is the bot's, and a copy of the bot's
        # day read at this process's start never moves again.
        _cost = getattr(self, "cost", None)
        if _cost is not None:
            _cost.detach_from_file()
        for _eng in [getattr(self, "risk", None),
                     *getattr(self, "_user_risk", {}).values()]:
            if _eng is not None:
                _eng.make_reader()

    def _save_combined_state(self) -> None:
        """Atomically write the OPERATOR's portfolio + risk state to a single file.
        Called by either portfolio._auto_save() or risk._save_state() whenever
        either component's state changes.

        Scope is the operator account by design (deep-audit #12). Per-user paper
        portfolios and per-user RiskEngines are deliberately NOT folded into this
        file — each persists independently and atomically to its OWN per-user file:
          • per-user portfolio → data/portfolio_{user}.json
            (MultiUserPortfolio.get / _load_existing; PortfolioTracker atomic save)
          • per-user risk      → data/risk_state_{user}.json
            (risk_for(user); RiskEngine._save_state_individual atomic save)
        Both are restored on startup from those files, so no per-user state is lost.
        Snapshotting them here too would create a second source of truth for the
        same account and risk write-skew between the two; keep this file
        operator-only. The test suite guards this intent
        (tests/test_combined_state_per_user_intent.py)."""
        if getattr(self, "_state_persistence_detached", False):
            # A reader (`detach_state_persistence`). Returning, not raising:
            # the risk engine falls back to its OWN file when this raises,
            # which would be the same stale write through a second door.
            return
        combined = {
            "version": 1,
            "portfolio": self.portfolio._export_state_dict(),
            "risk": self.risk._export_state_dict(),
            "written_at": datetime.now(UTC).isoformat(),
        }
        combined_path = Path(self._combined_state_file)
        combined_path.parent.mkdir(parents=True, exist_ok=True)
        # Keep one backup
        if combined_path.exists():
            backup = combined_path.with_suffix(".json.bak")
            try:
                import shutil
                shutil.copy2(str(combined_path), str(backup))
            except Exception:
                pass  # best-effort
        atomic_write_json(str(combined_path), combined, indent=2, default=str)
        # Persist the rename itself (not just the tmp contents) — best-effort.
        fsync_dir(str(combined_path))

    # -- Async swarm (optional, SWARM_ENABLED) --

    async def _start_swarm(self) -> None:
        """Build and start the swarm when SWARM_ENABLED is on. Never raises:
        a swarm that cannot start leaves the engine exactly as it was."""
        if not getattr(CONFIG, "swarm_enabled", False) or getattr(self, "_swarm", None) is not None:
            return
        try:
            from bot.core.swarm import SwarmCoordinator
            coordinator = SwarmCoordinator(
                risk_engine=self.risk,
                ticket_sink=self._swarm_enqueue_ticket,
                halt_sink=self._swarm_halt,
                queue_size=CONFIG.swarm_queue_size,
                heartbeat_interval_s=CONFIG.swarm_heartbeat_interval_s,
                heartbeat_timeout_s=CONFIG.swarm_heartbeat_timeout_s,
            )
            await coordinator.start()
        except Exception as exc:
            logger.warning("swarm failed to start: %s", type(exc).__name__)
            return
        self._swarm = coordinator
        self._transition_observers.append(coordinator.on_transition)
        audit(system_log, "Swarm started", action="swarm_start", result="OK")

    async def _stop_swarm(self) -> None:
        coordinator = getattr(self, "_swarm", None)
        if coordinator is None:
            return
        self._swarm = None
        try:
            self._transition_observers.remove(coordinator.on_transition)
        except ValueError:
            pass
        try:
            await coordinator.stop()
        except Exception as exc:
            logger.warning("swarm stop failed: %s", type(exc).__name__)
        audit(system_log, "Swarm stopped", action="swarm_stop", result="OK",
              data=coordinator.status())

    def _swarm_reset(self) -> None:
        """Resume the swarm with the engine (`/reset`). No-op with no swarm."""
        swarm = getattr(self, "_swarm", None)
        if swarm is not None:
            swarm.reset()

    def _swarm_report_anomalies(self, alerts) -> None:
        """Give the Sentinel each new black-swan alert. A critical one halts
        through `_swarm_halt`; the detector itself still only observes."""
        swarm = getattr(self, "_swarm", None)
        if swarm is None:
            return
        for alert in alerts or ():
            swarm.report_anomaly(
                getattr(getattr(alert, "anomaly_type", None), "value", "unknown"),
                getattr(alert, "severity", None),
                getattr(alert, "symbol", ""), getattr(alert, "description", ""))

    async def _swarm_halt(self, reason: str) -> None:
        """The swarm's halt is the engine's existing /halt, not a second one.
        If that path itself fails, the shared breaker is tripped directly:
        a halt that could not run must not leave entries open."""
        try:
            from bot.skills.skill_registry import HaltSkill
            await HaltSkill().execute(self, reason=f"swarm: {reason}")
        except Exception as exc:
            logger.error("swarm halt path failed: %s", type(exc).__name__)
            self.risk.emergency_halt(f"swarm: {reason}")

    def _swarm_enqueue_ticket(self, idea: TradeIdea, atr: Optional[float]) -> bool:
        """The swarm Executor's only door: put a risk-approved thesis in the
        pending book as a TICKET, the way a typed `/trade` is. It is not an
        engine idea, so the auto-confirm batch never takes it; a Confirm goes
        through `confirm_trade`, which re-runs the contextual risk gate and
        the compliance mint. Nothing is placed here."""
        if self._halted or self.risk.circuit_breaker_active:
            return False
        from bot.skills.manual_trade import register_manual_idea
        register_manual_idea(self, idea)
        if atr is not None and atr > 0:
            self._pending_atr[idea.id] = atr
        audit(trade_log, f"Swarm ticket queued for {idea.asset}",
              action="swarm_ticket", result="QUEUED",
              data={"trade_id": idea.id, "asset": idea.asset,
                    "direction": idea.direction.value})
        return True

    def _transition(self, new_state: AgentState, reason: str = "") -> None:
        """Transition the FSM to a new state. Every transition is audit-logged."""
        old_state = self.state
        transition = StateTransition(
            from_state=old_state,
            to_state=new_state,
            reason=reason,
        )
        self._state_history.append(transition)
        # L7: cap state history to prevent unbounded growth
        if len(self._state_history) > 1000:
            self._state_history = self._state_history[-500:]
        self.state = new_state
        self._last_state_change = time.time()
        audit(
            system_log,
            f"State transition: {old_state.value} -> {new_state.value}"
            + (f" ({reason})" if reason else ""),
            action="state_transition",
            data={"from": old_state.value, "to": new_state.value, "reason": reason},
        )
        for _observer in list(getattr(self, "_transition_observers", ())):
            try:
                _observer(old_state, new_state, reason)
            except Exception as _obs_exc:
                logger.debug("transition observer failed: %s", type(_obs_exc).__name__)

    @property
    def state_history(self) -> list[StateTransition]:
        """Full history of state transitions."""
        return self._state_history

    def set_confirmation_callback(self, cb: Callable) -> None:
        """Register the human-confirmation gate (e.g. Telegram inline keyboard)."""
        self._confirm_callback = cb

    def set_close_notify_callback(self, cb: Callable) -> None:
        """Register a callback to notify users when a trade is closed."""
        self._close_notify_callback = cb

    def set_sleeve_call_callback(self, cb: Callable) -> None:
        """Register the poster of an approved paper-sleeve channel call.

        Called as ``cb(html, skip=, claim=, on_sent=, on_fail=)`` for each
        approved item. ``skip`` is the groups that already have it.
        """
        self._sleeve_call_callback = cb

    def set_fill_notify_callback(self, cb: Callable) -> None:
        """Register a callback to notify users when a limit order is filled (opened)."""
        self._fill_notify_callback = cb

    def set_sync_notify_callback(self, cb: Callable) -> None:
        """Register a callback for periodic exchange-sync adoption notices
        ("SYNC: Adopted untracked …") — informational, NOT closes."""
        self._sync_notify_callback = cb

    def set_adopt_notify_callback(self, cb: Callable) -> None:
        """Register a callback to notify users when an exchange position is adopted."""
        self._adopt_notify_callback = cb

    def set_auto_confirm_notify_callback(self, cb: Callable) -> None:
        """Register a callback to notify when a trade is auto-confirmed."""
        self._auto_confirm_notify_callback = cb

    def set_owner_notify_callback(self, cb: Callable) -> None:
        """Register `cb(owner, kind, msg, close_slot)` for a per-user book's
        close, fill and sync messages. See `_announce_executor_message`."""
        self._owner_notify_callback = cb

    def set_public_open_callback(self, cb: Callable) -> None:
        """Register `cb(levels)` for the public channel's TRADE OPENED post.
        See `_announce_agent_open`."""
        self._public_open_callback = cb

    def _agent_open_ids(self, executor) -> set[str]:
        """The operator rows already open or announced, seeded once per book.

        The first ask about an executor takes the rows that are open now: a
        restart must not announce every position the book held before it, and
        neither must a `/venue` switch, whose new executor loads that venue's
        own saved book. Both callers ask BEFORE the call that can open a row
        (the confirm before `execute`, the monitor at the top of its live
        pass), so a row that opens after the seed is not in it.
        """
        held: Optional[tuple[Any, set[str]]] = getattr(self, "_agent_open_seen", None)
        if held is not None and held[0] is executor:
            return held[1]
        positions = getattr(executor, "_positions", None)
        rows = positions.items() if isinstance(positions, dict) else ()
        seen = {tid for tid, p in rows if getattr(p, "status", None) == "open"}
        self._agent_open_seen = (executor, seen)
        return seen

    async def _announce_agent_open(self, executor, trade_id: str) -> bool:
        """Announce the operator's position `trade_id` as opened, once.

        This is the one place an agent open is published: the public feed's
        ``trade_open`` event (which the website pushes to subscribers'
        phones), the channel's TRADE OPENED post and the website sync. It runs
        when the ROW is open -- at confirm for an order that filled there, and
        on the monitor pass after a resting limit fills. Before, all three
        fired at CONFIRM for any order that placed, a resting limit included,
        off the idea's levels rather than the order's; the fill that later
        opened the position was announced nowhere public, and a TRADE CLOSED
        was the channel's first word about a trade auto-confirm had opened.

        The operator's book only, by identity: a person's own account is
        private. The row must be the agent's own (`agent_feed.opened_levels`);
        an adopted one is synced and not announced. Answers whether it
        announced.
        """
        if executor is None or executor is not getattr(self, "live_executor", None):
            return False
        positions = getattr(executor, "_positions", None)
        pos = positions.get(trade_id) if isinstance(positions, dict) else None
        if pos is None or getattr(pos, "status", None) != "open":
            return False
        seen = self._agent_open_ids(executor)
        # Checked and marked with no await between: the confirm and a monitor
        # pass can both reach one row, and it is announced once.
        if trade_id in seen:
            return False
        seen.add(trade_id)
        try:
            self._sync_live_state_to_website()
        except Exception as exc:
            logger.debug("Live website sync skipped: %s", type(exc).__name__)
        from bot.core.agent_feed import FEED, open_event, opened_levels

        levels = opened_levels(pos)
        if levels is None:
            return False
        try:
            FEED.emit("trade_open", **open_event(levels))
        except Exception as exc:
            logger.debug("Agent feed open event skipped: %s", type(exc).__name__)
        cb = getattr(self, "_public_open_callback", None)
        if cb is not None:
            try:
                await cb(levels)
            except Exception as exc:
                logger.debug("Public open post skipped: %s", type(exc).__name__)
        return True

    async def _announce_new_agent_opens(self, executor) -> int:
        """Announce every operator row that opened since the seed.

        Read off the book's STATE, not off the message that reported it: a
        resting limit can be filled by the pending check, the drift fallback,
        a partial fill adopted at a cancel or a submission recovered by client
        id, and a list of those four is the shape where the fifth is missed.
        Ids no longer on the book are dropped from the record.
        """
        if executor is None or executor is not getattr(self, "live_executor", None):
            return 0
        positions = getattr(executor, "_positions", None)
        if not isinstance(positions, dict):
            return 0
        seen = self._agent_open_ids(executor)
        announced = 0
        for tid, pos in list(positions.items()):
            if getattr(pos, "status", None) != "open" or tid in seen:
                continue
            if await self._announce_agent_open(executor, tid):
                announced += 1
            seen.add(tid)
        seen.intersection_update(positions.keys())
        return announced

    async def _announce_executor_message(self, executor, kind: str, msg: str) -> None:
        """Hand one executor's message to whoever holds that book.

        The monitoring loops sweep `_all_live_executors()` -- the operator's
        book AND every per-user one -- and every message they produced went to
        the same three callbacks, which take a string and nothing else. Those
        callbacks were written for one account: the close one attaches the
        OPERATOR executor's last-close card, sends to the operator's chats,
        records into the operator's transcript, and forwards the close to the
        PUBLIC marketing channels as the agent's own trade. So under
        PER_USER_LIVE_ENABLED a user's close was published to the public
        channels, shown to the operator unlabelled (possibly under the
        operator's own card, when the symbols matched), written into the
        operator's history as a trade they had closed -- and never told to the
        person whose money it was.

        The OPERATOR's book is decided by IDENTITY, never by `user_id is None`:
        `None` meaning both "nobody in particular" and "the operator" is the
        two-meanings-under-one-name defect, and a per-user executor built
        without an id must not quietly become the operator's.

        A per-user book goes to `_owner_notify_callback` with its owner and
        ITS OWN last-close slot, and to nothing else -- the rule recorded for
        person-scoped alerts: a position belongs to a person, the person is
        told, and platform oversight has its own door (`/accounts`).
        """
        if kind not in ("close", "fill", "sync"):
            raise ValueError(f"unknown executor message kind: {kind!r}")
        if executor is self.live_executor:
            # Only the callback this kind needs is read: a dict of all three
            # raised on an engine carrying one, inside every site's `except`,
            # and the note vanished at DEBUG.
            cb = getattr(self, f"_{kind}_notify_callback", None)
            if cb is not None:
                await cb(msg)
            return
        if self._owner_notify_callback is None:
            return
        owner = getattr(executor, "user_id", None)
        slot = getattr(executor, "_last_close_data", None) if kind == "close" else None
        await self._owner_notify_callback(
            "" if owner is None else str(owner), kind, msg, slot)

    # -- Main loop --

    async def _refit_stale_learned_curves(self) -> list:
        """Refit, once, the learned curves saved under an older sample reading.

        Such a curve rests on samples the current rule does not count, and the
        auto-refit's count starts at zero with this process, so without this it
        stays applied for up to `learning_auto_refit_interval` closes after the
        deploy that changed the rule. It follows the auto-refit flag, because
        refitting on its own is what that flag authorises, and a reader engine
        writes nothing the bot owns. Answers the learners it refit.
        """
        if (not CONFIG.analyzer.learning_auto_refit_enabled
                or getattr(self, "_state_persistence_detached", False)):
            return []
        try:
            from bot.learning.auto_refit import refit_stale
            refit = await asyncio.to_thread(refit_stale, getattr(self, "analyzer", None))
        except Exception as exc:
            system_log.warning("Startup refit of stale learned curves failed: %s", exc)
            return []
        if refit:
            audit(system_log,
                  f"Refit at startup, counted under an older rule: {', '.join(refit)}",
                  action="learning_refit_stale", result="REFIT")
        return refit

    async def run(self) -> None:
        """Start the continuous scan-analyze-monitor loop."""
        self._running = True
        self._transition(AgentState.IDLE, "engine started")
        audit(
            system_log,
            "Engine started",
            action="start",
            data={"simulation": CONFIG.simulation_mode},
        )
        await self._refit_stale_learned_curves()
        await self._start_swarm()
        # Start WebSocket feed for real-time price monitoring
        try:
            await self.ws_feed.start()
        except Exception as e:
            system_log.warning("WebSocket feed failed to start: %s", e)
        # Start dashboard pusher — only exists when configured (see __init__).
        if self.dashboard_pusher is not None:
            try:
                await self.dashboard_pusher.start()
            except Exception as e:
                system_log.warning("Dashboard pusher failed to start: %s", e)
        # Subscribe to core symbols so the WS connection stays alive
        # even when no positions are open.  Position-specific symbols
        # are added dynamically in _check_open_positions().
        self.ws_feed.subscribe(["BTC/USDT", "ETH/USDT", "SOL/USDT"])

        # Startup reconciliation: sync local state with exchange before
        # accepting any new signals. Catches positions closed/opened
        # during downtime or crashes.
        if CONFIG.is_live():
            # Keys that open the operator's own account first, so no second
            # executor for it is rebuilt below (one account, one executor).
            if getattr(CONFIG, "per_user_live_enabled", False):
                try:
                    await self.check_operator_account_links()
                    self._operator_link_checked_at = time.monotonic()
                except Exception as exc:
                    logger.warning("operator-account link check failed at boot: %s",
                                   type(exc).__name__)
            # Rebuild per-user executors so their persisted positions are
            # reconciled/monitored from startup (no-op while per-user is off).
            self._rehydrate_user_executors()
            # Reconcile every account (operator + any per-user). With per-user
            # off this loops once over the operator — identical to before.
            for _ex in self._all_live_executors():
                try:
                    reconciled = await _ex.reconcile_positions()
                    for msg in reconciled:
                        audit(trade_log, f"Startup reconcile: {msg}",
                              action="startup_reconcile", result="CLOSED")
                except Exception as exc:
                    audit(system_log, f"Startup reconciliation error: {exc}",
                          action="startup_reconcile", result="ERROR")

                # Startup position sync: ensure tracked leverage and margin mode
                # match exchange reality. Catches manual changes on exchange or
                # mismatches from dynamic leverage not applying.
                try:
                    await _ex.sync_positions_from_exchange()
                except Exception as exc:
                    audit(system_log, f"Startup position sync error: {exc}",
                          action="startup_position_sync", result="ERROR")

                # Startup SL/TP verification: ensure all open positions have
                # SL/TP orders on exchange. Catches cases where SL/TP placement
                # failed silently (margin mode mismatch, precision errors, etc.)
                try:
                    await _ex.verify_and_fix_sltp()
                except Exception as exc:
                    audit(system_log, f"Startup SL/TP verification error: {exc}",
                          action="startup_sltp_verify", result="ERROR")

            # EXCHANGE = SOURCE OF TRUTH: sync the OPERATOR portfolio with the
            # exchange (per-user portfolios are isolated and not part of this
            # operator-level ghost/orphan sweep).
            try:
                sync_msgs = await sync_portfolio_with_exchange(self)
                for msg in sync_msgs:
                    audit(system_log, f"Exchange sync: {msg}",
                          action="startup_exchange_sync", result="SYNCED")
                # Positions adopted at boot (bot restarted while carrying a
                # live position) must reach the website too — the close-time
                # sync alone leaves them invisible on the dashboard.
                try:
                    self._sync_live_state_to_website()
                except Exception as _sync_exc:
                    logger.debug("Startup live website sync skipped: %s", _sync_exc)
            except Exception as exc:
                audit(system_log, f"Startup exchange sync error: {exc}",
                      action="startup_exchange_sync", result="ERROR")

        # Roadmap P0: exponential backoff on repeated tick failures. Previously a
        # persistent error (exchange outage, auth failure) retried every scan
        # interval forever, hammering the API (ban risk) and masking a degraded
        # state where positions may be unmonitored. Now we back off and escalate.
        _consecutive_failures = 0
        _BACKOFF_CAP_S = 300.0
        _BACKOFF_EXP_MAX = 32
        # The position guard runs beside the loop, and ends with it however
        # it ends: returned, raised, or cancelled by bot.main's SIGTERM
        # handler, which cancels this task before it calls stop().
        if getattr(CONFIG.monitoring, "position_guard_enabled", True):
            self._start_position_guard()
            self._end_guard_with(asyncio.current_task())
        # The website's cards, signal stream and Deep Scan, kept fresh by the
        # engine rather than by whoever last typed /scan
        # (`bot/core/website_refresh.py`). Ends with this loop, like the guard.
        self._start_website_refresh()
        while self._running:
            try:
                await self._tick_guarded()
                _consecutive_failures = 0
                self._tick_consecutive_failures = 0
                # A tick that succeeded makes the stored error history, not
                # current state. Surfaces must not keep showing it.
                self._last_tick_error = None
                # Dead-man's switch: ping an external health endpoint (e.g.
                # healthchecks.io) after each successful tick, so a DEAD
                # process — the one failure mode Telegram alerting can never
                # report — raises an alarm at the monitor's grace timeout.
                # Throttled + fail-open; no-op unless HEALTHCHECK_PING_URL set.
                await self._with_maintenance_cap(
                    self._maybe_ping_healthcheck(), "healthcheck ping")
                await self._with_maintenance_cap(
                    self._maybe_check_monitor_liveness(), "monitor liveness")
                # Web wallet (2b): pull any pending exchange-credential requests
                # the website queued and import them into the credential store.
                # Throttled, fail-open, no-op unless BOT_SYNC_SECRET is set; the
                # first pull after boot also hands the website the bot's sealing
                # key, which is what turns its connect form on.
                await self._with_maintenance_cap(
                    self._maybe_pull_web_credentials(), "web credential pull")
                # One account, one executor: re-check stored Bitget links
                # against the operator's account now and then (a key linked
                # before the refusal existed, or operator keys that changed).
                if (getattr(CONFIG, "per_user_live_enabled", False)
                        and time.monotonic() - getattr(self, "_operator_link_checked_at", 0.0)
                        >= self.OPERATOR_LINK_CHECK_EVERY_S):
                    self._operator_link_checked_at = time.monotonic()
                    await self._with_maintenance_cap(
                        self.check_operator_account_links(), "operator-account link check")
                # Web wallet (3b): process any emergency-stop flatten requests
                # (close the user's live positions via THEIR own executor). Async,
                # fail-open, throttled; guarded so it never touches another
                # account's positions.
                await self._with_maintenance_cap(
                    self._maybe_flatten_web_requests(), "web flatten requests")
                # Nightly LLM self-audit (advisory-only, human merge gate):
                # spawns as a background task at the configured quiet hour,
                # at most once per ~24h; the proactive monitor delivers the
                # report. Fail-open — a broken audit never touches trading.
                try:
                    if getattr(CONFIG, "self_audit_enabled", False):
                        from bot.core.self_audit import SELF_AUDIT
                        SELF_AUDIT.maybe_spawn(self)
                except Exception as _sa_exc:
                    system_log.debug("self-audit spawn skipped: %s", _sa_exc)
                # Continuous Proof-of-PnL publishing: re-derive the operator's
                # verifiable track record from raw fills, seal it, and persist it
                # as the latest publication — so the public /proof feed and the
                # MCP get_proof_of_pnl tool serve live data instead of an empty
                # store. Cadenced by the publisher, fail-open, DEFAULT-OFF
                # (PROOFOFPNL_PUBLISH_ENABLED); never touches trading.
                try:
                    await self._with_maintenance_cap(
                        self._maybe_publish_proofofpnl(), "proof-of-pnl publish")
                except Exception as _pop_exc:
                    system_log.debug("Proof-of-PnL publish tick skipped: %s", _pop_exc)
                # Per-user opt-in leaderboard publishing (community track).
                # Triple-gated default-OFF, throttled, fail-open — see method.
                try:
                    await self._with_maintenance_cap(
                        self._maybe_publish_user_leaderboards(), "user leaderboards")
                except Exception as _ulb_exc:
                    system_log.debug("User leaderboard tick skipped: %s", _ulb_exc)
                # Verifiable seasons: freeze in-window sealed statements into
                # the current season's standings. Local-disk only, fail-open.
                try:
                    self._maybe_snapshot_board_season()
                except Exception as _ssn_exc:
                    system_log.debug("Season snapshot tick skipped: %s", _ssn_exc)
            except Exception as exc:
                _consecutive_failures += 1
                self._tick_consecutive_failures = _consecutive_failures
                audit(
                    system_log,
                    f"Engine tick error (#{_consecutive_failures}): {exc}",
                    action="tick",
                    result="ERROR",
                    data={"consecutive_failures": _consecutive_failures,
                          "phase": (getattr(self, "_last_phase_timeout", None)
                                    or {}).get("phase")},
                )
                # Remember WHAT failed, for the surfaces that have to explain
                # it. The audit line above carries the exception and the phase
                # and then they are gone: the warning-rate alert that fires off
                # this counter guessed "Usually transient (exchange API / WS)"
                # — a named subsystem, asserted from nothing, on the alert that
                # tells an operator new entries are suppressed. CLAUDE.md
                # records what reading a heuristic as a verdict cost here
                # already: 37 timed-out ticks pointed at the wrong subsystem.
                #
                # CLASS NAME ONLY, never str(exc). Driver messages carry URLs,
                # query strings and occasionally credentials, and this reaches
                # Telegram. Same rule /readyz follows with its fixed reason
                # vocabulary, for the same reason.
                try:
                    self._last_tick_error = {
                        "type": type(exc).__name__,
                        "consecutive": int(_consecutive_failures),
                        # The last phase TIMEOUT, which may or may not be this
                        # tick's fault. Reported as its own fact and never as
                        # "the phase this error happened in" — attributing an
                        # exception to a stale phase record would manufacture
                        # exactly the false cause this block exists to stop.
                        "last_phase_timeout": (
                            getattr(self, "_last_phase_timeout", None) or {}
                        ).get("phase"),
                        "at": time.monotonic(),
                    }
                except Exception:
                    pass
                # Feed the warning-rate breaker so sustained failures can trip it.
                try:
                    self.risk.record_warning("engine_tick_failure")
                except Exception:
                    pass
                if _consecutive_failures >= 3:
                    audit(
                        system_log,
                        f"Engine tick has failed {_consecutive_failures} times in a row "
                        f"— trading may be degraded/unmonitored",
                        action="tick", result="CRITICAL_CONSECUTIVE_FAILURES",
                        data={"consecutive_failures": _consecutive_failures},
                    )
                # The reciprocal watchdog over the proactive monitor ran on a
                # SUCCESSFUL tick only, so during a failure streak -- the
                # stretch the monitor exists to report -- nothing checked
                # that the monitor was alive. Throttled and fail-open, like
                # its call on the success path. The healthcheck ping stays
                # on the success path alone: an external dead-man's switch
                # that is fed by failing ticks cannot alarm on them.
                await self._with_maintenance_cap(
                    self._maybe_check_monitor_liveness(), "monitor liveness")
                # Exponential backoff (2x per failure, capped) instead of a tight retry loop.
                # The exponent is bounded before the multiply: `base * 2**n`
                # converts the int to a float and raises OverflowError once n
                # reaches 1024 (at least 85 hours of backoffs at the cap). That
                # raised out of this handler and out of run(), which
                # `bot.main` reports as an engine crash and restarts. Every
                # exponent past the bound gives the cap anyway.
                base = self._compute_smart_scan_interval()
                backoff = min(base * (2 ** min(_consecutive_failures, _BACKOFF_EXP_MAX)),
                              _BACKOFF_CAP_S)
                await self._sleep_watching_stops(backoff, base)
                continue
            _sleep_s = self._compute_smart_scan_interval()
            # Stamp the plan BEFORE parking: the stall watchdog treats time
            # inside a declared sleep as healthy, however long the smart-scan
            # interval legitimately is.
            self._next_tick_due_ts = time.monotonic() + _sleep_s
            await asyncio.sleep(_sleep_s)

    async def _tick_guarded(self) -> None:
        """_tick() under a hard liveness cap — the self-HEAL to the monitor's
        TICK_STALL self-diagnosis. A parked await (a network call whose
        timeout isn't effective) used to hang the loop forever; now it is
        cancelled and re-raised so the run() failure path COUNTS it (backoff,
        degraded alerts) and the loop recovers without a human restart. The
        cap is deliberately far above any legitimate tick (default 900s,
        1.5x the TICK_STALL threshold, so the stall alert with its stack
        diagnosis still fires first). 0 disables the guard entirely.

        A CANCELLED tick gets no backstop. The engine task is cancelled for
        one reason, a stop request (`bot.main`'s SIGTERM handler), and the
        `finally` below used to run a full SL/TP monitor pass on the way
        out, which can cancel stops and send market closes. Starting that at
        the moment a supervisor is counting down to SIGKILL is how a close
        is cut between cancelling a position's stop and flattening it. The
        stops resting on the venue stay where they are, and the next boot's
        monitor and reconcile take the book up from there. A hard-timeout
        cancellation is not this case: `wait_for` turns it into a
        TimeoutError, and the backstop still runs."""
        cap = float(getattr(CONFIG.monitoring, "tick_hard_timeout_sec", 0.0) or 0.0)
        stopping = False
        try:
            if cap <= 0:
                await self._tick()
                return
            try:
                await asyncio.wait_for(self._tick(), timeout=cap)
            except asyncio.TimeoutError:
                audit(
                    system_log,
                    f"Tick exceeded the {cap:.0f}s hard timeout — cancelled the "
                    f"parked await to recover the loop (see the TICK_STALL stack "
                    f"diagnosis in the log for where it hung)",
                    action="tick", result="HARD_TIMEOUT",
                )
                raise
        except asyncio.CancelledError:
            stopping = True
            raise
        finally:
            if not stopping:
                await self._backstop_position_monitor()

    async def _sleep_watching_stops(self, total: float, step: float) -> None:
        """Wait out a failure backoff without leaving the stops unwatched.

        The backoff exists so a persistent failure does not retry the scan and
        the analysis in a tight loop against the venue and the model. It also
        stopped the SL/TP monitor: after a failed tick the loop slept up to
        `_BACKOFF_CAP_S` with nothing watching the book. Driven with the
        analyze phase timing out at its 300s cap every tick, the monitor ran
        once every 605s (the 300s phase, the 300s sleep, the scan) where a
        slow but successful tick leaves a gap of one scan interval plus the
        tick.

        So the sleep is cut into steps of the normal scan interval and the
        monitor runs after each one. That is the rate a healthy loop already
        reads positions at, so the backoff still spares the venue and the
        model everything a failing tick costs and adds nothing a healthy loop
        does not already do.

        The steps are COUNTED rather than read off the clock, so the total
        sleep is the backoff and a monitor pass adds its own duration to the
        wait. The stall watchdog reads `_next_tick_due_ts`, so it is stamped
        before every step and before every pass: a pass may take up to the
        per-phase cap, and a declared wait that a bounded pass overruns would
        page TICK_STALL over a loop that is doing its job. With the cap
        disabled a pass is unbounded, and one that hangs past the declared
        wait is a hang, which is what the watchdog should say.
        """
        if not step > 0:
            # A scan interval of 0 gives no step: one plain sleep, the old
            # behaviour. A step as long as the whole wait needs no branch of
            # its own: the loop below makes one sleep and no pass.
            self._next_tick_due_ts = time.monotonic() + total
            await asyncio.sleep(total)
            return
        left = total
        while left > 0:
            chunk = min(step, left)
            self._next_tick_due_ts = time.monotonic() + left
            await asyncio.sleep(chunk)
            left -= chunk
            if left <= 0:
                return
            # The phase cap is clamped to [0, 3600] where it is declared, so
            # it is never None and never negative; 0 means no cap.
            cap = float(CONFIG.monitoring.tick_phase_timeout_sec)
            self._next_tick_due_ts = time.monotonic() + left + cap
            await self._backstop_position_monitor(during_backoff=True)

    async def _backstop_position_monitor(self, *, during_backoff: bool = False) -> None:
        """Watch the stops even when the tick died before reaching them.

        WHY. _check_open_positions is the SL/TP monitor, and its call site
        carries the comment "this is the SL/TP monitor on every tick". It was
        not on every tick. In the normal path it runs LAST, after scan and
        analyze, and two ordinary outcomes jumped straight over it:

          * the scan returning no signals — `if not signals: ... return`,
            which is a routine result, not an error;
          * the analyze phase blowing its per-phase cap — fatal=True there is
            deliberate (a half-finished sweep must not stamp the freshness
            gate), and the re-raise unwound the rest of the tick with it.

        Neither is a crash. Both left open positions unwatched until the next
        tick, and a persistently slow analyze phase leaves them unwatched for
        as long as it keeps failing — which is precisely when an exchange is
        struggling and a stop matters most.

        The scan-phase comment claimed "positions were checked earlier in this
        same tick". They were not; only the early-return branches do that.

        Non-fatal on purpose: a back-stop that can itself take the loop down
        is not one. It is never silent — reaching it means a tick skipped its
        monitor, and that is worth a line on the operator surface.

        THREE outcomes on that line, not two. See the comment on the flag
        check below: `fatal=False` returns None on a timeout, so "did not
        raise" and "watched the stops" are different facts and only one of
        them is the good news.

        `during_backoff` is the pass `_sleep_watching_stops` runs between
        failed ticks. The tick's own flag describes a check made before the
        failure, so it is cleared first; the pass is new evidence or none.
        """
        if during_backoff:
            self._positions_monitored_tick = False
        elif getattr(self, "_positions_monitored_tick", False):
            self._record_position_watch("tick")
            return
        what = "positions (backoff)" if during_backoff else "positions (backstop)"
        try:
            await self._phase(self._check_open_positions(), what, fatal=False)
        except asyncio.CancelledError:
            # Shutdown, not a verdict. Recording "unwatched" here would put a
            # red line on /positions for every clean stop of the process.
            raise
        except Exception as exc:  # noqa: BLE001 — a back-stop never re-raises
            audit(system_log,
                  f"Backstop position monitor failed: {exc}",
                  action="positions_backstop", result="ERROR")
            self._record_position_watch("error")
            return
        # RETURNING IS NOT EVIDENCE IT RAN. `fatal=False` is the whole reason
        # this call cannot take the loop down, and it buys that by returning
        # None on a timeout instead of raising — so a back-stop cancelled at
        # its cap, having watched nothing, arrives here exactly like one that
        # completed. Auditing RAN off that is a failed read rendered as a
        # success, on the guard that exists because the stops were already
        # missed once.
        #
        # `_check_open_positions` sets the flag at its END, which is the only
        # thing in the process that can tell the two apart. Three outcomes,
        # not two.
        why = ("The tick loop is backing off after a failed tick"
               if during_backoff else "Tick ended before its position check")
        if getattr(self, "_positions_monitored_tick", False):
            audit(system_log,
                  f"{why} — ran the SL/TP monitor as a backstop",
                  action="positions_backstop", result="RAN")
            self._record_position_watch("backstop")
        else:
            audit(system_log,
                  f"{why} AND the backstop SL/TP monitor did not complete — "
                  f"open positions are unwatched for this pass",
                  action="positions_backstop", result="INCOMPLETE")
            self._record_position_watch("incomplete")

    #: Verdicts `_record_position_watch` may store. WATCHED means the SL/TP
    #: monitor completed on this tick; the other two mean it did not. A value
    #: outside this set is not assumed to be either — see `position_watch`.
    _POSITION_WATCH_WATCHED = ("tick", "backstop")
    _POSITION_WATCH_UNWATCHED = ("incomplete", "error")

    def _record_position_watch(self, outcome: str) -> None:
        """Remember whether this tick's SL/TP monitor actually ran.

        FOUR outcomes, because the operator question is not yes/no:

          tick        the tick reached its own position check and it finished
          backstop    the tick died early; the back-stop watched the stops
          incomplete  the back-stop ran and did NOT finish — stops unwatched
          error       the back-stop raised — stops unwatched

        `backstop` is deliberately not folded into `tick`. Both mean the stops
        were watched, but one of them means the tick is failing, and an
        operator reading /positions during a degraded loop is entitled to know
        which guarantee is holding their money.

        `unwatched_streak` is the number that separates a blip from the danger
        `_backstop_position_monitor` names in its own docstring: "a
        persistently slow analyze phase leaves them unwatched for as long as
        it keeps failing". One is noise; five in a row is the incident.

        Guarded. This runs on the NORMAL path of every tick, from inside
        `_tick_guarded`'s finally — an exception raised here would propagate
        out of the finally and REPLACE whatever real error the tick was
        already carrying. Instrumentation may not change what happens when
        things go wrong.
        """
        try:
            prev = getattr(self, "_last_position_watch", None)
            streak = int((prev or {}).get("unwatched_streak") or 0)
            if outcome in self._POSITION_WATCH_UNWATCHED:
                streak += 1
            elif outcome in self._POSITION_WATCH_WATCHED:
                streak = 0
            # An outcome in neither tuple leaves the streak alone rather than
            # clearing it: a value this method does not recognise is not
            # evidence that the stops were watched.
            self._last_position_watch = {
                "outcome": outcome,
                "unwatched_streak": streak,
                "at": time.monotonic(),
            }
        except Exception:
            pass

    def position_watch(self) -> dict | None:
        """The last recorded SL/TP-monitor verdict, with its age.

        Returns None when nothing has been recorded — the engine has not
        completed a tick yet. The caller must render that as UNKNOWN and not
        as healthy: the whole reason this exists is that "could be
        unmonitored" was the most alarming sentence on the operator's screen
        and nothing downstream could resolve it.

        `age_s` is None when the timestamp is unreadable rather than 0.0,
        which would read as "just now" — the most reassuring possible answer
        manufactured from a failed read.
        """
        rec = getattr(self, "_last_position_watch", None)
        if not isinstance(rec, dict) or not rec.get("outcome"):
            return None
        out = dict(rec)
        at = rec.get("at")
        out["age_s"] = ((time.monotonic() - float(at))
                        if isinstance(at, (int, float)) and not isinstance(at, bool)
                        else None)
        return out

    #: Stages of one analysis, in the order they run. Bound to the module
    #: constant so there is exactly one list.
    ANALYSIS_STAGES = ANALYSIS_STAGES

    def _stage_enter(self, symbol: str, stage: str) -> None:
        """Mark which stage THIS symbol's analysis is entering.

        _stage_add accumulates COMPLETED stages. A cancelled analysis never
        completes one, so the batch totals said where finished work went and
        nothing about where a hung symbol was stuck — the operator got
        "gave up on FET/USDT after 90s" (#998) with no way to tell an
        exchange fetch from an LLM call without reading logs.

        Measured, not inferred. The alternative — "last completed stage + 1"
        — guesses, and a guess on a diagnosis surface is what this codebase
        keeps removing. Fail-open: instrumentation must never break a tick.
        """
        try:
            inflight = getattr(self, "_stage_inflight", None)
            if inflight is None:
                inflight = self._stage_inflight = {}
            inflight[str(symbol)] = stage
            # Bounded: one entry per in-flight analysis, cleared on exit, but
            # a cancelled task's finally may not run before the next batch.
            if len(inflight) > 500:
                inflight.clear()
        except Exception:
            pass

    def _stage_exit(self, symbol: str) -> None:
        """Analysis finished (any outcome) — it is no longer in a stage."""
        try:
            inflight = getattr(self, "_stage_inflight", None)
            if inflight is not None:
                inflight.pop(str(symbol), None)
        except Exception:
            pass

    def _stage_add(self, stage: str, seconds: float) -> None:
        """Accumulate time spent in one stage of one analysis.

        Summed ACROSS the batch, not per signal. With bounded concurrency the
        sum exceeds wall-clock — twelve analyses each spending 15s in the LLM
        contribute 180s to a phase that ran for 231s. That is the point: the
        SHARE tells you which stage to attack, and wall-clock alone never
        could.

        Safe under asyncio without a lock: `+=` on a float completes between
        awaits, and the loop is single-threaded.

        Fail-open. Instrumentation that can break a tick is not worth having,
        which the phase recorder learned the hard way on the failure path.
        """
        try:
            acc = self._stage_totals
            if acc is not None and stage in acc:
                acc[stage] += float(seconds)
        except Exception:
            pass

    def _forecast_analyze_capacity(self, of: int) -> Optional[dict]:
        """Can `of` signals finish inside the analyze phase cap?

        Returns None when it cannot be known — no measured throughput yet, no
        phase cap configured, or a prior batch that completed zero analyses.
        Omit, never invent: a forecast built from a guessed rate would be a
        fabricated number on an operator surface, and the whole reason this
        exists is that guessed causes shipped two wrong fixes.

        The rate is effective wall-clock throughput from the previous batch,
        so it already carries the concurrency in force. That matters:
        dividing per-analysis latency by hand ignores the 12-way concurrency
        and lands ~12x off, which is how a serial-chain theory got as far as
        it did.

        AND THE NUMERATOR IS ANALYSES, NOT ATTEMPTS. The sentence this feeds
        says "{n} will not be ANALYSED", and a symbol that gave up at
        `analysis_timeout_sec` was attempted and analysed nothing. Scoring the
        attempt rate answers a question nobody asked: on 2026-09-16, 37
        attempts and 16 give-ups in a 300s phase is 8.1s per attempt and
        14.3s per analysis, and the card said "at least 3 will not be
        analysed" of 40 where the honest figure was 19.

        `rate_basis` says which rate was used, because an older record
        carries no give-up count and there is no honest way to derive one.
        `attempt` is not a failure — it is the measurement the batch left —
        but it is a WIDER claim than the sentence makes, and the reader is
        told rather than left to assume.
        """
        # The cap that kills the batch is the PHASE cap, not
        # analysis_timeout_sec (which bounds one analysis). Getting those two
        # confused is what made "exceeded its 300s" read as a per-symbol
        # limit. Read the same value _phase() enforces, from the same place.
        cap = float(getattr(CONFIG.monitoring, "tick_phase_timeout_sec", 0.0) or 0.0)
        tp = getattr(self, "_analyze_throughput", None)
        if cap <= 0 or of <= 0 or not isinstance(tp, dict):
            return None
        # ANALYSIS RATE FIRST, and the attempt rate only as a NAMED fallback.
        # `per_analysis_s` is None both for an older record (no give-up count)
        # and for a batch whose every attempt gave up — the second is a real
        # reading of "nothing was analysed", and dividing by zero analyses
        # would be a rate manufactured from it.
        per = _positive(tp.get("per_analysis_s"))
        basis = "analysis"
        analysed, gave_up = tp.get("analysed"), tp.get("gave_up")
        if per is None:
            # A COUNTED ZERO IS A MEASUREMENT, AND IT IS THE LOUDEST ONE
            # THIS INSTRUMENT CAN TAKE -- so it must not be read as the
            # absence of one. `per_analysis_s` is None for two different
            # facts: nobody counted (an older record), and nothing
            # completed. Only the first is unmeasured.
            #
            # Falling through to the attempt rate on the second reports "at
            # least 3 of 40 will not be analysed" from a batch that analysed
            # NONE of its 37 -- and prints it on the same card as the clause
            # saying so. Two numbers, opposite stories, and the wrong one is
            # the reassuring one. There is no rate to divide by, so the
            # forecast ABSTAINS: `analysed` and `gave_up` are on the record
            # and the phase-timeout line beside this one reports what the
            # batch did. Omitting one dead source is the strategy for a
            # composite view; manufacturing a number for it is not.
            if (isinstance(analysed, int) and not isinstance(analysed, bool)
                    and analysed == 0):
                return None
            per = _positive(tp.get("per_attempt_s"))
            basis = "attempt"
        if per is None:
            return None
        attempts = int(tp.get("attempts") or 0)
        needed = of * per
        fits = int(cap / per)
        rec: dict[str, Any] = {
            "of": of,
            "per_signal_s": round(per, 2),
            # WHICH rate that is. Kept beside the figure rather than inferred
            # from the presence of `gave_up`, so one reading decides it.
            "rate_basis": basis,
            "needed_s": round(needed, 1),
            "cap_s": round(cap, 1),
            "fits": fits,
            # How many will simply never be looked at this tick. Reported as a
            # count, because "57%" was the number that got read as progress
            # rather than as a shortfall.
            "shortfall": max(0, of - fits),
            "measured_from": attempts,
            # What the measuring batch was ASKED to do. Together with
            # measured_from this says whether the rate came from a batch that
            # finished — and when it did not, every number above is a bound
            # rather than an estimate. See `partial`.
            "measured_of": int(tp.get("of") or 0),
            # The give-up half, three-valued. `None` is an older record that
            # never counted them, NOT a batch where none gave up — the card
            # keeps those apart, because "none gave up" is an all-clear and
            # "nobody counted" is not.
            "gave_up": None if gave_up is None else int(gave_up),
            "analysed": None if analysed is None else int(analysed),
            # What those give-ups cost the PHASE, which is the figure that
            # makes the per-symbol cap actionable: each burns the full cap,
            # and concurrency is how many burn at once. None when either
            # input is unread — a cost derived from a guessed concurrency is
            # the fabricated number this function exists to refuse.
            "gave_up_cost_s": give_up_cost_s(gave_up),
        }
        # A cancelled batch's rate EXCLUDES the analyses still running when the
        # cap hit, and those are by construction the slow ones. So per_signal_s
        # is a floor on the true per-signal cost, `fits` is a ceiling, and
        # `shortfall` is a floor. On 2026-09-02 that read as "4 will not be
        # analysed" on a tick that analysed 20 of 40 — the forecast was honest
        # about its own inputs and the sentence built from it was not.
        #
        # The bias cannot be corrected from biased data, so the numbers are
        # unchanged and only the CLAIM weakens: the renderer says "at least".
        rec["partial"] = bool(rec["measured_of"] > 0
                              and rec["measured_from"] < rec["measured_of"])
        if rec["shortfall"] > 0:
            audit(scan_log,
                  f"Analyze budget short: {of} signals at "
                  f"{per:.1f}s/{basis} needs ~{needed:.0f}s against a "
                  f"{cap:.0f}s cap — about {fits} will fit and "
                  f"{rec['shortfall']} will not be analysed this tick. "
                  f"Lower TOP_MOVERS_COUNT or raise "
                  f"SCAN_ANALYSIS_CONCURRENCY."
                  + (f" {rec['gave_up']} of {attempts} attempts gave up at "
                     f"the per-symbol cap and analysed nothing — lowering "
                     f"ANALYSIS_TIMEOUT_SEC is what shortens that."
                     if rec["gave_up"] else ""),
                  action="analyze_capacity", result="SHORT", data=rec)
        return rec

    def _record_sweep_complete(self, started: float) -> None:
        """A background sweep FINISHED. Stamp when, and how long it took.

        Read by the Telegram freshness gate, which decides whether a "Latest
        Signal" tap can be answered from this sweep or has to run a live
        re-scan. Both numbers matter and they answer different questions:

          _last_scan_time        when the answer on file was taken
          _last_sweep_duration_s how far apart consecutive answers are, which
                                 is what makes "is it stale" answerable at all

        CALLED ON TWO PATHS, because a sweep that found nothing is still a
        sweep and is in fact the case the gate exists for — an operator taps,
        nothing is queued, and "we looked 40s ago and the tape is quiet" is the
        honest instant answer. Recording only after the analyze phase would
        have missed it entirely.

        NOT CALLED WHEN THE SCAN FAILED. `_phase(..., fatal=False)` returns
        None on a timeout, and `if not signals:` cannot tell that from an empty
        list. Stamping a failed scan would make the gate report "the sweep ran
        and found nothing" when the truth is that nothing was read — a failed
        read rendered as an empty result, which is the one thing this codebase
        refuses to do. The caller tests `is None`, not falsiness.
        """
        now = time.monotonic()
        self._last_scan_time = now
        # RC-2026-014: the health monitor's `last_successful_scan`. This is the
        # right seam precisely BECAUSE of the paragraph above -- it is not
        # reached when the scan failed, so the stamp cannot come to mean "we
        # tried" instead of "we read the tape".
        self.health.record_scan()
        if started > 0:
            self._last_sweep_duration_s = max(0.0, now - started)

    def _record_analyze_throughput(self, done: int, of: int, elapsed: float,
                                   gave_up: Optional[int] = None,
                                   analysed: Optional[int] = None) -> None:
        """Remember effective throughput so the NEXT batch can forecast.

        Recorded from timed-out batches too: a batch that got through 90 of
        161 measured a real rate for those 90. Discarding it because the phase
        died would throw away the only measurement taken during the exact
        conditions worth forecasting.

        `done` COUNTS ATTEMPTS, AND THAT IS NOT THE SAME NUMBER. The batch's
        `finally` increments it for a symbol that gave up at
        `analysis_timeout_sec` exactly as readily as for one that finished --
        `tests/test_status_counts_attempts_not_analyses.py` says so in its own
        docstring, and the fix it describes reached the LABEL on the status
        card and stopped there. `elapsed / done` is therefore seconds per
        ATTEMPT, and the forecast built on it says "{n} will not be ANALYSED",
        which is a different quantity: a give-up burns the full per-symbol cap
        and produces nothing.

        Measured on the live incident of 2026-09-16 -- 37 attempted, 16 gave
        up, phase cancelled at its 300s cap -- that is 8.1s per attempt
        against 14.3s per analysis, and a card reading "at least 3 will not be
        analysed" where 19 of the 40 were not.

        `analysed` IS A COUNT, NOT `done - gave_up`. That subtraction is the
        `losses = len(all) - wins` shape, and it is wrong here for two
        reachable reasons the batch's own taxonomy does not cover: an
        analysis that RAISES returns through `except Exception` without
        touching `gave_up`, and `asyncio.CancelledError` is a BaseException
        that neither handler catches, so when the PHASE cap cancels the
        gather every in-flight symbol still runs its `finally` and still
        increments `done`. Driven on that second shape: 6 attempts, 0
        give-ups, 2 ideas -- and the subtraction answers 6. So the caller
        counts analyses where they happen and hands the number in.

        BOTH ARE OPTIONAL WITH NO DEFAULT THAT MEANS ZERO, and they are
        independent. A caller that supplies neither leaves `per_analysis_s`
        as None and the forecast says which rate it used rather than quietly
        passing off one for the other. `analysed + gave_up` need not equal
        `done`: the remainder is the raised-or-cancelled bucket, recorded by
        difference for a reader rather than given a lever it does not have.
        """
        if done <= 0 or elapsed <= 0:
            return
        # AN INTEGER COUNT OR NOTHING, for each independently. Both are ints
        # by construction in `_analyze_progress`, so anything else here is a
        # record from another build or a dict a later edit desynchronised --
        # and `int()` would quietly turn 1.5 into 1 and `True` into 1, each a
        # rate derived from something that was never a count. A value outside
        # [0, done] is not this batch's either.
        def _count(v: object) -> Optional[int]:
            if (isinstance(v, int) and not isinstance(v, bool)
                    and 0 <= v <= int(done)):
                return int(v)
            return None

        n_analysed = _count(analysed)
        n_gave_up = _count(gave_up)
        self._analyze_throughput = {
            "per_attempt_s": elapsed / done,
            "attempts": int(done),
            "of": int(of),
            "gave_up": n_gave_up,
            "analysed": n_analysed,
            # None when NOTHING was analysed: a rate over zero analyses is
            # not slow, it is unmeasured, and the forecast must not divide by
            # it. The card says the batch analysed nothing instead. `if
            # n_analysed` is deliberate falsiness over two cases that both
            # mean "no rate" -- nobody counted, and nothing completed -- and
            # the counts themselves keep those apart for every other reader.
            "per_analysis_s": ((elapsed / n_analysed)
                               if n_analysed else None),
        }

    def _stage_report(self, wall_s: float) -> str:
        """One line: where the batch's work actually went.

        Empty when nothing was recorded — a breakdown of zero is not a
        breakdown, and printing 0s across the board would read as a
        measurement.
        """
        try:
            acc = dict(self._stage_totals or {})
            total = sum(acc.values())
            if total <= 0:
                return ""
            parts = " · ".join(
                f"{k} {acc[k]:.0f}s ({acc[k] / total:.0%})"
                for k in ANALYSIS_STAGES if acc.get(k, 0) > 0)
            _line = (f"{parts} — {total:.0f}s of work across {wall_s:.0f}s "
                     f"wall-clock at {int(CONFIG.scan_analysis_concurrency)} "
                     f"concurrent")
            # This exact line is where "fetch dominating, ~1086s cumulative,
            # 192s wall-clock" came from, and it is where the diagnosis
            # stopped: a percentage says fetch owns the tick and nothing says
            # whether that is 70 symbols at 15s or 3 at 300s. Appended only
            # when fetch actually dominates, so a healthy tick gains nothing.
            # Follow the DOMINANT stage, not a hardcoded one. Within a day
            # of the fetch-stall report the same engine had fetch at ~36-41%
            # and mtf at ~59-64% — a note bolted to `fetch` would already
            # have been describing the wrong stage.
            # getattr-guarded like every other mark on this path. Calling
            # self._stage_shape_note directly made _stage_report return ""
            # for every lightweight stub that has _stage_totals and nothing
            # else — the outer except swallowed the AttributeError and took
            # the WHOLE breakdown with it. Three tests caught it. This file's
            # own _stage_profile_record docstring warns about exactly this,
            # and it was written two hours earlier.
            _top = max(acc.items(), key=lambda kv: kv[1], default=("", 0.0))
            _shape = ""
            try:
                _note = getattr(self, "_stage_shape_note", None)
                if _note is not None and _top[1] >= total * 0.5:
                    _shape = _note(_top[0]) or ""
            except Exception:
                _shape = ""
            # Always appended, not only when a stage dominates: the whole
            # point is that a skipped timeframe is otherwise invisible, and
            # it is most worth seeing on the ticks that now look healthy
            # BECAUSE work is being skipped.
            _supp = ""
            try:
                _sn = getattr(self, "_mtf_suppression_note", None)
                if _sn is not None:
                    _supp = _sn() or ""
            except Exception:
                _supp = ""
            # Per-call fetch attribution. Appended ALWAYS, not only when
            # fetch dominates: the point is to say which of the five calls
            # owns the time, and that is worth knowing on the ticks where
            # fetch is NOT dominant too — that is how you see it change.
            _calls = ""
            try:
                _cn_fn = getattr(self, "_fetch_call_note", None)
                if _cn_fn is not None:
                    _calls = _cn_fn() or ""
            except Exception:
                _calls = ""
            return (_line + (f"; {_shape}" if _shape else "")
                    + (f"; {_calls}" if _calls else "")
                    + (f"; {_supp}" if _supp else ""))
        except Exception:
            return ""

    def _mtf_suppression_note(self) -> str:
        """How many timeframe(s) are currently not being requested, or "".

        mtf_availability.render exists and was TESTED, and nothing called it —
        so the suppression it reports was invisible, which is the precise
        defect its own docstring is written against ("suppression that nobody
        can see is the same defect as the silent fail-open it replaces").

        Third time this session a mechanism landed with no surface:
        live_auth_healthy in #1030, the halt in #1031, and this. Writing the
        renderer is not wiring it.

        One line, because _stage_report's callers embed it in a single-line
        audit string.
        """
        try:
            from bot.core import mtf_availability as _ma
            st = getattr(self, "_mtf_availability", None)
            if not st:
                return ""
            s = _ma.summarize(st)
            if not s:
                return ""
            _top = ", ".join(f"{sym} x{n}" for sym, n in s["top"][:3])
            return (f"mtf skipping {s['pairs']} timeframe(s) on "
                    f"{s['symbols']} symbol(s) after "
                    f"{_ma.CONSECUTIVE_FAILURES} consecutive failures each, "
                    f"re-probed within {int(_ma.SUPPRESS_SECONDS / 60)}min"
                    + (f": {_top}" if _top else ""))
        except Exception:
            return ""

    def _fetch_call_note(self) -> str:
        """Which of the five fetch calls actually owns the time.

        #1045 recorded per-call durations as pseudo-stages (fetch:book,
        fetch:trades, fetch:funding, fetch:oi) and NOTHING READ THEM.
        `_stage_report` picks the dominant stage from `_stage_totals`, which
        holds only the four real ANALYSIS_STAGES, so `_stage_shape_note` was
        never once called with a `fetch:` key. The data was collected every
        tick and printed nowhere.

        Fourth time this session a mechanism landed with no surface —
        live_auth_healthy, the halt, the mtf suppression, and this. The
        previous three were caught by asking "who reads it"; this one was
        caught by writing out the grep command for the operator and checking
        it could match.

            RECORDING IT IS NOT REPORTING IT. THE QUESTION IS ALWAYS WHO
            READS THE FIELD.

        One line, because _stage_report's callers embed it in a single-line
        audit string. Silent when no per-call data exists, so the lightweight
        path (which fires no order-flow calls) adds nothing.
        """
        try:
            from bot.core import stage_profile as _sp
            profs = getattr(self, "_stage_profiles", None) or {}
            parts = []
            for _name in ("book", "trades", "funding", "oi"):
                prof = profs.get(f"fetch:{_name}")
                if not prof:
                    continue
                s = _sp.summarize(prof)
                if not s:
                    continue
                _bit = f"{_name} mean {s['mean_s']}s/max {s['max_s']}s"
                if s.get("worst_symbol"):
                    _bit += f" ({s['worst_symbol']})"
                parts.append(_bit)
            if not parts:
                return ""
            return "fetch calls: " + " · ".join(parts)
        except Exception:
            return ""

    def _stage_shape_note(self, stage: str) -> str:
        """One compact line naming the SHAPE of this run's durations for STAGE.

        Deliberately per-RUN while the breakdown above is per-batch, and
        labelled as such: the question a single slow tick raises is whether it
        keeps happening, which one batch cannot answer. Same choice, and the
        same wording, as the analysis-timeout tally.

        Both call sites of _stage_report embed it in a ONE-LINE audit string,
        so this must never wrap. The full multi-line rendering lives in
        stage_profile.render for surfaces that have the room.

        The per-call ceiling is only meaningful for the stages that are
        EXCHANGE I/O. fetch and mtf are both _cached_ohlcv against the same
        rate-limited ccxt instance, so MARKET_DATA_TIMEOUT_MS bounds their
        calls; analyze is an LLM call bounded by something else entirely, and
        testing it against a market-data timeout would invent a finding.
        """
        try:
            from bot.core import stage_profile as _sp
            prof = (getattr(self, "_stage_profiles", None) or {}).get(stage)
            if not prof:
                return ""
            _ceil = 0.0
            if stage in ("fetch", "mtf"):
                _ceil = float(
                    getattr(CONFIG, "market_data_timeout_ms", 0) or 0) / 1000.0
            s = _sp.summarize(prof, ceiling_s=_ceil)
            if not s or not s.get("shape"):
                return ""
            head = (f"{stage} shape across this run: {s['shape']} "
                    f"({s['count']} sample(s), {s['distinct_symbols']} symbol(s), "
                    f"mean {s['mean_s']}s, max {s['max_s']}s")
            if s["shape"] == "at_ceiling":
                # NAME the worst symbol. This branch is the one that fires
                # under load, and it was the only shape that printed no
                # symbol at all — the operator read "max 74.94s" recurring
                # across three cycles, correctly inferred one symbol was
                # serially responsible, and had to ask which. The profile
                # knew the whole time.
                head += (f", {s['near_ceiling']}/{s['near_ceiling_of']} at or "
                         f"above {round(s['ceiling_s'] * _sp.CEILING_TOLERANCE, 1)}s "
                         f"of a {s['ceiling_s']}s per-call limit"
                         f"; slowest {s.get('worst_symbol')} at "
                         f"{s.get('worst_symbol_max_s')}s")
            elif s["shape"] == "slow_subset":
                head += (f", {s['near_ceiling']}/{s['near_ceiling_of']} near "
                         f"the {s['ceiling_s']}s limit: "
                         + ", ".join(s.get("subset", [])[:5]))
            elif s["shape"] == "concentrated" and s.get("top_symbols"):
                _sym, _tot, _n = s["top_symbols"][0]
                head += f", slowest {_sym} {_tot}s over {_n}"
            return head + ")"
        except Exception:
            return ""

    def _high_conviction_ceiling(self, user_id: str = "",
                                 available_usd: Optional[float] = None) -> Optional[float]:
        """The margin ceilings already binding before this rule runs.

        confirm_trade feeds MICRO_MAX_POSITION_USD and the per-user cap INTO
        the risk recheck, so recheck.position_size_usd already respects them.
        Overwriting that with a flat target would therefore RAISE past a cap
        that had already bound — and the per-user cap is only re-applied
        further down inside the manual-override branch, which the auto path
        never enters. Caught by the ordering test before this shipped.

        So the same ceilings are recomputed here and applied to the target.
        Tighten-only: None means nothing binds.
        """
        ceiling: Optional[float] = None
        try:
            if CONFIG.is_live():
                # The executed bound, not a config constant: with the
                # balance-relative feature off this is MICRO_MAX_POSITION_USD
                # exactly, and with it on a target above what the account can
                # carry would be raised here and silently clamped back at the
                # executor — an audit line naming a margin nothing placed.
                ceiling = float(_live_executor_mod.size_bounds_for(
                    available_usd).per_trade_usd)
            cap = self._per_user_margin_cap(user_id)
            if cap is not None:
                ceiling = float(cap) if ceiling is None else min(ceiling, float(cap))
        except Exception as exc:
            logger.debug("High-conviction ceiling unresolved: %s", exc)
        return ceiling

    def _high_conviction_margin(self, idea, size_usd: float,
                                user_id: str = "",
                                available_usd: Optional[float] = None,
                                check: Any = None) -> float:
        """Flat margin for an idea at or above the confidence floor.

        Normal sizing is fixed-fractional — risk_budget / stop_distance_pct —
        so a tight stop buys a bigger position and a wide one buys a smaller.
        The operator directive is different: at or above the floor, every
        trade gets the SAME margin regardless of stop distance.

        Returns the target margin, or `size_usd` unchanged when the rule is
        off or the idea does not clear the floor. It is deliberately only a
        TARGET: every reducer downstream still runs — stock-session
        multiplier, exchange free-balance clamp, per-user ceiling,
        MICRO_MAX_POSITION_USD, total-exposure and open-position caps, and the
        drawdown breaker. This can raise a size the risk engine chose; it can
        never raise one past a limit that already bound it.

        That sentence was false for the risk gate's OWN limits: the ceiling
        below is the executor's, so at $200 of equity a $26 size (the 13%
        notional cap, under a governor REDUCE) became $100, half the account.
        The flat margin replaces only the stop-distance BASE, so it passes
        everything the gate does after the base: `check.base_multiplier` (the
        product of its reductions) and `check.base_ceiling_usd` (half-Kelly
        and the notional cap). A check that does not carry them sized
        nothing, and the risk engine's figure is left alone.

        Leverage is NOT decided here. It stays with _compute_target_leverage
        (DEFAULT_LEVERAGE, the /leverage override, and volatility
        de-leveraging, which only ever reduces), so there is still one source
        of truth for it and this cannot silently double a notional.

        Fail-safe: any error leaves the risk engine's number alone.
        """
        try:
            cfg = CONFIG.execution
            if not getattr(cfg, "high_conviction_enabled", False):
                return size_usd
            # The floor is compared against a MEASURED confidence. A manual
            # ticket's confidence is a stamp (build_manual_idea writes 1.0 on
            # every one), so it cleared every floor by construction; the
            # quality ladder's reading is what says which this is, and an
            # unmeasured one leaves the risk engine's figure alone -- said
            # in the audit rather than silently, because "the flat margin
            # did not apply" and "the flat margin is off" are different
            # facts.
            _q = quality_reading(idea)
            if not _q.measured or _q.confidence is None:
                audit(trade_log,
                      f"High-conviction sizing not applied to "
                      f"{getattr(idea, 'asset', '?')}: {_q.why}",
                      action="high_conviction_size", result="UNMEASURED",
                      data={"asset": getattr(idea, "asset", None), "why": _q.why,
                            "size_usd": round(size_usd, 2)})
                return size_usd
            conf = float(_q.confidence)
            floor = float(cfg.high_conviction_min_confidence)
            if conf < floor:
                return size_usd
            target = float(cfg.high_conviction_margin_usd)
            # Never above a ceiling that was already binding.
            _ceiling = self._high_conviction_ceiling(user_id, available_usd)
            if _ceiling is not None and target > _ceiling:
                audit(trade_log,
                      f"High-conviction target ${target:.2f} capped to "
                      f"${_ceiling:.2f} (existing margin ceiling)",
                      action="high_conviction_cap", result="CAPPED",
                      data={"target": round(target, 2),
                            "ceiling": round(_ceiling, 2)})
                target = _ceiling
            # Through the risk gate, as the base it replaces would have gone.
            _mult = getattr(check, "base_multiplier", None)
            if _mult is None:
                audit(trade_log,
                      f"High-conviction sizing not applied to "
                      f"{getattr(idea, 'asset', '?')}: the risk check carries "
                      f"no sizing to pass it through",
                      action="high_conviction_size", result="UNBOUNDED",
                      data={"asset": getattr(idea, "asset", None),
                            "size_usd": round(size_usd, 2)})
                return size_usd
            target *= float(_mult)
            _gate_ceiling = getattr(check, "base_ceiling_usd", None)
            if _gate_ceiling is not None and target > _gate_ceiling:
                target = float(_gate_ceiling)
            if target == size_usd:
                return size_usd
            audit(trade_log,
                  f"High-conviction sizing: {getattr(idea, 'asset', '?')} "
                  f"confidence {conf:.0%} >= {floor:.0%} — margin "
                  f"${size_usd:.2f} -> ${target:.2f} (every cap below still "
                  f"applies)",
                  action="high_conviction_size",
                  result="RAISED" if target > size_usd else "REDUCED",
                  data={"asset": getattr(idea, "asset", None),
                        "confidence": round(conf, 4),
                        "floor": floor,
                        "from": round(size_usd, 2),
                        "to": round(target, 2)})
            return target
        except Exception as exc:      # never let sizing policy break a trade
            logger.debug("High-conviction sizing skipped: %s", exc)
            return size_usd

    async def _phase(self, coro, what: str, fatal: bool = True):
        """Bound ONE phase of a tick, naming it if it hangs.

        The whole-tick cap (_tick_guarded) recovers the loop but is silent
        about where: a real 900s hang reported only the outermost await
        ("engine.py:2226 in run"). A per-phase cap fires FIRST, so the audit
        line names the phase — positions / scan / analyze — and the tick
        fails in a third of the time.

        A timeout is re-raised so the existing tick-failure machinery
        (backoff, degraded alerts, the stall counters) handles it exactly as
        it handles any other tick error. This is deliberately NOT the quiet
        treatment `_with_maintenance_cap` gives optional post-tick work: a
        hung phase is a real outage, not a skippable extra. 0 disables.

        `fatal=False` returns None instead of raising, for a phase whose
        failure should not cost the REST of the tick — scanning, whose job is
        finding new entries, versus position monitoring, whose job is
        protecting money already at risk. It is never quiet: the timeout is
        still recorded and still named on every operator surface. Degraded is
        not the same as hidden.
        """
        cap = float(getattr(CONFIG.monitoring, "tick_phase_timeout_sec", 0.0) or 0.0)
        if cap <= 0:
            return await coro
        _started = time.monotonic()
        try:
            _r = await asyncio.wait_for(coro, timeout=cap)
            self._record_phase_duration(what, time.monotonic() - _started, cap)
            return _r
        except asyncio.TimeoutError:
            # How far did it get? "Exceeded its 300s" says the phase died; it
            # does not say whether 4 of 200 symbols finished or 194 did, and
            # those are opposite diagnoses. A cancelled phase that cannot
            # account for itself forces the next step to be a guess — which
            # is how two fixes shipped against a cause that was never
            # confirmed.
            _prog = getattr(self, "_analyze_progress", None) if what == "analyze" else None
            _detail = ""
            _pdata: dict = {"phase": what}
            if isinstance(_prog, dict) and _prog.get("of"):
                _done, _of = int(_prog.get("done") or 0), int(_prog["of"])
                _elapsed = time.monotonic() - float(_prog.get("started") or 0.0)
                _rate = (_done / _elapsed) if _elapsed > 0 else 0.0
                _detail = (f" It had attempted {_done} of {_of} signals "
                           f"({_done / _of:.0%}) in {_elapsed:.0f}s"
                           + (f" — {_of / _rate:.0f}s needed at that rate."
                              if _rate > 0 else "."))
                _pdata.update(done=_done, of=_of, elapsed_s=round(_elapsed, 1),
                              needed_s=round(_of / _rate, 1) if _rate > 0 else None)
                # A cancelled batch measured a real rate under exactly the
                # conditions worth forecasting. Discarding it would leave the
                # next tick guessing again.
                #
                # `_done` COUNTS ATTEMPTS -- this comment used to say "the
                # analyses it DID finish", which is the confusion
                # `test_status_counts_attempts_not_analyses` was written to
                # end, restated as a justification 1500 lines from the guard.
                # The give-up count travels so the recorder can separate them.
                try:
                    _rt = getattr(self, "_record_analyze_throughput", None)
                    if _rt is not None:
                        _rt(_done, _of, _elapsed,
                            gave_up=_prog.get("gave_up"),
                            analysed=_prog.get("analysed"))
                except Exception:
                    pass
                # A cancelled batch never reaches its own report, and it is
                # the batch whose breakdown anyone actually wants.
                _stages = self._stage_report(_elapsed)
                if _stages:
                    _detail += f" Work: {_stages}."
                    _pdata["stages"] = {k: round(v, 1) for k, v in
                                        (self._stage_totals or {}).items()}
            audit(system_log,
                  f"Tick phase '{what}' exceeded its {cap:.0f}s cap — cancelled "
                  f"the parked await. This NAMES the hang the whole-tick cap "
                  f"could only report as 'in run'." + _detail,
                  action="tick_phase", result="TIMEOUT", data=_pdata)
            # Remember it. The audit line above lands in a log the operator
            # cannot easily reach, and for one live incident the alerts said
            # only "the main loop has failed 3 times in a row" — the cause was
            # already known to the process and simply never travelled to the
            # surfaces anyone reads. A diagnosis that does not reach the
            # operator is not a diagnosis.
            # The cap is a FLOOR on how long it ran, not a measurement — but
            # a floor of 100% is the entry the headroom line most needs.
            #
            # Guarded because this is the FAILURE path. A phase timeout is a
            # recoverable event the tick machinery knows how to handle; an
            # error raised by a recorder here would replace it with something
            # that machinery has never seen. Instrumentation may not change
            # what happens when things go wrong — that is when it matters most
            # that behaviour is the behaviour that was tested.
            _rec = getattr(self, "_record_phase_duration", None)
            if _rec is not None:
                try:
                    _rec(what, cap, cap, timed_out=True)
                except Exception:
                    pass
            self._last_phase_timeout = {
                "phase": what,
                "cap_s": cap,
                "progress": (dict(_prog) if isinstance(_prog, dict) else None),
                "at": time.monotonic(),
                "count": int((getattr(self, "_last_phase_timeout", None) or {})
                             .get("count", 0)) + 1
                if (getattr(self, "_last_phase_timeout", None) or {}).get("phase") == what
                else 1,
            }
            if not fatal:
                return None
            raise

    def _record_phase_duration(self, what: str, elapsed: float, cap: float,
                               timed_out: bool = False) -> None:
        """Remember how long a phase took — including when it DIED.

        Recording only successes was a hole big enough to hide the very thing
        this instrument exists for. A phase that always times out never
        entered the record, so phase_headroom() reported the slowest of the
        SURVIVING phases. Production, 2026-07-29 10:22 UTC:

            - Tick phase timed out: analyze (exceeded its 300s, x5)
            - Slowest tick phase: scan 2s peak of 300s (1%)

        Read alone — which is how a one-line summary gets read — the second
        line says the loop has 99% of its budget spare while the first says
        it is dying. A phase at 100% of cap is the single most important
        data point here and it was the one being dropped.

        A timeout records `cap` as the duration. That is a FLOOR, not a
        measurement: the phase used at least that long and was cancelled, so
        the true figure is unknowable. `timed_out` carries that distinction
        so nothing downstream presents a floor as a reading.

        _phase used to record only the breach. That made every phase a cliff:
        indistinguishable at 299s of a 300s cap from 30s, then a dead tick at
        301s. The 2026-07-29 incident lived in that blind spot — the analyze
        phase had presumably been creeping toward its cap for some time, and
        the first signal anyone got was thirty-seven consecutive failures and
        a breaker rejecting live trades.

        It is also the only way to VERIFY a latency fix. "The breaches
        stopped" is consistent with the fix working and with the load simply
        being lighter today; peak-vs-cap distinguishes them.

        Peak, not just last: a mean hides the tail, and the tail is what
        trips a cap. Bounded by the number of phase names (three), so this
        cannot grow.
        """
        try:
            prev = self._phase_durations.get(what) or {}
            prev_peak = float(prev.get("peak_s") or 0.0)
            self._phase_durations[what] = {
                "last_s": float(elapsed),
                "peak_s": max(float(elapsed), prev_peak),
                # WHEN the peak was, on the wall clock. A peak since boot with
                # no time beside it cannot tell one slow cycle hours ago from
                # every cycle running at the cap, and that is the question the
                # line is read to answer.
                "peak_at": (time.time() if float(elapsed) >= prev_peak or not prev
                            else prev.get("peak_at")),
                "cap_s": float(cap),
                "at": time.monotonic(),
                # Sticky: one timeout in the window is what an operator needs
                # to see, and a later success does not un-happen it.
                "timed_out": bool(timed_out) or bool(prev.get("timed_out")),
                # The LAST run's own: its figure is a floor when it was cut off.
                "last_timed_out": bool(timed_out),
            }
        except Exception:  # instrumentation must never break a tick
            pass

    def phase_headroom(self) -> Optional[dict]:
        """The phase running CLOSEST to its cap, or None if none has run.

        Reports the tightest margin rather than every phase: the operator
        needs to know whether anything is near the edge, and one number they
        will actually read beats three they will not.
        """
        worst: Optional[dict[str, Any]] = None
        for name, rec in (self._phase_durations or {}).items():
            cap = float(rec.get("cap_s") or 0.0)
            peak = float(rec.get("peak_s") or 0.0)
            if cap <= 0:
                continue
            used = peak / cap
            if worst is None or used > worst["used_ratio"]:
                worst = {"phase": name, "peak_s": peak, "cap_s": cap,
                         "last_s": float(rec.get("last_s") or 0.0),
                         "used_ratio": used,
                         "timed_out": bool(rec.get("timed_out")),
                         "peak_at": rec.get("peak_at"),
                         "last_timed_out": bool(rec.get("last_timed_out"))}
        return worst

    async def _with_maintenance_cap(self, coro, what: str):
        """Bound a post-tick maintenance await. Each is throttled and
        fail-open by design, so a hung one is cancelled QUIETLY (warning log)
        and the loop simply moves on — unlike the tick itself, whose timeout
        must count as a failure. 0 disables the cap."""
        cap = float(getattr(CONFIG.monitoring,
                            "tick_maintenance_timeout_sec", 0.0) or 0.0)
        if cap <= 0:
            return await coro
        try:
            return await asyncio.wait_for(coro, timeout=cap)
        except asyncio.TimeoutError:
            system_log.warning(
                "Post-tick maintenance %r exceeded %.0fs — cancelled; "
                "the loop continues", what, cap)
            return None

    async def stop(self) -> None:
        self._running = False
        if getattr(self, "_swarm", None) is not None:
            await self._stop_swarm()
        # First, before any executor's session closes under it.
        await self._stop_position_guard()
        self._cancel_website_refresh()
        await self.ws_feed.stop()
        # The scan lane's exchange clients live on its loop. Close them
        # there, then close the ones this loop opened.
        try:
            from bot.core.scan_lane import scan_lane
            await scan_lane.close_scanner(self.scanner)
        except Exception as exc:
            logger.debug("Scan lane close skipped: %s", type(exc).__name__)
        await self.scanner.close()
        # The pusher owns an aiohttp session and a background task, and its
        # `stop()` was written and then called from nowhere — so on any boot
        # where it HAD been enabled, both leaked at shutdown. It never bit
        # because nothing deploys its consumer, which is not a reason to leave
        # it: the day someone sets DASHBOARD_API_KEY is the day it starts.
        if getattr(self, "dashboard_pusher", None) is not None:
            try:
                await self.dashboard_pusher.stop()
            except Exception as exc:
                logger.debug("Dashboard pusher stop failed: %s", exc)
        # AUDIT-FIX: Close live executor exchange connection to avoid session leaks
        if hasattr(self, 'live_executor') and self.live_executor:
            await self.live_executor.close()
        # Close any per-user executors' exchange connections too.
        for _ex in list(getattr(self, "_user_executors", {}).values()):
            try:
                await _ex.close()
            except Exception as _close_exc:
                logger.debug("Per-user executor close failed: %s", _close_exc)
        self._transition(AgentState.IDLE, "engine stopped")
        audit(system_log, "Engine stopped", action="stop")

    # -- Pipeline stages --

    async def _maybe_publish_proofofpnl(self) -> None:
        """Cadenced, fail-open Proof-of-PnL publication.

        When enabled (``PROOFOFPNL_PUBLISH_ENABLED``) and the publisher's cadence
        is due, fetch the operator's REAL fills, assemble a public-safe verifiable
        statement, seal it, and persist it as the latest publication — so the
        public ``/proof`` feed and the MCP ``get_proof_of_pnl`` tool serve live
        data instead of an empty store. DEFAULT-OFF. Runs only on the LIVE
        operator path (the only place real, re-derivable fills exist). Balances
        are omitted here, so the epoch reconciles honestly to INCOMPLETE;
        signed-snapshot anchoring is a later slice. Never touches trading and
        never raises past this method."""
        from bot.proofofpnl.scheduler import get_operator_publisher
        publisher = get_operator_publisher()
        if publisher is None:
            return
        now_ts = int(time.time())
        if not publisher.should_publish(now_ts):
            return
        # Proof-of-PnL is about REAL, re-derivable fills — only the live operator
        # account has those. Paper mode has nothing verifiable to publish.
        if not (CONFIG.is_live() and getattr(self, "live_executor", None)):
            return
        try:
            lookback_days = int(os.environ.get("PROOFOFPNL_LOOKBACK_DAYS", "") or 30)
        except (TypeError, ValueError):
            lookback_days = 30
        since_ms = int((now_ts - max(1, lookback_days) * 86400) * 1000)
        try:
            exchange = await self.live_executor._get_exchange()
            trades = await exchange.fetch_my_trades(symbol=None, since=since_ms, limit=200)
        except Exception as exc:
            system_log.debug("Proof-of-PnL fills fetch skipped: %s", exc)
            return
        # publish() is fail-safe internally; envelope omitted for now (optional).
        pub = publisher.publish(
            now_ts, trades or [],
            range_start=int(since_ms / 1000), range_end=now_ts)
        # Public verifiable leaderboard: if the operator has OPTED IN by setting
        # an anonymous handle, register the freshly-sealed statement so it appears
        # on the anonymous, re-verifiable board. Default OFF (no handle => no
        # registration); fail-open; never touches trading.
        if pub is not None:
            handle = str(os.environ.get("PROOFOFPNL_LEADERBOARD_HANDLE", "")).strip()
            if handle:
                try:
                    from bot.proofofpnl.leaderboard import get_leaderboard_registry
                    get_leaderboard_registry().put(handle, pub)
                except Exception as exc:
                    system_log.debug("Leaderboard register skipped: %s", exc)

    async def _maybe_publish_user_leaderboards(self) -> None:
        """Publish each OPTED-IN user's own verifiable statement to the public
        leaderboard under their anonymous handle, and remove handles whose
        owners opted out.

        Consent + privacy invariants (do not weaken):
        - OPT-IN ONLY: a user appears solely because their handle is present in
          the website's desired-state set (users.leaderboard_handle).
        - REVOCABLE: opt-out (handle cleared) reconcile-removes their row on
          the next pull. Only handles THIS loop published are ever removed —
          the operator's own PROOFOFPNL_LEADERBOARD_HANDLE row is untouchable.
        - UNLINKABLE: the sealed statement's ``account_ids`` is the HANDLE,
          never a telegram id / web user id / email — those would be embedded
          verbatim in the public statement (statement.py) and the on-disk
          registry bundle, and is_public_safe does not scan account_ids.
        - ISOLATED: fills come only from an ALREADY-LIVE per-user executor
          (self._user_executors). Never from _executor_for (which falls back
          to the shared operator executor for key-less users) — the operator's
          fills must never publish under a user's handle.

        Triple-gated default-OFF: PER_USER_LIVE_ENABLED and
        PROOFOFPNL_PUBLISH_ENABLED and PROOFOFPNL_USER_LEADERBOARD_ENABLED.
        Throttled, cadenced per user, fail-open; never touches trading.
        """
        if not getattr(CONFIG, "per_user_live_enabled", False):
            return
        from bot.proofofpnl.scheduler import (ProofOfPnLPublisher,
                                              feature_enabled)
        if not feature_enabled():
            return
        if str(os.environ.get("PROOFOFPNL_USER_LEADERBOARD_ENABLED", "")
               ).strip().lower() not in ("1", "true", "yes", "on"):
            return
        now_ts = time.time()
        if now_ts - getattr(self, "_last_user_lb_pull_ts", 0.0) < 300.0:
            return
        self._last_user_lb_pull_ts = now_ts
        from bot.utils.leaderboard_pull import fetch_leaderboard_optins
        optins = await asyncio.to_thread(fetch_leaderboard_optins)
        if optins is None:
            return                      # transport failure: leave the board alone
        from bot.proofofpnl.leaderboard import get_leaderboard_registry
        from bot.proofofpnl.publish import PublicationStore
        registry = get_leaderboard_registry()
        try:
            lookback_days = int(os.environ.get("PROOFOFPNL_LOOKBACK_DAYS", "") or 30)
        except (TypeError, ValueError):
            lookback_days = 30
        since_ms = int((now_ts - max(1, lookback_days) * 86400) * 1000)
        desired: dict[str, str] = {}
        for row in optins:
            tg = str(row.get("telegram_id") or "").strip()
            handle = str(row.get("handle") or "").strip()
            if not tg or not handle:
                continue
            ex = self._user_executors.get(tg)
            # ISOLATION GUARD (mirror of the web-flatten guard): only a
            # dedicated per-user executor may be published. The operator
            # account never publishes under a user handle.
            if ex is None or ex is self.live_executor or self._is_operator_user(tg):
                continue
            desired[tg] = handle
            publishers = getattr(self, "_user_lb_publishers", None)
            if publishers is None:
                publishers = self._user_lb_publishers = {}
            pub_er = publishers.get(tg)
            if pub_er is None or pub_er._account_ids != [handle]:   # handle rename
                try:
                    from bot.core.exchange_credentials import get_credential_store
                    venue = getattr(get_credential_store(), "get_venue",
                                    lambda _u: "bitget")(tg) or "bitget"
                except Exception:
                    venue = "bitget"
                # Dedicated SCRATCH store: per-user publications must never
                # overwrite the operator's PublicationStore (the /proof feed).
                # The board itself is fed via registry.put; this file is inert.
                pub_er = ProofOfPnLPublisher(
                    account_ids=[handle], venue=str(venue),
                    store=PublicationStore("data/proofofpnl_user_scratch.json"))
                publishers[tg] = pub_er
            if not pub_er.due(int(now_ts)):
                continue
            try:
                exchange = await ex._get_exchange()
                trades = await exchange.fetch_my_trades(
                    symbol=None, since=since_ms, limit=200)
            except Exception as exc:
                system_log.debug("User leaderboard fills skipped for %s: %s", tg, exc)
                continue
            pub = pub_er.publish(int(now_ts), trades or [],
                                 range_start=int(since_ms / 1000),
                                 range_end=int(now_ts))
            if pub is not None:
                try:
                    registry.put(handle, pub)
                except Exception as exc:
                    system_log.debug("User leaderboard register skipped: %s", exc)
        # Reconcile opt-outs / renames: remove only handles THIS loop set for a
        # telegram id that dropped out or changed handle — never the operator's
        # row or a manually-registered handle.
        prev: dict[str, str] = getattr(self, "_user_board_handles", {})
        for tg, old_handle in list(prev.items()):
            if desired.get(tg) != old_handle:
                try:
                    registry.remove(old_handle)
                except Exception as exc:
                    system_log.debug("User leaderboard remove skipped: %s", exc)
        self._user_board_handles = desired

    def _maybe_snapshot_board_season(self) -> None:
        """Freeze the board's in-window sealed statements into the current
        season (bot/proofofpnl/seasons.py). Pure local-disk bookkeeping over
        already-verified registry entries — no network, no account data —
        so it is gated only on the publish feature being on. Throttled and
        fail-open; past seasons are immutable by construction."""
        from bot.proofofpnl.scheduler import feature_enabled
        if not feature_enabled():
            return
        now_ts = time.time()
        if now_ts - getattr(self, "_last_season_snapshot_ts", 0.0) < 600.0:
            return
        self._last_season_snapshot_ts = now_ts
        from bot.proofofpnl.leaderboard import get_leaderboard_registry
        from bot.proofofpnl.seasons import get_season_store
        get_season_store().record_current(
            get_leaderboard_registry().all_entries(), now_ts)

    @staticmethod
    def _is_monitor_stale(last_loop_ts: "float | None", now: float,
                          timeout: float) -> bool:
        """Pure staleness predicate for the proactive monitor loop. None =
        never ran yet (startup grace) — not stale; timeout <= 0 disables."""
        if last_loop_ts is None or timeout <= 0:
            return False
        return (now - last_loop_ts) > timeout

    async def _maybe_check_monitor_liveness(self) -> None:
        """Reciprocal watchdog: the proactive monitor delivers every internal
        safety alert, yet nothing watched IT — a dead monitor task silently
        ended all alerting while trading continued. Every tick, failed or
        not, checks the monitor's heartbeat; on staleness it audits CRITICAL,
        notifies the operator through a monitor-independent callback, and
        restarts the (same) monitor object's task when it died. Throttled to
        the check interval so a permanently-dead monitor alerts once per
        window, and fail-open — a buggy liveness check must never hurt the
        tick loop it runs in."""
        monitor = getattr(self, "_proactive_monitor", None)
        if monitor is None:
            return
        try:
            timeout = float(getattr(CONFIG.monitoring,
                                    "monitor_liveness_timeout_sec", 300.0))
            if timeout <= 0:
                return
            now = time.monotonic()
            last_check = self._last_monitor_liveness_check
            if last_check is not None and now - last_check < timeout:
                return
            if not self._is_monitor_stale(
                    getattr(monitor, "last_loop_ts", None), now, timeout):
                return
            self._last_monitor_liveness_check = now
            age = now - monitor.last_loop_ts
            audit(system_log,
                  f"Proactive monitor loop STALLED: last ran {age:.0f}s ago — "
                  f"internal alerting is DOWN",
                  action="monitor_liveness", result="CRITICAL",
                  data={"age_s": round(age, 1)})
            cb = getattr(self, "_monitor_stale_callback", None)
            if cb is not None:
                try:
                    await cb(age)
                except Exception as exc:
                    system_log.debug("Monitor-stale callback failed: %s", exc)
        except Exception as exc:
            system_log.debug("Monitor liveness check skipped: %s", exc)

    async def _maybe_ping_healthcheck(self) -> None:
        """Dead-man's-switch ping (ops tip #8). GETs HEALTHCHECK_PING_URL at
        most every HEALTHCHECK_PING_INTERVAL_SEC so an external monitor (e.g.
        healthchecks.io) alarms when the bot process dies or the tick loop
        stalls. Fail-open: a failed ping never affects trading; no-op when the
        URL is unset."""
        url = CONFIG.monitoring.healthcheck_ping_url
        if not url:
            return
        now = time.monotonic()
        if (now - getattr(self, "_last_healthcheck_ping", 0.0)
                < CONFIG.monitoring.healthcheck_ping_interval_sec):
            return
        self._last_healthcheck_ping = now
        try:
            import aiohttp
            timeout = aiohttp.ClientTimeout(total=10)
            async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as s:
                async with s.get(url) as resp:
                    if resp.status >= 400:
                        system_log.debug("Healthcheck ping HTTP %s", resp.status)
        except Exception as exc:
            system_log.debug("Healthcheck ping failed (non-fatal): %s", exc)

    async def _maybe_pull_web_credentials(self) -> None:
        """Throttled, fail-open pull of website-queued exchange credentials.

        No-op unless the website sync secret is configured. The first pull
        after boot publishes the bot's sealing key (bot/utils/creds_sealing.py)
        so the website's connect form can seal submissions to it; nothing has
        to be shared by hand. On a successful connect/disconnect it invalidates
        the affected per-user executor so the next trade rebuilds with the new
        keys.

        ASYNC ON PURPOSE. This was a plain `def` called straight from the tick
        coroutine, which is the same stall as an async method doing sync work
        and harder to see: nothing about the call site suggested it could block,
        and unlike its sibling `_maybe_flatten_web_requests` it was not even
        wrapped in `_with_maintenance_cap`.

        Being precise about what that cap does now, because overclaiming a
        protection is the defect this file keeps being audited for: with the
        pulls on a worker thread the cap can finally free the LOOP at the
        timeout, which it could never do while the call was inline. It does not
        kill the thread — a 15s urlopen still runs to completion in the pool.
        Freeing the loop is the whole point; interrupting the request was never
        on offer.
        """
        try:
            import time as _time
            now = _time.monotonic()
            last = getattr(self, "_last_cred_pull", 0.0)
            if now - last < 30.0:
                return
            self._last_cred_pull = now
            from bot.utils.credential_pull import pull_and_apply, is_configured
            if not is_configured():
                return
            # OFF THE LOOP. These pulls are synchronous `urlopen(timeout=15)`
            # underneath, and this coroutine shares its loop with SL/TP
            # monitoring, the WS feed and every Telegram handler. Called
            # directly, one slow website froze all of it: driven against a
            # server answering in 2s, a heartbeat wanting to tick every 10ms
            # ticked ZERO times and its longest gap was the full 2.01s. Sync
            # code never yields, so the tick's own `asyncio.wait_for` cap
            # cannot interrupt it either — the timeout that looks like the
            # backstop is not one.
            #
            # This method chains three such pulls and each makes two requests,
            # so the worst case was six × 15s. `telegram_handler.py` already
            # offloads every one of these; the engine's own pumps were the
            # outlier.
            # VALIDATED, not imported on trust. This was called with no
            # validator at all, so web-submitted keys were stored unchecked
            # and acked ok — and the dashboard printed "✓ connected" over
            # credentials that could be typo'd, revoked, read-only or
            # IP-restricted. Telegram's /connect has validated since it was
            # written; the two doors to the same store disagreed about whether
            # bad keys are acceptable.
            #
            # default_validator is SYNCHRONOUS on purpose and its docstring
            # says why: the real probe is `async def`, and handing a coroutine
            # function to process_pending would make every verdict a truthy
            # coroutine object — every key "valid", with a never-awaited
            # warning as the only trace.
            from bot.utils.credential_pull import default_validator
            n = await asyncio.to_thread(
                pull_and_apply, validator=default_validator,
                on_change=self.invalidate_user_executor)
            if n:
                audit(system_log, f"Applied {n} web credential request(s)",
                      action="web_credentials_pull", result="OK")
            # Web wallet (3a): also pull live-control changes (live on/off, margin
            # cap, pause, venues) and apply them via the UserStore. The pull
            # never turns live on, and applies the live-trading controls (margin,
            # leaving paper, venues) only for a caller LIVE_ADMIN_ONLY admits:
            # `live_admin_only_refuses`, the reading a confirm is paper by.
            store = getattr(self, "_user_store", None)
            if store is not None:
                from bot.utils.control_pull import pull_and_apply_controls
                # The callbacks run on the worker thread: `UserStore` guards
                # its writes with a `threading.Lock` and both callbacks only
                # pop from plain dicts, so this is safe to offload whole.
                m = await asyncio.to_thread(
                    pull_and_apply_controls,
                    store=store, allowlist_check=self._is_operator_user,
                    live_control_refused=self.live_admin_only_refuses,
                    on_change=self.invalidate_user_executor)
                if m:
                    audit(system_log, f"Applied {m} web control change(s)",
                          action="web_controls_pull", result="OK")
                # Web parity: admin-queued stance change (global strategy
                # mode). control_pull re-verifies the requester's tier is
                # 'admin' against the bot's own UserStore before applying.
                from bot.utils.control_pull import pull_and_apply_stance
                if await asyncio.to_thread(pull_and_apply_stance, store=store):
                    audit(system_log, "Applied web stance change",
                          action="web_stance_pull", result="OK")
        except Exception as exc:
            try:
                audit(system_log, f"Web credential pull error: {exc}",
                      action="web_credentials_pull", result="ERROR")
            except Exception:
                pass

    async def _maybe_flatten_web_requests(self) -> None:
        """Process website emergency-stop flatten requests: close each requesting
        user's live positions via THEIR OWN executor, then ack.

        Isolation guard (same as the position-UI fix): a request is only honoured
        against the caller's own per-user executor. If ``_executor_for`` would fall
        back to the shared operator executor for a non-operator user, we do NOT
        flatten (there is nothing of theirs to close) — a web request can never
        close the operator's or another user's positions. Throttled, fail-open.

        The guard reads WHICH BOOK the close would run on, never whether
        per-user live is switched on. It used to be ``per_user and ...``, and
        PER_USER_LIVE_ENABLED ships OFF, where ``_executor_for`` answers the
        operator's executor for EVERY caller: the refusal never ran, and any
        signed-in website account with a linked Telegram id could flatten the
        operator's whole live book from ``POST /api/controls/stop``, a door
        with no role check, while Telegram's ``/emergency_stop`` is
        ``@guard("halt")``. The flag says whether per-user books exist; it is
        not an answer to whose book this is.
        """
        try:
            import time as _time
            now = _time.monotonic()
            if now - getattr(self, "_last_flatten_pull", 0.0) < 20.0:
                return
            self._last_flatten_pull = now
            from bot.utils.control_pull import fetch_flatten_pending, ack_flatten
            # Off the loop — see _maybe_pull_web_credentials. Worth naming here
            # specifically: this pump exists to CLOSE positions in an
            # emergency, and blocking the loop to ask about it is the one
            # place a stall costs the most.
            rows = await asyncio.to_thread(fetch_flatten_pending)
            if not rows:
                return
            acks = []
            for r in rows:
                uid = r.get("user_id")
                tg = str(r.get("telegram_id") or "")
                if uid is None or not tg:
                    continue
                try:
                    ex = self._executor_for(tg)
                    if ex is None:
                        # Their venue has no executor, so this bot placed
                        # nothing there to flatten; said, not assumed.
                        audit(system_log,
                              f"Web emergency-stop from user {tg}: "
                              f"{self.execution_refusal(tg)}",
                              action="web_flatten", result="REFUSED",
                              data={"user": tg})
                        acks.append({"user_id": uid, "ok": True, "closed": 0})
                        continue
                    # Never flatten the shared operator account for a
                    # non-operator, whether or not per-user live is on.
                    if ex is self.live_executor and not self._is_operator_user(tg):
                        audit(system_log,
                              f"Web emergency-stop from user {tg}: they have no live "
                              f"account of their own on this bot, so nothing was "
                              f"closed. The operator's account is never flattened "
                              f"from another user's request.",
                              action="web_flatten", result="REFUSED",
                              data={"user": tg})
                        acks.append({"user_id": uid, "ok": True, "closed": 0})
                        continue
                    from bot.formatters.drift_offer import flatten_closed_count, flatten_failed_messages
                    _msgs = list(await ex.close_all_positions(
                        reason="web_emergency_stop"))
                    # `ok` used to be the literal True and `closed` the LENGTH
                    # OF THE MESSAGE LIST -- but close_all_positions reports a
                    # per-position failure in its TEXT and never raises, so the
                    # except below cannot see one. The website then deleted the
                    # pending_flatten row (its ack handler skips !ok rows and
                    # retries them next poll -- the mechanism was already there)
                    # and the emergency stop reported success over exposure
                    # that is still open. Same claim as the Telegram card, one
                    # surface over.
                    _failed = flatten_failed_messages(_msgs)
                    _closed = flatten_closed_count(_msgs)
                    audit(system_log,
                          f"Web emergency-stop flatten for user {tg}: {_closed} closed"
                          + (f", {len(_failed)} FAILED — row left pending for retry"
                             if _failed else ""),
                          action="web_flatten",
                          result="OK" if not _failed else "PARTIAL",
                          data={"user": tg, "closed": _closed,
                                "failed": len(_failed),
                                "failures": _failed[:5]})
                    acks.append({"user_id": uid, "ok": not _failed,
                                 "closed": _closed})
                except Exception as exc:
                    # Leave the row un-acked (retry next poll) on a close failure.
                    audit(system_log, f"Web flatten failed for user {tg}: {exc}",
                          action="web_flatten", result="ERROR")
            if acks:
                await asyncio.to_thread(ack_flatten, acks)
        except Exception:
            pass

    async def _off_gateway_loop(self, factory):
        """Run one scan-batch coroutine on the scan lane.

        ``factory`` is called on the worker loop. The await here only waits
        for the result, so a batch that blocks its own thread does not block
        the gateway, the market socket, or this heartbeat.
        """
        from bot.core.scan_lane import scan_lane
        # The loop that owns the executors' exchange clients. A read the
        # batch makes of the venue is handed back to it
        # (`exchange_sync.get_exchange_position_count`).
        self._main_loop = asyncio.get_running_loop()
        return await scan_lane.run(factory)

    def _stamp_scan_heartbeat(self) -> None:
        """One check-in from a batch that is still working.

        This is not ``_record_sweep_complete``. That stamp means the sweep
        finished and the freshness gate may serve its answer. This one only
        says the scan is alive. A missing stamp stays missing.
        """
        self._scan_heartbeat_mono = time.monotonic()
        try:
            from bot.utils.website_sync import sync_scan_heartbeat
            sync_scan_heartbeat()
        except Exception:
            pass

    async def _scan_heartbeat_while(self, stop: asyncio.Event) -> None:
        """Stamp on a cadence until ``stop`` is set.

        The cadence is ``_scan_heartbeat_cadence_s`` when a caller sets it
        (tests) and the production interval otherwise. A zero or missing
        override is the production interval, not "stamp as fast as possible".
        """
        from bot.core.scan_lane import SCAN_HEARTBEAT_CADENCE_S
        raw = getattr(self, "_scan_heartbeat_cadence_s", None)
        try:
            cadence = float(raw) if raw is not None else SCAN_HEARTBEAT_CADENCE_S
        except (TypeError, ValueError):
            cadence = SCAN_HEARTBEAT_CADENCE_S
        if cadence <= 0:
            cadence = SCAN_HEARTBEAT_CADENCE_S
        self._stamp_scan_heartbeat()
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=cadence)
            except asyncio.TimeoutError:
                if not stop.is_set():
                    self._stamp_scan_heartbeat()

    async def _end_scan_batch(self, stop: asyncio.Event, task: "asyncio.Task") -> None:
        """The batch has finished or failed. Stop stamping.

        Idempotent enough to call from every exit: the flag clears, the
        cadence task is cancelled, and a second call finds a finished task.
        """
        self._scan_batch_running = False
        stop.set()
        if not task.done():
            task.cancel()
        # wait(), not await task: awaiting a task we just cancelled raises
        # CancelledError, and catching it would also swallow a cancellation
        # of THIS tick (a stop request). wait() returns when the heartbeat
        # task finishes and lets our own cancellation propagate.
        await asyncio.wait({task})

    def _remember_gateway_scan(self, signals) -> None:
        """The card a website read can return without touching the exchange.

        ``None`` is a scan that did not happen (a timeout). That must not
        replace a card already on file with "nothing found". A list, including
        an empty one, is a reading.
        """
        if signals is None:
            return
        names: list[str] = []
        rows = list(signals)
        for row in rows[:8]:
            sym = getattr(row, "symbol", None)
            if isinstance(sym, str) and sym.strip():
                names.append(sym)
        n = len(rows)
        if names:
            text = "Scan on file — " + ", ".join(names)
            if n > len(names):
                text += f" ({n} pairs)"
        else:
            text = "Scan on file — the market was read and no pairs were selected."
        self._gateway_scan_cache = {"reply_html": text, "pairs": n}

    async def _tick(self) -> None:
        """One full scan-analyze cycle."""
        self._last_tick_started_ts = time.monotonic()
        # Cleared per tick; set at the END of _check_open_positions, so it
        # means "the monitor completed", not "the monitor was called".
        # _tick_guarded reads it in a finally: a tick that ends without the
        # SL/TP monitor having run — no signals, a raised analyze phase, the
        # hard cap — gets the back-stop rather than leaving open positions
        # unwatched until the next cycle.
        self._positions_monitored_tick = False
        # ── Watchdog: force-recover if stuck in a non-IDLE state for >2 minutes ──
        # H-09 FIX: Don't interrupt active trade execution — use longer timeout
        if self.state != AgentState.IDLE and time.time() - self._last_state_change > 120:
            if self.state == AgentState.EXECUTING:
                # Allow up to 300s for active trade execution before forcing IDLE
                if time.time() - self._last_state_change <= 300:
                    pass  # Don't interrupt active trade execution
                else:
                    logger.warning(
                        "State timeout watchdog: stuck in %s for >300s, forcing IDLE",
                        self.state.value,
                    )
                    self._transition(AgentState.IDLE, "state timeout watchdog (executing)")
            else:
                logger.warning(
                    "State timeout watchdog: stuck in %s for >120s, forcing IDLE",
                    self.state.value,
                )
                self._transition(AgentState.IDLE, "state timeout watchdog")

        # Refresh live balance cache if in live mode
        if CONFIG.is_live():
            try:
                # Its own intent is "non-fatal: use cached value" — but an
                # except clause cannot catch a HANG, so the quiet cap is what
                # actually delivers that intent.
                await self._with_maintenance_cap(
                    self.get_live_equity(), "live equity refresh")
            except Exception:
                pass  # non-fatal: use cached value
            # The day's equity row, from the reading just refreshed. Fail-open:
            # a record that cannot be written must not touch the tick.
            try:
                self._record_live_equity_day()
            except Exception as exc:  # noqa: BLE001
                system_log.debug("Daily equity row not written: %s", type(exc).__name__)
        # The daily trend sleeve's book, once a day in every mode: a reading,
        # not an order. Behind the maintenance cap, as the refresh above is.
        try:
            await self._with_maintenance_cap(
                self._record_daily_trend_book(), "daily trend book")
        except Exception as exc:  # noqa: BLE001
            system_log.debug("Daily trend book not written: %s", type(exc).__name__)
        # The xsmom paper sleeve, once a day, only while SLEEVE_PAPER_ENABLED
        # is on: a simulated book, never an order. Behind the same cap.
        if CONFIG.sleeve_paper_enabled:
            try:
                await self._with_maintenance_cap(
                    self._record_sleeve_paper_day(), "sleeve paper book")
            except Exception as exc:  # noqa: BLE001
                system_log.debug("Sleeve paper book not written: %s", type(exc).__name__)

        # Sync WebSocket status to health monitor
        self.health.set_ws_status(self.ws_feed.is_connected())
        # Sync WS heartbeat to live executor so degradation check stays current
        if self.ws_feed.is_connected() and hasattr(self, 'live_executor') and self.live_executor:
            self.live_executor.record_ws_heartbeat()

        # Check circuit breaker — no new scans, but still monitor open positions
        # so SL/TP can fire even while halted (Fix 2: monitoring while halted).
        if self.risk.circuit_breaker_active:
            if self.state != AgentState.HALTED:
                self._transition(AgentState.HALTED, "circuit breaker active")
            await self._phase(self._check_open_positions(), "positions (halted)")
            return
        elif self.state == AgentState.HALTED:
            self._transition(AgentState.IDLE, "circuit breaker cleared")

        # Check cooldown
        if self._cooldown_until and time.monotonic() < self._cooldown_until:
            if self.state != AgentState.COOLING_DOWN:
                self._transition(AgentState.COOLING_DOWN, "post-loss cooldown active")
            # C2-25 FIX: Still monitor open positions during cooldown — they need
            # SL/TP protection even when new scanning is paused.
            await self._phase(self._check_open_positions(), "positions (cooldown)")
            return
        elif self._cooldown_until and time.monotonic() >= self._cooldown_until:
            self._cooldown_until = 0.0

        # TTL: expire stale pending ideas
        self._expire_pending_ideas()

        # What became of the signals this bot published: throttled, bounded,
        # and under the quiet cap, because it is bookkeeping and never a trade.
        try:
            await self._with_maintenance_cap(
                self._resolve_signal_outcomes(), "signal outcomes")
        except Exception as _so_exc:  # noqa: BLE001 -- never costs the tick
            logger.debug("Signal outcomes skipped: %s", type(_so_exc).__name__)

        # C2-26 FIX: Skip scanning while the ENGINE's own ideas await
        # confirmation. A concurrent confirm_trade call while mid-scan creates
        # a race on shared _pending_ideas state.
        #
        # The engine's own, not any entry: the dict also holds every person's
        # ticket, card and analysis, and a skip on "anything pending" let one
        # stranger's /trade or "analyze BTC" pause the autonomous scan and
        # auto-confirm for every account, for as long as they kept one there.
        _engine_pending = self._engine_pending_ids()
        if _engine_pending:
            system_log.debug(
                "Skipping scan tick — %d engine idea(s) awaiting confirmation",
                len(_engine_pending),
            )
            self._transition(AgentState.MONITORING, "checking positions (scan skipped, pending confirms)")
            await self._phase(self._check_open_positions(), "positions (pending confirms)")
            self._transition(AgentState.IDLE, "tick cycle complete (scan skipped)")
            return

        # Don't scan while a Telegram-triggered force_scan holds the scan lock —
        # both mutate _pending_ideas and run auto-confirm. Monitor positions (SL/TP
        # protection unaffected) and bail; the in-flight force_scan produces this
        # cycle's ideas. Same-symbol double orders are separately impossible via
        # the per-symbol entry locks in confirm_trade.
        if self._scan_lock.locked() or getattr(self, "_scan_batch_running", False):
            self._transition(AgentState.MONITORING, "checking positions (force_scan in progress)")
            await self._phase(self._check_open_positions(), "positions (scan in progress)")
            self._transition(AgentState.IDLE, "tick cycle complete (scan in progress)")
            return

        self._transition(AgentState.SCANNING, "beginning scan cycle")
        # When THIS sweep started. The freshness gate needs the duration, and
        # the duration is the only honest way to size its window: the smart
        # interval is derived from ATR volatility and clamped to 60-90s, which
        # has no relationship to how long a sweep of ~200 symbols actually
        # takes. See _record_sweep_complete.
        _sweep_started = time.monotonic()
        # Non-fatal by default: a slow exchange must not take the tick loop
        # down with it. A skipped scan costs the chance of a new entry; the
        # position check that protects money already at risk is guaranteed by
        # _tick_guarded's back-stop, NOT by this path.
        #
        # This comment used to read "positions were checked earlier in this
        # same tick". They were not — on the normal path they are checked
        # LAST, after analyze, and both a no-signal return and a raised
        # analyze phase jumped over that. See _backstop_position_monitor.
        # The timeout is recorded and surfaced — see
        # CONFIG.monitoring.tick_scan_timeout_fatal.
        # The batch runs on the scan lane, not on this loop. This loop is
        # the one the website gateway and the market socket share
        # (bot/main.py). A batch that takes minutes must not be the thing
        # that loop is doing. The heartbeat task stays HERE, so a scan that
        # is still working keeps stamping while the lane is busy, and stops
        # stamping when the batch returns or is cancelled.
        self._scan_batch_running = True
        _hb_stop = asyncio.Event()
        _hb = asyncio.create_task(self._scan_heartbeat_while(_hb_stop))
        try:
            signals = await self._phase(
                self._off_gateway_loop(lambda: self.scanner.scan()), "scan",
                fatal=bool(getattr(CONFIG.monitoring, "tick_scan_timeout_fatal", False)))
            # Cache scan results for the proactive monitor (Move 2)
            self._last_scan_signals = signals or []
            self._remember_gateway_scan(signals)

            # ── Structured scan logging ──
            scan_summary = {
                "cycle_ts": datetime.now(UTC).isoformat(),
                "pairs_scanned": len(self._last_scan_signals),
                "signals_found": len(signals) if signals else 0,
                "top_signals": [
                    {
                        "symbol": s.symbol,
                        "price": s.price,
                        "change_24h": round(s.change_pct_24h, 2),
                        "volume_usd": round(s.volume_usd_24h, 0),
                        "volume_spike": s.volume_spike,
                        "momentum": round(s.momentum_score, 3),
                    }
                    for s in (signals or [])[:5]
                ],
            }
            audit(scan_log, f"Scan cycle: {scan_summary['signals_found']} signals from market",
                  action="scan_cycle", result="OK" if signals else "NO_SIGNALS",
                  data=scan_summary)

            # Public mind-stream: one compact "the agent just scanned" event per
            # cycle (bounded queue, background flush — see bot/core/agent_feed).
            try:
                from bot.core.agent_feed import FEED
                _feed_top = ", ".join(
                    s["symbol"] for s in scan_summary["top_signals"][:3])
                FEED.emit(
                    "scan",
                    f"Scan complete — {scan_summary['pairs_scanned']} pairs, "
                    f"{scan_summary['signals_found']} candidate(s)",
                    body=f"Strongest momentum: {_feed_top}" if _feed_top else "",
                    data={"pairs": scan_summary["pairs_scanned"],
                          "candidates": scan_summary["signals_found"]})
            except Exception as _feed_exc:
                logger.debug("Agent feed scan event skipped: %s", _feed_exc)

            # Push a fresh regime/circuit-breaker/key-call summary every autonomous
            # cycle. Before this, those dashboard panels only ever refreshed from a
            # manual Telegram /scan (or DeepScanSkill/PlaybookSkill query) -- while
            # trade/signal sync now update automatically (see _on_live_position_closed
            # and _build_signal_sync_payloads), this summary could go stale for
            # hours between manual scans, showing the dashboard as "disconnected"
            # even while the bot was healthy and trading normally.
            try:
                # ON A WORKER THREAD, because this is not the cheap serialiser its
                # name suggests. `_push_scan_summary_to_website` calls
                # `_build_scan_payload`, which in live mode calls
                # `_fetch_live_exchange_data` — SYNCHRONOUS ccxt: a balance fetch, a
                # positions fetch and a trade-history read, each with its own HTTP
                # timeout. Called inline from `_tick` it blocked the event loop for
                # as long as the venue took to answer, which stalls every other
                # coroutine on it: the stop-loss re-arm, the Telegram poller, the
                # heartbeat the dashboard reads to decide the engine is alive. The
                # `sync_scan_in_background` at the end of it was already off-thread,
                # so the fire-and-forget half was covered and the expensive half was
                # not.
                await asyncio.to_thread(self._push_scan_summary_to_website, signals)
            except Exception as _scan_push_exc:
                logger.debug("Autonomous scan summary push skipped: %s", _scan_push_exc)

            if not signals:
                # `is None`, NOT falsiness. A scan that TIMED OUT returns None here
                # (_phase, fatal=False) and an empty list means the market was read
                # and nothing passed the filter. Those are opposite facts and only
                # the second one is a sweep. Stamping the first would let the
                # freshness gate answer a tap with "swept 30s ago, nothing found"
                # on the strength of a read that never happened.
                if signals is not None:
                    self._record_sweep_complete(_sweep_started)
                self._transition(AgentState.IDLE, "no signals found")
                return

            self._transition(AgentState.ANALYZING, "signals detected")

            # Analyze scanner-selected signals with BOUNDED concurrency. The scanner
            # now emits a wide (~200) volume-filtered universe, so an unbounded
            # gather would fan out hundreds of simultaneous OHLCV/order-flow/MTF
            # fetches and hammer the exchange rate limiter. The semaphore caps
            # in-flight analyses at CONFIG.scan_analysis_concurrency.
            # background=True is set HERE and nowhere else. This is the autonomous
            # tick — nobody is waiting on it — so it is the one sweep the
            # LLM_BACKGROUND_SCANS valve may send to the rule engine. Telegram's
            # force_scan is a sweep too but a person triggered it and is reading
            # the answer, so it keeps the LLM; if on-demand sweeps ever need
            # throttling that is a rate limit, not this valve.
            results = await self._phase(
                self._off_gateway_loop(
                    lambda: self._analyze_signals_batched(signals, background=True)),
                "analyze")
            # The sweep is done. Stamped here rather than at the end of the tick so
            # the post-analyze work (position checks, publishing) cannot delay or
            # skip it — and NOT reached at all when the analyze phase blows its cap,
            # because _phase re-raises there and a sweep that was cancelled midway
            # did not produce the answer the gate would be serving.
            self._record_sweep_complete(_sweep_started)
        finally:
            await self._end_scan_batch(_hb_stop, _hb)
        _synced_ideas = []
        for idea in results:
            if idea:
                # Filter: don't present ideas below min_confidence threshold
                # Prevents user frustration of confirming a trade that gets rejected
                # The floor is asked of ONE place — bot/risk/confidence_floor.py.
                # This gate read the flat global unconditionally, which is why
                # PER_STRATEGY_CONFIDENCE_FLOOR_ENABLED could never help a
                # scanned idea: it discarded the swing (0.50) and position
                # (0.45) setups the flag exists to save, three gates before
                # the flag's only reader ever saw them.
                if not clears_confidence_floor(idea):
                    audit(scan_log,
                          f"Filtered sub-threshold idea: {idea.asset} conf={idea.confidence:.2f} < {CONFIG.risk.min_confidence}",
                          action="filter_idea", result="BELOW_MIN_CONFIDENCE",
                          data={"asset": idea.asset, "confidence": idea.confidence,
                                "threshold": CONFIG.risk.min_confidence})
                    continue
                # Replaces the engine's pending idea for the same asset, and
                # never a person's ticket (`_register_engine_idea`).
                self._register_engine_idea(idea)
                _synced_ideas.append(idea)

        # Push these real, engine-generated signals to the website's signal
        # stream. Previously the dashboard's "Signals" feed only updated from
        # manual Telegram /scan (a different, simpler scanner) — it never saw
        # what the autonomous engine actually generates and trades on.
        if _synced_ideas:
            # The board's LONG trend gate reads its 4h trend first (nothing
            # when it is off, the default; it publishes, it places nothing).
            from bot.core import board_trend_gate
            await board_trend_gate.prepare(self, _synced_ideas)
            self._publish_engine_ideas(_synced_ideas)

        from bot.config import RUNTIME
        self._adapt_auto_confirm_threshold()

        # ── Auto-confirmation for high-confidence signals ──
        # If confidence exceeds threshold, bypass human confirmation gate
        # and auto-execute. Notifications still go to Telegram with
        # "[AUTO]" tag so the operator can see what happened.
        # RC-AUD-002: auto-confirm bypasses the human-decision gate.
        # THIS COMMENT USED TO SAY the gate is "disabled by default (threshold
        # 1.0)" and, in LIVE mode, "refuses to place real-money orders unless
        # AUTO_CONFIRM_LIVE_ENABLED is explicitly set". Both halves were false
        # of the DATACLASS defaults, in the flattering direction, on the one
        # comment a reader consults to decide whether the bypass is safe:
        # `AUTO_CONFIRM_THRESHOLD` defaults to 0.85 (so the gate is ON) and
        # `AUTO_CONFIRM_LIVE_ENABLED` defaults to False (so the suppression
        # below DOES fire until an operator sets the flag). The shipped
        # `.env.example` sets the threshold to 1.0 and the live flag false:
        # the live flag matches the code default, and the threshold is raised
        # above 0.85 on purpose. An operator who wants the admin auto-trade
        # policy sets 0.85 AND enables live auto-confirm, and still needs an
        # eligibility record.
        #
        # In LIVE mode the flag is the second line. The first is an
        # eligibility record for the running strategy
        # (`bot/core/live_eligibility.py`), asked at the Lock-5 mint that every
        # non-human live confirm crosses, and asked here too so a tick with no
        # record does not run the confirm pipeline only to be denied at the end.
        auto_threshold = RUNTIME.auto_confirm_threshold
        # `value >= threshold` makes 1.0 mean "needs a perfect score", not
        # "off" -- and a blend that scored exactly 1.0 would auto-execute
        # through a switch the operator had turned off. The sentinel is
        # checked, not compared against.
        auto_ideas = self._auto_confirm_batch(auto_threshold)
        if auto_ideas and CONFIG.is_live():
            _auto_refusal = self._autonomous_live_refusal()
            if _auto_refusal is not None:
                self._suppress_autonomous_live(auto_ideas, _auto_refusal,
                                               auto_threshold)
                auto_ideas = []
        # The one loop both doors run (`_run_auto_confirm_pairs`). The confirm
        # itself is written HERE, after this door's own readings, and handed
        # in: the door that chose the pair is the door that places it.
        await self._run_auto_confirm_pairs(
            auto_ideas, door="tick", auto_threshold=auto_threshold,
            confirm=lambda tid: self.confirm_trade(tid, user_id="auto"))

        self._transition(AgentState.MONITORING, "checking open positions")
        # The safety-critical one: the SL/TP monitor on the full path. A hang
        # here means stops are not being watched, so it gets the loud cap like
        # the rest — named, and counted as a tick failure.
        #
        # It is NOT the only guarantee that it runs, and the comment that once
        # said "on every tick" was wrong: it sits after scan and analyze, and
        # a no-signal return or a raised analyze phase reached the end of the
        # tick without it. _tick_guarded now backstops those.
        await self._phase(self._check_open_positions(), "positions")
        self._transition(AgentState.IDLE, "tick cycle complete")

    def _record_exchange_read(
        self, started: float, exc: BaseException | None,
        symbol: str = "", timeframe: str = "",
    ) -> None:
        """Report ONE exchange read to the health monitor.

        RC-2026-014. `SystemHealthMonitor` was fed by nothing: `record_api_call`
        and `set_exchange_status` had no caller in the tree, so /ready's two
        503 branches and the snapshot's DEGRADED and CRITICAL grades were all
        unreachable, and the monitor's honest UNKNOWN was its permanent answer.
        A module nothing calls is indistinguishable from one that does not work
        -- that is true of a feeder as much as of a scorer.

        This is called from `_cached_ohlcv`, which is the engine's single
        shared exchange read: the scan, the MTF loop and the entry refiner all
        go through it. It is called AFTER the cache hit returns, because
        serving a cached series is not an API call and counting it as a fast
        success would dilute the latency and error figures with reads that
        never left the process.

        `error_msg` carries the exception's CLASS NAME and the symbol, never
        `str(exc)`. `last_error` is rendered into the Telegram health card, and
        a ccxt error string can carry the request URL -- which on some venues
        carries the API key. Same rule as /readyz's fixed reason vocabulary:
        the operator needs to know WHICH kind of failure, not the driver's
        prose. A class name is a real measurement of what happened.

        Deliberately not wrapped in try/except. The monitor's methods are a
        deque append and two counters under a lock; swallowing here would let
        the feeder stop feeding silently, which is the defect this method
        exists to close.
        """
        latency_ms = max(0.0, (time.monotonic() - started) * 1000.0)
        where = f"{symbol} {timeframe}".strip()
        if exc is None:
            self.health.record_api_call(latency_ms, success=True)
            # We just read from it. This is a measurement, not an assumption.
            self.health.set_exchange_status(True)
            return
        label = type(exc).__name__
        self.health.record_api_call(
            latency_ms, success=False,
            error_msg=f"{label} on {where}" if where else label,
        )
        if _is_connectivity_error(exc):
            self.health.set_exchange_status(False)

    #: How often the published signals are walked against their candles.
    _SIGNAL_OUTCOME_EVERY_S = 900.0
    #: Wall time one pass may spend STARTING candle reads. The walk's answers
    #: are written before the website re-send, and both run under the
    #: maintenance cap (120 s by default); stopping new reads here keeps the
    #: write well inside it. Markets not reached wait for the next pass.
    _SIGNAL_OUTCOME_WALK_BUDGET_S = 60.0
    #: How long a market whose candles did not read is passed over, so a
    #: market that keeps failing cannot hold one of a pass's slots every pass.
    _SIGNAL_OUTCOME_BACKOFF_S = 3600.0

    async def _resolve_signal_outcomes(self, now_ms: Optional[int] = None) -> int:
        """Walk the published signals that are due and say what each did
        (`bot.core.signal_outcomes`); re-send every row whose word the website
        does not have.

        Both signal producers pushed ``status: NEW`` and nothing ever pushed a
        second row, so every signal stayed NEW and the stats panel's promise
        that outcomes appear "once signals hit target or stop" had no path.
        Throttled to one pass per ``_SIGNAL_OUTCOME_EVERY_S``. A row is walked
        once a bar it has not read can have closed, oldest-due first, grouped
        by market so ONE `_cached_ohlcv` read (the engine's one hygiened read)
        answers every due row on that market, and a pass is bounded by
        distinct markets (``MAX_MARKETS_PER_PASS``), not rows. The pass makes
        two ledger writes whatever its size: the answers (with rows past their
        deadline closed UNSCORED), then the sync marks. The answers go first so
        a re-send cut off by the maintenance cap loses nothing; an unsynced row
        is sent again on the next pass, in batches of ``RESEND_BATCH``.
        Returns how many rows' re-sends landed.
        """
        from bot.core import signal_outcomes as so
        from bot.utils.website_sync import sync_signals

        mono = time.monotonic()
        last = getattr(self, "_signal_outcome_pass_at", None)
        if last is not None and mono - last < self._SIGNAL_OUTCOME_EVERY_S:
            return 0
        self._signal_outcome_pass_at = mono
        now = now_ms if now_ms is not None else int(time.time() * 1000)
        window = getattr(CONFIG.limit_orders, "expire_seconds", None)
        backoff = self.__dict__.setdefault("_signal_outcome_backoff", {})
        for market in [m for m, until in backoff.items() if until <= mono]:
            del backoff[market]
        plan = await asyncio.to_thread(so.plan_outcome_pass, now, skip=frozenset(backoff))
        if plan is None:
            logger.warning("Signal outcomes: the ledger could not be read; nothing walked")
            return 0
        results: list = []
        fetch_errors = 0
        markets_read = 0
        began = time.monotonic()
        for market, rows in plan.markets.items():
            if time.monotonic() - began >= self._SIGNAL_OUTCOME_WALK_BUDGET_S:
                break
            if market is None:
                results.extend((key, so.Resolution(so.UNSCORED, "the symbol names no market"))
                               for key, _entry in rows)
                continue
            try:
                ex = await (self.scanner._get_futures_exchange() if ":" in market
                            else self.scanner._get_exchange())
                bars = await self._cached_ohlcv(
                    ex, market, so.TIMEFRAME, limit=so.FETCH_LIMIT, ttl=600)
            except Exception as exc:  # noqa: BLE001 -- asked again after the backoff
                fetch_errors += 1
                backoff[market] = time.monotonic() + self._SIGNAL_OUTCOME_BACKOFF_S
                logger.debug("Signal outcome candles for %s not read: %s",
                             market, type(exc).__name__)
                continue
            markets_read += 1
            for key, entry in rows:
                row = entry.get("row")
                results.append((key, so.resolve(row if isinstance(row, dict) else {},
                                                bars or [], now, window)))
        wrote = await asyncio.to_thread(so.apply_outcomes, results, now, window_s=window)
        landed = 0
        if wrote is not None:
            sent: dict = {}
            unsent = wrote.unsent
            for i in range(0, len(unsent), so.RESEND_BATCH):
                batch = unsent[i:i + so.RESEND_BATCH]
                try:
                    ok = await asyncio.to_thread(
                        sync_signals, [so.outcome_row(entry) for _key, entry in batch])
                except Exception as exc:  # noqa: BLE001 -- sent again next pass
                    logger.debug("Signal outcome re-send failed: %s", type(exc).__name__)
                    ok = False
                if not ok:
                    break      # the website is not taking them; the rest wait a pass
                sent.update((key, entry.get("status")) for key, entry in batch)
            if sent:
                landed = await asyncio.to_thread(so.mark_outcomes_synced, sent)
        self._note_signal_outcome_pass(plan, wrote, walked=len(results),
                                       markets=markets_read, fetch_errors=fetch_errors,
                                       landed=landed)
        return landed

    def _note_signal_outcome_pass(self, plan, wrote, *, walked: int, markets: int,
                                  fetch_errors: int, landed: int) -> None:
        """One INFO line per pass, and the counters `/metrics` publishes.

        ``ledger_rows`` and ``pending`` are the state the pass's write left;
        when that write did not land they are not known, and the line says so
        rather than printing the plan's stale figures as the ledger's."""
        stats = self.__dict__.setdefault("_signal_outcome_stats", {
            "passes_total": 0, "landed_total": 0, "fetch_errors_total": 0})
        last = {"due": plan.due, "walked": walked, "markets": markets,
                "deferred": plan.deferred, "fetch_errors": fetch_errors, "landed": landed,
                "changed": wrote.changed if wrote is not None else None,
                "closed": wrote.closed if wrote is not None else None,
                "ledger_rows": wrote.ledger_rows if wrote is not None else None,
                "pending": wrote.pending if wrote is not None else None}
        stats["passes_total"] += 1
        stats["landed_total"] += landed
        stats["fetch_errors_total"] += fetch_errors
        stats["last"] = last
        stats["last_pass_unix"] = time.time()
        if wrote is None:
            logger.info("Signal outcomes pass: due=%d walked=%d markets=%d deferred=%d "
                        "fetch_errors=%d; the walk's answers were NOT recorded (the ledger "
                        "could not be written), nothing re-sent",
                        plan.due, walked, markets, plan.deferred, fetch_errors)
            return
        logger.info("Signal outcomes pass: due=%d walked=%d markets=%d deferred=%d changed=%d "
                    "closed_unscored=%d landed=%d fetch_errors=%d ledger_rows=%d pending=%d",
                    plan.due, walked, markets, plan.deferred, wrote.changed, wrote.closed,
                    landed, fetch_errors, wrote.ledger_rows, wrote.pending)

    async def _cached_ohlcv(self, exchange, symbol, timeframe, limit=100, ttl=120):
        """Fetch OHLCV with a simple TTL cache to avoid refetching within `ttl` seconds.

        The cache key includes ``limit`` (audit): the MTF loop asks for 200
        bars while the primary scan caches 100 — a shared key silently served
        the shorter series and structure math ran on half its window. It
        includes the CLIENT too (`_ohlcv_cache_key`), for the same reason one
        level up: two venues' candles are two series.
        """
        key = _ohlcv_cache_key(exchange, symbol, timeframe, limit)
        now = time.monotonic()
        if key in self._ohlcv_cache:
            cached_time, cached_data, _entry_ttl = self._ohlcv_cache[key]
            if now - cached_time < ttl:
                return cached_data
        # ONE FETCH FOR CALLERS WHO MISS TOGETHER. The TTL above only helps
        # the caller who arrives after a fetch has landed; callers who missed
        # together each fetched, so twenty scan cards opened at once made
        # twenty identical requests per series. A miss now joins a fetch of
        # the same series already in flight on this loop. It is a task, so a
        # caller who gives up does not cancel it for the others.
        loop = asyncio.get_running_loop()
        inflight = self.__dict__.setdefault("_ohlcv_inflight", {})
        fk = (id(loop), key)
        running = inflight.get(fk)
        if running is not None and not running.done():
            return await asyncio.shield(running)
        # The fetch is a nested coroutine, not a method: the stand-ins that
        # bind the real `_cached_ohlcv` (the health monitor and closed-bar
        # tests) carry no other engine method, and the hygiene and eviction
        # below stay inside this function where their source tests read them.
        async def _fetch():
            _t0 = time.monotonic()
            try:
                data = await exchange.fetch_ohlcv(symbol, timeframe, limit=limit)
            except BaseException as exc:
                self._record_exchange_read(_t0, exc, symbol, timeframe)
                raise
            self._record_exchange_read(_t0, None, symbol, timeframe)
            # HYGIENE AT THE BOUNDARY, because `drop_forming_candle` answers from
            # the WALL CLOCK and a stored row carries no age. It asks "has this
            # bar's period elapsed?" and "yes" means KEEP — so a bar that was still
            # FORMING when it was fetched and has since closed was kept, with the
            # partial values captured at fetch time, as the newest CLOSED bar. Its
            # close is the price at fetch time and its volume is a part-period's,
            # read as a whole bar's. Driven: the same three rows, read five minutes
            # apart across the bar boundary, answer 2 rows and then 3.
            #
            # Reachable on every leg, and the window is a quarter of the period:
            # `_mtf_ttl` is period // 4, so a fetch in the last quarter of a bar
            # can be served after that bar closed and still be inside the TTL. The
            # 180s floor makes 5m worse than a quarter — 180s against a 300s bar.
            #
            # The three consumers each applied it AFTER the cache read, which is
            # the one place it cannot work. Dropping HERE is what `_mtf_ttl`'s
            # docstring has always claimed ("the set this caches contains CLOSED
            # bars only") and what its whole derivation reasons from; and it is the
            # boundary rule, because three callers remembering is three chances to
            # forget and the fourth added tomorrow is the one that forgets.
            data = self._drop_forming_candle(data, timeframe)
            # The entry carries ITS OWN ttl. Eviction below used to read `ttl` —
            # the parameter of whichever call happened to trip the cap — so a
            # primary 1h/100 fetch (ttl=120) computed a 240s cutoff and deleted
            # every 4h entry over 4 minutes old and every 1d entry over 4 minutes
            # old, against their own TTLs of 3600s and 21600s. Those are exactly
            # the long-TTL legs `_mtf_ttl` exists to preserve, and discarding them
            # is the defect the cap was raised to cure, re-entered one line down.
            self._ohlcv_cache[key] = (now, data, float(ttl))
            # C2-54 FIX: Hard size cap + TTL eviction to prevent unbounded growth.
            # First try TTL-based eviction; if still over limit, evict oldest entries.
            #
            # The cap is DERIVED (see _ohlcv_cache_capacity) rather than the
            # constant 200 it was: 200 could not hold a fifth of one sweep, and
            # oldest-first eviction over a cyclic sweep meant it returned 0% hits.
            _cap = _ohlcv_cache_capacity()
            if len(self._ohlcv_cache) > _cap:
                # Expire each entry against the TTL IT was stored with.
                self._ohlcv_cache = {
                    k: v for k, v in self._ohlcv_cache.items()
                    if now - v[0] < v[2] * 2}
            if len(self._ohlcv_cache) > _cap:
                # Still over limit — evict oldest entries
                sorted_keys = sorted(self._ohlcv_cache, key=lambda k: self._ohlcv_cache[k][0])
                for old_key in sorted_keys[:len(self._ohlcv_cache) - _cap]:
                    del self._ohlcv_cache[old_key]
            return data

        task = loop.create_task(_fetch())
        inflight[fk] = task

        def _settled(t: asyncio.Task, fk: tuple = fk) -> None:
            if inflight.get(fk) is t:
                inflight.pop(fk, None)
            if not t.cancelled():
                t.exception()       # retrieved here, whoever else gave up
        task.add_done_callback(_settled)
        return await asyncio.shield(task)

    @staticmethod
    def _timeframe_to_ms(timeframe: str) -> int:
        """Parse a ccxt timeframe to milliseconds (shared util delegate)."""
        from bot.utils.candles import timeframe_to_ms
        return timeframe_to_ms(timeframe)

    def _drop_forming_candle(self, ohlcv, timeframe: str):
        """Drop the in-progress last candle (repaint guard) — shared util
        delegate so the live executor applies the identical policy."""
        from bot.utils.candles import drop_forming_candle
        return drop_forming_candle(ohlcv, timeframe)

    async def _refine_entry_mtf(self, idea: TradeIdea, exchange) -> TradeIdea:
        """Zoom into lower timeframe to find optimal entry within the setup zone.

        After identifying a setup on 1H/4H, check 15m candles for:
        - Better entry near support/resistance within the zone
        - Momentum confirmation on lower timeframe
        - Tighter stop placement based on lower-TF structure

        Returns refined TradeIdea (or original if refinement fails/not applicable).
        """
        try:
            # Only refine for swing/intraday strategies (not scalps)
            if idea.strategy_type == "scalp":
                return idea

            symbol = idea.asset

            # Fetch 15m candles for the last ~12 hours (48 candles).
            # Audit fix #23: refinement previously read the in-progress close.
            # The drop is `_cached_ohlcv`'s now and not repeated here — a
            # second application cannot change the answer (the cached set's
            # last bar closed before it was stored) so it would be a line no
            # input can reach, which is a claim that there is a check.
            candles_15m = await self._cached_ohlcv(exchange, symbol, "15m", limit=48, ttl=60)
            if not candles_15m or len(candles_15m) < 20:
                return idea

            import numpy as np
            closes = np.array([c[4] for c in candles_15m])
            highs = np.array([c[2] for c in candles_15m])
            lows = np.array([c[3] for c in candles_15m])

            current_price = float(closes[-1])

            # Find recent support/resistance on 15m
            recent_lows = lows[-20:]
            recent_highs = highs[-20:]

            is_long = idea.direction.value == "LONG"

            if is_long:
                # For longs, look for nearest support level below current price
                # as a better entry point
                support_candidates = []
                for i in range(2, len(recent_lows) - 2):
                    if recent_lows[i] <= recent_lows[i-1] and recent_lows[i] <= recent_lows[i-2] and \
                       recent_lows[i] <= recent_lows[i+1] and recent_lows[i] <= recent_lows[i+2]:
                        support_candidates.append(float(recent_lows[i]))

                if support_candidates:
                    # Find the nearest support below current price
                    supports_below = [s for s in support_candidates if s < current_price]
                    if supports_below:
                        best_support = max(supports_below)  # closest support below
                        # Only refine if support is within 1% of current price
                        pct_diff = (current_price - best_support) / current_price
                        if 0.001 < pct_diff < 0.01:
                            # Refined entry is at support + small buffer
                            refined_entry = best_support + (current_price - best_support) * 0.2
                            # Tighter SL based on 15m structure: RAISE the long
                            # stop to just under the recent structure low —
                            # min() here could only ever WIDEN risk — and never
                            # place it at/above the refined entry.
                            min_low = float(np.min(recent_lows[-10:]))
                            sl_candidate = min_low * 0.998
                            refined_sl = idea.stop_loss
                            if idea.stop_loss < sl_candidate < refined_entry:
                                refined_sl = sl_candidate
                            # Preserve R:R ratio for TP. Signed risk: if the
                            # (kept) stop would sit at/above the refined entry
                            # the refinement is geometrically invalid — skip it.
                            original_rr = abs(idea.take_profit - idea.entry_price) / abs(idea.entry_price - idea.stop_loss)
                            new_risk = refined_entry - refined_sl
                            refined_tp = refined_entry + new_risk * original_rr

                            if new_risk > 0:
                                _floor = CONFIG.analyzer.min_stop_distance_pct
                                _distance = new_risk / refined_entry
                                if _floor > 0 and _distance < _floor:
                                    audit(system_log,
                                          f"MTF entry refinement skipped for {symbol}: "
                                          f"stop distance {_distance:.3%} < {_floor:.2%} floor",
                                          action="mtf_refine", result="SKIPPED")
                                    return idea

                                audit(system_log,
                                      f"MTF entry refined for {symbol}: {idea.entry_price:.4f} -> {refined_entry:.4f} "
                                      f"(SL: {idea.stop_loss:.4f} -> {refined_sl:.4f})",
                                      action="mtf_refine", result="REFINED")

                                _re, _rs, _rt = record_idea_levels(
                                    refined_entry, refined_sl, refined_tp,
                                    is_long=True, floor=_floor, min_places=8)
                                idea = idea.model_copy(update={
                                    "entry_price": _re, "stop_loss": _rs,
                                    "take_profit": _rt})
            else:
                # For shorts, look for nearest resistance level above current price
                resistance_candidates = []
                for i in range(2, len(recent_highs) - 2):
                    if recent_highs[i] >= recent_highs[i-1] and recent_highs[i] >= recent_highs[i-2] and \
                       recent_highs[i] >= recent_highs[i+1] and recent_highs[i] >= recent_highs[i+2]:
                        resistance_candidates.append(float(recent_highs[i]))

                if resistance_candidates:
                    resistances_above = [r for r in resistance_candidates if r > current_price]
                    if resistances_above:
                        best_resistance = min(resistances_above)  # closest resistance above
                        pct_diff = (best_resistance - current_price) / current_price
                        if 0.001 < pct_diff < 0.01:
                            refined_entry = best_resistance - (best_resistance - current_price) * 0.2
                            # Mirror of the long side: LOWER the short stop to
                            # just above recent structure, never widen, never
                            # at/below the refined entry.
                            max_high = float(np.max(recent_highs[-10:]))
                            sl_candidate = max_high * 1.002
                            refined_sl = idea.stop_loss
                            if refined_entry < sl_candidate < idea.stop_loss:
                                refined_sl = sl_candidate
                            original_rr = abs(idea.take_profit - idea.entry_price) / abs(idea.entry_price - idea.stop_loss)
                            new_risk = refined_sl - refined_entry
                            refined_tp = refined_entry - new_risk * original_rr

                            if new_risk <= 0:
                                return idea  # invalid geometry — keep original

                            _floor = CONFIG.analyzer.min_stop_distance_pct
                            _distance = new_risk / refined_entry
                            if _floor > 0 and _distance < _floor:
                                audit(system_log,
                                      f"MTF entry refinement skipped for {symbol}: "
                                      f"stop distance {_distance:.3%} < {_floor:.2%} floor",
                                      action="mtf_refine", result="SKIPPED")
                                return idea

                            audit(system_log,
                                  f"MTF entry refined for {symbol}: {idea.entry_price:.4f} -> {refined_entry:.4f} "
                                  f"(SL: {idea.stop_loss:.4f} -> {refined_sl:.4f})",
                                  action="mtf_refine", result="REFINED")

                            _re, _rs, _rt = record_idea_levels(
                                refined_entry, refined_sl, refined_tp,
                                is_long=False, floor=_floor, min_places=8)
                            idea = idea.model_copy(update={
                                "entry_price": _re, "stop_loss": _rs,
                                "take_profit": _rt})
        except Exception as exc:
            # Fail-open: return original idea if refinement fails
            logger.debug("MTF refinement failed for %s: %s", idea.asset, exc)

        return idea

    async def _analyze_signals_batched(
        self, signals, *, timeframe: str = "1h", lightweight: bool = False,
        background: bool = False,
    ) -> list:
        """Analyze a list of scanner signals with BOUNDED concurrency.

        The scanner emits a wide (~200) volume-filtered universe, so an
        unbounded ``asyncio.gather`` would fan out hundreds of simultaneous
        OHLCV + order-flow + MTF fetches and overwhelm the exchange rate
        limiter. A semaphore caps in-flight analyses at
        ``CONFIG.scan_analysis_concurrency`` (default 12) — the same bounded
        pattern DeepScan already uses. Each analysis is wrapped so one failure
        never sinks the batch, AND bounded by ``CONFIG.analysis_timeout_sec``
        so one that never returns cannot either; the result list preserves
        input order with ``None`` for any signal that failed, timed out or
        produced no idea.
        """
        limit = max(1, int(CONFIG.scan_analysis_concurrency))
        sem = asyncio.Semaphore(limit)

        # The autonomous engine runs under the OPERATOR's identity and keys —
        # admin context — so tier routing can reach the operator's Anthropic
        # key (the non-admin guard otherwise skips it; live incident
        # 2026-07-11: paid key unreachable, bot on rule engine). Flag-gated:
        # ENGINE_ANALYSIS_AS_ADMIN=false restores cheap-tier-only scans.
        _as_admin = bool(getattr(CONFIG.analyzer, "engine_analysis_as_admin", True))

        # A HANG is not an exception. The try/except below has always covered
        # analyses that FAIL; it does nothing for one that never returns, and
        # asyncio.gather waits for every task. One parked analysis parks the
        # batch, the batch parks the phase, and the phase cap kills the tick —
        # production, 2026-07-29: "analyze (exceeded its 300s, x37)", thirty-
        # seven dead ticks feeding the warning-rate breaker until it tripped
        # and started rejecting real trades. Bound each analysis on its own.
        # 0 disables the cap.
        _cap = float(getattr(CONFIG, "analysis_timeout_sec", 0.0) or 0.0)
        _timed_out: list[str] = []
        # Structured twin of the display list above, so the running
        # tally never has to parse "FET/USDT (mtf)" back apart.
        _timed_out_pairs: list[tuple[str, str]] = []
        # Symbols this batch actually put to REST (armed a cooldown for). A
        # subset of _timed_out: resting can be disabled, and a timeout that
        # arms nothing is still a timeout.
        _rested_syms: list[str] = []
        # Progress, so a phase that is CANCELLED can still say what it was
        # doing. Without this the analyze phase died silently: the operator
        # saw "exceeded its 300s" and nothing about whether it had finished 4
        # symbols or 194 — and those call for opposite fixes (a few bad
        # symbols versus a universe too wide for the budget). Kept on the
        # engine because the batch's own frames are gone by the time the
        # timeout handler runs.
        # Tagged with a sequence number, because the slot is engine-level and
        # a CANCELLED batch keeps unwinding after _phase has returned. Its
        # tasks' `finally` blocks then fire while the NEXT tick has already
        # installed a fresh record — and they incremented that one. Production
        # showed the impossible result within minutes of shipping this:
        #
        #     ↳ 47/40 signals analysed before it was cancelled
        #
        # 47 of 40. An instrument that reports a number larger than its own
        # denominator is not reporting anything. A stale batch now cannot
        # write into a record it does not own.
        self._analyze_batch_seq = int(getattr(self, "_analyze_batch_seq", 0)) + 1
        _seq = self._analyze_batch_seq
        # "done" counts finished work of ANY outcome (see the finally block
        # below) — an idea, no idea, a failure, a timeout. That is the right
        # answer to "how far did the batch get" and the WRONG one to "how many
        # symbols were analysed", and once symbols can rest the two diverge:
        # a rested symbol never ran at all. "skipped_resting" is counted
        # separately so no reader has to guess which question it is answering.
        #
        # "analysed" IS COUNTED, NEVER DERIVED. `done - gave_up` looks like
        # the same number and is the `losses = len(all) - wins` shape from
        # CLAUDE.md's own table: it assumes the taxonomy is complete, and it
        # is not. `except Exception` below returns None without touching
        # `gave_up`, and `asyncio.CancelledError` is a BaseException that
        # neither handler catches -- so when the PHASE cap cancels the
        # gather, every in-flight symbol runs its `finally`, increments
        # `done`, and would be counted as an analysis it never delivered.
        # Driven: 6 attempts, 0 give-ups, 2 ideas. That is the 2026-09-16
        # incident's exact shape, which is why it is counted on the success
        # path instead.
        self._analyze_progress = {
            "of": len(signals), "done": 0, "skipped_resting": 0, "gave_up": 0,
            "analysed": 0, "errored": 0, "cancelled": 0,
            "started": time.monotonic(), "seq": _seq}
        self._stage_totals = {k: 0.0 for k in ANALYSIS_STAGES}
        # Per-symbol duration profiles: reset each batch so a resolved slow
        # episode (e.g. one 77s FIL fetch) does not persist as the reported
        # max in every subsequent cycle. Same epoch discipline as _stage_totals.
        self._stage_profiles: dict = {}
        # Per-symbol in-flight stage, read by the per-analysis timeout handler.
        # Reset per batch so a cancelled batch's leftovers cannot be read as
        # this one's — the same epoch discipline the progress record uses.
        self._stage_inflight: dict[str, str] = {}
        # Will this batch even fit? The phase cap is per-analysis; the PHASE
        # cap that actually kills the batch belongs to _phase(). For 37
        # consecutive ticks the operator saw "analyze exceeded its 300s" and
        # had to work backwards to the cause — a universe that had grown to
        # 161 symbols when the measured throughput only covered ~90 in the
        # budget. Every input to that arithmetic was already on the engine.
        # Say it up front, from the LAST batch's measured rate, so the tick
        # that is about to be truncated says so before it is.
        # Guarded like the other instruments on this path: it runs under
        # lightweight stubs, and a forecast must never be the reason a batch
        # cannot start.
        try:
            _fc = getattr(self, "_forecast_analyze_capacity", None)
            self._analyze_capacity = _fc(len(signals)) if _fc else None
        except Exception:
            self._analyze_capacity = None

        async def _one(sig):
            async with sem:
                try:
                    _coro = self._analyze_signal(
                        sig, timeframe=timeframe, lightweight=lightweight,
                        is_admin=_as_admin, background=background)
                    if _cap > 0:
                        _out = await asyncio.wait_for(_coro, timeout=_cap)
                    else:
                        _out = await _coro
                    # THE ANALYSIS RAN. Counted HERE, on the one path that
                    # can say so, rather than subtracted from `done` in the
                    # recorder -- an analysis that returned no idea still
                    # answered the question and still spent the phase time,
                    # while a cancelled or raised one did neither and is
                    # invisible from `done - gave_up`. Guarded and epoch-
                    # checked like every other instrument on this path.
                    try:
                        _p = self._analyze_progress
                        if _p is not None and _p.get("seq") == _seq:
                            _p["analysed"] = int(_p.get("analysed") or 0) + 1
                    except Exception as _sp_exc:
                        note_signal_path_error("batch.progress_analysed", _sp_exc)
                    # A COMPLETED analysis clears the strike count. Escalation
                    # is for a symbol that keeps hanging, not for one that hung
                    # once in a bad exchange minute six hours ago — without
                    # this, a healthy symbol accumulates strikes over a session
                    # and eventually rests for four hours on its first blip.
                    #
                    # Cleared on COMPLETION, never on a skip: a rested symbol
                    # returns before this line, so resting can never reset the
                    # counter that decides how long it rests.
                    try:
                        _st = getattr(self, "_analysis_rest_strikes", None)
                        if _st:
                            _st.pop(normalize_symbol(
                                str(getattr(sig, "symbol", "?"))), None)
                    except Exception as _sp_exc:
                        note_signal_path_error("batch.rest_strikes_reset", _sp_exc)
                    return _out
                except asyncio.TimeoutError:
                    # Same outcome as any other failed analysis: this signal
                    # yields no idea. Never fabricate one for a symbol we
                    # could not actually analyse.
                    #
                    # WHERE it was stuck, measured — not the batch totals
                    # (those cover COMPLETED stages only) and not inferred
                    # from the last finished stage. "FET/USDT (mtf)" is a
                    # diagnosis; "FET/USDT" alone sent the operator to the
                    # logs. Absent when unmarked — omit, never guess.
                    _sym = str(getattr(sig, "symbol", "?"))
                    _stg = ""
                    try:
                        _stg = (getattr(self, "_stage_inflight", None) or {}).get(_sym, "")
                    except Exception:
                        _stg = ""
                    _timed_out.append(f"{_sym} ({_stg})" if _stg else _sym)
                    _timed_out_pairs.append((_sym, _stg))
                    # The `finally` below counts this symbol as DONE -- it was
                    # attempted, and the batch moved on -- so "85/85 done" on a
                    # batch where four gave up at the cap is true of attempts
                    # and false of analyses. Count the give-ups beside it so
                    # the card can say both.
                    try:
                        _p = self._analyze_progress
                        if _p is not None and _p.get("seq") == _seq:
                            _p["gave_up"] = int(_p.get("gave_up") or 0) + 1
                    except Exception as _sp_exc:
                        note_signal_path_error("batch.progress_gave_up", _sp_exc)
                    # REST IT. Naming a hanging symbol is not the same as
                    # stopping it hanging again: MCD/AMD/HOOD each burned the
                    # full 90s on every sweep, 270s of a 292s analyze phase,
                    # for as long as they stayed unanalysable.
                    #
                    # ARMED HERE, NOT IN THE BATCH TAIL. `_last_analysis_timeout`
                    # is written after `await asyncio.gather(...)` returns — and
                    # in this incident it does NOT return, because the analyze
                    # phase hits its 300s cap and is cancelled first. A fix
                    # placed there is present, greppable, and never reached in
                    # the exact case it was written for.
                    #
                    # Reuses `_symbol_cooldowns`, the SAME dict and the SAME
                    # pre-analysis guard the post-SL and loss-streak cooldowns
                    # use, so a rested symbol is skipped by machinery that
                    # already works rather than by a second parallel mechanism.
                    # The key MUST be normalize_symbol(...) — the guard reads
                    # that spelling, and arming any other writes a cooldown
                    # nothing consults.
                    try:
                        from bot.core.symbol_rest import rest_seconds
                        _key = normalize_symbol(_sym)
                        _strikes = getattr(self, "_analysis_rest_strikes", None)
                        if _strikes is None:
                            _strikes = self._analysis_rest_strikes = {}
                        _n = int(_strikes.get(_key, 0)) + 1
                        # CONFIG root, NOT CONFIG.analyzer — these sit on
                        # AppConfig beside analysis_timeout_sec, which the cap
                        # above reads the same way. The first draft used
                        # CONFIG.analyzer.*, raised AttributeError, and was
                        # swallowed by the except below: the guard was present,
                        # greppable, and armed nothing. Caught by driving the
                        # batch, which no source scan could have done.
                        _rest = rest_seconds(
                            _n,
                            getattr(CONFIG, "analysis_timeout_rest_sec", 0.0),
                            getattr(CONFIG, "analysis_timeout_rest_cap_sec", 0.0))
                        # 0.0 means "do not arm" — disabled, or not a real
                        # strike. Writing monotonic()+0 would expire on the very
                        # next comparison and silently restore the old
                        # behaviour while looking like a working cooldown.
                        if _rest > 0:
                            _strikes[_key] = _n
                            _until = time.monotonic() + _rest
                            self._symbol_cooldowns[_key] = _until
                            # Provenance, so the guard can tell a rest from a
                            # post-SL or loss-streak cooldown. Same expiry, and
                            # popped together — a stale rest marker outliving
                            # its cooldown would relabel the next risk cooldown
                            # on this symbol as an analysis timeout.
                            _ru = getattr(self, "_analysis_rest_until", None)
                            if _ru is None:
                                _ru = self._analysis_rest_until = {}
                            _ru[_key] = _until
                            _rested_syms.append(_sym)
                            audit(scan_log,
                                  f"Symbol resting after analysis timeout: "
                                  f"{_sym} for {int(_rest)}s (strike {_n})",
                                  action="analysis_rest", result="ARMED")
                    except Exception as _sp_exc:
                        # Instrumentation-grade guard, same posture as the rest
                        # of this coroutine: several suites drive the batch with
                        # SimpleNamespace stubs, and resting a symbol must never
                        # be the reason an analysis batch cannot finish.
                        note_signal_path_error("batch.rest_arm", _sp_exc)
                    return None
                except asyncio.CancelledError:
                    # THE PHASE CAP KILLED THE GATHER WHILE THIS WAS RUNNING.
                    # `CancelledError` is a BaseException, so the handler
                    # below never sees it -- and the `finally` still counts
                    # this symbol as an ATTEMPT. Left uncounted it is
                    # invisible: on the 2026-09-16 incident it is the
                    # dominant bucket, and its lever is the PHASE cap, not
                    # the per-symbol one the give-up clause names.
                    #
                    # RE-RAISED, always. Swallowing it would tell asyncio the
                    # cancellation did not take, which is a hung phase rather
                    # than a cancelled one.
                    try:
                        _p = self._analyze_progress
                        if _p is not None and _p.get("seq") == _seq:
                            _p["cancelled"] = int(_p.get("cancelled") or 0) + 1
                    except Exception as _sp_exc:
                        note_signal_path_error("batch.progress_cancelled", _sp_exc)
                    raise
                except Exception as exc:
                    logger.debug("Signal analysis error for %s: %s",
                                 getattr(sig, "symbol", "?"), exc)
                    # ATTEMPTED, PRODUCED NOTHING, AND NOT A GIVE-UP. A venue
                    # error is its own fact with its own lever (the venue,
                    # not a cap), and folding it into the give-up count would
                    # send an operator to lower a timeout that was never
                    # reached.
                    try:
                        _p = self._analyze_progress
                        if _p is not None and _p.get("seq") == _seq:
                            _p["errored"] = int(_p.get("errored") or 0) + 1
                    except Exception as _sp_exc:
                        note_signal_path_error("batch.progress_errored", _sp_exc)
                    return None
                finally:
                    # Counts finished work of ANY outcome — an idea, no idea,
                    # a failure, a timeout. The question it answers is "how
                    # far did the batch get", not "how many succeeded".
                    try:
                        _p = self._analyze_progress
                        if _p is not None and _p.get("seq") == _seq:
                            _p["done"] += 1
                    except Exception as _sp_exc:
                        note_signal_path_error("batch.progress_done", _sp_exc)
                    # Clear the in-flight stage marker AFTER the timeout
                    # handler above has read it. A stale mark would attribute
                    # this batch's hang to the previous batch's stage.
                    #
                    # getattr-guarded like every other instrument on this
                    # path: five suites drive this batch with SimpleNamespace
                    # stubs, and a diagnostic must never be the reason an
                    # analysis cannot finish. (Caught by those suites — the
                    # third time this exact hazard has bitten instrumentation
                    # added here.)
                    try:
                        _sx = getattr(self, "_stage_exit", None)
                        if _sx is not None:
                            _sx(str(getattr(sig, "symbol", "?")))
                    except Exception as _sp_exc:
                        note_signal_path_error("batch.stage_exit", _sp_exc)

        if not signals:
            return []
        _results = await asyncio.gather(*[_one(s) for s in signals])
        # Measure the rate this batch actually ran at, so the next one can
        # forecast instead of guess. Guarded: the recorder is instrumentation
        # and must not require its caller to grow attributes.
        try:
            _p = self._analyze_progress or {}
            _rec_tp = getattr(self, "_record_analyze_throughput", None)
            if _rec_tp is not None and _p.get("seq") == _seq:
                # `done` is attempts, `analysed` is how many really ran,
                # and `gave_up` is the slice of the difference that a knob
                # can shorten. All three, or the rate silently means the
                # first while the card claims the second.
                _rec_tp(int(_p.get("done") or 0), len(signals),
                        time.monotonic() - float(_p.get("started") or 0.0),
                        gave_up=_p.get("gave_up"),
                        analysed=_p.get("analysed"))
        except Exception as _sp_exc:
            note_signal_path_error("batch.throughput_record", _sp_exc)
        # Where the work went. Reported on a batch that FINISHED, so the
        # healthy shape is on record too — a breakdown you only ever see
        # during an incident has nothing to be compared against.
        # Guarded like the phase recorder: instrumentation may not require
        # its caller to grow attributes, and this helper runs on a path
        # exercised with lightweight stubs.
        _rep = ""
        try:
            _fn = getattr(self, "_stage_report", None)
            if _fn is not None:
                _rep = _fn(time.monotonic() - float(
                    (self._analyze_progress or {}).get("started")
                    or time.monotonic()))
        except Exception:
            _rep = ""
        if _rep:
            audit(scan_log,
                  f"Analyze batch complete: {len(signals)} signals — {_rep}",
                  action="analyze_stages", result="OK",
                  data={"of": len(signals),
                        **{k: round(v, 1) for k, v in
                           (self._stage_totals or {}).items()}})
        if _timed_out:
            # NAMED, not silently skipped — a quiet tick hiding a hanging
            # dependency is exactly how this stayed invisible for a day. The
            # audit line lands in a log the operator cannot easily reach, so
            # keep the fact on the engine where /status and the scan-timeout
            # hint can read it too.
            self._last_analysis_timeout = {
                "skipped": len(_timed_out),
                "of": len(signals),
                "cap_s": _cap,
                "at": time.monotonic(),
                # WHICH symbols. The audit line below has carried these all
                # along, but the operator-facing record dropped them — so the
                # hint could say "1 of 70 gave up after 90s" and not name the
                # one symbol that would make the diagnosis instant. A capped
                # few, not all: the record rides /status-adjacent surfaces.
                "symbols": list(_timed_out[:5]),
            }
            # ...and fold this batch into the running distribution. The record
            # above is overwritten every batch, so it answers "what timed out
            # most recently" while the question being asked is "what keeps
            # timing out". Telling three bad symbols from capacity pressure
            # took reading /status by hand across several ticks and noticing
            # the names had rotated -- a real finding reached by a method that
            # gives the opposite answer to anyone who looks only once.
            #
            # getattr-guarded like every instrument on this path: several
            # suites drive this batch with SimpleNamespace stubs, and a
            # diagnostic must never be the reason an analysis cannot finish.
            try:
                from bot.core import analysis_timeout_tally as _att
                _t = getattr(self, "_analysis_timeout_tally", None)
                if _t is None:
                    _t = self._analysis_timeout_tally = _att.new_tally()
                _att.record(_t, _timed_out_pairs)
            except Exception as _sp_exc:
                note_signal_path_error("batch.timeout_tally", _sp_exc)
            audit(scan_log,
                  f"Analysis timed out for "
                  f"{len(_timed_out)} of {len(signals)} signals "
                  f"after {_cap:.0f}s each. The tick continues "
                  f"with the rest.",
                  action="analysis_timeout", result="SKIPPED",
                  data={"skipped": len(_timed_out), "of": len(signals),
                        "cap_s": _cap, "symbols": _timed_out[:20]})
        return _results

    async def _learning_nudge(self, idea: TradeIdea) -> None:
        """Closed-loop learning nudge (default ON).

        The orchestrator already logs every decision + outcome; here we read
        that experience back. Down-weight setups (same symbol + direction)
        that have historically LOST, slightly up-weight winners. The nudge is
        small, capped, asymmetric, additive — it never overrides the risk
        engine (every check still runs after it); it only shifts confidence,
        which can push a chronically-losing setup under the entry threshold.

        OFF THE LOOP, AND ONLY WHAT IT READS. This ran once per idea on the
        scan lane, synchronously, and asked for the whole learning context:
        a re-read of the decision file (never rotated: a row per rejected
        idea) plus patterns, model agreement and feedback it threw away. While
        it read, every analysis in flight on the lane stood still, and the
        stall was counted against the other symbols' fetch time, so the
        stage report never named it. It asks for the setup record alone now
        (`LearningOrchestrator.setup_record`), in a worker thread, and the
        store parses each line of the file once (`_AppendedRecords`).
        """
        if not CONFIG.learning.adaptive_confidence_enabled:
            return
        try:
            _regime = str(getattr(self.risk, "_current_regime", "") or "")
            # Query on symbol + direction across ALL regimes (empty regime =
            # match any): a live bot accumulates too few same-symbol+direction
            # +regime samples to be useful, and direction already carries the
            # dominant signal (e.g. longs on a symbol chronically losing).
            _n, _avg = await asyncio.to_thread(
                self.learning.setup_record,
                symbol=idea.asset, market_regime="", direction=idea.direction.value)
            if _n >= CONFIG.learning.adaptive_confidence_min_samples and _avg is not None:
                if _avg < 0:
                    _delta = -CONFIG.learning.adaptive_confidence_max_penalty
                elif _avg > 0:
                    _delta = CONFIG.learning.adaptive_confidence_max_boost
                else:
                    _delta = 0.0
                if _delta:
                    _old = idea.confidence
                    idea.confidence = round(max(0.0, min(1.0, _old + _delta)), 4)
                    audit(scan_log,
                          f"Learning nudge {idea.asset} {idea.direction.value}: "
                          f"conf {_old:.2f} -> {idea.confidence:.2f} "
                          f"(avg_past_pnl=${_avg:.2f} over {_n} setups)",
                          action="learning_confidence_nudge",
                          result="PENALIZED" if _delta < 0 else "BOOSTED",
                          data={"symbol": idea.asset, "direction": idea.direction.value,
                                "regime": _regime, "delta": _delta,
                                "avg_past_pnl": round(_avg, 4), "samples": _n,
                                "old_conf": round(_old, 4), "new_conf": idea.confidence})
        except Exception as _learn_exc:
            # Fail-open: learning must never block or crash trade evaluation.
            logger.debug("Learning nudge skipped for %s: %s", idea.asset, _learn_exc)

    async def _analyze_signal(self, signal: MarketSignal, *, timeframe: str = "1h", is_admin: bool = False, user_id=None, user_tier=None, lightweight: bool = False, background: bool = False) -> Optional[TradeIdea]:
        """Run full analysis pipeline on a single signal.

        Args:
            signal: Market signal to analyze.
            timeframe: OHLCV timeframe to fetch (e.g. "5m", "15m", "1h", "4h").
            lightweight: skip the order-flow (4 calls) and multi-timeframe (4
                calls) fetches, leaving just the 1 primary OHLCV fetch. Used by
                the INTERACTIVE force-scan so a Telegram tap returns in seconds
                even under exchange throttling. Confidence is computed from
                technicals only; the entry/SL/TP/risk math is unchanged, and the
                background loop still runs the full pipeline for auto-trading.
        """
        # ── Per-symbol cooldown after SL hit OR a loss streak (checked FIRST) ─
        # #32: short-circuit a cooling symbol BEFORE the expensive OHLCV +
        # order-flow fetch and full analysis pipeline, instead of after.
        # Shared by two arming sources (both in _on_live_position_closed): a
        # single post-SL cooldown (short, ~30 min) and a longer loss-streak
        # cooldown once the symbol has lost repeatedly (see
        # CONFIG.risk.symbol_loss_streak_*) — same dict/check either way.
        # (idea.asset == signal.symbol, so the decision is identical, just earlier.)
        symbol_key = normalize_symbol(signal.symbol)
        _sym_cd = self._symbol_cooldowns.get(symbol_key, 0)
        if _sym_cd:
            if time.monotonic() < _sym_cd:
                _remaining = int(_sym_cd - time.monotonic())
                # WHICH KIND of cooldown, because they are different facts.
                # A risk cooldown (post-SL, loss streak) is a decision about
                # the SYMBOL: we can read it and we are choosing not to trade
                # it. A rest is a decision about US: we could not read it in
                # time. Reporting the second as ordinary coverage is how a
                # symbol nobody looked at gets published as analysed-and-clear.
                _resting = False
                try:
                    _rest_until = getattr(self, "_analysis_rest_until", None) or {}
                    _resting = float(_rest_until.get(symbol_key, 0)) >= _sym_cd
                except Exception:
                    _resting = False
                audit(scan_log,
                      f"Signal skipped: {signal.symbol} on "
                      f"{'analysis rest' if _resting else 'symbol cooldown'} "
                      f"({_remaining}s remaining)",
                      action="analysis_rest_skip" if _resting else "symbol_cooldown",
                      result="SKIPPED")
                if _resting:
                    try:
                        _p = self._analyze_progress
                        if _p is not None:
                            _p["skipped_resting"] = int(
                                _p.get("skipped_resting") or 0) + 1
                    except Exception as _sp_exc:
                        note_signal_path_error("analyze_signal.progress_skipped_resting", _sp_exc)
                return None
            # Cooldown expired → clear it, and the rest provenance with it, so
            # a later risk cooldown on the same symbol is never mistaken for a
            # rest that has long since lapsed.
            self._symbol_cooldowns.pop(symbol_key, None)
            try:
                _ru = getattr(self, "_analysis_rest_until", None)
                if _ru is not None:
                    _ru.pop(symbol_key, None)
            except Exception as _sp_exc:
                note_signal_path_error("analyze_signal.rest_provenance_clear", _sp_exc)

        try:
            # Use futures exchange for non-Crypto categories (metals,
            # commodities, etc.) AND for perp-only crypto listings, whose
            # futures-form symbol ("X/USDT:USDT") has no spot market to
            # fetch from (futures-first discovery). Venue-native symbols
            # (":USDC", from the non-Bitget venue overlay) only exist on
            # the active venue — route their data there.
            category = getattr(signal, "asset_category", "Crypto") or "Crypto"
            if ":USDC" in signal.symbol:
                exchange = (await self.scanner._get_venue_data_exchange()
                            or await self.scanner._get_futures_exchange())
            elif category != "Crypto" or ":" in signal.symbol:
                exchange = await self.scanner._get_futures_exchange()
            else:
                exchange = await self.scanner._get_exchange()
            # Parallelize OHLCV fetch and order flow analysis. For crypto spot
            # symbols, map to the USDT-M perp so funding rate + open interest
            # actually resolve — this is a FUTURES bot, and without the
            # derivatives symbol both fetches raise on the spot market and the
            # funding/OI voters, cascade + squeeze detectors and OI divergences
            # were permanently neutral. Fail-open: a bad mapping just degrades
            # those components to n/a exactly as before.
            of_deriv = None
            if (category == "Crypto" and ":" not in signal.symbol
                    and signal.symbol.endswith("/USDT")):
                of_deriv = f"{signal.symbol}:USDT"
            # SAME TTL RULE AS ITS OWN MTF TWIN. This defaulted to ttl=120
            # while `1h/200` — the identical timeframe, four lines down — got
            # `_mtf_ttl("1h")` = 900s. With the analyze phase at ~220s the
            # sweep re-reaches a symbol roughly every 280s, so 120s missed
            # EVERY pass on the highest-volume key in the cache: 200 fetches a
            # sweep that the cache was sized to hold and never got to serve.
            # The closed-bar argument is identical — `_cached_ohlcv` drops
            # the forming bar before it stores, exactly like the MTF legs.
            ohlcv_task = self._cached_ohlcv(exchange, signal.symbol, timeframe,
                                            limit=100, ttl=_mtf_ttl(timeframe))
            if lightweight:
                # Interactive fast path: only the primary OHLCV; skip the 4
                # order-flow fetches (funding/OI/book/trades) — and the two
                # context fetches below, for the same latency reason.
                _t0 = time.monotonic()
                _stage_enter_guarded(self, signal.symbol, "fetch")
                results = list(await asyncio.gather(ohlcv_task, return_exceptions=True))
                _fetch_dt = time.monotonic() - _t0
                self._stage_add("fetch", _fetch_dt)
                _stage_profile_record(self, "fetch", signal.symbol, _fetch_dt)
                results.append(None)
            else:
                of_task = self.order_flow.analyze(exchange, signal.symbol,
                                                  derivatives_symbol=of_deriv)
                # Basis + valuation CONTEXT, in the SAME gather so they add no
                # serial latency — the stage is bounded by its slowest call,
                # and these two sit behind 60s/5min TTL caches so most passes
                # never touch the network at all. Appended LAST so results[0]
                # and results[1] keep meaning ohlcv and order flow.
                _ctx_tasks = [
                    self.basis.get_basis(signal.symbol),
                    self.market_cap.get_market_cap(signal.symbol),
                ]
                _t0 = time.monotonic()
                _stage_enter_guarded(self, signal.symbol, "fetch")
                results = list(await asyncio.gather(
                    ohlcv_task, of_task, *_ctx_tasks, return_exceptions=True))
                _fetch_dt = time.monotonic() - _t0
                self._stage_add("fetch", _fetch_dt)
                _stage_profile_record(self, "fetch", signal.symbol, _fetch_dt)
            # `gather(return_exceptions=True)` hands back a BaseException, and
            # `isinstance(..., Exception)` does not cover one — a leg cancelled
            # on its own answers `asyncio.CancelledError`, which is a
            # BaseException, so it was ASSIGNED to `ohlcv` and carried into the
            # analysis as an exception OBJECT rather than reported as a failed
            # fetch. `_ctx` three lines down already reads `BaseException`;
            # these two decide the analysis and did not. That is the same
            # vocabulary gap the analyze batch records about its own `finally`.
            #
            # Bound to NAMES rather than re-indexed, so the narrowing the check
            # performs is available below. Nothing complained before because
            # the `_drop_forming_candle` reassignment that used to sit under
            # this block laundered the type through an untyped return; removing
            # it (hygiene moved into `_cached_ohlcv`) is what surfaced this.
            _r_ohlcv, _r_of = results[0], results[1]
            of_signal = None if isinstance(_r_of, BaseException) else _r_of
            # Context is best-effort by construction: an exception here is left
            # as None and the analyzer omits the block. It decides nothing, so
            # failing it open costs an observation and never a trade.
            _extra = results[2:]

            def _ctx(idx: int):
                if len(_extra) <= idx or isinstance(_extra[idx], BaseException):
                    return None
                return _extra[idx]

            basis_ctx = _ctx(0)
            mcap_ctx = _ctx(1)

            # Per-CALL attribution for the fetch stage. `_stage_add("fetch")`
            # records ONE duration for five concurrent venue calls, so a
            # symbol at 74s named nothing about WHICH call was slow — and an
            # order book, a trade window, a funding rate and an open-interest
            # read need entirely different fixes. Production, 2026-08-01: the
            # recurring max was correctly traced to a symbol and then stalled
            # there, because the profile could not say more.
            #
            # Recorded as pseudo-stages so the existing per-symbol shape
            # analysis applies unchanged: fetch:book, fetch:trades,
            # fetch:funding, fetch:oi.
            try:
                for _cn, _cv in (getattr(of_signal, "call_seconds", None) or {}).items():
                    _stage_profile_record(self, f"fetch:{_cn}", signal.symbol, _cv)
            except Exception as _sp_exc:
                note_signal_path_error("analyze_signal.fetch_attribution", _sp_exc)

            # Seed the exchange-flow cache with the funding rate this pass just
            # fetched — funding_rate_provider (the macro LIQUIDATION_RISK
            # check) reads that cache, and nothing else fills it. Fail-open.
            if of_signal is not None and not isinstance(of_signal, BaseException) \
                    and getattr(of_signal, "funding_rate", None) is not None:
                try:
                    self.exchange_flow.seed_funding_rate(signal.symbol, of_signal.funding_rate)
                except Exception as _sp_exc:
                    note_signal_path_error("analyze_signal.funding_seed", _sp_exc)

            # #17: shadow-record the live order-flow snapshot so the backtest can
            # replay the same microstructure path (gated OF_RECORD_SNAPSHOTS, now
            # default ON). Write-only, best-effort, fail-open — never breaks the
            # scan path. Set OF_RECORD_SNAPSHOTS=0 to disable.
            if of_signal is not None and not isinstance(of_signal, BaseException) and \
                    os.getenv("OF_RECORD_SNAPSHOTS", "1").strip().lower() in ("1", "true", "yes", "on"):
                try:
                    from bot.backtest.recorded_order_flow import record_snapshot
                    record_snapshot(
                        _of_snapshot_path(),
                        of_signal,
                    )
                except Exception as _sp_exc:
                    note_signal_path_error("analyze_signal.order_flow_snapshot_record", _sp_exc)
            if isinstance(_r_ohlcv, BaseException):
                audit(
                    system_log,
                    f"OHLCV fetch failed: {type(_r_ohlcv).__name__}: {_r_ohlcv}",
                    action="fetch_candles",
                    result="ERROR",
                )
                return None
            # BOUND WHERE IT IS KNOWN GOOD. It used to be assigned above with
            # `None` for the failure case and then read forty lines further
            # down, so every reader carried an absence this branch has already
            # returned on. Nothing between the gather and here reads it.
            ohlcv = _r_ohlcv
            if isinstance(_r_of, BaseException):
                audit(system_log,
                      f"Order flow analysis failed: {type(_r_of).__name__}: {_r_of}",
                      action="order_flow", result="ERROR")
        except Exception as exc:
            audit(
                system_log,
                f"OHLCV fetch failed: {exc}",
                action="fetch_candles",
                result="ERROR",
            )
            return None

        # Repaint fix (gated): all TA here uses CLOSED bars only, because
        # `_cached_ohlcv` dropped the still-forming last candle before storing.
        # Entry pricing is unaffected — the analyzer prices off the live ticker
        # (signal.price), not the last candle.

        # Timeframe-matched Elliott (gated, default off): fetch the extra
        # timeframes whose wave degree the analyzer may need for scalp/swing/etc,
        # so it can read the wave structure appropriate to the setup. Cached and
        # fail-open — a fetch failure just omits that timeframe (analyzer no-ops).
        mtf_candles = None
        if not lightweight and (CONFIG.analyzer.elliott_mtf_enabled or CONFIG.analyzer.mtf_confluence_enabled):
            mtf_candles = {}
            # PARALLEL, not sequential. These four fetches are independent —
            # four timeframes of the same symbol — and awaiting them one after
            # another put four socket timeouts END TO END inside a single
            # analysis. With the data client's per-request cap that was the
            # longest serial stretch in the whole pipeline by a wide margin,
            # and it sat under a 300s phase cap. The order-flow fetches beside
            # it were already gathered; this now matches them.
            _tf_specs = (("15m", 200), ("1h", 200), ("4h", 200), ("1d", 200))
            # ttl=180 caches SUCCESSES; a failure caches nothing, so a symbol
            # whose extra timeframes this venue will not serve failed all four
            # and was asked again on the very next tick — every tick, each
            # attempt costing up to the per-call timeout, and fail-open so it
            # never surfaced as an error. That is the mtf stall: mtf overtook
            # fetch (~59-64% vs ~36-41%) with 22-27 signals skipped per cycle.
            #
            # Remember the failures too. Suppression needs CONSECUTIVE
            # failures (a blip cannot latch it), expires on its own, and
            # clears on any success — the cost of a needless fetch is
            # latency, the cost of a wrongly-skipped timeframe is a worse
            # decision on real money.
            _tf_specs = _mtf_filter_specs(self, signal.symbol, _tf_specs)
            _t0 = time.monotonic()
            _stage_enter_guarded(self, signal.symbol, "mtf")
            _tf_results = await asyncio.gather(
                *[self._cached_ohlcv(exchange, signal.symbol, _tf, limit=_lim,
                                     ttl=_mtf_ttl(_tf))
                  for _tf, _lim in _tf_specs],
                return_exceptions=True)
            _mtf_dt = time.monotonic() - _t0
            self._stage_add("mtf", _mtf_dt)
            _stage_profile_record(self, "mtf", signal.symbol, _mtf_dt)
            for (_tf, _lim), _c in zip(_tf_specs, _tf_results):
                # Fail-open per timeframe, exactly as the sequential loop did:
                # one bad timeframe degrades that leg to absent, never the rest.
                if isinstance(_c, BaseException):
                    system_log.debug("Elliott MTF fetch %s failed: %s", _tf, _c)
                    _mtf_note(self, signal.symbol, _tf, ok=False)
                    continue
                if _c:
                    mtf_candles[_tf] = _c
                    _mtf_note(self, signal.symbol, _tf, ok=True)
                else:
                    # An EMPTY result is not an exception, but it is also not
                    # data. A venue that answers "no candles" instantly is
                    # cheap to re-ask; one that answers it after a timeout is
                    # the exact case this exists for. Counted either way —
                    # the pair still produced nothing usable.
                    _mtf_note(self, signal.symbol, _tf, ok=False)

        _t0 = time.monotonic()
        _stage_enter_guarded(self, signal.symbol, "analyze")
        idea = await self.analyzer.analyze(signal, ohlcv, order_flow=of_signal, is_admin=is_admin, user_id=user_id, user_tier=user_tier, mtf_candles=mtf_candles, timeframe=timeframe, background=background, basis=basis_ctx, market_cap=mcap_ctx)
        _an_dt = time.monotonic() - _t0
        self._stage_add("analyze", _an_dt)
        _stage_profile_record(self, "analyze", signal.symbol, _an_dt)
        if idea is None:
            audit(scan_log, f"Analysis produced no idea for {signal.symbol}",
                  action="analyze_signal", result="NO_IDEA",
                  data={"symbol": signal.symbol, "timeframe": timeframe})
            return None
        if lightweight:
            # Read on the idea, where every door that later sweeps the
            # pending book can see it: this argument dies with this call.
            idea.analysis_depth = ANALYSIS_LIGHTWEIGHT

        # Log trade idea generation
        audit(scan_log, f"Trade idea generated: {idea.direction.value} {idea.asset}",
              action="trade_idea", result="GENERATED",
              data={
                  "id": idea.id,
                  "asset": idea.asset,
                  "direction": idea.direction.value,
                  "confidence": round(idea.confidence, 3),
                  "entry": idea.entry_price,
                  "sl": idea.stop_loss,
                  "tp": idea.take_profit,
                  "rr": round(idea.risk_reward_ratio, 2),
                  "timeframe": timeframe,
              })

        await self._learning_nudge(idea)

        # Compute ATR from candles for the volatility guard (check #16)
        atr_value = None
        if len(ohlcv) >= 15:
            true_ranges = []
            for j in range(1, min(15, len(ohlcv))):
                h = float(ohlcv[-j][2])
                l = float(ohlcv[-j][3])
                pc = float(ohlcv[-j - 1][4])
                tr = max(h - l, abs(h - pc), abs(l - pc))
                true_ranges.append(tr)
            atr_value = sum(true_ranges) / len(true_ranges)

        # Smart scan: track ATR for interval adjustment
        if atr_value is not None and signal.price > 0:
            self._recent_atr_values[signal.symbol] = atr_value / signal.price

        # Feed the black-swan detector. This is the one place in the scan path
        # that already holds all four inputs it needs — symbol, last price,
        # period volume (ohlcv column 5) and ATR — so feeding it anywhere else
        # would mean recomputing them.
        #
        # Fail-open and silent: the detector only OBSERVES (nothing acts on
        # halt_recommended), so an exception here must never cost a trade
        # decision. It is `debug`, not `warning`, because a symbol with too
        # little history is the normal case, not a fault.
        try:
            _bs_vol = float(ohlcv[-1][5]) if ohlcv and len(ohlcv[-1]) > 5 else 0.0
            _bs_new = self.black_swan.update(signal.symbol, price=float(signal.price),
                                             volume=_bs_vol, atr=float(atr_value or 0.0))
            self._swarm_report_anomalies(_bs_new)
        except Exception as _bs_exc:
            logger.debug("black swan update skipped for %s: %s", signal.symbol, _bs_exc)

        # (Signal-stack audit: the old "strategy router" call here computed a
        # 4-profile selection per signal, fed it an absolute-price ATR where
        # ADX was expected, and then DISCARDED the result — dead weight with
        # misleading inputs. Strategy behavior is owned by the analyzer's
        # strategy_type classification + CONFIG.strategy_types.)

        # ── Smart pyramid / duplicate symbol guard ─────────────────
        _same = self._same_symbol_verdict(idea, symbol_key)
        if _same == "skip":
            self._why_not_dropped(idea, "held")
            return None
        # Store pyramid flag for confirm_trade to apply half-size + SL-to-breakeven
        if _same == "pyramid":
            self._pending_pyramid[idea.id] = True

        # Risk gate — pass ATR so all risk-engine checks run
        # LIVE FIX: pass actual exchange equity so sizing is based on real capital
        # Through live_balance_cached(): a cache whose timestamp stopped
        # advancing hours ago is not the current equity, and evaluate()
        # already REFUSES a live entry it cannot size ("LIVE_EQUITY: unreadable").
        _bal_now = (self.live_balance_cached() or {}) if CONFIG.is_live() else {}
        live_eq = _bal_now.get("total") if CONFIG.is_live() else None
        # The venue's unrealized PnL off the SAME payload, or None: the
        # drawdown trip reason attributes a drop to open positions with it.
        live_unreal = _bal_now.get("unrealized_pnl") if CONFIG.is_live() else None
        # Pass the execution cap so risk evaluates the actual executed size.
        # It is the EXECUTOR's bound rather than a flat constant: with the
        # balance-relative feature off, or with no available margin on the
        # cached payload, it is byte-identical to MICRO_MAX_POSITION_USD.
        exec_cap = None
        if CONFIG.is_live():
            exec_cap = _live_executor_mod.size_bounds_for(
                size_bounds.available_from_balance(_bal_now)).per_trade_usd
        # LIVE FIX: pass live open position count so risk check #5 is accurate
        # CRITICAL: count BOTH filled positions AND pending limit orders.
        # Pending limit orders can fill at any time, so they must count
        # toward the max_open_positions limit. Otherwise auto-confirm can
        # place 20+ limit orders that all fill simultaneously.
        live_open = None
        if CONFIG.is_live():
            try:
                exchange_count = await get_exchange_position_count(self)
                # Add pending (unfilled) limit orders — they occupy margin and
                # will become positions when filled
                pending_count = sum(
                    1 for p in self.live_executor.open_positions
                    if p.status == "pending_fill"
                )
                live_open = exchange_count + pending_count
            except Exception:
                # Fallback: use local state (includes both open + pending_fill)
                live_open = len(self.live_executor.open_positions)
        # N-03 FIX: removed _transition(RISK_CHECK) — runs in parallel, parent manages state
        # Wire order flow signal to risk engine so check #23 (bid dominance) runs
        if of_signal is not None:
            self.risk.set_order_flow_signal(of_signal)
        # Regime-aware sizing (gated): set the analyzer's regime for this symbol
        # so the per-regime multiplier applies. No-op when REGIME_SIZING_ENABLED off.
        self._apply_regime_to(self.risk, idea.asset)
        # The live book this idea would join: the correlation caps, the two
        # exposure caps and correlation sizing read it (the paper tracker
        # holds nothing a live fill wrote).
        live_book = (_live_executor_mod.held_rows(self.live_executor.open_positions)
                     if CONFIG.is_live() else None)
        risk_check = self.risk.evaluate(idea, atr=atr_value, live_equity=live_eq, max_position_usd=exec_cap, live_open_count=live_open, live_mode=CONFIG.is_live(), live_book=live_book, live_account=_executor_account(self.live_executor) if CONFIG.is_live() else "", live_unrealized_pnl=live_unreal, live_equity_source=(_bal_now.get("equity_source") if CONFIG.is_live() else None))

        # Log risk evaluation to scan log
        _eq_fields: dict[str, str] = {}
        try:
            from bot.core.equity_bucket import trade_fields as _eq_trade_fields
            _eq_fields = _eq_trade_fields(idea.asset)
        except Exception:
            _eq_fields = {}
        audit(scan_log, f"Risk evaluation: {risk_check.verdict.value} for {idea.asset}",
              action="risk_evaluation", result=risk_check.verdict.value,
              data={
                  "asset": idea.asset,
                  "direction": idea.direction.value,
                  "checks_passed": risk_check.checks_passed,
                  "checks_failed": risk_check.checks_failed,
                  "reason": risk_check.reason,
                  "position_size_usd": round(risk_check.position_size_usd, 2),
                  "atr_pct": round((atr_value / idea.entry_price) * 100, 2) if atr_value and idea.entry_price else None,
                  **_eq_fields,
              })

        # Cross-asset confidence adjustment
        try:
            ca_conf_adj, ca_size_mult = self.cross_asset.get_symbol_adjustment(
                signal.symbol, idea.direction.value)
            if ca_conf_adj != 0:
                # Store for risk engine
                pass
        except Exception as _sp_exc:
            note_signal_path_error("analyze_signal.cross_asset_adjustment", _sp_exc)

        # Check #17: liquidity guard from order flow (fail-open if no data)
        if of_signal is not None:
            liq_size = risk_check.position_size_usd if risk_check else 0.0
            liq_reason = self.order_flow.liquidity_guard(
                of_signal,
                position_size_usd=liq_size,
                symbol=signal.symbol,
            )
            if liq_reason:
                audit(trade_log, f"Trade REJECTED by liquidity guard: {liq_reason}",
                      action="liquidity_guard", result="REJECTED")
                audit(scan_log, f"Liquidity guard rejected {idea.asset}: {liq_reason}",
                      action="liquidity_guard", result="REJECTED",
                      data={
                          "asset": idea.asset,
                          "bid_depth": round(of_signal.bid_depth_usd, 0) if of_signal.bid_depth_usd else 0,
                          "ask_depth": round(of_signal.ask_depth_usd, 0) if of_signal.ask_depth_usd else 0,
                          "spread_bps": round(of_signal.spread_bps, 1) if of_signal.spread_bps else 0,
                          "position_size": round(liq_size, 2),
                      })
                # Shadow-price Check #17 (tuning audit): this return sits
                # BEFORE the risk-rejection shadow-book branch, so the only
                # hard book/depth/spread gate was exempt from the
                # counterfactual ledger built to price gates. Recording-only,
                # fail-open — /shadow now answers whether the guard eats edge.
                try:
                    if getattr(CONFIG, "shadow_book_enabled", False):
                        from bot.core.shadow_book import SCOPE_PRE_RISK, SHADOW_BOOK
                        _lq_regime = ""
                        try:
                            _lq_r = getattr(self.analyzer, "_current_regimes",
                                            {}).get(idea.asset)
                            _lq_regime = getattr(_lq_r, "value", "") or ""
                        except Exception:
                            _lq_regime = ""
                        # `liq_reason` ALREADY opens "LIQUIDITY: " — every
                        # return in order_flow._liquidity_reason does
                        # (:1083, :1101, :1113). Prefixing it again produced
                        # "LIQUIDITY: LIQUIDITY: spread ..." as the shadow
                        # book's gate key, which the nightly audit then
                        # printed verbatim. gate_category() collapses it on
                        # read, but the doubled string still reaches `gates`
                        # and `reason`, and a canonicaliser that silently
                        # absorbs a malformed input is how it survives.
                        # PRE_RISK, and the word is load-bearing: this
                        # return is ABOVE the risk-rejection branch, so the
                        # ~23 in-engine checks have not run. The one-entry
                        # gate list here means "nothing else had been
                        # checked", not "nothing else would have failed" —
                        # `shadow_book.cause_state` keeps those apart so the
                        # scoreboard cannot claim this gate alone was what
                        # kept the trade off the book.
                        SHADOW_BOOK.record_rejection(
                            idea, [liq_reason], liq_reason,
                            ref_price=float(getattr(signal, "price", 0) or 0),
                            regime=_lq_regime, scope=SCOPE_PRE_RISK)
                except Exception as _lq_exc:
                    system_log.debug("shadow book liquidity record skipped: %s", _lq_exc)
                # The stage only: the guard's sentence carries this idea's
                # size on the operator's book.
                self._why_not_dropped(idea, "liquidity")
                return None

        if risk_check.verdict == RiskVerdict.REJECTED:
            # Store rejection for /whynot command
            # The one normaliser: a perp's `HYPE/USDT:USDT` used to key as
            # `HYPE:USDT` here while `whynot` looked up `HYPE`, so no rejection
            # of a perpetual was ever found by name.
            symbol_key = normalize_symbol(idea.asset)
            # The checks' names and not their figures, which are the
            # operator's account (a drawdown, an exposure, a daily loss).
            self._why_not_dropped(idea, "risk", ", ".join(
                str(c).split(":", 1)[0].strip() for c in risk_check.checks_failed or []))
            self._remember_rejection(symbol_key, {
                "symbol": idea.asset,
                "direction": idea.direction.value,
                "confidence": idea.confidence,
                "entry_price": idea.entry_price,
                "stop_loss": idea.stop_loss,
                "take_profit": idea.take_profit,
                "checks_passed": risk_check.checks_passed,
                "checks_failed": risk_check.checks_failed,
                "reason": risk_check.reason,
                "timestamp": datetime.now(UTC).isoformat(),
            })
            audit(
                trade_log,
                f"Trade REJECTED by risk: {risk_check.reason}",
                action="risk_gate",
                result="REJECTED",
            )
            # Learning: log rejected trade decision
            decision = self.learning.log_decision(
                symbol=signal.symbol,
                direction=idea.direction.value,
                confidence=idea.confidence,
                # #35: persist the calibrator's apply-target so it trains on the
                # same field (falls back to confidence when unset).
                blended_confidence_raw=getattr(idea, "blended_confidence_raw", None) or 0.0,
                confidence_basis=confidence_basis(idea),
                confluence_score=idea.confluence_score,
                # evaluated against the live book when the bot is live
                mode=decision_mode(self.live_executor, live=CONFIG.is_live()),
                entry_price=idea.entry_price,
                stop_loss=idea.stop_loss,
                take_profit=idea.take_profit,
                risk_reward=idea.risk_reward_ratio,
                position_size_usd=risk_check.position_size_usd,
                risk_engine_result="REJECTED",
                checks_passed=risk_check.checks_passed,
                checks_failed=risk_check.checks_failed,
                rejected_reason=risk_check.reason,
                decision="TRADE_REJECTED_FAIL_CLOSED",
                confluence_votes=getattr(idea, "_confluence_votes", []),
            )
            self.learning.review_rejection(decision)
            # Counterfactual shadow book (recording-only): the rejected idea
            # becomes a paper trade so this gate's decision gets a measured
            # outcome instead of a theoretical one. Fail-open, never trades.
            try:
                if getattr(CONFIG, "shadow_book_enabled", False):
                    from bot.core.shadow_book import SCOPE_ALL_CHECKS, SHADOW_BOOK
                    _sb_regime = ""
                    try:
                        _sb_r = getattr(self.analyzer, "_current_regimes",
                                        {}).get(idea.asset)
                        _sb_regime = getattr(_sb_r, "value", "") or ""
                    except Exception:
                        _sb_regime = ""
                    # ALL_CHECKS: `evaluate` fails no check early — its
                    # verdict is `APPROVED if len(failed) == 0` — so
                    # `checks_failed` is every gate that refused this idea,
                    # and a one-entry list here really is a sole cause.
                    SHADOW_BOOK.record_rejection(
                        idea, risk_check.checks_failed, risk_check.reason,
                        ref_price=float(getattr(signal, "price", 0) or 0),
                        regime=_sb_regime, scope=SCOPE_ALL_CHECKS)
            except Exception as _sb_exc:
                system_log.debug("shadow book record skipped: %s", _sb_exc)
            return None

        # N-03 FIX: removed _transition(CONFIRMING) — runs in parallel, parent manages state
        audit(
            trade_log,
            f"Trade idea awaiting human confirmation: {idea.id}",
            action="confirmation_gate",
            result="PENDING",
        )
        # H1: store ATR alongside idea for re-check in confirm_trade
        self._pending_atr[idea.id] = atr_value

        # Entry-timing (auto path): pre-compute the sub-degree confirmation on the
        # idea's own candles so the auto-confirm loop can DEFER an unconfirmed
        # autonomous entry (scoped to ENTRY_TIMING_REGIMES; fail-open on any error).
        try:
            from bot.core.entry_timing import auto_entry_allowed
            _reg = self.analyzer._current_regimes.get(idea.asset)
            _regime = getattr(_reg, "value", "") or ""
            _o = [float(r[1]) for r in ohlcv]
            _h = [float(r[2]) for r in ohlcv]
            _l = [float(r[3]) for r in ohlcv]
            _c = [float(r[4]) for r in ohlcv]
            _dir = getattr(idea.direction, "value", "") or str(idea.direction)
            self._pending_timing[idea.id] = auto_entry_allowed(_regime, _dir, _o, _h, _l, _c)
        except Exception:
            self._pending_timing[idea.id] = (True, "fail-safe")
        if len(self._pending_timing) > 500:  # backstop; ids are unique per idea
            self._pending_timing.clear()
        # The turn itself, in every regime, for the card a person taps from.
        self._record_turn(idea, ohlcv, timeframe)

        # MTF entry refinement: zoom into 15m for better entry within zone
        _t0 = time.monotonic()
        _stage_enter_guarded(self, signal.symbol, "refine")
        idea = await self._refine_entry_mtf(idea, exchange)
        self._stage_add("refine", time.monotonic() - _t0)

        return idea

    def _record_turn(self, idea: TradeIdea, ohlcv, timeframe: str) -> None:
        """Record whether the sub-degree turn is confirmed for ``idea`` on the
        candles it was analysed on: ``_pending_turn[idea.id] = (state, reason,
        timeframe)``, `entry_timing.turn_reading`'s three values.

        The autonomous gate (`_pending_timing`) asks the same check only in
        ENTRY_TIMING_REGIMES and fails open. This is not a gate: it is read by
        the cards a person taps from (`bot/formatters/timing_line.py`), in
        every regime, and "not read" is its own state there. Never raises.
        """
        from bot.core.entry_timing import TURN_UNREAD, turn_reading
        try:
            state, why = turn_reading(
                getattr(idea.direction, "value", "") or str(idea.direction),
                [float(r[2]) for r in ohlcv], [float(r[3]) for r in ohlcv],
                [float(r[4]) for r in ohlcv], opens=[float(r[1]) for r in ohlcv])
            self._pending_turn[idea.id] = (state, why, timeframe)
        except Exception:
            self._pending_turn[idea.id] = (TURN_UNREAD, "confirmation check error", timeframe)
        if len(self._pending_turn) > 500:  # the same backstop as the gate's
            self._pending_turn.clear()

    @staticmethod
    def _human_confirmed(user_id: str) -> bool:
        """RC-AUD-025: True only when the confirmation came from a real human.

        Auto-confirm passes ``user_id="auto"`` and some unattended paths pass
        ``""`` — neither represents a deliberate human button press, so the
        "user already confirmed, proceed anyway" rationale must NOT apply to
        them. A real human confirmation carries a non-empty, non-"auto" id.
        """
        return user_id not in ("", "auto")

    @staticmethod
    def _live_execution_vetoed_by_simulation() -> bool:
        """RC-AUD-018: hard veto on live execution when SIMULATION_MODE is True.

        ``CONFIG.simulation_mode`` is an independent, fail-closed kill switch:
        if it is set, the engine must NEVER place a real order, regardless of
        any runtime flag (e.g. ``RUNTIME.live_mode``) that might otherwise arm
        live mode. Returns True when live execution must be vetoed.
        """
        return bool(CONFIG.simulation_mode)

    async def _simulate_paper_fill(
        self, idea, recheck, user_id: str, trade_id: str,
        market_price: Optional[float] = None,
    ) -> str:
        """Open a SIMULATED position in the user's paper portfolio. Pure in-memory
        (no exchange interaction whatsoever) — the per-user sim opt-in path. The
        position is then monitored for SL/TP by the existing paper loop
        (``check_stops_all``). Never calls ``live_executor``.

        Entered as live enters (`bot/core/paper_limits.py`): a limit on its own
        side of ``market_price`` RESTS on the book and the paper monitor fills,
        expires or drift-cancels it on live's rules; a market order, or a
        limit at or through the market, fills now at the market (a limit no
        worse than its price). With no ``market_price``, the idea's entry, now.
        """
        _practice = self._self_admitted_practice(user_id)
        try:
            portfolio = self.user_portfolios.get(user_id)
        except Exception as exc:
            if _practice:
                self._drop_pending_idea(trade_id)
                self._transition(AgentState.IDLE, f"practice book unread {trade_id}")
                return practice_book_refusal(exc)
            raise
        if portfolio is None:
            if _practice:
                self._drop_pending_idea(trade_id)
                self._transition(AgentState.IDLE, f"practice book absent {trade_id}")
                return practice_book_refusal(None)
            self._drop_pending_idea(trade_id)
            self._transition(AgentState.IDLE, f"paper fill error {trade_id}")
            return "⚠️ [PAPER] Simulated fill failed: practice book absent"
        # The practice book's own post-loss wait, read off ITS ledger rather
        # than off the risk engine that ran the recheck: that engine gates
        # live entries, and a practice loss must never arm it. The idea stays
        # pending, as it does behind every other refusal that is about timing.
        from bot.core.testnet_book import cooldown_for, log_cooldown_decision
        # The trial's wait is this entry's symbol. The engine's scan pause
        # stays on the configured seconds, so one treatment loss does not
        # stop the control arm.
        _cd = cooldown_for(getattr(idea, "asset", None),
                           CONFIG.risk.cooldown_after_loss_seconds)
        log_cooldown_decision(_cd, where="practice_entry")
        _wait = practice_cooldown_reason(
            portfolio.trade_history, datetime.now(UTC), _cd.seconds)
        if _wait:
            return f"\u23f8 [PAPER] {_wait}"
        size_usd = self._high_conviction_margin(idea, recheck.position_size_usd, user_id,
                                                check=recheck)
        note_size_step(idea, "high-conviction target", size_usd,
                       before=recheck.position_size_usd)
        # The SIZED standard: a paper book is held at the leverage its margin
        # was sized at, so its margin is the figure every cap on it measures
        # and its notional the one a live order of the same size carries.
        # This read `default_leverage` raw, which ignored the /leverage
        # override and, with the venue standard at 10x, would have placed
        # twice the notional the risk gate sized.
        try:
            from bot.config import RUNTIME as _RT_lev
            _lev_override = _RT_lev.leverage_override
        except Exception:
            _lev_override = None
        leverage = order_standards(CONFIG.exchange, _lev_override).sized
        # The paper fill runs at the leverage the risk gate capped this idea
        # to (the quality ladder's rung, or a margin-risk reduction), read off
        # the same attribute the live set path reads. Reduce-only and a no-op
        # for an idea carrying no cap -- which every idea was before the
        # ladder, so the paper book is byte-identical with the flag off. A
        # card saying "leverage x0.80" beside "@ 5x" would be two answers.
        leverage = apply_margin_risk_cap(leverage, idea)
        from bot.core.live_executor import RESTING_ANSWER, limit_expiry_seconds
        from bot.core.paper_limits import (
            mark_fill_model_start,
            paper_entry_price,
            paper_limit_horizon,
            paper_limit_rests,
        )
        try:
            mark_fill_model_start()
        except OSError as exc:
            logger.warning("Paper fill-model record not written: %s", type(exc).__name__)
        from bot.core.limit_entry import placement_price
        _placed = placement_price(market_price)
        _rests = _placed is not None and paper_limit_rests(idea, _placed)
        _horizon = paper_limit_horizon(
            idea, wall_clock=limit_expiry_seconds(typed=getattr(idea, "source", None) == "manual"))
        try:
            if _rests and _placed is not None:
                portfolio.rest_limit(
                    idea, size_usd, leverage=leverage,
                    fill_label=PRACTICE_FILL if _practice else "",
                    placed_market=_placed,
                    expires_in_seconds=_horizon,
                    chase_allowed=not levels_as_shown(idea))
                trade = None
            else:
                _fill_px = paper_entry_price(idea, market_price)
                if _fill_px != idea.entry_price:
                    idea = idea.model_copy(update={"entry_price": _fill_px})
                trade = portfolio.open_position(
                    idea, size_usd, leverage=leverage,
                    fill_label=PRACTICE_FILL if _practice else "")
        except Exception as exc:
            self._drop_pending_idea(trade_id)
            self._transition(AgentState.IDLE, f"paper fill error {trade_id}")
            if _practice and not isinstance(exc, ValueError):
                return practice_book_refusal(exc)
            return f"⚠️ [PAPER] Simulated fill failed: {str(exc)[:160]}"

        self._drop_pending_idea(trade_id)
        # Log a DECISION row for this paper fill (gated, default OFF) so the
        # confidence-calibration / voter-weight learners can JOIN it to the paper
        # outcome (recorded later by the paper loop) via paper_trade_id and train
        # on paper history. Uses trade.trade_id (== idea.id), the SAME key the
        # outcome row carries. Fail-open. Tagged source="paper_decision" so paper-
        # sourced training data stays auditable/distinguishable from live.
        try:
            # A PRACTICE row does not train, even when paper calibration is on.
            if (not _practice) and CONFIG.learning.learn_calibration_from_paper_enabled:
                self.learning.log_decision(
                    symbol=idea.asset,
                    direction=idea.direction.value,
                    confidence=idea.confidence,
                    blended_confidence_raw=getattr(idea, "blended_confidence_raw", None) or 0.0,
                    confidence_basis=confidence_basis(idea),
                    confluence_score=idea.confluence_score,
                    mode="paper",
                    entry_price=idea.entry_price,
                    stop_loss=idea.stop_loss,
                    take_profit=idea.take_profit,
                    risk_reward=idea.risk_reward_ratio,
                    position_size_usd=size_usd,
                    risk_engine_result="APPROVED",
                    checks_passed=getattr(recheck, "checks_passed", []),
                    checks_failed=[],
                    decision="TRADE_ACCEPTED_PAPER",
                    paper_trade_id=trade.trade_id if trade is not None else idea.id,
                    confluence_votes=getattr(idea, "_confluence_votes", []),
                    source="paper_decision",
                )
        except Exception as _pd_exc:
            logger.debug("Paper decision-log skipped: %s", _pd_exc)
        if trade is None:
            # Resting: `rest_limit` audited it. The card says what live's
            # limit would do, because that is now what this one does, and
            # carries live's resting words, so the door says "resting" and
            # not "executed" (`left_resting`).
            self._transition(AgentState.IDLE, f"paper limit resting {trade_id}")
            _hours = _horizon / 3600
            return (
                f"📝 <b>[PAPER]</b> {idea.direction.value} <b>{idea.asset}</b> "
                f"limit rests at <code>${idea.entry_price:,.4f}</code>\n"
                f"SL <code>${idea.stop_loss:,.4f}</code> | "
                f"TP <code>${idea.take_profit:,.4f}</code>  •  "
                f"Size <code>${size_usd:,.2f}</code> @ {leverage}x\n"
                f"Status: {RESTING_ANSWER}\n"
                f"<i>It fills only if the price comes back to it, and is cancelled "
                f"after {_hours:g}h or once the market moves "
                f"{CONFIG.limit_orders.price_drift_cancel_pct:g}% away, as a live limit is. "
                f"{'PRACTICE — not the engine record. ' if _practice else ''}"
                f"practice mode — no real order placed</i>\n"
                f"Trade ID: <code>{idea.id}</code>"
            )
        audit(trade_log,
              f"PAPER fill: {idea.direction.value} {idea.asset} @ {idea.entry_price} "
              f"size ${size_usd:.2f} (user {user_id})",
              action="paper_fill", result="FILLED",
              data={"trade_id": trade_id, "asset": idea.asset,
                    "direction": idea.direction.value, "size_usd": round(size_usd, 2),
                    "user_id": user_id, "is_paper": True})
        self._transition(AgentState.IDLE, f"paper filled {trade_id}")
        _dir = idea.direction.value
        # Which step decided the size: the trace the risk gate started and
        # this path appended to. Empty for an idea carrying none, and then
        # the card prints no sentence about a path nobody recorded.
        _basis = size_basis(idea, size_usd)
        return (
            f"📝 <b>[PAPER]</b> Simulated {_dir} <b>{idea.asset}</b>\n"
            f"Entry <code>${idea.entry_price:,.4f}</code> | "
            f"SL <code>${idea.stop_loss:,.4f}</code> | "
            f"TP <code>${idea.take_profit:,.4f}</code>\n"
            f"Size <code>${size_usd:,.2f}</code> @ {leverage}x  •  "
            f"<i>{'PRACTICE — not the engine record. ' if _practice else ''}"
            f"practice mode — no real order placed</i>\n"
            + (f"Sizing: <i>{html.escape(_basis)}</i>\n" if _basis else "")
            + f"Trade ID: <code>{trade.trade_id}</code>"
        )

    def _self_admitted_practice(self, user_id: str) -> bool:
        """Whether this confirm belongs on the caller's practice book.

        Asks the same reading the Confirm doors ask. An unreadable store is
        not paper, and this method does not place anything.
        """
        return self_admitted_paper_caller(getattr(self, "_user_store", None), user_id)

    def _admission_unread(self, user_id: str) -> bool:
        """Whether this person's admission could not be read off the store.
        `confirm_is_practice` reads that as "not practice"; a live fill is
        refused on it instead (`practice_fill.admission_unread`)."""
        return admission_unread(getattr(self, "_user_store", None), user_id)

    def live_admin_only_refuses(self, user_id) -> bool:
        """Whether LIVE_ADMIN_ONLY keeps this caller off live trading: the rule
        is in force and the caller is not an operator (`_is_operator_user`).

        THE ONE READING behind two doors: a member's confirm on a live engine
        is a paper fill (`confirm_is_practice`), and a member's live-trading
        controls from the website are not applied (`control_pull`, handed this
        method by the sync loop). So whoever may not steer live trading
        confirms on paper, and whoever confirms live may steer it. An identity
        that cannot be read is not an operator.
        """
        if not getattr(CONFIG, "live_admin_only", True):
            return False
        try:
            return not self._is_operator_user(user_id)
        except Exception:
            return True

    def confirm_is_practice(self, user_id: str) -> bool:
        """Whether this caller's confirm opens a PRACTICE row rather than a
        live order: a self-admitted account; any person while the operator
        has turned live off (`/golive OFF`, `RUNTIME.live_suspended`); a
        person who is not an operator while the engine is live and
        LIVE_ADMIN_ONLY is on; or a practice-mode opt-in under
        PAPER_SIM_OPT_IN_ENABLED.

        THE ONE READING. The confirm branch below, the re-check that sizes
        and gates the confirm, the Telegram and web doors, and the mode
        cards all ask this, so no surface can say LIVE over a confirm that
        lands on the practice book. An unreadable store or opt-in is not
        practice: the live doors still refuse, and nothing is placed.
        """
        if self._self_admitted_practice(user_id):
            return True
        # PAPER IS THE MAIN (owner's call, 2026-10-18). The engine's own
        # unattended confirms ("" / "auto") are paper while live is turned
        # off and there is an operator whose paper book they open on
        # (`_practice_book_user`); with no operator they keep their path,
        # which places nothing and says so.
        human = bool(user_id) and str(user_id) not in ("auto", "")
        if not human and self._unattended_paper_owner() is not None:
            return True
        if human:
            # The operator turned live off (`/golive OFF`): every confirm is a
            # paper fill. Before this, a confirm after OFF took the live
            # branch and compliance refused it for the permission OFF removed.
            if _live_turned_off():
                return True
            # Live is the operator's alone (LIVE_ADMIN_ONLY): a member's
            # confirm on a live engine is a paper fill. An identity that
            # cannot be read is not an operator. The reading is the one the
            # live-trading controls are refused by.
            if CONFIG.is_live() and self.live_admin_only_refuses(user_id):
                return True
        if not CONFIG.paper_sim_opt_in_enabled or not user_id or user_id in ("auto", ""):
            return False
        store = getattr(self, "_user_store", None)
        if store is None:
            return False
        try:
            # `is True`: the real store answers a bool, and a stand-in that
            # answers anything else has not answered.
            return store.sim_opt_in(user_id) is True
        except Exception as exc:
            logger.warning("Practice opt-in for %s could not be read (%s): not practice",
                           user_id, type(exc).__name__)
            return False

    async def confirm_trade(self, trade_id: str, user_id: str = "", *,
                            expect_live: Optional[bool] = None) -> str:
        """Serialize execution per symbol so concurrent/overlapping cycles can't
        double-place the same setup, then delegate to the real logic.

        The duplicate-symbol guard runs at ANALYSIS time; two overlapping
        auto-confirm cycles can both clear it before either order lands (TOCTOU),
        producing two live orders for one signal. A per-symbol lock plus a
        re-check of live open/pending orders here — under the lock — closes that
        window: the second confirmation sees the first's order and is suppressed
        (unless it's a deliberately-flagged pyramid add).

        ``expect_live`` is the mode a card showed the person (True for LIVE,
        False for PAPER). When it is given and this confirm would land in the
        other mode, nothing is placed: the OK was for the order that was shown.
        None asks nothing, as every confirm did before.
        """
        idea = self._pending_ideas.get(trade_id, None)
        if idea is None:
            self._why_not_confirm(None, user_id, "Trade not found or expired.")
            return "Trade not found or expired."
        key = normalize_symbol(idea.asset)
        lock = self._symbol_entry_locks.setdefault(key, asyncio.Lock())
        async with lock:
            # The symbols open on the book THIS confirm lands on. A practice
            # confirm lands on the caller's practice book, so that is the book
            # read: the operator holding the symbol is not this person's
            # position. It read no book at all, so two practice taps on one
            # symbol stacked two rows on the practice book.
            _held: list = []
            _what = "an open/pending order"
            if self.confirm_is_practice(user_id):
                # The pyramid flag exempts nothing here: it was read off the
                # live book (`_same_symbol_verdict`), and the practice fill
                # drops it and opens a plain row.
                _held = self._practice_book_symbols(self._practice_book_user(user_id))
                _what = "an open practice position or resting practice limit"
            elif (CONFIG.is_live() and hasattr(self, "live_executor")
                    and not self._pending_pyramid.get(trade_id)):
                # The book of the account THIS confirm places on. It read the
                # operator's for every caller, so under per-user live a linked
                # trader whose own account was flat was told "already have an
                # open/pending order" because the OPERATOR held the symbol,
                # and the trader's idea was dropped. `_executor_for` is the
                # resolution the placement below takes; a fault in it keeps
                # the operator's book, which is what this read always was.
                try:
                    _book = self._executor_for(user_id) or self.live_executor
                except Exception:
                    _book = self.live_executor
                _held = [lp.symbol for lp in _book.open_positions]  # open + pending_fill
            for _sym in _held:
                if normalize_symbol(_sym) == key:
                    self._drop_pending_idea(trade_id)
                    self._pending_atr.pop(trade_id, None)
                    audit(trade_log,
                          f"Duplicate entry suppressed for {idea.asset} — "
                          f"{_what} already exists",
                          action="dup_entry", result="SUPPRESSED",
                          data={"trade_id": trade_id, "symbol": idea.asset})
                    self._why_not_confirm(idea, user_id, "\u23ed duplicate suppressed")
                    return (f"⏭️ Skipped {idea.asset}: already have "
                            f"{_what} for it (duplicate suppressed).")
            result = await self._confirm_trade_inner(trade_id, user_id,
                                                     expect_live=expect_live)
            self._why_not_confirm(idea, user_id, result)
            return result

    def _unattended_paper_owner(self) -> Optional[str]:
        """The operator whose paper book an unattended confirm opens on, or None.

        Only while the operator has turned live off (`/golive OFF`). The tick
        and `/forcescan` confirm under ``"auto"``, and every one of them used
        to end "an unattended confirm places nothing", so the paper book the
        owner made the main mode stayed empty however many ideas cleared the
        auto-confirm bar (2026-10-18). The FIRST id in TELEGRAM_CHAT_ID is the
        operator whose book `/positions` and `/portfolio` read for them. None
        while live may run, and None with no operator configured: there is no
        such book, and nothing is placed.
        """
        if not _live_turned_off():
            return None
        try:
            raw = str(CONFIG.telegram.chat_id or "")
        except AttributeError:
            return None
        ids = [x.strip() for x in raw.split(",") if x.strip()]
        return ids[0] if ids else None

    def _practice_book_user(self, user_id: str) -> str:
        """Whose practice book a practice confirm by ``user_id`` opens on.

        The caller's own, except an unattended confirm while live is turned
        off, which opens on the operator's (`_unattended_paper_owner`). The
        caller's id itself is unchanged everywhere else: ``"auto"`` is still
        not a person's tap (`_human_confirmed`), so a gate that waives itself
        for a human decision does not waive itself for the engine.
        """
        if str(user_id or "") in ("", "auto"):
            owner = self._unattended_paper_owner()
            if owner is not None:
                return owner
        return user_id

    def _practice_open_slots(self, user_id: str) -> Optional[int]:
        """Open positions plus resting paper limits on this caller's practice
        book: the count its MAX_POSITIONS gate reads, so a resting limit holds
        a slot as a live pending order does. None when the book cannot be
        read; the gate then reads its own book's count, as it always did."""
        try:
            book = self.user_portfolios.get(user_id)
            if book is None:
                return None
            return len(book.open_positions) + len(book.pending_limits)
        except Exception as exc:
            logger.warning("Practice slots for %s unread: %s", user_id, type(exc).__name__)
            return None

    def _practice_book_symbols(self, user_id: str) -> list:
        """The symbols open on this caller's practice book.

        A book that cannot be read answers an empty list HERE only because
        the practice fill this confirm goes on to reach reads the same book
        and opens nothing on one it cannot read (a self-admitted account is
        told so by ``practice_book_refusal``). This is not a reading of "no
        positions" for any other caller.
        """
        try:
            book = self.user_portfolios.get(user_id)
            rows = book.open_positions if book is not None else []
            # A resting limit holds its symbol, as a live pending order does.
            resting = book.pending_limits if book is not None else []
        except Exception as exc:
            logger.warning("Practice book for %s could not be read for the "
                           "duplicate check (%s); the practice fill refuses on it",
                           user_id, type(exc).__name__)
            return []
        return [row.asset for row in rows] + [r["idea"].get("asset") for r in resting]

    async def _pyramid_move_existing_sl_to_breakeven(
            self, executor, asset: str, new_trade_id: str) -> None:
        """Move the EXISTING same-symbol position's SL to breakeven after a
        pyramid add has filled. Called only from the success branch so a blocked
        or failed add never touches the existing winner's stop. Best-effort: a
        local SL move stands even if the exchange update fails (the monitor
        closes at the new level)."""
        symbol_key = normalize_symbol(asset)
        for lp in executor.open_positions:
            if normalize_symbol(lp.symbol) == symbol_key and lp.trade_id != new_trade_id:
                old_sl = lp.stop_loss
                # Move the LOCAL stop to breakeven only after the exchange confirms
                # it — otherwise the winner would display/enforce breakeven while the
                # exchange still holds the looser original stop (silent over-report of
                # protection that bites during any monitor downtime).
                ok = False
                try:
                    exchange = await executor._get_exchange()
                    ok = await executor._update_exchange_sl(exchange, lp, lp.entry_price)
                except Exception as exc:
                    logger.debug("Failed to update exchange SL to BE: %s", exc)
                if ok:
                    lp.stop_loss = lp.entry_price  # breakeven — exchange confirmed
                    executor._save_positions()
                    audit(trade_log,
                          f"Pyramid: moved {lp.symbol} SL to breakeven ${lp.entry_price:.4f} (was ${old_sl:.4f})",
                          action="pyramid_sl_breakeven", result="MOVED")
                else:
                    audit(trade_log,
                          f"Pyramid: exchange SL-to-breakeven FAILED for {lp.symbol} — local "
                          f"stop preserved at ${old_sl:.4f} (no over-report)",
                          action="pyramid_sl_breakeven", result="EXCHANGE_UPDATE_FAILED",
                          level=logging.WARNING)
                break

    async def _confirm_trade_inner(self, trade_id: str, user_id: str = "", *,
                                   expect_live: Optional[bool] = None) -> str:
        """
        Human confirms a pending trade idea.  This is the ONLY path to execution.
        If user_id is provided, the trade is recorded in that user's isolated portfolio.
        """
        idea = self._pending_ideas.get(trade_id, None)
        if idea is None:
            return "Trade not found or expired."
        # An intent is checked and signed by the Guard. The order path below
        # does not run, and it never receives the trade-only key.
        guard_intent = getattr(idea, "guard_intent", None)
        if guard_intent is not None:
            from bot.claw_guard.door import accept_intent
            try:
                guard_admin = self._is_operator_user(user_id) is True
            except Exception:
                guard_admin = False
            result = accept_intent(
                guard_intent,
                getattr(idea, "guard_account", None),
                user_id=str(user_id or ""),
                caller_is_admin=guard_admin,
                now=time.time(),
            )
            return result

        # Per-user chosen strategy — a tighten-only veto on THIS user's
        # confirms ("your bot, your strategy"). Applies only to explicit
        # user confirms; the operator auto-loop stays governed by the global
        # stance. An armed selection that cannot be evaluated fails CLOSED,
        # and so does a selections file that cannot be READ: it may hold an
        # armed selection, and reading it as "none" skipped the veto the
        # person chose. A MISSING file is a fresh start and means no selection
        # (see user_strategy_store's header for the split).
        if user_id and user_id != "auto":
            from bot.core import strategy_gate, user_strategy_store
            try:
                _sel = user_strategy_store.get_entry(user_id)
            except Exception as _exc:
                audit(trade_log,
                      f"Strategy-gate REFUSED {idea.asset} for user {user_id}: "
                      f"the stored strategy selections could not be read "
                      f"({type(_exc).__name__})",
                      action="user_strategy_gate", result="UNREAD",
                      level=logging.WARNING,
                      data={"trade_id": trade_id})
                return ("\U0001f6e1 Your chosen strategy could not be read — the "
                        "stored selections did not open, so confirms are "
                        "refused until they can be (fail closed). Nothing was "
                        "placed.")
            _skey = _sel if isinstance(_sel, str) else (
                _sel.get("slug") if isinstance(_sel, dict) else None)
            if _sel:
                try:
                    if isinstance(_sel, dict):
                        # A community snapshot — armed from the marketplace.
                        _g = strategy_gate.check_custom(
                            _sel, idea.asset, idea.confidence, idea.direction)
                    else:
                        from bot.skills.skill_registry import RunStrategySkill
                        _preset = RunStrategySkill.PRESETS.get(_skey)
                        _g = strategy_gate.check_confirm(
                            _skey, _preset, idea.asset, idea.confidence,
                            idea.direction)
                except Exception as _exc:
                    _g = {"ok": False, "reason": (
                        f"Your chosen strategy '{_skey}' could not be evaluated — "
                        "confirms are refused until it can be (fail closed). "
                        "/mystrategy off disarms it.")}
                    logger.warning("strategy gate error for %s: %s", user_id, _exc)
                if not _g.get("ok"):
                    audit(trade_log,
                          f"Strategy-gate REFUSED {idea.asset} for user {user_id}: "
                          f"{_g.get('reason', '')}",
                          action="user_strategy_gate", result="REFUSED",
                          data={"trade_id": trade_id, "strategy": _skey})
                    return f"\U0001f6e1 {_g.get('reason', 'Refused by your chosen strategy.')}"

        # H1 fix: re-check with stored ATR so volatility guard runs
        stored_atr = self._pending_atr.get(trade_id, None)

        # F-05 FIX: reject if market price has drifted significantly from
        # the idea's entry price. Prevents executing at stale levels.
        # Skip price drift check for manual trades — user specified exact entry
        is_manual = getattr(idea, 'source', '') == 'manual'

        # Synthetic-ATR fallback (generalized 2026-07-21, live "can't open
        # trades" incident). A pending idea sometimes reaches the re-check with
        # stored_atr None — a manual /trade never populates _pending_atr, and a
        # scan idea's cached ATR can expire between the card and the tap. The
        # volatility guard then fail-closes ("VOLATILITY: ATR data unavailable")
        # and REJECTS a trade that carries a perfectly good stop (GOOGL SHORT,
        # 2026-07-21). Derive the ATR from the SL distance — the stop that is
        # ALREADY the risk backstop — so the guard evaluates a real number
        # instead of rejecting. The guard still runs: an insanely wide stop
        # still trips the ATR% ceiling. Applies to any trade with valid levels,
        # not just manual ones. (Mirrors the executor-stage fallback below.)
        if (not stored_atr or stored_atr <= 0):
            _sl = getattr(idea, 'stop_loss', 0) or 0
            if idea.entry_price > 0 and _sl > 0:
                stored_atr = abs(idea.entry_price - _sl)
                audit(trade_log,
                      f"Synthetic ATR={stored_atr:.4f} from SL distance (pre-recheck, "
                      f"{'manual' if is_manual else 'signal'})",
                      action="synthetic_atr_from_sl", result="OK")

        try:
            # The PERP's price, the market this order is placed on
            # (`market_price`); the recorded spelling asked the spot book. A
            # ticker that states no price REFUSES, like a read that failed:
            # it used to skip the drift, past-stop and R:R checks and place.
            #
            # Every check below measures the ORDER: how far from the analysed
            # entry it would fill, and where the perp stands against its stop.
            # The analysis read the recorded spelling (the spot book for a
            # listed coin), so part of a distance can be the perp's premium
            # rather than a move. That is still a fill that far from the plan,
            # and a drift re-offer prices on this same perp read, so reading
            # the spot book here would mix the two the other way. What is
            # measured is said: the refusals name the perp and do not call the
            # whole distance a move since analysis.
            from bot.formatters.rich_cards import _fmt_price
            _read = await self.market_price(idea.asset)
            if _read is None:
                audit(trade_log, "Price drift check: the ticker stated no price (rejecting)",
                      action="price_drift", result="REJECTED",
                      data={"trade_id": trade_id, "asset": idea.asset, "reason": "price_unread"})
                self._pending_pyramid.pop(trade_id, None)
                self._transition(AgentState.IDLE, f"price unread for {trade_id}")
                return "Trade REJECTED: unable to verify current price. Try again."
            current_price = _read
            if idea.entry_price > 0:
                drift_pct = abs(current_price - idea.entry_price) / idea.entry_price * 100
                max_drift = 2.0  # reject if price moved more than 2%
                is_limit = getattr(idea, 'order_type', '') == 'limit'
                if not is_manual and not is_limit and drift_pct > max_drift:
                    audit(trade_log,
                          f"Price drift {drift_pct:.2f}% from the analysed entry, read "
                          f"on the perp, exceeds {max_drift}% threshold",
                          action="price_drift", result="REJECTED",
                          data={"trade_id": trade_id, "asset": idea.asset,
                                "idea_entry": idea.entry_price,
                                "current_price": current_price,
                                "drift_pct": round(drift_pct, 2)})
                    self._pending_pyramid.pop(trade_id, None)
                    self._transition(AgentState.IDLE, f"price drift for {trade_id}")
                    return (f"Trade REJECTED: price drifted {drift_pct:.1f}% from the "
                            f"analysed entry ({_fmt_price(idea.entry_price)} → "
                            f"{_fmt_price(current_price)}, the perp this order is "
                            f"placed on). Re-analyze.")
                # The same rule for a LIMIT idea, measured from the market the
                # analysis was made at: a limit's entry is a level away from the
                # market by design, so its distance from the entry says nothing
                # about staleness. It used to skip limits altogether, so an idea
                # the market had run 4% from was placed at the old pullback
                # level. Levels a person confirmed as shown, or typed, are theirs.
                _mas = price_on_record(getattr(idea, "market_at_signal", None))
                if is_limit and _mas is not None and not levels_as_shown(idea):
                    _since = abs(current_price - _mas) / _mas * 100
                    if _since > max_drift:
                        audit(trade_log,
                              f"Market moved {_since:.2f}% from the price at analysis, "
                              f"read on the perp, over the {max_drift}% threshold "
                              f"(limit idea)",
                              action="price_drift", result="REJECTED",
                              data={"trade_id": trade_id, "asset": idea.asset,
                                    "market_at_signal": _mas,
                                    "current_price": current_price,
                                    "drift_pct": round(_since, 2), "order_type": "limit"})
                        self._pending_pyramid.pop(trade_id, None)
                        self._transition(AgentState.IDLE, f"price drift for {trade_id}")
                        return (f"Trade REJECTED: the market moved {_since:.1f}% from the "
                                f"price at analysis ({_fmt_price(_mas)} → "
                                f"{_fmt_price(current_price)}, the perp this limit rests "
                                f"on), so the limit at {_fmt_price(idea.entry_price)} is "
                                f"a stale level. Re-analyze.")

                # ── Validate price hasn't already blown through SL ──
                # If market price is already past the SL, the trade would be
                # instantly stopped out. Reject before wasting an execution.
                if idea.direction.value == "LONG" and current_price <= idea.stop_loss:
                    self._pending_pyramid.pop(trade_id, None)
                    self._transition(AgentState.IDLE, f"price past SL for {trade_id}")
                    return (f"Trade REJECTED: price {_fmt_price(current_price)} already below "
                            f"SL {_fmt_price(idea.stop_loss)} — would be instantly stopped out.")
                elif idea.direction.value == "SHORT" and current_price >= idea.stop_loss:
                    self._pending_pyramid.pop(trade_id, None)
                    self._transition(AgentState.IDLE, f"price past SL for {trade_id}")
                    return (f"Trade REJECTED: price {_fmt_price(current_price)} already above "
                            f"SL {_fmt_price(idea.stop_loss)} — would be instantly stopped out.")

                # ── Validate remaining R:R hasn't deteriorated ──
                # If price has eaten more than 50% of the SL distance, the setup
                # no longer offers a favorable risk:reward. Reject stale signals.
                # Skip for manual trades and limit orders — user chose these exact levels.
                if not is_manual and not is_limit:
                    sl_dist = abs(idea.entry_price - idea.stop_loss)
                    if sl_dist > 0:
                        if idea.direction.value == "LONG":
                            consumed = max(0, idea.entry_price - current_price)
                        else:
                            consumed = max(0, current_price - idea.entry_price)
                        consumed_pct = consumed / sl_dist
                        if consumed_pct > 0.5:
                            self._pending_pyramid.pop(trade_id, None)
                            self._transition(AgentState.IDLE, f"R:R deteriorated for {trade_id}")
                            return (f"Trade REJECTED: price moved {consumed_pct:.0%} toward SL "
                                    f"({_fmt_price(current_price)} vs entry {_fmt_price(idea.entry_price)}). "
                                    f"R:R no longer favorable — re-analyze.")
        except Exception as exc:
            # H-08 FIX: fail-closed — reject if exchange is unreachable
            audit(trade_log, f"Price drift check failed (rejecting): {type(exc).__name__}",
                  action="price_drift", result="REJECTED")
            self._pending_pyramid.pop(trade_id, None)
            self._transition(AgentState.IDLE, f"price drift check failed for {trade_id}")
            return "Trade REJECTED: unable to verify current price. Try again."

        # ── Limit order price recalculation at confirm time ──
        # When order_type is "limit", the idea.entry_price was set at analysis time.
        # Only recalculate if the limit price would cause an instant fill:
        #   - LONG buy limit ABOVE current price fills immediately
        #   - SHORT sell limit BELOW current price fills immediately
        # If the limit price is already on the correct side, keep it.
        # A LIMIT at or through the market fills at once, as a taker. For the
        # ENGINE's own idea that is a level gone stale since analysis, and the
        # block below re-prices it to rest as a maker. For a HAND-TYPED ticket
        # it is the person's price cap ("buy now, at most $3,000") and the
        # levels are theirs: the first version of this block moved a typed
        # entry to current - 0.5*ATR, shifted the typed stop and target the
        # same distance, and answered "LIMIT ORDER PLACED" at a price nobody
        # typed -- driven, $3,000 typed against a market of $2,990 placed
        # $2,965. A typed ticket passes through as typed (the executor sends
        # it GTC, never post-only), and the crossing is audited rather than
        # acted on. `limit_crosses_market` is the one reading of "crosses".
        # A scan card's idea is the same case: its ✅ says it "places the entry
        # shown, as a limit order, with its stop and target", and so is an
        # entry the person typed through the Limit button. `levels_as_shown`
        # is the one reading of whose levels these are.
        _crosses = bool(idea.order_type == "limit" and current_price > 0
                        and limit_crosses_market(idea.direction.value,
                                                 idea.entry_price, current_price))
        _as_shown = levels_as_shown(idea)
        if _crosses and _as_shown:
            audit(trade_log,
                  f"Limit ${idea.entry_price:,.4f} ({getattr(idea, 'source', '')}) is at "
                  f"or through the market ${current_price:,.4f}: placed AS SHOWN, fills "
                  f"at the market up to that price",
                  action="manual_limit_as_typed", result="CROSSES_MARKET",
                  data={"trade_id": trade_id, "entry": idea.entry_price,
                        "current_price": current_price,
                        "source": getattr(idea, "source", None),
                        "entry_typed": getattr(idea, "entry_typed", None) is True})
        if idea.order_type == "limit" and current_price > 0 and stored_atr and stored_atr > 0:
            _needs_recalc = _crosses and not _as_shown

            if _needs_recalc:
                # Use 0.5*ATR offset (not 0.1) so the limit is far enough from
                # current price to actually rest on the book as a maker order.
                offset = 0.5 * stored_atr
                if idea.direction.value == "LONG":
                    new_limit = round(current_price - offset, 8)
                    # Also update SL/TP relative to new entry
                    sl_dist = abs(idea.entry_price - idea.stop_loss)
                    tp_dist = abs(idea.take_profit - idea.entry_price)
                    new_sl = round(new_limit - sl_dist, 8)
                    new_tp = round(new_limit + tp_dist, 8)
                else:
                    new_limit = round(current_price + offset, 8)
                    sl_dist = abs(idea.stop_loss - idea.entry_price)
                    tp_dist = abs(idea.entry_price - idea.take_profit)
                    new_sl = round(new_limit + sl_dist, 8)
                    new_tp = round(new_limit - tp_dist, 8)

                old_entry = idea.entry_price
                idea = idea.model_copy(update={
                    "entry_price": new_limit,
                    "stop_loss": new_sl,
                    "take_profit": new_tp,
                })
                audit(trade_log,
                      f"Limit price recalculated at confirm: ${old_entry:,.4f} → ${new_limit:,.4f} "
                      f"(market=${current_price:,.4f}, offset={offset:.4f})",
                      action="limit_price_update", result="UPDATED",
                      data={"old_entry": old_entry, "new_entry": new_limit,
                            "current_price": current_price, "offset": offset,
                            "new_sl": new_sl, "new_tp": new_tp})

                # ── RC-AUD-010: re-validate the NEW levels after recalc ──
                # The drift / past-SL / R:R guards above ran against the OLD
                # levels and are skipped for limit orders. Now that the entry
                # was repriced to current ± 0.5*ATR (with SL/TP rederived from
                # the original distances), re-affirm the new SL is sane and
                # that current price has not already blown through the new SL,
                # mirroring the "price past SL" check earlier in this function.
                if idea.stop_loss == idea.entry_price:
                    self._pending_pyramid.pop(trade_id, None)
                    self._transition(AgentState.IDLE, f"recalc SL==entry for {trade_id}")
                    return (f"Trade REJECTED: recalculated SL ${idea.stop_loss:,.4f} equals "
                            f"entry — cannot compute safe stop distance.")
                if idea.direction.value == "LONG" and current_price <= idea.stop_loss:
                    self._pending_pyramid.pop(trade_id, None)
                    self._transition(AgentState.IDLE, f"price past new SL for {trade_id}")
                    return (f"Trade REJECTED: price ${current_price:,.4f} already below "
                            f"recalculated SL ${idea.stop_loss:,.4f} — would be instantly stopped out.")
                elif idea.direction.value == "SHORT" and current_price >= idea.stop_loss:
                    self._pending_pyramid.pop(trade_id, None)
                    self._transition(AgentState.IDLE, f"price past new SL for {trade_id}")
                    return (f"Trade REJECTED: price ${current_price:,.4f} already above "
                            f"recalculated SL ${idea.stop_loss:,.4f} — would be instantly stopped out.")

        # STALE_DATA fix: idea.timestamp was stamped when this symbol's analysis
        # COMPLETED during the scan. A wide (~200-symbol) scan plus the human's
        # confirm delay can push that past the staleness window even though we
        # just re-fetched a LIVE price above (the drift / past-SL / R:R guards,
        # which fail-closed and return "unable to verify current price" if the
        # exchange is unreachable). Refresh the timestamp to this confirm-time
        # re-validation so the STALE_DATA guard measures freshness from NOW, not
        # from scan time. Gated on a successful live fetch (current_price > 0) so
        # it can NEVER mask a stale/unreachable exchange — that path already
        # returned above. The guard stays fully active for the autonomous /
        # auto-confirm paths, which do not re-fetch a live price here.
        if current_price > 0:
            idea = idea.model_copy(update={"timestamp": datetime.now(UTC)})

        # WHOSE BOOK THIS CONFIRM IS, decided once. A practice confirm (a
        # self-admitted account, or a practice-mode opt-in) opens a row on
        # the caller's own practice book and never reaches a venue, so from
        # here on it is sized, gated, critiqued and authorized as the paper
        # confirm it is, on that book: no executor is needed, the re-check
        # reads the practice book through its own engine rather than the
        # operator's live equity and position count, and the compliance
        # gate authorizes a PAPER trade with no human-approval token minted
        # for a live one. The operator's live breaker and live peak are
        # never written by a practice evaluation.
        _practice = self.confirm_is_practice(user_id)
        _live_fill = CONFIG.is_live() and not _practice

        # THE CARD'S MODE IS THE CONFIRM'S MODE. A card that showed PAPER must
        # never place a live order because `/golive CONFIRM` landed between the
        # card and the tap, and a card that showed LIVE must not quietly open
        # a paper row because `/golive OFF` did. The door re-reads the mode
        # before it calls; this is the same question asked at the one reading
        # the placement below acts on, so no race between the two can place an
        # order in a mode nobody was shown.
        if expect_live is not None and bool(expect_live) is not _live_fill:
            self._pending_pyramid.pop(trade_id, None)
            self._transition(AgentState.IDLE, f"mode moved for {trade_id}")
            _shown = "LIVE" if expect_live else "PAPER"
            _now = ("LIVE" if _live_fill else "PAPER" if _practice
                    else "neither live nor paper")
            return (f"Trade REJECTED: this card was drawn {_shown} and a confirm "
                    f"now would be {_now}. Nothing was placed.")

        # A SELF-ADMITTED CONFIRM IS NEVER PLACED LIVE (#498, decided by the
        # owner on 2026-10-07). `confirm_is_practice` answers "not practice"
        # for a store that failed to load, which the mode cards can say and a
        # live fill cannot act on: whether anybody vouched for this person is
        # unknown, so nothing is placed. The doors refuse first today; this is
        # the choke point, so the next door cannot be the one that forgets.
        if _live_fill and self._admission_unread(user_id):
            self._pending_pyramid.pop(trade_id, None)
            self._transition(AgentState.IDLE, f"admission unread for {trade_id}")
            return ("Trade REJECTED: this account's record could not be read, so "
                    "whether it may trade live is unknown. Nothing was placed.")

        # A caller whose linked venue has no executor is refused HERE, in the
        # venue's own words. Left to the re-check below, the same None surfaced
        # as "re-check failed (error logged)" off an AttributeError.
        if _live_fill:
            _no_venue = self.execution_refusal(user_id)
            if _no_venue:
                self._pending_pyramid.pop(trade_id, None)
                self._transition(AgentState.IDLE, f"no executor for {trade_id}")
                return f"Trade REJECTED: {_no_venue}"

        # Re-check risk (portfolio state may have changed -- new positions, daily PnL, drawdown.
        # HONEST LIMITATION: price drift is now checked above (F-05 fix).
        # Stale-data check #12 guards against time drift (>300s = reject).
        self._transition(AgentState.RISK_CHECK, f"re-checking risk for {trade_id}")
        try:
            # LIVE FIX: size + count against the account this confirm executes
            # on. Default/operator → the shared operator balance + exchange
            # count (byte-identical). A regular user under per-user live →
            # THEIR OWN account's equity + open-position count, so they are
            # never sized against the operator's (much larger) balance. The
            # third figure is that same payload's AVAILABLE margin, which the
            # execution bound below is derived from.
            # A practice confirm reads nothing live: its context is the paper
            # one, and the practice book is read by its engine below.
            if _practice:
                _rc = _LiveRecheck(None, None, None)
            else:
                _rc = await self._live_recheck_context(user_id)
            live_eq_recheck, live_open_recheck = _rc.equity, _rc.open_count
            if _practice:
                # The practice book's slots: its open positions AND its resting
                # paper limits, as a live account's pending orders hold slots.
                live_open_recheck = self._practice_open_slots(
                    self._practice_book_user(user_id))
            # The account this confirm will EXECUTE on decides the bound, so
            # it is read off THAT executor. With the balance-relative feature
            # off, or with no available margin on the payload, it is
            # byte-identical to MICRO_MAX_POSITION_USD. A practice fill has
            # no execution bound: it is the paper book's own sizing.
            recheck_cap = None
            if _live_fill:
                recheck_cap = _live_executor_mod.size_bounds_for(
                    _rc.available_usd).per_trade_usd
            # Per-user margin cap (operator-set, tighten-only): a regular user's
            # live trade is capped at THEIR ceiling, never above the global micro
            # cap. None when unset / operator / per-user off → no change.
            _user_cap = self._per_user_margin_cap(user_id)
            if _user_cap is not None:
                recheck_cap = _user_cap if recheck_cap is None else min(recheck_cap, _user_cap)
            # Per-user risk isolation: this confirm-time gate runs against the
            # engine that owns THIS user's breaker/streak/daily-loss/drawdown
            # state. Default (per-user OFF) → shared operator engine, unchanged.
            recheck_engine = (self.practice_risk_for(self._practice_book_user(user_id)) if _practice
                              else self.risk_for(user_id))
            # Regime-aware sizing (gated): set regime AFTER risk_for (whose market-
            # context sync may have copied the shared engine's regime) so this
            # idea's symbol regime is authoritative for the executed-size recheck.
            self._apply_regime_to(recheck_engine, idea.asset)
            recheck = recheck_engine.evaluate(idea, atr=stored_atr, live_equity=live_eq_recheck, max_position_usd=recheck_cap, live_open_count=live_open_recheck, live_mode=_live_fill, live_book=_rc.book, live_account=_rc.account, live_unrealized_pnl=_rc.unrealized_usd, live_equity_source=_rc.equity_source)
        except Exception as exc:
            # Fix 6: if re-check raises, do NOT silently lose the idea.
            # Log it as a failed re-check and return a clear message.
            audit(
                trade_log,
                f"Risk re-check crashed for {trade_id}: {exc}",
                action="recheck",
                result="ERROR",
                data={"trade_id": trade_id, "asset": idea.asset, "error": str(exc)},
            )
            self._pending_pyramid.pop(trade_id, None)
            self._transition(AgentState.IDLE, f"re-check error for {trade_id}")
            return f"Trade REJECTED: re-check failed (error logged): {exc}"
        if recheck.verdict == RiskVerdict.REJECTED:
            self._pending_pyramid.pop(trade_id, None)
            self._transition(AgentState.IDLE, f"re-check rejected {trade_id}")
            # Seal rejection to audit chain (Guardian Flight Recorder: seal the
            # full provenance so a rejection is as explainable as an execution).
            seal_note = _seal_on_chain("DECISION", trade_id, lambda: self.audit_chain.seal_decision(DecisionRecord(
                decision_id=trade_id, symbol=idea.asset,
                idea=_flight_idea(idea),
                risk=_flight_risk(recheck),
                outcome="REJECTED_ON_RECHECK", is_paper=not _live_fill,
            )))
            self._emit_policy_decision(recheck, trade_id, idea.asset, user_id)
            self._sync_flight_records()
            # A PRACTICE confirm refused by a flat practice book's own
            # drawdown gate has one way out, and the refusal names it. Said
            # for the caller's own book only, and only when the book and its
            # breaker were both read (`practice_reset.lock_hint`).
            _way_out = practice_reset.lock_hint(self, user_id) if _practice else ""
            return f"Trade REJECTED on re-check: {recheck.reason}{seal_note}{_way_out}"

        # The idea's own signal reduction (v2.1's trend multiplier), applied to
        # the size the re-check chose and so to BOTH branches below: the paper
        # fill and the live sizing start from `recheck.position_size_usd`. It is
        # applied after the gate, so every check above measured the larger
        # size, and it is never above 1 (`register_manual_idea`).
        _signal_factor = getattr(self, "_signal_size_factor", {}).get(trade_id)
        if _signal_factor is not None and 0.0 < _signal_factor < 1.0:
            _before_signal = recheck.position_size_usd
            recheck.position_size_usd = _before_signal * _signal_factor
            note_size_step(idea, f"signal x{_signal_factor:g}",
                           recheck.position_size_usd, before=_before_signal)

        # Pre-trade critique: heuristic concerns, four of which HALT (fail-open
        # in paper: errors = proceed with warning). None of its rules has been
        # backtested; `scripts/critique_replay.py` measures what the halt
        # would remove over the frozen benchmark.
        try:
            from bot.core.critique import TradeCritique
            critique = TradeCritique()
            snapshot = self._critique_book(recheck_engine, _rc, practice=_practice)
            macro_ctx_for_critique = self.macro_provider.get_context(symbol=idea.asset)
            critique_result = critique.evaluate(idea, recheck, snapshot, macro_ctx_for_critique)

            if critique_result.verdict == "HALT":
                seal_note = _seal_on_chain("CRITIQUE_HALT", trade_id, lambda: self.audit_chain.append("CRITIQUE_HALT", {
                    "trade_id": trade_id, "asset": idea.asset,
                    "bear_case": critique_result.bear_case,
                    "concerns": critique_result.concerns,
                    "confidence_adjustment": critique_result.confidence_adjustment,
                }))
                self._pending_pyramid.pop(trade_id, None)
                self._transition(AgentState.IDLE, f"critique halted {trade_id}")
                return (f"Trade HALTED by the pre-trade critique: {critique_result.bear_case}"
                        f"\nHeuristic concerns: {'; '.join(critique_result.concerns)}{seal_note}")
            # Apply critique confidence adjustment
            if critique_result.confidence_adjustment != 0:
                idea.confidence = max(0.0, min(1.0, idea.confidence + critique_result.confidence_adjustment))
                audit(trade_log, f"Critique adjusted confidence by {critique_result.confidence_adjustment:+.2f} to {idea.confidence:.3f}",
                      action="critique_adjust", result="ADJUSTED",
                      data={"adjustment": critique_result.confidence_adjustment, "new_confidence": idea.confidence})
                if not clears_confidence_floor(idea):
                    # RC-AUD-025: the "user already confirmed, proceed anyway"
                    # rationale only holds when a REAL human pressed Confirm.
                    # Auto-confirm (user_id="auto") and unattended ("") paths
                    # have no deliberate human decision, so a post-critique
                    # sub-min-confidence result must REJECT for them instead of
                    # proceeding.
                    if self._human_confirmed(user_id):
                        # Human made a deliberate decision — warn but proceed.
                        audit(trade_log,
                              f"Post-critique confidence {idea.confidence:.2f} below min {CONFIG.risk.min_confidence} "
                              f"— proceeding anyway (human-confirmed trade via confirm_trade)",
                              action="critique_adjust", result="WARN_OVERRIDE",
                              data={"confidence": idea.confidence, "min": CONFIG.risk.min_confidence,
                                    "user_id": user_id,
                                    "source": getattr(idea, 'source', 'unknown')})
                    else:
                        audit(trade_log,
                              f"Post-critique confidence {idea.confidence:.2f} below min {CONFIG.risk.min_confidence} "
                              f"— REJECTING (not human-confirmed; user_id={user_id!r})",
                              action="critique_adjust", result="REJECT",
                              data={"confidence": idea.confidence, "min": CONFIG.risk.min_confidence,
                                    "user_id": user_id,
                                    "source": getattr(idea, 'source', 'unknown')})
                        self._pending_pyramid.pop(trade_id, None)
                        self._transition(AgentState.IDLE, f"critique sub-min (auto) {trade_id}")
                        return (f"Trade REJECTED: post-critique confidence "
                                f"{idea.confidence:.2f} below minimum "
                                f"{CONFIG.risk.min_confidence} (auto-confirm not permitted "
                                f"to override).")

            if critique_result.verdict == "WARN":
                audit(trade_log, f"Critique WARNING for {trade_id}: {critique_result.bear_case}",
                      action="critique", result="WARN",
                      data={"concerns": critique_result.concerns})
        except Exception as exc:
            # Audit F-13: the critique is the strongest discretionary brake. In
            # paper mode a crash can fail-open (advisory). In LIVE mode a crash
            # must fail CLOSED — a malformed idea/snapshot that crashes the
            # bear-case review should not silently disable it before a real order.
            if CONFIG.is_live():
                audit(trade_log, f"Critique gate error (fail-CLOSED in LIVE): {exc}",
                      action="critique", result="ERROR_FAILCLOSED",
                      data={"trade_id": trade_id, "error": str(exc)[:200]})
                self._pending_pyramid.pop(trade_id, None)
                self._transition(AgentState.IDLE, f"critique error (live) {trade_id}")
                return ("Trade REJECTED: the pre-trade critique could not complete "
                        "and live mode fails closed on critique errors.")
            audit(trade_log, f"Critique gate error (fail-open): {exc}",
                  action="critique", result="ERROR")

        # Compliance gate: authorize before execution. A practice confirm is
        # a PAPER trade here whatever mode the bot runs in: it authorizes no
        # live order, mints no human-approval token and writes no live grant
        # to the consent ledger.
        action = Permission.LIVE_TRADE if _live_fill else Permission.PAPER_TRADE
        macro_ctx = self.macro_provider.get_context(symbol=idea.asset)
        macro_ok = macro_ctx.risk_state != "BLOCK_NEW_ENTRIES"

        # Issue a human-approval token for live-mode compliance (Lock 5).
        # The Telegram /confirm flow is the human approval gate — reaching
        # this point means the operator already tapped "Confirm".
        approval_token = None
        # Why a non-human live confirm is not minted a token, or None. Bound
        # above the branch because the denial below reads it on every path.
        _auto_refusal: Optional[str] = None
        if _live_fill:
            human = self._human_confirmed(user_id)
            # Audit F-8: only mint the Lock 5 human-approval token for a REAL
            # human confirmation. For non-human callers (user_id "" / "auto" —
            # e.g. auto-confirm, the /forcescan loop or a skill dispatch)
            # require the explicit AUTO_CONFIRM_LIVE_ENABLED opt-in AND an
            # eligibility record for the running strategy; otherwise leave the
            # token unminted so compliance Lock 5 fails CLOSED and the live
            # trade is denied rather than executed with no human approval.
            if not human:
                _auto_refusal = self._autonomous_live_refusal()
            if human or _auto_refusal is None:
                approval_token = self.compliance.issue_approval_token(
                    trade_id, self.compliance_profile.subject_id,
                )
                if not human:
                    # RC-AUD-018: unattended live execution explicitly opted in.
                    system_log.warning(
                        "AUTO-MINT APPROVAL TOKEN (RC-AUD-018): engine minted the "
                        "Lock 5 token for UNATTENDED trade %s (user_id=%r) under "
                        "AUTO_CONFIRM_LIVE_ENABLED and an eligibility record — no "
                        "human callback occurred.",
                        trade_id, user_id,
                    )
            else:
                system_log.warning(
                    "Lock 5 NOT minted for non-human confirm of %s (user_id=%r): "
                    "%s — live execution will be denied (audit F-8).",
                    trade_id, user_id, _auto_refusal,
                )

        compliance_decision = self.compliance.authorize(
            action=action,
            profile=self.compliance_profile,
            live_mode=_live_fill,
            risk_passed=(recheck.verdict == RiskVerdict.APPROVED),
            macro_ok=macro_ok,
            # THE MARGIN, named as such. `position_size_usd` is the margin
            # (`live_executor`'s audit F-3 note), and Lock 4's cap and refusal
            # used to say "notional" over it.
            margin_usd=recheck.position_size_usd,
            trade_id=trade_id,
            approval_token=approval_token,
        )
        if not compliance_decision.granted:
            seal_note = _seal_on_chain("AUTH_DENIED", trade_id, lambda: self.audit_chain.append("AUTH_DENIED", {
                "trade_id": trade_id, "asset": idea.asset,
                "reasons": compliance_decision.reasons,
                "locks_failed": compliance_decision.locks_failed,
                "autonomous_refusal": _auto_refusal,
            }, actor=self.compliance_profile.subject_id))
            self._pending_pyramid.pop(trade_id, None)
            self._transition(AgentState.IDLE, f"compliance denied {trade_id}")
            if _auto_refusal is not None:
                # Lock 5's own sentence ("no human approval token") names the
                # symptom; this names the cause, which is what the operator acts on.
                return (f"Execution denied: this live order had no human confirm, "
                        f"and {_auto_refusal}.{seal_note}")
            return f"Execution denied: {compliance_decision.reasons[-1] if compliance_decision.reasons else 'compliance check failed'}{seal_note}"

        # ── Per-user PAPER (sim) opt-in, and a self-admitted paper confirm ──
        # A user who has opted into practice mode (and the feature is enabled)
        # has THEIR confirmed trade SIMULATED into their paper portfolio instead
        # of sent to the exchange. A self-admitted paper account takes the same
        # branch without that flag: their Confirm is practice, not a live order
        # on the operator account (plan F8). This branch runs BEFORE the
        # EXECUTING transition, live_executor.execute(), and the post-fill
        # pyramid SL move (which mutates an exchange stop) — so a paper trade
        # can NEVER place or modify a real order. The opt-in flag stays OFF,
        # so a vouched trader is unaffected.
        if _practice:
            self._pending_pyramid.pop(trade_id, None)
            return await self._simulate_paper_fill(
                idea, recheck, self._practice_book_user(user_id), trade_id,
                market_price=current_price)

        # LIVE-ONLY: this bot only executes live trades. Paper mode is disabled.
        if not CONFIG.is_live():
            self._pending_pyramid.pop(trade_id, None)
            self._transition(AgentState.IDLE, "paper mode disabled")
            # A person's confirm never reaches here while live is turned off
            # (`confirm_is_practice` made it a paper fill), nor does an
            # unattended one when there is an operator's paper book to open
            # on, so this is an unattended confirm with no operator
            # configured. "This bot is LIVE-ONLY" would be false.
            if _live_turned_off():
                return ("⛔ Live trading is turned off (/golive OFF): an unattended "
                        "confirm places nothing. Nothing was placed.")
            return "⛔ Paper trading is disabled on this bot. This bot is LIVE-ONLY."

        # ── RC-AUD-018 / Audit F-14: SIMULATION_MODE hard veto ──
        # Final, independent fail-closed gate. It must run BEFORE the EXECUTING
        # transition and before any exchange-mutating side-effect (execute() and
        # the post-fill pyramid SL→breakeven move on a *different* live position).
        # Previously the veto sat just before execute(), so a vetoed confirm could
        # still have modified another position's stop on the exchange. This guard
        # never enables execution — it only ever blocks it.
        if self._live_execution_vetoed_by_simulation():
            self._pending_pyramid.pop(trade_id, None)
            audit(trade_log,
                  f"Live execution VETOED by SIMULATION_MODE for {trade_id}",
                  action="confirm", result="VETO_SIMULATION",
                  data={"trade_id": trade_id, "asset": idea.asset})
            self._transition(AgentState.IDLE, f"simulation hard veto {trade_id}")
            return ("Trade REJECTED: SIMULATION_MODE=true — live execution "
                    "vetoed (hard safety switch).")

        # ── Per-user eligibility gate ────────────────────────────────────────
        # When per-user live trading is ON, a regular (non-operator) human user
        # may only place a live order on THEIR OWN linked account. If they have
        # not linked keys, REJECT here — never silently route their trade to the
        # operator account. No-op while the flag is off, and operator/admin/auto
        # paths always pass, so the operator path is unchanged.
        _elig_ok, _elig_reason = self.per_user_live_eligibility(user_id)
        if not _elig_ok:
            self._pending_pyramid.pop(trade_id, None)
            audit(trade_log,
                  f"Live execution blocked — per-user eligibility: {_elig_reason}",
                  action="confirm", result="REJECT_NOT_ELIGIBLE",
                  data={"trade_id": trade_id, "user_id": user_id, "reason": _elig_reason})
            self._transition(AgentState.IDLE, f"not eligible {trade_id}")
            return (f"Trade REJECTED: {_elig_reason}. Your live trades execute on "
                    "your OWN Bitget account — link it with /connect first.")

        # Live mode — execute via LiveExecutor with micro-test safety limits
        self._transition(AgentState.EXECUTING, f"executing LIVE trade {trade_id}")
        # Flat margin for high-conviction ideas. A TARGET only: every
        # reducer below still applies and can only lower it. The available
        # margin is the one read this confirm already took.
        size_usd = self._high_conviction_margin(
            idea, recheck.position_size_usd, user_id, _rc.available_usd, check=recheck)
        note_size_step(idea, "high-conviction target", size_usd,
                       before=recheck.position_size_usd)

        # Resolve WHICH executor places this order. With PER_USER_LIVE_ENABLED off
        # (default) this is always the shared operator executor, so everything
        # below is byte-identical to before. With it on, a human user's confirmed
        # trade routes to THEIR own linked account.
        executor = self._executor_for(user_id)

        # MULTI-VENUE ROUTING (Phase 4, `enforce`). With the flag off, off-mode,
        # or no selection, `effective` is empty and `executor` above is exactly
        # what it has always been.
        try:
            from bot.core.venue_selection import choose_venue, routing_decision
            _rd = routing_decision(user_id)
            if _rd.get("effective"):
                _cands = await self._venue_margin_candidates(
                    user_id, _rd["effective"])
                _venue, _why = choose_venue(_cands, float(size_usd or 0.0))
                audit(trade_log, f"Venue routing: {_why}", action="venue_route",
                      result=("CHOSEN" if _venue else "REFUSED"),
                      data={"user": str(user_id), "venue": _venue or "",
                            "considered": list(_rd["effective"])})
                if _venue is None:
                    # REFUSE. Falling through to the default executor would
                    # place the order on a venue the person did not select,
                    # which is worse than not trading — and it would do it
                    # precisely when margin was unreadable or short, i.e. when
                    # least is known.
                    #
                    # A STRING, matching every other refusal here. This
                    # function returns the text the user is shown; the first
                    # draft returned a dict, which would have rendered a raw
                    # Python repr into the chat at the moment a trade was
                    # refused. The signature says `-> str` and every sibling
                    # return is a "Trade REJECTED: ..." line.
                    return f"Trade REJECTED: {_why}"
                _routed = self._executor_for(user_id, _venue)
                if _routed is None:
                    _msg = (f"selected venue {_venue} has no usable credentials "
                            "— not routing this order elsewhere")
                    audit(trade_log, _msg, action="venue_route", result="REFUSED",
                          data={"user": str(user_id), "venue": _venue})
                    return f"Trade REJECTED: {_msg}"
                executor = _routed
        except Exception as exc:
            # Routing is best-effort ONLY in the direction of doing what it did
            # before: any fault leaves `executor` as the single-venue one. It
            # can never widen where an order goes.
            logger.warning("venue routing skipped for %s (%s) — single venue",
                           user_id, exc)

        # ── Pyramid add: half size now; the existing winner's SL is moved to
        # breakeven ONLY after this add actually fills (see the success branch
        # below). Moving it here — BEFORE execute() — left the existing position
        # damaged at breakeven whenever the add was blocked (the executor's
        # duplicate-symbol preflight blocks a same-symbol add) with no rollback.
        _is_pyramid_add = False
        _pending_pyramid = getattr(self, '_pending_pyramid', {})
        if _pending_pyramid.pop(trade_id, False):
            _is_pyramid_add = True
            original_size = size_usd
            size_usd = size_usd * 0.5
            note_size_step(idea, "pyramid add x0.50", size_usd)
            audit(trade_log,
                  f"Pyramid add: half size ${original_size:.2f} -> ${size_usd:.2f}",
                  action="pyramid_half_size", result="APPLIED")

        # Universe expansion: session-aware sizing for US-equity perps.
        # Tokenized stock/ETF/pre-IPO perps trade 24/7 on the venue but track
        # an underlying that doesn't — off-hours books are thin and weekend/
        # overnight gaps blow through stops. StockTradingConfig defined these
        # controls but get_stock_risk_params was never imported anywhere;
        # this wires the session multiplier into the money path.
        try:
            from bot.core.market_scanner import category_for_symbol
            _cat = category_for_symbol(idea.asset)
        except Exception:
            _cat = "Crypto"
        from bot.core.stock_trading import EQUITY_PERP_CLASSES
        if _cat in EQUITY_PERP_CLASSES:
            from bot.core.stock_trading import MARKET_NAMES, equity_session_for
            # The hours of the exchange this perp's underlying trades on:
            # New York's for a US name, Taipei's for a Taiwan one.
            _sess = equity_session_for(idea.asset)
            _mkt = MARKET_NAMES.get(_sess.market, _sess.market)
            if _sess.size_multiplier <= 0.0:
                audit(trade_log,
                      f"BLOCKED: {idea.asset} — {_mkt} markets {_sess.session_name} "
                      f"(opens in {_sess.hours_until_open:.1f}h) and "
                      f"STOCK_BLOCK_OUTSIDE_HOURS is on",
                      action="stock_session_gate", result="BLOCKED",
                      data={"symbol": idea.asset, "session": _sess.session_name})
                self._pending_pyramid.pop(trade_id, None)
                self._transition(AgentState.IDLE, f"stock session gate {trade_id}")
                return (f"Trade REJECTED: {_mkt} markets are {_sess.session_name} "
                        f"(open in {_sess.hours_until_open:.1f}h) — equity perp "
                        f"entries are blocked outside regular hours.")
            if _sess.size_multiplier < 1.0:
                _orig = size_usd
                size_usd = round(size_usd * _sess.size_multiplier, 2)
                note_size_step(idea, f"stock session {_sess.session_name} "
                                     f"x{_sess.size_multiplier:.2f}", size_usd)
                audit(trade_log,
                      f"Stock session sizing: {idea.asset} {_sess.session_name} "
                      f"x{_sess.size_multiplier:.2f} — ${_orig:.2f} -> ${size_usd:.2f}",
                      action="stock_session_sizing", result="REDUCED",
                      data={"symbol": idea.asset, "session": _sess.session_name,
                            "multiplier": _sess.size_multiplier,
                            "from": round(_orig, 2), "to": round(size_usd, 2)})

        # LIVE FIX: Cap position size at actual exchange equity to prevent
        # InsufficientFunds errors.  The risk engine sizes based on paper
        # portfolio equity; in LIVE mode the real account may be smaller.
        #
        # C2 FIX (HIGH): clamp against the EXECUTING account's free balance, not
        # the operator's. This used self._live_balance_cache — always the shared
        # operator account — so under per-user live a user's order was sized
        # against the OPERATOR's margin (too loose → InsufficientFunds on their
        # smaller account, or too tight). get_user_live_equity resolves to the
        # operator balance for the operator/non-per-user paths (byte-identical)
        # and to the user's OWN linked account otherwise. Fail-safe: returns None
        # on fetch failure, so the clamp is simply skipped (as before an empty
        # cache), never sized against the wrong account.
        live_bal = await self.get_user_live_equity(user_id)
        # RC-2026-017. Was `available = live_bal.get("free", 0.0)`, and
        # fetch_balance mints `free: 0.0` whenever the balance-coin entry is
        # absent, so every order was sized at $0 and the chain recorded
        # "clamped ... (exchange available)" for a figure nobody measured.
        # Refusing keeps the outcome identical -- a $0 order is rejected by the
        # venue -- while correcting the stated reason. Letting the order
        # through instead would open a position that does not open today.
        # The venue locks the sized margin x sized / venue leverage, so that is
        # what is compared with its free margin (`clamp_at_venue`).
        _pair = _placement_pair(executor, idea)
        _pair_s, _pair_v = (_pair.sized, _pair.venue) if _pair is not None else (1, 1)
        _sized, _why = clamp_at_venue(size_usd, live_bal, _pair_s, _pair_v)
        if _sized is None:
            audit(trade_log,
                  f"Live entry refused: free margin {_why}",
                  action="live_size_clamp", result="REJECT",
                  data={"requested": round(size_usd, 2), "reason": _why,
                        "user_id": user_id, "trade_id": trade_id})
            self._pending_pyramid.pop(trade_id, None)
            self._transition(AgentState.IDLE, f"free margin {_why} for {trade_id}")
            if _why == "unreadable":
                return ("Trade REJECTED: could not read this account's available "
                        "margin from the exchange. Refusing rather than sizing "
                        "against a number nobody measured.")
            return "Trade REJECTED: the exchange reports no free margin available."
        if _why == "clamped":
            audit(trade_log,
                  f"Live size clamped: ${size_usd:.2f} -> ${_sized:.2f} (exchange available)",
                  action="live_size_clamp", result="CLAMPED",
                  data={"requested": round(size_usd, 2), "available": round(_sized, 2),
                        "user_id": user_id})
        _before_clamp = size_usd
        size_usd = _sized
        note_size_step(idea, "free-margin clamp", size_usd, before=_before_clamp)

        # Manual margin override: if user specified a fixed margin via /trade command.
        # Audit V7 follow-up (double-leverage fix): size_usd is MARGIN everywhere —
        # the live executor multiplies it by leverage to get notional
        # (quantity = size_usd * leverage / price). The old code pre-multiplied
        # here (size_usd = margin * leverage) and the executor multiplied AGAIN,
        # placing margin * leverage**2 notional (e.g. /trade margin 250 at 5x put
        # on $6,250 instead of $1,250). Pass the margin itself so manual trades
        # match the auto path and the user's stated margin.
        if hasattr(self, '_manual_margin_override') and idea.id in self._manual_margin_override:
            # READ, never popped here: the margin is the ticket's own size and
            # lives as long as the idea does. It used to be popped on the way
            # to the executor, so an attempt the venue REFUSED left the idea
            # pending without it, and the retry the person then made was
            # sized by the risk engine -- driven, $50 typed, $100 placed on
            # the second tap. `_drop_pending_idea` takes it with the idea.
            manual_margin = self._manual_margin_override[idea.id]
            # A typed margin is a SIZED margin, like every size here: the
            # ticket keeps the notional it had at 5x, and the venue locks
            # notional / its own leverage.
            leverage = (_pair.sized if _pair is not None
                        else order_standards(CONFIG.exchange, None).sized)
            _before_manual = size_usd
            size_usd = manual_margin  # margin; executor applies leverage for notional
            note_size_step(idea, "manual margin override", size_usd, before=_before_manual)
            audit(system_log,
                  f"Manual margin override: ${manual_margin:.2f} margin "
                  f"(≈${manual_margin * leverage:.2f} notional at {leverage}x)",
                  action="manual_margin_override", result="APPLIED",
                  data={"margin": round(manual_margin, 2), "leverage": leverage,
                        "approx_notional": round(manual_margin * leverage, 2)})
            # C5 FIX: the manual override was applied AFTER the per-user cap and the
            # free-margin clamp above, so a manual /trade could oversize past a
            # user's ceiling or their account's available margin. Re-apply both
            # guards to the manual value (tighten-only; never raises size).
            _cap = self._per_user_margin_cap(user_id)
            if _cap is not None and size_usd > _cap:
                audit(trade_log,
                      f"Manual margin capped to per-user ceiling: "
                      f"${size_usd:.2f} -> ${_cap:.2f}",
                      action="manual_margin_cap", result="CAPPED",
                      data={"requested": round(size_usd, 2), "cap": round(_cap, 2),
                            "user_id": user_id})
                size_usd = _cap
                note_size_step(idea, "per-user ceiling", size_usd)
            # Same three-valued read as the automatic path above: a manual
            # margin must not be clamped against an unreported figure either.
            _msized, _mwhy = clamp_at_venue(size_usd, live_bal, _pair_s, _pair_v)
            if _msized is None:
                audit(trade_log,
                      f"Manual margin refused: free margin {_mwhy}",
                      action="manual_margin_clamp", result="REJECT",
                      data={"requested": round(size_usd, 2), "reason": _mwhy,
                            "user_id": user_id, "trade_id": trade_id})
                self._pending_pyramid.pop(trade_id, None)
                self._transition(AgentState.IDLE, f"free margin {_mwhy} for {trade_id}")
                if _mwhy == "unreadable":
                    return ("Trade REJECTED: could not read this account's available "
                            "margin from the exchange. Refusing rather than sizing "
                            "against a number nobody measured.")
                return "Trade REJECTED: the exchange reports no free margin available."
            if _mwhy == "clamped":
                audit(trade_log,
                      f"Manual margin clamped to free balance: "
                      f"${size_usd:.2f} -> ${_msized:.2f}",
                      action="manual_margin_clamp", result="CLAMPED",
                      data={"requested": round(size_usd, 2),
                            "available": round(_msized, 2), "user_id": user_id})
            _before_mclamp = size_usd
            size_usd = _msized
            note_size_step(idea, "free-margin clamp", size_usd, before=_before_mclamp)

        # C2-53 FIX: Reject trade when ATR is missing or zero.
        # A zero ATR produces SL at entry price = immediate stop-out.
        # Skip ATR check for manual trades — user provided explicit SL/TP levels.
        if getattr(idea, 'source', '') == 'manual':
            if not stored_atr or stored_atr <= 0:
                # Use a synthetic ATR based on SL distance so executor can function
                stored_atr = abs(idea.entry_price - idea.stop_loss)
                audit(trade_log,
                      f"Manual trade: synthetic ATR={stored_atr:.4f} from SL distance",
                      action="manual_atr_synthetic", result="OK")
        elif not stored_atr or stored_atr <= 0:
            audit(trade_log,
                  f"No valid ATR for {idea.asset} — aborting to avoid SL-at-entry",
                  action="confirm", result="REJECT",
                  data={"trade_id": trade_id, "stored_atr": stored_atr})
            self._pending_pyramid.pop(trade_id, None)
            self._transition(AgentState.IDLE, f"no ATR for {trade_id}")
            return "Trade REJECTED: no valid ATR available — cannot compute safe SL distance"

        # Kill-switch fail-closed re-check. With concurrent updates, /halt
        # (emergency_halt_all) or a circuit-breaker trip can land AFTER this
        # confirm passed its risk gate above but BEFORE the order is placed.
        # Re-check here — under the per-symbol entry lock — so no position can
        # survive the kill switch. (This is the whole reason concurrent_updates
        # is safe on the money path.)
        #
        # C4: the last-mile re-check must consult the EXECUTING account's engine,
        # not only the shared operator's. A per-user breaker/kill that trips in
        # this race window (e.g. that user hit their own daily-loss limit) only
        # opens THEIR engine's breaker; checking self.risk alone would miss it and
        # place the order. risk_for(user_id) is the shared engine for the
        # operator/default path (byte-identical) and the user's own engine
        # otherwise.
        _user_breaker = False
        try:
            _user_breaker = self.risk_for(user_id).circuit_breaker_active
        except Exception:
            _user_breaker = self.risk.circuit_breaker_active  # fail-closed to shared
        if self._halted or self.risk.circuit_breaker_active or _user_breaker:
            self._pending_pyramid.pop(trade_id, None)
            self._transition(AgentState.IDLE, f"halted before execute {trade_id}")
            return "Trade REJECTED: engine halted (kill-switch) before execution."

        # Auth fail-closed: never OPEN a live position on an account whose venue
        # authentication is known-broken (missing passphrase, Bitget 40006/40012)
        # — it could not place the protective stop, exactly the naked-position
        # failure mode. This blocks NEW entries only; open positions keep being
        # monitored and closed. The account is the one the order executes on:
        # an unattended confirm is user_id "auto", and asking that key reads a
        # flag nobody set. Cleared when a later positive balance read for this
        # account succeeds. A failed read does not clear it.
        _auth_id = self.auth_account_id(executor, user_id)
        if CONFIG.is_live() and not self.live_auth_healthy(_auth_id):
            self._pending_pyramid.pop(trade_id, None)
            self._transition(AgentState.IDLE, f"auth-halt before execute {trade_id}")
            _detail = self._live_auth_detail.get(_auth_id, "")
            if not isinstance(_detail, str):
                _detail = ""
            return ("Trade REJECTED: exchange authentication is failing"
                    + (f" ({_detail})" if _detail else "")
                    + " — new live entries are halted until the credentials are "
                    "fixed. Open positions are still monitored.")

        # THE AUTHORITY ENVELOPE IS ASKED HERE, AT THE BOUNDARY EVERY DOOR
        # CROSSES. A person binds an envelope on the website ("only majors,
        # max $500 a trade, $2,000 a day, only on bitget") and three surfaces
        # say it "caps and authorizes every live order"; it was asked at the
        # web confirm door and nowhere else. Driven: with per-user live on
        # and an enforce envelope bound (BTC only, $50 a trade), a $500 SOL
        # ticket confirmed on TELEGRAM executed on the person's own account
        # and the day's ledger recorded nothing. The ask sits after every
        # other refusal and right before the order, on the FINAL size, so the
        # web door's earlier ask on the typed margin is a floor-safe pre-ask
        # (its 403 carries the reasons) and this is the exact one. Not asked
        # for the operator's shared executor, an auto confirm, or a person
        # with no enforce-mode envelope (stated in `order_authority`).
        _authority = self._own_account_order_authority(
            user_id, trade_id, idea, size_usd, executor)
        if _authority is not None and not _authority.ok:
            self._pending_pyramid.pop(trade_id, None)
            self._transition(AgentState.IDLE, f"authority refused {trade_id}")
            audit(trade_log,
                  f"Live execution REFUSED by the Authority Envelope: {trade_id}",
                  action="order_authority", result="DENY",
                  data={"trade_id": trade_id, "user_id": str(user_id),
                        "reasons": list(_authority.reasons)})
            return ("Trade REJECTED by your Authority Envelope: "
                    + "; ".join(str(r) for r in _authority.reasons)
                    + ". Nothing was placed.")

        # Seeded BEFORE the order, so a row this execute opens is not taken
        # for one the book already held (`_agent_open_ids`).
        if executor is getattr(self, "live_executor", None):
            self._agent_open_ids(executor)
        result = await executor.execute(
            idea, size_usd,
            order_type=idea.order_type,
            atr_value=stored_atr,
        )

        # A REFUSED order's notional comes back off the 24h ledger -- only the
        # spend THIS ask recorded (the web door's own pre-ask releases its
        # own), and never for an UNVERIFIED outcome: the venue may hold that
        # order, and a spend released for an order that filled is the loose
        # direction.
        if _authority is not None and _authority.recorded:
            from bot.core.confirm_result import outcome_unverified, placed_nothing
            from bot.guardian.order_authority import release_order_spend
            if not outcome_unverified(result) and placed_nothing(result):
                release_order_spend(str(user_id), trade_id)

        # Only record the trade if a LIVE position actually resulted.
        # Audit F-1: classification is centralized in live_executor next to the
        # return strings so the two cannot drift. The old prefix list here
        # missed "REFUSED:" / "EXECUTION BLOCKED:" / "Live execution blocked:"
        # and could not match emoji/HTML-prefixed strings, so blocked trades
        # were sealed to the audit chain as phantom live fills.
        from bot.core.live_executor import execution_indicates_failure, execution_outcome_unverified
        # THREE OUTCOMES. A refusal and an unverified submission both leave the
        # idea pending and announce no open (`live_failed` gates both); they
        # part below, where the chain and the learning row are written: a
        # refusal is sealed as EXECUTION_FAILED, and a submission the venue
        # confirmed neither way as EXECUTION_UNVERIFIED, because "failed" is a
        # claim about the venue nobody could make. The executor reconciles it
        # by client id on its next positions pass.
        live_unverified = execution_outcome_unverified(result)
        live_failed = execution_indicates_failure(result) or live_unverified

        if not live_failed:
            # Exchange is single source of truth — no paper duplicate.
            # Position count comes from get_exchange_position_count().
            invalidate_position_count_cache()
            # Re-entry cooldown: stamp the real fill on the SAME engine that
            # evaluates this user's next trade (risk_for routes per-user; shared
            # operator engine in default mode). No-op when the flag is off.
            try:
                self.risk_for(user_id).note_symbol_entry(idea.asset)
            except Exception:
                pass
            # C-05 FIX: only remove idea and ATR after successful execution
            self._drop_pending_idea(trade_id)
            self._pending_atr.pop(trade_id, None)
            # An OPEN is announced where the row is open: here for an order
            # that filled at confirm, on the monitor pass for a resting limit
            # that fills later (`_announce_agent_open`). Operator's book only.
            try:
                await self._announce_agent_open(executor, trade_id)
            except Exception as _open_exc:
                logger.debug("Agent open announcement skipped: %s", type(_open_exc).__name__)
            # Pyramid add filled — NOW move the existing position's SL to breakeven
            # (deferred from before execute() so a blocked/failed add never leaves
            # the existing winner sitting at breakeven with no rollback).
            if _is_pyramid_add:
                await self._pyramid_move_existing_sl_to_breakeven(
                    executor, idea.asset, trade_id)

        # EVERYTHING FROM HERE REPORTS WHAT HAPPENED, so it has to be told
        # which of the two happened. All of it sat at THIS indent — one level
        # out from the `if not live_failed:` above — so a blocked or failed
        # live entry produced three false claims at once: a tamper-evident
        # chain entry reading EXECUTED_LIVE, a learning record reading
        # TRADE_ACCEPTED_LIVE, and a state transition whose stated reason was
        # "live trade executed".
        #
        # The comment above that `if` describes this same bug being fixed one
        # layer down: the old prefix list "missed REFUSED: / EXECUTION
        # BLOCKED:" and "blocked trades were sealed to the audit chain as
        # phantom live fills". `execution_indicates_failure` cured the
        # CLASSIFICATION and nothing downstream ever consulted it — the
        # classifier was right and the seal never asked.
        #
        # None of the three is skipped on failure. An approved live entry that
        # did not fill is precisely what an audit chain exists to hold, and a
        # missing record is its own false claim. They carry the real outcome.
        #
        # `EXECUTION_FAILED`, deliberately not `REJECTED_*`: flight_recorder
        # files any outcome starting with REJECTED as a risk-gate rejection,
        # and the risk gate APPROVED this one. Naming the wrong cause is the
        # defect this is fixing, in a new place.
        _fail_reason = str(result)[:200] if live_failed else ""
        _outcome_word = ("EXECUTED_LIVE" if not live_failed
                         else "EXECUTION_UNVERIFIED" if live_unverified
                         else "EXECUTION_FAILED")

        # Seal decision to tamper-evident audit chain (Guardian Flight Recorder:
        # provenance-complete idea/risk). The order is placed by now, so a seal
        # that fails is said on the answer and logged, never raised over it.
        seal_note = _seal_on_chain("DECISION", trade_id, lambda: self.audit_chain.seal_decision(DecisionRecord(
            decision_id=trade_id, symbol=idea.asset,
            idea=_flight_idea(idea),
            risk=_flight_risk(recheck, size_usd=size_usd),
            macro={"risk_state": macro_ctx.risk_state, "multiplier": macro_ctx.size_multiplier},
            compliance={"granted": True, "locks_passed": compliance_decision.locks_passed},
            outcome=_outcome_word,
            is_paper=False,
        )))
        self._emit_policy_decision(recheck, trade_id, idea.asset, user_id)
        self._sync_flight_records()
        # Learning: log accepted trade decision
        self.learning.log_decision(
            symbol=idea.asset,
            direction=idea.direction.value,
            confidence=idea.confidence,
            # #35: persist the calibrator's apply-target so it trains on the same
            # field (falls back to confidence when unset).
            blended_confidence_raw=getattr(idea, "blended_confidence_raw", None) or 0.0,
            confidence_basis=confidence_basis(idea),
            confluence_score=idea.confluence_score,
            # this path is only reached in live mode (the returns above)
            mode=decision_mode(executor, live=True),
            entry_price=idea.entry_price,
            stop_loss=idea.stop_loss,
            take_profit=idea.take_profit,
            risk_reward=idea.risk_reward_ratio,
            position_size_usd=size_usd,
            # APPROVED stays true on both paths — the risk engine DID approve
            # this trade; the venue is what refused it. `decision` is the field
            # that says whether a position exists, and a trade that never
            # opened must not train the calibrator as one that did.
            risk_engine_result="APPROVED",
            checks_passed=recheck.checks_passed,
            checks_failed=[],
            decision=("TRADE_ACCEPTED_LIVE" if not live_failed
                      else "EXECUTION_UNVERIFIED" if live_unverified
                      else "EXECUTION_FAILED"),
            rejected_reason=_fail_reason,
            paper_trade_id=trade_id,
            confluence_votes=getattr(idea, "_confluence_votes", []),
        )
        self._transition(
            AgentState.IDLE,
            "live trade executed" if not live_failed
            else "live submission unverified" if live_unverified
            else "live execution failed")
        return result + seal_note

    def _bound_idea_side_maps(self) -> None:
        """Hold `_pending_atr` and `_pending_pyramid` to `_IDEA_SIDE_MAP_CAP`,
        oldest first, never a key whose idea is still pending. An idea still
        being analysed is the newest entry, so it is the last one this would
        reach."""
        from bot.utils.bounded import evict_oldest
        pending = self._pending_ideas
        evict_oldest(self._pending_atr, _IDEA_SIDE_MAP_CAP, keep=pending.__contains__)
        evict_oldest(self._pending_pyramid, _IDEA_SIDE_MAP_CAP, keep=pending.__contains__)

    def _expire_pending_ideas(self, now: Optional[datetime] = None) -> list:
        """Drop every pending idea older than ``CONFIG.pending_idea_ttl``, with
        its ATR, pyramid flag and manual margin, then bound the ATR and
        pyramid maps (`_bound_idea_side_maps`). The tick calls this every
        pass; it is a method so a test can drive the expiry without standing
        up a tick. Returns the expired ids."""
        now = now or datetime.now(UTC)
        idea_ttl = CONFIG.pending_idea_ttl
        expired_ids = [
            idea_id
            for idea_id, idea in self._pending_ideas.items()
            if (now - idea.timestamp).total_seconds() > idea_ttl
        ]
        for idea_id in expired_ids:
            expired_idea = self._drop_pending_idea(idea_id)
            self._pending_atr.pop(idea_id, None)  # clean up stored ATR
            self._pending_pyramid.pop(idea_id, None)  # L-02 FIX: clean up pyramid flag
            if expired_idea:
                audit(
                    trade_log,
                    f"Trade idea {idea_id} expired (TTL)",
                    action="ttl_expire",
                    result="EXPIRED",
                    data={"asset": expired_idea.asset, "age_seconds": (now - expired_idea.timestamp).total_seconds()},
                )
        self._bound_idea_side_maps()
        return expired_ids

    def _same_symbol_verdict(self, idea, symbol_key: str) -> str:
        """What an idea on a symbol the book already touches may become:
        ``"clear"`` (nothing on the symbol), ``"pyramid"`` (a same-direction add
        the confirm path halves) or ``"skip"`` (audited here, by name).

        LIVE MODE READS THE LIVE BOOK AND NOTHING ELSE. The shared paper book
        was the fallback whenever the live book held nothing on the symbol,
        and nothing in this build writes that book: what it holds in live mode
        is a paper position restored from before the account went live.
        Driven, a stale paper SHORT refused a live LONG as a "flip".

        A RESTING ORDER IS NOT A POSITION IN PROFIT. ``open_positions`` lists
        open AND ``pending_fill`` rows, and the add rule below measured "1R in
        profit" from the entry price, which for a resting limit is a price
        nothing has filled at. Driven: a BTC long limit resting at 95 with its
        stop at 93, the market at 97, read "1.00R profit" and a pyramid add
        was approved; the flag skips confirm's duplicate check, and the
        executor's own same-symbol guard counted only ``open`` rows, so a
        second order went out beside the resting one. A resting order on the
        symbol skips the idea now, and the executor refuses the second order
        as well.

        A HELD SYMBOL GETS NO ADD IN LIVE MODE. The executor holds one position
        per symbol and refuses a second whatever the engine decided, so the
        add was approved, offered on a card whose Take-it the executor then
        refused, and retried by auto-confirm every tick until the idea lapsed.
        The paper book keeps its add rules.
        """
        if CONFIG.is_live():
            _ex = getattr(self, "live_executor", None)
            rows = [lp for lp in (_ex.open_positions if _ex is not None else [])
                    if normalize_symbol(lp.symbol) == symbol_key]
            if not rows:
                return "clear"
            resting = [lp for lp in rows if lp.status == "pending_fill"]
            if resting:
                audit(scan_log,
                      f"Signal skipped: an order on {idea.asset} is still resting "
                      f"(trade {resting[0].trade_id}); a second order is not "
                      "placed beside it",
                      action="resting_order_on_symbol", result="SKIPPED",
                      data={"symbol": idea.asset, "trade_id": resting[0].trade_id})
                return "skip"
            if len(rows) >= 2:
                audit(scan_log, f"Signal skipped: max 2 positions on {idea.asset}",
                      action="pyramid_maxed", result="SKIPPED")
                return "skip"
            held = rows[0]
            held_dir = _direction_word(held.direction)
            idea_dir = _direction_word(idea.direction)
            if held_dir != idea_dir:
                audit(scan_log,
                      f"Flip BLOCKED: {idea.asset} {held_dir} -> {idea_dir} "
                      "(auto-flip disabled)",
                      action="flip_blocked", result="SKIPPED",
                      data={"confidence": idea.confidence, "existing": held_dir,
                            "proposed": idea_dir})
                return "skip"
            audit(scan_log,
                  f"Signal skipped: {idea.asset} is held {held_dir} (trade "
                  f"{held.trade_id}); a live account holds one position per "
                  "symbol, so no add is offered",
                  action="pyramid_live_one_per_symbol", result="SKIPPED",
                  data={"symbol": idea.asset, "trade_id": held.trade_id})
            return "skip"

        # Paper mode: the shared paper book, with the add rules below.
        # Rules: max 2 entries per symbol, same direction adds require
        # 1R profit + 70% confidence. Opposite direction is blocked (no
        # auto-flip).
        existing_positions = []  # list of (position, is_live)
        if hasattr(self, 'portfolio'):
            for pp in self.portfolio.open_positions:
                pp_key = normalize_symbol(pp.asset)
                if pp_key == symbol_key:
                    existing_positions.append((pp, False))

        is_pyramid_add = False
        if existing_positions:
            # Max 2 entries per symbol
            if len(existing_positions) >= 2:
                audit(scan_log, f"Signal skipped: max 2 positions on {idea.asset}",
                      action="pyramid_maxed", result="SKIPPED")
                return "skip"

            pos, is_live = existing_positions[0]
            pos_dir = _direction_word(pos.direction)
            idea_dir = _direction_word(idea.direction)

            same_direction = (pos_dir.upper() == idea_dir.upper())

            if same_direction:
                # ── Same direction: pyramid add ──
                # Condition 1: confidence >= 70%, MEASURED.
                #
                # `0.70` is on the RAW scale, like every confidence floor here,
                # and `idea.confidence` is whatever the calibration curve left
                # on the field. Driven: a measured blend of 0.82 with a curve
                # applied reads 0.31 and every pyramid add is skipped; and a
                # hand-typed ticket, whose 1.0 `build_manual_idea` STAMPS,
                # cleared this gate on a figure nobody measured -- which is
                # `_high_conviction_margin`'s recorded defect one gate over,
                # on an ADDITION to risk on a position already open.
                #
                # A stamp and an unreadable confidence do not pyramid. That is
                # fail-closed and it is the right direction: the caller keeps
                # the position they have, and the reason names which it was.
                from bot.core.signal_confidence import displayed_confidence
                _pyr_conf = displayed_confidence(idea)
                if not _pyr_conf.clears(0.70):
                    audit(scan_log,
                          f"Pyramid skipped: confidence {_pyr_conf.text()} "
                          f"({_pyr_conf.basis}) < score 70 for {idea.asset}",
                          action="pyramid_low_conf", result="SKIPPED")
                    return "skip"

                # Condition 2: existing position is at least 1R in profit
                entry_px = pos.entry_price
                sl_px = pos.stop_loss if hasattr(pos, 'stop_loss') else getattr(pos, 'stop_loss', 0)
                initial_risk = abs(entry_px - sl_px) if sl_px else 0
                current_price = idea.entry_price  # new signal's entry = current price
                if pos_dir.upper() == "LONG":
                    unrealized = current_price - entry_px
                else:
                    unrealized = entry_px - current_price

                r_achieved = unrealized / initial_risk if initial_risk > 0 else 0
                if initial_risk <= 0 or unrealized < initial_risk:
                    audit(scan_log,
                          f"Pyramid skipped: {idea.asset} only {r_achieved:.2f}R in profit (need 1R)",
                          action="pyramid_insufficient_profit", result="SKIPPED")
                    return "skip"

                # All conditions met — flag as pyramid add
                is_pyramid_add = True
                audit(scan_log,
                      f"Pyramid APPROVED: {idea.asset} {r_achieved:.2f}R profit, "
                      f"conf {_pyr_conf.text()} ({_pyr_conf.basis})",
                      action="pyramid_approved", result="APPROVED",
                      data={"r_achieved": round(r_achieved, 2),
                            "confidence": _pyr_conf.value,
                            "confidence_basis": _pyr_conf.basis})
            else:
                # ── Opposite direction: NEVER auto-flip ──
                # Don't automatically close and reverse positions.
                # Skip the idea — user must manually close first.
                audit(scan_log, f"Flip BLOCKED: {idea.asset} {pos_dir} -> {idea_dir} (auto-flip disabled)",
                      action="flip_blocked", result="SKIPPED",
                      data={"confidence": idea.confidence, "existing": pos_dir, "proposed": idea_dir})
                return "skip"

        return "pyramid" if is_pyramid_add else "clear"

    def _drop_pending_idea(self, trade_id: str):
        """Take an idea off the book, and with it the manual margin the ticket
        carried and the size factor its signal carried: their lifetime is the
        idea's. Every site where an idea
        leaves `_pending_ideas` goes through here (a test walks the module),
        so a refusal that keeps the idea keeps its margin, and a placement, a
        rejection, an expiry, a duplicate suppression or a kill-switch clear
        cannot leave a size behind for an idea that is gone. Returns the idea,
        or None when none was pending under that id."""
        idea = self._pending_ideas.pop(trade_id, None)
        margins = getattr(self, "_manual_margin_override", None)
        if isinstance(margins, dict):
            margins.pop(trade_id, None)
        factors = getattr(self, "_signal_size_factor", None)
        if isinstance(factors, dict):
            factors.pop(trade_id, None)
        return idea

    def reject_trade(self, trade_id: str) -> str:
        """Human explicitly rejects a pending idea."""
        idea = self._drop_pending_idea(trade_id)
        self._pending_atr.pop(trade_id, None)  # clean up stored ATR
        self._pending_pyramid.pop(trade_id, None)  # C2-30 FIX: clean up pyramid flag
        if idea:
            audit(
                trade_log,
                f"Trade manually rejected: {trade_id}",
                action="human_reject",
                result="REJECTED",
            )
            return "Trade REJECTED."
        return "Trade not found."

    async def force_scan(self, max_symbols: int | None = None, lightweight: bool = False) -> dict:
        """Single-flight guard around a force-scan cycle.

        ``max_symbols`` caps how many scanned signals get ANALYZED this cycle.
        Interactive callers (the "Latest Signal" button) pass a small cap so the
        heavy per-symbol analysis (OHLCV + order-flow + MTF fetches, serialized
        by the exchange rate limiter) can't hang the Telegram handler for
        minutes on the wide ~200-symbol universe. None = analyze all (the
        background/operator deep scan).

        With PTB concurrent_updates ON, two Telegram updates can enter here at
        once (two 'Latest Signal' taps, or a tap + /forcescan). Both would clear
        and repopulate _pending_ideas and double the scan/LLM/exchange load, so
        the second caller joins the first (below), and a caller who finds the
        periodic tick holding the lock is told the scan was skipped. The checks
        and the task's creation have no await between them, so the guard is
        atomic on single-threaded asyncio.
        """
        # THE SECOND CALLER JOINS. It used to be handed a zero-count dict
        # marked "skipped", which no reader looked at: /forcescan printed
        # "Signals found: 0" and the Latest Signal tap "No trade setups found"
        # while a scan was in fact running. A caller who arrives now waits for
        # that scan and gets its result, marked ``joined``. The scan is a task
        # that holds the lock for its whole run, so a caller who stops waiting
        # (the tap's timeout) neither cancels it nor lets a second one start.
        running = getattr(self, "_force_scan_task", None)
        if (running is not None and not running.done()
                and running.get_loop() is asyncio.get_running_loop()):
            audit(system_log, "Force scan joined the one in progress",
                  action="force_scan", result="JOINED")
            return {**(await asyncio.shield(running)), "joined": True}
        if self._scan_lock.locked():
            audit(system_log, "Force scan skipped — scan already in progress",
                  action="force_scan", result="SKIPPED_INFLIGHT")
            return {"signals": 0, "ideas": 0, "auto_confirmed": 0,
                    "pending": len(self._pending_ideas), "cleared_pending": 0,
                    "skipped": "scan_already_running"}

        async def _run() -> dict:
            async with self._scan_lock:
                return await self._force_scan_locked(
                    max_symbols=max_symbols, lightweight=lightweight)

        task = asyncio.get_running_loop().create_task(_run())
        self._force_scan_task = task
        return await asyncio.shield(task)

    async def _force_scan_locked(self, max_symbols: int | None = None, lightweight: bool = False) -> dict:
        """Force an immediate scan cycle, bypassing cooldown and pending gates.

        Called by /forcescan command. Clears pending ideas, resets cooldown,
        and runs a full scan-analyze cycle. Returns a summary dict. ``max_symbols``
        caps the number of signals analyzed (interactive callers pass a small
        value to stay responsive on the wide universe).
        """
        audit(system_log, "Force scan triggered", action="force_scan", result="START")

        # Clear gates that would block a normal tick: the ENGINE's pending
        # ideas. This cleared the whole dict, so an operator pressing
        # /forcescan destroyed every person's pending ticket and card, and
        # each of their Confirm buttons then answered "not found".
        _engine_ids = self._engine_pending_ids()
        old_pending = len(_engine_ids)
        for _eid in _engine_ids:
            self._drop_pending_idea(_eid)
            self._pending_atr.pop(_eid, None)
            self._pending_timing.pop(_eid, None)
            self._pending_turn.pop(_eid, None)
            self._pending_pyramid.pop(_eid, None)
        self._engine_idea_ids.clear()
        self._cooldown_until = 0.0

        # Run scan. Off the gateway loop when this engine has the lane
        # (every real engine does). A host that only borrowed this method
        # for a unit test keeps the inline call: it has no lane, and the
        # scan it stubbed is not the three-minute batch.
        _off = getattr(self, "_off_gateway_loop", None)
        _beat = getattr(self, "_scan_heartbeat_while", None)
        _hb_stop: asyncio.Event | None = None
        _hb: asyncio.Task | None = None
        if callable(_beat):
            self._scan_batch_running = True
            _hb_stop = asyncio.Event()
            _hb = asyncio.create_task(self._scan_heartbeat_while(_hb_stop))
        self._transition(AgentState.SCANNING, "force scan")
        try:
            try:
                if callable(_off):
                    signals = await _off(lambda: self.scanner.scan())
                else:
                    signals = await self.scanner.scan()
                self._last_scan_signals = signals or []
                _remember = getattr(self, "_remember_gateway_scan", None)
                if callable(_remember):
                    _remember(signals)
            except Exception as exc:
                self._transition(AgentState.IDLE, "force scan error")
                return {"error": str(exc), "signals": 0, "ideas": 0}

            if not signals:
                self._transition(AgentState.IDLE, "force scan: no signals")
                return {"signals": 0, "ideas": 0, "cleared_pending": old_pending}

            # Interactive cap: analyze only the top-N (scanner already ranked by
            # allocation), keeping the button responsive. The full sweep still runs
            # in the autonomous loop.
            if max_symbols and max_symbols > 0 and len(signals) > max_symbols:
                signals = signals[:max_symbols]

            # Analyze (bounded concurrency, same as the autonomous tick)
            self._transition(AgentState.ANALYZING, "force scan analyzing")
            if callable(_off):
                results = await _off(lambda: self._analyze_signals_batched(
                    signals, lightweight=lightweight))
            else:
                results = await self._analyze_signals_batched(
                    signals, lightweight=lightweight)
        finally:
            if _hb is not None and _hb_stop is not None:
                await self._end_scan_batch(_hb_stop, _hb)

        registered: list = []
        for idea in results:
            if idea and clears_confidence_floor(idea):
                self._register_engine_idea(idea)
                registered.append(idea)
        ideas_found = len(registered)

        # PUBLISHED AS THE TICK PUBLISHES, OR SAID WHY NOT. A force scan's ideas
        # were registered and never published: the proactive monitor alerted
        # them, while the outcome ledger and the website stream -- which the
        # tick feeds through `_publish_engine_ideas` -- never heard of them. A
        # lightweight scan's ideas are a card for the person who tapped, read
        # from the candles alone, and are not published as the engine's calls.
        unpublished_why = None
        if lightweight:
            unpublished_why = "lightweight analysis (technicals only)"
            if registered:
                audit(scan_log,
                      f"Force scan: {len(registered)} idea(s) not published — {unpublished_why}",
                      action="force_scan_publish", result="NOT_PUBLISHED",
                      data={"ideas": [i.id for i in registered], "why": unpublished_why})
        elif registered:
            from bot.core import board_trend_gate
            await board_trend_gate.prepare(self, registered)
            self._publish_engine_ideas(registered)

        # Auto-confirm through the tick's own selection and the tick's own loop.
        # The inline copy that stood here had already drifted from the tick's:
        # it counted any answer `confirm_trade` gave as a confirm and swallowed
        # a raise with no record.
        from bot.config import RUNTIME
        auto_threshold = RUNTIME.auto_confirm_threshold
        _force_refusal = None
        _force_suppressed: list = []
        auto_skipped = None
        if lightweight:
            # Nothing a technicals-only read produced is placed unattended. The
            # stamp on each idea makes the tick's batch refuse them too.
            auto_skipped = ANALYSIS_LIGHTWEIGHT
            _pairs: list = []
            audit(trade_log, "Force scan: auto-confirm not run — lightweight analysis",
                  action="auto_confirm", result="SKIPPED_LIGHTWEIGHT",
                  data={"ideas": ideas_found})
        else:
            _pairs = self._auto_confirm_batch(auto_threshold)
            # The same refusal the tick reads, asked before the loop so a live
            # /forcescan with no eligibility record runs no confirm pipeline.
            # The Lock-5 mint refuses these confirms on its own; this only
            # saves the work and records why.
            if _pairs and CONFIG.is_live():
                _force_refusal = self._autonomous_live_refusal()
                if _force_refusal is not None:
                    _force_suppressed = _pairs
                    self._suppress_autonomous_live(_pairs, _force_refusal, auto_threshold)
                    _pairs = []
        tally = await self._run_auto_confirm_pairs(
            _pairs, door="force_scan", auto_threshold=auto_threshold,
            confirm=lambda tid: self.confirm_trade(tid, user_id="auto"))

        self._transition(AgentState.IDLE, "force scan complete")

        summary = {
            "signals": len(signals),
            "ideas": ideas_found,
            # Orders PLACED (filled, or a limit resting): the confirms that
            # opened something. A refusal is not a confirm.
            "auto_confirmed": tally["placed"] + tally["resting"],
            "auto_resting": tally["resting"],
            "auto_refused": tally["refused"],
            "auto_unverified": tally["unverified"],
            "auto_errored": tally["errored"],
            "auto_deferred": tally["deferred"],
            "auto_confirm_skipped": auto_skipped,
            # Ideas that cleared the bar and were NOT confirmed because a live
            # order with no human tap is refused, and the sentence saying why:
            # "Auto-confirmed: 0" alone reads as "nothing cleared the bar".
            "auto_withheld": len(_force_suppressed),
            "auto_withheld_why": _force_refusal if _force_suppressed else None,
            "unpublished_why": unpublished_why if registered else None,
            "pending": len(self._pending_ideas),
            "cleared_pending": old_pending,
        }
        audit(system_log, f"Force scan complete: {summary}",
              action="force_scan", result="OK", data=summary)
        return summary

    async def _fetch_prices_by_category(self, positions) -> dict[str, float]:
        """Fetch ticker prices using the correct exchange per asset category.

        Splits positions into spot (Crypto) and futures (Metal/Commodity/ETF/etc.)
        groups and fetches from the appropriate exchange in parallel.
        """
        spot_syms = []
        futures_syms = []
        for p in positions:
            sym = p.asset if hasattr(p, "asset") else p.symbol
            cat = _classify_symbol(sym)
            if cat != "Crypto":
                futures_syms.append(sym)
            else:
                spot_syms.append(sym)

        prices: dict[str, float] = {}

        async def _fetch_spot():
            if not spot_syms:
                return {}
            ex = await self.scanner._get_exchange()
            tickers = await ex.fetch_tickers(spot_syms)
            return {s: float(t.get("last", 0)) for s, t in tickers.items()}

        async def _fetch_futures():
            if not futures_syms:
                return {}
            ex = await self.scanner._get_futures_exchange()
            tickers = await ex.fetch_tickers(futures_syms)
            return {s: float(t.get("last", 0)) for s, t in tickers.items()}

        results = await asyncio.gather(
            _fetch_spot(), _fetch_futures(), return_exceptions=True
        )
        for r in results:
            if isinstance(r, dict):
                prices.update(r)
            elif isinstance(r, Exception):
                logger.debug("Price fetch error: %s", r)

        return prices

    async def _evaluate_live_smart_exits(self, executor) -> None:
        """Auto-close LIVE positions whose thesis has invalidated, at market,
        instead of letting them ride to the exchange stop-loss.

        Runs the SAME smart-exit checks the paper path already applies in
        ``_check_paper_positions`` — time stop, signal-hold limit, VWAP-reversion
        done/failed, volume-signal decay — against the executor's open positions,
        and closes a fired position at market via ``executor.close_position``.

        Runs only while ``CONFIG.time_stop.enabled`` AND
        ``CONFIG.time_stop.live_auto_close_enabled`` are both true; its default
        lives in bot/config.py alone (this said OFF over a flag that ships ON).
        Fail-open throughout: any error is swallowed so this can never disrupt
        the SL/TP monitoring that runs alongside it. Never bypasses the risk
        engine — it only ever CLOSES an existing position.
        """
        cfg = CONFIG.time_stop
        if not (cfg.enabled and cfg.live_auto_close_enabled):
            return
        try:
            from bot.core.smart_exits import (
                should_time_exit,
                check_signal_hold_limit,
                check_vwap_reversion_exit,
                should_volume_decay_exit,
            )
            prices: dict = {}
            try:
                if self.ws_feed.is_connected():
                    prices = self.ws_feed.get_prices(
                        max_age_sec=CONFIG.execution.ws_max_tick_age_sec) or {}
            except Exception:
                prices = {}

            from bot.core.time_exits import r_multiple_now, thesis_recorded
            _awaiting = getattr(executor, "awaiting_reconcile", None)
            for pos in list(getattr(executor, "_positions", {}).values()):
                if getattr(pos, "status", "") != "open":
                    continue
                # A row whose true state waits on reconcile (reset from
                # "closing", or read from the backup) is not closed on local
                # evidence here either: the executor's own stop/target check
                # already defers it, and a smart exit is the same close order.
                if callable(_awaiting) and _awaiting(pos.trade_id):
                    continue
                # A position adopted with no recorded strategy carries the
                # dataclass defaults, and the rules below are keyed on them:
                # driven, one somebody opened by hand was closed at +2R at 16h
                # on a momentum signal nobody assigned it. Adopted positions
                # are never force-closed (the operator's decision, 2026-09-24);
                # its stop and target still apply. `time_exits` is the one
                # reading, and the position cards ask it too.
                if not thesis_recorded(pos):
                    continue
                # The mark the executor's own monitor pass read for this
                # symbol a moment ago (`pass_mark`), the price its stop and
                # target check just used; a fresh WS tick when it has none.
                # The WS feed carries only the symbols somebody subscribed
                # (BTC, ETH and SOL at start, and paper positions), so on WS
                # alone every other live position had no price and skipped
                # every rule below, which the time-exit line on its card says
                # will close it.
                price = None
                _mark = getattr(executor, "pass_mark", None)
                if callable(_mark):
                    price = _mark(pos.symbol)
                if not price:
                    price = price_on_record(prices.get(pos.symbol))
                if not price or pos.entry_price <= 0:
                    continue

                hold_h = (datetime.now(UTC) - entered_at(pos)).total_seconds() / 3600.0
                candles_held = int(hold_h)  # 1H candles
                # R-multiple denominator is the INITIAL risk taken at entry, not
                # the live ratcheted stop: a winner whose stop has trailed to
                # breakeven has entry-minus-stop ≈ 0, which read as R=0 and made
                # the time/hold exits below force-close a real runner.
                # `r_mult = ... if risk > 0 else 0.0` was not a guard: 0.0 is a
                # MEASURED value to every rule below -- a flat trade -- and
                # should_time_exit / check_signal_hold_limit /
                # should_volume_decay_exit all close on a flat trade that has
                # been held long enough. A position whose 1R we cannot compute
                # (an adopted orphan with no stop, a record with no trailing
                # state) was therefore force-closed at market on the strength
                # of a number nobody measured.
                r_mult = r_multiple_now(pos, price)

                sig = getattr(pos, "signal_type", "momentum_confluence")
                stype = getattr(pos, "strategy_type", "swing")

                should_exit, reason = False, ""
                if r_mult is None:
                    # NOT self.risk.record_warning(): that feeds the
                    # warning-rate breaker, which trips after five of the same
                    # key in an hour. A persistent orphan would fire this every
                    # tick and halt ENTRIES for a condition that is only "the
                    # R-based exits are inert on this one position" -- a
                    # heuristic driving a verdict, the thing this batch removes.
                    # Log once per symbol per process instead.
                    _seen: set = getattr(self, "_r_unknown_logged", None) or set()
                    self._r_unknown_logged = _seen
                    if pos.symbol not in _seen:
                        _seen.add(pos.symbol)
                        logger.info(
                            "Smart exits inert for %s: 1R is unknown (no stop and "
                            "no trailing initial_risk), so time/hold/volume-decay "
                            "rules are skipped rather than run against a 0.0R that "
                            "was never measured. The stop-loss check still applies.",
                            pos.symbol)
                else:
                    should_exit, reason = should_time_exit(stype, candles_held, r_mult)
                    if not should_exit:
                        should_exit, reason = check_signal_hold_limit(sig, hold_h, r_mult)
                    if not should_exit:
                        should_exit, reason = should_volume_decay_exit(sig, candles_held, r_mult)
                if not should_exit:
                    # The VWAP THIS position's analysis read, recorded on it
                    # when it opened and saved with its row. It lived in one
                    # engine dict keyed by symbol: another account's confirm
                    # on the symbol replaced it, and a restart emptied it.
                    vwap = price_on_record(getattr(pos, "entry_vwap", None))
                    if vwap is not None:
                        should_exit, reason = check_vwap_reversion_exit(
                            sig, price, vwap, pos.direction, pos.entry_price)

                if not should_exit:
                    continue

                audit(trade_log, f"Live smart-exit auto-close: {pos.symbol} — {reason}",
                      action="live_smart_exit", result="CLOSING",
                      data={"symbol": pos.symbol,
                            "r_multiple": (None if r_mult is None
                                           else round(r_mult, 2)),
                            "hold_hours": round(hold_h, 1), "signal_type": sig,
                            "strategy_type": stype})
                try:
                    # close_position signals failure by RETURN VALUE; this
                    # used to discard the answer and notify "closed" for a
                    # rejected close and for one the venue kept open.
                    from bot.core.order_state import flatten_outcome
                    _answer = await executor.close_position(
                        pos.trade_id, reason=f"smart_exit:{reason[:48]}")
                    _outcome = flatten_outcome(_answer)
                    if _outcome == "closed":
                        audit(trade_log, f"Live smart-exit closed {pos.symbol}: {reason}",
                              action="live_smart_exit", result="CLOSED",
                              data={"symbol": pos.symbol})
                        _note = f"Smart-exit closed {pos.symbol}: {reason}"
                    elif _outcome == "failed":
                        audit(trade_log,
                              f"Live smart-exit close FAILED for {pos.symbol}: {reason}",
                              action="live_smart_exit", result="CLOSE_FAILED",
                              data={"symbol": pos.symbol, "close_msg": _answer})
                        _note = (f"🚨 Smart-exit close FAILED for {pos.symbol} — the "
                                 f"position is still OPEN.\n{_answer}")
                    else:
                        audit(trade_log,
                              f"Live smart-exit did NOT complete for {pos.symbol}: {reason}",
                              action="live_smart_exit", result="NOT_CLOSED",
                              data={"symbol": pos.symbol, "close_msg": _answer})
                        # One bucket, two truths: kept open in whole or in
                        # part, OR not this request's to close (already
                        # closed, or closing under another path that won the
                        # per-trade lock). Quote the answer; do not assert
                        # "kept open" over a position another path closed.
                        _note = (f"🚨 Smart-exit DID NOT COMPLETE for {pos.symbol} — not "
                                 f"closed by this request (kept open, or already closed "
                                 f"or closing under another path); close_position "
                                 f"answered:\n{_answer}")
                    try:
                        await self._announce_executor_message(executor, "close", _note)
                    except Exception as nexc:
                        logger.debug("Smart-exit notify failed: %s", nexc)
                except Exception as cexc:
                    audit(system_log,
                          f"Live smart-exit close failed for {pos.symbol}: {cexc}",
                          action="live_smart_exit", result="ERROR")
        except Exception as exc:
            system_log.debug("Live smart-exit evaluation failed: %s", exc)

    def _publish_engine_ideas(self, ideas: list) -> None:
        """Publish the engine's scan ideas as calls, once per call.

        An idea lapses untaken after PENDING_IDEA_TTL, and the next scan reads
        the same closed candles and the same cached thesis and emits the same
        setup under a new id. Each of those was published as a new call: a new
        ledger row scored on its own, a new website row, a new copy push, a new
        public thesis event. `publish_signals` records a row as a call only
        when the engine has no PENDING call on that market in that direction,
        and says which call each other row re-offers; the idea carries that key
        (`repeat_of`), so the public surfaces say the call once. The idea
        itself stays in the pending book and its private alert is unchanged:
        it is a live offer with a live button.
        """
        reoffers: dict = {}
        try:
            # Recorded as well as pushed, so the engine can say later what
            # became of each one (signal_outcomes).
            from bot.core.signal_outcomes import ENGINE
            from bot.core.signal_outcomes import publish_signals as _publish_signals
            reoffers = _publish_signals(
                _build_signal_sync_payloads(ideas, self._outcome_regime), producer=ENGINE)
        except Exception as _sig_sync_exc:
            logger.debug("Signal stream sync skipped: %s", type(_sig_sync_exc).__name__)
        calls = []
        for idea in ideas:
            call = reoffers.get(idea.id)
            if call is not None:
                idea.repeat_of = call
            else:
                calls.append(idea)
        # Public mind-stream: each fresh CALL's thesis (capped at five), at the
        # one reading its signal-stream row publishes (`thesis_event`).
        try:
            from bot.core.agent_feed import FEED, thesis_event
            for _fi in calls[:5]:
                FEED.emit("thesis", **thesis_event(_fi))
        except Exception as _feed_exc:
            logger.debug("Agent feed thesis events skipped: %s", type(_feed_exc).__name__)
        # AudaceFi dry run (bot/integrations/audacefi): the same fresh calls,
        # never a re-offer. OFF unless AUDACEFI_DRY_RUN_ENABLED is set, and
        # then it maps the SOL calls, saves them, and sends to the loopback
        # gateway on a thread of its own -- this method runs in the loop. It
        # places nothing; its package cannot import this module.
        try:
            from bot.integrations.audacefi.publisher import schedule_audacefi_dry_run
            schedule_audacefi_dry_run(calls)
        except Exception as _audace_exc:
            logger.warning("AudaceFi dry-run publish skipped (%s)", type(_audace_exc).__name__)

    def _register_engine_idea(self, idea: TradeIdea) -> None:
        """Put one of the ENGINE's own scan ideas into the pending book.

        It replaces the engine's pending idea for the same asset, and nobody
        else's: a person's ticket or analysis for that asset is theirs, and
        the dedup used to pop whatever entry matched, so a trader's Confirm
        answered "not found" because the engine had scanned the same coin.
        """
        key = normalize_symbol(idea.asset)
        for eid in list(self._engine_pending_ids()):
            existing = self._pending_ideas.get(eid)
            if existing is not None and normalize_symbol(existing.asset) == key:
                self._drop_pending_idea(eid)
                self._pending_atr.pop(eid, None)
                self._pending_pyramid.pop(eid, None)  # C2-31: no stale pyramid flag
                self._engine_idea_ids.discard(eid)
                break
        self._pending_ideas[idea.id] = idea
        self._engine_idea_ids.add(idea.id)

    def _engine_pending_ids(self) -> set:
        """The engine's own ideas still pending. Pruned here, because an idea
        leaves the book by many doors (a confirm, a skip, the TTL sweep) and
        none of them need to know this set exists."""
        ids = getattr(self, "_engine_idea_ids", None)
        if ids is None:
            return set()
        ids.intersection_update(self._pending_ideas)
        return set(ids)

    def _adapt_auto_confirm_threshold(self) -> None:
        """Move the auto-confirm bar on the recent win rate of the record of
        the mode the engine runs in.

        PAPER: `self.portfolio._history`, the paper book, in both directions,
        as it always was. LIVE: the operator engine's realized window of
        priced live closes (`RiskEngine.recent_live_closes`, fed on every live
        close and seeded from the closed-trade record at boot), and TIGHTEN
        ONLY: a losing streak raises the bar one step per tick toward the cap,
        and a winning streak never lowers it. The operator's decision
        (2026-09-25): the loosening direction changes which real-money orders
        execute without a human, and the raising one is the direction every
        other live control takes.

        The block used to read the paper book in BOTH modes. In live mode
        nothing writes that book, so a fresh live deploy never moved the bar,
        and what the book HOLDS is whatever paper trading left there before
        the account went live: driven, ten paper closes at 80% walked a live
        bar from 0.85 to the 0.60 floor in five ticks, on a record no live
        trade was in. That is RC-2026-021 one book over.
        """
        # ── Adaptive Confidence Threshold ──
        from bot.config import RUNTIME
        if not CONFIG.adaptive.adaptive_threshold_enabled:
            return
        try:
            live = bool(CONFIG.is_live())
            lookback = CONFIG.adaptive.adaptive_threshold_lookback
            if live:
                outcomes = [p > 0 for p in self.risk.recent_live_closes(lookback)]
            else:
                recent_trades = self.portfolio._history[-lookback:]
                outcomes = [t.pnl > 0 for t in recent_trades if t.closed_at is not None]
            if len(outcomes) < 5:
                return
            recent_wr = sum(outcomes) / len(outcomes)

            # RC-2026-021. This was three inline branches, and
            # two of them could move the threshold the WRONG WAY:
            # `min(cap, cur + 0.05)` LOWERS a threshold above the
            # cap, so the "losing streak, be more selective" branch
            # walked a disabled 1.00 down to 0.90 in a single tick
            # and switched auto-confirm back on for the operator
            # who had just lost five trades. The winning branch
            # walked it to 0.60 more slowly. `.env.example` ships
            # 1.0, `/autoconfirm off` writes 1.0, and config.py
            # documents 1.0 as DISABLE -- all three were undone on
            # a timer by a feature with no knob in .env.example.
            new_thresh = next_auto_confirm_threshold(
                RUNTIME.auto_confirm_threshold, recent_wr,
                high_wr=CONFIG.adaptive.adaptive_threshold_high_wr,
                low_wr=CONFIG.adaptive.adaptive_threshold_low_wr,
                floor=CONFIG.adaptive.adaptive_threshold_min,
                cap=CONFIG.adaptive.adaptive_threshold_max,
                tighten_only=live,
            )
            # None means DISABLED, or nothing to move: not a value to write
            # back. Writing anything at all is what undid the switch.
            if new_thresh is not None and \
                    new_thresh != RUNTIME.auto_confirm_threshold:
                audit(system_log,
                      f"Adaptive threshold: {RUNTIME.auto_confirm_threshold:.2f} → {new_thresh:.2f} "
                      f"(WR={recent_wr:.0%} over last {len(outcomes)} "
                      f"{'live' if live else 'paper'} closes)",
                      action="adaptive_threshold", result="ADJUSTED")
                RUNTIME.auto_confirm_threshold = new_thresh
        except Exception:
            pass  # fail-open

    @staticmethod
    def _autonomous_live_refusal() -> Optional[str]:
        """Why a live order with no human confirm may not be placed, or None.

        The flag first, then the eligibility record for the running strategy
        (`bot/core/live_eligibility.py`). Every state but `eligible` refuses,
        and so does a reading that raises. The caller decides it is in live
        mode; this reads nothing about the mode.
        """
        if not CONFIG.auto_confirm_live_enabled:
            return "AUTO_CONFIRM_LIVE_ENABLED is off"
        try:
            from bot.core.live_eligibility import read_eligibility
            elig = read_eligibility()
        except Exception as exc:  # noqa: BLE001 -- a failed read refuses
            return f"the eligibility record could not be read ({type(exc).__name__})"
        return None if elig.eligible else elig.reason

    @staticmethod
    def _suppress_autonomous_live(ideas, why: str, threshold: float) -> None:
        """Audit each idea a live auto-confirm will not place, and why."""
        for tid, tidea in ideas:
            audit(trade_log,
                  f"Auto-confirm SUPPRESSED in live mode for "
                  f"{getattr(tidea, 'asset', '?')}: {why}. The Confirm button "
                  f"on its card is the door.",
                  action="auto_confirm", result="SUPPRESSED_LIVE",
                  data={"trade_id": tid,
                        "confidence": getattr(tidea, "confidence", None),
                        "threshold": threshold, "why": why})

    def _auto_confirm_batch(self, auto_threshold: float) -> list:
        """The (trade_id, idea) pairs this tick may auto-confirm.

        EXTRACTED SO IT CAN BE DRIVEN. `_tick` is 434 lines behind a scanner,
        an analyzer and an exchange, so the only instrument available over
        this selection was a source scan -- and a scan cannot see
        reachability, which is the one thing it was being asked about. The
        mutation that proved it kept the call and appended `or True` to its
        condition: the literal survives, the ordering survives, and every
        hand-typed ticket auto-executes again. That is this repo's recorded
        `if False:` pair, met from the author's side. `force_scan` is driven
        end to end; this is what gives the tick the same footing.

        A CONFIDENCE THAT IS NOT A MEASUREMENT IS NOT A LICENCE TO SKIP THE
        HUMAN. `_pending_ideas` is not only the autonomous book: every
        hand-typed ticket goes through it too (`register_manual_idea`, from
        `/trade` and the web's propose route), and `build_manual_idea` stamps
        `confidence=1.0` on each one -- nothing measured that, it is the
        value that clears every bar. With no reading in the way, a ticket
        whose card had just been sent with a Confirm button and a co-pilot
        review was executed under `user_id="auto"` on the OPERATOR account,
        with the per-user strategy gate skipped (`if user_id and user_id !=
        "auto"`) and the `is_manual` reduced-checks concession applied -- a
        concession made BECAUSE a human is looking at the card.

        IT WAS A RACE AND IS NOW THE ORDINARY CASE. `_tick` used to return
        early while ANYTHING was pending (C2-26) and `_force_scan_locked`
        cleared the whole dict, so a ticket merely sitting there blocked the
        tick for every account or was destroyed by the button, and only one
        registered DURING a cycle's scan/analyze window reached this loop.
        Both now read only the engine's own ideas (`_engine_pending_ids`), so
        a person's ticket, card and analysis sits beside a running tick on
        every pass -- which is why this selection reads ownership FIRST: a
        person's /scan idea carries a measured confidence, passes the stamp
        reading, and would otherwise be executed under `user_id="auto"` on
        the operator account the first tick after it was shown with a
        Confirm button. `.env.example` says in as many words that "a regular
        user's trade is NEVER auto-confirmed" and `chat_runtime`'s door rule
        tells the model that "`register_manual_idea` places nothing"; this
        is what makes both sentences true.
        """
        if auto_confirm_is_disabled(auto_threshold):
            return []
        # The engine's OWN ideas only. A person's ticket, card or analysis is
        # theirs to confirm, whatever its confidence reads -- and executing it
        # here would place it under `user_id="auto"` on the operator account.
        # `_auto_confirm_suppressed` stays as the reading of the idea itself.
        engine_ids = self._engine_pending_ids()
        pairs = [(tid, tidea) for tid, tidea in list(self._pending_ideas.items())
                 if tid in engine_ids
                 and self._auto_confirm_gate_value(tidea) >= auto_threshold
                 and not self._auto_confirm_suppressed(tid, tidea)]
        # Crypto keeps the slots. Equities in the same batch are confirmed
        # only after the crypto ideas, and only if a slot is still spare.
        try:
            from bot.core.equity_bucket import slot_order
            return slot_order(pairs)
        except Exception:
            return pairs

    async def _run_auto_confirm_pairs(self, pairs, *, door: str, auto_threshold: float,
                                      confirm) -> dict:
        """Confirm each ``(trade_id, idea)`` a door selected; count what happened.

        ONE LOOP, TWO DOORS. The tick and the force scan each ran a copy, and
        the copies drifted: the tick audited a DONE with whatever
        `confirm_trade` answered and printed an exception's TEXT on its ERROR
        row; the force scan counted every answer as a confirm -- "Trade
        REJECTED by risk" included -- and swallowed a raise with no record at
        all. Both run this now.

        ``confirm`` is the door's own call, written in the door after its
        gate readings (`_auto_confirm_batch`, `_autonomous_live_refusal`), so
        the function that chose the pair is the function that places it.

        The answer is read by the one reading of a confirm's answer
        (`bot/core/confirm_result.py`), unverified first, as its docstring
        asks of every door. Returns ``{placed, resting, refused, unverified,
        errored, deferred}``.
        """
        from bot.core.confirm_result import left_resting, outcome_unverified, placed_nothing
        tally = {"placed": 0, "resting": 0, "refused": 0, "unverified": 0,
                 "errored": 0, "deferred": 0}
        for tid, tidea in pairs:
            # Entry-timing gate (auto path only): DEFER an autonomous entry whose
            # sub-degree hasn't confirmed the turn yet (scoped to
            # ENTRY_TIMING_REGIMES). The idea lapses via its pending-TTL and is
            # re-checked on a later scan. Fail-open: a missing/True verdict runs.
            _et_ok, _et_why = self._pending_timing.get(tid, (True, ""))
            if not _et_ok:
                tally["deferred"] += 1
                audit(trade_log,
                      f"Auto-entry DEFERRED for {tidea.asset} — awaiting wave-degree "
                      f"confirmation ({_et_why})",
                      action="entry_timing", result="DEFERRED",
                      data={"trade_id": tid, "reason": _et_why, "door": door})
                continue
            audit(trade_log,
                  f"Auto-confirming {tidea.asset} (conf={tidea.confidence:.2f} >= {auto_threshold})",
                  action="auto_confirm", result="TRIGGERING",
                  data={"trade_id": tid, "confidence": tidea.confidence,
                        "threshold": auto_threshold, "door": door})
            try:
                result = await confirm(tid)
            except Exception as exc:
                # The class, never the text: a venue's rejection echoes the
                # request, and this row reaches the audit chain.
                tally["errored"] += 1
                audit(trade_log,
                      f"Auto-confirm failed for {tidea.asset} ({type(exc).__name__})",
                      action="auto_confirm", result="ERROR",
                      data={"trade_id": tid, "error": type(exc).__name__, "door": door})
                continue
            if outcome_unverified(result):
                outcome = "unverified"
            elif placed_nothing(result):
                outcome = "refused"
            elif left_resting(result):
                outcome = "resting"
            else:
                outcome = "placed"
            tally[outcome] += 1
            preview = str(result)
            audit(trade_log,
                  f"Auto-confirm result for {tidea.asset} ({outcome}): {preview[:120]}",
                  action="auto_confirm", result="DONE",
                  data={"trade_id": tid, "outcome": outcome,
                        "result_preview": preview[:200], "door": door})
            # The notice says what happened; a notice that failed is said too.
            if self._auto_confirm_notify_callback:
                try:
                    await self._auto_confirm_notify_callback(tidea, result)
                except Exception as exc:
                    audit(trade_log,
                          f"Auto-confirm notice failed for {tidea.asset} ({type(exc).__name__})",
                          action="auto_confirm_notify", result="ERROR",
                          data={"trade_id": tid, "error": type(exc).__name__, "door": door})
                    logger.warning("Auto-confirm notice failed for %s (%s)",
                                   tidea.asset, type(exc).__name__)
        return tally

    def _auto_confirm_suppressed(self, trade_id: str, idea) -> bool:
        """True when `idea` may not be auto-confirmed, audited by name.

        ONE SENTENCE, TWO LOOPS. The autonomous tick and `force_scan` both
        sweep `_pending_ideas` and both used to execute anything clearing the
        threshold; a second copy of the operator's sentence is two answers the
        day one of them is reworded, which is what the two gate-value call
        sites already say about the threshold itself.

        The refusal is AUDITED rather than silent, for the reason
        `SUPPRESSED_LIVE` beside it is: a ticket that quietly stops being
        auto-confirmed and a ticket nobody proposed look identical from the
        trade log, and only one of them is the operator waiting for a tap.
        """
        why = auto_confirm_refusal(idea)
        result = "SUPPRESSED_UNMEASURED"
        if why is None:
            # The asset class, asked second and recorded apart: the idea's
            # confidence IS a measurement here, so it is not
            # `auto_confirm_refusal`'s answer, which the learners read too
            # (`confidence_basis`).
            from bot.core.stock_trading import autonomous_class_refusal
            why = autonomous_class_refusal(getattr(idea, "asset", ""))
            result = "SUPPRESSED_CLASS"
        if why is None and getattr(idea, "analysis_depth", None) == ANALYSIS_LIGHTWEIGHT:
            # The tap's fast path read the candles alone. Its card is shown
            # with a Confirm button; the threshold it would clear assumes the
            # order flow and the higher timeframes it never read.
            why = "a lightweight analysis (technicals only, no order flow or MTF)"
            result = "SUPPRESSED_LIGHTWEIGHT"
        if why is None:
            return False
        audit(trade_log,
              f"Auto-confirm SUPPRESSED for {getattr(idea, 'asset', '?')} — "
              f"{why}. The Confirm button on its card is the door.",
              action="auto_confirm", result=result,
              data={"trade_id": trade_id, "why": why,
                    "source": getattr(idea, "source", None)})
        return True

    def _auto_confirm_gate_value(self, idea) -> float:
        """The confidence value the auto-confirm threshold is tested against.

        With CONFIG.auto_confirm_use_calibrated ON and a fitted calibrator
        available, return min(raw, calibrated) confidence — a real-money
        auto-trade then requires BOTH the raw blend AND the measured (calibrated)
        win-rate to clear the bar. This can only TIGHTEN auto-confirm, never
        loosen it: with no calibration data the calibrator is identity, so it is
        a no-op until evidence shows the raw confidence is over-optimistic.
        Fail-open: any error returns the raw confidence (gate never breaks).

        THE CURVE IS APPLIED TO THE FIELD IT WAS FITTED ON, ONCE. It maps the
        analyzer's pre-calibration blend (``blended_confidence_raw``, #35) to a
        win rate, and with CONFIDENCE_CALIBRATION_ENABLED on (it was the default)
        ``idea.confidence`` has already been through it. Calibrating that again
        answered cal(cal(raw)): driven on a curve fitted to outcomes that won at
        their own confidence, a raw 0.95 went on the idea as 0.87 and reached
        this bar as 0.825, refused although the measured win rate cleared it."""
        # Change 1: read the pre-calibration blend. When calibration is on,
        # idea.confidence is the calibrated value (~0.18-0.56); the threshold
        # (0.85) lives on the raw scale. blended_confidence_raw is None for
        # manual tickets (which have no analyzer path), so fall back to
        # idea.confidence in that case — manual tickets are not auto-confirmed
        # anyway (auto_confirm_refusal blocks them), so the value is unused.
        # A bool, a string or the unset 0.0 is not a blend: the calibrator's own reading.
        from bot.learning.confidence_calibration import pre_calibration_confidence
        _raw_val = pre_calibration_confidence(idea)
        _conf = getattr(idea, "confidence", None)
        raw: float = _raw_val if _raw_val is not None else (float(_conf) if _conf is not None else 0.0)
        try:
            if not getattr(CONFIG, "auto_confirm_use_calibrated", False):
                return raw
            cal = self.analyzer._get_calibrator() if getattr(self, "analyzer", None) else None
            if not cal or not cal.is_ready():
                return raw
            calibrated = float(cal.calibrate(raw))
            return min(raw, calibrated)
        except Exception:
            return raw

    @staticmethod
    def _is_fill_message(msg: str) -> bool:
        """True when an executor position-monitor message is a FILL/OPEN — a
        filled limit order OR a limit→market fallback (the limit converted to a
        market fill) — rather than an actual CLOSE. Fills are notified as
        "TRADE OPENED"; everything else as a close. The fallback message was
        previously misrouted to the close path and shown as "❌ Trade Closed"."""
        from bot.core.order_state import PARTIAL_FILL_ADOPTED

        first = (msg or "").split("\n", 1)[0]
        # "RECOVERED FILL:" is a submission the venue never confirmed that
        # the positions pass found filled by client id: an OPEN, booked with
        # its idea's levels, and told as one. A partial fill adopted when a
        # resting order was cancelled is an OPEN too, and its first line
        # begins "LIMIT EXPIRED —" like a message that opens nothing; it
        # was routed as a close and posted publicly as a trade result.
        return (first.startswith("LIMIT FILLED:") or "MARKET FALLBACK:" in first
                or first.startswith("RECOVERED FILL:")
                or PARTIAL_FILL_ADOPTED in first)

    def _entry_halt_reason(self, executor) -> Optional[str]:
        """Why new entries are refused on ``executor``'s account now, or None.

        The monitor hands it to the executor so a resting order placed before
        a /halt, a breaker trip or a governor pause is cancelled instead of
        filling on an account that refuses new entries. The account is
        decided by identity: the operator's executor asks for the empty id
        whatever user id it carries, and a per-user executor for its own.

        It reads the RAW fields the pre-execute gate reads (the kill switch,
        each risk engine's ``trading_blocked_by``, the venue-auth flag in
        live), and deliberately not ``trade_gate.entry_gate``, which reports
        the same conditions for display: the parity guard forbids the money
        path from asking the display helper, so that a display bug cannot
        become a trading bug. A test drives the two over planted states and
        requires them to agree on "blocked".

        Only a POSITIVE reading cancels. A field that could not be read is
        not a halt, and cancelling a person's order on a reading nobody took
        would be a guess dressed as caution. The reasons carry no venue text:
        they reach the owner's card.
        """
        uid = self.auth_account_id(executor)
        reasons: list[str] = []
        try:
            if self._halted:
                reasons.append("kill switch engaged")
        except Exception:
            pass
        try:
            shared = self.risk
        except Exception:
            shared = None
        try:
            own = self.risk_for(uid)
        except Exception:
            own = None
        # Both are read even when they are one engine: the reasons are
        # deduplicated below, and the read has no side effect.
        for risk in (shared, own):
            if risk is None:
                continue
            try:
                blocked_by = risk.trading_blocked_by
            except Exception:
                # The narrow flag answers less, but an open circuit is still
                # a positive reading (the display gate falls back the same way).
                try:
                    if risk.circuit_breaker_active:
                        reasons.append("circuit breaker open")
                except Exception:
                    pass
                continue
            if blocked_by:
                reasons.append(str(blocked_by)[:120])
        try:
            auth_down = CONFIG.is_live() and not self.live_auth_healthy(uid)
        except Exception:
            auth_down = False
        if auth_down:
            reasons.append("venue auth marked down, a restart re-runs the check")
        ordered: list[str] = []
        for r in reasons:
            if r not in ordered:
                ordered.append(r)
        return "; ".join(ordered) or None

    @staticmethod
    def _is_unfilled_order_message(msg: str) -> bool:
        """True when a position-monitor message reports a RESTING ORDER that
        ended without opening a position: expired, cancelled on drift or by
        the venue, rejected, force-closed with its fill unread, or a market
        fallback refused. Not a close. It still goes to the close door,
        because the owner must read it, and that door heads it for what it
        is and never publishes it (`order_state.unfilled_order_heading`)."""
        from bot.core.order_state import unfilled_order_heading

        return unfilled_order_heading(msg or "") is not None

    @staticmethod
    def _is_kept_open_message(msg: str) -> bool:
        """True when a position-monitor message reports a close that did NOT
        happen — a flatten close_position rejected or could not complete, or
        a position escalated as unprotected because no stop could be placed.
        Those go to the close card like a close (the operator must see them)
        but must not be audited as "auto-closed": the position is still there.

        The reading is order_state's: the close's own kept-open answers plus
        the guards' headings and the executor's unprotected escalation, one
        vocabulary shared with the close-card renderer — which carried its
        own hand-typed subset and missed the close's lower-case "kept OPEN"
        answers.
        """
        from bot.core.order_state import close_did_not_happen

        return close_did_not_happen(msg or "")

    @staticmethod
    def _is_sync_message(msg: str) -> bool:
        """True for the periodic exchange-sync adoption notices the executor
        emits through the same monitor-message channel ("SYNC: Adopted
        untracked position/limit order …"). These are informational — the
        position is now TRACKED, nothing closed — and were previously
        misrouted to the close path and shown as "❌ Closed" (live incident:
        'Closed — SYNC: Adopted untracked position B from exchange')."""
        first = (msg or "").split("\n", 1)[0]
        # "SUBMISSION:" is the positions pass reporting what became of a
        # submission the venue never confirmed -- resting and now tracked,
        # never landed, already tracked: information, nothing closed.
        return first.startswith("SYNC:") or first.startswith("SUBMISSION:")

    def _positions_lock(self) -> asyncio.Lock:
        """The one lock every positions pass runs under.

        The tick's pass, the back-stop, the backoff's pass and the position
        guard all read and write the same books and send orders for them, so
        no two may run at once. Made on first use, on the loop that uses it.
        """
        lock = getattr(self, "_position_pass_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._position_pass_lock = lock
        return lock

    #: Outcomes a guard pass records. "busy" is not one: a pass that found
    #: the books held by another pass read nothing and replaces no reading.
    GUARD_OUTCOMES = ("ran", "idle", "timeout", "error")

    async def _position_guard_loop(self) -> None:
        """Ask about resting entry orders between ticks (D15).

        The tick reads positions once, after the scan and the analysis, so a
        resting limit that filled while the analysis ran had no stop until
        the tick reached it: minutes, on the ticks that ran near the 300s
        analysis cap. Every `position_guard_interval_sec` this asks each
        executor that has a resting entry or an unread submission
        (`LiveExecutor.guard_pass`), so a fill is booked and protected within
        seconds. The loop outlives any one pass; it ends with the engine.
        """
        while self._running:
            interval = float(getattr(CONFIG.monitoring,
                                     "position_guard_interval_sec", 10.0) or 10.0)
            await asyncio.sleep(max(1.0, interval))
            if not self._running:
                return
            try:
                await self._position_guard_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 -- the guard outlives a pass
                system_log.debug("Position guard pass skipped: %s", type(exc).__name__)

    async def _position_guard_once(self) -> str:
        """One guard pass; returns what it did.

        ``off`` (switched off, or not live), ``idle`` (no resting order and
        no unread submission on any account: nothing is asked of the venue),
        ``busy`` (another pass holds the books; it reads the same orders),
        ``ran``, ``timeout`` or ``error``. Every outcome but ``off`` and
        ``busy`` is recorded for `position_guard`.
        """
        if not getattr(CONFIG.monitoring, "position_guard_enabled", True) or not CONFIG.is_live():
            return "off"
        executors = [ex for ex in self._all_live_executors()
                     if ex is not None and ex.guard_has_work()]
        if not executors:
            self._record_guard("idle", orders=0)
            return "idle"
        lock = self._positions_lock()
        if lock.locked():
            return "busy"
        cap = float(getattr(CONFIG.monitoring, "position_guard_pass_cap_sec", 60.0) or 60.0)
        orders = 0
        outcome = "ran"
        async with lock:
            for _ex in executors:
                orders += sum(1 for p in list(_ex._positions.values())
                              if p.status == "pending_fill")
                # One account's fault costs only that account's pass.
                try:
                    msgs = await asyncio.wait_for(
                        _ex.guard_pass(entry_halt=self._entry_halt_reason(_ex)), timeout=cap)
                except asyncio.TimeoutError:
                    outcome = "timeout"
                    audit(system_log,
                          f"Position guard pass exceeded its {cap:.0f}s cap; the tick's "
                          f"own pass still reads these orders",
                          action="position_guard", result="TIMEOUT")
                    continue
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 -- one account, not the guard
                    if outcome == "ran":
                        outcome = "error"
                    audit(system_log,
                          f"Position guard pass failed ({type(exc).__name__}); the "
                          f"tick's own pass still reads these orders",
                          action="position_guard", result="ERROR")
                    continue
                if msgs:
                    await self._route_monitor_messages(_ex, msgs)
        self._record_guard(outcome, orders=orders)
        return outcome

    def _record_guard(self, outcome: str, *, orders: int) -> None:
        self._last_position_guard = {"outcome": outcome, "at": time.monotonic(),
                                     "orders": orders}

    def position_guard(self) -> dict:
        """The guard's state for /status: whether it is on, how often it asks,
        and its last recorded pass with that pass's age.

        ``outcome`` and ``age_s`` are None until a pass has been recorded,
        which the card says as "not run yet", never as healthy.
        """
        enabled = bool(getattr(CONFIG.monitoring, "position_guard_enabled", True))
        interval = float(getattr(CONFIG.monitoring, "position_guard_interval_sec", 10.0) or 10.0)
        rec = getattr(self, "_last_position_guard", None)
        out: dict = {"enabled": enabled, "live": CONFIG.is_live(), "interval_s": interval,
                     "outcome": None, "age_s": None, "orders": None}
        if isinstance(rec, dict) and rec.get("outcome") in self.GUARD_OUTCOMES:
            at = rec.get("at")
            out["outcome"] = rec["outcome"]
            out["orders"] = rec.get("orders")
            if isinstance(at, (int, float)) and not isinstance(at, bool):
                out["age_s"] = time.monotonic() - float(at)
        return out

    def _start_position_guard(self) -> None:
        task = getattr(self, "_position_guard_task", None)
        if task is not None and not task.done():
            return
        self._position_guard_task: Optional[asyncio.Task[None]] = asyncio.create_task(
            self._position_guard_loop())

    def _start_website_refresh(self) -> None:
        task = getattr(self, "_website_refresh_task", None)
        if task is not None and not task.done():
            return
        from bot.core.website_refresh import refresh_loop
        self._website_refresh_task: Optional[asyncio.Task[None]] = asyncio.create_task(
            refresh_loop(self))
        _run = asyncio.current_task()
        if _run is not None:
            _run.add_done_callback(lambda _d: self._cancel_website_refresh())

    def _cancel_website_refresh(self) -> None:
        task = getattr(self, "_website_refresh_task", None)
        if task is not None and not task.done():
            task.cancel()

    def _end_guard_with(self, task) -> None:
        """Cancel the guard when ``task`` (the run loop) ends, however it ends."""
        if task is None:
            return

        def _cancel_guard(_done) -> None:
            guard = getattr(self, "_position_guard_task", None)
            if guard is not None and not guard.done():
                guard.cancel()

        task.add_done_callback(_cancel_guard)

    async def _stop_position_guard(self) -> None:
        """Cancel the guard and wait for it, so nothing it started is cut off
        by a closed exchange session."""
        task = getattr(self, "_position_guard_task", None)
        self._position_guard_task = None
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as exc:  # noqa: BLE001 -- shutting down
            system_log.debug("Position guard ended with %s", type(exc).__name__)

    async def _check_open_positions(self) -> None:
        """The tick's positions pass, under the pass lock (`_positions_lock`).

        A guard pass in flight finishes first; it is bounded by its own cap
        (`position_guard_pass_cap_sec`), and this call runs under its
        phase's.
        """
        async with self._positions_lock():
            await self._run_positions_pass()

    async def _run_positions_pass(self) -> None:
        """Monitor open positions for SL/TP hits.

        Records that it RAN — at the END — for _backstop_position_monitor.
        Recorded here rather than at the five call sites because COMPLETING is
        the fact worth recording: this runs under a per-phase cap, so a call
        that timed out monitored nothing and must not read as though it had.
        """
        positions = self.portfolio.open_positions
        # Run paper monitoring when the shared portfolio OR any per-user (sim
        # opt-in) portfolio has open positions, so opted-in paper trades get
        # SL/TP monitoring even when the shared paper portfolio is empty.
        # A resting paper limit needs the pass too: it is filled, expired or
        # drift-cancelled there (`_sweep_paper_limits`).
        _user_paper_open = any(
            pf.open_positions for pf in self.user_portfolios.all_portfolios().values()
        ) or bool(self.user_portfolios.pending_limit_books())
        if positions or _user_paper_open:
            await self._check_paper_positions(positions)
        # Live positions are checked independently below — do NOT return early
        # when paper portfolio is empty, or live SL/TP monitoring is skipped entirely.

        # Also check live positions if in live mode, or while a live book
        # winds down: live is off and a position it opened is still held.
        # Winding down manages what is held (stops, exits, reconcile) and
        # opens nothing: every entry is refused (`WIND_DOWN_HALT`), the
        # executor's `execute` refuses outside live, and no orphan is adopted.
        _live = CONFIG.is_live()
        _winding = [] if _live else self._winding_down_executors()
        if not _winding:
            self._wind_down_noted = None
        if _live or _winding:
            if not _live:
                self._note_wind_down(_winding)
            # Before anything below can open a row (`_agent_open_ids`).
            if _live and getattr(self, "live_executor", None) is not None:
                self._agent_open_ids(self.live_executor)
            # An executor dropped by a /connect, a /disconnect or a website
            # control change is rebuilt before the loops below walk them, so
            # the list they walk is read after it.
            if _live:
                self._rebind_invalidated_executors()
            _executors = self._all_live_executors() if _live else _winding
            # SL/TP self-heal: re-place any stop that went missing DURING
            # operation (adopted-unprotected, cancelled SL, deferred-then-filled).
            # verify_and_fix_sltp is idempotent; throttled so it isn't run every
            # tick. Previously this ran ONLY at startup, so a position that became
            # naked mid-session stayed naked until the next restart.
            _now = time.monotonic()
            if (_now - self._last_sltp_verify_ts) >= self._SLTP_VERIFY_INTERVAL:
                self._last_sltp_verify_ts = _now
                for _ex in _executors:
                    try:
                        await _ex.verify_and_fix_sltp()
                    except Exception as _vexc:
                        audit(system_log, f"Periodic SL/TP self-heal error: {_vexc}",
                              action="periodic_sltp_verify", result="ERROR")
                    # Leverage self-heal: propagate the exchange's ACTUAL applied
                    # leverage onto tracked positions while they are still OPEN.
                    # Previously this ran ONLY at startup, so a position whose
                    # exchange leverage differed from the bot's intent (e.g. a
                    # manual 20x vs a tracked 10x) recorded the stale value at
                    # close and under-counted margin risk the whole time it was
                    # live (incident TI-a4ba8a82). Same 5-min throttle.
                    try:
                        await _ex.sync_positions_from_exchange()
                    except Exception as _lexc:
                        audit(system_log, f"Periodic leverage sync error: {_lexc}",
                              action="periodic_leverage_sync", result="ERROR")

            # Monitor every account (operator + any per-user). With per-user off
            # this loops once over the operator — identical to before.
            for _ex in _executors:
                try:
                    live_closed = await _ex.check_positions(
                        entry_halt=(self._entry_halt_reason(_ex) if _live
                                    else self.WIND_DOWN_HALT))
                    await self._route_monitor_messages(_ex, live_closed)
                except Exception as exc:
                    audit(system_log, f"Live position monitor error: {exc}",
                          action="live_monitor", result="ERROR")

                # A resting limit that filled on this pass (by whichever of
                # the executor's paths) is announced now, off the row.
                try:
                    await self._announce_new_agent_opens(_ex)
                except Exception as exc:
                    logger.debug("Agent open announcements skipped: %s", type(exc).__name__)

                # F-14 FIX: Reconcile tracked positions with exchange
                # Detects positions closed by exchange-side SL/TP triggers
                try:
                    reconciled = await _ex.reconcile_positions()
                    for msg in reconciled:
                        audit(trade_log, f"Position reconciled: {msg}",
                              action="reconcile", result="CLOSED")
                        try:
                            await self._announce_executor_message(_ex, "close", msg)
                        except Exception as exc:
                            logger.debug("Close notify (reconcile) failed: %s", exc)
                except Exception as exc:
                    audit(system_log, f"Reconciliation error: {exc}",
                          action="reconcile", result="ERROR")

                # Gated by TIME_STOP_ENABLED + TIME_STOP_LIVE_AUTO_CLOSE: close
                # live positions whose thesis has invalidated (time stop / hold
                # limit / VWAP reversion / volume decay) before their stop.
                await self._evaluate_live_smart_exits(_ex)

            # Periodic orphan adoption: catch positions opened on exchange
            # but not tracked locally (e.g., after bot restart, manual trades,
            # or failed adoption on startup).  Runs every tick alongside
            # reconciliation to keep local state in sync. Live only: a book
            # winding down takes on nothing new.
            try:
                sync_msgs = (await sync_portfolio_with_exchange(self)) if _live else []
                for msg in sync_msgs:
                    if "Adopted" in msg or "Ghost" in msg or "Orphan" in msg:
                        audit(system_log, f"Periodic sync: {msg}",
                              action="periodic_exchange_sync", result="SYNCED")
                # _adopt_notify_callback expects a list[str] (it renders ONE
                # consolidated "Found N position(s)..." notification) -- this
                # used to call it once PER message with a single string, so
                # len()/iteration over that string produced a garbled
                # character-by-character bullet list (e.g. "Found 41
                # position(s)" where 41 was the CHARACTER COUNT of one
                # message, each letter its own bullet). Collect all "Adopted"
                # messages first and notify once with the real list.
                # SYMBOLS, not the prose messages — the callback renders a
                # per-position SL/TP outcome and needs something it can match
                # against the executor's positions.
                adopted_msgs = adopted_symbols_from_messages(sync_msgs)
                if adopted_msgs and self._adopt_notify_callback:
                    try:
                        await self._adopt_notify_callback(adopted_msgs)
                    except Exception as exc:
                        logger.debug("Adopt notify failed: %s", exc)
                # Adopted/ghost/orphan changes alter the live position set —
                # mirror them to the website (only when something changed;
                # this branch runs every tick).
                if sync_msgs:
                    try:
                        self._sync_live_state_to_website()
                    except Exception as _sync_exc:
                        logger.debug("Periodic live website sync skipped: %s", _sync_exc)
            except Exception as exc:
                audit(system_log, f"Periodic exchange sync error: {exc}",
                      action="periodic_exchange_sync", result="ERROR")

        # Reached only on completion — see the docstring. _tick clears this at
        # the top of every tick; _tick_guarded reads it in a finally.
        self._positions_monitored_tick = True

    async def _route_monitor_messages(self, _ex, live_closed: list) -> None:
        """Audit and announce what one executor's monitor pass returned.

        One reading for the tick's pass (`_check_open_positions`) and the
        position guard's (`_position_guard_once`), so a fill the guard books
        is announced exactly as the tick would announce it.
        """
        for msg in live_closed:
            # Distinguish limit fills from actual closes. A
            # "LIMIT → MARKET FALLBACK:" message is a position OPEN
            # (the limit converted to a market fill), not a close —
            # route it to the fill ("TRADE OPENED") path so it isn't
            # mislabeled as "❌ Trade Closed".
            is_fill = self._is_fill_message(msg)
            if is_fill:
                audit(trade_log, f"Limit order filled: {msg}",
                      action="limit_fill_notify", result="FILLED")
                try:
                    await self._announce_executor_message(_ex, "fill", msg)
                except Exception as exc:
                    logger.debug("Fill notify failed: %s", exc)
                continue

            # Periodic-sync adoption notices are informational —
            # the position is now tracked, nothing closed. Route
            # them to the sync callback (info card), never the
            # close card, and skip the loss-cooldown scan below.
            if self._is_sync_message(msg):
                # What the notice is, from its own words: an adoption, a
                # submission's fate, or a size notice (a merged or folded
                # record, a venue holding more than the record).
                audit(trade_log, f"Exchange sync: {msg}",
                      action="exchange_sync_notify",
                      result=("SUBMISSION" if msg.startswith("SUBMISSION:")
                              else "ADOPTED" if msg.startswith("SYNC: Adopted")
                              else "SIZE"))
                try:
                    await self._announce_executor_message(_ex, "sync", msg)
                except Exception as exc:
                    logger.debug("Sync notify failed: %s", exc)
                continue

            if self._is_unfilled_order_message(msg):
                # A resting order that ended without opening a
                # position: nothing closed, and the chain must
                # not say a position did.
                audit(trade_log, f"Resting order ended unfilled: {msg}",
                      action="limit_order_ended", result="UNFILLED")
            elif self._is_kept_open_message(msg):
                # A flatten that did not complete, or a stop that
                # could not be placed: the position is still
                # there, and the chain must not say it closed.
                audit(trade_log, f"Live position NOT closed: {msg}",
                      action="live_auto_close", result="NOT_CLOSED")
            else:
                audit(trade_log, f"Live position auto-closed: {msg}",
                      action="live_auto_close", result="CLOSED")
            try:
                await self._announce_executor_message(_ex, "close", msg)
            except Exception as exc:
                logger.debug("Close notify failed: %s", exc)
        # C-08 FIX: trigger cooldown on live losses. Read the losses
        # from the executor's closed-trade ledger for THIS tick
        # instead of _last_close_data per message — that shared slot
        # is last-write-wins, so with 2+ closes in one sweep every
        # message saw only the final close (a winning last close
        # masked an earlier loss, and the cooldown reason named the
        # wrong symbol). Only scanned when this tick closed something.
        #
        # THE PAUSE IS THE OPERATOR'S BOOK'S. `_tick` stops scanning
        # while it is set, for every account, so a per-user loss
        # arming it paused the agent for everybody. A per-user
        # account's own wait is its own risk engine's COOLDOWN
        # check, armed by `_on_live_position_closed` for a loss and
        # for a close nobody could price alike, and read at that
        # account's next confirm. Decided by IDENTITY: a per-user
        # executor with no id is not the operator's.
        if (_ex is self.live_executor
                and any(not self._is_fill_message(m)
                        and not self._is_sync_message(m)
                        for m in live_closed)):
            try:
                _cd_s = CONFIG.risk.cooldown_after_loss_seconds
                _reason = loss_cooldown_reason(
                    getattr(_ex, '_closed_trades', []),
                    datetime.now(UTC), _cd_s)
                if _reason:
                    self._cooldown_until = time.monotonic() + _cd_s
                    self._transition(AgentState.COOLING_DOWN, _reason)
            except Exception as exc:
                logger.debug("Loss-cooldown scan failed: %s", exc)

    async def _sweep_paper_limits(self, prices: dict) -> list[dict]:
        """Fill, expire or drift-cancel every practice book's resting limits
        (`bot.core.paper_limits.sweep_paper_limits`); the events, audited.

        The drift chase reads closed 15m bars off the exchange the paper
        prices come from. Bars that cannot be read decide no chase, so the
        drifted limit is cancelled, as live's is."""
        from bot.core.paper_limits import sweep_paper_limits
        from bot.utils.candles import drop_forming_candle

        async def _bars(asset):
            try:
                if _classify_symbol(asset) == "Crypto":
                    ex = await self.scanner._get_exchange()
                else:
                    ex = await self.scanner._get_futures_exchange()
                return drop_forming_candle(
                    await ex.fetch_ohlcv(asset, "15m", limit=30), "15m")
            except Exception as exc:
                system_log.debug("Paper chase bars unread for %s: %s",
                                 asset, type(exc).__name__)
                return None

        from bot.core.paper_limits import event_sentence
        events: list[dict] = []
        for owner, book in self.user_portfolios.pending_limit_books():
            for ev in await sweep_paper_limits(book, prices, fetch_bars=_bars):
                audit(trade_log, f"PAPER limit {ev['kind']}: {ev['asset']}",
                      action="paper_limit_sweep", result=ev["kind"].upper(),
                      data=ev | {"owner": owner})
                events.append(ev | {"owner": owner})
                # Told to the book's owner and nobody else: a practice book is
                # a person's, and the operator's chats are not its door.
                if self._owner_notify_callback is not None:
                    try:
                        await self._owner_notify_callback(
                            str(owner), "paper", event_sentence(ev), None)
                    except Exception as exc:
                        system_log.warning("Paper limit notice for %s not sent: %s",
                                           owner, type(exc).__name__)
        return events

    async def _check_paper_positions(self, positions) -> None:
        """Monitor paper portfolio positions for SL/TP hits.

        IN LIVE MODE THE SHARED PAPER BOOK IS LEFT ALONE. Nothing writes it
        there (a practice fill goes to the person's own book), so what it
        holds is whatever paper trading left before the account went live.
        Monitored against live prices, one of those closing fed the
        operator's LIVE risk engine (loss streak, breaker, governor window),
        paused the engine for every account, and pushed the paper book to the
        website as the agent's record. Its positions stay as they are and
        resume if the bot goes back to paper; practice books are monitored
        as before.
        """
        _shared_live = CONFIG.is_live()
        if _shared_live:
            self._note_idle_paper_book(positions)
            positions = []
        try:
            # Price every paper symbol: the shared portfolio's positions PLUS all
            # per-user (sim opt-in) portfolios, so opted-in paper positions are
            # priced and SL/TP-monitored (via check_stops_all below) even when the
            # shared portfolio is empty. The exit loops below still iterate only
            # the shared portfolio, so this never closes a user position in the
            # wrong book.
            import types as _types
            _priced_positions = list(positions) + [
                p for pf in self.user_portfolios.all_portfolios().values()
                for p in pf.open_positions] + [
                _types.SimpleNamespace(asset=row["idea"].get("asset"))
                for _owner, pf in self.user_portfolios.pending_limit_books()
                for row in pf.pending_limits]

            # Prefer WebSocket prices (sub-second) over REST (polling), but only
            # FRESH ticks — a stale-but-connected feed must not drive stop logic.
            # When all WS ticks are stale, ws_prices is empty → fall back to REST.
            if self.ws_feed.is_connected():
                ws_prices = self.ws_feed.get_prices(
                    max_age_sec=CONFIG.execution.ws_max_tick_age_sec)
                if ws_prices:
                    prices = ws_prices
                else:
                    prices = await self._fetch_prices_by_category(_priced_positions)
            else:
                prices = await self._fetch_prices_by_category(_priced_positions)

            # H-05 FIX: validate prices before use — reject any price that
            # deviates more than 50% from the last known good price for that symbol.
            validated_prices: dict[str, float] = {}
            for sym, px in prices.items():
                if px <= 0:
                    continue
                last_px = self._last_known_prices.get(sym)
                if last_px is not None and last_px > 0:
                    deviation = abs(px - last_px) / last_px
                    if deviation > 0.50:
                        logger.warning(
                            "Price validation: %s price %.6f deviates %.1f%% from last known %.6f — skipped",
                            sym, px, deviation * 100, last_px,
                        )
                        continue
                # Price is valid — update last known and include in validated set
                self._last_known_prices[sym] = px
                validated_prices[sym] = px
            prices = validated_prices

            # Feed prices to cross-asset tracker
            for _ca_sym, _ca_px in prices.items():
                try:
                    self.cross_asset.feed_price(_ca_sym, _ca_px)
                except Exception:
                    pass

            # Feed prices to risk engine for correlation v2. #49: stamp every
            # symbol fed this tick with ONE shared timestamp so the VaR path can
            # align cross-asset returns on a common grid (a symbol missing from
            # this tick simply lacks that timestamp, instead of drifting).
            _tick_ts = time.time()
            for _rp_sym, _rp_px in prices.items():
                try:
                    self.risk.update_price_history(_rp_sym, _rp_px, ts=_tick_ts)
                except Exception:
                    pass

            # Subscribe open position symbols to WS feed for future ticks
            pos_symbols = [p.asset for p in _priced_positions]
            self.ws_feed.subscribe(pos_symbols)
            # Mark-to-market: feed current prices so snapshot() reflects unrealized PnL
            if not _shared_live:
                self.portfolio.mark_to_market(prices)
            # Also update all per-user portfolios
            self.user_portfolios.mark_to_market_all(prices)

            # ── Time-based exit: close dead trades with no R progress ──
            try:
                from bot.core.smart_exits import should_time_exit
                for pos in list(positions):
                    # Calculate candles held (1H candles)
                    hold_secs = (datetime.now(UTC) - pos.opened_at).total_seconds()
                    candles_held = int(hold_secs / 3600)  # 1H candles

                    # Calculate current R-multiple
                    current_price = prices.get(pos.asset)
                    if current_price and pos.entry_price > 0:
                        if pos.direction.value == "LONG":
                            risk = pos.entry_price - pos.stop_loss
                            pnl_raw = current_price - pos.entry_price
                        else:
                            risk = pos.stop_loss - pos.entry_price
                            pnl_raw = pos.entry_price - current_price
                        r_multiple = pnl_raw / risk if risk > 0 else 0.0

                        should_exit, reason = should_time_exit(
                            strategy_type=pos.strategy_type,
                            candles_held=candles_held,
                            current_r_multiple=r_multiple,
                        )

                        if should_exit:
                            audit(trade_log, f"Time exit triggered: {pos.asset} — {reason}",
                                  action="time_exit", result="CLOSED",
                                  data={"symbol": pos.asset, "candles": candles_held,
                                        "r_multiple": round(r_multiple, 2),
                                        "strategy_type": pos.strategy_type})
                            # Close the position at current price
                            self.portfolio.close_position(
                                pos.trade_id, current_price
                            )
            except Exception as exc:
                system_log.debug("Time-based exit check failed: %s", exc)

            # ── Signal-type hold limit check ──
            try:
                from bot.core.smart_exits import check_signal_hold_limit
                for pos in ([] if _shared_live else list(self.portfolio.open_positions)):
                    current_price = prices.get(pos.asset)
                    if not current_price or current_price <= 0:
                        continue

                    hold_secs = (datetime.now(UTC) - pos.opened_at).total_seconds()
                    holding_hours = hold_secs / 3600

                    # R-multiple calculation
                    if pos.direction.value == "LONG":
                        risk = pos.entry_price - pos.stop_loss
                        pnl_raw = current_price - pos.entry_price
                    else:
                        risk = pos.stop_loss - pos.entry_price
                        pnl_raw = pos.entry_price - current_price
                    r_multiple = pnl_raw / risk if risk > 0 else 0.0

                    signal_type = getattr(pos, 'signal_type', 'momentum_confluence')

                    # Signal hold limit
                    should_exit, reason = check_signal_hold_limit(
                        signal_type=signal_type,
                        holding_hours=holding_hours,
                        current_r_multiple=r_multiple,
                    )
                    if should_exit:
                        audit(trade_log, f"Signal hold exit: {pos.asset} — {reason}",
                              action="signal_hold_exit", result="CLOSED")
                        self.portfolio.close_position(pos.trade_id, current_price)
                        continue
                    # No VWAP-reversion exit here. It read the engine's VWAP
                    # dict, which only LIVE confirms wrote, keyed by symbol; a
                    # paper position (`TradeExecution`) has no field to carry
                    # a VWAP of its own, so the rule can never apply to one.
            except Exception as exc:
                system_log.debug("Signal hold check failed: %s", exc)

            # Resting paper limits, decided on this pass's prices before the
            # stop check, so a limit filled now is stop-checked on the next.
            try:
                await self._sweep_paper_limits(prices)
            except Exception as exc:
                system_log.warning("Paper limit sweep failed: %s", type(exc).__name__)

            closed = [] if _shared_live else self.portfolio.check_stops(prices)
            # The SHARED book's closes, taken before the practice ones join
            # the list below. Only these may pause the engine: a per-user
            # paper book is PRACTICE (its one writer is the sim opt-in fill),
            # and a practice loss pausing the tick paused LIVE scanning for
            # every account. A practice book's own wait is read off its own
            # ledger where its entries are made (`practice_cooldown_reason`).
            _shared_closed = {id(c) for c in closed}
            # Check stops for per-user portfolios too
            user_closed = self.user_portfolios.check_stops_all(prices)
            # Merge user-closed trades into the main notification flow
            for uid, user_trades in user_closed.items():
                closed.extend(user_trades)
            for c in closed:
                audit(
                    trade_log,
                    f"Position auto-closed: {c.asset} PnL=${c.pnl}",
                    action="auto_close",
                    result="CLOSED",
                )
                # Enter cooldown after a loss on the shared book
                if c.pnl < 0 and id(c) in _shared_closed:
                    self._cooldown_until = (
                        time.monotonic() + CONFIG.risk.cooldown_after_loss_seconds
                    )
                    self._transition(
                        AgentState.COOLING_DOWN,
                        f"loss on {c.asset} (PnL=${c.pnl}), "
                        f"cooling down {CONFIG.risk.cooldown_after_loss_seconds}s",
                    )
                # A PRACTICE close is this person's rehearsal. It is not the
                # engine journal, the calibration sample, the refit counter,
                # or the time-of-day and hold records. A missing label still
                # trains: absence is not a practice measurement.
                if not close_trains_engine(c):
                    continue
                # Record to trade journal
                try:
                    self.journal.record_trade(
                        trade_id=getattr(c, 'trade_id', '') or '',
                        symbol=c.asset,
                        direction=c.direction.value if hasattr(c.direction, 'value') else str(c.direction),
                        strategy_type=getattr(c, 'strategy_type', ''),
                        entry_price=c.entry_price,
                        exit_price=getattr(c, 'exit_price', None) or 0,
                        stop_loss=c.stop_loss,
                        take_profit=c.take_profit,
                        quantity=_journal_quantity(c),
                        pnl=c.pnl,
                        # Absent unless recorded: nothing sets it today, and
                        # 0 here was read as a low-confidence trade.
                        confidence=getattr(c, '_confidence', None),
                        signals_used=getattr(c, '_signals_used', []),
                        regime=getattr(self.risk, '_current_regime', ''),
                        holding_hours=((c.closed_at - c.opened_at).total_seconds() / 3600) if getattr(c, 'closed_at', None) and getattr(c, 'opened_at', None) else 0,
                    )
                except Exception:
                    pass
                # Feed the paper/sim close into the learning loop's WRITE side
                # (default off). Live closes record via
                # _on_live_position_closed — which now also journals them;
                # for a long time that claim was made here and nowhere
                # enforced, leaving /journal empty in pure-live mode. this lets the simulation-first
                # majority of closes accumulate learning history, tagged
                # source="paper_outcome" so live evidence stays distinguishable.
                try:
                    if CONFIG.learning.learn_from_paper_closes_enabled:
                        self.learning.record_closed_outcome(
                            symbol=c.asset,
                            direction=c.direction.value if hasattr(c.direction, 'value') else str(c.direction),
                            pnl_result=float(c.pnl),
                            market_regime=self._outcome_regime(c.asset),
                            trade_id=getattr(c, 'trade_id', '') or '',
                            source="paper_outcome",
                            mode="paper",
                        )
                except Exception as _lp_exc:
                    logger.debug("Paper-close learning record skipped: %s", _lp_exc)
                # Advance the auto-refit cadence on paper closes too (gated,
                # fail-open). note_closed_trade is what turns accumulated outcomes
                # into refitted learner state; it was wired into live closes only,
                # so in simulation-first operation the learners never refit despite
                # the paper history just recorded above. Gate on the paper-write
                # flag so the counter only advances when a paper outcome was
                # actually recorded.
                try:
                    if (CONFIG.learning.learn_from_paper_closes_enabled
                            and CONFIG.analyzer.learning_auto_refit_enabled):
                        self._auto_refit.note_closed_trade(getattr(self, "analyzer", None))
                except Exception as _ar_paper_exc:
                    logger.debug("Learning auto-refit skipped (paper): %s", _ar_paper_exc)
                # Scored even while LEARN_FROM_PAPER_CLOSES is off. That flag
                # is the decision-memory write, which the confidence nudge
                # trains on. This row is the strategy scorecard's record and
                # is not that write: it does not refit a learner and it does
                # not change an order. Practice closes never reach this point.
                try:
                    _pdir = c.direction.value if hasattr(c.direction, "value") else c.direction
                    _pstrategy = getattr(c, "strategy_type", "")
                    self.learning.record_scored_outcome(
                        symbol=c.asset if isinstance(getattr(c, "asset", None), str) else "",
                        direction=_pdir if isinstance(_pdir, str) else "",
                        pnl_result=c.pnl,
                        strategy=_pstrategy if isinstance(_pstrategy, str) else "",
                        market_regime=self._outcome_regime(c.asset),
                        trade_id=getattr(c, "trade_id", "") if isinstance(
                            getattr(c, "trade_id", ""), str) else "",
                        source="paper_outcome",
                        mode="paper",
                    )
                except Exception as _ps_exc:
                    logger.debug("Scored paper outcome skipped: %s", _ps_exc)
                # Record time-of-day outcome
                try:
                    from datetime import datetime as _dt
                    hour_utc = _dt.now(UTC).hour
                    is_win = c.pnl > 0
                    self.time_of_day.record(c.asset, hour_utc, is_win)
                except Exception:
                    pass
                # Record hold-time analytics
                try:
                    hold_h = ((c.closed_at - c.opened_at).total_seconds() / 3600) if getattr(c, 'closed_at', None) and getattr(c, 'opened_at', None) else 0
                    if hold_h > 0 and c.entry_price > 0:
                        # `r_multiple_for` IS THE READING. This was a second
                        # copy of the arithmetic that seam exists to replace,
                        # carrying both halves its own docstring names. The
                        # `else 0` recorded an unmeasurable close as a
                        # MEASURED 0R -- a trade that ended exactly at its
                        # risk distance is a real outcome and this was not
                        # one. And a stop of 0.0 (an orphan close: precisely
                        # the kind whose stop cannot be read) broke
                        # ASYMMETRICALLY, which no reader could have guessed:
                        # for a LONG `risk = entry - 0` is positive, so the
                        # guard PASSED and the record got `pnl / (entry *
                        # qty)` -- not an R at all, a different quantity in
                        # the right units -- while for a SHORT `risk = 0 -
                        # entry` is negative, the guard failed, and the same
                        # missing field became 0R. One absent stop, two
                        # different wrong answers, decided by direction.
                        from bot.core.trade_journal import r_multiple_for
                        final_r = r_multiple_for(
                            float(c.entry_price), float(c.stop_loss),
                            c.pnl, c.quantity)
                        self.hold_analytics.record(
                            strategy_type=c.strategy_type,
                            holding_hours=hold_h,
                            r_multiple=final_r,
                            pnl=c.pnl,
                        )
                except Exception:
                    pass
        except Exception as exc:
            audit(
                system_log,
                f"Position monitor error: {exc}",
                action="monitor",
                result="ERROR",
            )
            self._transition(AgentState.IDLE, f"monitor error: {exc}")

    def _note_idle_paper_book(self, positions) -> None:
        """Say once per process that live mode leaves the shared paper book's
        positions alone, and which they are. Silent when it holds none."""
        if not positions or getattr(self, "_idle_paper_book_noted", False):
            return
        self._idle_paper_book_noted = True
        names = sorted({str(getattr(p, "asset", "?")) for p in positions})
        audit(system_log,
              f"LIVE mode: the shared paper book holds {len(positions)} "
              f"position(s) from paper trading ({', '.join(names[:6])}"
              f"{'...' if len(names) > 6 else ''}). They are not monitored or "
              f"closed against live prices and feed nothing live; they resume "
              f"if the bot returns to paper mode.",
              action="paper_book_idle", result="LIVE_MODE",
              level=logging.WARNING,
              data={"count": len(positions), "symbols": names[:20]})

    @property
    def pending_ideas(self) -> list[TradeIdea]:
        return list(self._pending_ideas.values())

    # -- Portfolio Heat / Auto-Rebalance --

    def check_portfolio_heat(self) -> dict:
        """Compute portfolio exposure and determine if rebalancing is needed.

        Returns dict with:
          - total_exposure_pct: sum of position values / equity
          - max_single_exposure_pct: largest single position / equity
          - needs_rebalance: True if total > 60% or single > 30%
          - rebalance_actions: list of suggested reduction actions
        """
        snap = self.portfolio.snapshot()
        equity = snap.equity_usd
        if equity <= 0:
            return {
                "total_exposure_pct": 0.0,
                "max_single_exposure_pct": 0.0,
                "needs_rebalance": False,
                "rebalance_actions": [],
            }

        positions = self.portfolio.open_positions
        if not positions:
            return {
                "total_exposure_pct": 0.0,
                "max_single_exposure_pct": 0.0,
                "needs_rebalance": False,
                "rebalance_actions": [],
            }

        # Compute per-position exposure
        exposures: dict[str, float] = {}
        total_exposure = 0.0
        for pos in positions:
            pos_value = self.portfolio.get_position_value(pos.asset)
            exposure_pct = (pos_value / equity) * 100
            exposures[pos.asset] = exposure_pct
            total_exposure += exposure_pct

        max_single = max(exposures.values()) if exposures else 0.0

        # Determine rebalance need
        needs_rebalance = total_exposure > 60.0 or max_single > 30.0

        # Generate suggested actions
        actions: list[str] = []
        if needs_rebalance:
            for asset, exp_pct in sorted(exposures.items(), key=lambda x: -x[1]):
                if exp_pct > 30.0:
                    # Suggest reducing to 25%
                    reduce_pct = round((1 - 25.0 / exp_pct) * 100)
                    actions.append(f"Reduce {asset} by {reduce_pct}% (currently {exp_pct:.1f}% of equity)")
                elif total_exposure > 60.0 and exp_pct > 15.0:
                    # Suggest reducing larger positions proportionally
                    target = exp_pct * (55.0 / total_exposure)
                    reduce_pct = round((1 - target / exp_pct) * 100)
                    if reduce_pct > 5:
                        actions.append(f"Reduce {asset} by {reduce_pct}% (currently {exp_pct:.1f}% of equity)")

        return {
            "total_exposure_pct": round(total_exposure, 2),
            "max_single_exposure_pct": round(max_single, 2),
            "needs_rebalance": needs_rebalance,
            "rebalance_actions": actions,
        }

    def get_rebalance_signals(self) -> list[dict]:
        """Return rebalance signals for the War Room display.

        Respects a minimum 4-hour interval between checks to avoid
        excessive computation. Returns empty list if checked too recently.
        """
        now = time.monotonic()
        if self._last_rebalance_check and (now - self._last_rebalance_check) < self._rebalance_interval:
            return []

        self._last_rebalance_check = now
        heat = self.check_portfolio_heat()

        if not heat["needs_rebalance"]:
            return []

        signals = []
        for action in heat["rebalance_actions"]:
            signals.append({
                "type": "REBALANCE",
                "action": action,
                "total_exposure_pct": heat["total_exposure_pct"],
                "max_single_exposure_pct": heat["max_single_exposure_pct"],
                "timestamp": datetime.now(UTC).isoformat(),
            })

        if signals:
            audit(
                system_log,
                f"Rebalance needed: total={heat['total_exposure_pct']:.1f}%, "
                f"max_single={heat['max_single_exposure_pct']:.1f}%",
                action="rebalance_check",
                result="REBALANCE_NEEDED",
                data=heat,
            )

        return signals


def _seal_on_chain(record: str, trade_id: str, write: Callable[[], Any]) -> str:
    """Write one confirm-path record to the audit chain, and answer what the
    confirmer must be told when it could not be written: "" when it sealed.

    THE ORDER WAS PLACED BEFORE THE RECORD. `_confirm_trade_inner` seals the
    decision after `execute()` has filled, and the seal had no guard, so a
    chain that could not be appended to (a write cut short at its end made
    every later append raise; a full disk) raised out of `confirm_trade` over
    an open position: the Confirm button printed "Trade execution failed",
    auto-confirm skipped the notification, and the learner and the state
    transition written after the seal never ran. A refusal's record was the
    same shape -- and the critique HALT's sat inside a handler that reads any
    exception as "the critique could not complete", which in paper mode lets
    the halted trade proceed.

    What happened stands; a record that could not be written changes none of
    it. The failure is logged at ERROR with the driver's text (scrubbed), and the
    confirmer is told with the exception's CLASS only, because the answer
    reaches a chat.
    """
    try:
        write()
        return ""
    except Exception as exc:
        from bot.utils.secret_shapes import scrub_diagnostic
        audit(trade_log,
              f"AUDIT CHAIN: the {record} record for {trade_id} was NOT sealed "
              f"({type(exc).__name__}: {scrub_diagnostic(str(exc))[:200]}). "
              "What the confirm reported stands; this outcome is missing from "
              "the tamper-evident chain.",
              action="audit_seal", result="SEAL_FAILED", level=logging.ERROR,
              data={"trade_id": trade_id, "record": record,
                    "error": type(exc).__name__})
        return ("\n\n⚠️ This decision was NOT written to the audit "
                f"chain ({type(exc).__name__}). What is reported above stands; "
                "the missing record is logged for the operator.")
