"""`/daily_report` is followed by a journal debrief of the caller's own day.

`LLM_SUMMARY_HOOKS`, off by default. Driven through the real
`PortfolioCommands._cmd_daily_report` with the model endpoint stubbed.

Off: the command sends what it sent, and asks the stand-in for nothing new.
On: one more private message follows the card. Whose day it explains follows
the card above it: the journal's own book for an admin whose card read the
operator's, and for anyone else only the rows that carry their own id. It is
never part of the public post.
"""

from __future__ import annotations

import types
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

import bot.core.summary_hooks as sh
import bot.skills.portfolio_commands as pc
from bot.compat import UTC
from bot.core.cost import CostTracker
from bot.core.trade_journal import JournalEntry
from bot.llm import endpoint_health as eh
from bot.llm import key_health
from bot.llm.provider import BYOK, LLMConfig, LLMProvider
from bot.skills.portfolio_commands import PortfolioCommands
from tests.test_the_daily_report_is_the_days import _close, _Fwd, _Live
from tests.test_the_record_cards_read_the_callers_book import Stand

SELF_HOSTED_MODEL = "pbdes2022/humanoid-traders:v16.9-14b"
RUNECLAW = LLMConfig(provider=LLMProvider.RUNECLAW, api_key="", model=SELF_HOSTED_MODEL,
                     base_url="https://tunnel-host-do-not-publish.example/v1")
THREE_LINES = "One trade closed today.\nIt won.\nNo lesson recurs."
CALLER = "caller-1"   # the id `Stand._get_tg_id` answers


@pytest.fixture(autouse=True)
def _public_post_stamp_in_tmp(monkeypatch, tmp_path):
    monkeypatch.setattr(pc, "PUBLIC_DAILY_POST_STAMP",
                        str(tmp_path / "public_daily_report.json"))


class _Journal:
    read_failed = False

    def __init__(self, entries):
        self._entries = entries

    def closed_entries(self):
        return list(self._entries)


def _entry(pnl, user_id):
    return JournalEntry(
        trade_id=f"T-{user_id or 'op'}", symbol="BTC/USDT:USDT", direction="LONG",
        strategy_type="trend", entry_price=100.0, exit_price=101.0, stop_loss=99.0,
        take_profit=103.0, pnl=pnl, pnl_pct=1.0, r_multiple=1.0, holding_hours=2.0,
        exit_reason="tp_hit", timestamp=datetime.now(UTC).timestamp(), user_id=user_id)


class _Admin(Stand):
    def _is_admin(self, update):
        return True


class _Member(Stand):
    asked_admin = 0

    def _is_admin(self, update):
        type(self).asked_admin += 1
        return False


@pytest.fixture
def report(monkeypatch):
    BYOK.reset()
    key_health.reset()
    eh.LLM_HEALTH._reset()
    for flag in ("LLM_CHAT_FALLBACK_HAIKU", "LLM_BUDGET_EXEMPT_SELF_HOSTED",
                 "LLM_CHAT_LIVE_CONTEXT", "LLM_SUMMARY_HOOKS"):
        monkeypatch.delenv(flag, raising=False)
    monkeypatch.setattr(sh, "resolve_tier_config", lambda *a, **kw: RUNECLAW)
    monkeypatch.setattr(sh, "CONFIG", replace(sh.CONFIG, llm=replace(
        sh.CONFIG.llm, provider="runeclaw", api_key="", model=SELF_HOSTED_MODEL)))
    monkeypatch.setattr(sh, "create_llm_client", lambda cfg: object())
    prompts: list[str] = []
    model = {"answer": lambda: THREE_LINES}

    async def _complete(client, cfg, system_prompt, user_prompt, **kw):
        prompts.append(user_prompt)
        out = model["answer"]()
        if isinstance(out, BaseException):
            raise out
        return out

    monkeypatch.setattr(sh, "llm_complete", _complete)
    monkeypatch.setattr(pc, "_caller_dd_status", lambda engine, uid: {})

    async def _run(who, *, scope="own", live=True, journal=None):
        monkeypatch.setattr(pc, "CONFIG", _Live(live))
        closes = [_close(5.0, timedelta(minutes=1), "T-now")]
        if live:
            book = types.SimpleNamespace(closed_positions=closes, open_positions=[],
                                         closed_trades_read_failed=False)
            me = who({"scope": scope, "executor": book, "balance": None,
                      "total": None, "age_s": None})
        else:
            paper = types.SimpleNamespace(
                trade_history=[types.SimpleNamespace(
                    pnl=5.0, asset="BTC/USDT",
                    closed_at=datetime.now(UTC) - timedelta(minutes=1))],
                snapshot=lambda: types.SimpleNamespace(max_drawdown_pct=0.0))
            me = who({})
            me.engine.user_portfolios = types.SimpleNamespace(get=lambda uid: paper)
        if journal is not None:
            me.engine.journal = _Journal(journal)
            me.engine.cost = CostTracker()
        me.forwarder = _Fwd()
        await PortfolioCommands._cmd_daily_report(me, object(), object())
        return me

    _run.prompts = prompts
    _run.model = model
    yield _run
    BYOK.reset()
    key_health.reset()
    eh.LLM_HEALTH._reset()


BOTH_BOOKS = lambda: [_entry(900.0, ""), _entry(7.0, CALLER), _entry(800.0, "other")]  # noqa: E731


# ── off ─────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_off_the_command_sends_the_card_and_nothing_else(report):
    _Member.asked_admin = 0
    me = await report(_Member, journal=BOTH_BOOKS())
    assert len(me.sent) == 1 and "Total" in me.sent[0]
    assert report.prompts == []
    # Off, the hook reads nothing at all: not even who is asking.
    assert _Member.asked_admin == 0


@pytest.mark.asyncio
async def test_off_the_stand_in_is_asked_for_nothing_new(report):
    # `Stand` has no `_is_admin` and its engine no journal: off, neither is read.
    me = await report(Stand)
    assert len(me.sent) == 1 and "Total" in me.sent[0]


# ── on ──────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_members_debrief_follows_the_card_and_reads_only_their_rows(
        report, monkeypatch):
    monkeypatch.setenv("LLM_SUMMARY_HOOKS", "true")
    _Member.asked_admin = 0
    me = await report(_Member, journal=BOTH_BOOKS())
    assert _Member.asked_admin == 1
    assert len(me.sent) == 2
    assert "Total" in me.sent[0]
    assert "Journal debrief" in me.sent[1] and "your own closes" in me.sent[1]
    for line in THREE_LINES.split("\n"):
        assert line in me.sent[1]
    (facts,) = report.prompts
    assert "closed trades journaled: 1" in facts and "priced trades: 7.00" in facts
    assert "900" not in facts and "800" not in facts


@pytest.mark.asyncio
async def test_a_member_with_no_journaled_close_gets_the_card_alone(report, monkeypatch):
    monkeypatch.setenv("LLM_SUMMARY_HOOKS", "true")
    me = await report(_Member, journal=[_entry(900.0, ""), _entry(800.0, "other")])
    assert len(me.sent) == 1 and "Total" in me.sent[0]
    assert report.prompts == []


@pytest.mark.asyncio
async def test_the_operators_debrief_is_the_journals_own_book_and_is_never_posted(
        report, monkeypatch):
    monkeypatch.setenv("LLM_SUMMARY_HOOKS", "true")
    me = await report(_Admin, scope="operator", journal=BOTH_BOOKS())
    assert len(me.sent) == 2
    assert "Journal debrief" in me.sent[1] and "the agent's own book" in me.sent[1]
    (facts,) = report.prompts
    assert "closed trades journaled: 1" in facts and "priced trades: 900.00" in facts
    assert "7.00" not in facts and "800" not in facts
    # The agent's day was posted, and the debrief is no part of the post.
    assert len(me.forwarder.posted) == 1
    assert "debrief" not in me.forwarder.posted[0].lower()
    for line in THREE_LINES.split("\n"):
        assert line not in me.forwarder.posted[0]


@pytest.mark.asyncio
async def test_an_admin_whose_card_read_their_own_account_gets_their_own_rows(
        report, monkeypatch):
    monkeypatch.setenv("LLM_SUMMARY_HOOKS", "true")
    me = await report(_Admin, scope="own", journal=BOTH_BOOKS())
    assert "your own closes" in me.sent[1]
    (facts,) = report.prompts
    assert "priced trades: 7.00" in facts and "900" not in facts


@pytest.mark.asyncio
async def test_in_paper_mode_an_admin_reads_the_engines_book_and_a_member_their_own(
        report, monkeypatch):
    monkeypatch.setenv("LLM_SUMMARY_HOOKS", "true")
    admin = await report(_Admin, live=False, journal=BOTH_BOOKS())
    assert "the agent's own book" in admin.sent[-1]
    assert "priced trades: 900.00" in report.prompts[-1]
    member = await report(_Member, live=False, journal=BOTH_BOOKS())
    assert "your own closes" in member.sent[-1]
    assert "priced trades: 7.00" in report.prompts[-1]
    assert "900" not in report.prompts[-1]


@pytest.mark.asyncio
async def test_a_model_that_is_down_costs_the_card_nothing(report, monkeypatch):
    monkeypatch.setenv("LLM_SUMMARY_HOOKS", "true")
    report.model["answer"] = lambda: ConnectionError("tunnel connection refused")
    me = await report(_Member, journal=BOTH_BOOKS())
    assert len(me.sent) == 1 and "Total" in me.sent[0]


@pytest.mark.asyncio
async def test_a_debrief_that_crashes_costs_the_card_nothing(report, monkeypatch):
    monkeypatch.setenv("LLM_SUMMARY_HOOKS", "true")

    async def _boom(*a, **kw):
        raise RuntimeError("no")

    monkeypatch.setattr(sh, "journal_debrief_text", _boom)
    me = await report(_Member, journal=BOTH_BOOKS())
    assert len(me.sent) == 1 and "Total" in me.sent[0]


@pytest.mark.asyncio
async def test_an_engine_with_no_journal_sends_the_card_alone(report, monkeypatch):
    monkeypatch.setenv("LLM_SUMMARY_HOOKS", "true")
    me = await report(_Member)
    assert len(me.sent) == 1
    assert report.prompts == []
