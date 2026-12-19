"""``/v21trade`` and its two buttons, through the real Telegram handler.

The real ``TelegramHandler`` (its guard, its callback dispatcher, its
``_send``) over the real desk and the in-memory Bitget of the desk suite.
What is pinned:

* off by default: with the switch unset the command and a tap both answer
  "off" and nothing is read;
* the desk is admin only: in the command's branch, at the button's
  permission row and its branch, and again at the desk's own allowlist. A
  caller who is not an admin is handed to the PAPER card of v2.1 Open for a
  market and refused every other word (``close``, ``kill``, ``resume``);
* private chat only: a group never sees a ticket, a limit or a position;
* nothing is placed by the command; one tap of OK places one order, once;
* another admin's tap does not confirm a ticket and does not burn it;
* the keeper task starts and stops with the monitor and tells the admin
  whose position it is, in their own chat.
"""
from __future__ import annotations

import asyncio
import html
import logging
import re
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import pytest

from bot.claw_guard.verdicts import ALLOW_TEXT, BLOCK_PREFIX, CONFIRM_PREFIX
from bot.core.v21_trade import book, cards, desk, flags, keeper, kill, venue
from bot.nlp.button_actions import (
    BUTTON_ACTIONS,
    CALLBACK_NO_PERMISSION,
    CALLBACK_PERMISSION,
    action_label,
    required_permission,
)
from bot.skills import alerts_monitor
from bot.skills import v21_trade_commands as door
from bot.skills.telegram_handler import TelegramHandler
from tests.test_an_alert_is_in_the_transcript import _store, _Users
from tests.test_telegram_commands import _make_handler, _make_update
from tests.test_v21_alerts import _MarketEngine, unstarted_host
from tests.test_v21_alerts import operator_chat as _alerts_operator_chat
from tests.test_v21_trade_desk import ALICE, BOB, DEMO_ENV, STRANGER, World

TRADER = "2002"
_TAG = re.compile(r"<[^>]+>")


def visible(text: str) -> str:
    return html.unescape(_TAG.sub("", text))


@pytest.fixture()
def world(tmp_path) -> World:
    return World(tmp_path, env=DEMO_ENV, demo=True)


@pytest.fixture()
def handler(world):
    """The real handler. ALICE and BOB are admins, TRADER trades, on the world's desk."""
    held = _make_handler()
    for admin in (ALICE, BOB):
        held.users.seed_admin(admin)
    held.users.authorize(TRADER, role="trader", by=ALICE)
    held.engine._v21_trade_desk = world.desk
    return held


def typed(who: str, *args: str, private: bool = True):
    update, ctx = _make_update(user_id=int(who), text="/v21trade " + " ".join(args),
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


def keyboard(update) -> list[tuple[str, str]]:
    """The buttons on the last card a command answered with."""
    markup = update.message.reply_text.call_args.kwargs.get("reply_markup")
    if markup is None:
        return []
    return [(b.text, b.callback_data) for row in markup.inline_keyboard for b in row]


def edits(update) -> list[str]:
    return [call.args[0] for call in update.callback_query.edit_message_text.call_args_list]


def beside(update) -> list[str]:
    return [call.args[0] for call in update.callback_query.message.reply_text.call_args_list]


async def a_ticket(handler, who: str = ALICE, market: str = "BTC") -> tuple[str, str]:
    """(OK data, Cancel data) of a ticket ``who`` drew by typing the command."""
    update, ctx = typed(who, market)
    await handler._cmd_v21trade(update, ctx)
    buttons = keyboard(update)
    assert [label for label, _ in buttons] == ["✅ OK, place it", "Cancel"], replies(update)
    return buttons[0][1], buttons[1][1]


# --- off by default ----------------------------------------------------------------------------


async def test_with_the_switch_unset_the_command_and_a_tap_answer_off_and_read_nothing(
        handler, world):
    world.env.clear()
    for args in ((), ("BTC",), ("close", "BTC"), ("status",)):
        update, ctx = typed(ALICE, *args)
        await handler._cmd_v21trade(update, ctx)
        assert replies(update) == [cards.OFF_TEXT]
        assert keyboard(update) == []
    update, ctx = tapped(ALICE, cards.ok_data("aaaaaaaa"))
    await handler._handle_callback(update, ctx)
    assert edits(update)[-1] == cards.OFF_TEXT
    assert world.read == [] and world.signed() == []
    assert not world.book_path.exists()


def test_a_real_handler_with_no_desk_handed_in_makes_the_default_one_and_it_is_off(monkeypatch):
    for name in (flags.FLAG_ENABLED, flags.FLAG_DEMO, flags.FLAG_LIVE):
        monkeypatch.delenv(name, raising=False)
    held = _make_handler()
    held.users.seed_admin(ALICE)
    update, ctx = typed(ALICE, "BTC")
    asyncio.run(held._cmd_v21trade(update, ctx))
    assert replies(update) == [cards.OFF_TEXT]
    assert isinstance(held.engine._v21_trade_desk, desk.Desk)
    assert desk.desk_for(held.engine) is held.engine._v21_trade_desk, "one desk an engine"


# --- who may use it ----------------------------------------------------------------------------


async def test_the_command_is_registered_on_the_handler_and_guarded():
    assert issubclass(TelegramHandler, door.V21TradeCommands)
    assert TelegramHandler._cmd_v21trade is door.V21TradeCommands._cmd_v21trade
    # `@guard` wraps the body: the function a caller reaches is the wrapper.
    assert TelegramHandler._cmd_v21trade.__wrapped__.__name__ == "_cmd_v21trade"


async def test_a_role_without_the_admin_permission_never_reaches_the_desk(handler, world):
    """A trader passes the command's guard (`trade`) and is turned away in
    the branch: no ticket, no button, and the desk is never asked. With v2.1
    Open off, the paper card the branch offers instead says it is off."""
    update, ctx = typed(TRADER, "BTC")
    await handler._cmd_v21trade(update, ctx)
    said = " ".join(replies(update))
    assert CONFIRM_PREFIX not in said and keyboard(update) == []
    assert world.read == [], "the desk was never asked"
    assert not handler.users.has_permission(TRADER, "admin")
    assert handler.users.has_permission(ALICE, "admin")
    assert handler.users.has_permission(TRADER, "trade")
    from bot.core import v21_open
    assert replies(update) == [v21_open.OFF_TEXT]


@pytest.mark.parametrize("args", [("kill",), ("stop",), ("halt",), ("resume",), ("release",),
                                  ("unkill",), ("close", "BTC"), ("close",)])
async def test_the_kill_switch_its_release_and_close_stay_an_admin_s(handler, world, args):
    """Both arms: a trader's word changes nothing and is answered as an
    admin's; the same word from an admin is carried out."""
    releasing = args[0] in ("resume", "release", "unkill")
    if releasing:
        assert kill.engage(ALICE, world.clock.now_ms(), path=world.kill_path)
    before = kill.engaged(world.kill_path)
    assert before is releasing
    update, ctx = typed(TRADER, *args)
    await handler._cmd_v21trade(update, ctx)
    assert replies(update) == [cards.ADMIN_ONLY_TEXT]
    assert keyboard(update) == []
    assert world.read == [] and world.placed() == []
    assert kill.engaged(world.kill_path) is before, "a trader's word moved the kill switch"
    update, ctx = typed(ALICE, *args)
    await handler._cmd_v21trade(update, ctx)
    assert replies(update) != [cards.ADMIN_ONLY_TEXT]
    if args[0] != "close":
        assert kill.engaged(world.kill_path) is not before, "an admin's word did not"


async def test_with_no_market_a_trader_is_told_which_part_is_theirs(handler, world):
    for args in ((), ("status",), ("help",)):
        update, ctx = typed(TRADER, *args)
        await handler._cmd_v21trade(update, ctx)
        assert replies(update) == [cards.MEMBER_TEXT]
        assert keyboard(update) == []
    said = visible(cards.MEMBER_TEXT)
    assert "admins only" in said and "paper" in said and "/v21open BTC" in said
    assert world.read == []


async def test_someone_who_never_registered_is_refused_and_nothing_is_read(handler, world):
    update, ctx = typed(STRANGER, "BTC")
    await handler._cmd_v21trade(update, ctx)
    assert CONFIRM_PREFIX not in " ".join(replies(update))
    assert world.read == []


async def test_a_stored_admin_role_that_is_not_on_the_allowlist_is_refused_by_the_desk(
        handler, world):
    """The door's admin check takes a stored role. The desk asks the list the owner wrote."""
    world.admins = {BOB}
    update, ctx = typed(ALICE, "BTC")
    await handler._cmd_v21trade(update, ctx)
    assert [visible(r) for r in replies(update)] == [BLOCK_PREFIX + desk.NOT_AN_ADMIN]
    assert keyboard(update) == []
    assert world.signed() == []


async def test_a_host_whose_admin_check_fails_or_answers_oddly_admits_nobody(world):
    class Host(door.V21TradeCommands):
        def __init__(self, answer):
            self.engine, self.answer, self.sent = NS(_v21_trade_desk=world.desk), answer, []

        async def _guard(self, update, command, ctx):
            return True

        def _is_admin(self, update):
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer

        def _get_tg_id(self, update):
            return ALICE

        async def _send(self, update, text, reply_markup=None, edit=False):
            self.sent.append(text)

        async def _v21open_offer(self, update, market):
            # What a caller who is not an admin is handed instead of the desk.
            return f"paper card for {market}", None

    for answer in (False, None, 1, "yes"):
        host = Host(answer)
        update, ctx = typed(ALICE, "BTC")
        await host._cmd_v21trade(update, ctx)
        assert host.sent == ["paper card for BTC"], repr(answer)
        update, ctx = typed(ALICE, "kill")
        await host._cmd_v21trade(update, ctx)
        assert host.sent[1:] == [cards.ADMIN_ONLY_TEXT], repr(answer)
        update, ctx = tapped(ALICE, cards.ok_data("aaaaaaaa"))
        await host._v21trade_tap(update, cards.ok_data("aaaaaaaa"))
        assert host.sent[1:] == [cards.ADMIN_ONLY_TEXT] * 2, repr(answer)
        assert world.read == [] and world.placed() == [], "the desk was never asked"
    # An admin check that fails ends the command there: nothing is answered and
    # the desk is never asked.
    host = Host(RuntimeError("store is down"))
    update, ctx = typed(ALICE, "BTC")
    with pytest.raises(RuntimeError):
        await host._cmd_v21trade(update, ctx)
    with pytest.raises(RuntimeError):
        await host._v21trade_tap(update, cards.ok_data("aaaaaaaa"))
    assert host.sent == [] and world.read == []
    host = Host(True)
    update, ctx = typed(ALICE, "BTC")
    await host._cmd_v21trade(update, ctx)
    assert CONFIRM_PREFIX in host.sent[0], "and a real True is let through"


# --- private chat only -------------------------------------------------------------------------


async def test_in_a_group_the_command_shows_nothing_of_the_account(handler, world):
    await world.open()
    world.read.clear()
    for args in ((), ("BTC",), ("close", "BTC"), ("kill",)):
        update, ctx = typed(ALICE, *args, private=False)
        await handler._cmd_v21trade(update, ctx)
        assert replies(update) == [cards.PRIVATE_ONLY_TEXT]
        assert keyboard(update) == []
    assert world.read == []
    assert not world.kill_path.exists(), "and `kill` typed in a group threw nothing"


async def test_a_tap_from_a_group_is_answered_beside_the_card_and_places_nothing(handler, world):
    ok, _ = await a_ticket(handler)
    update, ctx = tapped(ALICE, ok, private=False)
    await handler._handle_callback(update, ctx)
    assert beside(update) == [cards.PRIVATE_ONLY_TEXT] and edits(update) == []
    assert world.placed() == []
    update, ctx = tapped(ALICE, ok)
    await handler._handle_callback(update, ctx)
    assert len(world.placed()) >= 1, "the ticket was not burned by the group tap"


# --- the ticket and its OK ---------------------------------------------------------------------


async def test_the_command_draws_a_ticket_and_places_nothing(handler, world):
    update, ctx = typed(ALICE, "btc")
    await handler._cmd_v21trade(update, ctx)
    (card,) = replies(update)
    said = visible(card).split("\n")
    assert said[0] == "v2.1 trade · DEMO"
    assert said[1].startswith(CONFIRM_PREFIX + "open LONG BTC with ")
    ok, no = (data for _label, data in keyboard(update))
    assert cards.parse_tap(ok)[0] is True and cards.parse_tap(no)[0] is False
    assert world.placed() == [] and world.records() == {}


async def test_one_ok_places_one_order_and_the_card_becomes_the_outcome(handler, world):
    ok, _ = await a_ticket(handler)
    update, ctx = tapped(ALICE, ok)
    await handler._handle_callback(update, ctx)

    first, last = edits(update)
    assert first == cards.PLACING_TEXT
    said = visible(last).split("\n")
    assert said[:2] == ["v2.1 trade · DEMO", ALLOW_TEXT]
    assert said[3].startswith("Opened LONG BTC: ")
    for call in update.callback_query.edit_message_text.call_args_list:
        assert call.kwargs.get("reply_markup") is None, "no button is left on a spent card"
    entries = [p for p in world.placed() if p.get("orderType") == "limit"
               and p.get("timeInForce") == "post_only" and p.get("side") == "buy"]
    assert len(entries) == 1
    assert [r["state"] for r in world.records().values()] == [book.STATE_OPEN]


async def test_a_second_tap_of_the_same_ok_places_nothing_more(handler, world):
    ok, _ = await a_ticket(handler)
    update, ctx = tapped(ALICE, ok)
    await handler._handle_callback(update, ctx)
    placed = len(world.placed())
    update, ctx = tapped(ALICE, ok)
    await handler._handle_callback(update, ctx)
    assert visible(edits(update)[-1]).startswith(BLOCK_PREFIX + "that ticket is not yours")
    assert len(world.placed()) == placed and len(world.records()) == 1


async def test_cancel_throws_the_ticket_away_and_its_ok_is_dead(handler, world):
    ok, no = await a_ticket(handler)
    update, ctx = tapped(ALICE, no)
    await handler._handle_callback(update, ctx)
    assert edits(update) == [cards.DISCARDED_TEXT]
    update, ctx = tapped(ALICE, ok)
    await handler._handle_callback(update, ctx)
    assert visible(edits(update)[-1]).startswith(BLOCK_PREFIX)
    assert world.placed() == []


async def test_another_admins_tap_neither_confirms_nor_burns_the_ticket(handler, world):
    ok, no = await a_ticket(handler, ALICE)
    for data in (ok, no):
        update, ctx = tapped(BOB, data)
        await handler._handle_callback(update, ctx)
    assert world.placed() == [] and world.placed(world.fakes[1]) == []
    update, ctx = tapped(ALICE, ok)
    await handler._handle_callback(update, ctx)
    assert visible(edits(update)[-1]).split("\n")[1] == ALLOW_TEXT
    assert len(world.records(ALICE)) == 1 and world.records(BOB) == {}


async def test_a_tap_by_a_role_without_the_admin_permission_is_refused_by_the_dispatcher(
        handler, world):
    ok, _ = await a_ticket(handler)
    update, ctx = tapped(TRADER, ok)
    await handler._handle_callback(update, ctx)
    assert "cannot perform this action" in edits(update)[-1]
    assert world.placed() == []
    update, ctx = tapped(ALICE, ok)
    await handler._handle_callback(update, ctx)
    assert len(world.placed()) >= 1, "the ticket was not burned by the refused tap"


async def test_a_button_this_path_did_not_draw_is_answered_as_no_ticket(handler, world):
    for data in ("v21t:", "v21t:yes:aaaaaaaa", "v21t:ok:"):
        update, ctx = tapped(ALICE, data)
        await handler._handle_callback(update, ctx)
        assert visible(edits(update)[-1]).startswith(BLOCK_PREFIX + "that ticket is not yours")
    assert world.placed() == []


def test_the_button_is_gated_as_admin_and_recorded_without_its_ticket():
    assert "v21t:" in BUTTON_ACTIONS
    assert CALLBACK_PERMISSION["v21t:"] == "admin" and "v21t:" not in CALLBACK_NO_PERMISSION
    assert required_permission(cards.ok_data("abcdefgh")) == "admin"
    assert required_permission(cards.no_data("abcdefgh")) == "admin"
    assert action_label(cards.ok_data("abcdefgh")) == "v21t", "the ticket id is not recorded"
    assert cards.CALLBACK_PREFIX == "v21t:"


# --- the rest of the command -------------------------------------------------------------------


async def test_with_no_argument_the_command_shows_the_callers_own_status(handler, world):
    await world.open(ALICE)
    for who, expected in ((ALICE, 1), (BOB, 0)):
        update, ctx = typed(who)
        await handler._cmd_v21trade(update, ctx)
        said = visible(replies(update)[0]).split("\n")
        assert said[0] == "v2.1 admin trading"
        assert len([line for line in said if line.startswith("• ")]) == expected
        assert keyboard(update) == []


@pytest.mark.parametrize("word", ["status", "help", "STATUS"])
async def test_status_and_help_are_the_status_card(handler, word):
    update, ctx = typed(ALICE, word)
    await handler._cmd_v21trade(update, ctx)
    assert visible(replies(update)[0]).startswith("v2.1 admin trading")


@pytest.mark.parametrize("word", ["kill", "stop", "halt", "KILL"])
async def test_kill_throws_the_switch_without_asking_twice(handler, world, word):
    update, ctx = typed(ALICE, word)
    await handler._cmd_v21trade(update, ctx)
    assert visible(replies(update)[0]).startswith("🛑 Kill switch engaged.")
    assert world.kill_path.exists() and kill.engaged(world.kill_path)
    update, ctx = typed(ALICE, "BTC")
    await handler._cmd_v21trade(update, ctx)
    assert visible(replies(update)[0]) == BLOCK_PREFIX + kill.REASON_KILL
    assert keyboard(update) == []


@pytest.mark.parametrize("word", ["resume", "release", "unkill"])
async def test_resume_releases_it(handler, world, word):
    kill.engage(BOB, world.clock.now_ms(), path=world.kill_path)
    update, ctx = typed(ALICE, word)
    await handler._cmd_v21trade(update, ctx)
    assert visible(replies(update)[0]).startswith("Kill switch released.")
    assert not kill.engaged(world.kill_path)


async def test_close_is_a_ticket_and_its_ok_closes_the_callers_own_position(handler, world):
    await world.open(ALICE)
    update, ctx = typed(ALICE, "close", "btc")
    await handler._cmd_v21trade(update, ctx)
    assert visible(replies(update)[0]).split("\n")[1] == (
        CONFIRM_PREFIX + "close your LONG BTC at market (demo)")
    (ok_label, ok), _ = keyboard(update)
    assert ok_label == "✅ OK, close it"
    assert world.fake.position("BTCUSDT", "long") > 0, "the ticket closed nothing"

    update, ctx = tapped(ALICE, ok)
    await handler._handle_callback(update, ctx)
    assert "Closed LONG BTC: " in visible(edits(update)[-1])
    assert world.fake.position("BTCUSDT", "long") == 0


async def test_close_with_no_market_or_no_position_is_blocked(handler, world):
    for args, fragment in ((("close",), desk.NOT_A_MARKET), (("close", "ETH"), "you hold no ETH")):
        update, ctx = typed(ALICE, *args)
        await handler._cmd_v21trade(update, ctx)
        assert visible(replies(update)[0]).startswith(BLOCK_PREFIX) and fragment in replies(
            update)[0]
        assert keyboard(update) == []


async def test_a_market_v21_does_not_trade_is_blocked(handler, world):
    update, ctx = typed(ALICE, "doge")
    await handler._cmd_v21trade(update, ctx)
    assert visible(replies(update)[0]) == BLOCK_PREFIX + desk.NOT_A_MARKET


async def test_what_the_caller_typed_is_never_drawn_as_markup(handler, world):
    update, ctx = typed(ALICE, "<b>BTC</b>")
    await handler._cmd_v21trade(update, ctx)
    assert "<b>BTC</b>" not in replies(update)[0]


async def test_no_reply_of_the_door_says_safe_or_scam(handler, world):
    said: list[str] = []
    for args in ((), ("BTC",), ("close", "BTC"), ("kill",), ("resume",), ("doge",)):
        update, ctx = typed(ALICE, *args)
        await handler._cmd_v21trade(update, ctx)
        said += replies(update)
    said += [cards.OFF_TEXT, cards.ADMIN_ONLY_TEXT, cards.PRIVATE_ONLY_TEXT, cards.PLACING_TEXT,
             cards.DISCARDED_TEXT, cards.USAGE]
    assert len(said) >= 12
    for text in said:
        assert not re.search(r"\bsafe\b|\bscam\b", visible(text).lower()), text


# --- the keeper beside the monitor -------------------------------------------------------------


@pytest.fixture(name="operator_chat")
def _operator_chat():
    """The alert suite's own fixture, under a private name (an imported fixture a
    test also takes as a parameter is a redefinition the ruff ratchet counts)."""
    yield from _alerts_operator_chat.__wrapped__()


def keeper_host(world: World):
    engine = _MarketEngine()
    engine._v21_trade_desk = world.desk
    host = unstarted_host(engine)
    host.users, host.conversations = _Users([ALICE]), _store()
    return host


async def _until(condition) -> None:
    for _ in range(500):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("waited five seconds for the keeper")


async def test_the_keeper_starts_with_the_monitor_and_tells_the_admin_in_their_own_chat(
        world, operator_chat):
    done = await world.open(ALICE)
    world.fake.stops.clear()                       # the stop is gone at the venue
    host = keeper_host(world)
    bot = NS(send_message=AsyncMock(), send_photo=AsyncMock())

    await host.start_monitor(bot)
    task = host._v21_keeper_task
    try:
        await _until(lambda: bot.send_message.await_count >= 1)
        assert task is not None and not task.done()
    finally:
        await host.stop_monitor()

    assert task.cancelled(), "stopping the monitor stops the keeper"
    (call,) = bot.send_message.await_args_list
    assert call.kwargs["chat_id"] == int(ALICE), "the admin whose position it is, nobody else"
    assert call.kwargs["text"] == "v2.1: the BTC stop was missing at Bitget and was placed again."
    assert len(world.fake.stops) == 1
    assert world.records()[done["record"]["ticket"]]["stop_resting"] is True
    rows = host.conversations.recent_alerts(ALICE)
    assert [(r["kind"], r["text"]) for r in rows] == [("V21_TRADE_KEEPER", call.kwargs["text"])]


async def test_with_the_switch_unset_the_keeper_task_runs_and_touches_nothing(
        world, operator_chat):
    world.env.clear()
    host = keeper_host(world)
    bot = NS(send_message=AsyncMock(), send_photo=AsyncMock())
    passes: list[int] = []
    real_keep = desk.keep

    async def counted(held):
        passes.append(1)
        return await real_keep(held)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(desk, "keep", counted)
        await host.start_monitor(bot)
        task = host._v21_keeper_task
        try:
            await _until(lambda: passes)
            assert task is not None and not task.done()
        finally:
            await host.stop_monitor()

    assert bot.send_message.await_count == 0
    assert world.read == [] and world.signed() == [] and not world.book_path.exists()


async def test_a_keeper_that_cannot_start_does_not_stop_the_monitor(
        world, operator_chat, monkeypatch, caplog):
    def broken(_holder):
        raise RuntimeError("no desk today, and a reason nobody should read")

    monkeypatch.setattr(desk, "desk_for", broken)
    # The bot's own logger does not propagate, so the monitor is handed one that does.
    log = logging.getLogger("test.v21.trade.keeper.start")
    log.propagate = True
    monkeypatch.setattr(alerts_monitor, "system_log", log)
    host = keeper_host(world)
    bot = NS(send_message=AsyncMock(), send_photo=AsyncMock())
    with caplog.at_level(logging.WARNING, logger=log.name):
        await host.start_monitor(bot)
        try:
            assert host._v21_keeper_task is None
            assert host._monitor_task is not None and not host._monitor_task.done()
        finally:
            await host.stop_monitor()
    said = [r.getMessage() for r in caplog.records if "keeper" in r.getMessage()]
    assert said == ["v2.1 trade keeper did not start: RuntimeError"]


# --- a ticket asked for on the website, handed over by the monitor ----------------------------


async def test_the_monitor_hands_a_website_ticket_to_the_admins_own_chat(world, operator_chat):
    host = keeper_host(world)
    bot = NS(send_message=AsyncMock(), send_photo=AsyncMock())
    assert world.desk.deps.tell is None
    await host.start_monitor(bot)
    try:
        answer = await desk.propose_from_web(world.desk, ALICE, "BTC")
    finally:
        await host.stop_monitor()

    assert answer["state"] == desk.STATE_NEEDS_OK and "id" not in answer["ticket"]
    (call,) = bot.send_message.await_args_list
    assert call.kwargs["chat_id"] == int(ALICE)
    said = visible(call.kwargs["text"]).split("\n")
    assert said[1] == answer["verdict"]
    assert "Asked for on the website. If that was not you, tap Cancel." in said
    buttons = [(b.text, b.callback_data)
               for row in call.kwargs["reply_markup"].inline_keyboard for b in row]
    assert [label for label, _ in buttons] == ["✅ OK, place it", "Cancel"]
    (ticket,) = world.desk.tickets[ALICE]
    assert cards.parse_tap(buttons[0][1]) == (True, ticket)
    assert cards.parse_tap(buttons[1][1]) == (False, ticket)
    rows = host.conversations.recent_alerts(ALICE)
    assert [r["kind"] for r in rows] == ["V21_TRADE_TICKET"]
    assert world.placed() == []


async def test_a_website_ticket_telegram_would_not_take_is_refused_and_not_kept(
        world, operator_chat):
    host = keeper_host(world)
    bot = NS(send_message=AsyncMock(side_effect=ConnectionError("telegram is down")),
             send_photo=AsyncMock())
    await host.start_monitor(bot)
    try:
        answer = await desk.propose_from_web(world.desk, ALICE, "BTC")
    finally:
        await host.stop_monitor()
    assert answer["verdict"] == BLOCK_PREFIX + desk.TICKET_NOT_DELIVERED
    assert world.desk.tickets[ALICE] == {}
    assert host.conversations.recent_alerts(ALICE) == [], "what did not land is not recorded"


async def test_what_the_monitor_sends_for_this_path_goes_through_the_scrub(
        world, operator_chat, monkeypatch):
    """Nothing this path draws carries a key. The scrub is there for the day
    something does, on both things the monitor sends: a keeper's line and a
    ticket asked for on the website."""
    key = "sk-" + "abcdefghijklmnopqrs"
    monkeypatch.setattr(cards, "keeper_line", lambda _event: f"v2.1: api_key={key}")
    await world.open(ALICE)
    world.fake.stops.clear()                       # something for the keeper to say
    drawn = await desk.propose_entry(world.desk, ALICE, "ETH")
    drawn["ticket"]["notes"] = [f"api_key={key}"]
    assert key in cards.render(drawn)[0], "the fixture: the card as drawn carries it"
    host = keeper_host(world)
    bot = NS(send_message=AsyncMock(), send_photo=AsyncMock())

    await host.start_monitor(bot)
    try:
        await _until(lambda: bot.send_message.await_count >= 1)
        assert await world.desk.deps.tell(ALICE, drawn) is True
    finally:
        await host.stop_monitor()

    texts = [call.kwargs["text"] for call in bot.send_message.await_args_list]
    assert len(texts) == 2, "the keeper's line, then the ticket"
    for text in texts:
        assert key not in text and "api_key=***REDACTED***" in text
    # What is kept in the admin's transcript is what was sent. A long card is
    # kept cut short, so only the keeper's line is there whole.
    kept = [row["text"] for row in host.conversations.recent_alerts(ALICE)]
    assert len(kept) == 2 and all(key not in text for text in kept)
    assert "v2.1: api_key=***REDACTED***" in kept


def test_the_keeper_passes_every_half_minute():
    assert keeper.KEEP_EVERY_S == 30.0
    assert venue.PATH_PLACE_ORDER not in venue.PUBLIC_PATHS
