"""v2.1 flips on /watch, the feed beside the monitor, and the /v21 command.

Driven, not scanned:

* the monitor's check: one alert for the flips of a reading, taken once,
  information only. A feed that cannot vouch for "no flip" makes the check
  raise, so the monitor's own check-down page tells the admin;
* delivery through the real monitor loop and the real ``start_monitor`` hook:
  every watching chat gets the text, the public feed gets a title with no
  side, and the marketing forward and the signal-card image stay the
  confluence signal's;
* the feed's life: started beside the monitor on the engine's keyless market
  client, cancelled with it;
* ``/v21`` through the real handler, which draws what the feed holds and
  fetches nothing; ``/watch on`` and the confluence scan's title, which say
  which strategy is speaking.

Nothing here reaches a venue. The one market-client stand-in never hands a
client over.
"""
from __future__ import annotations

import asyncio
import dataclasses
import logging
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

import bot.config as bot_config
import bot.skills.alerts_monitor as alerts_monitor
from bot.core.agent_feed import FEED
from bot.core.proactive_monitor import ProactiveMonitor
from bot.core.signal_sources import CONFLUENCE_LABEL
from bot.core.v21 import cards, feed, manual, recipe
from bot.core.v21.snapshot import FRESH_FOR_MS
from bot.skills.scan_skill import live_scan_title
from bot.skills.telegram_handler import TelegramHandler
from tests.source_scan import code_only
from tests.test_an_alert_is_in_the_transcript import _HookEngine, _started, _store, _Users
from tests.test_monitor_one_broken_check_does_not_silence_the_rest import _quiet_monitor
from tests.test_one_signal_one_confidence import _analyzer_idea, _signal_engine
from tests.test_telegram_commands import _make_handler, _make_update
from tests.test_v21_cards import NOW, flip_of, row_of, visible
from tests.test_v21_cards import small_universe as _cards_universe
from tests.test_v21_cards import snapshot as _cards_snapshot

REPO = Path(__file__).resolve().parent.parent
MIN = recipe.MINUTE_MS
CHAT = "111"
OTHER_CHAT = "222"


@pytest.fixture(name="snapshot")
def _snapshot(monkeypatch) -> dict:
    """The card suite's reading: BTC flipped short on the newest 15m close,
    ETH is long, XAU (non-crypto) is long, SOL and NVDA were not read.

    Reached through that suite's own fixture functions, so there is one copy
    of it, and bound to a private name because an imported fixture that a test
    also takes as a parameter is a redefinition the ruff ratchet counts.
    """
    _cards_universe.__wrapped__(monkeypatch)
    return _cards_snapshot.__wrapped__(None)


@pytest.fixture
def clock(monkeypatch) -> dict:
    """The feed's wall clock, held at the reading's own time and movable."""
    at = {"ms": NOW}
    monkeypatch.setattr(feed, "wall_clock_ms", lambda: at["ms"])
    return at


def reading_feed(engine, snapshot: dict, flips=()) -> feed.FeedState:
    """A feed started on ``engine`` that has just made ``snapshot``."""
    state = feed.feed_state(engine)
    state.started_ms = snapshot["now_ms"] - MIN
    state.read_close_ms = snapshot["as_of_ms"]
    state.snapshot = snapshot
    state.flips = list(flips)
    return state


def monitor_on(engine) -> ProactiveMonitor:
    """The broken-check suite's quiet monitor with one real check, the v2.1
    flips. Every other check has nothing to say and no stage reaches out."""
    monitor = _quiet_monitor()
    monitor.engine = engine
    del monitor._check_v21_flips          # back to the class's own
    return monitor


def replies(update) -> str:
    """Everything a command answered, in order."""
    return "\n".join(call.args[0] for call in update.message.reply_text.call_args_list)


# --- the check -----------------------------------------------------------------


def test_the_flips_of_a_reading_are_one_alert_and_are_taken_once(snapshot, clock):
    engine = NS()
    state = reading_feed(engine, snapshot, [
        flip_of(snapshot, "BTCUSDT", "long"), flip_of(snapshot, "ETHUSDT", "short")])
    monitor = ProactiveMonitor(engine)

    alerts = monitor._check_v21_flips()

    assert [a.alert_type for a in alerts] == ["V21_FLIP"]
    assert "<b>BTC</b>" in alerts[0].body and "<b>ETH</b>" in alerts[0].body
    assert state.flips == []
    assert monitor._check_v21_flips() == [], "a flip is announced once"


def test_the_alert_is_information_only(snapshot, clock):
    """Nothing can be taken from it: no idea, no button, nobody's own money."""
    engine = NS()
    reading_feed(engine, snapshot, [flip_of(snapshot, "BTCUSDT", "long")])

    (alert,) = ProactiveMonitor(engine)._check_v21_flips()

    assert (alert.severity, alert.audience) == ("INFO", "all")
    assert alert.idea is None and alert.buttons == [] and alert.user_id is None
    assert alert.dedup_key == f"v21_flip_{snapshot['as_of_ms']}_BTC"
    assert cards.PLACES_NOTHING in alert.body
    assert alert.body == cards.flip_alert([flip_of(snapshot, "BTCUSDT", "long")], NOW)["body"]


def test_the_title_names_the_market_and_not_the_side(snapshot, clock):
    """The title goes to the public feed. The side is the member's."""
    engine = NS()
    reading_feed(engine, snapshot, [flip_of(snapshot, "BTCUSDT", "long")])

    (alert,) = ProactiveMonitor(engine)._check_v21_flips()

    assert row_of(snapshot, "BTCUSDT")["side"] == "short"
    assert alert.title == "v2.1 flip: BTC"
    assert "SHORT" in alert.body, "the fixture's side is in the body"


def test_a_reading_whose_only_flips_are_non_crypto_is_no_alert(snapshot, clock):
    engine = NS()
    state = reading_feed(engine, snapshot, [flip_of(snapshot, "XAUUSDT", "short")])

    assert ProactiveMonitor(engine)._check_v21_flips() == []
    assert state.flips == [], "taken all the same: it is on the board, not held for later"


def test_a_reading_with_no_flip_is_quiet_and_is_not_a_failure(snapshot, clock):
    monitor = monitor_on(NS())
    reading_feed(monitor.engine, snapshot)

    assert monitor._check_all() == []
    assert monitor.check_failures() == {}


def test_an_engine_no_feed_was_started_on_has_nothing_to_say_and_gets_no_state(clock):
    engine = NS()
    monitor = monitor_on(engine)

    assert monitor._check_all() == []
    assert monitor.check_failures() == {}
    assert not hasattr(engine, "_v21_feed"), "a reader leaves no state behind"
    assert monitor.announces_v21_flips() is False


def test_a_monitor_built_without_an_engine_still_answers(clock):
    monitor = ProactiveMonitor.__new__(ProactiveMonitor)
    assert monitor._check_v21_flips() == []
    assert monitor.announces_v21_flips() is False


# --- a feed that cannot vouch for "no flip" ------------------------------------


def test_a_flip_record_that_could_not_be_used_raises_and_keeps_the_flips(snapshot, clock):
    """The flips seen before the record broke wait; they are not thrown away."""
    engine = NS()
    waiting = [flip_of(snapshot, "BTCUSDT", "long")]
    state = reading_feed(engine, snapshot, waiting)
    state.flip_error = "StoreUnreadable"

    with pytest.raises(RuntimeError) as raised:
        ProactiveMonitor(engine)._check_v21_flips()

    assert str(raised.value) == "the v2.1 flip record could not be used (StoreUnreadable)"
    assert state.flips == waiting

    state.flip_error = None
    assert [a.alert_type for a in ProactiveMonitor(engine)._check_v21_flips()] == ["V21_FLIP"]


def test_a_feed_is_trusted_up_to_its_deadline_and_not_one_millisecond_after(snapshot, clock):
    engine = NS()
    state = reading_feed(engine, snapshot)
    monitor = ProactiveMonitor(engine)
    deadline = state.read_close_ms + FRESH_FOR_MS

    clock["ms"] = deadline
    assert monitor._check_v21_flips() == []

    clock["ms"] = deadline + 1
    with pytest.raises(RuntimeError) as raised:
        monitor._check_v21_flips()
    assert str(raised.value) == "the v2.1 feed has not read a market for more than one 15m close"


def test_a_feed_that_stays_down_pages_the_admin_once_and_says_when_it_is_back(snapshot, clock):
    monitor = monitor_on(NS())
    state = reading_feed(monitor.engine, snapshot)
    clock["ms"] = state.read_close_ms + FRESH_FOR_MS + 1

    early = []
    for _ in range(monitor.CHECK_DOWN_ALERT_AFTER - 1):
        early += monitor._check_all()
    assert early == [], "one late reading does not page anybody"

    (down,) = monitor._check_all()
    assert down.alert_type == "MONITOR_CHECK_DOWN"
    assert (down.severity, down.audience) == ("CRITICAL", "admin")
    assert down.title == "Monitor check down: v21_flips"
    assert "the v2.1 feed has not read a market for more than one 15m close" in down.body
    assert monitor._check_all() == [], "once per outage"
    assert set(monitor.check_failures()) == {"v21_flips"}

    state.read_close_ms += recipe.CHECK_MS          # the next close was read
    (up,) = monitor._check_all()
    assert (up.alert_type, up.audience) == ("MONITOR_CHECK_UP", "admin")
    assert up.title == "Monitor check recovered: v21_flips"
    assert monitor.check_failures() == {}


def test_a_feed_that_never_read_anything_is_a_failure_after_its_grace(clock):
    monitor = monitor_on(NS())
    state = feed.feed_state(monitor.engine)
    state.started_ms = NOW

    clock["ms"] = NOW + feed.FIRST_READING_GRACE_MS
    assert monitor._check_all() == []
    assert monitor.check_failures() == {}

    clock["ms"] = NOW + feed.FIRST_READING_GRACE_MS + 1
    monitor._check_all()
    failure = monitor.check_failures()["v21_flips"]
    assert failure["last_error"] == (
        "RuntimeError: the v2.1 feed has read no market since it started")


# --- delivery ------------------------------------------------------------------


def one_tick(monitor: ProactiveMonitor) -> list[tuple[str, str]]:
    """Run the monitor's own loop for one pass; what it sent, as (chat, text)."""
    sent: list[tuple[str, str]] = []
    monitor.CHECK_INTERVAL = 0

    async def send_fn(chat_id, text, *rest):
        sent.append((str(chat_id), text))

    async def run():
        async def stop_soon():
            await asyncio.sleep(0.05)
            monitor._running = False
        await asyncio.gather(monitor.run(send_fn), stop_soon())

    asyncio.run(run())
    return sent


def test_the_loop_sends_one_message_to_every_watching_chat(snapshot, clock, monkeypatch):
    monkeypatch.setattr(FEED, "emit", lambda *a, **k: None)
    monitor = monitor_on(NS())
    reading_feed(monitor.engine, snapshot, [flip_of(snapshot, "BTCUSDT", "long")])
    monitor._enabled_chats = {CHAT, OTHER_CHAT}

    sent = one_tick(monitor)

    assert sorted(chat for chat, _ in sent) == [CHAT, OTHER_CHAT]
    texts = {text for _, text in sent}
    assert len(texts) == 1, "one message, the same for everybody"
    (text,) = texts
    assert "v2.1 FLIP" in text and "<b>BTC</b>" in text and "SHORT" in text
    assert cards.PLACES_NOTHING in text
    assert len(visible(text)) <= 4096


def test_with_nobody_watching_the_flip_is_not_sent_and_not_kept(snapshot, clock):
    """The board has it. A chat that starts watching later is not sent old news."""
    monitor = monitor_on(NS())
    state = reading_feed(monitor.engine, snapshot, [flip_of(snapshot, "BTCUSDT", "long")])
    monitor._enabled_chats = set()

    assert one_tick(monitor) == []
    assert state.flips == []


def test_the_public_feed_gets_the_title_and_the_title_has_no_side(snapshot, clock, monkeypatch):
    emitted: list[tuple] = []
    monkeypatch.setattr(FEED, "emit", lambda *a, **k: emitted.append((a, k)))
    monitor = monitor_on(NS())
    reading_feed(monitor.engine, snapshot, [flip_of(snapshot, "BTCUSDT", "long")])
    monitor._enabled_chats = {CHAT}

    one_tick(monitor)

    assert emitted == [(("alert", "v2.1 flip: BTC"),
                        {"severity": "info", "data": {"type": "V21_FLIP"}})]


def confluence_alert():
    """The engine's own confluence signal, as the monitor builds it."""
    alerts = ProactiveMonitor(_signal_engine(_analyzer_idea()))._check_trade_signals()
    assert [a.alert_type for a in alerts] == ["TRADE_SIGNAL"], "the borrowed fixture signals"
    return alerts[0]


def test_the_confluence_signal_still_goes_out_and_says_which_strategy_it_is():
    alert = confluence_alert()
    lines = alert.body.split("\n")
    assert f"- Source: {CONFLUENCE_LABEL}" in lines
    assert lines.index(f"- Source: {CONFLUENCE_LABEL}") < next(
        i for i, line in enumerate(lines) if line.startswith("- Direction:"))
    assert alert.idea is not None, "it still carries the idea its card and its forward are drawn from"
    assert "Awaiting operator confirmation." in alert.body


def test_a_flip_is_text_only_and_the_forward_and_the_card_stay_the_confluence_signals(
        snapshot, clock, monkeypatch):
    """Through the hook the real ``start_monitor`` installs."""
    drawn: list = []
    monkeypatch.setattr("bot.formatters.signal_card.signal_card_from_idea",
                        lambda idea, **kw: drawn.append(idea))
    forwarder = NS(set_bot=lambda bot: None, post_signal=AsyncMock())
    started = _started(_store(), _Users([CHAT]), CHAT, forwarder=forwarder)
    try:
        started.monitor._enabled_chats = {CHAT}
        engine = NS()
        reading_feed(engine, snapshot, [flip_of(snapshot, "BTCUSDT", "long")])
        (flip,) = ProactiveMonitor(engine)._check_v21_flips()

        async def send_fn(chat_id, text, *rest):
            return None

        asyncio.run(started.monitor._dispatch(flip, send_fn))
        forwarder.post_signal.assert_not_awaited()
        assert drawn == []

        signal = confluence_alert()
        asyncio.run(started.monitor._dispatch(signal, send_fn))
        forwarder.post_signal.assert_awaited_once_with(signal.idea)
        assert drawn == [signal.idea]
    finally:
        started.restore()


# --- the feed's life beside the monitor ----------------------------------------


class _MarketEngine(_HookEngine):
    """The hook engine with the keyless market-client getter the feed asks.

    No client ever arrives, so the feed waits there and fetches nothing.
    """

    def __init__(self):
        super().__init__()
        self.asked = 0

    async def get_futures_exchange(self):
        self.asked += 1
        await asyncio.Event().wait()


def unstarted_host(engine):
    """The real handler class over stand-ins, as ``_started`` in the transcript
    suite builds it, with the engine handed in and nothing run yet. The
    monitor's loop waits until it is cancelled, as the real one does."""
    monitor = ProactiveMonitor.__new__(ProactiveMonitor)
    monitor.engine = engine
    monitor._enabled_chats, monitor._chart_fn, monitor._admin_fn = set(), None, None
    monitor._record_fn, monitor._dispatch = None, AsyncMock()
    monitor.hydrate = lambda: None
    for name in ("chart", "admin", "record", "dm", "anomaly_prefs", "delivery"):
        setattr(monitor, f"set_{name}_fn",
                (lambda held: lambda fn: setattr(monitor, f"_{held}_fn", fn))(name))
    monitor._configured_operator_chats = lambda: {CHAT}

    async def waits(send_fn):
        await asyncio.Event().wait()

    monitor.run = waits
    host = TelegramHandler.__new__(TelegramHandler)
    host.engine, host.monitor, host.users = engine, monitor, _Users([CHAT])
    host.conversations = _store()
    host.forwarder = NS(set_bot=lambda bot: None, post_signal=AsyncMock())
    host._allowlist_ids = lambda: set()
    host._monitor_task = None
    return host


@pytest.fixture
def operator_chat():
    """``start_monitor`` reads the operator's chat from the config."""
    original = bot_config.CONFIG.telegram
    object.__setattr__(bot_config.CONFIG, "telegram", dataclasses.replace(
        original, chat_id=CHAT, admin_ids=CHAT))
    yield CHAT
    object.__setattr__(bot_config.CONFIG, "telegram", original)


def start_then_stop(host, until=None) -> NS:
    """``start_monitor`` and ``stop_monitor`` in one loop, as ``bot/main.py``
    runs them; what was true in between. ``until`` is waited for, up to five
    seconds, before the monitor is stopped."""
    bot = NS(send_message=AsyncMock(), send_photo=AsyncMock())

    async def scenario():
        await host.start_monitor(bot)
        feed_task, monitor_task = host._v21_feed_task, host._monitor_task
        for _ in range(5):
            await asyncio.sleep(0)
        for _ in range(500):
            if until is None or until():
                break
            await asyncio.sleep(0.01)
        seen = NS(
            feed_task=feed_task, monitor_task=monitor_task,
            feed_alive=feed_task is not None and not feed_task.done(),
            monitor_alive=monitor_task is not None and not monitor_task.done(),
            asked=getattr(host.engine, "asked", None),
            announces=host.monitor.announces_v21_flips())
        await host.stop_monitor()
        # Read here, inside the loop: when the loop itself ends it cancels
        # whatever is left, and that would pass for `stop_monitor` having done it.
        seen.feed_cancelled_by_stop = feed_task is not None and feed_task.cancelled()
        seen.monitor_cancelled_by_stop = monitor_task is not None and monitor_task.cancelled()
        return seen

    return asyncio.run(scenario())


def test_the_feed_starts_beside_the_monitor_on_the_engines_market_client(operator_chat):
    engine = _MarketEngine()
    host = unstarted_host(engine)

    seen = start_then_stop(host)

    assert seen.feed_alive and seen.monitor_alive
    assert seen.asked == 1, "the feed asked the engine for its keyless client, once"
    assert seen.announces is True
    assert feed.held_feed(engine).started_ms is not None
    assert seen.feed_task is not seen.monitor_task, "its own task, not a stage of the loop"


def test_stopping_the_monitor_cancels_the_feed(operator_chat):
    host = unstarted_host(_MarketEngine())

    seen = start_then_stop(host)

    assert seen.feed_cancelled_by_stop
    assert seen.monitor_cancelled_by_stop


def test_an_engine_with_no_market_client_starts_no_feed_and_the_monitor_still_starts(
        operator_chat, monkeypatch, caplog):
    log = logging.getLogger("test.v21.feed.start")
    log.propagate = True
    monkeypatch.setattr(alerts_monitor, "system_log", log)
    engine = _HookEngine()
    host = unstarted_host(engine)

    with caplog.at_level(logging.WARNING, logger=log.name):
        seen = start_then_stop(host)

    assert seen.feed_task is None
    assert seen.monitor_alive
    assert seen.announces is False
    assert feed.held_feed(engine) is None, "no state is left for a reader to trust"
    said = [r.getMessage() for r in caplog.records if "v2.1" in r.getMessage()]
    assert said == ["v2.1 signal feed did not start: AttributeError"]


# --- /v21, through the real handler -------------------------------------------


@pytest.fixture
def handler(clock):
    return _make_handler()


@pytest.mark.asyncio
async def test_v21_draws_the_board_the_feed_holds(handler, snapshot):
    reading_feed(handler.engine, snapshot)
    update, ctx = _make_update(text="/v21", args=[])

    await handler._cmd_v21(update, ctx)

    assert replies(update) == cards.render_board(snapshot, NOW)


@pytest.mark.asyncio
async def test_v21_with_a_market_draws_that_market(handler, snapshot):
    reading_feed(handler.engine, snapshot)
    update, ctx = _make_update(text="/v21 btc", args=["btc"])

    await handler._cmd_v21(update, ctx)

    assert replies(update) == cards.render_symbol_card(snapshot, "BTCUSDT", NOW)


@pytest.mark.asyncio
async def test_v21_recipe_needs_no_reading(handler, snapshot):
    update, ctx = _make_update(text="/v21 recipe", args=["recipe"])

    await handler._cmd_v21(update, ctx)

    assert replies(update) == cards.render_recipe()


@pytest.mark.asyncio
@pytest.mark.parametrize("word, name", [
    ("help", "HELP_TEXT"), ("HELP", "HELP_TEXT"), ("manual", "HELP_TEXT"),
    ("signals", "SIGNALS_TEXT"), ("legend", "SIGNALS_TEXT")])
async def test_v21_help_and_signals_answer_with_no_reading_and_with_one(
        handler, snapshot, word, name):
    """One message each, the text alone: no board, no keyboard."""
    text = getattr(manual, name)
    update, ctx = _make_update(text=f"/v21 {word}", args=[word])

    await handler._cmd_v21(update, ctx)

    assert replies(update) == text
    assert update.message.reply_text.call_count == 1
    assert update.message.reply_text.call_args.kwargs.get("reply_markup") is None

    reading_feed(handler.engine, snapshot)
    again, ctx = _make_update(text=f"/v21 {word}", args=[word])
    await handler._cmd_v21(again, ctx)
    assert replies(again) == text


@pytest.mark.asyncio
async def test_v21_reads_the_board_against_its_own_clock(handler, snapshot, clock):
    """A board drawn after the reading went stale says so."""
    reading_feed(handler.engine, snapshot)
    clock["ms"] = snapshot["fresh_until_ms"] + 1
    update, ctx = _make_update(text="/v21", args=[])

    await handler._cmd_v21(update, ctx)

    assert "<b>Not current.</b>" in replies(update)
    assert "entry until" not in replies(update)


@pytest.mark.asyncio
async def test_v21_before_the_first_reading_says_none_yet(handler, snapshot):
    feed.feed_state(handler.engine).started_ms = NOW
    update, ctx = _make_update(text="/v21", args=[])

    await handler._cmd_v21(update, ctx)

    assert "<b>No v2.1 reading yet.</b>" in replies(update)
    assert "not running" not in replies(update)


@pytest.mark.asyncio
async def test_v21_where_no_feed_runs_says_that_and_starts_none(handler, snapshot):
    update, ctx = _make_update(text="/v21", args=[])

    await handler._cmd_v21(update, ctx)

    assert "<b>The v2.1 feed is not running here.</b>" in replies(update)
    assert "reading yet" not in replies(update)
    assert feed.held_feed(handler.engine) is None


@pytest.mark.asyncio
async def test_v21_with_a_market_it_does_not_read_names_the_ones_it_does(handler, snapshot):
    reading_feed(handler.engine, snapshot)
    update, ctx = _make_update(text="/v21 doge", args=["doge"])

    await handler._cmd_v21(update, ctx)

    assert replies(update) == (
        "v2.1 does not read <code>doge</code>.\nIt reads: BTC, ETH, SOL, XAU, NVDA.")


@pytest.mark.asyncio
async def test_v21_asks_the_market_for_nothing(handler, snapshot, monkeypatch):
    """It draws what is held. A command that fetched would be a second feed."""
    asked: list = []

    async def refuses():
        asked.append("client")
        raise AssertionError("/v21 asked for a market client")

    monkeypatch.setattr(handler.engine, "get_futures_exchange", refuses)
    reading_feed(handler.engine, snapshot)
    for args in ([], ["btc"], ["recipe"], ["doge"]):
        update, ctx = _make_update(text="/v21", args=args)
        await handler._cmd_v21(update, ctx)
        assert replies(update)

    assert asked == []


# --- the other texts that say which strategy speaks ----------------------------


@pytest.mark.asyncio
async def test_watch_on_promises_the_flips_where_a_feed_was_started(handler, snapshot):
    feed.feed_state(handler.engine).started_ms = NOW
    update, ctx = _make_update(text="/watch on", args=["on"])

    await handler._cmd_watch(update, ctx)

    said = replies(update).split("\n")
    assert cards.watch_line() in said
    assert cards.watch_line().startswith("• v2.1 flips on the 3 crypto pairs, ")
    assert said.index(cards.watch_line()) < said.index(
        "• Engine state changes (halt/cooldown)")


@pytest.mark.asyncio
async def test_watch_on_promises_no_flips_where_no_feed_runs(handler):
    update, ctx = _make_update(text="/watch on", args=["on"])

    await handler._cmd_watch(update, ctx)

    assert "PROACTIVE ALERTS ON" in replies(update)
    assert "v2.1" not in replies(update)


@pytest.mark.parametrize("monitor, promised", [
    (NS(announces_v21_flips=lambda: True), True),
    (NS(announces_v21_flips=lambda: False), False),
    (NS(announces_v21_flips=lambda: object()), False),     # a mock answers something
    (NS(announces_v21_flips=lambda: None), False),
    (NS(announces_v21_flips=True), False),                 # not a thing one can ask
    (NS(), False),
    (None, False),
], ids=["yes", "no", "a-mock", "no-answer", "not-callable", "cannot-be-asked", "no-monitor"])
def test_only_a_monitor_that_says_yes_gets_the_flips_promised(monitor, promised):
    from bot.skills.agent_commands import _v21_flips_line

    assert _v21_flips_line(monitor) == (cards.watch_line() + "\n" if promised else "")


def test_the_watch_line_counts_the_recipes_own_pairs():
    assert len(recipe.CRYPTO_SYMBOLS) == 18
    assert cards.watch_line() == (
        "• v2.1 flips on the 18 crypto pairs, one message per 15m close "
        "(signals only, <code>/v21</code> for the board)")


def test_the_scans_title_is_written_once_and_both_of_its_surfaces_use_it():
    """The text reply and the card caption sit inside a long handler no test
    drives, so this one is a scan of its source: one title, used twice."""
    source = code_only((REPO / "bot" / "skills" / "scan_skill.py").read_text(encoding="utf-8"))
    assert source.count("RUNECLAW Live Scan") == 1, "a second hand-written title"
    assert source.count("live_scan_title(") == 3, "the definition, the reply and the caption"


def test_the_confluence_scan_is_titled_as_the_deep_scan():
    title = live_scan_title("14:15 UTC")
    assert title.split("\n") == [
        "⚔️ <b>RUNECLAW Live Scan</b> — 14:15 UTC",
        f"<i>{CONFLUENCE_LABEL}</i>",
    ]
    assert CONFLUENCE_LABEL == "Deep scan (confluence)"
