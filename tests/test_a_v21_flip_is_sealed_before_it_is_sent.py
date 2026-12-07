"""A v2.1 flip is sealed on the website before it is sent, and the website is
told when Telegram took the message (bot/core/v21_receipts.py).

Driven, not scanned:

* the switch: ``V21_RECEIPTS_ENABLED`` is off unless it is "1" or "true", and
  off, the feed asks the website nothing and the message is what it was;
* the order: the seal is asked for after the reading is on the flip record
  and before the flip is held for the announcer, so a message is built only
  from flips whose seal already exists, and it carries the seal;
* the website saying no (off, unreachable, a conflict, too slow, a hook that
  raises) costs no flip: the message names the flips that were not sealed;
* the delivery report: per chat, whether the send landed and Telegram's own
  timestamp on the message, counted and timed, never a chat;
* the alert sender ``start_monitor`` builds returns what Telegram answered and
  raises what it refused, so a failed send is never counted as delivered;
* the three shapes of :func:`website_sync.post_answer`.

``app/test/fixtures/v21_receipts_wire.json`` is what the bot sends, made here
from the bot's own code; the Node suite posts it to the website's routes.
Regenerate with ``python3 tests/test_a_v21_flip_is_sealed_before_it_is_sent.py``.

Nothing here reaches the network: the website is a stand-in.
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import sys
import urllib.error
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace as NS

REPO = Path(__file__).resolve().parent.parent
if __name__ == "__main__":
    sys.path.insert(0, str(REPO))

import pytest  # noqa: E402 - the path line above comes first when run by hand

from bot.core import v21_receipts  # noqa: E402
from bot.core.proactive_monitor import Alert, ProactiveMonitor  # noqa: E402
from bot.core.v21 import cards, feed, recipe  # noqa: E402
from bot.utils import website_sync  # noqa: E402
from tests.test_v21_signal_rules import CRASH, T_CRASH, T_UP  # noqa: E402
from tests.test_v21_snapshot_and_flips import row_at  # noqa: E402

FIXTURE = REPO / "app" / "test" / "fixtures" / "v21_receipts_wire.json"
SEAL = "ab" * 32
KEY = "v21:" + SEAL


def wire_fixture() -> dict:
    """The seal request, a delivery report and a no-call claim, as the bot
    makes them, and how long after a day ends the bot first claims it (the
    website's suite checks that against the hour it opens the claim at)."""
    row = row_at("BTCUSDT", CRASH, T_CRASH + 15_000)
    flip = {"symbol": "BTCUSDT", "base": "BTC", "tier": "crypto", "from_side": "long",
            "side": row["side"], "bar_ts": row["bar_ts"], "as_of_ms": T_CRASH, "row": row}
    landed = NS(date=datetime.fromtimestamp(T_CRASH // 1000 + 30, UTC))
    report = v21_receipts.delivery_report(
        (KEY,), [(True, landed), (True, NS(date=None)), (False, None)])
    return {"seal_request": {"flips": [v21_receipts.wire_flip(flip)]}, "delivery_report": report,
            "no_call_request": v21_receipts.no_call_request("2023-12-01"),
            "no_call_opens_after_ms": v21_receipts.CLAIM_AFTER_MS}


def test_the_website_fixture_is_what_the_bot_sends():
    """The Node suite posts this to the website's routes as the bot's request."""
    assert json.loads(FIXTURE.read_text(encoding="utf-8")) == wire_fixture(), (
        "regenerate with: python3 tests/test_a_v21_flip_is_sealed_before_it_is_sent.py")


# ── the switch ───────────────────────────────────────────────────────────────


def test_the_switch_is_off_unless_it_says_one_or_true():
    assert v21_receipts.receipts_on({}) is False
    for raw, on in (("1", True), ("true", True), (" TRUE ", True), ("yes", False),
                    ("on", False), ("0", False), ("", False)):
        assert v21_receipts.receipts_on({v21_receipts.FLAG: raw}) is on, raw


class Website:
    """The website's two routes, recorded. ``answers`` maps a path to what it
    says: a SyncAnswer, an exception to raise, or a callable of the body."""

    def __init__(self, monkeypatch, state=None, **answers):
        self.calls: list[tuple[str, dict, list]] = []
        self.state = state
        self.answers = answers
        monkeypatch.setattr(website_sync, "post_answer", self._post)
        monkeypatch.setattr(website_sync, "post_answer_through_cold_start", self._post)

    def _post(self, path, data, **_kw):
        held = list(self.state.flips) if self.state is not None else []
        self.calls.append((path, json.loads(json.dumps(data)), held))
        answer = self.answers.get(path.rsplit("/", 1)[-1])
        if isinstance(answer, Exception):
            raise answer
        if callable(answer):
            return answer(data)
        if answer is None:
            raise AssertionError(f"the website was asked {path} and nobody said it would be")
        return answer


def sealed_for(data: dict) -> website_sync.SyncAnswer:
    """The website's answer to a seal request: one receipt per flip."""
    return website_sync.SyncAnswer(200, {"ok": True, "receipts": [
        {"symbol": f["symbol"], "bar_ts": f["bar_ts"], "key": KEY, "seal": SEAL,
         "sealed_at": "2026-12-05T13:15:21.000Z", "existing": False}
        for f in data["flips"]]})


@pytest.fixture
def market(monkeypatch, tmp_path):
    """The feed suite's shaped market: BTC alone flips short at T_CRASH."""
    from tests.test_v21_feed import CandleOnlyExchange, shaped_paths

    monkeypatch.setattr(recipe, "CRYPTO_SYMBOLS", ("BTCUSDT", "ETHUSDT"))
    monkeypatch.setattr(recipe, "NON_CRYPTO_SYMBOLS", ("XAUUSDT",))
    # The no-call tally the hook keeps (tests/test_a_v21_day_without_a_call_is_sealed.py).
    monkeypatch.setattr(v21_receipts, "tally_path", lambda: tmp_path / "v21_receipts.json")
    exchange = CandleOnlyExchange(shaped_paths(("BTCUSDT", "ETHUSDT", "XAUUSDT")), T_UP + 15_000)
    return NS(exchange=exchange, record=tmp_path / "flips.json")


async def read(state, market, now, on_record=v21_receipts.on_record):
    market.exchange.now_ms = now

    async def get():
        return market.exchange

    return await feed.refresh_feed(state, get, now_ms=now, record_path=market.record,
                                   on_record=on_record)


async def flip_reading(state, market, on_record=v21_receipts.on_record):
    """The first reading (no flip), then the crash (BTC flips short)."""
    await read(state, market, T_UP + 15_000, on_record)
    await read(state, market, T_CRASH + 15_000, on_record)


def alert_from(state, monkeypatch) -> Alert:
    """The monitor's own check builds the message, fifteen seconds after the
    crash close. No loop runs on ``state``, so the feed claims no fault."""
    monitor = ProactiveMonitor.__new__(ProactiveMonitor)
    monitor.engine = NS(_v21_feed=state)
    monkeypatch.setattr(feed, "wall_clock_ms", lambda: T_CRASH + 15_000)
    (alert,) = monitor._check_v21_flips()
    return alert


async def test_off_the_feed_asks_the_website_nothing_and_the_message_is_unchanged(
        market, monkeypatch):
    monkeypatch.delenv(v21_receipts.FLAG, raising=False)
    site = Website(monkeypatch)
    state = feed.FeedState()
    await flip_reading(state, market)
    assert site.calls == []
    assert [f["symbol"] for f in state.flips] == ["BTCUSDT"]
    assert "receipt" not in state.flips[0]
    card = cards.flip_alert(list(state.flips), T_CRASH + 15_000)
    alert = alert_from(state, monkeypatch)
    assert alert.body == card["body"], "off, the message is what it was"
    assert alert.receipt_keys == ()
    assert v21_receipts.report_delivery((KEY,), [(True, None)]) is None


# ── sealed before it is held ─────────────────────────────────────────────────


async def test_the_seal_is_asked_for_before_the_flip_is_held_and_the_message_carries_it(
        market, monkeypatch):
    monkeypatch.setenv(v21_receipts.FLAG, "1")
    state = feed.FeedState()
    site = Website(monkeypatch, state=state, seal=sealed_for)
    await flip_reading(state, market)

    (path, body, held_then) = site.calls[-1]
    assert path == v21_receipts.SEAL_PATH
    assert held_then == [], "nothing was held for the announcer when the seal was asked for"
    (sent,) = body["flips"]
    held = state.flips[0]
    assert sent == {
        "symbol": "BTCUSDT", "base": "BTC", "tier": "crypto", "from_side": "long", "side": "short",
        "bar_ts": held["bar_ts"], "as_of_ms": T_CRASH, "close": held["row"]["close"],
        "stop_ref": held["row"]["stop_ref"], "take_profit_ref": held["row"]["take_profit_ref"],
    }
    assert held["receipt"] == {"key": KEY, "seal": SEAL, "sealed_at": "2026-12-05T13:15:21.000Z"}

    alert = alert_from(state, monkeypatch)
    assert alert.receipt_keys == (KEY,)
    lines = alert.body.split("\n")
    assert f"\U0001f50f Sealed before sending: BTC <code>{SEAL[:12]}</code>" in lines
    assert f"Receipts: {website_sync.WEBSITE_URL}/v21-receipts" in lines
    assert cards.PLACES_NOTHING in alert.body
    # Only what a message announces is sealed: the first reading had no flip,
    # and a non-crypto flip is on the board, not in a message.
    assert len(site.calls) == 1


def test_the_lines_are_html_like_the_card_they_end(monkeypatch):
    """The message is sent with parse_mode HTML: a name is escaped, as the card's head is."""
    monkeypatch.setenv(v21_receipts.FLAG, "1")
    odd = {"symbol": "X", "base": "A<B", "tier": recipe.TIER_CRYPTO, "from_side": "long", "side": "short",
           "receipt": {"key": KEY, "seal": SEAL}}
    unsealed = {**odd, "base": "C&D", "receipt": {"error": "refused"}}
    assert v21_receipts.receipt_lines([odd, unsealed]) == [
        f"\U0001f50f Sealed before sending: A&lt;B <code>{SEAL[:12]}</code>",
        f"Receipts: {website_sync.WEBSITE_URL}/v21-receipts",
        "\u26a0\ufe0f Not sealed (the website refused the request): C&amp;D",
    ]


async def test_a_non_crypto_flip_is_not_sealed(monkeypatch):
    monkeypatch.setenv(v21_receipts.FLAG, "1")
    site = Website(monkeypatch, seal=sealed_for)
    xau = {"symbol": "XAUUSDT", "base": "XAU", "tier": recipe.TIER_NON_CRYPTO, "from_side": "long",
           "side": "short", "bar_ts": 1, "as_of_ms": 2, "row": {}}
    await v21_receipts.on_record(2, [], [xau])
    assert site.calls == [] and "receipt" not in xau


@pytest.mark.parametrize("answer, words", [
    (website_sync.SyncAnswer(404), "receipts are off on the website"),
    (website_sync.SyncAnswer(None, fault="URLError"), "the website could not be reached"),
    (website_sync.SyncAnswer(400), "the website refused the request"),
    (website_sync.SyncAnswer(200, {"ok": True, "receipts": [
        {"symbol": "BTCUSDT", "bar_ts": None, "error": "conflict"}]}), "the website did not answer for it"),
    (lambda data: website_sync.SyncAnswer(200, {"ok": True, "receipts": [
        {"symbol": f["symbol"], "bar_ts": f["bar_ts"], "key": "v21:" + "cd" * 32, "seal": SEAL}
        for f in data["flips"]]}), "the website did not answer for it"),
    (lambda data: website_sync.SyncAnswer(200, {"ok": True, "receipts": [
        {"symbol": f["symbol"], "bar_ts": f["bar_ts"], "key": "v21:abc", "seal": "abc"}
        for f in data["flips"]]}), "the website did not answer for it"),
    (lambda data: website_sync.SyncAnswer(200, {"ok": True, "receipts": [
        {"symbol": f["symbol"], "bar_ts": f["bar_ts"], "error": "late"} for f in data["flips"]]}),
     "the website seals a flip only within an hour of its close"),
], ids=["off", "unreachable", "refused", "another-bar", "key-not-its-seal", "short-seal", "late"])
async def test_a_website_that_says_no_costs_no_flip_and_the_message_says_why(
        market, monkeypatch, answer, words):
    monkeypatch.setenv(v21_receipts.FLAG, "true")
    state = feed.FeedState()
    Website(monkeypatch, state=state, seal=answer)
    await flip_reading(state, market)
    assert [f["symbol"] for f in state.flips] == ["BTCUSDT"], "the flip is still announced"
    alert = alert_from(state, monkeypatch)
    assert alert.receipt_keys == ()
    assert f"⚠️ Not sealed ({words}): BTC" in alert.body.split("\n")
    assert "Sealed before sending" not in alert.body, "no seal is claimed for a flip that has none"


async def test_a_conflict_is_named_as_one(market, monkeypatch):
    monkeypatch.setenv(v21_receipts.FLAG, "1")
    state = feed.FeedState()

    def conflict(data):
        return website_sync.SyncAnswer(200, {"ok": True, "receipts": [
            {"symbol": f["symbol"], "bar_ts": f["bar_ts"], "error": "conflict"} for f in data["flips"]]})

    Website(monkeypatch, state=state, seal=conflict)
    await flip_reading(state, market)
    assert state.flips[0]["receipt"] == {"error": "conflict"}
    assert ("⚠️ Not sealed (the website holds another seal for this market and bar): BTC"
            in alert_from(state, monkeypatch).body.split("\n"))


async def test_a_hook_that_raises_or_hangs_costs_no_flip(market, monkeypatch, caplog):
    monkeypatch.setenv(v21_receipts.FLAG, "1")
    state = feed.FeedState()
    Website(monkeypatch, state=state, seal=ConnectionResetError("secret-ish detail"))
    with caplog.at_level(logging.WARNING, logger="bot.core.v21.feed"):
        await flip_reading(state, market)
    assert [f["symbol"] for f in state.flips] == ["BTCUSDT"]
    assert "v2.1 record hook failed: ConnectionResetError" in caplog.text
    assert "secret-ish" not in caplog.text, "the class, never the message"
    assert ("⚠️ Not sealed (no seal came back in time): BTC"
            in alert_from(state, monkeypatch).body.split("\n"))

    async def hangs(close_ms, rows, flips):
        await asyncio.sleep(3600)

    monkeypatch.setattr(feed, "RECORD_HOOK_TIMEOUT_S", 0.05)
    slow = feed.FeedState()
    market.record.unlink()
    # Bounded here as well: without the feed's own bound this would wait an hour.
    await asyncio.wait_for(flip_reading(slow, market, on_record=hangs), 30)
    assert [f["symbol"] for f in slow.flips] == ["BTCUSDT"], "a slow hook holds nobody's flip"


async def test_the_hook_sees_every_recorded_reading(market):
    seen: list[tuple[int, int, list[str]]] = []

    async def hook(close_ms, rows, flips):
        seen.append((close_ms, len(rows), [f["symbol"] for f in flips]))

    await flip_reading(feed.FeedState(), market, on_record=hook)
    assert seen == [(T_UP, 3, []), (T_CRASH, 3, ["BTCUSDT"])]


# ── delivery ─────────────────────────────────────────────────────────────────


def test_a_delivery_report_counts_and_times_and_names_no_chat():
    at = datetime(2026, 12, 5, 13, 15, 24, tzinfo=UTC)
    report = v21_receipts.delivery_report((KEY,), [
        (True, NS(date=at, chat=NS(id=111))),
        (True, None),
        (True, NS(date=datetime(2026, 12, 5, 13, 15, 24))),   # naive: not a reading
        (False, None),
    ])
    assert report == {"keys": [KEY], "recipients": 4, "delivered_s": [int(at.timestamp())],
                      "unclocked": 2, "failed": 1}
    assert "111" not in json.dumps(report)


def monitor_with(chats, delivery):
    monitor = ProactiveMonitor.__new__(ProactiveMonitor)
    monitor._enabled_chats = set(chats)
    monitor._chart_fn = monitor._admin_fn = monitor._record_fn = None
    monitor._delivery_fn = delivery
    return monitor


async def test_dispatch_hands_each_chats_outcome_to_the_delivery_hook(monkeypatch):
    from bot.core.agent_feed import FEED
    monkeypatch.setattr(FEED, "emit", lambda *a, **k: None)
    at = datetime(2026, 12, 5, 13, 15, 24, tzinfo=UTC)
    got: list = []
    monitor = monitor_with({"1", "2", "3"}, lambda keys, results: got.append((keys, results)))

    async def send_fn(chat_id, text):
        if chat_id == "2":
            raise RuntimeError("blocked")
        return NS(date=at) if chat_id == "1" else None

    alert = Alert(alert_type="V21_FLIP", severity="INFO", title="v2.1 flip: BTC", body="x",
                  receipt_keys=(KEY,))
    await monitor._dispatch(alert, send_fn)
    ((keys, results),) = got
    assert keys == (KEY,)
    assert sorted((landed, getattr(m, "date", None) is not None) for landed, m in results) == [
        (False, False), (True, False), (True, True)]
    assert v21_receipts.delivery_report(keys, results) == {
        "keys": [KEY], "recipients": 3, "delivered_s": [int(at.timestamp())], "unclocked": 1, "failed": 1}

    got.clear()
    await monitor._dispatch(Alert(alert_type="V21_FLIP", severity="INFO", title="t", body="x"), send_fn)
    assert got == [], "a message without receipts reports nothing"


async def test_a_delivery_hook_that_raises_is_not_the_message(monkeypatch, caplog):
    from bot.core.agent_feed import FEED
    monkeypatch.setattr(FEED, "emit", lambda *a, **k: None)
    sent: list = []

    def broken(keys, results):
        raise ValueError("nope")

    monitor = monitor_with({"1"}, broken)

    async def send_fn(chat_id, text):
        sent.append(chat_id)

    with caplog.at_level(logging.WARNING):
        await monitor._dispatch(Alert(alert_type="V21_FLIP", severity="INFO", title="t", body="x",
                                      receipt_keys=(KEY,)), send_fn)
    assert sent == ["1"]
    assert "v2.1 delivery report skipped: ValueError" in caplog.text


def test_the_report_goes_to_the_website_on_its_own_thread(monkeypatch):
    monkeypatch.setenv(v21_receipts.FLAG, "1")
    site = Website(monkeypatch, delivered=website_sync.SyncAnswer(200, {"ok": True}))
    thread = v21_receipts.report_delivery((KEY,), [(True, None)])
    assert thread is not None
    thread.join(5)
    ((path, body, _),) = site.calls
    assert path == v21_receipts.DELIVERED_PATH
    assert body == {"keys": [KEY], "recipients": 1, "delivered_s": [], "unclocked": 1, "failed": 0}
    assert v21_receipts.report_delivery((), [(True, None)]) is None, "no keys, nothing to report"


# ── the alert sender ─────────────────────────────────────────────────────────


def sender(**kw):
    """The alert sender the real ``start_monitor`` builds, captured as it is
    handed to the monitor's loop. ``run`` is a plain function so the capture
    does not wait for the loop's task to take a step."""
    from tests.test_an_alert_is_in_the_transcript import _started, _store, _Users

    handed: list = []

    def run(send_fn):
        handed.append(send_fn)
        return asyncio.sleep(0)

    _started(_store(), _Users(["111"]), "111", run=run, **kw).restore()
    (send_fn,) = handed
    return send_fn


def test_the_alert_sender_hands_back_the_message_telegram_returned():
    """The receipt's clock is Telegram's stamp on this message."""
    from unittest.mock import AsyncMock

    message = NS(date=datetime(2026, 12, 5, 13, 15, 24, tzinfo=UTC))
    bot = NS(send_message=AsyncMock(return_value=message), send_photo=AsyncMock())
    send_fn = sender(bot=bot)
    assert asyncio.run(send_fn("111", "hello")) is message
    kw = bot.send_message.await_args.kwargs
    assert (kw["chat_id"], kw["text"], kw["parse_mode"]) == (111, "hello", "HTML")


def test_the_alert_sender_raises_what_telegram_refused():
    """It swallowed every exception, so a failed send read as sent, and the
    retry and the LOST audit in ``_dispatch`` never ran."""
    send_fn = sender(failing=True)
    with pytest.raises(RuntimeError, match="telegram said no"):
        asyncio.run(send_fn("111", "hello"))


# ── the three shapes of an answer ────────────────────────────────────────────


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_post_answer_says_answered_refused_or_unreachable(monkeypatch, caplog):
    monkeypatch.setattr(website_sync, "WEBSITE_URL", "https://site.invalid")
    monkeypatch.setenv("BOT_SYNC_SECRET", "x" * 32)
    monkeypatch.setattr(website_sync._t, "sleep", lambda s: None)
    replies: list = []

    def urlopen(req, timeout):
        replies.append(req.full_url)
        nxt = answers.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return _Resp(nxt)

    monkeypatch.setattr(website_sync.urllib.request, "urlopen", urlopen)

    answers = [b'{"ok": true}']
    assert website_sync.post_answer("/p", {}) == website_sync.SyncAnswer(200, {"ok": True})

    answers = [urllib.error.HTTPError("u", 404, "nf", {}, io.BytesIO(b'{"error":"body text"}'))]
    assert website_sync.post_answer("/p", {}) == website_sync.SyncAnswer(404)

    answers = [urllib.error.HTTPError("u", 503, "cold", {}, io.BytesIO(b'{"error":"body text"}'))]
    with caplog.at_level(logging.WARNING, logger=website_sync.log.name):
        assert website_sync.post_answer("/p", {}) == website_sync.SyncAnswer(503)
    assert "Sync to /p gave up after 1 attempt(s): 503" in caplog.text
    assert "body text" not in caplog.text, "a body is never logged"

    answers = [urllib.error.URLError("refused")]
    got = website_sync.post_answer("/p", {})
    assert (got.status, got.fault, got.ok) == (None, "URLError", False)

    answers = [b'[1, 2]']
    assert website_sync.post_answer("/p", {}).fault == "UnreadableAnswer", (
        "a 200 that is not an object is not an answer")

    answers = [urllib.error.HTTPError("u", 503, "cold", {}, io.BytesIO(b"")), b'{"ok": true}']
    assert website_sync.post_answer("/p", {}, retries=1).ok, "a 5xx is retried when asked"
    answers = [urllib.error.HTTPError("u", 400, "bad", {}, io.BytesIO(b""))]
    assert website_sync.post_answer("/p", {}, retries=3) == website_sync.SyncAnswer(400)
    assert answers == [], "a 4xx is not retried"

    monkeypatch.delenv("BOT_SYNC_SECRET")
    monkeypatch.setattr(website_sync, "SYNC_SECRET", "")
    before = len(replies)
    assert website_sync.post_answer("/p", {}).fault == "NotConfigured"
    assert len(replies) == before, "no secret, no request"


if __name__ == "__main__":
    FIXTURE.write_text(json.dumps(wire_fixture(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"wrote {FIXTURE.relative_to(REPO)}")
