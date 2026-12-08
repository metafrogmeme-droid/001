#!/usr/bin/env python3
"""Generate committed, reproducible per-agent benchmark scorecards.

For each real marketplace Strategy-Agent (``RunStrategySkill.PRESETS``) this runs
the engine's HONEST frozen-benchmark backtester with that agent's real entry
gates (confidence / symbols / volume-spike / regime / RSI — see Phase 2a) and
writes a percent/ratio-only scorecard to ``benchmark/scorecards/<slug>.json``
— the directory the catalogue reads. ``benchmark_root()`` resolves it; a path
under ``data/`` is the symlink deploy does not commit.

§4-safe by construction: only percent/ratio metrics are recorded — never a
dollar figure. Every scorecard is stamped with the dataset name + ``dataset_hash``
+ bar count + the exact gates, plus ``code_sha`` and ``recorded_at`` the same
way ``benchmark/majors_1h/result.json`` is stamped, so anyone can re-run the
identical backtest (in the web Strategy Lab or via ``python -m bot.backtest.runner``)
and reproduce it.

The six public metrics are a projection of the runner JSON
(``project_public_metrics``). A missing runner field stays missing — it is
not written as zero.

Usage:
    python -m scripts.gen_agent_scorecards            # default dataset/symbols
    python -m scripts.gen_agent_scorecards --dataset benchmark/majors_1h \
        --symbols BTC/USDT:USDT,ETH/USDT:USDT,SOL/USDT:USDT --last-bars 1500

This is an OFFLINE batch (frozen data, no network). Regenerate + commit whenever
the presets or the benchmark snapshot change.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

from bot.backtest.benchmark_record import code_sha
from bot.backtest.runner import public_row
from bot.backtest.snapshot import benchmark_root, default_benchmark_dir
from bot.compat import UTC

REPO = Path(__file__).resolve().parents[1]

# Percent/ratio metrics only — NEVER a dollar field (§4). These are the keys
# copied from the backtester's result into the public scorecard.
_METRIC_KEYS = (
    "total_return_pct", "profit_factor", "win_rate", "max_drawdown_pct",
    "sharpe_ratio", "sortino_ratio", "calmar_ratio", "total_trades",
)

# The six the public card paints. A projection of the runner JSON, not a
# second arithmetic.
PUBLIC_METRICS = (
    "total_return_pct", "profit_factor", "win_rate",
    "max_drawdown_pct", "sharpe_ratio", "total_trades",
)

# Exit-geometry knobs. Listed as unmodeled until ``_gate_args`` actually
# passes them to the runner.
_EXIT_KEYS = ("sl_atr_mult", "tp_atr_mult")

#: The breaker reset the published cards model: a tripped circuit breaker is
#: reset after this many bars (a day of 1h bars), as an operator would. Without
#: it the house card measured the halt, not the strategy: Full Scan's run
#: tripped once and refused the next 86 ideas at the breaker for the rest of
#: the window. Every card records the value and its trip count beside its
#: figures (``breaker``), and the Lab's reproduce passes the card's own value.
CARD_BREAKER_RESET_BARS = 24

#: A card's walk-forward: this many folds tiling the card's own window, each
#: handed this many earlier bars as fold history. These are the benchmark
#: method's `--walk-forward 6 --fold-history-bars 4824`. Before them every card
#: printed "Folds unmeasured". Every card records both values in ``folds``.
CARD_FOLDS = 6
CARD_FOLD_HISTORY_BARS = 4824


def _slug(key: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(key).lower()).strip("-")


def _scorecard_dir() -> Path:
    """The catalogue's directory, anchored at the repo so a caller whose
    cwd is not the repo root still writes the tree git can commit."""
    root = benchmark_root()
    if not root.is_absolute():
        root = REPO / root
    return root / "scorecards"


def _as_number(v):
    """A real number, or None. Missing, bool, and non-numeric stay None —
    unreadable is not zero."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return v


def project_public_metrics(runner: dict) -> dict:
    """The six public numbers, read off a runner JSON.

    Floats are rounded to 4 decimal places, the scorecard's published
    precision. An absent or non-numeric field is None, never 0.
    """
    out: dict = {}
    for key in PUBLIC_METRICS:
        v = _as_number(runner.get(key) if isinstance(runner, dict) else None)
        if isinstance(v, float):
            out[key] = round(v, 4)
        else:
            out[key] = v
    return out


def measured_metrics(runner: dict) -> dict:
    """The runner's own metric block, percent/ratio only, unrounded beyond
    what the runner already wrote. This is the source ``metrics`` projects."""
    out: dict = {}
    for key in _METRIC_KEYS:
        v = _as_number(runner.get(key) if isinstance(runner, dict) else None)
        out[key] = v
    return out


def project_metrics(runner: dict) -> dict:
    """Every published metric, at the scorecard's 4-decimal precision."""
    out: dict = {}
    src = measured_metrics(runner)
    for key, v in src.items():
        out[key] = round(v, 4) if isinstance(v, float) else v
    return out


#: The window a card is measured on unless its preset names its own.
DEFAULT_CARD_SYMBOLS = ("BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT")
DEFAULT_CARD_BARS = 1500


def _ccxt_symbol(sym: str) -> str:
    from bot.core.strategy_gate import perp_symbol
    return perp_symbol(sym)


def card_window(cfg: dict) -> tuple[str, list[str], int]:
    """(dataset directory, symbols, bars) this preset's card is measured on.

    The house window is the majors snapshot's BTC, ETH and SOL over the last
    1,500 bars. A preset that ranks its own universe names its own snapshot
    (``scorecard_window``) and is measured on every symbol it lists; the
    house window would cover three of them, which is not the book.
    """
    win = cfg.get("scorecard_window") if isinstance(cfg, dict) else None
    if isinstance(win, dict) and isinstance(win.get("dataset"), str) and win["dataset"]:
        bars = win.get("last_bars")
        if isinstance(bars, bool) or not isinstance(bars, int) or bars < 1:
            raise ValueError(f"scorecard_window.last_bars is not a bar count: {bars!r}")
        syms = cfg.get("symbols")
        if not isinstance(syms, (list, tuple)) or not syms:
            raise ValueError("a preset with its own window names its symbols")
        root = benchmark_root()
        if not root.is_absolute():
            root = REPO / root
        return (str(root / win["dataset"]), [_ccxt_symbol(x) for x in syms], bars)
    return (default_benchmark_dir(), list(DEFAULT_CARD_SYMBOLS), DEFAULT_CARD_BARS)


def _gate_args(cfg: dict) -> list[str]:
    """Map a preset's real filters onto the runner's flags.
    Exit multiples are emitted because the runner applies them. A multiple
    this does not emit stays in ``unmodeled``."""
    from bot.core.limit_scanner import (
        SCANNER_NAME,
        preset_is_limit_scanner,
        scanner_config,
        scanner_config_arg,
        trend_filter_on,
    )
    args: list[str] = []
    if preset_is_limit_scanner(cfg):
        # The scanner is the whole entry rule: its own numbers, as one JSON
        # object, which the runner reads back through `params_from_preset`,
        # and the 4h trend filter when the preset records it.
        return (["--scanner", SCANNER_NAME, "--scanner-config",
                 scanner_config_arg(scanner_config(cfg))]
                + (["--trend-4h"] if trend_filter_on(cfg) else []))
    if cfg.get("confidence_threshold") is not None:
        args += ["--confidence-threshold", str(cfg["confidence_threshold"])]
    if cfg.get("volume_spike_min") is not None:
        args += ["--volume-spike-min", str(cfg["volume_spike_min"])]
    if cfg.get("regime"):
        args += ["--regime-filter", str(cfg["regime"])]
    if cfg.get("rsi_threshold") is not None:
        args += ["--rsi-max", str(cfg["rsi_threshold"])]
    if cfg.get("rsi_min") is not None:
        args += ["--rsi-min", str(cfg["rsi_min"])]
    if cfg.get("direction"):
        args += ["--direction", str(cfg["direction"])]
    if cfg.get("sl_atr_mult") is not None:
        args += ["--sl-atr-mult", str(cfg["sl_atr_mult"])]
    if cfg.get("tp_atr_mult") is not None:
        args += ["--tp-atr-mult", str(cfg["tp_atr_mult"])]
    fast = cfg.get("fast_period")
    slow = cfg.get("slow_period")
    if (isinstance(fast, int) and not isinstance(fast, bool)
            and isinstance(slow, int) and not isinstance(slow, bool)):
        args += ["--ma-fast", str(fast), "--ma-slow", str(slow)]
        if cfg.get("ma_timeframe"):
            args += ["--ma-timeframe", str(cfg["ma_timeframe"])]
        syms = cfg.get("symbols")
        if isinstance(syms, (list, tuple)) and syms:
            args += ["--ma-symbols", ",".join(str(s) for s in syms)]
        from bot.core.strategy_catalog import _ma_book_can_size
        sized = _ma_book_can_size(cfg)
        for flag, key in (
            ("--ma-target-weight", "target_weight"),
            ("--ma-max-gross-leverage", "max_gross_leverage"),
            ("--ma-utilization", "utilization"),
            ("--leverage", "leverage"),
            ("--ma-signal-confidence", "signal_confidence"),
        ):
            # Leverage is the fill's leverage. The fill reads it only after
            # the margin inputs produce a size. Without those, passing the
            # flag would describe a leverage the book does not apply.
            if key == "leverage" and not sized:
                continue
            val = cfg.get(key)
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                continue
            args += [flag, str(val)]
    return args


# Percent exits the runner does not apply. The trail is an ATR stage table
# and partial closes are R-multiples, so these stay named rather than filled.
_PERCENT_EXIT_KEYS = ("trailing_stop_pct", "take_profit_pct", "hard_stop_loss_pct")


def publishes_scorecard(cfg: dict) -> bool:
    """Whether ``generate`` writes a frozen card for this preset.

    ``strategy_catalog.publishes_scorecard``: the card's own sentence and
    this decision are one reading. A preset whose recorded knobs do not
    size a fill gets no card (ALT Sweep would be a zero-trade book), and
    the daily rotation's bar size is not a majors 1h run's either.
    """
    from bot.core.strategy_catalog import publishes_scorecard as _publishes
    return _publishes(cfg)


def _unmodeled(cfg: dict) -> list[str]:
    """Knobs the runner was not asked to apply.

    An exit multiple ``_gate_args`` emits is in the number. A percent trail,
    target, or hard stop is never emitted. A recorded scale-out, risk ratio,
    margin mode or position count has no runner flag, so it stays named.
    Leverage stays named when the fill path cannot size, because that is when
    ``_gate_args`` does not emit it. The daily rotation's list is its own
    `UNAPPLIED_KEYS`, the knobs its how-line names as recorded and not
    applied, leverage and utilization among them.
    """
    from bot.core.strategy_catalog import UNAPPLIED_PRESET_KEYS
    from bot.core.vol_rotation import UNAPPLIED_KEYS, preset_is_vol_rotation
    if preset_is_vol_rotation(cfg):
        return [key for key in UNAPPLIED_KEYS if cfg.get(key) is not None]
    emitted = set(_gate_args(cfg))
    out: list[str] = []
    if cfg.get("sl_atr_mult") is not None and "--sl-atr-mult" not in emitted:
        out.append("sl_atr_mult")
    if cfg.get("tp_atr_mult") is not None and "--tp-atr-mult" not in emitted:
        out.append("tp_atr_mult")
    seen = set(out)
    for key in _PERCENT_EXIT_KEYS:
        if cfg.get(key) is not None and key not in seen:
            out.append(key)
            seen.add(key)
    flag_for = {"leverage": "--leverage"}
    for key in UNAPPLIED_PRESET_KEYS:
        if cfg.get(key) is None or key in seen:
            continue
        flag = flag_for.get(key)
        if flag is not None and flag in emitted:
            continue
        out.append(key)
        seen.add(key)
    return out


def preset_universe_covered(cfg: dict, run_symbols: list[str]) -> bool:
    """True when this run's markets are the preset's universe.

    A preset with no explicit list, or the top-volume rule, is the house scan
    the frozen window already scores. An explicit list is covered only when
    every symbol is in the run. One overlapping name is not the book, and a
    run that does not cover the list does not get a scorecard.
    """
    from bot.core.strategy_gate import _base
    syms = cfg.get("symbols") if isinstance(cfg, dict) else None
    if syms is None or syms == "top3_volume":
        return True
    if isinstance(syms, str):
        return True
    if not isinstance(syms, list | tuple) or not syms:
        return False
    run = {_base(s) for s in run_symbols if str(s).strip()}
    need = {_base(s) for s in syms if str(s).strip()}
    if not need:
        return False
    return need <= run


def _breakdown_rows(runner: dict) -> list[dict]:
    """The runner's percent-only trade list. A missing list is not an empty
    book — the caller refuses to publish."""
    rows = runner.get("trade_breakdown") if isinstance(runner, dict) else None
    if not isinstance(rows, list):
        raise ValueError("runner JSON has no trade_breakdown")
    # Re-project through the one breakdown function so a runner that stuffed
    # a dollar key into a row cannot land it on the card.
    class _Row:
        def __init__(self, raw: dict):
            self.direction = raw.get("direction")
            self.entry_regime = raw.get("regime", raw.get("entry_regime"))
            self.setup = raw.get("setup")
            self.signal_type = raw.get("signal_type")
            self.exit_reason = raw.get("exit_reason")
            self.pnl_pct = raw.get("pnl_pct")
            self.confidence = raw.get("confidence")
            self.volume_spike_ratio = raw.get("volume_spike_ratio")
            self.fills = raw.get("fills")

    # The runner's rows are positions already; this only re-projects them.
    return [public_row(_Row(r) if isinstance(r, dict) else r) for r in rows]


def scorecard_gates(cfg: dict) -> dict:
    """The gate block written onto a scorecard. One reading of the preset.

    Moving-average keys are added only when this preset has them, so the
    other presets' gate blocks stay the shape already on their cards.
    Dollar budgets are not gates.
    """
    gates = {
        "confidence_threshold": cfg.get("confidence_threshold"),
        "volume_spike_min": cfg.get("volume_spike_min"),
        "regime_filter": cfg.get("regime") or None,
        "rsi_max": cfg.get("rsi_threshold"),
        "rsi_min": cfg.get("rsi_min"),
        "direction": cfg.get("direction"),
        "symbols": cfg.get("symbols"),
    }
    # The exit multiples the runner applied (`_gate_args` emits them), so the
    # Lab can re-run what the card measured. Added only when the preset has
    # them, so the other cards' gate blocks keep their shape.
    for key in _EXIT_KEYS:
        if cfg.get(key) is not None:
            gates[key] = cfg.get(key)
    fast = cfg.get("fast_period")
    slow = cfg.get("slow_period")
    if (isinstance(fast, int) and not isinstance(fast, bool)
            and isinstance(slow, int) and not isinstance(slow, bool)):
        syms = cfg.get("symbols")
        joined = ",".join(str(s) for s in syms) if isinstance(syms, (list, tuple)) else None
        gates["ma_fast"] = fast
        gates["ma_slow"] = slow
        gates["ma_timeframe"] = cfg.get("ma_timeframe") or None
        gates["ma_symbols"] = joined
        gates["max_gross_leverage"] = cfg.get("max_gross_leverage")
        gates["target_weight"] = cfg.get("target_weight")
        gates["utilization"] = cfg.get("utilization")
        gates["leverage"] = cfg.get("leverage")
        gates["signal_confidence"] = cfg.get("signal_confidence")
        gates["schedule_hours"] = cfg.get("schedule_hours")
    from bot.core.limit_scanner import (
        SCANNER_NAME,
        TREND_KEY,
        preset_is_limit_scanner,
        scanner_config,
        trend_filter_on,
    )
    if preset_is_limit_scanner(cfg):
        gates["scanner"] = SCANNER_NAME
        gates["scanner_config"] = scanner_config(cfg)
        # Added only when the run applied it (`_gate_args`), so a card
        # without the filter keeps the shape it had.
        if trend_filter_on(cfg):
            gates[TREND_KEY] = True
    # A knob the runner was not asked to apply is not a gate of the number.
    for key in _unmodeled(cfg):
        gates.pop(key, None)
    return gates


def scorecard_note(cfg: dict) -> str:
    """The card's note. The moving-average sentence says which bars were read."""
    note = ("Design backtest on FROZEN benchmark data — percent/ratio "
            "only, never a dollar figure. Re-run the identical backtest "
            "in the Strategy Lab to reproduce.")
    from bot.core.limit_scanner import BACKTEST_READS, preset_is_limit_scanner
    if preset_is_limit_scanner(cfg):
        return (note + " The Limit Entry Scanner's pass replaces the analyzer: "
                + BACKTEST_READS + " After a fill the position runs the scanner's own exits, "
                "never the house's.")
    fast = cfg.get("fast_period")
    slow = cfg.get("slow_period")
    if not (isinstance(fast, int) and not isinstance(fast, bool)
            and isinstance(slow, int) and not isinstance(slow, bool)):
        return note
    note += (
        f" Direction is the closed-bar {fast}/{slow} simple moving average, "
        "and the position reverses only when that relationship changes. "
    )
    target_raw = cfg.get("ma_timeframe")
    source_raw = cfg.get("ma_source_timeframe")
    if (isinstance(target_raw, str) and target_raw.strip()
            and isinstance(source_raw, str) and source_raw.strip()
            and target_raw.strip() != source_raw.strip()):
        target = target_raw.strip()
        source = source_raw.strip()
        note += (
            f"The average is read on closed {target} bars resampled from {source} "
            f"bars; a trailing unfinished {target} group is dropped. "
        )
    else:
        note += "The average is read on the run's closed bars. "
    note += (
        "The fill is that closed bar's close. "
        "The house risk gate does not size or exit this book."
    )
    conf = cfg.get("signal_confidence")
    if isinstance(conf, (int, float)) and not isinstance(conf, bool):
        note += (
            f" Each row's confidence is the signal's stated {conf}, "
            "not a measured probability."
        )
    pending = _unmodeled(cfg)
    if pending:
        note += (
            " Recorded and not applied: " + ", ".join(pending) + "."
            " These knobs are not in the number."
        )
    return note


def breaker_args(reset_bars: int) -> list[str]:
    """The runner flag for a card's breaker reset; none at 0 (the runner's own
    default). Kept out of ``_gate_args``: the reset is how the run is
    measured, not a gate of the preset, and the Lab forwards it the same way
    (`bot/api/lab.py`)."""
    n = int(reset_bars)
    if n < 0:
        raise ValueError(f"breaker_reset_bars {n} < 0")
    return ["--breaker-reset-bars", str(n)] if n else []


def _count_or_raise(name: str, v) -> int:
    """A count the runner reported, or ValueError. ``True`` and ``2.0`` are
    not counts, and a missing one is not zero."""
    if not isinstance(v, int) or isinstance(v, bool) or v < 0:
        raise ValueError(f"runner reported no {name} ({v!r})")
    return v


def breaker_block(runner: dict, requested_reset_bars: int) -> dict:
    """The card's ``breaker``: the reset the run modelled and how many times the
    breaker opened, both as the runner reported them. A runner that did not
    report them, or ran a different reset from the one asked for, is refused:
    the portfolio loop once accepted the flag and ignored it."""
    reset = _count_or_raise("breaker_reset_bars", runner.get("breaker_reset_bars"))
    trips = _count_or_raise("breaker_trips", runner.get("breaker_trips"))
    if reset != int(requested_reset_bars):
        raise ValueError(f"runner ran breaker_reset_bars={reset}, "
                         f"the card asked for {requested_reset_bars}")
    return {"reset_bars": reset, "trips": trips}


def card_window_start(dataset: str, symbols: list[str], last_bars: int) -> datetime:
    """The first bar of the card's window: the earliest first bar among the
    symbols' newest ``last_bars`` bars, cut the way the card's own run cuts
    them (``runner._tail_bars``)."""
    from bot.backtest import snapshot as _snap
    from bot.backtest.runner import _tail_bars
    man = _snap.load_manifest_multi(dataset)
    cut = argparse.Namespace(last_bars=last_bars)
    firsts = []
    for sym in symbols:
        window = _tail_bars(_snap.load_symbol_multi(dataset, sym, man), cut)
        if not window:
            raise ValueError(f"{sym} has no bars in {dataset}")
        firsts.append(window[0].timestamp)
    if not firsts:
        raise ValueError("a card window needs at least one symbol")
    return min(firsts)


def folds_block(wf: dict, *, requested: int, wf_start: datetime) -> dict:
    """The card's ``folds``: how many folds of its walk-forward ran, were
    profitable and took a trade, read off the runner's walk-forward JSON.

    A walk-forward the runner did not run as asked (another fold count,
    window or fold history) is refused. So is a fold whose trade count cannot
    be read: an unreadable fold is not one that took no trade."""
    if wf.get("mode") != "portfolio_walk_forward":
        raise ValueError(f"not a portfolio walk-forward ({wf.get('mode')!r})")
    if wf.get("folds_requested") != requested:
        raise ValueError(f"runner ran {wf.get('folds_requested')!r} folds, "
                         f"the card asked for {requested}")
    if wf.get("wf_start") != wf_start.isoformat():
        raise ValueError(f"runner started the folds at {wf.get('wf_start')!r}, "
                         f"the card asked for {wf_start.isoformat()}")
    if wf.get("fold_history_bars") != CARD_FOLD_HISTORY_BARS:
        raise ValueError(f"runner handed {wf.get('fold_history_bars')!r} bars of fold "
                         f"history, the card asked for {CARD_FOLD_HISTORY_BARS}")
    run = _count_or_raise("folds_run", wf.get("folds_run"))
    profitable = _count_or_raise("profitable_folds", wf.get("profitable_folds"))
    folds = wf.get("folds")
    if not isinstance(folds, list) or len(folds) != run:
        raise ValueError(f"runner listed {len(folds) if isinstance(folds, list) else None} "
                         f"folds and reported {run} run")
    traded = 0
    for f in folds:
        trades = f.get("trades") if isinstance(f, dict) else None
        traded += _count_or_raise("fold trade count", trades) > 0
    if not profitable <= traded:
        raise ValueError(f"{profitable} profitable folds, but only {traded} traded")
    return {"requested": requested, "run": run, "profitable": profitable, "traded": traded,
            "wf_start": wf_start.isoformat(), "fold_history_bars": CARD_FOLD_HISTORY_BARS}


def build_card(*, preset_key: str, cfg: dict, runner: dict, dataset_name: str,
               dataset_hash: str, symbols: list[str], last_bars: int,
               code_sha_value: str | None, recorded_at: str,
               breaker_reset_bars: int = CARD_BREAKER_RESET_BARS,
               folds: dict | None = None) -> dict:
    """One scorecard. Metrics are ``project_metrics(runner)`` and nothing else.
    ``folds`` is ``folds_block`` of the card's walk-forward. A card built
    without one carries no ``folds``, and the page says "Folds unmeasured"."""
    rows = _breakdown_rows(runner)
    n = _as_number(runner.get("total_trades"))
    if isinstance(n, int) and len(rows) != n:
        raise ValueError(
            f"{preset_key}: trade_breakdown has {len(rows)} rows, "
            f"runner total_trades is {n}")
    measured = measured_metrics(runner)
    card = {
        "format": "runeclaw.agent.scorecard.v1",
        "agent_id": _slug(preset_key),
        "preset": preset_key,
        "dataset": dataset_name,
        "dataset_hash": dataset_hash,
        "symbols": list(symbols),
        "bars": last_bars,
        "gates": scorecard_gates(cfg),
        "unmodeled": _unmodeled(cfg),
        # The runner's own figures. ``metrics`` is the projection of this
        # block; editing one percent without the other fails the check.
        "measured": measured,
        "metrics": project_metrics(runner),
        "breaker": breaker_block(runner, breaker_reset_bars),
        "trades": rows,
        "engine": "runeclaw.backtest",
        "honest": True,
        "recorded_at": recorded_at,
        "code_sha": code_sha_value,
        "note": scorecard_note(cfg),
    }
    if folds is not None:
        card["folds"] = folds
    return card


def _runner_json(preset_key: str, flags: list[str]) -> dict:
    """Run the backtest runner with ``flags`` and return the JSON it wrote."""
    with tempfile.NamedTemporaryFile("r", suffix=".json", delete=False) as tf:
        out_path = tf.name
    cmd = [sys.executable, "-m", "bot.backtest.runner", *flags, "-o", out_path]
    print(f"  [{preset_key}] {' '.join(cmd[3:])}", flush=True)
    proc = subprocess.run(cmd, cwd=str(REPO), timeout=1800)
    if proc.returncode != 0:
        raise SystemExit(f"runner failed for {preset_key} (exit {proc.returncode})")
    with open(out_path) as fh:
        res = json.load(fh)
    Path(out_path).unlink(missing_ok=True)
    return res


def _run_one(preset_key: str, cfg: dict, dataset: str, symbols: str,
             last_bars: int, breaker_reset_bars: int = 0) -> dict:
    return _runner_json(preset_key, [
        "--dataset", dataset, "--symbols", symbols,
        "--last-bars", str(last_bars), "--honest", "--strict-data",
    ] + _gate_args(cfg) + breaker_args(breaker_reset_bars))


def _run_folds(preset_key: str, cfg: dict, dataset: str, symbols: str,
               wf_start: datetime, breaker_reset_bars: int = 0) -> dict:
    """The card's walk-forward. Its folds tile the card's window by date, so
    the run reads the whole dataset: cutting it to the window would leave the
    first fold no history."""
    return _runner_json(preset_key, [
        "--dataset", dataset, "--symbols", symbols, "--honest", "--strict-data",
        "--walk-forward", str(CARD_FOLDS),
        "--fold-history-bars", str(CARD_FOLD_HISTORY_BARS),
        "--wf-start", wf_start.isoformat(),
    ] + _gate_args(cfg) + breaker_args(breaker_reset_bars))


def generate(dataset: str, symbols: str, last_bars: int,
             preset: str = "",
             breaker_reset_bars: int = CARD_BREAKER_RESET_BARS) -> list[str]:
    from bot.backtest.snapshot import load_manifest_multi
    from bot.skills.skill_registry import RunStrategySkill

    man = load_manifest_multi(dataset)
    dataset_hash = man.get("dataset_hash", "")
    if not dataset_hash:
        raise SystemExit(f"manifest for {dataset} has no dataset_hash")
    dataset_name = Path(dataset).name
    sym_list = [s.strip() for s in symbols.split(",") if s.strip()]
    stamped_at = datetime.now(UTC).isoformat(timespec="seconds")
    stamped_sha = code_sha()

    # The catalogue reads benchmark/scorecards (the committable tree). Writing
    # under data/benchmark lands on the runtime symlink and the Agents tab
    # keeps serving the previous file.
    out_dir = _scorecard_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    want = preset.strip().lower().replace("-", " ")
    matched = False
    for key, cfg in RunStrategySkill.PRESETS.items():
        if want and want not in (key, _slug(key).replace("-", " ")):
            continue
        matched = True
        if not publishes_scorecard(cfg):
            if want:
                from bot.core.strategy_catalog import _unapplied_knobs
                from bot.core.vol_rotation import preset_is_vol_rotation
                daily = (" A majors 1h run is not this daily book."
                         if preset_is_vol_rotation(cfg) else "")
                raise SystemExit(
                    f"{key}: no scorecard is published. "
                    f"{_unapplied_knobs(cfg)}{daily}")
            continue
        if not preset_universe_covered(cfg, sym_list):
            print(f"  [{key}] omitted: this run's symbols are not its universe. "
                  "No scorecard written.", flush=True)
            continue
        res = _run_one(key, cfg, dataset, symbols, last_bars,
                       breaker_reset_bars=breaker_reset_bars)
        start = card_window_start(dataset, sym_list, last_bars)
        folds = folds_block(
            _run_folds(key, cfg, dataset, symbols, start,
                       breaker_reset_bars=breaker_reset_bars),
            requested=CARD_FOLDS, wf_start=start)
        card = build_card(
            preset_key=key, cfg=cfg, runner=res,
            dataset_name=dataset_name, dataset_hash=dataset_hash,
            symbols=sym_list, last_bars=last_bars,
            code_sha_value=stamped_sha, recorded_at=stamped_at,
            breaker_reset_bars=breaker_reset_bars, folds=folds,
        )
        path = out_dir / f"{card['agent_id']}.json"
        path.write_text(json.dumps(card, indent=2, sort_keys=True) + "\n")
        written.append(str(path.relative_to(REPO)))
        m = card["metrics"]
        print(f"    -> {path.name}: ret {m.get('total_return_pct')}% "
              f"PF {m.get('profit_factor')} trades {m.get('total_trades')} "
              f"breaker trips {card['breaker']['trips']} | folds "
              f"{folds['profitable']} of {folds['run']} profitable, "
              f"{folds['traded']} traded",
              flush=True)
    if want and not written:
        if matched:
            raise SystemExit(
                f"{preset!r} is a preset, and this run's symbols are not its "
                "universe. No scorecard was written.")
        raise SystemExit(f"no preset matched {preset!r}")
    return written


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dataset", default=None,
                    help="Default: the preset's own window (card_window), else the majors.")
    ap.add_argument("--symbols", default=None)
    ap.add_argument("--last-bars", type=int, default=None)
    ap.add_argument("--preset", default="",
                    help="Only this preset key or slug. Other scorecards are left as they are.")
    ap.add_argument("--breaker-reset-bars", type=int, default=CARD_BREAKER_RESET_BARS,
                    help="Reset a tripped breaker after N bars (0 = never, as live). "
                         "Recorded on every card it writes.")
    args = ap.parse_args()
    from bot.skills.skill_registry import RunStrategySkill
    want = args.preset.strip().lower().replace("-", " ")
    own = next((cfg for key, cfg in RunStrategySkill.PRESETS.items()
                if want and want in (key, _slug(key).replace("-", " "))), {})
    dataset, symbols, bars = card_window(own)
    args.dataset = args.dataset or dataset
    args.symbols = args.symbols or ",".join(symbols)
    args.last_bars = args.last_bars or bars
    print(f"Generating agent scorecards on {args.dataset} "
          f"({args.symbols}, {args.last_bars} bars, breaker reset "
          f"{args.breaker_reset_bars} bars)…")
    written = generate(args.dataset, args.symbols, args.last_bars, preset=args.preset,
                       breaker_reset_bars=args.breaker_reset_bars)
    print(f"\nWrote {len(written)} scorecards:\n  " + "\n  ".join(written))


if __name__ == "__main__":
    main()
