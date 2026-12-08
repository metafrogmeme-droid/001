"""
RUNECLAW Backtest Data Models -- Pydantic schemas for backtesting.
Extends the core models with backtest-specific structures.
"""

from __future__ import annotations

from datetime import datetime
from bot.compat import UTC
from typing import Optional
from pydantic import BaseModel, Field


class BacktestConfig(BaseModel):
    """Configuration for a single backtest run."""
    symbol: str = "BTC/USDT"
    timeframe: str = "1h"
    start_date: Optional[str] = None       # ISO format, e.g. "2025-01-01"
    end_date: Optional[str] = None
    initial_balance: float = 10_000.0
    commission_pct: float = 0.1            # 0.1% per trade (Bitget taker fee)
    slippage_pct: float = 0.05             # 0.05% simulated slippage
    # Funding is a cost the frozen benchmarks cannot carry: `data_loader` loads
    # OHLCV only, and a backtest symbol ("BTC/USDT") has no ccxt `:SETTLE`
    # suffix to read perp-ness from — `csf.market_is_perp` answers False for
    # every one of them. So both are STATED, and unstated is `unpriced` rather
    # than a zero: a default of 0.0 here is the `funding: "0"` shape
    # `bot/proofofpnl/csf.py` records as "an unmeasured cost rendered as a
    # measured zero". See `bot/backtest/funding.py`.
    #: Per-settlement funding rate as a FRACTION (0.0001 = 1bp). None = unpriced.
    funding_rate: Optional[float] = None
    #: Whether this market pays funding at all. None = not stated = unpriced.
    market_is_perp: Optional[bool] = None
    max_position_pct: float = 2.0          # matches live risk config
    max_open_positions: int = 5
    # The leverage every backtest fill is opened at. The gate's size is a
    # MARGIN everywhere a position is opened: the live executor places
    # `size_usd * leverage / price` contracts and the engine's practice fill
    # opens the paper book at CONFIG.exchange.default_leverage (5x), both
    # lowered by the idea's margin-risk cap. The backtest opened at
    # PortfolioTracker's default of 1 -- size as the whole notional -- so the
    # frozen record measures a bot risking a fifth of what live risks per
    # trade. The default STAYS 1 so the record on file reproduces line for
    # line; `--leverage 5` is the arm that measures what live places, and
    # docs/FROZEN_BENCHMARK.md records both. A fill below 1x is no fill.
    leverage: int = Field(default=1, ge=1)
    # Extra minimum-confidence entry gate applied ON TOP of the analyzer's
    # per-strategy floors. 0.0 = no extra gate (the default — entries are governed
    # by the analyzer/risk thresholds, unchanged). The walk-forward optimizer
    # (--wf-optimize) sweeps this to find the entry cutoff that generalizes OOS,
    # so it must actually filter trades; the engine honors it in _evaluate_bar.
    confidence_threshold: float = 0.0
    # Preset entry gates (marketplace Strategy-Agent scorecards / replay). All
    # default OFF (None/"") — an unset gate is a strict no-op, so existing runs
    # stay byte-identical. When set they mirror the live RunStrategySkill preset
    # filters so a NAMED agent backtests with its real entry semantics:
    #   volume_spike_min — require the bar's volume/rolling-avg ratio >= this.
    #     The 2× boolean spike flag does not pass a higher minimum. "momentum
    #     hunter" is vol spike > 3x.
    #   regime_filter — only enter when the analyzer's per-symbol regime equals
    #     this (e.g. "TREND_DOWN" for "dip sniper", "TREND_UP" for momentum).
    #   rsi_max — a LONG enters only when RSI(14) over the window is <= this
    #     (the capitulation dip). A SHORT is not that dip, so the bound does
    #     not apply to it.
    #   rsi_min — only enter when RSI(14) is >= this. Dip Sniper uses it so a
    #     downtrend short stands aside while RSI is still at capitulation
    #     (the oversold print that bounces into the stop).
    #   direction — "long_only" / "short_only" (also "LONG" / "SHORT"). Empty
    #     admits either side. Momentum Hunter is long_only: a short during the
    #     spike is the fade the preset does not take.
    volume_spike_min: Optional[float] = None
    regime_filter: str = ""
    rsi_max: Optional[float] = None
    rsi_min: Optional[float] = None
    direction: str = ""
    # Exit geometry a named preset states in ATR multiples. None leaves the
    # analyzer's own stop and target. Set, they replace those levels from
    # the backtest window's ATR before the risk gate sees the idea, so the
    # number includes the multiple. An unreadable ATR does not invent one.
    sl_atr_mult: Optional[float] = None
    tp_atr_mult: Optional[float] = None
    # Timeframe-variant measurement controls
    # (docs/research/prereg/timeframe_variants_2026-10). All OFF by default, so
    # a run without them is unchanged; none of them reaches the live bot.
    #   setup_only — keep only ideas whose strategy_type equals this ("scalp").
    #   swing_stop_tf — "4h": a swing idea's stop and target are the swing ATR
    #     multiples of that timeframe's ATR(14) over closed groups. The risk
    #     gate sizes from the stop, so a wider stop is a smaller position.
    #   daily_trend_days — N > 0: a LONG only while the symbol's last closed
    #     daily close is above its N-day close mean, a SHORT only below it;
    #     fewer than N closed days is no reading and no entry.
    #   mtf_scaled_history — resample the 15m/1h/4h/1d context from as many
    #     base bars as 200 groups need, so a 5m run sees the context live has.
    setup_only: str = ""
    swing_stop_tf: str = ""
    daily_trend_days: int = 0
    #   btc_regime_days — N > 0: an entry only while BTC's last daily bar
    #     CLOSED by the deciding bar's close is above the mean of its last N
    #     closed daily closes (a SHORT only below), read off the frozen daily
    #     snapshot ``btc_regime_dataset``. Fewer than N closed days, or a
    #     snapshot that does not read, admits nothing
    #     (docs/research/prereg/long_regime_2026-11).
    btc_regime_days: int = 0
    btc_regime_dataset: str = ""
    mtf_scaled_history: bool = False
    # Preset-revision lesson controls (docs/research/prereg/preset_revision_2026-12).
    # All OFF by default, so a run without them is unchanged; none of them
    # reaches the live bot or the v2.1 bot.
    #   trend_4h — an entry only on the side of the symbol's own 4h trend, read
    #     the way the v2.1 recipe reads it (`bot/core/v21/indicators.trend_side`
    #     over the closed 4h candles its feed keeps). Unknown is no entry.
    #   pair_trend_days — N > 0: an entry, on either side, only while the
    #     symbol's last closed daily close is above its close N days before.
    #     Fewer than N + 1 closed days is no reading and no entry.
    #   stop_cap_atr / stop_cap_pct — a stop no farther from the entry than K
    #     ATRs or P percent of the entry, whichever is nearer. A nearer stop is
    #     left alone. With K set, an ATR that cannot be read is no entry.
    #   max_stops_per_day — N > 0: once N of the book's positions have closed
    #     at their original stop ("SL") in one UTC day, no entry decided later
    #     that day. Only the backtest reads it.
    #   maker_at_open — an entry queued for the next open fills there as a
    #     maker: no slippage and the maker rate. An upper bound on what a
    #     post-only entry saves, since a bar cannot say whether it would fill.
    trend_4h: bool = False
    pair_trend_days: int = 0
    stop_cap_atr: Optional[float] = None
    stop_cap_pct: Optional[float] = None
    max_stops_per_day: int = 0
    maker_at_open: bool = False
    #   target_r_after_gate — K > 0: AFTER the risk gate approves an idea on
    #     its own levels, its target becomes K times its stop distance from
    #     entry; the stop is unchanged. None is unchanged. Only the single-exit
    #     model reads the target: under the partial-TP ladder (`--honest`) it
    #     moves no exit, and a fill opening past it is rejected, so it acts as
    #     an entry filter (docs/research/prereg/closer_target_2026-10/REPORT.md).
    target_r_after_gate: Optional[float] = None
    #   fold_history_bars — N > 0: each walk-forward fold's engines also read
    #     up to N bars that precede the fold's slice, as context only (the
    #     history live has); they are never traded. 0 is unchanged.
    fold_history_bars: int = 0
    # Closed-bar moving-average trend. All default OFF. When fast and slow are
    # set, that preset's book is the relationship itself: long when the fast
    # average is above the slow average, short when it is below, flat when
    # either average cannot be read. A held side reverses only when the
    # relationship changes. The house analyzer, its stops, and the risk gate
    # do not size or exit this book. ``ma_timeframe`` empty means the run's
    # own bars; a coarser value is resampled and a trailing unfinished group
    # is dropped. ``ma_symbols`` empty allows no market.
    ma_fast: Optional[int] = None
    ma_slow: Optional[int] = None
    ma_timeframe: str = ""
    ma_symbols: str = ""
    ma_target_weight: Optional[float] = None
    ma_max_gross_leverage: Optional[float] = None
    ma_utilization: Optional[float] = None
    # The signal's stated confidence. Not an entry gate. None does not open.
    ma_signal_confidence: Optional[float] = None
    # The Limit Entry Scanner (`bot/core/limit_scanner.py`). Empty runs the
    # house analyzer. "limit_entry" runs the scanner in its place: one pass
    # per closed bar across the whole universe, at most one resting limit a
    # pass, through the same risk gate. ``scanner_config`` holds the preset's
    # own numbers, read by `params_from_preset`. A portfolio run only: the
    # scanner ranks a universe, and one symbol is not one.
    scanner: str = ""
    scanner_config: dict = Field(default_factory=dict)
    # Entry fill convention (audit fix #15). "next_open" (the default) queues
    # the approved idea and fills at the NEXT bar's open. "close" fills a
    # market order at the signal bar's close. "live" (--as-live) rests a limit
    # from the next bar and fills a market idea at the next open. A large gap
    # between modes means the measured edge lives in the fill, not the signal.
    fill_mode: str = "next_open"            # "close" | "next_open" | "live" (--as-live)
    # Close mode used to fill a limit when the SIGNAL bar's own range touched
    # it. That touch is before the order existed. Off (the default): a
    # close-mode limit rests from the next bar, the same rule live uses. Set
    # true to restore the same-bar fill.
    same_bar_limit_fill: bool = False
    # Resting-limit realism. All off: a touch fills, which is the historical
    # model. Set, a fill needs a trade-through, a queue haircut, or a reclaim,
    # and the decision reads only the bar it is handed. See limit_fill.py.
    limit_through_bp: Optional[float] = None
    limit_queue_p: Optional[float] = None
    limit_queue_sure_bp: Optional[float] = None
    limit_maker_entry: bool = False
    limit_reclaim: bool = False
    # Measurement only, off by default: drop this share of approved entries
    # before they are queued, by a draw that depends only on the symbol, the bar
    # and the seed. It is the control for asking whether a fill model (a resting
    # limit that fills a fraction of its orders) selects better trades or only
    # fewer: the same share skipped at random, with market fills.
    # Measurement only, off by default: a resting limit that fills is charged the
    # run's taker commission and entry slippage instead of the maker rate with no
    # slippage. The fills themselves are unchanged, so an A/B against the same
    # run without it isolates what the maker entry saves in cost from what the
    # limit's fill selection does.
    limit_fills_pay_taker: bool = False
    entry_skip_p: Optional[float] = None
    entry_skip_seed: int = 0
    # Auto-reset a tripped circuit breaker after this many bars (0 = never,
    # the default — breaker halts are preserved exactly like live). A
    # drawdown/streak trip normally requires MANUAL reset; in a months-long
    # unattended backtest one early losing streak otherwise halts trading for
    # the remainder of the run, so the result measures the halt rather than
    # the strategy. Set e.g. 24 (a day of 1h bars) to measure strategy edge
    # with an operator assumed to reset the breaker daily.
    breaker_reset_bars: int = 0
    use_llm: bool = False                  # default: rule-based for reproducibility
    # Deterministic backtest parity: replay recorded LLM theses
    # (data/learning/llm_calibration.jsonl) so the run exercises the live blended
    # path with no network. Takes precedence over use_llm. Default OFF preserves
    # the rule-based default.
    use_recorded_llm: bool = False
    recorded_llm_path: str = "data/learning/llm_calibration.jsonl"
    # Deep-audit #17: replay shadow-recorded order-flow snapshots so the backtest
    # exercises the SAME microstructure path live runs (smart-money voter,
    # order-flow confluence/veto, funding haircut) instead of order_flow=None.
    # Default OFF → analyzer runs without order flow, identical to today.
    use_recorded_order_flow: bool = False
    recorded_order_flow_path: str = "data/learning/order_flow_snapshots.jsonl"
    lookback_size: int = 100               # bars needed for indicator calculation
    scan_interval: int = 4                 # check for signals every N bars


class BacktestBar(BaseModel):
    """A single OHLCV bar for replay."""
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    symbol: str = "BTC/USDT"


class BacktestTrade(BaseModel):
    """Record of a single trade during a backtest."""
    trade_id: str
    symbol: str
    direction: str                         # "LONG" or "SHORT"
    entry_price: float
    exit_price: float
    entry_time: datetime
    exit_time: datetime
    quantity: float
    size_usd: float
    pnl_usd: float
    pnl_pct: float
    commission_usd: float
    slippage_usd: float
    #: pnl - commission - funding. Slippage is baked into the entry/exit
    #: prices; funding is subtracted only when it was priced.
    net_pnl_usd: float
    #: Signed as a P&L adjustment: negative paid, positive received.
    #: None when `funding_state` is "unpriced" — never 0.0 for it.
    funding_usd: Optional[float] = None
    funding_state: str = "unpriced"        # unpriced/not_perp/no_settlement/charged
    funding_settlements: Optional[int] = None
    exit_reason: str                        # "SL", "TP", "END_OF_DATA"
    confidence: float
    risk_verdict: str                       # "APPROVED" or "REJECTED"
    reasoning: str = ""
    signals_used: list[str] = Field(default_factory=list)
    entry_regime: str = ""                   # market regime at entry (attribution)
    setup: str = ""                          # strategy_type: scalp/intraday/swing/position
    signal_type: str = ""                    # momentum_confluence / vwap_reversion / ...
    # Bar volume / rolling average at the entry signal. None when the bar
    # did not carry a ratio — not 0, which is a real "no spike" reading.
    volume_spike_ratio: Optional[float] = None
    #: Each voter's ``[name, vote, weight]`` at entry, read off the idea's
    #: ``_confluence_votes``: what the voter-weight learner fits on. None when
    #: the analyzer recorded no breakdown, not an empty vote.
    voter_votes: Optional[list] = None


class EquityPoint(BaseModel):
    """Single point on the equity curve."""
    timestamp: datetime
    equity: float
    drawdown_pct: float
    open_positions: int


class BacktestResult(BaseModel):
    """Complete output of a backtest run."""
    # Config
    symbol: str
    timeframe: str
    start_date: str
    end_date: str
    initial_balance: float
    commission_pct: float
    slippage_pct: float

    # Performance
    final_equity: float
    total_return_pct: float
    total_pnl: float
    total_commission: float
    total_slippage: float
    #: None when the run is "unpriced". A run mixing priced and unpriced
    #: positions is unpriced whole: a partial sum printed as a total is
    #: the shape CLAUDE.md tabulates.
    total_funding: Optional[float] = None
    funding_state: str = "unpriced"
    net_pnl: float

    # Trade stats. A trade is a POSITION (audit B4-04): every fill the
    # partial-TP ladder made of it is one row in `trades` and one in
    # `total_fills`, and one position here.
    total_trades: int
    #: The fill rows behind `total_trades`. None when the producer did not
    #: count them, which is not "no fills".
    total_fills: Optional[int] = None
    winning_trades: int
    losing_trades: int
    win_rate: float
    avg_win_usd: float
    avg_loss_usd: float
    largest_win_usd: float
    largest_loss_usd: float
    avg_trade_duration_hours: float

    # Risk stats
    max_drawdown_pct: float
    max_drawdown_usd: float
    max_consecutive_losses: int
    profit_factor: float                    # gross profit / gross loss
    sharpe_ratio: float                     # annualized, using hourly returns
    sortino_ratio: float                    # downside deviation only
    calmar_ratio: float                     # annual return / max drawdown
    risk_reward_avg: float

    # Rejection stats
    total_signals_generated: int
    total_ideas_generated: int
    total_ideas_rejected_risk: int
    total_ideas_rejected_confidence: int

    # THE STAGES THAT WERE COUNTED AND NEVER REPORTED.
    #
    # The engine already tracked all of these; none of them reached this model,
    # so no surface could show them. The /backtest card therefore printed
    # Ideas 55 and Risk Reject 26 next to 15 trades — a reader does that
    # subtraction, gets 29, and has nothing telling them where 14 ideas went.
    #
    # `timing_unfilled` is the sum of the three ways an entry-timing ARMED setup
    # ends without a fill: its stop was touched while waiting (invalidated), it
    # timed out (expired), or the run ended with it still armed. Armings that
    # FIRED are not here — they became trades and are counted as such.
    total_ideas_rejected_preset: int = 0
    total_ideas_timing_unfilled: int = 0
    total_entries_pending_at_end: int = 0
    # The circuit breaker over the run: how many times it opened, from any cause
    # (`RiskEngine.stats["circuit_breaker_trips"]`, the risk engine's own
    # count), and the reset the run modelled (`breaker_reset_bars`, 0 = never,
    # as live). A figure measured with an operator's reset modelled says so
    # beside itself; one measured without it says how often it halted.
    breaker_trips: int = 0
    breaker_reset_bars: int = 0
    # RC-2026-018. The limit-entry lifecycle, reported because the number that
    # NEVER filled is what tells a strategy's edge apart from its fill
    # assumption. The engine used to book every limit at its own price on the
    # signal bar, so these four were structurally 0/0/0/0 and unmeasurable.
    #
    # `filled_same_bar` is broken out because it carries a weaker claim than
    # the rest: the signal bar's range reached the level, but bar data cannot
    # say whether it did so before or after the signal. A run where most fills
    # are same-bar is one to read carefully.
    total_limits_filled: int = 0
    total_limits_filled_same_bar: int = 0
    total_limits_expired: int = 0
    total_limits_cancelled_drift: int = 0
    total_entries_skipped_random: int = 0
    # The preset-revision lesson controls: entries each one held back
    # ("trend_4h", "pair_trend_days", "stops_per_day") and stops it capped
    # ("stop_capped"). Empty when no control was set or none acted.
    lesson_controls: dict = Field(default_factory=dict)

    # Per-gate risk-rejection tally (gate name -> count) so an A/B diff can SEE
    # which gates diverged. `stateful_rejections` sums the path-dependent gates
    # (breaker / governor / loss-streak / cooldown / daily-loss / drawdown) whose
    # firing depends on prior-trade outcomes — divergence there means an A/B
    # metric change came from a different trade SET, not the parameter under test.
    rejections_by_gate: dict = Field(default_factory=dict)
    stateful_rejections: int = 0

    # Projected operating costs (when use_llm=False, estimated from signal count)
    projected_llm_cost_usd: float = 0.0
    est_cost_per_analysis: float = 0.0
    net_pnl_after_projected_cost: float = 0.0

    # Data
    trades: list[BacktestTrade] = Field(default_factory=list)
    equity_curve: list[EquityPoint] = Field(default_factory=list)

    # Metadata
    duration_seconds: float = 0.0
    bars_processed: int = 0
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))

    # Effective config snapshot for reproducibility (fix L)
    effective_config: dict = Field(default_factory=dict)

    # Data provenance (deep-audit medium): make a saved result self-describing so
    # a synthetic-fallback run is never mistaken for a real backtest. data_source
    # is one of "csv" | "bitget_real" | "synthetic" | "synthetic_fallback";
    # used_synthetic is True for the latter two. Stamped by the runner.
    used_synthetic: bool = False
    data_source: str = "unknown"
