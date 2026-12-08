"""The preset-revision lesson controls (docs/research/prereg/preset_revision_2026-12):
off by default, and each one does what the registration says it does.

* ``trend_4h``: an entry only on the side of the symbol's own 4h trend, read
  the way the v2.1 recipe reads it (`bot/core/v21/indicators.trend_side`).
* ``pair_trend_days``: an entry only while the symbol's own last closed daily
  close is above its close N days before, on either side.
* ``stop_cap_atr`` / ``stop_cap_pct``: a stop no farther from the entry than
  the nearer of K ATRs and P percent of the entry.
* ``max_stops_per_day``: once N positions of the book have closed at their
  original stop in one UTC day, no entry for the rest of that day.
* ``maker_at_open``: an entry queued for the next open fills there as a maker.

Driven through the real `BacktestEngine` and `PortfolioBacktester` seams, both
arms each: what the control does when set, and that unset changes nothing.
"""
from __future__ import annotations

import asyncio
import math
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from bot.backtest.engine import BacktestEngine
from bot.backtest.models import BacktestBar, BacktestConfig
from bot.backtest.portfolio_engine import PortfolioBacktester
from bot.core import limit_scanner as ls
from bot.core.trade_costs import entry_rate_pct
from bot.skills.skill_registry import RunStrategySkill
from bot.utils.models import Direction, TradeIdea

H = 3_600_000
T0 = datetime(2026, 5, 1, tzinfo=timezone.utc)
T0_MS = int(T0.timestamp() * 1000)
_ENGINES: list[BacktestEngine] = []


@pytest.fixture(autouse=True)
def _cleanup_engines():
    yield
    while _ENGINES:
        _ENGINES.pop().cleanup()


def _engine(rows=None, **cfg_kw) -> BacktestEngine:
    eng = BacktestEngine(BacktestConfig(symbol="BTC/USDT", **cfg_kw))
    if rows is not None:
        eng._all_raw = rows
    _ENGINES.append(eng)
    return eng


def _rows(hours: int, *, drift: float = 0.0, swing: float = 1.0, start: float = 100.0,
          t0: int = T0_MS):
    """Hourly ccxt rows from a 00:00 UTC start; each close moves by ``drift``."""
    out, price = [], start
    for i in range(hours):
        price += drift
        out.append([t0 + i * H, price, price + swing, price - swing, price, 1.0])
    return out


def _idea(direction=Direction.LONG, entry=100.0, stop=None, tid="L1", order_type="market"):
    if stop is None:
        stop = entry - 2.0 if direction == Direction.LONG else entry + 2.0
    tp = entry + 6.0 if direction == Direction.LONG else entry - 6.0
    return TradeIdea(id=tid, asset="BTC/USDT", direction=direction, entry_price=entry,
                     stop_loss=stop, take_profit=tp, confidence=0.8, reasoning="x",
                     source="t", timestamp=T0, order_type=order_type,
                     strategy_type="swing", signal_type="momentum_confluence")


def _bar(o, h, lo, c, n, symbol="BTC/USDT"):
    return BacktestBar(timestamp=T0 + timedelta(hours=n), open=o, high=h, low=lo, close=c,
                       volume=1000.0, symbol=symbol)


def _check():
    return SimpleNamespace(position_size_usd=1000.0, verdict=SimpleNamespace(value="APPROVED"))


# ── off ──────────────────────────────────────────────────────────────────


def test_every_lesson_control_is_off_by_default():
    cfg = BacktestConfig(symbol="BTC/USDT")
    assert (cfg.trend_4h, cfg.pair_trend_days, cfg.stop_cap_atr, cfg.stop_cap_pct,
            cfg.max_stops_per_day, cfg.maker_at_open) == (False, 0, None, None, 0, False)
    # A falling series and a far stop: each control, set, would act on these.
    n = 24 * 130
    eng = _engine(_rows(n, drift=-0.01, start=200.0))
    idea = _idea(Direction.LONG, stop=50.0)
    assert eng._apply_timeframe_variants(idea, n - 1) is idea
    assert eng._apply_stop_cap(idea, 1.0) is idea


# ── with the trend: the v2.1 recipe's own 4h reading ─────────────────────


def test_the_4h_trend_admits_only_its_own_side():
    n = 24 * 40                                    # 240 closed 4h bars
    up = _engine(_rows(n, drift=0.05), trend_4h=True)
    assert up._apply_timeframe_variants(_idea(Direction.LONG), n - 1) is not None
    assert up._apply_timeframe_variants(_idea(Direction.SHORT), n - 1) is None
    down = _engine(_rows(n, drift=-0.05, start=200.0), trend_4h=True)
    assert down._apply_timeframe_variants(_idea(Direction.SHORT), n - 1) is not None
    assert down._apply_timeframe_variants(_idea(Direction.LONG), n - 1) is None


def test_an_unknown_4h_trend_is_no_entry_on_either_side():
    # 60 closed 4h bars: the recipe trusts the trend from 100.
    young = _engine(_rows(4 * 60, drift=0.05), trend_4h=True)
    # Flat closes: the two averages are equal, which is neither side.
    flat = _engine(_rows(24 * 40), trend_4h=True)
    for eng, i in ((young, 4 * 60 - 1), (flat, 24 * 40 - 1)):
        assert eng._apply_timeframe_variants(_idea(Direction.LONG), i) is None
        assert eng._apply_timeframe_variants(_idea(Direction.SHORT), i) is None


def _venue_4h_rows(rows_1h, now_ms):
    """The 4h candles a venue serves at ``now_ms``, built from the hour rows:
    UTC-aligned buckets, the newest one still forming."""
    four = 4 * H
    out: dict[int, list] = {}
    for ts, o, h, lo, c, v in rows_1h:
        if ts >= now_ms:
            break
        b = ts // four * four
        if b in out:
            row = out[b]
            row[2], row[3], row[4], row[5] = max(row[2], h), min(row[3], lo), c, row[5] + v
        else:
            out[b] = [b, o, h, lo, c, v]
    return [out[k] for k in sorted(out)]


def _live_v21_trend(monkeypatch, rows_1h, i):
    """What the live v2.1 feed holds at bar ``i``'s close, and the trend it reads:
    its own `read_series` over the venue's 4h rows, then `trend_side`."""
    from bot.core.v21 import feed, recipe
    from bot.core.v21.indicators import trend_side

    now = int(rows_1h[i][0]) + H
    venue = _venue_4h_rows(rows_1h, now)

    async def fetch(exchange, market, timeframe, count):
        assert timeframe == recipe.TREND_TIMEFRAME
        return [list(r) for r in venue[-count:]]

    monkeypatch.setattr(feed, "fetch_closed_ohlcv", fetch)
    held = asyncio.run(feed.read_series(object(), "BTCUSDT", recipe.TREND_TIMEFRAME,
                                        recipe.TREND_CANDLE_LIMIT, now, ()))
    return trend_side(held, now, fast=recipe.TREND_EMA_FAST, slow=recipe.TREND_EMA_SLOW,
                      min_bars=recipe.TREND_MIN_BARS)


def test_the_4h_trend_is_what_the_live_v21_feed_reads_from_the_same_market(monkeypatch):
    from bot.core.v21 import recipe

    # A wave on a slow climb, so the trend turns several times inside the run,
    # and the series is longer than the feed keeps (its oldest candles drop).
    rows = []
    for i in range(24 * 90):
        c = 100.0 + 8.0 * math.sin(i / 150.0) + 0.002 * i
        rows.append([T0_MS + i * H, c, c + 0.4, c - 0.4, c, 1.0])
    eng = _engine(rows, trend_4h=True)
    sides = []
    for i in list(range(24 * 15, len(rows), 37)) + [24 * 16 + 3, 24 * 16 + 4]:
        want = _live_v21_trend(monkeypatch, rows, i)
        assert eng._trend_4h_side(i) == want, i
        sides.append(want)
    assert {recipe.LONG, recipe.SHORT, None} <= set(sides), "the fixture must read all three"


def test_the_4h_trend_reads_exactly_the_299_closed_candles_the_feed_keeps(monkeypatch):
    from bot.core.v21 import recipe
    from bot.core.v21.bars import aggregate_bars, candles_from_rows
    from bot.core.v21.indicators import trend_side

    # 320 closed 4h candles and two hours of a forming one. The 300th newest
    # closes at 150, the 299th at 50, the rest at 100: the newest 298 read
    # level (unknown), the newest 299 read long, the newest 300 read short.
    closed_n = 320
    rows = []
    for b in range(closed_n + 1):
        c = 150.0 if b == closed_n - 300 else 50.0 if b == closed_n - 299 else 100.0
        for h in range(4 if b < closed_n else 2):
            rows.append([T0_MS + (b * 4 + h) * H, c, c + 0.2, c - 0.2, c, 1.0])
    i = len(rows) - 1
    now = int(rows[i][0]) + H
    every = [c for c in aggregate_bars(candles_from_rows(rows), recipe.FOUR_HOUR_MS)
             if c.ts + recipe.FOUR_HOUR_MS <= now]

    def read(k):
        return trend_side(every[-k:], now, fast=recipe.TREND_EMA_FAST,
                          slow=recipe.TREND_EMA_SLOW, min_bars=recipe.TREND_MIN_BARS)
    assert recipe.TREND_CANDLE_LIMIT - 1 == 299
    assert (read(298), read(299), read(300)) == (None, recipe.LONG, recipe.SHORT)
    assert _live_v21_trend(monkeypatch, rows, i) == recipe.LONG
    assert _engine(rows, trend_4h=True)._trend_4h_side(i) == recipe.LONG


def test_the_4h_trend_reads_only_the_candles_the_feed_keeps(monkeypatch):
    from bot.core.v21 import recipe

    # 120 4h candles at 50, then 360 at exactly 100. Over every candle the
    # averages are still converging on 100, the fast one nearer, so the trend
    # would read long; over the newest 299, all at 100, the two are equal and
    # the trend is unknown. Only a reading of the feed's own window is live's.
    rows = []
    for i in range(24 * 80):
        c = 50.0 if i < 24 * 20 else 100.0
        rows.append([T0_MS + i * H, c, c + 0.2, c - 0.2, c, 1.0])
    i = len(rows) - 1
    assert _live_v21_trend(monkeypatch, rows, i) is None
    assert _engine(rows, trend_4h=True)._trend_4h_side(i) is None
    # The fixture can tell them apart: the whole history reads long.
    from bot.core.v21.bars import aggregate_bars, candles_from_rows
    from bot.core.v21.indicators import trend_side
    every = aggregate_bars(candles_from_rows(rows), recipe.FOUR_HOUR_MS)
    assert trend_side(every, int(rows[i][0]) + H, fast=recipe.TREND_EMA_FAST,
                      slow=recipe.TREND_EMA_SLOW, min_bars=recipe.TREND_MIN_BARS) == recipe.LONG


# ── the pair's own last N days ──────────────────────────────────────────


def test_a_pair_trades_only_while_its_own_n_days_are_up():
    n = 24 * 130
    up = _engine(_rows(n, drift=0.01), pair_trend_days=120)
    # A rule on the market, not on the side: both sides pass while it is up.
    assert up._apply_timeframe_variants(_idea(Direction.LONG), n - 1) is not None
    assert up._apply_timeframe_variants(_idea(Direction.SHORT), n - 1) is not None
    down = _engine(_rows(n, drift=-0.01, start=200.0), pair_trend_days=120)
    assert down._apply_timeframe_variants(_idea(Direction.LONG), n - 1) is None
    assert down._apply_timeframe_variants(_idea(Direction.SHORT), n - 1) is None


def test_the_window_is_n_days_back_from_the_last_closed_day():
    # Down 96 in 20 days, then up 52.8 in 110. The last close (156.8) is
    # above the close 100 days before it (108.8) and below the one 125 days
    # before it (176.0).
    rows, price = [], 200.0
    for i in range(24 * 130):
        price += -0.2 if i < 24 * 20 else 0.02
        rows.append([T0_MS + i * H, price, price + 0.5, price - 0.5, price, 1.0])
    last = len(rows) - 1
    assert rows[last][4] == pytest.approx(156.8)
    assert rows[last - 100 * 24][4] == pytest.approx(108.8)
    assert rows[last - 125 * 24][4] == pytest.approx(176.0)
    assert _engine(rows, pair_trend_days=100)._apply_timeframe_variants(_idea(), last) is not None
    assert _engine(rows, pair_trend_days=125)._apply_timeframe_variants(_idea(), last) is None


def _daily_rows(closes):
    """Hour rows whose every hour of day d closes at ``closes[d]``."""
    rows = []
    for d, c in enumerate(closes):
        for h in range(24):
            rows.append([T0_MS + (d * 24 + h) * H, c, c + 0.5, c - 0.5, c, 1.0])
    return rows


def test_the_pair_reading_compares_with_exactly_n_days_before():
    # Day 14 is the last closed day; with N = 10 it is compared with day 4.
    def closes(day4, day5):
        out = [100.0] * 15
        out[4], out[5] = day4, day5
        return out
    last = 15 * 24 - 1
    above_n = _engine(_daily_rows(closes(110.0, 90.0)), pair_trend_days=10)
    assert above_n._apply_timeframe_variants(_idea(), last) is None
    below_n = _engine(_daily_rows(closes(90.0, 110.0)), pair_trend_days=10)
    assert below_n._apply_timeframe_variants(_idea(), last) is not None
    # Level with N days before is not up.
    level = _engine(_daily_rows(closes(100.0, 90.0)), pair_trend_days=10)
    assert level._apply_timeframe_variants(_idea(), last) is None


def test_too_few_closed_days_is_no_reading_and_no_entry():
    eng = _engine(_rows(24 * 100, drift=0.01), pair_trend_days=120)
    assert eng._apply_timeframe_variants(_idea(Direction.LONG), 24 * 100 - 1) is None


# ── the stop cap ─────────────────────────────────────────────────────────


def test_the_stop_is_capped_at_the_nearer_of_k_atrs_and_p_percent():
    eng = _engine(None, stop_cap_atr=3.0, stop_cap_pct=8.0)
    # 10% away with an ATR of 2: three ATRs (6) is the nearer cap.
    assert eng._apply_stop_cap(_idea(stop=90.0), 2.0).stop_loss == pytest.approx(94.0)
    # An ATR of 4: three ATRs is 12, so 8% of the entry caps it.
    assert eng._apply_stop_cap(_idea(stop=90.0), 4.0).stop_loss == pytest.approx(92.0)
    short = eng._apply_stop_cap(_idea(Direction.SHORT, stop=110.0), 2.0)
    assert short.stop_loss == pytest.approx(106.0)
    # A stop already nearer than both caps is the idea itself.
    near = _idea(stop=97.0)
    assert eng._apply_stop_cap(near, 2.0) is near
    assert eng._lesson_counts.get("stop_capped") == 3


def test_an_unreadable_atr_with_the_atr_cap_set_is_no_entry():
    eng = _engine(None, stop_cap_atr=3.0)
    for bad in (None, 0.0, -1.0, float("nan"), float("inf"), True, "2"):
        assert eng._apply_stop_cap(_idea(stop=90.0), bad) is None, bad
    # The percent cap alone needs no ATR.
    pct_only = _engine(None, stop_cap_pct=8.0)
    assert pct_only._apply_stop_cap(_idea(stop=90.0), None).stop_loss == pytest.approx(92.0)


# ── stops in a UTC day ───────────────────────────────────────────────────


def _stop_out(eng, tid, n, reason="SL"):
    eng._execute_fill(_idea(tid=tid, stop=98.0), _check(), 100.0, _bar(100, 100.5, 99.5, 100, n))
    eng._close_position(tid, 98.0, _bar(99.0, 99.5, 97.5, 98.0, n), reason)


def test_n_stop_outs_in_a_utc_day_shut_entries_until_the_next_day():
    eng = _engine(_rows(72), max_stops_per_day=2)
    eng._partial_tp_enabled = False
    _stop_out(eng, "a", 1)
    assert eng._apply_timeframe_variants(_idea(), 5) is not None, "one stop leaves room"
    _stop_out(eng, "b", 2)
    assert eng._apply_timeframe_variants(_idea(), 5) is None
    # The 22:00 bar decides at 23:00, the same UTC day; the 23:00 bar decides
    # at midnight, which is the next one.
    assert eng._apply_timeframe_variants(_idea(), 22) is None, "the rest of that UTC day"
    assert eng._apply_timeframe_variants(_idea(), 23) is not None, "the next UTC day"
    assert eng._lesson_counts.get("stops_per_day") == 2
    # Unset, three stops in a day change nothing.
    off = _engine(_rows(72))
    off._partial_tp_enabled = False
    for tid, n in (("c", 1), ("d", 2), ("e", 3)):
        _stop_out(off, tid, n)
    assert off._apply_timeframe_variants(_idea(), 5) is not None


def test_only_a_close_at_the_original_stop_is_counted():
    eng = _engine(_rows(72), max_stops_per_day=1)
    eng._partial_tp_enabled = False
    _stop_out(eng, "a", 1, reason="TRAILING_SL")
    _stop_out(eng, "b", 2, reason="LOCK_SL")
    _stop_out(eng, "c", 3, reason="TIME_STOP")
    assert eng._apply_timeframe_variants(_idea(), 5) is not None
    _stop_out(eng, "d", 4, reason="SL")
    assert eng._apply_timeframe_variants(_idea(), 5) is None


def test_the_whole_book_shares_one_stop_count():
    pb = PortfolioBacktester(BacktestConfig(initial_balance=10_000.0, max_stops_per_day=1),
                             symbols=["BTC/USDT", "ETH/USDT"])
    try:
        btc, eth = pb._engines["BTC/USDT"], pb._engines["ETH/USDT"]
        btc._all_raw = _rows(72)
        eth._all_raw = _rows(72)
        btc._partial_tp_enabled = False
        assert eth._apply_timeframe_variants(_idea(), 5) is not None
        _stop_out(btc, "a", 1)
        assert eth._apply_timeframe_variants(_idea(), 5) is None
    finally:
        pb.cleanup()


# ── the maker entry at the open ──────────────────────────────────────────


def _queued_fill(**cfg_kw):
    eng = BacktestEngine(BacktestConfig(symbol="BTC/USDT", initial_balance=10_000.0,
                                        commission_pct=0.06, slippage_pct=0.05,
                                        fill_mode="next_open", **cfg_kw))
    _ENGINES.append(eng)
    eng._partial_tp_enabled = False
    eng._queue_entry(_idea(tid="M1"), _check(), _bar(100, 100.5, 99.5, 100, 0))
    eng._fill_queued_at_open(_bar(100.4, 101.0, 100.0, 100.8, 1))
    return eng, eng.portfolio._positions["M1"], eng._open_bt_positions["M1"]


def test_a_next_open_entry_fills_as_a_maker_when_asked():
    eng, pos, meta = _queued_fill(maker_at_open=True)
    assert pos.entry_price == pytest.approx(100.4), "a maker fill has no slippage"
    assert meta["slippage_entry"] == 0.0
    assert meta["entry_commission_pct"] == pytest.approx(entry_rate_pct("limit"))
    assert eng._maker_fills == 1
    # Unset, the same queue fills as a taker with slippage.
    eng, pos, meta = _queued_fill()
    assert pos.entry_price == pytest.approx(100.4 * (1 + 0.05 / 100))
    assert meta["entry_commission_pct"] is None
    assert eng._maker_fills == 0


# ── the runner ───────────────────────────────────────────────────────────


def test_the_runner_passes_the_lesson_controls_and_defaults_them_off():
    from bot.backtest.runner import _preset_gate_kwargs, build_parser
    keys = ("trend_4h", "pair_trend_days", "stop_cap_atr", "stop_cap_pct",
            "max_stops_per_day", "maker_at_open")
    off = _preset_gate_kwargs(build_parser().parse_args([]))
    assert tuple(off[k] for k in keys) == (False, 0, None, None, 0, False)
    on = _preset_gate_kwargs(build_parser().parse_args(
        ["--trend-4h", "--pair-trend-days", "120", "--stop-cap-atr", "3",
         "--stop-cap-pct", "8", "--max-stops-per-day", "3", "--maker-at-open"]))
    assert tuple(on[k] for k in keys) == (True, 120, 3.0, 8.0, 3, True)


@pytest.mark.parametrize("argv", [
    ["--stop-cap-atr", "0"], ["--stop-cap-pct", "-1"], ["--stop-cap-pct", "nan"],
    ["--pair-trend-days", "-5"], ["--max-stops-per-day", "-1"],
])
def test_the_runner_refuses_a_control_that_is_not_a_measurement(argv):
    from bot.backtest.runner import build_parser
    with pytest.raises(SystemExit):
        build_parser().parse_args(argv)


# ── the Limit Entry Scanner's path ───────────────────────────────────────

PRESET = RunStrategySkill.PRESETS["limit scanner"]
SYMS = ("BTC/USDT:USDT", "ETH/USDT:USDT", "LINK/USDT:USDT")
N_SCAN = 24 * 30
# The pass offered plans: passes start after the 100-bar warmup, so pass k
# decides at the close of bar 99 + k. Bar 589 closes at 14:00 on day 24, with
# 147 closed 4h candles and 24 closed days behind it.
OFFER_AT = 490
OFFER_DAY = (T0_MS + (99 + OFFER_AT + 1) * H) // 86_400_000
LONG_REGIME = ls.Regime(ls.LONG, 1.0, 2, True, "test")
_REAL_SCANNER_PASS = PortfolioBacktester._scanner_pass
_REAL_REST = BacktestEngine._rest_limit


def _scanner_data():
    """BTC flat, ETH rising, LINK falling: each one's 4h trend and its own
    days are known by construction."""
    drift = {"BTC/USDT:USDT": 0.0, "ETH/USDT:USDT": 0.05, "LINK/USDT:USDT": -0.05}
    out = {}
    for s in SYMS:
        price, bars = 100.0, []
        for i in range(N_SCAN):
            price += drift[s]
            bars.append(BacktestBar(timestamp=T0 + timedelta(hours=i), open=price,
                                    high=price + 0.3, low=price - 0.3, close=price,
                                    volume=1_000.0, symbol=s))
        out[s] = bars
    return out


def _patch_scanner(monkeypatch, wants=("LINK", "ETH"), stop_frac=0.025):
    """Pass OFFER_AT of the next portfolio run offers a LONG pullback on the
    first of ``wants`` it is not told is held; every other pass places
    nothing. Returns what each read of that pass was told is held, the ideas
    the risk gate was handed, and the markets rested."""
    from bot.risk.risk_engine import RiskEngine
    real_eval = RiskEngine.__dict__["evaluate"]
    state = {"pass": 0}
    reads: list[frozenset] = []
    gated: list = []
    rested: list[str] = []

    def counted(self, streams, idx, fresh):
        state["pass"] += 1
        return _REAL_SCANNER_PASS(self, streams, idx, fresh)

    def scan(snaps, params, held=frozenset()):
        if state["pass"] != OFFER_AT:
            return ls.Pass(LONG_REGIME, (), None, "test: nothing offered")
        reads.append(held)
        base = next((b for b in wants if b not in held), None)
        if base is None:
            return ls.Pass(LONG_REGIME, (), None, "test: every offer held")
        snap = next(s for s in snaps if s.symbol.startswith(base + "/"))
        px = snap.last * 0.995
        plan = ls.EntryPlan(snap.symbol, ls.LONG, px, px * (1 - stop_frac), px * 1.05,
                            stop_frac, 1.0, 82.0)
        return ls.Pass(LONG_REGIME, (), plan, "")

    def evaluate(self, idea, *a, **kw):
        gated.append(idea)
        return real_eval(self, idea, *a, **kw)

    def rest(self, idea, risk_check, bar):
        rested.append(idea.asset)
        return _REAL_REST(self, idea, risk_check, bar)

    monkeypatch.setattr(PortfolioBacktester, "_scanner_pass", counted)
    monkeypatch.setattr(ls, "scan_pass", scan)
    monkeypatch.setattr(RiskEngine, "evaluate", evaluate)
    monkeypatch.setattr(BacktestEngine, "_rest_limit", rest)
    return reads, gated, rested


def _scanner_cfg(**cfg_kw) -> BacktestConfig:
    config = {k: v for k, v in ls.scanner_config(PRESET).items() if k != "classes"}
    config.update(leader="BTC", min_quote_volume=1.0)
    return BacktestConfig(initial_balance=10_000.0, scanner="limit_entry",
                          scanner_config=config, **cfg_kw)


def _run_scanner(monkeypatch, wants=("LINK", "ETH"), stop_frac=0.025, book=None, **cfg_kw):
    """The real portfolio loop over `_scanner_data` (see `_patch_scanner`).
    Returns the backtester, the reads, the gated ideas and the rested markets;
    the run's result is ``pb.result``."""
    reads, gated, rested = _patch_scanner(monkeypatch, wants, stop_frac)
    pb = PortfolioBacktester(_scanner_cfg(**cfg_kw), symbols=list(SYMS))
    pb._stop_day_book.update(book or {})
    try:
        pb.result = asyncio.run(pb.run(_scanner_data()))
    finally:
        pb.cleanup()
    return pb, reads, gated, rested


def test_the_scanner_passes_over_a_market_against_its_own_4h_trend(monkeypatch):
    pb, reads, _, rested = _run_scanner(monkeypatch, trend_4h=True)
    assert reads == [frozenset(), frozenset({"LINK"})]
    assert rested == ["ETH/USDT:USDT"]
    assert pb._engines["LINK/USDT:USDT"]._lesson_counts == {"trend_4h": 1}
    # The book's result carries every engine's counts.
    assert pb.result.lesson_controls == {"trend_4h": 1}
    # Unset, the pass's first choice is the one placed, and nothing is counted.
    pb, reads, _, rested = _run_scanner(monkeypatch)
    assert reads == [frozenset()] and rested == ["LINK/USDT:USDT"]
    assert pb.result.lesson_controls == {}


def test_a_walk_forward_fold_reports_what_the_lesson_controls_held_back(monkeypatch):
    from bot.backtest.portfolio_engine import portfolio_walk_forward
    # One fold from the first bar is the run above, so its pass OFFER_AT is the same.
    _patch_scanner(monkeypatch)
    folds = asyncio.run(portfolio_walk_forward(_scanner_data(), _scanner_cfg(trend_4h=True),
                                               n_folds=1, is_min_frac=0.0))
    assert [f["lesson_controls"] for f in folds] == [{"trend_4h": 1}]


def test_the_scanner_passes_over_a_market_whose_own_days_are_down(monkeypatch):
    pb, reads, _, rested = _run_scanner(monkeypatch, pair_trend_days=20)
    assert reads == [frozenset(), frozenset({"LINK"})]
    assert rested == ["ETH/USDT:USDT"]
    assert pb._engines["LINK/USDT:USDT"]._lesson_counts == {"pair_trend_days": 1}


def test_a_pass_whose_every_choice_is_refused_places_nothing(monkeypatch):
    pb, reads, _, rested = _run_scanner(monkeypatch, wants=("LINK",), trend_4h=True)
    assert reads == [frozenset(), frozenset({"LINK"})] and rested == []
    # The pass's own sentence, as the counter keeps it (after the first ": ").
    assert pb.scanner_passes.get("every offer held") == 1


def test_a_day_whose_stop_count_is_reached_places_nothing_on_the_scanner(monkeypatch):
    pb, reads, _, rested = _run_scanner(monkeypatch, book={OFFER_DAY: 1}, max_stops_per_day=1)
    assert reads == [frozenset()] and rested == []
    assert pb.scanner_passes.get("the day's stop count is reached") == 1
    assert pb._engines["LINK/USDT:USDT"]._lesson_counts == {"stops_per_day": 1}
    # The day before is another day.
    _, _, _, rested = _run_scanner(monkeypatch, book={OFFER_DAY - 1: 1}, max_stops_per_day=1)
    assert rested == ["LINK/USDT:USDT"]


def test_the_scanner_s_stop_is_capped_before_the_risk_gate(monkeypatch):
    pb, _, gated, _ = _run_scanner(monkeypatch, wants=("ETH",), stop_frac=0.15,
                                   stop_cap_pct=8.0)
    (idea,) = gated
    assert idea.stop_loss == pytest.approx(idea.entry_price * 0.92)
    assert pb._engines["ETH/USDT:USDT"]._lesson_counts == {"stop_capped": 1}
    _, _, gated, _ = _run_scanner(monkeypatch, wants=("ETH",), stop_frac=0.15)
    (idea,) = gated
    assert idea.stop_loss == pytest.approx(idea.entry_price * 0.85)
