"""The read-only tools the chat model may call, derived from the permission table.

WHY. The chat prompt used to say "You cannot run a tool from this chat", and it
was true: the only way a typed sentence reached a skill was a regex in
bot/nlp/intent_router.py scoring 0.8 or more. Everything the regexes missed went
to a model with no tools, which answered account questions from memory or from
three turns ago. The last thirty commits on this surface chased that one shape —
an answer produced from no reading — one prompt block at a time. A tool is the
structural fix: the model asks, the runtime reads, the model answers from the
reading.

WHAT IT CAN REACH, AND WHAT IT CANNOT. Every entry below names a skill that is
ALREADY a key of `SKILL_PERMISSION` — the one table both chat transports consult
— and `tools_for()` offers it only when `permission_for()` names a permission
the caller's role holds. `DANGEROUS_SKILLS` are never offered, whatever the
role: `halt` stays routed to its guarded command, exactly as free text does.
`test_chat_tool_calling.py` pins both invariants, so the model cannot be handed
a tool that a typed sentence could not reach, and a skill added later is
invisible to chat until somebody decides what it needs — the same fail-closed
direction `permission_for()` already takes.

WHY NOT EVERY PERMISSIONED SKILL. `analyze_asset`, `run_backtest`, `deepscan`,
`pro_scan`, `optimize`, `run_strategy` and `walk_forward` are heavy: a full
analysis is an LLM call of its own, a backtest is a subprocess, and the regex
router already dispatches each of them with the card, keyboard and tier gate
that path carries. Offering them here would either time out inside a chat turn
or duplicate a better surface. The model is told to say "analyze BTC" for those.

MEMORY. Every tool that runs is recorded in the conversation store in the same
`[skill] result:` shape `skill_memory` uses for regex-dispatched skills, so a
follow-up two turns later reads what the tool actually said — and
`strip_fabricated_tool_results` keeps doing its job on the model's own text,
because the runtime writes that shape and the model still must not.
"""
from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from bot.nlp.intent_router import _validate_symbol
from bot.nlp.skill_memory import plain_text, skill_failure_memory, skill_result_memory
from bot.skills.skill_permissions import DANGEROUS_SKILLS, WEB_CHAT_SKILLS, permission_for
from bot.utils.logger import audit, system_log

_SYMBOL_PARAM = {
    "type": "string",
    "description": ("Trading pair such as BTC/USDT. A bare ticker like BTC is "
                    "accepted and read as the USDT perpetual."),
}
_TRADE_ID_PARAM = {
    "type": "string",
    "description": ("A trade id as shown on the positions card or the journal, "
                    "e.g. TI-live-1. Optional — omit to go by symbol or take "
                    "the most recent close."),
}
_COUNT_PARAM = {
    "type": "integer",
    "description": "How many rows to return (1-20).",
    "minimum": 1,
    "maximum": 20,
}


def _schema(props: Optional[dict] = None, required: tuple[str, ...] = ()) -> dict:
    out: dict[str, Any] = {"type": "object", "properties": dict(props or {}),
                           "additionalProperties": False}
    if required:
        out["required"] = list(required)
    return out


@dataclass(frozen=True)
class ChatTool:
    """One tool the model may be offered. ``name`` IS the skill name — one
    vocabulary across the router, the permission table and this catalogue."""
    name: str
    description: str
    parameters: dict = field(default_factory=_schema)

    def spec(self) -> dict:
        return {"name": self.name, "description": self.description,
                "parameters": self.parameters}


CHAT_TOOLS: tuple[ChatTool, ...] = (
    ChatTool(
        "get_portfolio",
        "The caller's OWN account as the engine sees it right now: balance, "
        "equity, open positions with entries, stops and unrealised PnL, closed-"
        "trade PnL and win rate. Call this for any question about their money, "
        "positions or performance rather than recalling an earlier turn."),
    ChatTool(
        "get_orders",
        "The caller's OPEN and PENDING ORDERS as the exchange reports them right "
        "now: resting limit orders with distance to fill, stop-loss and take-"
        "profit trigger orders, reconciled against the bot's own pending records. "
        "Call this for any question about open, pending or limit orders. ACTIVE "
        "POSITIONS in the prompt lists positions, not orders, and its UNFILLED "
        "LIMIT ORDERS section is the bot's own record, unconfirmed — this tool "
        "is what asks the exchange."),
    ChatTool(
        "check_risk",
        "Current risk status: drawdown against the limit, exposure, circuit "
        "breaker, whether new entries are halted and why."),
    ChatTool(
        "market_read",
        "The engine's own read on ONE symbol right now: direction (or none), "
        "its score, the regime and the confluence, from the rule engine on the "
        "analyzer's closed 1h bars. No LLM, nothing queued or placed, a few "
        "seconds at most. Call it for 'is SOL a buy', 'what's your read on "
        "HYPE', 'deep dive into ETH' before saying anything about that market, "
        "and answer from what it returns. It reads no RSI, no other "
        "timeframe, no order flow and no setup grade: do not supply them.",
        _schema({"symbol": _SYMBOL_PARAM}, ("symbol",))),
    ChatTool(
        "scan_market",
        "Live scan of the exchange for top movers and volume anomalies. Takes a "
        "few seconds. Use it when asked what is moving or for a market overview."),
    ChatTool(
        "macro_calendar",
        "Macro-event calendar: the current risk window with the condition "
        "behind it (an exhausted or unreadable schedule is named), the "
        "upcoming FOMC/CPI/NFP/PCE events with dates, and what the ENTRY GATE "
        "reads — its risk state and size multiplier. A card that says the "
        "schedule is exhausted, unreadable or empty means macro protection "
        "is NOT in force; say so rather than calling conditions normal."),
    ChatTool(
        "check_event_risk",
        "Macro-event risk for ONE symbol over the next window.",
        _schema({"symbol": _SYMBOL_PARAM}, ("symbol",))),
    ChatTool(
        "macro_brief",
        "The macro gate's posture right now: its risk state, the size "
        "multiplier it is applying to new entries, whether the calendar is "
        "stale or blind, the active event window, and the next events over "
        "the coming week. Use it for 'is macro cutting size' or 'are we in a "
        "blackout'; macro_calendar is the events list itself."),
    ChatTool(
        "costs",
        "Today's LLM/API spend (UTC day), by category including chat, against "
        "the daily budget, chat's cap and the analysis cap, with what is left "
        "of each. Operator only: it is the deployment's spend, not the "
        "caller's, and it says nothing about their account or P&L."),
    ChatTool(
        "whynot",
        "Why the engine did not take a trade: every analysis of the last six "
        "hours counted by the stage that ended it (below the bar, the regime "
        "gate, the direction guard, the risk gate, ...), the latest few with "
        "their reason, the caller's own confirms that placed nothing, then the "
        "risk gate's last refusal in detail. Optionally for one symbol. Quote "
        "the counts and the window it states; a window with no analysis on "
        "record is not a refusal, and an unread record is not an empty one.",
        _schema({"symbol": _SYMBOL_PARAM})),
    ChatTool(
        "rejected_trades",
        "The most recent trade ideas the risk gate rejected, with the reason.",
        _schema({"count": _COUNT_PARAM})),
    ChatTool(
        "patterns",
        "The learning store's closes grouped by the condition each recorded "
        "(market regime, macro state, low volatility): wins, losses and the "
        "95% interval on each group's win rate. Operator only. A group is "
        "what happened under that condition, not a pattern or a signal; do "
        "not call it one."),
    ChatTool(
        "proposals",
        "Improvement proposals the learning loop is holding for review."),
    ChatTool(
        "playbook",
        "The engine's execution playbook: the sequence of checks and actions "
        "it runs on every idea."),
    ChatTool(
        "learning",
        "The learning-system dashboard: what has been recorded, reflected on "
        "and learned so far."),
    ChatTool(
        "trade_journal",
        "The caller's most recent closed trades, newest first.",
        _schema({"count": _COUNT_PARAM})),
    ChatTool(
        "trade_postmortem",
        "A post-mortem of ONE of the caller's closed trades, read from the "
        "record: the plan (entry, stop, target, planned R), the outcome "
        "(exit, net P&L, realized R, return on margin, hold time, close "
        "reason), the strategy and signal type, and the journal's thesis at "
        "entry (regime, confidence, signals) when it was recorded. By symbol "
        "(its latest close), by trade id, or the most recent close. Use it "
        "for 'why did you enter', 'what went wrong', 'review my last trade' "
        "— never reason about a closed trade from prices alone. Reason only "
        "from the fields it returns: anything marked not recorded is unknown "
        "— say so rather than supplying it.",
        _schema({"symbol": _SYMBOL_PARAM, "trade_id": _TRADE_ID_PARAM})),
    ChatTool(
        "compliance_status",
        "Restricted jurisdictions and a summary of the consent ledger."),
    ChatTool(
        "draft_trade",
        "Compute a ticket (entry, stop, target, net reward:risk) from the "
        "cached price and ATR. It registers nothing and places nothing. Call "
        "it only when the user's own message in this turn asks for a ticket. "
        "Do not write those prices yourself. Stage is a button, not a tool.",
        _schema({
            "symbol": _SYMBOL_PARAM,
            "direction": {
                "type": "string",
                "description": "LONG or SHORT.",
                "enum": ["LONG", "SHORT"],
            },
            "strategy": {
                "type": "string",
                "description": "scalp, intraday, swing, or position. Omit for intraday.",
                "enum": ["scalp", "intraday", "swing", "position"],
            },
        }, ("symbol", "direction"))),
    ChatTool(
        "memory_note",
        "The dated note already kept for this user: what was folded from "
        "older turns, the watchlist they saved, and a question that still "
        "has no reply after it. Call it when they ask what you remember, "
        "what they are watching, or what is still open. It writes nothing. "
        "It is not their account, their positions, or a current price — a "
        "line that is ABSENT was not on record, and a line that is "
        "UNREADABLE was not read. Do not fill either with a guess."),
)

#: name -> tool, for O(1) lookup at execution time.
_BY_NAME: dict[str, ChatTool] = {t.name: t for t in CHAT_TOOLS}

#: Tools whose answer opens with its own READ / UNREAD / ABSENT line
#: (`chat_draft.split_tagged`), so the reading line the model gets says what
#: the tool measured rather than "read" for any return. `whynot` also answers
#: a slash command, where no tag belongs, so it is asked for one here.
_TAGGED_RESULTS = frozenset({"draft_trade", "memory_note", "whynot", "market_read"})
_ASKED_FOR_A_TAG = frozenset({"whynot"})


def tools_for(users, user_id: str, surface: str = "telegram") -> list[ChatTool]:
    """The tools this caller may be offered on this surface.

    A tool is offered only when ALL of these hold, and an unreadable answer to
    any of them withholds the tool rather than granting it:

      * `permission_for(name)` names a permission (None means refuse);
      * the name is not in `DANGEROUS_SKILLS`;
      * on the web, the name is in `WEB_CHAT_SKILLS` (the web's reachable set);
      * `users.permission_denial(user_id, permission)` is None — the caller's
        role holds it and the session is not stale;
      * the $RCLAW tier gate allows it, when that gate is configured.

    ``users`` is the UserStore. When it is missing (a test stand-in, a
    transport with no role store) nothing is offered: a role that cannot be
    read is not a role that holds everything.
    """
    allowed, _withheld = skill_reach(users, user_id, surface,
                                     [t.name for t in CHAT_TOOLS])
    by_name = {t.name: t for t in CHAT_TOOLS}
    return [by_name[n] for n in allowed]


def skill_reach(users, user_id: str, surface: str,
                names) -> "tuple[list[str], dict[str, int]]":
    """``(reachable, {reason: count})`` — the same walk `tools_for` does, with
    the REASON kept instead of discarded.

    One walk, two readers. `tools_for` answers "what may the model call" and
    the capability card answers "what can I do for you", and those must not be
    able to disagree about who reaches what — the second copy of a gate is a
    second answer, and this one decides what a caller is told the product can
    do.

    The reasons are the FIXES, not one: `role` (ask an admin), `plan`
    (upgrade), `surface` (use Telegram for that one), `wallet` (link or verify
    one) and `unreadable` (nothing to do — the bot could not check). Every
    withholding fails CLOSED; what the reason buys is that a caller during an
    outage is not sent to an admin for a role they already hold.

    ``users is None`` and an empty ``user_id`` are `unreadable` too, and that
    is the half that was silent: they used to return `([], {})`, and a card
    built from zero-and-zero says "I cannot reach any of my read tools for
    you" with no reason at all.

    `DANGEROUS_SKILLS` is not withheld and not counted. Those are not features
    this caller is missing; they are things chat does not do at all, and the
    card says so in its own section.
    """
    withheld: dict[str, int] = {}

    def _mark(reason: str) -> None:
        withheld[reason] = withheld.get(reason, 0) + 1

    # NOT `return [], withheld`. That answered ZERO reachable and ZERO
    # withheld, so the card printed "Right now I cannot reach any of my read
    # tools for you." and stopped — a confident negative about this caller's
    # access, assembled from a store nobody asked. It is the same event as the
    # `except` below (nothing was read) arriving one step earlier, and it gets
    # the same word: an absent store and an unidentified caller are both
    # "could not be checked", never "you have nothing".
    #
    # Counted over the same filter the loop uses, so the number the card
    # prints is the number of capabilities that WOULD have been considered —
    # a count of `names` would include the dangerous and the permission-less,
    # which are not withheld from anybody.
    if users is None or not user_id:
        for name in names:
            perm = permission_for(name)
            if perm is None or name in DANGEROUS_SKILLS:
                continue
            if surface == "web" and name not in WEB_CHAT_SKILLS:
                _mark("surface")
                continue
            _mark("unreadable")
        return [], withheld
    out: list[str] = []
    for name in names:
        perm = permission_for(name)
        if perm is None or name in DANGEROUS_SKILLS:
            continue
        if surface == "web" and name not in WEB_CHAT_SKILLS:
            _mark("surface")
            continue
        try:
            if users.permission_denial(user_id, perm) is not None:
                _mark("role")
                continue
        except Exception:
            # STILL WITHHELD — an unreadable role is not a role that holds the
            # permission, and that direction is deliberate. What changed is the
            # WORD: this used to mark `role`, so a store that was DOWN and a
            # role that was genuinely short produced byte-identical cards and a
            # trader read "24 more need a role you do not have yet. Your role
            # here is trader." during an outage. Fail closed, say which.
            _mark("unreadable")
            continue
        _ok, _why = _tier_verdict(users, user_id, name)
        if not _ok:
            _mark(_why)
            continue
        out.append(name)
    return out, withheld


#: The tier gate's own reason vocabulary, mapped to the card's buckets.
#: `tier_gate.check_user`'s docstring is explicit that these must not be
#: collapsed — "you have not staked enough" and "we could not check your
#: stake" are different messages, and conflating them tells someone holding
#: 100,000 $RCLAW to go and stake more during an RPC outage. `_tier_allows`
#: discarded the reason entirely, so all six denials printed "need a higher
#: plan"; three of them were not about the plan at all.
_TIER_BUCKET: dict[str, str] = {
    "insufficient": "plan",        # genuinely short of the required tier
    "no_wallet": "wallet",         # nothing linked — a different fix
    "unverified": "wallet",        # linked but unproven — a different fix again
    "bad_wallet": "wallet",        # stored value is not an address
    "misconfigured": "unreadable",  # an operator fault, not the caller's
    "unavailable": "unreadable",   # RPC/infra — nobody could check
    "tier_unreadable": "unreadable",  # the member records raised
}


def _tier_verdict(users, user_id: str, skill_name: str) -> tuple[bool, str]:
    """``(allowed, bucket)`` from the $RCLAW tier gate, asked about a SKILL.

    Mirrored from the two dispatch sites: both let a gate BUG through rather
    than take the transport down, and so does this. A gate VERDICT is honoured
    — and now so is its REASON, which is the half that was thrown away.

    An unknown reason buckets to `unreadable` rather than `plan`: this card
    would rather say it could not check than name a remedy it cannot justify,
    and a reason added to the gate tomorrow lands in the honest bucket by
    default instead of the flattering one.

    THE NOUN IS THE WHOLE THING. `check_user` takes a FEATURE and answers
    `(True, "ok")` for any name it does not hold; what this walk holds is a
    SKILL. Eight of the nine paid skills are gated by COINCIDENCE — their two
    names happen to match — and the ninth is `pro_scan`, sold as
    `premium_scan`. Handing the skill straight over made it the one paid skill
    with no gate: driven with the gate on and no wallet linked, its eight
    siblings answered `no_wallet` and it answered `ok`, so the card OFFERED
    "a scan tuned to one timeframe" and then said "8 more need a linked,
    verified wallet" — undercounting the remedy by exactly the row it had
    just offered, and inviting an ask the dispatch (which does read
    `feature_for`) refuses. `tier_gate`'s own comment names this site without
    knowing it: "anything else that gates by what it is about to DISPATCH".
    """
    try:
        from bot.token import tier_gate
        allowed, reason = tier_gate.check_user(
            users, user_id, tier_gate.feature_for(skill_name)
        )
        if allowed:
            return True, ""
        return False, _TIER_BUCKET.get(str(reason), "unreadable")
    except Exception as exc:
        system_log.debug("chat tool tier gate check skipped: %s", exc)
        return True, ""


def _normalise_symbol(raw) -> Optional[str]:
    """``btc`` / ``BTC`` / ``btc/usdt`` -> ``BTC/USDT``; garbage -> None.

    Runs the same strict validator the intent router uses so a model-supplied
    string can never reach CCXT unchecked."""
    s = str(raw or "").strip().upper().replace("$", "")
    # `HYPE/USDT:USDT` is how ACTIVE POSITIONS prints a perpetual, and a model
    # that copies it verbatim used to be refused ("not a symbol I can look
    # up") for the one spelling the evidence itself taught it.
    s = s.split(":", 1)[0]
    if not s:
        return None
    if "/" not in s:
        s = f"{s}/USDT"
    return _validate_symbol(s)


def _kwargs_for(name: str, args: dict) -> tuple[dict, Optional[str]]:
    """The skill kwargs for a tool call, or (``{}``, reason) when the
    arguments cannot be honoured. Only the declared parameters pass through;
    anything else the model sends is dropped rather than forwarded."""
    tool = _BY_NAME[name]
    props = tool.parameters.get("properties", {})
    required = set(tool.parameters.get("required", []))
    out: dict[str, Any] = {}
    if "symbol" in props:
        raw = args.get("symbol")
        if raw not in (None, ""):
            sym = _normalise_symbol(raw)
            if sym is None:
                return {}, f"'{str(raw)[:20]}' is not a symbol I can look up."
            out["symbol"] = sym
        elif "symbol" in required:
            return {}, "This tool needs a symbol."
    if "count" in props and args.get("count") is not None:
        try:
            out["count"] = max(1, min(20, int(args["count"])))
        except (TypeError, ValueError):
            pass
    if "direction" in props:
        raw = str(args.get("direction") or "").strip().upper()
        if raw in ("BUY", "LONG"):
            out["direction"] = "LONG"
        elif raw in ("SELL", "SHORT"):
            out["direction"] = "SHORT"
        elif "direction" in required:
            return {}, "This tool needs a direction, LONG or SHORT."
    if "strategy" in props and args.get("strategy") not in (None, ""):
        kind = str(args.get("strategy") or "").strip().lower()
        if kind not in ("scalp", "intraday", "swing", "position"):
            return {}, "That is not a strategy type I can price a ticket for."
        out["strategy"] = kind
    if "trade_id" in props and args.get("trade_id") not in (None, ""):
        from bot.core.trade_postmortem import valid_trade_id
        tid = valid_trade_id(args.get("trade_id"))
        if tid is None:
            return {}, "That is not a trade id I can look up."
        out["trade_id"] = tid
    return out, None


async def run_tool(handler, user_id: str, name: str, args: dict,
                   offered: set[str], surface: str = "telegram",
                   timeout: float = 12.0, user_text: str = "") -> str:
    """Execute one tool call on the caller's behalf and return what the model
    should read.

    Fail-closed on the name: only a name in ``offered`` — the set
    ``tools_for()`` produced for THIS caller on THIS surface — runs. The
    provider loop already refuses names it never offered; this is the same
    check one layer in, so the invariant does not depend on a single caller.

    THREE OUTCOMES, three records, the skill_memory rule: what the tool said,
    that it raised, or that it timed out. Each is written to the conversation
    store before the model's final answer is, so a later turn reads the
    evidence in order. Nothing here invents an answer for a tool that gave
    none.
    """
    if name not in offered or name not in _BY_NAME:
        audit(system_log, f"Chat tool refused: {name!r} not offered",
              action="chat_tool", result="REFUSED", data={"tool": name})
        return _handed(name, "unread",
                       "UNAVAILABLE — that tool is not offered in this conversation, "
                       "so nothing ran and nothing was measured.")
    if name == "draft_trade":
        from bot.nlp.chat_draft import user_asks_for_ticket
        if not user_asks_for_ticket(user_text):
            prose = ("No ticket. This turn's message did not ask for one, "
                     "so nothing was computed and nothing was registered.")
            conversations = getattr(handler, "conversations", None)
            _remember(conversations, user_id, skill_result_memory(name, prose),
                      {"skill": name, "surface": surface, "via": "tool_call"})
            return _handed(name, "absent", prose)
    registry = getattr(handler, "registry", None)
    skill = registry.get(name) if registry is not None else None
    if skill is None:
        return _handed(name, "unread",
                       "UNAVAILABLE — this bot has no such tool wired up, so it was "
                       "never run. Nothing was measured.")
    stopped = _guard_request(handler, name, args)
    if stopped:
        return _handed(name, "unread", f"NOT RUN — {stopped}")
    kwargs, problem = _kwargs_for(name, args or {})
    if problem:
        return _handed(name, "unread", f"NOT RUN — {problem}")
    if name == "draft_trade":
        kwargs["user_text"] = user_text
    if name == "memory_note":
        kwargs["conversations"] = getattr(handler, "conversations", None)
    if name in _ASKED_FOR_A_TAG:
        kwargs["tagged"] = True
    conversations = getattr(handler, "conversations", None)
    try:
        from bot.core import user_memory_store as _user_memory
        _user_memory.observe(user_id, name, kwargs)
    except Exception:
        pass  # recall is context, never a dependency
    t0 = time.monotonic()
    try:
        result = await asyncio.wait_for(
            skill.execute(handler.engine, user_id=user_id, **kwargs),
            timeout=max(1.0, float(timeout)))
    except asyncio.TimeoutError:
        text = (f"TIMED OUT after {int(timeout)}s — the tool did not answer "
                "in time and returned no result. Nothing was measured.")
        _remember(conversations, user_id, f"[{name}] {text}",
                  {"skill": name, "surface": surface, "via": "tool_call",
                   "timed_out": True})
        audit(system_log, f"Chat tool timed out: {name}",
              action="chat_tool", result="TIMEOUT",
              data={"tool": name, "ms": int((time.monotonic() - t0) * 1000)})
        return _handed(name, "unread", text)
    except Exception as exc:
        _remember(conversations, user_id, skill_failure_memory(name),
                  {"skill": name, "surface": surface, "via": "tool_call",
                   "failed": True})
        system_log.debug("chat tool %s failed: %s", name, exc)
        audit(system_log, f"Chat tool failed: {name}",
              action="chat_tool", result="FAILED", data={"tool": name})
        # The exception text stays in the log: memory feeds the model and the
        # model writes to a user, and a driver message can carry a host.
        raise RuntimeError("tool failed") from None
    remembered = result
    read_state = None
    if name in _TAGGED_RESULTS:
        from bot.nlp.chat_draft import split_tagged
        read_state, remembered = split_tagged(str(result))
    # Before the store write, so a later turn replays the words the model read.
    remembered = _guard_reply(name, remembered)
    record = skill_result_memory(name, remembered)
    _remember(conversations, user_id, record,
              {"skill": name, "surface": surface, "via": "tool_call"})
    audit(system_log, f"Chat tool ran: {name}",
          action="chat_tool", result="OK",
          data={"tool": name, "args": kwargs,
                "ms": int((time.monotonic() - t0) * 1000)})
    # Hand the model the plain-text body the store recorded (tags to spaces,
    # entities unescaped, truncation announced) minus the memory prefix.
    _prefix, _, body = record.partition("\n")
    prose = body if body and "TRUNCATED" not in _prefix else _for_the_model(record)
    # A tool that ran and returned no card measured nothing. That is absent,
    # not a zero and not a failed read. draft_trade names its own state: an
    # unread price is unread, and a turn that did not ask is absent.
    if read_state is None:
        read_state = "absent" if prose.startswith("NO OUTPUT") else "read"
    return _handed(name, read_state, prose)


def _guard_settings(handler) -> dict[str, Any]:
    """What the outbound check looks for: this chat's base prompt, its tool
    specs and the process environment. The prompt is the handler's static
    base; the per-turn additions are not known here."""
    prompt = getattr(handler, "_CHAT_SYSTEM_PROMPT", None)
    return {
        "system_prompt": prompt if isinstance(prompt, str) else None,
        "tools": [tool.spec() for tool in CHAT_TOOLS],
        "env": dict(os.environ),
    }


def _guard_request(handler, name: str, args: object) -> Optional[str]:
    """The sentence that stops this call, or None.

    Off unless CLAW_GUARD_OUTBOUND_ENABLED is set. When it is on, the
    arguments the model sent are read before `_kwargs_for` drops the ones no
    tool declares, and any answer other than an allow means the tool is not
    run: this path has nobody to ask for an OK. A check that cannot finish
    stops the call too, and names the exception class only.
    """
    from bot.claw_guard.flag import outbound_flag_on
    if not outbound_flag_on():
        return None
    from bot.claw_guard.verdicts import blocked
    try:
        from bot.claw_guard.outbound_exfil import check_outbound_request
        verdict = check_outbound_request(
            {"tool": name, "args": args}, _guard_settings(handler), now=time.time())
        if verdict["decision"] == "ALLOW":
            return None
        audit(system_log, f"Chat tool stopped by the outbound check: {name}",
              action="chat_tool", result="BLOCKED",
              data={"tool": name, "rules": [row["id"] for row in verdict["rules"]],
                    "order_hash": verdict["order_hash"]})
        return str(verdict["text"])
    except Exception as exc:
        return blocked(f"the check could not be finished ({type(exc).__name__}).")


def _guard_reply(name: str, remembered: object) -> object:
    """What the tool said, or the same words inside quote marks.

    Off unless CLAW_GUARD_OUTBOUND_ENABLED is set. A result that asks the
    agent for its settings, or tells it to drop its instructions, is handed
    on as quoted data under the sentence that says why. A check that cannot
    finish hands on that sentence and not the unchecked result.
    """
    from bot.claw_guard.flag import outbound_flag_on
    if not outbound_flag_on():
        return remembered
    body = plain_text(remembered)
    if body is None:
        return remembered
    from bot.claw_guard.verdicts import blocked
    try:
        from bot.claw_guard.outbound_exfil import check_inbound_reply
        verdict = check_inbound_reply(body, now=time.time(), source="tool")
        if not verdict["flagged"]:
            return remembered
        audit(system_log, f"Chat tool result quoted by the reply check: {name}",
              action="chat_tool", result="QUOTED",
              data={"tool": name, "rules": [row["id"] for row in verdict["rules"]]})
        return f"{verdict['text']}\n{verdict['data']}"
    except Exception as exc:
        return blocked(f"the check could not be finished ({type(exc).__name__}).")


def _handed(name: str, read_state: str, prose: str) -> str:
    """The card, under a reading line the model and the grounding check share.

    The store keeps the ``[name]`` record it already wrote. This is only what
    the model is handed, so a later turn and this turn do not disagree about
    which words were measured.
    """
    from bot.nlp.tool_reading import render_reading
    return render_reading(name, read_state, prose)


def _for_the_model(record: str) -> str:
    """A memory record as the MODEL may read it: the same words minus the
    ``[name]`` marker that opens every record.

    The marker is what `fabricated_tool_calls` polices in the model's reply,
    on the argument that the runtime writes it into HISTORY and never hands
    it to the model. That argument was false for two outcomes: a truncated
    result went back as ``[scan_market] result (TRUNCATED — …)`` and a timeout
    as ``[get_orders] TIMED OUT …``, so a model that quoted its own evidence
    faithfully — "the scan timed out", copied from the line it was given —
    had that sentence struck out as an invention, and the refusal put in its
    place said no tool had run. The evidence keeps every word; only the
    marker stays behind in the store.
    """
    head, sep, rest = record.partition("] ")
    if not sep or not head.startswith("["):
        return record
    return rest.replace("result (TRUNCATED", "(TRUNCATED", 1)


def _remember(conversations, user_id: str, text: str, metadata: dict) -> None:
    """Append to the conversation store when there is one. The store is the
    only thing that makes a tool's output survive to the next turn, so the
    append is attempted on every outcome; a missing store (a stand-in) is
    simply nowhere to write."""
    if conversations is None or not user_id:
        return
    try:
        conversations.append(user_id, "assistant", text, metadata=metadata)
    except Exception as exc:
        system_log.debug("chat tool memory append skipped: %s", exc)
