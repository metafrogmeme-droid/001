"""An admin's chat is not refused by the day's DOLLAR bounds, when the owner says so.

`LLM_BUDGET_EXEMPT_SELF_HOSTED` lets a $0 call past the dollar gates. An
admin whose self-hosted model is down falls back to paid Haiku 5.5, and on a
day whose dollars are spent that fallback was skipped, so the operator's own
chat went quiet. The owner's decision (18 Dec 2026): an admin's chat is not
held to the dollar bounds at all.

`LLM_BUDGET_EXEMPT_ADMIN_CHAT` (default off) is that decision, as one more
argument to the one helper the reply and the rolling-note fold already ask
(`budget_bound_for`). It exempts an admin's CHAT scope and nothing else: a
member, the anonymous preview and the trade analysis read the bound they read
before, and the daily CALL limit refuses an admin like anyone.

The turns themselves are driven in
tests/test_self_hosted_chat_falls_back_to_haiku_and_is_not_refused_on_dollars.py.
Here: the helper, and the /costs card that would otherwise tell the operator
their chat had stopped.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

from bot.core.cost import (
    CHAT_OWN_BOUND,
    CHAT_SHARE_BOUND,
    PUBLIC_SHARE_BOUND,
    SCOPE_CHAT,
    SCOPE_PUBLIC,
    SCOPE_THESIS,
    SCOPE_USER,
    THESIS_DOLLAR_BOUND,
    USER_SHARE_BOUND,
    CostTracker,
    budget_bound_for,
    budget_reading,
)
from bot.llm.flags import BUDGET_EXEMPT_ADMIN_CHAT, BUDGET_EXEMPT_SELF_HOSTED
from bot.skills import skill_registry as SR

ON = {BUDGET_EXEMPT_ADMIN_CHAT: "true"}
OFF: dict = {}

#: $3.00 per million prompt tokens.
_PAID_MODEL = "claude-sonnet-4-6"
PAID = "anthropic"


def _cfg(**over):
    base = dict(daily_call_limit=500, daily_budget_usd=1.0, chat_budget_share=0.5,
                chat_budget_usd=None, thesis_budget_usd=None,
                public_chat_budget_share=0.2, user_chat_budget_share=0.25)
    base.update(over)
    return SimpleNamespace(**base)


def _spent(usd: float, category: str, **kw) -> CostTracker:
    cost = CostTracker()
    cost.record_llm(model=_PAID_MODEL, prompt_tokens=int(round(usd / 3.0 * 1_000_000)),
                    completion_tokens=0, category=category, **kw)
    return cost


def _total_spent():
    return _spent(1.01, "thesis").snapshot()


def _chat_share_spent():
    return _spent(0.60, "chat").snapshot()


#: Every dollar gate an admin's chat turn can reach. (name, snapshot, cfg, word)
ADMIN_CHAT_GATES = [
    ("daily dollar budget", _total_spent, _cfg(), "daily dollar budget"),
    ("chat share", _chat_share_spent, _cfg(), CHAT_SHARE_BOUND),
    ("chat own cap", _chat_share_spent, _cfg(chat_budget_usd=0.5), CHAT_OWN_BOUND),
]
_IDS = [g[0] for g in ADMIN_CHAT_GATES]


# ── the helper ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("name,snap,cfg,word", ADMIN_CHAT_GATES, ids=_IDS)
def test_the_fixture_reaches_the_gate_it_names(name, snap, cfg, word):
    assert budget_bound_for(snap(), cfg, PAID, scope=SCOPE_CHAT, env=OFF) == word


@pytest.mark.parametrize("name,snap,cfg,word", ADMIN_CHAT_GATES, ids=_IDS)
def test_flag_on_an_admins_paid_chat_call_passes_every_dollar_gate(name, snap, cfg, word):
    assert budget_bound_for(snap(), cfg, PAID, scope=SCOPE_CHAT, admin=True, env=ON) == ""


@pytest.mark.parametrize("name,snap,cfg,word", ADMIN_CHAT_GATES, ids=_IDS)
def test_flag_on_a_caller_who_is_not_an_admin_is_refused_with_the_same_word(
        name, snap, cfg, word):
    """The switch exempts an admin, not a day and not the CHAT scope: an
    unattributed turn reads that scope too and is not an admin's."""
    assert budget_bound_for(snap(), cfg, PAID, scope=SCOPE_CHAT, admin=False, env=ON) == word
    assert budget_bound_for(snap(), cfg, PAID, scope=SCOPE_CHAT, env=ON) == word


@pytest.mark.parametrize("name,snap,cfg,word", ADMIN_CHAT_GATES, ids=_IDS)
def test_flag_off_an_admin_reads_what_everyone_read_before(name, snap, cfg, word):
    assert budget_bound_for(snap(), cfg, PAID, scope=SCOPE_CHAT, admin=True, env=OFF) == word


def test_a_members_own_share_is_not_an_admins_exemption():
    """`admin=True` beside the member scope exempts nothing: the scope is the
    caller's, and an admin is never asked this one."""
    snap = _spent(0.20, "chat", user="u1").snapshot()
    for admin in (False, True):
        assert budget_bound_for(snap, _cfg(), PAID, scope=SCOPE_USER, user="u1",
                                admin=admin, env=ON) == USER_SHARE_BOUND


def test_the_anonymous_preview_is_never_an_admins_turn():
    snap = _spent(0.12, "chat", public=True).snapshot()
    for admin in (False, True):
        assert budget_bound_for(snap, _cfg(), PAID, scope=SCOPE_PUBLIC,
                                admin=admin, env=ON) == PUBLIC_SHARE_BOUND


def test_the_trade_analysis_is_not_chat_and_is_still_held():
    for admin in (False, True):
        assert budget_bound_for(_total_spent(), _cfg(), PAID, scope=SCOPE_THESIS,
                                admin=admin, env=ON) == THESIS_DOLLAR_BOUND


def test_the_daily_call_limit_still_refuses_an_admin():
    cost = CostTracker()
    for _ in range(3):
        cost.record_llm(model=_PAID_MODEL, prompt_tokens=0, completion_tokens=0,
                        category="chat")
    cfg = _cfg(daily_call_limit=3)
    assert budget_bound_for(cost.snapshot(), cfg, PAID, scope=SCOPE_CHAT,
                            admin=True, env=ON) == "daily call limit"


@pytest.mark.parametrize("value", ["", "0", "false", "no", "off", "maybe", "2"])
def test_only_an_explicit_yes_turns_the_exemption_on(value):
    env = {BUDGET_EXEMPT_ADMIN_CHAT: value}
    assert budget_bound_for(_total_spent(), _cfg(), PAID, scope=SCOPE_CHAT,
                            admin=True, env=env) == "daily dollar budget"


@pytest.mark.parametrize("value", ["1", "true", "TRUE", " yes ", "on"])
def test_an_explicit_yes_is_read(value):
    env = {BUDGET_EXEMPT_ADMIN_CHAT: value}
    assert budget_bound_for(_total_spent(), _cfg(), PAID, scope=SCOPE_CHAT,
                            admin=True, env=env) == ""


def test_the_environment_is_read_when_none_is_handed_in(monkeypatch):
    monkeypatch.delenv(BUDGET_EXEMPT_ADMIN_CHAT, raising=False)
    snap = _total_spent()
    assert budget_bound_for(snap, _cfg(), PAID, scope=SCOPE_CHAT, admin=True) != ""
    monkeypatch.setenv(BUDGET_EXEMPT_ADMIN_CHAT, "true")
    assert budget_bound_for(snap, _cfg(), PAID, scope=SCOPE_CHAT, admin=True) == ""
    assert budget_bound_for(snap, _cfg(), PAID, scope=SCOPE_CHAT) != ""


def test_the_two_exemptions_are_two_switches():
    """Neither turns the other on. The self-hosted one exempts a provider for
    everyone; this one exempts an admin on any provider."""
    snap = _total_spent()
    self_hosted_only = {BUDGET_EXEMPT_SELF_HOSTED: "true"}
    assert budget_bound_for(snap, _cfg(), PAID, scope=SCOPE_CHAT, admin=True,
                            env=self_hosted_only) == "daily dollar budget"
    assert budget_bound_for(snap, _cfg(), "runeclaw", scope=SCOPE_CHAT, admin=False,
                            env=ON) == "daily dollar budget"
    assert budget_bound_for(snap, _cfg(), "runeclaw", scope=SCOPE_CHAT, admin=True,
                            env=ON) == ""
    assert budget_bound_for(snap, _cfg(), "runeclaw", scope=SCOPE_CHAT, admin=False,
                            env=self_hosted_only) == ""


def test_a_provider_nobody_named_is_exempt_for_an_admin_too():
    """The exemption is the caller's, so it does not wait on a provider."""
    assert budget_bound_for(_total_spent(), _cfg(), None, scope=SCOPE_CHAT,
                            admin=True, env=ON) == ""
    assert budget_bound_for(_total_spent(), _cfg(), None, scope=SCOPE_CHAT,
                            admin=False, env=ON) == "daily dollar budget"


# ── the /costs card: "chat has stopped" is not true of the reader ───────────

OP = "7400001"
_STOPPED = "Chat has stopped for today: daily dollar budget reached."
_MEMBERS = "Chat has stopped for members today: daily dollar budget reached."
_ADMIN = "Admin chat is exempt from the dollar bounds"


@pytest.fixture
def card(monkeypatch):
    cfg = replace(SR.CONFIG.llm, daily_budget_usd=1.0, chat_budget_share=0.5,
                  chat_budget_usd=None, thesis_budget_usd=None, daily_call_limit=500)
    monkeypatch.setattr(SR, "CONFIG", replace(SR.CONFIG, llm=cfg))
    monkeypatch.delenv(BUDGET_EXEMPT_ADMIN_CHAT, raising=False)

    def _card(cost: CostTracker) -> str:
        engine = SimpleNamespace(cost=cost, _is_operator_user=lambda uid: uid == OP)
        return asyncio.run(SR.CostBreakdownSkill().execute(engine, user_id=OP))

    _card.cfg = cfg
    return _card


def test_the_reading_carries_the_admins_own_bound(card, monkeypatch):
    snap = _spent(1.01, "thesis").snapshot()
    off = budget_reading(snap, card.cfg)
    assert off["chat_bound"] == off["admin_chat_bound"] == "daily dollar budget"
    monkeypatch.setenv(BUDGET_EXEMPT_ADMIN_CHAT, "true")
    on = budget_reading(snap, card.cfg)
    assert on["chat_bound"] == "daily dollar budget", "members are still stopped"
    assert on["admin_chat_bound"] == ""


def test_off_the_card_says_chat_has_stopped_as_it_did(card):
    out = card(_spent(1.01, "thesis"))
    assert _STOPPED in out
    assert _ADMIN not in out and "for members" not in out


def test_on_the_card_says_who_is_stopped_and_who_is_not(card, monkeypatch):
    monkeypatch.setenv(BUDGET_EXEMPT_ADMIN_CHAT, "true")
    out = card(_spent(1.01, "thesis"))
    assert _MEMBERS in out
    assert _ADMIN in out and "still booked" in out
    assert _STOPPED not in out


def test_on_a_call_limit_stops_the_admin_too_and_the_card_says_so(card, monkeypatch):
    """The other arm: the admin line is about dollars, not about the switch."""
    monkeypatch.setenv(BUDGET_EXEMPT_ADMIN_CHAT, "true")
    monkeypatch.setattr(SR, "CONFIG", replace(SR.CONFIG, llm=replace(
        card.cfg, daily_call_limit=1)))
    cost = CostTracker()
    cost.record_llm(model=_PAID_MODEL, prompt_tokens=0, completion_tokens=0,
                    category="chat")
    out = card(cost)
    assert "Chat has stopped for today: daily call limit reached." in out
    assert _ADMIN not in out and "for members" not in out


def test_on_and_under_budget_the_card_has_no_stopped_line(card, monkeypatch):
    monkeypatch.setenv(BUDGET_EXEMPT_ADMIN_CHAT, "true")
    out = card(_spent(0.10, "thesis"))
    assert "stopped" not in out and _ADMIN not in out
