"""Chat on the self-hosted model: Haiku 5.5 behind it, and no dollar refusal.

Two switches, both off by default, driven here through the real
`TelegramHandler._llm_chat` and `_summarize_if_due`.

`LLM_CHAT_FALLBACK_HAIKU`: a chat primary that is not Anthropic falls back
first to Claude Haiku 5.5 (the model members chat on by default), for members
and admins. Without it a `runeclaw` chat primary falls through to Grok.

`LLM_BUDGET_EXEMPT_SELF_HOSTED`: the day's DOLLAR bounds no longer refuse a
call to `runeclaw` / `ollama`. A paid candidate is still refused by them, so
it is skipped; the daily CALL limit refuses everyone.

`LLM_BUDGET_EXEMPT_ADMIN_CHAT` (the owner's decision of 18 Dec 2026): an
admin's chat is not held to the DOLLAR bounds on any provider, so the paid
Haiku fallback answers an admin on a day whose dollars are spent. A member's
is still skipped, and the CALL limit refuses an admin too.

Off, all three: the candidates, their order and the refusals are what they
were.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

import bot.skills.telegram_handler as th_mod
from bot.core.cost import CostTracker
from bot.llm import endpoint_health as eh
from bot.llm import key_health
from bot.llm.provider import BYOK, CHAT_HAIKU_MODEL, LLMConfig, LLMProvider, fallback_chain
from bot.skills.telegram_handler import TelegramHandler as H
from tests.fake_secrets import fake_anthropic_key, fake_xai_key

SELF_HOSTED_MODEL = "pbdes2022/humanoid-traders:v16.9-14b"
TUNNEL = "https://tunnel-host-do-not-publish.example/v1"
#: $3.00 per million prompt tokens.
PAID_MODEL = "claude-sonnet-4-6"

RUNECLAW = LLMConfig(provider=LLMProvider.RUNECLAW, api_key="", model=SELF_HOSTED_MODEL,
                     base_url=TUNNEL, timeout_seconds=15.0)


def tunnel_down():
    return ConnectionError("tunnel connection refused")


class _Endpoints:
    """Every provider's endpoint at once: what each does, and who was asked."""

    def __init__(self, behaviour: dict):
        self.behaviour = behaviour
        self.asked: list[str] = []
        self.configs: list[LLMConfig] = []

    async def __call__(self, client, cfg, *a, **kw):
        self.asked.append(cfg.provider.value)
        self.configs.append(cfg)
        out = self.behaviour[cfg.provider.value]()
        if isinstance(out, BaseException):
            raise out
        return out


class _Conversations:
    def get_recent_as_llm_messages(self, *a, **kw):
        return []

    def append(self, *a, **kw):
        pass


def _stub(cost: CostTracker):
    return SimpleNamespace(
        engine=SimpleNamespace(cost=cost, analyzer=None),
        conversations=_Conversations(),
        _build_chat_system_prompt=lambda uid, user_name="", surface="telegram": "system prompt",
        _PUBLIC_CHAT_SYSTEM_PROMPT=H._PUBLIC_CHAT_SYSTEM_PROMPT,
        _is_admin=lambda update: False,
        _note_chat_llm_failure=lambda reason="": None,
    )


def _spend(cost: CostTracker, usd: float, category: str, **kw) -> None:
    cost.record_llm(model=PAID_MODEL, prompt_tokens=int(round(usd / 3.0 * 1_000_000)),
                    completion_tokens=0, category=category, **kw)


@pytest.fixture
def chat(monkeypatch):
    """`_llm_chat` with the chat tier on the self-hosted model. The operator's
    Anthropic key and an xAI key are set, so Haiku and Grok are both real
    candidates wherever the code offers them."""
    BYOK.reset()
    key_health.reset()
    eh.LLM_HEALTH._reset()
    tier = {"cfg": RUNECLAW}
    monkeypatch.setattr(th_mod, "resolve_tier_config", lambda *a, **kw: tier["cfg"])
    for kind in ("chat", "analysis"):
        for _p, key_env, _m in fallback_chain(kind, is_admin=True):
            monkeypatch.delenv(key_env, raising=False)
    for flag in ("LLM_CHAT_FALLBACK_HAIKU", "LLM_BUDGET_EXEMPT_SELF_HOSTED",
                 "LLM_BUDGET_EXEMPT_ADMIN_CHAT", "LLM_CHAT_LIVE_CONTEXT",
                 "LLM_SUMMARY_HOOKS"):
        monkeypatch.delenv(flag, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", fake_anthropic_key())
    monkeypatch.setenv("XAI_API_KEY", fake_xai_key())
    llm = replace(th_mod.CONFIG.llm, provider="runeclaw", api_key="",
                  model=SELF_HOSTED_MODEL, base_url=TUNNEL, chat_deadline_seconds=60.0,
                  daily_call_limit=500, daily_budget_usd=1.0, chat_budget_share=0.5,
                  chat_budget_usd=None, thesis_budget_usd=None,
                  public_chat_budget_share=0.2, user_chat_budget_share=0.25)
    monkeypatch.setattr(th_mod, "CONFIG", replace(th_mod.CONFIG, llm=llm))
    monkeypatch.setattr(th_mod, "create_llm_client", lambda cfg: object())
    monkeypatch.setattr(th_mod, "resolve_profile_note", lambda note, uid: "")
    audits: list[tuple[str, dict]] = []
    monkeypatch.setattr(th_mod, "audit", lambda log, msg, **kw: audits.append((msg, kw)))

    def _drive(behaviour: dict, cost: CostTracker = None, **kw):
        endpoints = _Endpoints(behaviour)
        monkeypatch.setattr(th_mod, "llm_complete", endpoints)
        monkeypatch.setattr(th_mod, "llm_complete_with_tools", endpoints)
        kw.setdefault("user_id", "u1")
        # A question the canned FAQ does not answer, so the chain is asked.
        out = asyncio.run(H._llm_chat(_stub(cost if cost is not None else CostTracker()),
                                      "hello there, a question", **kw))
        _drive.configs = endpoints.configs
        return out, endpoints.asked

    _drive.tier = tier
    _drive.audits = audits
    yield _drive
    BYOK.reset()
    key_health.reset()
    eh.LLM_HEALTH._reset()


def _on(monkeypatch, *flags):
    for flag in flags:
        monkeypatch.setenv(flag, "true")


EVERYONE_DOWN = {"runeclaw": tunnel_down, "anthropic": tunnel_down, "grok": tunnel_down}


# ── LLM_CHAT_FALLBACK_HAIKU ─────────────────────────────────────────────────

class TestHaikuIsTheFirstFallback:
    def test_a_members_chat_falls_back_to_haiku_5_5_when_the_self_hosted_model_is_down(
            self, chat, monkeypatch):
        _on(monkeypatch, "LLM_CHAT_FALLBACK_HAIKU")
        reply, asked = chat({"runeclaw": tunnel_down,
                             "anthropic": lambda: "Haiku answers.",
                             "grok": lambda: "Grok answers."})
        assert reply == "Haiku answers."
        assert asked == ["runeclaw", "anthropic"], "Haiku comes before Grok"
        haiku = chat.configs[1]
        assert haiku.model == CHAT_HAIKU_MODEL == "claude-haiku-5-5"
        assert haiku.effort == "low"
        assert haiku.api_key == fake_anthropic_key()

    def test_off_a_members_chat_falls_through_to_grok_as_it_did(self, chat):
        reply, asked = chat({"runeclaw": tunnel_down,
                             "anthropic": lambda: "Haiku answers.",
                             "grok": lambda: "Grok answers."})
        assert reply == "Grok answers."
        assert asked == ["runeclaw", "grok"]

    def test_the_whole_order_for_a_member_on_and_off(self, chat, monkeypatch):
        _, off = chat(EVERYONE_DOWN)
        assert off == ["runeclaw", "grok"], "off: a member is never handed Anthropic here"
        eh.LLM_HEALTH._reset()
        _on(monkeypatch, "LLM_CHAT_FALLBACK_HAIKU")
        _, on = chat(EVERYONE_DOWN)
        assert on == ["runeclaw", "anthropic", "grok"]

    def test_an_admin_gets_haiku_5_5_first_and_no_second_anthropic_step(
            self, chat, monkeypatch):
        """The chain's own Anthropic step is Haiku 4.5, admin-only. With the
        switch on the admin has one Anthropic candidate, and it is 5.5."""
        _, off = chat(EVERYONE_DOWN, is_admin=True)
        assert off == ["runeclaw", "grok", "anthropic"]
        assert chat.configs[2].model == "claude-haiku-4-5-20251001"
        eh.LLM_HEALTH._reset()
        _on(monkeypatch, "LLM_CHAT_FALLBACK_HAIKU")
        _, on = chat(EVERYONE_DOWN, is_admin=True)
        assert on == ["runeclaw", "anthropic", "grok"]
        assert chat.configs[1].model == CHAT_HAIKU_MODEL

    def test_haiku_is_not_asked_while_the_self_hosted_model_answers(self, chat, monkeypatch):
        _on(monkeypatch, "LLM_CHAT_FALLBACK_HAIKU")
        reply, asked = chat({"runeclaw": lambda: "The self-hosted model answers.",
                             "anthropic": lambda: "Haiku answers."})
        assert reply == "The self-hosted model answers."
        assert asked == ["runeclaw"]

    def test_a_paused_self_hosted_endpoint_is_skipped_without_a_call(self, chat, monkeypatch):
        """The breaker still decides. Two network failures pause the endpoint;
        the next turn goes straight to Haiku."""
        _on(monkeypatch, "LLM_CHAT_FALLBACK_HAIKU")
        live = {"runeclaw": tunnel_down, "anthropic": lambda: "Haiku answers."}
        for _ in range(2):
            _, asked = chat(live)
            assert asked == ["runeclaw", "anthropic"]
        assert not eh.LLM_HEALTH.gate_for(RUNECLAW).allowed, "the premise: it is paused"
        reply, asked = chat(live)
        assert reply == "Haiku answers."
        assert asked == ["anthropic"]

    def test_no_anthropic_key_leaves_the_order_as_it_was(self, chat, monkeypatch):
        _on(monkeypatch, "LLM_CHAT_FALLBACK_HAIKU")
        monkeypatch.delenv("ANTHROPIC_API_KEY")
        _, asked = chat(EVERYONE_DOWN)
        assert asked == ["runeclaw", "grok"]

    def test_an_anthropic_chat_tier_is_not_followed_by_itself(self, chat, monkeypatch):
        _on(monkeypatch, "LLM_CHAT_FALLBACK_HAIKU")
        chat.tier["cfg"] = LLMConfig(provider=LLMProvider.ANTHROPIC,
                                     api_key=fake_anthropic_key(), model=CHAT_HAIKU_MODEL)
        _, asked = chat(EVERYONE_DOWN)
        assert asked == ["anthropic", "grok", "runeclaw"]


# ── LLM_BUDGET_EXEMPT_SELF_HOSTED ───────────────────────────────────────────

def _dollars_spent() -> CostTracker:
    """The whole day's dollar budget, spent by trade analysis (the 17 Dec
    shape: $1.01 of thesis on a $1.00 budget, chat has spent nothing)."""
    cost = CostTracker()
    _spend(cost, 1.01, "thesis")
    return cost


class TestTheDollarBudgetDoesNotRefuseTheSelfHostedModel:
    def test_budget_reached_and_the_self_hosted_chat_still_answers(self, chat, monkeypatch):
        _on(monkeypatch, "LLM_BUDGET_EXEMPT_SELF_HOSTED")
        cost = _dollars_spent()
        before = cost.snapshot()
        reply, asked = chat({"runeclaw": lambda: "Still here."}, cost)
        assert reply == "Still here."
        assert asked == ["runeclaw"]
        after = cost.snapshot()
        assert after.llm_calls == before.llm_calls + 1, "it counts toward the CALL limit"
        assert after.llm_cost_usd == before.llm_cost_usd, "and costs nothing"
        assert after.unpriced_calls == 0, "priced at $0, not UNPRICED"

    def test_off_the_same_turn_is_refused_before_anyone_is_asked(self, chat):
        reply, asked = chat({"runeclaw": lambda: "Still here."}, _dollars_spent())
        assert asked == []
        assert "used up today's AI budget" in reply

    def test_budget_reached_and_the_paid_fallbacks_are_skipped(self, chat, monkeypatch):
        """The self-hosted model is down and every other candidate costs
        dollars the day no longer has: Haiku and Grok are not asked."""
        _on(monkeypatch, "LLM_BUDGET_EXEMPT_SELF_HOSTED", "LLM_CHAT_FALLBACK_HAIKU")
        cost = _dollars_spent()
        before = cost.snapshot()
        reply, asked = chat({"runeclaw": tunnel_down,
                             "anthropic": lambda: "Haiku answers.",
                             "grok": lambda: "Grok answers."}, cost)
        assert asked == ["runeclaw"]
        assert "Haiku answers." not in reply and "Grok answers." not in reply
        assert "temporarily unavailable" in reply
        assert cost.snapshot().llm_cost_usd == before.llm_cost_usd
        skipped = [(m, kw) for m, kw in chat.audits if kw.get("result") == "PAID_SKIPPED"]
        assert len(skipped) == 1, chat.audits
        assert skipped[0][1]["data"] == {"skipped": 2, "bound": "daily dollar budget"}

    def test_under_budget_the_paid_fallback_is_asked_as_always(self, chat, monkeypatch):
        """The other arm: the skip is the budget's doing, not the switch's."""
        _on(monkeypatch, "LLM_BUDGET_EXEMPT_SELF_HOSTED", "LLM_CHAT_FALLBACK_HAIKU")
        reply, asked = chat({"runeclaw": tunnel_down,
                             "anthropic": lambda: "Haiku answers."}, CostTracker())
        assert reply == "Haiku answers."
        assert asked == ["runeclaw", "anthropic"]

    def test_a_paid_chat_tier_is_refused_exactly_as_before(self, chat, monkeypatch):
        """The switch exempts a provider, not a day. With no self-hosted
        candidate the refusal is the old one, word for word."""
        chat.tier["cfg"] = LLMConfig(provider=LLMProvider.ANTHROPIC,
                                     api_key=fake_anthropic_key(), model=CHAT_HAIKU_MODEL)
        monkeypatch.setattr(th_mod, "CONFIG", replace(th_mod.CONFIG, llm=replace(
            th_mod.CONFIG.llm, provider="anthropic", api_key=fake_anthropic_key(),
            model=CHAT_HAIKU_MODEL, base_url="")))
        behaviour = {"anthropic": lambda: "Haiku answers.", "grok": lambda: "Grok answers."}
        off_reply, off_asked = chat(behaviour, _dollars_spent())
        off_audits = list(chat.audits)
        chat.audits.clear()
        _on(monkeypatch, "LLM_BUDGET_EXEMPT_SELF_HOSTED")
        on_reply, on_asked = chat(behaviour, _dollars_spent())
        assert off_asked == on_asked == []
        assert on_reply == off_reply
        assert chat.audits == off_audits

    def test_the_daily_call_limit_still_refuses_the_self_hosted_model(self, chat, monkeypatch):
        _on(monkeypatch, "LLM_BUDGET_EXEMPT_SELF_HOSTED")
        monkeypatch.setattr(th_mod, "CONFIG", replace(th_mod.CONFIG, llm=replace(
            th_mod.CONFIG.llm, daily_call_limit=3)))
        cost = CostTracker()
        for _ in range(3):
            cost.record_llm(model=PAID_MODEL, prompt_tokens=0, completion_tokens=0,
                            category="chat")
        reply, asked = chat({"runeclaw": lambda: "Still here."}, cost)
        assert asked == []
        assert any("daily call limit" in m for m, _ in chat.audits)
        assert "budget" in reply.lower()

    def test_a_members_own_dollar_share_does_not_refuse_it_either(self, chat, monkeypatch):
        """u1 has spent their slice of chat ($0.20 of a $0.125 share)."""
        cost = CostTracker()
        _spend(cost, 0.20, "chat", user="u1")
        refused, asked = chat({"runeclaw": lambda: "Still here."}, cost)
        assert asked == [] and "your share" in refused
        _on(monkeypatch, "LLM_BUDGET_EXEMPT_SELF_HOSTED")
        reply, asked = chat({"runeclaw": lambda: "Still here."}, cost)
        assert reply == "Still here." and asked == ["runeclaw"]

    def test_nor_does_the_public_previews_dollar_share(self, chat, monkeypatch):
        cost = CostTracker()
        _spend(cost, 0.12, "chat", public=True)
        refused, asked = chat({"runeclaw": lambda: "Still here."}, cost,
                              user_id="", public=True)
        assert asked == [] and "public preview" in refused
        _on(monkeypatch, "LLM_BUDGET_EXEMPT_SELF_HOSTED")
        reply, asked = chat({"runeclaw": lambda: "Still here."}, cost,
                            user_id="", public=True)
        assert reply == "Still here." and asked == ["runeclaw"]

    def test_a_paused_self_hosted_model_on_a_spent_day_asks_nobody_and_blames_no_one(
            self, chat, monkeypatch):
        """Nobody can be asked: the free model is paused and the paid ones are
        over budget. The reply must not say every model failed (the paid ones
        were not tried) nor that the budget is why (the free model is)."""
        _on(monkeypatch, "LLM_BUDGET_EXEMPT_SELF_HOSTED", "LLM_CHAT_FALLBACK_HAIKU")
        for _ in range(2):
            gate = eh.LLM_HEALTH.gate_for(RUNECLAW)
            gate.failed(tunnel_down())
            gate.release()
        assert not eh.LLM_HEALTH.gate_for(RUNECLAW).allowed
        reply, asked = chat({"runeclaw": lambda: "Still here.",
                             "anthropic": lambda: "Haiku answers."}, _dollars_spent())
        assert asked == []
        assert "temporarily unavailable" in reply
        assert "failed recently" not in reply and "budget" not in reply.lower()


# ── LLM_BUDGET_EXEMPT_ADMIN_CHAT ────────────────────────────────────────────

HAIKU_BEHIND_A_DEAD_TUNNEL = {"runeclaw": tunnel_down,
                              "anthropic": lambda: "Haiku answers.",
                              "grok": lambda: "Grok answers."}


class TestAnAdminsChatIsNotRefusedOnDollars:
    def test_budget_reached_and_an_admin_still_answers_on_the_paid_haiku_fallback(
            self, chat, monkeypatch):
        """The day's spend is at the budget, the self-hosted model is down,
        and the admin's turn is answered by Haiku 5.5, a paid model."""
        _on(monkeypatch, "LLM_BUDGET_EXEMPT_ADMIN_CHAT", "LLM_BUDGET_EXEMPT_SELF_HOSTED",
            "LLM_CHAT_FALLBACK_HAIKU")
        cost = _dollars_spent()
        before = cost.snapshot()
        assert before.llm_cost_usd >= th_mod.CONFIG.llm.daily_budget_usd, "the premise"
        reply, asked = chat(HAIKU_BEHIND_A_DEAD_TUNNEL, cost, is_admin=True)
        assert reply == "Haiku answers."
        assert asked == ["runeclaw", "anthropic"]
        assert chat.configs[1].model == CHAT_HAIKU_MODEL
        after = cost.snapshot()
        assert after.llm_calls == before.llm_calls + 1, "it counts toward the CALL limit"
        assert after.llm_cost_usd > before.llm_cost_usd, "and its dollars are booked"
        assert after.unpriced_calls == 0
        assert not [kw for _m, kw in chat.audits if kw.get("result") == "PAID_SKIPPED"]

    def test_a_member_on_the_same_day_is_still_gated_on_the_paid_fallback(
            self, chat, monkeypatch):
        """The same three switches, the same ledger, a member: the free model
        is asked and the paid ones are not."""
        _on(monkeypatch, "LLM_BUDGET_EXEMPT_ADMIN_CHAT", "LLM_BUDGET_EXEMPT_SELF_HOSTED",
            "LLM_CHAT_FALLBACK_HAIKU")
        cost = _dollars_spent()
        before = cost.snapshot()
        reply, asked = chat(HAIKU_BEHIND_A_DEAD_TUNNEL, cost)
        assert asked == ["runeclaw"]
        assert "Haiku answers." not in reply and "Grok answers." not in reply
        assert cost.snapshot().llm_cost_usd == before.llm_cost_usd
        skipped = [kw for _m, kw in chat.audits if kw.get("result") == "PAID_SKIPPED"]
        assert len(skipped) == 1 and skipped[0]["data"]["skipped"] == 2

    def test_alone_the_switch_answers_an_admin_and_refuses_a_member(self, chat, monkeypatch):
        """Without the self-hosted exemption a member's every candidate is
        held, so the member is refused before anyone is asked. The admin is
        not, on any provider."""
        _on(monkeypatch, "LLM_BUDGET_EXEMPT_ADMIN_CHAT", "LLM_CHAT_FALLBACK_HAIKU")
        reply, asked = chat(HAIKU_BEHIND_A_DEAD_TUNNEL, _dollars_spent(), is_admin=True)
        assert reply == "Haiku answers." and asked == ["runeclaw", "anthropic"]
        eh.LLM_HEALTH._reset()
        refused, asked = chat(HAIKU_BEHIND_A_DEAD_TUNNEL, _dollars_spent())
        assert asked == [] and "used up today's AI budget" in refused

    def test_off_an_admin_is_refused_exactly_as_before(self, chat, monkeypatch):
        """Every other switch on, this one off: the paid fallback is skipped
        for an admin as it is for a member."""
        _on(monkeypatch, "LLM_BUDGET_EXEMPT_SELF_HOSTED", "LLM_CHAT_FALLBACK_HAIKU")
        cost = _dollars_spent()
        before = cost.snapshot()
        reply, asked = chat(HAIKU_BEHIND_A_DEAD_TUNNEL, cost, is_admin=True)
        assert asked == ["runeclaw"]
        assert "Haiku answers." not in reply
        assert cost.snapshot().llm_cost_usd == before.llm_cost_usd

    def test_off_and_alone_an_admins_turn_is_refused_before_anyone_is_asked(self, chat):
        reply, asked = chat(HAIKU_BEHIND_A_DEAD_TUNNEL, _dollars_spent(), is_admin=True)
        assert asked == []
        assert "used up today's AI budget" in reply

    def test_chats_own_share_does_not_refuse_an_admin_either(self, chat, monkeypatch):
        """Chat has spent its share ($0.60 of $0.50) and the day has dollars
        left: the bound an admin would reach first on most days."""
        cost = CostTracker()
        _spend(cost, 0.60, "chat")
        _on(monkeypatch, "LLM_CHAT_FALLBACK_HAIKU")
        refused, asked = chat(HAIKU_BEHIND_A_DEAD_TUNNEL, cost, is_admin=True)
        assert asked == [] and "its share" in refused
        _on(monkeypatch, "LLM_BUDGET_EXEMPT_ADMIN_CHAT")
        reply, asked = chat(HAIKU_BEHIND_A_DEAD_TUNNEL, cost, is_admin=True)
        assert reply == "Haiku answers." and asked == ["runeclaw", "anthropic"]

    def test_the_daily_call_limit_still_refuses_an_admin(self, chat, monkeypatch):
        _on(monkeypatch, "LLM_BUDGET_EXEMPT_ADMIN_CHAT", "LLM_CHAT_FALLBACK_HAIKU")
        monkeypatch.setattr(th_mod, "CONFIG", replace(th_mod.CONFIG, llm=replace(
            th_mod.CONFIG.llm, daily_call_limit=3)))
        cost = CostTracker()
        for _ in range(3):
            cost.record_llm(model=PAID_MODEL, prompt_tokens=0, completion_tokens=0,
                            category="chat")
        _reply, asked = chat(HAIKU_BEHIND_A_DEAD_TUNNEL, cost, is_admin=True)
        assert asked == []
        assert any("daily call limit" in m for m, _ in chat.audits)

    def test_a_turn_nobody_is_named_on_is_not_an_admins(self, chat, monkeypatch):
        """A turn with no user id and no admin reads the scope an admin's
        does (`SCOPE_CHAT`). The scope is not the exemption: it is refused."""
        _on(monkeypatch, "LLM_BUDGET_EXEMPT_ADMIN_CHAT", "LLM_CHAT_FALLBACK_HAIKU")
        refused, asked = chat(HAIKU_BEHIND_A_DEAD_TUNNEL, _dollars_spent(), user_id="")
        assert asked == [] and "used up today's AI budget" in refused
        eh.LLM_HEALTH._reset()
        reply, asked = chat(HAIKU_BEHIND_A_DEAD_TUNNEL, _dollars_spent(), user_id="",
                            is_admin=True)
        assert reply == "Haiku answers." and asked == ["runeclaw", "anthropic"]

    def test_an_anonymous_turn_is_never_an_admins(self, chat, monkeypatch):
        """`public` decides the scope. A turn that is anonymous is held to the
        preview's share whatever else the caller passed."""
        _on(monkeypatch, "LLM_BUDGET_EXEMPT_ADMIN_CHAT", "LLM_CHAT_FALLBACK_HAIKU")
        cost = CostTracker()
        _spend(cost, 0.12, "chat", public=True)
        refused, asked = chat(HAIKU_BEHIND_A_DEAD_TUNNEL, cost, user_id="",
                              public=True, is_admin=True)
        assert asked == [] and "public preview" in refused


# ── The rolling-note fold answers from the same order ───────────────────────

class _Store:
    def __init__(self):
        self.pending = [{"role": "user", "content": "I trade small.", "at": "2026-12-17"},
                        {"role": "assistant", "content": "Noted.", "at": "2026-12-17"}]
        self.summary = ""
        self.pushed_back = 0

    def take_pending_summary(self, user_id):
        out, self.pending = self.pending, []
        return out

    def push_back_pending(self, user_id, pending):
        self.pushed_back += 1
        self.pending = list(pending)

    def get_context(self, user_id):
        return SimpleNamespace(summary=self.summary)

    def set_summary(self, user_id, note):
        self.summary = note


@pytest.fixture
def fold(chat, monkeypatch):
    def _fold(behaviour: dict, cost: CostTracker = None, is_admin: bool = False):
        endpoints = _Endpoints(behaviour)
        monkeypatch.setattr(th_mod, "llm_complete", endpoints)
        store = _Store()
        stub = SimpleNamespace(conversations=store,
                               _SUMMARY_SYSTEM_PROMPT=H._SUMMARY_SYSTEM_PROMPT,
                               engine=SimpleNamespace(
                                   cost=cost if cost is not None else CostTracker()))
        wrote = asyncio.run(H._summarize_if_due(stub, "u1", is_admin=is_admin))
        _fold.configs = endpoints.configs
        return wrote, endpoints.asked, store

    return _fold


class TestTheFoldUsesTheSameOrder:
    def test_off_the_fold_asks_the_chat_tier_alone(self, fold):
        wrote, asked, store = fold({"runeclaw": tunnel_down,
                                    "anthropic": lambda: "The user trades small."})
        assert wrote is False and asked == ["runeclaw"]
        assert len(store.pending) == 2, "the turns wait on the queue"

    def test_on_the_fold_falls_back_to_haiku_5_5(self, fold, monkeypatch):
        _on(monkeypatch, "LLM_CHAT_FALLBACK_HAIKU")
        wrote, asked, store = fold({"runeclaw": tunnel_down,
                                    "anthropic": lambda: "The user trades small."})
        assert wrote is True and asked == ["runeclaw", "anthropic"]
        assert fold.configs[1].model == CHAT_HAIKU_MODEL and fold.configs[1].effort == "low"
        assert store.summary == "The user trades small."

    def test_on_a_paused_tier_is_skipped_and_haiku_folds(self, fold, monkeypatch):
        _on(monkeypatch, "LLM_CHAT_FALLBACK_HAIKU")
        for _ in range(2):
            gate = eh.LLM_HEALTH.gate_for(RUNECLAW)
            gate.failed(tunnel_down())
            gate.release()
        wrote, asked, _store = fold({"runeclaw": lambda: "never asked",
                                     "anthropic": lambda: "The user trades small."})
        assert wrote is True and asked == ["anthropic"]

    def test_the_fold_is_booked_to_the_model_that_wrote_it(self, fold, monkeypatch):
        _on(monkeypatch, "LLM_CHAT_FALLBACK_HAIKU")
        cost = CostTracker()
        fold({"runeclaw": tunnel_down, "anthropic": lambda: "The user trades small."}, cost)
        snap = cost.snapshot()
        assert snap.llm_calls == 1 and snap.llm_cost_usd > 0, "Haiku's dollars, booked"
        assert snap.unpriced_calls == 0

    def test_off_a_spent_day_defers_the_fold(self, fold):
        wrote, asked, store = fold({"runeclaw": lambda: "The user trades small."},
                                   _dollars_spent())
        assert wrote is False and asked == []
        assert len(store.pending) == 2

    def test_on_a_spent_day_the_self_hosted_model_still_folds(self, fold, monkeypatch):
        _on(monkeypatch, "LLM_BUDGET_EXEMPT_SELF_HOSTED")
        wrote, asked, store = fold({"runeclaw": lambda: "The user trades small."},
                                   _dollars_spent())
        assert wrote is True and asked == ["runeclaw"]
        assert store.summary == "The user trades small."

    def test_on_a_spent_day_the_paid_fallback_does_not_fold(self, fold, monkeypatch):
        _on(monkeypatch, "LLM_BUDGET_EXEMPT_SELF_HOSTED", "LLM_CHAT_FALLBACK_HAIKU")
        wrote, asked, store = fold({"runeclaw": tunnel_down,
                                    "anthropic": lambda: "The user trades small."},
                                   _dollars_spent())
        assert wrote is False and asked == ["runeclaw"]
        assert len(store.pending) == 2 and store.pushed_back == 1

    def test_on_a_spent_day_an_admins_fold_is_written_by_the_paid_fallback(
            self, fold, monkeypatch):
        """`LLM_BUDGET_EXEMPT_ADMIN_CHAT`: the fold reads the reply's bound,
        so an admin's note is folded where an admin's reply is answered."""
        _on(monkeypatch, "LLM_BUDGET_EXEMPT_ADMIN_CHAT", "LLM_BUDGET_EXEMPT_SELF_HOSTED",
            "LLM_CHAT_FALLBACK_HAIKU")
        cost = _dollars_spent()
        before = cost.snapshot()
        wrote, asked, store = fold({"runeclaw": tunnel_down,
                                    "anthropic": lambda: "The user trades small."},
                                   cost, is_admin=True)
        assert wrote is True and asked == ["runeclaw", "anthropic"]
        assert store.summary == "The user trades small."
        assert cost.snapshot().llm_cost_usd > before.llm_cost_usd, "booked"

    def test_on_a_spent_day_a_members_fold_is_still_not(self, fold, monkeypatch):
        _on(monkeypatch, "LLM_BUDGET_EXEMPT_ADMIN_CHAT", "LLM_BUDGET_EXEMPT_SELF_HOSTED",
            "LLM_CHAT_FALLBACK_HAIKU")
        wrote, asked, store = fold({"runeclaw": tunnel_down,
                                    "anthropic": lambda: "The user trades small."},
                                   _dollars_spent(), is_admin=False)
        assert wrote is False and asked == ["runeclaw"]
        assert len(store.pending) == 2

    def test_off_a_spent_day_defers_an_admins_fold_too(self, fold, monkeypatch):
        _on(monkeypatch, "LLM_BUDGET_EXEMPT_SELF_HOSTED", "LLM_CHAT_FALLBACK_HAIKU")
        wrote, asked, store = fold({"runeclaw": tunnel_down,
                                    "anthropic": lambda: "The user trades small."},
                                   _dollars_spent(), is_admin=True)
        assert wrote is False and asked == ["runeclaw"]
        assert len(store.pending) == 2
