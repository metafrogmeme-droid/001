"""The 90m feed: public candles in, one snapshot per closed 15m candle out.

The exchange here is a stand-in that answers the candle read and refuses
every other attribute, so a feed that asked for a balance, a position or an
order would fail the test that drove it. Nothing here touches the network.

What is driven:

* one reading names all 18 pairs, each row the one ``snapshot_row`` gives on
  the same closed candles (416 of 15m: 400 for the window and 16 for the
  replay; 120 of 4h);
* only 15m and 4h candles are asked for, and a candle still forming is never
  read;
* the next close asks only for what it does not hold, and gives the same
  answer as a feed that read everything again;
* one pair that cannot be read is named, with the class of what went wrong,
  and the others are still read;
* the shadow record rides in the snapshot as the stats reader gives it;
* the loop hands each new reading on and reads again after the next close.
"""
from __future__ import annotations

import asyncio
import json
import random

import pytest

from bot.core.v21.bars import candles_from_rows
from bot.core.v21_90m import feed, recipe
from bot.core.v21_90m.snapshot import SNAPSHOT_KEYS, snapshot_row
from bot.core.v21_90m.stats import STATUS_PENDING, STATUS_READ
from bot.utils.market_symbols import perp_symbol
from tests.test_v21_90m_stats import FIXTURE as STATS_FIXTURE

Q = recipe.CHECK_MS
H4 = recipe.FOUR_HOUR_MS
#: 13 Dec 2026, 08:30 UTC plus the feed's read delay: a 15m close, not a 4h one.
NOW = 1797150600000 + 20_000
START = (NOW // H4 - 130) * H4      # enough 4h history for 120 closed bars
MINUTES = {"15m": 15, "4h": 240}

#: Fragments that would make a key an order, a balance or a dollar figure.
ORDER_WORDS = (
    "size", "qty", "quantity", "margin", "notional", "leverage", "order", "client",
    "oid", "reduce", "post_only", "balance", "equity", "pnl", "usd", "amount",
    "trigger", "contracts", "fee", "price",
)


def walk(symbol: str, end_ms: int) -> list[list]:
    """A seeded random walk of 15m rows for ``symbol`` from START to ``end_ms``."""
    rng = random.Random(symbol)
    price = 10 + rng.random() * 100
    out = []
    ts = START
    while ts <= end_ms:
        step = price * rng.gauss(0, 0.006)
        close = max(price + step, price * 0.5)
        high = max(price, close) * (1 + abs(rng.gauss(0, 0.002)))
        low = min(price, close) * (1 - abs(rng.gauss(0, 0.002)))
        out.append([ts, round(price, 6), round(high, 6), round(low, 6), round(close, 6)])
        price = close
        ts += Q
    return out


def resample(rows: list[list], minutes: int) -> list[list]:
    step = minutes * 60_000
    out: list[list] = []
    for ts, o, h, low, c in rows:
        bucket = ts // step * step
        if out and out[-1][0] == bucket:
            out[-1] = [bucket, out[-1][1], max(out[-1][2], h), min(out[-1][3], low), c]
        else:
            out.append([bucket, o, h, low, c])
    return out


class CandleOnlyExchange:
    """A venue that serves candles as Bitget does through the exchange library,
    and refuses everything else. Without ``since`` it answers the newest
    ``limit`` candles, the one still forming included; with ``since`` and
    ``params["until"]`` the candles between them."""

    def __init__(self, now_ms: int) -> None:
        self.now_ms = now_ms
        self.calls: list[tuple] = []
        self.failing: dict = {}
        self.forming_factor = 1.0

    def __getattr__(self, name: str):
        raise AssertionError(f"the feed asked the exchange for {name!r}")

    def milliseconds(self) -> int:
        return self.now_ms

    def parse_timeframe(self, timeframe: str) -> int:
        return MINUTES[timeframe] * 60

    def rows(self, name: str, timeframe: str) -> list:
        quarters = walk(name, self.now_ms)       # the last one is still forming
        quarters[-1] = [quarters[-1][0], *(v * self.forming_factor for v in quarters[-1][1:5])]
        return quarters if timeframe == "15m" else resample(quarters, MINUTES[timeframe])

    async def fetch_ohlcv(self, symbol, timeframe, since=None, limit=None, params=None):
        name = symbol.split("/")[0] + "USDT"
        assert symbol == perp_symbol(name), symbol
        self.calls.append((name, timeframe, since, limit))
        if name in self.failing:
            raise self.failing[name]
        rows = self.rows(name, timeframe)
        if since is None:
            out = rows[-limit:]
        else:
            until = (params or {}).get("until", self.now_ms)
            out = [r for r in rows if since <= r[0] <= until][:limit]
        return [[*r, 1.0] for r in out]


def getter(exchange):
    async def get():
        return exchange
    return get


def closed(rows: list[list], step: int, now_ms: int) -> list:
    return candles_from_rows([r for r in rows if r[0] + step <= now_ms])


def expected_row(symbol: str, now_ms: int) -> dict:
    quarters = walk(symbol, now_ms)
    q = closed(quarters, Q, now_ms)[-(recipe.WINDOW_QUARTERS + recipe.REPLAY_CHECKS):]
    t = closed(resample(quarters, 240), H4, now_ms)[-recipe.TREND_BARS:]
    return snapshot_row(symbol, quarters=q, trend_candles=t, now_ms=now_ms)[0]


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def no_stats(tmp_path):
    return tmp_path / "missing.json"


def test_the_limits_keep_the_window_the_replay_and_the_trend():
    assert feed.QUARTER_LIMIT == recipe.WINDOW_QUARTERS + recipe.REPLAY_CHECKS + 1 == 417
    assert feed.TREND_LIMIT == recipe.TREND_BARS + 1 == 121


def test_one_reading_names_every_pair_as_the_rows_say(no_stats):
    exchange = CandleOnlyExchange(NOW)
    state = feed.Feed90State()
    snap = run(feed.refresh_feed90(state, getter(exchange), now_ms=NOW, stats_path=no_stats))
    assert tuple(snap) == SNAPSHOT_KEYS
    assert [r["symbol"] for r in snap["rows"]] == list(recipe.SYMBOLS)
    assert snap["counts"] == {"symbols": 18, "read": 18, "unread": 0}
    assert set(snap["charts"]) == set(recipe.SYMBOLS)
    for symbol in ("BTCUSDT", "ZECUSDT"):
        row = next(r for r in snap["rows"] if r["symbol"] == symbol)
        assert row == expected_row(symbol, NOW)
    held = state.series[("BTCUSDT", "15m")]
    assert len(held) == recipe.WINDOW_QUARTERS + recipe.REPLAY_CHECKS
    assert held[-1].ts == NOW // Q * Q - Q
    assert len(state.series[("BTCUSDT", "4h")]) == recipe.TREND_BARS


def test_only_15m_and_4h_candles_are_asked_for(no_stats):
    exchange = CandleOnlyExchange(NOW)
    run(feed.refresh_feed90(feed.Feed90State(), getter(exchange), now_ms=NOW, stats_path=no_stats))
    assert {call[1] for call in exchange.calls} == {"15m", "4h"}
    assert {call[0] for call in exchange.calls} == set(recipe.SYMBOLS)


def test_a_candle_still_forming_is_never_read(no_stats):
    plain = CandleOnlyExchange(NOW)
    moved = CandleOnlyExchange(NOW)
    moved.forming_factor = 3.0
    a = run(feed.refresh_feed90(feed.Feed90State(), getter(plain), now_ms=NOW, stats_path=no_stats))
    b = run(feed.refresh_feed90(feed.Feed90State(), getter(moved), now_ms=NOW, stats_path=no_stats))
    assert a["rows"] == b["rows"] and a["charts"] == b["charts"]


def test_the_next_close_asks_only_for_what_it_lacks_and_reads_the_same(no_stats):
    exchange = CandleOnlyExchange(NOW)
    state = feed.Feed90State()
    run(feed.refresh_feed90(state, getter(exchange), now_ms=NOW, stats_path=no_stats))
    later = NOW + Q
    exchange.now_ms = later
    exchange.calls.clear()
    snap = run(feed.refresh_feed90(state, getter(exchange), now_ms=later, stats_path=no_stats))
    assert all(call[3] <= 3 and call[2] is None for call in exchange.calls if call[1] == "15m")
    fresh = run(feed.refresh_feed90(feed.Feed90State(), getter(CandleOnlyExchange(later)),
                                    now_ms=later, stats_path=no_stats))
    assert snap["rows"] == fresh["rows"] and snap["charts"] == fresh["charts"]


def test_one_pair_that_cannot_be_read_is_named_and_the_rest_are_read(no_stats):
    exchange = CandleOnlyExchange(NOW)
    exchange.failing["ETHUSDT"] = ConnectionError("token=hunter2 at 10.0.0.1")
    snap = run(feed.refresh_feed90(feed.Feed90State(), getter(exchange), now_ms=NOW,
                                   stats_path=no_stats))
    eth = next(r for r in snap["rows"] if r["symbol"] == "ETHUSDT")
    assert eth == {"symbol": "ETHUSDT", "base": "ETH", "state": "unread",
                   "reason": "read_failed", "detail": "ConnectionError"}
    assert snap["counts"]["read"] == 17
    assert "ETHUSDT" not in snap["charts"]
    assert "hunter2" not in json.dumps(snap), "the class is named, never the message"


def test_no_exchange_is_every_pair_unread(no_stats):
    async def broken():
        raise TimeoutError("no client")
    snap = run(feed.refresh_feed90(feed.Feed90State(), broken, now_ms=NOW, stats_path=no_stats))
    assert snap["counts"]["read"] == 0
    assert {r["detail"] for r in snap["rows"]} == {"TimeoutError"}
    assert snap["charts"] == {}


def test_a_second_ask_in_the_same_close_reads_nothing_again(no_stats):
    exchange = CandleOnlyExchange(NOW)
    state = feed.Feed90State()
    first = run(feed.refresh_feed90(state, getter(exchange), now_ms=NOW, stats_path=no_stats))
    exchange.calls.clear()
    again = run(feed.refresh_feed90(state, getter(exchange), now_ms=NOW + 60_000,
                                    stats_path=no_stats))
    assert exchange.calls == []
    assert again is first


def test_the_shadow_record_rides_in_the_snapshot(tmp_path, no_stats):
    exchange = CandleOnlyExchange(NOW)
    pending = run(feed.refresh_feed90(feed.Feed90State(), getter(exchange), now_ms=NOW,
                                      stats_path=no_stats))
    assert pending["record"]["status"] == STATUS_PENDING and pending["record"]["windows"] == []
    path = tmp_path / "stats.json"
    path.write_text(STATS_FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")
    read = run(feed.refresh_feed90(feed.Feed90State(), getter(exchange), now_ms=NOW,
                                   stats_path=path))
    assert read["record"]["status"] == STATUS_READ
    assert len(read["record"]["shown"]) == 2


def test_no_key_in_a_snapshot_is_an_order_a_balance_or_a_price(no_stats):
    snap = run(feed.refresh_feed90(feed.Feed90State(), getter(CandleOnlyExchange(NOW)),
                                   now_ms=NOW, stats_path=no_stats))

    def keys(value):
        if isinstance(value, dict):
            for k, v in value.items():
                yield k
                yield from keys(v)
        elif isinstance(value, list):
            for v in value:
                yield from keys(v)

    # The charts are keyed by pair ("BTCUSDT" holds "usd"); their own keys are walked.
    assert set(snap["charts"]) <= set(recipe.SYMBOLS)
    named = set(keys({k: v for k, v in snap.items() if k != "charts"}))
    named |= {k for chart in snap["charts"].values() for k in keys(chart)}
    found = {k for k in named if any(word in k.lower() for word in ORDER_WORDS)}
    assert not found, found
    assert named >= {"symbol", "side", "signal_state", "bars_r", "status", "windows"}


def test_the_feed_state_is_made_only_when_asked():
    class Holder:
        pass
    holder = Holder()
    assert feed.held_feed90(holder) is None
    state = feed.feed90_state(holder)
    assert feed.held_feed90(holder) is state
    assert feed.feed90_state(holder) is state


def test_a_feed_that_stopped_reading_says_so():
    state = feed.Feed90State()
    assert feed.feed90_fault(state, NOW) is None                  # nothing claimed to read
    state.started_ms = NOW
    assert feed.feed90_fault(state, NOW + 60_000) is None         # still starting
    assert "read no market" in feed.feed90_fault(state, NOW + 6 * 60_000)
    state.read_close_ms = NOW // Q * Q
    assert feed.feed90_fault(state, NOW + 60_000) is None
    assert "more than one 15m close" in feed.feed90_fault(state, NOW + 2 * Q)


def test_the_loop_hands_each_new_reading_on_and_sleeps_until_the_next_close(monkeypatch, no_stats):
    exchange = CandleOnlyExchange(NOW)
    state = feed.Feed90State()
    seen: list[dict] = []
    sleeps: list[float] = []

    async def on_reading(snapshot):
        seen.append(snapshot)

    async def sleep(seconds):
        sleeps.append(seconds)
        raise asyncio.CancelledError

    monkeypatch.setattr(feed, "wall_clock_ms", lambda: NOW)
    with pytest.raises(asyncio.CancelledError):
        run(feed.run_feed90(state, getter(exchange), on_reading=on_reading, sleep=sleep,
                            stats_path=no_stats))
    assert len(seen) == 1 and seen[0]["counts"]["read"] == 18
    next_read = (NOW // Q * Q + Q) + 20_000
    assert sleeps == [pytest.approx((next_read - NOW) / 1000)]
    assert state.started_ms == NOW


def test_a_reader_that_fails_does_not_stop_the_loop(monkeypatch, no_stats):
    exchange = CandleOnlyExchange(NOW)
    calls = {"n": 0}

    async def on_reading(snapshot):
        raise RuntimeError("website down")

    async def sleep(seconds):
        calls["n"] += 1
        if calls["n"] > 1:
            raise asyncio.CancelledError

    monkeypatch.setattr(feed, "wall_clock_ms", lambda: NOW)
    with pytest.raises(asyncio.CancelledError):
        run(feed.run_feed90(feed.Feed90State(), getter(exchange), on_reading=on_reading,
                            sleep=sleep, stats_path=no_stats))
    assert calls["n"] == 2
