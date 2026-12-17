"""
Strategy Lab — run the frozen-snapshot backtester from the web dashboard.

The bot already has a serious backtest engine (honest fee/fill fidelity,
frozen benchmark snapshots with content hashes) that was only reachable from
a shell. This router exposes it to the web app in a tightly-bounded way:

    GET  /lab/meta        what can be run (datasets, symbols, bar ranges)
    POST /lab/run         start ONE backtest job  -> {job_id}
    GET  /lab/status/{id} poll                    -> running | done | error

While `LLM_SUMMARY_HOOKS` is on, a finished run also gets a three-line
plain-English debrief (`bot.core.summary_hooks`), stored beside its result
and never written into it. `/lab/meta` then carries the notice of what is
sent to the model, and a run that sends `"debrief": false` gets none.

Bounded on purpose:
  - one job at a time, process-wide (a backtest saturates a core; a queue of
    them would starve the live engine sharing the host);
  - dataset names are whitelisted against benchmark/ (no path input);
  - symbols must exist in the chosen snapshot's manifest, max 4 per run;
  - last_bars/balance/confidence are clamped to sane ranges;
  - the run happens in a SUBPROCESS (python -m bot.backtest.runner) with a
    hard timeout, so a hung run can't wedge the bridge event loop, and the
    runner's own --strict-data guarantee holds (frozen bars only, no network).

Read-only with respect to the live account: the runner never touches the
exchange in --dataset mode.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, StrictBool, StrictInt

lab_router = APIRouter()

# Resolved per call, not pinned at import: the snapshots moved out from under
# the data/ symlink (see bot/backtest/snapshot.benchmark_root) and the old
# location still works.
def _bench_dir() -> Path:
    from bot.backtest.snapshot import benchmark_root
    return benchmark_root()
_OUT_DIR = Path(os.environ.get("RUNECLAW_STATE_DIR", "data")) / "lab"
_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")
_TIMEOUT_SEC = float(os.environ.get("LAB_TIMEOUT_SEC", "600"))
_MIN_SUBMIT_GAP_SEC = 5.0

# Single-slot job registry.
#
# "Results are kept for the session (small dicts)" is what this said, and it
# was an assumption rather than a bound: `_jobs[job_id] = {...}` appears once
# and no line anywhere deletes from it. Concurrency IS bounded — one job at a
# time, plus a submit gap — so the audit's "unbounded subprocess/job growth"
# names the wrong mechanism; what grew without limit was the RECORD DICT, one
# entry every few seconds for the life of the process, each holding a params
# dict, a full backtest result and up to 2 KB of log tail.
_jobs: dict[str, dict] = {}
_running_id: Optional[str] = None
_last_submit: float = 0.0

#: Finished job records to keep. Poll-after-finish needs a short history, not
#: an archive; anything older is unreachable from the UI anyway.
_MAX_JOBS = 50


def _prune_jobs() -> None:
    """Drop the oldest finished records once the registry exceeds the cap.

    Never evicts the running job: its poller is holding that id and a 404 mid
    run would read as "your backtest vanished".
    """
    if len(_jobs) <= _MAX_JOBS:
        return
    evictable = sorted(
        (j.get("started_at", 0.0), k)
        for k, j in _jobs.items() if k != _running_id
    )
    for _, key in evictable[:len(_jobs) - _MAX_JOBS]:
        _jobs.pop(key, None)


#: Symbols per run. A scanner run ranks its card's whole universe, and its
#: pass has no analyzer to pay for per bar, so it may run every symbol the
#: card was measured on; three of them would be a different backtest.
_MAX_SYMBOLS = 4
_MAX_SCANNER_SYMBOLS = 40


class LabRunRequest(BaseModel):
    dataset: str
    symbols: list[str] = Field(default_factory=list, max_length=_MAX_SCANNER_SYMBOLS)
    last_bars: int = 1500
    confidence_threshold: float = 0.0
    balance: float = 10_000.0
    # Preset entry gates (marketplace "Reproduce in Lab"). All OFF by default so
    # a normal Lab run is unchanged; when set they let the Lab replay a named
    # Strategy-Agent's exact filters (validated/clamped below before reaching
    # the runner). See bot/backtest — BacktestConfig / _rejected_by_preset_gate.
    volume_spike_min: Optional[float] = None
    regime_filter: str = ""
    rsi_max: Optional[float] = None
    rsi_min: Optional[float] = None
    direction: str = ""
    # Closed-bar moving-average replay. All unset means the house pipeline.
    ma_fast: Optional[int] = None
    ma_slow: Optional[int] = None
    ma_timeframe: str = ""
    ma_symbols: str = ""
    ma_target_weight: Optional[float] = None
    ma_max_gross_leverage: Optional[float] = None
    ma_utilization: Optional[float] = None
    leverage: Optional[int] = None
    signal_confidence: Optional[float] = None
    # ATR exit multiples a preset's card was measured with (Scalper's
    # 1.5-ATR stop and 2.0-ATR target). Unset is the analyzer's own levels.
    sl_atr_mult: Optional[float] = None
    tp_atr_mult: Optional[float] = None
    # The breaker reset a card's run modelled (`breaker.reset_bars`): a tripped
    # breaker reset after this many bars. Unset is the runner's own 0, as live.
    # A card measured with a reset and re-run without one is a different
    # backtest under the card's name, so "Reproduce in Lab" forwards it.
    # Strict: a JSON `true` is not a count of bars (lax parsing reads it as 1).
    breaker_reset_bars: Optional[StrictInt] = None
    # The Limit Entry Scanner's own run: the card's ``scanner`` and
    # ``scanner_config``, checked by the same reader the runner uses.
    scanner: str = ""
    scanner_config: Optional[dict] = None
    # The 4h trend filter a card's run applied (its gate block's `trend_4h`).
    # Strict: a 1 or a "true" is not the switch (lax parsing reads both as on).
    trend_4h: Optional[StrictBool] = None
    # The run's debrief (`LLM_SUMMARY_HOOKS`). False leaves it out: nothing of
    # this run is sent to a model. Unset or true is the install's setting.
    # Strict: an opt-out that is not a boolean is refused, never guessed.
    debrief: Optional[StrictBool] = None


def _datasets() -> dict[str, dict]:
    """{name: manifest-summary} for every valid snapshot under data/benchmark."""
    out: dict[str, dict] = {}
    if not _bench_dir().is_dir():
        return out
    for d in sorted(_bench_dir().iterdir()):
        man_path = d / "manifest.json"
        if not d.is_dir() or not _NAME_RE.match(d.name) or not man_path.exists():
            continue
        try:
            man = json.loads(man_path.read_text())
            syms = man.get("symbols", {})
            first = min((v.get("first", "") for v in syms.values()), default="")
            last = max((v.get("last", "") for v in syms.values()), default="")
            out[d.name] = {
                "timeframe": man.get("timeframe", "1h"),
                "symbols": sorted(syms.keys()),
                "bars": max((int(v.get("bars", 0)) for v in syms.values()), default=0),
                "first": first, "last": last,
                "dataset_hash": str(man.get("dataset_hash", ""))[:12],
            }
        except Exception:
            continue
    return out


def _debrief_on() -> bool:
    """Whether `LLM_SUMMARY_HOOKS` is on, read when asked."""
    from bot.llm.flags import SUMMARY_HOOKS, flag_on
    return flag_on(SUMMARY_HOOKS)


@lab_router.get("/lab/meta")
async def lab_meta():
    out: dict = {"datasets": _datasets(),
                 "limits": {"max_symbols": _MAX_SYMBOLS,
                            "max_scanner_symbols": _MAX_SCANNER_SYMBOLS,
                            "last_bars": [200, 6000],
                            "timeout_sec": _TIMEOUT_SEC}}
    if _debrief_on():
        from bot.core.summary_hooks import LAB_NOTICE
        out["debrief"] = {"notice": LAB_NOTICE, "opt_out": {"debrief": False}}
    return out


def _exit_args(req: LabRunRequest) -> tuple[list[str], dict]:
    """Runner flags for the ATR exit multiples a card was measured with.

    The Lab had no field for them, so "Reproduce in Lab" re-ran Scalper
    on the analyzer's levels while its card was measured with a 1.5-ATR stop
    and a 2.0-ATR target: a different backtest under the card's name.
    """
    args: list[str] = []
    params: dict = {}
    for name, flag, raw in (("sl_atr_mult", "--sl-atr-mult", req.sl_atr_mult),
                            ("tp_atr_mult", "--tp-atr-mult", req.tp_atr_mult)):
        if raw is None:
            continue
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not 0.0 < float(raw) <= 20.0:
            raise HTTPException(status_code=400, detail=f"Invalid {name}.")
        args += [flag, str(float(raw))]
        params[name] = float(raw)
    return args, params


def _breaker_args(req: LabRunRequest) -> tuple[list[str], dict]:
    """The runner flag for the breaker reset a card was measured with.

    How the run is measured, not a gate. 0 is the runner's default and adds
    no flag; a count outside a week of 1h bars is refused rather than clamped,
    because a clamped value would reproduce a run nobody recorded.
    """
    raw = req.breaker_reset_bars
    if raw is None:
        return [], {}
    if isinstance(raw, bool) or not isinstance(raw, int) or not 0 <= raw <= 168:
        raise HTTPException(status_code=400, detail="Invalid breaker_reset_bars.")
    return (["--breaker-reset-bars", str(raw)] if raw else []), {"breaker_reset_bars": raw}


def _ma_gate_args(req: LabRunRequest) -> tuple[list[str], dict]:
    """Runner flags for a moving-average replay. Both periods or neither.

    An incomplete pair is refused. Dollar budgets are not accepted here.
    """
    fast, slow = req.ma_fast, req.ma_slow
    if fast is None and slow is None and not (req.ma_timeframe or req.ma_symbols):
        if (req.ma_target_weight is None and req.ma_max_gross_leverage is None
                and req.ma_utilization is None and req.leverage is None
                and req.signal_confidence is None):
            return [], {}
    if isinstance(fast, bool) or not isinstance(fast, int) or not 2 <= fast <= 500:
        raise HTTPException(status_code=400, detail="Invalid ma_fast.")
    if isinstance(slow, bool) or not isinstance(slow, int) or not 2 <= slow <= 500:
        raise HTTPException(status_code=400, detail="Invalid ma_slow.")
    if slow <= fast:
        raise HTTPException(status_code=400, detail="ma_slow must be above ma_fast.")
    # The book opens nothing without these: `ma_margin` answers None for a
    # missing sizing input and the engine then skips the open, and a missing
    # signal confidence skips it too. The run came back as 0 trades and
    # +0.00%, which reads as a measured flat strategy. Refused, by name.
    missing = [name for name, raw in (
        ("ma_target_weight", req.ma_target_weight),
        ("ma_max_gross_leverage", req.ma_max_gross_leverage),
        ("ma_utilization", req.ma_utilization),
        ("signal_confidence", req.signal_confidence),
    ) if raw is None]
    if missing:
        raise HTTPException(
            status_code=400,
            detail=("A moving-average run needs " + ", ".join(missing)
                    + "; without them it cannot size a fill and would report zero trades."))
    args = ["--ma-fast", str(fast), "--ma-slow", str(slow)]
    params: dict = {"ma_fast": fast, "ma_slow": slow}
    tf = (req.ma_timeframe or "").strip()
    if tf:
        if not re.fullmatch(r"1h|4h", tf):
            raise HTTPException(status_code=400, detail="Invalid ma_timeframe.")
        args += ["--ma-timeframe", tf]
        params["ma_timeframe"] = tf
    universe = (req.ma_symbols or "").strip().upper()
    if universe:
        if not re.fullmatch(r"[A-Z0-9]+(,[A-Z0-9]+){0,7}", universe):
            raise HTTPException(status_code=400, detail="Invalid ma_symbols.")
        args += ["--ma-symbols", universe]
        params["ma_symbols"] = universe
    for name, flag, raw, lo, hi in (
        ("ma_target_weight", "--ma-target-weight", req.ma_target_weight, 0.0, 1.0),
        ("ma_max_gross_leverage", "--ma-max-gross-leverage", req.ma_max_gross_leverage, 0.0, 5.0),
        ("ma_utilization", "--ma-utilization", req.ma_utilization, 0.0, 1.0),
    ):
        if raw is None:
            continue
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not lo < float(raw) <= hi:
            raise HTTPException(status_code=400, detail=f"Invalid {name}.")
        value = float(raw)
        args += [flag, str(value)]
        params[name] = value
    if req.leverage is not None:
        if isinstance(req.leverage, bool) or not isinstance(req.leverage, int) or not 1 <= req.leverage <= 125:
            raise HTTPException(status_code=400, detail="Invalid leverage.")
        args += ["--leverage", str(req.leverage)]
        params["leverage"] = req.leverage
    if req.signal_confidence is not None:
        conf = req.signal_confidence
        if isinstance(conf, bool) or not isinstance(conf, (int, float)) or not 0.0 <= float(conf) <= 1.0:
            raise HTTPException(status_code=400, detail="Invalid signal_confidence.")
        args += ["--ma-signal-confidence", str(float(conf))]
        params["signal_confidence"] = float(conf)
    return args, params


def _preset_gate_args(req: LabRunRequest) -> tuple[list[str], dict]:
    """Runner flags and echoed params for a preset's gates, exits and MA book.

    The one place the Lab turns a request into runner flags, so a test can
    hold "Reproduce in Lab" to the generator's own `_gate_args` without
    starting a job.
    """
    # Preset entry gates (marketplace "Reproduce in Lab"). Validated/clamped
    # here before reaching the runner; all optional so a normal run omits them.
    gate_args: list[str] = []
    gate_params: dict = {}
    if req.volume_spike_min is not None:
        vsm = max(0.0, min(50.0, float(req.volume_spike_min)))
        gate_args += ["--volume-spike-min", str(vsm)]
        gate_params["volume_spike_min"] = vsm
    regime = (req.regime_filter or "").strip().upper()
    if regime:
        if not re.fullmatch(r"[A-Z_]{1,20}", regime):
            raise HTTPException(status_code=400, detail="Invalid regime filter.")
        gate_args += ["--regime-filter", regime]
        gate_params["regime_filter"] = regime
    if req.rsi_max is not None:
        rmax = max(1.0, min(100.0, float(req.rsi_max)))
        gate_args += ["--rsi-max", str(rmax)]
        gate_params["rsi_max"] = rmax
    if req.rsi_min is not None:
        rmin = max(1.0, min(100.0, float(req.rsi_min)))
        gate_args += ["--rsi-min", str(rmin)]
        gate_params["rsi_min"] = rmin
    direction = (req.direction or "").strip().lower().replace("-", "_")
    if direction:
        if direction not in ("long_only", "long", "short_only", "short"):
            raise HTTPException(status_code=400, detail="Invalid direction.")
        gate_args += ["--direction", direction]
        gate_params["direction"] = direction
    exit_args, exit_params = _exit_args(req)
    gate_args += exit_args
    gate_params.update(exit_params)
    ma_args, ma_params = _ma_gate_args(req)
    gate_args += ma_args
    gate_params.update(ma_params)
    scanner_args, scanner_params = _scanner_args(req)
    gate_args += scanner_args
    gate_params.update(scanner_params)
    if req.trend_4h is True:
        # The runner's switch (`--trend-4h`): off is no flag, as on the card.
        gate_args.append("--trend-4h")
        gate_params["trend_4h"] = True
    breaker_args, breaker_params = _breaker_args(req)
    gate_args += breaker_args
    gate_params.update(breaker_params)
    return gate_args, gate_params


def _scanner_args(req: LabRunRequest) -> tuple[list[str], dict]:
    """The scanner's runner flags, or a 400 for numbers the runner would refuse.

    A key the scanner does not read is refused too: it would be echoed as a
    parameter of a run that never applied it.
    """
    from bot.core.limit_scanner import (
        SCANNER_KEYS,
        SCANNER_NAME,
        params_from_preset,
        scanner_config_arg,
    )
    name = (req.scanner or "").strip()
    if not name and req.scanner_config is None:
        return [], {}
    if name != SCANNER_NAME:
        raise HTTPException(status_code=400, detail="Unknown scanner.")
    config = req.scanner_config or {}
    stray = sorted(set(config) - set(SCANNER_KEYS))
    if stray or params_from_preset({"scanner": name, **config}) is None:
        raise HTTPException(status_code=400, detail="Invalid scanner_config.")
    return (["--scanner", name, "--scanner-config", scanner_config_arg(config)],
            {"scanner": name, "scanner_config": config})


@lab_router.post("/lab/run")
async def lab_run(req: LabRunRequest):
    global _running_id, _last_submit
    now = time.monotonic()
    if now - _last_submit < _MIN_SUBMIT_GAP_SEC:
        raise HTTPException(status_code=429, detail="Slow down — one submission "
                            "every few seconds.")
    if _running_id and _jobs.get(_running_id, {}).get("status") == "running":
        raise HTTPException(status_code=409, detail="A backtest is already "
                            "running — poll it or wait for it to finish.")

    cats = _datasets()
    if req.dataset not in cats:
        raise HTTPException(status_code=400,
                            detail=f"Unknown dataset. Available: {sorted(cats)}")
    available = set(cats[req.dataset]["symbols"])
    cap = _MAX_SCANNER_SYMBOLS if (req.scanner or "").strip() else _MAX_SYMBOLS
    symbols = [s.strip() for s in req.symbols if s.strip()][:cap]
    if not symbols:
        symbols = sorted(available)[:3]
    bad = [s for s in symbols if s not in available]
    if bad:
        raise HTTPException(status_code=400,
                            detail=f"Not in this snapshot: {bad}")
    last_bars = max(200, min(6000, int(req.last_bars)))
    confidence = max(0.0, min(1.0, float(req.confidence_threshold)))
    balance = max(100.0, min(1_000_000.0, float(req.balance)))

    gate_args, gate_params = _preset_gate_args(req)

    job_id = uuid.uuid4().hex[:12]
    _OUT_DIR.mkdir(parents=True, exist_ok=True)
    out_file = _OUT_DIR / f"{job_id}.json"
    cmd = [
        sys.executable, "-m", "bot.backtest.runner",
        "--dataset", str(_bench_dir() / req.dataset),
        "--symbols", ",".join(symbols),
        "--last-bars", str(last_bars),
        "--confidence-threshold", str(confidence),
        "--balance", str(balance),
        "--honest", "--strict-data",
        "--output", str(out_file),
    ] + gate_args
    _jobs[job_id] = {
        "status": "running", "started_at": time.time(),
        "params": {"dataset": req.dataset, "symbols": symbols,
                   "last_bars": last_bars, "confidence_threshold": confidence,
                   "balance": balance, **gate_params},
    }
    if req.debrief is False:
        # Beside the params, not in them: the params are echoed to the caller.
        _jobs[job_id]["debrief_opt_out"] = True
    _prune_jobs()
    _running_id = job_id
    _last_submit = now
    asyncio.get_running_loop().create_task(_run_job(job_id, cmd, out_file))
    return {"job_id": job_id, "status": "running",
            "params": _jobs[job_id]["params"]}


async def _run_job(job_id: str, cmd: list[str], out_file: Path) -> None:
    global _running_id
    job = _jobs[job_id]
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT)
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(),
                                               timeout=_TIMEOUT_SEC)
        except asyncio.TimeoutError:
            proc.kill()
            job.update(status="error",
                       error=f"Backtest exceeded {_TIMEOUT_SEC:.0f}s — try "
                             "fewer symbols or a smaller last_bars.")
            return
        tail = (stdout or b"").decode(errors="replace")[-2000:]
        if proc.returncode != 0 or not out_file.exists():
            job.update(status="error",
                       error="Backtest run failed.", log_tail=tail)
            return
        result = json.loads(out_file.read_text())
        job.update(status="done", finished_at=time.time(), result=result)
    except Exception as exc:
        # CLASS NAME ONLY. This string is handed straight back by /lab/status,
        # and a raw exception text carries filesystem paths and whatever the
        # failing call put in its message.
        job.update(status="error",
                   error=f"Lab job crashed: {type(exc).__name__}")
    finally:
        try:
            out_file.unlink(missing_ok=True)
        except OSError:
            pass
        if _running_id == job_id:
            _running_id = None
    # After the slot is released: a slow model must not hold the Lab's one
    # job slot, and the result is already there for the poller.
    await _attach_debrief(job)


async def _attach_debrief(job: dict) -> None:
    """Store a debrief beside a finished run's result (`LLM_SUMMARY_HOOKS`).

    Only for a run that ended ``done`` and did not opt out. The result is
    read and never written; whatever the model or this hook does, the job
    stays ``done`` with the result it had.
    """
    if job.get("status") != "done" or job.get("debrief_opt_out") or not _debrief_on():
        return
    blank = {"lines": [], "model": "", "reason": ""}
    try:
        from bot.core import summary_hooks
        notice = summary_hooks.LAB_NOTICE
        job["debrief"] = {**blank, "state": summary_hooks.PENDING, "notice": notice}
        got = await summary_hooks.lab_debrief(job.get("params"), job.get("result"))
        job["debrief"] = {**got, "notice": notice}
    except Exception as exc:
        # CLASS NAME ONLY, as for a crashed job above.
        job["debrief"] = {**blank, "state": "failed",
                          "reason": f"the debrief crashed ({type(exc).__name__})"}


@lab_router.get("/lab/status/{job_id}")
async def lab_status(job_id: str):
    job = _jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown job.")
    out = {"job_id": job_id, "status": job["status"],
           "params": job.get("params"),
           "elapsed_sec": round(time.time() - job["started_at"], 1)}
    if job["status"] == "done":
        out["result"] = job.get("result")
        if "debrief" in job:
            out["debrief"] = job["debrief"]
    elif job["status"] == "error":
        out["error"] = job.get("error")
        if job.get("log_tail"):
            out["log_tail"] = job["log_tail"]
    return out
