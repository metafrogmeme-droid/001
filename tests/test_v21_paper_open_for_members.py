"""Everyone who may trade opens a v2.1 signal on PAPER; LIVE stays an admin's.

The owner's ask of 19 December 2026: ``/v21open`` and ``/v21trade`` were
admin only at the command guard (``@guard("admin")``) and again in the branch
(``admin is not True``), so a regular user saw the v2.1 board with no way to
open anything on it, a paper trade included. The door now asks one rule,
``v21_open.card_refusal``:

* PAPER, a practice fill on the caller's own paper book, is drawn for anyone
  the door admits: the ``trade`` permission (``paper`` and ``trader``), in a
  private chat, with ``V21_OPEN_ENABLED`` set;
* LIVE is drawn and placed only for an admin who holds the live permission,
  asked at the board, at the draw and again at the moment of placing.

Whether a confirm is paper is still the engine's one reading
(``confirm_is_practice``): a self-admitted account, anyone after
``/golive OFF``, and anyone who is not an operator on a live engine while
``LIVE_ADMIN_ONLY`` stands. A member whose confirm would NOT be paper (the
rule switched off) gets no card at all, so this door never places a live
order for them. The card's mode rides to the engine (``expect_live=False``),
which refuses a paper card whose confirm would land live.

Both arms of each rule are driven. The last class goes through the real
``engine.confirm_trade``: the fill lands on the member's own practice book
and the venue is never called.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.config import RUNTIME
from bot.core import v21_open
from bot.core.practice_fill import PRACTICE_FILL
from bot.core.v21 import cards as v21_cards
from bot.core.v21 import feed as v21_feed
from bot.core.v21_trade import cards as trade_cards
from bot.core.v21_trade import desk as trade_desk
from bot.nlp.button_actions import required_permission
from bot.utils.user_store import ROLE_PERMISSIONS, SELF_ADMISSION_BY
from tests.test_a_live_decision_is_recorded_as_live import _confirming_engine
from tests.test_live_off_is_paper_and_live_is_the_operators import (  # noqa: F401
    _restore_config,
    env_live,
    suspended_file,
)
from tests.test_v21_open_in_telegram import (  # noqa: F401
    ADMIN,
    NOW,
    TRADER,
    VIEWER,
    _board,
    _card_ids,
    _confirm,
    _open,
    _plain,
    _quiet,
    _run,
    beside,
    edits,
    handler,
    keyboard,
    keyboard_of,
    reading,
    replies,
    row,
    tapped,
    typed,
)

PAPER = "4004"          # let itself in through PAPER_AUTO_ACCEPT: role `paper`
PAPER_BUTTONS = [("📝 Paper BTC LONG", "v21o:o:BTC"), ("📝 Paper ETH SHORT", "v21o:o:ETH")]


@pytest.fixture()
def members(handler, monkeypatch):  # noqa: F811
    """The board's handler with the flag on and a self-admitted paper user
    beside the trader and the viewer the fixture already holds."""
    monkeypatch.setenv(v21_open.FLAG, "1")
    assert handler.users.authorize(PAPER, role="paper", by=SELF_ADMISSION_BY)
    assert handler.users.get(PAPER)["role"] == "paper"
    return handler


# ── the one rule ────────────────────────────────────────────────────────────

class TestTheRule:
    def test_a_paper_card_is_refused_to_nobody(self):
        for admin in (True, False, None):
            assert v21_open.card_refusal("PAPER", admin=admin, may_trade_live=None) is None

    def test_a_live_card_needs_a_real_admin_and_the_live_permission(self):
        assert v21_open.card_refusal("LIVE", admin=True, may_trade_live=True) is None
        for admin in (False, None, 1, "yes", MagicMock()):
            assert v21_open.card_refusal("LIVE", admin=admin, may_trade_live=True) == \
                v21_open.MEMBER_LIVE_TEXT, repr(admin)
        for may in (False, None, 1, "yes", MagicMock()):
            assert v21_open.card_refusal("LIVE", admin=True, may_trade_live=may) == \
                v21_open.LIVE_NOT_PERMITTED_TEXT, repr(may)

    def test_no_mode_is_a_refusal_for_everyone(self):
        for mode in (None, "", "paper", "live", "DEMO"):
            for admin in (True, False):
                assert v21_open.card_refusal(mode, admin=admin, may_trade_live=True) == \
                    v21_open.NEITHER_TEXT, (mode, admin)

    def test_the_button_and_the_footer_say_the_mode(self):
        btc = row()
        assert v21_open.open_label(btc, "PAPER") == "📝 Paper BTC LONG"
        assert v21_open.open_label(btc, "LIVE") == "Open BTC LONG"
        assert v21_open.board_footer("PAPER") == v21_open.PAPER_FOOTER
        assert v21_open.board_footer("LIVE") == v21_open.ADMIN_FOOTER
        assert "paper book" in _plain(v21_open.PAPER_FOOTER)
        assert "Nothing reaches the exchange" in _plain(v21_open.PAPER_FOOTER)

    def test_the_permission_is_trade_and_who_holds_it(self):
        """The command and its taps ask `trade`: `paper` and `trader` hold it,
        `viewer` and `pending` do not, and no role but admin holds `admin`."""
        from bot.skills.telegram_handler import TelegramHandler
        from tests.command_guards import command_guards
        guards = command_guards()
        assert guards["_cmd_v21open"] == "trade" and guards["_cmd_v21trade"] == "trade"
        assert TelegramHandler._cmd_v21open.__wrapped__.__name__ == "_cmd_v21open"
        assert required_permission("v21o:o:BTC") == "trade"
        assert required_permission("v21o:y:abcd2345") == "trade"
        # The admin desk's ticket buttons stay an admin's.
        assert required_permission("v21t:ok:aaaaaaaa") == "admin"
        for role in ("paper", "trader"):
            assert "trade" in ROLE_PERMISSIONS[role]
            assert "admin" not in ROLE_PERMISSIONS[role]
        for role in ("viewer", "pending"):
            assert "trade" not in ROLE_PERMISSIONS[role]


# ── the board ───────────────────────────────────────────────────────────────

class TestTheBoardForAMember:
    def test_a_self_admitted_paper_user_sees_paper_buttons(self, members):
        """No live flag, no suspension: a self-admitted account's confirms are
        practice whatever the bot's mode."""
        update = _run(_board(members, who=PAPER))
        assert keyboard(update) == PAPER_BUTTONS
        text = replies(update)[0]
        assert text.rstrip().endswith(v21_open.PAPER_FOOTER)
        assert v21_cards.PLACES_NOTHING not in text and v21_open.ADMIN_FOOTER not in text
        # the rest of the board is the board
        assert text.replace(v21_open.PAPER_FOOTER, v21_cards.PLACES_NOTHING) == \
            v21_cards.render_board(members._snap, NOW)

    @pytest.mark.usefixtures("suspended_file")
    def test_a_trader_sees_paper_buttons_while_live_is_off(self, members):
        RUNTIME.set_live_suspended(True)
        update = _run(_board(members, who=TRADER))
        assert keyboard(update) == PAPER_BUTTONS
        assert replies(update)[0].rstrip().endswith(v21_open.PAPER_FOOTER)

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_on_a_live_bot_a_trader_gets_paper_and_the_admin_gets_live(self, members):
        """LIVE_ADMIN_ONLY (default on): one board, two callers, two modes."""
        assert keyboard(_run(_board(members, who=TRADER))) == PAPER_BUTTONS
        admin = _run(_board(members))
        assert keyboard(admin) == [("Open BTC LONG", "v21o:o:BTC"),
                                   ("Open ETH SHORT", "v21o:o:ETH")]
        assert replies(admin)[0].rstrip().endswith(v21_open.ADMIN_FOOTER)

    @pytest.mark.usefixtures("suspended_file", "env_live", "members_may_trade_live")
    def test_a_member_whose_confirm_would_be_live_has_no_button(self, members):
        """LIVE_ADMIN_ONLY switched off: a trader's confirm is no longer a
        paper fill, and this door draws no LIVE card for anyone but an admin."""
        assert v21_open.mode_for(members.engine, TRADER) == "LIVE"
        update = _run(_board(members, who=TRADER))
        assert keyboard(update) == []
        assert replies(update)[0].rstrip().endswith(v21_open.MEMBER_LIVE_TEXT)
        assert "Tap" not in _plain(replies(update)[0]).rsplit("\n", 1)[-1]
        # the self-admitted account beside them is still practice
        assert keyboard(_run(_board(members, who=PAPER))) == PAPER_BUTTONS

    def test_a_trader_whose_confirm_would_place_nothing_is_told_so(self, members):
        """Neither live nor paper (a paper-only bot, a vouched trader, no
        opt-in): the engine's confirm would place nothing, so no button."""
        assert v21_open.mode_for(members.engine, TRADER) is None
        update = _run(_board(members, who=TRADER))
        assert keyboard(update) == []
        assert replies(update)[0].rstrip().endswith(v21_open.NEITHER_TEXT)

    def test_in_a_group_nobody_gets_a_button(self, members):
        for who in (PAPER, TRADER, ADMIN):
            update = _run(_board(members, who=who, private=False))
            assert keyboard(update) == []
            assert v21_cards.PLACES_NOTHING in replies(update)[0]

    def test_off_nobody_gets_a_button(self, members, monkeypatch):
        monkeypatch.delenv(v21_open.FLAG, raising=False)
        update = _run(_board(members, who=PAPER))
        assert replies(update) == [v21_cards.render_board(members._snap, NOW)]
        assert keyboard(update) == []

    def test_a_viewer_gets_none_beside_a_paper_user_who_does(self, members):
        assert keyboard(_run(_board(members, who=VIEWER))) == []
        assert keyboard(_run(_board(members, who=PAPER))) == PAPER_BUTTONS

    def test_a_store_that_cannot_answer_offers_no_button(self, members, monkeypatch):
        monkeypatch.setattr(members.users, "has_permission",
                            MagicMock(side_effect=OSError("store is down")))
        assert keyboard(_run(_board(members, who=PAPER))) == []
        monkeypatch.setattr(members.users, "has_permission", MagicMock(return_value="yes"))
        assert keyboard(_run(_board(members, who=PAPER))) == [], "truthy is not True"


# ── /v21open and the card ───────────────────────────────────────────────────

class TestTheCardForAMember:
    def test_a_paper_user_gets_a_paper_card(self, members):
        update = _run(_open(members, who=PAPER))
        _card_ids(update)
        text = _plain(replies(update)[-1])
        assert text.startswith("v2.1 Open · PAPER")
        assert "Needs your OK: open LONG BTC at the market, PAPER." in text
        assert "a position on your paper book; nothing reaches the exchange" in text
        card = next(iter(v21_open.book_for(members.engine)._cards.values()))
        assert card.owner == PAPER and card.mode == "PAPER"

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_on_a_live_bot_a_trader_s_card_is_paper(self, members):
        update = _run(_open(members, who=TRADER))
        _card_ids(update)
        assert _plain(replies(update)[-1]).startswith("v2.1 Open · PAPER")

    @pytest.mark.usefixtures("suspended_file", "env_live", "members_may_trade_live")
    def test_a_member_whose_confirm_would_be_live_gets_no_card(self, members):
        update = _run(_open(members, who=TRADER))
        assert keyboard(update) == []
        assert replies(update)[-1] == v21_open.MEMBER_LIVE_TEXT
        assert not v21_open.book_for(members.engine)._cards
        # ... and the admin still does: the refusal is the caller's, not the mode's
        assert _plain(replies(_run(_open(members)))[-1]).startswith("v2.1 Open · LIVE")

    def test_a_viewer_is_refused_by_the_guard_and_no_card_is_drawn(self, members):
        update = _run(_open(members, who=VIEWER))
        assert keyboard(update) == []
        assert not any("Needs your OK" in r for r in replies(update))
        assert not v21_open.book_for(members.engine)._cards

    def test_a_group_is_refused_for_a_member_too(self, members):
        update = _run(_open(members, who=PAPER, private=False))
        assert keyboard(update) == []
        assert replies(update)[-1] == v21_open.PRIVATE_ONLY_TEXT

    def test_off_it_says_so(self, members, monkeypatch):
        monkeypatch.delenv(v21_open.FLAG, raising=False)
        update = _run(_open(members, who=PAPER))
        assert replies(update)[-1] == v21_open.OFF_TEXT and keyboard(update) == []

    def test_the_board_button_draws_the_same_paper_card(self, members):
        update, _ = tapped(PAPER, "v21o:o:ETH")
        _run(members._handle_callback(update, MagicMock()))
        said = beside(update)
        assert said and _plain(said[-1]).startswith("v2.1 Open · PAPER")
        assert "Needs your OK: open SHORT ETH" in _plain(said[-1])
        buttons = keyboard_of(update.callback_query.message.reply_text.call_args)
        assert [label for label, _ in buttons] == ["✅ Confirm", "Cancel"]


# ── Confirm ─────────────────────────────────────────────────────────────────

class TestAMembersConfirm:
    def test_it_reaches_the_engine_as_a_paper_confirm_of_their_own(self, members):
        ok, _ = _card_ids(_run(_open(members, who=PAPER)))
        update = _confirm(members, ok, who=PAPER)
        members.engine.confirm_trade.assert_awaited_once()
        call = members.engine.confirm_trade.await_args
        assert call.args[0] == f"TI-{ok.rsplit(':', 1)[1]}"
        assert call.kwargs == {"user_id": PAPER, "expect_live": False}
        assert _plain(edits(update)[-1]).startswith("Allowed: within your limits")

    def test_nobody_else_can_press_a_member_s_card(self, members):
        ok, _ = _card_ids(_run(_open(members, who=PAPER)))
        for other in (TRADER, ADMIN):
            update = _confirm(members, ok, who=other)
            members.engine.confirm_trade.assert_not_awaited()
            assert _plain(beside(update)[-1]).startswith("Blocked by your rule: ")
        _confirm(members, ok, who=PAPER)
        members.engine.confirm_trade.assert_awaited_once()

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_a_member_cannot_press_an_admin_s_live_card(self, members):
        ok, _ = _card_ids(_run(_open(members)))
        _confirm(members, ok, who=TRADER)
        _confirm(members, ok, who=PAPER)
        members.engine.confirm_trade.assert_not_awaited()

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_a_mode_that_turned_live_since_the_card_places_nothing(self, members):
        """A trader draws a PAPER card on a live bot; LIVE_ADMIN_ONLY is then
        switched off. The re-read at the tap finds LIVE: no card, no order."""
        from bot.config import CONFIG
        ok, _ = _card_ids(_run(_open(members, who=TRADER)))
        old = CONFIG.live_admin_only
        object.__setattr__(CONFIG, "live_admin_only", False)
        try:
            update = _confirm(members, ok, who=TRADER)
        finally:
            object.__setattr__(CONFIG, "live_admin_only", old)
        members.engine.confirm_trade.assert_not_awaited()
        assert edits(update)[-1] == v21_open.MEMBER_LIVE_TEXT
        assert not v21_open.book_for(members.engine)._cards

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_a_live_card_in_a_member_s_hands_is_refused_at_the_moment_of_placing(
            self, members):
        """The last check before the engine, driven alone: whatever drew it, a
        LIVE card is not placed for someone who is not an admin. The admin's
        own LIVE card on the same path is placed."""
        update, _ = tapped(TRADER, "v21o:y:abcd2345")
        _run(_open(members))
        live = next(iter(v21_open.book_for(members.engine)._cards.values()))
        assert live.mode == "LIVE"
        import dataclasses
        forged = dataclasses.replace(live, owner=TRADER)
        _run(members._v21open_place(update, forged))
        members.engine.confirm_trade.assert_not_awaited()
        assert edits(update)[-1] == v21_open.MEMBER_LIVE_TEXT

        update, _ = tapped(ADMIN, "v21o:y:abcd2345")
        _run(members._v21open_place(update, live))
        members.engine.confirm_trade.assert_awaited_once()
        assert members.engine.confirm_trade.await_args.kwargs == {
            "user_id": ADMIN, "expect_live": True}

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_an_admin_without_the_live_permission_is_still_refused_there(self, members):
        _run(_open(members))
        live = next(iter(v21_open.book_for(members.engine)._cards.values()))
        assert members.users.set_live_trading(ADMIN, False)
        update, _ = tapped(ADMIN, "v21o:y:abcd2345")
        _run(members._v21open_place(update, live))
        members.engine.confirm_trade.assert_not_awaited()
        assert edits(update)[-1] == v21_open.LIVE_NOT_PERMITTED_TEXT


# ── /v21trade for someone who is not an admin ───────────────────────────────

class TestV21TradeForAMember:
    @pytest.fixture()
    def no_desk(self, monkeypatch):
        """The admin desk, armed to fail the test if anything asks it."""
        def _never(*a, **k):
            raise AssertionError("the admin desk was asked for a caller who is not an admin")
        for name in ("desk_for", "status", "engage_kill", "release_kill",
                     "propose_close", "propose_entry", "confirm", "discard"):
            monkeypatch.setattr(trade_desk, name, _never)

    def _typed(self, who, *args, private=True):
        update, ctx = typed(who, "v21trade", *args, private=private)
        return update, ctx

    def test_a_market_draws_the_paper_card_of_v21_open(self, members, no_desk):
        update, ctx = self._typed(PAPER, "BTC")
        _run(members._cmd_v21trade(update, ctx))
        _card_ids(update)
        assert _plain(replies(update)[-1]).startswith("v2.1 Open · PAPER")
        card = next(iter(v21_open.book_for(members.engine)._cards.values()))
        assert card.owner == PAPER and card.mode == "PAPER"

    def test_its_confirm_is_the_engine_s_paper_confirm(self, members, no_desk):
        update, ctx = self._typed(PAPER, "BTC")
        _run(members._cmd_v21trade(update, ctx))
        ok, _ = _card_ids(update)
        assert ok.startswith("v21o:"), "the card is v2.1 Open's, not a desk ticket"
        _confirm(members, ok, who=PAPER)
        assert members.engine.confirm_trade.await_args.kwargs == {
            "user_id": PAPER, "expect_live": False}

    @pytest.mark.parametrize("args", [("kill",), ("resume",), ("close", "BTC")])
    def test_the_controls_stay_an_admin_s(self, members, no_desk, args):
        for who in (PAPER, TRADER):
            update, ctx = self._typed(who, *args)
            _run(members._cmd_v21trade(update, ctx))
            assert replies(update) == [trade_cards.ADMIN_ONLY_TEXT]
            assert keyboard(update) == []
        assert not v21_open.book_for(members.engine)._cards

    def test_with_the_open_flag_off_a_market_says_so(self, members, no_desk, monkeypatch):
        monkeypatch.delenv(v21_open.FLAG, raising=False)
        update, ctx = self._typed(PAPER, "BTC")
        _run(members._cmd_v21trade(update, ctx))
        assert replies(update) == [v21_open.OFF_TEXT] and keyboard(update) == []

    def test_a_group_is_refused_before_anything_else(self, members, no_desk):
        update, ctx = self._typed(PAPER, "BTC", private=False)
        _run(members._cmd_v21trade(update, ctx))
        assert replies(update) == [trade_cards.PRIVATE_ONLY_TEXT]

    def test_a_viewer_is_refused_at_the_guard(self, members, no_desk):
        update, ctx = self._typed(VIEWER, "BTC")
        _run(members._cmd_v21trade(update, ctx))
        assert keyboard(update) == []
        assert not any("Needs your OK" in r for r in replies(update))
        assert not v21_open.book_for(members.engine)._cards

    def test_a_desk_ticket_s_button_is_refused_to_a_member_by_the_role_gate(
            self, members, no_desk):
        update, _ = tapped(PAPER, "v21t:ok:aaaaaaaa")
        _run(members._handle_callback(update, MagicMock()))
        assert "cannot perform this action" in _plain(edits(update)[-1])


# ── through the real confirm ────────────────────────────────────────────────

@pytest.mark.usefixtures("_quiet")
class TestThroughTheRealConfirm:
    """The door over the real ``engine.confirm_trade`` on a LIVE engine, with
    only the venue, the compliance mint and the sync faked: the member's fill
    lands on their own practice book and the venue is never called."""

    def _desk(self, tmp_path, monkeypatch, *, role):
        from bot.skills.telegram_handler import TelegramHandler
        engine, idea = _confirming_engine(tmp_path)
        engine._drop_pending_idea(idea.id)
        engine._pending_atr.pop(idea.id, None)
        held = TelegramHandler(engine)
        held.users.seed_admin(ADMIN)
        who = str(880000000 + abs(hash(str(tmp_path))) % 10**6)
        by = SELF_ADMISSION_BY if role == "paper" else ADMIN
        assert held.users.authorize(who, role=role, by=by)
        snap = reading(row("ETHUSDT", side="short", trend="down", trend_multiplier="1.0",
                           atr="35", close="3500.0"))
        monkeypatch.setattr(v21_feed, "held_snapshot", lambda holder: snap)
        monkeypatch.setattr(v21_feed, "wall_clock_ms", lambda: NOW)
        monkeypatch.setattr(v21_feed, "feed_started", lambda holder: True)
        monkeypatch.setattr(v21_open, "_clock", lambda: 1000.0)
        engine.market_price = AsyncMock(return_value=3500.0)
        engine.live_executor.futures_market_listed = AsyncMock(return_value=True)
        monkeypatch.setenv(v21_open.FLAG, "1")
        return held, engine, who

    def _open_and_confirm(self, held, who):
        update = _run(_open(held, who=who, market="ETH"))
        ok, _ = _card_ids(update)
        with patch("bot.core.engine.get_exchange_position_count",
                   new=AsyncMock(return_value=0)), \
             patch("bot.core.engine.invalidate_position_count_cache"):
            tap = _confirm(held, ok, who=who)
        return _plain(replies(update)[-1]), _plain(edits(tap)[-1])

    @pytest.mark.parametrize("role", ["paper", "trader"])
    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_a_member_s_open_fills_their_practice_book_and_no_venue(
            self, tmp_path, monkeypatch, role):
        held, engine, who = self._desk(tmp_path, monkeypatch, role=role)
        operator_before = len(engine.user_portfolios.get(ADMIN).open_positions)
        card, said = self._open_and_confirm(held, who)
        assert card.startswith("v2.1 Open · PAPER"), card
        assert said.startswith("Allowed: within your limits"), said
        assert "PRACTICE" in said or "[PAPER]" in said, said
        engine.live_executor.execute.assert_not_awaited()
        book = engine.user_portfolios.get(who)
        assert len(book.open_positions) == 1
        position = book.open_positions[0]
        # A self-admitted account's row carries the practice label; a vouched
        # trader's paper fill on a live bot is the plain paper row.
        assert position.fill_label == (PRACTICE_FILL if role == "paper" else "")
        assert position.asset.startswith("ETH")
        # nobody else's book moved
        assert len(engine.user_portfolios.get(ADMIN).open_positions) == operator_before
        assert not engine.portfolio.open_positions
        assert not engine._pending_ideas, "the spent card took its idea back"

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_the_engine_refuses_a_paper_card_whose_confirm_would_be_live(
            self, tmp_path, monkeypatch):
        """The engine's own mode check, behind the door's: a PAPER card staged
        for the operator, whose confirm on this live engine is LIVE."""
        import dataclasses
        held, engine, who = self._desk(tmp_path, monkeypatch, role="trader")
        _run(_open(held, who=who, market="ETH"))
        paper = next(iter(v21_open.book_for(engine)._cards.values()))
        assert paper.mode == "PAPER"
        forged = dataclasses.replace(paper, owner=ADMIN)
        idea_id = v21_open.stage(engine, forged)
        with patch("bot.core.engine.get_exchange_position_count",
                   new=AsyncMock(return_value=0)), \
             patch("bot.core.engine.invalidate_position_count_cache"):
            result = _run(engine.confirm_trade(idea_id, user_id=ADMIN, expect_live=False))
        assert "drawn PAPER" in result and "Nothing was placed" in result, result
        engine.live_executor.execute.assert_not_awaited()
        assert not engine.user_portfolios.get(ADMIN).open_positions
