"""
RUNECLAW Backtest Engine -- replays historical data through the full pipeline.

Same analyzer. Same risk engine. Same portfolio logic. Different data source.
No human confirmation gate (automated replay). All decisions logged.
"""

from __future__ import annotations

import os
import tempfile
import time
from typing import TYPE_CHECKING, Optional

import numpy as np

from bot.backtest.funding import combine as funding_combine
from bot.backtest.funding import funding_for_position, interval_sec_for_symbol
from bot.backtest.limit_fill import decide_resting_fill
from bot.backtest.metrics import PF_UNDEFINED
from bot.backtest.models import (
    BacktestBar,
    BacktestConfig,
    BacktestResult,
    BacktestTrade,
    EquityPoint,
)
from bot.backtest.positions import position_rr, positions
from bot.config import CONFIG
from bot.core.analyzer import Analyzer
from bot.core.leverage import apply_margin_risk_cap
from bot.core.limit_entry import resting_limit_drift
from bot.core.partial_tp import _tp1_lock, _tp2_lock
from bot.core.strategy_gate import side_rule, signal_clears_volume_min
from bot.risk.portfolio import PortfolioTracker
from bot.risk.risk_engine import RiskEngine
from bot.utils.logger import audit, system_log, trade_log
from bot.utils.models import Direction, MarketSignal, RiskVerdict, TradeIdea
from bot.utils.trailing import make_trailing_state, update_trailing_stop

if TYPE_CHECKING:
    from bot.core.limit_scanner import ScannerParams


# Risk gates whose firing depends on PRIOR-TRADE OUTCOMES (cumulative PnL, loss
# streaks, drawdown) rather than only the current bar/idea. When an A/B run's
# rejection tally diverges on these, the two runs took a different trade SET —
# so any metric change is trade-selection drift, not the parameter under test.
# Everything else (RSI, MTF_ALIGNMENT, CONFIDENCE, RISK_REWARD, VOLATILITY, …)
# is stateless w.r.t. trade history and reproduces across A/B variants.
STATEFUL_RISK_GATES = frozenset({
    "CIRCUIT_BREAKER", "LIVE_PERF_GOVERNOR", "LOSS_STREAK", "COOLDOWN",
    "DAILY_LOSS", "DRAWDOWN", "WARNING_RATE_BREAKER",
})

# A UTC day in milliseconds: `max_stops_per_day` keys its book by day number.
_DAY_MS = 86_400_000


def _gate_token(check_str: str) -> str:
    """Extract the gate name from a checks_failed entry like
    'CIRCUIT_BREAKER: system halted …' -> 'CIRCUIT_BREAKER'."""
    return (check_str.split(":", 1)[0] or "").strip()


def _env_bool(key: str, default: bool = False) -> bool:
    """Read a boolean env flag. Truthy = {1,true,yes,on} (case-insensitive)."""
    raw = os.getenv(key)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _preset_direction(raw: str) -> str:
    """``long_only`` / ``LONG`` → ``LONG``. Empty is not a side. An unknown
    spelling returns ``""`` so the gate fails closed instead of admitting both.
    The reading is ``strategy_gate.side_rule``, which the confirm gates and
    ``/run`` share."""
    return side_rule(raw) or ""


def entry_votes(idea) -> Optional[list]:
    """The idea's per-voter ``[name, vote, weight]`` rows, or None when the
    analyzer attached none. Rows that do not read as (str, number, number)
    are dropped rather than coerced to zero."""
    raw = getattr(idea, "_confluence_votes", None)
    if not raw:
        return None
    rows = []
    for item in raw:
        try:
            name, vote, weight = item
            rows.append([str(name), float(vote), float(weight)])
        except (TypeError, ValueError):
            continue
    return rows or None


class BreakerResetClock:
    """``breaker_reset_bars``: emulate an operator resetting a tripped breaker
    after N bars, so one early losing streak does not silently halt a
    months-long unattended run. A no-op at 0 (the halt-preserving default).

    One reading for both bar loops. The portfolio loop, which every
    ``--symbols`` and ``--dataset`` run takes, had no copy at all, so the
    flag was accepted there and changed nothing: a three-symbol card run with
    ``--breaker-reset-bars 24`` refused the same 86 ideas at CIRCUIT_BREAKER
    as one without it.
    """

    def __init__(self, reset_bars: int) -> None:
        self.reset_bars = int(reset_bars)
        self._tripped_at: int | None = None

    def step(self, risk: RiskEngine, i: int) -> None:
        """Call once per bar (``i`` counts bars) before the bar is processed."""
        if self.reset_bars <= 0:
            return
        if risk.circuit_breaker_active:
            if self._tripped_at is None:
                self._tripped_at = i
            elif i - self._tripped_at >= self.reset_bars:
                risk.reset_circuit_breaker()
                self._tripped_at = None
        else:
            self._tripped_at = None



def entry_skip_draw(asset: str, bar_ts: float, seed: int) -> float:
    """A uniform draw in [0, 1) that depends only on the asset, the bar and the
    seed, so a re-run skips the same entries (`BacktestConfig.entry_skip_p`)."""
    import hashlib
    digest = hashlib.blake2b(f"{asset}|{bar_ts}|{seed}".encode(), digest_size=8).digest()
    return int.from_bytes(digest, "big") / 2.0 ** 64


class BacktestEngine:
    """
    Event-driven backtesting engine.

    Replays OHLCV bars through the RUNECLAW pipeline:
      1. Build lookback window (perception)
      2. Generate MarketSignal from bar context
      3. Run Analyzer on accumulated candles (decision)
      4. Run RiskEngine on trade idea (validation)
      5. Execute in backtest portfolio (paper, with costs)
      6. Monitor SL/TP against intrabar high/low
      7. Record everything

    Key design decisions:
      - Uses the SAME Analyzer and RiskEngine as live trading
      - Adds commission and slippage modeling
      - SL/TP checked against bar high/low (not just close)
      - No human confirmation gate (would defeat replay purpose)
      - LLM disabled by default for reproducibility (rule-based fallback)
    """

    def __init__(self, config: BacktestConfig) -> None:
        self.config = config
        # BT-H1: pass the backtest's commission_pct so the charged fee matches the
        # reported fee (the knob was previously ignored — live CONFIG was used).
        self.portfolio = PortfolioTracker(
            initial_balance=config.initial_balance,
            commission_pct=config.commission_pct,
        )
        # N1 fix: isolate backtest risk state so backtests don't pollute the
        # production circuit breaker / loss streak.  Each backtest gets its own
        # throwaway state file that is cleaned up when the engine is garbage-collected.
        self._bt_state_dir = tempfile.mkdtemp(prefix="runeclaw_bt_")
        bt_state_file = os.path.join(self._bt_state_dir, "risk_state.json")
        self.risk = RiskEngine(self.portfolio, state_file=bt_state_file)
        # The ladder ledger is the bot's record. This engine is a replay: it
        # keeps the temp risk file above, and it does not rewrite the bot's
        # ledger once per idea.
        self.risk._records_ladder_ledger = False
        # C1 fix: wire trade-close callback so portfolio closes feed risk streak tracking
        self.portfolio._on_trade_close = self.risk.record_trade_result
        # Fix F: respect use_llm flag for reproducibility.
        # When use_llm=False (default), null out the LLM client so the analyzer
        # always uses the deterministic rule-based path regardless of env config.
        self.analyzer = Analyzer()
        if not config.use_llm:
            self.analyzer._llm = None
        # Deterministic parity: replay recorded LLM theses so the backtest runs
        # the SAME blended path live uses, with no network call. Takes precedence
        # over use_llm; the offline hook short-circuits the network LLM and falls
        # back to the rule engine for (symbol, time) pairs with no recording.
        # Audit fix #25: the confidence-calibration curve and setup-expectancy
        # nudge are fitted on the bot's ENTIRE closed-trade history — future
        # information relative to any replayed historical bar. Force both OFF
        # for this backtest and restore the operator's settings in cleanup().
        # The external Fear & Greed fetch is likewise forced OFF: it returns
        # TODAY'S crowd sentiment, which applied to historical bars is both
        # lookahead and a nondeterminism source (network + 1h cache warmup).
        self._saved_learning_flags = (
            CONFIG.analyzer.confidence_calibration_enabled,
            CONFIG.analyzer.setup_expectancy_enabled,
            CONFIG.analyzer.external_sentiment_enabled,
        )
        object.__setattr__(CONFIG.analyzer, "confidence_calibration_enabled", False)
        object.__setattr__(CONFIG.analyzer, "setup_expectancy_enabled", False)
        object.__setattr__(CONFIG.analyzer, "external_sentiment_enabled", False)

        if config.use_recorded_llm:
            from bot.backtest.recorded_llm import RecordedLLM
            self._recorded_llm = RecordedLLM.from_jsonl(config.recorded_llm_path)
            self.analyzer._offline_thesis_fn = self._recorded_llm.thesis_at

        # #17: replay shadow-recorded order-flow snapshots into analyze() so the
        # backtest runs the same microstructure path live does. Default OFF →
        # _recorded_order_flow stays None and analyze() gets order_flow=None,
        # byte-identical to the legacy backtest.
        self._recorded_order_flow = None
        if config.use_recorded_order_flow:
            from bot.backtest.recorded_order_flow import RecordedOrderFlow
            self._recorded_order_flow = RecordedOrderFlow.from_jsonl(
                config.recorded_order_flow_path
            )

        # Tracking
        self._trades: list[BacktestTrade] = []
        # Entry-bar volume/average, keyed by idea id, so a close can record
        # the ratio without a dollar field. Missing stays None.
        self._volume_ratio_by_idea: dict[str, float | None] = {}
        # ATR the preset exit multiples were applied with, keyed by idea id,
        # so the trail reads that ATR instead of backing it out of the stop.
        self._preset_atr_by_idea: dict[str, float] = {}
        # Bars before a walk-forward fold's own, read as history only
        # (``fold_history_bars``); empty unless the portfolio run hands some in.
        self._context_raw: list = []
        # The Limit Entry Scanner's exit numbers, set by the portfolio run that
        # places its orders. A position it opened runs its own exits
        # (`limit_scanner.step_exit`), never the house ladder, trail or time stop.
        self._scanner_exits: Optional[ScannerParams] = None
        self._equity_curve: list[EquityPoint] = []
        # Realized R:R per fill as (trade_id, R, quantity); `position_rr`
        # reads one R per position from them.
        self._rr_values: list[tuple[str, float, float]] = []
        self._signals_generated = 0
        self._ideas_generated = 0
        self._ideas_rejected_risk = 0
        self._ideas_rejected_confidence = 0
        # Preset entry-gate rejections (volume-spike / regime / RSI). 0 unless a
        # named-agent replay set one of the BacktestConfig gates.
        self._ideas_rejected_preset = 0
        # `target_r_after_gate`: targets replaced, and ideas left on their own
        # target because their stop distance could not be read.
        self._target_r_applied = 0
        self._target_r_unread = 0
        # Per-gate risk-rejection tally (gate token -> count). Makes A/B
        # path-dependence visible: a diff in the STATEFUL gates below means two
        # runs took a different trade SET (not the parameter under test).
        self._rejections_by_gate: dict[str, int] = {}

        # Open position tracking with backtest metadata
        self._open_bt_positions: dict[str, dict] = {}

        # #18: backtest partial-TP/pyramiding parity. Default OFF so the
        # default backtest output is byte-identical to the single full-exit
        # model. When enabled, open positions are managed through the SAME
        # partial-TP ladder live uses (TP1 50% @1.5R + SL→breakeven, TP2 30%
        # @2.5R + lock 1R, runner 20% ATR-trail), so backtest exit behavior
        # reflects live. Gated by its own env flag (NOT CONFIG.partial_tp.enabled,
        # which defaults TRUE for live) to keep default backtests unchanged.
        self._partial_tp_enabled = _env_bool("BACKTEST_PARTIAL_TP", False)
        # Parity fix (found by the wave-trail A/B, PR #356): LIVE runs the
        # multistage trail + structure/wave ratchets ON TOP of the ladder
        # (check_positions updates every open position's stop; the ladder is
        # an additive overlay), but the backtest's ladder branch skipped all
        # trailing — so live tightened to breakeven at 1R while replay sat on
        # the original stop until TP1 (1.5R), and NO trailing change was
        # measurable in any ladder-on backtest. When ON, the ladder stop also
        # receives the tighten-only trailing/ratchet updates each bar. OFF
        # reproduces the old (non-parity) replay exactly.
        self._ladder_trailing_enabled = _env_bool("BACKTEST_LADDER_TRAILING", True)
        # Entry-timing engine (CONFIG.execution.entry_timing_enabled, default
        # OFF): armed setups awaiting sub-degree confirmation + a rolling
        # closed-bar window (the run TF doubles as the trigger series here)
        # + audit counters for the A/B report.
        self._armed_setups: list[dict] = []
        # Initialised HERE as well as in run(). The result builder reports
        # whether an entry was still queued when the run ended, and two tests
        # construct an engine and reach that builder without calling run() —
        # so a run()-only attribute made the card's own honesty field raise.
        self._pending_entry: tuple | None = None
        # A moving-average action decided on a closed bar, waiting for the
        # next bar's open under fill_mode="next_open", as `_pending_entry`.
        self._pending_ma: tuple | None = None
        # RC-2026-018. Limit entries that have been PLACED but not yet
        # touched. Before this existed, a limit was booked at its own price on
        # the signal bar whether or not any bar traded there — see
        # `_place_entry`. Same reason as `_pending_entry` for initialising it
        # here: the result builder reads it and two tests reach that builder
        # without calling run().
        self._pending_limits: list[dict] = []
        # Reclaims a bar confirmed, booked at that bar's close after its stop
        # check (`_fill_reclaims_at_close`).
        self._close_fills: list[dict] = []
        # `--as-live` (fill_mode="live"): the entry and exit model live runs.
        # A limit idea rests from the NEXT bar and fills on a touch at its own
        # price as a maker, a market idea fills at the next open as a taker,
        # and the engine's smart exits (no progress, signal hold, volume
        # decay, VWAP band) close positions at the bar close the way
        # `_evaluate_live_smart_exits` closes them at market. The 17 Oct edge
        # audit found live and `--honest` measuring different systems.
        self._as_live = getattr(config, "fill_mode", "next_open") == "live"
        self._maker_fills = 0
        self._limits_filled = 0
        self._limits_filled_same_bar = 0
        self._limits_expired = 0
        self._limits_cancelled_drift = 0
        self._entries_skipped_random = 0
        self._et_bar_win: list[tuple[float, float, float, float]] = []
        self._et_armed = 0
        self._et_fired = 0
        self._et_disarmed_invalidated = 0
        self._et_disarmed_expired = 0
        # Backtest time-stop (mirrors the LIVE time-stop, which was previously
        # unmeasurable here). When on, an open position that has been held for
        # its per-strategy time-close horizon AND is not in profit is closed at
        # the bar close (reason TIME_STOP) — cutting stale losers that drift
        # without hitting SL. Profit-gated exactly like live (winners ride).
        # Its own env flag (NOT CONFIG.time_stop.enabled, which is TRUE for
        # live) so default backtests stay byte-identical.
        self._time_stop_enabled = _env_bool("BACKTEST_TIME_STOP", False)
        # Per-symbol loss-streak cooldown parity. Live (bot/core/engine.py's
        # close hook, SYMBOL_LOSS_STREAK_ENABLED default True) blocks a symbol
        # for a long cooldown after N consecutive losing POSITIONS on it — the
        # backtest never modeled that, so the honest benchmark kept trading
        # symbols live would have benched. Bar-time based here (live uses
        # monotonic wall-clock). Own env flag, default OFF for byte-identical
        # default backtests; --honest enables it via _apply_honest_fidelity.
        self._symbol_streak_enabled = (
            _env_bool("BACKTEST_SYMBOL_LOSS_STREAK", False)
            and CONFIG.risk.symbol_loss_streak_enabled)
        self._symbol_loss_streaks: dict[str, int] = {}
        self._symbol_cooldown_until: dict[str, object] = {}
        # Preset-revision lesson controls (BacktestConfig, all off by default):
        # what each one held back or capped, by name; the 4h trend, read once
        # per closed 4h candle; and the original-stop closes by UTC day number,
        # one book a portfolio run shares across its engines.
        self._lesson_counts: dict[str, int] = {}
        self._trend_4h_cache: dict[int, Optional[str]] = {}
        self._stop_day_book: dict[int, int] = {}
        # Last closed target-bar open time the moving-average book acted on.
        # One decision per closed bar. None until the first readable stamp.
        self._last_ma_stamp: int | None = None

    @staticmethod
    def _below_confidence_gate(confidence: float, threshold: float) -> bool:
        """True if a trade should be skipped because its confidence is below the
        per-run ``confidence_threshold``. ``threshold <= 0`` disables the gate. A
        confidence exactly AT the threshold passes (gate is strict ``<``)."""
        return threshold > 0.0 and float(confidence) < float(threshold)

    def _rejected_by_preset_gate(self, idea, signal, window) -> bool:
        """True if a named-agent preset gate rejects this entry. Every gate is
        OFF by default (None/"") so the common path returns False immediately and
        an unconfigured run is unaffected. When set, each gate mirrors the live
        ``RunStrategySkill`` preset filter of the same name so a marketplace
        agent backtests with its REAL entry semantics (see BacktestConfig):

          * ``volume_spike_min`` — require the bar's volume/rolling-avg ratio
            ``>=`` this. The 2× boolean spike flag is not a pass of a higher
            minimum (the live ``/run`` filter uses the same reading).
          * ``regime_filter`` — only enter when the analyzer's per-symbol regime
            equals this (case-insensitive), e.g. ``TREND_DOWN`` / ``TREND_UP``.
          * ``rsi_max`` — a LONG enters only when RSI(14) over the window is
            ``<=`` this (the capitulation dip). A SHORT is not a dip buy, so
            the bound does not apply to it. An unreadable side is rejected.
          * ``rsi_min`` — only enter when that RSI is ``>=`` this. A short at
            or under the dip line is the capitulation print; the stop is where
            the bounce fills.
          * ``direction`` — ``long_only`` / ``short_only``. Empty admits either
            side. An unknown spelling rejects: a rule that cannot be read does
            not mean both sides.
            Fewer than 15 bars => RSI unknown => no reject on an RSI bound.
        """
        cfg = self.config
        vmin = getattr(cfg, "volume_spike_min", None)
        regime_want = (getattr(cfg, "regime_filter", "") or "").strip().upper()
        rsi_max = getattr(cfg, "rsi_max", None)
        rsi_min = getattr(cfg, "rsi_min", None)
        direction_raw = (getattr(cfg, "direction", "") or "").strip()
        if (vmin is None and not regime_want and rsi_max is None
                and rsi_min is None and not direction_raw):
            return False  # common path: no preset gates configured

        if direction_raw:
            want = _preset_direction(direction_raw)
            if not want:
                return True
            got = (getattr(getattr(idea, "direction", None), "value", "") or "").upper()
            if got != want:
                return True

        if vmin is not None and not signal_clears_volume_min(signal, vmin):
            return True

        if regime_want:
            try:
                reg = self.analyzer._current_regimes.get(signal.symbol)
                reg_val = (getattr(reg, "value", "") or "").upper()
            except Exception:
                reg_val = ""
            if reg_val != regime_want:
                return True

        if (rsi_max is not None or rsi_min is not None) and len(window) >= 15:
            side = getattr(getattr(idea, "direction", None), "value", None)
            side = str(side).strip().upper() if side else ""
            # rsi_max is the long's capitulation ceiling. A short is not that
            # dip, so the ceiling does not apply. An unreadable side is not a long.
            apply_max = rsi_max is not None and side != "SHORT"
            if apply_max and side != "LONG":
                return True
            if apply_max or rsi_min is not None:
                try:
                    import numpy as _np

                    from bot.core.ta_utils import rsi_series
                    closes = _np.asarray([b.close for b in window], dtype=float)
                    rsi_now = float(rsi_series(closes)[-1])
                    # `apply_max` already means rsi_max is set, but mypy does not
                    # carry that across the bool. The same-expression check is
                    # the narrowing; it does not treat a missing ceiling as 0.
                    if apply_max and rsi_max is not None and rsi_now > float(rsi_max):
                        return True
                    if rsi_min is not None and rsi_now < float(rsi_min):
                        return True
                except Exception:
                    pass  # RSI unavailable -> don't reject on it

        return False

    def _remember_volume_ratio(self, idea, signal) -> None:
        """Keep the entry bar's volume/average. A missing ratio stays None."""
        raw = getattr(signal, "volume_spike_ratio", None)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            self._volume_ratio_by_idea[getattr(idea, "id", "")] = None
            return
        self._volume_ratio_by_idea[idea.id] = float(raw)

    def _history_upto(self, bar_index: int) -> list:
        """Raw rows up to and including this bar: the fold's context
        (``fold_history_bars``, never traded) followed by its own bars."""
        own = (getattr(self, "_all_raw", None) or [])[:bar_index + 1]
        context = getattr(self, "_context_raw", None) or []
        return context + own if context else own

    def _closed_groups(self, bar_index: int, tf: str, groups: int) -> list:
        """The last ``groups`` CLOSED ``tf`` candles up to this bar, resampled
        from the run's own bars; [] when ``tf`` is not coarser than them."""
        from bot.utils.candles import resample_ohlcv, timeframe_to_ms
        base_ms = timeframe_to_ms(self.config.timeframe)
        tf_ms = timeframe_to_ms(tf)
        if base_ms <= 0 or tf_ms <= base_ms or tf_ms % base_ms:
            return []
        span = (groups + 1) * (tf_ms // base_ms)
        hist = self._history_upto(bar_index)[-span:]
        closed: list = resample_ohlcv(hist, self.config.timeframe, tf)
        return closed[-groups:]

    def _scaled_mtf_context(self, hist: list) -> dict:
        """15m/1h/4h/1d context from as many base bars as 200 groups need, for
        a run finer than an hour (``mtf_scaled_history``). The run's own
        timeframe is passed as itself; a context with fewer than 30 closed
        groups is left out, as the default path leaves it out."""
        from bot.utils.candles import resample_ohlcv, timeframe_to_ms
        base_ms = timeframe_to_ms(self.config.timeframe)
        out: dict = {}
        for tf in ("15m", "1h", "4h", "1d"):
            tf_ms = timeframe_to_ms(tf)
            if tf_ms == base_ms:
                out[tf] = hist[-200:]
                continue
            if base_ms <= 0 or tf_ms < base_ms or tf_ms % base_ms:
                continue
            groups = resample_ohlcv(hist[-(201 * (tf_ms // base_ms)):], self.config.timeframe, tf)
            if len(groups) >= 30:
                out[tf] = groups[-200:]
        return out

    def _btc_daily_closes(self) -> Optional[list[tuple[int, float]]]:
        """``(close_ms, close)`` of every daily BTC bar in the frozen snapshot
        ``btc_regime_dataset``, oldest first, loaded once; None when the
        snapshot does not read or holds no BTC series."""
        cached: tuple[Optional[list[tuple[int, float]]]] | None = getattr(
            self, "_btc_daily_cache", None)
        if cached is not None:
            return cached[0]
        out: Optional[list[tuple[int, float]]] = None
        try:
            from bot.backtest.snapshot import load_dataset
            data = load_dataset(self.config.btc_regime_dataset)
            bars = next((v for k, v in data.items() if k.split("/")[0] == "BTC"), None)
            if bars:
                out = sorted((int(b.timestamp.timestamp() * 1000) + 86_400_000, float(b.close))
                             for b in bars)
        except Exception as exc:
            system_log.warning("BTC regime snapshot unread: %s", type(exc).__name__)
        # A one-tuple, so a snapshot that did not read is cached as read-once
        # and never re-tried on every bar.
        self._btc_daily_cache = (out,)
        return out

    def _btc_regime_admits(self, idea, bar_index: int) -> bool:
        """BTC's trend for ``btc_regime_days``: a LONG only above the mean of
        the last N daily closes that had closed by this bar's close, a SHORT
        only below. Any reading that cannot be made admits nothing."""
        from bot.utils.candles import timeframe_to_ms
        n = int(self.config.btc_regime_days)
        closes = self._btc_daily_closes()
        raw = getattr(self, "_all_raw", None)
        if not closes or not raw or bar_index >= len(raw):
            return False
        decided_at = int(raw[bar_index][0]) + timeframe_to_ms(self.config.timeframe)
        done = [c for t, c in closes if t <= decided_at]
        if len(done) < n:
            return False
        last, mean = float(done[-1]), float(sum(done[-n:])) / n
        if idea.direction == Direction.LONG:
            return bool(last > mean)
        return bool(last < mean)

    def _apply_timeframe_variants(self, idea, bar_index: int):
        """``setup_only``, ``daily_trend_days`` and ``swing_stop_tf``. None is a
        rejection. An unreadable reading never admits a trade: no daily trend
        is no entry, and no 4h ATR is no swing fill at the old stop."""
        cfg = self.config
        stype = (getattr(idea, "strategy_type", "") or "").strip()
        only = (getattr(cfg, "setup_only", "") or "").strip()
        if only and stype != only:
            return None
        n = int(cfg.daily_trend_days)
        if n > 0:
            days = self._closed_groups(bar_index, "1d", n)
            if len(days) < n:
                return None
            last, mean = float(days[-1][4]), sum(float(d[4]) for d in days) / n
            long = idea.direction == Direction.LONG
            if (long and not last > mean) or (not long and not last < mean):
                return None
        if int(cfg.btc_regime_days) > 0 and not self._btc_regime_admits(idea, bar_index):
            return None
        tf = (getattr(cfg, "swing_stop_tf", "") or "").strip()
        if tf and stype == "swing":
            groups = self._closed_groups(bar_index, tf, 15)
            if len(groups) < 15:
                return None
            trs = [max(g[2] - g[3], abs(g[2] - p[4]), abs(g[3] - p[4]))
                   for p, g in zip(groups[:-1], groups[1:])]
            atr = sum(trs) / len(trs)
            if not atr > 0:
                return None
            st = CONFIG.strategy_types
            entry = float(idea.entry_price)
            sign = 1.0 if idea.direction == Direction.LONG else -1.0
            try:
                idea = idea.model_copy(update={
                    "stop_loss": entry - sign * st.swing_sl_atr_mult * atr,
                    "take_profit": entry + sign * st.swing_tp_atr_mult * atr})
            except Exception:
                return None
        why = self._lesson_refusal(idea.direction == Direction.LONG, bar_index)
        if why is not None:
            self._count_lesson(why)
            return None
        return idea

    # ── preset-revision lesson controls (docs/research/prereg/preset_revision_2026-12) ──

    def _count_lesson(self, name: str) -> None:
        self._lesson_counts[name] = self._lesson_counts.get(name, 0) + 1

    def _decided_at_ms(self, bar_index: int) -> Optional[int]:
        """When this bar's entry decision is taken: at its close, its open time
        plus one bar. None when the bar is not in this run's rows."""
        from bot.utils.candles import timeframe_to_ms
        raw = getattr(self, "_all_raw", None)
        if not raw or not 0 <= bar_index < len(raw):
            return None
        try:
            return int(raw[bar_index][0]) + timeframe_to_ms(self.config.timeframe)
        except (TypeError, ValueError, IndexError):
            return None

    def _lesson_refusal(self, is_long: bool, bar_index: int) -> Optional[str]:
        """The first lesson control that refuses an entry on this side at this
        bar's close, by its count name; None when every one that is set admits
        it. Each control that is not set admits everything."""
        cfg = self.config
        n_stops = int(cfg.max_stops_per_day)
        if n_stops > 0:
            decided = self._decided_at_ms(bar_index)
            if decided is None or self._stop_day_book.get(decided // _DAY_MS, 0) >= n_stops:
                return "stops_per_day"
        if cfg.trend_4h:
            from bot.core.v21 import recipe
            if self._trend_4h_side(bar_index) != (recipe.LONG if is_long else recipe.SHORT):
                return "trend_4h"
        if int(cfg.pair_trend_days) > 0 and not self._pair_trend_admits(bar_index):
            return "pair_trend_days"
        return None

    def _trend_4h_side(self, bar_index: int) -> Optional[str]:
        """The v2.1 recipe's 4h trend for this symbol at this bar's close:
        ``recipe.LONG``, ``recipe.SHORT`` or None (unknown).

        The 4h candles are this run's own bars in the UTC-aligned buckets the
        venue serves, and the series read is the one the v2.1 feed keeps: the
        newest ``TREND_CANDLE_LIMIT - 1`` closed candles (`feed.read_series`).
        The answer is `trend_side`'s own, so too little history, a missing
        last bucket or two equal averages are unknown, never a side.
        """
        from bot.core.v21 import recipe
        from bot.core.v21.bars import aggregate_bars, candles_from_rows
        from bot.core.v21.indicators import trend_side
        from bot.utils.candles import timeframe_to_ms
        four = recipe.FOUR_HOUR_MS
        base_ms = timeframe_to_ms(self.config.timeframe)
        now_ms = self._decided_at_ms(bar_index)
        if now_ms is None or base_ms <= 0 or four % base_ms:
            return None
        key = now_ms // four
        if key in self._trend_4h_cache:
            return self._trend_4h_cache[key]
        keep = recipe.TREND_CANDLE_LIMIT - 1
        # One bucket's rows more than kept, as the newest bucket may still be
        # forming. An oldest bucket that began before the first row read still
        # ends on its own last hour, so its close is the venue's.
        rows = self._history_upto(bar_index)[-(keep + 1) * (four // base_ms):]
        try:
            fours = aggregate_bars(candles_from_rows(rows), four)
        except ValueError:
            fours = []
        closed = [c for c in fours if c.ts + four <= now_ms][-keep:]
        side = trend_side(closed, now_ms, fast=recipe.TREND_EMA_FAST,
                          slow=recipe.TREND_EMA_SLOW, min_bars=recipe.TREND_MIN_BARS)
        self._trend_4h_cache[key] = side
        return side

    def _pair_trend_admits(self, bar_index: int) -> bool:
        """``pair_trend_days``: the symbol's last closed daily close is above
        its close N days before. Fewer than N + 1 closed days admits nothing."""
        n = int(self.config.pair_trend_days)
        days = self._closed_groups(bar_index, "1d", n + 1)
        if len(days) < n + 1:
            return False
        try:
            return float(days[-1][4]) > float(days[0][4])
        except (TypeError, ValueError):
            return False

    def _apply_stop_cap(self, idea, atr_value):
        """``stop_cap_atr`` / ``stop_cap_pct``: a stop no farther from the
        entry than K ATRs or P percent of the entry, whichever is nearer.

        Neither set, or a stop already nearer, is the idea itself. None is a
        rejection: K is set and the ATR cannot be read, or the entry or stop
        cannot. The target stays where it was, and the risk gate sizes from
        the nearer stop as it sizes every stop.
        """
        k = getattr(self.config, "stop_cap_atr", None)
        p = getattr(self.config, "stop_cap_pct", None)
        if k is None and p is None:
            return idea
        try:
            entry, stop = float(idea.entry_price), float(idea.stop_loss)
        except (TypeError, ValueError):
            return None
        if not (entry > 0 and entry < float("inf") and stop == stop and abs(stop) < float("inf")):
            return None
        caps: list[float] = []
        if k is not None:
            if isinstance(atr_value, bool) or not isinstance(atr_value, (int, float)):
                return None
            atr = float(atr_value)
            if not (0 < atr < float("inf")):
                return None
            caps.append(float(k) * atr)
        if p is not None:
            caps.append(entry * float(p) / 100.0)
        cap = min(caps)
        long = idea.direction == Direction.LONG
        if (entry - stop if long else stop - entry) <= cap:
            return idea
        try:
            capped = idea.model_copy(update={"stop_loss": entry - cap if long else entry + cap})
        except Exception:
            return None
        self._count_lesson("stop_capped")
        return capped

    def _apply_preset_exits(self, idea, atr_value):
        """Replace stop and target with the preset's ATR multiples.

        Returns the idea unchanged when neither multiple is set, or None
        when a multiple is set and the ATR cannot be read. None is a
        rejection: the fill must not proceed on the analyzer's levels.
        """
        sl_m = getattr(self.config, "sl_atr_mult", None)
        tp_m = getattr(self.config, "tp_atr_mult", None)
        if sl_m is None and tp_m is None:
            return idea
        if isinstance(atr_value, bool) or not isinstance(atr_value, (int, float)):
            return None
        atr = float(atr_value)
        if atr <= 0 or atr != atr or atr == float("inf"):
            return None
        entry = float(idea.entry_price)
        long = idea.direction == Direction.LONG
        updates: dict = {}
        if sl_m is not None:
            dist = float(sl_m) * atr
            updates["stop_loss"] = entry - dist if long else entry + dist
        if tp_m is not None:
            dist = float(tp_m) * atr
            updates["take_profit"] = entry + dist if long else entry - dist
        try:
            revised = idea.model_copy(update=updates)
        except Exception:
            return None
        self._preset_atr_by_idea[idea.id] = atr
        return revised

    def _apply_post_gate_target(self, idea: TradeIdea) -> TradeIdea:
        """`target_r_after_gate`: the approved idea's target at K stop distances.

        Applied after the risk gate, so the gate judges and sizes the idea on
        the analyzer's own levels. The stop is unchanged. Only the single-exit
        model reads the target: under the partial-TP ladder (`--honest`) the
        ladder's own multiples run the exits, and a next-open fill already past
        the new target fails the position record and is not opened. That is an
        entry filter, not a closer exit (closer_target_2026-10/REPORT.md).
        An idea whose stop distance cannot be read keeps its own target and is
        counted (`_target_r_unread`), never given a guessed one.
        """
        k = getattr(self.config, "target_r_after_gate", None)
        if k is None:
            return idea
        try:
            k = float(k)
            entry = float(idea.entry_price)
            stop = float(idea.stop_loss)
        except (TypeError, ValueError):
            self._target_r_unread += 1
            return idea
        dist = abs(entry - stop)
        if not (k > 0 and entry > 0 and stop > 0 and dist > 0) or dist != dist:
            self._target_r_unread += 1
            return idea
        long = idea.direction == Direction.LONG
        target = entry + k * dist if long else entry - k * dist
        if target <= 0:
            self._target_r_unread += 1
            return idea
        self._target_r_applied += 1
        return idea.model_copy(update={"take_profit": target})

    def _restore_learning_flags(self) -> None:
        """Give the operator's learning flags back. Idempotent — first call wins.

        The ctor forces confidence-calibration, setup-expectancy and external
        sentiment OFF *process-wide* (they are lookahead relative to a replayed
        bar). That override has to be given back on every path out, including a
        backtest that raises, or the live bot keeps analysing without them.
        """
        try:
            _cal, _exp, _ext = getattr(self, "_saved_learning_flags", (None, None, None))
            self._saved_learning_flags = (None, None, None)
            if _cal is not None:
                object.__setattr__(CONFIG.analyzer, "confidence_calibration_enabled", _cal)
                object.__setattr__(CONFIG.analyzer, "setup_expectancy_enabled", _exp)
            if _ext is not None:
                object.__setattr__(CONFIG.analyzer, "external_sentiment_enabled", _ext)
        except Exception:
            pass

    def __enter__(self) -> "BacktestEngine":
        return self

    def __exit__(self, *exc: object) -> bool:
        self.cleanup()
        return False

    def cleanup(self) -> None:
        """Remove the temp state directory; back-stop the flag restore.

        Prefer `with BacktestEngine(cfg) as eng:` — then this runs even if the
        caller raises. run() already hands the learning flags back, so by the
        time cleanup() runs the restore is usually a no-op; it still matters for
        an engine that was constructed but never run.

        IDEMPOTENT via _restore_learning_flags: the saved flags are cleared on
        first restore. Without that, __del__ (which also calls cleanup) restored
        a SECOND time — and since GC of an engine often fires after the NEXT
        engine's ctor has already forced the flags off, the late restore
        silently re-enabled calibration/expectancy/external-sentiment in the
        middle of the next run (first-run-vs-second-run nondeterminism).
        """
        self._restore_learning_flags()
        import shutil
        try:
            shutil.rmtree(self._bt_state_dir, ignore_errors=True)
        except Exception:
            pass

    def __del__(self) -> None:
        """Best-effort cleanup on GC. Prefer calling cleanup() explicitly."""
        self.cleanup()

    async def run(self, bars: list[BacktestBar]) -> BacktestResult:
        """Execute a full backtest over the provided bar series.

        The learning-flag override is handed back here rather than waiting for
        cleanup(). It used to live until someone remembered to call cleanup()
        (or until GC ran __del__), so a caller that forgot — or a run() that
        raised before its caller's cleanup() line — left the whole process
        analysing with calibration, setup-expectancy and external sentiment
        silently OFF. In the long-lived Telegram process that is a live-trading
        behaviour change caused by a failed /backtest command. Now the window is
        exactly [ctor, end of run] and no caller can extend it.
        """
        try:
            return await self._run(bars)
        finally:
            self._restore_learning_flags()

    async def _run(self, bars: list[BacktestBar]) -> BacktestResult:
        """
        Execute a full backtest over the provided bar series.
        Returns a BacktestResult with all metrics and trade records.
        """
        start_time = time.time()

        audit(system_log, f"Backtest started: {self.config.symbol}",
              action="backtest_start", data={
                  "symbol": self.config.symbol,
                  "bars": len(bars),
                  "balance": self.config.initial_balance,
              })

        lookback_size = self.config.lookback_size
        scan_interval = self.config.scan_interval

        # Full raw history in ccxt row format, built once: _process_bar slices
        # [:i+1] to resample closed 4h/1d groups for MTF parity with live.
        self._all_raw = [
            [int(b.timestamp.timestamp() * 1000), b.open, b.high, b.low, b.close, b.volume]
            for b in bars
        ]

        self._pending_entry = None
        self._pending_ma = None
        _breaker_reset = BreakerResetClock(self.config.breaker_reset_bars)

        for i in range(lookback_size, len(bars)):
            current_bar = bars[i]

            # Pin the risk engine's clock to the replayed bar so time-based
            # guards (cooldown-after-loss) measure simulated elapsed time —
            # wall-clock would keep the cooldown armed for months of bars.
            self.risk.set_sim_time(current_bar.timestamp)
            self.portfolio.pin_replay_day(current_bar.timestamp)

            # Optional breaker auto-reset (BreakerResetClock).
            _breaker_reset.step(self.risk, i)

            # --- Fill any queued next-open entry at THIS bar's open (audit
            # fix #15) before stop checks, so the freshly opened position is
            # then exposed to this bar's range like a live fill would be. ---
            self._fill_queued_at_open(current_bar)

            # --- Resting limit entries (RC-2026-018): fill on touch, expire
            # or cancel on drift. Before the stop check for the same reason
            # the queued next-open entry is: a fill on this bar must then be
            # exposed to this bar's range, as a live one would be. ---
            self._drain_pending_limits(current_bar)

            # --- Monitor open positions against this bar's high/low ---
            self._check_stops_intrabar(current_bar)

            # --- A reclaim this bar confirmed enters at its close, after the
            # stop check: its range printed before the entry existed. ---
            self._fill_reclaims_at_close(current_bar)

            # --- Generate signal every scan_interval bars ---
            # A moving-average preset reads every primary bar so a closed
            # coarser bar is seen on the hour it completes. Other presets
            # keep the scan interval they already had.
            if self._wants_signal_bar(i):
                window = bars[max(0, i - lookback_size):i + 1]
                await self._process_bar(current_bar, window, i)

            # --- Record equity curve ---
            if i % scan_interval == 0 or i == len(bars) - 1:
                # F-05 fix: mark open positions to market before snapshot
                # so equity curve reflects unrealized PnL and drawdown is accurate
                self.portfolio.mark_to_market({
                    p.asset: current_bar.close
                    for p in self.portfolio._positions.values()
                })
                snap = self.portfolio.snapshot()
                peak = self.portfolio._peak_equity
                dd = ((peak - snap.equity_usd) / peak * 100) if peak > 0 else 0
                self._equity_curve.append(EquityPoint(
                    timestamp=current_bar.timestamp,
                    equity=snap.equity_usd,
                    drawdown_pct=round(dd, 2),
                    open_positions=snap.open_positions,
                ))

        # --- Close remaining positions at last bar's close ---
        if bars:
            self._close_all_at_bar(bars[-1], "END_OF_DATA")

        duration = time.time() - start_time
        result = self._compile_result(bars, duration)

        audit(system_log, f"Backtest complete: {result.total_trades} trades, "
              f"return={result.total_return_pct:.2f}%",
              action="backtest_complete", data=result.model_dump(
                  mode="json", exclude={"trades", "equity_curve"}))

        return result

    # ── Pipeline stages ──────────────────────────────────────────

    def _ma_configured(self) -> bool:
        """True only when this run's direction is a fast/slow average."""
        fast = getattr(self.config, "ma_fast", None)
        slow = getattr(self.config, "ma_slow", None)
        if isinstance(fast, bool) or not isinstance(fast, int):
            return False
        if isinstance(slow, bool) or not isinstance(slow, int):
            return False
        return slow > fast > 0

    def _wants_signal_bar(self, i: int) -> bool:
        """Whether bar ``i`` is asked for a signal.

        The moving-average book looks at every primary bar. Every other run
        keeps ``scan_interval``.
        """
        if self._ma_configured():
            return True
        interval = self.config.scan_interval or 1
        return i % interval == 0

    def _ma_held_side(self, symbol: str) -> str | None:
        from bot.core.strategy_gate import _base
        base = _base(symbol)
        for tid, pos in self.portfolio._positions.items():
            meta = self._open_bt_positions.get(tid) or {}
            if not meta.get("ma_flip"):
                continue
            if _base(getattr(pos, "asset", "")) != base:
                continue
            val = getattr(getattr(pos, "direction", None), "value", None)
            # getattr is Any. Returning it from a str annotation is a
            # no-any-return even after the membership check, which does not
            # narrow Any. isinstance makes the returned value a str.
            if isinstance(val, str) and val in ("LONG", "SHORT"):
                return val
        return None

    def _close_ma_book(self, bar: BacktestBar, reason: str,
                       price: float | None = None) -> bool:
        """Close this symbol's moving-average position at ``price`` (this
        bar's close when None). False if one remains."""
        from bot.core.strategy_gate import _base
        base = _base(bar.symbol)
        ids = []
        for tid, meta in self._open_bt_positions.items():
            if not meta.get("ma_flip"):
                continue
            idea = meta.get("idea")
            if _base(getattr(idea, "asset", "")) == base:
                ids.append(tid)
        for tid in ids:
            self._close_position(tid, bar.close if price is None else price, bar, reason)
            if tid in self._open_bt_positions:
                return False
        return True

    def _open_ma_position(self, bar: BacktestBar, side: str,
                          price: float | None = None) -> None:
        """Open the relationship's side at ``price`` (this bar's close when None).

        Size comes from the preset's weight, utilization, gross cap and
        leverage. A missing input does not open. The stop and target exist
        because a trade idea requires them; ``ma_flip`` is what keeps the
        bar range from exiting on them.
        """
        from bot.core.ma_trend import ma_margin
        from bot.utils.models import TradeIdea
        cfg = self.config
        margin = ma_margin(
            self.portfolio.balance,
            cfg.ma_target_weight,
            cfg.ma_utilization,
            cfg.ma_max_gross_leverage,
            cfg.leverage,
        )
        if margin is None:
            return
        price = float(bar.close if price is None else price)
        if price <= 0 or price != price:
            return
        slip = price * (self.config.slippage_pct / 100.0)
        entry = price + slip if side == "LONG" else price - slip
        if entry <= 0:
            return
        conf = cfg.ma_signal_confidence
        if isinstance(conf, bool) or not isinstance(conf, (int, float)):
            return
        if conf != conf or conf < 0.0 or conf > 1.0:
            return
        if side == "LONG":
            stop, target = entry * 0.5, entry * 1.5
            direction = Direction.LONG
        elif side == "SHORT":
            stop, target = entry * 1.5, entry * 0.5
            direction = Direction.SHORT
        else:
            return
        idea = TradeIdea(
            asset=bar.symbol,
            direction=direction,
            entry_price=entry,
            stop_loss=stop,
            take_profit=target,
            confidence=float(conf),
            reasoning=("Closed-bar moving-average direction; reverse only "
                       "when the relationship changes."),
            signals_used=["ma_trend"],
            source="ma_trend",
            strategy_type="position",
            signal_type="ma_trend",
            timeframe=cfg.ma_timeframe or cfg.timeframe,
        )
        try:
            trade = self.portfolio.open_position(
                idea, margin, leverage=int(cfg.leverage))
        except ValueError:
            return
        self._open_bt_positions[idea.id] = {
            "entry_time": bar.timestamp,
            "adjusted_entry": entry,
            "commission_entry": margin * (self.config.commission_pct / 100),
            "slippage_entry": slip * trade.quantity,
            "idea": idea,
            "risk_verdict": "MA_RULE",
            "entry_regime": "",
            "volume_spike_ratio": None,
            "ma_flip": True,
        }

    def _process_ma_bar(self, bar: BacktestBar, bar_index: int) -> None:
        """One primary bar of a moving-average preset. No analyzer."""
        from bot.core.ma_trend import closed_ohlcv, last_closed_open_ms, ma_trend_step, symbol_allowed
        if not symbol_allowed(bar.symbol, self.config.ma_symbols):
            return
        raw = getattr(self, "_all_raw", None)
        if not raw or bar_index < 0:
            return
        # The fold's history first, as every other reading takes it: a
        # walk-forward fold shorter than the slow window never formed an
        # average from its own bars alone. A single run has no history, and
        # reads exactly its own bars.
        rows = closed_ohlcv(
            self._history_upto(bar_index), self.config.timeframe, self.config.ma_timeframe)
        if rows is None:
            return
        stamp = last_closed_open_ms(rows)
        if stamp is None or stamp == self._last_ma_stamp:
            return
        self._last_ma_stamp = stamp
        closes = []
        for row in rows:
            try:
                closes.append(row[4])
            except (TypeError, IndexError):
                return
        fast = self.config.ma_fast
        slow = self.config.ma_slow
        if isinstance(fast, bool) or not isinstance(fast, int):
            return
        if isinstance(slow, bool) or not isinstance(slow, int):
            return
        step = ma_trend_step(
            closes, fast, slow, self._ma_held_side(bar.symbol))
        action = step["action"]
        side = step["side"]
        if action in ("hold", "stand_aside") or side not in ("LONG", "SHORT"):
            return
        # Under the honest fill model the action waits for the next bar's
        # open, as every other entry does. It filled at this bar's close,
        # the price that decided it, while the Lab said the honest model
        # was applied.
        if getattr(self.config, "fill_mode", "next_open") == "next_open":
            self._pending_ma = (action, side)
            return
        self._apply_ma_action(bar, action, side, None)

    def _fill_queued_at_open(self, bar: BacktestBar) -> None:
        """Fill what the previous bar queued, at this bar's open.

        A queued entry (fill_mode="next_open"), and the moving-average
        book's action the same way. Both bar loops call this, `_run` and
        the portfolio engine's, so the honest fill is one reading: the
        portfolio loop held its own copy of the entry branch, and a second
        branch added to one loop would have been missing from the other.
        """
        if self._pending_entry is not None:
            _p_idea, _p_risk = self._pending_entry
            self._pending_entry = None
            # `maker_at_open`: the post-only entry, priced as if it filled at
            # the open. An upper bound on what a maker entry saves.
            self._execute_fill(_p_idea, _p_risk, bar.open, bar,
                               maker=bool(getattr(self.config, "maker_at_open", False)))
        if self._pending_ma is not None:
            _m_action, _m_side = self._pending_ma
            self._pending_ma = None
            self._apply_ma_action(bar, _m_action, _m_side, bar.open)

    def _apply_ma_action(self, bar: BacktestBar, action: str, side: str,
                         price: float | None) -> None:
        """Reverse or enter at ``price`` (this bar's close when None)."""
        if action == "reverse" and not self._close_ma_book(bar, "MA_FLIP", price):
            return
        if action == "enter" and self._ma_held_side(bar.symbol) is not None:
            return
        self._open_ma_position(bar, side, price)

    async def _process_bar(
        self, bar: BacktestBar, window: list[BacktestBar], bar_index: int
    ) -> None:
        """Run the perception → decision → risk pipeline on a single bar."""

        if self._ma_configured():
            self._process_ma_bar(bar, bar_index)
            return

        # 1. Build a MarketSignal from bar context
        signal = self._bar_to_signal(bar, window)
        self._signals_generated += 1

        # Per-symbol loss-streak cooldown (parity with live's pre-analysis
        # guard in _analyze_signal): a benched symbol produces no new entries
        # until its cooldown expires in BAR time.
        if self._symbol_streak_enabled:
            _cd_until = self._symbol_cooldown_until.get(signal.symbol)
            if _cd_until is not None and bar.timestamp < _cd_until:
                return

        # 2. Build OHLCV array for analyzer (ccxt format)
        candles = [
            [int(b.timestamp.timestamp() * 1000), b.open, b.high, b.low, b.close, b.volume]
            for b in window
        ]

        if len(candles) < 30:
            return

        # #17: replay the causal order-flow snapshot for this bar (None when
        # disabled or no record → analyzer runs without order flow as before).
        order_flow = None
        if self._recorded_order_flow is not None:
            order_flow = self._recorded_order_flow.signal_at(signal.symbol, as_of=bar.timestamp)

        # MTF parity with live: resample the CLOSED history up to this bar into
        # 4h/1d groups (resample_ohlcv drops the trailing partial group — no
        # lookahead into an unfinished higher-TF candle). Live fetches these
        # timeframes from the exchange; the backtest derives them from the
        # primary series so the same MTF voters fire in both.
        # Gate parity with live (audit): the live engine builds mtf_candles
        # when EITHER flag is on (engine.py fetch gate) — the backtest
        # matching only mtf_confluence_enabled meant an ELLIOTT_MTF_ENABLED-
        # only config fired timeframe-matched Elliott live but never in
        # backtest. NOTE: 15m stays live-only — it cannot be resampled from a
        # 1h base — so scalp-horizon Elliott is unbacktestable on 1h data by
        # construction (documented limitation, not silent divergence).
        mtf_candles = None
        if (CONFIG.analyzer.mtf_confluence_enabled
                or CONFIG.analyzer.elliott_mtf_enabled):
            all_raw = getattr(self, "_all_raw", None)
            if all_raw:
                from bot.utils.candles import resample_ohlcv
                hist = self._history_upto(bar_index)
                mtf_candles = {}
                if getattr(self.config, "mtf_scaled_history", False):
                    mtf_candles = self._scaled_mtf_context(hist)
                else:
                    if self.config.timeframe == "1h":
                        mtf_candles["1h"] = hist[-200:]
                    c4 = resample_ohlcv(hist[-824:], self.config.timeframe, "4h")
                    if len(c4) >= 30:
                        mtf_candles["4h"] = c4[-200:]
                    c1d = resample_ohlcv(hist[-4824:], self.config.timeframe, "1d")
                    if len(c1d) >= 30:
                        mtf_candles["1d"] = c1d[-200:]
                if not mtf_candles:
                    mtf_candles = None

        # 3. Run analyzer (same as live). BT-H2: pass the simulated bar time so
        # session-aware confidence is causal/reproducible (not wall-clock).
        idea = await self.analyzer.analyze(
            signal, candles, order_flow=order_flow, as_of=bar.timestamp,
            timeframe=self.config.timeframe, mtf_candles=mtf_candles,
        )
        if idea is None:
            self._ideas_rejected_confidence += 1
            return
        self._remember_volume_ratio(idea, signal)

        # Per-run confidence gate. The walk-forward optimizer sweeps
        # config.confidence_threshold; honor it here as an explicit minimum so the
        # swept value actually filters trades (otherwise every grid entry produced
        # identical results and the optimization was a no-op). 0 = no extra gate.
        thr = getattr(self.config, "confidence_threshold", 0.0) or 0.0
        if self._below_confidence_gate(idea.confidence, thr):
            self._ideas_rejected_confidence += 1
            return

        # Preset entry gates (marketplace Strategy-Agent replay). Each is OFF by
        # default so a normal run is byte-identical; when set they mirror the
        # live RunStrategySkill preset filters so a named agent backtests with
        # its real entry semantics. See BacktestConfig / _rejected_by_preset_gate.
        if self._rejected_by_preset_gate(idea, signal, window):
            self._ideas_rejected_preset += 1
            return

        self._ideas_generated += 1

        # 4. Compute ATR from the window for the volatility guard
        atr_value = None
        if len(window) >= 15:
            true_ranges = []
            for j in range(1, min(15, len(window))):
                h = window[-j].high
                l = window[-j].low
                pc = window[-j - 1].close
                tr = max(h - l, abs(h - pc), abs(l - pc))
                true_ranges.append(tr)
            atr_value = sum(true_ranges) / len(true_ranges)

        # A preset that names its own ATR stop and target replaces the
        # analyzer's levels before the risk gate sizes the idea. No multiples
        # configured is the idea unchanged. An unreadable ATR is a rejection,
        # not a fill at the analyzer's stop while the card claims the multiple.
        idea = self._apply_preset_exits(idea, atr_value)
        if idea is None:
            self._ideas_rejected_preset += 1
            return
        # Timeframe-variant controls (BacktestConfig fields a run names; unset, a no-op).
        idea = self._apply_timeframe_variants(idea, bar_index)
        if idea is None:
            self._ideas_rejected_preset += 1
            return
        # The lesson stop cap, on the stop the gate will size from (unset, a no-op).
        idea = self._apply_stop_cap(idea, atr_value)
        if idea is None:
            self._ideas_rejected_preset += 1
            return

        # 4b. Risk gate (same as live). BT-H2: pass bar time for session sizing.
        # Regime-aware sizing (gated, same bridge as live): set the analyzer's
        # per-symbol regime so the per-regime multiplier applies, keeping backtest
        # ↔ live parity. No-op when REGIME_SIZING_ENABLED is off.
        if CONFIG.risk.regime_sizing_enabled:
            try:
                _reg = self.analyzer._current_regimes.get(signal.symbol)
                if _reg is not None:
                    self.risk.set_regime(_reg.value, "NORMAL")
            except Exception:
                pass
        # The gate divides the risk budget by the leverage the fill opens at
        # and measures the margin-risk cap there; only the backtest knows its
        # own (every other caller places at the operator standard).
        risk_check = self.risk.evaluate(idea, atr=atr_value, as_of=bar.timestamp,
                                        fill_leverage=int(self.config.leverage))
        if risk_check.verdict == RiskVerdict.REJECTED:
            self._ideas_rejected_risk += 1
            for _chk in (risk_check.checks_failed or []):
                _tok = _gate_token(_chk)
                if _tok:
                    self._rejections_by_gate[_tok] = (
                        self._rejections_by_gate.get(_tok, 0) + 1)
            audit(trade_log, f"[BT] Trade REJECTED: {risk_check.reason}",
                  action="backtest_risk", result="REJECTED")
            return

        # Measurement control: the same approved entry, a different target.
        idea = self._apply_post_gate_target(idea)

        # Round 7 Phase 1: register the approved entry as a pending intent so a
        # later same-bar correlated idea (next symbol in portfolio mode) sees it
        # and the per-group cap binds forward-looking. Cleared in _execute_fill.
        # No-op when the flag is off.
        self.risk.register_pending_intent(idea)

        # Entry-timing engine (gated, default OFF): a qualified idea ARMS
        # instead of executing. It fires only when the sub-degree confirms
        # the turn (evaluated per bar in _check_stops_intrabar), disarms
        # silently when its own stop level is touched first or the window
        # expires. In the single-timeframe backtest the run TF doubles as
        # the sub-degree trigger series. Regime-conditional variant (round
        # 4): timing_active() also arms when the idea's market regime is in
        # ENTRY_TIMING_REGIMES — the PR #359 A/B showed timing helps chop
        # and hurts trend, so the gate can be scoped to where it earns.
        from bot.core.entry_timing import timing_active
        _et_regime = ""
        try:
            _et_r = self.analyzer._current_regimes.get(idea.asset)
            _et_regime = getattr(_et_r, "value", "") or ""
        except Exception:
            _et_regime = ""
        if timing_active(_et_regime):
            self._armed_setups.append({
                "idea": idea, "risk_check": risk_check,
                "armed_ts": bar.timestamp.timestamp(),
            })
            self._et_armed += 1
            return

        # 5. Execute (no human confirmation in backtest).
        self._queue_entry(idea, risk_check, bar)

    def _queue_entry(self, idea, risk_check, bar) -> None:
        """Hand an approved idea to this run's fill model.

        ``close``: this bar, through `_place_entry`. ``next_open`` (audit fix
        #15, `--honest`): queued and filled at the NEXT bar's open. ``live``
        (`--as-live`): the order live would send. A limit idea rests from the
        next bar and fills only on a touch, at its own price; a market idea
        fills at the next open. The entry-timing engine hands a FIRE here too.
        """
        skip_p = getattr(self.config, "entry_skip_p", None)
        if skip_p is not None and entry_skip_draw(
                getattr(idea, "asset", ""), bar.timestamp.timestamp(),
                int(getattr(self.config, "entry_skip_seed", 0))) < float(skip_p):
            # The idea passed the gate and registered its intent; a skipped
            # entry releases it the way an expired limit does.
            self.risk.clear_pending_intent(idea.id)
            self._entries_skipped_random += 1
            return
        mode = getattr(self.config, "fill_mode", "next_open")
        if mode == "live":
            px = getattr(idea, "entry_price", None)
            priced = isinstance(px, (int, float)) and not isinstance(px, bool) and px > 0
            if str(getattr(idea, "order_type", "market")).lower() == "limit" and priced:
                self._rest_limit(idea, risk_check, bar)
            else:
                # A market idea, or a limit with no readable price: the
                # order live sends transacts at the next price.
                self._pending_entry = (idea, risk_check)
            return
        if mode == "next_open":
            self._pending_entry = (idea, risk_check)
            return
        self._place_entry(idea, risk_check, bar)

    # ── entry placement (RC-2026-018) ────────────────────────────────
    @staticmethod
    def _limit_is_touched(bar, px: float, direction) -> bool:
        """Did this bar's range reach a resting limit at ``px``?

        A LONG limit rests BELOW the market, so it fills when the bar trades
        down to it; a SHORT limit rests above. This is the whole question the
        engine was not asking.
        """
        try:
            if direction == Direction.LONG:
                return float(bar.low) <= px
            return float(bar.high) >= px
        except (TypeError, ValueError):
            # An unreadable bar is not a touch. Treating it as one would
            # manufacture the fill this function exists to withhold.
            return False

    def _place_entry(self, idea, risk_check, bar) -> None:
        """Decide WHETHER this bar can fill the entry, and at what price.

        RC-2026-018. This used to be one line — `_execute_fill(idea,
        risk_check, idea.entry_price, bar)` — which booked the position at
        `idea.entry_price` unconditionally. With `CONFIG.limit_orders` on by
        default (`default_order_type="limit"`), that price is a pullback level
        up to 1 ATR BELOW the close, and nothing checked whether any bar had
        traded there. The engine therefore captured precisely the entries a
        real limit order would have MISSED: the ones where price ran away
        favourably and never came back.

        The mislabelling ran deep enough that `_execute_fill`'s own docstring
        says "bar close in legacy mode" while this call site passed the limit
        price. `fill_mode="close"` now means what it is named for.

        NOT the honest path's problem: `runner.py:546` forces
        `fill_mode="next_open"` under `--honest`, which is what the frozen
        benchmark and the marketplace scorecards use. This is the default
        path — `backtest_deep_results.json`, `/backtest`, `/walk_forward`.
        """
        px = float(getattr(idea, "entry_price", 0) or 0)
        if str(getattr(idea, "order_type", "market")).lower() != "limit" or px <= 0:
            # A market order transacts at the going price, and the going price
            # at signal time is this bar's close.
            self._execute_fill(idea, risk_check, bar.close, bar)
            return

        # The signal bar's range is not a fill. The order did not exist while
        # that bar was printing. Rest from the next bar unless the run asks
        # for the old same-bar fill (`same_bar_limit_fill`).
        # A half-built engine (tests construct one with __new__) has no
        # config. The shipped default is to rest, so a missing config rests.
        _cfg = getattr(self, "config", None)
        if not getattr(_cfg, "same_bar_limit_fill", False):
            self._rest_limit(idea, risk_check, bar)
            return

        if self._limit_is_touched(bar, px, idea.direction):
            # The signal bar's own range reached the level, so the price is
            # one the market actually printed. Optimistic only about ORDER
            # WITHIN the bar, which is the standard bar-data limitation and a
            # different thing from inventing the price outright.
            self._limits_filled_same_bar += 1
            self._limits_filled += 1
            self._execute_fill(idea, risk_check, px, bar)
            return

        # Untouched: it rests, exactly as a live limit would.
        self._pending_limits.append({
            "idea": idea, "risk_check": risk_check, "px": px,
            "placed_ts": bar.timestamp.timestamp(),
            # The market this limit was placed against: drift is the market's
            # move from here, as live measures it (`resting_limit_drift`).
            "placed_close": bar.close,
        })

    def _rest_limit(self, idea, risk_check, bar) -> None:
        """Rest a limit from the NEXT bar on, untouched by this one.

        The Limit Entry Scanner decides at a bar's close, from that bar's
        own close and VWAP, so a touch inside the same bar's range happened
        before the order existed. `_place_entry` counts that touch (its
        optimism about order within a bar); this does not.
        """
        self._pending_limits.append({
            "idea": idea, "risk_check": risk_check,
            "px": float(idea.entry_price),
            "placed_ts": bar.timestamp.timestamp(),
            "placed_close": bar.close,
        })

    def _drain_pending_limits(self, bar) -> None:
        """Fill, expire or cancel each resting limit against this bar.

        Mirrors the live lifecycle (`CONFIG.limit_orders`): fill on touch,
        expire after `expire_seconds`, cancel once price has drifted
        `price_drift_cancel_pct` away. The drift and expiry branches clear the
        risk engine's pending intent, which `_execute_fill` does on the fill
        branch — an intent left behind would hold size against every later
        idea in the run.
        """
        if not self._pending_limits:
            return
        cfg = CONFIG.limit_orders
        now_ts = bar.timestamp.timestamp()
        still: list[dict] = []
        for order in self._pending_limits:
            idea, px = order["idea"], order["px"]
            # The historical touch, unless this run asked for the realistic
            # model (trade-through, queue, reclaim). Off, the decision is
            # "legacy" and the next line is the old touch.
            _fill = decide_resting_fill(getattr(self, "config", None), order, bar)
            if _fill == "cancel":
                self._limits_cancelled_drift += 1
                self.risk.clear_pending_intent(idea.id)
                continue
            if _fill == "fill_at_close":
                # Entered at this bar's close, so it must not meet this bar's
                # range: booked after the stop check, by the run loop.
                self._close_fills.append(order)
                continue
            _touched = _fill == "fill" or (
                _fill == "legacy" and self._limit_is_touched(bar, px, idea.direction))
            if _touched:
                self._limits_filled += 1
                # A resting limit that is touched fills as a MAKER at its own
                # price: no slippage and the maker rate on the entry leg. Only
                # the as-live model prices it so; the close-mode lifecycle
                # keeps the run's one commission. The realistic model can ask
                # for the maker rate on its own fills without turning as-live on.
                _maker = (self._as_live or (
                    _fill == "fill" and bool(getattr(self.config, "limit_maker_entry", False)))
                    ) and not bool(getattr(self.config, "limit_fills_pay_taker", False))
                self._execute_fill(idea, order["risk_check"], px, bar, maker=_maker)
                continue
            if now_ts - order["placed_ts"] >= float(cfg.expire_seconds):
                self._limits_expired += 1
                self.risk.clear_pending_intent(idea.id)
                continue
            # The market's move AWAY from the limit since it was placed, the
            # one reading live asks. The limit's own distance from the close is
            # not drift: a pullback limit is placed up to an ATR away on
            # purpose, and reading that as drift cancelled it on the first bar
            # that did not touch it. An unreadable close is no drift.
            _drift = resting_limit_drift(idea.direction, px, bar.close,
                                         order.get("placed_close"))
            if _drift is not None and _drift[0] > float(cfg.price_drift_cancel_pct):
                # NOT MODELLED, and stated rather than hidden: live has a
                # `drift_market_fallback` (default ON) that converts a
                # drifted limit to a MARKET order when ADX clears
                # `drift_market_min_adx`. Some of what is counted here would
                # therefore have become a fill in live, so this count is an
                # UPPER BOUND on true cancellations and the backtest
                # under-fills against live by that margin.
                #
                # Half-modelling it would be worse than not: the ADX at
                # cancel time is not on this path, and a fallback driven by a
                # guessed momentum reading would put back exactly the class
                # of invented fill this change removes.
                self._limits_cancelled_drift += 1
                self.risk.clear_pending_intent(idea.id)
                continue
            still.append(order)
        self._pending_limits = still

    def _fill_reclaims_at_close(self, bar) -> None:
        """Book each reclaim this bar confirmed, at its close, as a market entry.

        The run loop calls this after `_check_stops_intrabar`, so the position
        meets the next bar's range first. A reclaim is decided by the close,
        and a fill decided by a close cannot be priced before it
        (`bot/backtest/limit_fill.py`).
        """
        confirmed, self._close_fills = self._close_fills, []
        for order in confirmed:
            self._limits_filled += 1
            self._execute_fill(order["idea"], order["risk_check"], float(bar.close), bar,
                               maker=False)

    def _execute_fill(self, idea, risk_check, fill_price: float, bar,
                      maker: bool = False) -> None:
        """Open the position at ``fill_price`` (bar close in legacy mode, next
        bar's open in next_open mode) with slippage/commission applied.

        ``maker``: a resting limit filled at its own price. No entry slippage,
        and the entry leg pays the live maker rate (`entry_rate_pct("limit")`)
        instead of this run's commission; `_close_position` settles the
        difference. The position's round trip, which the trail's breakeven
        and TP1's lock read, is that rate plus the exit leg.
        """
        # Round 7 Phase 1: the intent's job ends the moment we attempt the fill —
        # it either becomes a real OPEN position (counted directly) or is rejected
        # (nothing). Clear it here either way so it isn't double-counted. No-op
        # when the flag is off / id absent.
        self.risk.clear_pending_intent(idea.id)
        size_usd = risk_check.position_size_usd

        # Apply entry slippage BEFORE opening portfolio position so the
        # portfolio's internal equity/drawdown curve reflects slipped entries.
        slippage = 0.0 if maker else fill_price * (self.config.slippage_pct / 100)
        if idea.direction == Direction.LONG:
            adjusted_entry = fill_price + slippage
        else:
            adjusted_entry = fill_price - slippage
        entry_rate = self.config.commission_pct
        if maker:
            from bot.core.trade_costs import entry_rate_pct
            entry_rate = float(entry_rate_pct("limit"))
            self._maker_fills += 1
        # The round trip this position pays: its entry leg plus one exit at
        # this run's commission. TP1's lock and the trail's breakeven read it.
        fee_round_trip_pct = entry_rate + self.config.commission_pct

        # Create a slippage-adjusted copy of the idea for portfolio. The entry
        # is not rounded: six decimal places is an absolute grid, and a
        # sub-cent asset's price sits on it at one or two significant digits.
        # A PEPE long entered at 0.0000114957 was booked at 0.000011, so a
        # flat exit read +4.38 on $100; an entry of 4.9e-07 rounded to 0.0.
        slipped_idea = idea.model_copy(update={"entry_price": adjusted_entry})
        # Balance-exhaustion race: the size was approved against balance at
        # scan time, but fills since then (other streams in portfolio mode, or
        # the bar gap in next_open mode) may have consumed the margin.
        # open_position rejects-not-clamps by contract; live catches this in
        # confirm_trade, so the backtest must too — skip the fill, not the run.
        # The gate's size is a MARGIN at every other fill site (the live
        # executor's `size_usd * leverage / price`, the engine's practice fill
        # at DEFAULT_LEVERAGE), and this call took PortfolioTracker's default
        # of 1 -- the size as the whole notional -- for as long as the
        # benchmark has existed. The leverage is the config's now, lowered by
        # the idea's margin-risk cap through the same reading the practice
        # fill uses, and the record on file stays 1x (BacktestConfig.leverage).
        leverage = apply_margin_risk_cap(int(self.config.leverage), idea)
        try:
            trade = self.portfolio.open_position(slipped_idea, size_usd, leverage=leverage)
        except ValueError as exc:
            self._ideas_rejected_risk += 1
            audit(trade_log, f"[BT] Fill REJECTED at execution: {exc}",
                  action="backtest_fill", result="REJECTED")
            return

        # Re-entry cooldown: stamp the real fill so a same-symbol re-entry within
        # REENTRY_COOLDOWN_SECONDS is throttled. Pass the bar time so the guard
        # measures SIMULATED elapsed seconds. No-op when the flag is off.
        self.risk.note_symbol_entry(idea.asset, as_of=bar.timestamp)

        # STRATEGY: trailing stop after 1R profit -- use shared utility
        initial_risk = abs(idea.entry_price - idea.stop_loss)
        # M2 fix: read sl_mult from config instead of hardcoding.
        # A preset that replaced the stop with its own ATR multiple stores
        # that ATR; backing it out of the new stop with the default multiple
        # would hand the trail a different ATR than the stop was built from.
        preset_atr = self._preset_atr_by_idea.get(idea.id)
        if preset_atr is not None:
            canonical_atr = preset_atr
        else:
            sl_mult = CONFIG.analyzer.sl_atr_mult_default
            canonical_atr = initial_risk / sl_mult if initial_risk > 0 else idea.entry_price * 0.02
        # The trail's breakeven floor reads the same round trip as TP1's lock
        # below: this engine's own, a commission on each leg.
        trailing = make_trailing_state(adjusted_entry, idea.direction.value, initial_risk,
                                       canonical_atr,
                                       fee_round_trip_pct=fee_round_trip_pct)
        trailing["entry_price"] = adjusted_entry
        # Capture the entry regime for P&L attribution (which regimes actually
        # make money — see the report's regime breakdown). Best-effort.
        _entry_regime = ""
        try:
            _reg = self.analyzer._current_regimes.get(idea.asset)
            _entry_regime = getattr(_reg, "value", "") or ""
        except Exception:
            _entry_regime = ""
        self._open_bt_positions[idea.id] = {
            "entry_time": bar.timestamp,
            "adjusted_entry": adjusted_entry,
            "commission_entry": size_usd * (entry_rate / 100),
            "slippage_entry": slippage * trade.quantity,
            # Set only on a maker fill; `_close_position` refunds the gap
            # between this and the commission the book charged on the entry.
            "entry_commission_pct": entry_rate if maker else None,
            "idea": idea,
            "risk_verdict": risk_check.verdict.value,
            "entry_regime": _entry_regime,
            "volume_spike_ratio": self._volume_ratio_by_idea.get(idea.id),
            **trailing,
        }

        # #18: when the partial-TP ladder is enabled, create the SAME state object
        # live uses so the backtest scales out identically. The ladder owns the
        # scale-outs (breakeven after TP1, lock-1R after TP2, ATR-trail for the
        # runner); the multistage trail + ratchets ALSO overlay the ladder stop
        # (tighten-only) via _apply_ladder_trailing — mirroring live.
        from bot.core.limit_scanner import SOURCE as _SCANNER_SOURCE
        if (self._scanner_exits is not None
                and getattr(idea, "source", "") == _SCANNER_SOURCE):
            from bot.core.limit_scanner import ExitState
            self._open_bt_positions[idea.id]["scanner_exit"] = ExitState(
                side=idea.direction.value, entry=adjusted_entry, stop=trade.stop_loss,
                atr=self._preset_atr_by_idea.get(idea.id),
                opened_ms=int(bar.timestamp.timestamp() * 1000))
            self._open_bt_positions[idea.id]["original_qty"] = trade.quantity
        elif self._partial_tp_enabled:
            from bot.core.partial_tp import create_partial_tp_state
            self._open_bt_positions[idea.id]["ptp_state"] = create_partial_tp_state(
                # The BACKTEST's own round trip, not the live rates: TP1's lock
                # is a breakeven stop, a stop-out is a taker exit, and this
                # engine charges `commission_pct` on both legs (through the
                # injected `PortfolioTracker`, and inline on the scale-outs). Its
                # fee model stays its own -- the division CLAUDE.md records.
                # Which rate that is depends on the run: `--honest` replaces the
                # stale --commission default with the live taker rate (0.06, a
                # 0.12% round trip), and a plain run uses the field default
                # (0.1, a 0.2% round trip). Against the old hard-coded 0.1%
                # lock that is a loss of 0.02% and 0.1% of notional
                # respectively, on every "breakeven" stop-out.
                fee_round_trip_pct=fee_round_trip_pct,
                trade_id=idea.id,
                direction=idea.direction.value,
                entry_price=adjusted_entry,
                stop_loss=trade.stop_loss,
                take_profit=trade.take_profit,
                quantity=trade.quantity,
                atr=canonical_atr,
            )

        audit(trade_log, f"[BT] Opened {idea.direction.value} {idea.asset}",
              action="backtest_execute", result="OPENED",
              data={"trade_id": idea.id, "entry": adjusted_entry, "size": size_usd})

    def _check_stops_intrabar(self, bar: BacktestBar) -> None:
        """
        Check open positions against the bar's high and low.
        This is more realistic than checking only close prices --
        a stop-loss at $66,000 should trigger if the low was $65,800
        even if the close was $67,000.
        """
        # Entry-timing engine: maintain the trigger-series window and
        # evaluate armed setups every bar (called once per bar in BOTH the
        # single-symbol and portfolio loops). No-op when nothing is armed.
        self._et_bar_win.append((bar.open, bar.high, bar.low, bar.close))
        if len(self._et_bar_win) > 40:
            del self._et_bar_win[0]
        if self._armed_setups:
            self._evaluate_armed_setups(bar)

        for tid, pos in list(self.portfolio._positions.items()):
            if tid not in self._open_bt_positions:
                continue

            bt_meta = self._open_bt_positions[tid]

            # This book exits when the moving-average relationship flips, or
            # at the last bar. A wick through the idea's stop is not an exit.
            if bt_meta.get("ma_flip"):
                continue

            # The Limit Entry Scanner's position runs its own exits, before any
            # house exit could: no house time stop, ladder or trail reads it.
            if "scanner_exit" in bt_meta:
                self._check_scanner_exit(tid, pos, bt_meta, bar)
                continue

            # Time-stop (gated; mirrors live). Count bars held, then if the
            # per-strategy time-close horizon is exceeded AND the position is not
            # in profit, close at the bar close. Checked BEFORE the SL/TP path so
            # a stale drifter is cut here; a position already at its SL/TP this
            # bar still exits below at the (pessimistic) SL-first level because
            # the time-stop only fires once the horizon is genuinely exceeded.
            if self._time_stop_enabled or self._as_live:
                bt_meta["bars_held"] = bt_meta.get("bars_held", 0) + 1
            if self._time_stop_enabled and self._time_stop_hit(bt_meta, pos, bar):
                self._close_position(tid, bar.close, bar, "TIME_STOP")
                continue

            # The engine's smart exits, as-live only: the rules
            # `_evaluate_live_smart_exits` runs on every live position after
            # the executor's own pass, read at this bar's close. Before the
            # ladder and the stop path, as the time stop is.
            if self._as_live:
                _why = self._live_smart_exit(bt_meta, pos, bar)
                if _why:
                    self._close_position(tid, bar.close, bar, f"SMART_EXIT:{_why}")
                    continue

            # Structure trailing: per-position rolling window of CLOSED bar
            # extremes (this bar included — by the time stops are checked the
            # bar is complete in replay, matching live's closed-candle fetch).
            # Built BEFORE the ladder branch so ladder positions accumulate it
            # too (the parity trailing overlay needs it for the ratchets).
            _sw = bt_meta.setdefault("struct_win", [])
            _sw.append((bar.high, bar.low, bar.close))
            if len(_sw) > 40:
                del _sw[0]

            # #18: positions opened under the partial-TP ladder run the ladder
            # (scale-outs + ladder-owned stop) — PLUS, with the parity fix, the
            # same tighten-only trailing/ratchet overlay live applies (live's
            # check_positions trails every open position; the ladder is
            # additive there). Only reached when BACKTEST_PARTIAL_TP is on, so
            # the default single-exit path below is byte-identical when off.
            if self._partial_tp_enabled and "ptp_state" in bt_meta:
                self._check_ladder_intrabar(tid, pos, bt_meta, bar)
                # Overlay AFTER the ladder's own stop check (same deferred
                # convention as the ladder's runner trail: this bar's
                # favorable extreme tightens the stop for the NEXT bar).
                if self._ladder_trailing_enabled and tid in self._open_bt_positions:
                    self._apply_ladder_trailing(bt_meta, pos, bar)
                continue

            direction = pos.direction
            sl = pos.stop_loss
            tp = pos.take_profit

            # C2-38 FIX: Check SL against adverse extreme FIRST, before updating
            # trailing with the favorable extreme.  Previously, trailing was updated
            # first (e.g. bar.high for LONG), which could tighten the stop, and then
            # bar.low was checked against the NEW tighter stop — causing phantom
            # stop-outs on bars where the old stop would not have been hit.
            # C2-39 NOTE: When both SL and TP are breachable within the same bar,
            # SL is checked first. This is a conservative (pessimistic) assumption —
            # in reality, which fires first depends on intrabar price path which is
            # not available at this resolution.
            # Gap-aware stop fills (roadmap): a stop-loss is a stop/market order.
            # If the bar GAPS through the stop at the open, it fills at the open
            # (worse than the stop level), not magically at the stop price. Filling
            # stops exactly at `sl` understates loss tails and overstates win rate
            # on gap-throughs. A take-profit is a limit order, so it fills at its
            # level even on a favorable gap (you don't get better than the limit).
            if direction == Direction.LONG:
                if bar.low <= sl:
                    trailing_active = bt_meta.get("trailing_active", False)
                    reason = "TRAILING_SL" if trailing_active else "SL"
                    sl_fill = min(sl, bar.open)  # gap-down through the stop
                    self._close_position(tid, sl_fill, bar, reason)
                    continue
                if bar.high >= tp:
                    self._close_position(tid, tp, bar, "TP")
                    continue
                # Not stopped out — now update trailing with favorable extreme
                check_price = bar.high
                sl, trailing_active = update_trailing_stop(
                    bt_meta, check_price, sl, direction.value,
                    rule=CONFIG.trailing.trail_rule,
                    playbook_atr_mult=CONFIG.trailing.playbook_atr_mult,
                )
                sl = self._maybe_structure_ratchet(bt_meta, sl, direction.value)
                pos.stop_loss = sl
            else:
                if bar.high >= sl:
                    trailing_active = bt_meta.get("trailing_active", False)
                    reason = "TRAILING_SL" if trailing_active else "SL"
                    sl_fill = max(sl, bar.open)  # gap-up through the stop
                    self._close_position(tid, sl_fill, bar, reason)
                    continue
                if bar.low <= tp:
                    self._close_position(tid, tp, bar, "TP")
                    continue
                # Not stopped out — now update trailing with favorable extreme
                check_price = bar.low
                sl, trailing_active = update_trailing_stop(
                    bt_meta, check_price, sl, direction.value,
                    rule=CONFIG.trailing.trail_rule,
                    playbook_atr_mult=CONFIG.trailing.playbook_atr_mult,
                )
                sl = self._maybe_structure_ratchet(bt_meta, sl, direction.value)
                pos.stop_loss = sl

    def _check_scanner_exit(self, tid: str, pos, bt_meta: dict, bar: BacktestBar) -> None:
        """One bar of the Limit Entry Scanner's own exits for one position.

        The bar that filled the limit traded before the fill as well as
        after it, so its favourable extreme is not the position's: on that
        bar the favourable side is read at the close, and the stop at the
        bar's adverse extreme (pessimistic, as every stop here is).
        """
        from bot.core.limit_scanner import LONG, step_exit
        from bot.utils.candles import timeframe_to_ms
        params = self._scanner_exits
        if params is None:
            # Only a scanner run opens these positions, and it sets the numbers.
            raise RuntimeError("a Limit Entry Scanner position in a run without its exits")
        state = bt_meta["scanner_exit"]
        high, low = bar.high, bar.low
        if bar.timestamp == bt_meta["entry_time"]:
            if state.side == LONG:
                high = bar.close
            else:
                low = bar.close
        close_ms = (int(bar.timestamp.timestamp() * 1000)
                    + timeframe_to_ms(self.config.timeframe))
        fills = step_exit(state, params, open_=bar.open, high=high,
                          low=low, close=bar.close, close_ms=close_ms)
        original = bt_meta["original_qty"]
        for i, fill in enumerate(fills):
            if i == len(fills) - 1 and state.remaining <= 1e-12:
                self._close_position(tid, fill.price, bar, fill.reason)
                return
            self._partial_close(tid, bt_meta, pos, fill.share * original, fill.price,
                                bar, fill.reason)
        pos.stop_loss = state.stop

    def _time_stop_hit(self, bt_meta: dict, pos, bar: BacktestBar) -> bool:
        """True when a position has exceeded its per-strategy time-close horizon
        and is NOT in profit — the backtest mirror of the live time-stop.

        Horizon comes from CONFIG.strategy_types.get_time_close_hours() for the
        idea's strategy_type, converted to bars via the run timeframe. The
        profit gate (winners ride, only losers/flat are cut) matches live.
        """
        from bot.utils.candles import timeframe_to_ms
        bar_hours = timeframe_to_ms(self.config.timeframe) / 3_600_000.0
        if bar_hours <= 0:
            return False
        idea = bt_meta.get("idea")
        strat = getattr(idea, "strategy_type", "") or "intraday"
        close_hours = CONFIG.strategy_types.get_time_close_hours(strat)
        if close_hours <= 0:
            return False
        max_bars = max(1, int(round(close_hours / bar_hours)))
        if bt_meta.get("bars_held", 0) < max_bars:
            return False
        adj_entry = bt_meta.get("adjusted_entry", pos.entry_price)
        # Live spares a position only when its mark clears the round trip
        # (`in_profit_after_fees`); the honest path keeps the gross reading
        # it was recorded with. As-live asks the position's own round trip.
        buf = 0.0
        if self._as_live:
            rt = bt_meta.get("fee_round_trip_pct")
            if isinstance(rt, (int, float)) and not isinstance(rt, bool) and rt >= 0:
                buf = adj_entry * float(rt) / 100.0
        if pos.direction == Direction.LONG:
            in_profit = bar.close > adj_entry + buf
        else:
            in_profit = bar.close < adj_entry - buf
        return not in_profit

    def _live_smart_exit(self, bt_meta: dict, pos, bar: BacktestBar) -> Optional[str]:
        """Which of live's smart exits closes this position at this bar, or None.

        The same four rules in the same order as `_evaluate_live_smart_exits`,
        behind the same two flags, with the bar's close as the mark and the
        hold measured in bars since the fill. The R rules read the risk taken
        at entry and are skipped when it cannot be read, as live skips them;
        the VWAP band reads the VWAP the idea recorded (`entry_vwap`).
        """
        cfg = CONFIG.time_stop
        if not (cfg.enabled and cfg.live_auto_close_enabled):
            return None
        from bot.core.position_telemetry import price_on_record
        from bot.core.smart_exits import (
            check_signal_hold_limit,
            check_vwap_reversion_exit,
            should_time_exit,
            should_volume_decay_exit,
        )
        from bot.utils.candles import timeframe_to_ms
        bar_hours = timeframe_to_ms(self.config.timeframe) / 3_600_000.0
        hold_h = bt_meta.get("bars_held", 0) * bar_hours
        candles_held = int(hold_h)
        price = float(bar.close)
        entry = float(bt_meta.get("adjusted_entry", pos.entry_price))
        risk = bt_meta.get("initial_risk")
        direction = pos.direction.value
        # None, never 0.0: an unreadable 1R skips the R rules, as live's does.
        r_mult: Optional[float] = None
        if (isinstance(risk, (int, float)) and not isinstance(risk, bool)
                and risk > 0 and entry > 0):
            r_mult = ((price - entry) if direction == "LONG" else (entry - price)) / float(risk)
        idea = bt_meta.get("idea")
        sig = getattr(idea, "signal_type", "") or "momentum_confluence"
        stype = getattr(idea, "strategy_type", "") or "swing"
        if r_mult is not None:
            if should_time_exit(stype, candles_held, r_mult)[0]:
                return "progress"
            if check_signal_hold_limit(sig, hold_h, r_mult)[0]:
                return "signal_hold"
            if should_volume_decay_exit(sig, candles_held, r_mult)[0]:
                return "volume_decay"
        vwap = price_on_record(getattr(idea, "entry_vwap", None))
        if vwap is not None and check_vwap_reversion_exit(sig, price, vwap, direction, entry)[0]:
            return "vwap"
        return None

    @staticmethod
    def _maybe_structure_ratchet(bt_meta: dict, sl: float, direction: str) -> float:
        """Ratchet the stop behind the newest confirmed swing once trailing
        is active (>=1R) — tighten-only, on top of the ATR trail. Mirrors the
        live executor's closed-candle ratchet. Wave-anchored (ZigZag pivots)
        takes precedence over the fractal ratchet when both flags are on."""
        _wave_on = CONFIG.trailing.wave_trail_enabled
        if not (_wave_on or CONFIG.trailing.structure_trail_enabled):
            return sl
        if not bt_meta.get("trailing_active"):
            return sl
        win = bt_meta.get("struct_win") or []
        if len(win) < 7:
            return sl
        highs = [w[0] for w in win]
        lows = [w[1] for w in win]
        buf = CONFIG.trailing.structure_trail_buffer_atr * float(bt_meta.get("atr") or 0.0)
        if _wave_on:
            from bot.utils.trailing import wave_ratchet
            closes = [w[2] for w in win]
            return wave_ratchet(
                highs, lows, closes, direction, sl, buf,
                zigzag_atr_mult=CONFIG.trailing.wave_trail_zigzag_atr_mult)
        from bot.utils.trailing import structure_ratchet
        return structure_ratchet(highs, lows, direction, sl, buf)

    def _close_position(
        self, trade_id: str, exit_price: float, bar: BacktestBar, reason: str
    ) -> None:
        """Close a position and record the backtest trade."""
        bt_meta = self._open_bt_positions.pop(trade_id, None)
        if bt_meta is None:
            return

        pos = self.portfolio._positions.get(trade_id)
        if pos is None:
            return

        # Apply exit slippage
        slippage_exit = exit_price * (self.config.slippage_pct / 100)
        if pos.direction == Direction.LONG:
            adjusted_exit = exit_price - slippage_exit
        else:
            adjusted_exit = exit_price + slippage_exit

        # Close in portfolio tracker
        closed = self.portfolio.close_position(trade_id, adjusted_exit)
        if closed is None:
            return

        # N2 fix: portfolio._close_position_locked already deducts commission
        # from PnL and balance. Use the portfolio's authoritative values to
        # avoid double-counting.  Slippage is baked into adjusted entry/exit
        # prices, so it's already reflected in portfolio PnL.
        # LB-6 FIX: closed.pnl is net. Compute gross separately so the
        # BacktestResult waterfall doesn't double-count commission.
        total_slippage = bt_meta["slippage_entry"] + slippage_exit * closed.quantity
        net_pnl = closed.pnl  # already net of commission from portfolio
        gross_pnl = closed.pnl + closed.commission  # add back for gross field
        commission_usd = closed.commission
        # A maker entry (as-live) paid the maker rate on its entry leg; the
        # book charged this run's commission on both legs, so the gap comes
        # back here, into the balance the book settled as the funding below
        # does, or equity and the trade record would disagree.
        _entry_rate = bt_meta.get("entry_commission_pct")
        if _entry_rate is not None:
            _refund = (bt_meta["adjusted_entry"] * closed.quantity
                       * (self.config.commission_pct - float(_entry_rate)) / 100.0)
            net_pnl += _refund
            commission_usd -= _refund
            self.portfolio.balance += _refund

        # Duration
        entry_time = bt_meta["entry_time"]
        duration_hours = (bar.timestamp - entry_time).total_seconds() / 3600

        idea = bt_meta["idea"]
        size_usd = bt_meta["adjusted_entry"] * closed.quantity

        # Funding, on the NOTIONAL and only when the caller priced it. An
        # unstated rate or unstated perp-ness answers `unpriced` with
        # `usd=None`, so nothing is charged rather than a zero nobody measured
        # — the `funding: "0"` shape `bot/backtest/funding.py` is named for.
        _fund = funding_for_position(
            idea.direction.value, size_usd, entry_time, bar.timestamp,
            self.config.funding_rate, self.config.market_is_perp,
            interval_sec=interval_sec_for_symbol(idea.asset))
        if _fund.usd is not None:
            net_pnl += _fund.usd
            # close_position already settled `closed.pnl` into the balance, so
            # the transfer lands there too, or equity and the trade record
            # disagree about the same close.
            self.portfolio.balance += _fund.usd

        bt_trade = BacktestTrade(
            trade_id=trade_id,
            symbol=idea.asset,
            direction=idea.direction.value,
            entry_price=bt_meta["adjusted_entry"],
            exit_price=adjusted_exit,
            entry_time=entry_time,
            exit_time=bar.timestamp,
            quantity=closed.quantity,
            size_usd=round(size_usd, 2),
            pnl_usd=round(gross_pnl, 2),  # LB-6: gross PnL (before commission)
            pnl_pct=round((gross_pnl / size_usd * 100) if size_usd > 0 else 0, 2),
            commission_usd=round(commission_usd, 2),
            slippage_usd=round(total_slippage, 2),
            net_pnl_usd=round(net_pnl, 2),
            funding_usd=(round(_fund.usd, 4) if _fund.usd is not None else None),
            funding_state=_fund.state,
            funding_settlements=_fund.intervals,
            exit_reason=reason,
            confidence=idea.confidence,
            risk_verdict=bt_meta["risk_verdict"],
            reasoning=idea.reasoning,
            signals_used=idea.signals_used,
            entry_regime=bt_meta.get("entry_regime", ""),
            setup=getattr(idea, "strategy_type", ""),
            signal_type=getattr(idea, "signal_type", ""),
            volume_spike_ratio=bt_meta.get("volume_spike_ratio"),
            voter_votes=entry_votes(idea),
        )
        self._trades.append(bt_trade)
        # `max_stops_per_day`: a close at the position's original stop, by the
        # UTC day of the bar it happened in. Trailing and locked stops are not it.
        if reason == "SL" and int(getattr(self.config, "max_stops_per_day", 0)) > 0:
            day = int(bar.timestamp.timestamp() * 1000) // _DAY_MS
            self._stop_day_book[day] = self._stop_day_book.get(day, 0) + 1

        # Record realized R:R using actual entry/SL risk distance
        # Signed: positive when trade moved in the right direction. Kept per
        # fill with its quantity; `_compile_result` reads one R per position.
        risk_dist = abs(bt_meta["adjusted_entry"] - idea.stop_loss)
        if risk_dist > 0:
            if idea.direction == Direction.LONG:
                reward_dist = adjusted_exit - bt_meta["adjusted_entry"]
            else:
                reward_dist = bt_meta["adjusted_entry"] - adjusted_exit
            self._rr_values.append((trade_id, reward_dist / risk_dist, closed.quantity))

        audit(trade_log, f"[BT] Closed {idea.asset} reason={reason} PnL=${net_pnl:.2f}",
              action="backtest_close", result=reason,
              data={"trade_id": trade_id, "pnl": net_pnl, "duration_h": duration_hours})

        # Per-symbol loss-streak tracking. Uses the position's TOTAL realized
        # PnL (runner residual + banked partial-TP legs), matching live's
        # one-outcome-per-position semantics.
        if self._symbol_streak_enabled:
            self._update_symbol_streak(
                idea.asset, net_pnl + bt_meta.get("banked_net_pnl", 0.0),
                bar.timestamp)

    def _update_symbol_streak(self, symbol: str, total_pnl: float, bar_ts) -> None:
        """Mirror bot/core/engine.py's live per-symbol loss-streak hook exactly:
        +1 per losing position, decay -1 per winner, breakeven unchanged; at
        threshold arm the long cooldown (bar time, max-merged with any existing
        one) and reset the streak so re-tripping takes a fresh run of losses."""
        from datetime import timedelta
        if total_pnl < 0:
            streak = self._symbol_loss_streaks.get(symbol, 0) + 1
            self._symbol_loss_streaks[symbol] = streak
            if streak >= CONFIG.risk.symbol_loss_streak_threshold:
                until = bar_ts + timedelta(
                    seconds=CONFIG.risk.symbol_loss_streak_cooldown_seconds)
                prev = self._symbol_cooldown_until.get(symbol)
                self._symbol_cooldown_until[symbol] = (
                    max(prev, until) if prev is not None else until)
                self._symbol_loss_streaks[symbol] = 0
                audit(trade_log,
                      f"[BT] Symbol loss-streak cooldown armed: {symbol} "
                      f"({streak} consecutive losses)",
                      action="backtest_symbol_streak", result="COOLDOWN_ARMED",
                      data={"symbol": symbol, "streak": streak})
        elif total_pnl > 0:
            self._symbol_loss_streaks[symbol] = max(
                0, self._symbol_loss_streaks.get(symbol, 0) - 1)

    def _evaluate_armed_setups(self, bar: BacktestBar) -> None:
        """One per-bar tick of the entry-timing engine (gated by the caller).

        Pessimistic order per setup: invalidation (its own stop touched
        while armed) -> expiry -> confirmation. A FIRE executes at this
        bar's close — confirmation is only knowable at bar close, matching
        how live would market in on the trigger candle's close.
        """
        from bot.core.entry_timing import DISARM_EXPIRED, DISARM_INVALIDATED, FIRE, evaluate_armed
        if len(self._et_bar_win) < 10:
            return
        opens = [w[0] for w in self._et_bar_win]
        highs = [w[1] for w in self._et_bar_win]
        lows = [w[2] for w in self._et_bar_win]
        closes = [w[3] for w in self._et_bar_win]
        now_ts = bar.timestamp.timestamp()
        still_armed: list[dict] = []
        for setup in self._armed_setups:
            idea = setup["idea"]
            verdict, reason = evaluate_armed(
                idea.direction.value, float(idea.stop_loss or 0),
                setup["armed_ts"], now_ts,
                CONFIG.execution.entry_timing_max_wait_sec,
                bar.high, bar.low, highs, lows, closes, opens=opens,
            )
            if verdict == FIRE:
                self._et_fired += 1
                audit(trade_log, f"[BT] Entry timing FIRED: {idea.asset} — {reason}",
                      action="entry_timing", result="FIRED",
                      data={"trade_id": idea.id})
                if self._as_live:
                    # Live places the idea's order on the trigger; the
                    # as-live model rests or queues it the same way.
                    self._queue_entry(idea, setup["risk_check"], bar)
                else:
                    self._execute_fill(idea, setup["risk_check"], bar.close, bar)
            elif verdict == DISARM_INVALIDATED:
                self._et_disarmed_invalidated += 1
                self.risk.clear_pending_intent(idea.id)
                audit(trade_log,
                      f"[BT] Entry timing DISARMED (invalidated): {idea.asset}",
                      action="entry_timing", result="DISARMED_INVALIDATED",
                      data={"trade_id": idea.id})
            elif verdict == DISARM_EXPIRED:
                self._et_disarmed_expired += 1
                self.risk.clear_pending_intent(idea.id)
                audit(trade_log,
                      f"[BT] Entry timing DISARMED (expired): {idea.asset}",
                      action="entry_timing", result="DISARMED_EXPIRED",
                      data={"trade_id": idea.id})
            else:
                still_armed.append(setup)
        self._armed_setups = still_armed

    def _apply_ladder_trailing(self, bt_meta: dict, pos, bar: BacktestBar) -> None:
        """Parity overlay: apply the multistage trail + structure/wave ratchet
        to a LADDER position's stop, tighten-only — mirroring live, where
        check_positions trails EVERY open position and the ladder is an
        additive overlay. The trailing candidate can only TIGHTEN the ladder
        stop (never loosen a breakeven/lock-1R move the ladder already made).
        """
        state = bt_meta["ptp_state"]
        direction = pos.direction
        is_long = direction == Direction.LONG
        check_price = bar.high if is_long else bar.low
        sl, _ = update_trailing_stop(
            bt_meta, check_price, state.current_sl, direction.value,
            rule=CONFIG.trailing.trail_rule,
            playbook_atr_mult=CONFIG.trailing.playbook_atr_mult,
        )
        sl = self._maybe_structure_ratchet(bt_meta, sl, direction.value)
        new_sl = max(state.current_sl, sl) if is_long else min(state.current_sl, sl)
        if new_sl != state.current_sl:
            state.current_sl = new_sl
            pos.stop_loss = new_sl

    def _check_ladder_intrabar(
        self, tid: str, pos, bt_meta: dict, bar: BacktestBar
    ) -> None:
        """#18: drive one position through the live partial-TP ladder against the
        bar's high/low. Mirrors ``bot.core.partial_tp.check_partial_tp`` exactly but
        is bar-aware: TP / runner-trail levels are tested against the FAVORABLE
        extreme (limit-style fills at the ladder price), while the stop is tested
        against the ADVERSE extreme first — the same pessimistic SL-before-TP
        convention the single-exit path uses. A runner stop hit is caught by the
        stop check on a subsequent bar, consistent with how the legacy trailing
        path defers stop fills. The live ladder also asks again for a stage's
        stop lock the venue refused, and trails the runner from the price
        rather than the best, the one level a retried move can rest at; a stop
        move here always lands, so the two readings agree."""
        cfg = CONFIG.partial_tp
        state = bt_meta["ptp_state"]
        is_long = pos.direction == Direction.LONG
        adverse = bar.low if is_long else bar.high
        favorable = bar.high if is_long else bar.low

        # 1. Stop first (pessimistic). current_sl already reflects breakeven /
        #    lock-1R / runner-trail moves from prior bars. A gap through the stop
        #    fills at the bar open (worse than the stop), not magically at the level.
        if (is_long and adverse <= state.current_sl) or (
            not is_long and adverse >= state.current_sl
        ):
            sl_fill = min(state.current_sl, bar.open) if is_long else max(state.current_sl, bar.open)
            reason = "TRAILING_SL" if state.tp1_hit else "SL"
            self._close_position(tid, sl_fill, bar, reason)
            return

        # 2. TP1 — close tp1_close_pct of the original qty at 1.5R, SL→breakeven.
        if not state.tp1_hit and state.initial_risk > 0:
            tp1_price = (
                state.entry_price + cfg.tp1_r_multiple * state.initial_risk if is_long
                else state.entry_price - cfg.tp1_r_multiple * state.initial_risk
            )
            reached = favorable >= tp1_price if is_long else favorable <= tp1_price
            if reached:
                close_qty = min(
                    state.original_qty * (cfg.tp1_close_pct / 100.0), state.remaining_qty
                )
                if close_qty > 0:
                    state.tp1_hit = True
                    state.tp1_qty_closed = close_qty
                    state.remaining_qty -= close_qty
                    # The live ladder's own TP1 lock: breakeven after the
                    # round trip this engine charges, which `_execute_fill`
                    # hands the state as `fee_round_trip_pct`. This copy
                    # hard-coded 0.1% and never read that input, so under
                    # `--honest` (a 0.12% round trip) every "breakeven"
                    # stop-out lost 0.02% of notional.
                    state.current_sl = _tp1_lock(state)
                    pos.stop_loss = state.current_sl
                    self._partial_close(tid, bt_meta, pos, close_qty, tp1_price, bar, "TP1")

        # 3. TP2 — close tp2_close_pct at 2.5R, tighten SL to lock 1R of profit.
        if state.tp1_hit and not state.tp2_hit and state.initial_risk > 0:
            tp2_price = (
                state.entry_price + cfg.tp2_r_multiple * state.initial_risk if is_long
                else state.entry_price - cfg.tp2_r_multiple * state.initial_risk
            )
            reached = favorable >= tp2_price if is_long else favorable <= tp2_price
            if reached:
                close_qty = min(
                    state.original_qty * (cfg.tp2_close_pct / 100.0), state.remaining_qty
                )
                if close_qty > 0:
                    state.tp2_hit = True
                    state.tp2_qty_closed = close_qty
                    state.remaining_qty -= close_qty
                    state.current_sl = _tp2_lock(state)
                    pos.stop_loss = state.current_sl
                    self._partial_close(tid, bt_meta, pos, close_qty, tp2_price, bar, "TP2")

        # 4. Runner — ATR-trail the remaining qty using the favorable extreme;
        #    never loosen the stop. The trailed stop is filled by step 1 next bar.
        if state.tp2_hit and state.remaining_qty > 0:
            trail_dist = state.atr * cfg.runner_trail_atr_mult
            if is_long:
                state.runner_trail_best = max(state.runner_trail_best, favorable)
                new_sl = max(state.runner_trail_best - trail_dist, state.current_sl)
            else:
                state.runner_trail_best = min(state.runner_trail_best, favorable)
                new_sl = min(state.runner_trail_best + trail_dist, state.current_sl)
            state.current_sl = new_sl
            pos.stop_loss = new_sl

    def _partial_close(
        self, tid: str, bt_meta: dict, pos, close_qty: float,
        exit_price: float, bar: BacktestBar, reason: str,
    ) -> None:
        """#18: realize a fraction (``close_qty``) of an open position at a ladder
        price. Credits freed margin + net PnL back to the portfolio balance,
        reduces the portfolio position quantity in place, and records a partial
        BacktestTrade. The residual is closed later via ``_close_position``. Margin /
        commission accounting mirrors ``PortfolioTracker._close_position_locked`` so
        the equity curve stays consistent; the next mark-to-market refreshes peak /
        drawdown off the reduced position."""
        if close_qty <= 0:
            return

        # Exit slippage — limit fills are adjusted adversely by slippage_pct
        # (same model as _close_position).
        slippage_exit = exit_price * (self.config.slippage_pct / 100)
        if pos.direction == Direction.LONG:
            adjusted_exit = exit_price - slippage_exit
            pnl = (adjusted_exit - pos.entry_price) * close_qty
        else:
            adjusted_exit = exit_price + slippage_exit
            pnl = (pos.entry_price - adjusted_exit) * close_qty

        size_usd = pos.entry_price * close_qty
        exit_notional = adjusted_exit * close_qty
        # Partial scale-outs ARE take-profits (the TP1/TP2 ladder). When maker
        # take-profits are modelled, the EXIT leg posts as a maker limit
        # (maker_fee_pct) instead of a taker market close (commission_pct); the
        # entry leg and everything else are unchanged. OFF → byte-identical.
        if CONFIG.limit_orders.maker_take_profit_enabled:
            commission = (size_usd * (self.config.commission_pct / 100.0)
                          + exit_notional * (CONFIG.risk.maker_fee_pct / 100.0))
        else:
            commission = (size_usd + exit_notional) * (self.config.commission_pct / 100.0)
        net_pnl = pnl - commission
        # Each scaled-out leg is charged on ITS OWN notional for the span it
        # was open; the runner is charged on its own at final close, so the
        # legs do not overlap.
        _fund = funding_for_position(
            pos.direction.value, size_usd, bt_meta.get("entry_time"),
            bar.timestamp, self.config.funding_rate, self.config.market_is_perp,
            interval_sec=interval_sec_for_symbol(
                getattr(bt_meta.get("idea"), "asset", "") or getattr(pos, "symbol", "")))
        if _fund.usd is not None:
            net_pnl += _fund.usd
        lev = getattr(pos, "leverage", 1) or 1
        margin = size_usd / lev

        # Realize into the shared portfolio balance + daily PnL. Reducing
        # pos.quantity shrinks the residual's locked margin / unrealized PnL so
        # total equity is conserved across the scale-out.
        self.portfolio.balance += margin + net_pnl
        try:
            self.portfolio._record_daily_pnl(net_pnl)
        except Exception:
            pass
        pos.quantity = round(pos.quantity - close_qty, 10)
        # Accumulate banked-leg PnL so the loss-streak hook at final close sees
        # the POSITION's total realized outcome (live counts one outcome per
        # position, not per scale-out leg).
        bt_meta["banked_net_pnl"] = bt_meta.get("banked_net_pnl", 0.0) + net_pnl

        # Attribute this fill's share of entry slippage; shrink the residual's so
        # _close_position doesn't re-charge the whole entry slippage to the runner.
        orig_qty = (bt_meta["ptp_state"].original_qty if "ptp_state" in bt_meta
                    else bt_meta["original_qty"])
        per_unit_entry_slip = (bt_meta["slippage_entry"] / orig_qty) if orig_qty > 0 else 0.0
        this_entry_slip = per_unit_entry_slip * close_qty
        bt_meta["slippage_entry"] = max(0.0, bt_meta["slippage_entry"] - this_entry_slip)
        total_slippage = this_entry_slip + slippage_exit * close_qty

        idea = bt_meta["idea"]
        bt_trade = BacktestTrade(
            trade_id=tid,
            symbol=idea.asset,
            direction=idea.direction.value,
            entry_price=bt_meta["adjusted_entry"],
            exit_price=adjusted_exit,
            entry_time=bt_meta["entry_time"],
            exit_time=bar.timestamp,
            quantity=round(close_qty, 8),
            size_usd=round(size_usd, 2),
            pnl_usd=round(pnl, 2),  # gross (before commission), matches _close_position
            pnl_pct=round((pnl / size_usd * 100) if size_usd > 0 else 0, 2),
            commission_usd=round(commission, 2),
            slippage_usd=round(total_slippage, 2),
            net_pnl_usd=round(net_pnl, 2),
            funding_usd=(round(_fund.usd, 4) if _fund.usd is not None else None),
            funding_state=_fund.state,
            funding_settlements=_fund.intervals,
            exit_reason=reason,
            confidence=idea.confidence,
            risk_verdict=bt_meta["risk_verdict"],
            reasoning=idea.reasoning,
            signals_used=idea.signals_used,
            entry_regime=bt_meta.get("entry_regime", ""),
            setup=getattr(idea, "strategy_type", ""),
            signal_type=getattr(idea, "signal_type", ""),
            volume_spike_ratio=bt_meta.get("volume_spike_ratio"),
            voter_votes=entry_votes(idea),
        )
        self._trades.append(bt_trade)

        # Realized R:R for this scale-out (reward measured to the ladder fill),
        # with the quantity it closed: one position, one R (`position_rr`).
        risk_dist = abs(bt_meta["adjusted_entry"] - idea.stop_loss)
        if risk_dist > 0:
            if idea.direction == Direction.LONG:
                reward_dist = adjusted_exit - bt_meta["adjusted_entry"]
            else:
                reward_dist = bt_meta["adjusted_entry"] - adjusted_exit
            self._rr_values.append((tid, reward_dist / risk_dist, close_qty))

        audit(trade_log, f"[BT] Partial {idea.asset} {reason} qty={close_qty:.6f} PnL=${net_pnl:.2f}",
              action="backtest_partial_close", result=reason,
              data={"trade_id": tid, "pnl": net_pnl, "remaining_qty": pos.quantity})

    def _close_all_at_bar(self, bar: BacktestBar, reason: str) -> None:
        """Force-close all remaining open positions at bar close."""
        for tid in list(self._open_bt_positions.keys()):
            self._close_position(tid, bar.close, bar, reason)

    # ── Helpers ───────────────────────────────────────────────────

    def _bar_to_signal(self, bar: BacktestBar, window: list[BacktestBar]) -> MarketSignal:
        """Convert a bar + context window into a MarketSignal."""
        if len(window) >= 2:
            prev_close = window[-2].close
            change_pct = ((bar.close - prev_close) / prev_close * 100) if prev_close > 0 else 0
        else:
            change_pct = 0

        # Volume spike: compare to rolling average. Carry the RATIO too so the
        # preset volume-spike gate (BacktestConfig.volume_spike_min, e.g. the
        # "momentum hunter" > 3x rule) can filter on the same field the live
        # scanner exposes (MarketSignal.volume_spike_ratio).
        #
        # No baseline is no ratio. Five zero-volume bars, or fewer than six
        # bars, gave 0.0, which a published trade row printed as a measured
        # "no spike"; the live scanner already sends None for it. A zero
        # volume against a real average is a measured 0.0 and stays one.
        vol_ratio: float | None
        if len(window) >= 6:
            avg_vol = sum(b.volume for b in window[-6:-1]) / 5
            vol_ratio = (bar.volume / avg_vol) if avg_vol > 0 else None
            volume_spike = vol_ratio is not None and bar.volume > avg_vol * 2.0
        else:
            vol_ratio = None
            volume_spike = False

        momentum = max(min(change_pct / 10.0, 1.0), -1.0)
        if volume_spike:
            momentum = max(min(momentum * 1.3, 1.0), -1.0)

        return MarketSignal(
            symbol=self.config.symbol,
            price=bar.close,
            change_pct_24h=round(change_pct, 2),
            volume_usd_24h=round(bar.volume, 2),
            volume_spike=volume_spike,
            volume_spike_ratio=None if vol_ratio is None else round(vol_ratio, 3),
            momentum_score=round(momentum, 3),
            timestamp=bar.timestamp,
        )

    def _compile_result(self, bars: list[BacktestBar], duration: float) -> BacktestResult:
        """Compute all metrics from recorded trades and equity curve."""
        snap = self.portfolio.snapshot()
        # `trades` are the FILL rows: dollar totals below sum over them.
        # Every count, win/loss, average, streak and the profit factor reads
        # POSITIONS (audit B4-04). A position the partial-TP ladder closed in
        # three fills was three trades here, two of them winners by
        # construction, so every --honest win rate and trade count leaned
        # toward the ladder's legs.
        trades = self._trades
        held = positions(trades)

        # Basic stats
        total = len(held)
        # BT-L: treat exact-breakeven (net_pnl == 0) as neither win nor loss,
        # matching the risk engine's neutral handling. Previously net_pnl <= 0
        # counted breakeven as a loss, depressing win rate / inflating the
        # consecutive-loss streak.
        winners = [t for t in held if t.net_pnl_usd > 0]
        losers = [t for t in held if t.net_pnl_usd < 0]
        win_rate = len(winners) / total if total > 0 else 0

        # C2-40 FIX: Renamed from gross_profit/gross_loss — these values use
        # net PnL (after commission), not gross PnL. Names now match semantics.
        net_profit = sum(t.net_pnl_usd for t in winners) if winners else 0
        net_loss = abs(sum(t.net_pnl_usd for t in losers)) if losers else 0

        avg_win = (net_profit / len(winners)) if winners else 0
        avg_loss = (net_loss / len(losers)) if losers else 0
        largest_win = max((t.net_pnl_usd for t in winners), default=0)
        largest_loss = min((t.net_pnl_usd for t in losers), default=0)

        # Duration: entry to the position's final fill.
        durations = [(t.exit_time - t.entry_time).total_seconds() / 3600 for t in held]
        avg_duration = sum(durations) / len(durations) if durations else 0

        # Consecutive losses, in the order positions closed
        max_consec = 0
        current_consec = 0
        for t in held:
            if t.net_pnl_usd < 0:  # BT-L: breakeven does not extend a loss streak
                current_consec += 1
                max_consec = max(max_consec, current_consec)
            elif t.net_pnl_usd > 0:
                current_consec = 0
            # net_pnl == 0: neutral — neither extends nor resets the streak

        # Risk metrics from equity curve
        max_dd_pct = max((p.drawdown_pct for p in self._equity_curve), default=0)
        # M1 fix: compute max_dd_usd using running peak (consistent with pct calculation)
        running_peak = self.config.initial_balance
        max_dd_usd = 0.0
        for p in self._equity_curve:
            if p.equity > running_peak:
                running_peak = p.equity
            dd_usd = running_peak - p.equity
            if dd_usd > max_dd_usd:
                max_dd_usd = dd_usd

        # Profit factor.
        #
        # PF_UNDEFINED (999.99) IS A SENTINEL, NOT A SCORE. It means "this run
        # had no losing trades", so gross-loss is zero and the ratio does not
        # exist. It is emphatically NOT "an outstanding profit factor of 999".
        #
        # That distinction was lost the moment anyone averaged it. In
        # backtest_deep_results.json (2026-08-07), 9 of 485 runs — 1.9% — sat at
        # the sentinel, and a plain mean reported `avg_profit_factor: 19.17`
        # while the median run scored 0.45 and only 23% of runs were profitable
        # at all. The headline number a reader checks first said "spectacular
        # edge"; every other figure in the same summary said the strategy loses
        # money. A 30x distortion out of 2% of rows.
        #
        # Aggregate with backtest.metrics.profit_factor_summary, which excludes
        # the sentinel from the mean, reports the MEDIAN as the headline (this
        # is a ratio — means of ratios mislead even without sentinels), and
        # states the undefined count separately rather than folding it in.
        profit_factor = (net_profit / net_loss) if net_loss > 0 else (PF_UNDEFINED if net_profit > 0 else 0)

        # Sharpe, Sortino, Calmar from equity curve returns
        sharpe = self._compute_sharpe()
        sortino = self._compute_sortino()
        total_return = ((snap.equity_usd - self.config.initial_balance) /
                        self.config.initial_balance * 100)
        # BT-L: Calmar conventionally uses the ANNUALIZED return, not the raw
        # period return — otherwise it isn't comparable across different backtest
        # lengths. Annualize linearly over the equity-curve span (consistent with
        # the Sharpe annualization style above).
        annualized_return = total_return
        if len(self._equity_curve) >= 2:
            span_seconds = (self._equity_curve[-1].timestamp
                            - self._equity_curve[0].timestamp).total_seconds()
            if span_seconds > 0:
                annualized_return = total_return * (365.25 * 24 * 3600) / span_seconds
        calmar = (annualized_return / max_dd_pct) if max_dd_pct > 0 else 0

        # Commission and slippage totals
        total_comm = sum(t.commission_usd for t in trades)
        total_slip = sum(t.slippage_usd for t in trades)

        # Average R:R -- realized at close, one R per position (`position_rr`)
        rr = position_rr(self._rr_values)
        avg_rr = sum(rr) / len(rr) if rr else 0

        # Date range
        start_date = bars[0].timestamp.strftime("%Y-%m-%d") if bars else ""
        end_date = bars[-1].timestamp.strftime("%Y-%m-%d") if bars else ""

        return BacktestResult(
            symbol=self.config.symbol,
            timeframe=self.config.timeframe,
            start_date=start_date,
            end_date=end_date,
            initial_balance=self.config.initial_balance,
            commission_pct=self.config.commission_pct,
            slippage_pct=self.config.slippage_pct,
            final_equity=round(snap.equity_usd, 2),
            total_return_pct=round(total_return, 2),
            total_pnl=round(sum(t.pnl_usd for t in trades), 2),
            total_commission=round(total_comm, 2),
            total_slippage=round(total_slip, 2),
            # UNPRICED WINS over the run: a total that is the sum of some
            # priced positions and some unpriced ones is a partial sum printed
            # as a whole, which is the shape CLAUDE.md tabulates. `combine`
            # owns that rule so no reader re-derives it.
            total_funding=(
                round(sum(t.funding_usd or 0.0 for t in trades), 4)
                if funding_combine([t.funding_state for t in trades]) != "unpriced"
                else None),
            funding_state=funding_combine([t.funding_state for t in trades]),
            net_pnl=round(sum(t.net_pnl_usd for t in trades), 2),
            total_trades=total,
            total_fills=len(trades),
            winning_trades=len(winners),
            losing_trades=len(losers),
            win_rate=round(win_rate, 4),
            avg_win_usd=round(avg_win, 2),
            avg_loss_usd=round(avg_loss, 2),
            largest_win_usd=round(largest_win, 2),
            largest_loss_usd=round(largest_loss, 2),
            avg_trade_duration_hours=round(avg_duration, 2),
            max_drawdown_pct=round(max_dd_pct, 2),
            max_drawdown_usd=round(max_dd_usd, 2),
            max_consecutive_losses=max_consec,
            profit_factor=round(profit_factor, 2),
            sharpe_ratio=round(sharpe, 2),
            sortino_ratio=round(sortino, 2),
            calmar_ratio=round(calmar, 2),
            risk_reward_avg=round(avg_rr, 2),
            total_signals_generated=self._signals_generated,
            total_ideas_generated=self._ideas_generated,
            total_ideas_rejected_risk=self._ideas_rejected_risk,
            total_ideas_rejected_confidence=self._ideas_rejected_confidence,
            total_ideas_rejected_preset=self._ideas_rejected_preset,
            # The three ways an ARMED setup ends without a fill. `_et_armed`
            # itself is deliberately NOT reported: an arming that later FIRED
            # became a trade, so publishing the arming count beside the trade
            # count would double-count it. What a reader needs is the number of
            # ideas that left the pipeline here, which is exactly these three.
            total_ideas_timing_unfilled=(
                self._et_disarmed_invalidated
                + self._et_disarmed_expired
                + len(self._armed_setups)),
            total_entries_pending_at_end=(
                (1 if self._pending_entry is not None else 0)
                + (1 if self._pending_ma is not None else 0)
                + len(self._pending_limits)),
            # RC-2026-018 honesty fields. A run that does not say how many
            # entries never filled cannot be told apart from one where they
            # all did — which is exactly the state this engine was in.
            total_limits_filled=self._limits_filled,
            total_limits_filled_same_bar=self._limits_filled_same_bar,
            total_limits_expired=self._limits_expired,
            total_limits_cancelled_drift=self._limits_cancelled_drift,
            total_entries_skipped_random=self._entries_skipped_random,
            lesson_controls=dict(self._lesson_counts),
            # The portfolio loop compiles through its first engine, whose
            # risk engine is the one every symbol shares, so this is the
            # whole run's count on both loops.
            breaker_trips=int(self.risk.stats["circuit_breaker_trips"]),
            breaker_reset_bars=int(self.config.breaker_reset_bars),
            rejections_by_gate=dict(self._rejections_by_gate),
            stateful_rejections=sum(
                c for g, c in self._rejections_by_gate.items()
                if g in STATEFUL_RISK_GATES),
            # Projected LLM cost (when use_llm=False, estimate from signal count)
            projected_llm_cost_usd=round(self._signals_generated * CONFIG.llm.est_cost_per_analysis, 4),
            est_cost_per_analysis=CONFIG.llm.est_cost_per_analysis,
            net_pnl_after_projected_cost=round(
                sum(t.net_pnl_usd for t in trades) - (self._signals_generated * CONFIG.llm.est_cost_per_analysis), 2
            ),
            trades=trades,
            equity_curve=self._equity_curve,
            duration_seconds=round(duration, 2),
            bars_processed=len(bars),
            # Fix L: snapshot effective risk + analyzer config for reproducibility
            effective_config={
                "risk": {
                    "max_position_pct": CONFIG.risk.max_position_pct,
                    "min_confidence": CONFIG.risk.min_confidence,
                    "min_risk_reward": CONFIG.risk.min_risk_reward,
                    "max_daily_loss_pct": CONFIG.risk.max_daily_loss_pct,
                    "max_drawdown_pct": CONFIG.risk.max_drawdown_pct,
                    "volatility_guard_atr_pct": CONFIG.risk.volatility_guard_atr_pct,
                    "max_open_positions": CONFIG.risk.max_open_positions,
                    "max_consecutive_losses": CONFIG.risk.max_consecutive_losses,
                },
                "analyzer": {
                    "llm_weight": CONFIG.analyzer.llm_weight,
                    "confluence_weight": CONFIG.analyzer.confluence_weight,
                    "sl_atr_mult_default": CONFIG.analyzer.sl_atr_mult_default,
                    "tp_atr_mult_default": CONFIG.analyzer.tp_atr_mult_default,
                    "sl_atr_mult_trending": CONFIG.analyzer.sl_atr_mult_trending,
                    "tp_atr_mult_trending": CONFIG.analyzer.tp_atr_mult_trending,
                },
                "backtest": {
                    "use_llm": self.config.use_llm,
                    "lookback_size": self.config.lookback_size,
                    "scan_interval": self.config.scan_interval,
                },
            },
        )

    def _compute_sharpe(self, risk_free_rate: float = 0.04) -> float:
        """Annualized Sharpe ratio from equity curve.
        Computes annualization factor from actual observation frequency,
        not a hardcoded 2190."""
        if len(self._equity_curve) < 2:
            return 0.0
        equities = [p.equity for p in self._equity_curve]
        returns = np.diff(equities) / equities[:-1]
        # BT-L: sample stddev (ddof=1) is the unbiased estimator for a sample of
        # period returns; population stddev (ddof=0) understates variance and
        # overstates Sharpe. Needs >= 2 observations.
        if len(returns) < 2:
            return 0.0
        std = np.std(returns, ddof=1)
        if std == 0:
            return 0.0
        # Compute actual periods per year from timestamps
        ts = [p.timestamp for p in self._equity_curve]
        total_seconds = (ts[-1] - ts[0]).total_seconds()
        if total_seconds <= 0:
            return 0.0
        observations = len(returns)
        seconds_per_obs = total_seconds / observations
        periods_per_year = (365.25 * 24 * 3600) / seconds_per_obs if seconds_per_obs > 0 else 2190
        excess = np.mean(returns) - risk_free_rate / periods_per_year
        return float(excess / std * np.sqrt(periods_per_year))

    def _compute_sortino(self, risk_free_rate: float = 0.04) -> float:
        """Annualized Sortino ratio (downside deviation only).
        Uses actual observation frequency for annualization."""
        if len(self._equity_curve) < 2:
            return 0.0
        equities = [p.equity for p in self._equity_curve]
        returns = np.diff(equities) / equities[:-1]
        if len(returns) < 2:
            return 0.0
        downside = returns[returns < 0]
        # BT-L: sample stddev (ddof=1); needs >= 2 downside observations.
        if len(downside) < 2:
            return 0.0
        dstd = np.std(downside, ddof=1)
        if dstd == 0:
            return 0.0
        # Compute actual periods per year from timestamps
        ts = [p.timestamp for p in self._equity_curve]
        total_seconds = (ts[-1] - ts[0]).total_seconds()
        if total_seconds <= 0:
            return 0.0
        observations = len(returns)
        seconds_per_obs = total_seconds / observations
        periods_per_year = (365.25 * 24 * 3600) / seconds_per_obs if seconds_per_obs > 0 else 2190
        excess = np.mean(returns) - risk_free_rate / periods_per_year
        return float(excess / dstd * np.sqrt(periods_per_year))


# ── Walk-Forward Backtest ──────────────────────────────────────────

from pydantic import BaseModel as PydanticBaseModel
from pydantic import Field as PydanticField


class WalkForwardResult(PydanticBaseModel):
    """Results of a walk-forward backtest with train/test splits."""
    folds: list[dict] = PydanticField(default_factory=list)
    aggregate_train_return: float = 0.0
    aggregate_test_return: float = 0.0
    train_test_gap: float = 0.0  # positive = overfitting indicator
    consistency_score: float = 0.0  # % of folds where test is profitable
    confidence_calibration: list[dict] = PydanticField(default_factory=list)


async def walk_forward_backtest(
    bars: list[BacktestBar],
    config: BacktestConfig,
    n_folds: int = 3,
    train_ratio: float = 0.7,
) -> WalkForwardResult:
    """
    Walk-forward backtest: split data into N folds, each with a train and test period.
    Trains on the first portion and validates on the unseen remainder.
    This detects overfitting by comparing train vs test performance.
    """
    total_bars = len(bars)
    fold_size = total_bars // n_folds
    if fold_size < 200:
        # Need at least 200 bars per fold (100 lookback + 100 tradeable)
        n_folds = max(1, total_bars // 200)
        fold_size = total_bars // n_folds if n_folds > 0 else total_bars

    folds = []
    confidence_buckets: dict[str, dict] = {}  # bucket -> {total, wins}

    for fold_idx in range(n_folds):
        start = fold_idx * fold_size
        end = min(start + fold_size, total_bars)
        fold_bars = bars[start:end]

        split_point = int(len(fold_bars) * train_ratio)
        # LB-3 FIX: Embargo gap must exclude bars from BOTH train and test
        # to prevent lookahead contamination. Previously only test was shifted.
        embargo = min(50, max(10, len(fold_bars) // 10))
        train_bars = fold_bars[:split_point - embargo]  # stop before embargo zone
        test_bars = fold_bars[split_point + embargo:]    # start after embargo zone

        # Run train period
        train_engine = BacktestEngine(config)
        train_result = await train_engine.run(train_bars)
        train_engine.cleanup()  # W6 FIX: prevent temp directory leak

        # Run test period
        test_engine = BacktestEngine(config)
        test_result = await test_engine.run(test_bars)
        test_engine.cleanup()  # W6 FIX: prevent temp directory leak

        # Collect confidence calibration data from test trades
        for trade in test_result.trades:
            bucket = _confidence_bucket(trade.confidence)
            if bucket not in confidence_buckets:
                confidence_buckets[bucket] = {"total": 0, "wins": 0, "sum_conf": 0.0}
            confidence_buckets[bucket]["total"] += 1
            if trade.net_pnl_usd > 0:
                confidence_buckets[bucket]["wins"] += 1
            confidence_buckets[bucket]["sum_conf"] += trade.confidence

        folds.append({
            "fold": fold_idx + 1,
            "train_bars": len(train_bars),
            "test_bars": len(test_bars),
            "train_return_pct": train_result.total_return_pct,
            "test_return_pct": test_result.total_return_pct,
            "train_win_rate": train_result.win_rate,
            "test_win_rate": test_result.win_rate,
            "train_trades": train_result.total_trades,
            "test_trades": test_result.total_trades,
            "train_sharpe": train_result.sharpe_ratio,
            "test_sharpe": test_result.sharpe_ratio,
            "train_max_dd": train_result.max_drawdown_pct,
            "test_max_dd": test_result.max_drawdown_pct,
        })

    # Aggregate metrics
    train_returns = [f["train_return_pct"] for f in folds]
    test_returns = [f["test_return_pct"] for f in folds]
    avg_train = sum(train_returns) / len(train_returns) if train_returns else 0
    avg_test = sum(test_returns) / len(test_returns) if test_returns else 0
    profitable_tests = sum(1 for r in test_returns if r > 0)
    consistency = profitable_tests / len(test_returns) if test_returns else 0

    # Confidence calibration table
    calibration = []
    for bucket in sorted(confidence_buckets.keys()):
        data = confidence_buckets[bucket]
        actual_wr = data["wins"] / data["total"] if data["total"] > 0 else 0
        avg_conf = data["sum_conf"] / data["total"] if data["total"] > 0 else 0
        calibration.append({
            "bucket": bucket,
            "avg_confidence": round(avg_conf, 3),
            "actual_win_rate": round(actual_wr, 3),
            "trades": data["total"],
            "gap": round(avg_conf - actual_wr, 3),  # positive = overconfident
        })

    return WalkForwardResult(
        folds=folds,
        aggregate_train_return=round(avg_train, 2),
        aggregate_test_return=round(avg_test, 2),
        train_test_gap=round(avg_train - avg_test, 2),
        consistency_score=round(consistency, 2),
        confidence_calibration=calibration,
    )


def _confidence_bucket(confidence: float) -> str:
    """Bin confidence into 10% buckets for calibration analysis."""
    if confidence < 0.5:
        return "0.00-0.49"
    elif confidence < 0.6:
        return "0.50-0.59"
    elif confidence < 0.7:
        return "0.60-0.69"
    elif confidence < 0.8:
        return "0.70-0.79"
    elif confidence < 0.9:
        return "0.80-0.89"
    else:
        return "0.90-1.00"
