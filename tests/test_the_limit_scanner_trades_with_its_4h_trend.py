"""The limit scanner enters only on the side of its market's own 4h trend.

The preset revision of 7 Dec 2026 (`docs/research/prereg/preset_revision_2026-12`)
tested the owner's lessons on every carded preset, in-sample and then once out
of sample under a sealed rule. One passed: the limit scanner with the 4h trend
filter. Out of sample it took 123 trades at a profit factor of 0.89 against the
baseline's 0.68, with a worst-fold drawdown of 1.25% against 2.31%. It still
loses, so its follow offer does not change.

The preset records the filter (`trend_4h`). Every surface that runs or shows the
rule applies it, each through one reading:
- the card's backtest and gate record (`scripts/gen_agent_scorecards.py`);
- the Lab's reproduction (`bot/api/lab.py`, built from the card's gates);
- the card's text (`limit_scanner.how_line`);
- the scan door (`/limitscan`, the website's "Scan now"). It reads the v2.1
  recipe's 4h trend from the venue's closed 4h candles, and uses the backtest's
  own pass-over (`limit_scanner.admit_plan`): a refused market is passed over
  for the class's next-best member.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from bot.api.lab import LabRunRequest, _preset_gate_args
from bot.core import limit_scanner as ls
from bot.core import strategy_catalog as cat
from bot.core import strategy_scan as ss
from bot.core.v21 import recipe
from bot.skills.skill_registry import RunStrategySkill
from scripts import gen_agent_scorecards as gen

PRESETS = RunStrategySkill.PRESETS
SCANNER = PRESETS["limit scanner"]

TREND_SENTENCE = (
    " It enters only on the side of its market's own 4h trend: EMA20 against EMA50 on "
    "closed 4h bars, as the v2.1 recipe reads it. A market whose trend could not be read "
    "or names no side is passed over for the next best.")


# ── the preset records it, and no other preset does ─────────────────────────

def test_the_limit_scanner_records_the_trend_filter():
    assert SCANNER["trend_4h"] is True
    assert ls.trend_filter_on(SCANNER)


def test_no_other_preset_records_it():
    # The house presets run live, and no live path reads the key: a house
    # preset carrying it would claim a filter its live run does not apply.
    assert [k for k, cfg in PRESETS.items() if "trend_4h" in cfg] == ["limit scanner"]


@pytest.mark.parametrize("value", [False, None, 1, "true", "yes"])
def test_only_a_literal_true_turns_it_on(value):
    assert not ls.trend_filter_on({**SCANNER, "trend_4h": value})
    assert not ls.trend_filter_on(None)


# ── the card's run and its record ───────────────────────────────────────────

def test_the_card_is_measured_with_the_filter_and_records_it():
    args = gen._gate_args(SCANNER)
    assert args.count("--trend-4h") == 1
    assert args[:2] == ["--scanner", ls.SCANNER_NAME]
    assert gen.scorecard_gates(SCANNER)["trend_4h"] is True


def test_a_preset_without_it_runs_and_records_no_filter():
    off = {**SCANNER, "trend_4h": False}
    for cfg in (off, PRESETS["full scan"], PRESETS["dip sniper"], PRESETS["eth ma trend"]):
        assert "--trend-4h" not in gen._gate_args(cfg)
        assert "trend_4h" not in gen.scorecard_gates(cfg)


# ── the Lab ─────────────────────────────────────────────────────────────────

def test_the_lab_runs_the_filter_a_card_records():
    assert _preset_gate_args(LabRunRequest(dataset="x", trend_4h=True)) == (
        ["--trend-4h"], {"trend_4h": True})
    assert _preset_gate_args(LabRunRequest(dataset="x", trend_4h=False)) == ([], {})
    assert _preset_gate_args(LabRunRequest(dataset="x")) == ([], {})


@pytest.mark.parametrize("bad", [1, 0, "true", "yes"])
def test_the_lab_refuses_a_filter_that_is_not_a_boolean(bad):
    with pytest.raises(ValidationError):
        LabRunRequest(dataset="x", trend_4h=bad)


# ── the card says it ────────────────────────────────────────────────────────

def test_the_card_says_the_rule_enters_only_with_its_4h_trend():
    how = {c["id"]: c for c in cat.catalog()}["limit-scanner"]["how"]
    assert TREND_SENTENCE in how
    assert (recipe.TREND_EMA_FAST, recipe.TREND_EMA_SLOW) == (20, 50)
    off = ls.how_line({**SCANNER, "trend_4h": False})
    assert "4h trend" not in off
    assert ls.how_line(SCANNER).replace(TREND_SENTENCE, "") == off


# ── the scan door: the same pass-over, on the v2.1 recipe's 4h trend ───────

_REGIME = ls.Regime(ls.LONG, 1.0, 2, True, "BTC up on the day and above its VWAP")
#: The fake pass's preference, best first.
_ORDER = ("ETH", "SOL", "XRP")


def _fake_scan_classes(reads: list):
    """A pass that offers a LONG limit on the first of `_ORDER` it is not told
    is held, and records what each read was told."""
    def scan_classes(snaps, params, held=frozenset()):
        reads.append(frozenset(held))
        base = next((b for b in _ORDER if b not in held), None)
        if base is None:
            return [("crypto", ls.Pass(_REGIME, (), None, "crypto: every offer held"))]
        plan = ls.EntryPlan(f"{base}/USDT:USDT", ls.LONG, 100.0, 97.0, 105.0, 0.03, 1.0, 80.0)
        return [("crypto", ls.Pass(_REGIME, (), plan, ""))]
    return scan_classes


def _rows():
    t0 = int(datetime(2026, 1, 20, tzinfo=timezone.utc).timestamp() * 1000)
    bars = [[t0 + i * ss.HOUR_MS, 100.0, 100.5, 99.5, 100.0, 1e6] for i in range(30)]
    return {b: bars for b in ("BTC", *_ORDER)}


def _board(monkeypatch, cfg, sides, unread=None):
    reads: list = []
    monkeypatch.setattr(ls, "scan_classes", _fake_scan_classes(reads))
    body = ss.board_limit_entry(cfg, _rows(), trend_sides=sides, trend_unread=unread or {})
    (cls,) = body["classes"]
    return body, cls, reads


def test_the_door_passes_over_a_market_against_its_own_4h_trend(monkeypatch):
    body, cls, reads = _board(monkeypatch, SCANNER,
                              {"ETH": recipe.SHORT, "SOL": recipe.LONG, "XRP": recipe.LONG})
    assert cls["plan"]["symbol"] == "SOL"
    assert cls["held_back"] == [{"symbol": "ETH", "why": "its 4h trend is short"}]
    assert reads == [frozenset(), frozenset({"ETH"})]
    assert body["verdict"] == ("crypto: it would rest a buy limit on SOL at 100, stop 97, "
                               "first target 105, after passing over ETH "
                               "(its 4h trend is short).")


def test_a_market_whose_trend_agrees_is_planned_with_nothing_held_back(monkeypatch):
    body, cls, reads = _board(monkeypatch, SCANNER, {b: recipe.LONG for b in _ORDER})
    assert cls["plan"]["symbol"] == "ETH" and cls["held_back"] == []
    assert reads == [frozenset()]
    assert "passed over" not in body["verdict"]


def test_an_unread_or_sideless_trend_is_passed_over_and_says_which(monkeypatch):
    # Read with no side, and unread, are two facts and two sentences; the
    # exception class is the board's `trend_unread`, said once.
    body, cls, _ = _board(monkeypatch, SCANNER, {"ETH": None, "XRP": recipe.LONG},
                          unread={"SOL": "TimeoutError"})
    assert cls["plan"]["symbol"] == "XRP"
    assert cls["held_back"] == [
        {"symbol": "ETH", "why": "its 4h trend names no side"},
        {"symbol": "SOL", "why": "its 4h trend could not be read"}]


def test_a_trend_never_asked_for_is_not_read_as_a_side(monkeypatch):
    # The third fact: a market the door holds no reading for is neither a
    # side nor "no side"; it is passed over and says it was not read.
    _, cls, _ = _board(monkeypatch, SCANNER, {"XRP": recipe.LONG})
    assert cls["plan"]["symbol"] == "XRP"
    assert cls["held_back"] == [{"symbol": "ETH", "why": "its 4h trend was not read"},
                                {"symbol": "SOL", "why": "its 4h trend was not read"}]
    _, cls, _ = _board(monkeypatch, SCANNER, None)
    assert cls["plan"] is None and len(cls["held_back"]) == len(_ORDER)


def test_a_class_whose_every_market_is_refused_rests_nothing(monkeypatch):
    body, cls, reads = _board(monkeypatch, SCANNER, {b: recipe.SHORT for b in _ORDER})
    assert cls["plan"] is None
    assert [h["symbol"] for h in cls["held_back"]] == list(_ORDER)
    assert reads[-1] == frozenset(_ORDER)
    assert body["verdict"] == (
        "crypto: every offer held, after passing over ETH (its 4h trend is short), "
        "SOL (its 4h trend is short) and XRP (its 4h trend is short).")


def test_with_the_filter_off_the_door_plans_its_first_choice(monkeypatch):
    off = {**SCANNER, "trend_4h": False}
    body, cls, reads = _board(monkeypatch, off, {"ETH": recipe.SHORT})
    assert cls["plan"]["symbol"] == "ETH" and "held_back" not in cls
    assert reads == [frozenset()]


def test_a_pass_over_keeps_the_markets_already_held(monkeypatch):
    reads: list = []
    monkeypatch.setattr(ls, "scan_classes", _fake_scan_classes(reads))
    params = ls.params_from_preset(SCANNER)
    held = frozenset({"ETH"})
    (_, first), = ls.scan_classes([], params, held)
    out = ls.admit_plan("crypto", first, [None] * 3, params, held,
                        lambda plan: "refused" if plan.symbol.startswith("SOL/") else None)
    assert out.plan.symbol == "XRP/USDT:USDT"
    assert reads == [held, frozenset({"ETH", "SOL"})]


def test_a_final_reason_ends_the_pass_and_a_pass_that_ignores_held_still_ends(monkeypatch):
    plan = ls.EntryPlan("ETH/USDT:USDT", ls.LONG, 1.0, 0.9, 1.1, 0.1, 1.0, 80.0)
    stubborn = ls.Pass(_REGIME, (), plan, "")
    monkeypatch.setattr(ls, "scan_classes", lambda snaps, params, held=frozenset(): [
        ("crypto", stubborn)])
    params = ls.params_from_preset(SCANNER)
    asked: list = []
    out = ls.admit_plan("crypto", stubborn, [None] * 2, params, frozenset(),
                        lambda p: asked.append(p) or "refused")
    assert (out.plan, out.reason, len(asked)) == (None, ls.NONE_ADMITTED, 3)
    out = ls.admit_plan("crypto", stubborn, [None] * 2, params, frozenset(),
                        lambda p: "stop", final={"stop": "the day's stop count is reached"})
    assert (out.plan, out.reason) == (None, "the day's stop count is reached")
    assert out.regime is _REGIME


def test_the_engine_and_the_door_pass_over_through_one_function(monkeypatch):
    from bot.backtest.portfolio_engine import PortfolioBacktester

    class Used(Exception):
        pass

    def used(*_a, **_k):
        raise Used

    monkeypatch.setattr(ls, "admit_plan", used)
    with pytest.raises(Used):
        _board(monkeypatch, SCANNER, {b: recipe.LONG for b in _ORDER})

    class Book:
        """Only what `_lessons_pass` reads before it hands the pass over."""
        config = type("C", (), {"trend_4h": True, "pair_trend_days": 0,
                                "max_stops_per_day": 0})()
        _scanner = ls.params_from_preset(SCANNER)

    plan = ls.EntryPlan("ETH/USDT:USDT", ls.LONG, 1.0, 0.9, 1.1, 0.1, 1.0, 80.0)
    with pytest.raises(Used):
        PortfolioBacktester._lessons_pass(Book(), "crypto", ls.Pass(_REGIME, (), plan, ""),
                                          [], frozenset(), {})


# ── the scan reads each member's 4h trend, and only with the filter on ──────

LAST_OPEN = int(datetime(2026, 1, 20, 9, tzinfo=timezone.utc).timestamp() * 1000)
NOW = LAST_OPEN + ss.HOUR_MS + 7 * 60_000
FOUR = recipe.FOUR_HOUR_MS
#: The newest 4h candle closed at the 10:00 decision: the one that opened at 04:00.
NEWEST_FOUR = (LAST_OPEN + ss.HOUR_MS) // FOUR * FOUR - FOUR


class Venue:
    """1h and 4h candles for hand-built series, paged as Bitget pages them."""

    def __init__(self, hourly: dict, four: dict, raises: dict):
        self.hourly, self.four, self.raises = hourly, four, raises
        self.calls: list[tuple[str, str]] = []

    def milliseconds(self):
        return NOW

    def parse_timeframe(self, tf):
        return {"1h": 3600, "4h": 14400}[tf]

    async def fetch_ohlcv(self, symbol, timeframe, since=None, limit=None, params=None):
        base = symbol.split("/")[0]
        self.calls.append((base, timeframe))
        if (base, timeframe) in self.raises:
            raise self.raises[(base, timeframe)]
        rows = (self.hourly if timeframe == "1h" else self.four)[base]
        if since is None:
            return [list(r) for r in rows[-limit:]]
        until = (params or {}).get("until", float("inf"))
        return [list(r) for r in rows if since < r[0] <= until][:limit]


class Engine:
    def __init__(self, venue):
        engine = self
        self.venue = venue

        class Scanner:
            async def _get_futures_exchange(self):
                return engine.venue

        self.scanner = Scanner()


def _four(closes):
    n = len(closes)
    return [[NEWEST_FOUR - (n - 1 - i) * FOUR, c, c, c, c, 1.0] for i, c in enumerate(closes)]


@pytest.fixture
def _scan_world(monkeypatch):
    ss._CACHE.clear()
    ss._LOCKS.clear()
    handed: dict = {}

    def board(cfg, rows, trend_sides=None, trend_unread=None):
        handed.update(sides=trend_sides, unread=trend_unread)
        return {"rows": [], "classes": [], "verdict": "recorded."}

    monkeypatch.setitem(ss.BOARDS, ss.LIMIT_ENTRY, board)
    hourly = {ss._base(s): [[LAST_OPEN - (63 - i) * ss.HOUR_MS, 1.0, 1.0, 1.0, 1.0, 1.0]
                            for i in range(64)] for s in SCANNER["symbols"]}
    n = recipe.TREND_CANDLE_LIMIT
    four = {b: _four([100.0] * n) for b in hourly}
    four["ETH"] = _four([100.0 + i for i in range(n)])
    four["SOL"] = _four([400.0 - i for i in range(n)])
    venue = Venue(hourly, four, {("XRP", "4h"): TimeoutError("slow")})
    yield venue, handed
    ss._CACHE.clear()
    ss._LOCKS.clear()


def test_the_scan_reads_each_member_s_4h_trend_and_hands_it_to_the_board(_scan_world):
    venue, handed = _scan_world
    board = asyncio.run(ss.scan(Engine(venue), "limit scanner", now_ms=NOW))
    sides, unread = handed["sides"], handed["unread"]
    assert sides["ETH"] == recipe.LONG and sides["SOL"] == recipe.SHORT
    assert sides["ADA"] is None                       # flat: the averages are equal
    assert unread == {"XRP": "TimeoutError"} and "XRP" not in sides
    assert board["trend_unread"] == [{"symbol": "XRP", "why": "TimeoutError"}]
    # A leader is a gate and never traded: its trend is never asked for.
    asked_four = {b for b, tf in venue.calls if tf == "4h"}
    assert "BTC" not in asked_four and "XAU" not in asked_four
    assert asked_four == {ss._base(s) for s in SCANNER["symbols"]} - {"BTC", "XAU"}


def test_a_4h_candle_still_forming_at_the_decision_is_not_read(_scan_world):
    # The venue also serves the 4h candle that opened at 08:00 and is still
    # forming at 10:07. It closes after the 10:00 decision, so it is not read,
    # as the backtest reads no bucket that has not closed: ETH's forming
    # candle falls far enough to turn its averages, and its trend stays long.
    venue, handed = _scan_world
    rising = venue.four["ETH"]
    venue.four["ETH"] = rising + [[NEWEST_FOUR + FOUR, 1.0, 1.0, 1.0, 1.0, 1.0]]
    asyncio.run(ss.scan(Engine(venue), "limit scanner", now_ms=NOW))
    assert handed["sides"]["ETH"] == recipe.LONG


def test_the_4h_candle_that_closes_at_the_decision_is_read(_scan_world, monkeypatch):
    # At 12:07 the decision is the 12:00 close, where the 4h candle that opened
    # at 08:00 closes too. The backtest reads its trend at the bar's close
    # (`BacktestEngine._decided_at_ms`), so the door reads that candle: ETH's
    # series turns short on it. Read at the bar's open, 11:00, it stays long.
    venue, handed = _scan_world
    later = NOW + 2 * ss.HOUR_MS
    monkeypatch.setattr(Venue, "milliseconds", lambda self: later)
    venue.four["ETH"] = venue.four["ETH"] + [[NEWEST_FOUR + FOUR, 1.0, 1.0, 1.0, 1.0, 1.0]]
    asyncio.run(ss.scan(Engine(venue), "limit scanner", now_ms=later))
    assert handed["sides"]["ETH"] == recipe.SHORT


def test_a_market_unread_on_1h_is_not_listed_again_as_trend_unread(_scan_world):
    # DOGE's 1h bars and 4h candles both fail: it is not on the board and is
    # named once, as unread. XRP's 1h bars read, so its unread trend is named.
    venue, _ = _scan_world
    venue.raises[("DOGE", "1h")] = TimeoutError("slow")
    venue.raises[("DOGE", "4h")] = TimeoutError("slow")
    board = asyncio.run(ss.scan(Engine(venue), "limit scanner", now_ms=NOW))
    assert {u["symbol"] for u in board["unread"]} == {"DOGE"}
    assert board["trend_unread"] == [{"symbol": "XRP", "why": "TimeoutError"}]


def test_a_board_with_an_unread_trend_is_kept_a_minute_not_the_hour(_scan_world, monkeypatch):
    venue, handed = _scan_world
    clock = [0.0]
    monkeypatch.setattr(ss.time, "monotonic", lambda: clock[0])
    first = asyncio.run(ss.scan(Engine(venue), "limit scanner", now_ms=NOW))
    assert first["trend_unread"] and not first["unread"]
    clock[0] = ss.PARTIAL_TTL_S - 1
    assert asyncio.run(ss.scan(Engine(venue), "limit scanner", now_ms=NOW)) is first
    del venue.raises[("XRP", "4h")]
    clock[0] = ss.PARTIAL_TTL_S + 1
    again = asyncio.run(ss.scan(Engine(venue), "limit scanner", now_ms=NOW))
    assert again is not first and again["trend_unread"] == []
    assert handed["sides"]["XRP"] is None             # flat, and now read


def test_with_the_filter_off_the_scan_asks_for_no_4h_candle(_scan_world, monkeypatch):
    venue, handed = _scan_world
    monkeypatch.setitem(PRESETS, "limit scanner", {**SCANNER, "trend_4h": False})
    board = asyncio.run(ss.scan(Engine(venue), "limit scanner", now_ms=NOW))
    assert not [c for c in venue.calls if c[1] == "4h"]
    assert handed == {"sides": None, "unread": None}
    assert "trend_unread" not in board


def test_the_card_text_names_the_markets_held_back_and_the_unread_trends():
    board = {
        "label": "Limit Entry Scanner", "bar_close": "20 Jan 10:00 UTC", "rule": ss.LIMIT_ENTRY,
        "classes": [{"name": "crypto", "leader": "BTC", "side": ls.LONG, "regime": "up",
                     "board": [], "plan": None,
                     "held_back": [{"symbol": "ETH", "why": "its 4h trend is short"}]}],
        "verdict": "crypto: every offer held.", "unread": [],
        "trend_unread": [{"symbol": "XRP", "why": "TimeoutError"}],
    }
    text = ss.render_text(board)
    assert "\n  passed over ETH: its 4h trend is short\n" in text
    assert "\n4h trend unread, so not planned: XRP (TimeoutError).\n" in text
    # Both arms: a board without them says neither.
    plain = ss.render_text({**board, "classes": [{**board["classes"][0], "held_back": []}],
                            "trend_unread": []})
    assert "passed over" not in plain and "4h trend unread" not in plain
