"""The website's "Open paper trade" ticket is paper, or it is nothing.

The buttons added to the Signals and Deep Scan pages on 19 December 2026 say
"paper". The ordinary ticket's mode is whatever the caller's confirm is at
the moment they press Confirm, which for an operator on a live bot is LIVE,
and for a member can move between the ticket and the tap. So a ticket opened
from one of those buttons carries ``paper_only: true`` to the gateway, and:

* ``/trade/propose`` stages it only for a caller whose confirm would not be
  live (the engine's own ``_live_fill``: ``is_live() and not
  confirm_is_practice``), and says so otherwise, with nothing registered;
* ``/trade/confirm`` refuses it if the caller's confirm would be live now,
  before any live gate is asked, and hands the engine ``expect_live=False``
  so a mode that moves after the door's reading still places nothing live;
* a plain ticket is exactly as before: no flag, no ``expect_live``.

Both arms throughout. The last class drives the real engine on a LIVE bot:
a member's paper-only ticket fills their own practice book and the venue is
never called; the operator's is refused at the first door.
"""
from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from bot.web import user_gateway as ug
from tests.test_a_live_decision_is_recorded_as_live import _confirming_engine
from tests.test_live_off_is_paper_and_live_is_the_operators import (  # noqa: F401
    OPERATOR,
    _restore_config,
    env_live,
    suspended_file,
)
from tests.test_web_gateway import (
    AUTHED,
    HDRS,
    SECRET,
    FakeEngine,
    FakeHandler,
    gateway_client,
)

TICKET = {"telegram_id": "7", "direction": "LONG", "symbol": "SOL",
          "entry": 71.0, "sl": 70.0, "tp": 76.0}


class _Engine(FakeEngine):
    """The gateway's fake engine with the practice reading and a confirm
    that records what it was handed."""

    def __init__(self, practice=True):
        super().__init__()
        self.practice = practice
        self.handed: list[dict] = []

    def confirm_is_practice(self, uid):
        if isinstance(self.practice, Exception):
            raise self.practice
        return self.practice

    async def confirm_trade(self, trade_id, user_id="", **kw):
        self.handed.append(kw)
        return await super().confirm_trade(trade_id, user_id)


def _live(monkeypatch, on: bool = True):
    monkeypatch.setattr(ug, "CONFIG", SimpleNamespace(
        telegram=SimpleNamespace(admin_ids=""), is_live=lambda: on))


async def _propose(c, **extra):
    return await c.post("/trade/propose", json={**TICKET, **extra}, headers=HDRS)


async def _confirm(c, tid, tg="7"):
    return await c.post("/trade/confirm", json={"telegram_id": tg, "trade_id": tid},
                        headers=HDRS)


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setattr(ug, "_GATEWAY_SECRET", SECRET)


# ── the reading ─────────────────────────────────────────────────────────────

class TestWouldBeLive:
    @pytest.mark.parametrize("live, practice, would", [
        (False, False, False),      # a paper bot: nothing is live
        (False, True, False),
        (True, True, False),        # a live bot, a practice caller
        (True, False, True),        # a live bot, anyone else
        (True, None, True),         # an answer that is not a bool is not practice
        (True, "yes", True),
        (True, RuntimeError("store"), True),    # unreadable is not practice
    ])
    def test_it_is_the_engine_s_own_live_fill(self, monkeypatch, live, practice, would):
        _live(monkeypatch, live)
        app = {"engine": _Engine(practice=practice)}
        assert ug._confirm_would_be_live(app, FakeHandler(users=AUTHED), "7") is would


# ── /trade/propose ──────────────────────────────────────────────────────────

class TestTheProposeDoor:
    async def test_a_practice_caller_gets_a_paper_only_ticket(self, monkeypatch):
        engine = _Engine(practice=True)
        async with gateway_client(engine, FakeHandler(users=AUTHED)) as c:
            _live(monkeypatch)
            r = await _propose(c, paper_only=True)
            assert r.status == 200
            ticket = (await r.json())["pending_trade"]
        assert ticket["paper_only"] is True
        assert ticket["mode"] == "PAPER"
        assert ticket["trade_id"] in engine._pending_ideas

    async def test_a_caller_whose_confirm_would_be_live_gets_none(self, monkeypatch):
        engine = _Engine(practice=False)
        async with gateway_client(engine, FakeHandler(users=AUTHED, live=True)) as c:
            _live(monkeypatch)
            r = await _propose(c, paper_only=True)
            assert r.status == 409
            body = await r.json()
            assert body["error"] == "paper_only_not_paper"
            assert "nothing was staged or placed" in body["detail"]
            assert engine._pending_ideas == {}, "nothing registered"
            # The plain ticket is still theirs, and says its own mode.
            r = await _propose(c)
            assert r.status == 200
            plain = (await r.json())["pending_trade"]
            assert plain["paper_only"] is False

    async def test_on_a_paper_bot_everyone_s_ticket_is_paper(self, monkeypatch):
        """Not live at all: a vouched trader with no practice opt-in is still
        only ever paper, so the paper-only ticket is theirs."""
        engine = _Engine(practice=False)
        async with gateway_client(engine, FakeHandler(users=AUTHED)) as c:
            _live(monkeypatch, False)
            r = await _propose(c, paper_only=True)
            assert r.status == 200
            assert (await r.json())["pending_trade"]["paper_only"] is True

    @pytest.mark.parametrize("not_the_flag", ["true", 1, "1", "yes", [True], {"a": 1}, None, False])
    async def test_only_a_json_true_asks_for_it(self, monkeypatch, not_the_flag):
        engine = _Engine(practice=False)
        async with gateway_client(engine, FakeHandler(users=AUTHED, live=True)) as c:
            _live(monkeypatch)
            r = await _propose(c, paper_only=not_the_flag)
            assert r.status == 200, "a plain ticket: not refused as paper-only"
            assert (await r.json())["pending_trade"]["paper_only"] is False


# ── /trade/confirm ──────────────────────────────────────────────────────────

class TestTheConfirmDoor:
    async def test_a_paper_only_confirm_hands_the_engine_its_mode(self, monkeypatch):
        engine = _Engine(practice=True)
        async with gateway_client(engine, FakeHandler(users=AUTHED)) as c:
            _live(monkeypatch)
            tid = (await (await _propose(c, paper_only=True)).json())["pending_trade"]["trade_id"]
            r = await _confirm(c, tid)
            assert r.status == 200
            body = await r.json()
        assert engine.confirm_calls == [(tid, "7")]
        assert engine.handed == [{"expect_live": False}]
        assert body["paper_only"] is True and body["practice"] is True

    async def test_a_plain_confirm_is_exactly_as_before(self, monkeypatch):
        engine = _Engine(practice=True)
        async with gateway_client(engine, FakeHandler(users=AUTHED)) as c:
            _live(monkeypatch)
            tid = (await (await _propose(c)).json())["pending_trade"]["trade_id"]
            r = await _confirm(c, tid)
            assert r.status == 200
            assert (await r.json())["paper_only"] is False
        assert engine.handed == [{}], "no expect_live on a plain ticket"

    async def test_a_mode_that_moved_to_live_places_nothing(self, monkeypatch):
        """Practice at the ticket, live at the tap (the rule was switched, or
        the account was vouched and granted in between)."""
        engine = _Engine(practice=True)
        async with gateway_client(engine, FakeHandler(users=AUTHED, live=True)) as c:
            _live(monkeypatch)
            tid = (await (await _propose(c, paper_only=True)).json())["pending_trade"]["trade_id"]
            engine.practice = False
            r = await _confirm(c, tid)
            assert r.status == 409
            assert (await r.json())["error"] == "paper_only_not_paper"
        assert engine.confirm_calls == [], "the engine was never asked to place"
        assert tid in engine._pending_ideas, "the ticket is still there to cancel"

    async def test_the_same_caller_s_plain_ticket_still_confirms(self, monkeypatch):
        """The refusal above is the ticket's, not the caller's: the other arm."""
        engine = _Engine(practice=True)
        handler = FakeHandler(users={"7": {"authorized": True, "role": "admin"}}, live=True)
        async with gateway_client(engine, handler) as c:
            _live(monkeypatch)
            tid = (await (await _propose(c)).json())["pending_trade"]["trade_id"]
            engine.practice = False
            r = await _confirm(c, tid)
            assert r.status == 200
        assert engine.confirm_calls == [(tid, "7")]

    async def test_another_caller_cannot_confirm_it(self, monkeypatch):
        engine = _Engine(practice=True)
        users = {**AUTHED, "8": {"authorized": True, "role": "trader"}}
        async with gateway_client(engine, FakeHandler(users=users)) as c:
            _live(monkeypatch)
            tid = (await (await _propose(c, paper_only=True)).json())["pending_trade"]["trade_id"]
            r = await _confirm(c, tid, tg="8")
            assert r.status == 403
        assert engine.confirm_calls == []

    async def test_the_mark_is_dropped_with_the_ticket(self, monkeypatch):
        engine = _Engine(practice=True)
        async with gateway_client(engine, FakeHandler(users=AUTHED)) as c:
            _live(monkeypatch)
            tid = (await (await _propose(c, paper_only=True)).json())["pending_trade"]["trade_id"]
            assert c.app["paper_only"] == {tid: True}
            await _confirm(c, tid)
            assert c.app["paper_only"] == {}

    def test_the_mark_is_bounded(self):
        app = {"paper_only": {}}
        for i in range(ug._MAX_PROPOSERS + 50):
            ug._remember_paper_only(app, f"T{i}")
        assert len(app["paper_only"]) <= ug._MAX_PROPOSERS
        assert ug._is_paper_only(app, f"T{ug._MAX_PROPOSERS + 49}") is True
        assert ug._is_paper_only(app, "never-staged") is False
        assert ug._is_paper_only({}, "T1") is False, "no table is not a paper-only ticket"


# ── the real engine, on a live bot ──────────────────────────────────────────

@pytest.fixture()
def _quiet(monkeypatch):
    monkeypatch.setattr("bot.utils.website_sync.sync_in_background", lambda *a, **k: None)


def _member() -> str:
    return str(660000000 + uuid.uuid4().int % 10**6)


def _real_handler(*ids, live=False):
    return FakeHandler(users={i: {"authorized": True, "role": "trader"} for i in ids},
                       live=live)


@pytest.mark.usefixtures("_quiet", "suspended_file", "env_live")
class TestOnALiveBot:
    async def test_a_member_s_paper_ticket_fills_their_practice_book(self, tmp_path):
        engine, _idea = _confirming_engine(tmp_path)
        engine.market_price = AsyncMock(return_value=71.0)
        who = _member()
        assert engine.confirm_is_practice(who) is True, "LIVE_ADMIN_ONLY: a member is paper"
        async with gateway_client(engine, _real_handler(who)) as c:
            r = await _propose(c, telegram_id=who, paper_only=True)
            assert r.status == 200, await r.text()
            ticket = (await r.json())["pending_trade"]
            assert ticket["paper_only"] is True and ticket["mode"] == "PAPER"
            with patch("bot.core.engine.get_exchange_position_count",
                       new=AsyncMock(return_value=0)), \
                 patch("bot.core.engine.invalidate_position_count_cache"):
                r = await _confirm(c, ticket["trade_id"], tg=who)
            assert r.status == 200, await r.text()
            body = await r.json()
        assert body["paper_only"] is True and body["practice"] is True
        engine.live_executor.execute.assert_not_awaited()
        book = engine.user_portfolios.get(who)
        assert body["placed"] is True, body
        assert len(book.open_positions) == 1
        assert book.open_positions[0].asset.startswith("SOL")
        assert not engine.portfolio.open_positions, "the operator's book did not move"

    async def test_the_operator_s_paper_ticket_is_refused_at_the_first_door(self, tmp_path):
        engine, _idea = _confirming_engine(tmp_path)
        assert engine.confirm_is_practice(OPERATOR) is False, "the operator's confirm is live"
        before = set(engine._pending_ideas)
        async with gateway_client(engine, _real_handler(OPERATOR, live=True)) as c:
            r = await _propose(c, telegram_id=OPERATOR, paper_only=True)
            assert r.status == 409
            assert (await r.json())["error"] == "paper_only_not_paper"
        assert set(engine._pending_ideas) == before
        engine.live_executor.execute.assert_not_awaited()
