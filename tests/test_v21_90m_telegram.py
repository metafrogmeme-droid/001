"""``/v21 90m`` on Telegram, through the real handler.

What is proved here:

* off (the default), everyone but an admin gets the off note, whatever they
  ask, and nothing reads the market or keeps a state;
* off, an admin gets the view under the preview banner, read on demand once
  per 15m close, with no feed task started and nothing pushed to the website;
* on, the reply is what the feed holds and the market is not asked;
* one pair is the card picture with its caption, and the text when the card
  will not draw; a pair that was not read is text with its reason;
* no reply carries a keyboard;
* ``/v21``, ``/v21 BTC`` and ``/v21 recipe`` answer exactly what the 4h view
  answered before while the 90m view is off, and only the board gains one
  line above it while the view is on.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from bot.core.v21 import cards as v21_cards
from bot.core.v21_90m import cards, feed
from bot.core.v21_90m.flag import FLAG, OFF_NOTE
from bot.core.v21_90m.recipe import describe_recipe
from bot.core.v21_90m.stats import read_record
from bot.skills import v21_90m_reply as reply_module
from bot.utils import website_sync
from tests.test_telegram_commands import _make_handler, _make_update
from tests.test_v21_90m_feed import CandleOnlyExchange
from tests.test_v21_alerts import NOW as NOW_4H
from tests.test_v21_alerts import _snapshot, reading_feed, replies  # noqa: F401 - the 4h fixture
from tests.test_v21_alerts import clock as _four_hour_clock

REPO = Path(__file__).resolve().parent.parent
FIXTURE = REPO / "tests" / "fixtures" / "v21_90m" / "web_snapshot.json"
ADMIN = 6307156912        # _make_handler seeds this id as an admin
MEMBER = 5550001          # anyone else
ASKS = ([], ["BTC"], ["sol"], ["stats"], ["recipe"], ["nonsense"], ["BTC", "ETH"])


@pytest.fixture
def ninety(monkeypatch, tmp_path) -> dict:
    """The website contract's reading, at its own clock; the record file absent."""
    snap = json.loads(FIXTURE.read_text(encoding="utf-8"))["snapshot"]
    monkeypatch.setattr(feed, "wall_clock_ms", lambda: snap["now_ms"])
    monkeypatch.setenv("RUNECLAW_STATE_DIR", str(tmp_path))
    return snap


class Market:
    """The engine's market client, counted."""

    def __init__(self, now_ms: int) -> None:
        self.exchange = CandleOnlyExchange(now_ms)
        self.asked = 0

    async def __call__(self):
        self.asked += 1
        return self.exchange


@pytest.fixture
def bot_handler(monkeypatch, ninety):
    handler = _make_handler()
    market = Market(ninety["now_ms"])
    monkeypatch.setattr(handler.engine, "get_futures_exchange", market, raising=False)
    handler.market = market
    return handler


@pytest.fixture
def pushed(monkeypatch) -> list:
    seen: list = []
    monkeypatch.setattr(website_sync, "sync_v21_90m_in_background", lambda snap: seen.append(snap))
    return seen


def view(monkeypatch, value: str | None) -> None:
    if value is None:
        monkeypatch.delenv(FLAG, raising=False)
    else:
        monkeypatch.setenv(FLAG, value)


def holding(engine, snap: dict) -> feed.Feed90State:
    """A 90m feed started on ``engine`` that has just made ``snap``."""
    state = feed.feed90_state(engine)
    state.started_ms = snap["now_ms"] - 60_000
    state.read_close_ms = snap["as_of_ms"]
    state.snapshot = snap
    return state


async def ask(handler, words: list[str], user: int = MEMBER):
    update, ctx = _make_update(user_id=user, text=" ".join(["/v21", "90m", *words]), args=["90m", *words])
    await handler._v21_ninety_reply(update, words)
    return update


def markups(update) -> list:
    return [call.kwargs.get("reply_markup") for call in update.message.reply_text.call_args_list]


# --- off --------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [None, "", "0", "false", "yes", "on", "enabled", " 2 "])
@pytest.mark.parametrize("words", ASKS)
async def test_off_everyone_but_an_admin_gets_the_off_note(monkeypatch, bot_handler, pushed, value, words):
    view(monkeypatch, value)
    update = await ask(bot_handler, words)
    assert replies(update) == OFF_NOTE == "The 90m view is not on yet."
    assert bot_handler.market.asked == 0
    assert feed.held_feed90(bot_handler.engine) is None
    assert pushed == []


@pytest.mark.asyncio
async def test_off_the_command_itself_answers_the_off_note_for_a_member(monkeypatch, bot_handler):
    view(monkeypatch, None)
    monkeypatch.setattr(bot_handler, "_guard", AsyncMock(return_value=True))
    update, ctx = _make_update(user_id=MEMBER, text="/v21 90m", args=["90m"])
    await bot_handler._cmd_v21(update, ctx)
    assert replies(update) == OFF_NOTE


@pytest.mark.asyncio
async def test_off_an_admin_gets_the_preview_read_on_demand_once_per_close(monkeypatch, bot_handler, pushed,
                                                                         ninety):
    view(monkeypatch, None)
    update, ctx = _make_update(user_id=ADMIN, text="/v21 90m", args=["90m"])
    await bot_handler._cmd_v21(update, ctx)
    first = replies(update)
    assert first.startswith(f"\U0001f512 <b>{cards.PREVIEW_BANNER}</b>\n")
    assert "Read 18 of 18." in first
    assert bot_handler.market.asked == 1

    again, ctx = _make_update(user_id=ADMIN, text="/v21 90m", args=["90m"])
    await bot_handler._cmd_v21(again, ctx)
    assert replies(again) == first
    assert bot_handler.market.asked == 1, "the close was read once"

    state = feed.held_feed90(bot_handler.engine)
    assert state is not None and state.started_ms is None, "no feed task runs for a preview"
    assert pushed == [], "a preview pushes nothing to the website"


@pytest.mark.asyncio
@pytest.mark.parametrize("words", [["stats"], ["recipe"]])
async def test_off_every_preview_reply_carries_the_banner(monkeypatch, bot_handler, words):
    view(monkeypatch, None)
    update = await ask(bot_handler, words, user=ADMIN)
    assert replies(update).startswith(f"\U0001f512 <b>{cards.PREVIEW_BANNER}</b>\n")


# --- on ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["1", "true", "TRUE", " True "])
async def test_on_a_member_gets_the_board_the_feed_holds_and_the_market_is_not_asked(
        monkeypatch, bot_handler, ninety, value):
    view(monkeypatch, value)
    holding(bot_handler.engine, ninety)
    update = await ask(bot_handler, [])
    assert replies(update) == cards.render_board(ninety, ninety["now_ms"])
    assert cards.PREVIEW_BANNER not in replies(update)
    assert bot_handler.market.asked == 0


@pytest.mark.asyncio
async def test_on_with_no_feed_running_there_is_no_reading_and_nothing_is_fetched(monkeypatch, bot_handler):
    view(monkeypatch, "1")
    update = await ask(bot_handler, [])
    assert replies(update) == cards.no_reading_text()
    assert bot_handler.market.asked == 0


@pytest.mark.asyncio
async def test_on_a_stopped_feed_says_so_on_the_board(monkeypatch, bot_handler, ninety):
    view(monkeypatch, "1")
    state = holding(bot_handler.engine, ninety)
    state.read_close_ms = ninety["as_of_ms"] - 4 * 15 * 60_000
    update = await ask(bot_handler, [])
    fault = feed.feed90_fault(state, ninety["now_ms"])
    assert fault
    assert f"⚠️ {fault}." in replies(update)


@pytest.mark.asyncio
async def test_on_one_pair_is_the_card_with_its_caption(monkeypatch, bot_handler, ninety):
    view(monkeypatch, "1")
    holding(bot_handler.engine, ninety)
    sent = AsyncMock(return_value=True)
    monkeypatch.setattr(bot_handler, "_send_photo", sent)
    update = await ask(bot_handler, ["sol"])
    assert sent.await_count == 1
    _, png, caption = sent.await_args.args
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    assert caption == cards.card_caption(ninety, "SOLUSDT", ninety["now_ms"])
    assert cards.SHADOW_FOOTER in caption and cards.NOT_A_TRADE in caption
    assert sent.await_args.kwargs.get("reply_markup") is None
    assert update.message.reply_text.call_count == 0


@pytest.mark.asyncio
async def test_a_card_that_will_not_draw_is_sent_as_text_and_logs_the_class_only(
        monkeypatch, bot_handler, ninety, caplog):
    view(monkeypatch, "1")
    holding(bot_handler.engine, ninety)

    def broken(data, layout):
        raise RuntimeError("a detail nobody should read")

    monkeypatch.setattr(reply_module, "render_v21_card", broken)
    with caplog.at_level(logging.WARNING, logger=reply_module.logger.name):
        update = await ask(bot_handler, ["sol"])
    assert replies(update) == cards.render_symbol_text(ninety, "SOLUSDT", ninety["now_ms"])
    said = " ".join(r.getMessage() for r in caplog.records)
    assert "RuntimeError" in said and "a detail nobody should read" not in said


@pytest.mark.asyncio
async def test_a_pair_that_was_not_read_is_text_with_its_reason(monkeypatch, bot_handler, ninety):
    view(monkeypatch, "1")
    holding(bot_handler.engine, ninety)
    sent = AsyncMock(return_value=True)
    monkeypatch.setattr(bot_handler, "_send_photo", sent)
    update = await ask(bot_handler, ["bnb"])
    assert sent.await_count == 0
    assert replies(update) == cards.render_symbol_text(ninety, "BNBUSDT", ninety["now_ms"])
    assert "the candles could not be fetched (ConnectionError)" in replies(update)


@pytest.mark.asyncio
async def test_stats_and_recipe_need_no_reading(monkeypatch, bot_handler, ninety):
    view(monkeypatch, "1")
    stats = await ask(bot_handler, ["stats"])
    assert replies(stats) == cards.render_stats(read_record(ninety["now_ms"]))
    assert "Shadow record: pending" in replies(stats)
    rules = await ask(bot_handler, ["recipe"])
    assert replies(rules) == cards.render_recipe(describe_recipe())
    assert bot_handler.market.asked == 0


@pytest.mark.asyncio
async def test_a_word_the_view_does_not_read_gets_the_usage(monkeypatch, bot_handler, ninety):
    view(monkeypatch, "1")
    holding(bot_handler.engine, ninety)
    update = await ask(bot_handler, ["xau"])
    assert cards.USAGE in replies(update)
    assert "does not read <code>xau</code>" in replies(update)


@pytest.mark.asyncio
@pytest.mark.parametrize("words", ASKS)
async def test_no_reply_carries_a_keyboard(monkeypatch, bot_handler, ninety, words):
    view(monkeypatch, "1")
    holding(bot_handler.engine, ninety)
    monkeypatch.setattr(bot_handler, "_send_photo", AsyncMock(return_value=False))
    update = await ask(bot_handler, words)
    assert markups(update) and all(m is None for m in markups(update))


# --- the 4h view stays as it was --------------------------------------------------


@pytest.fixture
def four_hour(monkeypatch, snapshot):
    _four_hour_clock.__wrapped__(monkeypatch)
    handler = _make_handler()
    reading_feed(handler.engine, snapshot)
    return handler, snapshot


async def four_hour_reply(handler, words: list[str]) -> str:
    update, ctx = _make_update(user_id=ADMIN, text=" ".join(["/v21", *words]), args=words)
    await handler._cmd_v21(update, ctx)
    return replies(update)


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [None, "0", "yes", "enabled"])
@pytest.mark.parametrize("words", [[], ["btc"], ["recipe"], ["eth"]])
async def test_off_the_4h_answers_are_byte_identical_to_the_4h_view(monkeypatch, four_hour, value, words):
    view(monkeypatch, value)
    handler, snapshot = four_hour
    expected = v21_cards.v21_reply(snapshot, words, NOW_4H, running=True)
    assert await four_hour_reply(handler, words) == expected


@pytest.mark.asyncio
async def test_on_only_the_4h_board_gains_the_previous_recipe_line(monkeypatch, four_hour):
    view(monkeypatch, "1")
    handler, snapshot = four_hour
    board = await four_hour_reply(handler, [])
    assert board == cards.previous_recipe_line() + "\n" + v21_cards.render_board(snapshot, NOW_4H)
    for words in (["btc"], ["recipe"]):
        assert await four_hour_reply(handler, words) == v21_cards.v21_reply(snapshot, words, NOW_4H)


def test_the_previous_recipe_line_names_both_recipes_and_the_switch():
    line = cards.previous_recipe_line()
    assert "Previous recipe (4h)" in line
    assert "moved to 90m on 13 Dec 2026, 08:27 CET" in line
    assert "<code>/v21 90m</code>" in line
