"""
RUNECLAW — nightly LLM self-audit (advisory only, human merge gate).

Once a night the bot reads its own evidence — recent closed trades, the
shadow book's per-gate price tags, governor/throttle state — and asks the
LLM: "given THIS, which of the allowlisted knobs would you turn?" Every
proposal is then MEASURED on a frozen benchmark before the operator sees
it: the report that lands in Telegram carries the rationale, the measured
delta, and the exact env diff to apply.

Nothing is ever applied automatically. The audit cannot invent knobs (a
fixed allowlist with type/bounds validation), cannot exceed bounds, and
cannot skip measurement — an unmeasured proposal is reported as such and
marked NOT VERIFIED. The human is the merge gate, exactly like a PR.

Cost/safety posture: runs at a configured quiet hour, at most once per
~24h (persisted stamp survives restarts), skips silently when no LLM is
configured, caps proposals, runs benchmark subprocesses sequentially, and
every stage fails open — a broken audit can never touch trading.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess  # nosec B404 — fixed argv, no shell, own runner module
import sys
import time
from typing import Any, Callable, Optional

from bot.core.shadow_book import MIN_GATE_TRADES

# The governor's status words, imported rather than re-spelled: a second copy
# of a status word is a second answer about what the engine is doing, and two
# of these decide whether this card may print a multiplier at all.
from bot.risk.live_perf_gate import OFF as OFF_STATUS
from bot.risk.live_perf_gate import OK as OK_STATUS
from bot.risk.live_perf_gate import PAUSE as PAUSE_STATUS
from bot.risk.live_perf_gate import REDUCE as REDUCE_STATUS
from bot.risk.live_perf_gate import WARMUP as WARMUP_STATUS
from bot.utils.atomic_write import atomic_write_json

logger = logging.getLogger(__name__)

_STATE_DIR = os.environ.get("RUNECLAW_STATE_DIR", "data")
DEFAULT_STATE_FILE = os.path.join(_STATE_DIR, "self_audit_state.json")

_MIN_INTERVAL_SEC = 20 * 3600.0   # once a night, restart-proof
# The least time between two SCHEDULED attempts. `last_run_ts` is written only
# by a run that finished, so a run that failed (the model refusing, a 529, a
# timeout) left the audit due on the next tick, and the next: driven, 40 ticks
# inside the configured hour made 40 LLM calls. A failed night now retries at
# most every 15 minutes, which inside the one-hour window is at most four
# attempts. Stored beside `last_run_ts` for the reason that stamp is: a bot
# that restarts inside the hour (a redeploy, a crash loop) would otherwise
# start counting again from nothing.
_RETRY_AFTER_SEC = 15 * 60.0
_BACKTEST_TIMEOUT_SEC = 900.0     # per benchmark run

# The ONLY knobs the audit may propose. Everything else the LLM suggests
# is dropped at validation. Bounds are deliberately tighter than the
# config's own env bounds — the audit proposes tweaks, not regime changes.
ALLOWED_FLAGS: dict[str, dict[str, Any]] = {
    "EQUITY_THROTTLE_ENABLED": {"type": "bool"},
    "ENTRY_TIMING_ENABLED": {"type": "bool"},
    "STRUCTURE_TRAIL_ENABLED": {"type": "bool"},
    "CANDLE_ENTRY_VETO_ENABLED": {"type": "bool"},
    "REENTRY_COOLDOWN_SECONDS": {"type": "float", "min": 0, "max": 14400},
    "TREND_UP_SIZE_MULT": {"type": "float", "min": 0.3, "max": 1.2},
    "LIVE_PERF_REDUCE_WINRATE": {"type": "float", "min": 0.25, "max": 0.55},
    "LIVE_PERF_REDUCE_MULT": {"type": "float", "min": 0.25, "max": 0.75},
    # PERCENT of price, the unit `config.py` declares
    # (`_env_float_bounded("VOLATILITY_GUARD_ATR_PCT", 7.0, 0.1, 100.0)`) and
    # the risk engine's check #16 compares (`atr / entry * 100 > guard`). This
    # row read `0.03..0.15` -- a FRACTION -- so on 2026-09-27 the model's
    # `0.03` passed validation, the benchmark run refused every entry (0.03%
    # of price is under any candle's range), and the card painted the
    # zero-trade run red as "measured +0.00% (-0.97pp)"; a proposal of `5`,
    # in the unit the flag reads, would have been DROPPED as out of range.
    # The shipped default sits inside this range and the range inside the
    # config's own bounds, and a test derives both for every float row.
    # 3..15 covers the grid the frozen benchmark measured (4.5..7.0, see
    # docs/FROZEN_BENCHMARK.md) with room above; the meme floor is 10.
    "VOLATILITY_GUARD_ATR_PCT": {"type": "float", "min": 3, "max": 15},
    "SYMBOL_LOSS_STREAK_THRESHOLD": {"type": "float", "min": 2, "max": 6},
    # Liquidity-guard knobs (order_flow): the audit found these measured
    # nightly but untunable by the self-audit. The executor's spread ceiling
    # DERIVES from OF_MAX_SPREAD_BPS (2x) unless overridden, so proposing a
    # tighter/looser guard moves both layers coherently.
    "OF_MAX_SPREAD_BPS": {"type": "float", "min": 10, "max": 200},
    "OF_MIN_DEPTH_USD": {"type": "float", "min": 500, "max": 50_000},
}

#: WHAT EACH ALLOWLISTED FLAG CONTROLS, and which way loosens it. Sent to the
#: model beside the bounds. It was given a name, bounds and the value in
#: force, and nothing saying what the value IS: on 2026-10-14 it proposed
#: VOLATILITY_GUARD_ATR_PCT=15 under "ATR at 7.0% — a low read … warrants
#: raising the guard". The 7.0 was the guard's own threshold, read as a
#: market reading the evidence never carried, and raising that threshold
#: admits MORE volatile entries, so "raising the guard" loosened it during a
#: losing window. Pinned two ways against ALLOWED_FLAGS by
#: tests/test_the_audit_is_told_the_values_in_force.py.
FLAG_MEANINGS: dict[str, str] = {
    "EQUITY_THROTTLE_ENABLED": (
        "on scales position size down as the rolling profit factor of recent "
        "closes falls (never up, never to zero); off leaves size alone; "
        "turning it on tightens"),
    "ENTRY_TIMING_ENABLED": (
        "on makes a qualified idea wait for a confirmed lower-timeframe turn "
        "before it executes, and drop if its stop is touched first; fewer, "
        "later entries; turning it on tightens"),
    "STRUCTURE_TRAIL_ENABLED": (
        "on adds a swing-low ratchet to the trailing stop; measured inert "
        "under the current trail settings; turning it on tightens"),
    "CANDLE_ENTRY_VETO_ENABLED": (
        "on skips a pullback limit entry when the last closed candle is a "
        "strong reversal pattern against the trade; turning it on tightens"),
    "REENTRY_COOLDOWN_SECONDS": (
        "seconds after a symbol's last real fill before a fresh entry on that "
        "symbol is allowed; raising it tightens, 0 turns it off"),
    "TREND_UP_SIZE_MULT": (
        "position size multiplier in the TREND_UP regime only; raising it "
        "takes larger positions there (loosens)"),
    "LIVE_PERF_REDUCE_WINRATE": (
        "the live governor's win-rate threshold (a fraction) at or below which "
        "it cuts size; raising it cuts size sooner (tightens)"),
    "LIVE_PERF_REDUCE_MULT": (
        "the size multiplier the live governor applies while cutting size; "
        "raising it cuts less (loosens)"),
    "VOLATILITY_GUARD_ATR_PCT": (
        "the threshold, in percent of price, above which an entry's ATR is "
        "refused; it is a setting, not a reading of current volatility; "
        "raising it admits more volatile entries (loosens)"),
    "SYMBOL_LOSS_STREAK_THRESHOLD": (
        "consecutive losses on one symbol before that symbol is benched for a "
        "long cooldown; raising it benches later (loosens)"),
    "OF_MAX_SPREAD_BPS": (
        "the widest bid-ask spread, in basis points, at which an entry is "
        "allowed; raising it admits wider spreads (loosens)"),
    "OF_MIN_DEPTH_USD": (
        "the floor, in dollars, of the top-of-book depth an entry needs "
        "(scaled up with position size); raising it demands deeper books "
        "(tightens)"),
}


#: WHICH WAY EACH FLAG MOVES THE GUARD when it is RAISED (a figure) or
#: turned ON (a switch). The card computes every proposal's direction from
#: this and the value in force, and prints it; it no longer rests on the
#: model's sentence. On 2026-10-15 the card printed LIVE_PERF_REDUCE_WINRATE
#: =0.35 (in force: 0.4) under "raising it cuts size sooner (tightens)": the
#: model had copied the flag's meaning while proposing to LOWER it, so a
#: proposal that loosened the governor during a 28%-win window went out
#: labelled as tightening it. The prompt already asked a loosening proposal
#: to say so; nothing checked. The words in FLAG_MEANINGS are pinned to this
#: table by tests/test_the_audit_card_says_which_way_a_change_moves.py, so
#: the model and the card cannot be told two directions.
FLAG_UP_DIRECTION: dict[str, str] = {
    "EQUITY_THROTTLE_ENABLED": "tightens",
    "ENTRY_TIMING_ENABLED": "tightens",
    "STRUCTURE_TRAIL_ENABLED": "tightens",
    "CANDLE_ENTRY_VETO_ENABLED": "tightens",
    "REENTRY_COOLDOWN_SECONDS": "tightens",
    "TREND_UP_SIZE_MULT": "loosens",
    "LIVE_PERF_REDUCE_WINRATE": "tightens",
    "LIVE_PERF_REDUCE_MULT": "loosens",
    "VOLATILITY_GUARD_ATR_PCT": "loosens",
    "SYMBOL_LOSS_STREAK_THRESHOLD": "loosens",
    "OF_MAX_SPREAD_BPS": "loosens",
    "OF_MIN_DEPTH_USD": "tightens",
}

_ON_WORDS = ("1", "true", "yes", "on")


def proposal_direction(flag: str, value: Any,
                       current: Optional[str]) -> Optional[dict]:
    """Which way a proposal moves its flag from the value in force, and
    whether that tightens or loosens it. Computed from FLAG_UP_DIRECTION,
    never read off the rationale.

    ``None`` when there is no direction to state: an unknown flag, or a value
    equal to the one in force. ``{"move": None, "effect": None}`` when the
    value in force could not be read: the direction is unknown, and the card
    says that rather than guessing from the proposal alone.
    """
    up = FLAG_UP_DIRECTION.get(flag)
    spec = ALLOWED_FLAGS.get(flag)
    if up is None or spec is None:
        return None
    if current is None:
        return {"move": None, "effect": None}
    try:
        if spec["type"] == "bool":
            new_on = str(value).strip().lower() in _ON_WORDS
            cur_on = str(current).strip().lower() in _ON_WORDS
            if new_on == cur_on:
                return None
            raised = new_on
            move = "turns it on" if new_on else "turns it off"
        else:
            new, cur = float(value), float(current)
            if abs(new - cur) < 1e-12:
                return None
            raised = new > cur
            move = f"{'raises' if raised else 'lowers'} it {current} \u2192 {value}"
    except (TypeError, ValueError):
        return {"move": None, "effect": None}
    effect = up if raised else ("loosens" if up == "tightens" else "tightens")
    return {"move": move, "effect": effect}


def direction_line(flag: str, value: Any, current: Optional[str],
                   rationale: str = "") -> Optional[str]:
    """The card's line saying which way a proposal moves the guard, printed
    above the model's rationale, and a second one when that rationale claims
    the opposite direction."""
    d = proposal_direction(flag, value, current)
    if d is None:
        return None
    if d["effect"] is None:
        return ("Direction: <b>unknown</b> \u2014 the value in force could not "
                "be read, so whether this tightens or loosens is not known.")
    icon = "\U0001f513" if d["effect"] == "loosens" else "\U0001f512"
    line = f"{icon} This {d['move']}: it <b>{d['effect'].upper()}</b> the guard."
    said = str(rationale or "").lower()
    claims_tight = "tighten" in said and "loosen" not in said
    claims_loose = "loosen" in said and "tighten" not in said
    if (d["effect"] == "loosens" and claims_tight) or (
            d["effect"] == "tightens" and claims_loose):
        line += (f"\n  \u26a0\ufe0f The rationale below calls it "
                 f"{'tightening' if claims_tight else 'loosening'}; "
                 f"the change {d['effect']} it.")
    return line


def flag_bounds() -> dict[str, dict[str, Any]]:
    """What the model is told about each allowlisted flag: its type, its
    bounds and what it means (FLAG_MEANINGS)."""
    out: dict[str, dict[str, Any]] = {}
    for k, v in ALLOWED_FLAGS.items():
        b: dict[str, Any] = ({"type": "bool"} if v["type"] == "bool" else
                             {"type": "number", "min": v["min"], "max": v["max"]})
        b["means"] = FLAG_MEANINGS[k]
        out[k] = b
    return out


#: FLAGS THE FROZEN BENCHMARK CANNOT EXERCISE, with the reason. This is a
#: fact about the HARNESS, not about the flag: the backtest never constructs
#: the object these live on, so no dataset, no window and no night will ever
#: return anything but the baseline for them.
#:
#: Live, 2026-09-14, both proposals on the card came back with the same
#: sentence — "this benchmark returned the baseline's figures unchanged, so it
#: did not exercise the change" — and it meant two different things.
#: SYMBOL_LOSS_STREAK_THRESHOLD IS on the benchmark path (backtest/engine.py
#: reads it) and the dataset simply never built a three-loss streak; another
#: dataset could distinguish it. OF_MAX_SPREAD_BPS is not on the path at all:
#: `backtest/engine.py` sets `order_flow = None` unless
#: `use_recorded_order_flow`, `run_benchmark` never passes that flag, and even
#: switched on, `RecordedOrderFlow` reads no spread and no depth. The operator
#: reading "did not exercise the change" waits for a night that cannot come.
#:
#: These two were ADDED to ALLOWED_FLAGS because "the audit found these
#: measured nightly but untunable by the self-audit" — true in live, where
#: the env var reaches OrderFlowConfig in the running analyzer. Nobody asked
#: whether the MEASURING harness could exercise them. Membership in the
#: proposal list is not membership in what the benchmark can measure.
#:
#: Pinned by tests/test_self_audit_says_not_measurable_apart_from_not_distinguished.py,
#: which checks the structural claim against the backtest source so this table
#: cannot drift from the code in either direction.
BENCHMARK_BLIND: dict[str, str] = {
    "OF_MAX_SPREAD_BPS": (
        "the backtest never constructs OrderFlowConfig — its order_flow is "
        "None unless --use-recorded-order-flow, which the benchmark runner "
        "does not pass, and RecordedOrderFlow reads no spread"),
    "OF_MIN_DEPTH_USD": (
        "the backtest never constructs OrderFlowConfig, and RecordedOrderFlow "
        "reads no depth"),
}

_SYSTEM_PROMPT = """You are the nightly self-audit of RUNECLAW, a live \
crypto perpetuals trading bot. You receive the bot's own recent evidence \
and may propose changes ONLY to the allowlisted environment flags given, \
within their bounds. Propose a change only when the evidence supports it; \
an empty list is a good answer. In the evidence, `null` means NOT MEASURED — \
never treat it as zero, and never infer a result from a figure that is null \
or from a summary carrying an `error` key. `summary.scored` is how many \
closes could be priced; when it is small or zero the record is too thin to \
support any proposal. `brain` is the LLM thesis engine's state at audit time \
and how long it has held (`degraded_seconds`) — not a per-close attribution. \
While `degraded`, entries are made by the rule engine, which these flags do \
not govern the same way, so weigh how much of the window fell inside that \
span before tuning the AI path off it; `null` means the brain state could \
not be read. `VALUES IN FORCE` is what each flag is set to now (its \
environment override, else the code default); a rationale that names a \
flag's current value names that one, and `null` there means it could not \
be read. A flag's value is a SETTING, never a market reading: the evidence \
carries no ATR, volatility, spread, depth or funding reading, so a rationale \
never states one. Each flag's `means` says what it controls and which \
direction loosens it; a proposal that loosens a guard says it loosens it. \
`symbol_loss_streaks` is the engine's own per-symbol counter, the figure \
SYMBOL_LOSS_STREAK_THRESHOLD is compared with (it resets to 0 when a symbol \
is benched, and a symbol not listed holds 0); a run you count in \
`closed_trades` is not that counter, and losses across different symbols \
are not one symbol's streak. \
Respond with STRICT JSON only — an array \
of at most {max_proposals} objects, no prose, no markdown fences:
[{{"flag": "<ALLOWLISTED_FLAG>", "value": <bool|number>, \
"rationale": "<one sentence tied to the evidence>"}}]"""


#: Where each allowlisted flag's value actually lives once CONFIG has
#: resolved it. Kept BESIDE the bounds rather than derived, because a flag
#: whose path nobody wrote is a flag whose no-op check silently stops
#: running — the exact failure this table exists to end. A missing or
#: unresolvable entry fails
#: tests/test_self_audit_reports_what_it_measured.py, so the table cannot
#: quietly fall behind ALLOWED_FLAGS.
FLAG_CONFIG_PATHS: dict[str, str] = {
    "EQUITY_THROTTLE_ENABLED": "risk.equity_throttle_enabled",
    "ENTRY_TIMING_ENABLED": "execution.entry_timing_enabled",
    "STRUCTURE_TRAIL_ENABLED": "trailing.structure_trail_enabled",
    "CANDLE_ENTRY_VETO_ENABLED": "analyzer.candle_entry_veto_enabled",
    "REENTRY_COOLDOWN_SECONDS": "risk.reentry_cooldown_seconds",
    "TREND_UP_SIZE_MULT": "risk.trend_up_size_mult",
    "LIVE_PERF_REDUCE_WINRATE": "risk.live_perf_reduce_winrate",
    "LIVE_PERF_REDUCE_MULT": "risk.live_perf_reduce_mult",
    "VOLATILITY_GUARD_ATR_PCT": "risk.volatility_guard_atr_pct",
    "SYMBOL_LOSS_STREAK_THRESHOLD": "risk.symbol_loss_streak_threshold",
    "OF_MAX_SPREAD_BPS": "order_flow:max_spread_bps",
    "OF_MIN_DEPTH_USD": "order_flow:min_top_depth_usd",
}


def effective_value(flag: str, env: Optional[dict] = None):
    """The value in force for ``flag``: env if set, else CONFIG's resolved one.

    Returns ``None`` when neither can be read — and that is a real third
    state, not a stand-in for "unset". An unreadable current value means the
    no-op check cannot be made, so the proposal is allowed through and
    measured rather than dropped on a comparison nobody performed.
    """
    if env:
        raw = env.get(flag)
        if raw is not None and str(raw).strip() != "":
            return str(raw).strip()
    path = FLAG_CONFIG_PATHS.get(flag)
    if not path:
        return None
    # The two liquidity knobs are NOT on CONFIG. OrderFlowConfig lives in
    # bot/core/order_flow.py and is constructed per-analyzer rather than held
    # as a singleton, so the value in force is what a fresh construction reads
    # from the environment — which is exactly what the analyzer got.
    if path.startswith("order_flow:"):
        try:
            from bot.core.order_flow import OrderFlowConfig
            return getattr(OrderFlowConfig(), path.split(":", 1)[1])
        except Exception:
            return None
    try:
        from bot.config import CONFIG
        node: Any = CONFIG
        for part in path.split("."):
            node = getattr(node, part)
        return node
    except Exception:
        return None


def _same_value(current: Any, norm: str, kind: str) -> bool:
    """Compare a live config value with a normalised proposal string."""
    try:
        if kind == "bool":
            if isinstance(current, bool):
                return ("1" if current else "0") == norm
            return str(current).strip().lower() in (
                ("1", "true", "yes", "on") if norm == "1"
                else ("0", "false", "no", "off"))
        return abs(float(current) - float(norm)) < 1e-9
    except Exception:
        # Unreadable is not "different". Saying they differ would let a
        # genuine no-op through on a failed comparison; saying they match
        # would drop a real proposal. Neither is safe to assert, so the
        # caller treats None-ish as "could not check" and measures it.
        return False


def values_in_force(env: Optional[dict] = None) -> dict[str, Optional[str]]:
    """Every allowlisted flag's value in force, spelled as the card spells it
    (`_current_text`): the env override, else the code default; ``None`` for
    a value that could not be read."""
    return {k: _current_text(effective_value(k, env)) for k in ALLOWED_FLAGS}


def audit_user_prompt(bounds: dict, evidence: dict,
                      env: Optional[dict] = None) -> str:
    """The audit's user prompt.

    IT CARRIES THE VALUE IN FORCE OF EVERY FLAG. It sent the environment's
    overrides alone ("unset = default"), so a flag at its code default was a
    flag whose setting the model was never told. On 2026-10-13 it proposed
    OF_MAX_SPREAD_BPS=120 under "Raised from 70 to 120 bps" while the card
    printed `in force: 50`: the 50 is the order-flow default, which no
    environment variable named, and the 70 was the model's own invention,
    printed on the card as its reasoning.
    """
    if env is None:
        env = {k: os.environ.get(k) for k in ALLOWED_FLAGS}
    return ("ALLOWLISTED FLAGS AND BOUNDS:\n"
            + json.dumps(bounds, indent=1)
            + "\n\nVALUES IN FORCE (environment override, else the code default; "
              "null = could not be read):\n"
            + json.dumps(values_in_force(env))
            + "\n\nEVIDENCE:\n" + json.dumps(evidence, default=str)[:12000])


def _current_text(cur: Any) -> Optional[str]:
    """The value in force, spelled for the card: ``None`` stays ``None`` (a
    read that failed prints as unread), a bool is ``on``/``off``, a figure is
    its shortest spelling (``50.0`` -> ``50``), anything else is its text."""
    if cur is None:
        return None
    if isinstance(cur, bool):
        return "on" if cur else "off"
    try:
        return f"{float(cur):g}"
    except (TypeError, ValueError):
        return str(cur)


def _zero_trades(measured: dict) -> bool:
    """True only for a run that REPORTED a trade count of zero. An absent
    count is unread, not zero, and is not this."""
    t = measured.get("trades")
    if t is None:
        return False
    try:
        return int(t) == 0
    except (TypeError, ValueError):
        return False


def validate_proposals(raw: Optional[list], current_env: Optional[dict] = None,
                       max_proposals: int = 2) -> list[dict]:
    """Filter LLM proposals to allowlisted flags with in-bounds values.

    Drops: unknown flags, wrong types, out-of-bounds values, duplicates,
    and no-ops (value equals the current env setting when provided).
    Pure — no I/O — so the gate is unit-testable.

    ``None`` (the parser could not read the reply) yields ``[]`` here, same as
    an empty array — the two are indistinguishable to a VALIDATOR and should
    be. They are told apart one layer up, where the difference is reported:
    see `no_change_verdict`."""
    out: list[dict] = []
    seen: set[str] = set()
    env = current_env if current_env is not None else {}
    for p in (raw or []):
        try:
            flag = str(p.get("flag", "")).strip().upper()
            spec = ALLOWED_FLAGS.get(flag)
            if spec is None or flag in seen:
                continue
            value = p.get("value")
            if spec["type"] == "bool":
                if not isinstance(value, bool):
                    continue
                norm = "1" if value else "0"
            else:
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    continue
                v = float(value)
                if not (spec["min"] <= v <= spec["max"]):
                    continue
                norm = f"{v:g}"
            # NO-OP CHECK, against the value actually IN FORCE.
            #
            # This used to read `os.environ` alone, so a flag left at its
            # code default had `env.get(flag) is None` and skipped the check
            # entirely. On 2026-08-31 the audit proposed
            # SYMBOL_LOSS_STREAK_THRESHOLD=3 — which config.py:431 already
            # defaults to — measured no change, and printed
            # "⬜ measured +3.14% (+0.00pp vs baseline)" under a rationale
            # promising it would "raise win rate toward 0.50". A change that
            # is not a change, reported as one that was tried and did not
            # help.
            #
            # Absent from the environment is not absent from the CONFIG. The
            # comparison is against the resolved value now.
            cur = effective_value(flag, env)
            if cur is not None and _same_value(cur, norm, spec["type"]):
                continue  # no-op
            seen.add(flag)
            # THE VALUE IN FORCE TRAVELS WITH THE PROPOSAL. The card used to
            # print `OF_MAX_SPREAD_BPS=100` under a rationale reading
            # "tighten the spread guard", and nothing on it said the guard
            # was at 50: the operator could not see that the proposal
            # LOOSENED the knob its own sentence promised to tighten. `None`
            # is a read that failed and prints as unread, never as a figure.
            out.append({"flag": flag, "value": norm,
                        "rationale": str(p.get("rationale", ""))[:240],
                        "current": _current_text(cur)})
            if len(out) >= max_proposals:
                break
        except Exception:
            continue
    return out


def parse_llm_json(text: str) -> Optional[list]:
    """Extract the first JSON array from an LLM response, tolerating
    markdown fences and surrounding prose.

    ``None`` WHEN IT COULD NOT BE READ; ``[]`` only for a reply that really did
    carry an empty array. It used to answer ``[]`` for both, and the whole
    chain downstream reads an empty proposal list as *the model reviewed the
    evidence and endorsed the configuration* — so a truncated reply, a refusal,
    a rate-limit stub, or two paragraphs of prose all became an endorsement of
    a live trading config. The parser cannot tell "I would change nothing" from
    "I would set LIVE_PERF_REDUCE_MULT to 0.4" once neither is JSON, and it
    must not pick the reassuring one.
    """
    try:
        m = re.search(r"\[.*\]", text or "", re.DOTALL)
        if not m:
            return None
        data = json.loads(m.group(0))
        # `else None` IS UNREACHABLE AS WRITTEN, and saying so beats leaving
        # the next reader to write a test for it. `m.group(0)` always starts
        # `[` and ends `]`, so anything `json.loads` accepts from it is a
        # list; a non-list reply lands on the `not m` return or in the
        # handler below. Kept as an invariant on the regex rather than
        # deleted — it is the line that would matter the day the pattern
        # widens. Round 16's mutation of it survived for this reason, not
        # for want of a test.
        return data if isinstance(data, list) else None
    except Exception:
        return None


#: `render_report`'s `parsed` argument has THREE meaningful inputs (None, [],
#: a non-empty list), so its default cannot be any of them. Omitting it means
#: "an older caller that does not carry the reply".
_NO_REPLY_GIVEN: Any = object()

#: Below this many PRICED closes the live window cannot support a verdict in
#: either direction. It bounds the ENDORSEMENT, not the proposal — the model is
#: still shown a thin record (and told, in the system prompt, that a small
#: `scored` is too thin to propose from); what it must not produce is a card
#: reading "the evidence supports the current configuration" off four trades.
_MIN_SCORED_FOR_A_VERDICT = 10


#: The governor knobs this report may propose, and which branch of the
#: governor each one is REACHED through. `LIVE_PERF_REDUCE_MULT` is the size
#: applied in the REDUCE branch and is reached nowhere else: in PAUSE the
#: multiplier is 0.0, in WARMUP and OFF nothing is applied, and changing it
#: in any of those changes nothing at all. `LIVE_PERF_REDUCE_WINRATE` is the
#: bar that decides ENTRY to that branch — and it sits in an `or net < 0`, so
#: on a net-negative window the branch is entered whatever the bar says.
#: Neither of those is a thing a reader can work out from the card's live
#: window, which is a different span; both are things `governor_verdict` can
#: simply be asked.
_GOVERNOR_FLAGS = {
    "LIVE_PERF_REDUCE_WINRATE": "reduce_winrate",
    "LIVE_PERF_REDUCE_MULT": "reduce_mult",
}


def governor_line(gov: Optional[dict]) -> str:
    """The card's one line about the live-performance governor.

    It is on the card because the card ENDS by telling a human to apply a
    change to this governor's knobs, and whether such a change does anything
    is decided by the branch this line names. The state was already gathered
    and gathered only for the model: `render_report` printed no governor line
    at all, so the reader being instructed could not see it.

    Absent is not OFF. A payload with no governor key is a build or an engine
    that did not report one; OFF is a switch somebody set. They get different
    sentences because they call for different actions.
    """
    if gov is None:
        return ("Governor: <b>could not be read</b> — no status, multiplier "
                "or window is shown because none was measured.")
    status = str(gov.get("status") or "")
    win = gov.get("window")
    span = (f"its own window: last {int(win)} closes"
            if isinstance(win, (int, float)) and win else
            "its own window: not reported")
    if gov.get("cleared_at") is not None:
        # After a manual clear the governor scores only the closes since it
        # (`clear_governor_pause`), a different span from the last N closes of
        # the record, and the span belongs with the figure.
        span += " since its pause was cleared by hand"
    if status == OFF_STATUS:
        return ("Governor: <b>OFF</b> — switched off, so nothing it scores "
                "reaches sizing.")
    if status == WARMUP_STATUS:
        # `samples` absent is not a window of zero closes: the honesty gate
        # flagged the first draft's `.get('samples', 0) or 0` here, on the one
        # branch whose whole subject is how few closes there are.
        n = gov.get("samples")
        counted = (f"{int(n)} closes" if isinstance(n, (int, float))
                   and not isinstance(n, bool) else "an unreported count")
        return (f"Governor: <b>WARMUP</b> — {counted} in {span}; below the "
                "sample floor it fails open and measures nothing.")
    if status not in (OK_STATUS, REDUCE_STATUS, PAUSE_STATUS):
        return ("Governor: <b>status not recognised</b> — treat the proposals "
                "below as unchecked against it.")
    mult = gov.get("multiplier")
    wr, net = gov.get("win_rate"), gov.get("net_pnl")
    return (f"Governor: <b>{status}</b> — size "
            + (f"\u00d7{float(mult):.2f}" if mult is not None else "\u00d7—")
            + f" \u00b7 {span}"
            + (f" \u00b7 win {float(wr)*100:.0f}%" if wr is not None else "")
            + (f" \u00b7 net ${float(net):,.2f}" if net is not None else ""))


def proposal_binding(flag: str, value: Any,
                     inputs: Optional[dict]) -> Optional[str]:
    """Whether a governor knob would change anything on the LIVE window.

    A MEASUREMENT, not a reading of the reasoning: `governor_verdict` is run
    twice over the governor's own window — once as configured, once with this
    candidate substituted — and the two multipliers are compared. That is only
    honest while the branch has one definition, which is why it is a leaf
    (`bot/risk/live_perf_gate.py`) both the engine and this report ask.

    `None` for a flag that is not a governor knob: the question does not
    apply, and a row that always prints something trains the reader past it.
    The benchmark's own verdict answers a different question — whether the
    DATASET reached the condition — and cannot stand in for this one.
    """
    key = _GOVERNOR_FLAGS.get(flag)
    if key is None:
        return None
    if not inputs:
        return ("\u21b3 binding not checked — the governor's own window was "
                "not read, so whether this changes anything is unknown.")
    try:
        from bot.risk.live_perf_gate import governor_verdict
        now_mult, now_status = governor_verdict(**inputs)
        after_mult, _ = governor_verdict(**{**inputs, key: float(value)})
    except Exception:
        return ("\u21b3 binding not checked — the governor's window could "
                "not be re-scored with this value.")
    # A MULTIPLIER IS ONLY A FIGURE WHILE SOMETHING APPLIES IT, and the first
    # draft of this very function printed "size stays x0.00" under a governor
    # reading OFF — a number quoted where nothing uses it, and the one number
    # a reader takes as "sizing is stopped" when OFF means the opposite. The
    # states that apply nothing say so instead of quoting one.
    if now_status == OFF_STATUS:
        return ("\u21b3 <b>changes nothing</b> — the governor is switched "
                "off, so neither the current value nor this one reaches "
                "sizing at all.")
    if now_status == WARMUP_STATUS:
        return ("\u21b3 <b>changes nothing yet</b> — the governor is below "
                "its sample floor, where it fails open and applies no "
                "multiplier of either value.")
    if now_mult != after_mult:
        line = (f"\u21b3 <b>binds</b> — on the governor's own window this "
                f"moves size \u00d7{now_mult:.2f} \u2192 \u00d7{after_mult:.2f}.")
        # A REDUCE multiplier is applied before the notional cap, which binds on
        # nearly every trade and takes it straight back unless the governor is
        # one of the reductions the policy lets tighten the cap. A PAUSE (x0)
        # refuses the trade, so the cap never gets to take that one back.
        from bot.risk.risk_engine import PRE_CAP_TIGHTENS_CAP
        if min(now_mult, after_mult) > 0 and "governor" not in PRE_CAP_TIGHTENS_CAP:
            line += (" Not on the order while the notional cap binds: the cap "
                     "takes the governor's reduction back (it is not in "
                     "<code>PRE_CAP_TIGHTENS_CAP</code>).")
        return line
    return (f"\u21b3 <b>changes nothing on the live window</b> — the "
            f"governor is in {now_status} and size stays "
            f"\u00d7{now_mult:.2f} with this applied. It may bind on a "
            f"different window; it does not bind on this one.")


def window_reading(summary: Optional[dict]) -> str:
    """What the live window actually says: unreadable / thin / losing / sound.

    Four, because the card had one. "No changes proposed — the evidence
    supports the current configuration" was the else-branch of `if not
    results:`, printed without consulting the summary computed twenty lines
    above it, so a live card carried that sentence directly under
    ``40 closes · win 28% · PF 0.4 · net $-26.86``.
    """
    s = summary or {}
    if s.get("error"):
        return "unreadable"
    n = s.get("n")
    if not n:
        return "thin"
    # `scored` absent is not `scored == 0`: an older record that never carried
    # the field has an unknown coverage, and unknown coverage cannot clear a
    # coverage floor.
    scored = s.get("scored")
    if scored is None or int(scored) < _MIN_SCORED_FOR_A_VERDICT:
        return "thin"
    pf, net = s.get("pf"), s.get("net_pnl")
    if pf is None and net is None:
        return "thin"
    # `is not None`, not falsiness, on both: a net of 0.0 is a measured
    # break-even and a PF of 0.0 is a window with no gross profit at all.
    if (net is not None and float(net) < 0) or \
            (pf is not None and float(pf) < 1.0):
        return "losing"
    return "sound"


#: Distinct from `None`. `None` is a shadow scoreboard that could not be READ;
#: this is a caller that never gathered one (an older build, or a render that
#: does not carry the evidence). Collapsing them would make an unreadable
#: scoreboard endorse the configuration, which is the defect one field over.
_GATES_NOT_GATHERED = object()


def established_gate(gates: Optional[dict]) -> Optional[tuple]:
    """The gate the shadow book has ESTABLISHED as eating edge, or ``None``.

    ONE READING, TWO READERS. `costliest_gate_line` computes it to decide what
    to print; `no_change_verdict` needs the same fact to decide whether "the
    evidence supports the current configuration" is a sentence it may say at
    all. A second copy of that judgement is a second answer about whether a
    gate is established — byte-identical on every fixture, and divergent on
    the first edit to either — which is the shape this module already records
    for maps, gates and thresholds.

    BOTH CONDITIONS, never the verdict alone: a row asserting `eating_edge`
    with no bound behind it is contradictory input, and every caller quotes
    the bound. `gate_report` never emits that pair; a stale cache or a
    hand-written row can.
    """
    if not gates:
        return None
    try:
        return next(((k, g) for k, g in gates.items()
                     if g.get("verdict") == "eating_edge"
                     and g.get("lower_r") is not None), None)
    except Exception:       # noqa: BLE001 - a junk cache is not a finding
        return None


def no_change_verdict(summary: Optional[dict], parsed: Any,
                      gates: Any = _GATES_NOT_GATHERED) -> str:
    """The sentence for a run that produced nothing to apply.

    FOUR OUTCOMES WHERE THERE WAS ONE, because "I proposed nothing", "I could
    not read my own answer", "everything I proposed was rejected before
    measurement" and "the record is too thin to say" are different events and
    only one of them is a pass.
    """
    if parsed is None:
        return ("⚠️ <b>The model's reply could not be read</b> as a "
                "proposal list — so nothing was proposed <i>and nothing was "
                "ruled out</i>. This is a failed audit, not a clean one; the "
                "configuration was not reviewed.")
    if parsed:
        # It DID propose. validate_proposals dropped every one.
        return (f"{len(parsed)} change(s) proposed and <b>all dropped before "
                "measurement</b> — not on the allowlist, outside its bounds, "
                "or already in force. Nothing was measured, so nothing here "
                "endorses the configuration in force.")
    reading = window_reading(summary)
    if reading == "unreadable":
        return ("No changes proposed — but the live window could not be read, "
                "so this is not a finding about the configuration.")
    if reading == "thin":
        return ("No changes proposed. The live record is too thin to support "
                "a verdict either way — this is neither a pass nor a failure.")
    if reading == "losing":
        # The case the old sentence was worst on, and the one it printed most.
        return ("No changes proposed — <b>this is not an endorsement</b>. The "
                "live window above is net-negative, and the audit reaches only "
                f"{len(ALLOWED_FLAGS)} allowlisted flags: finding nothing to "
                "turn among them rules out no cause outside them.")
    # THE ENDORSEMENT IS THE ONE SENTENCE HERE THAT THE LINE ABOVE IT CAN
    # FALSIFY. `costliest_gate_line` may have just named a gate whose whole
    # 95% per-trade interval clears zero — the shadow book's strongest
    # statement that a risk gate is costing money — and this sentence said the
    # evidence supports the configuration directly beneath it, because it
    # consulted `window_reading` and nothing else. Two claims, one card,
    # opposite directions, and the reassuring one had read less.
    #
    # It is reachable in the ORDINARY case rather than a corner: `RiskEngine`
    # can charge a refusal to 32 gate names and `ALLOWED_FLAGS` holds 12
    # knobs, so for most gates the model has nothing it is permitted to
    # propose. "Proposed nothing" is then a fact about the allow-list, not
    # about the gate.
    #
    # NO KNOB-BY-KNOB CLAIM. There is no gate -> flag map in this module and
    # inventing one would be the ten-of-eleven shape. What is true and
    # sufficient is the argument the `losing` branch above already makes: the
    # audit reaches only the allowlisted flags, so finding nothing to turn
    # among them rules out no cause outside them.
    est = established_gate(gates) if gates is not _GATES_NOT_GATHERED else None
    if est is not None:
        key, row = est
        lo = _num(row.get("lower_r"))
        # The bound is quoted only when it reads as a number. A row that
        # cleared `established_gate` carries a non-None `lower_r`, and a
        # non-None value is still not necessarily a float.
        bound = f" ({lo:+.2f}R/trade at the 95% lower bound)" if lo is not None else ""
        return ("No changes proposed — <b>this is not an endorsement</b>. The "
                f"shadow book has established <code>{key}</code> as eating "
                f"edge{bound}, and the audit reaches only {len(ALLOWED_FLAGS)} "
                "allowlisted flags: finding nothing to turn among them is not "
                "a finding about that gate.")
    if gates is None:
        # A read that failed, kept apart from a caller that gathered nothing.
        return ("No changes proposed — but the shadow scoreboard could not be "
                "read, so whether any risk gate is costing edge went "
                "unchecked. That half of the evidence is missing, not clean.")
    return ("No changes proposed — the evidence supports the current "
            "configuration. (An empty audit is a pass, not a failure.)")


def costliest_gate_line(gates: Optional[dict]) -> Optional[str]:
    """The shadow-book line, or ``None`` to print nothing.

    THE BAR USED TO BE `net_r > 0.5` ON A TOTAL. A live card read
    ``MTF_ALIGNMENT is the costliest gate (net +4.1R over 97 blocked trades)``
    — which is +0.042R per trade — and the operator's next move off that card
    is to loosen a risk gate on a live account. `shadow_book.gate_report` puts
    a 95% interval on the per-trade figure now; this reports which side of zero
    it clears, and says so plainly when it clears neither.

    AND THE TOTAL IT BOUNDED WAS AN ATTRIBUTION. Every shadow row is charged
    to the FIRST of its failed checks and `RiskEngine.evaluate` fails none of
    them early, so a trade that tripped three gates paid all of its R to
    whichever the engine reached first. Loosening that one places none of the
    trades another gate refused as well — so the R this line invites the
    operator to chase is `shadow_book.cause_state`'s SOLE subset, and the
    charged total is named beside it rather than standing in for it.

    It also names the highest-net_r gate that IS established when the top of
    the sort is not: "costliest" ranks by total, but only an established gate
    is one you can act on, and the two are not always the same row.
    """
    if gates is None:
        # Distinct from an empty ledger. Both used to render as silence, and
        # silence for a failed read is the composite card's version of zero.
        return ("Shadow book: <b>could not be read</b> — no gate scoreboard "
                "this run, so no gate is cleared or accused.")
    if not gates:
        return None            # a genuinely empty ledger has nothing to say
    try:
        top_key, top = next(iter(gates.items()))
        # `established_gate` is the one reading; see its docstring for why
        # both conditions are required and why it is not computed here twice.
        established = established_gate(gates)
    except Exception:
        return None
    if established is not None:
        key, g = established
        return (f"Shadow book: <code>{_clip_gate(key)}</code> is the costliest "
                f"gate ({_gate_stat(g)}, 95% lower bound after fees "
                f"{g['lower_r']:+.2f}R/trade)."
                f"{_unrecoverable_clause(g)}")
    net = _num(top.get("net_r"))
    if net is None or net <= 0:
        # Nothing at the top of the sort is blocking winners at all.
        return None
    sole_n, sole_net = _num(top.get("sole_n")), _num(top.get("sole_net_r"))
    # ABSENT IS NOT ZERO, and here the two have different causes and different
    # sentences. A row with no readable `sole_n` is a bot build that predates
    # this reading or a scan cache corrupt on that field — it does not say
    # none were blocked alone, it says nobody counted. A row saying 0 was
    # counted and found none. Both withhold the claim; only the second one is
    # a measurement, and telling an operator "none" off a field nobody wrote
    # is the shape this whole reading exists to remove.
    if sole_n is None:
        return (f"Shadow book: <code>{_clip_gate(top_key)}</code> tops the "
                f"scoreboard ({_charged_stat(top)}) — <b>not established</b>: "
                "this row records no readable count of how many of those "
                "trades the gate blocked alone, so none of that R is shown to "
                "be recoverable by loosening it. No gate is established as "
                "costing edge.")
    if sole_n <= 0:
        # THE DAY-ONE SENTENCE, and the one production sees first. A gate
        # every one of whose rows was co-blocked has a real charged total and
        # nothing recoverable behind it.
        return (f"Shadow book: <code>{_clip_gate(top_key)}</code> tops the "
                f"scoreboard ({_charged_stat(top)}) — but <b>no trade on "
                "record is marked as blocked by this gate alone</b>, so none "
                "of that R is known to be recoverable by loosening it. No "
                "gate is established as costing edge.")
    if sole_net is None or sole_net <= 0:
        # `is None` FIRST: `None <= 0` is a TypeError, and this comparison sits
        # outside the try above, so it would take the whole card down rather
        # than one line of it. That is the crash
        # `test_an_undistinguished_verdict_with_no_interval_does_not_crash`
        # was written for, one field over — and the first draft of this branch
        # had it. Beyond that, a recoverable total that does not net positive
        # is nothing to chase whatever the charged total says, and an
        # unreadable one is no claim either; the row above this one takes the
        # same view of `net_r`.
        return None
    lo, hi = _num(top.get("lower_r")), _num(top.get("upper_r"))
    if top.get("verdict") == "undistinguished" and lo is not None \
            and hi is not None:
        # BOTH ends, and both READ before either is printed. The lower one
        # alone is what a reader has to be handed to see that zero is inside
        # the interval; printing it without its partner invites the same "bar
        # cleared by two points" reading one level down. And a row claiming
        # this verdict with no interval on it is contradictory input — the
        # same pair `gate_report` never emits and a stale cache can, guarded
        # here for the same reason it is guarded above. Indexing it directly
        # would be a KeyError on the card rather than a wrong line on it.
        tail = (" — <b>not distinguishable from noise</b> (95% interval "
                f"after fees {lo:+.2f} to {hi:+.2f}R/trade)")
    elif sole_n < MIN_GATE_TRADES:
        # NO BOUND IS QUOTED HERE, deliberately. Three blocked trades that all
        # took profit at exactly +1.8R have a sample sd of 0 and therefore a
        # lower bound of +1.8R/trade — which reads as strong evidence and is an
        # artefact of the sample being degenerate. The first draft of this
        # function printed it beside the words "not distinguishable from
        # noise", which is a card contradicting itself in one sentence.
        # The count is the SOLE one, because that is the sample the bound
        # would have been computed over.
        tail = (f" — <b>not established</b>: {int(sole_n)} trade(s) blocked by "
                f"this gate alone, fewer than the {MIN_GATE_TRADES} needed to "
                "bound the per-trade figure")
    else:
        tail = (" — <b>not established</b>: no interval could be computed for "
                "the per-trade figure")
    # ORDER: figures, then what the record does or does not establish about
    # them, then what the charged total holds that is not theirs. A caveat
    # wedged between a figure and its verdict reads as part of the figure.
    return (f"Shadow book: <code>{_clip_gate(top_key)}</code> has the highest "
            f"recoverable net R ({_gate_stat(top)}){tail}."
            f"{_unrecoverable_clause(top)} No gate is established as "
            "costing edge.")


def _num(v: Any) -> Optional[float]:
    """A finite number, or ``None`` — never a substituted zero.

    The gate rows arrive through a JSON round-trip and, on the scan-cache path,
    out of a cache written by an older build. `float(x or 0)` on any of these
    fields turns a missing reading into a measured one, which is the defect
    this whole module is being repaired for.
    """
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and f not in (float("inf"), float("-inf")) else None


def _gate_stat(g: dict) -> str:
    """net + sample + the per-trade figure THE VERDICT ACTUALLY TURNS ON.

    That is the sole-cause subset — the trades the record shows this gate
    blocked alone — because `gate_report`'s interval and verdict are computed
    over exactly those, and a figure printed beside a verdict has to be the
    set the verdict judged. Quoting the charged total here is the mismatch the
    whole reading exists to remove: a colour earned on 14 trades against a
    number covering 23.

    Every field is `is None`-tested rather than coerced. The first draft read
    `float(g.get('net_r') or 0)` and interpolated `{g.get('n')}` raw — so a row
    missing its total rendered `net +0.0R`, a measured break-even, and a row
    missing its count rendered `over None blocked trades`. The honesty gate
    flagged both on the commit that introduced them, in the function written to
    stop this exact reading one level up.
    """
    net, n, avg = g.get("sole_net_r"), g.get("sole_n"), g.get("sole_avg_r")
    return ("net " + (f"{float(net):+.1f}R" if net is not None else "—")
            + " over " + (str(n) if n is not None else "?")
            + " trade(s) blocked by this gate alone · avg "
            + (f"{float(avg):+.3f}R/trade" if avg is not None else "—"))


def _charged_stat(g: dict) -> str:
    """The CHARGED partition, named as one. Same `is None` discipline.

    Kept rather than dropped: it is a real partition of the book — every
    closed row is charged to exactly one gate, so these totals sum — and it is
    the figure every earlier version of this card printed. It is never shown
    without the word "charged", because on its own it reads as what the gate
    blocked, which is the claim it cannot support.
    """
    net, n = g.get("net_r"), g.get("n")
    return ("charged " + (str(n) if n is not None else "?")
            + " trades, net "
            + (f"{float(net):+.1f}R" if net is not None else "—"))


def _unrecoverable_clause(g: dict) -> str:
    """What the charged total holds that loosening this gate would not place.

    Empty when the record has nothing to add — a gate whose every charged row
    is a sole cause needs no caveat, and a permanently-printed one trains the
    reader to stop reading it (the rule `/status`'s venue line and the scan
    budget's "not reached" row are both written to).
    """
    co, unk = _num(g.get("co_n")), _num(g.get("unknown_n"))
    parts = []
    if co is not None and co > 0:
        parts.append(f"{int(co)} more are charged to it but also failed "
                     "another gate, so loosening it would not have placed "
                     "them")
    if unk is not None and unk > 0:
        parts.append(f"{int(unk)} more are charged to it and the record "
                     "cannot say what else refused them")
    return (" " + "; ".join(parts) + ".") if parts else ""


def _clip_gate(key: Any) -> str:
    """`[:28]` with no marker. The 2026-08-31 card printed
    "LIQUIDITY: LIQUIDITY: spread" — 28 characters exactly, cut mid-name, and
    it read as a finished phrase so nothing said it had been cut. Gate keys are
    categories now (shadow_book.gate_category), so this rarely bites; when it
    does it says so."""
    g = str(key)
    return g if len(g) <= 28 else g[:27] + "…"


def _benchmark_root():
    """Where the frozen snapshots live. Resolved per call — they moved out from
    under the data/ symlink so they could be committed (see
    bot.backtest.snapshot.benchmark_root); the old path still resolves."""
    from bot.backtest.snapshot import benchmark_root
    return benchmark_root()


def _parse_metrics(stdout: str) -> dict:
    """Pull the runner's headline metrics out of its stdout."""
    out: dict[str, float] = {}
    pats = {"return_pct": r"Total Return:\s*([+-]?[\d.]+)%",
            "trades": r"Total Trades:\s*(\d+)",
            "pf": r"Profit Factor:\s*([\d.]+|inf)",
            "max_dd_pct": r"Max Drawdown:\s*([\d.]+)%"}
    for key, pat in pats.items():
        m = re.search(pat, stdout or "")
        if m:
            try:
                out[key] = float(m.group(1))
            except ValueError:
                pass
    return out


def run_benchmark(dataset: str, env_overrides: Optional[dict] = None) -> dict:
    """Run one frozen-benchmark backtest in a subprocess and return its
    headline metrics ({} on any failure). Blocking — callers off-load."""
    try:
        env = dict(os.environ)
        env.update({k: str(v) for k, v in (env_overrides or {}).items()})
        proc = subprocess.run(  # nosec B603 — fixed argv, no shell
            [sys.executable, "-m", "bot.backtest.runner",
             "--dataset", str(_benchmark_root() / dataset),
             "--honest"],
            capture_output=True, text=True, env=env,
            timeout=_BACKTEST_TIMEOUT_SEC)
        return _parse_metrics(proc.stdout)
    except Exception as exc:
        logger.warning("self-audit benchmark run failed: %s", exc)
        return {}


class SelfAudit:
    """Nightly evidence -> LLM proposals -> measured verdicts -> report."""

    def __init__(self, state_file: Optional[str] = None,
                 run_backtest: Optional[Callable[..., dict]] = None) -> None:
        self.state_file = state_file or DEFAULT_STATE_FILE
        self._run_backtest = run_backtest or run_benchmark
        self._running = False
        self._pending: list[dict] = []
        self._last_report: str = ""
        # The last scheduled attempt this process made, kept beside the one
        # on disk: a state file that cannot be written must not turn the
        # bound back into a call on every tick.
        self._last_attempt_ts: Optional[float] = None

    # ── persistence ───────────────────────────────────────────────
    def _load_state(self) -> dict:
        try:
            with open(self.state_file, encoding="utf-8") as f:
                return dict(json.load(f))
        except Exception:
            return {}

    def _save_state(self, state: dict) -> None:
        try:
            atomic_write_json(self.state_file, state, indent=None)
        except Exception as exc:
            logger.debug("self-audit state save failed: %s", exc)

    def last_report(self) -> str:
        if self._last_report:
            return self._last_report
        return str(self._load_state().get("last_report", ""))

    def drain_pending(self) -> list[dict]:
        out, self._pending = self._pending, []
        return out

    # ── scheduling ────────────────────────────────────────────────
    def due(self, now_ts: Optional[float] = None) -> bool:
        """True when the audit should run: inside the configured UTC hour
        and at least ~24h since the last run (persisted)."""
        from bot.config import CONFIG
        if not getattr(CONFIG, "self_audit_enabled", False) or self._running:
            return False
        now = float(now_ts if now_ts is not None else time.time())
        hour = int(time.gmtime(int(now)).tm_hour)
        if hour != int(getattr(CONFIG, "self_audit_hour_utc", 4)):
            return False
        state = self._load_state()
        last = float(state.get("last_run_ts", 0) or 0)
        if (now - last) < _MIN_INTERVAL_SEC:
            return False
        tried = [t for t in (_num(state.get("last_attempt_ts")),
                             self._last_attempt_ts) if t is not None]
        return not tried or (now - max(tried)) >= _RETRY_AFTER_SEC

    def _note_attempt(self, now: float) -> None:
        """Record a scheduled attempt, in memory and beside `last_run_ts`."""
        self._last_attempt_ts = now
        state = self._load_state()
        state["last_attempt_ts"] = now
        self._save_state(state)

    def maybe_spawn(self, engine, now_ts: Optional[float] = None) -> bool:
        """Fire-and-forget the nightly run when due. Never raises.

        The attempt is recorded HERE, at the scheduled door, before the task
        starts, so a run that fails for any reason still spaces the next one.
        An operator's `/audit run` calls `run()` directly and is neither
        limited by the spacing nor counted in it: it is a person asking.
        """
        try:
            now = float(now_ts if now_ts is not None else time.time())
            if not self.due(now):
                return False
            self._note_attempt(now)
            asyncio.get_running_loop().create_task(self.run(engine))
            return True
        except Exception as exc:
            logger.debug("self-audit spawn skipped: %s", exc)
            return False

    # ── evidence ──────────────────────────────────────────────────
    def gather_evidence(self, engine) -> dict:
        """Snapshot the bot's own recent record. Every piece fail-open."""
        ev: dict[str, Any] = {}
        try:
            from bot.utils.win_rate import (
                pnl_stats, profit_factor, trade_pnl, win_stats,
            )
            ex = getattr(engine, "live_executor", None)
            closed = list(getattr(ex, "_closed_trades", []) or [])[-40:]
            trades = []
            for t in closed:
                p = trade_pnl(t)
                trades.append({
                    "symbol": getattr(t, "symbol", "?"),
                    "dir": getattr(t, "direction", "?"),
                    "strategy": getattr(t, "strategy_type", "") or "",
                    # None, not 0: a close whose P&L the record cannot price is
                    # not a break-even close. `null` reaches the model as an
                    # absence; 0 reaches it as a measurement.
                    "net_pnl": None if p is None else round(p, 3),
                    "reason": str(getattr(t, "close_reason", "") or "")[:40],
                })
            ev["closed_trades"] = trades
            ws = win_stats(closed)
            ps = pnl_stats(closed)
            pf = profit_factor(closed)
            ev["summary"] = {
                "n": ws["total"],
                # The window every figure below is computed over. It travels
                # with them because "60% of 20" and "60% of the 12 we could
                # price" are different readings and only this tells them apart.
                "scored": ws["scored"],
                "unpriced": ws["unscored"],
                "win_rate": None if ws["rate"] is None else round(ws["rate"], 3),
                "net_pnl": None if ps["total"] is None else round(ps["total"], 2),
                "pf": None if pf is None else round(pf, 2),
            }
        except Exception as exc:
            # An unreadable record is not an empty one. `[]` here told the
            # model "the bot has closed no trades" — a confident, false
            # statement about a live account, fed straight into a prompt that
            # proposes config changes off it.
            logger.warning("self-audit evidence unreadable: %s", exc)
            ev["closed_trades"] = None
            ev["summary"] = {"error": "closed_trade_record_unreadable"}
        try:
            from bot.core.shadow_book import SHADOW_BOOK
            ev["shadow_gates"] = SHADOW_BOOK.gate_report()
            ev["shadow_counts"] = SHADOW_BOOK.counts()
        except Exception as exc:
            # `null`, not a missing key. Absent rendered identically to an
            # empty ledger — the card went silent for both, so "no gate is
            # costing you anything" and "the scoreboard did not load" were the
            # same output. The system prompt already tells the model null means
            # NOT MEASURED, so the same marker serves both readers.
            logger.warning("self-audit shadow book unreadable: %s", exc)
            ev["shadow_gates"] = None
            ev["shadow_counts"] = None
        try:
            risk = getattr(engine, "risk", None)
            if risk is not None:
                ev["governor"] = risk.live_performance_state()
                # The SCORING INPUTS beside the reported state: the same
                # window and the configuration it was scored under, so a
                # proposal touching a governor knob can be re-scored against
                # this exact window without restating the branch. One
                # definition (`governor_verdict`), three readers.
                ev["governor_inputs"] = risk.live_perf_inputs()
                ev["throttle"] = risk.equity_throttle_state()
        except Exception as exc:
            # `null`, not a missing key — the rule the shadow-book block above
            # states in as many words. A bare `pass` left an unreadable
            # governor indistinguishable from an engine that has no risk
            # object, and the card proposes changes to that governor's knobs.
            logger.warning("self-audit governor unreadable: %s", exc)
            ev["governor"] = None
            ev["governor_inputs"] = None
        # THE ENGINE'S OWN PER-SYMBOL LOSS COUNTERS, the quantity
        # SYMBOL_LOSS_STREAK_THRESHOLD is compared with. The evidence carried
        # the closes and nothing else, so on 2026-10-15 the model counted a
        # "loss streak of 21" out of them itself and set it against the
        # per-symbol threshold of 3. The engine's counter cannot read 21: it
        # adds one per losing close on THAT symbol, takes one off per win,
        # and resets to zero when it benches the symbol, so it never sits at
        # or above the threshold. A symbol not listed holds zero; `null` is
        # an engine whose counters could not be read.
        try:
            raw = getattr(engine, "_symbol_loss_streaks", None)
            ev["symbol_loss_streaks"] = (
                {str(k): int(v) for k, v in raw.items() if int(v) > 0}
                if isinstance(raw, dict) else None)
        except Exception as exc:
            logger.warning("self-audit loss-streak counters unreadable: %s", exc)
            ev["symbol_loss_streaks"] = None
        # WHETHER THE BRAIN WAS ANSWERING. The evidence recorded closes, win
        # rate, PF, net and gates, and nothing about which SYSTEM produced
        # them: a window traded entirely by the rule engine (brain degraded)
        # was indistinguishable from one traded by the AI path, and the model
        # was asked to explain a losing window without being told the system
        # that produced it was running in a different mode. This is the
        # state AT AUDIT TIME and how long it has held — not a per-close
        # attribution, which the record does not carry. `null` is unreadable.
        try:
            from bot.formatters.brain_state import brain_state
            analyzer = getattr(engine, "analyzer", None)
            if analyzer is None or not hasattr(analyzer, "llm_health"):
                ev["brain"] = None
            else:
                h = analyzer.llm_health()
                ev["brain"] = {
                    "state": brain_state(h),
                    "degraded_streak": h.get("degraded_streak"),
                    "degraded_seconds": h.get("degraded_seconds"),
                    "last_ok_seconds_ago": h.get("last_ok_seconds_ago"),
                }
        except Exception as exc:
            logger.warning("self-audit brain state unreadable: %s", exc)
            ev["brain"] = None
        return ev

    # ── the run ───────────────────────────────────────────────────
    async def run(self, engine) -> Optional[str]:
        """Full audit cycle. Returns the report text, or None if skipped."""
        from bot.config import CONFIG
        if self._running:
            return None
        self._running = True
        try:
            analyzer = getattr(engine, "analyzer", None)
            cfg = analyzer._resolve_llm_config() if analyzer else None
            client = (analyzer._build_client_for_config(cfg)
                      if analyzer and cfg else None)
            if client is None or cfg is None:
                logger.info("self-audit skipped: no LLM configured")
                return None

            evidence = self.gather_evidence(engine)
            max_props = int(getattr(CONFIG, "self_audit_max_proposals", 2))
            user_prompt = audit_user_prompt(flag_bounds(), evidence)

            from bot.llm.provider import llm_complete
            text = await llm_complete(
                client, cfg,
                _SYSTEM_PROMPT.format(max_proposals=max_props),
                user_prompt)
            parsed = parse_llm_json(text)
            proposals = validate_proposals(
                parsed,
                current_env={k: os.environ.get(k) for k in ALLOWED_FLAGS},
                max_proposals=max_props)

            dataset = str(getattr(CONFIG, "self_audit_dataset", "alts_1h"))
            baseline: dict = {}
            results: list[dict] = []
            if proposals:
                baseline = await asyncio.to_thread(self._run_backtest, dataset)
            for p in proposals:
                measured = await asyncio.to_thread(
                    self._run_backtest, dataset, {p["flag"]: p["value"]})
                results.append({**p, "measured": measured})

            report = self.render_report(evidence, results, baseline, dataset,
                                        parsed=parsed)
            self._last_report = report
            self._pending.append({"report": report, "ts": time.time()})
            self._save_state({"last_run_ts": time.time(),
                              "last_report": report})
            return report
        except Exception as exc:
            logger.warning("self-audit run failed: %s", exc)
            return None
        finally:
            self._running = False

    # ── reporting ─────────────────────────────────────────────────
    @staticmethod
    def render_report(evidence: dict, results: list[dict],
                      baseline: dict, dataset: str,
                      parsed: Any = _NO_REPLY_GIVEN) -> str:
        s = evidence.get("summary") or {}
        lines = ["\U0001f9fe <b>Nightly self-audit</b>", "─" * 16]
        if s.get("error"):
            # Say so. A missing line reads as "no trades yet", which is the
            # same false claim the empty list used to make one layer down.
            lines.append("Live window: <b>could not be read</b> — no win rate, "
                         "net or PF is shown because none was measured.")
        elif s.get("n"):
            pf = s.get("pf")
            wr = s.get("win_rate")
            net = s.get("net_pnl")
            if net is not None and net == 0:
                net = 0.0        # a -0.0 total formats as "$-0.00", which reads
                                 # as a small loss rather than break-even
            unpriced = int(s.get("unpriced", 0) or 0)
            lines.append(f"Live window: {s['n']} closes"
                         + (f" · win {wr*100:.0f}%" if wr is not None else
                            " · win —")
                         + (f" · PF {pf}" if pf is not None else " · PF —")
                         + (f" · net ${net:,.2f}" if net is not None
                            else " · net —"))
            if unpriced:
                lines.append(f"<i>{s.get('scored', 0)} of {s['n']} closes carry "
                             f"a recorded P&amp;L; {unpriced} do not and are "
                             f"scored neither way.</i>")
        # THE GOVERNOR, BESIDE THE WINDOW THAT IS NOT ITS OWN. The line above
        # is the last 40 closes; the governor scores `live_perf_window` (20 by
        # default), so 40 closes at 22% is consistent with a most-recent-20 in
        # PAUSE, in REDUCE or in OK. Membership, then the value, exactly as
        # the shadow block below: an absent key is a build that reported no
        # governor and prints nothing, `None` is a read that failed and says
        # so. Collapsing them is what let a bare `except: pass` in the
        # gatherer render as silence.
        if "governor" in evidence:
            lines.append(governor_line(evidence["governor"]))
        # `in`, then the value — with NO `or {}`. The collapse of None into {}
        # is what made an unreadable scoreboard render as a clean one, and the
        # membership test keeps that distinct from a caller who never gathered
        # the shadow book at all. Three inputs, three outputs.
        if "shadow_gates" in evidence:
            gate_line = costliest_gate_line(evidence["shadow_gates"])
            if gate_line:
                lines.append(gate_line)
        if not results:
            lines.append("")
            # THE GATES TRAVEL: the verdict below may not endorse a
            # configuration the line above has just accused. The membership
            # test is repeated rather than hoisted into one local, because a
            # local holding `dict | None | <sentinel>` is what the narrower
            # `costliest_gate_line(Optional[dict])` cannot be handed — the
            # union reaches only `no_change_verdict`, whose parameter takes it.
            lines.append(no_change_verdict(
                s, [] if parsed is _NO_REPLY_GIVEN else parsed,
                evidence["shadow_gates"] if "shadow_gates" in evidence
                else _GATES_NOT_GATHERED))
            return "\n".join(lines)
        base_ret = baseline.get("return_pct")
        # Trade count included: without it a reader cannot see that a
        # candidate's "39tr" is the baseline's own figure repeated.
        base_s = (f"{base_ret:+.2f}% / PF {baseline.get('pf', '?')}"
                  + (f" / {int(baseline['trades'])}tr"
                     if baseline.get("trades") is not None else "")
                  if base_ret is not None else "unavailable")
        lines.append(f"\nBenchmark <code>{dataset}</code> baseline: {base_s}")
        for r in results:
            m = r.get("measured") or {}
            ret = m.get("return_pct")
            if r.get("flag") in BENCHMARK_BLIND:
                # FIRST, before the run's own outcome is read: a failed run or
                # an identical run of a knob the harness cannot reach is the
                # same non-measurement, and the operator needs the fact that
                # sends them elsewhere, not the run's incidental result.
                verdict = ("⬜ NOT MEASURABLE HERE — no benchmark run can "
                           f"exercise {r['flag']}: {BENCHMARK_BLIND[r['flag']]}. "
                           "A property of the harness, not of this dataset; "
                           "another night will not answer it. Only live can, "
                           "and nothing here measured live.")
            elif ret is None or base_ret is None:
                verdict = "⬜ NOT VERIFIED (benchmark run failed)"
            elif _identical_run(m, baseline):
                # EVERY headline figure matched the baseline's, to the digit.
                # That is not a measurement of the change; it is the benchmark
                # failing to distinguish it, and the two have to read
                # differently. On 2026-08-31 both proposals rendered
                # "⬜ measured +3.14% (+0.00pp vs baseline) · PF 1.87 · 39tr"
                # — the baseline's own numbers, presented as a verdict on a
                # change that had been tried.
                #
                # Two things produce this signature and neither is "neutral":
                # a proposal that was not a change (now dropped upstream), and
                # a knob whose trigger the dataset never enters.
                # LIVE_PERF_REDUCE_WINRATE 0.40->0.35 only binds when win rate
                # sits in (0.35, 0.40] AND the window is net-positive, so a
                # benchmark running at PF 1.87 never reaches it. The live book
                # was at 25% and net-negative, where it binds constantly. A
                # null from the wrong instrument is not evidence of no effect.
                verdict = ("⬜ NOT DISTINGUISHED ON THIS DATASET — the "
                           "benchmark returned the baseline's figures "
                           "unchanged, so this dataset did not reach the "
                           "condition the change binds on. A different "
                           "dataset or window may; that is not evidence the "
                           "change is neutral in live.")
            elif _zero_trades(m):
                # A RUN THAT TOOK NO TRADES IS NOT A MEASURED RETURN. The
                # runner prints `Total Return: +0.00%` and `Profit Factor:
                # 0.00` for it -- the same 0 a run of pure losses prints --
                # and on 2026-09-27 the card painted that red as "measured
                # +0.00% (-0.97pp vs baseline) · PF 0.0 · 0tr": a guard set
                # so tight it refused every entry, reported as a strategy
                # that lost 0.97 points. There is no return over nothing
                # deployed and no ratio over no trades, so neither is
                # printed and the icon claims no direction.
                verdict = ("⬜ REFUSED EVERY ENTRY on this dataset — 0 trades "
                           + (f"against the baseline's {int(baseline['trades'])}"
                              if baseline.get("trades") is not None
                              else "where the baseline took some")
                           + ", so there is no return or PF to compare. A "
                           "setting that closes the gate is not a tuning of it.")
            else:
                delta = ret - base_ret
                icon = "\U0001f7e9" if delta > 0 else (
                    "\U0001f7e5" if delta < 0 else "⬜")
                # An ABSENT trade count is "unread", never `0tr`: the parser
                # answers no key for a line it did not find, and a zero it
                # never read is the shapes table's own row.
                _t = m.get("trades")
                verdict = (f"{icon} measured {ret:+.2f}% "
                           f"({delta:+.2f}pp vs baseline) · "
                           f"PF {m.get('pf', '?')} · "
                           + (f"{int(_t)}tr" if _t is not None
                              else "trades unread"))
            # BETWEEN THE VERDICT AND THE INSTRUCTION, because it is
            # evidence and `Apply:` is what the reader does with it. The
            # benchmark verdict above answers "did this DATASET reach the
            # condition"; this answers "does it change anything on the window
            # the engine is scoring right now", and the two are different
            # questions with different answers. `None` for a flag that is not
            # a governor knob — a row printed on every proposal is a row
            # readers learn to skip.
            bind = proposal_binding(r.get("flag", ""), r.get("value"),
                                    evidence.get("governor_inputs"))
            # Membership, then the value: a result written by a build that
            # did not record the value in force carries no key and prints
            # nothing; `None` is a read that failed and says so.
            _cur = (f" (in force: {r['current']})" if r.get("current") is not None
                    else (" (in force: unread)" if "current" in r else ""))
            # WHICH WAY IT MOVES, computed, above the model's sentence. A
            # result written by a build that did not record the value in
            # force has no key and gets no line; `None` is an unread value.
            _dir = (direction_line(r.get("flag", ""), r.get("value"),
                                   r.get("current"), r.get("rationale", ""))
                    if "current" in r else None)
            lines.append(f"\n<b>{r['flag']}={r['value']}</b>{_cur}\n"
                         + (f"  {_dir}\n" if _dir else "")
                         + f"  {r['rationale']}\n"
                         f"  {verdict}\n"
                         + (f"  {bind}\n" if bind else "")
                         + f"  Apply: <code>{r['flag']}={r['value']}</code> "
                         f"(env + restart) — nothing auto-applied")
        return "\n".join(lines)



def _identical_run(measured: dict, baseline: dict) -> bool:
    """True when a candidate run matched the baseline on EVERY headline figure.

    Compared across return, PF and trade count rather than return alone: a
    change that shifts the trade count while landing on the same return is a
    real difference the report must not swallow, and `+0.00pp` on its own
    cannot tell the two apart.

    A missing figure on either side makes this False — unknown is not
    identical, and claiming a match from an absent number is the failure this
    whole branch exists to end.
    """
    for k in ("return_pct", "pf", "trades"):
        a, b = measured.get(k), baseline.get(k)
        if a is None or b is None:
            return False
        try:
            if abs(float(a) - float(b)) > 1e-9:
                return False
        except (TypeError, ValueError):
            return False
    return True


# Shared singleton (same pattern as SHADOW_BOOK / catalog watch).
SELF_AUDIT = SelfAudit()
