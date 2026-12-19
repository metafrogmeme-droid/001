"""A person's paper orders and paper positions are never hidden behind the
exchange, and their live ones are never hidden behind the paper toggle.

THE REPORT (the owner, 19 December 2026, on a resting paper limit
`TI-15b817c9`). `/orders` and `/positions` asked "is the bot live and does this
caller resolve to an executor?" and, on yes, read the exchange and nothing
else. An admin with `/paper on` holding a resting paper limit was told "No
pending orders on Bitget right now" by one and "No open positions or pending
orders right now" by the other, while the order sat on their own practice
book.

THE RULE (`bot/core/paper_book_view.py`): the caller's practice book is read
for every person in every state; the venue is asked unless the caller's
confirms are paper AND the bot tracks nothing live for them; a caller with
both is shown both, each under its own heading.

These drive the real `RuneClawEngine` (its real `confirm_is_practice`,
`viewer_executor` and practice books), the real Telegram handlers, the real
`get_orders` skill and the real gateway door. The admin is an operator by
`TELEGRAM_CHAT_ID`, and `/paper on` is the user store's own opt-in, so the
fixture states both arms the way production reaches them.

Every assertion has its other arm: a live-mode caller with no paper holdings
is shown exactly what they were shown before, and a `[PAPER]` button can be
told from a live one by what it closes.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace as NS

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

import bot.web.user_gateway as ug
from bot.compat import UTC
from bot.config import CONFIG
from bot.core import open_orders as oo
from bot.core import paper_book_view as pbv
from bot.core.engine import RuneClawEngine
from bot.core.live_executor import LivePosition
from bot.formatters import signal_card as sc
from bot.skills import telegram_handler as th
from bot.skills import trading_commands as tc
from bot.utils.models import Direction, TradeIdea
from bot.utils.user_store import UserStore
from tests.test_my_open_orders_reaches_the_exchange import _Exchange, _Executor, _limit

ADMIN = "4242"
MEMBER = "777"
LIMIT_ID = "TI-15b817c9"


class _Venue(_Exchange):
    """The fake venue, with the position read /positions falls back to."""

    def __init__(self, *a, positions=None, raise_positions=None, **kw):
        super().__init__(*a, **kw)
        self.positions = positions or []
        self.raise_positions = raise_positions

    async def fetch_positions(self):
        self.calls.append(("fetch_positions",))
        if self.raise_positions:
            raise self.raise_positions
        return list(self.positions)

    async def create_order(self, **kw):
        self.calls.append(("create_order", kw))
        raise AssertionError("a venue order was placed")


class _LiveBook(_Executor):
    """The operator's executor: what the bot tracks live, and every time the
    venue behind it was reached."""

    def __init__(self, exchange, live=()):
        super().__init__(exchange)
        self._positions = {p.trade_id: p for p in live}
        self.closed_positions: list = []
        self.venue_asks = 0
        self.closed: list = []

    @property
    def open_positions(self):
        return [p for p in self._positions.values() if p.status == "open"]

    async def _get_exchange(self):
        self.venue_asks += 1
        return self._exchange

    async def last_price(self, symbol):
        self.venue_asks += 1
        return self._exchange.tickers.get(symbol)

    async def close_position(self, trade_id, reason):
        # Recorded, then refused: the handler reports a failed close, and the
        # test reads `closed` to see which book the tap reached.
        self.closed.append(trade_id)
        raise RuntimeError("venue refused the close")


def _live_pos(tid="TI-live0001", symbol="SOL/USDT:USDT"):
    return LivePosition(trade_id=tid, symbol=symbol, direction="LONG", entry_price=150.0,
                        quantity=1.0, cost_usd=30.0, stop_loss=145.0, take_profit=165.0,
                        leverage=5, sl_order_id="s1")


def _idea(tid, asset="BTC/USDT", entry=100.0, order_type="limit"):
    return TradeIdea(id=tid, asset=asset, direction=Direction.LONG, entry_price=entry,
                     stop_loss=entry * 0.98, take_profit=entry * 1.06, confidence=0.8,
                     reasoning="paper", source="scan", order_type=order_type,
                     timestamp=datetime.now(UTC))


@pytest.fixture
def world(monkeypatch, tmp_path):
    monkeypatch.setattr(type(CONFIG), "is_live", lambda self: True)
    prev = (CONFIG.telegram.chat_id, CONFIG.telegram.admin_ids, CONFIG.paper_sim_opt_in_enabled)
    object.__setattr__(CONFIG.telegram, "chat_id", ADMIN)
    object.__setattr__(CONFIG.telegram, "admin_ids", "")
    object.__setattr__(CONFIG, "paper_sim_opt_in_enabled", True)
    try:
        eng = RuneClawEngine()
        store = UserStore(path=str(tmp_path / "users.json"))
        # The admin's own record says admin. A bare `register` admits a
        # person as a self-admitted paper account, whose confirms are paper
        # whatever TELEGRAM_CHAT_ID says: the member below is that.
        store.register(int(ADMIN), name="admin", auto_role="admin")
        store.register(int(MEMBER), name="member")
        eng._user_store = store
        venue = _Venue(account=[_limit()], tickers={"BTC/USDT:USDT": 61000.0,
                                                   "SOL/USDT:USDT": 153.0})
        eng.live_executor = _LiveBook(venue)

        async def _no_market():
            raise RuntimeError("no market feed in this suite")
        eng.scanner = NS(_get_exchange=_no_market)
        w = NS(eng=eng, store=store, venue=venue, ex=eng.live_executor)
        # The fixture can produce both states it names.
        assert eng.confirm_is_practice(ADMIN) is False, "the admin starts in live mode"
        assert eng.confirm_is_practice(MEMBER) is True, "a member's confirms are paper"
        assert eng.viewer_executor(ADMIN) is w.ex and eng.viewer_executor(MEMBER) is None
        yield w
    finally:
        object.__setattr__(CONFIG.telegram, "chat_id", prev[0])
        object.__setattr__(CONFIG.telegram, "admin_ids", prev[1])
        object.__setattr__(CONFIG, "paper_sim_opt_in_enabled", prev[2])


def _paper_on(w, uid=ADMIN):
    assert w.store.set_sim_opt_in(int(uid), True) is True
    assert w.eng.confirm_is_practice(uid) is True, "/paper on did not take"


def _rest_limit(w, uid=ADMIN, tid=LIMIT_ID, asset="BTC/USDT", mark=101.0):
    book = w.eng.user_portfolios.get(uid)
    book.rest_limit(_idea(tid, asset), 100.0, leverage=2, placed_market=mark,
                    expires_in_seconds=4 * 3600, chase_allowed=True)
    book.mark_to_market({asset: mark})
    return book


def _open_paper(w, uid=ADMIN, tid="TI-paper001", asset="ETH/USDT", entry=2000.0, mark=2050.0):
    book = w.eng.user_portfolios.get(uid)
    book.open_position(_idea(tid, asset, entry, order_type="market"), 50.0, leverage=2)
    book.mark_to_market({asset: mark})
    return book


def _track_live(w, pos=None):
    pos = pos or _live_pos()
    w.ex._positions[pos.trade_id] = pos
    return pos


def _orders_text(w, uid=ADMIN):
    reading = asyncio.run(oo.open_orders_for(w.eng, uid))
    return reading, oo.render_open_orders_html(reading)


# ── the handlers, driven ────────────────────────────────────────────────────

def _handler(w, monkeypatch):
    h = th.TelegramHandler(w.eng)
    # The handler wires its own user store onto the engine; this suite's
    # store (the admin's record, `/paper on`) is the one both read.
    h.users = w.store
    w.eng._user_store = w.store
    sent: list = []
    cards: list = []
    monkeypatch.setattr(sc, "render_position_card", lambda d: (cards.append(d), b"PNG")[1])
    monkeypatch.setattr(tc, "live_account_absence", lambda _uid: "absent")

    async def _send(update, text, *a, **k):
        sent.append((text, k.get("reply_markup")))

    async def _send_photo(update, png, caption, reply_markup=None, **k):
        sent.append((caption, reply_markup))
        return True
    h._send = _send
    h._send_photo = _send_photo
    return h, sent, cards


def _update(uid):
    return NS(effective_user=NS(id=int(uid)), effective_chat=None, message=None,
              callback_query=None)


def _run_cmd(h, name, uid):
    fn = getattr(th.TelegramHandler, name)
    fn = getattr(fn, "__wrapped__", fn)
    asyncio.run(fn(h, _update(uid), None))


def _texts(sent):
    return "\n".join(str(t) for t, _ in sent)


def _buttons(sent):
    return [b.callback_data for _, kb in sent if kb for row in kb.inline_keyboard for b in row]


# ── /orders: the report ─────────────────────────────────────────────────────

class TestOrders:
    def test_an_admin_with_paper_on_sees_their_resting_paper_limit(self, world, monkeypatch):
        _paper_on(world)
        _rest_limit(world)
        h, sent, _ = _handler(world, monkeypatch)
        _run_cmd(h, "_cmd_orders", ADMIN)
        text = _texts(sent)
        assert "[PAPER] Resting paper limit orders (1)" in text, text
        assert f"ID: <code>{LIMIT_ID}</code>" in text and "BTCUSDT LONG" in text, text
        assert "Limit: <code>$100.0000</code>" in text, text
        # The sentence of the report is not said, and the venue is not asked.
        assert "No pending orders on" not in text, text
        assert "the exchange was not asked" in text, text
        assert world.ex.venue_asks == 0 and world.venue.calls == []

    def test_the_other_arm_a_live_mode_admin_is_still_asked_of_the_venue(self, world, monkeypatch):
        # No `/paper on`, no paper holdings: the card is the venue's, unchanged.
        reading, text = _orders_text(world)
        assert world.ex.venue_asks > 0
        assert reading.unavailable is None and reading.practice is False
        assert text == oo._venue_orders_html(reading)
        assert "Limit: <code>$60,000.0000</code>" in text and "[PAPER]" not in text

    def test_a_live_mode_admin_with_a_paper_limit_gets_a_separate_paper_section(self, world):
        _rest_limit(world)
        reading, text = _orders_text(world)
        assert world.ex.venue_asks > 0, "a live-mode caller's venue is still read"
        assert "Limit: <code>$60,000.0000</code>" in text, text
        assert "[PAPER] Resting paper limit orders (1)" in text and LIMIT_ID in text, text
        # The venue's own orders first, the practice book under its own heading.
        assert text.index("$60,000.0000") < text.index("[PAPER] Resting"), text

    def test_the_command_sends_the_paper_section_for_a_live_mode_admin(self, world, monkeypatch):
        _rest_limit(world)
        h, sent, _ = _handler(world, monkeypatch)
        _run_cmd(h, "_cmd_orders", ADMIN)
        text = _texts(sent)
        assert LIMIT_ID in text and "[PAPER] Resting paper limit orders (1)" in text, text

    def test_the_paper_section_goes_out_beside_the_picture_card(self, world, monkeypatch):
        # The PNG holds the venue's orders, and then the text is not sent. The
        # caller's [PAPER] limits are not on the picture, so they go out as
        # their own message.
        _rest_limit(world)
        h, sent, _ = _handler(world, monkeypatch)
        photos: list = []
        monkeypatch.setattr(sc, "render_orders_card", lambda rows, **k: b"PNG")

        async def _send_photo(**kw):
            photos.append(kw)
        update = NS(effective_user=NS(id=int(ADMIN)), effective_chat=NS(id=int(ADMIN)),
                    message=None, callback_query=None,
                    get_bot=lambda: NS(send_photo=_send_photo))
        fn = getattr(th.TelegramHandler._cmd_orders, "__wrapped__", th.TelegramHandler._cmd_orders)
        asyncio.run(fn(h, update, None))
        text = _texts(sent)
        assert len(photos) == 1, "the picture card was not sent, so this is not that arm"
        assert "Limit: <code>$60,000.0000</code>" not in text, "the venue text went out too"
        assert "[PAPER] Resting paper limit orders (1)" in text and LIMIT_ID in text, text

    def test_paper_on_does_not_hide_a_live_order_the_bot_still_tracks(self, world):
        # The same defect, reversed: `/paper on` with a live trade open.
        _paper_on(world)
        _rest_limit(world)
        _track_live(world)
        reading, text = _orders_text(world)
        assert world.ex.venue_asks > 0 and reading.unavailable is None
        assert "Limit: <code>$60,000.0000</code>" in text, text
        assert text.index("[PAPER] Resting") < text.index("$60,000.0000"), text

    def test_an_unreadable_practice_book_is_said_and_the_venue_card_stands(self, world, monkeypatch):
        books = world.eng.user_portfolios
        real_get = books.get

        def _get(uid, *a, **k):
            if str(uid) == ADMIN:
                raise OSError("disk says no: /secret/path")
            return real_get(uid, *a, **k)
        monkeypatch.setattr(books, "get", _get)
        reading, text = _orders_text(world)
        assert reading.paper_read is False and reading.paper_error == "OSError"
        assert "[PAPER] Paper orders: COULD NOT BE READ" in text and "(OSError)" in text, text
        assert "/secret/path" not in text and "disk says no" not in text
        assert "No resting paper limit" not in text
        assert "Limit: <code>$60,000.0000</code>" in text, "the venue's orders are still shown"

    def test_a_member_sees_their_paper_limit_and_never_the_operators_orders(self, world):
        _rest_limit(world, uid=MEMBER, tid="TI-member01", asset="ETH/USDT", mark=2050.0)
        reading, text = _orders_text(world, uid=MEMBER)
        assert reading.unavailable == "no_account" and reading.practice is True
        assert "TI-member01" in text and "[PAPER] Resting paper limit orders (1)" in text, text
        assert "No linked live account" in text
        assert "60,000" not in text and "BTCUSDT" not in text, text
        assert world.ex.venue_asks == 0, "the operator's venue was read for a member"

    def test_one_persons_paper_limit_is_not_another_persons(self, world):
        _rest_limit(world, uid=MEMBER, tid="TI-member01")
        _paper_on(world)
        reading, text = _orders_text(world)
        assert reading.paper == [] and reading.paper_read is True
        assert "TI-member01" not in text
        assert "<b>[PAPER]</b> No resting paper limit orders right now." in text, text

    @pytest.mark.parametrize("system", ["", "auto"])
    def test_the_system_context_is_not_a_person_and_reads_no_practice_book(self, world, system):
        asked: list = []
        books = world.eng.user_portfolios
        real_get = books.get
        books.get = lambda uid, *a, **k: (asked.append(uid), real_get(uid, *a, **k))[1]
        reading = asyncio.run(oo.open_orders_for(world.eng, system))
        assert reading.paper_read is None and reading.paper == [] and asked == []
        assert oo.render_open_orders_html(reading) == oo._venue_orders_html(reading)

    def test_the_tool_says_what_the_command_says(self, world, monkeypatch):
        from bot.skills.skill_registry import GetOrdersSkill
        _paper_on(world)
        _rest_limit(world)
        out = asyncio.run(GetOrdersSkill().execute(world.eng, user_id=ADMIN))
        h, sent, _ = _handler(world, monkeypatch)
        _run_cmd(h, "_cmd_orders", ADMIN)
        assert LIMIT_ID in str(out) and "[PAPER] Resting paper limit orders (1)" in str(out), out
        assert any(str(t) in str(out) for t, _ in sent if LIMIT_ID in str(t)), (out, sent)

    def test_paper_mode_lists_the_resting_limit_where_it_said_there_was_no_book(self, world, monkeypatch):
        monkeypatch.setattr(type(CONFIG), "is_live", lambda self: False)
        _rest_limit(world)
        reading, text = _orders_text(world)
        assert reading.unavailable == "paper" and LIMIT_ID in text, text
        assert world.ex.venue_asks == 0


# ── /positions: the report ──────────────────────────────────────────────────

class TestPositions:
    def test_an_admin_with_paper_on_sees_their_paper_position_and_limit(self, world, monkeypatch):
        _paper_on(world)
        _open_paper(world)
        _rest_limit(world)
        h, sent, cards = _handler(world, monkeypatch)
        _run_cmd(h, "_cmd_open_positions", ADMIN)
        text = _texts(sent)
        assert pbv.PRACTICE_VENUE_NOT_ASKED in text, text
        assert "<b>ETHUSDT</b> [PAPER]" in text, text
        assert "[PAPER] PENDING ORDERS (1)" in text, text
        assert "resting on your practice book, not on the exchange" in text, text
        assert [c["symbol"] for c in cards] == ["ETH/USDT"] and cards[0]["is_live"] is False
        # Every button names the practice book.
        assert sorted(_buttons(sent)) == sorted([
            "pos_details_paper.ETHUSDT", f"pos_close_paper.ETHUSDT:{ADMIN}",
            f"pos_close_paper.{LIMIT_ID}:{ADMIN}"]), _buttons(sent)
        assert world.ex.venue_asks == 0 and world.venue.calls == [], "the exchange was asked"

    def test_the_other_arm_a_live_mode_admin_with_no_paper_holdings(self, world, monkeypatch):
        _track_live(world)
        h, sent, cards = _handler(world, monkeypatch)
        _run_cmd(h, "_cmd_open_positions", ADMIN)
        text = _texts(sent)
        assert "[PAPER]" not in text and "practice book" not in text.lower(), text
        assert "<b>SOLUSDT</b> LIVE" in text, text
        assert [c["is_live"] for c in cards] == [True]
        assert _buttons(sent) == ["pos_details_TI-live0001", f"pos_close_TI-live0001:{ADMIN}"]

    def test_a_live_mode_admin_with_paper_holdings_sees_both_books_apart(self, world, monkeypatch):
        _track_live(world)
        _open_paper(world)
        _rest_limit(world)
        h, sent, cards = _handler(world, monkeypatch)
        _run_cmd(h, "_cmd_open_positions", ADMIN)
        text = _texts(sent)
        assert "<b>SOLUSDT</b> LIVE" in text and "<b>ETHUSDT</b> [PAPER]" in text, text
        # The live book first, the practice book under its own heading.
        assert text.index("<b>SOLUSDT</b> LIVE") < text.index("[PAPER] OPEN POSITIONS (1)"), text
        assert "Nothing in this section is on the exchange." in text, text
        assert "[PAPER] PENDING ORDERS (1)" in text, text
        assert [(c["symbol"], c["is_live"]) for c in cards] == [
            ("SOL/USDT:USDT", True), ("ETH/USDT", False)]
        # The header total of one book does not fold the other in.
        headers = [str(t) for t, _ in sent if "OPEN POSITIONS (" in str(t)]
        assert len(headers) == 2 and all("(1)" in hd for hd in headers), headers
        # A live button and a paper button cannot be confused.
        assert sorted(_buttons(sent)) == sorted([
            "pos_details_TI-live0001", f"pos_close_TI-live0001:{ADMIN}",
            "pos_details_paper.ETHUSDT", f"pos_close_paper.ETHUSDT:{ADMIN}",
            f"pos_close_paper.{LIMIT_ID}:{ADMIN}"]), _buttons(sent)

    def test_a_flat_live_book_is_said_above_the_paper_section(self, world, monkeypatch):
        _rest_limit(world)
        h, sent, _ = _handler(world, monkeypatch)
        _run_cmd(h, "_cmd_open_positions", ADMIN)
        text = _texts(sent)
        assert "no open live positions or pending live orders" in text, text
        assert text.index("no open live positions") < text.index("[PAPER] PENDING ORDERS (1)"), text
        assert ("fetch_positions",) in world.venue.calls, "a live-mode caller's venue is read"

    def test_paper_on_does_not_hide_a_live_position_the_bot_tracks(self, world, monkeypatch):
        _paper_on(world)
        _track_live(world)
        _open_paper(world)
        h, sent, cards = _handler(world, monkeypatch)
        _run_cmd(h, "_cmd_open_positions", ADMIN)
        text = _texts(sent)
        assert "<b>SOLUSDT</b> LIVE" in text and "<b>ETHUSDT</b> [PAPER]" in text, text
        # Their confirms are paper, so the practice book leads.
        assert text.index("<b>ETHUSDT</b> [PAPER]") < text.index("<b>SOLUSDT</b> LIVE"), text
        assert pbv.PRACTICE_VENUE_NOT_ASKED not in text, "the venue WAS asked here"

    def test_an_unreadable_practice_book_does_not_take_the_live_listing_down(self, world, monkeypatch):
        _track_live(world)
        book = _open_paper(world)
        monkeypatch.setattr(type(book), "open_positions",
                            property(lambda self: (_ for _ in ()).throw(OSError("/secret"))))
        h, sent, cards = _handler(world, monkeypatch)
        _run_cmd(h, "_cmd_open_positions", ADMIN)
        text = _texts(sent)
        assert "<b>SOLUSDT</b> LIVE" in text, text
        assert "[PAPER] Practice book: COULD NOT BE READ" in text and "(OSError)" in text, text
        assert "/secret" not in text

    def test_nothing_on_either_book_is_the_plain_none(self, world, monkeypatch):
        h, sent, _ = _handler(world, monkeypatch)
        _run_cmd(h, "_cmd_open_positions", ADMIN)
        text = _texts(sent)
        assert "[PAPER]" not in text and "COULD NOT BE READ" not in text, text
        assert len(sent) == 1, sent

    def test_a_venue_that_did_not_answer_is_not_no_positions(self, world, monkeypatch):
        world.venue.raise_positions = RuntimeError("venue 502")
        h, sent, _ = _handler(world, monkeypatch)
        _run_cmd(h, "_cmd_open_positions", ADMIN)
        text = _texts(sent)
        assert "Live positions: COULD NOT BE READ" in text and "(RuntimeError)" in text, text
        assert "502" not in text

    def test_a_member_sees_their_paper_book_and_nothing_of_the_operators(self, world, monkeypatch):
        _track_live(world)
        _open_paper(world, uid=MEMBER, tid="TI-m-paper", asset="XRP/USDT", entry=2.0, mark=2.1)
        h, sent, cards = _handler(world, monkeypatch)
        _run_cmd(h, "_cmd_open_positions", MEMBER)
        text = _texts(sent)
        assert "<b>XRPUSDT</b> [PAPER]" in text and "SOL" not in text, text
        assert [c["symbol"] for c in cards] == ["XRP/USDT"]
        assert world.ex.venue_asks == 0


# ── the buttons on a [PAPER] card ───────────────────────────────────────────

class TestTheReading:
    """`book_view`, the one decision the three surfaces share."""

    def _engine(self, answer):
        def _ask(uid):
            if isinstance(answer, Exception):
                raise answer
            return answer
        return NS(confirm_is_practice=_ask)

    def test_only_a_real_true_from_the_engine_is_practice(self):
        assert pbv.confirms_are_paper(self._engine(True), ADMIN) is True
        for not_an_answer in (False, None, "yes", 1, RuntimeError("store down")):
            assert pbv.confirms_are_paper(self._engine(not_an_answer), ADMIN) is False, not_an_answer
        assert pbv.confirms_are_paper(NS(), ADMIN) is False, "an engine with no such reading"

    @pytest.mark.parametrize("nobody", ["", "auto", None, 4242])
    def test_the_unattended_contexts_are_not_a_person(self, nobody):
        # `confirm_is_practice("")` answers about the bot (its unattended
        # confirms), never about a caller.
        assert pbv.confirms_are_paper(self._engine(True), nobody) is False

    def test_the_venue_is_skipped_only_for_a_practice_caller_the_bot_tracks_nothing_for(self):
        flat, holding = NS(_positions={}), NS(_positions={"TI-1": object()})
        assert pbv.book_view(self._engine(True), ADMIN, flat) == (True, False)
        assert pbv.book_view(self._engine(True), ADMIN, holding) == (True, True)
        assert pbv.book_view(self._engine(False), ADMIN, flat) == (False, True)
        assert pbv.book_view(self._engine(False), ADMIN, holding) == (False, True)
        assert pbv.book_view(self._engine(True), ADMIN, None) == (True, False)
        assert pbv.book_view(self._engine(False), ADMIN, None) == (False, False)

    def test_a_record_that_cannot_be_read_is_not_nothing(self):
        # No `_positions` at all, or one that raises: the venue is asked.
        class _Broken:
            @property
            def _positions(self):
                raise OSError("state file unreadable")
        assert pbv.tracks_nothing_live(NS()) is False
        assert pbv.tracks_nothing_live(_Broken()) is False
        assert pbv.book_view(self._engine(True), ADMIN, _Broken()) == (True, True)


class TestTheMarker:
    def test_a_marked_ident_names_the_practice_book_and_an_unmarked_one_does_not(self):
        assert pbv.paper_ident("BTCUSDT") == "paper.BTCUSDT"
        assert pbv.split_paper_ident("paper.BTCUSDT") == ("BTCUSDT", True)
        assert pbv.split_paper_ident("paper.TI-15b817c9") == ("TI-15b817c9", True)
        assert pbv.split_paper_ident("BTCUSDT") == ("BTCUSDT", False)
        assert pbv.split_paper_ident("TI-15b817c9") == ("TI-15b817c9", False)
        # A pair that merely starts with the letters is not marked.
        assert pbv.split_paper_ident("PAPERUSDT") == ("PAPERUSDT", False)

    def test_the_owner_tag_still_splits_off_a_marked_ident(self):
        rest = f"{pbv.paper_ident(LIMIT_ID)}:{ADMIN}"
        ident, owner = th.TelegramHandler._split_pos_close_owner(rest)
        assert owner == ADMIN and pbv.split_paper_ident(ident) == (LIMIT_ID, True)

    def test_a_callback_stays_inside_telegrams_64_bytes(self):
        data = f"pos_close_{pbv.paper_ident('1000000MOGUSDT')}:9999999999"
        assert len(data.encode()) <= 64, data


def _tap(w, monkeypatch, data, uid=ADMIN):
    """Tap a button as `uid` on the real callback handler."""
    from bot.skills import callback_handler as cb
    h, sent, cards = _handler(w, monkeypatch)
    h._check_auth = lambda update: True
    h._limiter = NS(allow=lambda _uid: True)

    async def _noop(*a, **k):
        return None

    async def _analysis(exchange, symbol, timeframe="1h"):
        return {"price": 2050.0}

    async def _market_price(asset):
        return 2050.0

    async def _market_exchange():
        return NS()
    monkeypatch.setattr(cb, "fetch_analysis_data", _analysis)
    monkeypatch.setattr("bot.skills.chart_renderer.build_position_chart", _noop)
    w.eng.market_price = _market_price
    w.eng.get_exchange = _market_exchange
    update = NS(callback_query=NS(data=data, answer=_noop,
                                  message=NS(edit_reply_markup=_noop, chat_id=int(uid))),
                effective_user=NS(id=int(uid), first_name="A"),
                effective_chat=NS(id=int(uid)), message=None)
    asyncio.run(h._handle_callback(update, NS()))
    return sent


class TestTheButtons:
    """The same pair on both books: ETH live and ETH paper."""

    def _both(self, world):
        live = _track_live(world, _live_pos("TI-live-eth", "ETH/USDT:USDT"))
        book = _open_paper(world)
        world.venue.positions = [{"symbol": "ETH/USDT:USDT", "contracts": 1.0, "side": "long",
                                  "entryPrice": 2000.0, "leverage": 5}]
        return live, book

    def test_close_on_a_paper_card_closes_the_paper_position_and_nothing_live(
            self, world, monkeypatch):
        live, book = self._both(world)
        sent = _tap(world, monkeypatch, f"pos_close_paper.ETHUSDT:{ADMIN}")
        text = _texts(sent)
        assert "Position Closed" in text, text
        assert book.open_positions == [], "the paper position is still open"
        assert world.ex.closed == [] and live.status == "open"
        assert world.ex.venue_asks == 0 and world.venue.calls == [], world.venue.calls

    def test_the_other_arm_an_unmarked_close_goes_to_the_live_book(self, world, monkeypatch):
        # What the marker prevents: by pair, the live executor is tried first.
        live, book = self._both(world)
        _tap(world, monkeypatch, f"pos_close_ETHUSDT:{ADMIN}")
        assert world.ex.closed == ["TI-live-eth"], "the live close was not attempted"
        assert len(book.open_positions) == 1

    def test_a_paper_close_never_falls_through_to_the_venue_when_nothing_matches(
            self, world, monkeypatch):
        # No paper ETH, a venue ETH the bot does not track: an unmarked close
        # would reach the exchange's own position by pair and close it.
        world.venue.positions = [{"symbol": "ETH/USDT:USDT", "contracts": 1.0, "side": "long",
                                  "entryPrice": 2000.0, "leverage": 5}]
        sent = _tap(world, monkeypatch, f"pos_close_paper.ETHUSDT:{ADMIN}")
        assert "nothing was closed" in _texts(sent), _texts(sent)
        assert world.venue.calls == [] and world.ex.venue_asks == 0

    def test_cancel_on_a_paper_limit_drops_it_and_reaches_no_executor(self, world, monkeypatch):
        _track_live(world)
        book = _rest_limit(world)
        sent = _tap(world, monkeypatch, f"pos_close_paper.{LIMIT_ID}:{ADMIN}")
        assert "paper limit cancelled" in _texts(sent), _texts(sent)
        assert book.pending_limits == []
        assert world.ex.venue_asks == 0 and world.ex.closed == []

    def test_another_persons_marked_button_is_refused(self, world, monkeypatch):
        book = _rest_limit(world)
        sent = _tap(world, monkeypatch, f"pos_close_paper.{LIMIT_ID}:{ADMIN}", uid=MEMBER)
        assert "Access denied" in _texts(sent), _texts(sent)
        assert len(book.pending_limits) == 1

    def test_details_on_a_paper_card_reads_the_paper_position(self, world, monkeypatch):
        self._both(world)
        sent = _tap(world, monkeypatch, "pos_details_paper.ETHUSDT")
        text = _texts(sent)
        assert "<b>ETHUSDT</b> [PAPER]" in text and " LIVE" not in text, text
        # ...and its own Close and Refresh stay on the practice book.
        assert sorted(_buttons(sent)) == sorted([
            f"pos_close_paper.ETHUSDT:{ADMIN}", "pos_details_paper.ETHUSDT"]), _buttons(sent)
        assert world.ex.venue_asks == 0

    def test_the_other_arm_an_unmarked_details_reads_the_live_position(self, world, monkeypatch):
        self._both(world)
        sent = _tap(world, monkeypatch, "pos_details_ETHUSDT")
        text = _texts(sent)
        assert "<b>ETHUSDT</b> LIVE" in text, text
        assert f"pos_close_TI-live-eth:{ADMIN}" in _buttons(sent), _buttons(sent)


# ── the website's door ──────────────────────────────────────────────────────

def _positions(w, monkeypatch, uid):
    app = web.Application()
    app["engine"] = w.eng
    app["tg_handler"] = NS(users=NS(register=lambda *a, **k: None))
    monkeypatch.setattr(ug, "_guard_user", lambda *a, **k: None)
    req = make_mocked_request("GET", f"/positions?telegram_id={uid}", app=app)
    resp = asyncio.run(ug.handle_positions(req))
    return resp.status, json.loads(resp.text)


class TestTheGateway:
    def test_an_admin_with_paper_on_is_sent_their_practice_book(self, world, monkeypatch):
        _paper_on(world)
        _open_paper(world)
        _rest_limit(world)
        status, body = _positions(world, monkeypatch, ADMIN)
        assert status == 200 and body["live"] is False and body["venue_not_asked"] is True
        assert [(p["symbol"], p["paper"]) for p in body["positions"]] == [("ETH/USDT", True)]
        assert [(p["trade_id"], p["paper"]) for p in body["paper_pending"]] == [(LIMIT_ID, True)]
        assert body["paper_positions"] == [] and body["paper_read"] is True
        assert world.ex.venue_asks == 0

    def test_a_live_mode_admin_is_sent_both_books_apart(self, world, monkeypatch):
        _track_live(world)
        _open_paper(world)
        _rest_limit(world)
        status, body = _positions(world, monkeypatch, ADMIN)
        assert status == 200 and body["live"] is True and body["venue_not_asked"] is False
        assert [p["symbol"] for p in body["positions"]] == ["SOL/USDT:USDT"]
        assert all("paper" not in p for p in body["positions"])
        assert body["count"] == 1, "the live count folded the practice book in"
        assert [p["symbol"] for p in body["paper_positions"]] == ["ETH/USDT"]
        assert [p["trade_id"] for p in body["paper_pending"]] == [LIMIT_ID]

    def test_the_other_arm_no_paper_holdings_sends_empty_lists_that_were_read(
            self, world, monkeypatch):
        _track_live(world)
        status, body = _positions(world, monkeypatch, ADMIN)
        assert body["live"] is True and body["paper_read"] is True
        assert body["paper_positions"] == [] and body["paper_pending"] == []

    def test_paper_on_does_not_hide_a_tracked_live_position(self, world, monkeypatch):
        _paper_on(world)
        _track_live(world)
        _open_paper(world)
        status, body = _positions(world, monkeypatch, ADMIN)
        assert body["live"] is True and body["venue_not_asked"] is False
        assert [p["symbol"] for p in body["positions"]] == ["SOL/USDT:USDT"]
        assert [p["symbol"] for p in body["paper_positions"]] == ["ETH/USDT"]

    def test_an_unreadable_practice_book_beside_a_live_one_is_flagged_not_empty(
            self, world, monkeypatch):
        _track_live(world)
        book = _open_paper(world)
        monkeypatch.setattr(type(book), "open_positions",
                            property(lambda self: (_ for _ in ()).throw(OSError("/secret"))))
        status, body = _positions(world, monkeypatch, ADMIN)
        assert status == 200 and body["paper_read"] is False
        assert [p["symbol"] for p in body["positions"]] == ["SOL/USDT:USDT"]
        assert "/secret" not in json.dumps(body)

    def test_a_member_is_sent_their_own_book_and_nothing_of_the_operators(self, world, monkeypatch):
        _track_live(world)
        _rest_limit(world, uid=MEMBER, tid="TI-member01", asset="XRP/USDT", mark=2.1)
        status, body = _positions(world, monkeypatch, MEMBER)
        assert body["live"] is False and body["positions"] == []
        assert body["venue_not_asked"] is False, "a member has no venue to skip"
        assert [p["trade_id"] for p in body["paper_pending"]] == ["TI-member01"]
        assert "SOL" not in json.dumps(body)
