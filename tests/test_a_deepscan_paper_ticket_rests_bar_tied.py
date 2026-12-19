"""A paper limit opened from a Deep Scan card rests on the scan's own clock.

The 19 December 2026 replay measured the scanner's limit entry on a bar-tied
window: the limit ends at the close of the first full 4h bar after it is
placed (`bot/core/bar_expiry.py`), four to eight hours. A scan card's own
confirm got that clock. The website's "Open paper trade" door carried the
same sweep's levels to a ticket whose idea is a typed one
(``source="manual"``), so its paper limit rested on the typed ticket's 24h
backstop: one plan, two clocks, and the paper book measured a rule the
replay never did.

The ticket now says where its levels came from, and only on the way to a
paper book:

* the propose door stamps ``origin="deepscan"`` on the idea only for a
  PAPER-ONLY limit ticket that says ``levels_from: "deepscan"``. The source
  stays ``manual``, so every manual-keyed site still treats it as typed;
* ``paper_limit_horizon`` rests such an idea bar-tied, and every other typed
  ticket exactly as before;
* a ticket that is not paper-only never carries the origin, whatever it
  says, so nothing an operator could confirm live is changed;
* the card the page confirms from is told the clock (``limit_clock``) by the
  same reading the horizon uses.

Both arms throughout, and the last class drives the real engine: the row
that rests on the member's practice book expires at a 4h bar close.
"""
from __future__ import annotations

import dataclasses
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from bot.core import paper_limits as pl
from bot.core.bar_expiry import bar_tied_expiry_ts as bar_tied_expiry
from bot.skills.manual_trade import build_manual_idea
from bot.web import user_gateway as ug
from tests.source_scan import code_only
from tests.test_a_live_decision_is_recorded_as_live import _confirming_engine
from tests.test_a_paper_only_ticket_is_only_ever_paper import (  # noqa: F401
    TICKET,
    _Engine,
    _live,
    _member,
    _quiet,
    _real_handler,
)
from tests.test_live_off_is_paper_and_live_is_the_operators import (  # noqa: F401
    OPERATOR,
    _restore_config,
    env_live,
    suspended_file,
)
from tests.test_web_gateway import AUTHED, HDRS, SECRET, FakeHandler, gateway_client

ROOT = Path(__file__).resolve().parents[1]
BAR = 4 * 3600
DAY = 86400


def _ts(hh, mm=0, ss=0):
    return datetime(2026, 12, 19, hh, mm, ss, tzinfo=timezone.utc).timestamp()


def _ticket(origin=None, order_type="limit"):
    return build_manual_idea("LONG", "SOL", 71.0, 70.0, 76.0, order_type=order_type, origin=origin)


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setattr(ug, "_GATEWAY_SECRET", SECRET)


# ── the reading ─────────────────────────────────────────────────────────────

class TestTheClock:
    def test_a_deepscan_tickets_limit_rests_to_the_bar_close(self):
        idea = _ticket(origin=pl.DEEPSCAN_TICKET_ORIGIN)
        assert idea.source == "manual", "the source stays manual: it is still a typed ticket"
        assert pl.rests_on_bar_clock(idea) is True
        got = pl.paper_limit_horizon(idea, wall_clock=DAY, now=_ts(9, 30))
        assert got == _ts(16) - _ts(9, 30)
        assert got != DAY

    @pytest.mark.parametrize("now, close", [
        (_ts(8, 0, 0), _ts(12)),      # exactly on an open: that bar is the full bar
        (_ts(8, 0, 1), _ts(16)),      # one second in: the bar after
        (_ts(11, 59, 59), _ts(16)),   # a second before a close still gets a whole bar
    ])
    def test_it_is_bar_expirys_own_deadline(self, now, close):
        idea = _ticket(origin=pl.DEEPSCAN_TICKET_ORIGIN)
        assert now + pl.paper_limit_horizon(idea, wall_clock=DAY, now=now) == close
        assert close == bar_tied_expiry(now)
        assert BAR <= close - now < 2 * BAR

    @pytest.mark.parametrize("origin", [None, "", "chat_draft", "DEEPSCAN", "deepscan ", "scan_skill", 1, True])
    def test_every_other_typed_ticket_keeps_its_24_hours(self, origin):
        idea = SimpleNamespace(source="manual", origin=origin, order_type="limit")
        assert pl.rests_on_bar_clock(idea) is False
        assert pl.paper_limit_horizon(idea, wall_clock=DAY, now=_ts(9, 30)) == DAY

    @pytest.mark.parametrize("source", ["analyzer", "engine", "", None])
    def test_the_origin_alone_is_not_enough(self, source):
        """The origin describes a TYPED ticket. An engine idea that somehow
        carried the word keeps the engine's clock."""
        idea = SimpleNamespace(source=source, origin=pl.DEEPSCAN_TICKET_ORIGIN)
        assert pl.rests_on_bar_clock(idea) is False
        assert pl.paper_limit_horizon(idea, wall_clock=BAR, now=_ts(9, 30)) == BAR

    def test_a_scan_card_is_still_bar_tied_and_needs_no_origin(self):
        card = SimpleNamespace(source="scan_skill")
        assert pl.rests_on_bar_clock(card) is True
        assert pl.paper_limit_horizon(card, wall_clock=BAR, now=_ts(9, 30)) == _ts(16) - _ts(9, 30)

    def test_with_the_flag_off_it_keeps_the_wall_clock(self, monkeypatch):
        from bot.config import CONFIG
        monkeypatch.setattr(pl, "_scan_cfg",
                            lambda: dataclasses.replace(CONFIG.scan, limit_expiry_bar_tied=False))
        idea = _ticket(origin=pl.DEEPSCAN_TICKET_ORIGIN)
        assert pl.rests_on_bar_clock(idea) is False
        assert pl.paper_limit_horizon(idea, wall_clock=DAY, now=_ts(9, 30)) == DAY

    def test_live_never_asks(self):
        live = code_only((ROOT / "bot/core/live_executor.py").read_text(encoding="utf-8"))
        for name in ("paper_limit_horizon", "rests_on_bar_clock", "DEEPSCAN_TICKET_ORIGIN", "bar_expiry"):
            assert name not in live, name
        engine = code_only((ROOT / "bot/core/engine.py").read_text(encoding="utf-8"))
        assert engine.count("paper_limit_horizon(") == 1, "one caller: the paper branch of the confirm"


# ── the propose door ────────────────────────────────────────────────────────

async def _propose(c, **extra):
    return await c.post("/trade/propose", json={**TICKET, **extra}, headers=HDRS)


class TestTheProposeDoor:
    async def _staged(self, monkeypatch, practice=True, live_user=False, **extra):
        engine = _Engine(practice=practice)
        async with gateway_client(engine, FakeHandler(users=AUTHED, live=live_user)) as c:
            _live(monkeypatch)
            r = await _propose(c, **extra)
            body = await r.json()
        return engine, r.status, body

    async def test_a_paper_only_deepscan_ticket_is_stamped_and_says_its_clock(self, monkeypatch):
        engine, status, body = await self._staged(monkeypatch, paper_only=True, levels_from="deepscan")
        assert status == 200, body
        ticket = body["pending_trade"]
        idea = engine._pending_ideas[ticket["trade_id"]]
        assert idea.origin == "deepscan"
        assert idea.source == "manual"
        assert idea.order_type == "limit"
        assert ticket["paper_only"] is True and ticket["mode"] == "PAPER"
        assert ticket["limit_clock"] == "bar_tied"
        # The levels are the ticket's own; the origin changed none of them.
        assert (idea.entry_price, idea.stop_loss, idea.take_profit) == (71.0, 70.0, 76.0)

    async def test_a_plain_paper_only_ticket_is_not(self, monkeypatch):
        engine, status, body = await self._staged(monkeypatch, paper_only=True)
        assert status == 200, body
        ticket = body["pending_trade"]
        assert engine._pending_ideas[ticket["trade_id"]].origin is None
        assert ticket["limit_clock"] is None

    @pytest.mark.parametrize("word", ["Deepscan", "deepscan ", "scan", "", None, True, 1, ["deepscan"], {"x": 1}])
    async def test_only_the_exact_word_is_read(self, monkeypatch, word):
        engine, status, body = await self._staged(monkeypatch, paper_only=True, levels_from=word)
        assert status == 200, body
        ticket = body["pending_trade"]
        assert engine._pending_ideas[ticket["trade_id"]].origin is None
        assert ticket["limit_clock"] is None

    @pytest.mark.parametrize("flag", [None, False, "true", 1, "yes"])
    async def test_a_ticket_that_is_not_paper_only_never_carries_it(self, monkeypatch, flag):
        """The ordinary ticket is the one an operator can confirm live. It
        is exactly the ticket it was, whatever it says of its levels."""
        extra = {"levels_from": "deepscan"}
        if flag is not None:
            extra["paper_only"] = flag
        engine, status, body = await self._staged(monkeypatch, **extra)
        assert status == 200, body
        ticket = body["pending_trade"]
        assert ticket["paper_only"] is False
        assert engine._pending_ideas[ticket["trade_id"]].origin is None
        assert ticket["limit_clock"] is None

    async def test_a_market_ticket_has_no_limit_to_rest(self, monkeypatch):
        engine, status, body = await self._staged(
            monkeypatch, paper_only=True, levels_from="deepscan", order_type="market")
        assert status == 200, body
        ticket = body["pending_trade"]
        idea = engine._pending_ideas[ticket["trade_id"]]
        assert idea.order_type == "market"
        assert idea.origin is None
        assert ticket["limit_clock"] is None

    async def test_a_caller_whose_confirm_would_be_live_stages_nothing(self, monkeypatch):
        engine, status, body = await self._staged(
            monkeypatch, practice=False, live_user=True, paper_only=True, levels_from="deepscan")
        assert status == 409
        assert body["error"] == "paper_only_not_paper"
        assert engine._pending_ideas == {}

    async def test_with_the_flag_off_the_card_does_not_claim_the_clock(self, monkeypatch):
        from bot.config import CONFIG
        monkeypatch.setattr(pl, "_scan_cfg",
                            lambda: dataclasses.replace(CONFIG.scan, limit_expiry_bar_tied=False))
        engine, status, body = await self._staged(monkeypatch, paper_only=True, levels_from="deepscan")
        assert status == 200, body
        ticket = body["pending_trade"]
        # Where it came from is still recorded; what it is not is bar-tied.
        assert engine._pending_ideas[ticket["trade_id"]].origin == "deepscan"
        assert ticket["limit_clock"] is None

    async def test_free_text_is_a_typed_ticket(self, monkeypatch):
        """The chat grammar arrives as text and never from a scan card."""
        engine = _Engine(practice=True)
        async with gateway_client(engine, FakeHandler(users=AUTHED)) as c:
            _live(monkeypatch)
            r = await c.post("/trade/propose", headers=HDRS, json={
                "telegram_id": "7", "text": "buy SOL 71 sl 70 tp 76",
                "paper_only": True, "levels_from": "deepscan"})
            assert r.status == 200, await r.text()
            ticket = (await r.json())["pending_trade"]
        assert engine._pending_ideas[ticket["trade_id"]].origin is None
        assert ticket["limit_clock"] is None


# ── what the card may say ───────────────────────────────────────────────────

class TestTheCardsClock:
    """`_limit_clock` is asked for every ticket the gateway draws, a scan
    card's among them, and a card must not name a clock a LIVE limit never
    rests on."""

    def _app(self, *paper_only_ids):
        return {"paper_only": {i: True for i in paper_only_ids}}

    def test_a_paper_only_deepscan_limit_says_bar_tied(self):
        idea = _ticket(origin=pl.DEEPSCAN_TICKET_ORIGIN)
        assert ug._limit_clock(self._app(idea.id), idea) == "bar_tied"

    def test_the_same_idea_that_is_not_paper_only_says_nothing(self):
        idea = _ticket(origin=pl.DEEPSCAN_TICKET_ORIGIN)
        assert ug._limit_clock(self._app(), idea) is None
        assert ug._limit_clock(self._app("another-ticket"), idea) is None
        assert ug._limit_clock({}, idea) is None, "no table is not a paper-only ticket"

    def test_a_scan_cards_idea_says_nothing_unless_it_is_paper_only(self):
        """Its paper limit is bar-tied, but this card may be an operator's,
        whose confirm is live and rests on live's wall clock."""
        card = SimpleNamespace(id="TI-card", source="scan_skill", order_type="limit")
        assert pl.rests_on_bar_clock(card) is True
        assert ug._limit_clock(self._app(), card) is None
        assert ug._limit_clock(self._app("TI-card"), card) == "bar_tied"

    def test_a_market_order_has_no_clock(self):
        idea = SimpleNamespace(id="TI-m", source="manual", origin=pl.DEEPSCAN_TICKET_ORIGIN,
                               order_type="market")
        assert ug._limit_clock(self._app("TI-m"), idea) is None

    def test_a_plain_paper_only_limit_has_none(self):
        idea = _ticket()
        assert ug._limit_clock(self._app(idea.id), idea) is None


# ── the real engine, on a live bot ──────────────────────────────────────────

async def _confirm(c, tid, tg):
    with patch("bot.core.engine.get_exchange_position_count", new=AsyncMock(return_value=0)), \
         patch("bot.core.engine.invalidate_position_count_cache"):
        return await c.post("/trade/confirm", json={"telegram_id": tg, "trade_id": tid}, headers=HDRS)


@pytest.mark.usefixtures("_quiet", "suspended_file", "env_live")
class TestOnALiveBot:
    async def _rest(self, tmp_path, **extra):
        """A member's paper-only LONG limit at 71 with the market at 73: it
        rests. Returns (row, placed_between, engine, who)."""
        engine, _idea = _confirming_engine(tmp_path)
        engine.market_price = AsyncMock(return_value=73.0)
        who = _member()
        assert engine.confirm_is_practice(who) is True
        async with gateway_client(engine, _real_handler(who)) as c:
            r = await _propose(c, telegram_id=who, paper_only=True, **extra)
            assert r.status == 200, await r.text()
            ticket = (await r.json())["pending_trade"]
            before = time.time()
            r = await _confirm(c, ticket["trade_id"], who)
            after = time.time()
            assert r.status == 200, await r.text()
        engine.live_executor.execute.assert_not_awaited()
        book = engine.user_portfolios.get(who)
        assert not book.open_positions, "the limit rests: nothing filled"
        rows = book.pending_limits
        assert len(rows) == 1, rows
        return rows[0], (before, after), engine, ticket

    async def test_the_deepscan_ticket_s_limit_expires_at_a_bar_close(self, tmp_path):
        row, (before, after), engine, ticket = await self._rest(tmp_path, levels_from="deepscan")
        assert ticket["limit_clock"] == "bar_tied"
        # The horizon is read a moment before the row is stamped, so the row's
        # deadline is the bar close plus that moment: within a second of it.
        expires = row["expires_at"]
        closes = {bar_tied_expiry(before), bar_tied_expiry(after)}
        assert all(c % BAR == 0 for c in closes), "the deadline is a 4h bar close"
        assert any(0 <= expires - c < 1.0 for c in closes), (expires, closes)
        assert BAR - 1 <= expires - row["placed_at"] < 2 * BAR
        assert abs((expires - row["placed_at"]) - DAY) > BAR, "and not the typed ticket's 24 hours"
        assert row["idea"]["origin"] == "deepscan" and row["idea"]["source"] == "manual"
        assert not engine.portfolio.pending_limits, "the operator's book did not move"

    async def test_a_plain_paper_ticket_s_limit_still_rests_24_hours(self, tmp_path):
        row, _when, _engine, ticket = await self._rest(tmp_path)
        assert ticket["limit_clock"] is None
        assert row["expires_at"] - row["placed_at"] == pytest.approx(DAY, abs=1.0)
        assert row["idea"]["origin"] is None
