"""
RUNECLAW Configuration -- AI Trading Command Core
All settings loaded from environment with safe defaults.
Simulation mode is ON by default; live trading requires explicit opt-in.

C2-08: CONFIG is a frozen dataclass instantiated at import time from environment
variables. Changes to env vars after import have NO effect without a full process
restart. RuntimeState handles hot-reloadable runtime flags (e.g. kill switch,
simulation override).
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Optional

from dotenv import load_dotenv

# ── Env precedence (RC-AUD-019, flipped 2026-07-11) ─────────────────────────
# .env is now the SOURCE OF TRUTH: load_dotenv(override=True), so a key present
# in .env replaces any value inherited from the process/OS environment.
#     .env file  >  process/OS env  >  in-code default
#
# Live incident (2026-07-11): the operator edited the LLM_TIER_* model ids in
# .env, but stale exports inherited from the shell/supervisor silently WON
# (the old override=False precedence), so every tier kept calling a dead model
# id and the bot ran on the rule engine while looking configured. The operator
# edits exactly one file — .env — and that file must take effect on restart.
#
# Escape hatch: set RUNECLAW_ENV_INHERIT=1 in the PROCESS environment to keep
# the old behaviour (process env wins) for deployments that deliberately inject
# config via the environment (docker/systemd/CI). Note that keys NOT present in
# .env are never touched under either mode, so one-off CLI exports for A/B runs
# (e.g. RSI_OVERSOLD_BLOCK=32 python -m bot.backtest.runner) keep working as
# long as the key is not also set in .env.
#
# To tell "inherited from the process env" apart from "loaded from .env" we
# snapshot os.environ BEFORE load_dotenv — afterwards the two sources are
# indistinguishable because load_dotenv injects .env keys into os.environ.
_ENV_INHERIT_MODE: bool = (
    os.environ.get("RUNECLAW_ENV_INHERIT", "").strip().lower()
    in ("1", "true", "yes", "on"))
_PRE_DOTENV_ENV: dict[str, str] = dict(os.environ)
_PRE_DOTENV_ENV_KEYS: frozenset[str] = frozenset(_PRE_DOTENV_ENV)

# Deployment robustness: resolve .env from the REPO ROOT (parent of bot/)
# rather than relying on the process CWD. Bare load_dotenv() only searches from
# the current working directory upward, so a bot started from any other
# directory silently loads NO .env — the exact fragility flagged in the deploy
# report (config relied on CWD being the repo dir at startup). We pass an
# explicit path when the repo-root .env exists, and fall back to the default
# CWD search otherwise so env-var-only / alternate-location deployments (e.g. a
# systemd unit that injects vars directly, or a .env placed elsewhere) still
# work exactly as before.
from pathlib import Path as _Path  # noqa: E402

_REPO_ROOT_ENV = _Path(__file__).resolve().parent.parent / ".env"
_DOTENV_OVERRIDE: bool = not _ENV_INHERIT_MODE
if _REPO_ROOT_ENV.is_file():
    load_dotenv(dotenv_path=_REPO_ROOT_ENV, override=_DOTENV_OVERRIDE)
else:
    load_dotenv(override=_DOTENV_OVERRIDE)

# ── Secrets vault: self-heal a wiped .env ──────────────────────────────────
# After .env is loaded, mirror the operator's present secrets into an encrypted
# vault under data/ and restore any the environment has lost — so a redeploy
# that wipes .env comes back fully authenticated instead of failing to place
# stops (the recurring 40012 naked-position incident). Runs HERE, before CONFIG
# reads os.environ. Fully no-op when disabled / crypto-absent / nothing to do;
# fail-open so a vault error can never block startup.
try:
    from bot.core.secrets_vault import seed_and_restore as _seed_and_restore
    _seed_and_restore()
except Exception as _vault_exc:  # pragma: no cover - defensive
    import logging as _vlog
    _vlog.getLogger(__name__).debug("secrets vault skipped: %s", _vault_exc)


def _detect_replaced_inherited_keys(
        pre_env: dict, post_env: dict) -> list[str]:
    """Keys whose inherited process-env value was REPLACED by .env under
    override mode. Pure function of the two snapshots — testable without
    touching the ambient environment. Sorted for deterministic logging."""
    return sorted(
        k for k, v in pre_env.items()
        if k in post_env and post_env[k] != v)


# Inherited keys that .env replaced (empty in inherit mode, where .env never
# overrides). Logged at startup so a precedence flip is never silent.
_REPLACED_INHERITED_KEYS: list[str] = _detect_replaced_inherited_keys(
    _PRE_DOTENV_ENV, dict(os.environ))

# Safety switches whose accidental inheritance from the process environment is
# dangerous enough to warn about at import time.
_SAFETY_SWITCH_KEYS: tuple[str, ...] = (
    "SIMULATION_MODE",
    "LIVE_TRADING_ENABLED",
    "BITGET_SANDBOX",
)


def _detect_inherited_safety_switches(pre_keys: frozenset[str] | set[str]) -> list[str]:
    """Return the safety-switch keys that were present in the process env
    *before* load_dotenv (i.e. inherited, not sourced from .env).

    Pure function (operates only on the passed-in key set) so it is
    deterministic and testable independent of the ambient environment.
    """
    return [k for k in _SAFETY_SWITCH_KEYS if k in pre_keys]


# Keys that were inherited from the process/OS environment and therefore
# override .env for the safety switches (RC-AUD-019).
_INHERITED_SAFETY_SWITCHES: list[str] = _detect_inherited_safety_switches(_PRE_DOTENV_ENV_KEYS)


def _warn_inherited_safety_switches() -> None:
    """RC-AUD-019 (updated for the precedence flip): warn when a safety
    switch's EFFECTIVE value comes from the inherited process environment.

    Under the new default (.env wins), an inherited safety switch only
    governs when .env did not replace it — i.e. the key is absent from .env,
    or RUNECLAW_ENV_INHERIT=1 keeps the old precedence. Also logs every
    inherited key that .env replaced, so the precedence flip is never silent.
    """
    import logging as _logging
    _log = _logging.getLogger(__name__)
    if _REPLACED_INHERITED_KEYS:
        _log.warning(
            ".env OVERRODE %d inherited process-env key(s): %s "
            "(precedence: .env > process env; set RUNECLAW_ENV_INHERIT=1 to "
            "keep inherited values instead).",
            len(_REPLACED_INHERITED_KEYS), ", ".join(_REPLACED_INHERITED_KEYS),
        )
    for _key in _INHERITED_SAFETY_SWITCHES:
        if _key in _REPLACED_INHERITED_KEYS:
            continue  # .env replaced it — the operator's file governs.
        _log.warning(
            "Safety switch %s=%r comes from the INHERITED process environment "
            "(not replaced by .env — the key is absent from .env%s). If this "
            "was not intended, unset it in the process/container environment "
            "or set it explicitly in .env.",
            _key, os.environ.get(_key, ""),
            " or RUNECLAW_ENV_INHERIT=1 is keeping inherited values"
            if _ENV_INHERIT_MODE else "",
        )


_warn_inherited_safety_switches()


def _env(key: str, default: str = "") -> str:
    return os.getenv(key, default)


def _env_secret(key: str, default: str = "") -> str:
    """Load a credential env var, stripping the two things a hand-edited
    .env silently gets wrong and that a venue then rejects as an invalid
    key (Bitget 40006):

      - surrounding whitespace / trailing newline (BITGET_API_KEY=abc␣)
      - a matched pair of surrounding quotes (BITGET_API_KEY="abc")

    A key wearing quotes or a stray space is sent verbatim to the exchange
    and fails auth — which, on a redeploy that wiped .env and forced a
    hand re-entry, left a live position unprotected (2026-07-14 incident).
    Interior characters are never touched; a value that is only quotes/
    whitespace collapses to empty, same as unset."""
    raw = os.getenv(key, default)
    if raw is None:
        return default
    v = raw.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
        v = v[1:-1].strip()
    return v


def _env_secret_any(*keys: str, default: str = "") -> str:
    """First non-empty _env_secret across several env var NAMES.

    For credentials that have drifted names across deployments. Live incident
    (2026-07): the Bitget passphrase lived in ``BITGET_API_PASSPHRASE`` in an
    operator's .env, but the code only read ``BITGET_PASSPHRASE`` — so the engine
    account silently failed auth ("bitget requires password") with unprotected
    positions. Accepting both names makes either spelling work."""
    for k in keys:
        v = _env_secret(k)
        if v:
            return v
    return default


def _env_choice(key: str, default: str, allowed: tuple[str, ...],
                consequence: str = "would silently treat it as 'not futures' and skip "
                                   "the leverage and market-existence checks") -> str:
    """A setting whose wrong value would silently change behaviour, validated.

    TRADE_MODE is why this exists. It was read raw, and every consumer asked
    `trade_mode == "futures"`, so ANY other value — a typo, a capitalisation,
    an aspirational "spot" — silently flipped that to False. That skipped the
    futures-market existence check, skipped _ensure_leverage, and skipped the
    swap-symbol conversion, while the ccxt client stayed hardwired to
    defaultType "swap". Orders would have gone to a live account with leverage
    never set.

    A value that quietly degrades safety is worse than one that refuses to
    boot: the second is a minute of confusion, the first is a live order
    placed under assumptions nobody checked. So: normalise case and
    whitespace, accept only what is implemented, and fail loudly with the list
    rather than falling back to a default the operator did not ask for.
    """
    raw = _env(key, "").strip().lower()
    if not raw:
        return default
    if raw not in allowed:
        raise SystemExit(
            f"FATAL: {key}={raw!r} is not supported. "
            f"Valid values: {', '.join(sorted(allowed))}. "
            f"Refusing to start rather than run with a setting whose consumers "
            f"{consequence}."
        )
    return raw


def _env_gate_mode(key: str) -> str:
    """``"hard"`` or ``"soft"`` for one scanner gate; anything else is hard.

    Not `_env_choice`: that refuses to boot, which is right for a setting a
    live order depends on and wrong for a paper scanner's weighting. A word
    this does not know reads as the STRICTER mode and is logged.
    """
    raw = _env(key, "").strip().lower()
    if raw in ("", "hard"):
        return "hard"
    if raw == "soft":
        return "soft"
    import logging as _logging
    # The key, never the raw text (as `_note_env_unread`).
    _logging.getLogger(__name__).warning(
        "Env var %s is not 'hard' or 'soft' — reading the gate as hard", key)
    return "hard"


def _env_bool_reading(key: str, default: bool = False,
                      environ: Mapping[str, str] | None = None) -> tuple[bool, str]:
    """``(value, how)``: what `_env_bool` answers for ``key``, and how it read it.

    ``how`` is ``"set"`` (an explicit true/false word), ``"missing"`` (the
    key is not in the environment), ``"empty"`` (set to an empty or blank
    string) or ``"invalid"`` (any other word). Logs nothing.
    """
    env = os.environ if environ is None else environ
    if key not in env:
        return default, "missing"
    raw = str(env.get(key, "")).strip().lower()
    if raw in ("", "false", "0", "no"):
        if raw == "":
            # C2-07: a switch whose default is True (a safety switch) that is
            # SET but empty is read as True, so a blanked line never turns it off.
            return default is True, "empty"
        return False, "set"
    if raw in ("true", "1", "yes"):
        return True, "set"
    return default, "invalid"


def _env_bool(key: str, default: bool = False) -> bool:
    value, how = _env_bool_reading(key, default)
    if how == "empty" and default is True:
        import logging as _logging
        _logging.getLogger(__name__).warning(
            "Safety switch %s is set to an empty string — treating it as true "
            "(fail closed). Set it explicitly to 'false' to turn it off.", key,
        )
    elif how == "invalid":
        import logging as _logging
        _logging.getLogger(__name__).warning(
            "Unrecognised boolean env var %s=%r — using default %s",
            key, _env(key, "").strip().lower(), default,
        )
    return value


#: How the boot line words a LIVE_ADMIN_ONLY that was not an explicit word.
_LIVE_ADMIN_ONLY_UNREAD = {
    "missing": "is not set",
    "empty": "is set to an empty string",
    "invalid": "is not a true/false word (true/false, 1/0, yes/no)",
}


def live_admin_only_startup(cfg: Any = None,
                            environ: Mapping[str, str] | None = None) -> tuple[int, str]:
    """The boot line for ``LIVE_ADMIN_ONLY``: ``(logging level, text)``.

    The effective value is the one the engine reads,
    ``getattr(CONFIG, "live_admin_only", True)``. An explicit true/false word
    is INFO. A key that is missing, empty or not a word the reader knows is
    read as true (fail closed: only admins trade live), and that is a
    WARNING, because the operator did not choose it. The value itself is
    never echoed.
    """
    import logging as _logging
    effective = getattr(CONFIG if cfg is None else cfg, "live_admin_only", True)
    word = "true" if effective else "false"
    _value, how = _env_bool_reading("LIVE_ADMIN_ONLY", True, environ)
    if how == "set":
        return _logging.INFO, (
            f"LIVE_ADMIN_ONLY effective value: {word} (set explicitly). "
            + ("Only admins trade live; everyone else paper trades."
               if effective else
               "The per-user live policies decide who trades live."))
    return _logging.WARNING, (
        f"LIVE_ADMIN_ONLY {_LIVE_ADMIN_ONLY_UNREAD[how]}, so it is treated as "
        f"true (fail closed): only admins trade live; everyone else paper "
        f"trades. effective value: {word}. Set LIVE_ADMIN_ONLY=true (or false) "
        f"in .env to choose explicitly.")


def _env_switch(key: str, default: bool = False) -> bool:
    """An on/off switch, for env vars an operator writes as on/off.

    `_env_bool` exists and is NOT this. Its false-vocabulary is
    ("", "false", "0", "no"); "off" is not in it and never has been, so
    `_env_bool("X", True)` reads `X=off` as **True** and logs it as
    unrecognised. A safety switch that reads "off" as on is the worst kind of
    flag — the operator sets it, restarts, sees no error, and the thing they
    turned off keeps running.

    So: a switch whose documented vocabulary is on/off is read here, where
    both vocabularies are accepted, and an unrecognised value falls back to
    the default with a warning rather than being guessed at.
    """
    raw = _env(key, "").strip().lower()
    if key not in os.environ or raw == "":
        return default
    if raw in ("off", "false", "0", "no", "disabled"):
        return False
    if raw in ("on", "true", "1", "yes", "enabled"):
        return True
    import logging as _logging
    _logging.getLogger(__name__).warning(
        "Unrecognised switch env var %s=%r — using default %s. "
        "Accepted: on/off, true/false, 1/0, yes/no, enabled/disabled.",
        key, raw, default,
    )
    return default


# EVERY NUMERIC VALUE THAT COULD NOT BE READ, with why and the default that is
# in force instead: ``(key, reason, default)``. `_env_float` used to answer a
# value that would not parse with the default and nothing else -- so
# `MAX_POSITION_PCT=13%`, a typo in a risk limit, ran 13.0 with nothing said
# anywhere, on 236 knob reads. The warning below is said at import, which is a
# line in a container log nobody reads; this list is what the boot preflight
# (`boot_health.env_preflight`) prints on EVERY boot, because a warning that
# fires once is not a surface.
#
# The default is None for an OPTIONAL knob, whose junk value is treated as
# unset: there is no default to name. Naming one printed "the default 0.0 is
# in force" for a dollar cap whose value in force was None.
ENV_UNREAD: list[tuple[str, str, Optional[float]]] = []


def _note_env_unread(key: str, reason: str, default: Optional[float]) -> None:
    import logging as _logging
    # The key and the reason, never the raw text: a numeric knob's value is
    # the operator's own, and a value that did not parse is whatever was typed.
    if default is None:
        _logging.getLogger(__name__).warning(
            "Env var %s is %s — treated as unset (the boot preflight will say so)",
            key, reason,
        )
    else:
        _logging.getLogger(__name__).warning(
            "Env var %s is %s — using default %r (the boot preflight will say so)",
            key, reason, default,
        )
    # Once per (key, reason, default). A knob read at runtime (the bar
    # freshness bound is asked per analysis and per risk check) appended the
    # same tuple on every read, for the life of the process.
    entry = (key, reason, default)
    if entry not in ENV_UNREAD:
        ENV_UNREAD.append(entry)


def _env_float(key: str, default: float = 0.0) -> float:
    try:
        val = float(_env(key, str(default)))
    except ValueError:
        _note_env_unread(key, "not a number", default)
        return default
    # Reject inf/nan: float() parses them without error, but a non-finite risk
    # limit silently disables guards (every `x > nan` / `x < nan` is False), so
    # fail back to the safe default instead.
    import math as _math
    if not _math.isfinite(val):
        _note_env_unread(key, "not finite", default)
        return default
    return val


def _env_float_opt(key: str) -> Optional[float]:
    """A float from the environment, or None when the var is unset or junk.

    Distinct from `_env_float(key, default)`: that one cannot tell "nobody
    set this" from "somebody set it to the default", which matters wherever
    the absent case must OMIT a parameter rather than send a value. A
    malformed value reads as unset — the alternative is a crash at import on
    a typo in a sampling knob.
    """
    raw = os.getenv(key, "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _env_budget_opt(key: str) -> Optional[float]:
    """An optional dollar cap. Unset stays None, which means "use the shared
    budget". A value that is not a finite number at least zero is not a cap
    of zero — zero would turn the tier off — so it is recorded as unread and
    the shared budget stays in force.
    """
    raw = os.getenv(key, "").strip()
    if not raw:
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        _note_env_unread(key, "not a number", None)
        return None
    import math as _math
    if not _math.isfinite(val) or val < 0:
        _note_env_unread(key, "not a finite number at least zero", None)
        return None
    return val


def _env_float_bounded(key: str, default: float, min_val: float, max_val: float) -> float:
    """Read an env-var float and clamp it to [min_val, max_val]."""
    val = _env_float(key, default)
    if val < min_val or val > max_val:
        import logging as _logging
        _logging.getLogger(__name__).warning(
            "Env var %s=%.4g is outside [%.4g, %.4g] — clamping", key, val, min_val, max_val,
        )
        val = max(min_val, min(max_val, val))
    return val


@dataclass(frozen=True)
class RiskLimits:
    """Hard risk limits -- breaching any one triggers circuit breaker."""
    max_position_pct: float = _env_float_bounded("MAX_POSITION_PCT", 13.0, 1, 100)
    # Volatility-targeted position cap (design bet; default ON, tighten-only). The
    # notional cap binds on ~every crypto trade, so sizing is effectively flat
    # margin and realized per-trade risk scales UP with ATR%. The binding cap
    # floats INVERSELY with ATR% (target vol_target_atr_pct) so per-trade dollar
    # risk is normalized toward a constant. Floor bounds how far the cap can
    # shrink. A/B-validated on the honest benchmark (mean OOS -1.14%->-0.91%,
    # worst fold -4.12%->-2.72%, zero downside); disable with =0.
    vol_target_sizing_enabled: bool = _env_bool("VOL_TARGET_SIZING_ENABLED", True)
    vol_target_atr_pct: float = _env_float("VOL_TARGET_ATR_PCT", 3.0)
    vol_target_floor: float = _env_float("VOL_TARGET_FLOOR", 0.33)
    # #47: when ON, the notional cap + the POSITION_SIZE check use the per-strategy
    # cap (StrategyTypeConfig.get_max_position_pct) instead of the single global
    # max_position_pct, so a scalp can ride a tighter notional ceiling than a
    # position trade. Default ON; disable to fall back to max_position_pct.
    per_strategy_notional_cap_enabled: bool = _env_bool("PER_STRATEGY_NOTIONAL_CAP_ENABLED", True)
    # When ON, the CONFIDENCE check uses the per-strategy-type floor
    # (StrategyTypeConfig.get_min_confidence: scalp 0.65/intraday 0.55/swing
    # 0.50/position 0.45) instead of the single global min_confidence. The
    # analyzer already gates idea generation on these per-type floors
    # (bot/core/analyzer.py), but the risk engine re-gates on the flat global
    # value downstream -- for swing/intraday/position (floors below the
    # global default) that flat re-gate silently rejects trades the analyzer
    # already approved at its own tuned threshold. Frozen-benchmark A/B'd;
    # see docs/FROZEN_BENCHMARK.md. Default OFF; disable to keep the flat gate.
    per_strategy_confidence_floor_enabled: bool = _env_bool("PER_STRATEGY_CONFIDENCE_FLOOR_ENABLED", False)
    max_daily_loss_pct: float = _env_float_bounded("MAX_DAILY_LOSS_PCT", 5.0, 0.1, 50)
    # Absolute-dollar floor on the daily-loss breaker (default 0 = pure %
    # behaviour, no change). The daily-loss breaker trips only when the day's
    # loss exceeds BOTH max_daily_loss_pct AND this many USD. On a tiny live
    # account the % cap is a few dollars (5% of $128 = $6.40), so a couple of
    # normal stop-outs + fees halt the whole day; set e.g.
    # DAILY_LOSS_BREAKER_MIN_USD=25 so noise on a micro account doesn't trip it.
    # Self-scaling: on a funded account the % cap dominates (5% of $10k = $500),
    # so any small floor is a no-op and protection is unchanged.
    daily_loss_breaker_min_usd: float = _env_float_bounded("DAILY_LOSS_BREAKER_MIN_USD", 0.0, 0.0, 1_000_000)
    # Auto-reset a DAILY-LOSS circuit-breaker trip at UTC day rollover.
    # DEFAULT ON. This comment used to open with a stale audit annotation
    # asserting the reverse, while its last line already said "Default ON" —
    # boilerplate nobody updated when the default flipped. On a CIRCUIT
    # BREAKER, the half an operator reads first is the half that matters.
    # The daily-loss limit is a per-day guard,
    # but the breaker is a single latch with no record of why it tripped, so a
    # single bad day halts trading until a human runs /reset — even after
    # daily_pnl rolls back to ~0. When ON, ONLY a daily-loss-caused trip is
    # cleared once the day has rolled over (and the loss-streak guard is not
    # itself active); drawdown / streak / manual trips stay manual. If the new
    # day is also bad, the daily-loss check re-trips immediately. Default ON;
    # disable to keep the breaker fully manual.
    daily_loss_breaker_autoreset_enabled: bool = _env_bool("DAILY_LOSS_BREAKER_AUTORESET", True)
    # Streak-breaker self-recovery (default 0 = OFF, opt-in). The consecutive-
    # loss breaker (trips at max_consecutive_losses) is manual-reset only, so a
    # live bot sits PAUSED until a human runs /resume — and re-pauses the next
    # time it loses a streak. Set this to a positive number of hours to let the
    # streak breaker auto-clear that many hours after the LAST loss (resets the
    # streak counter to 0, exactly like /resume), so an unattended admin
    # account keeps trading instead of latching. Daily-loss and DRAWDOWN
    # breakers are unaffected — those protect the account balance and still
    # need their own recovery. NOTE: this automates resuming; if the strategy
    # is losing, it resumes INTO more losses — the drawdown breaker remains the
    # backstop. 0 keeps the safe manual-only behavior.
    streak_breaker_autoreset_hours: float = _env_float_bounded(
        "STREAK_BREAKER_AUTORESET_HOURS", 0.0, 0.0, 168.0)
    # CFG-2: clamp risk-gate limits so an operator typo or a negative value
    # (which would invert the `>`/`<` comparisons and silently disable the guard)
    # cannot load. Bounds are generous enough to never reject a legitimate value.
    max_drawdown_pct: float = _env_float_bounded("MAX_DRAWDOWN_PCT", 10.0, 0.1, 100.0)
    max_open_positions: int = int(_env_float_bounded("MAX_OPEN_POSITIONS", 5, 1, 100))
    # The rolling-correlation threshold (CORRELATION_V2 in the risk engine) over
    # the tick price series. It runs on the paper book only: in live mode it is
    # not evaluated, because the backtest these caps were measured on never has
    # that series. Concentration in both modes is the group-count caps
    # (max_correlation_per_group, max_unmapped_correlated).
    max_correlation: float = _env_float("MAX_CORRELATION", 0.85)
    # Extended risk checks (checks 6-16)
    min_risk_reward: float = _env_float_bounded("MIN_RISK_REWARD", 1.2, 0.0, 100.0)
    # SIGNAL QUALITY: 0.60 (raised from 0.55). The frozen honest-fidelity
    # benchmark (docs/FROZEN_BENCHMARK.md, --confidence-threshold sweep) showed
    # 0.55 is a no-op on top of this gate (identical trades/PF to no extra
    # floor) while 0.60 cuts ~10-13% of the lowest-conviction trades and raises
    # both universes: majors +0.49%->+0.62% (PF 1.24->1.38), combined
    # majors+alts +0.68%->+1.00% (PF 1.29->1.55). 0.65 also beat baseline but
    # underperformed 0.60.
    min_confidence: float = _env_float_bounded("MIN_CONFIDENCE", 0.60, 0.1, 1.0)
    # Minimum confidence shown in "Latest Signal" display (filters UI noise)
    signal_display_min_confidence: float = _env_float_bounded(
        "SIGNAL_DISPLAY_MIN_CONFIDENCE", 0.70, 0.1, 1.0)
    max_consecutive_losses: int = int(_env_float_bounded("MAX_CONSECUTIVE_LOSSES", 5, 1, 50))
    # Half-open recovery for the SOFT loss-streak gate (risk check #9). The
    # soft gate rejects new ideas at (hard - 2) consecutive losses, but the
    # streak only decays on a WIN — with trading blocked no win can ever
    # happen, so the gate was a PERMANENT silent latch two losses below the
    # visible circuit breaker (production-data backtest: 3 early losses froze
    # the strategy for the remaining ~8 months; live freezes the same way,
    # the operator just sees a bot that scans but never trades). After this
    # cool-off since the last loss, ONE probe trade is allowed at a time
    # (only while flat): a losing probe re-arms the gate and walks the streak
    # toward the hard breaker (still manual-reset); a winning probe decays
    # it. 0 disables probing (legacy permanent latch).
    loss_streak_probe_hours: float = _env_float_bounded(
        "LOSS_STREAK_PROBE_HOURS", 24.0, 0.0, 720.0)
    # Silent-strangle watchdog (proactive monitor): WARN the operator when
    # ideas keep flowing but NOTHING is approved for a whole window — the
    # failure shape of a silently latched gate (the loss-streak latch ran a
    # production backtest dry for ~8 months with zero operator-visible
    # signal). Names the top rejecting gate from gate telemetry. 0 = off.
    strangle_alert_hours: float = _env_float_bounded(
        "STRANGLE_ALERT_HOURS", 12.0, 0.0, 168.0)
    strangle_min_ideas: int = int(_env_float_bounded(
        "STRANGLE_MIN_IDEAS", 10, 1, 10000))
    cooldown_after_loss_seconds: int = int(_env_float("COOLDOWN_AFTER_LOSS_SEC", 120))
    # Per-SYMBOL loss-streak cooldown. The account-wide streak above decays on
    # ANY win, so a chronically-losing symbol keeps getting re-entered as long
    # as OTHER symbols occasionally win — and the existing post-SL cooldown
    # (SYMBOL_SL_COOLDOWN_SEC, 30 min) only guards against immediate re-entry
    # after a single stop-out, not a demonstrated repeat-loser. This tracks
    # consecutive losses PER SYMBOL (same decay-on-win logic as the account-
    # wide streak) and, once a symbol hits the threshold, blocks new entries on
    # THAT symbol for a much longer cooldown by reusing the same
    # engine._symbol_cooldowns mechanism the post-SL cooldown already uses.
    symbol_loss_streak_enabled: bool = _env_bool("SYMBOL_LOSS_STREAK_ENABLED", True)
    # A live order stays in the markets a card measured (default ON): the
    # risk gate's LIVE_UNIVERSE check refuses a live order on a market outside
    # the benchmark on record's universe (`bot/risk/live_universe.py`). The
    # scan, the analysis and the paper book still reach every market. Off, the
    # check is not run. Live's 17 Oct parity card: 226 of 249 exits were on
    # markets no benchmark holds, the TradFi legs at PF 0.03-0.22.
    live_universe_gate_enabled: bool = _env_bool("LIVE_UNIVERSE_GATE_ENABLED", True)
    # The operator's own measured set, a comma list of markets (BTC,ETH,...),
    # replacing the benchmark's when set. Empty (the default) reads the
    # benchmark manifest.
    live_universe: str = _env("LIVE_UNIVERSE", "")
    symbol_loss_streak_threshold: int = int(
        _env_float_bounded("SYMBOL_LOSS_STREAK_THRESHOLD", 3, 1, 20))
    symbol_loss_streak_cooldown_seconds: float = _env_float_bounded(
        "SYMBOL_LOSS_STREAK_COOLDOWN_SEC", 43200.0, 60.0, 604800.0)  # 12h default
    max_portfolio_exposure_pct: float = _env_float_bounded("MAX_PORTFOLIO_EXPOSURE_PCT", 80.0, 0.0, 1000.0)
    max_symbol_exposure_pct: float = _env_float_bounded("MAX_SYMBOL_EXPOSURE_PCT", 20.0, 0.0, 1000.0)
    max_correlation_per_group: int = int(_env_float("MAX_CORRELATION_PER_GROUP", 2))
    # Symbols not in the known correlation map were each treated as their OWN
    # group, so a basket of unmapped alts could collectively dodge the per-group
    # cap (the live report's many-correlated-alts exposure). They are now pooled
    # into ONE shared "unmapped alt" bucket with its own, more generous cap
    # (unmapped symbols aren't all mutually correlated). Set high to disable.
    max_unmapped_correlated: int = int(_env_float_bounded("MAX_UNMAPPED_CORRELATED", 3, 1, 100))
    # Round 7 Phase 1: make the per-group correlation cap FORWARD-LOOKING. The cap
    # counts only already-OPEN positions, so a correlated cluster that all signal
    # on the same bar each see zero open group members and all pass — silently
    # bypassing max_correlation_per_group exactly when correlation risk is highest
    # (a synchronized, market-wide move). When enabled, the risk engine also counts
    # APPROVED-but-not-yet-filled intents (registered by the caller between risk
    # approval and fill), so the Nth correlated same-bar entry is blocked. Default
    # OFF pending A/B validation on the frozen benchmarks.
    correlation_forward_intents_enabled: bool = _env_bool("CORRELATION_FORWARD_INTENTS_ENABLED", False)
    # Safety TTL for a pending intent (seconds; sim-time in backtest via
    # set_sim_time, wall-time live). Explicit clear on fill/cancel is primary —
    # this only backstops a leaked intent (e.g. an exception between register and
    # fill) so the ledger can never latch the cap. Generous so it never prunes a
    # legitimately-pending next-bar fill.
    correlation_intent_ttl_sec: float = _env_float_bounded("CORRELATION_INTENT_TTL_SEC", 7200.0, 1.0, 604800.0)
    # Round 7: correct per-group correlation mapping for ccxt perp symbols.
    # _correlation_group never stripped the ":SETTLE" suffix, so every futures
    # symbol ("SOL/USDT:USDT") missed the spot-keyed map and pooled into ONE
    # unmapped bucket — a bug, but one that accidentally bounded TOTAL correlated
    # exposure (the pooled cap applied across all alts). Enabling the strip
    # restores the intended ALT_L1/MEME/DEFI per-group caps, but on a dense
    # multi-group A/B that LOOSENS aggregate exposure and roughly doubled max
    # drawdown. Default OFF preserves the tighter pooled behaviour until the
    # corrected mapping is paired with a global correlated-position cap.
    correlation_perp_group_mapping_enabled: bool = _env_bool("CORRELATION_PERP_GROUP_MAPPING_ENABLED", False)
    # Round 7 (revised Phase 2): global correlated-exposure cap. Correct per-group
    # mapping alone doesn't bound TOTAL correlated exposure — each group carries
    # its own budget, so a market-wide move can still stack many same-direction
    # correlated bets (up to max_open_positions), which is exactly the tail the
    # pooled-bucket bug was accidentally bounding. This caps concurrent SAME-
    # DIRECTION positions across ALL correlated groups (open + pending intents),
    # restoring the aggregate bound while keeping correct per-group attribution.
    # Only active when the perp mapping is enabled. 0 = disabled (default).
    max_correlated_same_dir_positions: int = int(_env_float_bounded("MAX_CORRELATED_SAME_DIR_POSITIONS", 0, 0, 100))
    # Live-book risk gates (default ON). In live mode the correlation caps
    # above, the two exposure caps and correlation sizing read the book a new
    # trade JOINS -- the executor's open and resting positions -- instead of
    # the paper tracker, which no live fill writes, so none of them bound a
    # live entry before this. Turned off, the same gates are measured on the
    # live book and their refusals are reported without refusing. Paper and
    # backtest evaluations are the same either way.
    live_book_risk_gates_enabled: bool = _env_bool("LIVE_BOOK_RISK_GATES_ENABLED", True)
    # Fee-aware entry gate (opt-in, default OFF). The min-RR gate is a RATIO — it
    # can pass a tight-stop scalp whose absolute take-profit distance barely
    # exceeds round-trip cost. This rejects an entry unless the reward to the TP
    # clears (round-trip fees + slippage) by fee_aware_min_multiple. Kills
    # fee-losing trades directly. Skips manual trades (operator chose the levels).
    fee_aware_entry_gate_enabled: bool = _env_bool("FEE_AWARE_ENTRY_GATE_ENABLED", False)
    # Safety multiple: the TP reward must be at least this × the round-trip cost.
    fee_aware_min_multiple: float = _env_float_bounded("FEE_AWARE_MIN_MULTIPLE", 2.0, 1.0, 100.0)
    # Per-side slippage estimate (%) used in the round-trip cost (2× entry+exit).
    fee_aware_slippage_pct: float = _env_float_bounded("FEE_AWARE_SLIPPAGE_PCT", 0.05, 0.0, 100.0)
    # Re-entry cooldown (opt-in, default OFF). The existing cooldown-after-loss
    # (check #13) only fires after a LOSS; it does nothing to stop rapid
    # re-entry churn on the SAME symbol after a win/flat close. Each such
    # round-trip pays 2×(fee+slip). This throttles a fresh entry on a symbol
    # within reentry_cooldown_seconds of the last REAL fill on that symbol,
    # measured on the same simulated/live clock as the loss cooldown. Skips
    # manual trades (deliberate). 0s or flag OFF = no-op (byte-identical).
    reentry_cooldown_enabled: bool = _env_bool("REENTRY_COOLDOWN_ENABLED", False)
    reentry_cooldown_seconds: float = _env_float_bounded("REENTRY_COOLDOWN_SECONDS", 0.0, 0.0, 604800.0)
    # MTF-alignment gate (default ON — operator-activated after a positive A/B).
    # The analyzer computes a higher-timeframe trend (EMA20/50 confluence across
    # 1h/4h/1d, daily-weighted); this gate rejects a COUNTER-TREND entry: a LONG
    # when the HTF trend is bearish, or a SHORT when it is bullish. Neutral /
    # unknown HTF → no opinion (skip). A/B on corr_dense_1h (--honest, 16-month):
    # removed exactly one counter-trend loser and kept all winners (PF 1.87→2.23,
    # +1.40%→+1.66%); neutral on alts_1h_v2. Set 0 in .env to restore the legacy
    # behaviour (the gate was historically dead — it parsed "MTF:1h=UP" tags that
    # nothing produced, so it skipped every trade).
    mtf_alignment_gate_enabled: bool = _env_bool("MTF_ALIGNMENT_GATE_ENABLED", True)
    # Volatility guard: reject trades when ATR exceeds this % of price.
    # BTC hourly ATR is typically 1-4%; 7% allows for elevated-vol periods
    # while blocking extreme conditions.
    volatility_guard_atr_pct: float = _env_float_bounded("VOLATILITY_GUARD_ATR_PCT", 7.0, 0.1, 100.0)
    # Reject trade ideas whose market data is older than this. Restored to the
    # conservative 5 minutes (300s): it had been doubled to 600s in an unrelated
    # commit (226858e) with no rationale, and acting on up-to-10-minute-old data
    # is the wrong direction for a risk-first bot. Bounded so a typo/negative
    # can't disable the staleness guard.
    stale_data_max_age_seconds: int = int(_env_float_bounded("STALE_DATA_MAX_AGE_SEC", 300, 1, 86400))
    require_stop_loss: bool = _env_bool("REQUIRE_STOP_LOSS", True)
    # Portfolio VaR: reject trades that would push parametric VaR above this %.
    max_portfolio_var_pct: float = _env_float_bounded("MAX_PORTFOLIO_VAR_PCT", 15.0, 0.1, 100.0)
    # Macro calendar staleness fail-safe (default ON = safe). The macro event
    # schedule is hardcoded; once every event is in the past it is EXHAUSTED and
    # there is no future event to gate against. With this ON, an exhausted
    # calendar fails closed (BLACKOUT → new entries blocked) and the monitor
    # alerts, instead of silently reporting NORMAL with all event protection
    # gone. An operator who knowingly accepts the gap can set this False; the
    # staleness alert still fires. No effect while future events remain.
    macro_calendar_fail_closed_when_stale: bool = _env_bool(
        "MACRO_CALENDAR_FAIL_CLOSED_WHEN_STALE", True)
    # Covariance-based portfolio VaR (roadmap H-05). Default OFF: the live guard
    # keeps using the per-trade-return proxy until an operator opts in. When ON
    # AND every held + proposed asset has at least var_covariance_min_points of
    # aligned price history, VaR is computed from a real covariance matrix across
    # held assets (signed by position direction, so an opposing hedge correctly
    # lowers portfolio variance). If the data is insufficient it falls back to the
    # per-trade VaR — it never silently downgrades the check to a skip.
    var_covariance_enabled: bool = _env_bool("VAR_COVARIANCE_ENABLED", False)
    var_covariance_min_points: int = int(
        _env_float_bounded("VAR_COVARIANCE_MIN_POINTS", 20, 5, 1000))
    # Exchange commission per side.
    # Bitget USDT perps: taker ~0.060%, maker ~0.020% (standard tier).
    # commission_pct is the DEFAULT rate used in risk calcs (taker).
    commission_pct: float = _env_float("COMMISSION_PCT", 0.06)
    # Split rates for accurate PnL when order type is known.
    taker_fee_pct: float = _env_float("TAKER_FEE_PCT", 0.06)
    maker_fee_pct: float = _env_float("MAKER_FEE_PCT", 0.02)
    # DEAD KNOB (tuning audit) — kept only for backward env compatibility:
    # the liquidity guard actually reads OrderFlowConfig.min_top_depth_usd
    # (env OF_MIN_DEPTH_USD, bot/core/order_flow.py). Nothing reads this
    # field; setting MIN_BOOK_DEPTH_USD changes NOTHING. risk_manifest.yaml
    # documenting it as check #17's threshold is likewise stale.
    min_book_depth_usd: float = _env_float("MIN_BOOK_DEPTH_USD", 2_000.0)
    # Leverage-aware margin risk cap: max % of the margin the VENUE locks that
    # one trade's stop may lose. SL distance × the venue's leverage must not
    # exceed this. UNSET BY DEFAULT, and unset it is 30% scaled from the
    # sizing leverage to the venue's (`bot.core.leverage.margin_risk_cap_pct`):
    # 60% at the 10x venue standard sized at 5x, 30% where the two are one --
    # a 6% stop either way, the stop this cap allowed at 5x. Set, it is read as
    # written: 30 at a 10x venue allows 3% stops.
    max_margin_risk_pct: Optional[float] = (
        _env_float_bounded("MAX_MARGIN_RISK_PCT", 30.0, 0.1, 1000.0)
        if os.getenv("MAX_MARGIN_RISK_PCT", "").strip() else None)
    # The stop stays the one volatility and structure set. Leverage is what
    # moves, so the cap above still holds: the risk gate reduces leverage from
    # the stop distance (`margin_risk_verdict`) instead of the analyzer pulling
    # the stop in to fit the venue's leverage. This is not vol-scaling;
    # DYNAMIC_LEVERAGE_ENABLED stays that switch. Set this false to restore
    # the stop-tightening and to leave the reduction on the vol-scaling flag.
    leverage_from_stop_enabled: bool = _env_bool("LEVERAGE_FROM_STOP_ENABLED", True)
    # Equity curve circuit breaker: if equity drops below its N-period MA, halve sizes
    equity_curve_ma_period: int = int(_env_float("EQUITY_CURVE_MA_PERIOD", 20))
    equity_curve_pause_stddev: float = _env_float("EQUITY_CURVE_PAUSE_STDDEV", 2.0)
    # Feeds record_equity_snapshot() from evaluate() so the equity-curve breaker
    # is actually driven. Default OFF: it ADDS a de-risk/pause condition, so it is
    # opt-in (its feeder was never called, leaving the breaker permanently inert).
    equity_curve_breaker_enabled: bool = _env_bool("EQUITY_CURVE_BREAKER_ENABLED", False)
    # Drawdown recovery mode: after hitting max DD, enter conservative mode
    drawdown_recovery_conf_min: float = _env_float("DRAWDOWN_RECOVERY_CONF_MIN", 0.85)
    drawdown_recovery_size_mult: float = _env_float("DRAWDOWN_RECOVERY_SIZE_MULT", 0.5)
    # Feeds check_drawdown_recovery() from evaluate() so recovery mode can actually
    # activate. Default OFF: it ADDS a higher-confidence + reduced-size restriction,
    # so it is opt-in (its feeder was never called, leaving recovery mode inert).
    drawdown_recovery_enabled: bool = _env_bool("DRAWDOWN_RECOVERY_ENABLED", False)
    # Guardian Intent Compiler: master switch for consulting a compiled
    # strategy-intent policy in evaluate() (bot/guardian/intent_policy.py). Default
    # OFF → the policy hook is skipped entirely, byte-identical to before. When
    # ON, the policy can only ADD deterministic rejections (it never loosens an
    # engine cap); each policy also carries its own mode (shadow = observe-only,
    # enforce = reject) so shadow can run in production before anything blocks.
    intent_policy_enabled: bool = _env_bool("INTENT_POLICY_ENABLED", False)
    # Guardian Authority Envelope: master switch for consulting a bound, compiled
    # custody envelope in evaluate() (bot/guardian/authority.py) — the scoped,
    # revocable, non-custodial authority a human granted the credential. Default
    # OFF → the hook is skipped entirely, byte-identical to before. When ON, an
    # envelope can only ADD deterministic rejections (per-trade notional, symbol
    # scope, expiry, revocation — it never loosens an engine cap); each envelope
    # carries its own mode (shadow = observe-only, enforce = reject) so shadow can
    # run in production before anything blocks. Unlike intent_policy (strategy),
    # this is the CUSTODY boundary — what the credential is permitted to do.
    authority_envelope_enabled: bool = _env_bool("AUTHORITY_ENVELOPE_ENABLED", False)
    # Backtest Validation Gate: master switch for consulting
    # bot/core/validation_gate.py in evaluate() — has this idea's strategy_type
    # ever been backtested to a passing Sharpe over a real sample? Default OFF →
    # the hook is skipped entirely, byte-identical to before.
    #
    # Its MODE is separate and defaults to `shadow`, because the failure this
    # ordering prevents is specific: the gate's store starts empty, so on the
    # first run after enabling it EVERY strategy reads NEVER_TESTED. In enforce
    # that is a full trading halt attributable to nothing an operator changed
    # today. Shadow records what it would have rejected until the backtest
    # runner has populated the store, and only then is `enforce` a decision
    # about strategies rather than about an empty file.
    validation_gate_enabled: bool = _env_bool("VALIDATION_GATE_ENABLED", False)
    validation_gate_mode: str = os.getenv("VALIDATION_GATE_MODE", "shadow").strip().lower()
    # Whether a strategy nobody has ever backtested may trade under `enforce`.
    # Default True — NEVER_TESTED is an absent measurement, not a failed one,
    # and refusing every unmeasured strategy is the halt described above made
    # permanent. Set False once the runner has validated the strategies you
    # actually run; then "never tested" genuinely means "not approved".
    validation_gate_allow_untested: bool = _env_bool(
        "VALIDATION_GATE_ALLOW_UNTESTED", True)
    # Guardian Prompt-Injection & Transaction Firewall: master switch for scanning
    # inbound chat-action text (Telegram free text / web chat) for manipulation
    # shapes (bot/guardian/firewall.py) before it can steer an agent that acts.
    # Default ON (the LIVE-1 audit below); OFF → no scan runs. When ON it is
    # TELEMETRY-FIRST: the scan classifies + records a FIREWALL verdict to the
    # tamper-evident chain and can warn, but never blocks a message. Blocking is
    # a separate, stricter switch: guardian_firewall_block_high, declared below
    # with its own default — stating it twice is two places to keep in step.
    # LIVE-1 enablement audit (2026-07-20): protection-only Guardian modules
    # default ON for live testing — the firewall runs in WARN mode
    # (block_high stays opt-in), twin/sentinel/escape are read-only
    # analysis/planning. None of these place, size or block trades by
    # default; they only observe and alert. Evidence: shipped with full
    # test suites (Guardian PR-3..6), zero money-path writes.
    guardian_firewall_enabled: bool = _env_bool("GUARDIAN_FIREWALL_ENABLED", True)
    # When BOTH this and guardian_firewall_enabled are on, a HIGH-risk chat verdict
    # is refused (the message is not acted on) instead of merely recorded. Default
    # OFF so enabling the firewall observes before it ever blocks.
    guardian_firewall_block_high: bool = _env_bool("GUARDIAN_FIREWALL_BLOCK_HIGH", False)
    # Guardian Portfolio Digital Twin: master switch for SEALING a stress-test
    # verdict (bot/guardian/digital_twin.py) to the tamper-evident chain when the
    # twin runs. Default ON (LIVE-1 enablement audit, 2026-07-20: read-only
    # foresight, no money-path writes) → the twin computes and seals (it's pure,
    # read-only foresight — e.g. the admin /twin command always works), but no
    # TWIN event is written until an operator opts in. The twin never proposes,
    # blocks, or alters a trade; it only describes how the current book would
    # fare under parametric price shocks.
    guardian_digital_twin_enabled: bool = _env_bool("GUARDIAN_DIGITAL_TWIN_ENABLED", True)
    # Guardian Systemic Risk Sentinel: master switch for SEALING an intra-book
    # crowding/concentration verdict (bot/guardian/risk_sentinel.py) to the
    # tamper-evident chain when the sentinel runs. Default ON (LIVE-1
    # enablement audit: alerts only, no money-path writes) — the sentinel
    # also computes on demand (pure, read-only — e.g. the admin /sentinel
    # command), but no SENTINEL event is written until an operator opts in. It
    # warns about structural crowding (one sector, one direction, shared
    # liquidation zones); it never proposes, blocks, or alters a trade.
    guardian_risk_sentinel_enabled: bool = _env_bool("GUARDIAN_RISK_SENTINEL_ENABLED", True)
    # Guardian Universal Escape Agent: master switch for SEALING an emergency-exit
    # PLAN (bot/guardian/escape_agent.py) to the tamper-evident chain when the
    # planner runs. Default ON (LIVE-1 enablement audit: plan generation is a
    # recommendation surface, no money-path writes) — the planner also computes
    # on demand (pure, read-only — e.g. the admin /escape command).
    # This module PLANS only; it never closes anything.
    # Execution stays with the existing kill-switch stack (flatten_all_positions /
    # close_all_positions / emergency_halt_all).
    guardian_escape_enabled: bool = _env_bool("GUARDIAN_ESCAPE_ENABLED", True)
    # Kelly-criterion sizing (default ON; runbook stage 2, tighten-only). evaluate() also
    # derives a half-Kelly size from realized trade history and takes the SMALLER
    # of {fixed-fractional, Kelly}: Kelly can only TIGHTEN size, never grow it, and
    # the notional/margin caps below stay authoritative. How a short or
    # non-positive record is read is KELLY_ON_RISK_ENABLED, declared next.
    kelly_sizing_enabled: bool = _env_bool("KELLY_SIZING_ENABLED", True)
    kelly_min_trades: int = int(_env_float_bounded("KELLY_MIN_TRADES", 20, 1, 100000))
    # Half-Kelly f* is the fraction of equity lost if the stop is hit, so the
    # ceiling is that risk budget turned into a margin the same way the
    # fixed-fractional base is: margin = equity × f* / (stop × leverage). It
    # used to cap the margin at equity × f* and to return 0 for a short or
    # non-positive record, which the caller read as "leave the full size".
    # A short record or f* ≤ 0 now uses kelly_floor_risk_pct instead of the
    # full budget. Set this false to restore the old reading.
    kelly_on_risk_enabled: bool = _env_bool("KELLY_ON_RISK_ENABLED", True)
    # Risk budget, percent of equity, when the record is shorter than
    # kelly_min_trades or has no positive edge. Below every strategy risk
    # budget (swing is 2), so the size is neither the full one nor zero.
    kelly_floor_risk_pct: float = _env_float_bounded(
        "KELLY_FLOOR_RISK_PCT", 0.25, 0.0, 100.0)
    # Portfolio-aware correlation sizing (default ON; shrink-only). The existing
    # correlation check (_check_correlation) is a count-cap CONCENTRATION GATE:
    # it rejects once a group is full but does nothing for the trades it lets
    # through. This adds a graduated size REDUCTION for a new trade that shares a
    # correlation group AND direction with already-open positions, so the second
    # and third correlated bet are smaller (the marginal portfolio risk they add
    # is larger). It can only SHRINK size (multiplier in [floor, 1.0]); the
    # notional/margin caps and every gate below stay authoritative. Default ON;
    # setting it OFF makes this byte-identical to prior behaviour.
    correlation_sizing_enabled: bool = _env_bool("CORRELATION_SIZING_ENABLED", True)
    # Reduction per same-group same-direction open position (0.20 → −20% each).
    correlation_sizing_step: float = _env_float_bounded("CORRELATION_SIZING_STEP", 0.20, 0.0, 1.0)
    # Floor on the multiplier — size is never reduced below this fraction.
    correlation_sizing_floor: float = _env_float_bounded("CORRELATION_SIZING_FLOOR", 0.5, 0.1, 1.0)
    # Live risk hardening (default ON; runbook stage 1). When ON *and* running live, it
    # applies a stricter portfolio-risk posture for real money WITHOUT touching
    # paper/backtest behaviour:
    #   - forces correlation-aware position sizing on (even if its own flag is off),
    #   - forces covariance-based portfolio VaR on (falls back to the per-trade
    #     proxy whenever data is insufficient — never a downgrade to skip),
    #   - caps drawdown at live_max_drawdown_pct (tighter than the paper limit).
    # Default ON; OFF → byte-identical to before. In paper mode it never applies.
    live_risk_hardening_enabled: bool = _env_bool("LIVE_RISK_HARDENING_ENABLED", True)
    live_max_drawdown_pct: float = _env_float_bounded("LIVE_MAX_DRAWDOWN_PCT", 7.0, 0.1, 100.0)
    # Persist the live drawdown high-water mark across restarts (default OFF).
    # The peak is in-memory: a restart re-seeds it at current equity, so a 6%
    # loss + restart + another 6% loss never trips the 7% breaker — the
    # protection restarts from zero with the process. ON closes that hole, at
    # a cost the operator must understand before enabling: a fund TRANSFER
    # followed by a restart will no longer silently reset the peak, so the
    # breaker will trip on the withdrawal gap (with the transfer hint naming
    # it, and /resume re-seeding the peak — that flow exists and is the
    # intended remedy). Opt-in because it changes when a live safety gate
    # fires; the trip is fail-closed either way.
    persist_live_drawdown_peak: bool = _env_bool("PERSIST_LIVE_DRAWDOWN_PEAK", False)
    # Live-performance governor (default ON; runbook stage 2). A closed-loop backstop ON
    # TOP of the pre-trade checks: it scores REALIZED closed-trade outcomes over a
    # rolling window and de-risks when the strategy is actually losing — a graduated
    # SIZE REDUCTION when the recent window underperforms (low win rate OR net
    # negative), and a PAUSE (size 0, trade rejected) only when it is BOTH losing
    # often AND net-negative. It can only tighten (reduce/pause), never grow size or
    # loosen a gate, and is a no-op below live_perf_min_samples closed trades (fails
    # OPEN = normal sizing). Distinct from the equity-curve breaker (equity vs MA)
    # and the consecutive-loss breaker (streak): this reads realized win rate + net
    # PnL of the most recent trades. Default ON; OFF → byte-identical to before.
    # Regime-aware position sizing (default ON). The analyzer already
    # classifies a per-symbol market regime (TREND_UP/TREND_DOWN/EXPANSION/RANGE/
    # CHOP), but it was never bridged into the risk engine, so _current_regime
    # stayed "UNKNOWN" and the per-regime size multipliers were always 1.0×. When
    # ON, the engine sets the risk engine's regime from the analyzer before each
    # evaluate(), so get_regime_adjusted_params applies the per-regime multiplier
    # (e.g. CHOP 0.5× / RANGE 0.7× reduce, TREND 1.2× / EXPANSION 1.3× increase).
    # The notional/margin cap stays the final authority, so increases can never
    # exceed it. Default ON; when disabled regime stays UNKNOWN (1.0×).
    regime_sizing_enabled: bool = _env_bool("REGIME_SIZING_ENABLED", True)
    # TREND_UP position-size multiplier override (default 0.7, DOWN from the
    # static table's 1.2x boost). Frozen-benchmark attribution repeatedly
    # showed TREND_UP as the weakest/most inconsistent regime bucket (e.g.
    # majors-only PF 0.22-0.29 vs TREND_DOWN's 1.25-1.74). A/B on both
    # benchmarks (docs/FROZEN_BENCHMARK.md): combined majors+alts +1.12% vs
    # +1.00% baseline (PF 1.67 vs 1.55); majors-only a wash on return (+0.62%
    # both) but better PF (1.39 vs 1.38) and better worst fold (-1.06% vs
    # -1.22%). No universe got worse -> enabled. 0.75-0.8 tested slightly
    # higher on the combined universe but landed on a sharp, noisy trade-
    # count discontinuity (overfit risk on a single window); 0.7 sits solidly
    # inside the improved basin. Overrides only TREND_UP; every other regime
    # keeps its static-table value.
    trend_up_size_mult: float = _env_float_bounded("TREND_UP_SIZE_MULT", 0.7, 0.1, 3.0)
    live_performance_governor_enabled: bool = _env_bool("LIVE_PERFORMANCE_GOVERNOR_ENABLED", True)
    # Rolling window of most-recent CLOSED trades the governor scores.
    live_perf_window: int = int(_env_float_bounded("LIVE_PERF_WINDOW", 20, 2, 100000))
    # Minimum closed trades before the governor acts (below this → full size).
    # Lowered 10→5 after Round-6 OOS A/B (docs/FROZEN_BENCHMARK.md): on the 2×-
    # longer v2 window the governor was blind for the first 10 closes of every
    # walk-forward fold, so the fold-3/4 drawdowns ran unchecked. At 5 the
    # governor engages a fold sooner: combined v2 OOS −1.58%→−1.42% (PF 0.23→
    # 0.25), and BYTE-IDENTICAL on the original in-sample window (+1.13%/PF 1.67
    # unchanged) — a strict OOS improvement with zero in-sample cost. Tightening
    # window/pause/reduce alongside it (min5+window10+pause35+reduce50) added no
    # further OOS gain, so only this single, realized-outcome-driven parameter
    # moved rather than an overfit 4-param combo.
    live_perf_min_samples: int = int(_env_float_bounded("LIVE_PERF_MIN_SAMPLES", 5, 1, 100000))
    # Win rate at/below which the window counts as underperforming → reduce.
    live_perf_reduce_winrate: float = _env_float_bounded("LIVE_PERF_REDUCE_WINRATE", 0.40, 0.0, 1.0)
    # Win rate at/below which (AND net-negative) the governor pauses trading.
    live_perf_pause_winrate: float = _env_float_bounded("LIVE_PERF_PAUSE_WINRATE", 0.25, 0.0, 1.0)
    # Size multiplier applied while in the reduce zone.
    live_perf_reduce_mult: float = _env_float_bounded("LIVE_PERF_REDUCE_MULT", 0.5, 0.05, 1.0)
    # Hours after the last close before a PAUSED governor lets ONE probe entry
    # through, with no position open, at the reduce size (default 24; the
    # loss-streak probe's period). A pause opens nothing, so its window cannot
    # change on a flat book and, with the window seeded at boot, a restart does
    # not lift it either: without this the pause is permanent. The probe's
    # close enters the window, which leaves PAUSE on its own if it recovers and
    # re-arms the wait if not. 0 turns probing off (the pause then lifts only
    # by hand: /resume, /reset). Operator decisions, 2026-09-25 and -26.
    live_perf_probe_hours: float = _env_float_bounded("LIVE_PERF_PROBE_HOURS", 24.0, 0.0, 720.0)
    # Fable-5 round 2 — CONTINUOUS equity-curve throttle. Scales size off the
    # rolling profit factor of the most recent closed trades: PF >= pf_full →
    # full size, PF <= pf_floor → floor_mult, linear ramp between. Unlike the
    # step-function governor above it degrades size proportionally as PF
    # drifts, and it NEVER pauses (floor > 0) — trades keep flowing at reduced
    # size so the window keeps refreshing and the throttle can re-scale on
    # recovery (a pause starves itself of the data needed to recover).
    # Tighten-only, fail-open below min samples. Default OFF pending the
    # pre-registered frozen-benchmark A/B.
    equity_throttle_enabled: bool = _env_bool("EQUITY_THROTTLE_ENABLED", False)
    equity_throttle_window: int = int(_env_float_bounded("EQUITY_THROTTLE_WINDOW", 20, 2, 100000))
    equity_throttle_min_samples: int = int(_env_float_bounded("EQUITY_THROTTLE_MIN_SAMPLES", 10, 2, 100000))
    equity_throttle_pf_full: float = _env_float_bounded("EQUITY_THROTTLE_PF_FULL", 1.2, 0.1, 10.0)
    equity_throttle_pf_floor: float = _env_float_bounded("EQUITY_THROTTLE_PF_FLOOR", 0.8, 0.0, 10.0)

    # Per-user declared risk appetite -> position size (bot/core/user_sizing.py).
    # TIGHTEN-ONLY: `conservative` shrinks, `balanced`/`aggressive` change
    # nothing, and an unreadable profile changes nothing either — a size nobody
    # chose, from a file read that failed, is worse than no adjustment.
    # Default OFF, and SHADOW when off: the engine still computes the would-be
    # multiplier and audits the delta with result="SHADOW", so the effect is
    # measurable before it is enabled. Shadow that only reaches logger.debug is
    # shadow nobody can see — see tests/test_shadow_deltas_observable.py.
    user_risk_pref_sizing_enabled: bool = _env_bool("USER_RISK_PREF_SIZING_ENABLED", False)
    # Trade QUALITY chooses a size and a leverage within the bounds
    # (bot/risk/quality_ladder.py). A rung table `name:floor:size_mult:lev_mult`
    # maps the analyzer's MEASURED confidence to a tighten-only pair of
    # multipliers; a manual ticket's confidence is a stamp, not a measurement,
    # and takes no rung. Growth is not a rung -- every multiplier above 1.0 is
    # refused, and a table that does not parse falls back to this default with
    # a note on the check line. Two halves, two flags, both default OFF, and
    # SHADOW when off: the engine audits the rung it would have applied with
    # result="SHADOW" and records every sized evaluation for /shadow ladder
    # (bot/risk/ladder_shadow.py), so the ladder's effect is READABLE before
    # it moves money -- an audit line nobody reads back is not a measurement
    # anyone can act on. The leverage half caps the leverage the VENUE is set to (through
    # the same reduce-only attribute the margin-risk cap writes), so the cap
    # bounds what fills rather than what the order was sized at.
    quality_ladder_size_enabled: bool = _env_bool("QUALITY_LADDER_SIZE_ENABLED", False)
    quality_ladder_leverage_enabled: bool = _env_bool("QUALITY_LADDER_LEVERAGE_ENABLED", False)
    # The default table is written here AND as quality_ladder.DEFAULT_RUNGS_TEXT
    # (this module cannot import that one without a cycle); a guard pins the
    # two spellings equal.
    quality_ladder_rungs: str = _env("QUALITY_LADDER_RUNGS",
                                     "A:0.85:1.0:1.0,B:0.70:0.75:0.8,C:0.0:0.5:0.6").strip()
    equity_throttle_floor_mult: float = _env_float_bounded("EQUITY_THROTTLE_FLOOR_MULT", 0.25, 0.05, 1.0)
    # Fable-5 round 5 — funding-clock gate (default ON). Blocks an entry
    # ONLY when it would enter on the PAYING side of an extreme funding
    # rate within the pre-settlement window. The window is the symbol's
    # own grid (1h, 2h, 4h or 8h); a symbol with no measured interval
    # keeps the 8h grid (00/08/16 UTC). The trade pays immediately and
    # extreme funding marks crowded positioning that unwinds around the
    # settle. Narrow by construction; fail-open on missing funding data;
    # every block is priced by the shadow book, so /shadow answers whether
    # it earns. Live-only in practice (backtests carry no funding stream,
    # so the gate self-skips there). Mode is funding_clock_gate_mode.
    funding_clock_gate_enabled: bool = _env_bool("FUNDING_CLOCK_GATE_ENABLED", True)
    funding_clock_window_min: float = _env_float_bounded("FUNDING_CLOCK_WINDOW_MIN", 30, 5, 120)
    funding_clock_extreme_rate: float = _env_float_bounded("FUNDING_CLOCK_EXTREME_RATE", 0.0005, 0.0001, 0.01)
    # block: the gate refuses the paying side inside the window (shipped).
    # cost_only: that same case is not a refusal; one settlement is subtracted
    # from the idea's expectancy in R and both decisions are logged either way.
    # Any other value is read as block, so a typo cannot turn the gate off.
    funding_clock_gate_mode: str = _env("FUNDING_CLOCK_GATE_MODE", "block").strip().lower()


@dataclass(frozen=True)
class ExchangeConfig:
    """Exchange venue selection, API credentials and trading mode."""
    # Live trading venue: "bitget" (default) or "hyperliquid". Applies to the
    # operator's shared executor; per-user (/connect) executors are Bitget-only.
    venue: str = _env("VENUE", "bitget")
    api_key: str = _env_secret("BITGET_API_KEY")
    api_secret: str = _env_secret("BITGET_API_SECRET")
    # Accept the legacy BITGET_API_PASSPHRASE spelling too (see _env_secret_any):
    # a blank BITGET_PASSPHRASE while the passphrase sat under the old name was
    # the 2026-07 "engine can't authenticate" incident.
    passphrase: str = _env_secret_any("BITGET_PASSPHRASE", "BITGET_API_PASSPHRASE")
    # Bitget demo trading (PAPTRADING header). Default FALSE: the old True
    # default was dead config — ccxt ignored the constructor key it fed, so
    # every real deployment has always hit production. Now that the flag is
    # honored end-to-end (venue + key validation), defaulting True would
    # silently flip live deployments into demo mode. Set BITGET_SANDBOX=true
    # explicitly to trade Bitget demo (requires demo-trading API keys).
    sandbox: bool = _env_bool("BITGET_SANDBOX", False)
    # Hyperliquid venue credentials (USDC perps DEX): API wallet address +
    # private key. Use a dedicated API wallet (agent wallet), NOT the main
    # wallet key. HYPERLIQUID_TESTNET=true routes to the testnet.
    hyperliquid_wallet_address: str = _env_secret("HYPERLIQUID_WALLET_ADDRESS")
    hyperliquid_private_key: str = _env_secret("HYPERLIQUID_PRIVATE_KEY")
    hyperliquid_testnet: bool = _env_bool("HYPERLIQUID_TESTNET", False)
    # Bybit venue credentials (USDT linear perps). One-way position mode.
    bybit_api_key: str = _env_secret("BYBIT_API_KEY")
    bybit_api_secret: str = _env_secret("BYBIT_API_SECRET")
    # BingX venue credentials (USDT perps, $2 min order). One-way mode.
    bingx_api_key: str = _env_secret("BINGX_API_KEY")
    bingx_api_secret: str = _env_secret("BINGX_API_SECRET")
    # Asset universe filter: "all" scans everything, "solana" adds Solana ecosystem priority
    asset_universe: str = _env("ASSET_UNIVERSE", "all_markets")  # all_markets | all | solana | metals | tradfi | etc.
    # Trading mode. ONLY "futures" is implemented — the venue clients are
    # built with defaultType "swap", sizing multiplies by leverage, and the
    # position model carries leverage and a liquidation price. There is no
    # spot execution path; `LivePosition.is_spot` is a vestige of one that was
    # never finished and is always False.
    #
    # This used to be read raw and documented as accepting "spot". It does
    # not: every consumer tests `== "futures"`, so "spot" merely turned the
    # safety checks off. Validated now, so an unimplemented value fails at
    # boot instead of at a live order. Add "spot" here when it actually works.
    trade_mode: str = _env_choice("TRADE_MODE", "futures", ("futures",))
    # The VENUE's standard leverage (operator decision 2026-10-11: 10x, was
    # 5x). What every new position is set to on the venue, before the
    # reduce-only steps below. It does not size anything above
    # SIZING_LEVERAGE: an order is sized at the sizing leverage and the venue
    # locks notional / this, so a trade's notional and its loss at the stop
    # are what they were at 5x and only the margin changes.
    default_leverage: int = int(_env_float_bounded("DEFAULT_LEVERAGE", 10, 1, 125))
    # The leverage every SIZING figure is written at (default 5): the risk
    # budget's base, MAX_POSITION_PCT, the execution and per-trade ceilings,
    # the Kelly and high-conviction margins, a typed ticket margin and the
    # exposure caps are all margins at this leverage, so notional = that
    # margin x it. Never above the venue standard (`order_standards`): with
    # DEFAULT_LEVERAGE at or under it the two are one and nothing changes.
    sizing_leverage: int = int(_env_float_bounded("SIZING_LEVERAGE", 5, 1, 125))
    # Dynamic leverage scaling. Default OFF (operator directive 2026-07-20:
    # one uniform standard leverage everywhere — different x per symbol read
    # as drift). Opt back in with DYNAMIC_LEVERAGE_ENABLED=1; scaling only
    # ever REDUCES from the standard, never raises it.
    dynamic_leverage_enabled: bool = _env_bool("DYNAMIC_LEVERAGE_ENABLED", False)
    min_leverage: int = int(_env_float_bounded("MIN_LEVERAGE", 2, 1, 125))
    # The CEILING on the leverage any NEW position is set to (operator
    # decision 2026-09-28). The standard (DEFAULT_LEVERAGE or the /leverage
    # override) and every reduce-only step below it stay at or under this,
    # and the executor's F-3 notional block refuses an order above
    # margin x MAX_LEVERAGE. It had one reader before that decision, inside a
    # max() with the order's own leverage, and bound nothing: /leverage set 20
    # was set on the venue under MAX_LEVERAGE=10.
    max_leverage: int = int(_env_float_bounded("MAX_LEVERAGE", 10, 1, 125))
    # What DEFAULT_LEVERAGE asked for, before __post_init__ placed it under the
    # ceiling. 0 until then; read by the /leverage card so an operator whose
    # .env says 20 is told the standard is 10 BECAUSE of the ceiling, not shown
    # a 10 they never typed.
    default_leverage_requested: int = 0
    # Margin mode: "isolated" by default (GetClaw rule: prevents runaway losses on gap-risk assets).
    # Validated, because it was read raw and every venue reads a spelling of
    # its own: ccxt's Hyperliquid call is cross only for exactly "cross" (so
    # Bitget's "crossed" went out ISOLATED), and its Bybit call refuses
    # "crossed". The non-Bitget path translates through `ccxt_margin_mode`.
    margin_mode: str = _env_choice(
        "MARGIN_MODE", "isolated", ("isolated", "cross", "crossed"),
        "would read it as a margin mode it does not name, and on a live account")
    # Exchange-minimum round-up (operator-requested). When a risk-sized order
    # falls just below the venue's minimum amount step / min-notional (common on
    # a small account meeting a high-priced asset — the XPT incident), round the
    # quantity UP to the minimum instead of skipping — BUT only when the minimum
    # is within exchange_min_roundup_max_mult of the risk-approved quantity, so a
    # "just below the step" case fills while a "triple the size to hit min
    # notional" case still skips (that would trade materially more than the risk
    # engine approved). The downstream notional-ceiling block and INSUFFICIENT
    # FUNDS classification remain as backstops. Set enabled=false to restore the
    # always-skip behaviour.
    exchange_min_roundup_enabled: bool = _env_bool("EXCHANGE_MIN_ROUNDUP_ENABLED", True)
    exchange_min_roundup_max_mult: float = _env_float_bounded("EXCHANGE_MIN_ROUNDUP_MAX_MULT", 1.5, 1.0, 10.0)
    # C2-57: Configurable hold mode probe symbol (used for account mode detection)
    hold_mode_probe_symbol: str = _env("HOLD_MODE_PROBE_SYMBOL", "BTCUSDT")

    def __post_init__(self) -> None:
        """Place the standard and the floor under the ceiling, where the
        fields are declared.

        Every reader of ``default_leverage`` -- the paper fill, the analyzer's
        stop tightening, the risk engine's notional estimates, the web ledger,
        the cards -- inherits the ceiling from here with no edit of its own;
        `bot.core.leverage.operator_standard` is the placement reading and
        caps the runtime override the same way. A default above the ceiling
        is a config that says two things, and the ceiling wins: clamped with
        a warning rather than refused at boot, because `_env_float_bounded`
        already clamps an out-of-range value with a warning and this is a
        range whose upper bound is another field. The figure asked for is
        kept in ``default_leverage_requested`` for the /leverage card.
        """
        object.__setattr__(self, "default_leverage_requested", int(self.default_leverage))
        if self.default_leverage > self.max_leverage:
            import logging as _logging
            _logging.getLogger(__name__).warning(
                "DEFAULT_LEVERAGE=%d is above the MAX_LEVERAGE=%d ceiling -- every new "
                "position is set at %dx; raise MAX_LEVERAGE or lower DEFAULT_LEVERAGE",
                self.default_leverage, self.max_leverage, self.max_leverage)
            object.__setattr__(self, "default_leverage", int(self.max_leverage))
        if self.min_leverage > self.max_leverage:
            import logging as _logging
            _logging.getLogger(__name__).warning(
                "MIN_LEVERAGE=%d is above the MAX_LEVERAGE=%d ceiling -- the floor is "
                "%dx", self.min_leverage, self.max_leverage, self.max_leverage)
            object.__setattr__(self, "min_leverage", int(self.max_leverage))


# C2-61: Warn if leverage is dangerously high
_leverage_val = _env_float_bounded("DEFAULT_LEVERAGE", 5, 1, 125)
if _leverage_val > 20:
    import logging as _logging
    _logging.getLogger(__name__).warning(
        "DEFAULT_LEVERAGE=%.0f× is above 20× — high leverage dramatically increases "
        "liquidation risk. Confirm this is intentional.", _leverage_val,
    )



# ── Priority Trading Symbols ────────────────────────────────────
# These symbols ALWAYS get included in the scan output regardless
# of momentum ranking. Ensures core trading universe is never
# filtered out by the top-movers limit.
# Format: spot "BTC/USDT" (scanner normalizes to futures automatically)
PRIORITY_SYMBOLS: list[str] = [
    "BTC/USDT", "ETH/USDT", "SOL/USDT", "LAB/USDT", "ZEC/USDT",
    "XRP/USDT", "DOGE/USDT", "TAO/USDT", "HYPE/USDT", "JTO/USDT",
    "BNB/USDT", "SUI/USDT", "FIL/USDT", "ADA/USDT", "LINK/USDT",
    "ENA/USDT", "ONDO/USDT", "SKYAI/USDT", "BCH/USDT", "AVAX/USDT",
    "PENGU/USDT", "SIREN/USDT", "DOT/USDT", "ICP/USDT", "NEAR/USDT",
    "LTC/USDT", "VIRTUAL/USDT", "PUMP/USDT", "DYDX/USDT", "WLFI/USDT",
    "FARTCOIN/USDT", "AAVE/USDT", "UNI/USDT", "OP/USDT", "ASTER/USDT",
    "DASH/USDT", "WLD/USDT", "WIF/USDT", "ORDI/USDT", "ARB/USDT",
    "TRX/USDT", "XPL/USDT", "RAVE/USDT", "XLM/USDT", "ETC/USDT",
    "TRUMP/USDT", "APT/USDT", "HBAR/USDT", "1000BONK/USDT", "VVV/USDT",
    "BIO/USDT", "M/USDT", "CHIP/USDT", "PENDLE/USDT", "XMR/USDT",
    "ALGO/USDT", "CRV/USDT", "TIA/USDT", "RENDER/USDT", "INJ/USDT",
    "JUP/USDT", "FET/USDT", "APE/USDT", "SEI/USDT", "ATOM/USDT",
    "LDO/USDT",
]

# Solana ecosystem tokens tracked on Bitget (centralized pairs).
# Updated 2026-05. Used when ASSET_UNIVERSE=solana to prioritize
# these symbols and add ecosystem-level correlation awareness.
SOLANA_ECOSYSTEM_SYMBOLS: list[str] = [
    "SOL/USDT", "JUP/USDT", "JTO/USDT", "BONK/USDT", "WIF/USDT",
    "PYTH/USDT", "RAY/USDT", "ORCA/USDT", "RENDER/USDT", "HNT/USDT",
    "MOBILE/USDT", "W/USDT", "JITO/USDT", "TENSOR/USDT", "DRIFT/USDT",
]


# US Stock tokenized perpetual contracts on Bitget.
# Bitget uses two formats for tokenized equities:
#   - "ON" suffix: AAPLON/USDT (primary tokenized derivatives)
#   - "R" prefix: RAAPL/USDT (replica/RWA tokens)
# These track US equity prices, tradeable 24/7 on spot market.
# Track 3: US Stock AI Trading capability.
US_STOCK_SYMBOLS: list[str] = [
    # Primary tokenized ("ON" suffix) — higher liquidity
    "AAPLON/USDT", "MSFTON/USDT", "GOOGLON/USDT", "AMZNON/USDT",
    "METAON/USDT", "NVDAON/USDT", "TSLAON/USDT", "AMDON/USDT",
    "QQQON/USDT", "SPYON/USDT",
    # Replica RWA tokens ("R" prefix) — broader coverage
    "RAAPL/USDT", "RMSFT/USDT", "RGOOGL/USDT", "RAMZN/USDT",
    "RMETA/USDT", "RNVDA/USDT", "RTSLA/USDT", "RAMD/USDT",
    "RSPY/USDT", "RQQQ/USDT",
    "RCOIN/USDT",  # Coinbase — crypto-adjacent
    "RHOOD/USDT",  # Robinhood — crypto-adjacent
    "RARM/USDT",   # ARM Holdings
    "RMRVL/USDT",  # Marvell
    "RDELL/USDT",  # Dell
    "RINTC/USDT",  # Intel
    "RNOK/USDT",   # Nokia
    "RANET/USDT",  # Arista Networks
]


# TradFi Metal Perpetual Contracts on Bitget.
# These track commodity spot prices via USDT-M futures.
# Gold, Silver, Platinum, Palladium, Copper — tradeable 24/7.
# Playbook: GetAgent Metal Perpetuals strategy.
METAL_PERPETUALS: list[str] = [
    "XAU/USDT:USDT",     # Gold (XAU/USD) — Bitget USDT-M perpetual
    "XAG/USDT:USDT",     # Silver (XAG/USD)
    "PAXG/USDT:USDT",    # PAX Gold (tokenized gold)
    "XPT/USDT:USDT",     # Platinum (XPT/USD)
    "COPPER/USDT:USDT",  # Copper
    "XPD/USDT:USDT",     # Palladium (XPD/USD)
]

# Metal classification for risk / correlation awareness
METAL_SECTORS: dict[str, str] = {
    "XAU/USDT:USDT": "Precious",
    "XAG/USDT:USDT": "Precious",
    "PAXG/USDT:USDT": "Precious",
    "XPT/USDT:USDT": "Precious",
    "COPPER/USDT:USDT": "Industrial",
    "XPD/USDT:USDT": "Precious",
}

# ── Commodity Perpetuals ─────────────────────────────────────────
# Energy futures on Bitget — USDT-M perpetual contracts.
COMMODITY_PERPETUALS: list[str] = [
    "CL/USDT:USDT",       # WTI Crude Oil
    "BZ/USDT:USDT",       # Brent Crude Oil
    "NATGAS/USDT:USDT",   # Natural Gas
]

# ── Pre-IPO Stock Perpetuals ─────────────────────────────────────
# Pre-IPO tech company tokens on Bitget — USDT-M perpetual contracts.
PRE_IPO_PERPETUALS: list[str] = [
    "OPENAI/USDT:USDT",      # OpenAI (preOPAI)
    "ANTHROPIC/USDT:USDT",   # Anthropic
]

# ── ETF Perpetuals ───────────────────────────────────────────────
# Exchange-Traded Fund perpetual contracts on Bitget — USDT-M.
ETF_PERPETUALS: list[str] = [
    "XLK/USDT:USDT",     # Technology Select Sector SPDR ETF
    "DFEN/USDT:USDT",    # Direxion Aero & Def Bull 3X ETF
    "KWEB/USDT:USDT",    # KraneShares CSI China Internet ETF
    "SGOV/USDT:USDT",    # iShares 0-3M Treasury ETF
    "EWH/USDT:USDT",     # iShares MSCI Hong Kong ETF
    "INDA/USDT:USDT",    # iShares MSCI India ETF
    # Universe expansion 2026-07-12 (catalog-verified live on Bitget):
    "QQQ/USDT:USDT",     # Invesco QQQ (Nasdaq-100) — $1.1M/day
    "SPY/USDT:USDT",     # SPDR S&P 500
    "TQQQ/USDT:USDT",    # ProShares UltraPro QQQ 3X
]

# ── Stock Perpetual Contracts ────────────────────────────────────
# US equity USDT-M perpetual futures on Bitget (separate from spot tokenized).
# These are actual futures contracts, tradeable 24/7 with leverage.
STOCK_PERPETUALS: list[str] = [
    "TSLA/USDT:USDT",    # Tesla
    "AAPL/USDT:USDT",    # Apple
    "MSFT/USDT:USDT",    # Microsoft
    "GOOGL/USDT:USDT",   # Alphabet
    "AMZN/USDT:USDT",    # Amazon
    "META/USDT:USDT",    # Meta Platforms
    "NVDA/USDT:USDT",    # NVIDIA
    "AMD/USDT:USDT",     # AMD
    "COIN/USDT:USDT",    # Coinbase
    "MSTR/USDT:USDT",    # MicroStrategy
    "HOOD/USDT:USDT",    # Robinhood
    "PLTR/USDT:USDT",    # Palantir
    "ARM/USDT:USDT",     # ARM Holdings
    "MRVL/USDT:USDT",    # Marvell
    "INTC/USDT:USDT",    # Intel
    # Universe expansion 2026-07-12 (catalog-verified live on Bitget):
    "CRCL/USDT:USDT",      # Circle — $4.7M/day, top new listing
    "ORCL/USDT:USDT",      # Oracle
    "NFLX/USDT:USDT",      # Netflix
    "OPEN/USDT:USDT",      # Opendoor
    "MCD/USDT:USDT",       # McDonald's
    "GME/USDT:USDT",       # GameStop
    "QNTSTOCK/USDT:USDT",  # Quantum Computing Inc
    "BBSTOCK/USDT:USDT",   # BlackBerry
    "STXSTOCK/USDT:USDT",  # Seagate
    "NOKSTOCK/USDT:USDT",  # Nokia
    "RTXSTOCK/USDT:USDT",  # RTX Corp
    "DIASTOCK/USDT:USDT",  # SPDR Dow Jones Industrial Average
]

# ── Taiwan Stock Perpetuals ──────────────────────────────────────
# Bitget perps on Taiwan Stock Exchange names, listed as bare tickers the
# classifier could only call Crypto (the new-listings card, 2026-10-19:
# "$0.0M/day", class Crypto). The classifier calls them Stock, so they take
# the stock volume floor and are not auto-traded unless STOCK_TRADING_ENABLED
# is on; their session is the TWSE's, not New York's
# (`stock_trading.stock_market`). NOT in STOCK_PERPETUALS: that list seeds
# the curated scan universes (Deep Scan's fixed list among them), and these
# names reach the scan through the exchange's own catalog like any listing.
TAIWAN_STOCK_PERPETUALS: list[str] = [
    "TWTSM/USDT:USDT",     # TSMC
    "TWUMC/USDT:USDT",     # United Microelectronics
    "TWDELTA/USDT:USDT",   # Delta Electronics
    "TWASX/USDT:USDT",     # Taiwan-listed (Bitget ticker TWASX)
    "NANYA/USDT:USDT",     # Nanya Technology
    "WINBOND/USDT:USDT",   # Winbond Electronics
    "YAGEO/USDT:USDT",     # Yageo
]

# ── Combined TradFi Universe ────────────────────────────────────
# All non-crypto USDT-M perpetuals: metals + commodities + ETFs + pre-IPO + stocks
TRADFI_PERPETUALS: list[str] = (
    METAL_PERPETUALS + COMMODITY_PERPETUALS + PRE_IPO_PERPETUALS
    + ETF_PERPETUALS + STOCK_PERPETUALS
)

# US stock market hours — DST-aware via zoneinfo (C2-06 FIX)
# Previously hardcoded to EDT (UTC-4), off by 1 hour Nov–Mar during EST (UTC-5).
try:
    from zoneinfo import ZoneInfo as _ZoneInfo
    from datetime import datetime as _dt, timezone as _tz

    _NY = _ZoneInfo("America/New_York")

    def _us_market_hour_utc(et_hour: int, et_minute: int = 0) -> int:
        """Convert an Eastern Time hour to current-day UTC hour, DST-aware."""
        now_ny = _dt.now(_NY)
        local_time = now_ny.replace(hour=et_hour, minute=et_minute, second=0, microsecond=0)
        return local_time.astimezone(_tz.utc).hour

    def us_market_open_hour_utc() -> int:
        return _us_market_hour_utc(9, 0)

    def us_market_close_hour_utc() -> int:
        return _us_market_hour_utc(17, 0)

    def us_regular_open_hour_utc() -> int:
        return _us_market_hour_utc(9, 30)

    def us_regular_close_hour_utc() -> int:
        return _us_market_hour_utc(16, 0)

except Exception:
    # Fallback: compute from month-based DST approximation
    # EDT (UTC-4) Apr–Oct, EST (UTC-5) Nov–Mar
    def _fallback_offset() -> int:
        from datetime import datetime as _fdt
        month = _fdt.now().month
        return 4 if 3 < month < 11 else 5

    def us_market_open_hour_utc() -> int:
        return 9 + _fallback_offset()

    def us_market_close_hour_utc() -> int:
        return 17 + _fallback_offset()

    def us_regular_open_hour_utc() -> int:
        return 9 + _fallback_offset()

    def us_regular_close_hour_utc() -> int:
        return 16 + _fallback_offset()


@dataclass(frozen=True)
class TelegramConfig:
    """Telegram bot settings."""
    bot_token: str = _env_secret("TELEGRAM_BOT_TOKEN")
    chat_id: str = _env("TELEGRAM_CHAT_ID")
    admin_ids: str = _env("ADMIN_TELEGRAM_IDS", "")  # Comma-separated admin user IDs — get premium LLM routing
    # Comma-separated Telegram IDs allowed to trade LIVE on their OWN linked
    # account WITHOUT operator/admin identity. Members are permitted onto the
    # bot + live-trade allowlist, but are NOT operators (no admin commands, no
    # operator-account routing) — so per-user risk isolation, own-account
    # execution, and own-equity sizing apply to them. Use this (not
    # ADMIN_TELEGRAM_IDS) to onboard regular live users under PER_USER_LIVE_ENABLED.
    live_trader_ids: str = _env("LIVE_TRADER_TELEGRAM_IDS", "")
    rate_limit_per_minute: int = 20
    # Opt-in: attach a rendered price/EMA/RSI chart to analysis cards.
    # Off by default — requires the optional `charts` extra (mplfinance).
    send_charts: bool = _env_bool("TELEGRAM_SEND_CHARTS", False)
    chart_theme: str = _env("TELEGRAM_CHART_THEME", "dark")  # "dark" | "light"
    # Comma-separated timeframes for setup charts, highest first (e.g. "4h,1h").
    # 2+ are delivered as a Telegram album; a single value sends one photo.
    chart_timeframes: str = _env("TELEGRAM_CHART_TIMEFRAMES", "1h")


@dataclass(frozen=True)
class LLMConfig:
    """LLM provider settings for trade analysis.

    Multi-provider BYOK system supporting 10 providers:
      - OpenAI (default), Anthropic Claude, Google Gemini, Groq,
        Mistral, DeepSeek, Together AI, Ollama, OpenRouter, Custom.

    Set LLM_PROVIDER to select. LLM_BASE_URL auto-resolves from catalog.
    Runtime switching via Telegram /setllm (keys stay in memory only).
    """
    provider: str = _env("LLM_PROVIDER", "openai")
    api_key: str = _env("LLM_API_KEY")
    base_url: str = _env("LLM_BASE_URL")  # auto-resolved from provider if empty
    model: str = _env("LLM_MODEL", "")     # auto-resolved from provider if empty
    temperature: float = _env_float("LLM_TEMPERATURE", 0.3)
    # Nucleus sampling. UNSET BY DEFAULT, and the default is the whole design:
    # `None` omits the parameter entirely, so an install that never sets
    # LLM_TOP_P sends exactly what it sent before this existed. A numeric
    # default would silently change sampling on every deployment at once, on
    # the component that writes trade theses.
    #
    # Read as a nullable float rather than through _env_float, because 0.0 is
    # a MEANING here (greedy, top token only) and _env_float's default cannot
    # tell an unset var from a deliberate zero.
    top_p: Optional[float] = _env_float_opt("LLM_TOP_P")
    max_tokens: int = int(_env_float("LLM_MAX_TOKENS", 1024))
    timeout_seconds: float = _env_float("LLM_TIMEOUT_SEC", 15.0)
    # Wall-clock cap on the WHOLE chat fallback chain (telegram_handler's
    # _llm_chat). `timeout_seconds` above is PER ATTEMPT — provider.py's
    # asyncio.wait_for reads it off each candidate's own config — so a chain of
    # BYOK -> chat_tier -> three env fallbacks -> primary ADDS its timeouts:
    # 15 + 20 + 20 + 20 + 15 = 90 seconds of total silence before an admin is
    # told anything at all. Operator report: "response from bot seems slow."
    #
    # 45.0, and the 20.0 lower bound, come from ONE property: this must be
    # strictly greater than the largest single attempt in the chain (20.0,
    # hardcoded at telegram_handler.py:1750). Above that line the deadline can
    # never cut short an answer the per-attempt timeout would itself have
    # allowed — it only stops the ADDITION. A deadline tight enough to kill a
    # healthy slow answer is worse than the disease, so the bound makes that
    # impossible by construction rather than merely unlikely.
    #
    # Headroom: the chat-tier models actually in play are flash-class
    # (gemini-2.0-flash, qwen3.6-plus, claude-haiku-4-5) at roughly 2-4s p50
    # and 8-12s p95 for a 1024-token answer, so 45s buys a full 15s first
    # attempt PLUS a full 20s second PLUS most of a third — the common degraded
    # case (first provider dead, second answers) fits with room to spare. It is
    # not set at 20-25s because the genuinely slow HEALTHY case is the admin
    # route to a thinking-enabled model, which must not be truncated.
    chat_deadline_seconds: float = _env_float_bounded(
        "LLM_CHAT_DEADLINE_SEC", 45.0, 20.0, 180.0)
    # Chat TOOL CALLING. When ON, the chat model is offered the read-only
    # skills the caller's role already holds (bot/nlp/chat_tools.py) and can
    # run them mid-turn — read the portfolio, the risk state, the macro
    # calendar, a scan — instead of answering account questions from memory.
    # Every tool is derived from bot/skills/skill_permissions.py, so the model
    # can reach nothing a typed sentence could not, and `halt` is never
    # offered. OFF restores the tool-less chat exactly.
    chat_tools_enabled: bool = _env_bool("LLM_CHAT_TOOLS_ENABLED", True)
    # How many tool ROUNDS one reply may take before the model is made to
    # answer with what it has. Each round is one more model call.
    chat_tool_rounds: int = int(_env_float_bounded("LLM_CHAT_TOOL_ROUNDS", 3, 1, 6))
    # Ceiling on ONE tool's execution inside a chat turn. A scan that takes
    # longer is reported to the model as TIMED OUT, never as empty.
    chat_tool_timeout_seconds: float = _env_float_bounded(
        "LLM_CHAT_TOOL_TIMEOUT_SEC", 12.0, 3.0, 60.0)
    # Chat STREAMING: the reply reaches the web drawer and the Telegram
    # message as the model produces it (a provisional text, replaced by the
    # final checked answer). OFF makes every surface wait for the whole reply,
    # exactly as before. The honesty post-processors run on the complete
    # text either way — a streamed fragment is provisional by construction.
    chat_streaming_enabled: bool = _env_bool("LLM_CHAT_STREAMING_ENABLED", True)
    daily_call_limit: int = int(_env_float("LLM_DAILY_LIMIT", 500))
    # Async request-rate cap (requests/minute) for the LLM client. Dedicated
    # per-provider RPM bound — independent of the DAILY budget (deep-audit #43).
    # The previous limiter derived RPM from daily_call_limit (≈thousands/min), so
    # it never actually throttled and 429-prevention was a no-op. 40 RPM is a safe
    # default that won't delay normal hourly-scan operation but caps real bursts.
    max_rpm: int = int(_env_float("LLM_MAX_RPM", 40))
    daily_budget_usd: float = _env_float("LLM_DAILY_BUDGET_USD", 1.0)  # fail to rules if exceeded
    # Chat's share of that budget. Chat spend counts toward the total, and
    # the trade-thesis guard reads the total, so without a cap a busy chat
    # day spent the whole budget and moved the engine to the rule engine.
    # Chat stops at this share; the rest is the engine's. 1.0 restores the
    # old behaviour, where chat could spend all of it; 0.0 turns the model
    # off for chat.
    chat_budget_share: float = _env_float_bounded("LLM_CHAT_BUDGET_SHARE", 0.5, 0.0, 1.0)
    # Absolute caps. None means unset: chat still stops at `chat_budget_share`
    # of `daily_budget_usd`, and the thesis guard still reads the combined
    # total. Set either one to give that side its own dollar cap. Chat's cap
    # sits inside `daily_budget_usd`: chat stops at whichever it reaches
    # first (`cost.chat_budget_bound`). In-house models book zero dollars, so
    # these bind hosted fallbacks.
    chat_budget_usd: Optional[float] = _env_budget_opt("LLM_DAILY_BUDGET_CHAT_USD")
    thesis_budget_usd: Optional[float] = _env_budget_opt("LLM_DAILY_BUDGET_THESIS_USD")
    # THE PUBLIC PREVIEW'S SLICE OF CHAT'S BUDGET. Anonymous website chat
    # (`_llm_chat(public=True)`: /api/public/chat and the MCP ask_runeclaw
    # tool) spends from chat's budget like every other chat turn, so a few
    # hundred anonymous turns used up chat's share and every signed-in user
    # was told the budget was gone. The preview stops at this fraction of
    # chat's dollars and of the daily call limit (`cost.public_chat_budget_bound`);
    # signed-in chat keeps the rest. Clamped to [0, 0.5] so it stays well
    # under chat's own share; 0 turns the model off for the preview, and the
    # built-in answers still work.
    public_chat_budget_share: float = _env_float_bounded(
        "LLM_PUBLIC_CHAT_BUDGET_SHARE", 0.2, 0.0, 0.5)
    # ONE SIGNED-IN USER'S SLICE OF CHAT'S BUDGET. Signed-in chat was one
    # pool: a single person asking all day spent chat's whole share, and
    # every other user was told the budget was used up until 00:00 UTC. Each
    # signed-in user other than an admin now stops at this fraction of
    # chat's dollars and of the daily call limit
    # (`cost.user_chat_budget_bound`). 1.0 lets one user spend all of it, as
    # before; 0 turns the model off for signed-in users who are not admins.
    user_chat_budget_share: float = _env_float_bounded(
        "LLM_USER_CHAT_BUDGET_SHARE", 0.25, 0.0, 1.0)
    # Questions the model answers per visitor per UTC day on the public
    # preview (`bot/web/public_chat_quota.py`). Counted in the bot process's
    # memory against a key the website derives from the visitor's address,
    # so a restart of either process starts every count again.
    public_chat_daily_limit: int = int(_env_float_bounded(
        "PUBLIC_CHAT_DAILY_LIMIT", 10, 1, 500))
    est_cost_per_analysis: float = _env_float("LLM_EST_COST_PER_ANALYSIS", 0.003)  # for backtest projection
    # Account cascading-fallback LLM calls against the daily budgets.
    # DEFAULT ON. This opened with a stale audit annotation asserting the
    # reverse, while its closing line said the budgets actually bind on live
    # money. Both cannot be true, and the wrong one came first.
    # The primary-provider path increments the
    # daily call counter and records token/dollar cost, but the cascading
    # fallback (_try_llm_fallback) makes real billable calls — including the
    # priciest provider, Anthropic Sonnet — without touching either counter. So
    # a flapping primary lets the bot silently exceed BOTH the daily call limit
    # and the daily dollar cap via fallbacks. When ON, each successful fallback
    # call increments _llm_calls_today and records cost (exact token usage on
    # OpenAI-compatible providers; a char-length estimate on the Anthropic path,
    # whose helper discards usage). This makes the budget guards trip on true
    # spend, so the bot may fall back to the rule engine sooner — the intended
    # correction. Default ON so the configured budgets actually bind on
    # live money; disable to revert to primary-path-only accounting.
    fallback_cost_accounting_enabled: bool = _env_bool("LLM_FALLBACK_COST_ACCOUNTING", True)


@dataclass(frozen=True)
class AnalyzerConfig:
    """Tunable parameters for the AI analyzer / confluence engine."""
    # Confidence-blend weights: blended = llm_conf*llm_weight + confluence*confluence_weight.
    # Now env-configurable (LLM Optimization Plan Phase 5) so the split can be
    # tuned from evidence without a code change. Defaults preserve the prior
    # hardcoded 0.6 / 0.4.
    llm_weight: float = _env_float_bounded("LLM_BLEND_WEIGHT", 0.6, 0.0, 1.0)
    # WHETHER THE LLM DECIDES A TRADE (default OFF, the operator's decision of
    # 11 October). Off, the decision is the rule engine's thesis -- the one the
    # frozen backtest and every card measure -- and the LLM is still asked
    # wherever it was asked before, as a SHADOW: its direction and confidence
    # go to the calibration log (the C2 measurement) and its reasoning rides on
    # the idea marked as not used to decide. Nothing had measured whether the
    # LLM's call helps; it chose the direction and carried up to 40% of the
    # score. On, the old path: the LLM thesis decides, under the guard below.
    # Read with _env_switch so "off" means off.
    llm_decides: bool = _env_switch("LLM_DECIDES", False)
    confluence_weight: float = _env_float_bounded("CONFLUENCE_BLEND_WEIGHT", 0.4, 0.0, 1.0)
    # Uncalibrated-LLM weight cap (default ON; audit fix #2). The LLM drives
    # `llm_weight` (0.6) of the blended confidence, but until confidence
    # calibration is APPLIED its confidence is unproven against realized outcomes
    # — a hallucinated or overconfident thesis flows straight into sizing. When
    # this is ON and no fitted curve is being applied, the LLM's weight is capped
    # at `uncalibrated_llm_weight_cap` and the freed weight goes to the auditable
    # confluence score (the total is preserved). The cap lifts once a fitted
    # curve is applied, not on CONFIDENCE_CALIBRATION_ENABLED alone, which says
    # nothing about whether a curve is fitted (Analyzer._calibration_applied).
    uncalibrated_llm_weight_cap_enabled: bool = _env_bool("UNCALIBRATED_LLM_WEIGHT_CAP_ENABLED", True)
    uncalibrated_llm_weight_cap: float = _env_float_bounded("UNCALIBRATED_LLM_WEIGHT_CAP", 0.4, 0.0, 1.0)
    # LLM direction guard (default ON; audit fix #1). The thesis (LLM) chooses
    # the trade direction, but it must not overrule a CLEAR deterministic
    # consensus unchecked: when the confluence score opposes the thesis
    # direction by >= the haircut margin (confluence 0.60+ the other way) the
    # thesis confidence is halved before blending; by >= the veto margin
    # (0.70+ the other way) the idea is rejected outright. Voters propose,
    # the LLM narrates — not the reverse. Each margin is env-tunable.
    llm_direction_guard_enabled: bool = _env_bool("LLM_DIRECTION_GUARD_ENABLED", True)
    llm_direction_haircut_margin: float = _env_float_bounded("LLM_DIRECTION_HAIRCUT_MARGIN", 0.10, 0.0, 0.5)
    llm_direction_veto_margin: float = _env_float_bounded("LLM_DIRECTION_VETO_MARGIN", 0.20, 0.0, 0.5)
    # Session-anchored VWAP (default ON). The "vwap"
    # indicator is a cumulative VWAP over the WHOLE fetched window (~100 bars,
    # anchored to bar[0]), which drifts as the window slides and is not the
    # session VWAP traders mean. The proper session VWAP — anchored to the
    # current UTC day's first bar — is always exposed as "vwap_session"; when
    # this flag is ON (the default) the "vwap" key consumers read
    # (vwap_reversion classifier, S/R candidate) is set to that session value.
    # Set VWAP_SESSION_ANCHORED=false to keep the legacy full-window value.
    vwap_session_anchored: bool = _env_bool("VWAP_SESSION_ANCHORED", True)
    # Per-user BYOK LLM routing (opt-in, default OFF). When ON, the LLM thesis for
    # a command a user runs by hand (/analyze) uses THAT user's own provider key
    # (from their encrypted settings) instead of the operator's — so their
    # analysis draws on their own quota/billing. Fail-open: if the user has no key
    # / an invalid provider / the client can't build, it silently falls back to
    # the operator config. The continuous background scan is unaffected (analysis
    # there is shared/operator-funded). Default OFF → byte-identical until enabled.
    per_user_llm_enabled: bool = _env_bool("PER_USER_LLM_ENABLED", False)
    # Tier-based operator LLM routing (opt-in, default OFF; LLM Optimization Plan
    # P2). When ON, a user's TIER (admin / elite / pro from the user store) maps
    # to operator-funded LLM quality for their hand-run /analyze: elite → Sonnet
    # thesis, pro → Gemini thesis, admin → Sonnet everywhere. basic / free / unknown
    # tiers keep the existing default routing (never downgraded). A user's OWN key
    # (per_user_llm_enabled / BYOK) takes precedence over their tier. Fail-open to
    # default routing. Default OFF → byte-identical until enabled.
    per_user_llm_tiers_enabled: bool = _env_bool("PER_USER_LLM_TIERS_ENABLED", False)
    # Scoped semantic-LLM-cache key. DEFAULT ON. This opened with the same
    # stale audit annotation as three of its neighbours, asserting the reverse
    # of its own closing line. The
    # semantic cache keys on bucketed market conditions only, NOT on which model
    # answers — but the answering model depends on the pipeline tier (rule vs
    # scan vs thesis), the admin/basic boundary, a user's BYOK key, and their
    # premium tier. With a single namespace, an admin/premium/BYOK thesis (or a
    # tier-1 rule result) is served to any user with the same indicator buckets,
    # and vice-versa. When ON, the cache key is additionally salted with that
    # routing identity so responses never cross those boundaries. Making the key
    # MORE specific is strictly safe-direction (it can only avoid a wrong reuse,
    # never create one); it costs some cache sharing. RECOMMENDED ON whenever
    # per_user_llm_enabled / per_user_llm_tiers_enabled is ON. Default ON;
    # disable to revert to the legacy single-namespace cache key.
    llm_cache_scoped_key: bool = _env_bool("LLM_CACHE_SCOPED_KEY", True)
    # Confidence calibration on the ENTRY path (default OFF: shadow, the curve's
    # would-be value is logged and nothing is applied). ON remaps each idea's
    # confidence to the record's win rate before an entry floor tuned on the raw
    # blend; docs/CONFIDENCE_CALIBRATION.md measures what that does. The
    # auto-confirm bar reads the curve on its own flag, AUTO_CONFIRM_USE_CALIBRATED.
    confidence_calibration_enabled: bool = _env_bool("CONFIDENCE_CALIBRATION_ENABLED", False)
    # Per-setup expectancy (Phase C). Default off (signal-side review
    # 2026-10-24): a win rate on (symbol, regime, direction) cells, fed by
    # paper closes, is a drift channel with no out-of-sample test. Set true
    # to apply the nudge. While off it is still computed in shadow (logged,
    # not applied). See bot/learning/setup_expectancy.py.
    setup_expectancy_enabled: bool = _env_bool("SETUP_EXPECTANCY_ENABLED", False)
    # Backed-off tiers: apply a nudge learned from (regime, direction) or from
    # (direction) alone when this symbol has no record of its own. DEFAULT OFF
    # — it is a wider claim than "this setup's own track record", so it goes
    # through the same shadow-first path every other learner here did: the
    # coarse nudge is computed and SHADOW-logged until this is switched on.
    #
    # Without it the learner is INERT rather than conservative: keyed on
    # (symbol, regime, direction) at a 10-trade floor, a live table held 105
    # setups across 168 trades with none at the threshold, and a broad-universe
    # scanner will not get one there.
    setup_expectancy_backoff_enabled: bool = _env_bool(
        "SETUP_EXPECTANCY_BACKOFF_ENABLED", False)
    # Voter-weight learning application (Phase B2): when ON, each confluence
    # voter's hand-tuned weight is multiplied by a learned, bounded ([0.5,1.5])
    # multiplier reflecting how well that voter has predicted winning trades.
    # Default OFF — until enabled, weights are byte-identical to hand-tuned.
    # See bot/learning/voter_weights.py and docs/VOTER_WEIGHT_LEARNING.md.
    voter_weight_learning_enabled: bool = _env_bool("VOTER_WEIGHT_LEARNING_ENABLED", False)
    # External sentiment. Default off (signal-side review 2026-10-24): Fear &
    # Greed is a daily contrarian read, and every backtest forces it off, so
    # a live voter here was never measured. Set true to blend the
    # alternative.me index as a bounded contrarian adjustment (max ±0.3 on
    # one 0.6-weight voter), cached 1h, fail-open to the price-derived read.
    external_sentiment_enabled: bool = _env_bool("EXTERNAL_SENTIMENT_ENABLED", False)
    # Funding carry-cost awareness: when ON (default; ops tip), apply a small
    # bounded confidence haircut when a trade would PAY adverse funding over
    # its expected hold (the carry-cost dimension the instantaneous funding
    # signals miss). Haircut-only: it can only ever reduce confidence, so a
    # thin edge is not silently eaten by perp funding on longer holds.
    # See bot/core/funding.py. This stays on: the cost is real.
    funding_cost_aware_enabled: bool = _env_bool("FUNDING_COST_AWARE_ENABLED", True)
    # Contrarian funding tilt: +0.03 confidence when funding is extreme
    # against the crowd. Default off. The preregistered contrarian-funding
    # rule failed with the wrong sign (signal-side review 2026-10-24). The
    # carry-cost haircut above is a different reading and stays on.
    funding_contrarian_tilt_enabled: bool = _env_bool(
        "FUNDING_CONTRARIAN_TILT_ENABLED", False)
    # Direct smart-money confidence boost, on top of the confluence voter
    # that already counts the same flow (weight 1.2). Default off.
    smart_money_boost_enabled: bool = _env_bool("SMART_MONEY_BOOST_ENABLED", False)
    # Learning auto-refit: when ON, the three learners (calibration, voter weights,
    # setup expectancy) are re-fitted from closed-trade history every
    # LEARNING_AUTO_REFIT_INTERVAL closed trades, so they don't go stale. Refitting
    # only updates persisted learner state — it never changes a decision unless the
    # learners' own application flags are on. Default ON. See bot/learning/auto_refit.py.
    learning_auto_refit_enabled: bool = _env_bool("LEARNING_AUTO_REFIT_ENABLED", True)
    learning_auto_refit_interval: int = int(_env_float("LEARNING_AUTO_REFIT_INTERVAL", 25))
    # Learning readiness alerting: assess hourly whether each learner has
    # enough resolved outcomes AND clears its out-of-sample bar, and push a
    # proactive alert the moment a component BECOMES ready to apply (see
    # bot/learning/readiness.py and /readiness). Assessment only — never
    # flips an application flag by itself.
    learning_readiness_alert_enabled: bool = _env_bool(
        "LEARNING_READINESS_ALERT_ENABLED", True)
    # LLM-degraded alerting: the proactive monitor warns the operator when the
    # analyzer has fallen through EVERY provider to the rule engine for N theses
    # in a row — the live "free-tier quota exhausted → bot trading brain-dead on
    # rules" signature, which was previously silent. Rule-engine-by-design (tier
    # 1, no LLM call attempted) never trips this. Streak-based so a single
    # transient 429 doesn't alert; only sustained degradation does.
    llm_degraded_alert_enabled: bool = _env_bool(
        "LLM_DEGRADED_ALERT_ENABLED", True)
    # Run the ENGINE's own autonomous analyses in ADMIN context (default ON).
    # Live incident 2026-07-11: the operator pointed every tier at their paid
    # Anthropic key, but the autonomous scan path defaulted to is_admin=False —
    # and the non-admin guard in resolve_tier_config deliberately SKIPS any
    # step resolving to Anthropic (it protects the operator's Claude key from
    # OTHER USERS), so the bot's own trading brain could never reach the paid
    # key: routing fell to the cheap default chain (Alibaba/Gemini), both
    # exhausted, and the bot ran on the rule engine. The autonomous engine IS
    # the operator's own process running the operator's keys — admin context is
    # the correct identity for it. Set OFF to restore cheap-tier-only scans.
    # NOTE: with this ON, autonomous analyses use ADMIN_TIER_ROUTING (Sonnet on
    # every tier) and spend real money — the LLM_DAILY_BUDGET_USD guard binds.
    engine_analysis_as_admin: bool = _env_bool(
        "ENGINE_ANALYSIS_AS_ADMIN", True)
    llm_degraded_alert_min_streak: int = int(_env_float_bounded(
        "LLM_DEGRADED_ALERT_MIN_STREAK", 3, 1, 1000))
    # Drop the in-progress (unclosed) candle before computing indicators/patterns.
    # Live OHLCV from the exchange includes the current forming bar as the last
    # element; reading closes[-1] on it makes every voter flicker pre-close
    # (repaint). When ON (the default), the still-forming last candle is dropped
    # before analysis so all TA uses CLOSED bars only — aligning live with the
    # (bar-closed) backtest. Entry/price logic is unaffected (it uses the live
    # ticker price, not the last candle). Setting DROP_UNCLOSED_CANDLE_ENABLED=
    # false re-enables intrabar repainting — do not do that in live trading.
    drop_unclosed_candle_enabled: bool = _env_bool("DROP_UNCLOSED_CANDLE_ENABLED", True)
    sma_period: int = 50
    trend_alignment_bonus: float = 0.10
    trend_misalignment_penalty: float = 0.08
    sl_atr_mult_trending: float = 2.5
    tp_atr_mult_trending: float = 3.0   # was 3.5 -- tightened: only 1/35 trades hit TP at 3.5x
    sl_atr_mult_default: float = 2.5
    tp_atr_mult_default: float = 2.8   # was 3.05 -- tightened to capture more wins
    min_candles: int = 30
    # Volatility-adaptive SL/TP overrides (audit C8: externalized from analyzer.py)
    high_vol_threshold: float = 0.03    # ATR/price above this = high volatility
    low_vol_threshold: float = 0.01     # ATR/price below this = low volatility
    # Env-tunable so the high-vol widening can be A/B'd against the frozen
    # benchmark (round 4: the global swing-SL sweep showed 3.0 worse than 2.5,
    # raising the question whether this override's widening helps or hurts).
    high_vol_sl_mult: float = _env_float("HIGH_VOL_SL_MULT", 3.0)
    high_vol_tp_mult: float = _env_float("HIGH_VOL_TP_MULT", 3.8)
    low_vol_sl_mult: float = 2.0        # tighter stops in low vol
    low_vol_tp_mult: float = 3.0        # R:R = 1.5
    # Minimum stop-distance floor (safety). An ATR-derived stop can fall below a
    # sane, venue-placeable distance on low-vol or low-priced assets — Bitget then
    # rejects the conditional order (position left UNPROTECTED) or market noise
    # trips it instantly. Floor |entry - SL| to this fraction of entry, widening
    # the stop away from entry BEFORE sizing (so risk is measured on the real
    # stop). 0.4% sits well below a normal ATR stop on liquid majors, so it only
    # engages on pathologically-tight stops. 0 disables.
    min_stop_distance_pct: float = _env_float_bounded("MIN_STOP_DISTANCE_PCT", 0.004, 0.0, 0.5)
    # Skip these signal-type families entirely (comma-separated). For gating a
    # family the frozen-benchmark attribution shows is a persistent negative-edge
    # drag under the LIVE (partial-TP) exit. Evidence, not intuition — set only
    # from a benchmark A/B. Empty = trade every family (the historical behavior).
    skip_signal_types: str = _env("SKIP_SIGNAL_TYPES", "")
    # Regime-specific overrides
    range_sl_mult: float = 1.5
    range_tp_mult: float = 2.5
    range_confidence_penalty: float = 0.10
    chop_sl_mult: float = 1.5
    chop_tp_mult: float = 2.0
    chop_confidence_penalty: float = 0.15
    # Regime HARD gates (default ON; runbook stage 1). The penalties above only SOFTEN
    # the lowest-edge regimes; with this ON they become hard no-trades:
    #   - CHOP / UNKNOWN regime  -> skip the signal entirely.
    #   - Counter-trend entry in a STRONG trend (ADX >= regime_strong_adx)
    #     (SHORT in TREND_UP / LONG in TREND_DOWN) -> skip entirely.
    # Disable to restore the soft-penalty-only behaviour.
    regime_hard_gates_enabled: bool = _env_bool("REGIME_HARD_GATES_ENABLED", True)
    regime_strong_adx: float = _env_float_bounded("REGIME_STRONG_ADX", 30.0, 20.0, 60.0)
    # RSI hard block: reject LONG when RSI >= this, reject SHORT when RSI <= inverse
    rsi_overbought_block: float = _env_float("RSI_OVERBOUGHT_BLOCK", 72.0)
    rsi_oversold_block: float = _env_float("RSI_OVERSOLD_BLOCK", 28.0)
    # Divergence scanner: lookback periods
    divergence_lookback: int = int(_env_float("DIVERGENCE_LOOKBACK", 50))
    divergence_min_swings: int = int(_env_float("DIVERGENCE_MIN_SWINGS", 2))
    # Volume profile: lookback for POC/VAH/VAL
    volume_profile_lookback: int = int(_env_float("VOLUME_PROFILE_LOOKBACK", 100))
    volume_profile_bins: int = int(_env_float("VOLUME_PROFILE_BINS", 50))

    # ── Advanced Elliott Wave (bot/core/elliott.py). Default off
    # (signal-side review 2026-10-24): the family has no measured per-voter
    # edge, and the fib-target flag also moves the stop. Each toggle stays
    # independent, so any one can be turned back on (ELLIOTT_MTF_ENABLED=true)
    # without the others. All fail-open; none bypasses the risk engine.
    #   zigzag:      feed the EW detectors structural ATR-ZigZag pivots instead
    #                of the fixed 5-bar fractal (filters noise wiggles).
    #   wave_action: dampen the EW confluence vote by the wave's *position*
    #                (a terminal wave 5 / ending diagonal stops adding trend
    #                conviction) instead of voting the raw pattern signal.
    #   fib_targets: wave-anchor the stop to the invalidation level (only ever
    #                TIGHTENS) and extend the target to the Fib projection.
    #   mtf:         run wave detection on the timeframe whose degree matches the
    #                setup's strategy_type (scalp<intraday<swing<position). This
    #                one fetches extra candle timeframes per symbol — cached and
    #                fail-open, and it raises Bitget API load when turned on.
    elliott_zigzag_enabled: bool = _env_bool("ELLIOTT_ZIGZAG_ENABLED", False)
    elliott_zigzag_atr_mult: float = _env_float("ELLIOTT_ZIGZAG_ATR_MULT", 1.5)
    elliott_wave_action_enabled: bool = _env_bool("ELLIOTT_WAVE_ACTION_ENABLED", False)
    elliott_fib_targets_enabled: bool = _env_bool("ELLIOTT_FIB_TARGETS_ENABLED", False)
    elliott_mtf_enabled: bool = _env_bool("ELLIOTT_MTF_ENABLED", False)
    #   mtf_alignment: run the wave detectors on EVERY fetched timeframe
    #                (15m/1h/4h/1d — already in memory for mtf, zero extra API
    #                calls) and add ONE bounded cross-degree agreement vote:
    #                nested with-trend structure across degrees boosts, a
    #                terminal 4h/1d wave 5 / ending diagonal halves the vote
    #                (don't chase a lower-degree entry into higher-degree
    #                exhaustion). Map exposed as indicators["elliott_mtf"].
    elliott_mtf_alignment_enabled: bool = _env_bool(
        "ELLIOTT_MTF_ALIGNMENT_ENABLED", False)

    # Multi-timeframe confluence (default ON): feed the engine's already
    # fetched 4h/1d candles into MTFConfluence so the HH/HL/BOS/CHoCH
    # structure + HTF alignment voters actually fire. Before this flag the
    # module was dead code — no caller ever supplied candles_4h/candles_1d.
    # Backtests resample the primary bars into closed 4h/1d groups for parity.
    mtf_confluence_enabled: bool = _env_bool("MTF_CONFLUENCE_ENABLED", True)
    # ATR-ZigZag swings for HH/HL/BOS/CHoCH structure (default ON): the 5-bar
    # fractal starved on 30-bar HTF windows and missed equal highs/lows; the
    # reversal-threshold ZigZag (same engine Elliott uses) resolves structure
    # on short windows and registers plateaus. Fractal fallback whenever the
    # ZigZag can't produce two swings per side.
    structure_zigzag_enabled: bool = _env_bool("STRUCTURE_ZIGZAG_ENABLED", True)

    # Level-aware SL/TP (default ON): snap the ATR stop just beyond the
    # nearest scored support/resistance (swing wicks, POC/VAH/VAL, prior-day
    # high/low, round numbers) — tighten-only — and clip the target just
    # inside an opposing wall at 50-105% of the ATR distance. See
    # bot/core/levels.py; the leverage margin-risk cap still runs after.
    level_aware_sltp_enabled: bool = _env_bool("LEVEL_AWARE_SLTP_ENABLED", True)

    # Smart-money-concept voters (default OFF — measured): fair value gaps,
    # equal-highs/lows liquidity pools and premium/discount positioning
    # (bot/core/smc.py). Production-venue re-measurement (jointly with the
    # MFI + vol-spike voters): full-period +1.44%/PF 1.53 vs baseline
    # +0.07%/1.02 — but 6-fold walk-forward 0/6 profitable, mean OOS -1.27%
    # vs baseline's -1.14%. The full-period gain doesn't survive the
    # stricter OOS standard, so these stay dark until live evidence or a
    # WF-positive configuration.
    smc_voters_enabled: bool = _env_bool("SMC_VOTERS_ENABLED", False)

    # Strategy-mode confidence floor (default OFF): a SPECIFIC selected
    # mode's min_confidence (e.g. BREAKOUT 0.65, LIQUIDITY_SWEEP 0.68)
    # RAISES the per-strategy-type bar when stricter. The CONSERVATIVE
    # catch-all default is exempt — applying its bar to every uncertain
    # scan measurably collapsed trade flow. These per-mode bars existed in
    # MODE_CONFIGS since day one but were dead — nothing ever read them.
    # MEASURED default OFF: even scoped to specific modes, the per-mode bars
    # (BREAKOUT 0.65 / TURTLE 0.60) suppress exactly the Donchian-driven
    # trades the Tier 2 fixes unlocked — and those trades measured
    # PROFITABLE (floor alone cost ~1.7pp and ~13 trades on the benchmark;
    # combined with the structure trail it collapsed flow to 12 trades).
    # Production-venue re-validation is AMBIGUOUS: the clean 10-symbol arm
    # measured +0.22%/31/PF 1.07 vs baseline +0.07%/24/1.02, but a 9-symbol
    # variant of the same arm measured -0.86%/7/PF 0.34 — universe-
    # composition sensitivity, not robust benefit. Stays dark pending live
    # evidence.
    mode_min_confidence_enabled: bool = _env_bool("MODE_MIN_CONFIDENCE_ENABLED", False)

    # MFI voter (default OFF — measured): the MFI(14) indicator is always
    # computed; the VOTER ships dark. Production re-measurement (jointly
    # with SMC + vol-spike): full-period positive but walk-forward 0/6 and
    # worse than baseline — see the smc_voters_enabled note.
    mfi_voter_enabled: bool = _env_bool("MFI_VOTER_ENABLED", False)
    # Per-bar volume-spike voter upgrade (default OFF — measured): the
    # bar-level spike indicator is always computed; the voter trigger ships
    # dark on the same joint production measurement as SMC/MFI above.
    vol_spike_bar_vote_enabled: bool = _env_bool("VOL_SPIKE_BAR_VOTE_ENABLED", False)
    # Cross-asset regime voter (default OFF — measured): the
    # CrossAssetTracker is always fed and its post-score confidence/size
    # adjustments already apply; this flag additionally lets the context VOTE
    # in the confluence electorate (regime risk_on/off/rotation, DXY proxy,
    # ETH/BTC alt-season — see CrossAssetContext.to_confluence_votes).
    # Direct A/B on real data (scripts/ab_cross_asset_vote.py, 2026-07-24,
    # 41.6d × 6 alts, 1h bars): 24h IC +0.10 CI[+0.06,+0.11] with +0.73%
    # bull-bear spread AGREES, but 1h/4h are noise and the overlap-free 24h
    # check is +0.03 — 1 of the required 2 horizons. Stays dark; re-run on a
    # longer window before flipping.
    # Measure any of the dark flags below with:
    #     python scripts/ab_flag.py --all --walk-forward
    # (baseline vs flag-on on the same honest benchmark; only the
    # walk-forward arm may say FLIP ON, and only a human flips it here.)
    cross_asset_voter_enabled: bool = _env_bool("CROSS_ASSET_VOTER_ENABLED", False)
    # Volume-profile two-pass direction (default OFF — tuning audit): the VP
    # voter's momentum-vs-contrarian split read the RUNNING vote sum, which
    # depends on voter ORDER and flips arbitrarily near net-zero. ON defers
    # the VP vote until the full electorate has registered. Direct A/B on the
    # frozen benchmarks (--honest + --walk-forward 6) before any default flip.
    vp_twopass_direction_enabled: bool = _env_bool("VP_TWOPASS_DIRECTION_ENABLED", False)
    # Pattern price objectives as SL/TP snap levels (default OFF — tuning
    # audit): fib-extension ladder, harmonic D PRZ, Wyckoff phase extremes and
    # necklines were computed then DISCARDED. ON feeds these already-computed
    # prices into the level-aware snap map tagged 'pattern_target'
    # (tighten/clip-only, same as 'ew_target'). Direct A/B before any flip.
    pattern_target_levels_enabled: bool = _env_bool("PATTERN_TARGET_LEVELS_ENABLED", False)
    # Divergence sub-labels (default OFF — tuning audit): the drop-one
    # ablation priced only the WHOLE divergence voter (removal −1.54pp);
    # per-indicator labels (divergence_rsi/macd/obv) make each source
    # individually measurable by the harness and learnable by the weight
    # learner. OFF keeps the legacy single 'divergence' label byte-identical.
    divergence_sublabels_enabled: bool = _env_bool("DIVERGENCE_SUBLABELS_ENABLED", False)

    # Advanced VWAP (bot/core/vwap.py). Default ON at the operator's request;
    # each is env-overridable. These activate VWAP math that used to be computed
    # but unused, and match the anchor to the setup horizon:
    #   bands_vote:      fade ±1σ/±2σ VWAP-band extremes back to VWAP in
    #                    range/chop (volatility-adaptive mean reversion), and
    #                    use the ±1σ band for the vwap_reversion classifier
    #                    instead of a fixed 0.5% distance.
    #   slope_vote:      dampen an above/below-VWAP bias that fights the VWAP's
    #                    own slope (holding above a *rising* VWAP > a falling one).
    #   setup_anchoring: re-point the "vwap" consumers read to the anchor whose
    #                    horizon matches strategy_type (scalp/intraday→session,
    #                    swing→rolling-50, position→full window).
    #   anchored_pivot:  expose an AVWAP anchored at the last structural ZigZag
    #                    pivot (reuses the Elliott pivot engine) as an S/R level.
    vwap_bands_vote_enabled: bool = _env_bool("VWAP_BANDS_VOTE_ENABLED", True)
    vwap_slope_vote_enabled: bool = _env_bool("VWAP_SLOPE_VOTE_ENABLED", True)
    vwap_setup_anchoring_enabled: bool = _env_bool("VWAP_SETUP_ANCHORING_ENABLED", True)
    vwap_anchored_pivot_enabled: bool = _env_bool("VWAP_ANCHORED_PIVOT_ENABLED", True)
    # Scalp/intraday session VWAP built from the 15m series (default ON;
    # audit follow-up). A UTC-day session VWAP of <=24 HOURLY points is coarse
    # for a scalp; when mtf_candles supplies "15m", recompute vwap_session on
    # it so the session anchor scalps read has real intraday granularity.
    # Fail-open: falls back to the 1h session VWAP when 15m is absent.
    scalp_session_vwap_enabled: bool = _env_bool("SCALP_SESSION_VWAP_ENABLED", True)
    # Cross-layer confirmation bonus (default OFF — MEASURED). The family caps
    # stop the SAME concept double-counting; this rewards genuinely
    # INDEPENDENT confirmation — when >=2 distinct signal families (liquidity
    # sweep / reversal candle / structure break / order-flow aggression) agree
    # with the net confluence direction, nudge confidence a bounded amount
    # toward it (breadth the weighted average alone can't see). Ships dark
    # until it measures non-harmful on the honest benchmark.
    cross_layer_confirmation_enabled: bool = _env_bool("CROSS_LAYER_CONFIRMATION_ENABLED", False)

    # Unify /scan with the real analyzer (default ON — correctness). When set,
    # the market scanner derives each symbol's direction + score from
    # Analyzer.scan_read (the same indicators, regime, confluence electorate and
    # rule-based thesis the trade decision uses) instead of a lightweight RSI/SMA
    # heuristic that could show the OPPOSITE direction from the per-asset
    # analysis. LLM-free and side-effect-free; falls back to the heuristic on any
    # error. Set false to restore the old fast heuristic.
    scan_use_analyzer_engine: bool = _env_bool("SCAN_USE_ANALYZER_ENGINE", True)

    # Background-sweep LLM valve (default ON — historical behaviour).
    #
    # A full autonomous sweep analyses the scanner's universe with
    # SCAN_ANALYSIS_CONCURRENCY (12) analyses in flight, each wanting an LLM
    # thesis. Against a single serving GPU — more so with training sharing the
    # card — that is more volume than the provider absorbs: requests queue,
    # each one blows ANALYSIS_TIMEOUT_SEC (90s), the tick's 300s analyze phase
    # cancels the rest, and the all-providers-exhausted path raises
    # _llm_degraded_streak and flaps the brain OFFLINE/online. Set off and
    # background sweeps take the rule engine (milliseconds per symbol) while
    # every user-invoked analysis keeps the LLM to itself.
    #
    # Read with _env_switch, NOT _env_bool, and that is deliberate: _env_bool's
    # false-vocabulary is ("", "false", "0", "no") — it does NOT include "off".
    # The operator vocabulary for this valve is on/off, so _env_bool would read
    # LLM_BACKGROUND_SCANS=off as TRUE and the valve would be silently inert —
    # the same shape as the multi-venue flag that lived on the wrong dataclass
    # and could never be turned on. tests/test_bg_scan_valve.py sets the env var
    # to each spelling and asserts the flag actually moves.
    llm_background_scans: bool = _env_switch("LLM_BACKGROUND_SCANS", True)

    # Direction-aware Fibonacci (default ON; audit fix #4). The legacy fib
    # module force-fit every market into a bullish low->high retracement and
    # its voter could only lean long. When ON, the dominant leg is inferred
    # from the ORDER of the window extremes (high before low = down-leg) and a
    # down-leg gets the mirrored high->low retracement plus symmetric bearish
    # votes; the emitted "fib_trend" key tells consumers which framing applies.
    # Disable to restore the legacy bullish-only behaviour.
    fib_direction_aware_enabled: bool = _env_bool("FIB_DIRECTION_AWARE_ENABLED", True)
    # Pattern de-correlation (default ON; audit fix #5). Wyckoff / Harmonic /
    # Elliott / Fib-extension detections vote through DEDICATED voters; when ON
    # they are excluded from the aggregate chart_patterns vote so the same
    # evidence is counted once, not twice.
    pattern_dedup_enabled: bool = _env_bool("PATTERN_DEDUP_ENABLED", True)
    # Data-quality penalty (default ON; audit fix #10). Signals produced from a
    # thin window (<50 bars: SMA-50, vwap_50 and the full fib window are all
    # unavailable or shrunken) carry less confirmation; apply a small bounded
    # confidence penalty and stamp data_bars/data_thin into the indicators so
    # the gap is visible instead of silent.
    data_quality_penalty_enabled: bool = _env_bool("DATA_QUALITY_PENALTY_ENABLED", True)
    data_thin_penalty: float = _env_float_bounded("DATA_THIN_PENALTY", 0.05, 0.0, 0.5)
    # Candlestick trend context (default ON; audit fix #13): a hammer only
    # counts in a downtrend and a shooting star in an uptrend; morning/evening
    # stars additionally require the third candle to close into the first
    # candle's body.
    candle_trend_context_enabled: bool = _env_bool("CANDLE_TREND_CONTEXT_ENABLED", True)
    # Strength-weighted candlestick vote (audit fix #14). Default off
    # (signal-side review 2026-10-24), with the rest of the pattern family:
    # the vote falls back to the raw bull-vs-bear count. Set true to scale
    # by pattern strength again.
    candle_strength_vote_enabled: bool = _env_bool("CANDLE_STRENGTH_VOTE_ENABLED", False)
    # Candle-pattern entry veto (opt-in, default OFF). When a PULLBACK LIMIT
    # entry is about to be placed and the last closed bar prints a strong
    # reversal pattern OPPOSING the trade (bearish engulfing/shooting-star/
    # gravestone-doji/bearish-marubozu for a LONG; the bullish mirror for a
    # SHORT), skip the idea — the "pullback" may be a breakdown through the
    # fill zone. Honest expectation: weak literature; expected to be a marginal
    # or negative A/B. Off = byte-identical (no idea is ever vetoed).
    candle_entry_veto_enabled: bool = _env_bool("CANDLE_ENTRY_VETO_ENABLED", False)
    # Fable-5 round 5 — liquidation-cascade chase veto. A bar whose range
    # AND volume both explode (forced liquidations flushing a pool) is a
    # terrible bar to CHASE: with-flush entries fill at the extreme of a
    # move that mean-reverts once the forced flow is spent. Vetoes
    # with-cascade-direction ideas for a few bars after the flush; fading
    # the cascade stays allowed. OHLCV-only so it backtests — default OFF
    # pending the pre-registered frozen-benchmark A/B.
    cascade_veto_enabled: bool = _env_bool("CASCADE_VETO_ENABLED", False)
    cascade_range_atr_mult: float = _env_float_bounded("CASCADE_RANGE_ATR_MULT", 2.5, 1.5, 6.0)
    cascade_vol_mult: float = _env_float_bounded("CASCADE_VOL_MULT", 3.0, 1.5, 10.0)
    cascade_recent_bars: int = int(_env_float_bounded("CASCADE_RECENT_BARS", 3, 1, 12))
    # All-timeframes candles. Default off (signal-side review 2026-10-24).
    # Set true to run the candlestick detector on every fetched timeframe
    # (15m/1h/4h/1d — already in memory, zero extra API calls) and add one
    # bounded cross-degree agreement vote. The map also feeds the entry
    # veto when that veto is itself on. Map: indicators["candle_mtf"].
    candle_mtf_enabled: bool = _env_bool("CANDLE_MTF_ENABLED", False)
    # Voter dilution fix (default ON; audit fix #16). The five always-vote
    # voters (rsi/macd/bb/adx/volume_spike) appended a 0-vote even when their
    # input was missing or neutral-by-default, inflating the denominator and
    # compressing every real signal toward 0.5; sentiment did the same when the
    # engine was present but had no data. When ON, a voter with no data is
    # SKIPPED (weight not appended) rather than voting 0.
    voter_skip_missing_enabled: bool = _env_bool("VOTER_SKIP_MISSING_ENABLED", True)


@dataclass(frozen=True)
class LearningConfig:
    """Closed-loop learning adjustments.

    The orchestrator already LOGS every decision + outcome; this controls whether
    that accumulated experience is read back to nudge new-trade confidence.

    ADAPTIVE_CONFIDENCE_ENABLED DEFAULTS **ON**. This docstring said "Default
    OFF: it changes live entry behavior, so it is opt-in" until 2026-08-25, and
    the code beneath it has read `True` for as long as anyone can trace. The
    sentence was the more dangerous half of the pair: an operator reading it
    would believe the nudge was inert until they switched it on, while it was
    adjusting live entry confidence on every trade. A number in prose is the
    part that rots first, and this one rotted on the flag that moves money.

    What makes that survivable rather than alarming is the nudge's own shape,
    which the old sentence described accurately: small, capped, asymmetric
    (penalize historically-losing setups more than it rewards winners),
    additive only, and never able to override the 23 risk checks. It also does
    nothing at all below ADAPTIVE_CONFIDENCE_MIN_SAMPLES similar closed setups,
    so on thin history it is identity.

    Set ADAPTIVE_CONFIDENCE_ENABLED=false to turn it off.
    """
    adaptive_confidence_enabled: bool = _env_bool("ADAPTIVE_CONFIDENCE_ENABLED", True)
    # Feed PAPER/sim closes into the learning loop's write side.
    # Default off (signal-side review 2026-10-24). Paper fills are
    # ticker-priced with no slippage, and a learner trained on them learns
    # fills live cannot get. Set true to record each paper close tagged
    # source="paper_outcome" (live stays "live_outcome"). While off,
    # record_closed_outcome fires only on live closes. The separate gate
    # LEARN_CALIBRATION_FROM_PAPER, immediately below, is what lets those
    # paper rows train the calibration curve.
    learn_from_paper_closes_enabled: bool = _env_bool("LEARN_FROM_PAPER_CLOSES", False)
    # Also log a DECISION row for per-user paper (practice) fills, so the
    # confidence-calibration and voter-weight learners — which JOIN a decision row
    # to the outcome by paper_trade_id — can train on paper history too (without
    # it, paper trades have only an outcome row and contribute nothing to those
    # two learners). Default OFF: those learners apply to LIVE confidence and the
    # admin auto-trade gate, so paper-derived calibration influencing live is an
    # explicit operator opt-in. The paper outcome write itself stays governed by
    # LEARN_FROM_PAPER_CLOSES above.
    learn_calibration_from_paper_enabled: bool = _env_bool(
        "LEARN_CALIBRATION_FROM_PAPER", False)
    # Require at least this many similar (same symbol+direction+regime) closed
    # setups before any adjustment — avoids reacting to noise.
    adaptive_confidence_min_samples: int = int(
        _env_float_bounded("ADAPTIVE_CONFIDENCE_MIN_SAMPLES", 5, 1, 1000))
    # Max downward nudge for a historically-losing setup (penalty).
    adaptive_confidence_max_penalty: float = _env_float_bounded(
        "ADAPTIVE_CONFIDENCE_MAX_PENALTY", 0.05, 0.0, 0.5)
    # Max upward nudge for a historically-winning setup (smaller — risk-first
    # asymmetry: we trust losses to teach more than wins).
    adaptive_confidence_max_boost: float = _env_float_bounded(
        "ADAPTIVE_CONFIDENCE_MAX_BOOST", 0.02, 0.0, 0.5)


@dataclass(frozen=True)
class PartialTPConfig:
    """Partial take-profit ladder configuration."""
    enabled: bool = _env_bool("PARTIAL_TP_ENABLED", True)
    # TP1: close 50% at 1.5R, move SL to breakeven
    tp1_r_multiple: float = _env_float("PARTIAL_TP1_R", 1.5)
    tp1_close_pct: float = _env_float("PARTIAL_TP1_CLOSE_PCT", 50.0)
    # TP2: close 30% at 2.5R, tighten trail
    tp2_r_multiple: float = _env_float("PARTIAL_TP2_R", 2.5)
    tp2_close_pct: float = _env_float("PARTIAL_TP2_CLOSE_PCT", 30.0)
    # Runner: remaining 20% rides with aggressive trailing stop
    runner_trail_atr_mult: float = _env_float("PARTIAL_RUNNER_TRAIL_ATR", 0.8)
    # THE VENUE'S TAKE-PROFIT IS A BACKSTOP BEYOND THE LADDER (operator
    # decision 2026-10-11, "make live match the cards"). The exchange TP used
    # to sit at the idea's target, 1.25-1.67R, so it closed the whole
    # position before TP1 at 1.5R and the ladder every card is measured with
    # never ran live. It is placed this many R from entry (or at the idea's
    # target, if that is farther), where it closes the runner only if the bot
    # is not there to; at or under TP2's multiple it is not armed at all. The
    # frozen runs' runners closed under 3R.
    venue_backstop_r: float = _env_float("PARTIAL_TP_BACKSTOP_R", 4.0)


@dataclass(frozen=True)
class AdaptiveConfig:
    """Adaptive threshold and smart scan settings."""
    # Adaptive confidence threshold: moves the auto-confirm bar on the recent
    # win rate (default ON). Paper: the paper book's, both directions. Live:
    # the live record's, and UPWARD only (a losing streak raises the bar, a
    # winning one never lowers it); see
    # RuneClawEngine._adapt_auto_confirm_threshold.
    adaptive_threshold_enabled: bool = _env_bool("ADAPTIVE_THRESHOLD_ENABLED", True)
    adaptive_threshold_lookback: int = int(_env_float("ADAPTIVE_THRESHOLD_LOOKBACK", 10))
    adaptive_threshold_high_wr: float = _env_float("ADAPTIVE_THRESHOLD_HIGH_WR", 0.70)
    adaptive_threshold_low_wr: float = _env_float("ADAPTIVE_THRESHOLD_LOW_WR", 0.40)
    adaptive_threshold_min: float = _env_float("ADAPTIVE_THRESHOLD_MIN", 0.60)
    adaptive_threshold_max: float = _env_float("ADAPTIVE_THRESHOLD_MAX", 0.90)
    # Smart scan scheduling: scan interval adjustment
    smart_scan_enabled: bool = _env_bool("SMART_SCAN_ENABLED", True)
    smart_scan_min_interval: int = int(_env_float("SMART_SCAN_MIN_INTERVAL", 60))   # seconds
    smart_scan_max_interval: int = int(_env_float("SMART_SCAN_MAX_INTERVAL", 600))  # seconds
    smart_scan_vol_threshold: float = _env_float("SMART_SCAN_VOL_THRESHOLD", 2.0)   # ATR multiplier for urgency


@dataclass(frozen=True)
class ExecutionConfig:
    """Execution quality and order management settings."""
    # Entry-timing engine (degree-nested confirmation, default OFF pending
    # the frozen-benchmark A/B). A qualified idea ARMS instead of executing;
    # it fires only when the sub-degree confirms the turn (confirmed ZigZag
    # pullback pivot + trigger candle), disarms silently when its own stop
    # level is touched first (a trade that never happened instead of a
    # stop-out that did) or when the window expires. Attacks the measured
    # bleed: live SL bucket -$264 vs TP +$167 = entries fire early.
    entry_timing_enabled: bool = _env_bool("ENTRY_TIMING_ENABLED", False)
    # Fable-5 round 4 — regime-conditional entry timing. PR #359's A/B split
    # cleanly by regime (timing helped losing/choppy cells, hurt trending
    # ones), so instead of the all-or-nothing global flag above, list the
    # regimes where the confirmation gate should be ACTIVE (csv, matched
    # against the analyzer's per-symbol regime). Empty = never (unless the
    # global flag is on). The frozen-benchmark A/B (docs/ENTRY_TIMING_AB.md)
    # confirmed TREND_DOWN as the one regime the gate reliably helps, in-sample
    # AND out-of-sample, so it is now the default — the confirmation gate is
    # ACTIVE for autonomous (auto-confirm) entries in TREND_DOWN. It fails open
    # (any missing data / error → the entry proceeds) and applies only to the
    # auto path — a human who confirms is never gated. Instant kill: set
    # ENTRY_TIMING_REGIMES="" to disable. Other regimes stay ungated.
    entry_timing_regimes: str = _env("ENTRY_TIMING_REGIMES", "TREND_DOWN")
    entry_timing_max_wait_sec: float = _env_float_bounded(
        "ENTRY_TIMING_MAX_WAIT_SEC", 14400.0, 60.0, 172800.0)  # default 4h
    # Slippage guard
    slippage_guard_enabled: bool = _env_bool("SLIPPAGE_GUARD_ENABLED", True)
    max_slippage_edge_ratio: float = _env_float("MAX_SLIPPAGE_EDGE_RATIO", 0.30)
    # Leverage overshoot guard — the slippage guard's sibling, and for the same
    # reason: the risk engine approved a trade at a target leverage, and a fill
    # at a far higher one is not that trade. Fires ONLY on a confirmed venue
    # read-back (live_executor's post-fill path), never on "could not verify",
    # which is governed separately by LEVERAGE_FAIL_OPEN/_CLOSED and was
    # deliberately left fail-open on 2026-07-21.
    #
    # 1.5 is the default because the number that matters is the corridor between
    # the stop and liquidation. At Nx, liquidation is roughly 100/N percent
    # adverse; a typical stop here sits around 3%. A 5x target filling at 6x
    # (ratio 1.2) still leaves ~16.7% of room and is ordinary venue rounding.
    # The live 2026-08-17 incident was 5x filling at 20x — ratio 4.0, and a
    # corridor of under 2 points between the stop and liquidation.
    # Set to 100 to disable (the guard then cannot trip); the floor of 1.0 means
    # "close on ANY overshoot", which is legal but will fight venue rounding.
    leverage_overshoot_max_ratio: float = _env_float_bounded(
        "LEVERAGE_OVERSHOOT_MAX_RATIO", 1.5, 1.0, 100.0)
    # Pre-submit leverage clamp. Before an order is sized and the venue is
    # set, the leverage is lowered to what the venue will accept for the
    # symbol: min(requested, the symbol's maximum from the venue's contract
    # metadata, the MAX_LEVERAGE ceiling). A set call above the symbol's
    # maximum is refused, which leaves the symbol at whatever leverage it
    # held before and the order's margin computed for a leverage the venue
    # never applied. Reduce-only: it never raises a leverage, so a user's
    # preference, the quality ladder and the margin-risk cap all still bind.
    # With the symbol's maximum unread the order goes out as requested, as
    # it did before this existed. Off restores that for every order. The
    # post-fill overshoot guard above is untouched either way.
    leverage_presubmit_clamp_enabled: bool = _env_switch(
        "LEVERAGE_PRESUBMIT_CLAMP_ENABLED", True)
    # The venue lookup that prices a close (position history, fills, closed
    # orders) is asked a bounded number of times, each under a time limit,
    # before a close falls back to a ticker estimate. The defaults are the
    # sweep's old 3 attempts 2 seconds apart; the time limit is new (each
    # attempt used to wait as long as the venue client did).
    close_fill_lookup_attempts: int = int(_env_float_bounded(
        "CLOSE_FILL_LOOKUP_ATTEMPTS", 3, 1, 10))
    close_fill_lookup_timeout_sec: float = _env_float_bounded(
        "CLOSE_FILL_LOOKUP_TIMEOUT_SEC", 20.0, 1.0, 120.0)
    close_fill_lookup_retry_delay_sec: float = _env_float_bounded(
        "CLOSE_FILL_LOOKUP_RETRY_DELAY_SEC", 2.0, 0.0, 30.0)
    # Slippage alert: the proactive monitor warns (live only) when a symbol's
    # mean absolute slippage exceeds this %, once it has at least N recorded
    # fills. Surfaces execution-quality drift before it quietly drains equity.
    slippage_alert_mean_pct: float = _env_float_bounded("SLIPPAGE_ALERT_MEAN_PCT", 0.20, 0.0, 100.0)
    slippage_alert_min_trades: int = int(_env_float_bounded("SLIPPAGE_ALERT_MIN_TRADES", 10, 1, 100000))
    # Live position caps (hard safety limits enforced by the live executor's
    # preflight). Defaults are the conservative micro-test values ($100 margin /
    # trade, $500 total, 5 positions); raise them via env for real-size live
    # trading. These are MARGIN figures — exchange notional is margin × leverage.
    max_live_position_usd: float = _env_float_bounded("MICRO_MAX_POSITION_USD", 100.0, 1.0, 10_000_000.0)
    # ── High-conviction fixed sizing (operator directive, 2026-07-29) ──
    #
    # Normal sizing is fixed-fractional: risk_budget / stop_distance_pct, so a
    # tight stop buys a bigger position. This overrides that for ideas at or
    # above a confidence floor, giving them a FLAT margin instead.
    #
    # It sets a TARGET, never a floor. Every existing reducer still applies
    # afterwards — stock-session multiplier, exchange free-balance clamp,
    # per-user margin ceiling, MICRO_MAX_POSITION_USD, total-exposure and
    # open-position caps, and the drawdown breaker. Nothing here can raise a
    # position past a limit that already bound it.
    #
    # Notional is margin x leverage, and leverage is NOT set here: it stays
    # with _compute_target_leverage (DEFAULT_LEVERAGE, the /leverage runtime
    # override, and volatility de-leveraging, which only ever reduces). One
    # source of truth for leverage; this decides margin only.
    high_conviction_enabled: bool = _env_bool("HIGH_CONVICTION_ENABLED", False)
    high_conviction_min_confidence: float = _env_float_bounded(
        "HIGH_CONVICTION_MIN_CONFIDENCE", 0.70, 0.0, 1.0)
    high_conviction_margin_usd: float = _env_float_bounded(
        "HIGH_CONVICTION_MARGIN_USD", 100.0, 1.0, 10_000_000.0)
    max_live_total_exposure_usd: float = _env_float_bounded("MICRO_MAX_TOTAL_EXPOSURE", 500.0, 1.0, 100_000_000.0)
    max_live_open_positions: int = int(_env_float_bounded("MICRO_MAX_OPEN_POSITIONS", 5, 1, 1000))
    # ── The live size of the scan's orders (owner decision, 2026-11-20) ──
    #
    # The hourly scan's live record measured a negative edge: 249 strategy
    # exits, mean result per trade below zero with its 95% interval below
    # zero (README, read 2026-10-17). The owner's call is to keep it placing
    # orders, for the fills, fees and close prices the cost model needs, at
    # the smallest size a venue takes.
    #
    # "venue_min" (the default): a live mainnet order the scan produced is
    # placed at that market's own minimum order, read from the venue when the
    # order is built. It only ever SHRINKS an order. One already at or under
    # the minimum is left to the round-up gate as before, every cap still
    # applies, and a market whose minimum cannot be read is refused rather
    # than placed at the risk-sized amount.
    # "risk_sized": the size the risk gate chose, as before this setting.
    #
    # Not shrunk under either value: an order a person typed (source
    # "manual", whose size they gave), anything on a venue testnet, and every
    # paper fill, which never reaches the live executor. It arms and disarms
    # nothing: whether a live order is placed at all is decided elsewhere.
    live_scan_size: str = _env_choice(
        "LIVE_SCAN_SIZE", "venue_min", ("venue_min", "risk_sized"),
        consequence="would place the scan's live orders at the risk-sized amount "
                    "instead of the venue's minimum")
    # ── Balance-relative live bounds (opt-in, default OFF) ──
    #
    # The three caps above are flat absolute dollars read once at import, so
    # they say the same thing to a $200 account and a $20,000 one. Sizing is
    # already balance-relative (sizing_equity x max_position_pct, then
    # fixed-fractional by stop distance); it is the CEILING that knows nothing
    # about the account. When this is on, bot.core.size_bounds derives the
    # per-trade and total margin bounds from the AVAILABLE balance the venue
    # reported.
    #
    # ARMING THE FLAG ALONE CANNOT RAISE ANY POSITION. The two ceilings below
    # default to the flat caps, so with the flag on and nothing else changed a
    # balance can only TIGHTEN a bound — a small account is held to what it can
    # carry and a large one is still held at the operator's figure. Growth
    # needs SIZE_BOUNDS_MAX_POSITION_USD / SIZE_BOUNDS_MAX_TOTAL_USD, a second
    # number the operator types deliberately.
    #
    # With the flag OFF the executor still records what these bounds WOULD
    # have done to every live order (bot/core/bounds_shadow.py), and
    # /shadow bounds renders it -- the flag is armed on evidence, not on the
    # flat figures' silence.
    #
    # An unread balance keeps the flat bounds and says so: it is never the
    # reason a bound moves in either direction. A READ 0.00 is a measurement
    # (fully-deployed capital, an empty wallet) and yields a bound of $0.00,
    # which refuses the next order by name.
    balance_relative_bounds_enabled: bool = _env_bool("SIZE_BOUNDS_ENABLED", False)
    balance_bounds_per_trade_pct: float = _env_float_bounded(
        "SIZE_BOUNDS_PER_TRADE_PCT", 10.0, 0.01, 100.0)
    balance_bounds_total_pct: float = _env_float_bounded(
        "SIZE_BOUNDS_TOTAL_PCT", 50.0, 0.01, 100.0)
    # The capital buffer, as a share of the ACCOUNT. MIN_RESERVE_PCT was
    # applied to MICRO_MAX_TOTAL_EXPOSURE — twenty percent of a constant — so
    # the "remaining capital" it warned about had no relationship to the money
    # in the account.
    balance_bounds_reserve_pct: float = _env_float_bounded(
        "SIZE_BOUNDS_RESERVE_PCT", 20.0, 0.0, 100.0)
    # The growth half. Default to the flat caps: see above.
    balance_bounds_max_position_usd: float = _env_float_bounded(
        "SIZE_BOUNDS_MAX_POSITION_USD",
        _env_float_bounded("MICRO_MAX_POSITION_USD", 100.0, 1.0, 10_000_000.0),
        1.0, 10_000_000.0)
    balance_bounds_max_total_usd: float = _env_float_bounded(
        "SIZE_BOUNDS_MAX_TOTAL_USD",
        _env_float_bounded("MICRO_MAX_TOTAL_EXPOSURE", 500.0, 1.0, 100_000_000.0),
        1.0, 100_000_000.0)
    # WebSocket price staleness guard. The live SL/TP monitoring loop prefers
    # sub-second WS prices over REST, but is_connected() reflects socket state,
    # not data freshness — a silently-stalled-but-connected feed would serve a
    # stale 'last' price to stop logic. When >0, WS ticks older than this many
    # seconds are excluded from the monitoring price set, so the loop falls back
    # to REST (and the exchange-side stop remains the ultimate backstop). 0
    # disables the guard (use every WS tick regardless of age).
    ws_max_tick_age_sec: float = _env_float_bounded("WS_MAX_TICK_AGE_SEC", 15.0, 0.0, 3600.0)
    # WS idle-stall watchdog (opt-in, default 0 = OFF; deep-audit medium). The
    # read loop blocks on `async for raw in ws`, and ping/pong keepalive only
    # detects a truly dead socket — a feed that stays pong-alive but stops
    # pushing ticker data (server-side subscription drop, half-open stall) would
    # freeze prices indefinitely with no reconnect. When >0, a watchdog forces a
    # reconnect + resubscribe (and alerts) if no WS message has arrived for this
    # many seconds while connected. 0 disables → read loop byte-identical. Set
    # comfortably above the quietest symbol's natural tick gap to avoid spurious
    # reconnects (e.g. 60–120s). RECOMMENDED ON for live money.
    ws_idle_timeout_sec: float = _env_float_bounded("WS_IDLE_TIMEOUT_SEC", 90.0, 0.0, 3600.0)
    # WS trade-tape CVD (default ON): subscribe the public trade channel and
    # maintain true aggressor-side cumulative volume delta per symbol —
    # deduped by trade id, gap-free — replacing the overlapping 200-trade
    # REST-window approximation whenever fresh tape data exists. Fail-open:
    # no fresh tape -> the REST approximation is used exactly as before.
    ws_cvd_enabled: bool = _env_bool("WS_CVD_ENABLED", True)
    # REST ticker staleness guard for the live SL/TP monitor (check_positions).
    # The WS guard above only covers the WS price path; the executor's local
    # SL/TP loop reads `last` from REST fetch_ticker, where a frozen/old value
    # (illiquidity, partial outage) could drive a false trailing tighten, a
    # premature local stop-out, or a missed breach. When a ticker's timestamp is
    # older than this many seconds, local monitoring is skipped for that symbol
    # that cycle and the exchange-side stop remains the protection. A missing
    # timestamp is NOT treated as stale (can't verify → don't disable). 0 disables.
    live_ticker_max_age_sec: float = _env_float_bounded("LIVE_TICKER_MAX_AGE_SEC", 120.0, 0.0, 3600.0)
    # Verify classic (two-order) SL/TP legs against the exchange on restart
    # (deep-audit medium; default ON). verify_and_fix_sltp re-places
    # protection when the stored SL/TP IDs are both empty or identical (v3
    # combined order), but when they are DISTINCT and present (two separate
    # classic orders) it trusts them blindly — so a leg lost while the bot was
    # offline (filled / cancelled on-venue) leaves the position half-protected
    # and is never re-placed. When ON, each distinct classic leg is checked
    # against the exchange's live orders; if one is gone, the SL/TP pair is
    # re-placed (placement cancels survivors first, so no duplicates). Default
    # ON — recommended for live money; disable to trust restored state blindly.
    verify_classic_sltp_on_restart: bool = _env_bool("VERIFY_CLASSIC_SLTP_ON_RESTART", True)
    # Order splitting
    order_split_enabled: bool = _env_bool("ORDER_SPLIT_ENABLED", True)
    order_split_threshold_usd: float = _env_float("ORDER_SPLIT_THRESHOLD_USD", 500.0)
    order_split_tranches: int = int(_env_float("ORDER_SPLIT_TRANCHES", 3))
    order_split_delay_sec: float = _env_float("ORDER_SPLIT_DELAY_SEC", 30.0)
    # OCO bracket orders
    oco_enabled: bool = _env_bool("OCO_BRACKET_ENABLED", True)
    # Graceful degradation
    ws_disconnect_pause_sec: float = _env_float("WS_DISCONNECT_PAUSE_SEC", 60.0)
    api_degrade_reduce_only: bool = _env_bool("API_DEGRADE_REDUCE_ONLY", True)
    # Unprotected-position grace guard.
    # A just-opened position whose exchange stop has not yet been placed is
    # only monitored on the next scan tick (~10-60s away) — a real blind window
    # on a leveraged perp. When True, the monitor runs a tight, BOUNDED inline
    # sub-loop the moment it sees such a position: each iteration re-attempts the
    # exchange stop and, if price has already breached the local stop, closes the
    # position — instead of waiting for the next tick. Purely protective (it
    # never opens or rejects a trade), so it defaults ON.
    unprotected_guard_enabled: bool = _env_bool("UNPROTECTED_GUARD_ENABLED", True)
    # Max sub-loop iterations (bounds worst-case time it can delay the rest of
    # the monitor: max_iterations * interval). Clamped to keep it from wedging.
    unprotected_guard_max_iterations: int = int(
        _env_float_bounded("UNPROTECTED_GUARD_MAX_ITER", 8, 1, 60))
    # Seconds between sub-loop iterations.
    unprotected_guard_interval_s: float = _env_float_bounded(
        "UNPROTECTED_GUARD_INTERVAL_S", 1.0, 0.1, 10.0)
    # Persistently-unprotected position escalation.
    # An adopted/emergency position whose exchange stop still cannot be placed
    # is retried every scan tick and price-monitored locally, but the operator
    # was only alerted ONCE (at adoption). When True, re-alert on the throttle
    # below until the stop lands, and clear the stale "unprotected" marker the
    # moment it does. This only ALERTS — it never force-closes an adopted
    # position (which may be pre-existing / intentional); the local static SL
    # check remains the close-on-breach backstop.
    unprotected_escalation_enabled: bool = _env_bool("UNPROTECTED_ESCALATION_ENABLED", True)
    # The duplicate merge asks the venue before dropping a second OPEN record
    # of one side: when the venue holds both records' quantity, the second is
    # folded into the first and its stop re-placed for the whole, rather than
    # dropped and left on the venue untracked
    # (`LiveExecutor.dedupe_duplicate_positions`). Off restores the plain drop.
    duplicate_fold_enabled: bool = _env_switch("DUPLICATE_FOLD_ENABLED", True)
    # Minimum seconds between repeat operator alerts for the same still-
    # unprotected position (throttle so it never spams).
    unprotected_alert_interval_s: float = _env_float_bounded(
        "UNPROTECTED_ALERT_INTERVAL_S", 300.0, 10.0, 86400.0)
    # Proactive-monitor unprotected-position alert: grace seconds before an open
    # live position with NO exchange stop is treated as a self-heal FAILURE and
    # alerted (must exceed the ~90s placement grace so a normal just-opened
    # position isn't flagged while its stop is still being placed).
    unprotected_alert_grace_seconds: float = _env_float_bounded(
        "UNPROTECTED_ALERT_GRACE_SECONDS", 120.0, 90.0, 3600.0)


@dataclass(frozen=True)
class ConfluenceConfig:
    """Confluence-scoring controls."""
    # De-correlate the co-firing mean-reversion OSCILLATOR family — RSI,
    # Bollinger %B, Stochastic and Fibonacci all measure "price is low/high in
    # its recent range", so on an oversold bar they all vote bullish together
    # and inflate the confluence score with what is really ONE piece of
    # information. When enabled, their COMBINED weight is scaled down to
    # mr_oscillator_weight_cap so the family counts as ~one strong voter rather
    # than four independent confirmations.
    #
    # Default ON (audit fix #12) — validated on the flag_compare backtest
    # harness; disable to restore uncapped co-firing.
    family_cap_enabled: bool = _env_bool("CONFLUENCE_FAMILY_CAP_ENABLED", True)
    # Max COMBINED weight the mean-reversion oscillator family may contribute.
    # The default (2.0) is ~the single largest member (RSI at 1.5) plus a little,
    # vs. an uncapped ~4.2 when all four co-fire.
    mr_oscillator_weight_cap: float = _env_float_bounded(
        "CONFLUENCE_MR_OSC_WEIGHT_CAP", 2.0, 0.1, 100.0)
    # PATTERN family cap (audit fix #12 extension). Candlesticks, geometric
    # chart patterns, reversal bars, Wyckoff, harmonics and the four Elliott
    # voters can co-fire up to ~7 weight on one structure read; cap their
    # combined actively-voting weight the same way. Applies only when
    # family_cap_enabled is on.
    pattern_weight_cap: float = _env_float_bounded(
        "CONFLUENCE_PATTERN_WEIGHT_CAP", 2.5, 0.1, 100.0)
    # MEASURED voter de-correlation (bot/core/voter_correlation.py). The family
    # caps above are hand-written lists; this one reads the recent per-voter
    # vote history and scales back the LATER of any two actively-voting voters
    # whose votes have a pairwise Pearson |rho| above this threshold and agree
    # again on this bar (RSI/OBV, MACD/VWAP ...). Reduce-only; a pair whose
    # correlation cannot be measured (short, constant or missing history) is
    # never penalised. Applies only when family_cap_enabled is on.
    #
    # This is a VOTER-level setting, deliberately separate from the risk
    # engine's MAX_CORRELATION (0.85, a cross-position gate): changing one
    # must not move the other.
    voter_max_correlation: float = _env_float_bounded(
        "CONFLUENCE_VOTER_MAX_CORRELATION", 0.70, 0.05, 0.99)
    # The de-correlation pass itself is OFF until it has been backtested: the
    # 0.70 threshold and the weight floor are not measured, and the pass
    # changes the committed scorecards. It needs family_cap_enabled as well.
    voter_decorrelation_enabled: bool = _env_bool(
        "CONFLUENCE_VOTER_DECORRELATION_ENABLED", False)


@dataclass(frozen=True)
class CacheConfig:
    """LLM semantic cache settings."""
    ttl_seconds: float = _env_float("CACHE_TTL_SECONDS", 300.0)
    max_size: int = int(_env_float("CACHE_MAX_SIZE", 200))


@dataclass(frozen=True)
class TrailingStopConfig:
    """Trailing stop configuration for live positions.

    The default rule (multistage) activates at 1R and trails behind the best
    favorable price at the stage table's distance, TRAIL_STAGE{1,2,3}_ATR_MULT
    in bot/utils/trailing.py; TRAILING_RULE=playbook trails behind the mark.
    """
    enabled: bool = _env_bool("TRAILING_STOP_ENABLED", True)
    # Minimum price move (%) before updating exchange SL order.
    # Avoids spamming the exchange with tiny SL adjustments.
    min_sl_update_pct: float = _env_float("TRAILING_MIN_SL_UPDATE_PCT", 0.3)
    # Trail rule (LIVE stop management):
    #   "multistage" (default) — 1R-activation 4-stage trail behind best price.
    #   "playbook"             — trail the SL playbook_atr_mult·ATR behind the
    #                            MARK, tighten-only, NO 1R activation gate (matches
    #                            the external Playbook geometry). This FIRES EARLIER
    #                            and tightens sooner, so it changes realized P&L —
    #                            validate before enabling. Default keeps the proven
    #                            multistage behaviour unchanged.
    trail_rule: str = _env("TRAILING_RULE", "multistage")
    playbook_atr_mult: float = _env_float("TRAILING_PLAYBOOK_ATR_MULT", 2.0)
    # Structure trailing (default OFF): once trailing is active (>=1R), the
    # stop also ratchets to just beyond the most recent CONFIRMED swing
    # (3-bar fractal, excluding unconfirmed recent bars) — tighten-only, on
    # top of whichever ATR rule is active. Applied identically in the
    # backtest (bar window per position) and live (closed 1h candles,
    # cached, fail-open).
    # MEASURED default OFF. History: the original measurement (pre-ladder
    # replay) showed the fractal ratchet cutting winners short (~1.3pp).
    # RE-MEASURED 2026-07-13 under the corrected parity replay (ladder +
    # trailing composed like live): the ratchet is INERT — identical results
    # in all 9 cells across v1/v2 alts+majors — because the multistage
    # trail's stage floors (breakeven at 1R, lock at 2R) are almost always
    # tighter than a 3-bar swing low. OFF stays the default: it does
    # nothing under current settings and only re-binds if the ATR trail is
    # loosened. Env-flippable either way.
    structure_trail_enabled: bool = _env_bool("STRUCTURE_TRAIL_ENABLED", False)
    structure_trail_buffer_atr: float = _env_float("STRUCTURE_TRAIL_BUFFER_ATR", 0.25)
    # Wave-anchored trailing — the structure-trail retune the measured-OFF
    # note above invited. Same tighten-only ratchet, but pivots come from the
    # ATR-normalized ZigZag (the Elliott pivot engine): a pivot registers only
    # after a >= zigzag_atr_mult*ATR reversal, so the stop trails genuine wave
    # lows/highs, not the 3-bar wiggles that cut winners short. Live trails
    # the SUB-DEGREE of the entry (swing/4h entry -> 1h sub-wave pivots);
    # the backtest applies the same pivot engine on the run timeframe.
    # Takes precedence over structure_trail when both are on. Buffer reuses
    # structure_trail_buffer_atr. MEASURED (2026-07-13, v1+v2 frozen
    # benchmarks, ladder on AND off): zero delta vs baseline in every cell —
    # the multistage ATR trail + stage floors are almost always tighter than
    # a confirmed ZigZag pivot, so the wave anchor rarely binds. Default ON:
    # provably non-harmful, tighten-only behind CONFIRMED structure, and it
    # becomes the binding stop exactly when the ATR trail is loosened
    # (TRAIL_STAGE*_ATR_MULT up) or in early stage-1 trailing on choppy
    # trends. Note: the same A/B found the backtest LADDER path skips all
    # trailing (parity gap) — see PR #356.
    wave_trail_enabled: bool = _env_bool("WAVE_TRAIL_ENABLED", True)
    wave_trail_zigzag_atr_mult: float = _env_float("WAVE_TRAIL_ZIGZAG_ATR_MULT", 1.5)


@dataclass(frozen=True)
class LimitOrderConfig:
    """Limit order support configuration."""
    enabled: bool = _env_bool("LIMIT_ORDERS_ENABLED", True)
    # Default order type: "market" or "limit"
    default_order_type: str = _env("DEFAULT_ORDER_TYPE", "limit")
    # Max seconds to wait for a limit order fill before cancelling
    expire_seconds: int = int(_env_float("LIMIT_ORDER_EXPIRE_SEC", 14400))  # 4 hours
    # A HAND-TYPED ticket rests on its own clock. The expiry above and the
    # drift cancel below are the engine's freshness rules for its OWN ideas
    # (an analysis goes stale; a level the market ran away from is not the
    # setup it was). A person's limit is theirs: the drift rule never cancels
    # it -- a limit under the market IS waiting for the pullback -- and this
    # is the backstop that stops a forgotten ticket holding cap room and a
    # stale stop for ever. Past it the ticket is cancelled and the person told
    # which clock ran out. Decided 2026-09-28 (delegated).
    manual_expire_seconds: int = int(_env_float("MANUAL_LIMIT_EXPIRE_SEC", 86400))  # 24 hours
    # Check interval for pending limit orders (seconds)
    check_interval_seconds: int = int(_env_float("LIMIT_CHECK_INTERVAL_SEC", 30))
    # Use POST_ONLY time-in-force to guarantee maker-only (rejects if would fill)
    post_only: bool = _env_bool("LIMIT_POST_ONLY", True)
    # Cancel pending limit if price drifts more than this % away from limit price
    price_drift_cancel_pct: float = _env_float("LIMIT_DRIFT_CANCEL_PCT", 2.0)
    # Market order fallback: if price drifts AND momentum is strong,
    # convert to market order instead of just cancelling the limit.
    drift_market_fallback: bool = _env_bool("LIMIT_DRIFT_MARKET_FALLBACK", True)
    # Minimum ADX to consider momentum "strong enough" for market fallback
    drift_market_min_adx: float = _env_float("LIMIT_DRIFT_MARKET_MIN_ADX", 20.0)
    # Model/route take-profits as MAKER (post-only limit) instead of taker market.
    # Default OFF. In the backtest this charges the TP-exit leg at maker_fee_pct
    # instead of commission_pct (quantifies the fee saving); the live executor
    # wiring (resting reduce-only limit TPs) is a separate, carefully-scoped change
    # — this flag alone does NOT alter live order placement. Entry legs and non-TP
    # exits (SL/trailing/time) are unchanged. Byte-identical to today when OFF.
    maker_take_profit_enabled: bool = _env_bool("MAKER_TAKE_PROFIT_ENABLED", False)


@dataclass(frozen=True)
class ScanSetupConfig:
    """The /fullscan and Deep Scan setup rules: levels, filters, expiry, gate weights.

    PAPER SCANNER ONLY. These shape the card a scan prints (its entry, stop
    and targets), which setups get a card, when a scanner limit stops resting
    on the PAPER book and in the shadow ledger, and how the risk gate weighs a
    scanner idea on a PAPER evaluation. Nothing here is read by the live
    executor, by a live evaluation (`live_mode=True`) or by the admin v2.1
    path. The reasons for each default are in
    `docs/lessons/ENGINEERING_LOG.md` (the 19 Dec 2026 replay chapter).
    """
    # ── Levels (bot/core/scan_levels.py: the one reading both cards use) ──
    # The pullback the limit rests at, in 4h ATRs away from the price. Was a
    # literal 0.3 written twice. The replay ranked 0.15 > 0.25 > 0.30 on fill
    # rate, win rate and average R.
    entry_offset_atr: float = _env_float_bounded("SCAN_ENTRY_OFFSET_ATR", 0.15, 0.0, 1.0)
    # The stop is the TIGHTER of two readings: the swing extreme of the last
    # N closed 4h bars with an ATR buffer beyond it, and a hard cap of
    # min(cap_atr x ATR, cap_pct % of the entry). At 10x a 2% stop is -20% ROE.
    sl_swing_bars: int = int(_env_float_bounded("SCAN_SL_SWING_BARS", 10, 3, 60))
    sl_swing_buffer_atr: float = _env_float_bounded("SCAN_SL_SWING_BUFFER_ATR", 0.25, 0.0, 2.0)
    sl_cap_atr: float = _env_float_bounded("SCAN_SL_CAP_ATR", 3.0, 0.5, 10.0)
    sl_cap_pct: float = _env_float_bounded("SCAN_SL_CAP_PCT", 2.0, 0.1, 10.0)
    # A swing level closer to the entry than this is not a stop, it is noise
    # inside one bar; the cap is used instead.
    sl_min_atr: float = _env_float_bounded("SCAN_SL_MIN_ATR", 0.5, 0.05, 3.0)
    # The first target is structure (the opposite swing extreme of the last
    # N closed bars) when that is at least tp_min_r risks away; otherwise it
    # is tp1_r risks. The second target is tp2_r risks, and always beyond the
    # first.
    tp_structure_bars: int = int(_env_float_bounded("SCAN_TP_STRUCTURE_BARS", 20, 3, 100))
    tp_min_r: float = _env_float_bounded("SCAN_TP_MIN_R", 1.5, 0.5, 10.0)
    tp1_r: float = _env_float_bounded("SCAN_TP1_R", 2.0, 0.5, 10.0)
    tp2_r: float = _env_float_bounded("SCAN_TP2_R", 3.0, 0.5, 20.0)

    # ── Which rows are setups ──
    # The scanner's own score a row needs for a card. Was 0.40. The allowed
    # range is 0.55 to 0.60 and a value outside it is clamped.
    setup_score_floor: float = _env_float_bounded("SCAN_SETUP_SCORE_FLOOR", 0.55, 0.55, 0.60)
    # No LONG above this 4h RSI and no SHORT below the other.
    rsi_long_max: float = _env_float_bounded("SCAN_RSI_LONG_MAX", 70.0, 50.0, 100.0)
    rsi_short_min: float = _env_float_bounded("SCAN_RSI_SHORT_MIN", 30.0, 0.0, 50.0)
    # Optional: a LONG needs the price above the 4h SMA50 with the SMA20 at
    # or above it, a SHORT the mirror. Off by default. A row whose SMA50 was
    # not read is counted apart and is not dropped by this.
    trend_align_enabled: bool = _env_bool("SCAN_TREND_ALIGN_ENABLED", False)
    # At most this many cards a side a scan, the strongest first: risk
    # clustering hygiene (the 20 Dec 2026 /fullscan review, V4). Removes
    # cards only; the filters above, and the gates, are unchanged.
    max_same_direction: int = int(_env_float_bounded("SCAN_MAX_SAME_DIRECTION", 3, 1, 8))
    # Deep Scan's volume filter: levels are offered only when the last closed
    # bar traded at least this multiple of its 20-bar mean, or spiked.
    deepscan_min_vol_ratio: float = _env_float_bounded("DEEPSCAN_MIN_VOL_RATIO", 1.2, 0.0, 10.0)
    # Deep Scan also reads 90m bars (built from 15m candles) beside the 4h
    # pass when this is on. Off by default: the second pass doubles the reads
    # a sweep makes. `/deepscan 90m` and `/deepscan 90m+4h` ask for it once.
    deepscan_90m_enabled: bool = _env_bool("DEEPSCAN_90M_ENABLED", False)
    # What a mixed reading costs: taken off the score in proportion to how
    # evenly the bullish and bearish patterns are split.
    deepscan_mixed_penalty: float = _env_float_bounded("DEEPSCAN_MIXED_PENALTY", 0.25, 0.0, 1.0)

    # ── When a scanner limit stops resting (paper book and shadow ledger) ──
    # Bar-tied: at the close of the first full 4h bar that opens at or after
    # the signal, so between 4h and 8h after it and always on a bar close.
    # Off: live's own wall clock (4h; a typed ticket's 24h), as before.
    limit_expiry_bar_tied: bool = _env_bool("SCAN_LIMIT_EXPIRY_BAR_TIED", True)

    # ── How the risk gate weighs a scanner idea on a PAPER evaluation ──
    # (bot/risk/scan_gate_scope.py). Off: every gate reads as it always did.
    gate_reweight_enabled: bool = _env_bool("SCAN_GATE_REWEIGHT_ENABLED", True)
    # Per gate: "hard" refuses on a failure, "soft" takes its weight off the
    # scan score instead, and a measured pass of a gate with a boost adds it.
    # The defaults follow the shadow ledger's own sign: a gate whose blocked
    # trades LOST money on average is saving money and stays hard.
    gate_mode_taker_3bar: str = _env_gate_mode("SCAN_GATE_MODE_TAKER_3BAR")
    gate_mode_bid_dominance: str = _env_gate_mode("SCAN_GATE_MODE_BID_DOMINANCE")
    gate_mode_mtf_alignment: str = _env_gate_mode("SCAN_GATE_MODE_MTF_ALIGNMENT")
    gate_penalty_taker_3bar: float = _env_float_bounded("SCAN_GATE_PENALTY_TAKER_3BAR", 0.10, 0.0, 1.0)
    gate_penalty_bid_dominance: float = _env_float_bounded("SCAN_GATE_PENALTY_BID_DOMINANCE", 0.05, 0.0, 1.0)
    gate_penalty_mtf_alignment: float = _env_float_bounded("SCAN_GATE_PENALTY_MTF_ALIGNMENT", 0.10, 0.0, 1.0)
    # Added to the scan score when the gate was MEASURED and passed. A gate
    # that was skipped for want of data adds nothing.
    gate_boost_liquidity: float = _env_float_bounded("SCAN_GATE_BOOST_LIQUIDITY", 0.0, 0.0, 0.5)
    gate_boost_mtf_alignment: float = _env_float_bounded("SCAN_GATE_BOOST_MTF_ALIGNMENT", 0.0, 0.0, 0.5)
    # The bid-dominance ratio a scanner idea must show on a paper evaluation.
    # The house gate's own ratio (ORDER_FLOW dominance_required_ratio) is
    # untouched and is what every other idea, and every live one, is held to.
    gate_bid_dominance_ratio: float = _env_float_bounded("SCAN_GATE_BID_DOMINANCE_RATIO", 1.2, 1.0, 5.0)


@dataclass(frozen=True)
class TimeStopConfig:
    """Rules 6/17: Time-based position auto-close.

    The hours are the strategy table's (``StrategyTypeConfig``'s
    ``*_time_close_hours`` / ``*_time_warn_hours``) and the smart exits' own
    tables; ``bot/core/time_exits.py`` is the one reading of all of them.
    """
    enabled: bool = _env_bool("TIME_STOP_ENABLED", True)
    # Auto-close LIVE positions on smart-exit triggers (time stop, signal-hold
    # limit, VWAP-reversion done/failed, volume-signal decay). Default ON
    # (runbook stage 1): without it a live position whose thesis has
    # invalidated rides all the way to its exchange stop-loss. Paper positions
    # already auto-close on these triggers in _check_paper_positions; this
    # extends the SAME checks to real positions, closing at market via the
    # executor. Set TIME_STOP_LIVE_AUTO_CLOSE=false to let stops do all exits.
    live_auto_close_enabled: bool = _env_bool("TIME_STOP_LIVE_AUTO_CLOSE", True)


@dataclass(frozen=True)
class StrategyTypeConfig:
    """Per-strategy-type SL/TP/trailing/time-stop overrides.

    Each strategy type has its own stop and target distances (in ATR), its own
    trailing switch, time-close and warn hours, confidence floor, risk budget
    and reward:risk minimum; the fields below are the values, and the prose
    states none of them. Scalp is the one type that does not trail by default.
    Every type that trails activates and trails on the same stage table: the
    ``*_trailing_atr_mult`` fields are not the trail distance under the
    default rule (see the note above ``scalp_trailing_atr_mult``).
    """
    # ── SCALP (hold: 5 min - 2h) ──
    scalp_sl_atr_mult: float = _env_float("SCALP_SL_ATR_MULT", 1.5)
    scalp_tp_atr_mult: float = _env_float("SCALP_TP_ATR_MULT", 2.0)
    scalp_trailing_enabled: bool = _env_bool("SCALP_TRAILING_ENABLED", False)
    # The four *_trailing_atr_mult fields reach update_trailing_stop only for a
    # trailing state saved with no "stage" key (the pre-multistage format);
    # make_trailing_state writes one on every state, so under the default rule
    # every strategy trails at the stage table (TRAIL_STAGE{1,2,3}_ATR_MULT).
    # The backtest and the paper book never read them.
    scalp_trailing_atr_mult: float = _env_float("SCALP_TRAILING_ATR_MULT", 1.0)
    scalp_time_close_hours: float = _env_float("SCALP_TIME_CLOSE_H", 2.0)
    scalp_time_warn_hours: float = _env_float("SCALP_TIME_WARN_H", 1.0)

    # ── INTRADAY (hold: 30 min - 4h) ──
    intraday_sl_atr_mult: float = _env_float("INTRADAY_SL_ATR_MULT", 2.0)
    intraday_tp_atr_mult: float = _env_float("INTRADAY_TP_ATR_MULT", 2.5)
    intraday_trailing_enabled: bool = _env_bool("INTRADAY_TRAILING_ENABLED", True)
    # Legacy-only trail distance: see scalp's note (the stage table decides).
    intraday_trailing_atr_mult: float = _env_float("INTRADAY_TRAILING_ATR_MULT", 1.2)
    intraday_time_close_hours: float = _env_float("INTRADAY_TIME_CLOSE_H", 4.0)
    intraday_time_warn_hours: float = _env_float("INTRADAY_TIME_WARN_H", 2.0)

    # ── SWING (hold: 4h - 7 days) ──
    swing_sl_atr_mult: float = _env_float("SWING_SL_ATR_MULT", 2.5)
    swing_tp_atr_mult: float = _env_float("SWING_TP_ATR_MULT", 3.5)
    swing_trailing_enabled: bool = _env_bool("SWING_TRAILING_ENABLED", True)
    # Legacy-only trail distance: see scalp's note (the stage table decides).
    swing_trailing_atr_mult: float = _env_float("SWING_TRAILING_ATR_MULT", 1.5)
    swing_time_close_hours: float = _env_float("SWING_TIME_CLOSE_H", 48.0)
    swing_time_warn_hours: float = _env_float("SWING_TIME_WARN_H", 12.0)

    # ── POSITION (hold: 1-30 days) ──
    position_sl_atr_mult: float = _env_float("POSITION_SL_ATR_MULT", 3.0)
    position_tp_atr_mult: float = _env_float("POSITION_TP_ATR_MULT", 5.0)
    position_trailing_enabled: bool = _env_bool("POSITION_TRAILING_ENABLED", True)
    # Legacy-only trail distance: see scalp's note (the stage table decides).
    position_trailing_atr_mult: float = _env_float("POSITION_TRAILING_ATR_MULT", 2.0)
    position_time_close_hours: float = _env_float("POSITION_TIME_CLOSE_H", 168.0)  # 7 days
    position_time_warn_hours: float = _env_float("POSITION_TIME_WARN_H", 72.0)

    # ── Per-type risk parameters ──
    # Min confidence threshold per type
    scalp_min_confidence: float = _env_float("SCALP_MIN_CONFIDENCE", 0.65)
    intraday_min_confidence: float = _env_float("INTRADAY_MIN_CONFIDENCE", 0.55)
    swing_min_confidence: float = _env_float("SWING_MIN_CONFIDENCE", 0.50)
    position_min_confidence: float = _env_float("POSITION_MIN_CONFIDENCE", 0.45)

    # Max risk per trade (% of equity)
    scalp_max_risk_pct: float = _env_float("SCALP_MAX_RISK_PCT", 1.0)
    intraday_max_risk_pct: float = _env_float("INTRADAY_MAX_RISK_PCT", 1.5)
    swing_max_risk_pct: float = _env_float("SWING_MAX_RISK_PCT", 2.0)
    position_max_risk_pct: float = _env_float("POSITION_MAX_RISK_PCT", 2.0)

    # Max NOTIONAL (margin) cap as % of equity, per type (#47). The per-type risk
    # budget above shapes size by stop distance, but the notional cap was a single
    # global value (RiskLimits.max_position_pct), which washed the per-type budget
    # back out. These let a scalp ride a tighter notional ceiling than a position
    # trade. Only consulted when RiskLimits.per_strategy_notional_cap_enabled is on.
    scalp_max_position_pct: float = _env_float("SCALP_MAX_POSITION_PCT", 8.0)
    intraday_max_position_pct: float = _env_float("INTRADAY_MAX_POSITION_PCT", 10.0)
    swing_max_position_pct: float = _env_float("SWING_MAX_POSITION_PCT", 13.0)
    position_max_position_pct: float = _env_float("POSITION_MAX_POSITION_PCT", 15.0)

    # Min risk:reward ratio per type
    scalp_min_rr: float = _env_float("SCALP_MIN_RR", 1.2)
    intraday_min_rr: float = _env_float("INTRADAY_MIN_RR", 1.5)
    swing_min_rr: float = _env_float("SWING_MIN_RR", 1.5)
    position_min_rr: float = _env_float("POSITION_MIN_RR", 2.0)

    # Smart money weight multiplier per type (applied to SM confluence votes)
    scalp_smart_money_weight: float = _env_float("SCALP_SM_WEIGHT", 0.5)
    intraday_smart_money_weight: float = _env_float("INTRADAY_SM_WEIGHT", 1.0)
    swing_smart_money_weight: float = _env_float("SWING_SM_WEIGHT", 1.5)
    position_smart_money_weight: float = _env_float("POSITION_SM_WEIGHT", 2.0)

    # Volume spike confidence bonus per type
    scalp_volume_bonus: float = _env_float("SCALP_VOL_BONUS", 0.10)
    intraday_volume_bonus: float = _env_float("INTRADAY_VOL_BONUS", 0.05)
    swing_volume_bonus: float = _env_float("SWING_VOL_BONUS", 0.03)
    position_volume_bonus: float = _env_float("POSITION_VOL_BONUS", 0.02)

    def get_sl_mult(self, strategy_type: str) -> float:
        return getattr(self, f"{strategy_type}_sl_atr_mult", 2.5)

    def get_tp_mult(self, strategy_type: str) -> float:
        return getattr(self, f"{strategy_type}_tp_atr_mult", 3.0)

    def get_trailing_enabled(self, strategy_type: str) -> bool:
        return getattr(self, f"{strategy_type}_trailing_enabled", True)

    def get_trailing_atr_mult(self, strategy_type: str) -> float:
        return getattr(self, f"{strategy_type}_trailing_atr_mult", 1.5)

    def get_time_close_hours(self, strategy_type: str) -> float:
        return getattr(self, f"{strategy_type}_time_close_hours", 24.0)

    def get_time_warn_hours(self, strategy_type: str) -> float:
        return getattr(self, f"{strategy_type}_time_warn_hours", 12.0)

    def get_min_confidence(self, strategy_type: str) -> float:
        return getattr(self, f"{strategy_type}_min_confidence", 0.50)

    def get_max_risk_pct(self, strategy_type: str) -> float:
        return getattr(self, f"{strategy_type}_max_risk_pct", 2.0)

    def get_max_position_pct(self, strategy_type: str, default: float) -> float:
        """Per-type notional (margin) cap as % of equity (#47). Unknown types fall
        back to ``default`` (the caller passes the global RiskLimits.max_position_pct
        so unmapped strategies are unchanged)."""
        return getattr(self, f"{strategy_type}_max_position_pct", default)

    def get_min_rr(self, strategy_type: str) -> float:
        return getattr(self, f"{strategy_type}_min_rr", 1.5)

    def get_smart_money_weight(self, strategy_type: str) -> float:
        return getattr(self, f"{strategy_type}_smart_money_weight", 1.0)

    def get_volume_bonus(self, strategy_type: str) -> float:
        return getattr(self, f"{strategy_type}_volume_bonus", 0.05)


@dataclass(frozen=True)
class StockTradingConfig:
    """US Stock tokenized trading parameters.

    Stocks have different characteristics than crypto:
    - Lower volatility (ATR typically 1-3% vs crypto's 3-10%)
    - Market-hours liquidity concentration
    - Earnings/macro event sensitivity
    - Correlation to indices (SPY/QQQ)
    """
    # WHETHER THE ENGINE AUTO-TRADES equity perps (Stock, ETF, Pre-IPO:
    # `stock_trading.EQUITY_PERP_CLASSES`). Off by default. Scans, idea cards
    # and a person's Confirm tap are untouched: every class is still scanned
    # and analysed, and a tapped stock idea is placed. Only the autonomous
    # confirm (`autonomous_class_refusal`) withholds them.
    #
    # Evidence (live `/parity`, 2026-10-09, 232 strategy exits; 183 of them
    # ticker-priced, so approximate): Stock 52 trades, 23% won, PF 0.19;
    # ETF 11 trades, PF 0.03; Crypto 159 trades, 45% won, PF 0.73. No
    # benchmark has ever held an equity perp. Stocks' earlier sample said the
    # opposite (`/classpf` 2026-07-12: PF 1.23 on 18, recorded beside the
    # SCAN_CLASS_* switches), so this is a default, not a verdict:
    # STOCK_TRADING_ENABLED=1 turns autonomous equity trading back on.
    #
    # It was read nowhere before this: a switch named for stock trading that
    # turned nothing off.
    enabled: bool = _env_bool("STOCK_TRADING_ENABLED", False)
    # Risk parameters tuned for stock volatility
    volatility_guard_atr_pct: float = _env_float("STOCK_VOL_GUARD_ATR_PCT", 4.0)
    min_risk_reward: float = _env_float("STOCK_MIN_RR", 1.5)
    max_position_pct: float = _env_float("STOCK_MAX_POS_PCT", 3.0)
    max_symbol_exposure_pct: float = _env_float("STOCK_MAX_SYMBOL_EXP_PCT", 15.0)
    # SL/TP multipliers (tighter for stocks)
    sl_atr_mult: float = _env_float("STOCK_SL_ATR_MULT", 2.0)
    tp_atr_mult: float = _env_float("STOCK_TP_ATR_MULT", 3.0)
    # Market hours: reduce size or block outside regular hours
    block_outside_hours: bool = _env_bool("STOCK_BLOCK_OUTSIDE_HOURS", False)
    reduce_size_outside_hours: float = _env_float("STOCK_REDUCE_OFF_HOURS", 0.5)  # 50% size
    # Earnings lockout: hours before/after earnings to avoid
    earnings_lockout_hours: float = _env_float("STOCK_EARNINGS_LOCKOUT_H", 4.0)
    # Max correlated stock positions (e.g., don't hold 5 tech stocks)
    max_sector_positions: int = int(_env_float("STOCK_MAX_SECTOR_POS", 2))


@dataclass(frozen=True)
class MonitoringConfig:
    """External liveness monitoring (ops)."""
    # Dead-man's-switch ping (ops tip). When set to a monitor URL (e.g. a
    # healthchecks.io check), the engine GETs it after each successful tick,
    # throttled to the interval below — so a DEAD process or stalled tick loop
    # raises an external alarm at the monitor's grace timeout, the one failure
    # mode Telegram alerting can never report. Empty (the default) = disabled.
    # Fail-open: ping failures never affect trading.
    healthcheck_ping_url: str = _env("HEALTHCHECK_PING_URL", "")
    healthcheck_ping_interval_sec: float = _env_float_bounded(
        "HEALTHCHECK_PING_INTERVAL_SEC", 60.0, 5.0, 3600.0)
    # Internal reciprocal watchdog: the engine alarms when the proactive
    # monitor loop (the delivery channel for every internal safety alert) has
    # not run for this long — 10x its 30s cadence by default. 0 disables.
    monitor_liveness_timeout_sec: float = _env_float_bounded(
        "MONITOR_LIVENESS_TIMEOUT_SEC", 300.0, 0.0, 86400.0)
    # Tick hang self-heal (born from a real production stall). A parked await
    # inside _tick() — a network call whose timeout isn't effective — used to
    # hang the loop forever until a human restarted the process. With this cap
    # the tick is cancelled, COUNTED as a tick failure (backoff + alerts), and
    # the loop recovers by itself. Generous by design: 1.5x the monitor's
    # 600s TICK_STALL threshold, so the stall alert (with its stack diagnosis)
    # still fires first and the timeout only ever ends a hang that is already
    # a critical outage. 0 disables (pre-hardening behavior).
    tick_hard_timeout_sec: float = _env_float_bounded(
        "TICK_HARD_TIMEOUT_SEC", 900.0, 0.0, 7200.0)
    # Per-PHASE cap inside a tick. The whole-tick cap above recovers the loop
    # but says nothing about WHERE it hung — a real 900s hang (2026-07-28)
    # reported only "engine.py:2226 in run", the outermost await. Bounding
    # each phase (positions / scan / analyze) means a hang fails in a third
    # of the time AND names the phase in the audit line, so the operator
    # knows what stalled without reading a stack. Generous: no healthy phase
    # comes near it. 0 disables (whole-tick cap still applies).
    tick_phase_timeout_sec: float = _env_float_bounded(
        "TICK_PHASE_TIMEOUT_SEC", 300.0, 0.0, 3600.0)
    # THE POSITION GUARD. The tick reads positions once, after the scan and
    # the analysis, so a resting limit that filled while the analysis ran
    # had no stop until the tick reached it -- minutes, near the 300s cap.
    # The guard asks about resting entry orders and unread submissions
    # every POSITION_GUARD_INTERVAL_SEC between ticks, and books and protects
    # a fill as soon as it reads one (`RuneClawEngine._position_guard_loop`).
    # It does nothing else: the trail, the ladder, the drift rule and the
    # expiry stay on the tick. Read with _env_switch so "off" means off.
    position_guard_enabled: bool = _env_switch("POSITION_GUARD_ENABLED", True)
    position_guard_interval_sec: float = _env_float_bounded(
        "POSITION_GUARD_INTERVAL_SEC", 10.0, 5.0, 300.0)
    # One guard pass may not outlast this; a pass that does is cancelled and
    # said, and the tick's own pass still runs.
    position_guard_pass_cap_sec: float = _env_float_bounded(
        "POSITION_GUARD_PASS_CAP_SEC", 60.0, 5.0, 600.0)
    # Same idea for the light post-tick maintenance awaits (healthcheck ping,
    # web-credential pull, flatten requests, publishing) — each is throttled
    # and fail-open already, so a hung one is cancelled QUIETLY and the loop
    # moves on. 0 disables.
    tick_maintenance_timeout_sec: float = _env_float_bounded(
        "TICK_MAINTENANCE_TIMEOUT_SEC", 120.0, 0.0, 3600.0)
    # A SCAN that exceeds its cap does not fail the tick.
    #
    # Scanning is how new entries are FOUND; monitoring open positions is how
    # existing money is PROTECTED. Letting the first take down the second gets
    # the priority exactly backwards, and in production it did: a slow
    # exchange blew the scan cap, the whole tick failed, three failures
    # tripped the warning-rate breaker, and the bot stopped trading over
    # latency. Positions are already checked EARLIER in the same tick, so
    # skipping a scan cycle costs only the chance of a new entry — strictly
    # conservative.
    #
    # It is never silent: the timeout is recorded, named in /status, and
    # alerted on. Set true to restore the old fail-the-tick behaviour.
    tick_scan_timeout_fatal: bool = _env_bool("TICK_SCAN_TIMEOUT_FATAL", False)
    # The bot's gateway as the WEBSITE reaches it — the public URL, not the
    # local bind. Set it and the monitor periodically proves that path still
    # works, from this side, and pages when it stops.
    #
    # Why this exists: the website talks to the bot over that URL, and when it
    # broke nothing said so. The website cannot report it (it has no alert
    # channel), and the bot never knew it was being reached until it wasn't.
    # An ephemeral tunnel URL rotating on restart breaks it silently and looks
    # identical to a firewall. Unset = no probe, no alerts.
    public_gateway_url: str = _env("PUBLIC_GATEWAY_URL", "")
    public_gateway_probe_interval_s: float = _env_float_bounded(
        "PUBLIC_GATEWAY_PROBE_INTERVAL_S", 300.0, 30.0, 3600.0)


@dataclass(frozen=True)
class AppConfig:
    """Top-level application configuration."""

    # -- Safety switches (fail-closed defaults) --
    simulation_mode: bool = _env_bool("SIMULATION_MODE", True)
    live_trading_enabled: bool = _env_bool("LIVE_TRADING_ENABLED", False)

    # Per-user live trading: when enabled, a user's confirmed live trades execute
    # on THEIR OWN linked Bitget account (via /connect, encrypted at rest) instead
    # of the shared operator account. Default OFF — until set, the bot behaves
    # exactly as before (single operator account). This is the master switch for
    # the per-user-accounts feature; see docs/LIVE_TRADING_ENABLEMENT.md.
    per_user_live_enabled: bool = _env_bool("PER_USER_LIVE_ENABLED", False)
    # LIVE IS THE OPERATOR'S ALONE (owner's call, 2026-10-18: "live is admin
    # only, paper is the main for now"). While on, a confirm by anyone who is
    # not an operator/admin (`RuneClawEngine._is_operator_user`) is a
    # practice fill on their own paper book whatever the engine's mode, so a
    # linked key holder or a LIVE_TRADER_TELEGRAM_IDS member is never placed
    # live. `confirm_is_practice` is the one reading. Off restores the
    # per-user live policies below it.
    live_admin_only: bool = _env_bool("LIVE_ADMIN_ONLY", True)
    # ── Multi-venue trading (Phase 4) ────────────────────────────────────
    # Whether a user's SELECTED venues are honoured when routing an order.
    # Default off: one venue, exactly as before Phases 0-3 existed.
    #
    # `shadow` records the routing decision it WOULD have made and executes
    # unchanged, so the person-level caps and the cross-venue halt can be
    # observed against real selections before an order goes anywhere new. The
    # same ladder every other control here uses, for the same reason: the step
    # from "built and tested" to "deciding where real money goes" is the one
    # worth taking in two moves rather than one.
    #
    # NB the flag alone changes nothing for anybody. A user's selection is
    # EMPTY until they choose, and empty means single-venue — connecting a
    # venue is not consenting to trade on it.
    multi_venue_trading_enabled: bool = _env_bool("MULTI_VENUE_TRADING_ENABLED", False)
    multi_venue_trading_mode: str = os.getenv("MULTI_VENUE_TRADING_MODE", "shadow").strip().lower()

    # Venue router (bot/core/venue_router.py). When on, `/closeall` and
    # `/accounts` ask every account's venue what it holds, concurrently and
    # with a per-venue timeout, after the executors have done their own work:
    # a venue that does not answer is reported UNREAD, never flat. Default
    # off: both commands read exactly what they read before. It sends nothing.
    venue_router_enabled: bool = _env_bool("VENUE_ROUTER_ENABLED", False)
    # How long the router waits on one venue before calling it unread.
    venue_router_timeout_s: float = _env_float_bounded(
        "VENUE_ROUTER_TIMEOUT_S", 8.0, 1.0, 60.0)
    # Meaningful ONLY with VENUE_ROUTER_ENABLED on. When a flatten leaves a
    # position the venue still holds (one the executor had no record of), send
    # a reduce-only close for it through the router's adapter. Default off:
    # a flatten closes the executor's own book and the router only reports.
    # Hyperliquid mainnet is never closed here (the server does not sign it)
    # and OKX is never closed (its order path has not been driven).
    venue_router_close_residual: bool = _env_bool("VENUE_ROUTER_CLOSE_RESIDUAL", False)

    # Async swarm (bot/core/swarm.py). When on, the engine runs a bounded
    # asyncio queue bus with one worker per role beside its own loop: it hears
    # every FSM transition, mirrors a halt both ways, and lets a critical
    # black-swan anomaly halt new entries through the engine's existing /halt
    # path. A queue overflow, a missed heartbeat or a worker exception HALTS
    # (fail closed). Its Executor only enqueues a ticket into the confirm path;
    # nothing it does places an order. Default off: the engine builds no swarm.
    swarm_enabled: bool = _env_bool("SWARM_ENABLED", False)
    swarm_queue_size: int = int(_env_float_bounded("SWARM_QUEUE_SIZE", 256.0, 8.0, 4096.0))
    swarm_heartbeat_interval_s: float = _env_float_bounded(
        "SWARM_HEARTBEAT_INTERVAL_S", 2.0, 0.1, 60.0)
    swarm_heartbeat_timeout_s: float = _env_float_bounded(
        "SWARM_HEARTBEAT_TIMEOUT_S", 15.0, 0.5, 600.0)

    # Paper auto-accept: a new Telegram user is admitted for PAPER trading on
    # first contact instead of waiting for an operator's /approve. The Arena is
    # designed as a zero-friction on-ramp and a manual gate in front of virtual
    # funds is friction that buys nothing.
    #
    # It grants BOT ACCESS ONLY. A self-admitted user never trades live: the
    # engine opens their confirms on their own practice book
    # (`confirm_is_practice`), whatever keys they link and whatever the live
    # flags say, until an admin vouches for them with /approve (owner's
    # decision, 2026-10-07). Nothing here can put a stranger near any live
    # balance, the operator's or their own.
    #
    # The admission is recorded with admitted_by="auto-accept" rather than an
    # admin id, so /users still distinguishes a person a human vouched for from
    # one the door let in.
    paper_auto_accept: bool = _env_bool("PAPER_AUTO_ACCEPT", True)

    # Live trading for every trader who brings their own account. When ON, the
    # per-user live gate stops requiring an admin's /grant_live and instead
    # allows any user with their own linked, decryptable keys — an explicit
    # revoke still denies. OFF restores the staged rollout (opt-in allowlist).
    #
    # Meaningful ONLY with PER_USER_LIVE_ENABLED on. With that master switch
    # off, every order routes to the operator account, so opening this alone
    # would point strangers at the operator's balance; _can_trade_live refuses
    # non-operators outright in that state rather than trusting the pair to be
    # configured consistently.
    live_open_to_key_holders: bool = _env_bool("LIVE_OPEN_TO_KEY_HOLDERS", True)

    # -- Auto-confirmation --
    # Signals with blended confidence >= this threshold auto-execute without
    # waiting for a human button press. OPERATOR-ACTIVATED default 0.85 (the admin
    # auto-trade bar); set to 1.0 to DISABLE and require manual confirm. Range: 0-1.
    # SECURITY (RC-AUD-002): auto-confirm bypasses the human-decision gate. The
    # live-execution path is still fail-closed behind AUTO_CONFIRM_LIVE_ENABLED
    # below; set that to 0 (or threshold to 1.0) to restore manual confirmation.
    auto_confirm_threshold: float = _env_float("AUTO_CONFIRM_THRESHOLD", 0.85)
    # Allow auto-confirm to place LIVE (real-money) orders with no human press.
    # Default OFF. Set AUTO_CONFIRM_LIVE_ENABLED=true only when an eligibility
    # record for the running strategy also exists
    # (bot/core/live_eligibility.py), and none ships. An order with no human
    # press is placed only when this flag is on and that record says the
    # strategy survives.
    auto_confirm_live_enabled: bool = _env_bool("AUTO_CONFIRM_LIVE_ENABLED", False)
    # Gate auto-confirm on CALIBRATED confidence (OPERATOR-ACTIVATED default ON).
    # When ON AND a fitted confidence calibrator exists, the auto-confirm threshold
    # is tested against min(raw, calibrated) confidence — so a real-money auto-trade
    # requires BOTH the raw blend AND the measured (calibrated) win-rate to clear
    # the bar. This can only TIGHTEN auto-confirm, never loosen it: with no
    # calibration data the calibrator is identity, so it is a no-op until evidence
    # shows the raw confidence is over-optimistic. Makes the 0.85 admin auto-trade
    # mean "~85% realized win rate", not a raw LLM+voter blend.
    auto_confirm_use_calibrated: bool = _env_bool("AUTO_CONFIRM_USE_CALIBRATED", True)
    # TTL for pending ideas in seconds (default 300 = 5 min)
    pending_idea_ttl: int = int(_env_float("PENDING_IDEA_TTL", 300))

    # -- Paper trading --
    paper_balance_usd: float = _env_float("PAPER_BALANCE_USD", 10_000.0)
    portfolio_state_file: str = _env("PORTFOLIO_STATE_FILE", "data/portfolio_state.json")
    # Proactive-alert watch list persistence. The set of chats with /watch on is
    # saved here so it survives restarts — previously it was in-memory only, so
    # every deploy/watchdog restart SILENCED CRITICAL safety alerts (position
    # unprotected, circuit-breaker) until someone re-ran /watch on.
    proactive_watch_state_file: str = _env("PROACTIVE_WATCH_STATE_FILE", "data/proactive_watch.json")
    # Auto-enroll the operator chat (TELEGRAM_CHAT_ID) into proactive alerts when
    # the persisted watch list is empty (fresh deploy), so safety alerts always
    # reach the operator by default. The operator can /watch off (which persists).
    proactive_auto_enroll_admin: bool = _env_bool("PROACTIVE_AUTO_ENROLL_ADMIN", True)
    # Per-user PAPER (sim) opt-in. When enabled (default OFF), a user who has
    # opted in via /paper has THEIR confirmed trades SIMULATED into their paper
    # portfolio instead of sent to the exchange — risk-free practice on a live
    # bot. This NEVER affects other users or the live execution path: the opt-in
    # branch runs before any exchange call. Default OFF = byte-identical to today.
    paper_sim_opt_in_enabled: bool = _env_bool("PAPER_SIM_OPT_IN_ENABLED", False)
    # The xsmom + BTC regime paper sleeve (bot/sleeve/paper.py). Default OFF:
    # nothing is fetched or written. On, it reads public daily candles once a
    # UTC day and records a simulated book; it never places an order.
    sleeve_paper_enabled: bool = _env_bool("SLEEVE_PAPER_ENABLED", False)
    # Queue the sleeve's book-changing rebalances for an admin to approve
    # before anything reaches a marketing group (/sleeve approve). Default
    # OFF: nothing is queued and nothing is posted. Requires the paper switch.
    sleeve_channel_calls_enabled: bool = _env_bool("SLEEVE_CHANNEL_CALLS_ENABLED", False)

    # -- Scan settings --
    scan_interval_seconds: int = int(_env_float("SCAN_INTERVAL", 60))
    # Minimum 24h quote volume (USD) for a symbol to enter the scan universe.
    # Compared against ccxt `quoteVolume` (USDT ≈ USD) in _process_ticker.
    #
    # The crypto floor was raised 50_000 -> 1_500_000 after the live-log
    # diagnosis: at $50k, thin-book meme coins entered the universe, wasted
    # analysis + scarce free-tier LLM quota, and emitted ideas that could never
    # clear the execution liquidity guard on this account. $1.5M keeps the
    # liquid majors + established alts and drops the untradeable long tail. It
    # is a cheap volume proxy for tradeability; the exact order-book depth check
    # still runs at execution. Lower it (e.g. 50_000) to widen the universe, or
    # raise it further to trade only the deepest books. TradFi perps trade
    # thinner, so their floor stays lower ($5k unchanged).
    min_crypto_volume_usd: float = _env_float_bounded("MIN_CRYPTO_VOLUME_USD", 1_500_000, 0, 1e12)
    min_tradfi_volume_usd: float = _env_float_bounded("MIN_TRADFI_VOLUME_USD", 5_000, 0, 1e12)
    # TURNOVER A VOLUME SPIKE HAS TO CLEAR TO BE BELIEVED — a DIFFERENT
    # question from the two floors above, which decide what is worth scanning.
    # Those are 300x apart by asset class, and `_detect_volume_spike` was
    # gated only by them: a Stock/ETF perp just over 5,000 doubles its 24h
    # turnover on a few thousand dollars of trades and pages for it. This one
    # is flat across classes on purpose — "did real money change hands" does
    # not vary by asset class — and 0 restores the old every-multiple
    # behaviour. See market_scanner._detect_volume_spike and, for the same
    # shape on collapses, black_swan._MIN_BAR_NOTIONAL.
    min_spike_notional_usd: float = _env_float_bounded(
        "MIN_SPIKE_NOTIONAL_USD", 250_000, 0, 1e12)
    # Which market's 24h volume gates the CRYPTO universe in all_markets:
    # "futures" (default) measures the USDT-FUTURES perp — the market this
    # bot actually trades — and admits perp-only listings (no spot pair).
    # "spot" restores the legacy behavior: spot volume gating + spot-listing
    # requirement. The floor value above applies to whichever source is set.
    scan_volume_source: str = _env("SCAN_VOLUME_SOURCE", "futures")
    # Per-class TradFi toggles for the all_markets scan. The live book is
    # the benchmarked crypto set (signal-side review 2026-10-24): commodities,
    # stocks and ETFs ship off, with metals and pre-IPO. Set a flag true to
    # scan that class again. Explicit single-category universes
    # (ASSET_UNIVERSE=pre_ipo etc.) bypass these — an operator asking for a
    # class by name gets it. LIVE_UNIVERSE_GATE_ENABLED still refuses a live
    # order on a market the benchmark does not hold.
    scan_class_commodities: bool = _env_bool("SCAN_CLASS_COMMODITIES", False)
    scan_class_stocks: bool = _env_bool("SCAN_CLASS_STOCKS", False)
    # Metals stay off (2026-07-14 parity evidence): 14 live trades, 14% win
    # rate, PF 0.10. Re-enable via SCAN_CLASS_METALS=1.
    scan_class_metals: bool = _env_bool("SCAN_CLASS_METALS", False)
    scan_class_etfs: bool = _env_bool("SCAN_CLASS_ETFS", False)
    scan_class_pre_ipo: bool = _env_bool("SCAN_CLASS_PRE_IPO", False)
    # Venue-native discovery: when the active trading venue is NOT Bitget,
    # also scan that venue's own catalog for markets Bitget lacks (on
    # Hyperliquid: the XYZ- builder perps — WTI, S&P 500, gold, natgas —
    # plus HL-only crypto). No-op while trading on Bitget.
    scan_venue_native_markets: bool = _env_bool("SCAN_VENUE_NATIVE_MARKETS", True)
    # Catalog watch: diff the exchange futures catalog each scan cycle and
    # alert the operator on new listings. New crypto / *STOCK / HL-builder
    # perps already enter the universe automatically — this adds visibility,
    # especially for bare-ticker TradFi listings that classify as Crypto
    # until a config entry names them.
    catalog_watch_enabled: bool = _env_bool("CATALOG_WATCH_ENABLED", True)
    # Counterfactual shadow book (recording-only, default ON): every idea a
    # gate rejects becomes a paper trade filled/exited off the tickers the
    # scanner already fetches, so each gate carries a live price tag —
    # blocked trades netting POSITIVE R means the gate is eating edge.
    # Never places or influences a real order. /shadow renders the board.
    shadow_book_enabled: bool = _env_bool("SHADOW_BOOK_ENABLED", True)
    # Fable-5 round 3 — nightly LLM self-audit (ADVISORY ONLY). Once a night
    # the bot reads its own closed trades + shadow-book gate price tags +
    # governor/throttle state, asks the LLM for changes to an ALLOWLISTED set
    # of env flags (bounded values), MEASURES each proposal on a frozen
    # benchmark, and sends the evidence + exact env diff to Telegram. Nothing
    # is ever applied automatically — the operator is the merge gate. Skips
    # silently when no LLM is configured. /audit shows the last report.
    self_audit_enabled: bool = _env_bool("SELF_AUDIT_ENABLED", True)
    self_audit_hour_utc: int = int(_env_float_bounded("SELF_AUDIT_HOUR_UTC", 4, 0, 23))
    self_audit_max_proposals: int = int(_env_float_bounded("SELF_AUDIT_MAX_PROPOSALS", 2, 1, 5))
    self_audit_dataset: str = _env("SELF_AUDIT_DATASET", "alts_1h")
    # How many (volume-filtered) symbols the scanner emits for analysis each
    # cycle. Raised 80 -> 200 for a wide sweep of the whole liquid universe; the
    # analysis loop bounds concurrency (scan_analysis_concurrency) so a wider
    # universe can't fan out hundreds of simultaneous exchange calls. Lower it
    # (TOP_MOVERS_COUNT) to trim always-on cost/latency.
    top_movers_count: int = int(_env_float("TOP_MOVERS_COUNT", 200))
    # Max symbols analyzed concurrently per scan (semaphore bound over the
    # OHLCV + order-flow + MTF + analyzer work). Keeps a wide universe from
    # overwhelming the exchange rate limiter / event loop.
    scan_analysis_concurrency: int = int(_env_float("SCAN_ANALYSIS_CONCURRENCY", 12))
    # Cap on a SINGLE signal's analysis.
    #
    # The batch bounds concurrency but not duration: it gathers every analysis
    # and waits for all of them, and each one is wrapped against EXCEPTIONS
    # only. A hang is not an exception — one signal whose LLM call or exchange
    # fetch never returns parks the whole gather, and with it the tick.
    # Production ran into exactly that: "Tick phase timed out: analyze
    # (exceeded its 300s, x37)".
    #
    # Generous: a full analysis is several OHLCV fetches, order flow, MTF and
    # an LLM turn, and this must never abort one that is merely working hard.
    # It exists to bound the pathological case, not the slow one. 0 disables.
    analysis_timeout_sec: float = _env_float_bounded(
        "ANALYSIS_TIMEOUT_SEC", 90.0, 0.0, 600.0)
    # How long a symbol RESTS after its analysis times out, and how far that
    # doubles on repeat offences.
    #
    # The timeout above bounds ONE analysis. It does not stop the same symbol
    # being asked again on the very next sweep, and nothing did: on 2026-08-17
    # three tokenized-equity symbols (MCD, AMD, HOOD) each burned the full 90s
    # every pass, 270s of a 292s analyze phase, indefinitely. The engine already
    # NAMED them — naming is not resting.
    #
    # 900s (15 min) base: the analyze phase cap is 300s and ticks run on the
    # order of minutes, so a rest of fifteen skips a handful of sweeps — enough
    # to reclaim the time — while a symbol that hung on one bad exchange minute
    # is retried inside the same hour. Doubling to a 4h cap means a reliably
    # unanalysable symbol stops being asked several times an hour forever,
    # without ever being dropped permanently: a symbol silently delisted by a
    # bug is worse than one that costs 90s.
    #
    # 0 disables resting entirely — the pre-fix behaviour, and the same "0
    # disables" convention ANALYSIS_TIMEOUT_SEC uses directly above.
    analysis_timeout_rest_sec: float = _env_float_bounded(
        "ANALYSIS_TIMEOUT_REST_SEC", 900.0, 0.0, 86400.0)
    analysis_timeout_rest_cap_sec: float = _env_float_bounded(
        "ANALYSIS_TIMEOUT_REST_CAP_SEC", 14400.0, 0.0, 604800.0)
    # Per-request cap (ms) on the KEYLESS market-data clients the scanner
    # builds. Not the trading clients — order placement keeps its own.
    #
    # These three were the only ccxt clients in the codebase at 30000; every
    # other one (exchange_credentials x8, scan_skill, cross_venue) is 15000.
    # The outlier mattered because these are the clients on the analysis hot
    # path, under a 300s phase cap, and a single analysis makes ~9 requests
    # through them. At 30s a symbol whose requests all time out could burn
    # most of the phase budget without anything hanging at all.
    #
    # A healthy public market-data GET returns well under a second, so 15s is
    # already ~15x headroom; the value exists to bound the failure, not the
    # request. Raise it if a venue is genuinely slow — lowering it below a few
    # seconds would start cutting requests that would have succeeded.
    market_data_timeout_ms: int = int(_env_float_bounded(
        "MARKET_DATA_TIMEOUT_MS", 15000, 2000, 60000))
    # How many symbols an INTERACTIVE force-scan analyzes (the "Latest Signal"
    # button). The full ~200 universe is analyzed by the background loop, but a
    # button tap must stay responsive: each analyzed symbol fires ~9 rate-limited
    # exchange calls, so analyzing 200 inline hangs the handler for minutes. Cap
    # the interactive path to the top-N ranked signals.
    interactive_scan_count: int = int(_env_float("INTERACTIVE_SCAN_COUNT", 40))
    # Deadline on an interactive /deepscan, and on the multi-timeframe sweep
    # which does ~5x the fetches. Configurable because the right value depends
    # on the universe: the BACKGROUND analyze phase needs ~3.3s per symbol, so
    # a deadline shorter than universe x 3.3 will always expire, and that is a
    # sizing fact rather than an exchange fault.
    deepscan_timeout_sec: float = _env_float_bounded(
        "DEEPSCAN_TIMEOUT_SEC", 120.0, 10.0, 1800.0)
    deepscan_multi_timeout_sec: float = _env_float_bounded(
        "DEEPSCAN_MULTI_TIMEOUT_SEC", 300.0, 10.0, 3600.0)
    # Hard timeout (seconds) on an interactive force-scan so the Telegram handler
    # can never hang unbounded; on timeout we show whatever pending ideas exist.
    interactive_scan_timeout_sec: int = int(_env_float("INTERACTIVE_SCAN_TIMEOUT_SEC", 45))
    # Responsiveness: when a "Latest Signal" tap finds nothing queued, DON'T
    # re-scan if the continuous background sweep is still current — its
    # emptiness IS the current answer, so re-scanning only re-confirms
    # "nothing" after another slow, throttle-exposed pass. Serve an instant
    # honest status instead; only fall back to a live re-scan when the data is
    # genuinely stale (loop stalled/throttled). 0 restores always-rescan.
    #
    # The window is (MEASURED SWEEP DURATION + scan_interval + this grace),
    # not scan_interval + grace as this comment said until 2026-08-25. That
    # older arithmetic asserted a sweep is instantaneous: consecutive answers
    # arrive one sweep plus one sleep apart, and a sweep of ~200 symbols at the
    # recorded ~3.3s/symbol is minutes, against a scan_interval clamped to
    # 60-90s by ATR. So the window was 90-120s for an event that could not
    # happen more often than every ~5 minutes, and the gate never once opened.
    #
    # It also never had an input: engine._last_scan_time was initialised to 0.0
    # and assigned nowhere, and the gate refuses `last_scan_time <= 0`. Both
    # halves are fixed together because either alone leaves it shut.
    interactive_scan_fresh_grace_sec: int = int(_env_float("INTERACTIVE_SCAN_FRESH_GRACE_SEC", 30))
    # All-markets slot allocation for the non-Crypto (TradFi) categories.
    # Full coverage reserves every present TradFi perp a scan slot before the
    # crypto list fills the rest. It ships off with the TradFi class toggles
    # (signal-side review 2026-10-24). Set it true to reserve those slots
    # again; off, the per-category minimum below is the fallback. These only
    # affect ASSET_UNIVERSE=all_markets.
    scan_tradfi_full_coverage: bool = _env_bool("SCAN_TRADFI_FULL_COVERAGE", False)
    scan_min_per_category: int = int(_env_float("SCAN_MIN_PER_CATEGORY", 2))

    # -- Sub-configs --
    risk: RiskLimits = field(default_factory=RiskLimits)
    exchange: ExchangeConfig = field(default_factory=ExchangeConfig)
    telegram: TelegramConfig = field(default_factory=TelegramConfig)
    llm: LLMConfig = field(default_factory=LLMConfig)
    analyzer: AnalyzerConfig = field(default_factory=AnalyzerConfig)
    learning: LearningConfig = field(default_factory=LearningConfig)
    cache: CacheConfig = field(default_factory=CacheConfig)
    time_stop: TimeStopConfig = field(default_factory=TimeStopConfig)
    trailing: TrailingStopConfig = field(default_factory=TrailingStopConfig)
    limit_orders: LimitOrderConfig = field(default_factory=LimitOrderConfig)
    scan: ScanSetupConfig = field(default_factory=ScanSetupConfig)
    stocks: StockTradingConfig = field(default_factory=StockTradingConfig)
    strategy_types: StrategyTypeConfig = field(default_factory=StrategyTypeConfig)
    partial_tp: PartialTPConfig = field(default_factory=PartialTPConfig)
    adaptive: AdaptiveConfig = field(default_factory=AdaptiveConfig)
    execution: ExecutionConfig = field(default_factory=ExecutionConfig)
    confluence: ConfluenceConfig = field(default_factory=ConfluenceConfig)
    monitoring: MonitoringConfig = field(default_factory=MonitoringConfig)

    def is_live(self) -> bool:
        """Live trading requires BOTH flags AND a Telegram chat allow-list.

        Can be activated either via env vars (SIMULATION_MODE=false +
        LIVE_TRADING_ENABLED=true) or at runtime via /golive CONFIRM
        which sets RUNTIME.live_mode = True.
        """
        env_live = self.live_trading_enabled and not self.simulation_mode
        try:
            runtime_live = RUNTIME.live_mode
        except NameError:
            runtime_live = False
        if not (env_live or runtime_live):
            return False
        # The operator turned live off (`/golive OFF`). That outranks the
        # environment, and survives a restart: before this, OFF cleared only
        # the runtime arm, so a deployment that sets live in its environment
        # stayed live and refused the operator's confirms for the permission
        # OFF had removed, while its reply said "Reverted to paper-trade mode".
        try:
            if RUNTIME.live_suspended:
                return False
        except NameError:
            pass
        # F-04 FIX: refuse to arm live mode without a configured chat ID
        try:
            chat_id = self.telegram.chat_id
        except AttributeError:
            chat_id = ""
        if not chat_id:
            import logging
            logging.getLogger(__name__).error(
                "LIVE MODE BLOCKED: TELEGRAM_CHAT_ID is empty. "
                "Set a chat allow-list before enabling live trading."
            )
            return False
        return True


# Singleton used across the application
CONFIG = AppConfig()


# ---------------------------------------------------------------------------
# RuntimeState — mutable runtime state that MUST NOT live on frozen CONFIG
# ---------------------------------------------------------------------------

class RuntimeState:
    """Mutable runtime state, separate from the frozen CONFIG singleton.

    C1 FIX: Previously, ``/mode`` used ``object.__setattr__`` to mutate a
    frozen dataclass field.  That bypasses dataclass invariants and can
    cause subtle bugs.  All mutable runtime values now live here.
    """

    def __init__(self) -> None:
        import threading
        self._lock = threading.Lock()
        self._asset_universe: str = CONFIG.exchange.asset_universe
        self._strategy_mode: str = "balanced"
        self._live_mode: bool = False  # toggled by /golive CONFIRM
        self._auto_confirm_threshold: float = CONFIG.auto_confirm_threshold
        # Runtime override for the LIVE max-drawdown backstop. None => use the
        # configured CONFIG.risk.live_max_drawdown_pct. Set by an admin to
        # temporarily loosen (or tighten) the live drawdown cap WITHOUT a
        # redeploy — e.g. to keep testing live after the account has drawn down
        # past the default cap. Bounded hard in the setter so it can never be
        # disabled outright. Only consulted on LIVE; paper/backtest ignore it.
        self._live_drawdown_override_pct: float | None = None
        # Runtime override for the standard leverage (operator /leverage).
        # None => CONFIG.exchange.default_leverage (5x standard). Clamped
        # hard in the setter; consulted by LiveExecutor on every open.
        self._leverage_override: int | None = None
        # Runtime override for PAPER_AUTO_ACCEPT (the admin page). None =>
        # the configured value, read by `paper_auto_accept_in_force`.
        self._paper_auto_accept_override: bool | None = None
        # The operator's `/golive OFF`, held in memory AND on disk
        # (LIVE_SUSPENDED_FILE) so neither a restart nor a write that failed
        # re-arms what the operator turned off. See `live_suspended`.
        self._live_suspended_mem: bool = False

    @property
    def live_mode(self) -> bool:
        with self._lock:
            return self._live_mode

    @live_mode.setter
    def live_mode(self, value: bool) -> None:
        with self._lock:
            self._live_mode = value

    @classmethod
    def _live_suspended_path(cls):
        """Where `/golive OFF` is kept, anchored to the state directory."""
        from bot.utils.paths import state_path
        return state_path("data/live_suspended.json")

    @property
    def live_suspended(self) -> bool:
        """Has the operator turned live off (`/golive OFF`)?

        Read from memory and from disk, so a restart keeps it and a second
        process (api_bridge) reads the same answer. FAIL-CLOSED: a file that
        exists but cannot be read or parsed is suspended, because the safe
        reading of "did the operator turn live off?" is yes. Absent is no.
        """
        with self._lock:
            if self._live_suspended_mem:
                return True
        import json as _json
        try:
            raw = self._live_suspended_path().read_text(encoding="utf-8")
        except FileNotFoundError:
            return False
        except OSError:
            return True
        try:
            return _json.loads(raw).get("suspended") is not False
        except (ValueError, AttributeError):
            return True

    def set_live_suspended(self, value: bool, by: str = "") -> bool:
        """Turn the suspension on or off. Returns whether the change reached
        disk. Memory always takes it, so a failed write still holds until a
        restart, and the caller says which of the two happened."""
        import time as _time

        from bot.utils.atomic_write import atomic_write_json
        with self._lock:
            self._live_suspended_mem = bool(value)
        path = self._live_suspended_path()
        try:
            if value:
                atomic_write_json(path, {"suspended": True, "at": _time.time(), "by": str(by)})
            else:
                path.unlink(missing_ok=True)
            return True
        except OSError:
            return False

    @property
    def asset_universe(self) -> str:
        with self._lock:
            return self._asset_universe

    @asset_universe.setter
    def asset_universe(self, value: str) -> None:
        if value not in ("all_markets", "all", "solana", "stocks", "hybrid", "metals",
                         "commodities", "etfs", "pre_ipo", "tradfi"):
            raise ValueError(f"Invalid asset universe: {value!r}")
        with self._lock:
            self._asset_universe = value

    @property
    def strategy_mode(self) -> str:
        with self._lock:
            return self._strategy_mode

    @strategy_mode.setter
    def strategy_mode(self, value: str) -> None:
        valid = ("defensive", "balanced", "aggressive", "manual")
        if value not in valid:
            raise ValueError(f"Invalid strategy mode: {value!r}")
        with self._lock:
            self._strategy_mode = value

    @property
    def auto_confirm_threshold(self) -> float:
        with self._lock:
            return self._auto_confirm_threshold

    @auto_confirm_threshold.setter
    def auto_confirm_threshold(self, value: float) -> None:
        with self._lock:
            self._auto_confirm_threshold = max(0.0, min(1.0, value))

    # Hard bounds for the operator leverage override: the ceiling is a real
    # backstop — no runtime command can push standard leverage past 20x.
    LEVERAGE_OVERRIDE_MIN = 1
    LEVERAGE_OVERRIDE_MAX = 20

    @property
    def leverage_override(self):
        with self._lock:
            return self._leverage_override

    @leverage_override.setter
    def leverage_override(self, value) -> None:
        with self._lock:
            if value is None:
                self._leverage_override = None
                return
            v = int(value)
            self._leverage_override = max(self.LEVERAGE_OVERRIDE_MIN,
                                          min(self.LEVERAGE_OVERRIDE_MAX, v))

    # Hard bounds for the live drawdown override. The ceiling is a real
    # backstop: no operator command can push the live drawdown cap past this,
    # so the account can never be left with the drawdown breaker effectively
    # disabled. The floor allows tightening below the default if desired.
    LIVE_DRAWDOWN_OVERRIDE_MIN = 1.0
    LIVE_DRAWDOWN_OVERRIDE_MAX = 30.0

    @property
    def live_drawdown_override_pct(self) -> float | None:
        with self._lock:
            return self._live_drawdown_override_pct

    @live_drawdown_override_pct.setter
    def live_drawdown_override_pct(self, value: float | None) -> None:
        with self._lock:
            if value is None:
                self._live_drawdown_override_pct = None
                return
            self._live_drawdown_override_pct = max(
                self.LIVE_DRAWDOWN_OVERRIDE_MIN,
                min(self.LIVE_DRAWDOWN_OVERRIDE_MAX, float(value)))

    def clear_live_drawdown_override(self) -> None:
        """Revert the live drawdown cap to the configured default."""
        with self._lock:
            self._live_drawdown_override_pct = None

    @property
    def paper_auto_accept_override(self) -> bool | None:
        with self._lock:
            return self._paper_auto_accept_override

    @paper_auto_accept_override.setter
    def paper_auto_accept_override(self, value: bool | None) -> None:
        with self._lock:
            self._paper_auto_accept_override = None if value is None else bool(value)

    def paper_auto_accept_in_force(self, configured: bool) -> bool:
        """The one reading of "is paper auto-accept on": the override when an
        operator set one, else ``configured`` (the caller's
        ``CONFIG.paper_auto_accept``, passed in so a test that stands in a
        config is still the config this answers from)."""
        with self._lock:
            o = self._paper_auto_accept_override
        return bool(configured) if o is None else o


RUNTIME = RuntimeState()

# The testnet book (internal review 2026-10-24) is not a field here. These
# fields stay the live values. bot/core/testnet_book.py is the reading that
# selects B1v and the hourly overrides on a venue testnet, or on a paper
# process that sets TESTNET_BOOK_PROFILE. A live mainnet process does not
# consult it. docs/TESTNET_SETTINGS.md says how to revert.
