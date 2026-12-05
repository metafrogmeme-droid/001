"""The v2.1 reading on its way to the website.

Two roads, one block. The scan payload carries the reading the feed holds, so
every scan push is whole; and each new reading is posted on its own, beside
the stored scan, so the board does not wait for a scan cycle. Either way the
block is the snapshot as the feed made it: facts about public markets, with
no size, no account figure and no order on it.

Nothing is posted here: the poster is replaced, and the one loop that runs
reads from a stand-in that serves candles and refuses everything else.
"""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace as NS

import pytest

import bot.utils.website_sync as website_sync
from bot.core.v21 import feed, flips, recipe
from bot.core.v21.snapshot import SNAPSHOT_KEYS
from bot.skills.scan_skill import _build_scan_payload, v21_block
from tests.test_an_alert_is_in_the_transcript import _HookEngine
from tests.test_v21_alerts import operator_chat as _alerts_operator_chat
from tests.test_v21_alerts import reading_feed, start_then_stop, unstarted_host
from tests.test_v21_cards import small_universe as _cards_universe
from tests.test_v21_cards import snapshot as _cards_snapshot
from tests.test_v21_feed import CandleOnlyExchange, all_keys

#: Names a signal block has no business carrying: an order's, or an account's.
ORDER_OR_ACCOUNT_KEYS = frozenset({
    "size", "size_usd", "qty", "quantity", "amount", "contracts", "notional", "margin",
    "leverage", "order_type", "order_id", "client_oid", "client_order_id", "post_only",
    "reduce_only", "balance", "equity", "pnl", "pnl_usd", "usd", "api_key", "secret",
})


@pytest.fixture(name="snapshot")
def _snapshot(monkeypatch) -> dict:
    """The card suite's reading, through that suite's own fixture functions."""
    _cards_universe.__wrapped__(monkeypatch)
    return _cards_snapshot.__wrapped__(None)


@pytest.fixture(name="operator_chat")
def _operator_chat():
    yield from _alerts_operator_chat.__wrapped__()


# --- on the scan payload ---------------------------------------------------------


def test_the_scan_payload_carries_the_reading_the_feed_holds(snapshot):
    engine = NS()
    reading_feed(engine, snapshot)

    payload = _build_scan_payload([], engine, scanned=False)

    assert payload["v21"] is snapshot, "forwarded whole, not rebuilt"
    assert tuple(payload["v21"]) == SNAPSHOT_KEYS


@pytest.mark.parametrize("engine", [None, NS()], ids=["no-engine", "no-feed"])
def test_a_payload_built_where_no_feed_runs_has_no_v21_block(engine):
    assert "v21" not in _build_scan_payload([], engine, scanned=False)
    assert v21_block(engine) == {}
    assert engine is None or not hasattr(engine, "_v21_feed"), "building a payload starts nothing"


def test_a_feed_that_has_not_read_yet_sends_no_block(snapshot):
    """Absent, not an empty board: the website keeps what it was last sent."""
    engine = NS()
    feed.feed_state(engine).started_ms = snapshot["now_ms"]

    assert "v21" not in _build_scan_payload([], engine, scanned=False)


def test_the_block_changes_nothing_else_on_the_payload(snapshot):
    engine = NS()
    before = _build_scan_payload([], engine, scanned=False)
    reading_feed(engine, snapshot)
    after = _build_scan_payload([], engine, scanned=False)

    assert set(after) - set(before) == {"v21"}
    assert set(before) - set(after) == set()
    for key in ("regime", "circuit_breaker", "features"):      # the blocks with no clock in them
        assert after[key] == before[key], key


def test_the_block_is_plain_json_with_no_order_and_no_account_field(snapshot):
    engine = NS()
    reading_feed(engine, snapshot)
    block = _build_scan_payload([], engine, scanned=False)["v21"]

    assert json.loads(json.dumps(block)) == block, "no value needs a fallback encoder"
    found = {key.lower() for key in all_keys(block)} & ORDER_OR_ACCOUNT_KEYS
    assert found == set()
    assert "atr" in all_keys(block), "the walk reached the rows"


# --- on its own push --------------------------------------------------------------


def test_a_reading_is_posted_beside_the_scan_and_not_over_it(snapshot, monkeypatch):
    posted: list = []
    monkeypatch.setattr(website_sync, "_post",
                        lambda path, data, **kw: posted.append((path, data, kw)) or {"ok": True})

    assert website_sync.sync_v21(snapshot) is True

    assert posted == [("/api/bot/sync/scan", {"v21_only": True, "v21": snapshot}, {
        "retries": 3, "backoff": website_sync._COLD_START_BACKOFF,
        "timeout": website_sync._COLD_START_TIMEOUT})]


@pytest.mark.parametrize("answer", [None, {}, {"ok": False}, {"error": "x"}])
def test_a_post_the_website_did_not_take_is_not_reported_as_synced(snapshot, monkeypatch, answer):
    monkeypatch.setattr(website_sync, "_post", lambda path, data, **kw: answer)
    assert website_sync.sync_v21(snapshot) is False


def test_with_no_sync_secret_nothing_is_posted(snapshot, monkeypatch):
    posted: list = []
    monkeypatch.delenv("BOT_SYNC_SECRET", raising=False)
    monkeypatch.setattr(website_sync, "SYNC_SECRET", "")
    monkeypatch.setattr(website_sync, "sync_v21", posted.append)
    threads_before = threading.active_count()

    website_sync.sync_v21_in_background(snapshot)

    assert posted == [] and threading.active_count() == threads_before


def test_with_a_sync_secret_the_reading_is_posted_off_the_callers_thread(snapshot, monkeypatch):
    posted: list = []
    done = threading.Event()

    def record(block):
        posted.append((block, threading.current_thread().name))
        done.set()

    monkeypatch.setenv("BOT_SYNC_SECRET", "a-test-value")
    monkeypatch.setattr(website_sync, "sync_v21", record)

    website_sync.sync_v21_in_background(snapshot)

    assert done.wait(5)
    assert posted == [(snapshot, "v21-sync")]
    assert threading.current_thread().name != "v21-sync"


# --- the feed hands each reading on ---------------------------------------------


class _ServedEngine(_HookEngine):
    """The hook engine with a market client that serves candles and refuses
    everything else."""

    def __init__(self, exchange):
        super().__init__()
        self.exchange = exchange

    async def get_futures_exchange(self):
        return self.exchange


def test_each_reading_the_feed_makes_goes_to_the_website(
        operator_chat, monkeypatch, tmp_path):
    """Through the real ``start_monitor``. Every market is down here, and that
    reading goes too: a board of reasons is what the website should then show."""
    _cards_universe.__wrapped__(monkeypatch)
    monkeypatch.setattr(flips, "flip_record_path", lambda: tmp_path / "flips.json")
    sent: list = []
    monkeypatch.setattr(website_sync, "sync_v21_in_background", sent.append)
    exchange = CandleOnlyExchange({}, feed.wall_clock_ms())
    exchange.failing = {symbol: ConnectionError("down") for symbol in recipe.universe()}
    engine = _ServedEngine(exchange)

    start_then_stop(unstarted_host(engine), until=lambda: bool(sent))

    held = feed.held_snapshot(engine)
    assert held is not None and sent == [held]
    assert held["counts"] == {"symbols": 5, "read": 0, "unread": 5}
    assert {row["detail"] for row in held["rows"]} == {"ConnectionError"}
