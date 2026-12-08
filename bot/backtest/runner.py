"""
RUNECLAW Backtest Runner -- standalone CLI for running backtests.

Usage:
    python -m bot.backtest.runner                          # synthetic data, defaults
    python -m bot.backtest.runner --symbol BTC/USDT --bars 1440
    python -m bot.backtest.runner --csv data/btc_1h.csv
    python -m bot.backtest.runner --fetch --symbol SOL/USDT --limit 500
    python -m bot.backtest.runner --seed 123 --volatility 0.02
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from bot.backtest.benchmark_record import code_sha as _code_sha
from bot.backtest.benchmark_record import profit_factor
from bot.backtest.data_loader import DataLoader
from bot.backtest.engine import BacktestEngine
from bot.backtest.funding import funding_figure, funding_note
from bot.backtest.models import BacktestConfig
from bot.backtest.positions import positions
from bot.formatters.money import signed_usd
from bot.utils.paths import state_path


def _format_result_summary(result) -> str:
    """Format a BacktestResult as a human-readable report."""
    trades = result.trades

    # Trade log table
    trade_lines = []
    for i, t in enumerate(trades[:20], 1):  # cap at 20 for display
        marker = "+" if t.net_pnl_usd > 0 else "-"
        trade_lines.append(
            f"  {i:>3}. {t.direction:>5} {t.symbol:<12} "
            f"entry=${t.entry_price:>10,.2f}  exit=${t.exit_price:>10,.2f}  "
            f"PnL={marker}${abs(t.net_pnl_usd):>8,.2f}  "
            f"reason={t.exit_reason:<12} conf={t.confidence:.0%}  "
            f"dur={t.exit_time - t.entry_time}"
        )
    if len(trades) > 20:
        trade_lines.append(f"  ... and {len(trades) - 20} more fills")

    # Equity curve sparkline (terminal-safe)
    sparkline = _ascii_equity_curve(result.equity_curve)

    # Gate-rejection breakdown. STATEFUL gates (breaker/governor/loss-streak/…)
    # are path-dependent on prior-trade outcomes, so a diff there between two
    # A/B runs means they took a different trade SET — the metric change is
    # trade-selection drift, not the parameter under test. Flag them with ⚠.
    from bot.backtest.engine import STATEFUL_RISK_GATES
    gate_items = sorted((getattr(result, "rejections_by_gate", None) or {}).items(),
                        key=lambda kv: (-kv[1], kv[0]))
    if gate_items:
        _gl = []
        for gate, cnt in gate_items:
            flag = " ⚠ stateful (path-dependent)" if gate in STATEFUL_RISK_GATES else ""
            _gl.append(f"    {gate:<22} {cnt:>4}{flag}")
        _sr = getattr(result, "stateful_rejections", 0)
        _gl.append(f"    {'—' * 22}")
        _gl.append(f"    stateful total        {_sr:>4}  "
                   f"(if this differs across an A/B, the runs are NOT comparable)")
        gate_rejections = "\n".join(_gl)
    else:
        gate_rejections = "    (no risk rejections)"

    # Funding: the column is three-valued and the sentence under the block
    # only says something when it needs to. A scorecard that prints a net with
    # no funding row reads as a complete net — see `bot/backtest/funding.py`.
    _fstate = getattr(result, "funding_state", "unpriced")
    _ftotal = getattr(result, "total_funding", None)
    _fund_fig = funding_figure(_fstate, _ftotal)
    _fund_note = funding_note(_fstate, _ftotal)

    return f"""
╔══════════════════════════════════════════════════════════════════════════╗
║                    RUNECLAW BACKTEST REPORT                             ║
╚══════════════════════════════════════════════════════════════════════════╝

  Symbol:           {result.symbol}
  Timeframe:        {result.timeframe}
  Period:           {result.start_date} → {result.end_date}
  Bars processed:   {result.bars_processed:,}
  Duration:         {result.duration_seconds:.1f}s

── PERFORMANCE ────────────────────────────────────────────────────────────

  Initial Balance:  ${result.initial_balance:>12,.2f}
  Final Equity:     ${result.final_equity:>12,.2f}
  Total Return:     {result.total_return_pct:>+11.2f}%
  Net PnL:          ${result.net_pnl:>12,.2f}
  Total Commission: ${result.total_commission:>12,.2f}
  Funding:          {_fund_fig:>12}
  Total Slippage:   ${result.total_slippage:>12,.2f}
  {_fund_note}

── TRADE STATISTICS ───────────────────────────────────────────────────────

  Total Trades:     {result.total_trades}
  Winners:          {result.winning_trades}  ({result.win_rate:.0%})
  Losers:           {result.losing_trades}
  Avg Win:          ${result.avg_win_usd:>12,.2f}
  Avg Loss:         ${result.avg_loss_usd:>12,.2f}
  Largest Win:      ${result.largest_win_usd:>12,.2f}
  Largest Loss:     ${result.largest_loss_usd:>12,.2f}
  Avg Duration:     {result.avg_trade_duration_hours:.1f}h

── RISK METRICS ───────────────────────────────────────────────────────────

  Max Drawdown:     {result.max_drawdown_pct:.2f}%  (${result.max_drawdown_usd:,.2f})
  Max Consec Loss:  {result.max_consecutive_losses}
  Profit Factor:    {result.profit_factor:.2f}
  Sharpe Ratio:     {result.sharpe_ratio:.2f}
  Sortino Ratio:    {result.sortino_ratio:.2f}
  Calmar Ratio:     {result.calmar_ratio:.2f}

── PIPELINE STATS ─────────────────────────────────────────────────────────

  Signals Scanned:  {result.total_signals_generated}
  Ideas Generated:  {result.total_ideas_generated}
  Rejected (Risk):  {result.total_ideas_rejected_risk}
  Rejected (Conf):  {result.total_ideas_rejected_confidence}
  Execution Rate:   {(result.total_trades / result.total_ideas_generated * 100) if result.total_ideas_generated > 0 else 0:.1f}% of ideas executed

── GATE REJECTIONS (A/B comparability) ─────────────────────────────────────

{gate_rejections}

── EQUITY CURVE ───────────────────────────────────────────────────────────

{sparkline}

── TRADE LOG (one line per fill; a laddered position has one per leg) ──────

{chr(10).join(trade_lines) if trade_lines else "  No trades executed."}

════════════════════════════════════════════════════════════════════════════
"""


def _ascii_equity_curve(equity_points, width: int = 70, height: int = 12) -> str:
    """Render an ASCII equity curve chart."""
    if not equity_points:
        return "  (no data)"

    values = [p.equity for p in equity_points]
    n = len(values)

    # Downsample to fit width
    if n > width:
        step = n / width
        sampled = [values[int(i * step)] for i in range(width)]
    else:
        sampled = values

    min_val = min(sampled)
    max_val = max(sampled)
    val_range = max_val - min_val if max_val != min_val else 1

    # Build the chart
    lines = []
    for row in range(height - 1, -1, -1):
        threshold = min_val + (row / (height - 1)) * val_range
        line = "  "
        if row == height - 1:
            line += f"${max_val:>10,.0f} │"
        elif row == 0:
            line += f"${min_val:>10,.0f} │"
        elif row == height // 2:
            mid = (max_val + min_val) / 2
            line += f"${mid:>10,.0f} │"
        else:
            line += "            │"

        for v in sampled:
            normalized = (v - min_val) / val_range * (height - 1)
            if abs(normalized - row) < 0.5:
                line += "█"
            elif normalized > row:
                line += "│"
            else:
                line += " "
        lines.append(line)

    # X axis
    lines.append("  " + "            └" + "─" * len(sampled))
    start_label = equity_points[0].timestamp.strftime("%m/%d")
    end_label = equity_points[-1].timestamp.strftime("%m/%d")
    padding = len(sampled) - len(start_label) - len(end_label)
    lines.append("  " + "             " + start_label + " " * max(padding, 1) + end_label)

    return "\n".join(lines)


def _tail_bars(bars: list, args: argparse.Namespace) -> list:
    """Apply --until, then --last-bars: drop every bar at or after the cut,
    then keep only the newest N of what is left (0/absent = all)."""
    until = getattr(args, "until", None)
    if until is not None:
        bars = [b for b in bars if b.timestamp < until]
    n = int(getattr(args, "last_bars", 0) or 0)
    return bars[-n:] if n > 0 else bars


def _num_or_none(v):
    """A real number, or None. A bool is not a measurement, and missing is
    not zero."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return float(v) if isinstance(v, float) else v


def _text_or_none(v):
    if v is None:
        return None
    return str(v)


def public_row(t) -> dict:
    """One public row: percent/ratio fields only.

    Direction, regime, setup, signal type, exit reason, the row's own
    ``pnl_pct``, confidence, the entry bar's volume/average, and how many
    fills closed the position. Dollar fields on the trade stay off this list.
    """
    fills = getattr(t, "fills", None)
    return {
        "direction": _text_or_none(getattr(t, "direction", None)),
        "regime": _text_or_none(getattr(t, "entry_regime", None)),
        "setup": _text_or_none(getattr(t, "setup", None)),
        "signal_type": _text_or_none(getattr(t, "signal_type", None)),
        "exit_reason": _text_or_none(getattr(t, "exit_reason", None)),
        "pnl_pct": _num_or_none(getattr(t, "pnl_pct", None)),
        "confidence": _num_or_none(getattr(t, "confidence", None)),
        "volume_spike_ratio": _num_or_none(getattr(t, "volume_spike_ratio", None)),
        "fills": fills if isinstance(fills, int) and not isinstance(fills, bool) else None,
    }


def public_trade_breakdown(trades) -> list[dict]:
    """Percent/ratio rows a public scorecard may keep, one per POSITION.

    A row per fill made a position the partial-TP ladder closed in three
    fills three rows, two of them winners by construction (audit B4-04).
    """
    return [public_row(p) for p in positions(trades)]


def _curve_points(result, max_points: int = 300) -> list[dict]:
    """Downsampled [{t, equity}] from a result's equity curve — small enough
    to embed in the --output JSON that the web Strategy Lab renders."""
    curve = list(getattr(result, "equity_curve", []) or [])
    if len(curve) > max_points:
        step = (len(curve) - 1) / (max_points - 1)
        curve = [curve[round(i * step)] for i in range(max_points)]
    return [{"t": p.timestamp.isoformat(), "equity": round(p.equity, 2)}
            for p in curve]


def frozen_source(man: dict) -> str:
    """The provenance stamp for a run that read a frozen snapshot.

    ONE place builds it. `_load_bars` and `_run_portfolio` both load frozen
    datasets, and only one of them used to write the answer down: the portfolio
    path printed the hash to stdout and left `result.data_source` at its model
    default, the string "unknown". docs/FROZEN_BENCHMARK.md promises the stamp
    makes "every result self-describing about *which* frozen data it measured",
    and the command that doc names as THE benchmark one-liner is a portfolio
    run — so the promise was false on the one path anybody uses. A second copy
    of a reading is a second answer; this is the reading.
    """
    return f"frozen_snapshot:{man['dataset_hash']}"


async def _load_bars(args: argparse.Namespace, config) -> tuple[list, bool, str]:
    """Load OHLCV bars for a backtest. Returns (bars, used_synthetic, data_source).

    data_source is one of "csv" | "bitget_real" | "synthetic" |
    "synthetic_fallback" so the caller can stamp it into the saved result and a
    synthetic run is never mistaken for a real backtest.

    REAL market data is the DEFAULT — synthetic GBM is the single biggest
    backtest-vs-live divergence risk (no microstructure, no fat tails, no gaps),
    so it is demoted to an explicit --synthetic smoke test. Precedence:
    --csv > --synthetic > real Bitget fetch (default). If the real fetch fails
    (offline / no exchange) the runner falls back to a clearly-labelled synthetic
    smoke test rather than aborting — UNLESS --strict-data is set, in which case
    the failure is raised so automated/CI runs never silently use fake data.
    """
    def _synthetic():
        return DataLoader.generate_synthetic(
            bars=args.bars, start_price=args.start_price,
            volatility=args.volatility, trend=args.trend, seed=args.seed)

    # Highest precedence: a frozen benchmark snapshot. Reproducible by
    # construction — the whole point is that repeated runs read identical bars.
    if getattr(args, "dataset", None):
        from bot.backtest import snapshot as _snap
        man = _snap.load_manifest_multi(args.dataset)
        bars = _snap.load_symbol_multi(args.dataset, config.symbol, man)
        bars = _tail_bars(bars, args)
        print(f"  Loaded {len(bars)} FROZEN bars for {config.symbol} from "
              f"{args.dataset} (dataset_hash={man['dataset_hash'][:12]}…)")
        return bars, False, frozen_source(man)

    if args.csv:
        bars = DataLoader.from_csv(args.csv)
        print(f"  Loaded {len(bars)} bars from {args.csv}")
        return bars, False, "csv"

    if args.synthetic:
        bars = _synthetic()
        print(f"  ⚠️  SMOKE TEST: {len(bars)} SYNTHETIC bars "
              f"(seed={args.seed}) — NOT a real backtest")
        return bars, True, "synthetic"

    # Default: real Bitget klines (--fetch is accepted but redundant now).
    try:
        bars = await DataLoader.from_bitget(
            symbol=config.symbol, timeframe=config.timeframe, limit=args.limit)
        if not bars:
            raise RuntimeError("no bars returned")
        print(f"  Fetched {len(bars)} REAL bars from Bitget")
        return bars, False, "bitget_real"
    except Exception as exc:
        # --strict-data: never silently substitute synthetic for a failed real
        # fetch (protects automated/CI runs that expect real data).
        if getattr(args, "strict_data", False):
            print(f"  ❌  Real-data fetch failed ({exc}); --strict-data set, aborting "
                  f"instead of using synthetic data.")
            raise
        print(f"  ⚠️  Real-data fetch failed ({exc}); "
              f"falling back to a SYNTHETIC smoke test")
        bars = _synthetic()
        print(f"  ⚠️  SMOKE TEST: {len(bars)} synthetic bars — NOT a real backtest")
        return bars, True, "synthetic_fallback"


def _limit_realism_kwargs(args: argparse.Namespace) -> dict:
    """BacktestConfig kwargs for resting-limit realism. Empty unless a flag is
    set, so spreading it into a config is a no-op for a normal run."""
    out: dict = {}
    for flag, field in (("limit_through_bp", "limit_through_bp"),
                        ("limit_queue_p", "limit_queue_p"),
                        ("limit_queue_sure_bp", "limit_queue_sure_bp")):
        value = getattr(args, flag, None)
        if value is not None:
            out[field] = float(value)
    if getattr(args, "limit_reclaim", False):
        out["limit_reclaim"] = True
    if getattr(args, "limit_maker_entry", False):
        out["limit_maker_entry"] = True
    if getattr(args, "limit_fills_pay_taker", False):
        out["limit_fills_pay_taker"] = True
    if getattr(args, "entry_skip_p", None) is not None:
        out["entry_skip_p"] = float(args.entry_skip_p)
        out["entry_skip_seed"] = int(getattr(args, "entry_skip_seed", 0))
    return out


def _preset_gate_kwargs(args: argparse.Namespace) -> dict:
    """BacktestConfig kwargs for the named-agent preset entry gates (marketplace
    Strategy-Agent replay). Every value is OFF unless set on args, so spreading
    this into a config is a strict no-op for a normal run. Shared by all runner
    config paths so single / portfolio / walk-forward honor a preset replay
    identically."""
    return {
        "confidence_threshold": getattr(args, "confidence_threshold", 0.0) or 0.0,
        "volume_spike_min": getattr(args, "volume_spike_min", None),
        "regime_filter": getattr(args, "regime_filter", "") or "",
        "rsi_max": getattr(args, "rsi_max", None),
        "rsi_min": getattr(args, "rsi_min", None),
        "direction": getattr(args, "direction", "") or "",
        "sl_atr_mult": getattr(args, "sl_atr_mult", None),
        "tp_atr_mult": getattr(args, "tp_atr_mult", None),
        "setup_only": getattr(args, "setup_only", "") or "",
        "swing_stop_tf": getattr(args, "swing_stop_tf", "") or "",
        "daily_trend_days": int(getattr(args, "daily_trend_days", 0)),
        "btc_regime_days": int(getattr(args, "btc_regime_days", 0)),
        "btc_regime_dataset": str(getattr(args, "btc_regime_dataset", "")),
        "target_r_after_gate": getattr(args, "target_r_after_gate", None),
        "mtf_scaled_history": bool(getattr(args, "mtf_scaled_history", False)),
        "fold_history_bars": int(getattr(args, "fold_history_bars", 0)),
        "trend_4h": bool(getattr(args, "trend_4h", False)),
        "pair_trend_days": int(getattr(args, "pair_trend_days", 0)),
        "stop_cap_atr": getattr(args, "stop_cap_atr", None),
        "stop_cap_pct": getattr(args, "stop_cap_pct", None),
        "max_stops_per_day": int(getattr(args, "max_stops_per_day", 0)),
        "maker_at_open": bool(getattr(args, "maker_at_open", False)),
        "ma_fast": getattr(args, "ma_fast", None),
        "ma_slow": getattr(args, "ma_slow", None),
        "ma_timeframe": getattr(args, "ma_timeframe", "") or "",
        "ma_symbols": getattr(args, "ma_symbols", "") or "",
        "ma_target_weight": getattr(args, "ma_target_weight", None),
        "ma_max_gross_leverage": getattr(args, "ma_max_gross_leverage", None),
        "ma_utilization": getattr(args, "ma_utilization", None),
        "ma_signal_confidence": getattr(args, "ma_signal_confidence", None),
        "scanner": getattr(args, "scanner", "") or "",
        "scanner_config": _scanner_config(args),
    }


def _scanner_config(args: argparse.Namespace) -> dict:
    """``--scanner-config`` as a dict. Text that is not a JSON object stops
    the run: the scanner would otherwise run on numbers nobody asked for."""
    raw = getattr(args, "scanner_config", "") or ""
    if not raw.strip():
        return {}
    try:
        cfg = json.loads(raw)
    except ValueError:
        cfg = None
    if not isinstance(cfg, dict):
        print("  ERROR: --scanner-config is not a JSON object.")
        sys.exit(2)
    return cfg


def _record_validations(result, used_synthetic: bool, data_source: str) -> None:
    """Feed the validation gate what this run measured, per strategy_type.

    `bot/core/validation_gate.py` had no automatic recorder — "record_validation()
    must be called manually; no automated pipeline invokes it" — which is why a
    gate consulting it would have found an empty store and called every strategy
    NEVER_TESTED forever. This is that pipeline.

    SYNTHETIC RUNS RECORD NOTHING, and that is the most important line here. The
    runner already prints "these numbers come from SYNTHETIC data — NOT a real
    backtest"; storing a validation from them would put a fabricated Sharpe
    behind a gate whose entire job is to answer "has this been shown to work on
    real data". A refused recording leaves the strategy NEVER_TESTED, which is
    the true answer.

    KEYED BY strategy_type, because that is what the risk engine looks up on an
    idea. A run mixes setups, so each is scored over ITS OWN trades rather than
    the run's headline numbers — recording one blob under a run name would
    validate `scalp` using `swing`'s trades.

    Sharpe is not computable per-subset from a BacktestResult (it is annualised
    over the equity curve, which is not decomposable by setup), so the run-level
    Sharpe is carried and the per-setup sample size and win rate are the parts
    measured per strategy. That is stated rather than hidden: the alternative is
    a per-setup Sharpe nobody actually computed.
    """
    try:
        from bot.core.validation_gate import get_validation_gate
    except Exception:                                              # noqa: BLE001
        return

    if used_synthetic:
        print(f"  Validation gate: NOT recorded — data_source={data_source} is "
              "not real. Those strategies stay NEVER_TESTED.")
        return

    _safely_record(
        "recording this run's result",
        lambda: _record_validations_from(
            getattr(result, "trades", None) or [],
            sharpe=float(result.sharpe_ratio),
            max_dd=float(result.max_drawdown_pct),
            gate=get_validation_gate(),
        ),
    )


def _record_validations_from(all_trades, *, sharpe: float, max_dd: float,
                             gate, sharpe_label: str = "sharpe") -> None:
    """Split trades by strategy_type and record one validation each.

    Separated from `_record_validations` so the PORTFOLIO walk-forward path can
    record the same way instead of growing a second copy of this split — it has
    pooled OOS trades and a per-fold Sharpe rather than one BacktestResult, and
    a second copy of a reading is a second answer.
    """
    # One record per POSITION (audit B4-04): a laddered position's fills were
    # two or three rows here, the ladder's legs winners by construction.
    trades = [t for t in positions(all_trades)
              if str(getattr(t, "setup", "") or "").strip()]
    if not trades:
        print("  Validation gate: NOT recorded — no trade carried a strategy_type.")
        return

    by_setup: dict[str, list] = {}
    for t in trades:
        by_setup.setdefault(str(t.setup).strip(), []).append(t)

    for setup, rows in sorted(by_setup.items()):
        wins = sum(1 for t in rows if float(getattr(t, "pnl_usd", 0.0) or 0.0) > 0)
        gate.record_validation(
            strategy_name=setup,
            sharpe=sharpe,
            max_drawdown=max_dd,
            win_rate=(wins / len(rows)) if rows else 0.0,
            total_trades=len(rows),
            walk_forward_score=0.0,
        )
        print(f"  Validation gate: recorded '{setup}' "
              f"({len(rows)} trades, {sharpe_label} {sharpe:.2f}) "
              f"-> {gate.verdict(setup)}")


def _safely_record(what: str, fn, *a, **kw) -> None:
    """Run a validation-gate recording without letting it cost the run.

    The gate is a SIDE-EFFECT on the way out; the report and the result file
    are the deliverable. Both recorders used to be called before either was
    produced, so a fault inside one discarded a finished backtest — minutes of
    compute and, on the walk-forward path, the `--output` file this commit
    exists to start writing.

    It catches and SAYS SO rather than swallowing: omit, out loud. A silent
    pass here would make "recorded nothing" and "could not record" look alike,
    which is the distinction the gate's own three-valued verdict is built on.
    """
    try:
        fn(*a, **kw)
    except Exception as exc:                                       # noqa: BLE001
        print(f"  Validation gate: NOT recorded — {what} raised ({exc}). "
              "The run's own results are unaffected.")


def _write_json(path: str, payload: dict) -> None:
    """Write a result file and say so. One writer, so a path that accepts
    `--output` cannot quietly not write one."""
    out_path = Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w") as f:
        json.dump(payload, f, indent=2, default=str)
    print(f"  Results saved to {path}")


def trade_rows(folds: list[dict]) -> list[dict]:
    """One dollar-free row per OOS position, tagged with its fold.

    Percent and labels only, so the file can be compared across two arms and
    shared. `net_pnl_pct` is None when the position carries no size to divide
    by: an unreadable return is not a 0% one.
    """
    sizes = sorted(s for f in folds for t in f.get("_trades", [])
                   if (s := getattr(t, "size_usd", None)) is not None and s > 0)
    median = sizes[len(sizes) // 2] if sizes else None
    rows: list[dict] = []
    for idx, fold in enumerate(folds):
        for t in fold.get("_trades", []):
            size = getattr(t, "size_usd", None)
            net = getattr(t, "net_pnl_usd", None)
            rows.append({
                "fold": idx,
                "symbol": t.symbol,
                "direction": t.direction,
                "entry_time": t.entry_time.isoformat(),
                "exit_time": t.exit_time.isoformat(),
                # Position size over the run's median size: a ratio, so the
                # file stays dollar-free. None without a size or a median.
                "size_rel": (size / median
                             if size is not None and size > 0 and median else None),
                "net_pnl_pct": (net / size * 100.0
                                if size is not None and net is not None and size > 0
                                else None),
                "exit_reason": t.exit_reason,
                "entry_regime": t.entry_regime,
                "setup": t.setup,
                "signal_type": t.signal_type,
                "voter_votes": getattr(t, "voter_votes", None),
            })
    return rows


def _record_walk_forward_validations(folds: list[dict], pooled: list,
                                     data_source: str) -> None:
    """Record the validation gate's evidence from a portfolio walk-forward.

    The portfolio path never called the recorder at all, so the gate stayed
    empty on the one command anybody runs on real frozen data — while
    `bot/core/validation_gate.py`'s own docstring says "bot/backtest/runner.py
    records automatically now, so the gate has data by the time anything asks
    it", and `config.py` makes shadow mode's whole rationale "until the backtest
    runner has populated the store".

    THE SHARPE IS THE MEAN OVER FOLDS THAT TRADED, and it is labelled as that
    rather than borrowing the single-run field name. A walk-forward has no
    single Sharpe; folds that took no trade carry a 0.0 that was never measured,
    and averaging those in would drag a real reading toward a fabricated one.
    With no fold trading there is nothing to average, so nothing is recorded —
    which leaves the strategy NEVER_TESTED, the true answer.
    """
    if data_source.startswith("synthetic"):
        # The sibling recorder's most important line, repeated rather than
        # assumed away: this branch cannot reach synthetic data today, and a
        # guard that depends on that staying true is a guard that rots.
        print(f"  Validation gate: NOT recorded — data_source={data_source} is "
              "not real. Those strategies stay NEVER_TESTED.")
        return
    if not pooled:
        print("  Validation gate: NOT recorded — no fold produced a trade.")
        return
    # A fold contributes OOS evidence only if it TRADED and reported BOTH
    # statistics. The first draft wrote `int(f.get("trades") or 0)` and
    # `float(f.get("max_dd_pct") or 0.0)`, and the honesty ratchet failed the
    # commit on them — correctly for the second: an unreadable drawdown
    # becoming 0.0 records "this strategy never drew down", the best value the
    # field can carry, arrived at from no data, into a store an operator reads.
    def _num(f, k):
        v = f.get(k)
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    def _traded(f) -> bool:
        n = _num(f, "trades")
        return n is not None and n > 0

    traded = [f for f in folds
              if _traded(f)
              and _num(f, "sharpe") is not None
              and _num(f, "max_dd_pct") is not None]
    if not traded:
        print("  Validation gate: NOT recorded — no fold both traded and "
              "reported the statistics a validation is made of.")
        return
    sharpes = [_num(f, "sharpe") for f in traded]
    dds = [_num(f, "max_dd_pct") for f in traded]
    try:
        from bot.core.validation_gate import get_validation_gate
    except Exception:                                              # noqa: BLE001
        return
    print(f"  Validation gate: OOS evidence from {len(traded)} fold(s) "
          f"(data_source={data_source})")
    _safely_record(
        "recording pooled OOS evidence",
        lambda: _record_validations_from(
            pooled,
            sharpe=sum(sharpes) / len(sharpes),
            max_dd=max(dds),
            gate=get_validation_gate(),
            sharpe_label="mean OOS sharpe",
        ),
    )


async def _run_backtest(args: argparse.Namespace) -> None:
    """Execute a backtest with the given CLI arguments."""
    _apply_honest_fidelity(args)
    config = BacktestConfig(
        symbol=args.symbol,
        timeframe=args.timeframe,
        initial_balance=args.balance,
        commission_pct=args.commission,
        slippage_pct=args.slippage,
        leverage=args.leverage,
        fill_mode=args.fill_mode,
        breaker_reset_bars=args.breaker_reset_bars,
        use_llm=args.use_llm,
        use_recorded_llm=args.use_recorded_llm,
        use_recorded_order_flow=args.use_recorded_order_flow,
        recorded_order_flow_path=args.of_snapshot_path,
        **_preset_gate_kwargs(args),
    )

    # Load data (real-data-first; see _load_bars).
    print(f"\n  Loading data for {config.symbol}...")
    bars, used_synthetic, data_source = await _load_bars(args, config)

    if len(bars) < 110:
        print(f"  ERROR: Need at least 110 bars, got {len(bars)}. Aborting.")
        sys.exit(1)

    # Save synthetic data for reproducibility
    if used_synthetic and args.save_data:
        data_path = str(state_path(
            f"data/{config.symbol.replace('/', '_')}_{config.timeframe}_{args.seed}.csv"))
        DataLoader.save_csv(bars, data_path)
        print(f"  Saved data to {data_path}")

    # Run backtest
    print("  Running backtest...")
    engine = BacktestEngine(config)
    try:  # cleanup() must run even if run() raises — it hands back global flags
        if config.use_recorded_order_flow:
            n_of = len(engine._recorded_order_flow) if engine._recorded_order_flow is not None else 0
            print(f"  Order-flow replay: {n_of} recorded snapshot(s) from "
                  f"{config.recorded_order_flow_path}"
                  + ("" if n_of else " — none found, running WITHOUT order flow (legacy path)"))
        result = await engine.run(bars)
    finally:
        engine.cleanup()

    # Stamp data provenance so the saved result is self-describing.
    result.used_synthetic = used_synthetic
    result.data_source = data_source

    _record_validations(result, used_synthetic, data_source)

    # Display results
    print(_format_result_summary(result))
    print(_attribution_report(result))
    if used_synthetic:
        print("  ⚠️  These numbers come from SYNTHETIC data "
              f"(data_source={data_source}) — NOT a real backtest.")

    # Save JSON result
    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with open(out_path, "w") as f:
            json.dump(
                {**result.model_dump(mode="json", exclude={"equity_curve"}),
                 "equity_curve_points": _curve_points(result)},
                f, indent=2, default=str,
            )
        print(f"  Results saved to {args.output}")


def _positive_arg(text: str) -> float:
    """A finite number above zero, or argparse refuses the run."""
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number") from None
    if not 0 < value < float("inf"):
        raise argparse.ArgumentTypeError(f"{text!r} is not a finite number above zero")
    return value


def _count_arg(text: str) -> int:
    """A whole number at or above zero, or argparse refuses the run."""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a whole number") from None
    if value < 0:
        raise argparse.ArgumentTypeError(f"{text!r} is below zero")
    return value


def _utc_arg(text: str) -> datetime:
    """An ISO 8601 date or time in UTC, or argparse refuses the run. A time
    that names no offset is read as UTC, never as the machine's local time."""
    try:
        value = datetime.fromisoformat(text.strip())
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"{text!r} is not an ISO 8601 date or time") from None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _window_refusal(args: argparse.Namespace) -> str | None:
    """Why this run cannot honour --until / --wf-start, or None.

    Both cut a frozen dataset: a live fetch never reads them, so the run would
    claim a split it did not make. --wf-start places the first fold of a
    walk-forward, so it needs one, and a first fold at or after the cut has
    no bar left to measure."""
    until = getattr(args, "until", None)
    wf_start = getattr(args, "wf_start", None)
    if (until is not None or wf_start is not None) and not getattr(args, "dataset", None):
        return ("--until and --wf-start cut a frozen dataset; give --dataset "
                "(a live fetch would not read them)")
    if wf_start is not None and not (args.walk_forward and args.walk_forward > 0):
        return "--wf-start places the first out-of-sample fold; give --walk-forward N"
    if until is not None and wf_start is not None and wf_start >= until:
        return "--wf-start is at or after --until, so no out-of-sample bar is left"
    return None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="RUNECLAW Backtest Runner",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python -m bot.backtest.runner                              # REAL Bitget data (default)
  python -m bot.backtest.runner --limit 720                  # 720 real 1h bars
  python -m bot.backtest.runner --csv data/btc_1h.csv        # from CSV file
  python -m bot.backtest.runner --synthetic --bars 2160      # synthetic SMOKE TEST
  python -m bot.backtest.runner --output results/bt.json     # save results

  Real market data is the default. Synthetic GBM (--synthetic) is a smoke test
  only — no microstructure / fat tails / gaps — never trust its numbers as a
  real backtest. If the real-data fetch fails, the runner falls back to a
  clearly-labelled synthetic smoke test.
        """,
    )

    # Data source
    data_group = parser.add_argument_group("data source")
    data_group.add_argument("--dataset", type=str, metavar="DIR",
                            help="Read bars from a FROZEN benchmark snapshot dir "
                                 "(see bot.backtest.snapshot) instead of fetching live. "
                                 "Every run reads byte-identical candles, so an A/B delta "
                                 "is attributable to the code change, not to data drift. "
                                 "With --dataset and no --symbols, the snapshot's full "
                                 "universe is run as a portfolio.")
    data_group.add_argument("--last-bars", type=int, default=0, metavar="N",
                            help="Use only the most recent N bars of the loaded "
                                 "data (0 = all). Lets interactive callers (the "
                                 "web Strategy Lab) bound wall-clock on the big "
                                 "frozen snapshots.")
    data_group.add_argument("--until", type=_utc_arg, default=None, metavar="ISO",
                            help="Frozen datasets only: drop every bar at or after "
                                 "this UTC time (a time with no offset is read as "
                                 "UTC), before --last-bars. An in-sample run ends "
                                 "here.")
    data_group.add_argument("--csv", type=str, help="Path to OHLCV CSV file")
    data_group.add_argument("--fetch", action="store_true",
                            help="(deprecated: real data is the default) Fetch from Bitget API")
    data_group.add_argument("--synthetic", action="store_true",
                            help="Use a SYNTHETIC smoke test instead of real data (not a real backtest)")
    data_group.add_argument("--limit", type=int, default=720, help="Real bars to fetch (default: 720)")
    data_group.add_argument("--bars", type=int, default=720, help="Synthetic bars to generate (default: 720)")
    data_group.add_argument("--save-data", action="store_true", help="Save synthetic data to CSV")
    data_group.add_argument("--strict-data", action="store_true",
                            help="Abort (don't fall back to synthetic) if the real-data fetch fails")

    # Synthetic data params
    synth_group = parser.add_argument_group("synthetic data")
    synth_group.add_argument("--start-price", type=float, default=65000.0, help="Start price (default: 65000)")
    synth_group.add_argument("--volatility", type=float, default=0.015, help="Hourly volatility (default: 0.015)")
    synth_group.add_argument("--trend", type=float, default=0.0001, help="Hourly drift (default: 0.0001)")
    synth_group.add_argument("--seed", type=int, default=42, help="Random seed (default: 42)")

    # Trading params
    trade_group = parser.add_argument_group("trading")
    trade_group.add_argument("--symbol", type=str, default="BTC/USDT", help="Trading pair (default: BTC/USDT)")
    trade_group.add_argument("--symbols", type=str, default="",
                             help="Comma-separated symbols for a PORTFOLIO backtest (shared "
                                  "equity/risk/breaker across all of them — measures the SYSTEM, "
                                  "not one pair). E.g. \"BTC/USDT:USDT,ETH/USDT:USDT,SOL/USDT:USDT\". "
                                  "Overrides --symbol; real data only.")
    trade_group.add_argument("--timeframe", type=str, default="1h", help="Candle timeframe (default: 1h)")
    trade_group.add_argument("--balance", type=float, default=10000.0, help="Starting balance (default: 10000)")
    trade_group.add_argument("--leverage", type=int, default=None,
                             help="Leverage every fill is opened at (default: 1 on a plain run; "
                                  "under --honest, the leverage live places at -- DEFAULT_LEVERAGE "
                                  "under the MAX_LEVERAGE ceiling, 5x today -- lowered per fill by "
                                  "the idea's margin-risk cap). Pass it explicitly to measure "
                                  "another.")
    trade_group.add_argument("--commission", type=float, default=None,
                             help="Commission %% (default: 0.1%%; under --honest, the live-modeled "
                                  "taker rate, CONFIG.risk.taker_fee_pct, currently 0.06%%)")
    trade_group.add_argument("--slippage", type=float, default=0.05, help="Slippage %% (default: 0.05)")
    trade_group.add_argument("--confidence-threshold", type=float, default=0.0,
                             help="Extra minimum-confidence entry gate on top of the analyzer's "
                                  "own thresholds (0.0 = no extra gate, default). Fewer, "
                                  "higher-conviction trades -> less commission churn; A/B against "
                                  "the frozen benchmark to see if it's worth the lost trade count. "
                                  "Wired into --symbols/--dataset portfolio runs.")
    # Preset entry gates — reproduce a NAMED marketplace Strategy-Agent's real
    # filters on frozen data. All default OFF (unset = no-op), so a normal run
    # is unchanged. See BacktestConfig / _rejected_by_preset_gate.
    trade_group.add_argument("--volume-spike-min", type=float, default=None,
                             help="Only enter when the bar's volume/rolling-avg ratio >= this. "
                                  "The 2x boolean spike flag does not pass a higher minimum.")
    trade_group.add_argument("--regime-filter", type=str, default="",
                             help="Only enter when the analyzer's per-symbol regime equals this "
                                  "(e.g. TREND_DOWN for 'dip sniper', TREND_UP for momentum).")
    trade_group.add_argument("--rsi-max", type=float, default=None,
                             help="A LONG enters only when RSI(14) is <= this "
                                  "(the dip). A short is not filtered by it.")
    trade_group.add_argument("--rsi-min", type=float, default=None,
                             help="Only enter when RSI(14) over the window is >= this. "
                                  "Dip Sniper stands aside while RSI is still at capitulation.")
    trade_group.add_argument("--direction", type=str, default="",
                             help="long_only or short_only. Empty admits either side.")
    trade_group.add_argument("--sl-atr-mult", type=float, default=None,
                             help="Replace the idea's stop with this many ATRs from entry. "
                                  "Unset leaves the analyzer's stop.")
    trade_group.add_argument("--tp-atr-mult", type=float, default=None,
                             help="Replace the idea's target with this many ATRs from entry. "
                                  "Unset leaves the analyzer's target.")
    trade_group.add_argument("--setup-only", type=str, default="",
                             help="Measurement control: keep only ideas of this strategy_type "
                                  "(scalp, intraday, swing, position).")
    trade_group.add_argument("--swing-stop-tf", type=str, default="",
                             help="Measurement control: a swing idea's stop and target from this "
                                  "timeframe's ATR(14) (e.g. 4h), at the swing ATR multiples.")
    trade_group.add_argument("--daily-trend-days", type=int, default=0,
                             help="Measurement control: LONG only above the symbol's N-day daily "
                                  "close mean, SHORT only below it. 0 is off.")
    trade_group.add_argument("--btc-regime-days", type=int, default=0,
                             help="Measurement control: LONG only while BTC's last closed daily "
                                  "close is above its N-day mean, SHORT only below "
                                  "(docs/research/prereg/long_regime_2026-11). 0 is off.")
    trade_group.add_argument("--btc-regime-dataset", type=str, default="", metavar="DIR",
                             help="The frozen daily BTC snapshot --btc-regime-days reads.")
    trade_group.add_argument("--target-r-after-gate", type=float, default=None,
                             help="Measurement control: after the risk gate approves an idea, set "
                                  "its target to this many stop distances from entry (stop "
                                  "unchanged). Under --honest the partial-TP ladder runs the "
                                  "exits and never reads the target, so this moves no exit; "
                                  "a fill that opens past the new target is rejected instead. "
                                  "Unset leaves the analyzer's target.")
    trade_group.add_argument("--fold-history-bars", type=int, default=0,
                             help="Measurement control: give each walk-forward fold up to this many "
                                  "earlier bars as context (never traded). 0 is off.")
    trade_group.add_argument("--mtf-scaled-history", action="store_true",
                             help="Measurement control: build the 15m/1h/4h/1d context from as "
                                  "many base bars as 200 groups need (sub-hour runs).")
    # Preset-revision lesson controls (docs/research/prereg/preset_revision_2026-12).
    # All off unless set; see BacktestConfig.
    trade_group.add_argument("--trend-4h", action="store_true",
                             help="Measurement control: an entry only on the side of the "
                                  "symbol's own 4h trend, the v2.1 recipe's EMA20/EMA50 reading. "
                                  "An unknown trend is no entry.")
    trade_group.add_argument("--pair-trend-days", type=_count_arg, default=0, metavar="N",
                             help="Measurement control: an entry, either side, only while the "
                                  "symbol's last closed daily close is above its close N days "
                                  "before. 0 is off.")
    trade_group.add_argument("--stop-cap-atr", type=_positive_arg, default=None, metavar="K",
                             help="Measurement control: no stop farther than K ATRs from entry "
                                  "(with --stop-cap-pct, the nearer of the two).")
    trade_group.add_argument("--stop-cap-pct", type=_positive_arg, default=None, metavar="P",
                             help="Measurement control: no stop farther than P%% of the entry.")
    trade_group.add_argument("--max-stops-per-day", type=_count_arg, default=0, metavar="N",
                             help="Measurement control: after N of the book's positions close at "
                                  "their original stop in one UTC day, no entry for the rest of "
                                  "that day. 0 is off.")
    trade_group.add_argument("--maker-at-open", action="store_true",
                             help="Measurement control: an entry queued for the next open fills "
                                  "there as a maker (no slippage, the maker rate). An upper bound "
                                  "on a post-only entry's saving: a bar cannot say it would fill.")
    trade_group.add_argument("--ma-fast", type=int, default=None,
                             help="Closed-bar fast simple-moving-average period. "
                                  "With --ma-slow, direction is that relationship.")
    trade_group.add_argument("--ma-slow", type=int, default=None,
                             help="Closed-bar slow simple-moving-average period.")
    trade_group.add_argument("--ma-timeframe", type=str, default="",
                             help="Bars the average is read on. Empty uses --timeframe. "
                                  "A coarser value is resampled; a trailing unfinished "
                                  "group is dropped.")
    trade_group.add_argument("--ma-symbols", type=str, default="",
                             help="Comma-separated universe. Empty allows no market.")
    trade_group.add_argument("--ma-target-weight", type=float, default=None,
                             help="Fraction of balance used as margin before the gross cap.")
    trade_group.add_argument("--ma-max-gross-leverage", type=float, default=None,
                             help="Cap on notional / balance. Distinct from --leverage.")
    trade_group.add_argument("--ma-utilization", type=float, default=None,
                             help="Scales the margin with the target weight.")
    trade_group.add_argument("--ma-signal-confidence", type=float, default=None,
                             help="Stated confidence stamped on the signal. Not a gate.")
    trade_group.add_argument("--scanner", choices=("", "limit_entry"), default="",
                             help="Run the Limit Entry Scanner in place of the analyzer "
                                  "(portfolio runs: --symbols or --dataset).")
    trade_group.add_argument("--scanner-config", type=str, default="", metavar="JSON",
                             help="The scanner preset's own numbers, as a JSON object "
                                  "(bot.core.limit_scanner.params_from_preset).")
    trade_group.add_argument("--fill-mode", choices=("close", "next_open", "live"), default="next_open",
                             help="Entry fill convention. Default next_open: queue the idea and "
                                  "fill at the next bar's open. close: a market order at the "
                                  "signal bar's close, and a limit rests from the next bar "
                                  "(same-bar limit fills are BacktestConfig.same_bar_limit_fill). "
                                  "live is what --as-live sets: a limit rests from the next bar "
                                  "and fills on a touch as a maker, a market idea fills at the "
                                  "next open.")
    trade_group.add_argument("--as-live", action="store_true",
                             help="Measure the system live runs: everything --honest sets, plus "
                                  "live's fills (a resting post-only limit filled only on a touch, "
                                  "maker fee on that leg, no entry slippage), live's time stop "
                                  "(spares profit after fees only) and the engine's smart exits "
                                  "(no progress, signal hold, volume decay, VWAP band; behind "
                                  "TIME_STOP_LIVE_AUTO_CLOSE as in live). Not modelled: the "
                                  "drift-to-market chase (counted as drift cancels, an upper "
                                  "bound), live's wider universe.")
    trade_group.add_argument("--limit-through-bp", type=float, default=None, metavar="BP",
                             help="Resting-limit realism (live fills): the bar must trade this "
                                  "many basis points THROUGH the limit; a bare touch no longer "
                                  "fills. Off unless set (bot/backtest/limit_fill.py).")
    trade_group.add_argument("--limit-queue-p", type=float, default=None, metavar="P",
                             help="A qualified touch fills with this probability (a hash of "
                                  "order and bar, so a re-run takes the same fills).")
    trade_group.add_argument("--limit-queue-sure-bp", type=float, default=None, metavar="BP",
                             help="A trade-through this deep fills regardless of the queue draw.")
    trade_group.add_argument("--limit-reclaim", action="store_true",
                             help="Do not rest a fill at the limit: enter at the close of a bar "
                                  "that traded through it and closed back, as a market entry "
                                  "(this run's commission and slippage), first exposed to the "
                                  "next bar.")
    trade_group.add_argument("--limit-maker-entry", action="store_true",
                             help="Charge the maker rate and no slippage on a limit that fills "
                                  "under the realism knobs above.")
    trade_group.add_argument("--limit-fills-pay-taker", action="store_true",
                             help="Measurement control, off unless set: a resting limit that "
                                  "fills pays the taker commission and entry slippage instead of "
                                  "the maker rate. Same fills, taker cost: isolates what the "
                                  "maker entry saves from what the fill model selects.")
    trade_group.add_argument("--entry-skip-p", type=float, default=None, metavar="P",
                             help="Measurement control, off unless set: drop this share of "
                                  "approved entries at random (a hash of symbol, bar and "
                                  "--entry-skip-seed). The control for whether a fill model "
                                  "picks better trades or only fewer.")
    trade_group.add_argument("--entry-skip-seed", type=int, default=0,
                             help="Seed for --entry-skip-p.")
    trade_group.add_argument("--honest", action="store_true",
                             help="Preset for trustworthy numbers: --strict-data (never silently "
                                  "substitute synthetic) + --fill-mode next_open (conservative "
                                  "fills). Use this as your default invocation; close-fill "
                                  "numbers flatter by ~0.9pp/run.")
    trade_group.add_argument("--breaker-reset-bars", type=int, default=0,
                             help="Auto-reset a tripped circuit breaker after N bars (0=never, "
                                  "the default). A drawdown/streak trip needs MANUAL reset, so in "
                                  "a months-long run one early losing streak otherwise halts the "
                                  "rest — set e.g. 24 to emulate a daily operator reset.")
    trade_group.add_argument("--use-llm", action="store_true", help="Use LLM for analysis (default: rule-based)")
    trade_group.add_argument("--use-recorded-llm", action="store_true",
                             help="Replay recorded LLM theses (data/learning/llm_calibration.jsonl) "
                                  "for deterministic parity with the live blended path")
    trade_group.add_argument("--use-recorded-order-flow", action="store_true",
                             help="Replay shadow-recorded order-flow snapshots so the smart-money "
                                  "voter / OF confluence / veto / funding haircut fire in backtest "
                                  "(needs live OF_RECORD_SNAPSHOTS data; else runs without order flow)")
    trade_group.add_argument("--of-snapshot-path", type=str,
                             default="data/learning/order_flow_snapshots.jsonl",
                             help="Path to the recorded order-flow JSONL "
                                  "(default: data/learning/order_flow_snapshots.jsonl)")

    # Walk-forward analysis
    wf_group = parser.add_argument_group("walk-forward")
    wf_group.add_argument("--walk-forward", type=int, metavar="N", default=0,
                          help="Run N-fold walk-forward analysis instead of a single backtest")
    wf_group.add_argument("--wf-start", type=_utc_arg, default=None, metavar="ISO",
                          help="Portfolio walk-forward on a frozen dataset: start the "
                               "first out-of-sample fold at the first bar at or after "
                               "this UTC time. Earlier bars are warmup and fold "
                               "history (default: the first 40%% of the bars).")
    wf_group.add_argument("--wf-optimize", action="store_true",
                          help="Anchored optimisation: sweep confidence_threshold on in-sample, "
                               "validate out-of-sample (reports the overfitting gap)")

    # Output
    parser.add_argument("--output", "-o", type=str, help="Save JSON results to file")
    parser.add_argument("--trades-out", type=str, default=None,
                        help="Walk-forward only: save one dollar-free row per OOS "
                             "position (fold, symbol, entry time, net %%) so two "
                             "runs can be compared trade by trade")

    return parser


def _apply_honest_fidelity(args: argparse.Namespace) -> None:
    """Make --honest measure the SAME strategy live actually runs, and resolve
    the --commission sentinel. Idempotent (safe to call multiple times) and
    safe to call directly on any parsed ``args`` — every ``_run_*`` entry point
    calls this itself rather than relying on ``main()`` having run first, since
    tests (and any future embedding) invoke them directly.
    """
    if getattr(args, "as_live", False):
        # As-live is honest first; the fill model is set below, after the
        # honest block has set its own.
        args.honest = True
    if getattr(args, "honest", False):
        args.strict_data = True
        args.fill_mode = "next_open"
        # The honest benchmark must measure the SAME exit strategy that runs live.
        # Live uses the partial-TP ladder (PARTIAL_TP_ENABLED defaults True); the
        # backtest gates it behind BACKTEST_PARTIAL_TP, which defaults False for
        # single-exit reproducibility. A single-exit benchmark badly misreads live:
        # on majors_1h it shows −0.72% / PF 0.72, while the real (partial-TP) exit
        # is +0.31% / PF 1.14. Under --honest, turn the ladder on so the number
        # reflects live — unless the operator pinned BACKTEST_PARTIAL_TP explicitly.
        os.environ.setdefault("BACKTEST_PARTIAL_TP", "1")
        # Same class of fix: live also runs the time-stop (TIME_STOP_ENABLED
        # defaults True — cuts a stale, non-profitable position at its per-
        # strategy horizon), which the backtest gates OFF by default
        # (BACKTEST_TIME_STOP). Turn it on under --honest too.
        os.environ.setdefault("BACKTEST_TIME_STOP", "1")
        # And the per-symbol loss-streak cooldown: live benches a symbol for
        # SYMBOL_LOSS_STREAK_COOLDOWN_SEC (12h) after SYMBOL_LOSS_STREAK_
        # THRESHOLD (3) consecutive losing positions on it (SYMBOL_LOSS_
        # STREAK_ENABLED defaults True); the backtest never modeled that, so
        # the honest number kept trading symbols live would have blocked.
        os.environ.setdefault("BACKTEST_SYMBOL_LOSS_STREAK", "1")
        # And the fee model: the plain --commission default (0.1%) is stale
        # relative to the live risk engine's modeled taker rate
        # (CONFIG.risk.taker_fee_pct, 0.06%). Use the live rate unless the
        # operator passed --commission explicitly.
        if getattr(args, "commission", None) is None:
            from bot.config import CONFIG as _CFG
            args.commission = _CFG.risk.taker_fee_pct
        # And the LEVERAGE: live commits the gate's figure as margin at the
        # operator standard (DEFAULT_LEVERAGE under the MAX_LEVERAGE ceiling),
        # and the record filled it at 1x from the day the benchmark existed,
        # measuring a bot risking a fifth of what live risks per trade. The
        # honest run fills at the standard unless the operator passed
        # --leverage explicitly. The configured default, never the runtime
        # /leverage override: a benchmark is a reproducible measurement and
        # the override is a state file. The SIZED standard, the leverage a
        # live order's margin is sized at (5x): live sets the venue higher
        # (10x) and locks less margin for the same notional, and a paper book
        # is held at the leverage its margin was sized at, so the trades and
        # their notionals are live's.
        if getattr(args, "leverage", None) is None:
            from bot.config import CONFIG as _CFG2
            from bot.core.leverage import order_standards
            args.leverage = int(order_standards(_CFG2.exchange, None).sized)
        if getattr(args, "as_live", False):
            args.fill_mode = "live"
    if getattr(args, "commission", None) is None:
        args.commission = 0.1
    if getattr(args, "leverage", None) is None:
        args.leverage = 1


def main() -> None:
    args = build_parser().parse_args()
    _apply_honest_fidelity(args)
    why = _window_refusal(args)
    if why is not None:
        print(f"  ERROR: {why}")
        sys.exit(2)
    # `--dataset DIR` with no --symbols runs the snapshot's FULL universe as a
    # portfolio — the canonical one-liner benchmark.
    if getattr(args, "dataset", None) and not args.symbols.strip():
        from bot.backtest import snapshot as _snap
        args.symbols = ",".join(_snap.load_manifest_multi(args.dataset).get("symbols", {}))
    if args.symbols.strip():
        asyncio.run(_run_portfolio(args))
        return
    if getattr(args, "scanner", ""):
        print("  ERROR: --scanner ranks a universe; give it --symbols or --dataset.")
        sys.exit(2)
    if args.walk_forward and args.walk_forward > 0:
        asyncio.run(_run_walk_forward(args))
    else:
        asyncio.run(_run_backtest(args))



def _group_stats(trades, key_fn):
    """Aggregate net PnL / win-rate / profit-factor per group. Returns a dict
    {group: {trades, net_pnl, win_rate, profit_factor}} sorted by net_pnl."""
    groups: dict = {}
    for t in trades:
        k = key_fn(t) or "(unknown)"
        g = groups.setdefault(k, {"trades": 0, "net_pnl": 0.0, "wins": 0,
                                  "gross_win": 0.0, "gross_loss": 0.0})
        g["trades"] += 1
        g["net_pnl"] += t.net_pnl_usd
        if t.net_pnl_usd > 0:
            g["wins"] += 1
            g["gross_win"] += t.net_pnl_usd
        else:
            g["gross_loss"] += abs(t.net_pnl_usd)
    out = {}
    for k, g in groups.items():
        pf = (g["gross_win"] / g["gross_loss"]) if g["gross_loss"] > 0 else float("inf")
        out[k] = {"trades": g["trades"], "net_pnl": round(g["net_pnl"], 2),
                  "win_rate": g["wins"] / g["trades"] if g["trades"] else 0.0,
                  "profit_factor": pf}
    return dict(sorted(out.items(), key=lambda kv: kv[1]["net_pnl"], reverse=True))


def _trend_alignment(trade) -> str:
    """Classify a trade as trading WITH or AGAINST the entry regime's trend.

    Only TREND_UP / TREND_DOWN carry a directional bias; RANGE/CHOP/BREAKOUT/
    EXPANSION have no trend to be counter to, so they bucket as neutral. This is
    the lens that isolates the counter-trend fade bleed the audit flagged: a
    SHORT into TREND_UP (or LONG into TREND_DOWN) fights the dominant move.
    """
    regime = (getattr(trade, "entry_regime", "") or "").upper()
    direction = (getattr(trade, "direction", "") or "").upper()
    if regime == "TREND_UP":
        return "with-trend" if direction == "LONG" else "counter-trend"
    if regime == "TREND_DOWN":
        return "with-trend" if direction == "SHORT" else "counter-trend"
    return "neutral (non-trending)"


def _risk_adjusted(result) -> dict:
    """Sortino + Calmar from the trade series and equity curve. Sharpe already
    lives on the result. Sortino uses downside deviation of per-trade net PnL;
    Calmar = total return % / max drawdown %. One PnL per position."""
    pnls = [t.net_pnl_usd for t in positions(result.trades)]
    sortino = 0.0
    if len(pnls) >= 2:
        import statistics
        mean = statistics.mean(pnls)
        downside = [p for p in pnls if p < 0]
        dd = (statistics.pstdev(downside) if len(downside) >= 2 else
              (abs(downside[0]) if downside else 0.0))
        sortino = (mean / dd) if dd > 0 else 0.0
    max_dd = getattr(result, "max_drawdown_pct", 0.0) or 0.0
    calmar = (result.total_return_pct / max_dd) if max_dd > 0 else 0.0
    return {"sortino": round(sortino, 2), "calmar": round(calmar, 2)}


_ATTRIB_DIMENSIONS = (
    ("By regime (at entry)", lambda t: t.entry_regime),
    ("By setup", lambda t: t.setup),
    ("By signal type", lambda t: t.signal_type),
    ("By trend alignment", _trend_alignment),
)


def _bucket_lines(trades) -> list[str]:
    """Render the per-dimension P&L buckets (regime / setup / signal type /
    trend alignment) for a trade set. Shared by the single-run report and the
    pooled walk-forward report so both surface the same cuts. Counted per
    position: the fills of one position are one row in a bucket."""
    lines: list[str] = []
    held = positions(trades)
    for title, key_fn in _ATTRIB_DIMENSIONS:
        stats = _group_stats(held, key_fn)
        if not stats or (len(stats) == 1 and "(unknown)" in stats):
            continue
        lines.append(f"  {title}:")
        for k, g in stats.items():
            pf = "inf" if g["profit_factor"] == float("inf") else f"{g['profit_factor']:.2f}"
            sign = "+" if g["net_pnl"] >= 0 else ""
            lines.append(f"    {k:<24} {g['trades']:>3} tr  net {sign}${g['net_pnl']:>8,.2f}"
                         f"  win {g['win_rate']:.0%}  PF {pf}")
    return lines


def _attribution_report(result) -> str:
    """Where the edge lives: P&L broken down by regime, setup, signal type, and
    trend alignment, plus the risk-adjusted metrics the aggregate return can't
    show. This is the go/no-go evidence for gating entries to the profitable
    buckets — the signal-type and trend-alignment cuts specifically isolate the
    PF<1 bleed (which signal families lose, and whether counter-trend fades are
    the drag)."""
    if not result.trades:
        return ""
    lines = ["", "  ── EDGE ATTRIBUTION " + "─" * 48]
    ra = _risk_adjusted(result)
    lines.append(f"  Risk-adjusted: Sharpe {getattr(result, 'sharpe_ratio', 0.0):.2f}"
                 f" | Sortino {ra['sortino']:.2f} | Calmar {ra['calmar']:.2f}")
    lines.extend(_bucket_lines(result.trades))
    return "\n".join(lines)


def pooled_stats(trades) -> dict:
    """The pooled OOS figures as DATA — one reading for the printed report and
    for the artefact the benchmark command writes, so the file cannot say
    something the console did not.

    ``pf`` is None when there is no losing trade: a profit factor is gross win
    over gross loss and over nothing it is not a ratio. The console used to
    print ``inf`` there, which reads as a measurement of infinite edge; the
    parity card had the same ``inf`` one module over (`parity._pf`), and both
    answer None now. ``mean_net_usd`` is the per-trade mean the parity verdict
    compares the live book against.

    A trade is a POSITION (audit B4-04); ``fills`` counts the rows behind it.
    The live book records one outcome per position, so the parity verdict
    compared a per-position live mean with a per-fill benchmark mean."""
    rows = list(trades or [])
    held = positions(rows)
    n = len(held)
    nets = [float(t.net_pnl_usd) for t in held]
    wins = sum(1 for x in nets if x > 0)
    losses = sum(1 for x in nets if x < 0)
    gross_win = sum(x for x in nets if x > 0)
    gross_loss = sum(-x for x in nets if x < 0)
    return {
        "trades": n,
        "fills": len(rows),
        "wins": wins,
        "losses": losses,
        "flat": n - wins - losses,
        "net_usd": round(sum(nets), 4),
        "gross_win_usd": round(gross_win, 4),
        "gross_loss_usd": round(gross_loss, 4),
        "win_rate": (wins / n) if n else None,
        "pf": profit_factor(nets),
        "mean_net_usd": (sum(nets) / n) if n else None,
    }


def _pooled_attribution_report(trades, *, label: str) -> str:
    """Attribution over a POOLED trade set (e.g. every walk-forward OOS fold's
    trades merged). A single full-window backtest halts on the circuit breaker
    after a few early losses, so its 13-trade sample is anecdotal; the pooled
    OOS set is the honest, breaker-reset-per-fold sample the buckets need to be
    diagnostic. Pooled gross-win/gross-loss PF is shown per bucket; no Sharpe/
    Calmar here (those need a single continuous equity curve)."""
    if not trades:
        return ""
    s = pooled_stats(trades)
    pf_str = "— (no losing trade)" if s["pf"] is None else f"{s['pf']:.2f}"
    lines = ["", f"  ── EDGE ATTRIBUTION ({label}) " + "─" * 30,
             f"  Pooled: {s['trades']} trades  net {signed_usd(s['net_usd'])}"
             f"  win {s['win_rate']:.0%}  PF {pf_str}  ({s['wins']}W/{s['losses']}L"
             + (f"/{s['flat']}F" if s["flat"] else "") + ")"]
    lines.extend(_bucket_lines(trades))
    return "\n".join(lines)


def _narrative(result, per_symbol: dict | None = None) -> str:
    """Plain-language verdict for a run — deterministic (no LLM), so every
    measurement ships with a summary a human can read at a glance."""
    r = result
    verdict = ("PROFITABLE" if r.total_return_pct > 0.5 else
               "roughly breakeven" if r.total_return_pct > -0.5 else "NEGATIVE")
    density = ("statistically thin (<15 trades — treat as anecdote)"
               if r.total_trades < 15 else
               f"{r.total_trades} trades")
    lines = [
        "",
        "  \u2500\u2500 VERDICT " + "\u2500" * 56,
        f"  This run is {verdict}: {r.total_return_pct:+.2f}% over the period on "
        f"{density}, win rate {r.win_rate:.0%}, profit factor {r.profit_factor:.2f}.",
        f"  Worst drawdown {r.max_drawdown_pct:.2f}% — risk containment "
        + ("held." if r.max_drawdown_pct < 5 else "was STRESSED (>5%)."),
    ]
    if per_symbol:
        best = max(per_symbol.items(), key=lambda kv: kv[1]["net_pnl"])
        worst = min(per_symbol.items(), key=lambda kv: kv[1]["net_pnl"])
        if best[1]["net_pnl"] > 0:
            lines.append(f"  Best symbol {best[0]} ({signed_usd(best[1]['net_pnl'])}); "
                         f"worst {worst[0]} ({signed_usd(worst[1]['net_pnl'])}).")
    return "\n".join(lines)


async def _run_portfolio(args: argparse.Namespace) -> None:
    """Portfolio backtest across --symbols with shared risk state."""
    _apply_honest_fidelity(args)
    from bot.backtest.portfolio_engine import PortfolioBacktester, portfolio_walk_forward

    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    config = BacktestConfig(
        symbol=symbols[0], timeframe=args.timeframe,
        initial_balance=args.balance, commission_pct=args.commission,
        slippage_pct=args.slippage, leverage=args.leverage,
        fill_mode=args.fill_mode,
        breaker_reset_bars=args.breaker_reset_bars,
        use_llm=args.use_llm, use_recorded_llm=args.use_recorded_llm,
        use_recorded_order_flow=args.use_recorded_order_flow,
        recorded_order_flow_path=args.of_snapshot_path,
        **_preset_gate_kwargs(args),
        **_limit_realism_kwargs(args),
    )
    data = {}
    # What data this run measured, in `_load_bars`'s vocabulary, and which of
    # the requested symbols never made it in. Both travel with the result:
    # a portfolio is defined by its universe, so a run over 7 of 10 symbols is
    # a different measured system and the result has to be able to say so.
    # No "unknown" default here: both branches below assign, and "unknown" is
    # precisely the value this path used to ship. A dead default spelled like
    # the defect is an invitation to re-introduce it.
    dropped: list[tuple[str, str]] = []
    if getattr(args, "dataset", None):
        # Frozen snapshot: every A/B arm reads byte-identical bars. A requested
        # symbol missing from the snapshot is a hard error, never a silent skip —
        # dropping a symbol would change the universe and thus the measured system.
        from bot.backtest import snapshot as _snap
        man = _snap.load_manifest_multi(args.dataset)
        data_source = frozen_source(man)
        print(f"\n  Portfolio backtest: {len(symbols)} symbols from FROZEN dataset "
              f"{args.dataset} (dataset_hash={man['dataset_hash'][:12]}…)")
        for sym in symbols:
            try:
                data[sym] = _tail_bars(
                    _snap.load_symbol_multi(args.dataset, sym, man), args)
                print(f"  loaded {sym}: {len(data[sym])} frozen bars")
            except KeyError as exc:
                print(f"  ERROR: {exc}")
                sys.exit(1)
    else:
        data_source = "bitget_real"
        print(f"\n  Portfolio backtest: {len(symbols)} symbols, fetching {args.limit} bars each...")
        for sym in symbols:
            # The rule four lines up — "dropping a symbol would change the
            # universe and thus the measured system" — was stated for the frozen
            # branch and broken here. A raising fetch printed "skipped"; a fetch
            # that merely returned NOTHING fell through `if bars:` and the
            # `except` alike and vanished with no line at all. Both are recorded
            # now, and under --strict-data (which --honest sets) both abort,
            # because that flag's whole contract is that an automated run never
            # silently measures something other than what it was asked to.
            try:
                bars = await DataLoader.from_bitget(symbol=sym, timeframe=args.timeframe,
                                                    limit=args.limit)
            except Exception as exc:                                   # noqa: BLE001
                bars, why = None, f"fetch failed ({exc})"
            else:
                why = "" if bars else "fetch returned no bars"
            if bars:
                data[sym] = bars
                print(f"  fetched {sym}: {len(bars)} REAL bars")
            else:
                dropped.append((sym, why))
                print(f"  {sym}: {why} — DROPPED from the universe")
        if dropped and getattr(args, "strict_data", False):
            print(f"  ❌  {len(dropped)} of {len(symbols)} symbols unavailable and "
                  f"--strict-data is set: aborting rather than measuring a "
                  f"different universe than the one requested.")
            sys.exit(1)
    if not data:
        print("  ERROR: no data fetched for any symbol. Aborting.")
        sys.exit(1)
    if dropped:
        print(f"  ⚠️  UNIVERSE CHANGED: measuring {len(data)} of {len(symbols)} "
              f"requested symbols. Missing: "
              f"{', '.join(s for s, _ in dropped)}")
    universe = {"requested": list(symbols),
                "measured": list(data),
                "dropped": [{"symbol": s, "reason": w} for s, w in dropped]}

    if args.walk_forward and args.walk_forward > 0:
        until = getattr(args, "until", None)
        wf_start = getattr(args, "wf_start", None)
        folds = await portfolio_walk_forward(data, config, n_folds=args.walk_forward,
                                             oos_from=wf_start)
        since = "" if wf_start is None else f", first fold from {wf_start.isoformat()}"
        print(f"\n  PORTFOLIO {args.walk_forward}-fold walk-forward "
              f"({len(data)} symbols, fill={config.fill_mode}{since}):")
        prof = sum(1 for f in folds if f["return_pct"] > 0)
        for f in folds:
            print(f"  fold {f['fold']}: {f['trades']:>3} trades  ret {f['return_pct']:+6.2f}%  "
                  f"win {f['win_rate']:.0%}  maxDD {f['max_dd_pct']:5.2f}%  PF {f['profit_factor']:.2f}")
        rets = [f["return_pct"] for f in folds]
        # Every fold can be skipped (`portfolio_walk_forward` drops a fold whose
        # symbols all have <= lookback_size bars), and `sum(rets)/len(rets)` on
        # an empty list is a ZeroDivisionError out of the benchmark command, not
        # a result. No folds ran is also not 0.00% — it is nothing measured.
        mean_oos = (sum(rets) / len(rets)) if rets else None
        if rets:
            print(f"  => profitable folds {prof}/{len(folds)} | mean OOS ret "
                  f"{mean_oos:+.2f}% | worst {min(rets):+.2f}%")
        else:
            print("  => NO FOLD RAN — every fold had too few bars after warmup. "
                  "Nothing was measured; this is not a 0.00% result.")
        # Pool every fold's OOS trades so the attribution buckets run on the
        # full breaker-reset-per-fold sample (a single full-window pass halts on
        # the circuit breaker after a few losses — too thin to diagnose).
        pooled = [t for f in folds for t in f.get("_trades", [])]
        print(_pooled_attribution_report(pooled, label=f"{args.walk_forward}-fold OOS pooled"))
        if getattr(args, "trades_out", None):
            _write_json(args.trades_out, {"trades": trade_rows(folds)})
        if args.output:
            # This branch used to `return` here, so `-o` was accepted and wrote
            # NOTHING — silently, on the exact command docs/FROZEN_BENCHMARK.md
            # names as the benchmark one-liner. The published baseline could
            # therefore drift from what the code produces with no artefact left
            # behind to notice it, which is what happened.
            _write_json(args.output, {
                "mode": "portfolio_walk_forward",
                # When and at which commit: the parity card prints both, so
                # an artefact the code has moved past is stated as old rather
                # than read as current (docs/FROZEN_BENCHMARK.md's own
                # 2026-09-11 note is a baseline that drifted unseen).
                "recorded_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "code_sha": _code_sha(),
                "dataset": getattr(args, "dataset", None),
                "honest": bool(getattr(args, "honest", False)),
                "folds_requested": args.walk_forward,
                "folds_run": len(folds),
                "profitable_folds": prof,
                "mean_oos_return_pct": mean_oos,
                "worst_oos_return_pct": min(rets) if rets else None,
                # Positions, not fills (audit B4-04): `pooled.fills` counts
                # the rows behind them.
                "pooled_trades": pooled_stats(pooled)["trades"],
                # The same reading the console printed above, as data.
                "pooled": pooled_stats(pooled),
                "data_source": data_source,
                "universe": universe,
                "commission_pct": config.commission_pct,
                "slippage_pct": config.slippage_pct,
                "fill_mode": config.fill_mode,
                # The rest of the method, so a record says how it was measured
                # (the parity card prints it): each fold's context-only
                # history, and the breaker's automatic reset.
                "fold_history_bars": int(getattr(args, "fold_history_bars", 0)),
                "breaker_reset_bars": int(getattr(args, "breaker_reset_bars", 0)),
                # The date split, when the run was cut by date: no bar at or
                # after `until` was loaded, and the first fold starts at the
                # first bar at or after `wf_start`. None: not cut.
                "until": until.isoformat() if until is not None else None,
                "wf_start": wf_start.isoformat() if wf_start is not None else None,
                # The leverage every fill was opened at. A record that does
                # not say is the 1x this key was added beside.
                "leverage": config.leverage,
                "folds": [{k: v for k, v in f.items() if not k.startswith("_")}
                          for f in folds],
            })
        # Last, deliberately: the deliverables above must already be on disk.
        _record_walk_forward_validations(folds, pooled, data_source)
        return

    pb = PortfolioBacktester(config, symbols=list(data))
    try:  # cleanup() must run even if run() raises
        result = await pb.run(data)
    finally:
        pb.cleanup()
    # The stamp the doc promises. Without it the saved JSON carried the model
    # default "unknown" — a result that cannot say which data produced it, on
    # the path whose entire purpose is that every A/B arm reads identical bars.
    result.data_source = data_source
    # Derived from the one provenance reading rather than a literal False, so
    # it cannot rot if a synthetic path is ever added to this branch. The gate's
    # most important rule is that synthetic runs record nothing.
    _record_validations(result, used_synthetic=data_source.startswith("synthetic"),
                        data_source=data_source)
    print(_format_result_summary(result))
    print("  Per-symbol breakdown:")
    for sym, row in sorted(pb.per_symbol.items()):
        print(f"    {sym:<16} {row['trades']:>3} trades  net ${row['net_pnl']:>9,.2f}  "
              f"win {row['win_rate']:.0%}")
    print(_attribution_report(result))
    print(_narrative(result, pb.per_symbol))
    if pb.scanner_passes:
        print("  Scanner passes: " + "; ".join(
            f"{n} {why}" for why, n in sorted(pb.scanner_passes.items(), key=lambda kv: -kv[1])))
        print(f"  Its limits: {result.total_limits_filled} filled, "
              f"{result.total_limits_expired} expired, "
              f"{result.total_limits_cancelled_drift} cancelled on drift")
    if args.output:
        _write_json(args.output, {
            **result.model_dump(mode="json", exclude={"equity_curve", "trades"}),
            "per_symbol": pb.per_symbol,
            "scanner_passes": pb.scanner_passes,
            "universe": universe,
            "equity_curve_points": _curve_points(result),
            # The public card's trade list. The full ``trades`` dump is
            # excluded above because it carries dollar fields.
            "trade_breakdown": public_trade_breakdown(result.trades)})


async def _run_walk_forward(args: argparse.Namespace) -> None:
    """Execute walk-forward analysis with the given CLI arguments."""
    _apply_honest_fidelity(args)
    from bot.backtest.walk_forward import run_walk_forward
    config = BacktestConfig(
        symbol=args.symbol, timeframe=args.timeframe, initial_balance=args.balance,
        commission_pct=args.commission, slippage_pct=args.slippage,
        leverage=args.leverage, use_llm=args.use_llm,
        use_recorded_llm=args.use_recorded_llm,
        use_recorded_order_flow=args.use_recorded_order_flow,
        recorded_order_flow_path=args.of_snapshot_path,
        **_preset_gate_kwargs(args),
    )
    print(f"\n  Loading data for {config.symbol}...")
    bars, used_synthetic, data_source = await _load_bars(args, config)
    if len(bars) < 220:
        print(f"  ERROR: walk-forward needs more bars (got {len(bars)}). Try --limit 1000+.")
        sys.exit(1)

    base = {"symbol": args.symbol, "timeframe": args.timeframe,
            "initial_balance": args.balance, "commission_pct": args.commission,
            "slippage_pct": args.slippage, "leverage": args.leverage,
            "use_llm": args.use_llm,
            "use_recorded_llm": args.use_recorded_llm,
            "use_recorded_order_flow": args.use_recorded_order_flow,
            "recorded_order_flow_path": args.of_snapshot_path}
    grid = ([{"confidence_threshold": t} for t in (0.45, 0.5, 0.55, 0.6)]
            if args.wf_optimize else None)
    print(f"  Running {args.walk_forward}-fold walk-forward"
          f"{' with IS optimisation' if grid else ''}...")
    report = await run_walk_forward(bars, base, n_folds=args.walk_forward, param_grid=grid)

    print("\n" + "=" * 60)
    print("  WALK-FORWARD ANALYSIS")
    print("=" * 60)
    print(f"  {report.summary()}\n")
    if used_synthetic:
        print("  ⚠️  SYNTHETIC data "
              f"(data_source={data_source}) — walk-forward numbers are NOT real.\n")
    for f in report.folds:
        chosen = (f" thr={f.chosen.get('confidence_threshold')}"
                  if grid and "confidence_threshold" in f.chosen else "")
        print(f"  fold {f.index}: OOS return {f.oos_return_pct:+6.2f}%  "
              f"win {f.oos_win_rate:.0%}  trades {f.oos_trades:>3}  "
              f"Sharpe {f.oos_sharpe:5.2f}  maxDD {f.oos_max_dd:5.2f}%{chosen}")
    print("=" * 60)

    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with open(out_path, "w") as f:
            json.dump({"summary": report.summary(),
                       "used_synthetic": used_synthetic,
                       "data_source": data_source,
                       "folds": [vars(fl) for fl in report.folds]}, f, indent=2, default=str)
        print(f"  Results saved to {args.output}")


if __name__ == "__main__":
    main()
