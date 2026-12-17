"""`LLM_SUMMARY_HOOKS`: three-line debriefs that explain, and change nothing.

Off by default, and off nobody is asked. On, a finished Lab run and one UTC
day of the trade journal each get a three-line plain-English debrief of
figures that were already computed.

What is driven here, through `bot.core.summary_hooks` with every endpoint
stubbed (no network):

* the figures a model is handed: an absent one is "not in the result", never
  a zero, and a measured zero is a figure;
* whose journal day it is: a caller's own rows, never the operator's;
* which model writes: the chat tier's, only when it is self-hosted; the paid
  Haiku fallback only where a cost ledger can refuse it and book it;
* what happens to the reply: three plain lines, secrets scrubbed.
"""

from __future__ import annotations

import asyncio
import copy
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace

import pytest

import bot.core.summary_hooks as sh
from bot.compat import UTC
from bot.core.cost import CostTracker
from bot.core.trade_journal import JournalEntry
from bot.llm import endpoint_health as eh
from bot.llm import key_health
from bot.llm.provider import BYOK, CHAT_HAIKU_MODEL, LLMConfig, LLMProvider
from tests.fake_secrets import fake_anthropic_key

SELF_HOSTED_MODEL = "pbdes2022/humanoid-traders:v16.9-14b"
TUNNEL = "https://tunnel-host-do-not-publish.example/v1"
#: $3.00 per million prompt tokens.
PAID_MODEL = "claude-sonnet-4-6"
RUNECLAW = LLMConfig(provider=LLMProvider.RUNECLAW, api_key="", model=SELF_HOSTED_MODEL,
                     base_url=TUNNEL, timeout_seconds=90.0)
ANTHROPIC_TIER = LLMConfig(provider=LLMProvider.ANTHROPIC, api_key="k", model=CHAT_HAIKU_MODEL,
                           base_url="", timeout_seconds=30.0)
THREE_LINES = "The run took 12 trades.\nHalf of them won.\nThe deepest dip was 4 percent."
NOON = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
FLAGS = ("LLM_CHAT_FALLBACK_HAIKU", "LLM_BUDGET_EXEMPT_SELF_HOSTED",
         "LLM_CHAT_LIVE_CONTEXT", "LLM_SUMMARY_HOOKS")


def tunnel_down():
    return ConnectionError("tunnel connection refused")


class _Endpoints:
    def __init__(self, behaviour: dict):
        self.behaviour = behaviour
        self.asked: list[str] = []
        self.configs: list[LLMConfig] = []
        self.prompts: list[tuple[str, str]] = []

    async def __call__(self, client, cfg, system_prompt, user_prompt, **kw):
        self.asked.append(cfg.provider.value)
        self.configs.append(cfg)
        self.prompts.append((system_prompt, user_prompt))
        out = self.behaviour[cfg.provider.value]()
        if isinstance(out, BaseException):
            raise out
        return out


@pytest.fixture
def hooks(monkeypatch):
    """The module with the chat tier on the self-hosted model and the
    operator's Anthropic key set, so Haiku is a real candidate wherever the
    code offers it. Every flag starts off."""
    BYOK.reset()
    key_health.reset()
    eh.LLM_HEALTH._reset()
    for flag in FLAGS:
        monkeypatch.delenv(flag, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", fake_anthropic_key())
    tier = {"cfg": RUNECLAW}
    monkeypatch.setattr(sh, "resolve_tier_config", lambda *a, **kw: tier["cfg"])
    llm = replace(sh.CONFIG.llm, provider="runeclaw", api_key="", model=SELF_HOSTED_MODEL,
                  base_url=TUNNEL, daily_call_limit=500, daily_budget_usd=1.0,
                  chat_budget_share=0.5, chat_budget_usd=None, thesis_budget_usd=None,
                  public_chat_budget_share=0.2, user_chat_budget_share=0.25)
    monkeypatch.setattr(sh, "CONFIG", replace(sh.CONFIG, llm=llm))
    monkeypatch.setattr(sh, "create_llm_client", lambda cfg: object())

    def _endpoints(behaviour: dict) -> _Endpoints:
        endpoints = _Endpoints(behaviour)
        monkeypatch.setattr(sh, "llm_complete", endpoints)
        return endpoints

    _endpoints.tier = tier
    yield _endpoints
    BYOK.reset()
    key_health.reset()
    eh.LLM_HEALTH._reset()


def _on(monkeypatch, *flags):
    for flag in flags:
        monkeypatch.setenv(flag, "true")


def _spend(cost: CostTracker, usd: float, category: str = "thesis", **kw) -> None:
    cost.record_llm(model=PAID_MODEL, prompt_tokens=int(round(usd / 3.0 * 1_000_000)),
                    completion_tokens=0, category=category, **kw)


def _entry(pnl=10.0, *, user_id="", when=NOON, exit_reason="tp_hit", lessons=(), **kw):
    return JournalEntry(
        trade_id=kw.pop("trade_id", "T1"), symbol="BTC/USDT:USDT", direction="LONG",
        strategy_type="trend", entry_price=100.0, exit_price=101.0, stop_loss=99.0,
        take_profit=103.0, pnl=pnl, pnl_pct=1.0, r_multiple=1.0, holding_hours=2.0,
        exit_reason=exit_reason, lessons=list(lessons),
        timestamp=when.timestamp() if isinstance(when, datetime) else when,
        user_id=user_id, **kw)


class _Journal:
    def __init__(self, entries, read_failed=False):
        self._entries = list(entries)
        self.read_failed = read_failed

    def closed_entries(self):
        return list(self._entries)


# ── the switch ──────────────────────────────────────────────────────────────

class TestTheSwitch:
    @pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on"])
    def test_on_values(self, value):
        assert sh.hooks_on({"LLM_SUMMARY_HOOKS": value}) is True

    @pytest.mark.parametrize("value", ["", "0", "false", "no", "off", "maybe", " "])
    def test_anything_else_is_off(self, value):
        assert sh.hooks_on({"LLM_SUMMARY_HOOKS": value}) is False

    def test_unset_is_off(self):
        assert sh.hooks_on({}) is False

    def test_another_flag_does_not_turn_it_on(self):
        assert sh.hooks_on({"LLM_CHAT_LIVE_CONTEXT": "true"}) is False


# ── the figures a Lab debrief is handed ─────────────────────────────────────

RESULT = {"total_trades": 12, "win_rate": 0.5, "max_drawdown_pct": 4.25,
          "profit_factor": 1.8, "initial_balance": 5000, "final_balance": 5400.0,
          "equity_curve_points": [5000, 5100, 5400]}
PARAMS = {"dataset": "majors_1h_v2", "symbols": ["BTC/USDT:USDT"], "last_bars": 1500,
          "confidence_threshold": 0.0, "balance": 5000.0}


class TestLabFacts:
    def test_the_four_figures_and_the_settings_are_named(self):
        text = sh.lab_facts(PARAMS, RESULT)
        assert "- total_trades: 12" in text
        assert "- win_rate: 0.5" in text
        assert "- max_drawdown_pct: 4.25" in text
        assert "- profit_factor: 1.8" in text
        assert "- dataset: majors_1h_v2" in text
        assert "- symbols: BTC/USDT:USDT" in text

    def test_no_other_figure_of_the_result_is_handed_over(self):
        text = sh.lab_facts(PARAMS, RESULT)
        assert "final_balance" not in text and "5400" not in text
        assert "equity_curve" not in text

    @pytest.mark.parametrize("field", sh.LAB_RESULT_FIELDS)
    def test_an_absent_figure_is_not_in_the_result_never_zero(self, field):
        result = {k: v for k, v in RESULT.items() if k != field}
        assert f"- {field}: {sh.NOT_ON_RECORD}" in sh.lab_facts(PARAMS, result)

    @pytest.mark.parametrize("field", sh.LAB_RESULT_FIELDS)
    @pytest.mark.parametrize("bad", [None, "12", True, float("nan"), [1], {}])
    def test_an_unreadable_figure_is_not_in_the_result(self, field, bad):
        assert (f"- {field}: {sh.NOT_ON_RECORD}"
                in sh.lab_facts(PARAMS, {**RESULT, field: bad}))

    @pytest.mark.parametrize("field,zero", [("total_trades", 0), ("win_rate", 0.0),
                                            ("max_drawdown_pct", 0.0),
                                            ("profit_factor", 0.0)])
    def test_a_measured_zero_is_a_figure(self, field, zero):
        text = sh.lab_facts(PARAMS, {**RESULT, field: zero})
        assert f"- {field}: 0" in text
        assert f"- {field}: {sh.NOT_ON_RECORD}" not in text

    def test_a_profit_factor_with_no_loss_is_said_not_printed_as_a_number(self):
        text = sh.lab_facts(PARAMS, {**RESULT, "profit_factor": float("inf")})
        assert "- profit_factor: infinite (no losing trade to divide by)" in text

    def test_neither_argument_is_changed(self):
        params, result = copy.deepcopy(PARAMS), copy.deepcopy(RESULT)
        sh.lab_facts(params, result)
        assert params == PARAMS and result == RESULT

    @pytest.mark.parametrize("result", [None, [], "done", 7])
    def test_a_result_that_is_not_an_object_has_no_figures(self, result):
        assert sh.lab_has_figures(result) is False
        assert sh.lab_facts(PARAMS, result).count(sh.NOT_ON_RECORD) == 4

    def test_one_readable_figure_is_enough_to_debrief(self):
        assert sh.lab_has_figures({"total_trades": 0}) is True
        assert sh.lab_has_figures({"final_balance": 5400.0}) is False
        assert sh.lab_has_figures(RESULT) is True


# ── whose journal day ───────────────────────────────────────────────────────

class TestJournalDayFacts:
    def test_a_day_is_counted_from_the_owners_rows_of_that_utc_day(self):
        entries = [
            _entry(10.0, exit_reason="tp_hit"),
            _entry(-4.0, exit_reason="sl_hit"),
            _entry(0.0, exit_reason="manual"),
            _entry(50.0, when=datetime(2026, 12, 16, 23, 59, tzinfo=UTC)),
            _entry(70.0, when=datetime(2026, 12, 18, 0, 0, tzinfo=UTC)),
        ]
        facts = sh.journal_day_facts(entries, day=NOON.date(), owner="")
        assert facts["trades"] == 3
        assert (facts["wins"], facts["losses"], facts["flat"]) == (1, 1, 1)
        assert facts["net_pnl"] == pytest.approx(6.0)
        assert facts["exit_reasons"] == {"manual": 1, "sl_hit": 1, "tp_hit": 1}

    def test_the_operators_rows_are_never_a_members_day(self):
        entries = [_entry(900.0, user_id=""), _entry(800.0, user_id="other"),
                   _entry(5.0, user_id="u1")]
        mine = sh.journal_day_facts(entries, day=NOON.date(), owner="u1")
        assert mine["trades"] == 1 and mine["net_pnl"] == pytest.approx(5.0)

    def test_a_member_with_no_rows_gets_an_empty_day_not_the_operators(self):
        entries = [_entry(900.0, user_id=""), _entry(800.0, user_id="other")]
        mine = sh.journal_day_facts(entries, day=NOON.date(), owner="u1")
        assert mine["trades"] == 0
        assert mine["net_pnl"] is None

    def test_the_operators_day_is_the_unattributed_rows_only(self):
        entries = [_entry(900.0, user_id=""), _entry(800.0, user_id="u1")]
        book = sh.journal_day_facts(entries, day=NOON.date(), owner="")
        assert book["trades"] == 1 and book["net_pnl"] == pytest.approx(900.0)

    @pytest.mark.parametrize("stamp", [0.0, -5.0, None, "noon", float("nan"), True])
    def test_an_entry_with_no_readable_time_is_counted_apart(self, stamp):
        entries = [_entry(10.0), _entry(99.0, when=stamp)]
        facts = sh.journal_day_facts(entries, day=NOON.date(), owner="")
        assert facts["trades"] == 1 and facts["untimed"] == 1
        assert facts["net_pnl"] == pytest.approx(10.0)

    def test_a_trade_that_cannot_be_priced_is_neither_a_win_nor_a_loss(self):
        entries = [_entry(10.0), _entry(None)]
        facts = sh.journal_day_facts(entries, day=NOON.date(), owner="")
        assert facts["trades"] == 2 and facts["unscored"] == 1
        assert (facts["wins"], facts["losses"]) == (1, 0)
        assert facts["net_pnl"] == pytest.approx(10.0)

    def test_a_day_where_nothing_is_priced_has_no_net_not_zero(self):
        facts = sh.journal_day_facts([_entry(None)], day=NOON.date(), owner="")
        assert facts["net_pnl"] is None
        assert "not on record" in sh.journal_facts_text(facts)
        assert "0.00" not in sh.journal_facts_text(facts)

    def test_a_break_even_day_is_a_measured_zero(self):
        facts = sh.journal_day_facts([_entry(0.0)], day=NOON.date(), owner="")
        assert facts["net_pnl"] == 0.0
        assert "priced trades: 0.00" in sh.journal_facts_text(facts)

    def test_a_lesson_recurs_when_two_trades_carry_it(self):
        entries = [
            _entry(1.0, lessons=["Entered late", "Stop too tight"]),
            _entry(-1.0, lessons=["Entered late", "Entered late"]),
            _entry(-2.0, lessons=["Held through news"]),
        ]
        facts = sh.journal_day_facts(entries, day=NOON.date(), owner="")
        assert facts["recurring_lessons"] == [("Entered late", 2)]
        text = sh.journal_facts_text(facts)
        assert '"Entered late" x2' in text
        assert "Held through news" not in text and "Stop too tight" not in text

    def test_no_recurring_lesson_is_said(self):
        facts = sh.journal_day_facts([_entry(1.0, lessons=["Entered late"])],
                                     day=NOON.date(), owner="")
        assert facts["recurring_lessons"] == []
        assert "none recurs" in sh.journal_facts_text(facts)

    def test_the_text_carries_the_counts_and_the_exit_reasons(self):
        entries = [_entry(10.0), _entry(-4.0, exit_reason="sl_hit"),
                   _entry(3.0, when=0.0)]
        text = sh.journal_facts_text(
            sh.journal_day_facts(entries, day=NOON.date(), owner=""))
        assert "UTC day 2026-12-17" in text
        assert "closed trades journaled: 2" in text
        assert "wins: 1; losses: 1; break-even: 0; not priced: 0" in text
        assert "sl_hit x1" in text and "tp_hit x1" in text
        assert "no readable time, not counted in this day: 1" in text


# ── the reply ───────────────────────────────────────────────────────────────

class TestTheReplyIsThreePlainLines:
    def test_three_lines_are_kept_as_written(self):
        assert sh._lines_of(THREE_LINES) == THREE_LINES.split("\n")

    def test_a_fourth_line_is_dropped(self):
        assert len(sh._lines_of(THREE_LINES + "\nAnd you should buy more.")) == 3

    def test_list_markers_and_blank_lines_go(self):
        got = sh._lines_of("1. First.\n\n- Second.\n3) Third.\n* Fourth.")
        assert got == ["First.", "Second.", "Third."]

    def test_a_line_that_opens_with_a_figure_keeps_it(self):
        assert sh._lines_of("12 trades closed.\n4.25 percent was the deepest dip.") == [
            "12 trades closed.", "4.25 percent was the deepest dip."]

    def test_a_long_line_is_cut(self):
        assert len(sh._lines_of("x" * 5000)[0]) == sh.DEBRIEF_LINE_CHARS

    def test_a_secret_in_the_reply_is_scrubbed(self):
        key = fake_anthropic_key()
        got = "\n".join(sh._lines_of(f"The key is {key}.\nSecond.\nThird."))
        assert key not in got and "Second." in got

    @pytest.mark.parametrize("empty", ["", "   ", "\n\n", None])
    def test_nothing_is_no_lines(self, empty):
        assert sh._lines_of(empty) == []


# ── which model writes ──────────────────────────────────────────────────────

class TestWhoIsAsked:
    def test_a_self_hosted_chat_tier_is_the_only_candidate_by_default(self, hooks):
        assert [c.provider.value for c in sh.debrief_candidates(has_ledger=True)] == [
            "runeclaw"]

    def test_haiku_stands_behind_it_only_with_its_flag_and_a_ledger(
            self, hooks, monkeypatch):
        _on(monkeypatch, "LLM_CHAT_FALLBACK_HAIKU")
        with_ledger = sh.debrief_candidates(has_ledger=True)
        assert [(c.provider.value, c.model) for c in with_ledger] == [
            ("runeclaw", SELF_HOSTED_MODEL), ("anthropic", CHAT_HAIKU_MODEL)]
        assert [c.provider.value for c in sh.debrief_candidates(has_ledger=False)] == [
            "runeclaw"]

    def test_a_paid_chat_tier_writes_no_debrief(self, hooks, monkeypatch):
        _on(monkeypatch, "LLM_CHAT_FALLBACK_HAIKU")
        hooks.tier["cfg"] = ANTHROPIC_TIER
        assert sh.debrief_candidates(has_ledger=True) == []
        endpoints = hooks({"anthropic": lambda: THREE_LINES})
        got = asyncio.run(sh.explain("facts", cost=CostTracker()))
        assert got == {"state": sh.SKIPPED, "lines": [], "model": "",
                       "reason": sh.NOT_SELF_HOSTED}
        assert endpoints.asked == []

    def test_an_ollama_chat_tier_is_self_hosted_too(self, hooks):
        hooks.tier["cfg"] = LLMConfig(provider=LLMProvider.OLLAMA, api_key="",
                                      model="local-model", base_url="")
        assert [c.provider.value for c in sh.debrief_candidates(has_ledger=False)] == [
            "ollama"]


class TestExplain:
    def test_the_self_hosted_model_writes_it(self, hooks):
        endpoints = hooks({"runeclaw": lambda: THREE_LINES})
        got = asyncio.run(sh.explain("the facts"))
        assert got["state"] == sh.WRITTEN
        assert got["lines"] == THREE_LINES.split("\n")
        assert got["model"] == f"runeclaw/{SELF_HOSTED_MODEL}"
        assert endpoints.asked == ["runeclaw"]

    def test_it_is_asked_to_explain_only_and_handed_only_the_facts(self, hooks):
        endpoints = hooks({"runeclaw": lambda: THREE_LINES})
        asyncio.run(sh.explain("the facts"))
        system, user = endpoints.prompts[0]
        assert user == "the facts"
        assert system == sh.EXPLAIN_SYSTEM_PROMPT
        assert "Never give a trade call, advice, a recommendation or a prediction" in system
        assert "Use only the figures in the message" in system

    def test_one_attempt_is_capped_whatever_the_endpoints_own_limit(self, hooks):
        endpoints = hooks({"runeclaw": lambda: THREE_LINES})
        asyncio.run(sh.explain("the facts"))
        assert endpoints.configs[0].timeout_seconds == sh.DEBRIEF_TIMEOUT_SEC
        assert RUNECLAW.timeout_seconds > sh.DEBRIEF_TIMEOUT_SEC

    def test_without_a_ledger_a_paid_model_is_never_asked(self, hooks, monkeypatch):
        _on(monkeypatch, "LLM_CHAT_FALLBACK_HAIKU")
        endpoints = hooks({"runeclaw": tunnel_down, "anthropic": lambda: THREE_LINES})
        got = asyncio.run(sh.explain("the facts"))
        assert endpoints.asked == ["runeclaw"]
        assert got["state"] == sh.FAILED and got["lines"] == []
        assert got["reason"] == "the model call failed (ConnectionError)"

    def test_with_a_ledger_haiku_stands_in_when_the_self_hosted_model_is_down(
            self, hooks, monkeypatch):
        _on(monkeypatch, "LLM_CHAT_FALLBACK_HAIKU")
        endpoints = hooks({"runeclaw": tunnel_down, "anthropic": lambda: THREE_LINES})
        cost = CostTracker()
        got = asyncio.run(sh.explain("the facts", cost=cost))
        assert endpoints.asked == ["runeclaw", "anthropic"]
        assert got["state"] == sh.WRITTEN
        assert got["model"] == f"anthropic/{CHAT_HAIKU_MODEL}"
        snap = cost.snapshot()
        assert snap.llm_calls == 1 and snap.llm_cost_usd > 0

    def test_haiku_is_not_asked_without_its_flag(self, hooks):
        endpoints = hooks({"runeclaw": tunnel_down, "anthropic": lambda: THREE_LINES})
        got = asyncio.run(sh.explain("the facts", cost=CostTracker()))
        assert endpoints.asked == ["runeclaw"]
        assert got["state"] == sh.FAILED

    def test_a_failure_names_the_class_never_the_message(self, hooks):
        hooks({"runeclaw": lambda: RuntimeError(f"POST {TUNNEL} refused key sk-abc")})
        got = asyncio.run(sh.explain("the facts"))
        assert got["reason"] == "the model call failed (RuntimeError)"
        assert "tunnel-host" not in str(got) and "sk-abc" not in str(got)

    def test_a_paused_endpoint_is_not_asked_again(self, hooks):
        endpoints = hooks({"runeclaw": tunnel_down})
        for _ in range(2):
            asyncio.run(sh.explain("the facts"))
        assert endpoints.asked == ["runeclaw", "runeclaw"]
        got = asyncio.run(sh.explain("the facts"))
        assert endpoints.asked == ["runeclaw", "runeclaw"]
        assert got == {"state": sh.SKIPPED, "lines": [], "model": "", "reason": sh.PAUSED}

    def test_an_empty_answer_is_a_failure_not_a_debrief(self, hooks):
        hooks({"runeclaw": lambda: "  \n "})
        got = asyncio.run(sh.explain("the facts"))
        assert got["state"] == sh.FAILED
        assert got["reason"] == "the model answered with nothing"

    def test_the_call_is_booked_as_chat_to_the_user_it_was_for(self, hooks, monkeypatch):
        _on(monkeypatch, "LLM_BUDGET_EXEMPT_SELF_HOSTED")
        hooks({"runeclaw": lambda: THREE_LINES})
        cost = CostTracker()
        asyncio.run(sh.explain("the facts", cost=cost, user="u1"))
        snap = cost.snapshot()
        assert snap.llm_calls == 1
        assert snap.llm_cost_usd == 0.0
        assert snap.unpriced_calls == 0
        assert snap.calls_by_category["chat"] == 1
        assert snap.chat_calls_by_user == {"u1": 1}

    # ── the day's budget ───────────────────────────────────────────────────

    def test_budget_reached_and_the_self_hosted_model_still_writes(
            self, hooks, monkeypatch):
        _on(monkeypatch, "LLM_BUDGET_EXEMPT_SELF_HOSTED")
        endpoints = hooks({"runeclaw": lambda: THREE_LINES})
        cost = CostTracker()
        _spend(cost, 5.0)
        got = asyncio.run(sh.explain("the facts", cost=cost))
        assert endpoints.asked == ["runeclaw"]
        assert got["state"] == sh.WRITTEN

    def test_budget_reached_without_the_exemption_asks_nobody(self, hooks):
        endpoints = hooks({"runeclaw": lambda: THREE_LINES})
        cost = CostTracker()
        _spend(cost, 5.0)
        got = asyncio.run(sh.explain("the facts", cost=cost))
        assert endpoints.asked == []
        assert got == {"state": sh.SKIPPED, "lines": [], "model": "",
                       "reason": sh.OVER_BUDGET}

    def test_budget_reached_and_the_paid_fallback_is_skipped(self, hooks, monkeypatch):
        _on(monkeypatch, "LLM_BUDGET_EXEMPT_SELF_HOSTED", "LLM_CHAT_FALLBACK_HAIKU")
        endpoints = hooks({"runeclaw": tunnel_down, "anthropic": lambda: THREE_LINES})
        cost = CostTracker()
        _spend(cost, 5.0)
        calls_before = cost.snapshot().llm_calls
        got = asyncio.run(sh.explain("the facts", cost=cost))
        assert endpoints.asked == ["runeclaw"]
        assert got["state"] == sh.FAILED
        assert cost.snapshot().llm_calls == calls_before

    def test_the_daily_call_limit_refuses_the_self_hosted_model_too(
            self, hooks, monkeypatch):
        _on(monkeypatch, "LLM_BUDGET_EXEMPT_SELF_HOSTED")
        monkeypatch.setattr(sh, "CONFIG", replace(
            sh.CONFIG, llm=replace(sh.CONFIG.llm, daily_call_limit=1)))
        endpoints = hooks({"runeclaw": lambda: THREE_LINES})
        cost = CostTracker()
        _spend(cost, 0.01, category="chat")
        got = asyncio.run(sh.explain("the facts", cost=cost))
        assert endpoints.asked == []
        assert got["reason"] == sh.OVER_BUDGET
        # Under the limit the same call is asked: the limit is what refused.
        monkeypatch.setattr(sh, "CONFIG", replace(
            sh.CONFIG, llm=replace(sh.CONFIG.llm, daily_call_limit=500)))
        assert asyncio.run(sh.explain("the facts", cost=cost))["state"] == sh.WRITTEN


# ── the Lab's debrief ───────────────────────────────────────────────────────

class TestLabDebrief:
    def test_it_is_written_from_the_runs_own_figures(self, hooks):
        endpoints = hooks({"runeclaw": lambda: THREE_LINES})
        got = asyncio.run(sh.lab_debrief(PARAMS, RESULT))
        assert got["state"] == sh.WRITTEN and len(got["lines"]) == 3
        assert endpoints.prompts[0][1] == sh.lab_facts(PARAMS, RESULT)

    def test_the_result_is_not_changed(self, hooks):
        hooks({"runeclaw": lambda: THREE_LINES})
        params, result = copy.deepcopy(PARAMS), copy.deepcopy(RESULT)
        asyncio.run(sh.lab_debrief(params, result))
        assert params == PARAMS and result == RESULT

    def test_a_result_with_none_of_the_figures_asks_nobody(self, hooks):
        endpoints = hooks({"runeclaw": lambda: THREE_LINES})
        got = asyncio.run(sh.lab_debrief(PARAMS, {"final_balance": 5400.0}))
        assert endpoints.asked == []
        assert got == {"state": sh.SKIPPED, "lines": [], "model": "",
                       "reason": sh.NO_FIGURES}

    def test_the_lab_never_asks_a_paid_model(self, hooks, monkeypatch):
        _on(monkeypatch, "LLM_CHAT_FALLBACK_HAIKU")
        endpoints = hooks({"runeclaw": tunnel_down, "anthropic": lambda: THREE_LINES})
        got = asyncio.run(sh.lab_debrief(PARAMS, RESULT))
        assert endpoints.asked == ["runeclaw"]
        assert got["state"] == sh.FAILED

    def test_the_notice_names_what_is_sent_and_the_way_out(self):
        assert '"debrief": false' in sh.LAB_NOTICE
        assert "not advice" in sh.LAB_NOTICE
        assert "never changes the result" in sh.LAB_NOTICE


# ── the journal's debrief ───────────────────────────────────────────────────

def _engine(entries, *, read_failed=False, cost=None):
    return SimpleNamespace(journal=_Journal(entries, read_failed),
                           cost=cost if cost is not None else CostTracker())


def _journal_text(engine, **kw):
    kw.setdefault("caller_id", "u1")
    kw.setdefault("is_operator", False)
    kw.setdefault("now", NOON)
    return asyncio.run(sh.journal_debrief_text(engine, **kw))


class TestJournalDebrief:
    def test_off_it_is_nothing_and_nobody_is_asked(self, hooks):
        endpoints = hooks({"runeclaw": lambda: THREE_LINES})
        engine = _engine([_entry(10.0, user_id="u1")])
        assert _journal_text(engine) == ""
        assert endpoints.asked == []
        assert engine.cost.snapshot().llm_calls == 0

    def test_on_a_members_day_is_debriefed_from_their_own_rows(self, hooks, monkeypatch):
        _on(monkeypatch, "LLM_SUMMARY_HOOKS")
        endpoints = hooks({"runeclaw": lambda: THREE_LINES})
        engine = _engine([_entry(10.0, user_id="u1"), _entry(900.0, user_id=""),
                          _entry(800.0, user_id="other")])
        text = _journal_text(engine)
        assert "Journal debrief" in text and "2026-12-17 UTC" in text
        for line in THREE_LINES.split("\n"):
            assert line in text
        assert "it is not advice" in text
        assert f"runeclaw/{SELF_HOSTED_MODEL}" in text
        facts = endpoints.prompts[0][1]
        assert "closed trades journaled: 1" in facts
        assert "priced trades: 10.00" in facts
        assert "900" not in facts and "800" not in facts

    def test_a_member_with_no_rows_gets_nothing_not_the_operators_day(
            self, hooks, monkeypatch):
        _on(monkeypatch, "LLM_SUMMARY_HOOKS")
        endpoints = hooks({"runeclaw": lambda: THREE_LINES})
        engine = _engine([_entry(900.0, user_id=""), _entry(800.0, user_id="other")])
        assert _journal_text(engine) == ""
        assert endpoints.asked == []

    def test_a_caller_with_no_id_is_never_the_operator(self, hooks, monkeypatch):
        _on(monkeypatch, "LLM_SUMMARY_HOOKS")
        endpoints = hooks({"runeclaw": lambda: THREE_LINES})
        engine = _engine([_entry(900.0, user_id="")])
        assert _journal_text(engine, caller_id="") == ""
        assert _journal_text(engine, caller_id=None) == ""
        assert endpoints.asked == []

    def test_the_operators_day_is_the_journals_own_book(self, hooks, monkeypatch):
        _on(monkeypatch, "LLM_SUMMARY_HOOKS")
        endpoints = hooks({"runeclaw": lambda: THREE_LINES})
        engine = _engine([_entry(900.0, user_id=""), _entry(5.0, user_id="u1")])
        text = _journal_text(engine, caller_id="admin", is_operator=True)
        assert "Journal debrief" in text
        facts = endpoints.prompts[0][1]
        assert "closed trades journaled: 1" in facts and "900.00" in facts

    def test_a_journal_that_could_not_be_read_is_said_not_shown_as_empty(
            self, hooks, monkeypatch):
        _on(monkeypatch, "LLM_SUMMARY_HOOKS")
        endpoints = hooks({"runeclaw": lambda: THREE_LINES})
        text = _journal_text(_engine([], read_failed=True))
        assert "could not be read" in text and "not empty" in text
        assert endpoints.asked == []

    def test_a_day_with_nothing_journaled_asks_nobody(self, hooks, monkeypatch):
        _on(monkeypatch, "LLM_SUMMARY_HOOKS")
        endpoints = hooks({"runeclaw": lambda: THREE_LINES})
        yesterday = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
        assert _journal_text(_engine([_entry(10.0, user_id="u1", when=yesterday)])) == ""
        assert endpoints.asked == []

    def test_no_debrief_when_the_model_is_down(self, hooks, monkeypatch):
        _on(monkeypatch, "LLM_SUMMARY_HOOKS")
        hooks({"runeclaw": tunnel_down})
        assert _journal_text(_engine([_entry(10.0, user_id="u1")])) == ""

    def test_markup_in_the_models_lines_is_escaped(self, hooks, monkeypatch):
        _on(monkeypatch, "LLM_SUMMARY_HOOKS")
        hooks({"runeclaw": lambda: "<b>Buy</b> & hold.\nSecond.\nThird."})
        text = _journal_text(_engine([_entry(10.0, user_id="u1")]))
        assert "&lt;b&gt;Buy&lt;/b&gt; &amp; hold." in text
        assert "<b>Buy</b>" not in text

    def test_the_call_is_booked_to_the_member_and_bound_by_their_share(
            self, hooks, monkeypatch):
        _on(monkeypatch, "LLM_SUMMARY_HOOKS")
        endpoints = hooks({"runeclaw": lambda: THREE_LINES})
        cost = CostTracker()
        _spend(cost, 5.0)
        engine = _engine([_entry(10.0, user_id="u1")], cost=cost)
        # Dollars are gone and the exemption is off: nobody is asked.
        assert _journal_text(engine) == ""
        assert endpoints.asked == []
        _on(monkeypatch, "LLM_BUDGET_EXEMPT_SELF_HOSTED")
        assert "Journal debrief" in _journal_text(engine)
        assert endpoints.asked == ["runeclaw"]

    def test_an_engine_with_no_journal_is_nothing(self, hooks, monkeypatch):
        _on(monkeypatch, "LLM_SUMMARY_HOOKS")
        hooks({"runeclaw": lambda: THREE_LINES})
        assert _journal_text(SimpleNamespace(cost=CostTracker())) == ""
