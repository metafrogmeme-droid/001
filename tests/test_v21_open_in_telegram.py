"""Open a v2.1 signal from Telegram: the board's Open buttons, ``/v21open``,
the card that asks for the OK, and the confirm that goes through the engine.

The owner asked for it on 7 December 2026: "We need to be able to open these
trades in telegram." It is off unless ``V21_OPEN_ENABLED`` is set. With it on,
an admin in a private chat sees an Open button on each board row that v2.1
itself would enter now and that Bitget lists as a USDT-M perpetual. A tap
draws a card. (Since 19 December 2026 everyone who may trade gets the PAPER
card of the same door; ``tests/test_v21_paper_open_for_members.py`` drives
that, and this file keeps the admin's.) Its Confirm hands one manual idea to ``engine.confirm_trade``,
the call the existing Confirm button makes, so every gate of that path is
asked: the risk re-check (MAX_POSITIONS, SYMBOL_EXPOSURE, MARGIN_RISK), the
compliance locks, the SIMULATION_MODE veto and the executor's own checks.
Whether the order is live or paper is the engine's one reading
(``confirm_is_practice`` and ``is_live``): live while ``/golive`` is armed,
paper while live is turned off (``/golive OFF``).

Both arms of every rule are driven: the refusal and the pass.
"""
from __future__ import annotations

import asyncio
import re
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.config import RUNTIME
from bot.core import v21_open
from bot.core.v21 import cards as v21_cards
from bot.core.v21 import feed as v21_feed
from bot.core.v21 import recipe, snapshot
from tests.test_a_live_decision_is_recorded_as_live import _confirming_engine
from tests.test_live_off_is_paper_and_live_is_the_operators import (  # noqa: F401
    _restore_config,
    _set,
    env_live,
    suspended_file,
)
from tests.test_telegram_commands import _make_handler, _make_update
from tests.test_v21_trade_desk import NOW, reading, row

ADMIN = "6307156912"      # seeded admin by `_make_handler`, the operator of `env_live`
TRADER = "2002"
VIEWER = "3003"
ON = {v21_open.FLAG: "1"}


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


# ── the flag ────────────────────────────────────────────────────────────────

class TestTheFlag:
    def test_off_unless_set(self):
        assert v21_open.flag_on({}) is False
        assert v21_open.flag_on(ON) is True

    @pytest.mark.parametrize("raw", ["0", "false", "yes", "on", "TRUE ", "", "2"])
    def test_only_one_and_true_turn_it_on(self, raw):
        assert v21_open.flag_on({v21_open.FLAG: raw}) is False

    @pytest.mark.parametrize("raw", ["1", "true", "True"])
    def test_one_and_true_do(self, raw):
        assert v21_open.flag_on({v21_open.FLAG: raw}) is True

    def test_the_process_environment_is_the_default_reading(self, monkeypatch):
        monkeypatch.delenv(v21_open.FLAG, raising=False)
        assert v21_open.flag_on() is False
        monkeypatch.setenv(v21_open.FLAG, "1")
        assert v21_open.flag_on() is True


# ── the stop is the nearer of 3 ATR and 8 % ─────────────────────────────────

class TestTheLevels:
    def test_three_atr_when_that_is_inside_eight_percent(self):
        lv = v21_open.levels("long", Decimal("100"), Decimal("2"))
        assert (lv.stop, lv.stop_basis) == (Decimal("94"), "3 ATR")
        assert lv.take_profit == Decimal("100") + recipe.TP_ATR_MULT * Decimal("2")

    def test_eight_percent_when_three_atr_is_wider(self):
        lv = v21_open.levels("long", Decimal("100"), Decimal("4"))
        assert (lv.stop, lv.stop_basis) == (Decimal("92"), "8%")
        assert lv.take_profit == Decimal("100") + recipe.TP_ATR_MULT * Decimal("4"), (
            "the cap is on the stop; the take-profit stays the recipe's multiple")

    def test_the_take_profit_reads_the_recipe_when_it_is_asked(self, monkeypatch):
        """The order this path places is priced from the recipe's one multiple,
        not from a number typed here."""
        monkeypatch.setattr(recipe, "TP_ATR_MULT", Decimal("7.5"))
        assert v21_open.levels("long", Decimal("100"), Decimal("2")).take_profit == Decimal("115")
        assert v21_open.levels("short", Decimal("100"), Decimal("2")).take_profit == Decimal("85")
        assert "(7.5 ATR)" in _plain(v21_open.card_text(_card()))

    def test_a_short_stop_is_above_the_entry_and_its_target_below(self):
        assert v21_open.levels("short", Decimal("100"), Decimal("2")).stop == Decimal("106")
        assert v21_open.levels("short", Decimal("100"), Decimal("2")).take_profit == (
            Decimal("100") - recipe.TP_ATR_MULT * Decimal("2"))
        capped = v21_open.levels("short", Decimal("100"), Decimal("4"))
        assert (capped.stop, capped.stop_basis) == (Decimal("108"), "8%")

    def test_at_the_boundary_three_atr_is_not_wider(self):
        lv = v21_open.levels("long", Decimal("300"), Decimal("8"))   # 3 ATR = 24 = 8 %
        assert (lv.stop, lv.stop_basis) == (Decimal("276"), "3 ATR")

    def test_just_past_the_boundary_is_the_cap(self):
        lv = v21_open.levels("long", Decimal("300"), Decimal("8.001"))
        assert (lv.stop, lv.stop_basis) == (Decimal("276"), "8%")

    @pytest.mark.parametrize("entry, atr", [("0", "2"), ("-1", "2"), ("100", "0"),
                                            ("100", "-2"), ("NaN", "2"), ("100", "Infinity")])
    def test_a_price_or_atr_nobody_can_use_is_refused(self, entry, atr):
        with pytest.raises(ValueError):
            v21_open.levels("long", Decimal(entry), Decimal(atr))

    def test_a_side_that_is_not_one_is_refused(self):
        with pytest.raises(ValueError):
            v21_open.levels("flat", Decimal("100"), Decimal("2"))


# ── which rows v2.1 would enter now ─────────────────────────────────────────

class TestWhatV21WouldEnter:
    def test_a_fresh_crypto_flip_is_open(self):
        snap = reading(row())
        assert v21_open.entry_refusal(snap, snap["rows"][0], NOW) is None

    def test_a_flip_whose_age_is_unknown_is_open_as_v21trade_takes_it(self):
        snap = reading(row(entry_rule=snapshot.ENTRY_RULE_AGE_UNKNOWN, entry_open_until_ms=None))
        assert v21_open.entry_refusal(snap, snap["rows"][0], NOW) is None

    def test_a_stale_flip_is_close_only(self):
        snap = reading(row(entry_open_until_ms=NOW - 1))
        why = v21_open.entry_refusal(snap, snap["rows"][0], NOW)
        assert why is not None and "entry closed" in why and "BTC" in why

    def test_the_last_millisecond_of_the_window_is_still_open(self):
        snap = reading(row(entry_open_until_ms=NOW))
        assert v21_open.entry_refusal(snap, snap["rows"][0], NOW) is None

    def test_non_crypto_is_read_and_never_opened(self):
        snap = reading(row("NVDAUSDT", entry_rule=snapshot.ENTRY_RULE_NON_CRYPTO,
                           entry_open_until_ms=None, trend_multiplier="1.0"))
        # A snapshot lists every symbol of the recipe in its order: find NVDA.
        nvda = v21_open.find_row(snap, "NVDA")
        assert nvda["state"] == snapshot.STATE_READ
        why = v21_open.entry_refusal(snap, nvda, NOW)
        assert why is not None and "close-only" in why and "NVDA" in why

    def test_an_unread_row_is_not_open(self):
        snap = reading(snapshot.unread_row("BTCUSDT", snapshot.REASON_READ_FAILED))
        why = v21_open.entry_refusal(snap, snap["rows"][0], NOW)
        assert why is not None and "not read" in why

    def test_a_flip_that_waits_for_the_next_bar_is_not_open(self):
        snap = reading(row(acted_side="short"))
        why = v21_open.entry_refusal(snap, snap["rows"][0], NOW)
        assert why is not None and "next bar" in why

    def test_a_reading_that_is_not_current_opens_nothing(self):
        snap = reading(row())
        late = snap["fresh_until_ms"] + 1
        why = v21_open.entry_refusal(snap, dict(snap["rows"][0], entry_open_until_ms=late + 1), late)
        assert why is not None and "not current" in why

    def test_a_row_is_found_by_its_base_or_its_symbol_in_any_case(self):
        snap = reading(row(), row("ETHUSDT"))
        assert v21_open.find_row(snap, "eth")["symbol"] == "ETHUSDT"
        assert v21_open.find_row(snap, "BTCUSDT")["symbol"] == "BTCUSDT"
        assert v21_open.find_row(snap, "BTC/USDT")["symbol"] == "BTCUSDT"
        assert v21_open.find_row(snap, "DOGE") is None
        assert v21_open.find_row(None, "BTC") is None


# ── the card book: sixty seconds, good once, the presser's own ──────────────

def _card(owner=ADMIN, **over) -> v21_open.Card:
    base = dict(id="abcd2345", owner=owner, symbol="BTCUSDT", base="BTC", side="long",
                bar_ts=NOW - recipe.FOUR_HOUR_MS, ref_price=Decimal("97000"), atr=Decimal("800"),
                stop=Decimal("94600"),
                take_profit=Decimal("97000") + recipe.TP_ATR_MULT * Decimal("800"),
                stop_basis="3 ATR",
                multiplier=Decimal("1.0"), trend="up", mode="LIVE", sized=5, venue=10,
                margin_mode="isolated", created_s=1000.0)
    base.update(over)
    return v21_open.Card(**base)


class TestTheCardBook:
    def test_a_card_is_taken_once(self):
        book = v21_open.CardBook(clock=lambda: 1000.0)
        book.put(_card())
        assert book.take(ADMIN, "abcd2345").card is not None
        second = book.take(ADMIN, "abcd2345")
        assert second.card is None and second.why == v21_open.GONE

    def test_another_person_cannot_take_it_and_it_stays_its_owners(self):
        book = v21_open.CardBook(clock=lambda: 1000.0)
        book.put(_card())
        assert book.take(TRADER, "abcd2345").card is None
        assert book.take(ADMIN, "abcd2345").card is not None

    def test_it_lasts_sixty_seconds(self):
        now = [1000.0 + v21_open.CARD_TTL_S - 0.001]
        book = v21_open.CardBook(clock=lambda: now[0])
        book.put(_card())
        assert book.take(ADMIN, "abcd2345").card is not None
        book.put(_card(id="efgh2345"))
        now[0] = 1000.0 + v21_open.CARD_TTL_S
        late = book.take(ADMIN, "efgh2345")
        assert late.card is None and late.why == v21_open.EXPIRED
        assert book.take(ADMIN, "efgh2345").why == v21_open.GONE, "an expired card is gone too"

    def test_the_ttl_is_the_ticket_lifetime_the_v21_desk_uses(self):
        from bot.claw_guard.confirm import CONFIRM_TIMEOUT_S
        assert v21_open.CARD_TTL_S == CONFIRM_TIMEOUT_S == 60.0

    def test_discard_removes_it_for_its_owner_only(self):
        book = v21_open.CardBook(clock=lambda: 1000.0)
        book.put(_card())
        assert book.discard(TRADER, "abcd2345") is False
        assert book.discard(ADMIN, "abcd2345") is True
        assert book.take(ADMIN, "abcd2345").card is None

    def test_ids_are_unique_and_fit_a_button(self):
        ids = {v21_open.new_card_id() for _ in range(500)}
        assert len(ids) == 500
        assert all(re.fullmatch(r"[a-z2-7]{8}", i) for i in ids)
        for i in list(ids)[:5]:
            for data in (v21_open.confirm_data(i), v21_open.cancel_data(i)):
                assert len(data.encode()) <= 64


class TestTheTapData:
    @pytest.mark.parametrize("data, parsed", [
        ("v21o:o:BTC", ("open", "BTC")), ("v21o:y:abcd2345", ("confirm", "abcd2345")),
        ("v21o:n:abcd2345", ("cancel", "abcd2345")),
    ])
    def test_the_three_taps(self, data, parsed):
        assert v21_open.parse_tap(data) == parsed

    @pytest.mark.parametrize("data", [None, 7, "", "v21o:", "v21o:o:", "v21o:y:", "v21o:x:abc",
                                      "v21t:ok:abcd2345", "xv21o:y:abcd2345", "v21o:y:ABCD2345",
                                      "v21o:y:abcd23456", "v21o:o:BTC/USDT", "v21o:o:" + "B" * 30])
    def test_anything_else_is_no_tap(self, data):
        assert v21_open.parse_tap(data) is None


# ── drift re-quotes ─────────────────────────────────────────────────────────

class TestDrift:
    def test_inside_the_threshold_is_the_card_that_was_shown(self):
        card = _card()
        assert v21_open.requote_reason(card, Decimal("97000") * Decimal("1.004"), "LIVE") is None
        assert v21_open.requote_reason(card, Decimal("97000") * Decimal("0.996"), "LIVE") is None

    def test_the_threshold_itself_is_not_drift(self):
        card = _card()
        edge = Decimal("97000") * (1 + v21_open.DRIFT_MAX_FRACTION)
        assert v21_open.requote_reason(card, edge, "LIVE") is None

    def test_beyond_it_either_way_re_quotes_and_names_the_move(self):
        card = _card()
        up = v21_open.requote_reason(card, Decimal("97000") * Decimal("1.006"), "LIVE")
        down = v21_open.requote_reason(card, Decimal("97000") * Decimal("0.99"), "LIVE")
        assert up is not None and "0.6%" in up
        assert down is not None and "1.0%" in down

    def test_a_mode_that_moved_re_quotes(self):
        why = v21_open.requote_reason(_card(mode="PAPER"), Decimal("97000"), "LIVE")
        assert why is not None and "LIVE" in why

    def test_the_threshold_is_small(self):
        assert Decimal("0") < v21_open.DRIFT_MAX_FRACTION <= Decimal("0.01")


# ── the words ───────────────────────────────────────────────────────────────

class TestTheWords:
    def test_the_card_asks_for_the_ok_and_shows_what_will_be_placed(self):
        text = _plain(v21_open.card_text(_card(mode="PAPER", multiplier=Decimal("0.5"),
                                               trend="down")))
        assert "Needs your OK: open LONG BTC" in text
        target = f"{int(_card().take_profit):,}"
        for part in ("97,000", "94,600", target, "3 ATR",
                     f"({recipe.TP_ATR_MULT.normalize()} ATR)", "×0.5", "PAPER", "5x",
                     "isolated", "60 seconds"):
            assert part in text, (part, text)

    def test_a_live_card_says_live(self):
        assert "LIVE" in _plain(v21_open.card_text(_card(mode="LIVE")))

    def test_a_refusal_is_the_gate_s_own_sentence(self):
        said = v21_open.outcome_text("Trade REJECTED on re-check: MAX_POSITIONS: 5 >= 5")
        assert _plain(said) == \
            "Blocked by your rule: Trade REJECTED on re-check: MAX_POSITIONS: 5 >= 5"
        # Telegram HTML: the comparison is text, escaped, and reads as written.
        assert "5 &gt;= 5" in said

    def test_a_fill_keeps_the_executor_s_own_bold_and_code(self):
        fill = ("\U0001f7e2 <b>LIVE LONG BTC/USDT:USDT</b> (isolated 5x)\n"
                "- Entry: <code>$97,000.0000</code>\n- SL: <code>$94,600.0000</code>")
        said = v21_open.outcome_text(fill)
        assert said == f"Allowed: within your limits\n{fill}"

    def test_anything_else_in_an_answer_is_text(self):
        said = v21_open.outcome_text("REFUSED: size < min & <script>x</script> <a href='y'>z</a>")
        assert said.startswith("Blocked by your rule: REFUSED: size &lt; min &amp; ")
        assert "&lt;script&gt;" in said and "&lt;a href='y'&gt;" in said
        assert "<script>" not in said and "<a " not in said

    def test_an_unverified_order_is_allowed_and_says_it_is_unverified(self):
        unverified = ("⚠️ ORDER UNVERIFIED: ETH/USDT:USDT SHORT — the venue raised "
                      "TimeoutError while the order was being sent")
        said = v21_open.outcome_text(unverified)
        assert said == f"Allowed: within your limits\n{unverified}"

    def test_a_fill_is_allowed_and_carries_the_fill(self):
        said = v21_open.outcome_text("\U0001f7e2 LIVE LONG BTC/USDT opened @ $97,000.0000")
        assert said.startswith("Allowed: within your limits")
        assert "opened @ $97,000.0000" in said

    def test_a_paper_fill_is_allowed_too(self):
        said = v21_open.outcome_text("📝 [PAPER] LONG BTC/USDT:USDT filled @ $97,000")
        assert said.startswith("Allowed: within your limits") and "[PAPER]" in said

    def test_an_executor_refusal_is_blocked(self):
        said = v21_open.outcome_text("EXECUTION FAILED: BTC/USDT has no futures market — "
                                     "only USDT-M perpetual futures are supported.")
        assert said.startswith("Blocked by your rule: EXECUTION FAILED")

    def test_no_word_safe_anywhere_in_the_feature(self):
        import inspect

        from bot.skills import v21_open_commands
        for module in (v21_open, v21_open_commands):
            assert not re.search(r"\bsafe\b", inspect.getsource(module), re.I), module.__name__


# ── the board, through the real handler ─────────────────────────────────────

_TAG = re.compile(r"<[^>]+>")


def _plain(text: str) -> str:
    import html
    return html.unescape(_TAG.sub("", text))


@pytest.fixture()
def handler(monkeypatch):
    """The real handler over a board with BTC (fresh flip, with the trend),
    ETH (fresh flip, against it), SOL (stale) and NVDA (non-crypto)."""
    held = _make_handler()
    held.users.authorize(TRADER, role="trader", by=ADMIN)
    held.users.authorize(VIEWER, role="viewer", by=ADMIN)
    snap = reading(
        row(),
        row("ETHUSDT", side="short", trend="up", trend_multiplier="0.5"),
        row("SOLUSDT", entry_open_until_ms=NOW - 1),
        row("NVDAUSDT", entry_rule=snapshot.ENTRY_RULE_NON_CRYPTO, entry_open_until_ms=None),
    )
    monkeypatch.setattr(v21_feed, "held_snapshot", lambda holder: snap)
    monkeypatch.setattr(v21_feed, "wall_clock_ms", lambda: NOW)
    monkeypatch.setattr(v21_feed, "feed_started", lambda holder: True)
    held.engine.market_price = AsyncMock(side_effect=lambda pair: {
        "BTC/USDT:USDT": 97000.0, "ETH/USDT:USDT": 3500.0}.get(pair))
    held.engine.live_executor.futures_market_listed = AsyncMock(return_value=True)
    held.engine.confirm_trade = AsyncMock(
        return_value="\U0001f7e2 LIVE LONG BTC/USDT opened @ $97,000.0000")
    monkeypatch.setattr(v21_open, "_clock", lambda: 1000.0)
    held._snap = snap
    return held


def typed(who: str, command: str, *args: str, private: bool = True):
    update, ctx = _make_update(user_id=int(who), text=f"/{command} " + " ".join(args),
                               args=list(args))
    update.effective_chat.type = "private" if private else "supergroup"
    return update, ctx


def tapped(who: str, data: str, *, private: bool = True):
    update, ctx = _make_update(user_id=int(who))
    update.effective_chat.type = "private" if private else "supergroup"
    update.message = None
    query = MagicMock()
    query.data = data
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()
    query.message = MagicMock()
    query.message.reply_text = AsyncMock()
    update.callback_query = query
    return update, ctx


def replies(update) -> list[str]:
    return [call.args[0] for call in update.message.reply_text.call_args_list]


def keyboard_of(call) -> list[tuple[str, str]]:
    markup = call.kwargs.get("reply_markup")
    if markup is None:
        return []
    return [(b.text, b.callback_data) for row_ in markup.inline_keyboard for b in row_]


def keyboard(update) -> list[tuple[str, str]]:
    return keyboard_of(update.message.reply_text.call_args)


def edits(update) -> list[str]:
    return [call.args[0] for call in update.callback_query.edit_message_text.call_args_list]


def beside(update) -> list[str]:
    """Replies sent as new messages under the tapped one, which stays as it was."""
    return [call.args[0] for call in update.callback_query.message.reply_text.call_args_list]


def last_edit_keyboard(update) -> list[tuple[str, str]]:
    return keyboard_of(update.callback_query.edit_message_text.call_args)


async def _board(handler, who=ADMIN, private=True):
    update, ctx = typed(who, "v21", private=private)
    await handler._cmd_v21(update, ctx)
    return update


class TestTheBoard:
    def test_off_the_admin_s_board_is_the_signals_only_board(self, handler, monkeypatch):
        monkeypatch.delenv(v21_open.FLAG, raising=False)
        update = _run(_board(handler))
        assert replies(update) == [v21_cards.render_board(handler._snap, NOW)]
        assert keyboard(update) == []

    @pytest.mark.usefixtures("suspended_file")
    def test_a_viewer_keeps_the_signals_only_board_with_the_flag_on(self, handler, monkeypatch):
        """A viewer reads the board (`scan`) and may not trade: a button there
        would be one their role cannot press. Live is off, so a trader beside
        them is offered Paper buttons: the fixture can produce the buttons."""
        monkeypatch.setenv(v21_open.FLAG, "1")
        RUNTIME.set_live_suspended(True)
        update = _run(_board(handler, who=VIEWER))
        assert replies(update) == [v21_cards.render_board(handler._snap, NOW)]
        assert keyboard(update) == []
        assert v21_cards.PLACES_NOTHING in replies(update)[0]
        assert keyboard(_run(_board(handler, who=TRADER))) != []

    def test_an_admin_in_a_group_keeps_it_too(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        update = _run(_board(handler, private=False))
        assert replies(update) == [v21_cards.render_board(handler._snap, NOW)]
        assert keyboard(update) == []

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_an_admin_sees_open_on_the_rows_v21_would_enter(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        update = _run(_board(handler))
        assert keyboard(update) == [("Open BTC LONG", "v21o:o:BTC"),
                                    ("Open ETH SHORT", "v21o:o:ETH")]
        text = replies(update)[0]
        assert text.rstrip().endswith(v21_open.ADMIN_FOOTER)
        assert "Tap Open to place a trade" in _plain(text)
        assert v21_cards.PLACES_NOTHING not in text
        # the rest of the board is the board
        assert text.replace(v21_open.ADMIN_FOOTER, v21_cards.PLACES_NOTHING) == \
            v21_cards.render_board(handler._snap, NOW)

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_a_row_bitget_does_not_list_has_no_button(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        handler.engine.live_executor.futures_market_listed = AsyncMock(
            side_effect=lambda pair: pair != "ETH/USDT:USDT")
        update = _run(_board(handler))
        assert keyboard(update) == [("Open BTC LONG", "v21o:o:BTC")]

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_a_listing_nobody_could_read_has_no_button(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        handler.engine.live_executor.futures_market_listed = AsyncMock(
            side_effect=ConnectionError("venue down"))
        update = _run(_board(handler))
        assert keyboard(update) == []
        assert v21_open.ADMIN_FOOTER not in replies(update)[0], "no button, no 'Tap Open'"
        assert replies(update)[0].rstrip().endswith(v21_open.NO_ENTRY_FOOTER)

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_with_nothing_open_the_admin_is_told_so_not_to_tap(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        stale = reading(row(entry_open_until_ms=NOW - 1))
        monkeypatch.setattr(v21_feed, "held_snapshot", lambda holder: stale)
        update = _run(_board(handler))
        assert keyboard(update) == []
        assert replies(update)[0].rstrip().endswith(v21_open.NO_ENTRY_FOOTER)
        assert "Tap Open" not in _plain(replies(update)[0])

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_one_market_and_the_recipe_are_unchanged(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        for args in (["BTC"], ["recipe"]):
            update, ctx = typed(ADMIN, "v21", *args)
            _run(handler._cmd_v21(update, ctx))
            assert keyboard(update) == []
            assert v21_open.ADMIN_FOOTER not in replies(update)[0]
            assert replies(update)[0].rstrip().endswith(v21_cards.PLACES_NOTHING)

    @pytest.mark.usefixtures("suspended_file")
    def test_with_live_off_the_board_offers_paper_opens(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        RUNTIME.set_live_suspended(True)
        update = _run(_board(handler))
        # The button says the mode it opens in, and so does the footer.
        assert keyboard(update) == [("📝 Paper BTC LONG", "v21o:o:BTC"),
                                    ("📝 Paper ETH SHORT", "v21o:o:ETH")]
        assert replies(update)[0].rstrip().endswith(v21_open.PAPER_FOOTER)
        assert v21_open.ADMIN_FOOTER not in replies(update)[0]

    @pytest.mark.usefixtures("suspended_file")
    def test_neither_live_nor_paper_the_board_says_so_and_has_no_button(
            self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        _set("simulation_mode", True)
        RUNTIME.live_mode = False
        update = _run(_board(handler))
        assert keyboard(update) == []
        assert replies(update)[0].rstrip().endswith(v21_open.NEITHER_TEXT)
        assert "Tap Open" not in _plain(replies(update)[0])
        handler.engine.live_executor.futures_market_listed.assert_not_awaited()

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_live_without_the_live_permission_has_no_button(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        assert handler.users.set_live_trading(ADMIN, False)
        update = _run(_board(handler))
        assert keyboard(update) == []
        assert replies(update)[0].rstrip().endswith(v21_open.LIVE_NOT_PERMITTED_TEXT)


# ── /v21open and the card ───────────────────────────────────────────────────

async def _open(handler, who=ADMIN, market="BTC", private=True):
    update, ctx = typed(who, "v21open", market, private=private)
    await handler._cmd_v21open(update, ctx)
    return update


def _card_ids(update) -> tuple[str, str]:
    buttons = keyboard(update)
    assert [label for label, _ in buttons] == ["✅ Confirm", "Cancel"], (replies(update), buttons)
    return buttons[0][1], buttons[1][1]


class TestTheCommand:
    def test_off_it_says_so_and_draws_nothing(self, handler, monkeypatch):
        monkeypatch.delenv(v21_open.FLAG, raising=False)
        update = _run(_open(handler))
        assert keyboard(update) == []
        assert v21_open.FLAG in _plain(replies(update)[-1])

    def test_a_member_is_refused(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        update = _run(_open(handler, who=TRADER))
        assert keyboard(update) == []
        assert not any("Needs your OK" in r for r in replies(update))

    def test_a_group_is_refused(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        update = _run(_open(handler, private=False))
        assert keyboard(update) == []
        assert "private chat" in _plain(replies(update)[-1])

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_an_admin_gets_a_live_card_while_live_is_armed(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        update = _run(_open(handler))
        _card_ids(update)
        text = _plain(replies(update)[-1])
        assert text.startswith("v2.1 Open · LIVE")
        assert "Needs your OK: open LONG BTC" in text and "94,600" in text

    @pytest.mark.usefixtures("suspended_file")
    def test_an_admin_gets_a_paper_card_while_live_is_off(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        RUNTIME.set_live_suspended(True)
        update = _run(_open(handler))
        _card_ids(update)
        assert _plain(replies(update)[-1]).startswith("v2.1 Open · PAPER")

    @pytest.mark.usefixtures("suspended_file")
    def test_neither_armed_nor_off_is_refused_up_front(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        _set("simulation_mode", True)
        RUNTIME.live_mode = False
        update = _run(_open(handler))
        assert keyboard(update) == []
        said = _plain(replies(update)[-1])
        assert said.startswith("Blocked by your rule: ") and "/golive" in said

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_without_the_live_permission_no_live_card_is_drawn(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        assert handler.users.set_live_trading(ADMIN, False)
        update = _run(_open(handler))
        assert keyboard(update) == []
        assert replies(update)[-1] == v21_open.LIVE_NOT_PERMITTED_TEXT
        assert not v21_open.book_for(handler.engine)._cards

    @pytest.mark.usefixtures("suspended_file")
    def test_a_paper_card_needs_no_live_permission(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        RUNTIME.set_live_suspended(True)
        assert handler.users.set_live_trading(ADMIN, False)
        update = _run(_open(handler))
        _card_ids(update)
        assert _plain(replies(update)[-1]).startswith("v2.1 Open · PAPER")

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_against_the_trend_is_half_size_on_the_card(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        update = _run(_open(handler, market="ETH"))
        _card_ids(update)
        text = _plain(replies(update)[-1])
        assert "Needs your OK: open SHORT ETH" in text and "×0.5" in text

    @pytest.mark.parametrize("market, words", [
        ("NVDA", "close-only"), ("SOL", "entry closed"), ("DOGE", "not a v2.1 market"),
    ])
    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_a_market_v21_would_not_enter_is_blocked(self, handler, monkeypatch, market, words):
        monkeypatch.setenv(v21_open.FLAG, "1")
        update = _run(_open(handler, market=market))
        assert keyboard(update) == []
        said = _plain(replies(update)[-1])
        assert said.startswith("Blocked by your rule: ") and words in said, said

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_no_reading_held_is_said_as_that_not_as_no_market(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        monkeypatch.setattr(v21_feed, "held_snapshot", lambda holder: None)
        update = _run(_open(handler))
        assert keyboard(update) == []
        assert replies(update)[-1] == v21_open.NO_READING_TEXT
        assert "not a v2.1 market" not in _plain(replies(update)[-1])

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_a_reading_gone_since_the_card_places_nothing(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        ok, _ = _card_ids(_run(_open(handler)))
        monkeypatch.setattr(v21_feed, "held_snapshot", lambda holder: None)
        update = _confirm(handler, ok)
        handler.engine.confirm_trade.assert_not_awaited()
        assert edits(update)[-1] == v21_open.NO_READING_TEXT

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_a_market_bitget_does_not_list_is_blocked(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        handler.engine.live_executor.futures_market_listed = AsyncMock(return_value=False)
        update = _run(_open(handler))
        said = _plain(replies(update)[-1])
        assert said.startswith("Blocked by your rule: ") and "USDT-FUTURES" in said
        assert keyboard(update) == []

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_a_price_nobody_could_read_draws_nothing(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        handler.engine.market_price = AsyncMock(return_value=None)
        update = _run(_open(handler))
        assert keyboard(update) == []
        assert _plain(replies(update)[-1]).startswith("Blocked by your rule: ")


class TestTheBoardButtonDrawsTheSameCard:
    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_open_from_the_board(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        update, _ = tapped(ADMIN, "v21o:o:BTC")
        _run(handler._handle_callback(update, MagicMock()))
        said = beside(update)
        assert said and "Needs your OK: open LONG BTC" in _plain(said[-1])
        buttons = keyboard_of(update.callback_query.message.reply_text.call_args)
        assert [label for label, _ in buttons] == ["✅ Confirm", "Cancel"]
        assert edits(update) == [], "the board stays as it was"

    @pytest.mark.usefixtures("suspended_file")
    def test_a_viewer_s_tap_is_refused_by_the_role_gate(self, handler, monkeypatch):
        """`trade` is the tap's permission. Live is off, so the same tap from
        a trader draws a PAPER card: the refusal is the role's."""
        monkeypatch.setenv(v21_open.FLAG, "1")
        RUNTIME.set_live_suspended(True)
        update, _ = tapped(VIEWER, "v21o:o:BTC")
        _run(handler._handle_callback(update, MagicMock()))
        assert "cannot perform this action" in _plain(edits(update)[-1])
        assert not any("Needs your OK" in said for said in edits(update) + beside(update))
        assert not v21_open.book_for(handler.engine)._cards, "no card was drawn"
        handler.engine.confirm_trade.assert_not_awaited()


# ── Confirm and Cancel ──────────────────────────────────────────────────────

def _confirm(handler, data, who=ADMIN):
    update, _ = tapped(who, data)
    _run(handler._handle_callback(update, MagicMock()))
    return update


class TestConfirm:
    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_confirm_goes_through_the_engine_once_for_the_card_shown(
            self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        ok, _ = _card_ids(_run(_open(handler)))
        update = _confirm(handler, ok)
        handler.engine.confirm_trade.assert_awaited_once()
        call = handler.engine.confirm_trade.await_args
        card_id = ok.rsplit(":", 1)[1]
        assert call.args[0] == f"TI-{card_id}"
        assert call.kwargs == {"user_id": ADMIN, "expect_live": True}
        final = _plain(edits(update)[-1])
        assert final.startswith("Allowed: within your limits") and "opened @" in final

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_the_idea_handed_over_is_the_card_s(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        seen = {}

        async def confirm(trade_id, user_id="", *, expect_live=None):
            seen["idea"] = handler.engine._pending_ideas[trade_id]
            seen["factor"] = handler.engine._signal_size_factor.get(trade_id)
            seen["atr"] = handler.engine._pending_atr.get(trade_id)
            return "\U0001f7e2 LIVE SHORT ETH/USDT opened @ $3,500.0000"

        handler.engine.confirm_trade = confirm
        ok, _ = _card_ids(_run(_open(handler, market="ETH")))
        _confirm(handler, ok)
        idea = seen["idea"]
        assert (idea.asset, idea.direction.value, idea.order_type) == \
            ("ETH/USDT:USDT", "SHORT", "market")
        assert idea.stop_loss == pytest.approx(3500 + 3 * 40)
        assert idea.take_profit == pytest.approx(3500 - float(recipe.TP_ATR_MULT) * 40)
        assert idea.origin == v21_open.ORIGIN and idea.source == "manual"
        assert seen["factor"] == 0.5, "against the trend the engine's size is halved"
        assert seen["atr"] == 40.0, "the re-check's volatility guard reads the card's ATR"

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_with_the_trend_no_factor_is_handed_over(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        seen = {}

        async def confirm(trade_id, user_id="", *, expect_live=None):
            seen["factor"] = handler.engine._signal_size_factor.get(trade_id, "none")
            return "\U0001f7e2 LIVE LONG BTC/USDT opened @ $97,000.0000"

        handler.engine.confirm_trade = confirm
        ok, _ = _card_ids(_run(_open(handler)))
        _confirm(handler, ok)
        assert seen["factor"] == "none"

    @pytest.mark.usefixtures("suspended_file")
    def test_a_paper_card_asks_the_engine_for_paper(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        RUNTIME.set_live_suspended(True)
        handler.engine.confirm_trade = AsyncMock(return_value="📝 [PAPER] LONG BTC filled")
        ok, _ = _card_ids(_run(_open(handler)))
        _confirm(handler, ok)
        assert handler.engine.confirm_trade.await_args.kwargs["expect_live"] is False

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_a_double_tap_places_once(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        ok, _ = _card_ids(_run(_open(handler)))
        first = _confirm(handler, ok)
        second = _confirm(handler, ok)
        handler.engine.confirm_trade.assert_awaited_once()
        assert _plain(edits(first)[-1]).startswith("Allowed: within your limits")
        # The second tap is answered beside the card: the card keeps the fill.
        assert edits(second) == []
        assert _plain(beside(second)[-1]).startswith("Blocked by your rule: ")

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_two_taps_at_once_place_once(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        gate = asyncio.Event()

        async def slow(trade_id, user_id="", *, expect_live=None):
            await gate.wait()
            return "\U0001f7e2 LIVE LONG BTC/USDT opened @ $97,000.0000"

        handler.engine.confirm_trade = AsyncMock(side_effect=slow)
        ok, _ = _card_ids(_run(_open(handler)))

        async def both():
            a, _ = tapped(ADMIN, ok)
            b, _ = tapped(ADMIN, ok)
            first = asyncio.ensure_future(handler._handle_callback(a, MagicMock()))
            second = asyncio.ensure_future(handler._handle_callback(b, MagicMock()))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            gate.set()
            await asyncio.gather(first, second)

        _run(both())
        assert handler.engine.confirm_trade.await_count == 1

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_cancel_places_nothing_and_spends_the_card(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        ok, no = _card_ids(_run(_open(handler)))
        cancelled = _confirm(handler, no)
        assert "Cancelled" in _plain(edits(cancelled)[-1])
        _confirm(handler, ok)
        handler.engine.confirm_trade.assert_not_awaited()

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_after_sixty_seconds_it_is_refused(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        ok, _ = _card_ids(_run(_open(handler)))
        monkeypatch.setattr(v21_open, "_clock", lambda: 1000.0 + v21_open.CARD_TTL_S)
        update = _confirm(handler, ok)
        handler.engine.confirm_trade.assert_not_awaited()
        said = _plain(edits(update)[-1])
        assert said.startswith("Blocked by your rule: ") and "expired" in said

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_a_drift_past_the_threshold_re_quotes_instead_of_placing(
            self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        ok, _ = _card_ids(_run(_open(handler)))
        handler.engine.market_price = AsyncMock(return_value=97000.0 * 1.01)
        update = _confirm(handler, ok)
        handler.engine.confirm_trade.assert_not_awaited()
        text = _plain(edits(update)[-1])
        assert "Re-quoted" in text and "Needs your OK: open LONG BTC" in text
        assert "97,970" in text, text
        new_ok, _ = [d for _, d in last_edit_keyboard(update)]
        assert new_ok != ok, "a re-quote is a new card"
        _confirm(handler, new_ok)
        handler.engine.confirm_trade.assert_awaited_once()

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_a_drift_inside_the_threshold_places(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        ok, _ = _card_ids(_run(_open(handler)))
        handler.engine.market_price = AsyncMock(return_value=97000.0 * 1.004)
        _confirm(handler, ok)
        handler.engine.confirm_trade.assert_awaited_once()

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_live_turned_off_since_the_card_re_quotes_as_paper(
            self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        ok, _ = _card_ids(_run(_open(handler)))
        RUNTIME.set_live_suspended(True)
        update = _confirm(handler, ok)
        handler.engine.confirm_trade.assert_not_awaited()
        text = _plain(edits(update)[-1])
        assert "Re-quoted" in text and text.count("PAPER") >= 1 and "v2.1 Open · PAPER" in text

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_a_signal_that_closed_since_the_card_is_blocked(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        ok, _ = _card_ids(_run(_open(handler)))
        stale = reading(row(entry_open_until_ms=NOW - 1))
        monkeypatch.setattr(v21_feed, "held_snapshot", lambda holder: stale)
        update = _confirm(handler, ok)
        handler.engine.confirm_trade.assert_not_awaited()
        assert _plain(edits(update)[-1]).startswith("Blocked by your rule: ")

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_a_side_that_flipped_since_the_card_is_blocked(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        ok, _ = _card_ids(_run(_open(handler)))
        flipped = reading(row(side="short", trend="down"))
        monkeypatch.setattr(v21_feed, "held_snapshot", lambda holder: flipped)
        update = _confirm(handler, ok)
        handler.engine.confirm_trade.assert_not_awaited()
        said = _plain(edits(update)[-1])
        assert said.startswith("Blocked by your rule: ") and "changed" in said

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_a_gate_refusal_is_said_in_its_own_words_and_the_idea_is_gone(
            self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        handler.engine.confirm_trade = AsyncMock(
            return_value="Trade REJECTED on re-check: MAX_POSITIONS: 5 >= 5")
        ok, _ = _card_ids(_run(_open(handler)))
        update = _confirm(handler, ok)
        said = _plain(edits(update)[-1])
        assert said == "Blocked by your rule: Trade REJECTED on re-check: MAX_POSITIONS: 5 >= 5"
        card_id = ok.rsplit(":", 1)[1]
        assert f"TI-{card_id}" not in handler.engine._pending_ideas
        assert f"TI-{card_id}" not in handler.engine._signal_size_factor
        assert f"TI-{card_id}" not in handler.engine._pending_atr

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_a_live_permission_revoked_since_the_card_places_nothing(
            self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        ok, _ = _card_ids(_run(_open(handler)))
        assert handler.users.set_live_trading(ADMIN, False)
        update = _confirm(handler, ok)
        handler.engine.confirm_trade.assert_not_awaited()
        assert edits(update)[-1] == v21_open.LIVE_NOT_PERMITTED_TEXT
        card_id = ok.rsplit(":", 1)[1]
        assert f"TI-{card_id}" not in handler.engine._pending_ideas

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_a_member_cannot_press_an_admin_s_confirm(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        ok, _ = _card_ids(_run(_open(handler)))
        _confirm(handler, ok, who=TRADER)
        handler.engine.confirm_trade.assert_not_awaited()
        _confirm(handler, ok)
        # the admin's card is still theirs
        handler.engine.confirm_trade.assert_awaited_once()

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_another_admin_cannot_press_it_either(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        other = "1001"
        # Admitted by an admin, as `/approve 1001 admin` does: with the env
        # allowlist the operator alone, a seeded record is not allowlisted.
        assert handler.users.authorize(other, role="admin", by=ADMIN)
        probe, _ = tapped(other, "v21o:o:BTC")
        assert handler._check_auth(probe) and handler._is_admin(probe) is True
        assert handler.users.has_permission(other, "admin")
        ok, _ = _card_ids(_run(_open(handler)))
        update = _confirm(handler, ok, who=other)
        handler.engine.confirm_trade.assert_not_awaited()
        assert edits(update) == []
        assert _plain(beside(update)[-1]).startswith("Blocked by your rule: ")
        _confirm(handler, ok)
        # the card is still its drawer's
        handler.engine.confirm_trade.assert_awaited_once()

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_the_flag_turned_off_since_the_card_places_nothing(
            self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        ok, _ = _card_ids(_run(_open(handler)))
        monkeypatch.delenv(v21_open.FLAG)
        _confirm(handler, ok)
        handler.engine.confirm_trade.assert_not_awaited()

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_each_open_writes_one_audit_line_with_no_secret(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        monkeypatch.setenv("BITGET_API_SECRET", "s3cr3t-value-never-logged")
        lines = []
        monkeypatch.setattr(v21_open, "audit", lambda *a, **k: lines.append((a, k)))
        ok, _ = _card_ids(_run(_open(handler)))
        _confirm(handler, ok)
        opens = [k for _, k in lines if k.get("action") == "v21_open"]
        assert len(opens) == 1, lines
        record = opens[0]
        assert record["result"] == "PLACED"
        assert record["data"]["symbol"] == "BTCUSDT" and record["data"]["mode"] == "LIVE"
        assert record["data"]["user_id"] == ADMIN
        assert "s3cr3t" not in repr(lines)

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_a_new_4h_bar_since_the_card_re_quotes(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        ok, _ = _card_ids(_run(_open(handler)))
        newer = reading(row(bar_ts=NOW))
        assert v21_open.entry_refusal(newer, v21_open.find_row(newer, "BTC"), NOW) is None
        monkeypatch.setattr(v21_feed, "held_snapshot", lambda holder: newer)
        update = _confirm(handler, ok)
        handler.engine.confirm_trade.assert_not_awaited()
        text = _plain(edits(update)[-1])
        assert "Re-quoted: a new 4h bar closed since the last card." in text
        assert "Needs your OK: open LONG BTC" in text
        new_ok, _ = [d for _, d in last_edit_keyboard(update)]
        assert new_ok != ok
        _confirm(handler, new_ok)
        handler.engine.confirm_trade.assert_awaited_once()

    @pytest.mark.parametrize("answer", [
        {"return_value": False}, {"side_effect": ConnectionError("venue down")}])
    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_a_listing_lost_since_the_card_places_nothing(self, handler, monkeypatch, answer):
        monkeypatch.setenv(v21_open.FLAG, "1")
        ok, _ = _card_ids(_run(_open(handler)))
        handler.engine.live_executor.futures_market_listed = AsyncMock(**answer)
        update = _confirm(handler, ok)
        handler.engine.confirm_trade.assert_not_awaited()
        said = _plain(edits(update)[-1])
        assert said.startswith("Blocked by your rule: ") and "USDT-FUTURES" in said, said
        assert last_edit_keyboard(update) == []

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_a_price_unreadable_since_the_card_places_nothing(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        ok, _ = _card_ids(_run(_open(handler)))
        handler.engine.market_price = AsyncMock(return_value=None)
        update = _confirm(handler, ok)
        handler.engine.confirm_trade.assert_not_awaited()
        said = _plain(edits(update)[-1])
        assert said == "Blocked by your rule: BTC's price could not be read.", said

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_neither_live_nor_paper_since_the_card_places_nothing(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        ok, _ = _card_ids(_run(_open(handler)))
        _set("simulation_mode", True)
        update = _confirm(handler, ok)
        handler.engine.confirm_trade.assert_not_awaited()
        assert edits(update)[-1] == v21_open.NEITHER_TEXT
        assert last_edit_keyboard(update) == []

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_a_confirm_that_raises_names_the_class_and_takes_the_idea_back(
            self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        lines = []
        monkeypatch.setattr(v21_open, "audit", lambda *a, **k: lines.append((a, k)))
        handler.engine.confirm_trade = AsyncMock(
            side_effect=RuntimeError("venue said apiKey=k3y-never-shown"))
        ok, _ = _card_ids(_run(_open(handler)))
        update = _confirm(handler, ok)
        said = _plain(edits(update)[-1])
        assert "RuntimeError" in said and "/positions" in said, said
        assert "k3y-never-shown" not in repr(edits(update) + beside(update))
        idea_id = f"TI-{ok.rsplit(':', 1)[1]}"
        assert idea_id not in handler.engine._pending_ideas
        assert idea_id not in handler.engine._signal_size_factor
        assert idea_id not in handler.engine._pending_atr
        opens = [k for _, k in lines if k.get("action") == "v21_open"]
        assert [o["result"] for o in opens] == ["ERROR"]
        assert opens[0]["data"]["why"] == "RuntimeError"
        assert "k3y-never-shown" not in repr(lines)

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_the_answer_reaches_telegram_as_the_engine_wrote_it(self, handler, monkeypatch):
        monkeypatch.setenv(v21_open.FLAG, "1")
        handler.engine.confirm_trade = AsyncMock(
            return_value="\U0001f7e2 <b>LIVE LONG BTC/USDT:USDT</b>\n- Entry: <code>$97,000</code>")
        ok, _ = _card_ids(_run(_open(handler)))
        filled = edits(_confirm(handler, ok))[-1]
        assert "<b>LIVE LONG BTC/USDT:USDT</b>" in filled
        assert "<code>$97,000</code>" in filled

        handler.engine.confirm_trade = AsyncMock(
            return_value="Trade REJECTED on re-check: MAX_POSITIONS: 5 >= 5")
        ok, _ = _card_ids(_run(_open(handler)))
        refused = edits(_confirm(handler, ok))[-1]
        assert refused.endswith("MAX_POSITIONS: 5 &gt;= 5"), refused

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_an_unverified_order_is_recorded_as_that_and_its_idea_taken_back(
            self, handler, monkeypatch):
        # The engine leaves an unverified idea pending; the executor's own
        # record reconciles the order by client id on its next positions
        # pass. The card is spent, so the door takes its idea back: kept, it
        # would be listed (/latest_signal) with the regular Confirm button,
        # which asks none of the card's re-quote rules.
        monkeypatch.setenv(v21_open.FLAG, "1")
        lines = []
        monkeypatch.setattr(v21_open, "audit", lambda *a, **k: lines.append((a, k)))
        handler.engine.confirm_trade = AsyncMock(return_value=(
            "⚠️ ORDER UNVERIFIED: BTC/USDT:USDT LONG — the venue raised "
            "TimeoutError while the order was being sent"))
        ok, _ = _card_ids(_run(_open(handler)))
        update = _confirm(handler, ok)
        said = _plain(edits(update)[-1])
        assert said.startswith("Allowed: within your limits\n") and "ORDER UNVERIFIED" in said
        opens = [k for _, k in lines if k.get("action") == "v21_open"]
        assert [o["result"] for o in opens] == ["UNVERIFIED"]
        assert f"TI-{ok.rsplit(':', 1)[1]}" not in handler.engine._pending_ideas


# ── the engine: the card's mode is the confirm's mode ───────────────────────

@pytest.fixture()
def _quiet(monkeypatch):
    monkeypatch.setattr("bot.utils.website_sync.sync_in_background", lambda *a, **k: None)


def _driven(engine, idea_id, user, *, open_count=0, **kw):
    with patch("bot.core.engine.get_exchange_position_count",
               new=AsyncMock(return_value=open_count)), \
         patch("bot.core.engine.invalidate_position_count_cache"):
        return _run(engine.confirm_trade(idea_id, user_id=user, **kw))


@pytest.mark.usefixtures("_quiet")
class TestTheEngineKeepsTheCardsMode:
    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_a_live_card_while_live_is_off_places_nothing(self, tmp_path):
        engine, idea = _confirming_engine(tmp_path)
        RUNTIME.set_live_suspended(True)
        out = _driven(engine, idea.id, ADMIN, expect_live=True)
        assert out.startswith("Trade REJECTED") and "LIVE" in out, out
        assert "[PAPER]" not in out
        engine.live_executor.execute.assert_not_awaited()

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_a_paper_card_while_live_is_armed_places_nothing(self, tmp_path):
        engine, idea = _confirming_engine(tmp_path)
        out = _driven(engine, idea.id, ADMIN, expect_live=False)
        assert out.startswith("Trade REJECTED") and "PAPER" in out, out
        engine.live_executor.execute.assert_not_awaited()

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_a_live_card_while_live_is_armed_is_placed_live(self, tmp_path):
        engine, idea = _confirming_engine(tmp_path)
        out = _driven(engine, idea.id, ADMIN, expect_live=True)
        engine.live_executor.execute.assert_awaited_once()
        assert "LIVE" in out and not out.startswith("Trade REJECTED"), out

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_a_paper_card_while_live_is_off_is_a_paper_fill(self, tmp_path):
        engine, idea = _confirming_engine(tmp_path)
        RUNTIME.set_live_suspended(True)
        out = _driven(engine, idea.id, ADMIN, expect_live=False)
        assert "[PAPER]" in out, out
        engine.live_executor.execute.assert_not_awaited()

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_no_card_is_the_confirm_as_before(self, tmp_path):
        engine, idea = _confirming_engine(tmp_path)
        _driven(engine, idea.id, ADMIN)
        engine.live_executor.execute.assert_awaited_once()

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_the_mode_refusal_is_read_as_placing_nothing(self, tmp_path):
        from bot.core.confirm_result import placed_nothing
        engine, idea = _confirming_engine(tmp_path)
        assert placed_nothing(_driven(engine, idea.id, ADMIN, expect_live=False))


@pytest.mark.usefixtures("_quiet")
class TestTheGatesStillDecide:
    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_five_open_positions_refuse_the_sixth(self, tmp_path):
        engine, idea = _confirming_engine(tmp_path)
        out = _driven(engine, idea.id, ADMIN, open_count=5, expect_live=True)
        assert "MAX_POSITIONS" in out, out
        engine.live_executor.execute.assert_not_awaited()
        assert v21_open.outcome_text(out).startswith("Blocked by your rule: ")

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_four_open_positions_leave_room(self, tmp_path):
        engine, idea = _confirming_engine(tmp_path)
        _driven(engine, idea.id, ADMIN, open_count=4, expect_live=True)
        engine.live_executor.execute.assert_awaited_once()


@pytest.mark.usefixtures("_quiet")
class TestTheSignalsSizeFactor:
    def _size(self, tmp_path, factor):
        from bot.skills.manual_trade import register_manual_idea
        engine, idea = _confirming_engine(tmp_path)
        engine._drop_pending_idea(idea.id)
        register_manual_idea(engine, idea, None, size_factor=factor)
        engine._pending_atr[idea.id] = 500.0
        _driven(engine, idea.id, ADMIN, expect_live=True)
        engine.live_executor.execute.assert_awaited_once()
        return engine.live_executor.execute.await_args.args[1]

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_half_against_the_trend(self, tmp_path):
        full = self._size(tmp_path / "a", None)
        half = self._size(tmp_path / "b", 0.5)
        assert full > 0 and half == pytest.approx(full / 2, rel=1e-6)

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_the_flat_high_conviction_margin_does_not_undo_the_half(self, tmp_path):
        import dataclasses

        from bot.config import CONFIG
        from bot.core.engine import RuneClawEngine
        from bot.skills.manual_trade import build_manual_idea
        _set("execution", dataclasses.replace(
            CONFIG.execution, high_conviction_enabled=True,
            high_conviction_min_confidence=0.0, high_conviction_margin_usd=5000.0))
        full = self._size(tmp_path / "a", None)
        half = self._size(tmp_path / "b", 0.5)
        assert half == pytest.approx(full / 2, rel=1e-6)
        # Why: the flat margin reads a measured confidence, and a card's idea
        # carries a stamp. Were that to change, this is where it shows.
        idea = build_manual_idea("SHORT", "ETH", 3500.0, 3620.0, 3300.0,
                                 order_type="market", origin=v21_open.ORIGIN)
        assert RuneClawEngine()._high_conviction_margin(idea, 10.0) == 10.0

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_one_is_no_change(self, tmp_path):
        assert self._size(tmp_path / "a", 1.0) == pytest.approx(self._size(tmp_path / "b", None))

    @pytest.mark.parametrize("bad", [0, -0.5, 1.5, float("nan"), float("inf"), "0.5", True])
    def test_a_factor_outside_zero_to_one_is_refused(self, bad):
        from bot.core.engine import RuneClawEngine
        from bot.skills.manual_trade import build_manual_idea, register_manual_idea
        engine = RuneClawEngine()
        idea = build_manual_idea("LONG", "BTC", 100.0, 94.0, 110.0, order_type="market")
        with pytest.raises(ValueError):
            register_manual_idea(engine, idea, None, size_factor=bad)
        assert idea.id not in engine._pending_ideas

    def test_the_factor_leaves_with_its_idea(self):
        from bot.core.engine import RuneClawEngine
        from bot.skills.manual_trade import build_manual_idea, register_manual_idea
        engine = RuneClawEngine()
        idea = build_manual_idea("LONG", "BTC", 100.0, 94.0, 110.0, order_type="market")
        register_manual_idea(engine, idea, None, size_factor=0.5)
        assert engine._signal_size_factor[idea.id] == 0.5
        engine._drop_pending_idea(idea.id)
        assert idea.id not in engine._signal_size_factor

    def test_the_kill_switch_takes_the_factors_with_the_book(self):
        # Driven as `tests/test_global_kill_switch.py` drives the halt: a bare
        # engine with its accounts faked, in paper, so nothing is flattened.
        from tests.test_global_kill_switch import _cfg, _engine, _FakeExec
        patcher = _cfg(live=False)
        try:
            engine = _engine(_FakeExec())
            engine._signal_size_factor = {"t1": 0.5}
            summary = _run(engine.emergency_halt_all("kill"))
        finally:
            patcher.stop()
        assert summary["pending_cleared"] == 2 and engine._pending_ideas == {}
        assert engine._signal_size_factor == {}


# ── the door and the real confirm ───────────────────────────────────────────

@pytest.mark.usefixtures("_quiet")
class TestThroughTheRealConfirm:
    """The door over the real ``engine.confirm_trade``, with only the venue,
    the compliance mint and the sync faked (``_confirming_engine``): every
    gate on the path runs, the risk re-check included."""

    def _desk(self, tmp_path, monkeypatch, *, atr, price=3500.0):
        from bot.skills.telegram_handler import TelegramHandler
        engine, idea = _confirming_engine(tmp_path)
        engine._drop_pending_idea(idea.id)
        engine._pending_atr.pop(idea.id, None)
        held = TelegramHandler(engine)
        held.users.seed_admin(ADMIN)
        snap = reading(row("ETHUSDT", side="short", trend="up", trend_multiplier="0.5",
                           atr=atr, close=str(price)))
        monkeypatch.setattr(v21_feed, "held_snapshot", lambda holder: snap)
        monkeypatch.setattr(v21_feed, "wall_clock_ms", lambda: NOW)
        monkeypatch.setattr(v21_feed, "feed_started", lambda holder: True)
        monkeypatch.setattr(v21_open, "_clock", lambda: 1000.0)
        engine.market_price = AsyncMock(return_value=price)
        engine.live_executor.futures_market_listed = AsyncMock(return_value=True)
        monkeypatch.setenv(v21_open.FLAG, "1")
        return held, engine

    def _open_and_confirm(self, held, open_count=0):
        update = _run(_open(held, market="ETH"))
        ok, _ = _card_ids(update)
        with patch("bot.core.engine.get_exchange_position_count",
                   new=AsyncMock(return_value=open_count)), \
             patch("bot.core.engine.invalidate_position_count_cache"):
            tap = _confirm(held, ok)
        return _plain(replies(update)[-1]), _plain(edits(tap)[-1])

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_against_the_trend_the_venue_gets_half_the_size(self, tmp_path, monkeypatch):
        held, engine = self._desk(tmp_path / "half", monkeypatch, atr="35")
        _, said = self._open_and_confirm(held)
        assert said.startswith("Allowed: within your limits"), said
        engine.live_executor.execute.assert_awaited_once()
        half = engine.live_executor.execute.await_args.args[1]

        with_trend = reading(row("ETHUSDT", side="short", trend="down", trend_multiplier="1.0",
                                 atr="35", close="3500.0"))
        held, engine = self._desk(tmp_path / "full", monkeypatch, atr="35")
        monkeypatch.setattr(v21_feed, "held_snapshot", lambda holder: with_trend)
        _, said = self._open_and_confirm(held)
        engine.live_executor.execute.assert_awaited_once()
        full = engine.live_executor.execute.await_args.args[1]
        assert full > 0 and half == pytest.approx(full / 2, rel=1e-6)

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_the_volatility_guard_reads_the_card_s_atr_not_its_stop(self, tmp_path, monkeypatch):
        from bot.config import CONFIG
        # 4h ATR 3% of the price: 3 ATR is 9%, so the stop is the 8% cap. Read
        # off the stop, the ATR would be 8%, past the guard; the card's is 3%.
        guard = float(CONFIG.risk.volatility_guard_atr_pct)
        assert 3.0 < guard < 8.0, "the fixture no longer straddles the guard"
        held, engine = self._desk(tmp_path, monkeypatch, atr="105")
        card, said = self._open_and_confirm(held)
        assert "(8%:" in card
        assert said.startswith("Allowed: within your limits"), said
        engine.live_executor.execute.assert_awaited_once()

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_five_open_positions_are_refused_in_the_gate_s_words(self, tmp_path, monkeypatch):
        held, engine = self._desk(tmp_path, monkeypatch, atr="35")
        _, said = self._open_and_confirm(held, open_count=5)
        assert said.startswith("Blocked by your rule: Trade REJECTED"), said
        assert "MAX_POSITIONS" in said
        engine.live_executor.execute.assert_not_awaited()
        assert not engine._pending_ideas and not engine._pending_atr
        assert not engine._signal_size_factor

    @pytest.mark.usefixtures("suspended_file", "env_live")
    def test_live_off_is_a_paper_fill_and_nothing_reaches_the_venue(self, tmp_path, monkeypatch):
        held, engine = self._desk(tmp_path, monkeypatch, atr="35")
        RUNTIME.set_live_suspended(True)
        card, said = self._open_and_confirm(held)
        assert card.startswith("v2.1 Open · PAPER")
        assert said.startswith("Allowed: within your limits") and "[PAPER]" in said, said
        engine.live_executor.execute.assert_not_awaited()


# ── one reading of "Bitget lists this perpetual" ────────────────────────────

class TestTheListing:
    def test_the_executor_answers_from_the_venue_market_list(self):
        from bot.core.engine import RuneClawEngine
        executor = RuneClawEngine().live_executor
        exchange = MagicMock()
        exchange.load_markets = AsyncMock(return_value={
            "BTC/USDT:USDT": {"symbol": "BTC/USDT:USDT", "swap": True},
            "SNEK/USDT": {"symbol": "SNEK/USDT", "swap": False}})
        executor._get_exchange = AsyncMock(return_value=exchange)
        assert _run(executor.futures_market_listed("BTC/USDT")) is True
        assert _run(executor.futures_market_listed("SNEK/USDT")) is False

    def test_a_list_nobody_could_read_raises(self):
        from bot.core.engine import RuneClawEngine
        executor = RuneClawEngine().live_executor
        exchange = MagicMock()
        exchange.load_markets = AsyncMock(side_effect=ConnectionError("down"))
        executor._get_exchange = AsyncMock(return_value=exchange)
        with pytest.raises(ConnectionError):
            _run(executor.futures_market_listed("BTC/USDT"))

    def test_the_execute_gate_asks_the_same_reading(self):
        import ast
        import inspect

        from bot.core import live_executor
        tree = ast.parse(inspect.getsource(live_executor))
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
                 and isinstance(n.func, ast.Name) and n.func.id == "lists_swap"]
        assert len(calls) == 2, "the execute gate and futures_market_listed share one predicate"
