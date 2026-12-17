"""A $0 call to this install's own model server is not a dollar the budget spends.

17 Dec 2026, production: Sonnet analysis spent the day's dollar budget by
03:01Z. From then on trade analysis ran on rules and chat was refused,
although the scan, thesis and learning tiers pointed at the self-hosted
`runeclaw` model, which costs nothing per call. The dollar gates ran before
anyone knew which provider would answer.

`LLM_BUDGET_EXEMPT_SELF_HOSTED` (default off) lets a call whose provider is
`runeclaw` or `ollama` past every DOLLAR gate. The daily CALL limit still
binds it, and a paid provider is refused exactly as before. One helper,
`budget_bound_for`, answers for the analyzer, chat and the rolling-note fold.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from bot.core import cost as cost_mod
from bot.core.cost import (
    CHAT_OWN_BOUND,
    CHAT_SHARE_BOUND,
    PUBLIC_SHARE_BOUND,
    SCOPE_CHAT,
    SCOPE_PUBLIC,
    SCOPE_THESIS,
    SCOPE_USER,
    SELF_HOSTED_PROVIDERS,
    THESIS_DOLLAR_BOUND,
    USER_SHARE_BOUND,
    CostTracker,
    budget_bound_for,
    chat_budget_bound,
    dollar_gates_bind,
    public_chat_budget_bound,
    resolve_llm_price,
    thesis_dollar_exhausted,
    user_chat_budget_bound,
)
from bot.llm.flags import BUDGET_EXEMPT_SELF_HOSTED
from bot.llm.provider import CHAT_HAIKU_MODEL, LLMProvider

ON = {BUDGET_EXEMPT_SELF_HOSTED: "true"}
OFF: dict = {}

#: $3.00 per million prompt tokens.
_PAID_MODEL = "claude-sonnet-4-6"
_SELF_HOSTED_MODEL = "pbdes2022/humanoid-traders:v16.9-14b"


def _cfg(**over):
    base = dict(daily_call_limit=500, daily_budget_usd=1.0, chat_budget_share=0.5,
                chat_budget_usd=None, thesis_budget_usd=None,
                public_chat_budget_share=0.2, user_chat_budget_share=0.25)
    base.update(over)
    return SimpleNamespace(**base)


def _spend(cost: CostTracker, usd: float, category: str, **kw) -> None:
    cost.record_llm(model=_PAID_MODEL, prompt_tokens=int(round(usd / 3.0 * 1_000_000)),
                    completion_tokens=0, category=category, **kw)


def _calls(cost: CostTracker, n: int, **kw) -> None:
    for _ in range(n):
        cost.record_llm(model=_PAID_MODEL, prompt_tokens=0, completion_tokens=0,
                        category="chat", **kw)


# ── Each dollar gate, reached. (name, snapshot builder, cfg, scope, user, word)

def _total_spent():
    c = CostTracker()
    _spend(c, 1.01, "thesis")
    return c.snapshot()


def _chat_share_spent():
    c = CostTracker()
    _spend(c, 0.60, "chat")
    return c.snapshot()


def _public_share_spent():
    c = CostTracker()
    _spend(c, 0.12, "chat", public=True)
    return c.snapshot()


def _user_share_spent():
    c = CostTracker()
    _spend(c, 0.20, "chat", user="u1")
    return c.snapshot()


DOLLAR_GATES = [
    ("daily dollar budget", _total_spent, _cfg(), SCOPE_CHAT, "", "daily dollar budget"),
    ("chat share", _chat_share_spent, _cfg(), SCOPE_CHAT, "", CHAT_SHARE_BOUND),
    ("chat own cap", _chat_share_spent, _cfg(chat_budget_usd=0.5), SCOPE_CHAT, "",
     CHAT_OWN_BOUND),
    ("public share", _public_share_spent, _cfg(), SCOPE_PUBLIC, "", PUBLIC_SHARE_BOUND),
    ("user share", _user_share_spent, _cfg(), SCOPE_USER, "u1", USER_SHARE_BOUND),
    ("thesis", _total_spent, _cfg(), SCOPE_THESIS, "", THESIS_DOLLAR_BOUND),
]
_IDS = [g[0] for g in DOLLAR_GATES]


def _old_reading(snap, cfg, scope, user) -> str:
    """What the three callers asked before the helper existed."""
    if scope == SCOPE_THESIS:
        return THESIS_DOLLAR_BOUND if thesis_dollar_exhausted(snap, cfg) else ""
    if scope == SCOPE_PUBLIC:
        return public_chat_budget_bound(snap, cfg)
    if scope == SCOPE_USER:
        return user_chat_budget_bound(snap, cfg, user)
    return chat_budget_bound(snap, cfg)


def test_the_two_self_hosted_providers_are_the_keyless_ones():
    """One list of what "self-hosted" means: the providers that run with no
    key because they are this install's own endpoints."""
    from bot.llm import provider as prov
    assert SELF_HOSTED_PROVIDERS == {p.value for p in prov._KEYLESS_PROVIDERS}
    assert SELF_HOSTED_PROVIDERS == {"runeclaw", "ollama"}


@pytest.mark.parametrize("name,snap,cfg,scope,user,word", DOLLAR_GATES, ids=_IDS)
def test_the_fixture_reaches_the_gate_it_names(name, snap, cfg, scope, user, word):
    assert _old_reading(snap(), cfg, scope, user) == word


@pytest.mark.parametrize("provider", ["runeclaw", "ollama"])
@pytest.mark.parametrize("name,snap,cfg,scope,user,word", DOLLAR_GATES, ids=_IDS)
def test_flag_on_a_self_hosted_call_passes_every_dollar_gate(
        name, snap, cfg, scope, user, word, provider):
    assert budget_bound_for(snap(), cfg, provider, scope=scope, user=user, env=ON) == ""


@pytest.mark.parametrize("provider", ["anthropic", "grok", "gemini", "groq", ""])
@pytest.mark.parametrize("name,snap,cfg,scope,user,word", DOLLAR_GATES, ids=_IDS)
def test_flag_on_a_paid_call_is_still_refused_with_the_same_word(
        name, snap, cfg, scope, user, word, provider):
    assert budget_bound_for(snap(), cfg, provider, scope=scope, user=user, env=ON) == word


@pytest.mark.parametrize("provider", ["runeclaw", "ollama", "anthropic", "grok"])
@pytest.mark.parametrize("name,snap,cfg,scope,user,word", DOLLAR_GATES, ids=_IDS)
def test_flag_off_every_provider_reads_what_it_read_before(
        name, snap, cfg, scope, user, word, provider):
    s = snap()
    assert budget_bound_for(s, cfg, provider, scope=scope, user=user, env=OFF) \
        == _old_reading(s, cfg, scope, user) == word


@pytest.mark.parametrize("value", ["", "0", "false", "off", "no", "maybe"])
def test_only_an_explicit_yes_turns_the_exemption_on(value):
    env = {BUDGET_EXEMPT_SELF_HOSTED: value}
    assert dollar_gates_bind("runeclaw", env) is True
    assert budget_bound_for(_total_spent(), _cfg(), "runeclaw", scope=SCOPE_CHAT,
                            env=env) == "daily dollar budget"


@pytest.mark.parametrize("value", ["1", "true", "TRUE", " yes ", "on"])
def test_an_explicit_yes_is_read(value):
    assert dollar_gates_bind("runeclaw", {BUDGET_EXEMPT_SELF_HOSTED: value}) is False


def test_the_provider_may_be_the_enum_or_its_name():
    assert dollar_gates_bind(LLMProvider.RUNECLAW, ON) is False
    assert dollar_gates_bind(LLMProvider.OLLAMA, ON) is False
    assert dollar_gates_bind(LLMProvider.ANTHROPIC, ON) is True
    assert dollar_gates_bind("RuneClaw", ON) is False


def test_a_provider_nobody_named_is_held_to_the_dollar_gates():
    """Absent is not self-hosted: a caller that cannot say who answers is
    refused like a paid one."""
    assert dollar_gates_bind(None, ON) is True
    assert budget_bound_for(_total_spent(), _cfg(), None, scope=SCOPE_CHAT,
                            env=ON) == "daily dollar budget"


def test_the_environment_is_read_when_none_is_handed_in(monkeypatch):
    monkeypatch.delenv(BUDGET_EXEMPT_SELF_HOSTED, raising=False)
    assert dollar_gates_bind("runeclaw") is True
    monkeypatch.setenv(BUDGET_EXEMPT_SELF_HOSTED, "true")
    assert dollar_gates_bind("runeclaw") is False


# ── The CALL limits bind every provider, exempt or not ──────────────────────

@pytest.mark.parametrize("provider", ["runeclaw", "ollama", "anthropic"])
def test_the_daily_call_limit_still_refuses_a_self_hosted_call(provider):
    c = CostTracker()
    _calls(c, 3)
    cfg = _cfg(daily_call_limit=3)
    for scope in (SCOPE_CHAT, SCOPE_PUBLIC, SCOPE_USER):
        assert budget_bound_for(c.snapshot(), cfg, provider, scope=scope, user="u1",
                                env=ON) == "daily call limit"
    under = CostTracker()
    _calls(under, 2)
    assert budget_bound_for(under.snapshot(), cfg, provider, scope=SCOPE_CHAT,
                            env=ON) == ""


def test_the_public_call_share_still_refuses_a_self_hosted_call():
    """20% of 10 calls is 2: the preview's third anonymous turn is refused on
    its share of the CALL limit, which is not a dollar gate."""
    c = CostTracker()
    _calls(c, 2, public=True)
    cfg = _cfg(daily_call_limit=10, daily_budget_usd=100.0)
    assert budget_bound_for(c.snapshot(), cfg, "runeclaw", scope=SCOPE_PUBLIC,
                            env=ON) == PUBLIC_SHARE_BOUND
    one = CostTracker()
    _calls(one, 1, public=True)
    assert budget_bound_for(one.snapshot(), cfg, "runeclaw", scope=SCOPE_PUBLIC,
                            env=ON) == ""


def test_one_users_call_share_still_refuses_a_self_hosted_call():
    """25% of 8 calls is 2."""
    c = CostTracker()
    _calls(c, 2, user="u1")
    cfg = _cfg(daily_call_limit=8, daily_budget_usd=100.0)
    assert budget_bound_for(c.snapshot(), cfg, "runeclaw", scope=SCOPE_USER,
                            user="u1", env=ON) == USER_SHARE_BOUND
    assert budget_bound_for(c.snapshot(), cfg, "runeclaw", scope=SCOPE_USER,
                            user="u2", env=ON) == ""


def test_the_thesis_scope_has_no_call_limit_of_its_own_here():
    """The analyzer counts its own calls (`_llm_calls_today`) before it asks;
    this scope answers the dollar question only, and says so by returning
    nothing for a ledger that is over on calls and under on dollars."""
    c = CostTracker()
    _calls(c, 5)
    assert budget_bound_for(c.snapshot(), _cfg(daily_call_limit=3), "anthropic",
                            scope=SCOPE_THESIS, env=ON) == ""


def test_a_thesis_cap_of_its_own_is_exempted_too():
    c = CostTracker()
    _spend(c, 0.30, "thesis")
    cfg = _cfg(thesis_budget_usd=0.25)
    assert budget_bound_for(c.snapshot(), cfg, "anthropic", scope=SCOPE_THESIS,
                            env=ON) == THESIS_DOLLAR_BOUND
    assert budget_bound_for(c.snapshot(), cfg, "runeclaw", scope=SCOPE_THESIS,
                            env=ON) == ""
    assert budget_bound_for(c.snapshot(), cfg, "runeclaw", scope=SCOPE_THESIS,
                            env=OFF) == THESIS_DOLLAR_BOUND


def test_an_unknown_scope_is_an_error_not_a_pass():
    with pytest.raises(ValueError):
        budget_bound_for(_total_spent(), _cfg(), "runeclaw", scope="everything", env=ON)


def test_the_bounds_keep_their_old_answer_when_asked_the_old_way():
    """`dollars` defaults to True on all three, so every existing caller and
    test reads what it read."""
    s = _chat_share_spent()
    assert chat_budget_bound(s, _cfg()) == CHAT_SHARE_BOUND
    assert chat_budget_bound(s, _cfg(), dollars=False) == ""
    assert public_chat_budget_bound(_public_share_spent(), _cfg(), dollars=False) == ""
    assert user_chat_budget_bound(_user_share_spent(), _cfg(), "u1", dollars=False) == ""


# ── The self-hosted models are PRICED at $0 under the flag ──────────────────

@pytest.mark.parametrize("model", [_SELF_HOSTED_MODEL, "runeclaw-v6", "runeclaw",
                                   "humanoid-traders:v16.9-14b",
                                   "PBDES2022/Humanoid-Traders:v17"])
def test_flag_on_the_self_hosted_models_have_a_price_and_it_is_zero(model):
    price, _exact = resolve_llm_price(model, env=ON)
    assert price is not None, "UNPRICED: the cost card would say the cost is unknown"
    assert price["in"] == 0.0 and price["out"] == 0.0


@pytest.mark.parametrize("model", [_SELF_HOSTED_MODEL, "runeclaw-v6"])
def test_flag_off_they_are_unpriced_as_they_were(model):
    assert resolve_llm_price(model, env=OFF) == (None, False)


def test_the_zero_price_never_reaches_a_paid_model():
    """The $0 row matches by prefix. No paid id may fall into it, and every
    paid id keeps the row it had."""
    for model in list(cost_mod.LLM_PRICING) + ["grok-4.5", "gemini-3.5-pro", "qwen-max",
                                               "claude-unknown-9", "gpt-5"]:
        on, _ = resolve_llm_price(model, env=ON)
        off, _ = resolve_llm_price(model, env=OFF)
        assert on == off and on is not None, model
        assert on["in"] > 0, f"{model} is booked at $0 under the flag"


def test_haiku_5_5_the_chat_fallback_is_priced_exactly():
    price, exact = resolve_llm_price(CHAT_HAIKU_MODEL)
    assert exact and price["in"] == 0.10 and price["out"] == 0.50


def test_flag_on_a_self_hosted_call_is_booked_priced_and_free(monkeypatch):
    monkeypatch.setenv(BUDGET_EXEMPT_SELF_HOSTED, "true")
    seen: list[str] = []
    monkeypatch.setattr(cost_mod, "audit", lambda log, msg, **kw: seen.append(kw["result"]))
    c = CostTracker()
    usd = c.record_llm(model=_SELF_HOSTED_MODEL, prompt_tokens=4000,
                       completion_tokens=900, category="chat", user="u1")
    snap = c.snapshot()
    assert usd == 0.0 and snap.llm_cost_usd == 0.0
    assert snap.unpriced_calls == 0
    assert snap.llm_calls == 1, "the call still counts toward the daily CALL limit"
    assert seen == ["PRICED"]


def test_flag_off_the_same_call_is_booked_unpriced_as_it_was(monkeypatch):
    monkeypatch.delenv(BUDGET_EXEMPT_SELF_HOSTED, raising=False)
    seen: list[str] = []
    monkeypatch.setattr(cost_mod, "audit", lambda log, msg, **kw: seen.append(kw["result"]))
    c = CostTracker()
    c.record_llm(model=_SELF_HOSTED_MODEL, prompt_tokens=4000, completion_tokens=900,
                 category="chat")
    assert c.snapshot().unpriced_calls == 1
    assert seen == ["UNPRICED"]
