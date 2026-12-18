"""Three-line, explain-only debriefs, while `LLM_SUMMARY_HOOKS` is on.

Two things get one: a finished Strategy Lab run (`bot/api/lab.py`) and one
UTC day of the trade journal (`/daily_report`). Off by default, and off
nothing here runs.

A debrief EXPLAINS figures that were already computed. It never changes
them, never adds one, and is not advice: the prompt says so, the figures it
is handed are the only ones it may use, and a figure that is not on record
is handed over as "not in the result", never as a zero.

WHICH MODEL. The chat tier's, and only where that tier is a self-hosted
model (`runeclaw` / `ollama`): a debrief is a convenience and does not spend
dollars by default. When the self-hosted model is paused or fails, the one
paid step that may stand in is the chat tier's own Haiku fallback
(`LLM_CHAT_FALLBACK_HAIKU`), and only when the caller holds a cost ledger:
the call is then asked the day's bounds (`budget_bound_for`) and booked like
any chat call. A process with no ledger (the API bridge, where the Lab
runs) never asks a paid model.
"""

from __future__ import annotations

import html
import math
import re
from datetime import date, datetime
from typing import Any, Iterable, Mapping, Optional

from bot.compat import UTC
from bot.config import CONFIG
from bot.core.cost import (
    SCOPE_CHAT,
    SCOPE_USER,
    SELF_HOSTED_PROVIDERS,
    budget_bound_for,
)
from bot.llm.flags import SUMMARY_HOOKS, flag_on
from bot.llm.provider import (
    BYOK,
    LLMConfig,
    LLMProvider,
    LLMTier,
    chat_haiku_fallback,
    create_llm_client,
    llm_complete,
    resolve_tier_config,
)
from bot.utils.outbound import reply_safe
from bot.utils.win_rate import pnl_stats, win_stats

#: A debrief is this many lines, each at most this long.
DEBRIEF_LINES = 3
DEBRIEF_LINE_CHARS = 240
#: Seconds one debrief attempt may take, whatever the endpoint's own limit.
DEBRIEF_TIMEOUT_SEC = 30.0

NOT_ON_RECORD = "not in the result"
#: A list marker a model puts before a line ("- ", "2. ", "3) "). Only the
#: marker: a line that opens with a figure keeps it.
_LIST_MARKER = re.compile(r"^(?:[-*\u2022]+|\d{1,2}[.)])\s+")

EXPLAIN_SYSTEM_PROMPT = (
    "You write a short debrief of figures that were already computed. "
    "Explain only: say in plain English what the figures show. Never give a "
    "trade call, advice, a recommendation or a prediction, and never say a "
    "strategy is good, bad, safe or profitable to run. Use only the figures "
    "in the message; do not compute or invent another. When a figure reads "
    f"'{NOT_ON_RECORD}' or 'not on record', say it is not on record. Reply "
    f"with exactly {DEBRIEF_LINES} short lines of plain text, no markup, no "
    "heading, no list markers.")

#: What a debrief ended as.
WRITTEN = "written"      # a model wrote it
SKIPPED = "skipped"      # no model was asked; ``reason`` says why
FAILED = "failed"        # a model was asked and none answered
PENDING = "pending"      # being written (set by the Lab while the call runs)

#: Why nobody was asked.
NOT_SELF_HOSTED = "the chat tier is not a self-hosted model"
PAUSED = "the model is paused after failing recently"
OVER_BUDGET = "the day's LLM budget is reached"
NO_FIGURES = "there is nothing to debrief"

#: The four figures of a Lab result a debrief is handed.
LAB_RESULT_FIELDS = ("total_trades", "win_rate", "max_drawdown_pct", "profit_factor")
#: The run settings it is handed, where the request set them.
LAB_PARAM_FIELDS = ("dataset", "symbols", "last_bars", "confidence_threshold",
                    "balance", "direction", "regime_filter", "scanner",
                    "ma_fast", "ma_slow", "ma_timeframe", "leverage",
                    "sl_atr_mult", "tp_atr_mult", "trend_4h")

LAB_NOTICE = (
    "When a run finishes, its settings and four of its figures (trades, win "
    "rate, max drawdown, profit factor) are sent to this install's chat "
    "model, which writes a three-line plain-English debrief stored with the "
    "run. The debrief explains the result. It is not advice and never "
    "changes the result. Send \"debrief\": false with a run to leave it out.")


def hooks_on(env: Optional[Mapping[str, str]] = None) -> bool:
    return flag_on(SUMMARY_HOOKS, env)


def _figure(value: Any) -> str:
    """A number as text, or NOT_ON_RECORD. Absent is never zero."""
    if isinstance(value, bool) or value is None:
        return NOT_ON_RECORD
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value):
            return NOT_ON_RECORD
        if math.isinf(value):
            return "infinite (no losing trade to divide by)" if value > 0 else NOT_ON_RECORD
        return f"{value:.6g}"
    return NOT_ON_RECORD


def _plain(value: Any, limit: int = 80) -> str:
    """A setting as one short line of text."""
    if isinstance(value, (list, tuple)):
        value = ", ".join(str(v) for v in value[:8])
    return " ".join(str(value).split())[:limit]


def lab_facts(params: Any, result: Any) -> str:
    """What a Lab debrief is handed: the run's settings and four figures.

    Reads; never writes to either argument. A result that is not an object,
    or lacks a figure, hands that figure over as not in the result.
    """
    params = params if isinstance(params, Mapping) else {}
    result = result if isinstance(result, Mapping) else {}
    lines = ["A backtest on frozen historical bars finished. Settings:"]
    for key in LAB_PARAM_FIELDS:
        if key in params and params[key] not in (None, "", []):
            lines.append(f"- {key}: {_plain(params[key])}")
    lines.append("Result figures (win_rate is a fraction of 1; "
                 "max_drawdown_pct is a percent):")
    for key in LAB_RESULT_FIELDS:
        lines.append(f"- {key}: {_figure(result.get(key))}")
    return "\n".join(lines)


def lab_has_figures(result: Any) -> bool:
    """Whether the result holds at least one of the four figures."""
    return isinstance(result, Mapping) and any(
        _figure(result.get(key)) != NOT_ON_RECORD for key in LAB_RESULT_FIELDS)


# ── the journal's day ───────────────────────────────────────────────────────

def journal_day_facts(entries: Iterable[Any], *, day: date, owner: str) -> dict:
    """One UTC day of journal entries that are ``owner``'s, counted.

    ``owner`` is the ``user_id`` the entries must carry: "" is the operator
    account's own book (the journal's unattributed rows), anything else one
    linked user's. An entry of another owner is never counted, so a caller
    with no entries gets an empty day, not the operator's.

    An entry whose time cannot be read cannot be placed in a day: it is
    counted apart (``untimed``) and is not this day's.
    """
    mine = [e for e in entries or ()
            if str(getattr(e, "user_id", "") or "") == str(owner or "")]
    today: list = []
    untimed = 0
    for entry in mine:
        stamp = getattr(entry, "timestamp", None)
        if (isinstance(stamp, bool) or not isinstance(stamp, (int, float))
                or not math.isfinite(stamp) or stamp <= 0):
            untimed += 1
            continue
        if datetime.fromtimestamp(float(stamp), UTC).date() == day:
            today.append(entry)
    wins = win_stats(today)
    pnl = pnl_stats(today)
    reasons: dict[str, int] = {}
    lessons: dict[str, int] = {}
    for entry in today:
        reason = _plain(getattr(entry, "exit_reason", "") or "", 40) or "not recorded"
        reasons[reason] = reasons.get(reason, 0) + 1
        seen = {_plain(text, 120) for text in (getattr(entry, "lessons", None) or ())
                if isinstance(text, str) and text.strip()}
        for text in seen:
            lessons[text] = lessons.get(text, 0) + 1
    recurring = sorted(((n, text) for text, n in lessons.items() if n >= 2),
                       key=lambda pair: (-pair[0], pair[1]))[:3]
    return {
        "day": day.isoformat(),
        "trades": len(today),
        "wins": wins["wins"], "losses": wins["losses"], "flat": wins["flat"],
        "unscored": wins["unscored"],
        "net_pnl": pnl["total"],          # None when no trade could be priced
        "exit_reasons": dict(sorted(reasons.items(), key=lambda kv: (-kv[1], kv[0]))),
        "recurring_lessons": [(text, n) for n, text in recurring],
        "untimed": untimed,
    }


def journal_facts_text(facts: Mapping) -> str:
    net = facts.get("net_pnl")
    lines = [
        f"Trade journal for the UTC day {facts['day']}.",
        f"- closed trades journaled: {facts['trades']}",
        f"- wins: {facts['wins']}; losses: {facts['losses']}; "
        f"break-even: {facts['flat']}; not priced: {facts['unscored']}",
        "- net pnl in USD over the priced trades: "
        + ("not on record" if net is None else f"{net:.2f}"),
        "- exit reasons: " + (", ".join(
            f"{reason} x{n}" for reason, n in facts["exit_reasons"].items())
            or "not on record"),
        "- lessons recorded on two or more trades: " + ("; ".join(
            f'"{text}" x{n}' for text, n in facts["recurring_lessons"])
            or "none recurs"),
    ]
    if facts.get("untimed"):
        lines.append(f"- entries with no readable time, not counted in this "
                     f"day: {facts['untimed']}")
    return "\n".join(lines)


# ── asking the model ────────────────────────────────────────────────────────

def _lines_of(text: Any) -> list[str]:
    """The model's reply as at most DEBRIEF_LINES plain lines, secrets
    scrubbed. Nothing of it is trusted as markup."""
    out: list[str] = []
    for raw in reply_safe(str(text or "")).splitlines():
        line = _LIST_MARKER.sub("", " ".join(raw.split())).strip()
        if line:
            out.append(line[:DEBRIEF_LINE_CHARS])
        if len(out) == DEBRIEF_LINES:
            break
    return out


def _primary_config() -> LLMConfig:
    llm = CONFIG.llm
    return BYOK.get_active_config(LLMConfig(
        provider=LLMProvider(llm.provider) if llm.provider else LLMProvider.OPENAI,
        api_key=llm.api_key, model=llm.model, base_url=llm.base_url,
        timeout_seconds=llm.timeout_seconds))


def debrief_candidates(*, has_ledger: bool) -> list[LLMConfig]:
    """The models a debrief may ask, in order: the chat tier when it is
    self-hosted, then its Haiku fallback when a ledger can book it."""
    active = _primary_config()
    tier = resolve_tier_config(LLMTier.CHAT, active, is_admin=False)
    if tier.provider.value not in SELF_HOSTED_PROVIDERS:
        return []
    out = [tier]
    haiku = chat_haiku_fallback(tier, active, is_admin=False) if has_ledger else None
    if haiku is not None:
        out.append(haiku)
    return out


async def explain(facts: str, *, cost: Any = None, user: str = "") -> dict:
    """Ask for one debrief of ``facts``.

    Answers ``{"state", "lines", "model", "reason"}``. ``cost`` is the
    caller's `CostTracker`, or None for a process that has none: with one,
    every candidate is asked the day's bounds and its call is booked as
    chat (to ``user`` when one is named); without one, only the self-hosted
    model is asked. Never raises for anything a model or an endpoint does.
    """
    from dataclasses import replace

    from bot.llm.endpoint_health import LLM_HEALTH
    candidates = debrief_candidates(has_ledger=cost is not None)
    if not candidates:
        return {"state": SKIPPED, "lines": [], "model": "", "reason": NOT_SELF_HOSTED}
    reason = ""
    asked = False
    for cfg in candidates:
        if cost is not None:
            bound = budget_bound_for(cost.snapshot(), CONFIG.llm, cfg.provider,
                                     scope=SCOPE_USER if user else SCOPE_CHAT,
                                     user=str(user))
            if bound:
                reason = reason or OVER_BUDGET
                continue
        gate = LLM_HEALTH.gate_for(cfg)
        try:
            if not gate.allowed:
                reason = reason or PAUSED
                continue
            call_cfg = replace(cfg, timeout_seconds=min(
                float(cfg.timeout_seconds), DEBRIEF_TIMEOUT_SEC))
            client = create_llm_client(call_cfg)
            if client is None:
                continue
            asked = True
            usage: dict = {}
            text = await llm_complete(client, call_cfg, EXPLAIN_SYSTEM_PROMPT, facts,
                                      usage_out=usage)
            gate.answered()
            if cost is not None:
                _in, _out = usage.get("in"), usage.get("out")
                cost.record_llm(
                    model=cfg.model,
                    prompt_tokens=(_in if isinstance(_in, int) and not isinstance(_in, bool)
                                   else max(1, (len(EXPLAIN_SYSTEM_PROMPT) + len(facts)) // 4)),
                    completion_tokens=(_out if isinstance(_out, int)
                                       and not isinstance(_out, bool)
                                       else len(text or "") // 4),
                    category="chat", user=str(user) or None)
            lines = _lines_of(text)
            if lines:
                return {"state": WRITTEN, "lines": lines,
                        "model": f"{cfg.provider.value}/{cfg.model}", "reason": ""}
            reason = "the model answered with nothing"
        except Exception as exc:
            gate.failed(exc)
            # The class, never the message: an endpoint's error text can hold
            # a URL or a key.
            reason = f"the model call failed ({type(exc).__name__})"
        finally:
            gate.release()
    return {"state": FAILED if asked else SKIPPED, "lines": [], "model": "",
            "reason": reason or PAUSED}


async def lab_debrief(params: Any, result: Any) -> dict:
    """The debrief of one finished Lab run. Reads ``params`` and ``result``
    and changes neither. The Lab runs in the API bridge, which has no cost
    ledger, so only the self-hosted model is asked."""
    if not lab_has_figures(result):
        return {"state": SKIPPED, "lines": [], "model": "", "reason": NO_FIGURES}
    return await explain(lab_facts(params, result))


async def journal_debrief_text(engine: Any, *, caller_id: str, is_operator: bool,
                               now: Optional[datetime] = None) -> str:
    """The private message that follows `/daily_report`, or "" for none.

    "" with the switch off, for a day with nothing journaled for this
    caller, and when no model wrote one. The operator's day is the journal's
    own book (its unattributed rows); anyone else's is the rows that carry
    their id, never the operator's. A journal that could not be read is said
    to be unreadable: that is not an empty day.
    """
    if not hooks_on():
        return ""
    journal = getattr(engine, "journal", None)
    if journal is None:
        return ""
    if getattr(journal, "read_failed", False):
        return ("\U0001f9e0 <b>Journal debrief</b>\nThe trade journal could not "
                "be read, so today's debrief is unknown \u2014 not empty.")
    day = (now or datetime.now(UTC)).astimezone(UTC).date()
    owner = "" if is_operator else str(caller_id or "")
    if not is_operator and not owner:
        return ""
    facts = journal_day_facts(journal.closed_entries(), day=day, owner=owner)
    if not facts["trades"]:
        return ""
    got = await explain(journal_facts_text(facts),
                        cost=getattr(engine, "cost", None),
                        user="" if is_operator else owner)
    if got["state"] != WRITTEN:
        return ""
    body = "\n".join(html.escape(line) for line in got["lines"])
    book = "the agent's own book" if is_operator else "your own closes"
    return (f"\U0001f9e0 <b>Journal debrief</b> \u00b7 {facts['day']} UTC \u00b7 "
            f"{book}\n{body}\n"
            f"<i>Written by {html.escape(got['model'])} from the journal's own "
            "figures. It explains the day; it is not advice.</i>")
