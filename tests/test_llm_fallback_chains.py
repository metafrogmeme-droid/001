"""Two fallback chains, two literal lists, two retired model ids.

`TelegramHandler._llm_chat` and `Analyzer._try_llm_fallback` each carried
their own list of the providers to fall through to when the routed one
fails, and each list named a model the catalogue in `bot/llm/provider.py`
had already left behind: `gemini-2.0-flash`, two generations behind the
Gemini default, and `llama-3.3-70b-versatile`, which the Groq catalogue entry
records as RETIRED (June 2026). `tests/test_model_catalog_2026.py` checks the
ROUTING tables for dead ids; it never looked at the fallbacks, because they
were not a table — they were two lists in two functions.

A fallback exists for the day the routed provider is down. A dead id in it is
a failure nothing observes until that day, and on that day it looks like an
outage of the provider that was supposed to catch the outage.

The chain is one table now (`FALLBACK_CHAINS`), read by both callers through
`fallback_chain(kind, is_admin=...)`, and every id in it must be one the
catalogue still recommends and one `bot/core/cost.py` can price.
"""
from __future__ import annotations

import inspect

import pytest

from bot.core.cost import resolve_llm_price
from bot.llm import provider as prov
from bot.llm.provider import FALLBACK_CHAINS, PROVIDER_CATALOG, LLMProvider, fallback_chain
from tests.source_scan import code_only

KINDS = tuple(FALLBACK_CHAINS)


def test_the_two_chains_are_the_ones_the_callers_read():
    assert set(KINDS) == {"chat", "analysis"}


@pytest.mark.parametrize("is_admin", [False, True])
@pytest.mark.parametrize("kind", KINDS)
def test_every_model_is_one_the_catalogue_still_recommends(kind, is_admin):
    chain = fallback_chain(kind, is_admin=is_admin)
    assert chain, f"{kind}: an empty chain falls through to nothing"
    for provider, key_env, model in chain:
        entry = PROVIDER_CATALOG[provider]
        assert model == entry["default_model"] or model in entry["recommended_models"], (
            f"{kind}: {provider.value} falls back to {model!r}, which the catalogue "
            "neither defaults to nor recommends — a retired id in a fallback is a "
            "failure nothing observes until the day the routed provider is down")
        assert key_env == prov._PROVIDER_KEY_ENV[provider]


@pytest.mark.parametrize("kind", KINDS)
def test_every_model_can_be_priced(kind):
    for _provider, _key_env, model in fallback_chain(kind, is_admin=True):
        price, _exact = resolve_llm_price(model)
        assert price is not None, (
            f"{model} has no price: every call through it books $0.00 and "
            "disarms the daily budget guard")


@pytest.mark.parametrize("kind", KINDS)
def test_the_operators_anthropic_key_is_admin_only(kind):
    """The same rule `resolve_tier_config` enforces on the primary path."""
    assert LLMProvider.ANTHROPIC in [p for p, _, _ in fallback_chain(kind, is_admin=True)]
    assert LLMProvider.ANTHROPIC not in [p for p, _, _ in fallback_chain(kind, is_admin=False)]


def test_the_order_each_caller_used_is_kept():
    """The move is a refactor: same providers, same order, same admin insert
    position as the two literal lists had. Chat gained Grok at the head on
    2026-10-21, when Claude Haiku 5.5 became the chat tier: Grok was the chat
    model before it and answers first when it fails.

    Chat gained Groq and DeepSeek at the tail on 2026-12-07. That week the
    self-hosted endpoint answered 530 and the operator's Anthropic key hit its
    usage limit, and a Groq or DeepSeek key the analysis chain could already
    use could not answer a single chat message."""
    assert [p for p, _, _ in fallback_chain("chat", is_admin=True)] == [
        LLMProvider.GROK, LLMProvider.GEMINI, LLMProvider.ANTHROPIC, LLMProvider.ALIBABA,
        LLMProvider.GROQ, LLMProvider.DEEPSEEK]
    assert [p for p, _, _ in fallback_chain("chat", is_admin=False)] == [
        LLMProvider.GROK, LLMProvider.GEMINI, LLMProvider.ALIBABA,
        LLMProvider.GROQ, LLMProvider.DEEPSEEK]
    assert [p for p, _, _ in fallback_chain("analysis", is_admin=True)] == [
        LLMProvider.ALIBABA, LLMProvider.GEMINI, LLMProvider.GROQ,
        LLMProvider.ANTHROPIC, LLMProvider.DEEPSEEK]


@pytest.mark.parametrize("is_admin", [False, True])
def test_a_key_the_analysis_chain_can_use_can_answer_chat_too(is_admin):
    """One key set for the analysis chain is one key that keeps chat alive.
    Each provider there must be a step of the chat chain for the same reader,
    or the operator who set it learns otherwise on the day it is needed."""
    chat = {p for p, _, _ in fallback_chain("chat", is_admin=is_admin)}
    analysis = {p for p, _, _ in fallback_chain("analysis", is_admin=is_admin)}
    assert analysis <= chat, sorted(p.value for p in analysis - chat)


def test_a_none_model_is_the_catalogue_default_for_that_provider():
    """The point of `None`: the chain follows the catalogue instead of
    carrying a copy of it."""
    resolved = {p: m for p, _, m in fallback_chain("analysis", is_admin=True)}
    assert resolved[LLMProvider.GEMINI] == PROVIDER_CATALOG[LLMProvider.GEMINI]["default_model"]
    assert resolved[LLMProvider.GROQ] == PROVIDER_CATALOG[LLMProvider.GROQ]["default_model"]


def test_an_unknown_chain_falls_through_to_nothing():
    assert fallback_chain("scan", is_admin=True) == []


def test_the_retired_ids_are_gone():
    for _p, _k, model in (fallback_chain("chat", is_admin=True)
                          + fallback_chain("analysis", is_admin=True)):
        assert not model.startswith(("llama-3.3", "llama-3.1", "gemini-2.0", "gemini-2.5")), model


def test_both_callers_read_the_table_and_carry_no_chain_of_their_own():
    """Wiring, pinned: a chain that comes back as a literal list in either
    caller is the drift this file exists to stop."""
    from bot.core.analyzer import Analyzer
    from bot.skills.telegram_handler import TelegramHandler
    for fn, kind in ((Analyzer._try_llm_fallback, "analysis"),
                     (TelegramHandler._llm_chat, "chat")):
        src = code_only(inspect.getsource(fn))
        assert f'fallback_chain("{kind}", is_admin=is_admin)' in src, (
            f"{fn.__qualname__} no longer reads the shared table with its caller's role")
        for literal in ('"GEMINI_API_KEY"', '"ANTHROPIC_API_KEY"', '"GROQ_API_KEY"',
                        "gemini-2.0-flash", "llama-3.3-70b-versatile"):
            assert literal not in src, (
                f"{fn.__qualname__} still carries {literal} — a second copy of the chain")


# ── The chat tier's opt-in Haiku fallback (LLM_CHAT_FALLBACK_HAIKU) ─────────
#
# The chat chain above falls a self-hosted chat primary through to Grok, and
# its Anthropic step is Haiku 4.5 for admins only. With the switch on, a chat
# primary that is not Anthropic falls back FIRST to the same model members
# already chat on by default: Claude Haiku 5.5, at low effort, on the key
# key_health picks. Off, nothing changes.

def _runeclaw_chat():
    return prov.LLMConfig(provider=LLMProvider.RUNECLAW, api_key="",
                          model="pbdes2022/humanoid-traders:v16.9-14b")


def _no_primary():
    return prov.LLMConfig(provider=LLMProvider.OPENAI, api_key="")


@pytest.fixture
def _haiku_env(monkeypatch):
    from bot.llm import key_health
    from tests.fake_secrets import fake_anthropic_key
    key_health.reset()
    prov.BYOK.reset()
    key = fake_anthropic_key()
    monkeypatch.setenv("ANTHROPIC_API_KEY", key)
    monkeypatch.setenv("LLM_CHAT_FALLBACK_HAIKU", "true")
    yield key
    key_health.reset()
    prov.BYOK.reset()


@pytest.mark.parametrize("is_admin", [False, True])
def test_flag_on_chat_falls_back_first_to_haiku_5_5_for_members_and_admins(
        _haiku_env, is_admin):
    cfg = prov.chat_haiku_fallback(_runeclaw_chat(), _no_primary(), is_admin=is_admin)
    assert cfg is not None
    assert cfg.provider == LLMProvider.ANTHROPIC
    assert cfg.model == "claude-haiku-5-5" == prov.CHAT_HAIKU_MODEL
    assert cfg.effort == "low" == prov.CHAT_HAIKU_EFFORT
    assert cfg.api_key == _haiku_env
    assert cfg.base_url == PROVIDER_CATALOG[LLMProvider.ANTHROPIC].get("base_url", "")
    assert cfg.is_configured()


@pytest.mark.parametrize("value", [None, "", "0", "false", "off"])
@pytest.mark.parametrize("is_admin", [False, True])
def test_flag_off_there_is_no_haiku_fallback(_haiku_env, monkeypatch, value, is_admin):
    if value is None:
        monkeypatch.delenv("LLM_CHAT_FALLBACK_HAIKU")
    else:
        monkeypatch.setenv("LLM_CHAT_FALLBACK_HAIKU", value)
    assert prov.chat_haiku_fallback(_runeclaw_chat(), _no_primary(),
                                    is_admin=is_admin) is None


def test_an_anthropic_chat_primary_gets_no_second_anthropic_step(_haiku_env):
    """The fallback is for a primary that is NOT Anthropic. Haiku behind
    Haiku is the same endpoint asked twice."""
    primary = prov.LLMConfig(provider=LLMProvider.ANTHROPIC, api_key=_haiku_env,
                             model=prov.CHAT_HAIKU_MODEL)
    assert prov.chat_haiku_fallback(primary, _no_primary(), is_admin=False) is None
    assert prov.chat_haiku_fallback(primary, _no_primary(), is_admin=True) is None


def test_no_anthropic_key_anywhere_is_no_fallback_not_a_keyless_one(
        _haiku_env, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    assert prov.chat_haiku_fallback(_runeclaw_chat(), _no_primary(), is_admin=False) is None


def test_the_key_comes_through_key_healths_candidate_order(_haiku_env, monkeypatch):
    """A key a real 401 condemned is stepped over for the next candidate,
    exactly as on the default chat route."""
    from bot.llm import key_health
    from tests.fake_secrets import join_secret
    second = join_secret("sk-", "ant-", "api03-", "TESTFAKE", "SECONDKEY", "1" * 12)
    primary = prov.LLMConfig(provider=LLMProvider.ANTHROPIC, api_key=second,
                             model="claude-sonnet-5")
    first = prov.chat_haiku_fallback(_runeclaw_chat(), primary, is_admin=False)
    assert first.api_key == _haiku_env, "ANTHROPIC_API_KEY comes before the primary .env key"
    key_health.mark_invalid(_haiku_env, "401 authentication_error", source="test")
    healed = prov.chat_haiku_fallback(_runeclaw_chat(), primary, is_admin=False)
    assert healed.api_key == second


def test_a_members_fallback_stays_inside_the_member_exception(_haiku_env, monkeypatch):
    """The member's Anthropic door is `anthropic_route_allowed`: chat tier,
    and a model in MEMBER_CHAT_ANTHROPIC_MODELS. Take the model out of the
    set and the member has no fallback, while the admin keeps theirs."""
    assert prov.chat_haiku_fallback(_runeclaw_chat(), _no_primary(),
                                    is_admin=False) is not None
    monkeypatch.setattr(prov, "MEMBER_CHAT_ANTHROPIC_MODELS", frozenset())
    assert prov.chat_haiku_fallback(_runeclaw_chat(), _no_primary(),
                                    is_admin=False) is None
    assert prov.chat_haiku_fallback(_runeclaw_chat(), _no_primary(),
                                    is_admin=True) is not None


# ── the free-chat cap follows the key the fallback spends ─────────────────

_QUOTA_KEYS = ("LLM_TIER_CHAT_PROVIDER", "LLM_PROVIDER", "LLM_API_KEY", "XAI_API_KEY",
               "FREE_CHAT_QUOTA_ENABLED")


def test_a_pinned_chat_tier_with_the_haiku_fallback_still_spends_the_operators_key(
        _haiku_env, monkeypatch):
    """`member_chat_on_operator_key` is what turns the free-chat cap on. A
    chat tier pinned elsewhere used to answer False outright: right while a
    pinned tier never reached the operator's Anthropic key, and wrong once
    the fallback can take a member there."""
    from bot.web import chat_quota
    for k in _QUOTA_KEYS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("LLM_TIER_CHAT_PROVIDER", "runeclaw")
    assert prov.member_chat_on_operator_key() is True
    assert chat_quota.quota_enabled() is True
    # The explicit off still wins.
    monkeypatch.setenv("FREE_CHAT_QUOTA_ENABLED", "off")
    assert chat_quota.quota_enabled() is False


def test_off_a_pinned_chat_tier_is_not_on_the_operators_key_as_before(
        _haiku_env, monkeypatch):
    from bot.web import chat_quota
    for k in _QUOTA_KEYS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("LLM_TIER_CHAT_PROVIDER", "runeclaw")
    monkeypatch.delenv("LLM_CHAT_FALLBACK_HAIKU")
    assert prov.member_chat_on_operator_key() is False
    assert chat_quota.quota_enabled() is False


def test_a_pinned_tier_reaches_the_operators_key_only_where_the_fallback_does(
        _haiku_env, monkeypatch):
    for k in _QUOTA_KEYS:
        monkeypatch.delenv(k, raising=False)
    # Pinned to Anthropic: no fallback is added behind an Anthropic primary,
    # and a pin answered False before this switch existed.
    monkeypatch.setenv("LLM_TIER_CHAT_PROVIDER", "anthropic")
    assert prov.member_chat_on_operator_key() is False
    # No key in key_health's order: no fallback, nothing to protect.
    monkeypatch.setenv("LLM_TIER_CHAT_PROVIDER", "runeclaw")
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    assert prov.member_chat_on_operator_key() is False
    # The member exception withdrawn: members get no Haiku, so no spend.
    monkeypatch.setenv("ANTHROPIC_API_KEY", _haiku_env)
    assert prov.member_chat_on_operator_key() is True
    monkeypatch.setattr(prov, "MEMBER_CHAT_ANTHROPIC_MODELS", frozenset())
    assert prov.member_chat_on_operator_key() is False


def test_the_haiku_fallback_is_the_model_members_chat_on_by_default_and_is_priced():
    """Not a new model for anyone: the route `DEFAULT_TIER_ROUTING` already
    gives a member's chat, at the effort that route uses."""
    route = prov.DEFAULT_TIER_ROUTING[prov.LLMTier.CHAT]
    assert route["provider"] == LLMProvider.ANTHROPIC
    assert route["model"] == prov.CHAT_HAIKU_MODEL
    assert route["effort"] == prov.CHAT_HAIKU_EFFORT
    price, exact = resolve_llm_price(prov.CHAT_HAIKU_MODEL)
    assert price is not None and exact


def test_the_reply_and_the_fold_both_ask_for_the_haiku_fallback():
    """Wiring, pinned: the rolling-note fold answers from the same order as
    the reply, so neither may carry its own idea of the fallback."""
    from bot.skills.telegram_handler import TelegramHandler
    for fn in (TelegramHandler._llm_chat, TelegramHandler._summarize_if_due):
        src = code_only(inspect.getsource(fn))
        assert "chat_haiku_fallback(" in src, fn.__qualname__
        assert "claude-haiku" not in src, (
            f"{fn.__qualname__} names the model itself: a second copy of CHAT_HAIKU_MODEL")
