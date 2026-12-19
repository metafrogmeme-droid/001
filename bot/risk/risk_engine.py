"""
RUNECLAW Risk Engine -- FAIL-CLOSED pre-trade gatekeeper.

23 independent pre-trade checks. ANY failure = REJECTED. No overrides.
Design: a check that cannot be evaluated REJECTS the trade (fail-closed) --
for the checks that carry the money. `config/risk_manifest.yaml` is the
authoritative per-check statement: 17 closed, 1 open, 3 skip.

RC-2026-022. That qualifier is load-bearing and this docstring used to omit
it, which is where the public /risk page got the categorical sentence "there
is no path where a check that could not be evaluated is treated as a check
that passed". There are fourteen such paths (counted 2026-11-21 by the AST
walk `tests/test_risk_page_does_not_overclaim_fail_closed.py::_skip_to_passed`
reads: eight on an absent source, six on an error). An advisory check whose
data source is absent appends a SKIP to the *passed* list -- no macro
calendar, no order-flow analyzer, not enough history for a VaR estimate -- and
six do the same when their own evaluation raises (USER_RISK_PREF,
REENTRY_COOLDOWN, FUNDING_CLOCK, INTENT_POLICY, VALIDATION, AUTHORITY).
FEE_AWARE was a seventh until it was made to fail closed: an opted-in fee
check that cannot be evaluated now rejects the trade.

A skip is never silent: each names itself and its reason on the decision
record, so `checks_passed` can be read against what was actually evaluated.
But it is counted with the passes, and a reader told "no path" would not know
to look.

Note: Check #17 (liquidity guard) lives in engine.py via OrderFlowAnalyzer,
not in this module.  It is fail-open (no data = pass) by design.

Units (audit V7, F-3) — RECONCILED:
  * Canonical unit: ``position_size_usd`` is MARGIN. The portfolio
    (``open_position``) and the LIVE executor both commit it as collateral and
    derive exchange notional = margin * leverage; ``get_position_value()`` also
    returns margin. The exposure checks (#2/#14/#15) therefore compare margin to
    margin directly — they no longer divide by leverage (that earlier
    normalization treated ``position_usd`` as a notional and understated each new
    position's committed margin by the leverage factor, i.e. the guards were ~5x
    too lenient). So these caps are margin/equity caps, which is also what makes
    the micro design viable ($100 margin -> $500 notional at 5x).
  * Loss-risk checks reason about NOTIONAL: the Portfolio VaR (#21) sums open
    position notionals and now adds the proposed position's notional
    (margin * leverage), not its margin, so it no longer mixes units.
  * ``MAX_LEVERAGE`` is the ceiling on the leverage any order is placed at
    (``bot.core.leverage.operator_standard``), and the executor's F-3 notional
    check refuses an order above margin * MAX_LEVERAGE (x1.05) as the backstop.
  * The margin is the margin at the SIZED leverage (``SIZING_LEVERAGE``, 5x),
    not at the venue's (10x since 11 October): notional = margin * the sized
    leverage, and the venue locks notional / its own leverage. So every cap
    here keeps the number it was written with and bounds the notional it
    bounded at 5x (``bot.core.leverage.order_standards``); live books are read
    at the same sized margin (``live_executor.sized_margin``).

Checks:
  1.  Circuit breaker status
  2.  Position size limit (fixed-fractional, capped at 20% notional)
  3.  Daily loss limit (realized + unrealized PnL)
  4.  Max drawdown limit
  5.  Max open positions
  6.  Risk-reward ratio minimum
  7.  Confidence threshold
  8.  Correlation / concentration per group
  9.  Consecutive loss streak
  10. Entry price sanity
  11. Stop-loss required
  12. Stale data guard
  13. Cooldown after loss
  14. Portfolio exposure limit
  15. Per-symbol exposure limit
  16. Volatility guard (ATR as % of price)
  17. Liquidity guard (fail-open, runs in engine.py via OrderFlowAnalyzer)
  18. Macro event risk state (EVENT_LOCKDOWN/BLACKOUT = reject)
  19. Multi-timeframe trend alignment (MTF_ALIGNMENT)
  20. Portfolio concentration via PCA on correlation matrix (CONCENTRATION_PCA)
  21. Portfolio VaR — parametric Value at Risk (PORTFOLIO_VAR)
  22. Taker 3-bar gate (Gate 2) — 3 consecutive bars confirming direction
  23. Bid dominance gate (Rule 20) — bid:ask >= 2:1 for LONG entries
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from collections import deque
from datetime import datetime
from typing import TYPE_CHECKING, Any, Callable, Optional, Sequence, TypeGuard, cast

from bot.compat import UTC

if TYPE_CHECKING:
    # Import only for type-checking so the forward-ref annotations on __init__
    # resolve (no runtime import cycle). These are the real types behind the
    # "PortfolioTracker"/"MacroCalendar" string annotations below.
    from bot.macro.calendar import MacroCalendar
    from bot.risk.portfolio import PortfolioTracker

from dataclasses import dataclass

from bot.config import CONFIG
from bot.core.leverage import (
    LeveragePair,
    leverage_floor,
    margin_risk_cap_pct,
    margin_risk_verdict,
    order_standards,
    set_margin_risk_cap,
    sized_for_venue,
    tighten_leverage_cap,
    venue_leverage,
)
from bot.core.signal_confidence import displayed_confidence
from bot.core.signal_levels import stop_under_floor
from bot.core.size_trace import note_size_step, reset_size_trace, size_basis, size_path
from bot.risk import ladder_shadow, scan_gate_scope
from bot.risk.held_book import HeldRow, direction_word, margin_read
from bot.risk.live_perf_gate import PAUSE as GOVERNOR_PAUSE
from bot.risk.live_perf_gate import governor_verdict, pause_reason, probe_clause
from bot.risk.quality_ladder import (
    kelly_confidence_factor,
    ladder_leverage,
    ladder_verdict,
    rungs_from_config,
)
from bot.utils.atomic_write import atomic_write_json
from bot.utils.durable_io import fsync_dir
from bot.utils.logger import audit, risk_log, trade_log
from bot.utils.models import ANALYZER_SOURCE, REGIME_UNMEASURED, RiskCheck, RiskVerdict, TradeIdea
from bot.utils.paths import state_path


# RC-AUD-007: explicit VaR result type, replacing the former magic-tuple
# sentinels ((-1,-1) = skip / (0.0,100.0) = zero-equity reject).  The dual-meaning
# tuple was correct but fragile: a future edit treating current_var==0.0 as "no
# data" could silently disable the VaR check.  An explicit status makes the
# skip-vs-evaluate decision unambiguous at the call site.
class VarStatus:
    """Explicit VaR evaluation status."""
    SKIP = "SKIP"   # insufficient data (<5 closed trades) — caller passes the check
    OK = "OK"       # VaR computed — caller compares proposed_var_pct against the limit
    # A held position's notional or side was never stated, so the LIVE book
    # cannot be modelled. Not a skip: the gate refuses it by name.
    UNREAD = "UNREAD"


@dataclass(frozen=True)
class VarResult:
    """Result of a portfolio-VaR computation.

    status is one of VarStatus.{SKIP, OK}.  The zero-equity "max risk = reject"
    case is encoded as status=OK with proposed_var_pct=100.0 so the call site's
    single ``proposed_var_pct > max_var`` comparison stays authoritative (a 100%
    VaR always exceeds the configured limit and therefore rejects).
    """
    status: str
    current_var_pct: float
    proposed_var_pct: float
    #: What a SKIP or UNREAD is about, and which path an OK came from, in the
    #: words the check line prints. "" is the paper proxy's own wording.
    note: str = ""


# RC-AUD-011: conservative default size-reduction multiplier applied when a
# size-reduction provider (macro / session) raises.  Failing toward SAFETY means
# we shrink the position rather than silently leaving it full-size.
_PROVIDER_FALLBACK_SIZE_MULT = 0.5

#: The pre-cap size reductions that ALSO tighten the notional cap, by kind.
#: The cap binds on ~every trade, so a reduction outside this set reaches the
#: order only when the cap does not bind, and the check line says so when it
#: does. Empty: on the frozen benchmark, letting them reach the order helped
#: majors_1h and cost alts_1h and corr_dense_1h, so which of them should is a
#: sizing decision rather than a correctness fix.
PRE_CAP_TIGHTENS_CAP: frozenset[str] = frozenset()

#: Every kind a pre-cap reduction records itself under.
PRE_CAP_KINDS = ("session", "session_fallback", "equity_curve", "governor",
                 "drawdown_recovery", "macro", "correlation")

# Persistence file for safety state (circuit breaker, loss streak, daily PnL).
# Survives restarts so a crash cannot silently clear protective limits.
# F-15 FIX: validate state dir path to prevent traversal.
# C2-44 FIX: resolve relative paths and validate containment.
_state_dir = os.environ.get("RUNECLAW_STATE_DIR", "data")
_resolved_state_dir = os.path.realpath(_state_dir)
if os.path.isabs(_state_dir) and not _resolved_state_dir.startswith(os.getcwd()):
    import warnings
    warnings.warn(
        f"RUNECLAW_STATE_DIR={_state_dir!r} resolves to {_resolved_state_dir!r} "
        "which is outside cwd. Using default 'data' instead.",
        stacklevel=1,
    )
    _state_dir = "data"
elif ".." in os.path.normpath(_state_dir).split(os.sep):
    import warnings
    warnings.warn(
        f"RUNECLAW_STATE_DIR={_state_dir!r} contains '..' traversal. "
        "Using default 'data' instead.",
        stacklevel=1,
    )
    _state_dir = "data"
_STATE_FILE = os.path.join(_state_dir, "risk_state.json")


# Known correlation groups for crypto assets.
# Assets NOT in this map are treated as their own group (group=symbol),
# so correlation limits only bind for mapped pairs.
_CORRELATION_GROUPS: dict[str, str] = {
    # Bitcoin ecosystem
    "BTC/USDT": "BTC", "WBTC/USDT": "BTC",
    # Ethereum ecosystem
    "ETH/USDT": "ETH", "STETH/USDT": "ETH", "WETH/USDT": "ETH",
    # Alt L1s — tend to move together in risk-off
    "SOL/USDT": "ALT_L1", "AVAX/USDT": "ALT_L1", "NEAR/USDT": "ALT_L1",
    "SUI/USDT": "ALT_L1", "APT/USDT": "ALT_L1", "DOT/USDT": "ALT_L1",
    "ADA/USDT": "ALT_L1", "ATOM/USDT": "ALT_L1", "TON/USDT": "ALT_L1",
    "HBAR/USDT": "ALT_L1", "TRX/USDT": "ALT_L1", "FTM/USDT": "ALT_L1",
    "SEI/USDT": "ALT_L1", "INJ/USDT": "ALT_L1",
    # Meme coins
    "DOGE/USDT": "MEME", "SHIB/USDT": "MEME", "PEPE/USDT": "MEME",
    "FLOKI/USDT": "MEME", "WIF/USDT": "MEME", "BONK/USDT": "MEME",
    "BRETT/USDT": "MEME", "MEME/USDT": "MEME",
    # Solana ecosystem (non-meme) — correlated via SOL beta
    "JUP/USDT": "SOLANA_ECO", "JTO/USDT": "SOLANA_ECO",
    "PYTH/USDT": "SOLANA_ECO", "RAY/USDT": "SOLANA_ECO",
    "ORCA/USDT": "SOLANA_ECO", "JITO/USDT": "SOLANA_ECO",
    "TENSOR/USDT": "SOLANA_ECO", "DRIFT/USDT": "SOLANA_ECO",
    "HNT/USDT": "SOLANA_ECO", "MOBILE/USDT": "SOLANA_ECO",
    "W/USDT": "SOLANA_ECO",
    # DeFi blue chips
    "UNI/USDT": "DEFI", "AAVE/USDT": "DEFI", "LINK/USDT": "DEFI",
    "MKR/USDT": "DEFI", "SNX/USDT": "DEFI", "CRV/USDT": "DEFI",
    "LDO/USDT": "DEFI", "COMP/USDT": "DEFI",
    # L2s
    "ARB/USDT": "L2", "OP/USDT": "L2", "MATIC/USDT": "L2",
    "STRK/USDT": "L2", "ZK/USDT": "L2",
    # AI narrative
    "FET/USDT": "AI", "RENDER/USDT": "AI", "TAO/USDT": "AI",
    "RNDR/USDT": "AI", "AGIX/USDT": "AI",
    # Exchange tokens
    "BNB/USDT": "CEX", "CRO/USDT": "CEX", "OKB/USDT": "CEX",
    # US Stock tokenized (Track 3) — grouped by sector
    # Primary tokenized ("ON" suffix)
    "AAPLON/USDT": "STOCK_TECH", "MSFTON/USDT": "STOCK_TECH",
    "GOOGLON/USDT": "STOCK_TECH", "AMZNON/USDT": "STOCK_TECH",
    "METAON/USDT": "STOCK_TECH", "NVDAON/USDT": "STOCK_TECH",
    "AMDON/USDT": "STOCK_TECH", "TSLAON/USDT": "STOCK_TECH",
    "QQQON/USDT": "STOCK_INDEX", "SPYON/USDT": "STOCK_INDEX",
    # Replica RWA ("R" prefix)
    "RAAPL/USDT": "STOCK_TECH", "RMSFT/USDT": "STOCK_TECH",
    "RGOOGL/USDT": "STOCK_TECH", "RAMZN/USDT": "STOCK_TECH",
    "RMETA/USDT": "STOCK_TECH", "RNVDA/USDT": "STOCK_TECH",
    "RAMD/USDT": "STOCK_TECH", "RTSLA/USDT": "STOCK_TECH",
    "RSPY/USDT": "STOCK_INDEX", "RQQQ/USDT": "STOCK_INDEX",
    "RCOIN/USDT": "STOCK_CRYPTO", "RHOOD/USDT": "STOCK_CRYPTO",
    "RARM/USDT": "STOCK_SEMI", "RMRVL/USDT": "STOCK_SEMI",
    "RDELL/USDT": "STOCK_TECH", "RINTC/USDT": "STOCK_SEMI",
}

# Shared bucket for any symbol NOT in _CORRELATION_GROUPS. Pooling unmapped
# symbols here (instead of treating each as its own group) stops a basket of
# alts from collectively dodging the per-group correlation cap.
_UNMAPPED_GROUP = "UNMAPPED_ALT"

# How a live-book gate's refusal reads when it is measured and not enforced.
_NOT_ENFORCED = "live book; not enforced: LIVE_BOOK_RISK_GATES_ENABLED is off"


def _sane_peak(val: object) -> TypeGuard[float]:
    """A restorable equity high-water mark: a positive finite number that is
    not absurd. A tampered 10^12 would pin the drawdown near 100% forever."""
    return (isinstance(val, (int, float)) and not isinstance(val, bool)
            and 0 < float(val) < 1e12)


def _is_account_key(val: object) -> TypeGuard[str]:
    """An account name as `_select_live_account` records one: a venue id."""
    return (isinstance(val, str) and len(val) <= 32 and val.isascii()
            and val == val.lower() and val.replace("_", "").isalnum())


def sizing_standard_now() -> int:
    """The SIZED standard (`order_standards(...).sized`), for the readers that
    turn a margin into a notional outside `evaluate`'s own reading: the VaR
    gates and the audit record. They read ``default_leverage`` raw, which was
    the 5x the margins are written at only while the venue standard was 5x;
    at a 10x venue it would have doubled every proposed notional."""
    try:
        from bot.config import RUNTIME
        override = RUNTIME.leverage_override
    except Exception:
        override = None
    return order_standards(CONFIG.exchange, override).sized


class RiskEngine:
    """
    Pre-trade and post-trade risk checks.
    Design principle: a check that cannot be evaluated REJECTS the trade --
    on the 17 the manifest marks `fail_behavior: closed`. One is fail-open by
    design (LIQUIDITY) and the advisory checks skip; see the module docstring,
    which no longer states this categorically because it was not true.
    23 independent checks -- all must pass (20 in-engine + #17 liquidity in engine.py via OrderFlowAnalyzer + #22 taker 3-bar + #23 bid dominance).

    Threading model: RUNECLAW runs on a single-threaded asyncio event loop.
    The RLock exists as a defensive measure but does NOT guarantee correctness
    under true multi-threaded use.  Known lock-ordering issue: evaluate() holds
    _lock → calls portfolio.snapshot() (portfolio._lock), while
    portfolio.close_position() holds portfolio._lock → calls record_trade_result()
    (_lock).  This is safe only because both paths execute on the same thread.
    If RUNECLAW is ever made multi-threaded, the lock ordering must be resolved first.
    """

    #: The governor probe's clock (see `__init__`). A class default as well, so
    #: an engine a test builds with `__new__` reads "no close on record"
    #: rather than raising inside a status property.
    _last_close_time: Optional[float] = None
    #: When the operator last cleared a governor PAUSE by hand
    #: (`clear_governor_pause`), epoch seconds; None is "never". Class defaults
    #: for the same `__new__` reason as the clock above.
    _governor_cleared_at: Optional[float] = None
    #: When each close in `_realized_pnl_window` happened, appended in lockstep
    #: with it so the two align from their NEWEST end (`_governor_closes`).
    #: None until the first close is stamped; built lazily by `_close_stamps`.
    _realized_stamps: "Optional[deque[Optional[float]]]" = None
    #: Whose live peak `_live_equity_peak` is (`_select_live_account`). A class
    #: default for the `__new__` reason above: `drawdown_status` reads it.
    _live_peak_account: str = ""

    def __init__(self, portfolio: "PortfolioTracker", state_file: Optional[str] = None,  # noqa: F821
                 macro_calendar: Optional["MacroCalendar"] = None,  # noqa: F821
                 macro_provider: Optional[Any] = None,
                 order_flow_analyzer: Optional[Any] = None) -> None:  # noqa: F821
        self._portfolio = portfolio
        self._circuit_open = False
        self._consecutive_losses = 0
        self._last_loss_time: Optional[float] = None  # epoch seconds
        # When this account last closed a position NOBODY COULD PRICE. Read by
        # the post-loss COOLDOWN check beside `_last_loss_time` and by nothing
        # else: an unpriced close is not a loss, so it must not count toward
        # the streak, the probe or the governor window -- but it is the close
        # the bot understood least, and waiting 120s on it is the cheap side of
        # the asymmetry `engine.loss_cooldown_reason` states. In-memory, as
        # the engine-wide pause it replaces for a per-user account always was.
        self._last_unpriced_close_time: Optional[float] = None
        # Re-entry cooldown ledger: last REAL fill time per symbol (epoch/sim
        # seconds), stamped by note_symbol_entry() at the actual open. Read by
        # the REENTRY_COOLDOWN check in _evaluate_locked. In-memory only (a
        # restart clears it — fail-open for a short-horizon churn guard). Stays
        # empty when REENTRY_COOLDOWN_ENABLED is off, so behaviour is unchanged.
        self._last_entry_by_symbol: dict[str, float] = {}
        # Backtests pin this to the replayed bar time (epoch seconds) so
        # time-based guards measure SIMULATED elapsed time, not wall-clock —
        # a replay covers months of bars in seconds of wall time, so a
        # wall-clock cooldown-after-loss would otherwise latch the whole
        # remaining run after the first loss. Live code never sets this.
        self._sim_now: Optional[float] = None
        self._circuit_breaker_trips = 0
        # Why/when the breaker last tripped, so a DAILY-LOSS trip can auto-reset
        # at day rollover while drawdown/streak/manual trips stay manual.
        self._circuit_trip_cause: str = ""        # "daily_loss" | "drawdown" | "streak" | "manual"
        self._circuit_trip_day: str = ""          # UTC YYYY-MM-DD of the trip
        # WHEN it tripped, epoch seconds from the engine's own clock. The
        # breaker card prints this and never the moment a monitor pass
        # noticed: a restart with the breaker persisted open announced a
        # fresh trip "Triggered At: <boot time>". Restored by
        # `_restore_trip_time`; None when the trip on record carries no time.
        self._circuit_trip_at: Optional[float] = None
        # HOW the breaker last closed, and what it had been open for. Three
        # paths close it (a manual /reset or /resume, the daily-loss reset at
        # UTC day rollover, the streak cool-off) and the cleared card used to
        # print one sentence for all of them: "Risk limits are back within
        # tolerance". After a manual reset of a drawdown trip nothing was
        # measured as back: the peak was discarded and is re-measured from
        # the next read. In memory only: the card is built in this process
        # right after the clear, and a restart is not a clear.
        self._circuit_cleared_how: str = ""       # "manual" | "daily_rollover" | "streak_cooloff"
        self._circuit_cleared_at: Optional[float] = None
        self._circuit_cleared_cause: str = ""     # the cause that was cleared
        self._circuit_cleared_trip_at: Optional[float] = None
        # What a manual reset did to the PERSON-level peak: "" when this
        # engine has no person identity, "reseeded", or "unreadable:<Cls>"
        # when the store would not read and the peak stayed.
        self._person_peak_reseed: str = ""
        # The last evaluation's SIGNED daily P&L over its base, and which
        # book it was ("live" / "paper"). `_last_known_daily_loss_pct` is the
        # MAGNITUDE the gate compares, and a card printing it behind a minus
        # sign turned a winning day into a "Daily loss". None until an
        # evaluation measures it.
        self._last_known_daily_pnl_pct: Optional[float] = None
        self._last_known_daily_pnl_basis: str = ""
        self._total_checks = 0
        self._total_rejections = 0
        # Gate telemetry + strangle-watchdog counters (see gate_stats() /
        # eval_stats()): per-gate pass/fail/skip buckets, cumulative
        # evaluated/approved totals, and when something last passed.
        self._gate_stats: dict[str, dict[str, int]] = {}
        self._eval_total = 0
        self._approved_total = 0
        self._last_approval_time: Optional[float] = None
        # C2-45 FIX: deque with maxlen auto-prunes, no manual size checks needed
        self._rejection_history: deque[dict] = deque(maxlen=50)
        self._lock = threading.RLock()
        # Guardian Intent Compiler: an optional compiled strategy-intent policy
        # this engine consults in evaluate() (set by the engine at construction /
        # reload). None → no policy; the hook is inert. See set_intent_policy().
        self._intent_policy: Optional[dict] = None
        # Guardian Authority Envelope: an optional compiled custody envelope this
        # engine consults in evaluate() (bot/guardian/authority.py), plus the venue
        # it is bound to (so the envelope's allowed_venues can be checked at the
        # gate). None → no envelope; the hook is inert. See set_authority_envelope().
        self._authority_envelope: Optional[dict] = None
        self._authority_venue: Optional[str] = None
        # Optional rolling-24h notional ledger for the envelope's daily cap. When
        # bound, evaluate() reads spent-today from it and records an approved
        # trade's notional; None → the daily cap is checked with spent=0 (the
        # per-trade cap still binds). See bot/guardian/authority_ledger.py.
        self._authority_ledger: Any = None
        self._state_file = str(state_path(state_file or _STATE_FILE))
        self._macro_calendar = macro_calendar
        self._macro_provider = macro_provider  # v2: enhanced macro-event provider
        self._order_flow = order_flow_analyzer  # Gate 2 + Rule 20
        # Regime-aware risk (Feature #3)
        self._current_regime: str = REGIME_UNMEASURED
        self._current_vol_state: str = "NORMAL"
        # v2: macro size multiplier from last evaluation
        self._last_macro_size_multiplier: float = 1.0
        # C2-42: persist last computed daily loss for fail-safe fallback
        self._last_known_daily_loss_pct: float = 0.0
        # Last order flow signal for gate checks
        self._last_of_signal: Optional[Any] = None
        # C2-34: combined state saver — when set, _save_state delegates to this
        self._combined_saver: Optional[Callable] = None
        # Phase 3 of multi-venue: person-level position count across EVERY
        # venue this caller trades. Injected (set_person_totals_fn) because a
        # RiskEngine deliberately does not know whose it is — the engine that
        # bound it does. Unset means single-venue, and every cap below reads
        # exactly the number it always read.
        self._person_totals_fn: Optional[Callable] = None
        # Phase 3, drawdown: whose engine this is, and how to stop this
        # person's OTHER venues. Both unset means single-venue.
        self._person_user_id: str = ""
        self._person_halt_fn: Optional[Callable] = None
        # A READER writes nothing the bot owns (`make_reader`).
        self._reader: bool = False
        # A backtest sizes its own book and keeps its own state file. The
        # ladder ledger is the bot's file: recording a replay into it rewrites
        # the bot's rows, and a book that places a limit every bar rewrites
        # the whole file once per idea.
        self._records_ladder_ledger: bool = True
        # Initialised BEFORE _load_state(), which may restore a persisted
        # value into it (PERSIST_LIVE_DRAWDOWN_PEAK). The first version set
        # this 20 lines below the load and silently stomped every restored
        # peak back to 0.0 — the restore ran, audited PEAK_RESTORED, and had
        # no effect. Init-after-load is invisible in review; a test caught it.
        self._live_equity_peak: float = 0.0  # high-water mark for live drawdown
        # WHOSE high-water mark `_live_equity_peak` is: the account (venue)
        # whose equity set it, and the peaks of the accounts not being read
        # right now (`_select_live_account`). One number for every account let
        # a /venue switch compare the new account's balance to the old one's
        # peak: driven, bitget at $1,000 then bybit at $300 read
        # "DRAWDOWN: 70.0% >= 7.0%" and tripped the breaker on a move of zero.
        self._live_peak_account: str = ""
        self._live_equity_peaks: dict[str, float] = {}
        # LIVE daily-loss accumulator. Its comment used to read "in-memory
        # (rebuild after restart is safe — a fresh day starts flat)". A fresh
        # DAY starts flat; a restart is not a fresh day. Lose 4.5% against a
        # 5% cap, redeploy, lose 4.5% again, and the gate reads 4.5% while the
        # day is really 9.0% — the breaker that exists to stop exactly that
        # never trips, and this deployment redeploys often.
        self._live_daily_pnl: float = 0.0
        self._live_daily_day: str = ""      # "YYYY-MM-DD" the accumulator is for
        # F-01: reload persisted safety state so restarts don't clear the breaker
        self._load_state()
        # Feature: Equity curve circuit breaker
        self._equity_history: list[float] = []
        self._equity_curve_halved: bool = False
        self._equity_curve_paused: bool = False
        # Feature: Drawdown recovery mode
        self._in_drawdown_recovery: bool = False
        self._recovery_start_dd: float = 0.0
        # Feature: Live-performance governor — rolling window of realized closed
        # trade PnLs. In memory; the engine seeds it at boot from the executor's
        # closed-trade record (`seed_realized_window`), because an empty window
        # fails OPEN until min_samples accrue, which lifted a PAUSE on every
        # restart.
        self._realized_pnl_window: deque[float] = deque(maxlen=100_000)
        # WHEN the newest close happened, priced or not: the governor's probe
        # clock (`governor_probe_in_seconds`). A PAUSE opens nothing, so with a
        # flat book the window above can never change and the pause is a
        # permanent latch; the probe is its way out, timed from the last close
        # as the loss-streak probe is timed from the last loss. Seeded at boot
        # from the same closed-trade record the window is, so a restart does
        # not restart the wait. None is "no close on record", and a probe
        # timed from nothing is refused rather than allowed.
        self._last_close_time: Optional[float] = None
        # The per-close RETURN (net P&L over the notional) of the same closes,
        # for those whose notional the venue stated: the live per-trade VaR
        # proxy's record (`_compute_live_var`). Seeded beside the window.
        self._realized_return_window: deque[float] = deque(maxlen=100_000)
        # LIVE account-level loss tracking. In pure-live mode the paper
        # portfolio is never updated (the exchange is the source of truth),
        # so the daily-loss and drawdown breakers — which read the paper
        # snapshot — could never trip on real losses. These accumulate the
        # LIVE realized PnL (fed by record_live_trade_result from the live
        # close callback) and the LIVE equity high-water mark, so the same
        # breakers protect a live account. UTC-day reset; in-memory (rebuild
        # after restart is safe — a fresh day starts flat).
        # _live_daily_pnl / _live_daily_day are initialised ABOVE _load_state()
        # for the same reason _live_equity_peak is — see there. They are
        # RESTORED from disk now, so an init here would stomp the restore.
        # _live_equity_peak is initialised ABOVE _load_state() — see there.
        # Last live equity seen by evaluate(). Only ever set in LIVE mode, so
        # None means "no live evaluation yet" and the reporter says paper.
        self._last_live_equity: float | None = None
        # The venue's own unrealized PnL beside that equity, or None when the
        # balance document did not carry one. The drawdown trip reason reads
        # it: a drop the realized and unrealized figures explain is a losing
        # book, not a transfer or a wrong reading.
        self._last_live_unrealized: float | None = None
        # Which field the live equity above came from (`fetch_balance`'s
        # `equity_source`), or None: not stated. The tier card says "open
        # positions marked to market included" only when it names one.
        self._last_live_equity_source: str | None = None
        # Feature: Rolling return correlation (V2)
        # #49: (timestamp, price) points so cross-asset returns align on a common
        # time grid, not by list position. In-memory only (not persisted).
        self._price_history: dict[str, list[tuple[float, float]]] = {}
        # Round 7 Phase 1: forward-looking correlation cap. Approved-but-not-yet-
        # filled entries keyed by idea id → (correlation_group, direction, ts).
        # Registered by the caller (backtest/live) between risk approval and fill;
        # _check_correlation counts them alongside OPEN positions so a correlated
        # same-bar cluster can't all pass the per-group cap. Empty (and unused)
        # while correlation_forward_intents_enabled is off → byte-identical.
        self._pending_intents: dict[str, tuple[str, str, float]] = {}
        # Feature: Warning rate circuit breaker
        # Tracks infrastructure warnings (EXCEPTION/CRITICAL_FAIL audit events).
        # If any single warning key fires > threshold times in the sliding window,
        # signal generation is paused until the rate drops.
        self._warning_events: deque[tuple[float, str]] = deque(maxlen=500)
        self._warning_rate_window: float = 3600.0   # 1 hour sliding window
        self._warning_rate_threshold: int = 5        # >5 of same key per hour = trip
        self._warning_rate_tripped: bool = False
        self._warning_rate_trip_key: str = ""

    @property
    def circuit_breaker_active(self) -> bool:
        return self._circuit_open

    @property
    def circuit_trip_cause(self) -> str:
        """Why the breaker is currently open: 'daily_loss' | 'drawdown' |
        'streak' | 'manual' | '' (not tripped). Lets alerts state the real
        reason instead of guessing."""
        return self._circuit_trip_cause

    @property
    def circuit_trip_at(self) -> Optional[float]:
        """When the breaker tripped, epoch seconds, or None when the trip on
        record carries no time (no trip, or a state a build before this
        field wrote)."""
        return self._circuit_trip_at

    @property
    def last_breaker_clear(self) -> Optional[dict]:
        """How the breaker LAST closed in this process, or None when it has
        not closed here (a breaker that was never open, or one a build before
        this record closed). The cleared card reads this instead of printing
        one sentence for three different events:

        ``how``: ``"manual"`` (a /reset or /resume), ``"daily_rollover"``
        (the daily-loss trip auto-reset at UTC day change) or
        ``"streak_cooloff"``; ``at``: epoch seconds on the engine's clock;
        ``cause`` and ``tripped_at``: what it had been open for and since;
        ``person_peak``: what a manual reset did to the person-level peak
        (``""`` not applicable, ``"reseeded"``, ``"unreadable:<Class>"``).
        """
        if not self._circuit_cleared_how:
            return None
        return {
            "how": self._circuit_cleared_how,
            "at": self._circuit_cleared_at,
            "cause": self._circuit_cleared_cause,
            "tripped_at": self._circuit_cleared_trip_at,
            "person_peak": self._person_peak_reseed,
        }

    def _record_breaker_clear(self, how: str) -> None:
        """Remember how the breaker is closing, BEFORE the trip fields are
        zeroed: the record carries the cause and time that are about to be
        forgotten."""
        self._circuit_cleared_how = how
        self._circuit_cleared_at = self._now()
        self._circuit_cleared_cause = self._circuit_trip_cause
        self._circuit_cleared_trip_at = self._circuit_trip_at
        self._person_peak_reseed = ""

    def _reseed_person_peak(self) -> None:
        """Forget the PERSON-level peak on a manual reset, exactly as the
        engine's own `_live_equity_peak` is forgotten beside it.

        `PersonPeakStore.reseed` was written for this path and nothing called
        it: `reset_circuit_breaker` re-seeded only this engine's peak, so on
        an engine with a person identity the TIGHTEN-ONLY person drawdown
        kept the old peak and the breaker re-tripped on the very next
        evaluation after /reset -- the "still halted after reset" loop the
        engine-level re-seed exists to end, one dimension over. An engine
        with no person identity (the shared operator engine) has nothing to
        re-seed. A store that will not read keeps its peaks (forgetting one
        means writing the file) and the result says so, because a reset that
        can re-trip is not the reset the card describes.
        """
        uid = str(getattr(self, "_person_user_id", "") or "")
        if not uid:
            self._person_peak_reseed = ""
            return
        try:
            from bot.risk.person_peak import get_person_peak_store
            get_person_peak_store().reseed(uid)
        except Exception as exc:
            self._person_peak_reseed = f"unreadable:{type(exc).__name__}"
            risk_log.error(
                "person-level peak NOT re-seeded on manual reset (%s): a "
                "person-level drawdown can re-trip on the next evaluation",
                type(exc).__name__)
            audit(risk_log, "Person-level peak not re-seeded on manual reset",
                  action="person_peak", result="UNREADABLE",
                  data={"user": uid, "error": type(exc).__name__})
            return
        self._person_peak_reseed = "reseeded"
        audit(risk_log, "Person-level peak re-seeded on manual reset",
              action="person_peak", result="RESEEDED", data={"user": uid})

    def last_daily_pnl_reading(self) -> tuple[Optional[float], str]:
        """``(signed percent of equity, basis)`` from the last evaluation that
        measured today's P&L, or ``(None, "")`` when none has since this
        process started. `_last_known_daily_loss_pct` is the MAGNITUDE the
        gate compares and cannot say whether the day is up or down; a card
        that printed it behind a minus sign called a winning day a loss, and
        the public accessor that fed it went with that card (no reader)."""
        return self._last_known_daily_pnl_pct, self._last_known_daily_pnl_basis

    @property
    def consecutive_losses(self) -> int:
        return self._consecutive_losses

    @property
    def rejection_history(self) -> list[dict]:
        """Recent risk rejections for audit/display.
        C2-43 FIX: deepcopy prevents callers from mutating internal state."""
        import copy
        return copy.deepcopy(list(self._rejection_history))

    # ── Warning rate circuit breaker ──────────────────────────────────────
    @property
    def warning_rate_breaker_active(self) -> bool:
        """True if infrastructure warnings are firing too frequently."""
        return self._warning_rate_tripped

    @property
    def trading_blocked_by(self) -> str:
        """Why trades are being REJECTED right now, or "" if they are not.

        `circuit_breaker_active` answers a narrower question than its name
        suggests: it covers daily_loss / drawdown / streak / manual, and NOT
        the warning-rate breaker, which is a separate flag. Every operator
        surface showed the narrow one.

        On 2026-07-29 the warning-rate breaker rejected a live trade while
        /health reported `circuit_breaker_active: false`, and the operator
        relayed "circuit breaker clear" twice while trades were being turned
        away. A breaker that stops trading and appears nowhere is not a
        breaker anyone can act on.

        This is the question people actually mean. Deliberately additive:
        circuit_breaker_active keeps its meaning, because a dozen call sites
        drive alerts and resume logic off that exact definition and widening
        it underneath them would trade one wrong answer for another.

        Covers the three gates in evaluate() that reject regardless of the
        idea — circuit, warning-rate, loss-streak. It deliberately does NOT
        cover the idea-dependent checks (size, confidence, correlation, …):
        those turn away one trade, not all trading, and folding them in would
        make this field the same kind of overclaim it exists to fix.

        One edge it cannot see: the loss-streak probe additionally requires a
        FLAT book, and a property has no live open count. When a probe is due
        this returns "" — trading is conditionally open — which is the safer
        direction to be wrong in, since it never reports blocked while trades
        are going through.
        """
        if self._circuit_open:
            return self._circuit_trip_cause or "circuit"
        if self._warning_rate_tripped:
            return f"warning_rate:{self._warning_rate_trip_key or 'unknown'}"
        # The soft loss-streak latch turns away every new entry until a probe
        # comes due. It is below the visible hard breaker by design, which is
        # exactly why it needs to be named here.
        try:
            _ss = self.streak_state()
            if _ss.get("latched") and _ss.get("probe_in_seconds") != 0:
                return f"loss_streak:{_ss.get('consecutive_losses')}"
        except Exception:
            pass
        # The two PAUSES in evaluate() that refuse every idea whatever it is.
        # Neither was named here, so on 2026-09-25 a scan card rejected NEAR
        # with "LIVE_PERF_GOVERNOR: trading paused" and /start answered
        # "Active | LIVE" six minutes later: every surface that asks this
        # property was told entries were open. The governor's reading is the
        # one evaluate() applies (`governor_verdict`); a read that raises
        # leaves it out, which is also what evaluate() does, because its
        # multiplier fails open to 1.0 on the same error. A probe that is due
        # is left out for the loss-streak's reason: whether it may run also
        # needs a flat book, which a property cannot count.
        try:
            _gov = self.live_perf_inputs()
            if governor_verdict(**_gov)[1] == GOVERNOR_PAUSE:
                _probe_in = self.governor_probe_in_seconds()
                if _probe_in != 0:
                    return pause_reason(_gov["samples"], _gov["win_rate"],
                                        _probe_in, CONFIG.risk.live_perf_probe_hours)
        except Exception:
            pass
        if self._equity_curve_paused:
            return "equity_curve_pause"
        return ""

    def _warnings_guard(self) -> threading.Lock:
        """The warning deque's own lock, held only for its few operations, so
        a warning recorded on the main loop never waits on an `evaluate` the
        scan lane's thread holds `_lock` for. Made on first use;
        ``dict.setdefault`` is atomic, so two threads get the same lock."""
        lock = self.__dict__.get("_warnings_lock")
        if lock is None:
            lock = self.__dict__.setdefault("_warnings_lock", threading.Lock())
        return cast(threading.Lock, lock)

    def record_warning(self, key: str) -> None:
        """Record an infrastructure warning event (EXCEPTION, CRITICAL_FAIL, etc).

        Called from audit sites in live_executor/analyzer when a catch block
        fires.  If the same ``key`` fires more than ``_warning_rate_threshold``
        times within ``_warning_rate_window`` seconds, the warning rate breaker
        trips and blocks new trades until the rate subsides.
        """
        now = time.time()
        # Under the deque's own lock (`_warnings_guard`): the executor records
        # warnings on the main loop while `evaluate` prunes the same deque on
        # the scan lane's thread, and two threads that both see it non-empty
        # and both pop raise IndexError.
        with self._warnings_guard():
            self._warning_events.append((now, key))
            # Prune stale events
            cutoff = now - self._warning_rate_window
            while self._warning_events and self._warning_events[0][0] < cutoff:
                self._warning_events.popleft()
            # Count occurrences of this key in the window
            count = sum(1 for _, k in self._warning_events if k == key)
        if count > self._warning_rate_threshold:
            if not self._warning_rate_tripped:
                self._warning_rate_tripped = True
                self._warning_rate_trip_key = key
                audit(risk_log,
                      f"WARNING RATE BREAKER TRIPPED: '{key}' fired {count}x "
                      f"in last {self._warning_rate_window:.0f}s "
                      f"(threshold: {self._warning_rate_threshold})",
                      action="warning_rate_breaker", result="TRIPPED",
                      data={"key": key, "count": count,
                            "threshold": self._warning_rate_threshold},
                      level=logging.CRITICAL)
        else:
            # Auto-recover when rate drops below threshold
            if self._warning_rate_tripped and self._warning_rate_trip_key == key:
                self._warning_rate_tripped = False
                audit(risk_log,
                      f"Warning rate breaker cleared: '{key}' rate back to {count}",
                      action="warning_rate_breaker", result="CLEARED",
                      data={"key": key, "count": count})

    def _refresh_warning_rate_breaker(self) -> None:
        """Time-based auto-clear for the warning-rate breaker.

        record_warning()'s inline clear only fires on a FRESH event of the tripped
        key — so a transient burst that simply STOPS would latch the breaker
        forever (nothing re-evaluates once the key goes quiet). Called on every
        evaluate(): prune events out of the window and clear the breaker when the
        tripped key's rate has genuinely subsided below threshold.
        """
        if not self._warning_rate_tripped:
            return
        cutoff = self._now() - self._warning_rate_window
        key = self._warning_rate_trip_key
        with self._warnings_guard():
            while self._warning_events and self._warning_events[0][0] < cutoff:
                self._warning_events.popleft()
            count = sum(1 for _, k in self._warning_events if k == key)
        if count <= self._warning_rate_threshold:
            self._warning_rate_tripped = False
            audit(risk_log,
                  f"Warning rate breaker auto-cleared: '{key}' rate subsided to {count}",
                  action="warning_rate_breaker", result="AUTO_CLEARED",
                  data={"key": key, "count": count})

    def warning_rate_summary(self) -> dict[str, int]:
        """Return counts of each warning key in the current window."""
        now = time.time()
        cutoff = now - self._warning_rate_window
        counts: dict[str, int] = {}
        with self._warnings_guard():
            events = list(self._warning_events)
        for ts, key in events:
            if ts >= cutoff:
                counts[key] = counts.get(key, 0) + 1
        return counts

    def set_order_flow_signal(self, signal) -> None:
        """Cache the latest OrderFlowSignal for Gate 2 / Rule 20 checks."""
        self._last_of_signal = signal

    def set_order_flow_analyzer(self, analyzer) -> None:
        """Set the order flow analyzer for Gate 2 / Rule 20."""
        self._order_flow = analyzer

    def gate_stats(self) -> dict[str, dict]:
        """Per-gate pass/fail/skip counters accumulated over this process's
        evaluations — the evidence base for tuning gate thresholds."""
        return {k: dict(v) for k, v in sorted(
            getattr(self, "_gate_stats", {}).items())}

    def eval_stats(self) -> dict:
        """Cumulative idea-evaluation counters for the strangle watchdog:
        total evaluated, total approved, and when something last passed."""
        return {
            "evaluated": getattr(self, "_eval_total", 0),
            "approved": getattr(self, "_approved_total", 0),
            "last_approval_time": getattr(self, "_last_approval_time", None),
        }

    def streak_state(self) -> dict:
        """Loss-streak / probe posture for operator surfaces (/status,
        dashboard). probe_in describes the half-open recovery: seconds until
        a probe trade is allowed (0 = allowed now, None = gate not latched
        or probing disabled)."""
        soft = self._soft_loss_streak_limit(CONFIG.risk.max_consecutive_losses)
        latched = self._consecutive_losses >= soft
        probe_in = None
        probe_s = CONFIG.risk.loss_streak_probe_hours * 3600.0
        if latched and probe_s > 0 and self._last_loss_time is not None:
            probe_in = max(0.0, probe_s - (self._now() - self._last_loss_time))
        return {
            "consecutive_losses": self._consecutive_losses,
            "soft_limit": soft,
            "hard_limit": CONFIG.risk.max_consecutive_losses,
            "latched": latched,
            "probe_in_seconds": probe_in,
            "circuit_breaker_open": self._circuit_open,
        }

    def governor_probe_in_seconds(self) -> Optional[float]:
        """Seconds until a PAUSED governor lets one probe entry through: 0 when
        it is due now, None when there is nothing to wait for (probing is off,
        or no close is on record to time it from).

        Says nothing about whether the governor IS paused -- `live_perf_inputs`
        and `governor_verdict` answer that -- and nothing about the book: the
        probe also needs no position open, which `evaluate` counts."""
        probe_s = CONFIG.risk.live_perf_probe_hours * 3600.0
        if probe_s <= 0 or self._last_close_time is None:
            return None
        return max(0.0, probe_s - (self._now() - self._last_close_time))

    def _probe_in_or_none(self) -> Optional[float]:
        try:
            return self.governor_probe_in_seconds()
        except Exception:
            return None

    def _probe_cooled(self, since: Optional[float], hours: float,
                      open_count: int) -> Optional[float]:
        """Hours since ``since`` when a half-open probe may run now, else None.

        ONE reading for the two latches that need a way out: the loss-streak
        gate (timed from the last loss) and the live-performance governor
        (timed from the last close). Both refuse every entry, and a refusal
        opens nothing, so without a probe neither can ever clear. A probe runs
        only with no position open, one at a time; an unknown start time, or a
        probe period of 0, is no probe at all."""
        probe_s = hours * 3600.0
        if probe_s <= 0 or since is None or open_count != 0:
            return None
        elapsed = self._now() - since
        if elapsed < probe_s:
            return None
        return elapsed / 3600.0

    @property
    def stats(self) -> dict:
        return {
            "total_checks": self._total_checks,
            "total_rejections": self._total_rejections,
            "circuit_breaker_trips": self._circuit_breaker_trips,
            "consecutive_losses": self._consecutive_losses,
        }

    def set_sim_time(self, when: "datetime") -> None:
        """Pin the engine's clock to a replayed bar timestamp (backtest only).

        While set, loss timestamps are recorded in simulated time and the
        cooldown-after-loss guard measures simulated elapsed seconds. Live
        code never calls this, so live behavior is byte-identical.
        """
        self._sim_now = when.timestamp()

    def _now(self) -> float:
        """Current time in epoch seconds — simulated bar time under backtest
        replay (see set_sim_time), wall-clock otherwise."""
        return self._sim_now if self._sim_now is not None else time.time()

    def _utc_day(self) -> str:
        """The UTC day the LIVE daily-PnL accumulator is keyed by, from the
        engine's own clock. One rule: the writer (`record_live_trade_result`),
        the restore (`_restore_live_daily`), the reset and the reader below
        all ask this, so no two of them can disagree about when a day ends."""
        return time.strftime("%Y-%m-%d", time.gmtime(int(self._now())))

    def live_daily_pnl_today(self) -> float:
        """The LIVE realized daily PnL the DAILY_LOSS breaker gates on, for the
        current UTC day — a READ of the accumulator with the writer's own day
        rule applied. The writer only rolls the day over on the next close, so
        a reader at 00:30 UTC before the first close of the day would otherwise
        be handed yesterday's total under today's name. ``0.0`` here is a
        measurement: no live close has been recorded for today. Realized only —
        open positions are not marked into it, and a surface printing it must
        say so. Never raises past the lock."""
        with self._lock:
            if self._live_daily_day != self._utc_day():
                return 0.0
            return float(self._live_daily_pnl)

    def note_unpriced_close(self) -> None:
        """Start this account's post-loss wait for a close whose P&L could
        not be read. Not the streak (an unpriced close is not a loss), not the
        loss-streak probe, not the governor window, not the daily accumulator.
        It DOES restart the governor's probe clock: a close happened, and a
        probe that closed unpriced taught the window nothing, so the next one
        waits its full period rather than following it at once. Never raises
        -- a close path calls it."""
        try:
            with self._lock:
                self._last_unpriced_close_time = self._now()
                self._last_close_time = self._now()
                # Saved, as the loss path saves `_last_loss_time`: a wait kept
                # in memory only is lifted by a restart inside it.
                self._save_state()
        except Exception as exc:
            risk_log.debug("note_unpriced_close skipped: %s", exc)

    def record_trade_result(self, pnl: float) -> None:
        """Track consecutive losses for streak-based circuit breaker."""
        with self._lock:
            self._record_trade_result_locked(pnl)

    def record_live_trade_result(self, pnl: float, *,
                                 notional: Optional[float] = None,
                                 isolated_equity: bool = False) -> None:
        """Record a LIVE realized close into every account-level protection.

        ``notional`` is the close's stated notional (`position_size_basis`),
        which turns the P&L into the per-close return the live VaR proxy
        reads; None (never stated) records no return, never a 0.

        The live close callback calls this instead of record_trade_result so
        that, in pure-live mode (paper portfolio never updated), the
        consecutive-loss breaker, live-performance governor, and equity
        throttle all see real outcomes — AND the daily-loss breaker gets a
        live daily-PnL accumulator to gate on (see the DAILY_LOSS check).
        UTC-day roll resets the accumulator. Never raises.

        ``isolated_equity`` still adds the close to that daily accumulator.
        It does not move the streak, the governor window, or the return
        window: those are the crypto book's memory. The tokenized-equity
        bucket asks for this when it is on.
        """
        try:
            with self._lock:
                if isolated_equity:
                    day = self._utc_day()
                    if day != self._live_daily_day:
                        self._live_daily_day = day
                        self._live_daily_pnl = 0.0
                    self._live_daily_pnl += float(pnl)
                    return
                self._record_trade_result_locked(float(pnl))
                day = self._utc_day()
                if day != self._live_daily_day:
                    self._live_daily_day = day
                    self._live_daily_pnl = 0.0
                self._live_daily_pnl += float(pnl)
                if notional is not None and float(notional) > 0:
                    self._realized_return_window.append(float(pnl) / float(notional))
        except Exception as exc:  # never let accounting break the close path
            risk_log.debug("record_live_trade_result skipped: %s", exc)

    def recent_live_closes(self, n: int) -> list[float]:
        """The newest ``n`` realized closes in the live-performance window,
        oldest first: the record the adaptive auto-confirm bar reads in live
        mode (`RuneClawEngine._adapt_auto_confirm_threshold`). Every entry is
        a PRICED close, because an unpriced one feeds no window."""
        with self._lock:
            return list(self._realized_pnl_window)[-int(n):] if n > 0 else []

    def seed_realized_window(self, pnls: Sequence[float],
                             returns: Sequence[float] = (),
                             last_close_at: Optional[float] = None,
                             stamps: Optional[Sequence[Optional[float]]] = None) -> int:
        """Rebuild the live-performance window from the closed-trade record.

        The window is memory and a restart empties it, so a governor that had
        PAUSED a losing live book resumed full size on the next boot, and fails
        open until `live_perf_min_samples` new closes arrive. This deployment
        redeploys often (the daily-loss accumulator is restored for the same
        reason). The executor's closed-trade record is on disk, and
        `live_executor.realized_close_pnls` reads the closes this window is fed.

        Only an EMPTY window is seeded: a window that already holds closes was
        fed live, and appending the record again would count each close twice.
        The streak, the cooldown and the daily accumulator are NOT touched:
        they are persisted in the risk state already, and replaying closes
        through `_record_trade_result_locked` would count them twice.
        ``returns`` seeds the per-close return window the same way (only when
        it is empty) from `live_executor.realized_close_returns`: the live VaR
        proxy's record, which a restart emptied for the same reason.
        ``last_close_at`` (`live_executor.realized_close_last_at`) is when the
        newest close happened: the governor's probe clock, set only when no
        close has been stamped in this process, so a restart does not restart
        the probe's wait and a close already seen is never moved back.
        ``stamps`` (`live_executor.realized_close_stamps`) is when each of
        ``pnls`` happened, in the same order: a manual clear of a PAUSE scores
        only the closes after it (`_governor_closes`), and a restart must not
        forget which those are. Stamps whose count does not match the closes
        are not guessed at: every seeded close is then unstamped, which the
        governor reads as before any clear.
        Returns how many closes were seeded into the P&L window.
        """
        with self._lock:
            if self._last_close_time is None and last_close_at is not None:
                self._last_close_time = float(last_close_at)
            if not self._realized_return_window and returns:
                self._realized_return_window.extend(float(r) for r in returns)
            if self._realized_pnl_window:
                return 0
            values = [float(p) for p in pnls]
            self._realized_pnl_window.extend(values)
            seeded_stamps = (list(stamps) if stamps is not None
                             and len(stamps) == len(values) else [None] * len(values))
            self._close_stamps().extend(None if t is None else float(t)
                                        for t in seeded_stamps)
            return len(values)

    def _close_stamps(self) -> "deque[Optional[float]]":
        """The per-close time deque, built on first use (an engine a test
        builds with `__new__` has none) with the P&L window's own bound, so
        the two evict together once both are full."""
        if self._realized_stamps is None:
            self._realized_stamps = deque(maxlen=self._realized_pnl_window.maxlen)
        return self._realized_stamps

    def _governor_closes(self) -> list[float]:
        """The closes the live-performance governor scores, oldest first.

        Every close in the window, until the operator clears a PAUSE by hand;
        after that, only the closes that happened after the clear
        (`clear_governor_pause`). The window itself is untouched, because Kelly,
        the equity throttle and the adaptive auto-confirm bar read it too and
        the operator's decision (2026-09-26) was that they keep the full record.

        The stamps align with the window from its NEWEST end: every append to
        one is an append to the other, and a window a test builds without
        stamps has none of its entries stamped. Read from that end, stamps left
        over from before the window was emptied (`reset_performance_window`)
        pair with nothing, so neither the reset nor the seed clears them. A close with no time on record
        is read as BEFORE the clear, for the reason the closed-trade record
        sorts an undated close oldest: nothing places it after one.
        """
        pnls = list(self._realized_pnl_window)
        cleared = self._governor_cleared_at
        if cleared is None:
            return pnls
        stamps = list(self._realized_stamps or ())
        k = min(len(pnls), len(stamps))
        if k == 0:
            return []
        return [p for p, t in zip(pnls[-k:], stamps[-k:])
                if t is not None and t > cleared]

    def clear_governor_pause(self) -> Optional[dict]:
        """The operator's manual way out of a governor PAUSE: start fresh.

        The operator's decision (2026-09-26), beside the 24h probe: after a
        clear the governor scores only the closes that happen from here on,
        so it trades at full size until `live_perf_min_samples` of them are
        on record (WARMUP), then scores them as usual and may pause again. The
        closes before the clear stay in the window for every other reader.

        Acts on a PAUSE and nothing else. A REDUCE is left alone: the ask was
        a way out of a pause, and resetting a REDUCE on every /resume would
        take away a size cut nobody asked to lift. None means nothing was
        cleared; otherwise the counts of the window that paused, for the card
        that says what it did. Counts only, never a dollar figure.

        Persisted in the risk state (`governor_cleared_at`), so a restart
        keeps the fresh start. A save that fails keeps it in this process
        only, and a restart then scores the full window again: the tighter
        direction, which is why it is not refused.
        """
        with self._lock:
            inp = self.live_perf_inputs()
            _mult, status = governor_verdict(**inp)
            if status != GOVERNOR_PAUSE:
                return None
            samples = int(inp["samples"])
            wins = int(round(float(inp["win_rate"]) * samples))
            self._governor_cleared_at = self._now()
            audit(risk_log,
                  f"Live-performance governor pause cleared by hand: {wins} of the "
                  f"last {samples} closes had won; it now scores only closes after "
                  "this one",
                  action="governor", result="CLEARED",
                  data={"wins": wins, "samples": samples,
                        "min_samples": int(inp["min_samples"])})
            self._save_state()
            return {"wins": wins, "samples": samples,
                    "min_samples": int(inp["min_samples"])}

    def _record_trade_result_locked(self, pnl: float) -> None:
        # Live-performance governor: record EVERY realized close (win/loss/flat)
        # so the rolling window reflects the true recent win rate + net PnL.
        self._realized_pnl_window.append(float(pnl))
        self._last_close_time = self._now()
        self._close_stamps().append(self._last_close_time)
        if pnl < 0:
            self._consecutive_losses += 1
            self._last_loss_time = self._now()
            self._save_state()
            if self._consecutive_losses >= CONFIG.risk.max_consecutive_losses:
                self._trip_circuit_breaker(
                    f"consecutive loss streak: {self._consecutive_losses}",
                    cause="streak",
                )
        elif pnl > 0:
            # C-06 FIX: A single small win should not erase a long loss streak.
            # Decrement by 1 instead of resetting to 0, so recovery from e.g.
            # 4 consecutive losses requires multiple wins, not just one dust win.
            self._consecutive_losses = max(0, self._consecutive_losses - 1)
            self._save_state()
        # C2-09 FIX: pnl == 0.0 (breakeven) — no change to streak.
        # A breakeven trade is neither a win nor a loss and should not
        # decrement the loss streak counter.

    def record_equity_snapshot(self, equity: float) -> None:
        """Record equity for equity curve circuit breaker analysis."""
        self._equity_history.append(equity)
        # Cap history
        max_len = CONFIG.risk.equity_curve_ma_period * 3
        if len(self._equity_history) > max_len:
            self._equity_history = self._equity_history[-max_len:]

        # Check equity curve health
        ma_period = CONFIG.risk.equity_curve_ma_period
        if len(self._equity_history) >= ma_period:
            ma = sum(self._equity_history[-ma_period:]) / ma_period
            std = (sum((x - ma) ** 2 for x in self._equity_history[-ma_period:]) / ma_period) ** 0.5

            pause_threshold = ma - std * CONFIG.risk.equity_curve_pause_stddev

            if equity < pause_threshold:
                if not self._equity_curve_paused:
                    self._equity_curve_paused = True
                    audit(risk_log,
                          f"Equity curve circuit breaker: PAUSED (equity ${equity:.0f} < {pause_threshold:.0f})",
                          action="equity_curve_cb", result="PAUSED")
            elif equity < ma:
                if not self._equity_curve_halved:
                    self._equity_curve_halved = True
                    audit(risk_log,
                          f"Equity curve: HALVED sizing (equity ${equity:.0f} < MA ${ma:.0f})",
                          action="equity_curve_cb", result="HALVED")
                # Reset pause if we're above pause threshold
                if self._equity_curve_paused:
                    self._equity_curve_paused = False
                    audit(risk_log, "Equity curve: un-paused (above pause threshold)",
                          action="equity_curve_cb", result="UNPAUSED")
            else:
                # Above MA = healthy
                if self._equity_curve_halved or self._equity_curve_paused:
                    self._equity_curve_halved = False
                    self._equity_curve_paused = False
                    audit(risk_log, "Equity curve: restored to full sizing",
                          action="equity_curve_cb", result="RESTORED")

    def check_drawdown_recovery(self, current_dd_pct: float) -> None:
        """Check if we should enter/exit drawdown recovery mode."""
        max_dd = self._effective_max_drawdown_pct()
        recovery_threshold = max_dd * 0.7  # enter recovery at 70% of max DD
        exit_threshold = max_dd * 0.3       # exit when DD drops to 30% of max

        if not self._in_drawdown_recovery and current_dd_pct >= recovery_threshold:
            self._in_drawdown_recovery = True
            self._recovery_start_dd = current_dd_pct
            audit(risk_log,
                  f"Drawdown recovery mode ACTIVATED (DD={current_dd_pct:.1f}%)",
                  action="dd_recovery", result="ACTIVATED")
        elif self._in_drawdown_recovery and current_dd_pct <= exit_threshold:
            self._in_drawdown_recovery = False
            audit(risk_log,
                  f"Drawdown recovery mode DEACTIVATED (DD={current_dd_pct:.1f}%)",
                  action="dd_recovery", result="DEACTIVATED")

    @property
    def equity_curve_size_multiplier(self) -> float:
        """Get current equity curve sizing multiplier."""
        if self._equity_curve_paused:
            return 0.0  # no trading
        if self._equity_curve_halved:
            return 0.5
        return 1.0

    @property
    def live_performance_size_multiplier(self) -> float:
        """Sizing multiplier from the live-performance governor.

        Scores the most-recent ``live_perf_window`` realized closed trades:
          - **1.0 (healthy)** — win rate above the reduce threshold AND the
            window is net-positive, OR fewer than ``live_perf_min_samples``
            trades so far (fail OPEN — never penalise a cold start).
          - **0.0 (pause)** — win rate at/below ``live_perf_pause_winrate`` AND
            the window is net-negative: the strategy is losing both often and on
            balance, so stop trading.
          - **live_perf_reduce_mult (reduce)** — otherwise underperforming
            (win rate at/below ``live_perf_reduce_winrate`` OR net-negative).

        Tighten-only: the return is always in [0.0, 1.0]. Caller applies it as a
        pre-cap size reduction (and treats 0.0 as a pause/reject), exactly like
        the equity-curve breaker. Fail-open on any error → 1.0.
        """
        try:
            mult, _status = governor_verdict(**self.live_perf_inputs())
            return mult
        except Exception:
            return 1.0

    def live_perf_inputs(self) -> dict:
        """The governor's window and the configuration it is scored under.

        One read, so the multiplier and the diagnostic below cannot disagree
        about which closes they are describing — and so the nightly audit can
        re-score the SAME window under a candidate value without restating
        either the window or the branch.

        `win_rate` and `net` are None for an empty window rather than 0.0 and
        0.0: no closes is not a 0% win rate, and `governor_verdict` fails open
        on either being absent. The closes are `_governor_closes`: after a
        manual clear, only those since it.
        """
        window = CONFIG.risk.live_perf_window
        recent = self._governor_closes()[-window:]
        n = len(recent)
        wins = sum(1 for p in recent if p > 0)
        return {
            "enabled": bool(CONFIG.risk.live_performance_governor_enabled),
            "samples": n,
            "win_rate": (wins / n) if n else None,
            "net": sum(recent) if n else None,
            "min_samples": CONFIG.risk.live_perf_min_samples,
            "pause_winrate": CONFIG.risk.live_perf_pause_winrate,
            "reduce_winrate": CONFIG.risk.live_perf_reduce_winrate,
            "reduce_mult": CONFIG.risk.live_perf_reduce_mult,
        }

    @property
    def equity_throttle_multiplier(self) -> float:
        """Continuous size multiplier from the rolling-PF equity throttle.

        Maps the profit factor of the most recent ``equity_throttle_window``
        realized closes to [floor_mult, 1.0] via a linear ramp (see
        bot/risk/equity_throttle.py). Fails OPEN to 1.0 below
        ``equity_throttle_min_samples``, when PF is undefined (no losses in
        the window), or on any error. Tighten-only; never pauses.
        """
        try:
            from bot.risk.equity_throttle import rolling_profit_factor, throttle_multiplier
            cfg = CONFIG.risk
            recent = list(self._realized_pnl_window)[-cfg.equity_throttle_window:]
            if len(recent) < cfg.equity_throttle_min_samples:
                return 1.0
            pf = rolling_profit_factor(recent)
            return throttle_multiplier(
                pf, pf_full=cfg.equity_throttle_pf_full,
                pf_floor=cfg.equity_throttle_pf_floor,
                floor_mult=cfg.equity_throttle_floor_mult)
        except Exception:
            return 1.0

    def equity_throttle_state(self) -> dict:
        """Read-only diagnostic snapshot of the equity throttle.

        Returns ``{enabled, samples, pf, multiplier, status}`` where status is
        ``OFF``, ``WARMUP``, ``OK`` (full size), or ``THROTTLED``. PF is None
        while undefined (no losses in the window). Pure and fail-safe."""
        try:
            from bot.risk.equity_throttle import rolling_profit_factor
            cfg = CONFIG.risk
            enabled = bool(cfg.equity_throttle_enabled)
            recent = list(self._realized_pnl_window)[-cfg.equity_throttle_window:]
            n = len(recent)
            pf = rolling_profit_factor(recent) if n else None
            mult = self.equity_throttle_multiplier
            if not enabled:
                status = "OFF"
            elif n < cfg.equity_throttle_min_samples:
                status = "WARMUP"
            elif mult < 1.0:
                status = "THROTTLED"
            else:
                status = "OK"
            return {"enabled": enabled, "samples": n,
                    "pf": round(pf, 3) if pf is not None else None,
                    "multiplier": round(mult, 3), "status": status}
        except Exception:
            return {"enabled": False, "samples": 0, "pf": None,
                    "multiplier": 1.0, "status": "OFF"}

    def live_performance_state(self) -> dict:
        """Read-only diagnostic snapshot of the live-performance governor.

        Returns ``{enabled, samples, win_rate, net_pnl, multiplier, status}`` where
        status is one of: ``OFF`` (flag off), ``WARMUP`` (fewer than
        ``live_perf_min_samples`` closed trades), ``OK``, ``REDUCE``, or ``PAUSE``.
        Pure — never mutates state; fail-safe to an OFF/zeroed snapshot on error.
        Used by the admin /accounts view to surface why an account is throttled.
        """
        try:
            inp = self.live_perf_inputs()
            mult, status = governor_verdict(**inp)
            wr, net = inp["win_rate"], inp["net"]
            return {
                "enabled": inp["enabled"], "samples": inp["samples"],
                "win_rate": 0.0 if wr is None else round(wr, 3),
                "net_pnl": 0.0 if net is None else round(net, 2),
                "multiplier": mult, "status": status,
                # Seconds until the pause's probe entry (0 = due, None = no
                # probe to wait for); None unless the status is PAUSE. Read on
                # its own, so a probe that cannot be timed costs the snapshot
                # that one field and not its status.
                "probe_in_seconds": (self._probe_in_or_none()
                                     if status == GOVERNOR_PAUSE else None),
                # THE WINDOW THESE FIGURES ARE OVER, travelling with them.
                # Every other surface that prints the bot's recent record
                # chooses its own span — the nightly audit reads the last 40
                # closes — and a reader handed "win 22%" beside a proposal
                # about THIS governor cannot otherwise tell that the governor
                # scored a different set of trades. Same rule `summary.scored`
                # states one module over: the span belongs with the figure.
                "window": CONFIG.risk.live_perf_window,
                # When the operator last cleared a PAUSE by hand (epoch
                # seconds), or None. After a clear the window above holds only
                # the closes since it, and a reader handed "WARMUP, 2 closes"
                # beside a record of forty needs to know why.
                "cleared_at": self._governor_cleared_at,
            }
        except Exception:
            return {"enabled": False, "samples": 0, "win_rate": 0.0,
                    "net_pnl": 0.0, "multiplier": 1.0, "status": "OFF",
                    "probe_in_seconds": None, "window": None, "cleared_at": None}

    @property
    def in_drawdown_recovery(self) -> bool:
        return self._in_drawdown_recovery

    def update_price_history(self, symbol: str, price: float, ts: Optional[float] = None) -> None:
        """Record a (timestamp, price) point for rolling correlation / VaR.

        #49: the point is timestamped so cross-asset return series can be aligned
        on a common time grid rather than by list position. Callers feeding a whole
        watchlist on one tick should pass a SHARED ``ts`` for that tick, so a symbol
        that misses some ticks doesn't get its stale returns paired against another
        symbol's fresh ones. ``ts=None`` stamps wall-clock now (each call distinct →
        the VaR path then falls back to positional alignment, the prior behaviour)."""
        if symbol not in self._price_history:
            self._price_history[symbol] = []
        self._price_history[symbol].append((float(ts) if ts is not None else time.time(), float(price)))
        if len(self._price_history[symbol]) > 100:
            self._price_history[symbol] = self._price_history[symbol][-100:]

    # -- Guardian Intent Compiler --------------------------------------------
    def set_intent_policy(self, policy: Optional[dict]) -> None:
        """Bind (or clear) the compiled strategy-intent policy this engine
        consults in evaluate(). Thread-safe; ``None`` disables the hook."""
        with self._lock:
            self._intent_policy = policy or None

    def get_intent_policy(self) -> Optional[dict]:
        return self._intent_policy

    def set_authority_envelope(self, envelope: Optional[dict],
                               venue: Optional[str] = None) -> None:
        """Bind (or clear) the compiled custody envelope this engine consults in
        evaluate(). ``venue`` is the venue the bound credential trades on, so the
        envelope's ``allowed_venues`` can be checked at the gate; pass it when the
        envelope scopes venues. Thread-safe; ``None`` disables the hook."""
        with self._lock:
            self._authority_envelope = envelope or None
            self._authority_venue = (str(venue).lower().strip() if venue else None)

    def get_authority_envelope(self) -> Optional[dict]:
        return self._authority_envelope

    def set_authority_ledger(self, ledger: Any) -> None:
        """Bind (or clear) the rolling notional-spend ledger consulted for the
        envelope's daily cap. ``None`` disables it (daily cap checked with
        spent=0). Thread-safe."""
        with self._lock:
            self._authority_ledger = ledger

    def set_person_totals_fn(self, fn: Optional[Callable]) -> None:
        """Register ``callable() -> PersonTotals`` covering EVERY venue.

        Injected rather than looked up, because a RiskEngine does not know
        whose it is — the engine that bound it does. Unset (the default, and
        every single-venue deployment) leaves the caps reading exactly the
        numbers they always read.
        """
        self._person_totals_fn = fn

    def _person_totals_state(self) -> tuple:
        """``(state, totals)`` — the cross-venue read with its own failure kept
        apart from its absence.

        ``("unset", None)`` when nothing supplies the totals (a single-venue
        deployment: the count this engine holds IS the person's count);
        ``("read", totals)`` when the aggregator answered, which may still
        name venues it could not read; ``("raised", None)`` when it threw.
        `_person_totals` folds the last two-into-one for the gate, which fails
        CLOSED on it either way; a surface that prints the count needs the
        third word, because a raised aggregator rendered as "single venue"
        prints an exact ``2 / 5`` over a count whose cross-venue half failed.
        """
        fn = self._person_totals_fn
        if fn is None:
            return "unset", None
        try:
            return "read", fn()
        except Exception as exc:
            risk_log.warning("person-level totals unreadable: %s", exc)
            return "raised", None

    def _person_totals(self):
        """The cross-venue totals, or ``None`` when nothing supplies them.

        Fail-soft to ``None`` — which means "single venue", i.e. the ORIGINAL
        behaviour — rather than to a zeroed total, which would read as a
        person holding nothing anywhere and open every cap wide.
        """
        return self._person_totals_state()[1]

    def _person_open_positions(self) -> Optional[int]:
        t = self._person_totals()
        return None if t is None else int(getattr(t, "open_positions", 0) or 0)

    def _person_daily_loss_pct(self) -> Optional[float]:
        """Today's loss over the person's TOTAL equity, or ``None``.

        ``None`` on an incomplete reading, on purpose — see
        ``venue_aggregate.person_daily_loss_pct``. It also covers the
        single-venue case, where there is nothing to aggregate and the local
        number already IS the person's number.
        """
        t = self._person_totals()
        if t is None:
            return None
        try:
            from bot.risk.venue_aggregate import person_daily_loss_pct
            return person_daily_loss_pct(t)
        except Exception as exc:
            risk_log.warning("person-level daily loss unreadable: %s", exc)
            return None

    def book_snapshot(self):
        """A snapshot of the paper book this engine's gates read.

        For a reader outside the engine that has to describe the SAME book the
        gates did (the confirm path's self-critique), rather than guess again
        which book that is."""
        return self._portfolio.snapshot()

    def make_reader(self) -> None:
        """Write nothing the bot owns: no state file, no ladder ledger row.

        For an engine a SECOND process builds over the bot's data directory
        (`RuneClawEngine.detach_state_persistence`). The combined saver already
        refuses for a reader, but two writes did not pass through it: the
        ladder ledger, which rewrites its whole file from THIS process's memory
        (driven: the bot records three rows, the bridge's `/analyze` records
        one, and the file holds the bridge's one), and a per-user engine's own
        state file, which a reader's `risk_for` would write from a copy.
        Idempotent.
        """
        self._reader = True

    def set_person_identity(self, user_id: str, halt_fn: Optional[Callable] = None) -> None:
        """Tell this engine whose it is, for the person-level drawdown.

        The peak is keyed by user and shared across that person's venues, so
        unlike the other two caps this one cannot be answered from a stateless
        aggregation — it needs the key. ``halt_fn(reason)`` trips every venue
        engine for the same person; unset means single-venue and there is
        nothing else to halt.
        """
        self._person_user_id = str(user_id or "")
        self._person_halt_fn = halt_fn

    def _halt_person(self, reason: str) -> None:
        """Trip every venue engine belonging to this person. Best-effort.

        Best-effort on the FAN-OUT only: this engine's own breaker has already
        tripped at the call site, so a failure here narrows the halt rather
        than removing it. Logged loudly because a halt that reached fewer
        venues than intended is the one thing nobody should learn about later.
        """
        fn = getattr(self, "_person_halt_fn", None)
        if fn is None:
            return
        try:
            fn(reason)
        except Exception as exc:
            risk_log.error("person-level halt did NOT reach every venue: %s", exc)

    def _person_drawdown_pct(self) -> tuple:
        """``(percent, basis)`` off the person's shared peak, or ``(None, '')``.

        ``None`` — never 0.0 — when there is no peak, no readable equity, or an
        incomplete reading. Zero would read as "no drawdown", a confident
        all-clear assembled from nothing, on the gate that decides when to stop
        trading. The basis string is returned WITH the number because /risk
        already learned that an unattributed drawdown is unactionable: the
        engine reported a paper figure where a live one was enforced, and the
        operator could not tell which they were looking at.
        """
        uid = getattr(self, "_person_user_id", "")
        if not uid:
            return None, ""
        t = self._person_totals()
        if t is None or not t.complete or t.equity_usd is None:
            return None, ""
        try:
            from bot.risk.person_peak import get_person_peak_store
            dd = get_person_peak_store().drawdown_pct(uid, t.equity_usd)
        except Exception as exc:
            risk_log.warning("person-level drawdown unreadable: %s", exc)
            return None, ""
        if dd is None:
            return None, ""
        return dd, f"across {t.venues_read} venue(s)"

    def _person_totals_incomplete(self) -> str:
        """``''`` when the reading is whole, else which venues went unread.

        A string rather than a bool so the caller can say WHICH venue it could
        not see. "The count may be wrong" is not actionable; "could not read
        bybit" is.
        """
        t = self._person_totals()
        if t is None:
            return ""
        missing = tuple(getattr(t, "unreadable", ()) or ())
        return f"could not read {', '.join(missing)}" if missing else ""

    def evaluate(self, idea: TradeIdea, atr: Optional[float] = None, live_equity: Optional[float] = None, max_position_usd: Optional[float] = None, live_open_count: Optional[int] = None, as_of: Optional[datetime] = None, live_mode: bool = False, live_book: Optional[Sequence[HeldRow]] = None, live_account: str = "", fill_leverage: Optional[int] = None, live_unrealized_pnl: Optional[float] = None, live_equity_source: Optional[str] = None) -> RiskCheck:
        """
        Run all 23 pre-trade checks (16 in-engine + #17 liquidity + #18 macro + #19 MTF + #20 PCA + #21 VaR + #22 taker 3-bar + #23 bid dominance).
        Returns RiskCheck with APPROVED or REJECTED.
        Pass atr= for volatility guard check.
        Pass live_equity= to override paper equity for sizing in LIVE mode.
        Pass max_position_usd= to cap sizing at execution limit (e.g. micro-test $10).
        Pass live_open_count= to override paper open position count in LIVE mode.
        Pass live_mode=True when this is a LIVE evaluation, so that an
        unreadable `live_equity` is refused instead of silently falling back
        to the paper book. Defaults False: only the caller knows whether a
        `live_equity=None` means "paper" or "live, read failed".
        Pass live_book= (`live_executor.held_rows`) on a LIVE evaluation: the
        correlation caps, the two exposure caps and correlation sizing read
        the book the trade joins, and the paper tracker holds nothing a live
        fill wrote. None there is a book nobody handed in, never a flat one.
        Pass live_account= (the venue the live equity was read from): the
        live drawdown is measured against THAT account's high-water mark, and
        an account never seen before starts its own. Unnamed keeps whichever
        account the peak was last measured on.
        Pass fill_leverage= from the BACKTEST only: the leverage its fill
        opens at (`BacktestConfig.leverage`). Every other caller places at the
        operator standard, which the gate reads for itself; the risk-budget
        base and the margin-risk cap are measured at that one figure.
        """
        with self._lock:
            return self._evaluate_locked(idea, atr, live_equity=live_equity, max_position_usd=max_position_usd, live_open_count=live_open_count, as_of=as_of, live_mode=live_mode, live_book=live_book, live_account=live_account, fill_leverage=fill_leverage, live_unrealized_pnl=live_unrealized_pnl, live_equity_source=live_equity_source)

    def _evaluate_locked(self, idea: TradeIdea, atr: Optional[float] = None, live_equity: Optional[float] = None, max_position_usd: Optional[float] = None, live_open_count: Optional[int] = None, as_of: Optional[datetime] = None, live_mode: bool = False, live_book: Optional[Sequence[HeldRow]] = None, live_account: str = "", fill_leverage: Optional[int] = None, live_unrealized_pnl: Optional[float] = None, live_equity_source: Optional[str] = None) -> RiskCheck:
        self._total_checks += 1
        passed: list[str] = []
        failed: list[str] = []
        is_manual = getattr(idea, 'source', '') == 'manual'
        # The size trace starts HERE, on this evaluation: every step below
        # that changes the figure records what it left, and the check carries
        # which step decided it. Reset rather than appended, because an idea
        # is evaluated at proposal time and again at confirm time.
        reset_size_trace(idea)
        # The quality ladder's reading of THIS idea -- measured at its
        # confidence, or unmeasured (a manual ticket's stamp, an unreadable
        # field). Read once; the size half, the cap and the leverage half all
        # ask this one verdict. The table is read off this module's CONFIG so
        # a test that plants one drives it.
        _rungs, _rungs_note = rungs_from_config(CONFIG.risk)
        _ladder = ladder_verdict(idea, _rungs, _rungs_note)
        # THE LEVERAGE THE ORDER IS SIZED AT, read ONCE and read HERE, because
        # two readers below -- the risk-budget base and the quality ladder --
        # must be one reading. The backtest hands its fill leverage in
        # (`BacktestConfig.leverage`: 1 on a plain run, the sizing standard
        # under --honest); every other caller sizes at the SIZED standard
        # (`order_standards`: SIZING_LEVERAGE, never above the venue's), so a
        # trade's notional and its loss at the stop are what they were at 5x
        # whatever the venue is set to. A user's preference, the quality
        # ladder and the margin-risk cap only ever LOWER it, so a budget
        # divided by it bounds the loss at the stop at every leverage an order
        # can be sized at. The venue's leverage follows the sized one in
        # proportion (`venue_leverage`), and the margin-risk cap below is
        # measured there.
        try:
            from bot.config import RUNTIME
            _lev_override = RUNTIME.leverage_override
        except Exception:
            _lev_override = None
        _lev_pair: LeveragePair = order_standards(CONFIG.exchange, _lev_override)
        if fill_leverage is not None:
            _lev_std = max(1, int(fill_leverage))
        else:
            _lev_std = _lev_pair.sized
        # The book a new trade JOINS (bot/risk/held_book.py). Paper and
        # backtest: this engine's tracker, as always (`None` below). Live: the
        # executor's rows, which the caller hands in, because the tracker holds
        # nothing a live fill wrote. A live evaluation with no rows is a book
        # nobody read, which is not a flat one.
        _live_rows: Optional[tuple[HeldRow, ...]] = (
            tuple(live_book) if (live_mode and live_book is not None) else None)
        _book_unread = bool(live_mode) and live_book is None

        try:
            state = self._portfolio.snapshot()
        except Exception as exc:
            self._total_rejections += 1
            return RiskCheck(
                trade_id=idea.id,
                verdict=RiskVerdict.REJECTED,
                reason=f"Portfolio state unavailable: {exc}",
                checks_failed=[f"PORTFOLIO_STATE: {exc}"],
                timestamp=datetime.now(UTC),
            )

        # LIVE EQUITY MUST BE READABLE BEFORE ANY GATE MEASURES ANYTHING.
        #
        # `live_equity=None` carried two meanings and could not be told apart:
        # "paper mode" and "live, but the balance read failed". Three gates
        # branched on `if live_equity is not None and live_equity > 0` and sent
        # BOTH to the paper book — position sizing, the daily-loss breaker and
        # the drawdown breaker.
        #
        # On a live account that is worthless in the direction that spends
        # money. The comment above the daily-loss branch says why: "the paper
        # snapshot's daily_pnl is ~0 because live fills never touch the paper
        # portfolio". ~0 PnL over paper equity is ~0% loss and the paper
        # drawdown is ~0%, so neither breaker trips however the real account is
        # doing, while sizing keeps sizing against paper equity — the exact
        # thing its own comment says the live fix exists to prevent.
        #
        # So the caller now states which situation it is in, because only the
        # caller knows, and a LIVE evaluation with no readable equity is
        # REFUSED. An unmeasurable drawdown is not a passing one. This mirrors
        # the `Portfolio state unavailable` rejection directly above: the same
        # answer, for the same reason, one input further out.
        #
        # `> 0` rather than `is not None`: the gates below test `> 0`, so a
        # venue answering a zero balance, or a cache whose `.get("total", 0.0)`
        # found no total, reaches the same else. Refusing on a genuinely-zero
        # live balance is correct anyway — there is nothing to size against.
        if live_mode and (live_equity is None or live_equity <= 0):
            self._total_rejections += 1
            return RiskCheck(
                trade_id=idea.id,
                verdict=RiskVerdict.REJECTED,
                reason=("Live equity could not be read, so the daily-loss and "
                        "drawdown limits cannot be measured. Refusing rather "
                        "than evaluating this live trade against the paper book."),
                checks_failed=["LIVE_EQUITY: unreadable"],
                timestamp=datetime.now(UTC),
            )

        # ── Drive the previously-inert breaker feeders ───────────────────
        # Bug 20 (always on): time-based auto-clear so a stopped warning burst
        # can't latch the warning-rate breaker forever.
        self._refresh_warning_rate_breaker()
        # Bug 9 (opt-in): feed the equity-curve breaker. Its feeder was never
        # called, so the breaker was permanently inert. Gated — it adds a pause.
        if CONFIG.risk.equity_curve_breaker_enabled:
            try:
                self.record_equity_snapshot(state.equity_usd)
            except Exception:
                pass
        # Bug 21 (opt-in): update drawdown-recovery mode from the LIVE (recoverable)
        # drawdown so it can actually activate/deactivate. Gated — it adds a
        # higher-confidence + reduced-size restriction while underwater.
        if CONFIG.risk.drawdown_recovery_enabled:
            try:
                self.check_drawdown_recovery(
                    getattr(state, "current_drawdown_pct", state.max_drawdown_pct))
            except Exception:
                pass

        # LIVE FIX: In LIVE mode, use actual exchange equity for sizing
        # instead of paper portfolio equity.  This prevents sizing $2K
        # positions against $10K paper when the real account has $50.
        sizing_equity = state.equity_usd
        if live_equity is not None and live_equity > 0:
            sizing_equity = live_equity

        position_usd = sizing_equity * (CONFIG.risk.max_position_pct / 100.0)

        # Fixed-fractional risk sizing: the per-strategy risk budget is the
        # LOSS AT THE STOP, as a share of equity. The figure this gate answers
        # is a MARGIN at every site that opens a position (the live executor
        # places `size_usd * leverage / price` contracts; the practice fill and
        # the backtest open at their fill leverage), so the loss when the stop
        # is hit is margin x leverage x stop_distance -- and the base divides
        # by the leverage as well as the stop distance:
        #   margin = risk_budget / (stop_distance * leverage)
        # Divided by the stop distance alone (the shape this held until
        # 2026-09-28) the base was a NOTIONAL committed as margin, so a 2%
        # budget lost 2% x 5 at the stop at the 5x default, and the four
        # *_MAX_RISK_PCT knobs bound nothing under the notional cap. The cap
        # (check #2 below) still binds a tight stop; the budget binds a wide
        # one, which is what a budget is for.
        # This separation gives the check real authority: if a tight stop would
        # produce an oversized position, the check catches it and caps it.
        stop_distance_pct = abs(idea.entry_price - idea.stop_loss) / idea.entry_price if idea.entry_price > 0 else 0
        # C2-24 FIX: Floor at 0.1% to prevent near-zero stop distances from
        # producing astronomically large intermediate position values.
        stop_distance_pct = max(stop_distance_pct, 0.001)
        # Fixed-fractional size from the per-strategy risk budget. stop_distance_pct
        # is floored above so the branch is always taken; if it ever weren't,
        # position_usd retains the flat-notional value computed above as the
        # fallback. #54: dropped the redundant pre-assignment of risk_budget and
        # the uncapped_position_usd mirror — position_usd is the only value read below.
        if stop_distance_pct > 0:
            # Per-strategy-type risk budget scaling
            _st = getattr(idea, 'strategy_type', 'swing')
            st_risk_pct = CONFIG.strategy_types.get_max_risk_pct(_st)
            risk_budget = sizing_equity * (st_risk_pct / 100.0)
            position_usd = risk_budget / (stop_distance_pct * _lev_std)
            note_size_step(idea, f"fixed-fractional ({_st} risk {st_risk_pct:g}% / "
                                 f"stop {stop_distance_pct * 100:.2f}% at {_lev_std}x)",
                           position_usd)

        # Apply execution cap (e.g., micro-test $10 limit).
        # The risk engine must evaluate the ACTUAL position size that will
        # be executed, not the theoretical uncapped size.  Without this,
        # a $10 micro-test position on a $100 account (10% exposure) gets
        # rejected because the theoretical size (e.g., $43) exceeds 20%.
        if max_position_usd is not None and max_position_usd > 0:
            _before = position_usd
            position_usd = min(position_usd, max_position_usd)
            note_size_step(idea, "execution ceiling (per-account bound)", position_usd,
                           before=_before)
        # The size every multiplier below starts from. A flat high-conviction
        # margin REPLACES this base, and must then pass everything this gate
        # does to it (the check carries the product and the ceilings), or it
        # raises a size past limits that had already bound it.
        _base_usd = position_usd

        # C2-11 FIX: Compute macro size multiplier BEFORE the notional cap and
        # check #2, so the capped value reflects the macro-adjusted size.
        # The multiplier is applied defensively: only reductions (<=1.0) are
        # applied pre-check; any multiplier >1.0 is clamped to 1.0 here.
        _macro_size_mult = 1.0
        _macro_ctx = None
        if self._macro_provider is not None:
            try:
                _macro_ctx = self._macro_provider.get_context(symbol=idea.asset)
                self._last_macro_size_multiplier = _macro_ctx.size_multiplier
                if _macro_ctx.risk_state == "REDUCE" and _macro_ctx.size_multiplier < 1.0:
                    _macro_size_mult = _macro_ctx.size_multiplier
                elif _macro_ctx.size_multiplier > 1.0:
                    _macro_size_mult = 1.0  # never increase pre-cap
            except Exception as _macro_exc:
                # RC-AUD-011: fail toward SAFETY — a provider hiccup must not
                # silently drop the protective size reduction (leaving full size).
                # Apply a conservative default reduction and audit it.  Macro
                # check #18 below still runs fail-closed and may reject outright.
                _macro_size_mult = _PROVIDER_FALLBACK_SIZE_MULT
                audit(risk_log,
                      f"Macro provider error — applying conservative size×"
                      f"{_PROVIDER_FALLBACK_SIZE_MULT} fallback ({_macro_exc})",
                      action="macro_size_reduction", result="PROVIDER_ERROR_FALLBACK",
                      data={"multiplier": _PROVIDER_FALLBACK_SIZE_MULT,
                            "error": str(_macro_exc)},
                      level=logging.WARNING)

        # C2-29 FIX: Apply regime multiplier BEFORE the notional cap, so the cap
        # always has final authority.  Previously the multiplier was applied after
        # the cap, allowing STRONG_TREND_UP (1.5x) to push position 50% above it.
        # ── Apply regime-aware position size adjustment (Feature #3) ──
        # C2-36: set_regime is called by the scan/analyze pipeline before evaluate().
        # Here we just read the current regime params without mutating state.
        regime_params = self.get_regime_adjusted_params(self._current_regime, self._current_vol_state)
        regime_mult = regime_params.get("position_size_mult", 1.0)
        if regime_mult != 1.0:
            position_usd *= regime_mult
            note_size_step(idea, f"regime x{regime_mult:.2f}", position_usd)

        # Reductions that multiply the PRE-cap size and nothing else. The
        # notional cap below binds on ~every crypto trade (and on every trade of
        # a small live account), so a pre-cap multiplication alone is clamped
        # straight back to the same number: driven at $128 of equity, the
        # governor's REDUCE x0.50 left the order at $16.64 either way, with
        # "governor x0.50" on the size trace one step above the cap that undid
        # it. Each reduction records itself here. The cap site tightens the cap
        # by the kinds in PRE_CAP_TIGHTENS_CAP and names the rest as taken back.
        _pre_cap_only: list[tuple[str, str, float]] = []

        # Session-aware position sizing: reduce size in low-liquidity sessions.
        # Only reductions (mult < 1.0) applied pre-cap; never increases.
        try:
            from bot.core.session_aware import get_current_session
            # as_of lets the backtest pass the simulated bar time so session
            # sizing is causal and reproducible; live passes None → now.
            _session = get_current_session(now=as_of)
            _session_mult = _session.size_multiplier
            if _session_mult < 1.0:
                position_usd *= _session_mult
                note_size_step(idea, f"session x{_session_mult:.2f}", position_usd)
                _pre_cap_only.append(("session", f"session x{_session_mult:.2f}",
                                      _session_mult))
        except Exception as _session_exc:
            # RC-AUD-011: fail toward SAFETY.  The session sizer must never *block*
            # risk evaluation (it reduces, never rejects), but a provider error
            # must not silently leave the position full-size — apply a conservative
            # default reduction and audit it.
            position_usd *= _PROVIDER_FALLBACK_SIZE_MULT
            note_size_step(idea, f"session provider fallback x{_PROVIDER_FALLBACK_SIZE_MULT}",
                           position_usd)
            _pre_cap_only.append(("session_fallback",
                                  f"session provider fallback x{_PROVIDER_FALLBACK_SIZE_MULT}",
                                  _PROVIDER_FALLBACK_SIZE_MULT))
            audit(risk_log,
                  f"Session provider error — applying conservative size×"
                  f"{_PROVIDER_FALLBACK_SIZE_MULT} fallback ({_session_exc})",
                  action="session_size_reduction", result="PROVIDER_ERROR_FALLBACK",
                  data={"multiplier": _PROVIDER_FALLBACK_SIZE_MULT,
                        "error": str(_session_exc)},
                  level=logging.WARNING)

        # Equity curve circuit breaker sizing
        _eq_mult = self.equity_curve_size_multiplier
        if _eq_mult < 1.0:
            if _eq_mult <= 0:
                failed.append("EQUITY_CURVE: trading paused — equity below 2σ of MA")
                position_usd = 0.0  # #50: a paused trade reports size 0, not a phantom notional
                note_size_step(idea, "equity-curve breaker paused", position_usd)
            else:
                position_usd *= _eq_mult
                note_size_step(idea, f"equity-curve breaker x{_eq_mult:.2f}", position_usd)
                _pre_cap_only.append(("equity_curve", f"equity-curve breaker x{_eq_mult:.2f}",
                                      _eq_mult))

        # Live-performance governor (default ON): de-risk on REALIZED
        # recent results. Reduces size when the recent window underperforms and
        # pauses (rejects) when it is both losing often and net-negative. Only
        # ever tightens; no-op until live_perf_min_samples closed trades accrue.
        if CONFIG.risk.live_performance_governor_enabled:
            _gov_mult = self.live_performance_size_multiplier
            _gov_open = (live_open_count if live_open_count is not None
                         else state.open_positions)
            _gov_cooled = (self._probe_cooled(self._last_close_time,
                                              CONFIG.risk.live_perf_probe_hours, _gov_open)
                           if _gov_mult <= 0 else None)
            if _gov_cooled is not None:
                # THE WAY OUT OF A PAUSE (operator decision, 2026-09-25). A
                # pause opens nothing, so the window it scores can never change
                # on a flat book and the pause never lifts; since the window is
                # seeded at boot, a restart does not lift it either. After
                # `live_perf_probe_hours` with no position open, ONE entry goes
                # through at the reduce size. Its close enters the window: a
                # window that recovers leaves PAUSE on its own, and one that
                # does not re-arms the wait from that close.
                _probe_mult = CONFIG.risk.live_perf_reduce_mult
                position_usd *= _probe_mult
                passed.append(
                    f"LIVE_PERF_GOVERNOR: paused — probe entry allowed "
                    f"{_gov_cooled:.1f}h after the last close, sized x{_probe_mult:.2f}")
                note_size_step(idea, f"live-performance governor probe x{_probe_mult:.2f}",
                               position_usd)
                _pre_cap_only.append(("governor",
                                      f"live-performance governor probe x{_probe_mult:.2f}",
                                      _probe_mult))
            elif _gov_mult < 1.0:
                if _gov_mult <= 0:
                    failed.append(
                        "LIVE_PERF_GOVERNOR: trading paused — realized win rate "
                        "and net PnL below floor over recent window"
                        + probe_clause(self.governor_probe_in_seconds(),
                                       CONFIG.risk.live_perf_probe_hours, _gov_open))
                    position_usd = 0.0  # #50: paused → report size 0, not a phantom notional
                    note_size_step(idea, "live-performance governor paused", position_usd)
                else:
                    position_usd *= _gov_mult
                    note_size_step(idea, f"live-performance governor x{_gov_mult:.2f}",
                                   position_usd)
                    _pre_cap_only.append(("governor",
                                          f"live-performance governor x{_gov_mult:.2f}",
                                          _gov_mult))

        # Continuous equity throttle (opt-in, default OFF): scale size off the
        # rolling PF of recent realized closes — proportional degradation as
        # performance drifts, instead of waiting for a discrete breaker step.
        # Never pauses (floor > 0): reduced-size trades keep the window
        # refreshing so the throttle can observe recovery and re-scale.
        if CONFIG.risk.equity_throttle_enabled:
            _thr_mult = self.equity_throttle_multiplier
            if _thr_mult < 1.0:
                position_usd *= _thr_mult
                note_size_step(idea, f"equity throttle x{_thr_mult:.2f}", position_usd)
                passed.append(f"EQUITY_THROTTLE: size×{_thr_mult:.2f} "
                              "(rolling PF below full-size band)")

        # Per-user declared risk appetite. TIGHTEN-ONLY, like every multiplier
        # above it: `conservative` shrinks, and nothing a user can type into a
        # web form is ever allowed to make a position larger.
        #
        # Only the PER-USER engines carry an identity — the shared operator
        # engine's `_person_user_id` is "", which resolves to 1.0 — so an
        # operator or auto-trade path is byte-identical to before.
        #
        # Resolved HERE and applied in two places: this pre-cap multiply, and
        # the notional cap further down. See the cap site for why one without
        # the other is a no-op.
        _pref_mult, _pref_why = 1.0, "not evaluated"
        try:
            from bot.core.user_sizing import multiplier_for_user
            _pref_mult, _pref_why = multiplier_for_user(
                getattr(self, "_person_user_id", ""))
            if _pref_mult < 1.0 and CONFIG.risk.user_risk_pref_sizing_enabled:
                position_usd *= _pref_mult
                note_size_step(idea, f"risk preference x{_pref_mult:.2f}", position_usd)
                passed.append(f"USER_RISK_PREF: size x{_pref_mult:.2f} ({_pref_why})")
        except Exception as _pref_exc:
            # A preferences lookup must never affect a trade. Unlike the
            # session sizer above it, this one does NOT fall back to a
            # conservative reduction: that guard exists because a missing
            # session read leaves a real liquidity risk unmeasured, whereas a
            # missing preference leaves nothing unmeasured at all.
            _pref_mult = 1.0
            passed.append(f"USER_RISK_PREF: skipped (error: {_pref_exc})")

        # Trade QUALITY, measured (bot/risk/quality_ladder.py). `_ladder` was
        # read once at the top. The size half applies HERE, pre-cap, and AGAIN
        # to the notional cap below -- the cap binds on ~every crypto trade,
        # so a pre-cap multiply alone is clamped straight back to the same
        # number (the USER_RISK_PREF lesson, recorded at the cap site). An
        # unmeasured quality -- a manual ticket, whose confidence is a stamp
        # -- takes no rung and the line says so; a measured one on the top
        # rung says it kept full size, because a rule that fires silently on
        # one trade in three is a rule nobody can see working. TIGHTEN-ONLY:
        # the table refuses a multiplier above 1.0 before it gets here.
        if CONFIG.risk.quality_ladder_size_enabled:
            if not _ladder.measured:
                passed.append(f"QUALITY_LADDER: size not applied ({_ladder.why})")
            elif _ladder.size_mult < 1.0:
                position_usd *= _ladder.size_mult
                note_size_step(idea, f"quality ladder rung {_ladder.rung} "
                                     f"x{_ladder.size_mult:.2f}", position_usd)
                passed.append(f"QUALITY_LADDER: size x{_ladder.size_mult:.2f} ({_ladder.why})")
            else:
                passed.append(f"QUALITY_LADDER: full size ({_ladder.why})")
            if _ladder.table_note:
                passed.append(f"QUALITY_LADDER: {_ladder.table_note}")

        # Drawdown recovery mode: require higher confidence, reduce size.
        #
        # THE MEASURED READING, because this is a FLOOR and a floor cleared by a
        # figure nobody measured is not a floor. `DRAWDOWN_RECOVERY_CONF_MIN`
        # defaults 0.85 on the RAW scale, like every confidence floor here, and
        # `idea.confidence` is whatever the calibration curve left on the field.
        # Driven: a hand-typed ticket, whose 1.0 `build_manual_idea` STAMPS,
        # cleared the HIGHER bar this gate exists to impose while the account is
        # down -- `_high_conviction_margin`'s recorded defect, on the gate that
        # tightens during a drawdown -- and a measured 0.90 blend was refused
        # once a curve left 0.31 on the field.
        #
        # A stamp and an unreadable figure do not clear it, which is the same
        # ruling `_high_conviction_margin` takes: abstaining would be a
        # LOOSENING of a floor. The reason names which of the two it was.
        if self._in_drawdown_recovery:
            _dd_conf = displayed_confidence(idea)
            if not _dd_conf.clears(CONFIG.risk.drawdown_recovery_conf_min):
                failed.append(
                    f"DD_RECOVERY: confidence {_dd_conf.text()} ({_dd_conf.basis}) "
                    f"< {CONFIG.risk.drawdown_recovery_conf_min} (recovery mode)")
            _before = position_usd
            _dd_mult = CONFIG.risk.drawdown_recovery_size_mult
            position_usd *= _dd_mult
            note_size_step(idea, f"drawdown recovery x{_dd_mult:.2f}",
                           position_usd, before=_before)
            if _dd_mult < 1.0:
                _pre_cap_only.append(("drawdown_recovery",
                                      f"drawdown recovery x{_dd_mult:.2f}", _dd_mult))

        # C2-11: Apply macro reduction pre-cap
        if _macro_size_mult < 1.0:
            position_usd *= _macro_size_mult
            note_size_step(idea, f"macro x{_macro_size_mult:.2f}", position_usd)
            _pre_cap_only.append(("macro", f"macro x{_macro_size_mult:.2f}",
                                  _macro_size_mult))

        # Portfolio-aware correlation sizing (default ON). Shrink the
        # new trade when it stacks on existing open positions in the SAME
        # correlation group AND direction — the marginal portfolio risk of each
        # additional correlated, same-side bet is larger. Only reduces (mult in
        # [floor, 1.0]); the notional cap and check #2 below stay authoritative.
        # In live mode it reads the LIVE book (`_live_rows`); a book nobody
        # read sizes nothing down, and the refusal below says why.
        if CONFIG.risk.correlation_sizing_enabled or self._live_hardening():
            _corr_mult = (1.0 if _book_unread
                          else self._correlation_size_factor(idea, _live_rows))
            if _corr_mult < 1.0:
                if _live_rows is None or CONFIG.risk.live_book_risk_gates_enabled:
                    position_usd *= _corr_mult
                    note_size_step(idea, f"correlation x{_corr_mult:.2f}", position_usd)
                    _pre_cap_only.append(("correlation", f"correlation x{_corr_mult:.2f}",
                                          _corr_mult))
                else:
                    passed.append(
                        f"CORRELATION_SIZING: would size x{_corr_mult:.2f} "
                        f"({_NOT_ENFORCED})")

        # C-03 FIX: Cap position_usd at max_notional BEFORE check #2 runs.
        # The fixed-fractional formula (risk_budget / stop_distance) routinely
        # produces notional sizes far exceeding the risk budget itself (e.g.,
        # 13% budget / 3% stop = 433% of equity).  The cap reduces the actual
        # position to max_position_pct of equity — meaning the per-trade risk
        # is smaller than the budget (conservative), but the notional exposure
        # stays bounded.  Check #2 then re-asserts that this per-trade cap held
        # (a fail-closed invariant); the per-SYMBOL aggregate exposure limit
        # (max_symbol_exposure_pct) is enforced separately by check #15.
        # Kelly sizing (default ON; tighten-only). Take the SMALLER of
        # the fixed-fractional size and the half-Kelly size from realized history.
        # Kelly can only shrink the position, never grow it. With
        # KELLY_ON_RISK_ENABLED the fraction is equity lost at the stop, and a
        # short or non-positive record uses the floor risk budget instead of
        # the full fixed-fractional size. With that flag off, 0.0 still means
        # leave the size as-is. The hard cap + check #2 below remain
        # authoritative. Confidence SCALES the fraction (kelly_f * 0.5 * conf)
        # -- the MEASURED confidence: `_kelly_size_usd` asks the quality
        # ladder's reading, so a MANUAL ticket takes the unshrunk half-Kelly
        # because its confidence is a stamp rather than a measurement, and an
        # analyzer idea is shrunk by its own. It used to read the stamp
        # itself, which gave the same answer for exactly as long as the stamp
        # stayed 1.0.
        # Every step between the base and here multiplies (or pauses to 0), so
        # the ratio is their product.
        _base_multiplier = (position_usd / _base_usd) if _base_usd > 0 else None
        _kelly_ceiling: Optional[float] = None
        if CONFIG.risk.kelly_sizing_enabled:
            kelly_usd = self._kelly_size_usd(
                idea, sizing_equity, live_mode,
                stop_distance_pct=stop_distance_pct, leverage=_lev_std)
            if kelly_usd > 0:
                _kelly_ceiling = kelly_usd
                _before = position_usd
                position_usd = min(position_usd, kelly_usd)
                note_size_step(idea, "half-Kelly ceiling", position_usd, before=_before)

        # #47: the notional cap %. Per-strategy when enabled (a scalp can ride a
        # tighter ceiling than a position trade), else the global max_position_pct.
        # Resolved ONCE so the cap here and the POSITION_SIZE check below agree.
        if CONFIG.risk.per_strategy_notional_cap_enabled:
            _cap_strategy = getattr(idea, "strategy_type", "swing")
            _cap_pct = CONFIG.strategy_types.get_max_position_pct(
                _cap_strategy, CONFIG.risk.max_position_pct)
        else:
            _cap_pct = CONFIG.risk.max_position_pct

        max_notional_usd = sizing_equity * (_cap_pct / 100.0)
        # Every rule that tightens the CAP names itself here, so the size
        # trace can say which figure the cap was and what made it that.
        _cap_tight: list[str] = []
        # Volatility-targeted cap (default ON; tighten-only). The notional
        # cap binds on ~every crypto trade, so the engine effectively runs flat
        # margin — realized per-trade risk = margin×lev×stop% ∝ ATR%, scaling UP
        # with volatility (the inverse of risk parity). Float the binding cap
        # INVERSELY with ATR% so per-trade dollar risk is normalized toward
        # vol_target_atr_pct. Fail-open (mult=1.0) on missing/zero ATR or entry;
        # clamped to [floor, 1.0] so it only ever REDUCES the cap (preserves the
        # check #2 hard-cap invariant).
        if (CONFIG.risk.vol_target_sizing_enabled and atr and atr > 0
                and idea.entry_price > 0):
            _cur_atr_pct = atr / idea.entry_price * 100.0
            if _cur_atr_pct > 0:
                _vt = CONFIG.risk.vol_target_atr_pct / _cur_atr_pct
                _vt = max(CONFIG.risk.vol_target_floor, min(1.0, _vt))
                max_notional_usd *= _vt
                if _vt < 1.0:
                    _cap_tight.append(f"vol-target x{_vt:.2f}")
        # Regime down-sizing also tightens the CAP, not just pre-cap
        # position_usd. The fixed-fractional formula routinely produces sizes
        # far above the notional cap (see comment above), so the cap is
        # binding on ~every trade — multiplying the already-oversized pre-cap
        # position_usd by a sub-1.0 regime_mult was previously a no-op (still
        # clamped to the same cap): this silently neutered EVERY regime
        # reduction (CHOP 0.5x, RANGE 0.7x, and TREND_UP once A/B'd down to
        # 0.7x), not just one. Frozen-benchmark A/B'd for all three
        # (docs/FROZEN_BENCHMARK.md) with no downside on either universe, so
        # this now applies generally rather than being scoped to a single
        # regime name. regime_mult>=1.0 (TREND_DOWN/EXPANSION boosts) stays
        # cap-only-not-exceeding, per C2-29 above — boosts must never let a
        # trade exceed the hard cap.
        if regime_mult < 1.0:
            max_notional_usd *= regime_mult
            _cap_tight.append(f"regime x{regime_mult:.2f}")
        # Equity throttle tightens the CAP as well as pre-cap size — the cap
        # binds on ~every trade (see the regime_mult note above), so a pre-cap
        # multiplication alone would be silently clamped away. Net effect:
        # final size = throttle × min(pre-cap size, cap).
        if CONFIG.risk.equity_throttle_enabled:
            _thr_cap_mult = self.equity_throttle_multiplier
            if _thr_cap_mult < 1.0:
                max_notional_usd *= _thr_cap_mult
                _cap_tight.append(f"equity throttle x{_thr_cap_mult:.2f}")
        # Per-user risk preference tightens the CAP as well as the pre-cap
        # size, for the reason spelled out for regime_mult and the equity
        # throttle immediately above: the cap binds on ~every crypto trade, so
        # a pre-cap multiplication alone is clamped straight back to the same
        # number. The first version of this feature did only the pre-cap half
        # and its own behavioural test caught it — a conservative user came out
        # at 1300.0, byte-identical to an aggressive one, with the reduction
        # sitting right there in checks_passed saying it had been applied.
        # A tighten-only rule that tightens nothing is the original defect
        # wearing a flag.
        if CONFIG.risk.user_risk_pref_sizing_enabled and _pref_mult < 1.0:
            max_notional_usd *= _pref_mult
            _cap_tight.append(f"risk preference x{_pref_mult:.2f}")
        # The quality ladder tightens the CAP for the same reason the three
        # above it do: pre-cap alone is clamped straight back.
        if (CONFIG.risk.quality_ladder_size_enabled and _ladder.measured
                and _ladder.size_mult < 1.0):
            max_notional_usd *= _ladder.size_mult
            _cap_tight.append(f"quality ladder x{_ladder.size_mult:.2f}")
        # The pre-cap reductions the policy lets reach the order tighten the
        # cap too. The rest are named when the cap binds, because a cap that
        # binds takes each of them back in full, and a trace or a check line
        # that still says "governor x0.50" is a reduction nobody applied.
        _taken_back: list[str] = []
        for _kind, _label, _mult in _pre_cap_only:
            if _kind in PRE_CAP_TIGHTENS_CAP:
                max_notional_usd *= _mult
                _cap_tight.append(_label)
            else:
                _taken_back.append(_label)
        if max_notional_usd > 0 and position_usd > max_notional_usd:
            position_usd = max_notional_usd
            note_size_step(idea, f"notional cap {_cap_pct:g}% of ${sizing_equity:,.2f} equity"
                                 + (f" ({', '.join(_cap_tight)})" if _cap_tight else "")
                                 + (f"; took back {', '.join(_taken_back)}"
                                    if _taken_back else ""),
                           position_usd)
            if _taken_back:
                passed.append(
                    f"SIZE_REDUCTIONS: the notional cap took back "
                    f"{', '.join(_taken_back)}; the order is the cap's figure "
                    f"and none of them reached it")
        # SHADOW, audited here rather than at the resolve site because the
        # would-be number is only knowable after the cap. #36 is the precedent
        # for the CHANNEL: two shadow deltas went to logger.debug, which has no
        # handler, so shadow mode was indistinguishable from not being built.
        if _pref_mult < 1.0 and not CONFIG.risk.user_risk_pref_sizing_enabled:
            audit(risk_log,
                  f"User risk-preference sizing shadow: would apply "
                  f"x{_pref_mult:.2f} ({_pref_why})",
                  action="user_risk_pref_sizing", result="SHADOW",
                  data={"multiplier": _pref_mult, "reason": _pref_why,
                        "current_usd": round(position_usd, 2),
                        "would_be_usd": round(position_usd * _pref_mult, 2)})
        # The quality ladder's SHADOW: with either half off, a measured rung
        # that would have tightened is audited on the channel the applied
        # path uses, so the ladder's effect is on record before it is armed.
        # The size figure is the post-cap one, for the reason the user-pref
        # shadow above sits here.
        if (_ladder.measured and (_ladder.size_mult < 1.0 or _ladder.leverage_mult < 1.0)
                and not (CONFIG.risk.quality_ladder_size_enabled
                         and CONFIG.risk.quality_ladder_leverage_enabled)):
            _shadow: dict[str, Any] = {
                "rung": _ladder.rung, "confidence": _ladder.confidence,
                "size_mult": _ladder.size_mult, "leverage_mult": _ladder.leverage_mult,
                "size_enabled": bool(CONFIG.risk.quality_ladder_size_enabled),
                "leverage_enabled": bool(CONFIG.risk.quality_ladder_leverage_enabled),
                "current_usd": round(position_usd, 2),
                "table_note": _ladder.table_note,
            }
            if not CONFIG.risk.quality_ladder_size_enabled:
                _shadow["would_be_usd"] = round(position_usd * _ladder.size_mult, 2)
            audit(risk_log,
                  f"Quality ladder shadow: {_ladder.why} would apply size "
                  f"x{_ladder.size_mult:.2f}, leverage x{_ladder.leverage_mult:.2f}",
                  action="quality_ladder", result="SHADOW", data=_shadow)

        # Auto-reset a DAILY-LOSS breaker trip once the UTC day has rolled over
        # (default ON). Without it a single bad day latches the breaker
        # until a human runs /reset, even after daily_pnl rolls back to ~0. Only
        # the daily-loss cause is cleared; drawdown/streak/manual stay manual, and
        # if today is also a loss the daily-loss check below re-trips immediately.
        _today_utc = (as_of or datetime.now(UTC)).strftime("%Y-%m-%d")
        if self._should_autoreset_daily_breaker(
                self._circuit_open, self._circuit_trip_cause, self._circuit_trip_day,
                _today_utc, CONFIG.risk.daily_loss_breaker_autoreset_enabled,
                self._consecutive_losses, CONFIG.risk.max_consecutive_losses):
            _prev_day = self._circuit_trip_day
            self._record_breaker_clear("daily_rollover")
            self._circuit_open = False
            self._circuit_trip_cause = ""
            self._circuit_trip_day = ""
            self._circuit_trip_at = None
            audit(risk_log,
                  f"Daily-loss circuit breaker auto-reset at day rollover "
                  f"(tripped {_prev_day}, now {_today_utc})",
                  action="circuit_breaker", result="AUTO_RESET",
                  data={"tripped_day": _prev_day, "today": _today_utc})
            self._save_state()

        # Streak-breaker self-recovery (opt-in, default OFF). A consecutive-
        # loss trip is manual-reset only, so an unattended live bot latches
        # PAUSED. When STREAK_BREAKER_AUTORESET_HOURS > 0, clear it (and zero
        # the streak, exactly like /resume) once that many hours have elapsed
        # since the last loss. Only the STREAK cause — daily-loss/drawdown/
        # manual keep their own paths, so account-drain protection is intact.
        from bot.core.testnet_book import effective_streak_hours
        _sbh = effective_streak_hours(CONFIG.risk.streak_breaker_autoreset_hours)
        if (_sbh > 0 and self._circuit_open
                and self._circuit_trip_cause == "streak"
                and self._last_loss_time is not None
                and self._now() - self._last_loss_time >= _sbh * 3600.0):
            self._record_breaker_clear("streak_cooloff")
            self._circuit_open = False
            self._circuit_trip_cause = ""
            self._circuit_trip_day = ""
            self._circuit_trip_at = None
            self._consecutive_losses = 0
            _cool_h = (self._now() - self._last_loss_time) / 3600.0
            audit(risk_log,
                  f"Streak circuit breaker auto-recovered after {_cool_h:.1f}h "
                  f"cool-off (>= {_sbh}h)",
                  action="circuit_breaker", result="AUTO_RESET",
                  data={"cause": "streak", "cool_off_hours": round(_cool_h, 2)})
            self._save_state()

        # ── Individual checks — each wrapped so a raised exception → REJECTED ──
        # The fail-closed contract, and its actual scope: a check that cannot
        # be evaluated REJECTS, on the 17 the manifest marks closed. It is NOT
        # universal, and stating it as though it were is what put a false
        # guarantee on the public /risk page (RC-2026-022). Seven `except`
        # handlers below append to `passed`, not `failed` — grep
        # `passed.append` inside an except block before repeating the
        # categorical form anywhere.

        try:
            # 1. Circuit breaker
            if self._circuit_open:
                failed.append("CIRCUIT_BREAKER: system halted due to prior losses")
            else:
                passed.append("CIRCUIT_BREAKER: OK")
        except Exception as exc:
            failed.append(f"CIRCUIT_BREAKER: evaluation error ({type(exc).__name__})")

        try:
            # 1b. Warning rate circuit breaker — infrastructure health
            if self._warning_rate_tripped:
                failed.append(
                    f"WARNING_RATE_BREAKER: infrastructure warnings firing too "
                    f"frequently (key={self._warning_rate_trip_key!r})")
            else:
                passed.append("WARNING_RATE_BREAKER: OK")
        except Exception as exc:
            failed.append(f"WARNING_RATE_BREAKER: evaluation error ({type(exc).__name__})")

        try:
            # 2. Position size — fail-closed invariant that the per-trade cap held.
            # Audit F-3: position_usd is the MARGIN committed; the live executor
            # multiplies it by leverage to derive exchange notional. position_usd
            # was just clamped above to max_position_pct of equity, so this check
            # verifies that clamp against the SAME limit (max_position_pct): in
            # normal operation it always passes, but if the cap is ever bypassed
            # or miscomputed it rejects (fail-closed) rather than waving the
            # oversized trade through. It is NOT the per-symbol aggregate guard —
            # that is max_symbol_exposure_pct, enforced by check #15 against the
            # symbol's total (existing + new) exposure. (Was wrongly comparing a
            # single capped trade against max_symbol_exposure_pct (20% > the 13%
            # cap), which made this branch unreachable — deep-audit medium.)
            if sizing_equity <= 0:
                failed.append("EQUITY: zero or negative equity")
            else:
                max_margin_pct = _cap_pct  # #47: same per-trade cap clamped above
                ok, margin_pct = self._position_within_cap(
                    position_usd, sizing_equity, max_margin_pct)
                if ok:
                    passed.append(f"POSITION_SIZE: margin {margin_pct:.1f}% <= {max_margin_pct}%")
                else:
                    failed.append(f"POSITION_SIZE: margin {margin_pct:.1f}% exceeds {max_margin_pct}% cap")
        except Exception as exc:
            failed.append(f"POSITION_SIZE: evaluation error ({type(exc).__name__})")

        daily_loss_pct = 0.0
        try:
            # 3. Daily loss (realized + unrealized) — measured against equity, not free cash.
            # LIVE mode (live_equity passed): the paper snapshot's daily_pnl is
            # ~0 because live fills never touch the paper portfolio, so gate on
            # the LIVE daily-PnL accumulator (fed by record_live_trade_result)
            # against live equity. Without this the daily-loss breaker could
            # never trip on real losses (audit CRITICAL, 2026-07-14).
            if live_equity is not None and live_equity > 0:
                # TODAY's, through the day rule, never the raw accumulator.
                # The accumulator rolls only on the next live close, so after
                # midnight UTC it still holds yesterday's total: the day's
                # auto-reset cleared the breaker three statements above this
                # and this line re-tripped it off yesterday's loss, dated
                # today, every day until somebody ran /reset -- because on a
                # halted, flat book no close ever comes to roll it.
                _daily_pnl = self.live_daily_pnl_today()
                loss_base = live_equity
                _dl_basis = "live"
            else:
                _daily_pnl = state.daily_pnl
                loss_base = min(sizing_equity, state.equity_usd) if sizing_equity > 0 and state.equity_usd > 0 else max(sizing_equity, state.equity_usd)
                _dl_basis = "paper"
            daily_loss_pct = abs(_daily_pnl / loss_base * 100) if loss_base > 0 else 0
            # The SIGNED day for the card, beside the magnitude the gate
            # compares: this book's own, before the person-level tighten.
            self._last_known_daily_pnl_pct = (
                float(_daily_pnl / loss_base * 100) if loss_base > 0 else None)
            self._last_known_daily_pnl_basis = _dl_basis
            # MULTI-VENUE, Phase 3: this cap is PER PERSON. Both halves of the
            # ratio move together or neither does — a person-level numerator
            # over one venue's equity overstates the loss, and one venue's PnL
            # over person-level equity UNDERSTATES it, which is the direction
            # that spends money. `person_daily_loss_pct` returns None unless it
            # has both, and TIGHTEN-ONLY (max) so this can raise the measured
            # loss and never lower it below what this book alone already shows.
            _person_dl = self._person_daily_loss_pct()
            if _person_dl is not None and _person_dl > daily_loss_pct:
                daily_loss_pct = _person_dl
            self._last_known_daily_loss_pct = daily_loss_pct  # C2-42: persist for fallback
            # Absolute-dollar floor: on a micro account the % cap is only a few
            # dollars, so require a meaningful $ loss too before halting the day.
            # Default floor 0 → pure % behaviour; large accounts unaffected.
            _min_usd = CONFIG.risk.daily_loss_breaker_min_usd
            if (_daily_pnl < 0 and daily_loss_pct >= CONFIG.risk.max_daily_loss_pct
                    and abs(_daily_pnl) >= _min_usd):
                failed.append(f"DAILY_LOSS: {daily_loss_pct:.1f}% >= {CONFIG.risk.max_daily_loss_pct}%")
                # C-05 FIX: trip circuit breaker AND reject the CURRENT trade
                self._trip_circuit_breaker("daily loss limit breached", cause="daily_loss")
                if "CIRCUIT_BREAKER: tripped during evaluation" not in failed:
                    failed.append("CIRCUIT_BREAKER: tripped during evaluation — current trade rejected")
            elif self._person_totals_incomplete():
                # Unlike the position count, a partial daily loss is NOT a
                # floor. A count only rises as venues are added; a P&L can go
                # either way, so the venue that did not answer might have made
                # money or lost it. There is no bound to reason from, so this
                # cannot say the person is under their daily limit — and
                # saying so anyway is how an unread venue spends a day's
                # allowance twice.
                failed.append(
                    f"DAILY_LOSS: {daily_loss_pct:.1f}% measured here, but not "
                    f"across the account — {self._person_totals_incomplete()}")
            else:
                passed.append(f"DAILY_LOSS: {daily_loss_pct:.1f}% OK")
        except Exception as exc:
            failed.append(f"DAILY_LOSS: evaluation error ({type(exc).__name__})")
            # C2-42 FIX: Use last known value instead of zeroing, so we don't
            # mask an actual loss that was previously computed.
            daily_loss_pct = self._last_known_daily_loss_pct

        try:
            # 4. Drawdown — the live-hardened cap is tighter when live + opted in.
            # Gate on CURRENT drawdown (live peak-vs-current equity), NOT the
            # monotonic historical-max: max_drawdown_pct never recovers, so a
            # single deep dip latched this gate forever — the breaker re-tripped
            # on every evaluation and /resume could never clear it ("still paused
            # after reset"). Current drawdown falls as equity recovers, so once
            # the account climbs back under the limit the gate passes and a manual
            # /resume actually sticks. The account-protection intent is preserved:
            # while drawdown is genuinely >= the cap, it still trips and rejects.
            _max_dd = self._effective_max_drawdown_pct()
            # LIVE mode: derive current drawdown from the live equity
            # high-water mark (updated each live evaluation), not the paper
            # snapshot which never moves in pure-live mode (audit CRITICAL).
            if live_equity is not None and live_equity > 0:
                self._select_live_account(live_account)
                # Remember it so the OPERATOR-FACING reporter can show the
                # same number this gate enforces. Without it drawdown_status()
                # had no live equity to work from and fell back to the paper
                # snapshot — reporting ~0% while this gate was refusing trades.
                self._last_live_equity = live_equity
                self._last_live_unrealized = live_unrealized_pnl
                self._last_live_equity_source = live_equity_source
                if live_equity > self._live_equity_peak:
                    self._live_equity_peak = live_equity
                _cur_dd = (100.0 * (self._live_equity_peak - live_equity)
                           / self._live_equity_peak) if self._live_equity_peak > 0 else 0.0
            else:
                _cur_dd = getattr(state, "current_drawdown_pct", state.max_drawdown_pct)
            # MULTI-VENUE, Phase 3: drawdown is PER PERSON, measured against
            # ONE high-water mark shared by every venue that person trades
            # (bot/risk/person_peak.py). TIGHTEN-ONLY: it can raise the
            # measured drawdown above this book's own and never lower it, so a
            # venue that is individually down still reports being down even
            # when the person overall is not.
            _person_dd, _person_basis = self._person_drawdown_pct()
            if _person_dd is not None and _person_dd > _cur_dd:
                _cur_dd, _dd_basis = _person_dd, _person_basis
            else:
                _dd_basis = "this venue"
            if _cur_dd >= _max_dd:
                failed.append(f"DRAWDOWN: {_cur_dd:.1f}% >= {_max_dd}% ({_dd_basis})")
                # C-05 FIX: trip circuit breaker AND reject the CURRENT trade
                self._trip_circuit_breaker(
                    "max drawdown breached"
                    + self._drawdown_transfer_hint(live_equity, live_unrealized_pnl),
                    cause="drawdown")
                # A PERSON-level breach must stop EVERY venue. Tripping only
                # this engine's breaker would leave the same person trading on
                # their other venue against a limit that has already been
                # breached — the "kill switch that halts one venue while
                # another keeps trading" the scope calls a worse product than a
                # single-venue bot. Breakers are per-venue by decision; the
                # CAUSE here is not.
                if _person_dd is not None and _person_dd >= _max_dd:
                    self._halt_person("person-level drawdown breached")
                if "CIRCUIT_BREAKER: tripped during evaluation" not in failed:
                    failed.append("CIRCUIT_BREAKER: tripped during evaluation — current trade rejected")
            elif _person_dd is None and self._person_totals_incomplete():
                # Same shape as the daily loss: an incomplete equity reading
                # cannot say this person is inside their drawdown limit, and
                # printing OK over it is exactly the HEALTHY-over-an-unread-
                # measurement defect /risk already had once.
                failed.append(
                    f"DRAWDOWN: {_cur_dd:.1f}% on this venue, but not measurable "
                    f"across the account — {self._person_totals_incomplete()}")
            else:
                passed.append(f"DRAWDOWN: {_cur_dd:.1f}% OK ({_dd_basis})")
        except Exception as exc:
            failed.append(f"DRAWDOWN: evaluation error ({type(exc).__name__})")

        try:
            # 5. Open positions limit
            # LIVE FIX: use live executor's position count when available
            effective_open = live_open_count if live_open_count is not None else state.open_positions
            # MULTI-VENUE, Phase 3: this cap is PER PERSON, not per venue.
            # Without this the same "max 5" applies independently on each
            # venue's engine, so two venues is ten positions against one
            # person's money and nobody chose ten. It TIGHTENS only — the
            # person total is a superset of this book, so max() can raise the
            # count and never lower it, and a single-venue caller reads the
            # number they always read.
            _person = self._person_open_positions()
            if _person is not None and _person > effective_open:
                effective_open = _person
            if effective_open >= CONFIG.risk.max_open_positions:
                failed.append(f"MAX_POSITIONS: {effective_open} >= {CONFIG.risk.max_open_positions}")
            elif self._person_totals_incomplete():
                # A count over an incomplete set is a FLOOR. Under the cap it
                # proves nothing — the venue that did not answer is exactly the
                # one that might hold the position putting this person over.
                # Refusing costs an opportunity; allowing spends money against
                # a limit nobody verified.
                failed.append(
                    f"MAX_POSITIONS: {effective_open} < {CONFIG.risk.max_open_positions} "
                    f"but the count is a floor — {self._person_totals_incomplete()}")
            else:
                passed.append(f"OPEN_POSITIONS: {effective_open} OK")
        except Exception as exc:
            failed.append(f"MAX_POSITIONS: evaluation error ({type(exc).__name__})")

        if is_manual:
            passed.append("RISK_REWARD: skipped (manual trade)")
        else:
            # A limit is NOT exempt. The exemption read "limit order,
            # user-confirmed", and no idea reaching this line was confirmed by
            # anybody: `is_manual` is the branch above, and the analyzer makes
            # every one of its ideas a limit, so the minimum applied to no
            # analyzer idea at all. A limit fills at its own entry price, so
            # the ratio read here is exactly the ratio the fill gets.
            try:
                # 6. Risk-reward ratio (0.01 tolerance for float rounding at boundary)
                rr = idea.risk_reward_ratio
                _st = getattr(idea, 'strategy_type', 'swing')
                min_rr = CONFIG.strategy_types.get_min_rr(_st)
                if rr < min_rr - 0.01:
                    failed.append(f"RISK_REWARD: {rr:.2f} < {min_rr:.1f} minimum ({_st})")
                else:
                    passed.append(f"RISK_REWARD: {rr:.2f} OK (min {min_rr:.1f} for {_st})")
            except Exception as exc:
                failed.append(f"RISK_REWARD: evaluation error ({type(exc).__name__})")

        # Fee-aware entry gate (opt-in, default OFF). min-RR is a ratio and can
        # pass a tight-stop trade whose absolute TP distance barely clears fees.
        # Reject unless reward-to-TP >= fee_aware_min_multiple × round-trip cost
        # (entry+exit fees + entry+exit slippage). Skips manual trades.
        # FAIL-CLOSED, as the gate's other money checks are. It used to pass an
        # idea whose evaluation raised ("skipped (eval error <text>)", the
        # exception's TEXT on the line) and to append nothing at all for an
        # entry or target that was not a positive number -- a SHORT with a
        # target at or below zero passes the model's validator -- so an opted-in
        # fee check could be silently absent from a decision that reads as if
        # it ran. Both now refuse, and say why.
        if CONFIG.risk.fee_aware_entry_gate_enabled and not is_manual:
            try:
                entry_px = float(idea.entry_price)
                tp_px = float(idea.take_profit)
                if not (math.isfinite(entry_px) and math.isfinite(tp_px)
                        and entry_px > 0 and tp_px > 0):
                    failed.append(
                        f"FEE_AWARE: entry or TP not on record as a positive price "
                        f"(entry={entry_px}, tp={tp_px}) — fee edge cannot be measured")
                else:
                    reward_pct = abs(tp_px - entry_px) / entry_px
                    # The FEE half through the one rule: this charged two
                    # TAKER legs, and an idea that rests as a limit pays the
                    # maker rate going in -- so the bar it had to clear was
                    # 0.04 percentage points too high for every limit entry,
                    # on a gate whose whole job is a fee comparison. The
                    # SLIPPAGE half stays exactly as it was: slippage is a
                    # model, `trade_costs` charges only what the venue
                    # charges, and folding an estimate into it would publish
                    # one with the authority of the other.
                    from bot.core.trade_costs import round_trip_pct
                    fees = round_trip_pct(
                        getattr(idea, "order_type", None)) / 100.0
                    slip = CONFIG.risk.fee_aware_slippage_pct / 100.0
                    round_trip = fees + 2.0 * slip
                    k = float(CONFIG.risk.fee_aware_min_multiple)
                    if reward_pct < k * round_trip:
                        failed.append(
                            f"FEE_AWARE: TP {reward_pct*100:.2f}% < {k:.1f}x round-trip "
                            f"cost {round_trip*100:.2f}% (fees+slippage) — fee-losing edge")
                    else:
                        passed.append(
                            f"FEE_AWARE: TP {reward_pct*100:.2f}% clears {k:.1f}x cost "
                            f"{round_trip*100:.2f}% OK")
            except Exception as exc:
                failed.append(f"FEE_AWARE: evaluation error ({type(exc).__name__})")

        try:
            # 6b. Leverage-aware margin risk cap
            # SL distance % × the VENUE's leverage must not exceed
            # max_margin_risk_pct. The sized leverage starts at the reading
            # taken at the top of this evaluation (the executor's own,
            # `_standard_leverage`), the rung below lowers it, and the cap is
            # measured at the leverage the venue is then set to for it
            # (`venue_leverage`, in proportion). Per-user prefs and dynamic
            # scaling only REDUCE from here, so this is the conservative worst
            # case the cap must bound -- evaluating at the lower env default
            # let an override above it size past the cap unchecked, and
            # evaluating at an override above the ceiling measured a leverage
            # no order runs at. The ledger row below records the rung's cut
            # FROM the sized standard.
            leverage = _lev_std
            # Trade QUALITY caps the SIZED leverage, and the venue follows it
            # in proportion, before the margin-risk cap measures anything --
            # so the verdict below is measured at the leverage the venue will
            # really be set to. The lines below say "sized leverage", because
            # the margin-risk line beside them prints the venue's. The
            # cap rides on the idea through the same reduce-only attribute
            # the margin-risk reduction writes (`tighten_leverage_cap` keeps
            # the lower of the two), and `_compute_target_leverage` reads it
            # for the set path and the sizing path alike: a cap that reached
            # only the sizing would bound nothing, the #201 lesson.
            if CONFIG.risk.quality_ladder_leverage_enabled:
                if not _ladder.measured:
                    passed.append(f"QUALITY_LADDER: leverage not capped ({_ladder.why})")
                elif _ladder.leverage_mult < 1.0:
                    _lev_floor = leverage_floor(CONFIG.exchange)
                    _ladder_lev = ladder_leverage(leverage, _ladder, floor=_lev_floor)
                    if _ladder_lev < leverage:
                        tighten_leverage_cap(idea, _ladder_lev)
                        passed.append(f"QUALITY_LADDER: sized leverage {leverage}x→{_ladder_lev}x "
                                      f"({_ladder.why})")
                        leverage = _ladder_lev
                    else:
                        passed.append(f"QUALITY_LADDER: sized leverage stays {leverage}x "
                                      f"({_ladder.why}; x{_ladder.leverage_mult:.2f} of "
                                      f"{leverage}x is under the {_lev_floor}x floor)")
                else:
                    passed.append(f"QUALITY_LADDER: sized leverage stays {leverage}x ({_ladder.why})")
            # THE RECORD. Every sized evaluation, applied or shadow, measured
            # or not, goes to the ladder ledger (bot/risk/ladder_shadow.py) --
            # the SHADOW audit above is a log line nobody reads back, and the
            # flag it exists to inform needs a record a card can render. The
            # write sits here rather than at the shadow site because the
            # leverage the rung would cut FROM is bound only now; nothing
            # changes `position_usd` between the two sites (driven). Its own
            # try, never the enclosing one: a ledger fault must not skip the
            # margin-risk verdict this block computes next.
            # A READER's evaluation is a second process's, sized off a COPY of
            # the state: not one of the bot's, and the save would stamp this
            # process's rows over the bot's (`make_reader`).
            if not self._reader and self._records_ladder_ledger:
                try:
                    ladder_shadow.LADDER_LEDGER.record(ladder_shadow.evaluation_row(
                        idea=idea, verdict=_ladder, size_usd=position_usd,
                        standard_leverage=_lev_std,
                        floor=leverage_floor(CONFIG.exchange),
                        size_enabled=bool(CONFIG.risk.quality_ladder_size_enabled),
                        leverage_enabled=bool(CONFIG.risk.quality_ladder_leverage_enabled),
                        # Whose engine: "" on the shared one, the user's id on a
                        # per-user one (`risk_for` sets it through
                        # `set_person_identity`). The reading the drawdown and
                        # the risk preference already take, one block up.
                        engine=self._person_user_id))
                except Exception as _ledger_exc:
                    risk_log.warning("quality ladder: the evaluation could not be recorded (%s)",
                                     type(_ledger_exc).__name__)
            # The measurement, the reduction and the sentence are ONE reading
            # (`bot/core/leverage.margin_risk_verdict`), because the executor
            # applies the same cap and a second copy of it is a second answer
            # about how much of the account a stop may take. It also made the
            # comparison real: this block used to compute `new_margin` and then
            # print "≤ {cap}" as a LITERAL, so when `max(min_leverage, …)`
            # floored the reduction ABOVE the cap the line read
            # "SL 16.0% × 2x = 32.0% ≤ 30.0%" and was filed in `passed`.
            _mr = margin_risk_verdict(
                leverage=venue_leverage(leverage, _lev_pair),
                entry_price=idea.entry_price,
                stop_loss=idea.stop_loss,
                max_margin_risk_pct=margin_risk_cap_pct(
                    CONFIG.risk.max_margin_risk_pct, _lev_pair),
                min_leverage=leverage_floor(CONFIG.exchange),
                # Vol-scaling and "leverage from the stop" are different
                # switches. Either one may reduce; neither one raises.
                may_reduce=bool(
                    getattr(CONFIG.exchange, 'dynamic_leverage_enabled', False)
                    or getattr(CONFIG.risk, 'leverage_from_stop_enabled', False)),
            )
            if _mr.state == "reduced":
                # Rides on the IDEA because that is the one thing both the set
                # path and the sizing path hold. The venue is the end this cap
                # has to reach: the leverage an order is sized at cancels out
                # of the ratio being bounded, so a reduction that reached only
                # the sizing path bounded nothing. The idea carries SIZED
                # leverages (the rung's cap is one), so the venue leverage the
                # verdict allows goes back through `sized_for_venue`, whose
                # venue leverage is never above it.
                set_margin_risk_cap(idea, (sized_for_venue(_mr.leverage, _lev_pair)
                                           if _mr.leverage is not None else None))
                passed.append(_mr.sentence)
            elif _mr.state == "refused":
                failed.append(_mr.sentence)
            else:
                passed.append(_mr.sentence)
        except Exception as exc:
            failed.append(f"MARGIN_RISK: evaluation error ({type(exc).__name__})")

        # Final stop-distance backstop. The analyzer applies the same floor,
        # but later paths may refine or replace the entry/stop pair. Reject here
        # rather than widening because reward:risk and sizing already use the
        # submitted geometry.
        try:
            _stop_floor = CONFIG.analyzer.min_stop_distance_pct
            if _stop_floor > 0 and idea.entry_price > 0:
                _stop_dist = abs(idea.entry_price - idea.stop_loss) / idea.entry_price
                if stop_under_floor(idea.entry_price, idea.stop_loss, _stop_floor):
                    failed.append(
                        f"STOP_DISTANCE: {_stop_dist:.3%} < {_stop_floor:.2%} floor")
                else:
                    passed.append(f"STOP_DISTANCE: {_stop_dist:.2%} OK")
        except Exception as exc:
            failed.append(f"STOP_DISTANCE: evaluation error ({type(exc).__name__})")

        # A live order stays in the markets a card measured. Live only: the
        # scan, the analysis and the paper book reach every market, and the
        # measured set is read from the benchmark on record, never typed
        # here (`bot/risk/live_universe.py`). A set nobody could read refuses.
        if live_mode and CONFIG.risk.live_universe_gate_enabled:
            try:
                from bot.risk.live_universe import live_universe_line
                _ok, _line = live_universe_line(idea.asset)
                (passed if _ok else failed).append(_line)
            except Exception as exc:
                failed.append(f"LIVE_UNIVERSE: evaluation error ({type(exc).__name__})")

        # A PAPER evaluation of a scan card's idea weighs four gates its own
        # way (`bot/risk/scan_gate_scope.py`). None on every other evaluation
        # -- every live one, and every engine idea -- which then runs each
        # line below exactly as before.
        _scan_tally = scan_gate_scope.tally_for(idea, live_mode=live_mode)

        if is_manual:
            passed.append("CONFIDENCE: skipped (manual trade)")
        elif _scan_tally is not None:
            # In scope CONFIDENCE is asked once, after the order-flow gates
            # have added to or taken from the scan score (below, at #23).
            pass
        else:
            try:
                # 7. Confidence threshold. Per-strategy-type when enabled (the
                # analyzer already gated idea generation on this same per-type
                # floor; this stops it being silently overridden by a flat
                # global re-gate), else the single global min_confidence.
                # One rule, one place — bot/risk/confidence_floor.py. This
                # was the flag's ONLY reader while three gates in engine.py
                # applied the flat global first, so it decided a question that
                # had already been answered.
                from bot.risk.confidence_floor import (
                    clears_confidence_floor,
                    confidence_for_floor,
                    min_confidence_for,
                )
                # Change 1: use clears_confidence_floor(), which reads
                # blended_confidence_raw when calibration is on. idea.confidence
                # is calibrated here; comparing it against a raw floor would
                # reject everything (calibrated ceiling ~0.56 < raw floor 0.60).
                # The line quotes the figure the COMPARISON used. It used to
                # print `idea.confidence`, which under calibration is the
                # curve's output while the floor is on the raw scale -- so a
                # passing idea printed `CONFIDENCE: 0.31 OK` against a 0.60
                # minimum, a check line whose own two numbers say it failed,
                # and a refusal quoted a comparison nobody made.
                _floor = min_confidence_for(idea)
                _conf = confidence_for_floor(idea)
                _shown = "unread" if _conf is None else _conf
                if not clears_confidence_floor(idea):
                    failed.append(f"CONFIDENCE: {_shown} < {_floor} minimum")
                else:
                    passed.append(f"CONFIDENCE: {_shown} OK")
            except Exception as exc:
                failed.append(f"CONFIDENCE: evaluation error ({type(exc).__name__})")

        # RC-AUD-008: correlation is a portfolio-safety check, not a signal-opinion
        # check — it binds for manual trades too (a manual entry can still
        # over-concentrate a correlation group).
        try:
            # 8. Correlation / concentration check. Live: the count caps read
            # the book the trade joins (`_live_rows`), because the paper
            # tracker is empty there and said "no concentrated exposure" over
            # whatever the account held.
            if _book_unread:
                self._live_book_verdict(
                    "CORRELATION: not measured - the live book was not read",
                    "", passed, failed)
            elif _live_rows is not None:
                self._live_book_verdict(
                    self._check_correlation(idea, _live_rows),
                    f"CORRELATION: within the group caps on the live book "
                    f"({len(_live_rows)} held)", passed, failed)
            else:
                corr_result = self._check_correlation(idea)
                if corr_result:
                    failed.append(corr_result)
                else:
                    passed.append("CORRELATION: no concentrated exposure")
        except Exception as exc:
            failed.append(f"CORRELATION: evaluation error ({type(exc).__name__})")

        # RC-AUD-008: the loss-streak guard exists to stop revenge trading, which
        # manifests most in manual entries — so it must bind for manual trades too.
        try:
            # 9. Consecutive loss streak
            # C2-35 FIX: soft limit derived from config, not hardcoded to 3.
            # Always strictly below the hard circuit-breaker limit (see helper).
            # Half-open recovery: the streak only decays on a WIN, so without
            # a probe path this gate is a permanent latch (blocked trading ->
            # no wins -> blocked forever, silently, below the visible hard
            # breaker). After loss_streak_probe_hours since the last loss, ONE
            # probe trade is allowed at a time (only while flat). A losing
            # probe re-arms the gate via _last_loss_time; a winning probe
            # decays the streak. Unknown last-loss time fails closed.
            soft_limit = self._soft_loss_streak_limit(CONFIG.risk.max_consecutive_losses)
            if self._consecutive_losses >= soft_limit:
                _open_ct = (live_open_count if live_open_count is not None
                            else state.open_positions)
                _streak_cooled = self._probe_cooled(self._last_loss_time,
                                                    CONFIG.risk.loss_streak_probe_hours,
                                                    _open_ct)
                if _streak_cooled is not None:
                    passed.append(
                        f"LOSS_STREAK: {self._consecutive_losses} losses, "
                        f"probe allowed after {_streak_cooled:.1f}h cool-off")
                else:
                    failed.append(f"LOSS_STREAK: {self._consecutive_losses} consecutive losses (>= {soft_limit})")
            else:
                passed.append(f"LOSS_STREAK: {self._consecutive_losses} OK")
        except Exception as exc:
            failed.append(f"LOSS_STREAK: evaluation error ({type(exc).__name__})")

        try:
            # 10. Entry price sanity
            # Audit F-6: reject non-finite (NaN/inf) explicitly — `nan <= 0` is
            # False, so a NaN entry would otherwise report "valid". The model
            # validator already blocks this at construction; this is
            # defense-in-depth for ideas built via model_construct / other paths.
            if not math.isfinite(idea.entry_price) or idea.entry_price <= 0:
                failed.append(f"ENTRY_PRICE: invalid ({idea.entry_price})")
            else:
                passed.append("ENTRY_PRICE: valid")
        except Exception as exc:
            failed.append(f"ENTRY_PRICE: evaluation error ({type(exc).__name__})")

        try:
            # 11. Stop-loss required
            if CONFIG.risk.require_stop_loss:
                # Audit F-6: non-finite SL is invalid (NaN defeats the <= 0 test).
                if not math.isfinite(idea.stop_loss) or idea.stop_loss <= 0:
                    failed.append("STOP_LOSS: required but missing or invalid")
                elif idea.stop_loss == idea.entry_price:
                    failed.append("STOP_LOSS: cannot equal entry price")
                else:
                    passed.append("STOP_LOSS: present and valid")
            else:
                passed.append("STOP_LOSS: not required (config)")
        except Exception as exc:
            failed.append(f"STOP_LOSS: evaluation error ({type(exc).__name__})")

        try:
            # 11b. Directional SL/TP side re-validation (audit fix #17).
            # The TradeIdea model validator enforces LONG: SL<entry<TP and
            # SHORT: TP<entry<SL at construction, but ideas built via
            # model_construct (or mutated after construction) bypass it, and
            # the risk-reward check uses abs() so it cannot see an inverted
            # TP. Defense-in-depth: re-check the sides independently here.
            _dir = getattr(idea.direction, "value", str(idea.direction))
            _e, _sl, _tp = idea.entry_price, idea.stop_loss, idea.take_profit
            if all(math.isfinite(x) for x in (_e, _sl, _tp)):
                if _dir == "LONG" and not (_sl < _e < _tp):
                    failed.append(
                        f"SLTP_SIDES: LONG requires SL<entry<TP "
                        f"(sl={_sl}, entry={_e}, tp={_tp})")
                elif _dir == "SHORT" and not (_tp < _e < _sl):
                    failed.append(
                        f"SLTP_SIDES: SHORT requires TP<entry<SL "
                        f"(sl={_sl}, entry={_e}, tp={_tp})")
                else:
                    passed.append("SLTP_SIDES: directionally valid")
            else:
                failed.append("SLTP_SIDES: non-finite level")
        except Exception as exc:
            failed.append(f"SLTP_SIDES: evaluation error ({type(exc).__name__})")

        try:
            # 12. Stale data guard
            # Limit orders get 2x timeout — user needs time to review and set price
            is_limit_order = getattr(idea, 'order_type', '') == 'limit'
            max_age = CONFIG.risk.stale_data_max_age_seconds * (2 if is_limit_order else 1)
            data_age = (datetime.now(UTC) - idea.timestamp).total_seconds()
            # Audit F-7: a future-dated timestamp yields a negative age, which is
            # never > max_age, so the staleness guard would silently pass on
            # clock-skewed or replayed/forward-dated ideas. Reject ages more than
            # a small skew tolerance into the future.
            _CLOCK_SKEW_TOLERANCE_S = 30
            if data_age < -_CLOCK_SKEW_TOLERANCE_S:
                failed.append(
                    f"STALE_DATA: idea timestamp is {-data_age:.0f}s in the FUTURE "
                    f"(> {_CLOCK_SKEW_TOLERANCE_S}s skew tolerance)"
                )
            elif data_age > max_age:
                failed.append(f"STALE_DATA: idea is {data_age:.0f}s old > {max_age}s max")
            else:
                passed.append(f"STALE_DATA: {data_age:.0f}s old OK")
        except Exception as exc:
            failed.append(f"STALE_DATA: evaluation error ({type(exc).__name__})")

        try:
            # 12b. Bar freshness: the MARKET's age, not the idea's. STALE_DATA
            # above measures `idea.timestamp`, which is the wall clock at
            # analysis and is re-stamped at confirm, so a frozen feed read as
            # 0 s old there. The analyzer measured the newest closed bar against
            # its own clock and carried the age; this re-reads that carried
            # fact with the same verdict (`bar_freshness_verdict`) and the same
            # threshold. Not re-measured against now: the candles are not
            # re-fetched at confirm, and STALE_DATA already bounds the time
            # since the analysis. An analyzer idea with no reading is refused
            # (its producer always measures, so absence is a fault); a producer
            # that reads no candles -- a typed ticket -- is said not measured.
            _bar_age = getattr(idea, "bar_age_at_analysis_s", None)
            _src = getattr(idea, "source", None)
            if _bar_age is not None:
                from bot.core.bar_freshness import bar_freshness_max_periods
                from bot.utils.candles import bar_freshness_verdict
                _bar_ok, _bar_line = bar_freshness_verdict(
                    float(_bar_age), getattr(idea, "timeframe", None) or "",
                    bar_freshness_max_periods())
                (passed if _bar_ok else failed).append(f"BAR_FRESHNESS: {_bar_line}")
            elif _src == ANALYZER_SOURCE:
                failed.append("BAR_FRESHNESS: analyzer idea carries no bar reading")
            else:
                passed.append(f"BAR_FRESHNESS: not measured — a {_src or 'unnamed'} "
                              "idea carries no bar reading")
        except Exception as exc:
            failed.append(f"BAR_FRESHNESS: evaluation error ({type(exc).__name__})")

        # RC-AUD-008: cooldown-after-loss also binds for manual trades (anti-revenge).
        # The testnet trial (internal review 2026-10-24) changes the wait by
        # the symbol being entered. Off that profile the wait is the configured
        # field and the sentence is the one this check has always written.
        _cooldown_decision = None
        try:
            # 13. Cooldown after loss. Under backtest replay both the loss
            # stamp (via _now/set_sim_time) and this comparison use SIMULATED
            # bar time — wall-clock here would keep the cooldown armed for
            # months of replayed bars after a single loss.
            # Two stamps, one wait, and the sentence names which: a loss and
            # a close nobody could price are different facts, and "after last
            # loss" over an unpriced close would be a loss nobody measured.
            from bot.core.testnet_book import ARM_OFF, cooldown_for, log_cooldown_decision
            _cooldown_decision = cooldown_for(
                getattr(idea, "asset", None), CONFIG.risk.cooldown_after_loss_seconds)
            log_cooldown_decision(_cooldown_decision, where="risk_gate")
            _tag = "" if _cooldown_decision.arm == ARM_OFF else f" arm={_cooldown_decision.arm}"
            _stamps = [(t, why) for t, why in (
                (self._last_loss_time, "last loss"),
                (self._last_unpriced_close_time, "a close that could not be priced"),
            ) if t is not None]
            if _stamps:
                _at, _why = max(_stamps, key=lambda s: s[0])
                _now_epoch = as_of.timestamp() if as_of is not None else self._now()
                elapsed = _now_epoch - _at
                if elapsed < _cooldown_decision.seconds:
                    remaining = _cooldown_decision.seconds - elapsed
                    failed.append(
                        f"COOLDOWN: {remaining:.0f}s remaining after {_why}{_tag}")
                else:
                    passed.append(f"COOLDOWN: cooldown period elapsed{_tag}")
            else:
                passed.append(f"COOLDOWN: no recent losses{_tag}")
        except Exception as exc:
            failed.append(f"COOLDOWN: evaluation error ({type(exc).__name__})")

        # Re-entry cooldown: throttle rapid same-symbol re-entries to curb fee
        # churn. Unlike check #13 (loss-only), this fires after ANY close and
        # measures from the last REAL fill on this symbol (note_symbol_entry),
        # on the same simulated/live clock. Read-only here — the stamp happens
        # at the actual open, so /whynot correctly reports it as a reason.
        # Skips manual trades (deliberate). No-op when the flag is off, the
        # window is 0, or no prior entry is recorded. Fail-safe.
        try:
            if (CONFIG.risk.reentry_cooldown_enabled is True and not is_manual
                    and getattr(self, "_last_entry_by_symbol", None)):
                _cd = float(CONFIG.risk.reentry_cooldown_seconds)
                _last_entry_ts = self._last_entry_by_symbol.get(idea.asset)
                if _cd > 0 and _last_entry_ts is not None:
                    _now_epoch = as_of.timestamp() if as_of is not None else self._now()
                    _elapsed = _now_epoch - _last_entry_ts
                    if _elapsed < _cd:
                        failed.append(
                            f"REENTRY_COOLDOWN: {(_cd - _elapsed):.0f}s remaining "
                            f"on {idea.asset} (churn guard)")
                    else:
                        passed.append(f"REENTRY_COOLDOWN: {idea.asset} cooldown elapsed")
                else:
                    passed.append("REENTRY_COOLDOWN: no recent same-symbol entry")
        except Exception as exc:
            passed.append(f"REENTRY_COOLDOWN: skipped (eval error {exc})")

        margin_equiv_position_usd = 0.0

        try:
            # 14. Portfolio exposure limit (mark-to-market)
            # Audit F-3: position_usd is MARGIN — the portfolio (open_position) and
            # the live executor both commit it as collateral and derive
            # notional = margin * leverage. get_position_value() likewise returns
            # MARGIN (+ unrealized PnL), so position_usd is already the right unit
            # to add; it must NOT be divided by leverage. The previous
            # `position_usd / default_leverage` treated it as a notional and
            # understated each new position's committed margin by the leverage
            # factor (e.g. a $100 micro margin counted as only $20), making the
            # portfolio/symbol exposure guards ~5x too lenient.
            margin_equiv_position_usd = position_usd
            if live_mode:
                # The committed margin of the book the trade joins, not the
                # paper tracker's (empty in live mode).
                self._live_book_verdict(
                    *self._live_exposure_reading(
                        "PORTFOLIO_EXPOSURE", _live_rows, margin_equiv_position_usd,
                        sizing_equity, CONFIG.risk.max_portfolio_exposure_pct),
                    passed, failed)
            else:
                open_value = self._portfolio.get_position_value()
                exposure_pct = (open_value / sizing_equity * 100) if sizing_equity > 0 else 0
                new_exposure = exposure_pct + (
                    margin_equiv_position_usd / sizing_equity * 100 if sizing_equity > 0 else 0)
                if new_exposure > CONFIG.risk.max_portfolio_exposure_pct:
                    failed.append(f"PORTFOLIO_EXPOSURE: {new_exposure:.1f}% > "
                                  f"{CONFIG.risk.max_portfolio_exposure_pct}%")
                else:
                    passed.append(f"PORTFOLIO_EXPOSURE: {new_exposure:.1f}% OK")
        except Exception as exc:
            failed.append(f"PORTFOLIO_EXPOSURE: evaluation error ({type(exc).__name__})")

        try:
            # 15. Per-symbol exposure limit (mark-to-market)
            if live_mode:
                self._live_book_verdict(
                    *self._live_exposure_reading(
                        f"SYMBOL_EXPOSURE: {idea.asset}",
                        self._same_symbol_rows(_live_rows, idea.asset),
                        margin_equiv_position_usd, sizing_equity,
                        CONFIG.risk.max_symbol_exposure_pct),
                    passed, failed)
            else:
                symbol_value = self._portfolio.get_position_value(asset=idea.asset)
                new_symbol_value = symbol_value + margin_equiv_position_usd
                symbol_exposure_pct = (new_symbol_value / sizing_equity * 100) if sizing_equity > 0 else 0
                if symbol_exposure_pct > CONFIG.risk.max_symbol_exposure_pct:
                    failed.append(
                        f"SYMBOL_EXPOSURE: {idea.asset} at {symbol_exposure_pct:.1f}% > "
                        f"{CONFIG.risk.max_symbol_exposure_pct}% max"
                    )
                else:
                    passed.append(f"SYMBOL_EXPOSURE: {idea.asset} {symbol_exposure_pct:.1f}% OK")
        except Exception as exc:
            failed.append(f"SYMBOL_EXPOSURE: evaluation error ({type(exc).__name__})")

        try:
            # 16. Volatility guard (fail-closed: ATR required and must be > 0)
            # Meme coins get a HIGHER threshold (10%) to avoid false rejections
            # on inherently volatile tokens; large-caps use the default (7%).
            symbol = getattr(idea, "asset", "") or ""
            meme_group = _CORRELATION_GROUPS.get(f"{symbol}/USDT" if "/" not in symbol else symbol)
            is_meme = meme_group == "MEME"
            vol_threshold = max(CONFIG.risk.volatility_guard_atr_pct, 10.0) if is_meme else CONFIG.risk.volatility_guard_atr_pct

            if atr is None:
                failed.append("VOLATILITY: ATR data unavailable (fail-closed)")
            elif atr <= 0:
                failed.append(f"VOLATILITY: ATR={atr} is zero or negative — bad data (fail-closed)")
            elif idea.entry_price > 0:
                atr_pct = (atr / idea.entry_price) * 100
                tag = " (meme-coin limit)" if is_meme else ""
                if atr_pct > vol_threshold:
                    failed.append(f"VOLATILITY: ATR {atr_pct:.2f}% > {vol_threshold}% guard{tag}")
                else:
                    passed.append(f"VOLATILITY: ATR {atr_pct:.2f}% OK{tag}")
            else:
                failed.append("VOLATILITY: invalid entry price")
        except Exception as exc:
            failed.append(f"VOLATILITY: evaluation error ({type(exc).__name__})")

        try:
            # 18. Macro event risk state (v2: enhanced macro provider with size throttling)
            # NOTE: size_multiplier was already applied pre-cap (C2-11 fix).
            # This check only records pass/fail — no further size modification.
            macro_checked = False
            if self._macro_provider is not None:
                try:
                    ctx = _macro_ctx if _macro_ctx is not None else self._macro_provider.get_context(symbol=idea.asset)
                    self._last_macro_size_multiplier = ctx.size_multiplier
                    if ctx.risk_state == "BLOCK_NEW_ENTRIES":
                        failed.append(f"MACRO_EVENT: BLOCK — {ctx.explanation}")
                    elif ctx.risk_state == "REDUCE":
                        passed.append(f"MACRO_EVENT: REDUCE (size×{ctx.size_multiplier}) — {ctx.explanation}")
                        # C2-11: size reduction already applied pre-cap above
                    else:
                        passed.append("MACRO_EVENT: CLEAR")
                    macro_checked = True
                except Exception as exc:
                    failed.append(f"MACRO_EVENT: v2 provider error ({exc}) — fail-closed")
                    macro_checked = True

            if not macro_checked and self._macro_calendar is not None:
                from bot.macro.models import MacroRiskState
                macro_snap = self._macro_calendar.evaluate()
                if macro_snap.state == MacroRiskState.EVENT_LOCKDOWN:
                    ev_label = macro_snap.active_event.label if macro_snap.active_event else "unknown"
                    failed.append(f"MACRO_EVENT: {macro_snap.state.value} - {ev_label}")
                elif macro_snap.state == MacroRiskState.BLACKOUT:
                    if getattr(macro_snap, "stale", False):
                        failed.append(
                            "MACRO_EVENT: BLACKOUT - macro calendar exhausted "
                            "(no future events; refresh the schedule) (fail-closed)")
                    else:
                        failed.append("MACRO_EVENT: BLACKOUT - calendar evaluation failed (fail-closed)")
                else:
                    passed.append(f"MACRO_EVENT: {macro_snap.state.value}")
            elif not macro_checked:
                passed.append("MACRO_EVENT: no calendar configured (skipped)")
        except Exception as exc:
            failed.append(f"MACRO_EVENT: evaluation error ({type(exc).__name__})")

        # 19. Multi-timeframe alignment (Feature #2) — graceful skip if no data
        try:
            mtf_result = self._check_mtf_alignment(idea)
            if _scan_tally is not None:
                scan_gate_scope.settle_mtf(idea, mtf_result, _scan_tally, passed, failed)
            elif mtf_result is not None:
                failed.append(mtf_result)
            else:
                passed.append("MTF_ALIGNMENT: aligned or skipped (no data)")
        except Exception as exc:
            failed.append(f"MTF_ALIGNMENT: evaluation error ({type(exc).__name__})")

        # 20. Portfolio concentration / PCA (Feature #4)
        # "OK or skipped (no data)" was one string for two opposite facts: a
        # measured pass and a check that never ran. On the line that decides
        # whether a book is dangerously correlated, that is the defect CLAUDE.md
        # names most often — absent rendered as a measurement. _check_concentration
        # now returns its own detail and the three outcomes stay distinct.
        try:
            if live_mode:
                # Not the paper tracker's verdict, which is empty in live mode
                # (or, on a per-user engine, the PRACTICE book). Enforcing it
                # on the live book is unmeasured: it reads the tick price
                # series, which the backtest never has.
                passed.append("CONCENTRATION_PCA: not evaluated in live mode "
                              "(the benchmark never measured it on a held book)")
            else:
                conc_result, conc_detail = self._check_concentration()
                if conc_result is not None:
                    failed.append(conc_result)
                else:
                    passed.append(f"CONCENTRATION_PCA: {conc_detail}")
        except Exception as exc:
            failed.append(f"CONCENTRATION_PCA: evaluation error ({type(exc).__name__})")

        # 21. Portfolio VaR (parametric Value at Risk)
        # RC-AUD-007: branch on the explicit VarResult.status instead of a magic
        # negative-value sentinel, so a future change can't silently turn a
        # reject (zero-equity → 100%) into a skip.
        # Live: the book the trade joins and the account it runs on
        # (`_compute_live_var`), because both VaR paths read the paper tracker
        # and it holds nothing a live fill wrote.
        try:
            max_var = CONFIG.risk.max_portfolio_var_pct
            if _book_unread:
                self._live_book_verdict(
                    "PORTFOLIO_VAR: not measured - the live book was not read",
                    "", passed, failed)
            else:
                var_result = self._compute_portfolio_var(
                    position_usd, idea=idea,
                    live_equity=sizing_equity if _live_rows is not None else None,
                    live_rows=_live_rows)
                _book_word = (f" on the live book ({len(_live_rows)} held)"
                              if _live_rows is not None else "")
                if var_result.status == VarStatus.UNREAD:
                    self._live_book_verdict(
                        f"PORTFOLIO_VAR: {var_result.note}, so the {max_var}% cap "
                        f"cannot be checked", "", passed, failed)
                elif var_result.status == VarStatus.SKIP:
                    # Not enough data — skip (fewer than 5 closed trades)
                    passed.append("PORTFOLIO_VAR: skipped "
                                  f"({var_result.note or 'insufficient trade history'})")
                elif var_result.proposed_var_pct > max_var:
                    _over = (f"PORTFOLIO_VAR: proposed {var_result.proposed_var_pct:.2f}% > "
                             f"{max_var}% limit (current {var_result.current_var_pct:.2f}%)"
                             f"{_book_word}")
                    if _live_rows is not None:
                        self._live_book_verdict(_over, "", passed, failed)
                    else:
                        failed.append(_over)
                else:
                    passed.append(f"PORTFOLIO_VAR: {var_result.proposed_var_pct:.2f}% <= "
                                  f"{max_var}% limit{_book_word}")
        except Exception as exc:
            failed.append(f"PORTFOLIO_VAR: evaluation error ({type(exc).__name__})")

        # RC-AUD-011: Checks #22 and #23 are DELIBERATE fail-open exceptions to
        # this module's otherwise fail-closed contract (the same posture as the
        # #17 liquidity guard noted in the module header).  When no order-flow
        # analyzer / signal is wired, the order-flow gates cannot be evaluated and
        # must PASS — hard-failing here would block every trade whenever order flow
        # is simply absent (the common case outside live order-flow streaming).
        # The skip is now made EXPLICIT and AUDITED (rather than a bare warning),
        # so a missing analyzer is visible in the audit trail.  If a future
        # deployment wants these to fail-closed, gate them behind a config flag
        # that defaults to the current fail-open behavior.

        # 22. Taker 3-bar gate (Gate 2) — fail-open (audited) if no order flow analyzer
        try:
            if self._order_flow is not None:
                direction_str = idea.direction.value if hasattr(idea.direction, 'value') else str(idea.direction)
                gate2 = self._order_flow.check_taker_3bar_gate(idea.asset, direction_str)
                if _scan_tally is not None:
                    scan_gate_scope.settle(
                        scan_gate_scope.TAKER_3BAR, bool(gate2["passed"]),
                        str(gate2["reason"]), _scan_tally, passed, failed)
                elif gate2["passed"]:
                    passed.append(f"TAKER_3BAR: {gate2['reason']}")
                else:
                    failed.append(f"TAKER_3BAR: {gate2['reason']}")
            else:
                # Deliberate fail-open: no analyzer wired → pass, but audit it.
                audit(risk_log,
                      "Order flow check #22 (taker 3-bar gate) skipped — no analyzer wired "
                      "(deliberate fail-open)",
                      action="order_flow_gate", result="SKIPPED_NO_ANALYZER",
                      data={"check": "TAKER_3BAR"})
                passed.append("TAKER_3BAR: skipped (no order flow analyzer)")
        except Exception as exc:
            failed.append(f"TAKER_3BAR: evaluation error ({type(exc).__name__})")

        # 23. Bid dominance gate (Rule 20) — book-side dominance in the trade
        # direction; fail-open (audited) when unwired. The cached signal is
        # used ONLY if it belongs to THIS symbol and is fresh — the engine
        # caches the last successful analysis, so without these guards a LONG
        # on symbol B could be gated by symbol A's book from minutes ago.
        _OF_SIGNAL_MAX_AGE_S = 300
        try:
            _sig = self._last_of_signal
            if _sig is not None:
                if getattr(_sig, "symbol", None) != idea.asset:
                    _sig = None
                else:
                    try:
                        _age = (datetime.now(UTC) - _sig.timestamp).total_seconds()
                        if _age > _OF_SIGNAL_MAX_AGE_S:
                            _sig = None
                    except Exception:
                        _sig = None
            if self._order_flow is not None and _sig is not None:
                direction_str = idea.direction.value if hasattr(idea.direction, 'value') else str(idea.direction)
                gate20 = self._order_flow.check_bid_dominance(_sig, direction_str)
                if _scan_tally is not None:
                    scan_gate_scope.settle_bid(gate20, _scan_tally, passed, failed)
                elif gate20["passed"]:
                    passed.append(f"BID_DOMINANCE: {gate20['reason']}")
                else:
                    failed.append(f"BID_DOMINANCE: {gate20['reason']}")
            else:
                # Deliberate fail-open: no analyzer, or no fresh same-symbol
                # signal → pass, but audit it.
                audit(risk_log,
                      "Order flow check #23 (bid dominance) skipped — no analyzer or no "
                      "fresh signal for this symbol (deliberate fail-open)",
                      action="order_flow_gate", result="SKIPPED_NO_ANALYZER",
                      data={"check": "BID_DOMINANCE", "idea_symbol": idea.asset,
                            "cached_symbol": getattr(self._last_of_signal, "symbol", None)})
                passed.append("BID_DOMINANCE: skipped (no fresh order flow data)")
        except Exception as exc:
            failed.append(f"BID_DOMINANCE: evaluation error ({type(exc).__name__})")

        if _scan_tally is not None:
            # Paper scan-card idea only. LIQUIDITY off the same vetted
            # reading (the house reads it on engine ideas before this gate,
            # so a scan card's idea was never held to it), then CONFIDENCE
            # once, on the scan score after the weights. A reading that
            # raises refuses, as every gate here does.
            try:
                scan_gate_scope.settle_liquidity(
                    self._order_flow, _sig, position_usd, idea.asset,
                    _scan_tally, passed, failed)
            except Exception as exc:
                failed.append(f"LIQUIDITY: evaluation error ({type(exc).__name__})")
            try:
                scan_gate_scope.settle_confidence(idea, _scan_tally, passed, failed)
            except Exception as exc:
                failed.append(f"CONFIDENCE: evaluation error ({type(exc).__name__})")

        # -- Funding clock (default ON, narrow by construction) --
        # Blocks ONLY an entry that would sit on the PAYING side of an
        # extreme funding rate inside the pre-settlement window. The grid
        # is the symbol's own interval; an unreadable one uses the 8h
        # fallback and says so. The position pays at that settlement, and
        # extreme funding marks crowded positioning that unwinds around it.
        # Fail-open on missing/stale/wrong-symbol funding data — backtests
        # carry no funding stream, so the gate self-skips there.
        # FUNDING_CLOCK_GATE_MODE=cost_only does not refuse; it charges one
        # settlement into expectancy. Both decisions are shadow-logged.
        try:
            if CONFIG.risk.funding_clock_gate_enabled:
                from bot.risk.funding_clock import (
                    append_funding_clock_shadow,
                    funding_clock_gate_mode,
                    funding_clock_pair,
                )
                from bot.risk.funding_interval import book as _interval_book
                _fc_sig = self._last_of_signal
                _fc_rate = None
                if (_fc_sig is not None
                        and getattr(_fc_sig, "symbol", None) == idea.asset):
                    _fc_rate = getattr(_fc_sig, "funding_rate", None)
                _dir = (idea.direction.value
                        if hasattr(idea.direction, "value")
                        else str(idea.direction))
                _iv = _interval_book().get(idea.asset)
                _stop_pct = None
                if idea.entry_price and idea.entry_price > 0:
                    _stop_pct = abs(idea.entry_price - idea.stop_loss) / idea.entry_price
                _pair = funding_clock_pair(
                    _dir, _fc_rate, self._now(),
                    window_sec=CONFIG.risk.funding_clock_window_min * 60.0,
                    extreme_rate=CONFIG.risk.funding_clock_extreme_rate,
                    interval_sec=_iv.hours * 3600.0,
                    confidence=getattr(idea, "confidence", None),
                    reward_r=getattr(idea, "risk_reward_ratio", None),
                    stop_distance_pct=_stop_pct)
                _fc_mode = funding_clock_gate_mode(
                    getattr(CONFIG.risk, "funding_clock_gate_mode", "block"))
                if _fc_mode == "cost_only":
                    # Not a refusal. The imminent settlement, when the block
                    # rule would have fired, is a cost on expectancy.
                    passed.append(f"FUNDING_CLOCK: {_pair['cost_only']['reason']}")
                elif _pair["block"]["would_block"]:
                    failed.append(f"FUNDING_CLOCK: {_pair['block']['reason']}")
                else:
                    passed.append(f"FUNDING_CLOCK: {_pair['block']['reason']}")
                # Side by side, whichever mode applied. A log fault must not
                # fall into the handler below and turn a block into a pass.
                try:
                    append_funding_clock_shadow({
                        "symbol": idea.asset,
                        "direction": _dir,
                        "applied_mode": _fc_mode,
                        "interval_hours": _iv.hours,
                        "interval_measured": _iv.measured,
                        "interval_source": _iv.source,
                        "now_ts": self._now(),
                        "block": _pair["block"],
                        "cost_only": _pair["cost_only"],
                    })
                except Exception:
                    pass
        except Exception as exc:
            # Fail-open: a broken clock must never block trading.
            passed.append(f"FUNDING_CLOCK: skipped (error: {exc})")

        # -- Guardian Intent Compiler (gated · deterministic · tighten-only) --
        # A compiled strategy-intent policy may ADD deterministic rejections. It
        # runs HERE — after every sizing/context value is known and just before
        # the verdict is derived — so its only power is to append to `failed`,
        # which can flip APPROVED→REJECTED but never the reverse (tighten-only is
        # a property of the control flow, not an assertion). In *shadow* mode it
        # records would-reject violations without blocking. Fail-open: any fault
        # leaves the trade untouched, so the engine's own 23 caps always stand.
        intent_policy_result = None
        if getattr(CONFIG.risk, "intent_policy_enabled", False) and self._intent_policy:
            try:
                from bot.guardian import intent_policy as _ip
                _eff_open = (live_open_count if live_open_count is not None
                             else getattr(state, "open_positions", None))
                _dir = idea.direction.value if hasattr(idea.direction, "value") else str(idea.direction)
                _ctx = {
                    "position_pct": (position_usd / sizing_equity * 100) if sizing_equity > 0 else None,
                    "confidence": idea.confidence,
                    "rr": idea.risk_reward_ratio,
                    "daily_loss_pct": daily_loss_pct,
                    "drawdown_pct": getattr(state, "max_drawdown_pct", None),
                    "open_positions": _eff_open,
                    "asset": idea.asset,
                    "strategy_type": getattr(idea, "strategy_type", ""),
                    "direction": _dir,
                }
                _pres = _ip.evaluate_policy(self._intent_policy, _ctx)
                intent_policy_result = _pres
                if _pres.get("violations"):
                    if _pres.get("mode") == "enforce":
                        for _v in _pres["violations"]:
                            failed.append(f"INTENT_POLICY: {_v}")
                    else:  # shadow: observe only — record, never block.
                        passed.append(
                            f"INTENT_POLICY: shadow — would reject "
                            f"({len(_pres['violations'])}: {'; '.join(_pres['violations'][:3])})")
                else:
                    passed.append("INTENT_POLICY: OK")
            except Exception as _ipe:
                # A policy fault must NEVER affect a trade.
                passed.append(f"INTENT_POLICY: skipped (error: {_ipe})")

        # -- Backtest Validation Gate (gated · tighten-only · fail-open bridge) --
        # Has this idea's STRATEGY ever been backtested to a passing Sharpe over
        # a real sample? Until now `bot/core/validation_gate.py` said in its own
        # docstring that "the engine does not consult this gate before executing
        # trades" — a gate nothing consults is a claim with no mechanism.
        #
        # THE VERDICT IS THREE-VALUED and the third value is the point. PASSED
        # and FAILED are measurements; NEVER_TESTED is the absence of one, and
        # collapsing it into FAILED would refuse every strategy on a fresh store
        # — which is exactly what the first run after enabling this looks like.
        # `allow_untested` (default True) decides that case explicitly rather
        # than by accident, and shadow mode records the count either way.
        #
        # Tighten-only and fail-open, like its neighbours: it can only append to
        # `failed`, and any fault leaves the trade untouched so a gate bug can
        # never halt the engine.
        validation_result = None
        if getattr(CONFIG.risk, "validation_gate_enabled", False):
            try:
                from bot.core.validation_gate import FAILED as _VG_FAILED
                from bot.core.validation_gate import NEVER_TESTED as _VG_UNTESTED
                from bot.core.validation_gate import get_validation_gate
                _strat = str(getattr(idea, "strategy_type", "") or "").strip()
                _vmode = str(getattr(CONFIG.risk, "validation_gate_mode",
                                     "shadow") or "shadow").lower()
                if _vmode not in ("off", "shadow", "enforce"):
                    _vmode = "shadow"
                if not _strat:
                    # No strategy named on the idea is not "unvalidated" — it is
                    # nothing to look up. Say so rather than scoring it.
                    passed.append("VALIDATION: skipped (idea names no strategy)")
                elif _vmode == "off":
                    pass
                else:
                    _gate = get_validation_gate()
                    _verdict = _gate.verdict(_strat)
                    validation_result = {"strategy": _strat, "verdict": _verdict,
                                         "mode": _vmode,
                                         "store_populated": _gate.has_any_records()}
                    _allow_untested = getattr(
                        CONFIG.risk, "validation_gate_allow_untested", True)
                    _would_reject = (
                        _verdict == _VG_FAILED
                        or (_verdict == _VG_UNTESTED and not _allow_untested))
                    if _would_reject:
                        _why = ("failed backtest validation"
                                if _verdict == _VG_FAILED
                                else "has never been backtested")
                        if _vmode == "enforce":
                            failed.append(f"VALIDATION: strategy '{_strat}' {_why}")
                        else:
                            passed.append(
                                f"VALIDATION: shadow — would reject "
                                f"('{_strat}' {_why})")
                    else:
                        passed.append(f"VALIDATION: '{_strat}' {_verdict}")
                    # `validation_result` was built here and then DISCARDED
                    # (ruff F841). That made a promise the product prints
                    # elsewhere untrue: /gates renders a shadow gate as one
                    # that "records what it would reject, refuses nothing" —
                    # and this one refused nothing and recorded nothing.
                    #
                    # A gate ships off -> shadow -> enforce on EVIDENCE, and
                    # the evidence for promoting this one is the count of
                    # trades it would have stopped. With the dict thrown away
                    # that count did not exist, so shadow was not a stage on
                    # the way to enforce; it was where the gate stayed.
                    #
                    # The audit chain is the right home rather than a new
                    # tally surface: it is already durable, already read, and
                    # a module nobody calls is the failure mode this file's
                    # neighbours keep being fixed for. Recording-only — this
                    # block cannot touch `passed` or `failed`.
                    audit(risk_log,
                          f"VALIDATION {_vmode}: '{_strat}' {_verdict}"
                          + (" (would reject)" if _would_reject else ""),
                          action="validation_gate",
                          result=("WOULD_REJECT" if _would_reject
                                  else "ALLOW") if _vmode != "enforce"
                                 else ("REJECTED" if _would_reject else "ALLOW"),
                          data=validation_result)
            except Exception as _vge:
                # A validation fault must NEVER affect a trade.
                passed.append(f"VALIDATION: skipped (error: {_vge})")

        # -- Guardian Authority Envelope (gated · deterministic · fail-closed core) --
        # The CUSTODY boundary: a bound envelope may ADD deterministic rejections
        # (per-trade notional, symbol scope, expiry, revocation). Like the intent
        # hook it can only append to `failed` (tighten-only). authorize() itself is
        # fail-CLOSED (deny on doubt), but this BRIDGE is fail-open: any fault
        # leaves the trade untouched, so an envelope bug can never halt the engine.
        # The gate checks the dimensions it honestly knows; venue is checked only
        # when a venue was bound. Cumulative daily spend comes from a bound rolling
        # ledger (spent=0 when none is bound, so the per-trade cap still binds).
        authority_result = None
        _auth_record = None   # (key, notional, now_ts, ref) — recorded iff APPROVED
        if getattr(CONFIG.risk, "authority_envelope_enabled", False) and self._authority_envelope:
            try:
                from bot.guardian import authority as _auth
                _notional_a = position_usd * _lev_pair.sized
                _action = {
                    "kind": "trade",
                    "market_type": "swap",
                    "asset": idea.asset,
                    "notional_usd": _notional_a,
                }
                if self._authority_venue:
                    _action["venue"] = self._authority_venue
                _now_ts = int(datetime.now(UTC).timestamp())
                _env_id = str(self._authority_envelope.get("envelope_id") or "envelope")
                _spent = 0.0
                if self._authority_ledger is not None:
                    try:
                        _spent = float(self._authority_ledger.spent(_env_id, _now_ts))
                    except Exception:
                        _spent = 0.0
                _ares = _auth.authorize(self._authority_envelope, _action,
                                        now_ts=_now_ts, spent_today_usd=_spent)
                authority_result = _ares
                if self._authority_ledger is not None:
                    _auth_record = (_env_id, _notional_a, _now_ts, str(idea.id))
                if _ares.get("decision") == "deny":
                    if self._authority_envelope.get("mode") == "enforce":
                        for _r in _ares.get("reasons", []):
                            failed.append(f"AUTHORITY: {_r}")
                    else:  # shadow / off-at-envelope: observe only.
                        _rs = _ares.get("reasons", [])
                        passed.append(
                            f"AUTHORITY: shadow — would deny "
                            f"({len(_rs)}: {'; '.join(_rs[:3])})")
                else:
                    passed.append("AUTHORITY: OK")
            except Exception as _ae:
                # An envelope fault must NEVER affect a trade.
                passed.append(f"AUTHORITY: skipped (error: {_ae})")

        # Tokenized-equity bucket. Off unless EQUITY_BUCKET_ENABLED on a
        # venue testnet or a paper process; live mainnet never enters.
        # Tighten-only: it can shrink this size and append failures. A crypto
        # idea, and any fault before the symbol is known to be an equity,
        # leaves the check as it was.
        _equity_audit: Optional[dict[str, Any]] = None
        try:
            from bot.core.equity_bucket import apply_to_risk as _apply_equity_bucket
            _equity_effect = _apply_equity_bucket(
                symbol=idea.asset,
                direction=getattr(idea.direction, "value", idea.direction),
                position_usd=float(position_usd),
                leverage=int(_lev_std),
                stop_distance_pct=float(stop_distance_pct),
                atr=None if atr is None else float(atr),
                entry_price=float(idea.entry_price),
                held_rows=None if _live_rows is None else list(_live_rows),
                portfolio=None if _live_rows is not None else self._portfolio,
                book_unread=bool(_book_unread),
                max_open_positions=int(CONFIG.risk.max_open_positions),
                depth_signal=self._last_of_signal,
                now=as_of,
            )
        except Exception as _eq_exc:
            _equity_effect = None
            risk_log.debug("equity bucket skipped: %s", type(_eq_exc).__name__)
        if _equity_effect is not None:
            _before_eq = position_usd
            position_usd = float(_equity_effect.position_usd)
            if position_usd < _before_eq:
                note_size_step(idea, _equity_effect.size_note, position_usd,
                               before=_before_eq)
                if _base_multiplier is not None and _before_eq > 0:
                    _base_multiplier = _base_multiplier * (position_usd / _before_eq)
            if _equity_effect.failed:
                failed.extend(_equity_effect.failed)
            elif _equity_effect.passed_line:
                passed.append(_equity_effect.passed_line)
            _equity_audit = _equity_effect.audit
            audit(trade_log,
                  f"Equity bucket {idea.asset} x{_equity_effect.multiplier:.2f}",
                  action="equity_bucket",
                  result="REJECTED" if _equity_effect.failed else "SIZED",
                  data=_equity_audit)

        # -- Verdict --
        verdict = RiskVerdict.APPROVED if len(failed) == 0 else RiskVerdict.REJECTED

        # Authority daily-spend accounting: on an APPROVED trade under a bound
        # ledger, record this notional against the envelope's rolling window
        # (idempotent by idea id). Recording on approval is deliberately
        # CONSERVATIVE — it can only over-count, which tightens the daily cap, and
        # the window self-heals as entries age out. Fail-open: a ledger fault
        # never affects the verdict (already decided above).
        if verdict == RiskVerdict.APPROVED and _auth_record and self._authority_ledger is not None:
            try:
                self._authority_ledger.record(_auth_record[0], _auth_record[1],
                                               _auth_record[2], ref=_auth_record[3])
            except Exception:
                pass

        # Strangle-watchdog inputs: cumulative evaluated/approved counts and
        # the time of the last approval (engine time, sim-aware). The
        # proactive monitor diffs these to detect "ideas flow but nothing is
        # ever approved" — the failure shape of a silently latched gate.
        self._eval_total += 1
        if verdict == RiskVerdict.APPROVED:
            self._approved_total += 1
            self._last_approval_time = self._now()

        # Gate telemetry: per-check pass/fail/skip counters so newly-wired
        # gates (taker 3-bar, book dominance, ...) can be threshold-tuned on
        # live evidence instead of judgment. Prefix before ':' is the gate
        # name; "skipped"/"fail-open" entries count as skips, not passes.
        stats = self._gate_stats
        for entry in passed:
            name_key = entry.split(":", 1)[0].strip()
            low = entry.lower()
            bucket = "skipped" if ("skipped" in low or "fail-open" in low) else "passed"
            rec = stats.setdefault(name_key, {"passed": 0, "failed": 0, "skipped": 0})
            rec[bucket] += 1
        for entry in failed:
            name_key = entry.split(":", 1)[0].strip()
            rec = stats.setdefault(name_key, {"passed": 0, "failed": 0, "skipped": 0})
            rec["failed"] += 1

        reason = "; ".join(failed) if failed else f"All {len(passed)} checks passed"

        if verdict == RiskVerdict.REJECTED:
            self._total_rejections += 1
            self._rejection_history.append({
                "trade_id": idea.id,
                "asset": idea.asset,
                "direction": idea.direction.value,
                "confidence": idea.confidence,
                "checks_failed": failed,
                "reason": reason,
                "timestamp": datetime.now(UTC).isoformat(),
            })
            # C2-45: deque(maxlen=50) auto-prunes, no manual check needed

        check = RiskCheck(
            trade_id=idea.id,
            verdict=verdict,
            position_size_usd=round(position_usd, 2),
            position_pct=round(
                (position_usd / sizing_equity * 100) if sizing_equity > 0 else 0, 2
            ),
            daily_loss_pct=round(daily_loss_pct, 2),
            drawdown_pct=round(state.max_drawdown_pct, 2),
            checks_passed=passed,
            checks_failed=failed,
            reason=reason,
            timestamp=datetime.now(UTC),
            intent_policy=intent_policy_result,
            authority=authority_result,
            size_basis=size_basis(idea, position_usd),
            size_path=size_path(idea),
            base_multiplier=_base_multiplier,
            base_ceiling_usd=min(
                (c for c in (_kelly_ceiling, max_notional_usd if max_notional_usd > 0 else None)
                 if c is not None), default=None),
        )

        # Audit V7 follow-up: make the margin/notional/leverage relationship
        # explicit in every evaluation. position_size_usd is the engine's sizing
        # figure; the live executor commits it as MARGIN and applies leverage, so
        # the real exchange notional is position_size_usd * leverage. The micro
        # caps and the executor's hard notional ceiling are the binding live
        # safeguards. This is visibility only — it changes no pass/fail logic.
        _lev = sizing_standard_now()
        _audit_data = check.model_dump(mode="json")
        _audit_data["leverage"] = _lev
        _audit_data["approx_notional_usd"] = round(position_usd * _lev, 2)
        if _cooldown_decision is not None:
            from bot.core.testnet_book import ARM_OFF, primary_book
            if _cooldown_decision.arm != ARM_OFF:
                _audit_data["cooldown_arm"] = _cooldown_decision.arm
                _audit_data["cooldown_sec"] = _cooldown_decision.seconds
                _audit_data["primary_book"] = primary_book()
        if _equity_audit is not None:
            _audit_data["asset_class"] = _equity_audit.get("asset_class")
            _audit_data["equity_reasons"] = list(_equity_audit.get("reasons") or [])
            _audit_data["equity_multiplier"] = _equity_audit.get("multiplier")
        audit(risk_log, f"Risk {verdict.value} for {idea.asset} [{len(passed)}P/{len(failed)}F]",
              action="risk_check", result=verdict.value,
              data=_audit_data)
        return check

    # ── Feature #1: Adaptive Position Sizing (Kelly Criterion) ────────

    @staticmethod
    def kelly_position_size(
        confidence: float, win_rate: float, avg_win: float, avg_loss: float
    ) -> float:
        """Return optimal position size as a fraction of equity using half-Kelly.

        Parameters:
            confidence: trade confidence [0,1] — used as a scaling factor
            win_rate: historical win rate [0,1]
            avg_win: average winning trade return (positive)
            avg_loss: average losing trade return (positive magnitude)

        Returns:
            Position fraction [0, max_position_pct/100], capped at config limit.
        """
        # Edge cases: no edge → 0
        if win_rate <= 0 or avg_win <= 0 or avg_loss <= 0:
            return 0.0
        if win_rate >= 1.0:
            # Perfect win rate — still cap at config limit
            cap = CONFIG.risk.max_position_pct / 100.0
            return min(0.5, cap)

        # Kelly fraction: f* = (p * b - q) / b
        # where p = win_rate, q = 1 - p, b = avg_win / avg_loss
        b = avg_win / avg_loss
        q = 1.0 - win_rate
        kelly_f = (win_rate * b - q) / b

        if kelly_f <= 0:
            return 0.0  # Negative edge — don't bet

        # Half-Kelly for safety. Change 1: dropped * confidence. Confidence
        # is a calibrated probability; multiplying Kelly by it double-counts
        # edge (Kelly already encodes win_rate). Removed with calibration
        # rollout. The confidence param is kept in the signature for callers
        # that pass it; it has no effect on the result.
        half_kelly = kelly_f * 0.5
        cap = CONFIG.risk.max_position_pct / 100.0
        return min(max(half_kelly, 0.0), cap)

    def get_recommended_size(self, idea: TradeIdea) -> float:
        """Recommended margin in USD for ``idea``.

        The same reading as ``_kelly_size_usd``. With ``KELLY_ON_RISK_ENABLED``
        off, a record shorter than 10 closes falls back to the full
        ``max_position_pct`` margin, which is the reading this method had
        before that flag.
        """
        try:
            state = self._portfolio.snapshot()
            equity = state.equity_usd
        except Exception as e:
            risk_log.debug("Portfolio snapshot unavailable in get_recommended_size: %s", e)
            return 0.0
        if equity <= 0:
            return 0.0
        if not CONFIG.risk.kelly_on_risk_enabled:
            history = self._portfolio.trade_history
            closed = [t for t in history if t.exit_price is not None]
            if len(closed) < 10:
                return equity * (CONFIG.risk.max_position_pct / 100.0)
            wins = [t for t in closed if t.pnl > 0]
            losses = [t for t in closed if t.pnl < 0]
            win_rate = len(wins) / len(closed) if closed else 0.0
            avg_win = (sum(t.pnl for t in wins) / len(wins)) if wins else 0.0
            avg_loss = (abs(sum(t.pnl for t in losses)) / len(losses)) if losses else 0.0
            _conf, _conf_why = kelly_confidence_factor(idea)
            fraction = self.kelly_position_size(_conf, win_rate, avg_win, avg_loss)
            return round(equity * fraction, 2)
        stop = self._kelly_stop_distance(idea)
        return self._kelly_size_usd(
            idea, equity, stop_distance_pct=stop, leverage=sizing_standard_now())

    @staticmethod
    def _kelly_stop_distance(idea: TradeIdea) -> Optional[float]:
        """Stop distance as a fraction of entry, or None when it cannot be read.

        A missing price is not a zero price. A zero entry is not a distance.
        """
        try:
            entry = float(idea.entry_price)
            stop_px = float(idea.stop_loss)
        except (TypeError, ValueError, AttributeError):
            return None
        if entry <= 0 or entry != entry or stop_px != stop_px:
            return None
        return abs(entry - stop_px) / entry

    def _kelly_record(self, idea: TradeIdea, pnls: list[float]) -> tuple[float, str]:
        """``(fraction of equity at risk, 'edge'|'floor'|'noop')``.

        ``noop`` is only the flag-off reading of a short or non-positive
        record: the caller leaves the size as-is. An unreadable record is
        not an edge, so with the flag on it takes the floor too.
        """
        on_risk = bool(CONFIG.risk.kelly_on_risk_enabled)
        floor = float(CONFIG.risk.kelly_floor_risk_pct) / 100.0
        if len(pnls) < CONFIG.risk.kelly_min_trades:
            return (floor, "floor") if on_risk else (0.0, "noop")
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p < 0]
        win_rate = len(wins) / len(pnls) if pnls else 0.0
        avg_win = (sum(wins) / len(wins)) if wins else 0.0
        avg_loss = (abs(sum(losses)) / len(losses)) if losses else 0.0
        _conf, _conf_why = kelly_confidence_factor(idea)
        fraction = self.kelly_position_size(_conf, win_rate, avg_win, avg_loss)
        if fraction <= 0:
            return (floor, "floor") if on_risk else (0.0, "noop")
        return fraction, "edge"

    def _kelly_size_usd(self, idea: TradeIdea, sizing_equity: float,
                        live_mode: bool = False, *,
                        stop_distance_pct: Optional[float] = None,
                        leverage: Optional[int] = None) -> float:
        """Half-Kelly margin in USD for the tighten-only path in evaluate().

        f* is the fraction of equity lost if the stop hits. With
        ``KELLY_ON_RISK_ENABLED`` the returned margin is
        ``equity × f* / (stop × leverage)``, the same conversion the
        fixed-fractional base uses, so the caller can ``min`` the two.
        A record shorter than ``kelly_min_trades``, or one with f* ≤ 0,
        uses ``kelly_floor_risk_pct`` instead of the full budget. With the
        flag off, that case returns 0.0 (leave the size) and a positive f*
        is applied as ``equity × f*``, the old margin ceiling.

        The record is the one of the mode the evaluation runs in. Paper and
        backtest: this engine's tracker. LIVE: the realized window (every
        priced live close, seeded from the closed-trade record at boot), never
        the tracker -- its history is empty on the operator engine, so this
        ceiling never bound a live order there, and it is a person's PRACTICE
        closes on a per-user engine, so it bound a live order off practice
        trades there. Driven: a live record of 20 closes at 75% gave $0 and
        20 practice closes gave $130 on a live $1,000.
        """
        if sizing_equity <= 0:
            return 0.0
        try:
            if live_mode:
                pnls = [float(p) for p in self._realized_pnl_window]
            else:
                pnls = [float(t.pnl) for t in self._portfolio.trade_history
                        if t.exit_price is not None]
        except Exception as exc:
            risk_log.debug("Kelly history unavailable: %s", exc)
            pnls = []
        fraction, kind = self._kelly_record(idea, pnls)
        if kind == "noop" or fraction <= 0:
            return 0.0
        if not CONFIG.risk.kelly_on_risk_enabled:
            return round(sizing_equity * fraction, 2)
        stop = stop_distance_pct
        if stop is None or stop <= 0:
            stop = self._kelly_stop_distance(idea)
        if stop is None or stop <= 0:
            # An unreadable stop is not a full-size grant. The risk fraction
            # of equity is the tighter ceiling, and it is what the caller mins.
            return round(sizing_equity * fraction, 2)
        stop = max(float(stop), 0.001)
        lev = leverage if leverage and leverage > 0 else sizing_standard_now()
        if lev <= 0:
            return round(sizing_equity * fraction, 2)
        return round(sizing_equity * fraction / (stop * lev), 2)

    # ── Feature #2: Multi-Timeframe Confirmation ─────────────────────

    @staticmethod
    def check_timeframe_alignment(trends: dict[str, str]) -> tuple[bool, str]:
        """Check if multi-timeframe trends are aligned (2-of-3 rule).

        Parameters:
            trends: dict mapping timeframe labels to trend direction strings
                    e.g. {"1h": "UP", "4h": "UP", "1d": "DOWN"}

        Returns:
            (aligned, reason) — aligned is True if at least 2 of 3 timeframes agree.
        """
        if not trends or len(trends) < 2:
            return True, "insufficient timeframes for alignment check"

        values = [v.upper() for v in trends.values()]
        total = len(values)

        # Count occurrences of each direction
        counts: dict[str, int] = {}
        for v in values:
            counts[v] = counts.get(v, 0) + 1

        # Find the most common direction
        dominant = max(counts, key=lambda k: counts[k])
        dominant_count = counts[dominant]

        # Require at least 2 aligned (or majority if more than 3 timeframes)
        threshold = 2 if total <= 3 else (total // 2 + 1)
        aligned = dominant_count >= threshold

        if aligned:
            tfs = [k for k, v in trends.items() if v.upper() == dominant]
            return True, f"aligned {dominant} on {', '.join(tfs)} ({dominant_count}/{total})"
        else:
            return False, f"no alignment: {counts} across {total} timeframes"

    def _check_mtf_alignment(self, idea: TradeIdea) -> Optional[str]:
        """Higher-timeframe alignment gate (opt-in, MTF_ALIGNMENT_GATE_ENABLED).

        Rejects a COUNTER-TREND entry — a LONG when the higher-timeframe trend
        is bearish, or a SHORT when it is bullish. The HTF trend comes from the
        analyzer's MTF confluence (EMA20/50 across 1h/4h/1d, daily-weighted),
        carried on ``idea.htf_trend``. A legacy "MTF:1h=UP" convention in
        ``signals_used`` is honored as a fallback source. Neutral / unknown HTF
        → no opinion (skip). Off → byte-identical to the legacy dead-skip: the
        gate always returned None because nothing ever produced the MTF: tags it
        used to parse.
        """
        # Disabled → behave exactly as before (the gate was effectively dead).
        if CONFIG.risk.mtf_alignment_gate_enabled is not True:
            return None

        htf = str(getattr(idea, "htf_trend", "") or "").lower()

        # Fallback: derive a direction from legacy "MTF:1h=UP" tags in
        # signals_used when the analyzer didn't stamp htf_trend.
        if htf not in ("bullish", "bearish"):
            mtf_trends: dict[str, str] = {}
            for sig in idea.signals_used:
                if sig.upper().startswith("MTF:"):
                    parts = sig[4:].split("=", 1)
                    if len(parts) == 2:
                        mtf_trends[parts[0].strip()] = parts[1].strip()
            if len(mtf_trends) >= 2:
                vals = [v.upper() for v in mtf_trends.values()]
                ups, downs = vals.count("UP"), vals.count("DOWN")
                if ups > downs:
                    htf = "bullish"
                elif downs > ups:
                    htf = "bearish"

        if htf not in ("bullish", "bearish"):
            return None  # no clear HTF trend → no opinion

        direction = getattr(idea.direction, "value", str(idea.direction)).upper()
        is_long = ("LONG" in direction) or (direction == "BUY")
        if htf == "bearish" and is_long:
            return "MTF_ALIGNMENT: higher-timeframe trend BEARISH opposes LONG entry"
        if htf == "bullish" and not is_long:
            return "MTF_ALIGNMENT: higher-timeframe trend BULLISH opposes SHORT entry"
        return None

    # ── Feature #3: Regime-Aware Risk Parameters ─────────────────────

    _REGIME_MULTIPLIERS: dict[str, dict[str, float]] = {
        "CHOPPY": {"position_size_mult": 0.5, "cooldown_mult": 2.0, "stop_width_mult": 1.0},
        "CHOP": {"position_size_mult": 0.5, "cooldown_mult": 2.0, "stop_width_mult": 1.0},
        "STRONG_TREND_UP": {"position_size_mult": 1.5, "cooldown_mult": 0.5, "stop_width_mult": 1.0},
        "STRONG_TREND_DOWN": {"position_size_mult": 1.5, "cooldown_mult": 0.5, "stop_width_mult": 1.0},
        "TREND_UP": {"position_size_mult": 1.2, "cooldown_mult": 0.7, "stop_width_mult": 1.0},
        "TREND_DOWN": {"position_size_mult": 1.2, "cooldown_mult": 0.7, "stop_width_mult": 1.0},
        "EXPANSION": {"position_size_mult": 1.3, "cooldown_mult": 0.5, "stop_width_mult": 0.9},
        "HIGH_VOLATILITY": {"position_size_mult": 0.3, "cooldown_mult": 1.0, "stop_width_mult": 1.5},
        "RANGING": {"position_size_mult": 0.7, "cooldown_mult": 1.5, "stop_width_mult": 1.0},
        "RANGE": {"position_size_mult": 0.7, "cooldown_mult": 1.5, "stop_width_mult": 1.0},
    }

    _DEFAULT_MULTIPLIERS: dict[str, float] = {
        "position_size_mult": 1.0, "cooldown_mult": 1.0, "stop_width_mult": 1.0,
    }

    def set_regime(self, regime: str, volatility_state: str) -> None:
        """C2-36 FIX: Explicit setter for regime state.
        Called once per evaluation cycle; subsequent get calls are pure."""
        self._current_regime = regime
        self._current_vol_state = volatility_state

    def get_regime_adjusted_params(self, regime: str, volatility_state: str) -> dict:
        """Return adjusted risk parameter multipliers based on market regime.

        Parameters:
            regime: market regime string (e.g. "CHOPPY", "STRONG_TREND_UP")
            volatility_state: volatility descriptor (e.g. "HIGH", "NORMAL", "LOW")

        Returns:
            dict with keys: position_size_mult, cooldown_mult, stop_width_mult

        C2-36 FIX: Pure accessor — does NOT mutate _current_regime/_current_vol_state.
        Use set_regime() to update state explicitly.
        """
        base = dict(self._REGIME_MULTIPLIERS.get(regime.upper(), self._DEFAULT_MULTIPLIERS))
        if regime.upper() == "TREND_UP":
            base["position_size_mult"] = CONFIG.risk.trend_up_size_mult

        # Overlay volatility adjustments
        vol = volatility_state.upper()
        if vol == "HIGH" and regime.upper() != "HIGH_VOLATILITY":
            # Reduce position size further in high-vol environments
            base["position_size_mult"] = base.get("position_size_mult", 1.0) * 0.7
            base["stop_width_mult"] = base.get("stop_width_mult", 1.0) * 1.3
        elif vol == "LOW":
            # Tighter stops in low-vol
            base["stop_width_mult"] = base.get("stop_width_mult", 1.0) * 0.8

        return base

    # ── Feature #4: Correlation-Weighted Portfolio Risk (PCA) ────────

    @staticmethod
    def check_portfolio_concentration(
        returns_matrix: list[list[float]],
    ) -> tuple[bool, str]:
        """Check portfolio concentration using PCA on correlation matrix.

        Parameters:
            returns_matrix: list of return series (rows=assets, cols=time periods).
                            Each inner list is one asset's returns over time.

        Returns:
            (ok, reason) — ok is False if PC1 explains > 70% of variance.

        Statistical convention: sample variance (ddof=1) throughout this module (C2-46).
        """
        n_assets = len(returns_matrix)
        if n_assets < 2:
            return True, "single asset — concentration check not applicable"

        n_periods = min(len(r) for r in returns_matrix) if returns_matrix else 0
        if n_periods < 3:
            return True, "insufficient return history for concentration check"

        # Trim all series to same length
        trimmed = [r[:n_periods] for r in returns_matrix]

        # Compute means
        means = [sum(r) / n_periods for r in trimmed]

        # Compute std devs (C2-46 FIX: sample variance, ddof=1)
        stddevs = []
        for i, r in enumerate(trimmed):
            var = sum((x - means[i]) ** 2 for x in r) / (n_periods - 1)
            stddevs.append(var ** 0.5)

        # Build correlation matrix (n x n)
        corr = [[0.0] * n_assets for _ in range(n_assets)]
        for i in range(n_assets):
            for j in range(n_assets):
                if i == j:
                    corr[i][j] = 1.0
                    continue
                if stddevs[i] < 1e-12 or stddevs[j] < 1e-12:
                    corr[i][j] = 0.0
                    continue
                # C2-46 FIX: sample covariance (ddof=1)
                cov = sum(
                    (trimmed[i][k] - means[i]) * (trimmed[j][k] - means[j])
                    for k in range(n_periods)
                ) / (n_periods - 1)
                corr[i][j] = cov / (stddevs[i] * stddevs[j])

        # Power iteration to find largest eigenvalue of correlation matrix
        # Initialize vector
        vec = [1.0 / (n_assets ** 0.5)] * n_assets
        for _ in range(100):  # iterations
            # Matrix-vector multiply
            new_vec = [0.0] * n_assets
            for i in range(n_assets):
                for j in range(n_assets):
                    new_vec[i] += corr[i][j] * vec[j]
            # Compute norm
            norm = sum(x * x for x in new_vec) ** 0.5
            if norm < 1e-12:
                break
            vec = [x / norm for x in new_vec]

        # Eigenvalue = Rayleigh quotient: v^T A v / v^T v
        av = [0.0] * n_assets
        for i in range(n_assets):
            for j in range(n_assets):
                av[i] += corr[i][j] * vec[j]
        eigenvalue = sum(vec[i] * av[i] for i in range(n_assets))

        # Total variance = trace of correlation matrix = n_assets
        total_variance = float(n_assets)
        pc1_explained = eigenvalue / total_variance if total_variance > 0 else 0.0

        if pc1_explained > 0.70:
            return False, (
                f"PC1 explains {pc1_explained:.1%} of variance (> 70% threshold) — "
                f"portfolio too concentrated"
            )
        return True, f"PC1 explains {pc1_explained:.1%} — diversification OK"

    def _check_concentration(self) -> tuple[Optional[str], str]:
        """Is the book we are HOLDING concentrated? Returns (failure, detail).

        THE MATRIX DESCRIBED A DIFFERENT PORTFOLIO THAN THE ONE BEING CHECKED.
        This gated on `len(open_positions) < 2` and then built its returns
        matrix out of CLOSED-TRADE history — so it could score PC1 over last
        month's BTC and ETH round-trips while the open book was five correlated
        alt-longs, and report the diversification of a portfolio nobody holds.
        The two sets need not share a single asset.

        It also required five closed trades and two assets with three closes
        each, so it returned "no data" for the whole early life of an account —
        exactly when concentration is most likely and least survivable. A fresh
        book is not a diversified one.

        LIVE HOLDINGS FIRST, and from the same aligned price series the
        covariance VaR uses (`_aligned_returns`, #49): a common timestamp grid,
        so a symbol that missed ticks is not paired positionally against a
        fresher one. Price returns also mean the check works on a book that has
        closed nothing at all.

        FALL BACK, NEVER SILENTLY DOWNGRADE — the rule
        `_compute_portfolio_var_covariance` already follows. When the open book
        has no usable price history the closed-trade matrix is still better than
        nothing, but the caller is TOLD which one answered, because "PC1 over
        what you hold" and "PC1 over what you used to hold" are different
        claims and only one of them is about current risk.

        The second element is that detail string. `None` as the first element
        means "no failure", which is not the same as "checked and fine" — the
        caller renders those differently now.
        """
        positions = self._portfolio.open_positions
        if len(positions) < 2:
            return None, "fewer than 2 open positions — not applicable"

        # ── the book actually held ──────────────────────────────────────
        held: dict[str, float] = {}
        for pos in positions:
            notional = pos.entry_price * pos.quantity
            if notional > 0:
                held[pos.asset] = held.get(pos.asset, 0.0) + notional
        assets = sorted(held)
        if len(assets) >= 2:
            min_points = CONFIG.risk.var_covariance_min_points
            try:
                aligned = self._aligned_returns(assets, min_points)
            except Exception:
                aligned = None
            if aligned:
                ok, reason = self.check_portfolio_concentration(
                    [aligned[a] for a in assets])
                detail = f"{reason} (live book, {len(assets)} assets)"
                return (None if ok else f"CONCENTRATION_PCA: {detail}"), detail

        # ── fallback: closed-trade history, named as such ───────────────
        history = self._portfolio.trade_history
        if len(history) < 5:
            return None, ("could not measure — no aligned price history for the "
                          "open book and fewer than 5 closed trades")

        asset_returns: dict[str, list[float]] = {}
        for t in history:
            if t.exit_price is not None and t.entry_price > 0:
                ret = (t.exit_price - t.entry_price) / t.entry_price
                if t.direction.value == "SHORT":
                    ret = -ret
                asset_returns.setdefault(t.asset, []).append(ret)

        valid = {a: rets for a, rets in asset_returns.items() if len(rets) >= 3}
        if len(valid) < 2:
            return None, ("could not measure — no aligned price history for the "
                          "open book and too few closed trades per asset")

        ok, reason = self.check_portfolio_concentration(list(valid.values()))
        # Named, because this matrix is about assets the book may no longer
        # hold. An operator reading a pass here should know what passed.
        detail = f"{reason} (CLOSED-TRADE history, not the open book)"
        return (None if ok else f"CONCENTRATION_PCA: {detail}"), detail

    def _compute_portfolio_var(self, position_usd: float, confidence_level: float = 0.95,
                               idea: Optional[TradeIdea] = None, *,
                               live_equity: Optional[float] = None,
                               live_rows: Optional[Sequence[HeldRow]] = None) -> VarResult:
        """Compute parametric VaR for portfolio including proposed position.

        LIVE. ``live_rows`` is the book a live trade joins (`bot/risk/held_book.py`)
        and ``live_equity`` the account it runs on; with rows handed in the
        answer is `_compute_live_var`'s. Both paths below read the PAPER
        tracker's equity, positions and trade history, which no live fill
        writes: driven, the covariance path priced a $200 live account holding
        two $500 positions as a $10,000 one holding nothing (0.04% where the
        same formula answers 12.5% over the live figures), a per-user engine
        read the person's PRACTICE positions, and the proxy read the paper
        record.

        Returns a VarResult (RC-AUD-007) carrying current/proposed VaR as a
        percentage of equity, plus an explicit status:
          - VarStatus.SKIP  → insufficient data (<5 closed trades); caller passes.
          - VarStatus.OK    → VaR computed; caller compares proposed vs the limit.
        Zero/negative equity with a pending position is returned as
        VarStatus.OK with proposed_var_pct=100.0 (max risk) so the caller rejects.

        Uses historical per-trade returns to estimate volatility.

        H-05 LIMITATION: This VaR uses per-trade returns (individual trade P&L /
        notional) as a proxy for portfolio return volatility. This does NOT capture
        cross-asset correlations, concurrent position overlap, or true portfolio-level
        return distribution. A proper portfolio VaR would require time-series of
        daily portfolio mark-to-market returns and a covariance matrix across held
        assets. The current approach overstates diversification benefit and may
        understate tail risk for concentrated portfolios. Do not rely on this VaR
        as a standalone risk metric — it is a rough directional guard only.

        ROADMAP H-05: when ``var_covariance_enabled`` is set AND every held +
        proposed asset has enough aligned price history, the covariance-based
        path below supersedes this proxy (it models cross-asset correlation and
        nets opposing hedges). If that path can't compute, we fall through to the
        per-trade proxy unchanged — the check is never silently downgraded.
        """
        import math

        if live_rows is not None:
            return self._compute_live_var(position_usd, confidence_level, idea,
                                          live_equity, live_rows)

        # Opt-in covariance VaR (roadmap H-05). Default OFF → this is a no-op and
        # the per-trade proxy below runs byte-for-byte as before. Returns None
        # (fall through) whenever it lacks the data to compute a real matrix.
        if (CONFIG.risk.var_covariance_enabled or self._live_hardening()) and idea is not None:
            cov_result = self._compute_portfolio_var_covariance(
                position_usd, confidence_level, idea)
            if cov_result is not None:
                return cov_result

        history = self._portfolio.trade_history
        closed = [t for t in history if t.exit_price is not None and t.entry_price > 0]

        if len(closed) < 5:
            return VarResult(VarStatus.SKIP, -1.0, -1.0)

        state = self._portfolio.snapshot()
        equity = state.equity_usd
        if equity <= 0:
            # Zero equity with a pending position = max risk → reject (encoded as
            # OK + 100% so the caller's proposed>max comparison rejects it).
            return VarResult(VarStatus.OK, 0.0, 100.0)

        # Compute per-trade return percentages
        returns = []
        for t in closed:
            notional = t.entry_price * t.quantity
            if notional > 0:
                returns.append(t.pnl / notional)

        if len(returns) < 5:
            return VarResult(VarStatus.SKIP, -1.0, -1.0)

        # Portfolio volatility from trade returns
        mean_ret = sum(returns) / len(returns)
        variance = sum((r - mean_ret) ** 2 for r in returns) / (len(returns) - 1)
        vol = math.sqrt(variance)

        # C2-28 FIX: z-score lookup table replaces erfc formula that produced
        # wildly wrong values (~0.007 at 99% instead of correct 2.326).
        z_score = self._var_z_score(confidence_level)

        # Holding period: 1 day (sqrt(1) = 1)
        holding_period = 1.0

        # Current portfolio exposure (sum of open position notionals)
        current_exposure = 0.0
        for pos in self._portfolio.open_positions:
            current_exposure += pos.entry_price * pos.quantity

        # VaR = z * vol * sqrt(T) * exposure / equity * 100
        # Audit F-3: current_exposure above is NOTIONAL (entry * qty). The
        # proposed position_usd is MARGIN, so it must be converted to notional
        # (margin * leverage) before being added — otherwise VaR mixes units and
        # understates the new position's risk contribution by the leverage factor.
        _lev = sizing_standard_now()
        proposed_notional = position_usd * _lev
        sqrt_t = math.sqrt(holding_period)
        current_var_pct = (z_score * vol * sqrt_t * current_exposure / equity * 100) if equity > 0 else 0.0
        proposed_exposure = current_exposure + proposed_notional
        proposed_var_pct = (z_score * vol * sqrt_t * proposed_exposure / equity * 100) if equity > 0 else 0.0

        return VarResult(VarStatus.OK, round(current_var_pct, 4), round(proposed_var_pct, 4))

    @staticmethod
    def _add_signed_notional(acc: dict[str, float], asset: str, direction_val: Any,
                             notional: float) -> None:
        """Add ``notional`` to ``acc[asset]``, signed by the side (short = -)."""
        sign = -1.0 if str(direction_val).upper() == "SHORT" else 1.0
        acc[asset] = acc.get(asset, 0.0) + sign * notional

    def _price_history_key(self, symbol: str) -> str:
        """The key `_price_history` holds ``symbol`` under. The tick records
        prices as the scanner spells a symbol (`BTC/USDT`) and a live row is
        spelled as the venue does (`BTC/USDT:USDT`), so the two are matched the
        way the executor's duplicate guard matches them (`normalize_symbol`);
        a symbol with no history keeps its own spelling."""
        if symbol in self._price_history:
            return symbol
        from bot.core.live_executor import normalize_symbol
        want = normalize_symbol(symbol)
        # A copy: the tick's positions pass records prices on the main loop
        # while `evaluate` reads here on the scan lane's thread.
        for key in list(self._price_history):
            if normalize_symbol(key) == want:
                return key
        return symbol

    def _compute_live_var(self, position_usd: float, confidence_level: float,
                          idea: Optional[TradeIdea], live_equity: Optional[float],
                          live_rows: Sequence[HeldRow]) -> VarResult:
        """VaR over the LIVE book a trade joins (see `_compute_portfolio_var`).

        A row whose notional or side the venue never stated cannot be placed
        in the book, so the answer is UNREAD, which the gate refuses by name:
        an exposure floor can clear a cap, but a VaR over part of a book is
        not a floor, because a hedge lowers it. The covariance path runs when
        every asset has enough aligned price history; otherwise the per-trade
        proxy runs over the live record's per-close returns
        (`_realized_return_window`), and a record shorter than five closes is
        a SKIP that says so with its count. The tracker is read by neither.
        """
        import math

        rows = list(live_rows)
        priced = [(r.symbol, r.direction, float(r.notional_usd))
                  for r in rows if r.notional_usd is not None and r.direction]
        if len(priced) != len(rows):
            return VarResult(VarStatus.UNREAD, -1.0, -1.0,
                             note=(f"notional or side unread on {len(rows) - len(priced)} "
                                   f"of {len(rows)} held position(s)"))
        equity = float(live_equity) if live_equity is not None else 0.0
        if equity <= 0:
            return VarResult(VarStatus.OK, 0.0, 100.0)
        book: dict[str, float] = {}
        for symbol, direction, notional in priced:
            self._add_signed_notional(book, self._price_history_key(symbol), direction, notional)
        if idea is not None:
            cov_result = self._compute_portfolio_var_covariance(
                position_usd, confidence_level, idea, equity=equity, book=book)
            if cov_result is not None:
                return VarResult(cov_result.status, cov_result.current_var_pct,
                                 cov_result.proposed_var_pct,
                                 note="covariance over the live book")
        returns = [float(x) for x in self._realized_return_window]
        if len(returns) < 5:
            return VarResult(VarStatus.SKIP, -1.0, -1.0,
                             note=(f"{len(returns)} priced live close(s) on the record, "
                                   f"5 needed, and too little price history to model "
                                   f"the live book"))
        mean_ret = sum(returns) / len(returns)
        variance = sum((x - mean_ret) ** 2 for x in returns) / (len(returns) - 1)
        vol = math.sqrt(variance)
        z_score = self._var_z_score(confidence_level)
        _lev = sizing_standard_now()
        current_exposure = sum(abs(n) for n in book.values())
        proposed_exposure = current_exposure + position_usd * _lev
        current_var_pct = z_score * vol * current_exposure / equity * 100
        proposed_var_pct = z_score * vol * proposed_exposure / equity * 100
        return VarResult(VarStatus.OK, round(current_var_pct, 4), round(proposed_var_pct, 4),
                         note="per-trade proxy over the live record")

    @staticmethod
    def _returns_from_prices(prices: list[float]) -> list[float]:
        """Simple per-step returns from a price series (skips non-positive prices)."""
        out: list[float] = []
        for i in range(1, len(prices)):
            prev = prices[i - 1]
            if prev > 0:
                out.append((prices[i] - prev) / prev)
        return out

    def _aligned_returns(self, assets: list[str], min_points: int) -> Optional[dict[str, list[float]]]:
        """#49: per-asset return series aligned on a COMMON timestamp grid.

        Builds {ts: price} per asset (last price wins per timestamp), intersects the
        timestamps across all assets, and computes returns over that shared, sorted
        grid — so a symbol that missed some ticks contributes only timestamps it
        actually has, instead of having its returns paired positionally against
        another symbol's. Returns equal-length series, or None when the common
        overlap is too small (caller then falls back to positional alignment)."""
        maps: dict[str, dict[float, float]] = {}
        for a in assets:
            hist = self._price_history.get(a) or []
            m: dict[float, float] = {}
            for pt in hist:
                # Only timestamped (ts, price) points can be time-aligned. Bare
                # floats (legacy / direct test fixtures) → bail to positional.
                if not (isinstance(pt, (tuple, list)) and len(pt) == 2):
                    return None
                m[float(pt[0])] = float(pt[1])
            if not m:
                return None
            maps[a] = m
        common = set(maps[assets[0]].keys())
        for a in assets[1:]:
            common &= set(maps[a].keys())
        grid = sorted(common)
        if len(grid) < min_points + 1:
            return None
        out: dict[str, list[float]] = {}
        for a in assets:
            px = [maps[a][t] for t in grid]
            rets = [((px[k] - px[k - 1]) / px[k - 1]) if px[k - 1] > 0 else 0.0
                    for k in range(1, len(px))]
            out[a] = rets
        return out

    def _compute_portfolio_var_covariance(
        self, position_usd: float, confidence_level: float, idea: TradeIdea, *,
        equity: Optional[float] = None, book: Optional[dict[str, float]] = None,
    ) -> Optional[VarResult]:
        """Covariance-matrix portfolio VaR (roadmap H-05).

        Models the portfolio as a vector of equity-fraction weights w (signed by
        position direction: long = +, short = −) over the held + proposed assets,
        with a covariance matrix Σ estimated from each asset's recent price
        returns. Portfolio variance is wᵀΣw, so two correlated longs ADD risk
        while a long+short hedge NETS it — exactly the cross-asset structure the
        per-trade proxy is blind to. VaR% = z·√(wᵀΣw)·100.

        Returns None (caller falls back to the per-trade proxy) whenever it can't
        compute a trustworthy matrix: equity ≤ 0, or any required asset lacks at
        least ``var_covariance_min_points`` aligned return observations. It never
        returns a SKIP — fall-back, not downgrade.
        """
        import math

        # ``equity`` and ``book`` (the live book as a signed-notional dict,
        # from `_compute_live_var`) come together or not at all; without them
        # the paper tracker is the book, as it always was.
        if book is None:
            state = self._portfolio.snapshot()
            equity = state.equity_usd
        if equity is None or equity <= 0:
            return None

        min_points = CONFIG.risk.var_covariance_min_points

        def _signed_notional(asset: str, direction_val: str, notional: float,
                             acc: dict[str, float]) -> None:
            self._add_signed_notional(acc, asset, direction_val, notional)

        # Current portfolio weights (open positions only).
        current_notional: dict[str, float] = dict(book) if book is not None else {}
        if book is None:
            for pos in self._portfolio.open_positions:
                notional = pos.entry_price * pos.quantity
                dir_val = pos.direction.value if hasattr(pos.direction, "value") else str(pos.direction)
                _signed_notional(pos.asset, dir_val, notional, current_notional)

        # Proposed adds margin→notional (margin × leverage, matching the F-3 unit
        # fix in the per-trade path) to the proposed asset, signed by its side.
        _lev = sizing_standard_now()
        proposed_notional_usd = position_usd * _lev
        idea_dir = idea.direction.value if hasattr(idea.direction, "value") else str(idea.direction)
        proposed_notional = dict(current_notional)
        _signed_notional(idea.asset, idea_dir, proposed_notional_usd, proposed_notional)

        z_score = self._var_z_score(confidence_level)

        def _var_pct(weights_usd: dict[str, float]) -> Optional[float]:
            """VaR% for a signed-notional book, or None if history is insufficient."""
            assets = [a for a, n in weights_usd.items() if n != 0.0]
            if not assets:
                return 0.0
            # #49: prefer returns aligned on a COMMON timestamp grid so a symbol
            # that missed ticks isn't paired positionally against a fresher one.
            aligned = self._aligned_returns(assets, min_points)
            if aligned is not None:
                window = len(next(iter(aligned.values())))
            else:
                # Fallback (insufficient timestamp overlap, e.g. unshared stamps):
                # the prior trailing-common-window positional alignment.
                series: dict[str, list[float]] = {}
                for a in assets:
                    hist = self._price_history.get(a) if hasattr(self, "_price_history") else None
                    prices = [(pt[1] if isinstance(pt, (tuple, list)) else pt) for pt in hist] if hist else None
                    rets = self._returns_from_prices(prices) if prices else []
                    if len(rets) < min_points:
                        return None
                    series[a] = rets
                window = min(len(series[a]) for a in assets)
                if window < min_points:
                    return None
                aligned = {a: series[a][-window:] for a in assets}
            means = {a: sum(aligned[a]) / window for a in assets}
            w = {a: weights_usd[a] / equity for a in assets}
            # Portfolio variance = Σ_i Σ_j w_i w_j cov(i, j), sample cov (ddof=1).
            denom = window - 1
            if denom <= 0:
                return None
            variance = 0.0
            for ai in assets:
                wi = w[ai]
                ri = aligned[ai]
                mi = means[ai]
                for aj in assets:
                    rj = aligned[aj]
                    mj = means[aj]
                    cov_ij = sum((ri[k] - mi) * (rj[k] - mj) for k in range(window)) / denom
                    variance += wi * w[aj] * cov_ij
            vol = math.sqrt(variance) if variance > 0 else 0.0
            return z_score * vol * 100.0

        proposed_var = _var_pct(proposed_notional)
        if proposed_var is None:
            return None
        current_var = _var_pct(current_notional)
        if current_var is None:
            current_var = 0.0

        return VarResult(VarStatus.OK, round(current_var, 4), round(proposed_var, 4))

    @staticmethod
    def _var_z_score(confidence_level: float) -> float:
        """Z-score for a VaR confidence level (shared by both VaR paths)."""
        _VAR_Z_SCORES = {0.90: 1.282, 0.95: 1.645, 0.99: 2.326, 0.999: 3.090}
        if confidence_level in _VAR_Z_SCORES:
            return _VAR_Z_SCORES[confidence_level]
        nearest = min(_VAR_Z_SCORES.keys(), key=lambda k: abs(k - confidence_level))
        z = _VAR_Z_SCORES[nearest]
        risk_log.warning(
            "No exact z-score for confidence %.4f — using nearest %.3f (z=%.3f)",
            confidence_level, nearest, z,
        )
        return z

    def _correlation_group(self, asset: str) -> str:
        """Map an asset to its correlation group.

        W-P2-2: normalize to "BASE/USDT" (the _CORRELATION_GROUPS key format)
        before lookup. Symbols not in the map are pooled into ONE shared bucket
        (_UNMAPPED_GROUP) instead of each becoming its own singleton group — so
        a basket of unmapped alts cannot collectively dodge the per-group cap.

        Round 7: the bot trades USDT-perps whose ccxt id is "SOL/USDT:USDT"; the
        map keys are spot-style "SOL/USDT". Without stripping the ":SETTLE" suffix
        every futures symbol missed the map and fell through to _UNMAPPED_GROUP,
        pooling ALL alts into one bucket. That pooling is a BUG (the ALT_L1/MEME/
        DEFI taxonomy never applied), but it accidentally acted as a global
        correlated-exposure cap (max_unmapped_correlated across everything). On a
        dense multi-group benchmark, switching to correct per-group caps LOOSENS
        aggregate exposure (per-group budgets sum higher than the one pooled cap)
        and materially raised max drawdown. So the corrected mapping is gated
        behind correlation_perp_group_mapping_enabled (default OFF) to preserve
        the tighter live behaviour until it's paired with a global correlated cap.
        """
        key = asset if "/" in asset else f"{asset}/USDT"
        # Gated: only strip the perp suffix (→ correct per-group mapping) when the
        # operator opts in. Default OFF keeps the current pooled behaviour, which
        # bounds total correlated exposure more tightly (lower drawdown on the
        # dense A/B). Fail-safe: any error leaves the suffix in place (pooled).
        try:
            if ":" in key and CONFIG.risk.correlation_perp_group_mapping_enabled is True:
                key = key.split(":", 1)[0]
        except Exception:
            pass
        return _CORRELATION_GROUPS.get(key, _UNMAPPED_GROUP)

    # ── Round 7 Phase 1: forward-looking correlation cap ─────────────

    def register_pending_intent(self, idea: TradeIdea) -> None:
        """Record an APPROVED-but-not-yet-filled entry so the per-group
        correlation cap counts it (see CORRELATION_FORWARD_INTENTS_ENABLED).
        Called by the caller between risk approval and fill. No-op when the flag
        is off, so the ledger stays empty and behaviour is byte-identical.
        Fail-safe: never raises."""
        if not CONFIG.risk.correlation_forward_intents_enabled:
            return
        try:
            with self._lock:
                self._pending_intents[idea.id] = (
                    self._correlation_group(idea.asset),
                    getattr(idea.direction, "value", str(idea.direction)),
                    self._now(),
                )
        except Exception:
            pass

    def note_symbol_entry(self, symbol: str, as_of: Optional[datetime] = None) -> None:
        """Stamp the time of a REAL fill on ``symbol`` so the re-entry cooldown
        (REENTRY_COOLDOWN_ENABLED) can throttle same-symbol churn. Called at the
        actual open — backtest ``_execute_fill`` / live post-execute success —
        NOT at evaluation, because ``evaluate()`` runs twice per trade (scan +
        confirm-recheck) and stamping there would self-trip the cooldown. Uses
        the same simulated/live clock as the loss cooldown (pass the bar time as
        ``as_of`` under replay). No-op when the flag is off, so the ledger stays
        empty and behaviour is byte-identical. Fail-safe: never raises."""
        if getattr(CONFIG.risk, "reentry_cooldown_enabled", False) is not True:
            return
        try:
            ts = as_of.timestamp() if as_of is not None else self._now()
            with self._lock:
                self._last_entry_by_symbol[str(symbol)] = float(ts)
        except Exception:
            pass

    def clear_pending_intent(self, idea_id: str) -> None:
        """Drop a pending intent once its entry has filled or been cancelled.
        Idempotent; safe even when the flag is off or the id is absent."""
        try:
            with self._lock:
                self._pending_intents.pop(idea_id, None)
        except Exception:
            pass

    def _prune_expired_intents(self, now: float) -> None:
        """Remove intents older than the safety TTL so a leaked intent (a missed
        clear) can't latch the cap. Caller holds self._lock."""
        try:
            ttl = float(getattr(CONFIG.risk, "correlation_intent_ttl_sec", 7200.0) or 0.0)
        except (TypeError, ValueError):
            return  # non-numeric (e.g. mocked) config → skip pruning, keep intents
        if ttl <= 0 or not self._pending_intents:
            return
        stale = [k for k, (_g, _d, ts) in self._pending_intents.items()
                 if now - ts > ttl]
        for k in stale:
            self._pending_intents.pop(k, None)

    def _pending_intent_group_count(self, group: str, exclude_id: str) -> int:
        """Live pending intents in ``group`` (excluding the idea being evaluated).
        Prunes expired intents first. Caller holds self._lock."""
        self._prune_expired_intents(self._now())
        return sum(1 for iid, (g, _d, _ts) in self._pending_intents.items()
                   if g == group and iid != exclude_id)

    @staticmethod
    def _live_book_verdict(failure: Optional[str], ok_line: str,
                           passed: list[str], failed: list[str]) -> None:
        """Route a gate's reading of the LIVE book.

        Enforced (LIVE_BOOK_RISK_GATES_ENABLED, the default): a failure
        refuses. Not enforced: the same reading is reported as what it would
        have refused, so a check line never says a book it did not enforce
        was within its caps.
        """
        if failure is None:
            passed.append(ok_line)
        elif CONFIG.risk.live_book_risk_gates_enabled:
            failed.append(failure)
        else:
            passed.append(f"{failure} ({_NOT_ENFORCED})")

    @staticmethod
    def _same_symbol_rows(rows: Optional[Sequence[HeldRow]],
                          asset: str) -> Optional[list[HeldRow]]:
        """The rows on ``asset``, matched the way the executor's duplicate
        guard matches a symbol (`normalize_symbol`), because a live row is
        spelled as the venue spells it and an idea as the scanner does."""
        if rows is None:
            return None
        from bot.core.live_executor import normalize_symbol
        key = normalize_symbol(asset)
        return [r for r in rows if normalize_symbol(r.symbol) == key]

    @staticmethod
    def _live_exposure_reading(name: str, rows: Optional[Sequence[HeldRow]],
                               new_margin: float, equity: float,
                               cap_pct: float) -> tuple[Optional[str], str]:
        """(failure, ok line) for an exposure cap over live rows.

        The figure is COMMITTED MARGIN, the unit this cap's own F-3 note
        settles on; a live row carries no mark, so unlike the paper reading
        it holds no unrealized P&L, and the line says margin. A row whose
        margin the venue never stated makes the sum a FLOOR, and a cap is
        not checked over a floor: it refuses by name, which is what the
        executor's own total cap already does with the same row.
        """
        if rows is None:
            return f"{name}: not measured - the live book was not read", ""
        # `equity` is positive here: a live evaluation refuses a non-positive
        # or unread equity (LIVE_EQUITY) before any gate runs.
        held = margin_read(rows)
        pct = (held.total + new_margin) / equity * 100
        if pct > cap_pct:
            floor = ("" if held.complete else
                     f", a floor: margin read on {held.scored} of {held.counted} held")
            return (f"{name}: {pct:.1f}% > {cap_pct}% of equity in committed "
                    f"margin on the live book{floor}"), ""
        if not held.complete:
            return (f"{name}: margin unread on {held.counted - held.scored} of "
                    f"{held.counted} held position(s), so the {cap_pct}% cap "
                    f"cannot be checked"), ""
        return None, (f"{name}: {pct:.1f}% OK (committed margin on the live "
                      f"book, {held.counted} held)")

    def _held_pairs(self, rows: Optional[Sequence[HeldRow]] = None) -> list[tuple[str, str]]:
        """(symbol, side) for every position on the book a trade joins: the
        live rows when a caller handed them in, else this engine's paper
        tracker. One walk, so the count caps and correlation sizing cannot
        read two different books for one idea."""
        if rows is not None:
            return [(r.symbol, r.direction) for r in rows]
        return [(pos.asset, direction_word(pos.direction))
                for pos in self._portfolio.open_positions]

    def _check_correlation(self, idea: TradeIdea,
                           rows: Optional[Sequence[HeldRow]] = None) -> Optional[str]:
        """Prevent concentrated bets in the same correlation group.

        ``rows`` is the live book (see ``_evaluate_locked``). The count caps
        read it; the rolling-correlation check below does not run on it,
        because it reads the tick price series and the benchmark this cap was
        measured on never had one, so enforcing it live is unmeasured.
        """
        new_group = self._correlation_group(idea.asset)
        held = self._held_pairs(rows)
        open_groups: list[str] = [self._correlation_group(asset) for asset, _side in held]

        group_count = open_groups.count(new_group)
        # Round 7 Phase 1: make the cap FORWARD-LOOKING. Also count approved-but-
        # not-yet-filled intents in this group so a correlated same-bar cluster
        # can't all pass while each sees zero OPEN group members (the cluster fills
        # next bar and blows past max_correlation_per_group). Gated OFF by default.
        # Short-circuit on an empty/absent ledger so this is a strict no-op (and
        # never touches _now/_pending_intents) unless intents are actually live.
        # Fail-safe: any error leaves the open-only count untouched.
        try:
            if (CONFIG.risk.correlation_forward_intents_enabled
                    and getattr(self, "_pending_intents", None)):
                group_count += self._pending_intent_group_count(new_group, exclude_id=idea.id)
        except Exception:
            pass
        # The shared unmapped-alt bucket gets its own, more generous cap (its
        # members aren't all mutually correlated); mapped groups keep the
        # tighter per-group cap.
        if new_group == _UNMAPPED_GROUP:
            max_per_group = CONFIG.risk.max_unmapped_correlated
            where = f"unmapped-alt bucket '{_UNMAPPED_GROUP}'"
        else:
            max_per_group = CONFIG.risk.max_correlation_per_group
            where = f"group '{new_group}'"
        if group_count >= max_per_group:
            return (
                f"CORRELATION: already {group_count} positions in {where} "
                f"(max {max_per_group})"
            )

        # Round 7 (revised Phase 2): global correlated-exposure cap. Per-group
        # caps don't bound TOTAL exposure (each group has its own budget), so a
        # market-wide move can still stack many same-direction correlated bets —
        # the tail the pooled-bucket bug was accidentally bounding. Cap concurrent
        # SAME-DIRECTION positions across ALL correlated groups (open + pending
        # intents). Gated: only when the perp mapping is enabled AND the cap is
        # >0. Fail-safe: any error skips the cap (no spurious reject).
        try:
            cap_total = int(getattr(CONFIG.risk, "max_correlated_same_dir_positions", 0) or 0)
            # `is True` (not truthiness) so a wholesale-mocked CONFIG — whose
            # attrs are truthy Mocks — can't spuriously activate this gate.
            if CONFIG.risk.correlation_perp_group_mapping_enabled is True and cap_total > 0:
                new_dir = direction_word(idea.direction)
                same_dir = sum(1 for _asset, side in held if side == new_dir)
                if CONFIG.risk.correlation_forward_intents_enabled and getattr(self, "_pending_intents", None):
                    same_dir += sum(
                        1 for iid, (_g, d, _ts) in self._pending_intents.items()
                        if d == new_dir and iid != idea.id)
                if same_dir >= cap_total:
                    return (
                        f"CORRELATION_TOTAL: {same_dir} concurrent {new_dir} "
                        f"correlated positions (max {cap_total})"
                    )
        except Exception:
            pass

        # V2: Rolling return correlation check
        # If we have price history, compute actual pairwise correlation
        # with existing open positions
        if rows is not None:
            return None
        try:
            if hasattr(self, '_price_history') and idea.asset in self._price_history:
                for tid, pos in self._portfolio._positions.items():
                    if pos.asset == idea.asset:
                        continue
                    if pos.asset in self._price_history:
                        # #49: _price_history now holds (ts, price); strip to prices
                        # for this positional correlation gate (unchanged behaviour).
                        # Tolerant of legacy bare-float points too.
                        prices_new = [(pt[1] if isinstance(pt, (tuple, list)) else pt)
                                      for pt in self._price_history[idea.asset]]
                        prices_existing = [(pt[1] if isinstance(pt, (tuple, list)) else pt)
                                           for pt in self._price_history[pos.asset]]
                        min_len = min(len(prices_new), len(prices_existing), 30)
                        if min_len >= 10:
                            import numpy as np
                            r1 = np.diff(prices_new[-min_len:]) / prices_new[-min_len:-1]
                            r2 = np.diff(prices_existing[-min_len:]) / prices_existing[-min_len:-1]
                            corr = float(np.corrcoef(r1, r2)[0, 1])
                            if abs(corr) > CONFIG.risk.max_correlation:
                                # Same direction + high correlation = reject
                                if (idea.direction.value == pos.direction.value and corr > CONFIG.risk.max_correlation):
                                    return f"CORRELATION_V2: {idea.asset} corr={corr:.2f} with {pos.asset} (>{CONFIG.risk.max_correlation})"
        except Exception as _corr_exc:
            # Pre-existing latent bug: `logger` is undefined in this module
            # (only `risk_log`/`audit` are imported), so this fail-open path
            # actually raised NameError → caught upstream as a CORRELATION
            # evaluation error → reject. Use risk_log so v2 correlation truly
            # fails open as intended.
            risk_log.warning("Correlation v2 check failed (fail-open): %s", _corr_exc)

        return None

    def _live_hardening(self) -> bool:
        """True when the stricter live risk posture is active — i.e. the operator
        opted in (live_risk_hardening_enabled) AND we are running live. In paper
        / backtest it is always False, so paper behaviour is never affected.
        Fail-safe: any error returns False (no hardening) rather than raising."""
        try:
            return bool(CONFIG.risk.live_risk_hardening_enabled) and CONFIG.is_live()
        except Exception:
            return False

    def _effective_max_drawdown_pct(self) -> float:
        """The max-drawdown limit in force: the tighter live cap when live
        hardening is active, otherwise the standard paper limit.

        On live, an admin may temporarily override the live cap at runtime
        (RUNTIME.live_drawdown_override_pct) — e.g. to keep testing live after
        the account has drawn down past the default. The override is bounded in
        its setter (never disables the breaker) and only ever consulted on live.
        Paper/backtest are unaffected. Fail-safe: any error falls back to the
        configured live cap."""
        if self._live_hardening():
            try:
                from bot.config import RUNTIME
                override = RUNTIME.live_drawdown_override_pct
                if override is not None:
                    return float(override)
            except Exception:
                pass
            return CONFIG.risk.live_max_drawdown_pct
        return CONFIG.risk.max_drawdown_pct

    def _correlation_size_factor(self, idea: TradeIdea,
                                 rows: Optional[Sequence[HeldRow]] = None) -> float:
        """Graduated size reduction for correlated, same-direction stacking.

        Returns a multiplier in ``[correlation_sizing_floor, 1.0]``. The new
        trade's size is reduced by ``correlation_sizing_step`` for EACH
        already-open position that shares the same correlation group AND trade
        direction. Rationale: the count-cap in ``_check_correlation`` either
        rejects or fully admits a trade, but the marginal portfolio risk of
        piling a second/third *correlated, same-side* bet on top of existing ones
        is larger than the first — so those are sized down rather than admitted at
        full size. The shared unmapped-alt bucket is excluded (its members are not
        all mutually correlated, so co-membership isn't a concentrated bet).
        Floored so size is never cut below the configured fraction. Fail-open: any
        error returns 1.0 (no reduction) so this can never block a trade.
        """
        try:
            new_group = self._correlation_group(idea.asset)
            if new_group == _UNMAPPED_GROUP:
                return 1.0
            new_dir = direction_word(idea.direction)
            same = sum(1 for asset, side in self._held_pairs(rows)
                       if self._correlation_group(asset) == new_group
                       and side == new_dir)
            if same <= 0:
                return 1.0
            step = CONFIG.risk.correlation_sizing_step
            floor = CONFIG.risk.correlation_sizing_floor
            return max(floor, 1.0 - step * same)
        except Exception as exc:
            risk_log.warning("Correlation sizing failed (fail-open): %s", exc)
            return 1.0

    # -- Persistence (F-01) --

    def _restore_live_daily(self, data: dict) -> None:
        """Restore the live daily-loss accumulator, but ONLY for today.

        Three-way, because two of the outcomes are silent:
          * stored day == today  -> restore; the redeploy keeps the day's loss
          * stored day is other  -> start flat; carrying it forward would trip
            the breaker on a day that has lost nothing
          * unreadable           -> start flat, which is the same as the
            behaviour before this existed

        A non-numeric total is treated as unreadable rather than coerced:
        float("lots") raising inside _load_state would be caught by the
        fail-closed handler and assume a TRIPPED breaker, which is a large
        consequence for a corrupt field.
        """
        try:
            day = data.get("live_daily_day")
            if not isinstance(day, str) or not day:
                return
            today = self._utc_day()
            if day != today:
                return
            pnl = data.get("live_daily_pnl")
            if not isinstance(pnl, (int, float)) or isinstance(pnl, bool):
                return
            self._live_daily_pnl = float(pnl)
            self._live_daily_day = day
        except Exception:
            return

    def _restore_governor_clear(self, data: dict) -> None:
        """Restore when the operator last cleared a governor PAUSE.

        Anything but a finite time no later than now is ignored, and ignoring
        it means NO clear: the governor then scores its whole window, which is
        the tighter reading. A time in the future would read every close up
        to it as before the clear and keep the governor in warm-up (full size)
        until then, so a tampered or clock-skewed value is refused rather than
        honoured. It is not one of `_STATE_FIELDS`: an unreadable value there
        fails the whole state closed (breaker tripped), which is a large
        consequence for a field whose safe reading is simply "never cleared".
        """
        try:
            val = data.get("governor_cleared_at")
            if (not isinstance(val, (int, float)) or isinstance(val, bool)
                    or not math.isfinite(val) or val > self._now()):
                return
            self._governor_cleared_at = float(val)
        except Exception:
            return

    def _restore_unpriced_close(self, data: dict) -> None:
        """Restore when this account last closed a position nobody could
        price, so a restart inside the post-loss wait does not lift it.

        Not one of `_STATE_FIELDS`, for the reason `_restore_governor_clear`
        gives: an unreadable value there fails the whole state closed (the
        breaker tripped) over a field whose worst case is one 120s wait. So a
        value that is not a finite number is ignored (no stamp: no wait), and
        a time in the future is read as now: a future stamp would refuse the
        account's entries for as long as the skew, and now is the latest time
        a close before this restart can have happened, so the account waits
        one full period and no longer.
        """
        try:
            val = data.get("last_unpriced_close_time")
            if (not isinstance(val, (int, float)) or isinstance(val, bool)
                    or not math.isfinite(val)):
                return
            self._last_unpriced_close_time = min(float(val), self._now())
        except Exception:
            return

    def _restore_trip_time(self, data: dict) -> None:
        """Restore WHEN the breaker tripped, so a restart does not re-date it.

        Not one of `_STATE_FIELDS`, for the reason `_restore_governor_clear`
        gives: an unreadable value there fails the whole state closed over a
        field whose safe reading is "the time is not on record". A value that
        is not a finite non-negative number, or one in the future, is ignored
        and the card says so; a state written by a build before this field
        reads the same way.
        """
        try:
            val = data.get("circuit_trip_at")
            if (not isinstance(val, (int, float)) or isinstance(val, bool)
                    or not math.isfinite(val) or val < 0 or val > self._now()):
                return
            self._circuit_trip_at = float(val)
        except Exception:
            return

    def _load_state(self) -> None:
        """Restore safety state from disk.
        Fix 3 (fail-closed persistence):
          - Missing file → fresh start (no prior state to honor).
          - Empty file → fresh start (equivalent to missing).
          - Corrupt file (non-empty but invalid JSON) → assume breaker TRIPPED (fail-closed).
        """
        try:
            if not os.path.exists(self._state_file):
                return
            with open(self._state_file) as f:
                raw = f.read()
            if not raw.strip():
                # Empty file = no prior state (same as missing)
                return
            data = json.loads(raw)
            state = self._read_state_dict(data)
            if state is None:
                # Valid JSON that is not a risk state — a list, a string, an
                # object with no `circuit_open`, or a field of the wrong type.
                # `_read_state_dict` says why; this is the same CORRUPT case
                # the docstring above names, reached without an exception.
                raise ValueError("state file is not a readable risk state")
            self._apply_state_dict(state)
            self._restore_dd_override(data)
            self._restore_live_daily(data)
            self._restore_live_peak(data)
            self._restore_governor_clear(data)
            self._restore_unpriced_close(data)
            self._restore_trip_time(data)
            if self._circuit_open:
                audit(risk_log, "Circuit breaker state restored from disk: ACTIVE",
                      action="state_restore", result="LOADED")
        except (json.JSONDecodeError, ValueError, KeyError):
            # Corrupt file (non-empty but invalid) → fail-closed: assume breaker was tripped
            self._fail_closed_restore("Corrupt state file", "CORRUPT_FAIL_CLOSED")
        except Exception:
            # Other I/O errors (permissions, etc.) → also fail-closed
            self._fail_closed_restore("State file unreadable", "IO_FAIL_CLOSED")

    def _fail_closed_restore(self, what: str, result: str,
                            rescue: bool = True) -> None:
        """Open the breaker because the risk state could not be read.

        Halting is right — an unknown risk state is not a safe one. Two things
        about HOW it halted were not.

        THE HALT WAS ANONYMOUS. The breaker opened with `_circuit_trip_cause`
        and `_circuit_trip_day` left at "". `trading_blocked_by` returns
        `self._circuit_trip_cause or "circuit"`, so every operator surface
        said the bare word "circuit" — an operator restarting into a halt had
        no way to tell "you lost 5% today" from "the disk hiccuped". It also
        meant no auto-reset predicate could ever match: `daily_loss` and
        `streak` both compare against a cause that was never recorded, so a
        transient EINTR at startup latched trading off until a human noticed.

        That last part does NOT change here. An infrastructure halt stays
        manual-reset: `state_unreadable` matches no auto-reset branch either,
        and deliberately so — the streak and drawdown history this file held
        is exactly what was just lost, so there is nothing left to judge a
        safe resume against. What changes is that the halt is now dated and
        says why.

        THE EVIDENCE WAS DESTROYED. `_save_state` overwrites unconditionally,
        so the next state change replaced the unreadable file — taking the
        consecutive-loss count, the live equity peak and the trip history with
        it. Same shape as the credential store (#1048): an unreadable file is
        not an empty one, and the difference is everything in it.

        The remedy differs, though, and the difference matters. The credential
        store REFUSES to save while the load failed. This one must not: the
        open breaker itself has to reach disk, or the next restart resumes
        trading. So the damaged file is moved aside first and the save is then
        allowed to proceed into a clean path.
        """
        self._circuit_open = True
        self._circuit_breaker_trips += 1
        self._circuit_trip_cause = "state_unreadable"
        self._circuit_trip_day = self._utc_day()
        self._circuit_trip_at = self._now()
        if rescue:
            kept = ""
            try:
                damaged = self._state_file + ".corrupt"
                if os.path.exists(self._state_file) and not os.path.exists(damaged):
                    # Only the FIRST rescue is kept: a second failure overwriting
                    # it would lose the good copy on the second restart.
                    os.replace(self._state_file, damaged)
                    kept = f" Original preserved at {os.path.basename(damaged)}."
            except OSError:
                kept = " Could not preserve the original."
        else:
            # The COMBINED loader's caller owns the damaged file and this engine
            # does not know its path, so there is nothing here to move aside.
            # Rescuing `self._state_file` instead would preserve a file that
            # read perfectly well and label it as the evidence.
            kept = (" The unreadable block is in the engine's combined state "
                    "file; this engine's own state file was not touched.")
        audit(risk_log,
              f"{what} — assuming circuit breaker ACTIVE (fail-closed). "
              f"Trading is halted and stays halted until /reset: the loss "
              f"streak and drawdown peak this file held are gone, so there is "
              f"nothing to judge a safe resume against.{kept}",
              action="state_restore", result=result,
              data={"cause": self._circuit_trip_cause,
                    "day": self._circuit_trip_day})

    def _save_state(self) -> Optional[bool]:
        """Persist safety-critical state to disk. Called on every state change.
        C2-34: delegates to combined saver when wired, for atomic consistency.

        Returns True when a write landed, False when every write failed, and
        None for a reader, which writes nothing. Most callers ignore it; the
        settings registry reports it, because "saved" over a write that
        failed is the one false answer a settings page can give."""
        if self._reader:
            return None     # `make_reader`: the bot is the only writer
        if self._combined_saver is not None:
            try:
                self._combined_saver()
                return True
            except Exception as exc:
                audit(risk_log, f"Combined save failed, falling back to individual: {exc}",
                      action="save_state", result="FALLBACK")
                return self._save_state_individual()
        return self._save_state_individual()

    def _save_state_individual(self) -> bool:
        """Write risk state to its own file (legacy path or fallback)."""
        try:
            data = self._export_state_dict()
            atomic_write_json(self._state_file, data, indent=None)
            # Persist the rename itself (not just the tmp contents) so the
            # circuit-breaker state survives a crash/power loss. Best-effort.
            fsync_dir(self._state_file)
            return True
        except Exception as exc:
            # Log save failure -- circuit breaker state is safety-critical
            audit(risk_log, f"Failed to persist risk state: {exc}",
                  action="save_state", result="ERROR")
            return False

    def _export_state_dict(self) -> dict:
        """C2-34: Extract risk state as a dict without writing to disk."""
        # Persist the admin live-drawdown override so it survives restarts —
        # an operator who loosened the cap via /drawdownlimit to keep testing
        # live should not have it silently snap back to the default the next
        # time the bot is redeployed. Best-effort; None when unset.
        _dd_override = None
        try:
            from bot.config import RUNTIME
            _dd_override = RUNTIME.live_drawdown_override_pct
        except Exception:
            pass
        return {
            "circuit_open": self._circuit_open,
            "consecutive_losses": self._consecutive_losses,
            "last_loss_time": self._last_loss_time,
            "circuit_breaker_trips": self._circuit_breaker_trips,
            "circuit_trip_cause": self._circuit_trip_cause,
            "circuit_trip_day": self._circuit_trip_day,
            "circuit_trip_at": self._circuit_trip_at,
            "live_drawdown_override_pct": _dd_override,
            # Always WRITTEN (it is just a number); only RESTORED behind
            # CONFIG.risk.persist_live_drawdown_peak. Writing unconditionally
            # means flipping the flag on starts protecting from the next
            # restart without a "first restart writes, second restores" lag.
            "live_equity_peak": (float(self._live_equity_peak)
                                 if self._live_equity_peak > 0 else None),
            # Whose peak that is, and the peaks of the accounts not being read
            # (`_select_live_account`). Written and restored with it, behind
            # the same flag: a peak restored without its account is compared
            # to whichever account is read first.
            "live_peak_account": self._live_peak_account or None,
            "live_equity_peaks": dict(self._live_equity_peaks),
            # The day's realized LIVE loss, and the UTC day it belongs to. The
            # day is written alongside deliberately: restoring the number
            # without it would carry yesterday's loss into today and trip the
            # breaker on a day that has lost nothing — the opposite error, and
            # just as wrong.
            "live_daily_pnl": float(self._live_daily_pnl),
            "live_daily_day": self._live_daily_day,
            # A manual clear of a governor PAUSE (`clear_governor_pause`): the
            # closes before it no longer count toward the governor, and a
            # restart must not bring the pause back from them.
            "governor_cleared_at": self._governor_cleared_at,
            # A close nobody could price starts the post-loss wait
            # (`note_unpriced_close`), and it is a stamp of its own beside
            # `last_loss_time` because an unpriced close is not a loss.
            "last_unpriced_close_time": self._last_unpriced_close_time,
            "saved_at": datetime.now(UTC).isoformat(),
        }

    @staticmethod
    def _restore_dd_override(data: dict) -> None:
        """Reapply a persisted admin live-drawdown override to RUNTIME on load.
        The setter re-clamps into the safe band, so a tampered/out-of-range
        value can never disable the breaker. Best-effort."""
        try:
            from bot.config import RUNTIME
            val = data.get("live_drawdown_override_pct")
            RUNTIME.live_drawdown_override_pct = val  # setter handles None + clamp
        except Exception:
            pass

    def _load_from_state_dict(self, data: Any) -> None:
        """C2-34: restore risk state from the combined file's ``risk`` block.

        Its docstring used to say "uses fail-closed semantics matching
        `_load_state`" over a body with no `try` and six bare
        ``.get(key, <the safe value>)`` calls, and every one of those defaults
        is the reassuring answer: breaker CLOSED, streak 0, cause erased.
        Driven against an engine `__init__` had just restored as HALTED, a
        ``risk`` block that is present and carries none of those keys took it
        from `open=True streak=4 cause='daily_loss' trips=2` to
        `open=False streak=0 cause='' trips=0` — silently, with no exception,
        no log and no audit. `_load_state`'s three documented outcomes are
        missing file, empty file and CORRUPT FILE → assume the breaker tripped;
        this had one outcome and it was the third one's opposite.

        THE SIBLING IN THE SAME FAMILY ALREADY REFUSES.
        `PortfolioTracker._load_from_state_dict` opens
        ``if "balance" not in data: raise ValueError(...)`` and validates every
        trailing-state row. One file's worth of the same idea, two methods of
        the same name, and the one guarding the HALT is the one that checked
        nothing.

        So the block is READ first (`_read_state_dict`) and applied only if it
        is a risk state; anything else is an unreadable one, and the answer to
        an unreadable risk state is the one `_fail_closed_restore` already
        gives. It rescues no file here — the damaged one is the COMBINED file,
        which belongs to the engine that called this, not to `self._state_file`,
        and moving the wrong file aside would mislabel the evidence.
        """
        state = self._read_state_dict(data)
        if state is None:
            self._fail_closed_restore(
                "Combined state's risk block is not a readable risk state",
                "COMBINED_BLOCK_FAIL_CLOSED", rescue=False)
            return
        was_open = self._circuit_open
        self._apply_state_dict(state)
        self._restore_dd_override(data)
        # The THIRD restore helper, which this path did not call for the life
        # of the combined file. `_export_state_dict` writes `live_daily_pnl`
        # and `live_daily_day` with three paragraphs about why the day travels
        # with the number; `_load_state` reads them back; this did not — so on
        # the one path production takes the day's realized LIVE loss was
        # written to disk on every close and read by nobody on restart. That is
        # the incident `__init__` describes above the field in as many words
        # ("lose 4.5% against a 5% cap, redeploy, lose 4.5% again ... and this
        # deployment redeploys often"), still live, one loader over — and the
        # comment two fields down claiming they "are RESTORED from disk now"
        # was true of `_load_state` alone.
        self._restore_live_daily(data)
        self._restore_live_peak(data)
        self._restore_governor_clear(data)
        self._restore_unpriced_close(data)
        self._restore_trip_time(data)
        if self._circuit_open:
            audit(risk_log, "Circuit breaker state restored from combined state: ACTIVE",
                  action="state_restore", result="LOADED")
        elif was_open:
            # The erasure is the event nobody could see. `__init__` restores
            # from the individual file first and the combined block then wins,
            # so a halt going away here is a real state change on the safety
            # control, and it was the one outcome with no line of its own.
            audit(risk_log,
                  "Circuit breaker was OPEN after the individual-file restore "
                  "and the combined state says CLOSED — the combined file is "
                  "the newer record, so trading resumes.",
                  action="state_restore", result="CLEARED_BY_COMBINED")

    # The six fields both loaders restore, and the one place that decides what
    # each of them may be. They used to be six byte-identical `.get` lines in
    # each of `_load_state` and `_load_from_state_dict` — a second copy that
    # agreed on every fixture and diverged on the first edit to either, which
    # is exactly what happened to the three restore helpers beside them.
    _STATE_FIELDS: tuple[tuple[str, type | tuple[type, ...], Any], ...] = (
        ("circuit_open", bool, False),
        ("consecutive_losses", int, 0),
        ("last_loss_time", (int, float), None),
        ("circuit_breaker_trips", int, 0),
        ("circuit_trip_cause", str, ""),
        ("circuit_trip_day", str, ""),
    )

    @classmethod
    def _read_state_dict(cls, data: Any) -> Optional[dict]:
        """The six restorable fields, or ``None`` for a block that is not a
        risk state — which is a MEASUREMENT and not a value.

        Three ways a block fails to be one, and the caller fails closed on all
        three because an unknown risk state is not a safe one:

        * it is not a mapping at all (a list, a string, ``null``);
        * it does not carry ``circuit_open`` — the field that says whether
          trading is halted. `PortfolioTracker._load_from_state_dict` demands
          ``balance`` for the identical reason; a block without this one is
          not a risk state, it is some other object;
        * a field it DOES carry is not of that field's type. ``bool("false")``
          is True and ``bool(None)`` is False, so a feed that spells its
          booleans as strings would hand the breaker its state by spelling —
          the trap `yield_plan._flag` was written for one directory over. A
          value of the wrong type is not a weaker reading of the field, it is
          no reading of it.

        ``bool`` is checked BEFORE ``int``, because ``isinstance(True, int)``
        is True in Python and a ``circuit_breaker_trips`` of ``True`` is not a
        count of one.
        """
        if not isinstance(data, dict):
            return None
        if "circuit_open" not in data:
            return None
        out: dict = {}
        for key, typ, default in cls._STATE_FIELDS:
            if key not in data:
                out[key] = default
                continue
            val = data[key]
            if val is None and default is None:
                # `last_loss_time` is `Optional[float]` and None is its
                # ORDINARY value — an engine that has not had a loss writes
                # one on every save. Refusing it read every honest block as
                # unreadable and halted the engine on every restart, which
                # the real-boot drive caught and no reading of this function
                # would have. None is a reading only where the field's own
                # default says the absence is one.
                out[key] = None
                continue
            if isinstance(val, bool) is not (typ is bool):
                # A bool where a number/string is wanted, or anything else
                # where a bool is wanted. Both are the spelling trap above.
                return None
            if not isinstance(val, typ):
                return None
            out[key] = val
        return out

    def _apply_state_dict(self, state: dict) -> None:
        """Write a block that `_read_state_dict` has already accepted."""
        self._circuit_open = bool(state["circuit_open"])
        self._consecutive_losses = int(state["consecutive_losses"])
        _llt = state["last_loss_time"]
        self._last_loss_time = None if _llt is None else float(_llt)
        self._circuit_breaker_trips = int(state["circuit_breaker_trips"])
        self._circuit_trip_cause = str(state["circuit_trip_cause"])
        self._circuit_trip_day = str(state["circuit_trip_day"])

    def _restore_live_peak(self, data: dict) -> None:
        """Restore the live drawdown high-water mark, IF the operator opted in.

        Default OFF preserves the historical behaviour: a restart re-seeds
        the peak at current equity. That behaviour is also a hole — a 6%
        loss, a restart, and another 6% loss never trips the 7% breaker,
        because the protection's memory dies with the process. The flag
        closes it, and the cost it buys (a transfer followed by a restart
        now trips the breaker instead of silently resetting) already has a
        named remedy: the trip card's transfer hint plus /resume.

        Restores only a sane positive float; anything else is ignored — a
        tampered peak of 10^12 would pin drawdown at ~100% forever, and the
        fail-closed answer to garbage here is "no peak, re-seed live",
        because the breaker still gates on fresh live readings either way.
        """
        try:
            if not CONFIG.risk.persist_live_drawdown_peak:
                return
            val = data.get("live_equity_peak")
            if _sane_peak(val):
                self._live_equity_peak = float(val)
                audit(risk_log,
                      "Live drawdown peak restored across restart",
                      action="state_restore", result="PEAK_RESTORED",
                      data={"peak": float(val)})
            # Whose peak it is, and the others. A value that is not an
            # account name, or a peak that is not sane, is dropped on its own:
            # an unreadable account is "not attributed yet", which the first
            # named account adopts, and never a reason to fail the restore.
            acct = data.get("live_peak_account")
            if _is_account_key(acct):
                self._live_peak_account = acct
            # A value that is not a map raises on `.items()`, and the
            # `except` below restores nothing from it.
            self._live_equity_peaks = {
                a: float(v) for a, v in data.get("live_equity_peaks", {}).items()
                if _is_account_key(a) and a != self._live_peak_account
                and _sane_peak(v)}
        except Exception:
            pass

    @staticmethod
    def _soft_loss_streak_limit(hard_limit) -> int:
        """Soft loss-streak warning threshold (risk check #9): fires ~2 losses
        before the hard circuit-breaker limit, but ALWAYS strictly below it.

        The old `max(2, hard - 2)` equalled or EXCEEDED the hard limit when it
        was configured <= 2 (e.g. hard=1 → soft=2 > hard; hard=2 → soft=2 = hard),
        so the soft warning could never fire before the breaker (or fired at the
        same count). For hard <= 1 the breaker dominates, so the soft limit just
        equals it. Default config (hard=5 → soft=3) is unchanged."""
        hard = max(1, int(hard_limit))
        if hard < 2:
            return hard
        return min(max(2, hard - 2), hard - 1)

    @staticmethod
    def _position_within_cap(position_usd: float, sizing_equity: float,
                             max_position_pct: float) -> tuple[bool, float]:
        """Check #2 invariant: is the committed margin within the per-trade cap
        (max_position_pct of equity)? Returns (ok, margin_pct).

        position_usd is clamped to this same cap just before check #2, so in
        normal operation this passes — but if that clamp is ever bypassed or
        miscomputed, ok=False rejects the trade (fail-closed) instead of waving
        an oversized position through. Uses a float epsilon so a value exactly
        at the cap passes. (max_position_pct is the per-TRADE cap; the per-SYMBOL
        aggregate limit is max_symbol_exposure_pct, checked separately.)"""
        if sizing_equity <= 0:
            return False, 0.0
        margin_pct = position_usd / sizing_equity * 100
        return (margin_pct < max_position_pct + 1e-9), margin_pct

    def _select_live_account(self, account: str) -> None:
        """Make ``_live_equity_peak`` the high-water mark of ``account``.

        A drawdown is one account's equity against THAT account's own peak.
        The operator's /venue switch replaces the executor under the same
        engine, and a per-user engine serves every venue its person trades,
        so an unnamed peak compared the new account's balance to the old
        account's high: driven, bitget at $1,000 then bybit at $300 read
        70% and tripped the breaker, and switching back after a real loss on
        the second account would have been measured against the wrong high
        as well. The account being left keeps its peak, and returning to it
        resumes that peak rather than re-seeding one, because a drawdown it
        carried when it was left is still its drawdown.

        Unnamed (``""``) changes nothing: the callers that do not know the
        account keep reading whichever peak is current. A peak with no owner
        yet (a fresh engine, or one restored from a build that did not
        record the account) becomes the first named account's, which is what
        every evaluation compared it to before accounts were named.
        """
        acct = str(account or "").strip().lower()
        if not acct or acct == self._live_peak_account:
            return
        if not self._live_peak_account:
            self._live_peak_account = acct
            return
        left = self._live_peak_account
        self._live_equity_peaks[left] = self._live_equity_peak
        resumed = self._live_equity_peaks.pop(acct, 0.0)
        self._live_equity_peak = resumed
        self._live_peak_account = acct
        audit(risk_log,
              f"Live drawdown now measured on {acct} "
              + (f"(its peak ${resumed:,.2f} resumed)" if resumed > 0
                 else "(no peak on record: it starts from this reading)")
              + f"; {left}'s peak is kept for when it is read again",
              action="live_peak_account", result="SWITCHED",
              data={"from": left, "to": acct,
                    "resumed_peak": resumed if resumed > 0 else None})

    def _drawdown_transfer_hint(self, live_equity, unrealized=None) -> str:
        """A suffix for the drawdown trip reason when the drop looks like a
        TRANSFER rather than trading losses — "" when losses explain it.

        The live high-water-mark arithmetic cannot tell a withdrawal from a
        loss: on 2026-07-30 the operator moved funds out and equity fell 41%
        below the peak with recorded trade PnL of roughly nothing. Only a
        restart (which re-seeds the in-memory peak) kept the breaker from
        tripping on a phantom loss — without one, the operator would be
        diagnosing a 41% drawdown that never happened.

        Deliberately a HINT on the trip message, never a suppression: the
        breaker still trips. Guessing "that was probably a transfer" to keep
        trading would gut a safety control — a bug or a compromised balance
        feed can look exactly like a withdrawal. The operator confirms it
        was theirs and /resume re-seeds the peak; that path already exists.

        Fires only when recorded trade losses explain less than half the
        drop from peak — a real losing streak carries its own PnL trail and
        must keep the plain message.
        """
        try:
            if live_equity is None or live_equity <= 0:
                return ""
            if self._live_equity_peak <= 0:
                return ""
            drop = self._live_equity_peak - float(live_equity)
            if drop <= 0:
                return ""
            recorded_loss = max(0.0, -self._live_daily_pnl)
            # The venue's own unrealized figure, when the balance document
            # carried one (`LiveExecutor.fetch_balance`'s `unrealized_pnl`).
            # With it the open book is MEASURED, not guessed at; without it
            # the three-way hint below stands, because the comparison then
            # really cannot see open positions.
            unreal_loss: Optional[float] = None
            if unrealized is not None:
                try:
                    _u = float(unrealized)
                    unreal_loss = max(0.0, -_u) if _u == _u else None
                except (TypeError, ValueError):
                    unreal_loss = None
            explained = recorded_loss + (unreal_loss or 0.0)
            if explained >= 0.5 * drop:
                if unreal_loss:
                    return (f" — equity is ${drop:,.2f} below the session peak: "
                            f"realized trade PnL ${recorded_loss:,.2f} and "
                            f"unrealized PnL ${unreal_loss:,.2f} on open "
                            f"positions account for it. Check /positions; the "
                            f"breaker holds until /resume.")
                return ""
            if unreal_loss is None:
                # THREE explanations, not two. The comparison is against
                # REALIZED PnL only — this engine has no view of open positions —
                # so an unrealized mark-to-market drawdown produces exactly the
                # same arithmetic as a withdrawal. Naming only "transfer" would
                # point a losing book at the wrong cause, and this hint exists
                # because pointing at the wrong cause is expensive.
                return (f" — equity is ${drop:,.2f} below the session peak while "
                        f"REALIZED trade PnL accounts for only "
                        f"${recorded_loss:,.2f} of it. Three things look like "
                        f"this: (1) a deposit/withdrawal — confirm it was yours "
                        f"and /resume to re-seed the peak at current equity; "
                        f"(2) OPEN positions marked to market, which this "
                        f"comparison cannot see — check /positions before "
                        f"resuming; (3) a genuinely wrong balance reading. Do "
                        f"not resume until you know which.")
            # The open book IS in this reading, so (2) is ruled out: two
            # explanations remain.
            return (f" — equity is ${drop:,.2f} below the session peak while "
                    f"realized trade PnL ${recorded_loss:,.2f} and unrealized "
                    f"PnL ${unreal_loss:,.2f} account for only "
                    f"${explained:,.2f} of it. Two things look like this: "
                    f"(1) a deposit/withdrawal — confirm it was yours and "
                    f"/resume to re-seed the peak at current equity; (2) a "
                    f"genuinely wrong balance reading. Do not resume until "
                    f"you know which.")
        except Exception:
            return ""

    def _trip_circuit_breaker(self, reason: str, cause: str = "manual") -> None:
        if not self._circuit_open:
            self._circuit_open = True
            self._circuit_breaker_trips += 1
            # Record the owning cause + UTC day so a daily-loss trip can
            # auto-reset at rollover while drawdown/streak/manual stay manual.
            # The day is the engine's own clock (`_utc_day`): the bar's day
            # under a replay, which is what the rollover compares it with. The
            # wall clock's day here never equalled a replayed bar's, so a
            # daily-loss trip in a backtest cleared at the next idea.
            self._circuit_trip_cause = cause
            self._circuit_trip_day = self._utc_day()
            self._circuit_trip_at = self._now()
            audit(risk_log, f"CIRCUIT BREAKER TRIPPED: {reason}",
                  action="circuit_breaker", result="HALTED",
                  data={"cause": cause, "day": self._circuit_trip_day})
            self._save_state()

    def emergency_halt(self, reason: str) -> None:
        """Manual emergency halt — persists via _trip_circuit_breaker so it
        survives restarts (audit finding B: /halt must persist)."""
        with self._lock:
            self._trip_circuit_breaker(reason)

    def reset_circuit_breaker(self) -> None:
        """Manual reset -- requires human intervention."""
        with self._lock:
            self._record_breaker_clear("manual")
            self._circuit_open = False
            self._consecutive_losses = 0
            self._last_loss_time = None
            self._circuit_trip_cause = ""
            self._circuit_trip_day = ""
            self._circuit_trip_at = None
            # Re-seed the live drawdown high-water mark from the NEXT live
            # evaluation's current equity. Without this a peak corrupted by a
            # transient too-high equity reading (e.g. a stale/paper-fallback
            # balance during an auth blip) kept current-drawdown pinned above the
            # cap, so the breaker re-tripped on the very next evaluate() and a
            # manual /resume never stuck — the "still halted after reset" report.
            # The ACCOUNT being read is re-seeded; another account's peak is
            # kept for when that account is read again, because nothing the
            # operator confirmed here was about it.
            self._live_equity_peak = 0.0
            self._last_live_equity = None
            # ALSO clear the DAILY-LOSS condition, for the same reason: a manual
            # reset is a deliberate operator override, but the day's realized
            # loss stays on the books, so the daily-loss check re-trips on the
            # very next evaluate() ("after breaker reset it keeps falling back").
            # Re-seed the LIVE daily-PnL accumulator to a fresh budget for the
            # current UTC day and clear the cached loss %, mirroring the peak
            # re-seed. Losses that accrue after the reset accumulate from zero and
            # will trip the breaker again — so protection is refreshed, not lost.
            self._live_daily_pnl = 0.0
            self._live_daily_day = self._utc_day()
            self._last_known_daily_loss_pct = 0.0
            # And the PERSON-level peak, for the same reason: see the method.
            self._reseed_person_peak()
            audit(risk_log, "Circuit breaker manually reset (live peak + daily-loss re-seeded)",
                  action="circuit_breaker", result="RESET")
            self._save_state()

    def clear_drawdown_trip(self) -> str:
        """Close a breaker that is open for DRAWDOWN, and only that one.

        For a PRACTICE book whose own peak was just re-baselined while flat
        (`bot/core/practice_reset.py`): the drawdown the trip measured is
        gone, so the trip is cleared and the person-level peak is forgotten
        beside it (`_reseed_person_peak`), or the tighten-only person
        drawdown would re-trip on the next evaluation off the old high.

        Returns ``"cleared"``, ``"not_tripped"`` or ``"kept:<cause>"``. It is
        narrower than `reset_circuit_breaker` on purpose, because its caller
        is the book's owner and not the operator:

        * a ``manual`` trip stays. The operator's kill switch halts every
          per-user engine, a practice one included, and a member's own reset
          must not lift it;
        * a ``streak``, a ``daily_loss`` trip and an unreadable state stay,
          with the loss streak, its cool-off and the daily-loss budget as
          they were;
        * the live peaks and the live daily accumulator are not touched.
        """
        with self._lock:
            if not self._circuit_open:
                self._reseed_person_peak()
                return "not_tripped"
            cause = self._circuit_trip_cause or "circuit"
            if cause != "drawdown":
                return f"kept:{cause}"
            self._record_breaker_clear("manual")
            self._circuit_open = False
            self._circuit_trip_cause = ""
            self._circuit_trip_day = ""
            self._circuit_trip_at = None
            self._reseed_person_peak()
            audit(risk_log,
                  "Drawdown trip cleared after the book's peak was re-baselined flat",
                  action="circuit_breaker", result="DRAWDOWN_CLEARED")
            self._save_state()
            return "cleared"

    def reset_performance_window(self) -> None:
        """Clear the live-performance governor's rolling realized-PnL window.

        The governor de-risks off recent CLOSED-trade outcomes; that window is
        deliberately lagging. After a manual intervention or a config change
        that invalidates the recent history (or in the red-team harness, to
        isolate one scenario from another's closes), an operator can wipe it so
        the governor restarts from a clean warm-up instead of penalising future
        trades for a superseded losing streak. Does not touch the circuit
        breaker or consecutive-loss counter."""
        with self._lock:
            self._realized_pnl_window.clear()
            self._realized_return_window.clear()

    def drawdown_status(self) -> dict:
        """Read-only snapshot for operator control: current drawdown %, the
        effective live/paper max-drawdown limit in force, and whether a runtime
        override is active. Best-effort; returns empty on any error."""
        try:
            state = self._portfolio.snapshot()
            from bot.config import RUNTIME
            paper_dd = float(getattr(state, "current_drawdown_pct",
                                     state.max_drawdown_pct))
            # In LIVE mode the breaker gates on the LIVE high-water mark (see
            # _evaluate_locked), not the paper snapshot. This reporter used to
            # return the paper number while its own docstring promised "the
            # drawdown the breaker actually gates on" — so an operator could
            # read ~0% from a gate that was refusing trades at 9%. Report what
            # is enforced, and label which source it came from.
            live_dd = None
            if (self._last_live_equity is not None
                    and self._last_live_equity > 0
                    and self._live_equity_peak > 0):
                live_dd = 100.0 * (self._live_equity_peak - self._last_live_equity) \
                    / self._live_equity_peak
                live_dd = max(0.0, live_dd)
            enforced = live_dd if live_dd is not None else paper_dd
            source = "live" if live_dd is not None else "paper"
            # A per-user engine gates on the PERSON's drawdown too, off one
            # peak shared by every venue they trade, tighten-only (see the
            # DRAWDOWN check). Reporting this venue's figure alone put a
            # smaller number on the card than the one the gate halts on.
            person_dd, _basis = self._person_drawdown_pct()
            if person_dd is not None and person_dd > enforced:
                enforced, source = person_dd, "person"
            return {
                # The number the breaker ACTUALLY gates on, whichever mode.
                "drawdown_pct": float(enforced),
                "drawdown_source": source,
                "paper_drawdown_pct": paper_dd,
                "live_drawdown_pct": live_dd,
                "person_drawdown_pct": person_dd,
                "live_equity_peak": (float(self._live_equity_peak)
                                     if self._live_equity_peak > 0 else None),
                # Whose peak: the account the live figure was measured on.
                "live_peak_account": self._live_peak_account or None,
                # The field that live figure was read from, or None.
                "live_equity_source": (getattr(self, "_last_live_equity_source", None)
                                       if live_dd is not None else None),
                "max_drawdown_pct": float(state.max_drawdown_pct),
                "effective_limit_pct": float(self._effective_max_drawdown_pct()),
                "config_live_limit_pct": float(CONFIG.risk.live_max_drawdown_pct),
                "override_pct": RUNTIME.live_drawdown_override_pct,
                "live_hardening": self._live_hardening(),
            }
        except Exception:
            return {}

    def slot_status(self, open_count: Optional[int] = None) -> dict:
        """The open-position SLOT reading the MAX_POSITIONS gate enforces, for
        a surface to print: ``{used, floor, note, cap, person}``.

        ``open_count`` is the caller's count of THIS book — the live venue's
        count when the caller holds one, the paper snapshot's in paper mode —
        and ``None`` when the caller could not read it. It is a parameter and
        not a read of ``self`` on purpose: the only count reachable from here
        is the PAPER book, and publishing that against the LIVE binding cap is
        the defect ``drawdown_status`` was cured of one method up ("an
        operator could read ~0% from a gate that was refusing trades at 9%"),
        one field over. An unread count stays ``None``; it is never the paper
        number.

        ``used`` is raised to the person's cross-venue total when one is read
        (TIGHTENS only, as the gate does). ``floor`` is True when the count
        may be low: the aggregator named venues it could not read, or it
        RAISED — the gate fails closed on both and cannot tell them apart; a
        card must, because a raised aggregator rendered as "single venue" is
        an exact ``2 / 5`` over half a count. ``note`` says which.

        ``cap`` is the BINDING one: in live mode the executor's own cap bounds
        the count as well as the risk engine's, so the lower of the two is
        the one that refuses — `/risk` took that min() alone while the status
        cards printed the higher one. One home for it now.

        ``{}`` on any fault, like ``drawdown_status``: the only failure signal
        this family of readers has, and a caller that needs three values
        reads the empty dict as "could not be read", never as a flat book.
        """
        try:
            used: Optional[int] = None
            if (isinstance(open_count, int) and not isinstance(open_count, bool)
                    and open_count >= 0):
                used = int(open_count)
            state, totals = self._person_totals_state()
            floor = False
            note = ""
            if state == "raised":
                floor = True
                note = "the cross-venue position total could not be read"
            elif state == "read" and totals is not None:
                # A total the aggregator did not carry is not a total of
                # zero: it leaves the caller's count as it is.
                person = getattr(totals, "open_positions", None)
                if (isinstance(person, int) and not isinstance(person, bool)
                        and (used is None or person > used)):
                    used = person
                missing = tuple(getattr(totals, "unreadable", ()) or ())
                if missing:
                    floor = True
                    note = f"could not read {', '.join(missing)}"
            cap: Optional[int] = None
            try:
                cap = int(CONFIG.risk.max_open_positions)
                if CONFIG.is_live():
                    cap = min(cap, int(CONFIG.execution.max_live_open_positions))
            except Exception:
                cap = None
            return {"used": used, "floor": floor, "note": note, "cap": cap,
                    "person": state}
        except Exception:
            return {}

    def pending_retrip_reason(self) -> Optional[str]:
        """Why the just-reset breaker would RE-TRIP on the next evaluation, or
        None if it would stay clear.

        A manual /resume clears the breaker flag, but the daily-loss and
        drawdown checks re-trip it the moment the next trade is evaluated if
        their underlying condition still holds — the operator then sees a
        'BOT RESUMED / breaker CLEAR' card immediately contradicted by a
        'Paused' status. This mirrors evaluate()'s conditions read-only so the
        resume card can warn honestly instead. Best-effort: returns None on
        any error.
        """
        try:
            state = self._portfolio.snapshot()
            base = state.equity_usd
            if base and base > 0 and state.daily_pnl < 0:
                daily_loss_pct = abs(state.daily_pnl / base * 100)
                if (daily_loss_pct >= CONFIG.risk.max_daily_loss_pct
                        and abs(state.daily_pnl) >= CONFIG.risk.daily_loss_breaker_min_usd):
                    return (f"daily loss {daily_loss_pct:.1f}% still >= "
                            f"{CONFIG.risk.max_daily_loss_pct}% limit — the breaker "
                            f"re-trips on the next trade check until equity recovers "
                            f"or the UTC day rolls over")
            _max_dd = self._effective_max_drawdown_pct()
            _cur_dd = getattr(state, "current_drawdown_pct", state.max_drawdown_pct)
            if _cur_dd >= _max_dd:
                return (f"drawdown {_cur_dd:.1f}% still >= "
                        f"{_max_dd}% limit — the breaker re-trips on the next "
                        f"trade check until equity recovers")
        except Exception:
            return None
        return None

    @staticmethod
    def _should_autoreset_daily_breaker(circuit_open: bool, cause: str, trip_day: str,
                                        today: str, enabled: bool,
                                        streak: int, max_streak: int) -> bool:
        """Whether a tripped breaker should auto-reset at day rollover.

        Applies ONLY to a daily-loss-caused trip, once the UTC day has rolled
        over past the trip day, and only when a loss-streak block is not itself
        active (so we never resume into a maxed streak). Drawdown / streak /
        manual trips never auto-reset — they require human intervention."""
        return bool(
            enabled and circuit_open and cause == "daily_loss"
            and trip_day and today and trip_day != today
            and streak < max_streak
        )
