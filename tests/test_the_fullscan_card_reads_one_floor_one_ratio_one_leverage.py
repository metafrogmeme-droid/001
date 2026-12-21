"""The /fullscan card: one floor, a ratio after fees, one leverage, and three a side.

The 20 Dec 2026 `/fullscan` math review: measurement items M4 and M5, and the
one strategy change it kept, V4. Nothing here changes a stop, a target, a
refusal or a gate: counter-trend cards stay blocked exactly as before.

M4. A row at 0.57 was a SETUP card (floor 0.55) beside a ❌ score icon (✅ was
75) and an ALERT in the symbols table (SETUP was 0.60): three floors on one
number. One reading now, `score_status`. The website's BTC regime score
jumped at RSI 60 and 40 (0.2 to 0.33); it is ``clip((RSI - 50) / 30, -1, 1)``
everywhere. The RISK_REWARD badge reads the ratio after fees. The leverage a
card states is the configured default, once, and the card's margin
placeholder reads the same number. Targets print as +R and the stop as -1.0R.

M5. A row is scored by the analyzer or, when it cannot be, by the momentum
heuristic; which one was silent. Each row says, and a scan counts both.

V4. At most `SCAN_MAX_SAME_DIRECTION` (3) cards a side a scan, counted.
"""
from __future__ import annotations

import asyncio
import dataclasses

import pytest

from bot.config import CONFIG
from bot.core import trade_costs as tc
from bot.risk import scan_gate_scope as sgs
from bot.skills import scan_skill
from bot.skills.scan_skill import (
    SETUP_SCORE_FLOOR,
    _build_scan_payload,
    cap_same_direction,
    direction_cap_note,
    score_status,
    split_setups,
)
from tests.test_a_scan_button_places_what_the_card_shows import (
    _drive_batch,
    _engine,
    _uptrend,
)


def _r(sym="ETH/USDT", **kw):
    r = {"sym": sym, "price": 2000.0, "dir": "LONG", "score": 0.7, "rsi": 55.0,
         "atr": 40.0, "vol_ratio": 1.4, "patterns": [],
         "sma20": 1950.0, "sma50": 1900.0}
    r.update(kw)
    return r


@pytest.fixture
def scan_cfg():
    old = CONFIG.scan

    def _set(**kw):
        object.__setattr__(CONFIG, "scan", dataclasses.replace(CONFIG.scan, **kw))
        return CONFIG.scan

    yield _set
    object.__setattr__(CONFIG, "scan", old)


# ── M4: one floor ───────────────────────────────────────────────────────


def test_the_setup_status_and_the_check_mark_key_off_the_card_floor():
    at = score_status(SETUP_SCORE_FLOOR)
    below = score_status(SETUP_SCORE_FLOOR - 0.01)
    assert (at.status, at.label, at.mark) == ("setup", "SETUP", "\u2705")
    assert below.status != "setup" and below.mark != "\u2705"


def test_a_row_with_a_card_is_a_setup_in_the_symbols_table():
    row = _r(score=0.57)
    payload = _build_scan_payload([row], None)
    assert len(payload["entry_cards"]) == 1
    assert payload["symbols"]["ETHUSDT"]["status"] == "setup"
    assert payload["symbols"]["ETHUSDT"]["status_label"] == "SETUP"


def test_the_telegram_card_checks_a_setup_it_lists(monkeypatch):
    text, _kb = _drive_batch(monkeypatch, _engine())
    assert "Score: \u2705" in text
    assert "Score: \u26a0" not in text and "Score: \u274c" not in text


def test_the_png_card_colours_a_scan_by_the_same_floor():
    from bot.formatters import signal_card as card
    floor = int(round(SETUP_SCORE_FLOOR * 100))
    assert card.score_colour(floor, setup_floor=SETUP_SCORE_FLOOR) == card._GREEN
    assert card.score_colour(floor - 1, setup_floor=SETUP_SCORE_FLOOR) != card._GREEN
    # A card with no floor of its own (a strategy's setups) keeps its scale.
    assert card.score_colour(74) == card._YELLOW and card.score_colour(75) == card._GREEN


# ── M4: the regime is continuous and monotone ───────────────────────────


def _regime(rsi, side):
    btc = _r("BTC/USDT", price=90_000.0, rsi=rsi, dir=side, atr=900.0)
    return _build_scan_payload([btc], None)["regime"]


def test_the_btc_regime_score_is_clip_rsi_minus_50_over_30():
    prev = None
    for tenth in range(0, 1001, 5):
        rsi = tenth / 10.0
        got = _regime(rsi, "LONG")["score"]
        want = max(-1.0, min(1.0, (rsi - 50.0) / 30.0))
        assert got == pytest.approx(want), rsi
        if prev is not None:
            assert got >= prev, "not monotone"
            assert got - prev <= 0.5 / 30.0 + 1e-9, "a jump"
        prev = got


def test_the_label_is_the_third_of_the_scale_and_the_side():
    assert _regime(60.0, "LONG")["label"] == "BULLISH"       # g = 1/3 exactly
    assert _regime(59.9, "LONG")["label"] == "NEUTRAL"
    assert _regime(70.0, "SHORT")["label"] == "NEUTRAL"      # strong RSI, other side
    assert _regime(40.0, "SHORT")["label"] == "BEARISH"
    assert _regime(40.1, "SHORT")["label"] == "NEUTRAL"
    assert _regime(30.0, "LONG")["label"] == "NEUTRAL"


# ── M4: the R:R badge reads the ratio after fees ────────────────────────


def _badge(costed):
    got = sgs.card_gate_badges(direction="LONG", score=0.7, costed=costed,
                               htf_trend="bullish", symbol="ETH/USDT")
    return next(b for b in got if b["gate"] == sgs.RISK_REWARD)


def test_the_badge_passes_on_the_ratio_after_fees():
    ok = tc.net_reward_risk(100.0, 98.0, 104.0, order_type="limit")    # 2.0 -> ~1.88
    b = _badge(ok)
    assert b["state"] == sgs.PASS
    assert "after fees" in b["note"] and f"{ok.net:.2f}" in b["note"]


def test_under_the_minimum_after_fees_only_needs_your_ok():
    """1.53 before fees clears the 1.5 the paper gate reads; ~1.43 after
    them does not. The gate would not refuse it, so the badge must not say
    it would: `soft` is "needs your OK", `fail` is "blocked by your rule"."""
    thin = tc.net_reward_risk(100.0, 98.0, 103.06, order_type="limit")
    assert thin.gross >= 1.5 > thin.net
    b = _badge(thin)
    assert b["state"] == sgs.SOFT
    assert f"{thin.gross:.2f}" in b["note"] and f"{thin.net:.2f}" in b["note"]


def test_under_the_minimum_before_fees_fails_as_the_gate_does():
    poor = tc.net_reward_risk(100.0, 98.0, 102.4, order_type="limit")
    assert poor.gross < 1.5
    assert _badge(poor)["state"] == sgs.FAIL


def test_a_target_inside_the_fees_and_an_unread_ratio_are_said():
    losing = tc.net_reward_risk(100.0, 99.99, 100.02, order_type="limit")
    assert losing.fee_losing and losing.gross >= 1.5
    b = _badge(losing)
    assert b["state"] == sgs.SOFT and "does not cover the fees" in b["note"]
    assert _badge(None)["state"] == sgs.UNREAD


def test_the_card_badges_the_ratio_it_prints_after_fees():
    (card,) = _build_scan_payload([_r()], None)["entry_cards"]
    b = next(g for g in card["gates"] if g["gate"] == "RISK_REWARD")
    assert f"{card['net_rr']:.2f}" in b["note"]


# ── M4: one leverage, and R on the card ─────────────────────────────────


def test_the_margin_placeholder_reads_the_configured_leverage():
    (card,) = _build_scan_payload([_r()], None)["entry_cards"]
    lev = float(CONFIG.exchange.default_leverage)
    assert float(card["margin"]) == pytest.approx(round(100.0 / lev, 2))


def test_the_telegram_card_states_its_leverage_once_and_prints_r(monkeypatch):
    text, _kb = _drive_batch(monkeypatch, _engine())
    lev = CONFIG.exchange.default_leverage
    import re
    assert len(re.findall(r"(?<![\d.])%sx" % re.escape(f"{lev:g}"), text)) == 1, text
    tp = next(ln for ln in text.splitlines() if ln.strip().startswith("TP:"))
    sl = next(ln for ln in text.splitlines() if ln.strip().startswith("SL:"))
    assert "-1.0R" in sl
    m = re.search(r"\+(\d+\.\d\d)R", tp)
    assert m and float(m.group(1)) >= 1.5


# ── V4: three cards a side ──────────────────────────────────────────────


def test_a_side_is_capped_at_three_and_the_other_side_keeps_its_rows():
    rows = [_r(f"L{i}/USDT", score=0.9 - i / 100) for i in range(5)]
    rows += [_r(f"S{i}/USDT", dir="SHORT", rsi=45.0, score=0.7 - i / 100) for i in range(2)]
    kept, capped = cap_same_direction(rows)
    assert [r["sym"] for r in kept] == ["L0/USDT", "L1/USDT", "L2/USDT", "S0/USDT", "S1/USDT"]
    assert capped == {"LONG": 2, "SHORT": 0}
    assert "2 more LONG" in direction_cap_note(capped)
    assert direction_cap_note({"LONG": 0, "SHORT": 0}) == ""


def test_the_cap_is_configurable(scan_cfg):
    assert CONFIG.scan.max_same_direction == 3
    scan_cfg(max_same_direction=1)
    rows = [_r(f"L{i}/USDT") for i in range(3)]
    kept, capped = cap_same_direction(rows)
    assert len(kept) == 1 and capped["LONG"] == 2


def test_the_website_cards_are_capped_and_counted():
    rows = [_r(f"L{i}/USDT", score=0.9 - i / 100) for i in range(6)]
    payload = _build_scan_payload(rows, None)
    assert len(payload["entry_cards"]) == 3
    read = payload["entry_cards_read"]
    assert read["direction_capped"] == 3 and read["same_direction_max"] == 3


def _drive(monkeypatch, universe):
    """`_drive_batch` over a universe of several symbols (each reads the same
    uptrend, so each is a LONG setup)."""
    return _drive_batch(monkeypatch, _engine(), universe=universe)


def test_the_telegram_batch_is_capped_and_says_so(monkeypatch):
    text, _kb = _drive(monkeypatch, [f"X{i}/USDT" for i in range(5)])
    listed = [ln for ln in text.splitlines() if ln.startswith("<b>#")]
    assert len(listed) == 3, listed
    assert "2 more LONG" in text


def test_the_cap_does_not_unblock_a_counter_trend_row(scan_cfg):
    """The cap only removes rows. A row against its 4h trend is still
    refused by the trend filter when it is on, and its card still carries
    the MTF badge that would refuse it at the tap, hard by default."""
    assert sgs.gate_mode(sgs.MTF_ALIGNMENT) == sgs.HARD_MODE
    scan_cfg(trend_align_enabled=True)
    rows = [_r(f"L{i}/USDT") for i in range(4)] + [_r("C/USDT", dir="SHORT", rsi=45.0)]
    eligible, dropped = split_setups(rows)
    kept, _capped = cap_same_direction(eligible)
    assert "C/USDT" not in [r["sym"] for r in kept] and dropped["trend"] == 1


# ── M5: which path scored the row ───────────────────────────────────────


class _Ex:
    async def fetch_ohlcv(self, sym, tf, limit=100):
        return _uptrend()[-limit:]


def test_a_row_says_the_fallback_scored_it_and_why():
    row = asyncio.run(scan_skill._scan_symbol(_Ex(), "SOL/USDT", None))
    assert row["scored_by"] == "fallback" and row["fallback_reason"] == "no_analyzer"


def test_a_row_the_analyzer_scored_says_so():
    class _A:
        async def scan_read(self, sig, ohlcv):
            return {"direction": "LONG", "score": 0.61, "regime": "trend"}
    row = asyncio.run(scan_skill._scan_symbol(_Ex(), "SOL/USDT", _A()))
    assert row["scored_by"] == "analyzer" and row.get("fallback_reason") is None
    assert row["score"] == pytest.approx(0.61)


def test_an_analyzer_that_raises_is_a_counted_fallback_not_a_silent_one(caplog):
    class _Boom:
        async def scan_read(self, sig, ohlcv):
            raise RuntimeError("secret token abc123")
    before = dict(scan_skill.SCORING_TALLY)
    with caplog.at_level("DEBUG", logger=scan_skill.log.name):
        row = asyncio.run(scan_skill._scan_symbol(_Ex(), "SOL/USDT", _Boom()))
    assert row["scored_by"] == "fallback" and row["fallback_reason"] == "analyzer_raised"
    assert "RuntimeError" in caplog.text and "abc123" not in caplog.text
    assert scan_skill.SCORING_TALLY["fallback"] == before.get("fallback", 0) + 1


def test_an_empty_analyzer_read_is_a_fallback_too():
    class _Empty:
        async def scan_read(self, sig, ohlcv):
            return {"direction": None}
    row = asyncio.run(scan_skill._scan_symbol(_Ex(), "SOL/USDT", _Empty()))
    assert (row["scored_by"], row["fallback_reason"]) == ("fallback", "no_direction")


def test_a_scan_counts_its_scoring_paths():
    rows = [_r("A/USDT", scored_by="analyzer"), _r("B/USDT", scored_by="fallback"),
            _r("C/USDT", scored_by="fallback"), _r("D/USDT")]
    got = _build_scan_payload(rows, None)["entry_cards_read"]["scored_by"]
    assert got == {"analyzer": 1, "fallback": 2, "unrecorded": 1}
    assert scan_skill.scoring_note(got).startswith("\n\n<i>2 of 4")
    assert scan_skill.scoring_note({"analyzer": 3, "fallback": 0, "unrecorded": 0}) == ""
