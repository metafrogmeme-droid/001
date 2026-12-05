"""The v2.1 feed: public candles in, one snapshot per closed 15m candle out.

The exchange here is a stand-in that answers the candle read and refuses
every other attribute, so a feed that asked for a balance, a position or an
order would fail the test that drove it. Nothing in this file touches the
network.

What is driven:

* one reading gives the live strategy's answer for all 26 symbols (the seeded
  market's golden rows, recorded from the live code);
* a candle that is still forming is never read;
* the next reading asks only for the candles it does not hold, and gives the
  same answer as a feed that read everything again;
* one symbol that cannot be read is named, with the class of what went wrong,
  and the others are still read;
* flips are announced once they are on record, and an unreadable record keeps
  the board and says so;
* the loop reads after every 15m close and re-reads what stayed unread.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from bot.core.v21 import feed, recipe
from bot.core.v21.bars import candles_from_rows
from bot.core.v21.snapshot import SNAPSHOT_KEYS, decimal_text, read_row
from bot.utils.market_symbols import perp_symbol
from tests import v21_reference as ref
from tests.test_v21_parity import SYNTHETIC, D, golden_ticks, synthetic_path
from tests.test_v21_signal_rules import DRIFT, T_CRASH, T_UP, UPTREND

M15 = recipe.CHECK_MS
HOUR = recipe.HOUR_MS
MINUTES = {"15m": 15, "1h": 60, "4h": 240}

#: Fragments that would make a key an order, a balance or a dollar figure.
ORDER_WORDS = (
    "size", "qty", "quantity", "margin", "notional", "leverage", "order", "client",
    "oid", "reduce", "post_only", "balance", "equity", "pnl", "usd", "amount",
    "trigger", "contracts", "fee",
)


class CandleOnlyExchange:
    """A venue that serves candles the way Bitget does through the exchange
    library, and refuses everything else.

    ``fetch_ohlcv`` without ``since`` answers the newest ``limit`` candles, the
    one still forming included; with ``since`` and ``params["until"]`` it
    answers the candles between them, oldest first. Those are the two shapes
    ``fetch_closed_ohlcv`` asks in.
    """

    def __init__(self, paths: dict, now_ms: int) -> None:
        self.paths = paths                # recipe symbol -> 15m rows
        self.now_ms = now_ms
        self.calls: list[tuple] = []      # (symbol, timeframe, since, limit)
        self.failing: dict = {}           # symbol -> exception to raise
        self.lagging: set = set()         # the newest closed 15m candle is not printed yet
        self.slow: set = set()            # symbols whose read never comes back
        self.forming_factor = 1.0         # what the forming candle's prices are multiplied by
        self.short_tails = False          # a small request comes back with two rows

    def __getattr__(self, name: str):
        raise AssertionError(f"the feed asked the exchange for {name!r}")

    def milliseconds(self) -> int:
        return self.now_ms

    def parse_timeframe(self, timeframe: str) -> int:
        return MINUTES[timeframe] * 60

    def rows(self, name: str, timeframe: str) -> list:
        bucket = self.now_ms // M15 * M15
        rows15 = [list(r) for r in self.paths[name] if r[0] <= self.now_ms]
        if rows15[-1][0] < bucket:
            assert rows15[-1][0] == bucket - M15, "the path must reach the reading"
            last = rows15[-1][4]
            rows15.append([bucket, last, last, last, last])
        rows15[-1][1:5] = [v * self.forming_factor for v in rows15[-1][1:5]]
        if name in self.lagging:
            rows15 = rows15[:-2]
        return ref.resample(rows15, MINUTES[timeframe])

    async def fetch_ohlcv(self, symbol, timeframe, since=None, limit=None, params=None):
        name = symbol.split("/")[0] + "USDT"
        assert symbol == perp_symbol(name), symbol
        self.calls.append((name, timeframe, since, limit))
        if name in self.failing:
            raise self.failing[name]
        if name in self.slow:
            await asyncio.sleep(3600)
        rows = self.rows(name, timeframe)
        if since is None:
            out = rows[-limit:]
            if self.short_tails and limit < 50:
                out = out[-2:]
        else:
            until = (params or {}).get("until", self.now_ms)
            out = [r for r in rows if since <= r[0] <= until][:limit]
        return [[*r, 1.0] for r in out]


def getter(exchange):
    async def get():
        return exchange
    return get


def seeded_paths(symbols=None) -> dict:
    return {s: synthetic_path(s) for s in (symbols or recipe.universe())}


def golden_time(index: int = 2) -> int:
    """One of the times the seeded market's golden rows were recorded at."""
    times = sorted({now for _symbol, now, _row in golden_ticks(SYNTHETIC)})
    return times[index]


def just_past_an_hour() -> int:
    """Fifteen seconds after an hour of the seeded market that is one hour
    into a 4h bar, so the hour after it is not a 4h boundary either."""
    hour = golden_time(0) // HOUR * HOUR
    while hour // HOUR % 4 != 1:
        hour -= HOUR
    return hour + 15_000


def closed_view(name: str, paths: dict, now: int) -> dict:
    """The candles the live engine reads at ``now``, written from the request:
    the newest ``limit`` of each interval, minus the one still forming."""
    exchange = CandleOnlyExchange(paths, now)
    rule = recipe.rule_for(name)
    out = {}
    for key, timeframe, limit in (("15m", "15m", recipe.QUARTER_LIMIT),
                                  ("1H", "1h", rule.history_limit),
                                  ("4H", "4h", recipe.TREND_CANDLE_LIMIT)):
        rows = exchange.rows(name, timeframe)[-limit:]
        closed = [r for r in rows if r[0] + MINUTES[timeframe] * 60_000 <= now]
        out[key] = candles_from_rows(closed)
    return out


def expected_row(name: str, paths: dict, now: int) -> dict:
    c = closed_view(name, paths, now)
    return read_row(name, history=c["1H"], quarter=c["15m"], trend_candles=c["4H"], now_ms=now)


def without_acted_side(row: dict) -> dict:
    return {k: v for k, v in row.items() if k != "acted_side"}


@pytest.fixture
def small_universe(monkeypatch):
    """Two crypto pairs and one non-crypto: the rules are per symbol, and 26
    symbols on every reading of every test is minutes of the same arithmetic."""
    monkeypatch.setattr(recipe, "CRYPTO_SYMBOLS", ("BTCUSDT", "ETHUSDT"))
    monkeypatch.setattr(recipe, "NON_CRYPTO_SYMBOLS", ("XAUUSDT",))
    return ("BTCUSDT", "ETHUSDT", "XAUUSDT")


@pytest.fixture
def record(tmp_path):
    return tmp_path / "flips.json"


async def read_at(state, exchange, now, record):
    exchange.now_ms = now
    return await feed.refresh_feed(state, getter(exchange), now_ms=now, record_path=record)


# --- one reading --------------------------------------------------------------


async def test_one_reading_gives_the_live_answer_for_every_symbol(record):
    """End to end: a venue stand-in, the feed, and the rows the live code
    returned on the same seeded market at the same time."""
    now = golden_time()
    exchange = CandleOnlyExchange(seeded_paths(), now)
    state = feed.FeedState()
    snapshot = await read_at(state, exchange, now, record)

    assert tuple(snapshot) == SNAPSHOT_KEYS
    assert snapshot["now_ms"] == now
    assert snapshot["counts"] == {"symbols": 26, "read": 26, "unread": 0}
    rows = {r["symbol"]: r for r in snapshot["rows"]}
    wanted = {s: row for s, t, row in golden_ticks(SYNTHETIC) if t == now}
    assert set(wanted) == set(recipe.universe())
    for symbol, want in wanted.items():
        row = rows[symbol]
        assert row["state"] == "read", symbol
        assert (row["side"], row["prev_side"], row["trend"]) == (
            want["side"], want["prev_side"], want["trend"]), symbol
        assert row["bar_ts"] == want["bar_ts"], symbol
        assert D(row["close"]) == D(want["close"]), symbol
        assert row["atr"] == decimal_text(D(want["atr"])), symbol
        assert row["ut_trail"] == decimal_text(D(want["stop"])), symbol
        assert D(row["trend_multiplier"]) == D(want["trend_mult"]), symbol
    assert {r["side"] for r in rows.values()} == {"long", "short"}, "the market shows both"
    assert state.snapshot is snapshot


async def test_the_feed_asks_for_the_three_series_the_live_engine_asks_for(
        small_universe, record):
    now = golden_time()
    exchange = CandleOnlyExchange(seeded_paths(small_universe), now)
    await read_at(feed.FeedState(), exchange, now, record)
    asked = {(name, timeframe) for name, timeframe, _since, _limit in exchange.calls}
    assert asked == {(s, tf) for s in small_universe for tf in ("15m", "1h", "4h")}
    # The quarter-hour series is one request for the newest 100, as live asks.
    assert [c for c in exchange.calls if c[:2] == ("BTCUSDT", "15m")] == [
        ("BTCUSDT", "15m", None, recipe.QUARTER_LIMIT)]
    # The longer series are paged, each page a window with a start.
    paged = [c for c in exchange.calls if c[:2] == ("BTCUSDT", "1h")]
    assert len(paged) > 1 and all(since is not None for _n, _tf, since, _limit in paged)


def closed_times_of_the_newest(exchange, symbol, timeframe, limit, now) -> list:
    """Open times of the closed candles among the venue's newest ``limit``."""
    rows = exchange.rows(symbol, timeframe)[-limit:]
    return [r[0] for r in rows if r[0] + MINUTES[timeframe] * 60_000 <= now]


async def test_the_series_held_are_the_closed_candles_of_the_newest_limit(
        small_universe, record):
    now = golden_time()
    exchange = CandleOnlyExchange(seeded_paths(small_universe), now)
    state = feed.FeedState()
    await read_at(state, exchange, now, record)
    for symbol in small_universe:
        rule = recipe.rule_for(symbol)
        for timeframe, limit in (("15m", 100), ("1h", rule.history_limit), ("4h", 300)):
            held = [c.ts for c in state.series[(symbol, timeframe)]]
            assert held == closed_times_of_the_newest(exchange, symbol, timeframe, limit, now), (
                symbol, timeframe)
            assert held[-1] + MINUTES[timeframe] * 60_000 <= now
            # The newest of the `limit` is still forming, so `limit - 1` are
            # kept. The seeded market is shorter than 300 4h candles: there the
            # feed holds every closed one the venue has.
            on_the_venue = len(exchange.rows(symbol, timeframe)) - 1
            assert len(held) == min(limit - 1, on_the_venue), (symbol, timeframe)
    assert len(state.series[("BTCUSDT", "15m")]) == 99
    assert len(state.series[("BTCUSDT", "1h")]) == 999
    assert len(state.series[("XAUUSDT", "1h")]) == 499


async def test_a_candle_that_is_still_forming_is_never_read(small_universe, record, tmp_path):
    """The forming candle's prices are tripled. A feed that read it, on any of
    the three series, would give a different row."""
    now = golden_time()
    clean = CandleOnlyExchange(seeded_paths(small_universe), now)
    poisoned = CandleOnlyExchange(seeded_paths(small_universe), now)
    poisoned.forming_factor = 3.0
    assert poisoned.rows("BTCUSDT", "15m")[-1] != clean.rows("BTCUSDT", "15m")[-1]
    assert poisoned.rows("BTCUSDT", "4h")[-1] != clean.rows("BTCUSDT", "4h")[-1]

    a = await read_at(feed.FeedState(), clean, now, record)
    b = await read_at(feed.FeedState(), poisoned, now, tmp_path / "other.json")
    assert a["rows"] == b["rows"]
    assert a["counts"]["read"] == 3


async def test_the_feed_touches_nothing_on_the_exchange_but_the_candle_read(
        small_universe, record):
    """The stand-in raises on any attribute it does not define. This is the
    half of "places nothing" that a source scan cannot reach: what the code
    does with the object it was handed."""
    now = golden_time()
    exchange = CandleOnlyExchange(seeded_paths(small_universe), now)
    with pytest.raises(AssertionError, match="create_order"):
        exchange.create_order("BTC/USDT:USDT", "market", "buy", 1)
    with pytest.raises(AssertionError, match="fetch_balance"):
        exchange.fetch_balance()
    snapshot = await read_at(feed.FeedState(), exchange, now, record)
    assert snapshot["counts"] == {"symbols": 3, "read": 3, "unread": 0}
    assert exchange.calls, "and it did read through it"


def all_keys(node) -> list:
    if isinstance(node, dict):
        return [*node, *(k for v in node.values() for k in all_keys(v))]
    if isinstance(node, list):
        return [k for v in node for k in all_keys(v)]
    return []


async def test_nothing_the_feed_holds_is_an_order_field(small_universe, record):
    now = T_CRASH + 15_000
    state = feed.FeedState()
    exchange = CandleOnlyExchange(shaped_paths(small_universe), T_UP + 15_000)
    await read_at(state, exchange, T_UP + 15_000, record)
    snapshot = await read_at(state, exchange, now, record)
    assert state.flips, "the walk reaches a flip"
    for key in [*all_keys(snapshot), *all_keys(state.flips)]:
        assert not any(word in key.lower() for word in ORDER_WORDS), key
    json.dumps(snapshot), json.dumps(state.flips)   # plain data, both


# --- the next reading: only what is not held ----------------------------------


async def test_the_next_reading_asks_only_for_the_candles_it_does_not_hold(
        small_universe, record):
    now = just_past_an_hour()
    exchange = CandleOnlyExchange(seeded_paths(small_universe), now)
    state = feed.FeedState()
    await read_at(state, exchange, now, record)

    # 15 minutes on: one new 15m candle, nothing new on the hour or the 4h.
    # One small request: the missing candle, the one still forming, and the
    # newest one already held so the answer overlaps.
    exchange.calls.clear()
    await read_at(state, exchange, now + M15, record)
    assert sorted(exchange.calls) == sorted((s, "15m", None, 3) for s in small_universe)

    # On the next hour: three more 15m candles, and one new 1h candle.
    exchange.calls.clear()
    await read_at(state, exchange, now + 4 * M15, record)
    assert sorted(exchange.calls) == sorted(
        [(s, "15m", None, 5) for s in small_universe]
        + [(s, "1h", None, 3) for s in small_universe])

    # Nothing was read twice: a reading with nothing new asks nothing.
    exchange.calls.clear()
    state.rows.clear()
    await read_at(state, exchange, now + 4 * M15 + 1_000, record)
    assert exchange.calls == []


async def test_a_feed_that_kept_its_candles_answers_like_one_that_read_them_all_again(
        small_universe, tmp_path):
    """Eight consecutive 15m closes: two before a 4h close, the 4h close
    itself (an hour boundary too), and on past the next hour. The feed that
    merges new candles into what it holds must give the row a cold feed
    gives, and the row the independent view gives."""
    start = just_past_an_hour() + 3 * HOUR - 2 * M15
    paths = seeded_paths(small_universe)
    warm, warm_exchange = feed.FeedState(), CandleOnlyExchange(paths, start)
    crossed = set()
    for step in range(8):
        now = start + step * M15
        kept = await read_at(warm, warm_exchange, now, tmp_path / "warm.json")
        cold = await read_at(feed.FeedState(), CandleOnlyExchange(paths, now), now,
                             tmp_path / f"cold{step}.json")
        assert [without_acted_side(r) for r in kept["rows"]] == [
            without_acted_side(r) for r in cold["rows"]], step
        for row in kept["rows"]:
            assert without_acted_side(row) == without_acted_side(
                expected_row(row["symbol"], paths, now)), (step, row["symbol"])
        crossed.add((now // HOUR, now // recipe.FOUR_HOUR_MS))
    assert len({h for h, _ in crossed}) == 3 and len({f for _, f in crossed}) == 2, (
        "the fixture: the readings cross two hour boundaries, one of them a 4h close")
    assert kept["counts"]["read"] == 3


async def test_a_pause_longer_than_one_page_is_read_from_scratch(small_universe, tmp_path):
    """Three days later the missing 15m candles are more than one request
    holds. The feed starts over instead of leaving a hole in the series."""
    start = golden_time(0) - 3 * 24 * HOUR
    now = golden_time(0)
    paths = seeded_paths(small_universe)
    state, exchange = feed.FeedState(), CandleOnlyExchange(paths, start)
    await read_at(state, exchange, start, tmp_path / "a.json")
    exchange.calls.clear()
    later = await read_at(state, exchange, now, tmp_path / "a.json")
    assert ("BTCUSDT", "15m", None, recipe.QUARTER_LIMIT) in exchange.calls
    for row in later["rows"]:
        assert without_acted_side(row) == without_acted_side(
            expected_row(row["symbol"], paths, now)), row["symbol"]
    for (symbol, timeframe), held in state.series.items():
        times = [c.ts for c in held]
        step = MINUTES[timeframe] * 60_000
        assert times == list(range(times[0], times[-1] + step, step)), (symbol, timeframe)


async def test_a_short_answer_that_does_not_reach_what_is_held_is_read_from_scratch(
        small_universe, tmp_path):
    """The venue answers a small request with fewer candles than were missing.
    Merged as it came, the series would have a hole that reads as if those
    candles never happened."""
    start = golden_time(0)
    now = start + 5 * M15
    paths = seeded_paths(small_universe)
    state, exchange = feed.FeedState(), CandleOnlyExchange(paths, start)
    await read_at(state, exchange, start, tmp_path / "a.json")
    exchange.short_tails = True
    exchange.calls.clear()
    later = await read_at(state, exchange, now, tmp_path / "a.json")
    asked_15m = [c[3] for c in exchange.calls if c[:2] == ("BTCUSDT", "15m")]
    assert asked_15m == [7, recipe.QUARTER_LIMIT], "the small request, then the whole series"
    held = [c.ts for c in state.series[("BTCUSDT", "15m")]]
    assert held == list(range(held[0], held[-1] + M15, M15))
    for row in later["rows"]:
        assert without_acted_side(row) == without_acted_side(
            expected_row(row["symbol"], paths, now)), row["symbol"]


# --- what could not be read ---------------------------------------------------


async def test_one_symbol_that_cannot_be_read_is_named_and_the_rest_are_read(
        small_universe, record):
    now = golden_time()
    exchange = CandleOnlyExchange(seeded_paths(small_universe), now)
    exchange.failing["ETHUSDT"] = RuntimeError("GET https://venue.example/?token=hunter2")
    snapshot = await read_at(feed.FeedState(), exchange, now, record)
    rows = {r["symbol"]: r for r in snapshot["rows"]}
    assert rows["ETHUSDT"] == {
        "symbol": "ETHUSDT", "base": "ETH", "tier": "crypto", "state": "unread",
        "reason": "read_failed", "detail": "RuntimeError"}
    assert rows["BTCUSDT"]["state"] == rows["XAUUSDT"]["state"] == "read"
    assert snapshot["counts"] == {"symbols": 3, "read": 2, "unread": 1}
    assert "hunter2" not in json.dumps(snapshot), "the class is named, never the message"


async def test_candles_that_are_not_candles_fail_that_symbol_alone(small_universe, record):
    now = golden_time()
    paths = seeded_paths(small_universe)
    paths["ETHUSDT"] = [list(r) for r in paths["ETHUSDT"]]
    hole = next(i for i, r in enumerate(paths["ETHUSDT"]) if r[0] == now // M15 * M15 - 3 * M15)
    paths["ETHUSDT"][hole][4] = float("nan")
    snapshot = await read_at(feed.FeedState(), CandleOnlyExchange(paths, now), now, record)
    rows = {r["symbol"]: r for r in snapshot["rows"]}
    assert (rows["ETHUSDT"]["state"], rows["ETHUSDT"]["reason"], rows["ETHUSDT"]["detail"]) == (
        "unread", "read_failed", "ValueError")
    assert rows["BTCUSDT"]["state"] == "read"


async def test_an_exchange_that_cannot_be_built_leaves_every_symbol_unread(
        small_universe, record):
    async def no_exchange():
        raise ConnectionError("dns")

    state = feed.FeedState()
    snapshot = await feed.refresh_feed(state, no_exchange, now_ms=golden_time(),
                                       record_path=record)
    assert snapshot["counts"] == {"symbols": 3, "read": 0, "unread": 3}
    assert {(r["reason"], r["detail"]) for r in snapshot["rows"]} == {
        ("read_failed", "ConnectionError")}
    assert not any("side" in r for r in snapshot["rows"]), "unread shows no side"
    assert state.flips == []


async def test_a_symbol_that_never_answers_times_out_alone(small_universe, record, monkeypatch):
    # Long enough that a healthy symbol's whole read fits many times over.
    monkeypatch.setattr(feed, "SYMBOL_TIMEOUT_S", 2.0)
    now = golden_time()
    exchange = CandleOnlyExchange(seeded_paths(small_universe), now)
    exchange.slow.add("XAUUSDT")
    snapshot = await read_at(feed.FeedState(), exchange, now, record)
    rows = {r["symbol"]: r for r in snapshot["rows"]}
    assert (rows["XAUUSDT"]["reason"], rows["XAUUSDT"]["detail"]) == (
        "read_failed", "TimeoutError")
    assert rows["BTCUSDT"]["state"] == rows["ETHUSDT"]["state"] == "read"


async def test_a_symbol_whose_newest_candle_is_not_printed_yet_is_stale_then_read_again(
        small_universe, record):
    """Twenty seconds after a close the venue may not have printed the candle.
    That symbol is stale, not wrong. A second pass inside the same close reads
    it, and asks nothing about the symbols that were already read."""
    now = golden_time()
    exchange = CandleOnlyExchange(seeded_paths(small_universe), now)
    exchange.lagging.add("BTCUSDT")
    state = feed.FeedState()
    first = await read_at(state, exchange, now, record)
    rows = {r["symbol"]: r for r in first["rows"]}
    assert (rows["BTCUSDT"]["state"], rows["BTCUSDT"]["reason"]) == ("unread", "stale_data")
    assert first["counts"]["read"] == 2 and state.reads == 1

    exchange.lagging.clear()
    exchange.calls.clear()
    second = await read_at(state, exchange, now + 40_000, record)
    assert second is not first
    assert second["counts"] == {"symbols": 3, "read": 3, "unread": 0}
    assert {c[0] for c in exchange.calls} == {"BTCUSDT"}, "only the unread symbol is asked"
    assert second["as_of_ms"] == first["as_of_ms"], "the same 15m close"
    assert state.reads == 2
    got = {r["symbol"]: r for r in second["rows"]}
    assert without_acted_side(got["BTCUSDT"]) == without_acted_side(
        expected_row("BTCUSDT", seeded_paths(small_universe), now + 40_000))


async def test_a_complete_reading_is_not_made_twice_for_the_same_close(small_universe, record):
    now = golden_time()
    exchange = CandleOnlyExchange(seeded_paths(small_universe), now)
    state = feed.FeedState()
    first = await read_at(state, exchange, now, record)
    exchange.calls.clear()
    again = await read_at(state, exchange, now + 60_000, record)
    assert again is first and exchange.calls == [] and state.reads == 1
    # The next close is a new reading.
    later = await read_at(state, exchange, now + M15, record)
    assert later is not first and later["as_of_ms"] == first["as_of_ms"] + M15
    assert state.reads == 1, "counted per close"


async def test_two_readers_at_once_share_one_reading(small_universe, record):
    now = golden_time()
    exchange = CandleOnlyExchange(seeded_paths(small_universe), now)
    state = feed.FeedState()
    a, b = await asyncio.gather(
        feed.refresh_feed(state, getter(exchange), now_ms=now, record_path=record),
        feed.refresh_feed(state, getter(exchange), now_ms=now, record_path=record))
    assert a is b
    assert len([c for c in exchange.calls if c[:2] == ("BTCUSDT", "15m")]) == 1


# --- flips through the feed ---------------------------------------------------


#: 600 hours of the same gentle climb before the shaped market begins. The
#: paged read starts 1000 hours back and stops at an empty page, so a market
#: with no candles in that first page reads as having no history at all.
LEAD_IN = 2400


def shaped_paths(symbols) -> dict:
    """BTC crashes at ``T_CRASH`` and drifts lower; everything else keeps
    climbing. The times are the shaped market's own: the lead-in is placed
    before its start."""
    lead = ref.uptrend(LEAD_IN, start=round(UPTREND[0] - 0.15 - LEAD_IN * 0.025, 2))
    calm = [*UPTREND, *ref.uptrend(len(DRIFT) - len(UPTREND), start=UPTREND[-1])]
    start = ref.START_MS - LEAD_IN * M15
    return {s: ref.path_rows([*lead, *(DRIFT if s == "BTCUSDT" else calm)], start)
            for s in symbols}


def test_the_shaped_market_reads_long_then_btc_alone_flips_short():
    """The fixture can produce the state the flip tests name."""
    paths = shaped_paths(("BTCUSDT", "ETHUSDT", "XAUUSDT"))
    assert paths["BTCUSDT"][LEAD_IN][0] == ref.START_MS
    before = {s: expected_row(s, paths, T_UP + 15_000) for s in paths}
    after = {s: expected_row(s, paths, T_CRASH + 15_000) for s in paths}
    assert {s: r["side"] for s, r in before.items()} == {
        "BTCUSDT": "long", "ETHUSDT": "long", "XAUUSDT": "long"}
    assert {s: r["side"] for s, r in after.items()} == {
        "BTCUSDT": "short", "ETHUSDT": "long", "XAUUSDT": "long"}


async def test_the_first_reading_announces_nothing_and_a_change_is_one_flip(
        small_universe, record):
    state = feed.FeedState()
    exchange = CandleOnlyExchange(shaped_paths(small_universe), T_UP + 15_000)
    first = await read_at(state, exchange, T_UP + 15_000, record)
    assert [r["side"] for r in first["rows"]] == ["long", "long", "long"]
    assert [r["acted_side"] for r in first["rows"]] == ["long", "long", "long"]
    assert state.flips == [] and state.flip_error is None

    second = await read_at(state, exchange, T_CRASH + 15_000, record)
    btc = next(r for r in second["rows"] if r["symbol"] == "BTCUSDT")
    assert (btc["side"], btc["acted_side"]) == ("short", "short")
    assert len(state.flips) == 1
    flip = state.flips[0]
    assert (flip["symbol"], flip["tier"], flip["from_side"], flip["side"]) == (
        "BTCUSDT", "crypto", "long", "short")
    assert flip["as_of_ms"] == T_CRASH == second["as_of_ms"]
    assert flip["row"] == btc, "the flip carries the row it was read from"
    assert flip["row"] is not btc, "as its own copy"

    # Fifteen minutes on BTC is still short: nothing new to announce.
    await read_at(state, exchange, T_CRASH + M15 + 15_000, record)
    assert len(state.flips) == 1


async def test_flips_are_handed_over_once(small_universe, record):
    state = feed.FeedState()
    exchange = CandleOnlyExchange(shaped_paths(small_universe), T_UP + 15_000)
    await read_at(state, exchange, T_UP + 15_000, record)
    await read_at(state, exchange, T_CRASH + 15_000, record)
    taken = feed.take_flips(state)
    assert [f["symbol"] for f in taken] == ["BTCUSDT"]
    assert feed.take_flips(state) == [] and state.flips == []


async def test_a_flip_survives_a_restart_of_the_feed(small_universe, record):
    """The record is the file. A new process that reads the crash first still
    knows BTC was long, and says it flipped."""
    exchange = CandleOnlyExchange(shaped_paths(small_universe), T_UP + 15_000)
    await read_at(feed.FeedState(), exchange, T_UP + 15_000, record)
    fresh = feed.FeedState()
    await read_at(fresh, exchange, T_CRASH + 15_000, record)
    assert [(f["symbol"], f["from_side"], f["side"]) for f in fresh.flips] == [
        ("BTCUSDT", "long", "short")]


async def test_an_unreadable_flip_record_keeps_the_board_and_says_so(small_universe, record):
    """The rows are still read and still published. What cannot be told is
    which changed, so nothing is announced, the acted side stays unknown, and
    the fault is on the state for the alert check to raise."""
    record.write_text("{not json", encoding="utf-8")
    state = feed.FeedState()
    exchange = CandleOnlyExchange(shaped_paths(small_universe), T_CRASH + 15_000)
    snapshot = await read_at(state, exchange, T_CRASH + 15_000, record)
    assert snapshot["counts"]["read"] == 3
    assert [r["acted_side"] for r in snapshot["rows"]] == [None, None, None]
    assert state.flips == []
    assert state.flip_error == "StoreUnreadable"
    assert record.read_text(encoding="utf-8") == "{not json"

    # Once the record reads again the fault clears.
    record.unlink()
    later = await read_at(state, exchange, T_CRASH + M15 + 15_000, record)
    assert state.flip_error is None
    assert [r["acted_side"] for r in later["rows"]] == ["short", "long", "long"]


async def test_flips_nobody_collects_do_not_pile_up(small_universe, record, monkeypatch):
    monkeypatch.setattr(feed, "MAX_PENDING_FLIPS", 2)
    state = feed.FeedState()
    state.flips.extend({"symbol": f"OLD{i}"} for i in range(2))
    exchange = CandleOnlyExchange(shaped_paths(small_universe), T_UP + 15_000)
    await read_at(state, exchange, T_UP + 15_000, record)
    await read_at(state, exchange, T_CRASH + 15_000, record)
    assert [f["symbol"] for f in state.flips] == ["OLD1", "BTCUSDT"], "the newest are kept"


# --- when the feed reads --------------------------------------------------------


def test_after_a_complete_reading_the_next_one_follows_the_next_close():
    close = 1_700_000_100_000 // M15 * M15
    now = close + 21_000
    assert feed.next_read_at_ms(now, close, reads=1, unread=0) == close + M15 + feed.READ_DELAY_MS
    assert feed.READ_DELAY_MS == 20_000


def test_unread_symbols_are_read_again_inside_the_same_close_a_few_times():
    close = 1_700_000_100_000 // M15 * M15
    now = close + 21_000
    delays = feed.RETRY_DELAYS_MS
    assert len(delays) == 3 and list(delays) == sorted(delays)
    for reads, delay in enumerate(delays, start=1):
        assert feed.next_read_at_ms(now, close, reads=reads, unread=2) == now + delay
    # After the last retry the feed waits for the next close.
    assert feed.next_read_at_ms(now, close, reads=len(delays) + 1, unread=2) == (
        close + M15 + feed.READ_DELAY_MS)


def test_a_retry_never_lands_after_the_read_of_the_next_close():
    close = 1_700_000_100_000 // M15 * M15
    late = close + M15 - 5_000
    assert feed.next_read_at_ms(late, close, reads=1, unread=1) == close + M15 + feed.READ_DELAY_MS


async def test_the_loop_reads_now_and_again_after_every_close(
        small_universe, record, monkeypatch):
    start = golden_time(0)
    clock = SimpleNamespace(now=start)
    exchange = CandleOnlyExchange(seeded_paths(small_universe), start)

    def tick() -> int:
        exchange.now_ms = clock.now
        return clock.now

    monkeypatch.setattr(feed, "wall_clock_ms", tick)
    naps: list = []

    async def nap(seconds: float) -> None:
        naps.append(seconds)
        if len(naps) == 3:
            raise asyncio.CancelledError
        clock.now += int(seconds * 1000)

    readings: list = []

    async def on_reading(snapshot: dict) -> None:
        readings.append(snapshot["as_of_ms"])
        if len(readings) == 2:
            raise RuntimeError("the website is down")

    state = feed.FeedState()
    with pytest.raises(asyncio.CancelledError):
        await feed.run_feed(state, getter(exchange), on_reading=on_reading,
                            record_path=record, sleep=nap)
    first_close = start // M15 * M15
    assert readings == [first_close, first_close + M15, first_close + 2 * M15], (
        "one reading per close, and a callback that raised did not stop the loop")
    # Each nap ends 20 seconds after the next close.
    assert naps[0] == pytest.approx((first_close + M15 + 20_000 - start) / 1000)
    assert naps[1] == pytest.approx(M15 / 1000)


async def test_the_loop_reads_unread_symbols_again_before_the_next_close(
        small_universe, record, monkeypatch):
    start = golden_time(0)
    clock = SimpleNamespace(now=start)
    exchange = CandleOnlyExchange(seeded_paths(small_universe), start)
    exchange.lagging.add("ETHUSDT")

    def tick() -> int:
        exchange.now_ms = clock.now
        return clock.now

    monkeypatch.setattr(feed, "wall_clock_ms", tick)
    naps: list = []

    async def nap(seconds: float) -> None:
        naps.append(seconds)
        if len(naps) == 2:
            raise asyncio.CancelledError
        exchange.lagging.clear()
        clock.now += int(seconds * 1000)

    counts: list = []

    async def on_reading(snapshot: dict) -> None:
        counts.append((snapshot["as_of_ms"], snapshot["counts"]["unread"]))

    with pytest.raises(asyncio.CancelledError):
        await feed.run_feed(feed.FeedState(), getter(exchange), on_reading=on_reading,
                            record_path=record, sleep=nap)
    close = start // M15 * M15
    assert counts == [(close, 1), (close, 0)], "the same close, read again, now complete"
    assert naps[0] == pytest.approx(feed.RETRY_DELAYS_MS[0] / 1000)


async def test_a_pass_that_raises_does_not_end_the_loop(small_universe, record, monkeypatch):
    start = golden_time(0)
    monkeypatch.setattr(feed, "wall_clock_ms", lambda: start)
    calls: list = []

    async def broken_refresh(*_args, **_kwargs):
        calls.append(1)
        raise RuntimeError("boom")

    monkeypatch.setattr(feed, "refresh_feed", broken_refresh)
    naps: list = []

    async def nap(seconds: float) -> None:
        naps.append(seconds)
        if len(naps) == 2:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await feed.run_feed(feed.FeedState(), getter(None), record_path=record, sleep=nap)
    assert len(calls) == 2
    assert naps[0] == pytest.approx(feed.RETRY_DELAYS_MS[0] / 1000)


# --- where the state lives ------------------------------------------------------


def test_one_holder_has_one_feed_state():
    holder = SimpleNamespace()
    state = feed.feed_state(holder)
    assert isinstance(state, feed.FeedState)
    assert feed.feed_state(holder) is state
    assert feed.feed_state(SimpleNamespace()) is not state


def test_a_holder_that_answers_anything_still_gets_a_real_state():
    """A mock answers every attribute with another mock. That is not a feed
    state, and reading it as one would hand a card a mock for a snapshot."""
    holder = MagicMock()
    state = feed.feed_state(holder)
    assert isinstance(state, feed.FeedState)
    assert state.snapshot is None and state.flips == []
    assert feed.feed_state(holder) is state


def test_a_new_state_holds_no_reading():
    state = feed.FeedState()
    assert state.snapshot is None and state.close_ms is None
    assert state.rows == {} and state.series == {} and state.flips == []
    assert state.flip_error is None and state.reads == 0
    assert feed.take_flips(state) == []


def test_a_reader_makes_no_state_and_reads_the_one_that_is_there():
    """The alert check and the cards ask what an engine already holds. Asking
    must not leave a state behind that the next reader takes for a feed."""
    holder = SimpleNamespace()
    assert feed.held_feed(holder) is None and feed.held_snapshot(holder) is None
    assert not hasattr(holder, "_v21_feed"), "reading made a state"
    assert feed.held_feed(MagicMock()) is None, "a mock is not a feed state"
    assert feed.held_snapshot(MagicMock()) is None
    assert feed.held_feed(None) is None

    state = feed.feed_state(holder)
    assert feed.held_feed(holder) is state
    assert feed.held_snapshot(holder) is None, "a feed that has not read holds no snapshot"
    state.snapshot = {"v": 1}
    assert feed.held_snapshot(holder) is state.snapshot


def test_whether_a_feed_was_started_is_asked_without_starting_one():
    """ "No reading yet" and "nothing here reads" are told apart by this."""
    holder = SimpleNamespace()
    assert feed.feed_started(holder) is False
    assert not hasattr(holder, "_v21_feed"), "asking made a state"
    assert feed.feed_started(None) is False and feed.feed_started(MagicMock()) is False

    state = feed.feed_state(holder)
    assert feed.feed_started(holder) is False, "a state no loop runs on was not started"
    state.started_ms = 1_700_000_000_000
    assert feed.feed_started(holder) is True


# --- a feed that stopped reading says so ----------------------------------------


def test_a_state_no_loop_runs_on_has_no_fault():
    """Nothing claimed to be reading, however long ago that was."""
    assert feed.feed_fault(feed.FeedState(), 10**13) is None


def test_a_started_feed_is_given_time_for_its_first_reading_and_no_longer():
    assert feed.FIRST_READING_GRACE_MS == 300_000, "five minutes"
    start = 1_700_000_000_000
    state = feed.FeedState(started_ms=start)
    assert feed.feed_fault(state, start + feed.FIRST_READING_GRACE_MS) is None
    fault = feed.feed_fault(state, start + feed.FIRST_READING_GRACE_MS + 1)
    assert fault == "the v2.1 feed has read no market since it started"


def test_a_feed_is_current_until_the_next_close_had_five_minutes_to_land():
    close = 1_700_000_100_000 // M15 * M15
    state = feed.FeedState(started_ms=close - HOUR, read_close_ms=close)
    edge = close + M15 + 5 * recipe.MINUTE_MS
    assert feed.feed_fault(state, edge) is None
    assert feed.feed_fault(state, edge + 1) == (
        "the v2.1 feed has not read a market for more than one 15m close")
    # The next close read: current again.
    state.read_close_ms = close + M15
    assert feed.feed_fault(state, edge + 1) is None


def test_a_flip_record_that_could_not_be_used_is_a_fault_whatever_else_is_true():
    close = 1_700_000_100_000 // M15 * M15
    for state in (feed.FeedState(flip_error="StoreUnreadable"),
                  feed.FeedState(started_ms=close, read_close_ms=close,
                                 flip_error="StoreUnreadable")):
        assert feed.feed_fault(state, close + 1) == (
            "the v2.1 flip record could not be used (StoreUnreadable)")


async def test_a_reading_in_which_nothing_was_read_is_not_a_reading(small_universe, record):
    """Every symbol failing still makes a snapshot, all of it unread. That is
    a board that says so; it is not a market somebody read."""
    now = golden_time()
    state = feed.FeedState()
    exchange = CandleOnlyExchange(seeded_paths(small_universe), now)
    exchange.failing.update({s: ConnectionError("down") for s in small_universe})
    snapshot = await read_at(state, exchange, now, record)
    assert snapshot["counts"] == {"symbols": 3, "read": 0, "unread": 3}
    assert state.read_close_ms is None

    exchange.failing = {"ETHUSDT": ConnectionError("down")}
    snapshot = await read_at(state, exchange, now + 1, record)
    assert snapshot["counts"]["read"] == 2
    assert state.read_close_ms == snapshot["as_of_ms"], "one symbol read is a reading"


async def test_the_loop_says_when_it_started(small_universe, record, monkeypatch):
    start = golden_time(0)
    monkeypatch.setattr(feed, "wall_clock_ms", lambda: start)
    exchange = CandleOnlyExchange(seeded_paths(small_universe), start)

    async def stop(_seconds: float) -> None:
        raise asyncio.CancelledError

    state = feed.FeedState()
    assert state.started_ms is None
    with pytest.raises(asyncio.CancelledError):
        await feed.run_feed(state, getter(exchange), record_path=record, sleep=stop)
    assert state.started_ms == start
    assert state.read_close_ms == start // M15 * M15
    assert feed.feed_fault(state, start) is None
