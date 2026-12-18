"""Trade analysis on the self-hosted model is not moved onto rules by dollars.

17 Dec 2026, production: paid analysis spent the day's dollar budget by
03:01Z and every later thesis ran on the rule engine (`RULE_ENGINE_BUDGET`),
although the tiers pointed at the self-hosted `runeclaw` model, which costs
nothing per call. The dollar guard in `_llm_thesis` ran before the provider
was chosen.

With `LLM_BUDGET_EXEMPT_SELF_HOSTED` on, the guard waits until the provider
is known and asks `budget_bound_for` (bot/core/cost.py, the reading chat
uses). A self-hosted primary is called. A paid primary still falls to rules,
and when the self-hosted primary fails, the paid steps of the fallback chain
are not asked and the card says why. The CALL limit is untouched. Off, the
guard is where it was.
"""

from __future__ import annotations

import ast
import asyncio
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

import bot.core.analyzer as am
from bot.compat import UTC
from bot.config import CONFIG
from bot.core.analyzer import Analyzer
from bot.core.cost import THESIS_DOLLAR_BOUND, CostTracker
from bot.llm import endpoint_health as eh
from bot.llm import failure_cause as fc
from bot.llm.provider import LLMConfig, LLMProvider, fallback_chain
from bot.utils.models import MarketSignal

ROOT = Path(__file__).resolve().parents[1]
TUNNEL = "https://tunnel-host-do-not-publish.example/v1"
#: $3.00 per million prompt tokens.
PAID_MODEL = "claude-sonnet-4-6"
ANSWER = '{"direction": "LONG", "confidence": 0.7, "reasoning": "x Against: y"}'

RUNECLAW = LLMConfig(provider=LLMProvider.RUNECLAW, api_key="",
                     model="pbdes2022/humanoid-traders:v16.9-14b", base_url=TUNNEL)
GEMINI = LLMConfig(provider=LLMProvider.GEMINI, api_key="gemini-test-key",
                   model="gemini-3.5-flash")


def tunnel_down():
    return ConnectionError("tunnel connection refused")


class _OpenAIShaped:
    def __init__(self, behaviour):
        self.calls = 0

        async def create(**_kw):
            self.calls += 1
            out = behaviour()
            if isinstance(out, BaseException):
                raise out
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=out))],
                usage=SimpleNamespace(prompt_tokens=400, completion_tokens=90))

        self.chat = SimpleNamespace(completions=SimpleNamespace(create=create))


def _signal() -> MarketSignal:
    return MarketSignal(symbol="BTC/USDT", price=100.0, change_pct_24h=1.0,
                        volume_usd_24h=1e8, timestamp=datetime.now(UTC))


def _spent(usd: float = 1.01) -> CostTracker:
    cost = CostTracker()
    cost.record_llm(model=PAID_MODEL, prompt_tokens=int(round(usd / 3.0 * 1_000_000)),
                    completion_tokens=0, category="thesis")
    return cost


@pytest.fixture
def analysis(monkeypatch):
    """A real analyzer routed straight to its primary endpoint, on a $1.00
    day, with one paid fallback keyed (Groq)."""
    eh.LLM_HEALTH._reset()
    prev = CONFIG.analyzer.llm_decides
    object.__setattr__(CONFIG.analyzer, "llm_decides", True)
    for kind in ("chat", "analysis"):
        for _p, key_env, _m in fallback_chain(kind, is_admin=True):
            monkeypatch.delenv(key_env, raising=False)
    monkeypatch.delenv("LLM_BUDGET_EXEMPT_SELF_HOSTED", raising=False)
    monkeypatch.setenv("GROQ_API_KEY", "groq-test-key")
    monkeypatch.setattr(am, "CONFIG", replace(am.CONFIG, llm=replace(
        am.CONFIG.llm, daily_call_limit=500, daily_budget_usd=1.0,
        thesis_budget_usd=None)))
    audits: list[str] = []
    monkeypatch.setattr(am, "audit", lambda log, msg, **kw: audits.append(kw.get("result", "")))
    built: list[str] = []
    resolved: list[str] = []

    def _go(cfg: LLMConfig, primary, cost: CostTracker, fallback=tunnel_down):
        a = Analyzer()
        client = _OpenAIShaped(primary)
        a._llm = client
        a._scan_client = a._thesis_client = None
        a._admin_scan_client = a._admin_thesis_client = None
        a._cost = cost
        # The endpoint's own model, as a tier client would call it.
        a.SCAN_MODEL = a.THESIS_MODEL = cfg.model

        def _resolve():
            resolved.append("primary")
            return cfg

        def _user(uid):
            resolved.append("user")
            return (None, None)

        monkeypatch.setattr(a, "_resolve_llm_config", _resolve)
        monkeypatch.setattr(a, "_on_this_loop", lambda client, cfg: client)
        monkeypatch.setattr(a, "_maybe_user_client", _user)
        monkeypatch.setattr(a, "_maybe_tier_client", lambda tier, full: (None, None, None))
        monkeypatch.setattr(am.AdaptiveFrequency, "should_use_llm",
                            staticmethod(lambda sig, ind: True))
        monkeypatch.setattr(am.TieredPipeline, "effective_tier",
                            staticmethod(lambda ind, sig: 2))

        def _client(fb_cfg):
            built.append(fb_cfg.provider.value)
            return _OpenAIShaped(fallback)

        monkeypatch.setattr(am, "create_llm_client", _client)
        _go.analyzer = a
        why: dict = {}
        out = asyncio.run(a._llm_thesis(_signal(), {}, why=why))
        return out, client.calls, why

    _go.audits = audits
    _go.built = built
    _go.resolved = resolved
    yield _go
    object.__setattr__(CONFIG.analyzer, "llm_decides", prev)
    eh.LLM_HEALTH._reset()


def _source(out, why) -> str:
    return (out or {}).get("source") or why.get("source") or ""


def test_off_a_spent_day_moves_the_self_hosted_model_onto_rules_as_before(analysis):
    out, calls, why = analysis(RUNECLAW, lambda: ANSWER, _spent())
    assert calls == 0
    assert _source(out, why) == "RULE_ENGINE_BUDGET"
    assert "LLM_BUDGET_USD" in analysis.audits


def test_off_a_spent_day_is_refused_before_any_provider_is_chosen(analysis, monkeypatch):
    # Off, the guard answers where it always did: before the prompt is built,
    # a tier is routed or a per-user client is made. On, the provider has to
    # be known first, because it decides whether dollars bind.
    analysis(RUNECLAW, lambda: ANSWER, _spent())
    assert analysis.resolved == []
    monkeypatch.setenv("LLM_BUDGET_EXEMPT_SELF_HOSTED", "true")
    analysis(RUNECLAW, lambda: ANSWER, _spent())
    assert analysis.resolved == ["primary", "user"]


def test_on_a_spent_day_the_self_hosted_model_is_still_asked(analysis, monkeypatch):
    monkeypatch.setenv("LLM_BUDGET_EXEMPT_SELF_HOSTED", "true")
    cost = _spent()
    before = cost.snapshot()
    out, calls, why = analysis(RUNECLAW, lambda: ANSWER, cost)
    assert calls == 1
    assert _source(out, why) not in ("RULE_ENGINE_BUDGET", "RULE_ENGINE_FALLBACK")
    assert "LLM_BUDGET_USD" not in analysis.audits
    after = cost.snapshot()
    assert after.llm_cost_usd == before.llm_cost_usd, "a $0 call"
    assert after.llm_calls == before.llm_calls + 1
    assert after.unpriced_calls == 0, "priced at $0, not UNPRICED"
    assert analysis.analyzer._llm_calls_today == 1, "it counts toward the CALL limit"


def test_on_a_spent_day_still_moves_a_paid_primary_onto_rules(analysis, monkeypatch):
    monkeypatch.setenv("LLM_BUDGET_EXEMPT_SELF_HOSTED", "true")
    out, calls, why = analysis(GEMINI, lambda: ANSWER, _spent())
    assert calls == 0
    assert _source(out, why) == "RULE_ENGINE_BUDGET"
    assert "LLM_BUDGET_USD" in analysis.audits


def test_on_a_spent_day_the_paid_fallbacks_are_not_asked(analysis, monkeypatch):
    """The self-hosted primary is down. Groq has a key and would answer, and
    the day has no dollars for it: its client is never built, and the walk
    records why."""
    monkeypatch.setenv("LLM_BUDGET_EXEMPT_SELF_HOSTED", "true")
    out, calls, why = analysis(RUNECLAW, tunnel_down, _spent(), fallback=lambda: ANSWER)
    assert calls == 1
    assert analysis.built == [], "no paid fallback was contacted"
    assert _source(out, why) == "RULE_ENGINE_FALLBACK"
    walk = {s["provider"]: s for s in analysis.analyzer._llm_last_chain_walk}
    assert walk["groq"]["outcome"] == fc.OVER_BUDGET
    assert walk["groq"]["error"] == THESIS_DOLLAR_BOUND


def test_on_under_budget_the_paid_fallback_answers_as_always(analysis, monkeypatch):
    """The other arm: the skip is the budget's doing, not the switch's."""
    monkeypatch.setenv("LLM_BUDGET_EXEMPT_SELF_HOSTED", "true")
    out, calls, why = analysis(RUNECLAW, tunnel_down, CostTracker(), fallback=lambda: ANSWER)
    assert calls == 1 and analysis.built == ["groq"]
    assert _source(out, why) == "LLM_FALLBACK_GROQ"


def test_off_under_budget_the_paid_fallback_answers_as_always(analysis):
    out, calls, why = analysis(RUNECLAW, tunnel_down, CostTracker(), fallback=lambda: ANSWER)
    assert calls == 1 and analysis.built == ["groq"]
    assert _source(out, why) == "LLM_FALLBACK_GROQ"


def test_the_call_limit_still_moves_the_self_hosted_model_onto_rules(analysis, monkeypatch):
    monkeypatch.setenv("LLM_BUDGET_EXEMPT_SELF_HOSTED", "true")
    monkeypatch.setattr(am, "CONFIG", replace(am.CONFIG, llm=replace(
        am.CONFIG.llm, daily_call_limit=0)))
    out, calls, why = analysis(RUNECLAW, lambda: ANSWER, CostTracker())
    assert calls == 0
    assert _source(out, why) == "RULE_ENGINE_BUDGET"
    assert "LLM_BUDGET" in analysis.audits


def test_the_analysis_asks_the_reading_chat_asks():
    """Wiring, pinned: one helper for the analyzer, the reply and the fold, so
    the three cannot drift. A scan, because the question is who is called."""
    def _calls(path: str, name: str) -> list[str]:
        tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
        fns = [n for n in ast.walk(tree)
               if isinstance(n, ast.AsyncFunctionDef) and n.name == name]
        assert len(fns) == 1, name
        return [ast.unparse(n.func) for n in ast.walk(fns[0]) if isinstance(n, ast.Call)]

    for path, name in (("bot/core/analyzer.py", "_llm_thesis"),
                       ("bot/core/analyzer.py", "_try_llm_fallback"),
                       ("bot/skills/telegram_handler.py", "_llm_chat"),
                       ("bot/skills/telegram_handler.py", "_summarize_if_due")):
        assert "budget_bound_for" in _calls(path, name), f"{name} has its own reading"


# ── The card says a provider was not asked because of the budget ────────────

def _walk(*steps):
    return [{"provider": p, "outcome": o, "error": ""} for p, o in steps]


class TestTheCardCountsABudgetSkipAsItsOwnThing:
    def test_it_is_not_an_attempt_not_keyless_and_not_unclassified(self):
        s = fc.attempt_summary(_walk(("runeclaw", fc.SKIPPED_PRIMARY),
                                     ("groq", fc.OVER_BUDGET),
                                     ("gemini", fc.OVER_BUDGET),
                                     ("deepseek", fc.NO_KEY)))
        assert s["over_budget"] == 2
        assert (s["asked"], s["contacted"], s["not_contacted"]) == (1, 0, 1)
        assert s["unclassified"] == 0 and s["paused"] == 0

    def test_a_walk_with_none_counts_none(self):
        assert fc.attempt_summary(_walk(("groq", fc.FAILED)))["over_budget"] == 0

    def test_the_sentence_says_the_budget_and_not_a_missing_key(self):
        sentence = fc.chain_coverage_sentence(
            _walk(("runeclaw", fc.SKIPPED_PRIMARY), ("groq", fc.OVER_BUDGET),
                  ("gemini", fc.OVER_BUDGET)), 3)
        assert "1 of 3 providers was tried, and it failed" in sentence
        assert "2 cost dollars the day's budget no longer has" in sentence
        assert "no usable key" not in sentence

    def test_every_reason_a_provider_went_unasked_is_named(self):
        sentence = fc.chain_coverage_sentence(
            _walk(("runeclaw", fc.SKIPPED_PRIMARY), ("groq", fc.OVER_BUDGET),
                  ("gemini", fc.PAUSED), ("deepseek", fc.NO_KEY)), 1)
        assert "1 of 4 providers was tried" in sentence
        assert "1 costs dollars the day's budget no longer has" in sentence
        assert "1 is paused after failing recently" in sentence
        assert "1 has no usable key" in sentence

    def test_nobody_asked_is_not_told_as_nobody_has_a_key(self):
        """A paused self-hosted primary and paid steps over budget: nothing
        was contacted, and no key is missing."""
        sentence = fc.chain_coverage_sentence(
            _walk(("runeclaw", fc.PAUSED), ("groq", fc.OVER_BUDGET)), 2)
        assert "No LLM provider was asked" in sentence
        assert "1 costs dollars the day's budget no longer has" in sentence
        assert "1 is paused after failing recently" in sentence
        assert "usable key" not in sentence

    def test_a_walk_without_a_budget_skip_reads_as_it_did(self):
        walk = _walk(("runeclaw", fc.SKIPPED_PRIMARY), ("groq", fc.NO_KEY))
        assert fc.chain_coverage_sentence(walk, 2) == (
            "1 of 2 providers was tried, and it failed for <b>2</b> analyses in a row. "
            "The other has no usable key and was never contacted.")
