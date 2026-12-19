"""A flat practice book locked on drawdown has a way out, and only that book.

The owner's report of 19 December 2026, from production: a practice book
with a $9,342.59 balance, a $10,777.40 ``peak_equity`` and no open position.
13.3% under the peak against a 10% cap, so every practice confirm tripped
the practice breaker (``circuit_trip_cause: "drawdown"``) before anything
opened. Nothing its owner could do closed it: the book's high-water mark
only rises, the self-admitted role does not hold ``reset``, a vouched
trader's ``/reset`` is refused while per-user live is off, and the
operator's reset re-seeded the LIVE peak and the person peak but not the
paper book's own, so it re-tripped on the next confirm.

What is driven here, each with its other arm:

* ``PortfolioTracker.rebaseline_peak_when_flat`` moves the mark on a flat
  book and refuses with a position open;
* ``RiskEngine.clear_drawdown_trip`` closes a drawdown trip and keeps every
  other cause (the operator's halt above all);
* ``practice_reset.rebaseline`` through the real ``engine.confirm_trade`` on
  a LIVE engine: the production figures refuse before and fill after, on
  the caller's own practice book, with the shared engine, the operator's
  book and another member's book as they were;
* the operator's ``/reset`` holds for a flat practice book now;
* ``/paper_reset`` in Telegram for ``paper`` and ``trader``, refused to a
  viewer, deaf to arguments;
* the gateway's ``/paper/book`` and ``/paper/reset``.
"""
from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, patch

import pytest

from bot.core import practice_reset
from bot.risk.person_peak import get_person_peak_store
from bot.risk.portfolio import PortfolioTracker
from bot.risk.risk_engine import RiskEngine
from bot.utils.models import Direction, TradeExecution
from bot.utils.user_store import ROLE_PERMISSIONS, SELF_ADMISSION_BY
from bot.web import user_gateway as ug
from tests.test_a_live_decision_is_recorded_as_live import _confirming_engine
from tests.test_live_off_is_paper_and_live_is_the_operators import (  # noqa: F401
    OPERATOR,
    _restore_config,
    env_live,
    suspended_file,
)
from tests.test_v21_open_in_telegram import _run, replies, typed
from tests.test_web_gateway import HDRS, SECRET, FakeHandler, gateway_client

BALANCE = 9342.59       # the production book
OLD_PEAK = 10777.40     # 13.3% above it; the cap is 10%


def _uid() -> str:
    """A fresh person per test: practice books and person peaks live under
    data/, and a shared id would carry one test's book into the next."""
    return str(770000000 + uuid.uuid4().int % 10**6)


def _position(asset: str = "BTC/USDT") -> TradeExecution:
    return TradeExecution(
        trade_id=f"T-{uuid.uuid4().hex[:8]}", asset=asset, direction=Direction.LONG,
        entry_price=100.0, quantity=1.0, stop_loss=95.0, take_profit=110.0)


def _lock(engine, uid, *, with_person_peak: bool = True):
    """Put ``uid``'s practice book in the production state and return it."""
    book = engine.user_portfolios.get(uid)
    book.balance = BALANCE
    book._peak_equity = OLD_PEAK
    if with_person_peak:
        # The tighten-only person peak remembers the same old high.
        get_person_peak_store().observe(f"practice:{uid}", OLD_PEAK)
    return book


def _rearm(engine, idea):
    engine._pending_ideas[idea.id] = idea
    engine._pending_atr[idea.id] = 500.0
    engine._cooldown_until = 0.0


def _confirm(engine, idea, uid):
    _rearm(engine, idea)
    with patch("bot.core.engine.get_exchange_position_count",
               new=AsyncMock(return_value=0)), \
         patch("bot.core.engine.invalidate_position_count_cache"):
        return _run(engine.confirm_trade(idea.id, user_id=uid))


@pytest.fixture()
def _quiet(monkeypatch):
    monkeypatch.setattr("bot.utils.website_sync.sync_in_background", lambda *a, **k: None)


# ── the book's own mark ─────────────────────────────────────────────────────

class TestTheBooksMark:
    def _book(self, tmp_path) -> PortfolioTracker:
        book = PortfolioTracker(initial_balance=10000.0,
                                state_file=str(tmp_path / "book.json"))
        book.balance = BALANCE
        book._peak_equity = OLD_PEAK
        return book

    def test_the_fixture_is_the_locked_state(self, tmp_path):
        """A fixture must be able to produce the state it names."""
        book = self._book(tmp_path)
        assert book.snapshot().current_drawdown_pct == pytest.approx(13.31, abs=0.01)
        assert book.snapshot().current_drawdown_pct > 10.0

    def test_flat_moves_the_mark_to_the_balance_and_keeps_the_rest(self, tmp_path):
        book = self._book(tmp_path)
        history_before = list(book._history)
        assert book.rebaseline_peak_when_flat() == (OLD_PEAK, BALANCE)
        assert book._peak_equity == BALANCE
        assert book.balance == BALANCE, "a re-baseline is not a refill"
        assert book.snapshot().current_drawdown_pct == 0.0
        assert list(book._history) == history_before

    def test_the_move_is_persisted(self, tmp_path):
        book = self._book(tmp_path)
        book.rebaseline_peak_when_flat()
        # No explicit balance: a restart, which reads the file.
        again = PortfolioTracker(state_file=str(tmp_path / "book.json"))
        assert again._peak_equity == pytest.approx(BALANCE)
        assert again.balance == pytest.approx(BALANCE)

    def test_with_a_position_open_nothing_moves(self, tmp_path):
        book = self._book(tmp_path)
        book._positions[_position().trade_id] = _position()
        assert book.rebaseline_peak_when_flat() is None
        assert book._peak_equity == OLD_PEAK
        assert book.balance == BALANCE


# ── the breaker: a drawdown trip, and only that ─────────────────────────────

class TestOnlyADrawdownTripIsCleared:
    def _engine(self, tmp_path) -> RiskEngine:
        book = PortfolioTracker(initial_balance=10000.0,
                                state_file=str(tmp_path / "book.json"))
        return RiskEngine(book, state_file=str(tmp_path / "risk.json"))

    def test_a_drawdown_trip_is_closed_and_saved(self, tmp_path):
        risk = self._engine(tmp_path)
        risk._trip_circuit_breaker("drawdown breach", cause="drawdown")
        assert risk.circuit_breaker_active and risk.circuit_trip_cause == "drawdown"
        assert risk.clear_drawdown_trip() == "cleared"
        assert risk.circuit_breaker_active is False
        assert risk.circuit_trip_cause == ""
        # A restart reads the closed breaker, not the tripped one.
        again = RiskEngine(risk._portfolio, state_file=str(tmp_path / "risk.json"))
        assert again.circuit_breaker_active is False

    @pytest.mark.parametrize("cause", ["manual", "streak", "daily_loss", "state_unreadable"])
    def test_every_other_cause_stands(self, tmp_path, cause):
        """The operator's halt reaches every per-user engine, and a member's
        own reset must not lift it; nor a streak or a daily-loss trip."""
        risk = self._engine(tmp_path)
        risk._consecutive_losses = 4
        risk._trip_circuit_breaker("held", cause=cause)
        assert risk.clear_drawdown_trip() == f"kept:{cause}"
        assert risk.circuit_breaker_active is True
        assert risk.circuit_trip_cause == cause
        assert risk.consecutive_losses == 4, "the streak is not this reset's"

    def test_an_operator_halt_is_a_manual_trip(self, tmp_path):
        risk = self._engine(tmp_path)
        risk.emergency_halt("operator kill switch")
        assert risk.clear_drawdown_trip() == "kept:manual"
        assert risk.circuit_breaker_active is True

    def test_nothing_open_is_said_as_that(self, tmp_path):
        risk = self._engine(tmp_path)
        assert risk.clear_drawdown_trip() == "not_tripped"
        assert risk.circuit_breaker_active is False

    def test_the_live_peak_and_the_daily_budget_are_not_touched(self, tmp_path):
        risk = self._engine(tmp_path)
        risk._live_equity_peak = 4321.0
        risk._last_live_equity = 4000.0
        risk._live_daily_pnl = -55.0
        risk._trip_circuit_breaker("drawdown breach", cause="drawdown")
        assert risk.clear_drawdown_trip() == "cleared"
        assert risk._live_equity_peak == 4321.0
        assert risk._last_live_equity == 4000.0
        assert risk._live_daily_pnl == -55.0


# ── through the real confirm, on a live engine ──────────────────────────────

@pytest.mark.usefixtures("_quiet", "suspended_file", "env_live")
class TestTheProductionLock:
    def test_it_refused_every_confirm_and_now_names_the_way_out(self, tmp_path):
        engine, idea = _confirming_engine(tmp_path)
        uid = _uid()
        book = _lock(engine, uid)
        for _ in range(2):
            out = _confirm(engine, idea, uid)
            assert out.startswith("Trade REJECTED"), out
            assert "/paper_reset" in out, out
        assert not book.open_positions
        risk = engine.practice_risk_for(uid)
        assert risk.circuit_breaker_active and risk.circuit_trip_cause == "drawdown"
        engine.live_executor.execute.assert_not_awaited()

    def test_after_the_rebaseline_the_next_paper_trade_fills(self, tmp_path):
        engine, idea = _confirming_engine(tmp_path)
        uid = _uid()
        book = _lock(engine, uid)
        assert _confirm(engine, idea, uid).startswith("Trade REJECTED")

        result = practice_reset.rebaseline(engine, uid)
        assert result.status == practice_reset.REBASELINED
        assert (result.peak_before_usd, result.peak_after_usd) == (OLD_PEAK, BALANCE)
        assert result.breaker == practice_reset.BREAKER_CLEARED
        assert result.person_peak == "reseeded"
        assert book.balance == BALANCE, "the losses stay on the record"
        assert engine.practice_risk_for(uid).circuit_breaker_active is False

        out = _confirm(engine, idea, uid)
        assert "REJECTED" not in out, out
        assert "/paper_reset" not in out
        assert len(book.open_positions) == 1
        assert engine.practice_risk_for(uid).circuit_breaker_active is False
        # Paper it stayed: the venue was never called.
        engine.live_executor.execute.assert_not_awaited()

    def test_without_the_person_peak_reseed_it_would_come_back(self, tmp_path):
        """The second mark: the person-level peak is tighten-only and remembers
        the old high. The fixture produces it, and the re-baseline forgets it."""
        engine, idea = _confirming_engine(tmp_path)
        uid = _uid()
        _lock(engine, uid)
        key = f"practice:{uid}"
        assert get_person_peak_store().peak(key) == pytest.approx(OLD_PEAK)
        practice_reset.rebaseline(engine, uid)
        seen = get_person_peak_store().peak(key)
        assert seen is None or seen <= BALANCE, seen

    def test_nothing_else_moves(self, tmp_path):
        """The shared engine, the operator's book, another member's book and
        that member's breaker are as they were."""
        engine, idea = _confirming_engine(tmp_path)
        uid, other = _uid(), _uid()
        _lock(engine, uid)
        other_book = _lock(engine, other)
        assert _confirm(engine, idea, other).startswith("Trade REJECTED")
        other_risk = engine.practice_risk_for(other)
        assert other_risk.circuit_breaker_active

        engine.risk.emergency_halt("operator halt")
        engine.risk._live_equity_peak = 61000.0
        operator_peak = engine.portfolio._peak_equity
        operator_balance = engine.portfolio.balance

        assert practice_reset.rebaseline(engine, uid).status == practice_reset.REBASELINED

        assert engine.risk.circuit_breaker_active is True, "the shared breaker"
        assert engine.risk.circuit_trip_cause == "manual"
        assert engine.risk._live_equity_peak == 61000.0
        assert engine.portfolio._peak_equity == operator_peak
        assert engine.portfolio.balance == operator_balance
        assert other_book._peak_equity == OLD_PEAK
        assert other_risk.circuit_breaker_active is True
        assert other_risk.circuit_trip_cause == "drawdown"
        # No live per-user engine was built for the caller either.
        assert uid not in engine._user_risk
        assert set(engine._user_risk) == {f"practice:{uid}", f"practice:{other}"}

    def test_with_a_position_open_it_refuses_and_changes_nothing(self, tmp_path):
        engine, idea = _confirming_engine(tmp_path)
        uid = _uid()
        book = _lock(engine, uid)
        assert _confirm(engine, idea, uid).startswith("Trade REJECTED")
        held = _position()
        book._positions[held.trade_id] = held

        result = practice_reset.rebaseline(engine, uid)
        assert result.status == practice_reset.NOT_FLAT
        assert result.open_positions == 1
        assert result.rebaselined is False
        assert book._peak_equity == OLD_PEAK
        assert engine.practice_risk_for(uid).circuit_breaker_active is True
        assert "1 open position" in practice_reset.card_text(result)
        # ...and the refusal does not offer a reset that would refuse.
        assert practice_reset.lock_hint(engine, uid) == ""

    def test_an_operator_halt_on_the_practice_engine_is_not_lifted(self, tmp_path):
        engine, idea = _confirming_engine(tmp_path)
        uid = _uid()
        _lock(engine, uid)
        risk = engine.practice_risk_for(uid)
        risk.emergency_halt("operator kill switch")

        result = practice_reset.rebaseline(engine, uid)
        assert result.status == practice_reset.REBASELINED
        assert result.breaker == "kept:manual"
        assert risk.circuit_breaker_active is True
        assert "still on" in practice_reset.card_text(result)
        assert _confirm(engine, idea, uid).startswith("Trade REJECTED")

    def test_the_operators_reset_holds_for_a_flat_practice_book_now(self, tmp_path):
        engine, idea = _confirming_engine(tmp_path)
        uid = _uid()
        book = _lock(engine, uid)
        assert _confirm(engine, idea, uid).startswith("Trade REJECTED")
        engine.reset_circuit_breaker_all()
        assert book._peak_equity == BALANCE
        out = _confirm(engine, idea, uid)
        assert "REJECTED" not in out, out
        assert len(book.open_positions) == 1

    def test_the_operators_reset_moves_no_mark_under_an_open_position(self, tmp_path):
        engine, idea = _confirming_engine(tmp_path)
        uid = _uid()
        book = _lock(engine, uid)
        assert _confirm(engine, idea, uid).startswith("Trade REJECTED")
        held = _position()
        book._positions[held.trade_id] = held
        engine.reset_circuit_breaker_all()
        assert book._peak_equity == OLD_PEAK

    def test_the_operators_reset_rebaselines_practice_engines_only(self, tmp_path):
        """A LIVE per-user engine open for drawdown: its user's paper book is
        not this reset's to move (the reset re-seeds the live peak itself)."""
        engine, _idea = _confirming_engine(tmp_path)
        uid = _uid()
        book = _lock(engine, uid, with_person_peak=False)
        live = engine._user_risk_engine(uid)
        assert uid in engine._user_risk
        live._trip_circuit_breaker("drawdown breach", cause="drawdown")
        engine._rebaseline_practice_book_before_reset(uid, live)
        assert book._peak_equity == OLD_PEAK
        # ...and the practice key, same book, same cause, does move it.
        practice = engine.practice_risk_for(uid)
        practice._trip_circuit_breaker("drawdown breach", cause="drawdown")
        engine._rebaseline_practice_book_before_reset(f"practice:{uid}", practice)
        assert book._peak_equity == BALANCE

    @pytest.mark.parametrize("cause", ["streak", "daily_loss", "manual", "state_unreadable"])
    def test_the_operators_reset_moves_the_mark_for_a_drawdown_trip_and_no_other(
            self, tmp_path, cause):
        """A practice breaker open for another reason is reset as it always
        was, and the book's mark stays: a drawdown mark is moved to undo a
        drawdown trip, not as a side effect of every reset."""
        engine, _idea = _confirming_engine(tmp_path)
        uid = _uid()
        book = _lock(engine, uid, with_person_peak=False)
        practice = engine.practice_risk_for(uid)
        practice._trip_circuit_breaker(f"{cause} trip", cause=cause)
        engine._rebaseline_practice_book_before_reset(f"practice:{uid}", practice)
        assert book._peak_equity == OLD_PEAK
        # ...and a breaker that is not open at all moves nothing either.
        practice.reset_circuit_breaker()
        assert not practice.circuit_breaker_active
        engine._rebaseline_practice_book_before_reset(f"practice:{uid}", practice)
        assert book._peak_equity == OLD_PEAK


# ── who has a book at all ───────────────────────────────────────────────────

class TestWhoseBook:
    @pytest.mark.parametrize("nobody", ["", "auto", None, 7, ["1"]])
    def test_no_person_has_no_book_and_the_engine_is_never_asked(self, nobody):
        class _Untouchable:
            def __getattr__(self, name):
                raise AssertionError(f"engine.{name} was read for {nobody!r}")
        assert practice_reset.rebaseline(_Untouchable(), nobody).status == practice_reset.NO_BOOK
        seen = practice_reset.read(_Untouchable(), nobody)
        assert seen.readable is False and seen.error == practice_reset.NO_BOOK
        assert practice_reset.lock_hint(_Untouchable(), nobody) == ""

    def test_a_book_that_cannot_be_read_is_said_as_that(self, tmp_path):
        engine, _idea = _confirming_engine(tmp_path)

        class _Broken:
            def get(self, uid):
                raise OSError("/srv/secret/path is not readable")
        engine.user_portfolios = _Broken()
        result = practice_reset.rebaseline(engine, "12345")
        assert result.status == practice_reset.UNREADABLE
        assert result.error == "OSError"
        card = practice_reset.card_text(result)
        assert "could not be read" in card and "OSError" in card
        assert "/srv/secret" not in card, "the class is named, never the message"
        seen = practice_reset.read(engine, "12345")
        assert seen.readable is False and seen.error == "OSError"
        payload = seen.book_payload()
        assert payload["flat"] is None and payload["can_rebaseline"] is False
        assert payload["balance_usd"] is None, "unreadable is never zero"

    def test_the_shared_engine_is_never_this_reset_s_breaker(self, tmp_path):
        """A host whose practice reading answers the shared engine: the book's
        mark moves, and the shared breaker is not asked to close."""
        engine, _idea = _confirming_engine(tmp_path)
        uid = _uid()
        _lock(engine, uid, with_person_peak=False)
        engine.risk._trip_circuit_breaker("drawdown breach", cause="drawdown")
        with patch.object(type(engine), "practice_risk_for", lambda self, u: self.risk):
            result = practice_reset.rebaseline(engine, uid)
        assert result.status == practice_reset.REBASELINED
        assert result.breaker == practice_reset.BREAKER_UNREAD
        assert engine.risk.circuit_breaker_active is True
        assert "could not be read" in practice_reset.card_text(result)

    def test_the_reading_names_the_lock_and_then_its_absence(self, tmp_path):
        engine, _idea = _confirming_engine(tmp_path)
        uid = _uid()
        _lock(engine, uid)
        seen = practice_reset.read(engine, uid)
        assert seen.readable and seen.book_is_flat is True
        assert seen.balance_usd == BALANCE and seen.peak_equity_usd == OLD_PEAK
        assert seen.drawdown_pct == pytest.approx(13.31, abs=0.01)
        assert seen.limit_pct is not None and seen.drawdown_pct > seen.limit_pct
        assert seen.drawdown_locked is True
        assert seen.book_payload()["can_rebaseline"] is True
        assert "/paper_reset" in practice_reset.lock_hint(engine, uid)

        practice_reset.rebaseline(engine, uid)
        after = practice_reset.read(engine, uid)
        assert after.drawdown_locked is False
        assert after.drawdown_pct == 0.0, "a measured zero, not an absent one"
        assert practice_reset.lock_hint(engine, uid) == ""


# ── Telegram: /paper_reset ──────────────────────────────────────────────────

ADMIN = "6307156912"


@pytest.fixture()
def desk(tmp_path):
    from bot.skills.telegram_handler import TelegramHandler
    engine, idea = _confirming_engine(tmp_path)
    held = TelegramHandler(engine)
    held.users.seed_admin(ADMIN)
    return held, engine, idea


def _member(held, role: str) -> str:
    who = _uid()
    by = SELF_ADMISSION_BY if role == "paper" else ADMIN
    assert held.users.authorize(who, role=role, by=by)
    return who


def _paper_reset(held, who, *args):
    update, ctx = typed(who, "paper_reset", *args)
    _run(held._cmd_paper_reset(update, ctx))
    return replies(update)


class TestThePaperResetCommand:
    def test_it_asks_the_permission_a_paper_trade_asks(self):
        from tests.command_guards import command_guards
        assert command_guards()["_cmd_paper_reset"] == "trade"
        for role in ("paper", "trader"):
            assert "trade" in ROLE_PERMISSIONS[role]
        # ...and the paper role did not gain the operator's reset to get it.
        assert "reset" not in ROLE_PERMISSIONS["paper"]
        for role in ("viewer", "pending"):
            assert "trade" not in ROLE_PERMISSIONS[role]

    @pytest.mark.parametrize("role", ["paper", "trader"])
    def test_a_member_clears_their_own_lock(self, desk, role):
        held, engine, _idea = desk
        who = _member(held, role)
        book = _lock(engine, who)
        engine.practice_risk_for(who)._trip_circuit_breaker("dd", cause="drawdown")
        said = _paper_reset(held, who)
        assert len(said) == 1 and "Paper book re-baselined" in said[0], said
        assert "$10,777.40" in said[0] and "$9,342.59" in said[0]
        assert "drawdown lock is cleared" in said[0]
        assert book._peak_equity == BALANCE
        assert engine.practice_risk_for(who).circuit_breaker_active is False

    def test_a_viewer_is_refused_and_their_book_is_untouched(self, desk):
        held, engine, _idea = desk
        who = _member(held, "viewer")
        book = _lock(engine, who, with_person_peak=False)
        said = _paper_reset(held, who)
        assert not any("re-baselined" in s for s in said), said
        assert book._peak_equity == OLD_PEAK

    def test_a_stranger_is_refused(self, desk):
        held, engine, _idea = desk
        who = _uid()
        book = _lock(engine, who, with_person_peak=False)
        said = _paper_reset(held, who)
        assert not any("re-baselined" in s for s in said), said
        assert book._peak_equity == OLD_PEAK

    def test_an_argument_names_nobody_else_s_book(self, desk):
        """`/paper_reset <someone>` acts on the caller's own book: nothing a
        person types reaches another book."""
        held, engine, _idea = desk
        me, them = _member(held, "paper"), _member(held, "paper")
        mine = _lock(engine, me)
        theirs = _lock(engine, them)
        _paper_reset(held, me, them, "all")
        assert mine._peak_equity == BALANCE
        assert theirs._peak_equity == OLD_PEAK

    def test_with_a_position_open_the_card_says_so(self, desk):
        held, engine, _idea = desk
        who = _member(held, "paper")
        book = _lock(engine, who)
        position = _position()
        book._positions[position.trade_id] = position
        said = _paper_reset(held, who)
        assert "not re-baselined" in said[0] and "1 open position" in said[0], said
        assert book._peak_equity == OLD_PEAK

    def test_a_member_s_reset_refusal_names_the_paper_door_when_locked(self, desk):
        """`/reset` is refused to a member while per-user live is off. It now
        says which reset IS theirs, and only when their book is in the state
        that reset clears."""
        held, engine, _idea = desk
        who = _member(held, "trader")
        update, ctx = typed(who, "reset")
        _run(held._cmd_reset(update, ctx))
        assert not any("/paper_reset" in s for s in replies(update)), replies(update)

        _lock(engine, who)
        update, ctx = typed(who, "reset")
        _run(held._cmd_reset(update, ctx))
        said = replies(update)
        assert len(said) == 2 and "/paper_reset" in said[1], said
        # The refusal changed nothing: the lock is still there to clear.
        assert engine.user_portfolios.get(who)._peak_equity == OLD_PEAK

    def test_the_command_is_registered_and_in_the_member_s_help(self):
        from bot.skills import command_catalog as cat
        user_commands = {c for _t, audience, items in cat.GROUPS
                         if audience == "user" for c, _d in items}
        assert "paper_reset" in user_commands


# ── the gateway: the website's two doors ────────────────────────────────────

def _handler_for(uid, *, perms=True):
    return FakeHandler(users={uid: {"authorized": True, "role": "paper"}}, perms=perms)


class TestTheGatewayDoors:
    async def test_the_book_reads_the_lock(self, monkeypatch, tmp_path):
        monkeypatch.setattr(ug, "_GATEWAY_SECRET", SECRET)
        engine, _idea = _confirming_engine(tmp_path)
        uid = _uid()
        _lock(engine, uid)
        async with gateway_client(engine, _handler_for(uid)) as c:
            r = await c.get("/paper/book", params={"telegram_id": uid}, headers=HDRS)
            assert r.status == 200
            book = (await r.json())["paper_book"]
        assert book["readable"] is True and book["flat"] is True
        assert book["balance_usd"] == BALANCE and book["peak_equity_usd"] == OLD_PEAK
        assert book["drawdown_locked"] is True and book["can_rebaseline"] is True

    async def test_the_reset_rebaselines_the_caller_s_book_only(self, monkeypatch, tmp_path):
        monkeypatch.setattr(ug, "_GATEWAY_SECRET", SECRET)
        engine, _idea = _confirming_engine(tmp_path)
        uid, other = _uid(), _uid()
        mine = _lock(engine, uid)
        theirs = _lock(engine, other)
        async with gateway_client(engine, _handler_for(uid)) as c:
            # A body that also names someone else is still the caller's own.
            r = await c.post("/paper/reset", headers=HDRS,
                             json={"telegram_id": uid, "user_id": other, "target": other})
            assert r.status == 200
            out = (await r.json())["paper_reset"]
        assert out["status"] == "rebaselined" and out["ok"] is True
        assert (out["peak_before_usd"], out["peak_after_usd"]) == (OLD_PEAK, BALANCE)
        assert mine._peak_equity == BALANCE
        assert theirs._peak_equity == OLD_PEAK

    async def test_not_flat_is_a_409_and_nothing_moves(self, monkeypatch, tmp_path):
        monkeypatch.setattr(ug, "_GATEWAY_SECRET", SECRET)
        engine, _idea = _confirming_engine(tmp_path)
        uid = _uid()
        book = _lock(engine, uid)
        position = _position()
        book._positions[position.trade_id] = position
        async with gateway_client(engine, _handler_for(uid)) as c:
            r = await c.post("/paper/reset", json={"telegram_id": uid}, headers=HDRS)
            assert r.status == 409
            assert (await r.json())["paper_reset"]["status"] == "not_flat"
        assert book._peak_equity == OLD_PEAK

    async def test_an_unreadable_book_is_a_503_never_a_flat_book(self, monkeypatch, tmp_path):
        monkeypatch.setattr(ug, "_GATEWAY_SECRET", SECRET)
        engine, _idea = _confirming_engine(tmp_path)
        uid = _uid()

        class _Broken:
            def get(self, who):
                raise OSError("disk")
        engine.user_portfolios = _Broken()
        async with gateway_client(engine, _handler_for(uid)) as c:
            r = await c.get("/paper/book", params={"telegram_id": uid}, headers=HDRS)
            assert r.status == 503
            assert (await r.json()) == {"error": "paper_book_unreadable", "detail": "OSError"}
            r = await c.post("/paper/reset", json={"telegram_id": uid}, headers=HDRS)
            assert r.status == 503
            assert (await r.json())["paper_reset"]["status"] == "unreadable"

    async def test_no_secret_no_door(self, monkeypatch, tmp_path):
        monkeypatch.setattr(ug, "_GATEWAY_SECRET", SECRET)
        engine, _idea = _confirming_engine(tmp_path)
        uid = _uid()
        book = _lock(engine, uid)
        async with gateway_client(engine, _handler_for(uid)) as c:
            r = await c.post("/paper/reset", json={"telegram_id": uid})
            assert r.status in (401, 403)
            r = await c.get("/paper/book", params={"telegram_id": uid})
            assert r.status in (401, 403)
        assert book._peak_equity == OLD_PEAK

    async def test_without_the_trade_permission_the_reset_is_refused(self, monkeypatch, tmp_path):
        monkeypatch.setattr(ug, "_GATEWAY_SECRET", SECRET)
        engine, _idea = _confirming_engine(tmp_path)
        uid = _uid()
        book = _lock(engine, uid)
        async with gateway_client(engine, _handler_for(uid, perms=False)) as c:
            r = await c.post("/paper/reset", json={"telegram_id": uid}, headers=HDRS)
            assert r.status == 403
        assert book._peak_equity == OLD_PEAK

    async def test_an_unknown_account_is_refused(self, monkeypatch, tmp_path):
        monkeypatch.setattr(ug, "_GATEWAY_SECRET", SECRET)
        engine, _idea = _confirming_engine(tmp_path)
        uid, stranger = _uid(), _uid()
        book = _lock(engine, stranger, with_person_peak=False)
        async with gateway_client(engine, _handler_for(uid)) as c:
            r = await c.post("/paper/reset", json={"telegram_id": ""}, headers=HDRS)
            assert r.status >= 400
        assert book._peak_equity == OLD_PEAK

    def test_the_operator_id_is_never_a_default(self):
        """`None` never means the operator: the handlers read the id off the
        request and hand that, and only that, to the reset."""
        import ast
        import inspect
        for fn in (ug.handle_paper_book, ug.handle_paper_reset):
            tree = ast.parse(inspect.getsource(fn))
            names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
            attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
            assert "tg_id" in names
            assert not ({"chat_id", "admin_ids", "_is_operator_user"} & (names | attrs))
        assert OPERATOR  # the fixture's operator is a real id, and unused here
