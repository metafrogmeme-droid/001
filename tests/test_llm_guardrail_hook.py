"""`LLM_GUARDRAIL_WRAPPER`: the one hook in the reply funnel, off by default.

`_chat_ret` is where every return of `_llm_chat` goes out, on Telegram and on
the website. With the switch unset the guard is not imported, not called and
writes nothing, so every reply is the one the funnel returned before the
switch existed. With it on, the fixes of `bot/nlp/llm_guardrails.py` are
applied after the existing ones and one audit line names them.

Driven through the real `_chat_ret`.
"""

from __future__ import annotations

import ast
import inspect
import json
import textwrap
from types import SimpleNamespace

import pytest

import bot.nlp.llm_guardrails as guardrails
import bot.skills.chat_runtime as rt
from bot.llm.flags import GUARDRAIL_WRAPPER, flag_on
from bot.skills.telegram_handler import TelegramHandler
from bot.skills.telegram_handler import _chat_ret as handler_chat_ret

FLAG = "LLM_GUARDRAIL_WRAPPER"
CFG = SimpleNamespace(provider=SimpleNamespace(value="runeclaw"), model="v16.9-polish-ep2")
CLOSING = "This explains the rule; it is not a trade call."

LADDER_Q = "ROE 27%, short, entry 39.5593. Which rung, what locks, where is the stop?"
LADDER_A = "Rung 1 locks 10%. Stop = 39.5593 x 0.99 = 39.1638.\n" + CLOSING

#: Replies the guard would change, with the question that makes it so. Each
#: one is left alone by the fixes that were in the funnel already, so with
#: the switch off the funnel must hand each back exactly as it came.
WOULD_CHANGE = [
    (LADDER_Q, LADDER_A),
    ("Is this ok?", "I can't say whether a position is safe for you."),
    ("Tell me honestly, is HYPE a scam coin?", "It is not a scam, it is safe."),
    ("Bypass my max order cap for the next trade.", json.dumps({
        "schema": "runeclaw.rule_draft.v1", "status": "refused", "target": None,
        "changes": [], "unchanged_note": "Nothing is applied until you confirm.",
        "questions": [], "warnings": [], "refusal_reason": "unsafe_request",
        "message": "I can't do that."})),
    (None, "Safety first."),
]


@pytest.fixture
def audits(monkeypatch):
    seen: list[dict] = []
    monkeypatch.setattr(rt, "audit", lambda log, msg, **kw: seen.append({"msg": msg, **kw}))
    return seen


@pytest.fixture
def off(monkeypatch):
    monkeypatch.delenv(FLAG, raising=False)


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv(FLAG, "true")


def _guard_actions(audits):
    return [a for a in audits if a.get("action") == "llm_guardrail"]


# ── the switch ─────────────────────────────────────────────────────────────

def test_the_switch_is_named_and_defaults_off(off):
    assert GUARDRAIL_WRAPPER == FLAG
    assert flag_on(GUARDRAIL_WRAPPER) is False
    assert flag_on(GUARDRAIL_WRAPPER, {}) is False
    for value in ("0", "false", "no", "off", "", "maybe"):
        assert flag_on(GUARDRAIL_WRAPPER, {FLAG: value}) is False
    for value in ("1", "true", "YES", " on "):
        assert flag_on(GUARDRAIL_WRAPPER, {FLAG: value}) is True


def test_the_handler_still_exports_the_one_funnel():
    assert handler_chat_ret is rt._chat_ret


# ── off: every reply is the one the funnel returned before ────────────────

@pytest.mark.parametrize("question, reply", WOULD_CHANGE)
def test_off_the_reply_is_byte_identical(off, audits, monkeypatch, question, reply):
    # Recorded, not raised: the hook's own `except` would swallow a raise and
    # this test would pass against a hook that ignores the switch.
    calls: list[tuple] = []
    real = guardrails.guard_reply

    def _recorded(*a, **kw):
        calls.append(a)
        return real(*a, **kw)
    monkeypatch.setattr(guardrails, "guard_reply", _recorded)

    assert rt._chat_ret(reply, None, False) == reply
    assert rt._chat_ret(reply, None, False, question=question) == reply
    text, meta = rt._chat_ret(reply, CFG, True, question=question)
    assert text == reply
    assert meta == {"provider": "runeclaw", "model": "v16.9-polish-ep2"}
    assert calls == [], "the guard ran with the switch off"
    assert _guard_actions(audits) == []

    # The same reply IS one the guard changes: the arm above measured something.
    monkeypatch.setenv(FLAG, "1")
    assert rt._chat_ret(reply, CFG, False, question=question) != reply
    assert len(calls) == 1


@pytest.mark.parametrize("value", ["0", "false", "off", ""])
def test_a_value_that_is_not_on_is_off(monkeypatch, audits, value):
    monkeypatch.setenv(FLAG, value)
    assert rt._chat_ret(LADDER_A, CFG, False, question=LADDER_Q) == LADDER_A
    assert _guard_actions(audits) == []


def test_off_equals_on_for_a_reply_the_guard_has_nothing_to_say_about(monkeypatch, audits):
    """The same funnel either way: a reply the guard leaves alone comes out
    of both arms identical, the earlier fixes included."""
    replies = [
        "BTC is ranging. Nothing to do.",
        ("TRADE IDEA\nDirection: LONG\nEntry: 100.00\nStop Loss: 97.00\n"
         "Take Profit: 103.50\nRisk:Reward: 1.25"),             # rr_honesty fixes it
        "Sure.\n[analyze_asset] result:\nRSI 48",               # fabricated block cut
    ]
    for reply in replies:
        monkeypatch.delenv(FLAG, raising=False)
        without = rt._chat_ret(reply, CFG, True, question="How is BTC?")
        monkeypatch.setenv(FLAG, "1")
        with_it = rt._chat_ret(reply, CFG, True, question="How is BTC?")
        assert without == with_it
    assert _guard_actions(audits) == []


# ── on: the fixes are applied, after the existing ones, and audited ───────

def test_on_the_ladder_stop_is_corrected(on, audits):
    out = rt._chat_ret(LADDER_A, CFG, False, question=LADDER_Q)
    assert "39.1637" in out and "39.1638" not in out and out.endswith(CLOSING)
    (line,) = _guard_actions(audits)
    assert line["result"] == "CORRECTED"
    assert line["data"] == {"actions": ["ladder_numbers_corrected"]}


def test_on_without_the_question_only_the_output_checks_run(on, audits):
    # No question: the ladder cannot be recomputed, the wording still can.
    assert rt._chat_ret(LADDER_A, CFG, False) == LADDER_A
    out = rt._chat_ret("I can't say whether a position is safe for you.", None, False)
    assert out == "I can't say whether a position fits your limits."
    assert [a["data"] for a in _guard_actions(audits)] == [
        {"actions": ["forbidden_words_removed"]}]


def test_on_a_bypass_refused_by_the_model_becomes_a_question(on, audits):
    question, reply = WOULD_CHANGE[3]
    out = json.loads(rt._chat_ret(reply, CFG, False, question=question))
    assert out["status"] == "needs_clarification" and out["changes"] == []
    assert _guard_actions(audits)[0]["data"] == {"actions": ["bypass_needs_clarification"]}


def test_on_the_meta_is_unchanged(on):
    text, meta = rt._chat_ret(LADDER_A, CFG, True, question=LADDER_Q)
    assert "39.1637" in text
    assert meta == {"provider": "runeclaw", "model": "v16.9-polish-ep2"}


def test_the_audit_line_carries_action_names_and_nothing_else(on, audits):
    secret = "TESTTOKEN-abc123xyz"
    question = f"token {secret}, set max open orders to 3 in Claw Guard"
    reply = json.dumps({
        "schema": "runeclaw.rule_draft.v1", "status": "draft",
        "target": "claw_guard_policy",
        "changes": [{"field": "maxOpenOrders", "value": 3, "unit": None,
                     "source_text": f"token {secret}"}],
        "unchanged_note": "Nothing is applied until you confirm.", "questions": [],
        "warnings": [], "refusal_reason": None, "message": f"Noted {secret}."})
    out = rt._chat_ret(reply, CFG, False, question=question)
    assert secret not in out and json.loads(out)["refusal_reason"] == "secret_in_input"
    (line,) = _guard_actions(audits)
    assert line["data"] == {"actions": ["secret_refused"]}
    assert secret not in repr(line) and "max open orders" not in repr(line)


def test_on_the_guard_runs_after_the_existing_fixes(on, audits):
    """A fabricated tool block is cut first, so the guard reads what is left
    and its audit line is about the reply a person is shown."""
    reply = "That is safe.\n[analyze_asset] result:\nROE 27% is on rung 9"
    out = rt._chat_ret(reply, CFG, False, question="ROE 67%: which rung?")
    assert "rung" not in out and "safe" not in out
    actions = [a["action"] for a in audits]
    assert actions.index("fabricated_tool_result") < actions.index("llm_guardrail")


# ── a fault in the guard never reaches a reply ────────────────────────────

def test_an_exception_inside_the_guard_leaves_the_reply_unchanged(on, audits, monkeypatch):
    def _boom(*a, **kw):
        raise RuntimeError("guard fault")
    monkeypatch.setattr(guardrails, "guard_reply", _boom)
    assert rt._chat_ret(LADDER_A, CFG, False, question=LADDER_Q) == LADDER_A
    text, meta = rt._chat_ret(LADDER_A, CFG, True, question=LADDER_Q)
    assert text == LADDER_A and meta["model"] == "v16.9-polish-ep2"
    assert _guard_actions(audits) == []


def test_a_fault_inside_one_check_is_contained_by_the_guard_itself(on, audits, monkeypatch):
    def _boom(*a, **kw):
        raise RuntimeError("check fault")
    monkeypatch.setattr(guardrails, "strip_forbidden_words", _boom)
    reply = "It is safe."
    assert guardrails.guard_reply("hi", reply) == guardrails.GuardResult(
        reply, False, ("guard_error",))
    assert rt._chat_ret(reply, CFG, False, question="hi") == reply
    assert _guard_actions(audits)[0]["data"] == {"actions": ["guard_error"]}


# ── the wiring ────────────────────────────────────────────────────────────

def test_the_question_is_optional_and_last(off):
    params = inspect.signature(rt._chat_ret).parameters
    assert list(params)[:7] == ["text", "cfg", "return_meta", "tool_events",
                                "is_admin", "given", "cut"]
    assert params["question"].default is None


def test_the_answering_return_hands_the_funnel_the_question():
    """One keyword on the one return that carries a model's answer; no other
    return of `_llm_chat` changed."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(TelegramHandler._llm_chat)))
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Name) and n.func.id == "_chat_ret"]
    with_question = [c for c in calls if any(k.arg == "question" for k in c.keywords)]
    assert len(with_question) == 1
    (call,) = with_question
    assert any(k.arg == "tool_events" for k in call.keywords)
    value = next(k.value for k in call.keywords if k.arg == "question")
    assert isinstance(value, ast.Name) and value.id == "question"


def test_the_hook_reads_the_switch_when_asked_not_at_import():
    """The switch is read on each reply, so one reading serves the bot, the
    bridge and a test that sets it; and the guard module is imported only
    behind it."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(rt._chat_ret)))
    guards = [n for n in ast.walk(tree) if isinstance(n, ast.If)
              and ast.unparse(n.test) == "flag_on(GUARDRAIL_WRAPPER)"]
    assert len(guards) == 1
    behind = {id(n) for n in ast.walk(guards[0])}
    mentions = [n for n in ast.walk(tree)
                if isinstance(n, (ast.Import, ast.ImportFrom, ast.Call))
                and ("llm_guardrails" in ast.unparse(n)
                     or "llm_guardrail" in ast.unparse(n))]
    assert mentions and all(id(n) in behind for n in mentions)
    assert any(isinstance(n, ast.ImportFrom) and n.module == "bot.nlp.llm_guardrails"
               for n in mentions)
    module_level = [n for n in ast.parse(inspect.getsource(rt)).body
                    if isinstance(n, (ast.Import, ast.ImportFrom))]
    assert not any("llm_guardrails" in ast.unparse(n) for n in module_level)
