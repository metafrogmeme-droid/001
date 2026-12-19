"""Which scan rows become cards: the score floor, the RSI limit, the trend.

Four rules stand between a scanned row and a card, and each is driven here
through `_build_scan_payload` (the website's card) as well as its own
function:

* the setup score floor is 0.55, read from config and held to 0.55-0.60;
* no LONG card above RSI(4h) 70 and no SHORT card below 30;
* with ``SCAN_TREND_ALIGN_ENABLED`` a row against its own 4h trend gets none;
* a row a filter drops is COUNTED (`entry_cards_read`), never just missing.

A row whose RSI or trend was not read is not refused for it: an unread RSI
is not an overbought one.
"""
from __future__ import annotations

import dataclasses

import pytest

from bot.config import CONFIG
from bot.skills import scan_skill
from bot.skills.scan_skill import (
    FILTER_RSI,
    FILTER_TREND,
    SETUP_SCORE_FLOOR,
    _build_scan_payload,
    filter_note,
    row_levels,
    row_trend,
    setup_refusal,
    split_setups,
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
        new_scan = dataclasses.replace(CONFIG.scan, **kw)
        object.__setattr__(CONFIG, "scan", new_scan)
        return new_scan

    yield _set
    object.__setattr__(CONFIG, "scan", old)


# ── the floor ───────────────────────────────────────────────────────────


def test_the_setup_floor_is_055_by_default():
    assert SETUP_SCORE_FLOOR == 0.55 == CONFIG.scan.setup_score_floor


@pytest.mark.parametrize("score,carded", [(0.54, False), (0.55, True), (0.56, True),
                                          (0.40, False), (0.45, False)])
def test_a_row_needs_the_floor_to_get_a_card(score, carded):
    p = _build_scan_payload([_r(score=score)], None)
    assert bool(p["entry_cards"]) is carded
    assert p["entry_cards_read"]["floor"] == 0.55


@pytest.mark.parametrize("raw,want", [("0.40", 0.55), ("0.55", 0.55), ("0.58", 0.58),
                                      ("0.60", 0.6), ("0.75", 0.6)])
def test_the_floor_is_configurable_only_inside_055_to_060(raw, want):
    """Read in a fresh interpreter (an import-time default; no reload)."""
    from tests._env_subprocess import run_py

    out = run_py("from bot.config import CONFIG; print(CONFIG.scan.setup_score_floor)",
                 {"SCAN_SETUP_SCORE_FLOOR": raw})
    assert float(out.splitlines()[-1]) == want


def test_the_pullback_and_the_caps_are_env_configurable():
    from tests._env_subprocess import run_py

    out = run_py(
        "from bot.config import CONFIG as C; s = C.scan; "
        "print(s.entry_offset_atr, s.sl_cap_atr, s.sl_cap_pct, s.rsi_long_max, "
        "s.rsi_short_min, s.trend_align_enabled, s.limit_expiry_bar_tied)",
        {"SCAN_ENTRY_OFFSET_ATR": "0.25", "SCAN_SL_CAP_ATR": "2.5", "SCAN_SL_CAP_PCT": "1.5",
         "SCAN_RSI_LONG_MAX": "68", "SCAN_RSI_SHORT_MIN": "32",
         "SCAN_TREND_ALIGN_ENABLED": "true", "SCAN_LIMIT_EXPIRY_BAR_TIED": "false"})
    assert out.splitlines()[-1] == "0.25 2.5 1.5 68.0 32.0 True False"


# ── the RSI limit ───────────────────────────────────────────────────────


@pytest.mark.parametrize("side,rsi,refused", [
    ("LONG", 70.0, False), ("LONG", 70.01, True), ("LONG", 85.0, True),
    ("LONG", 25.0, False),                       # an oversold long is not refused
    ("SHORT", 30.0, False), ("SHORT", 29.99, True), ("SHORT", 12.0, True),
    ("SHORT", 80.0, False),                      # an overbought short is not refused
])
def test_no_long_above_70_and_no_short_below_30(side, rsi, refused):
    assert (setup_refusal(_r(dir=side, rsi=rsi)) == FILTER_RSI) is refused


@pytest.mark.parametrize("rsi", [None, float("nan"), "71", True])
def test_an_unread_rsi_refuses_nothing(rsi):
    assert setup_refusal(_r(rsi=rsi)) is None


def test_the_rsi_limits_are_the_configured_ones(scan_cfg):
    cfg = scan_cfg(rsi_long_max=65.0, rsi_short_min=35.0)
    assert setup_refusal(_r(rsi=66.0), cfg) == FILTER_RSI
    assert setup_refusal(_r(dir="SHORT", rsi=34.0), cfg) == FILTER_RSI
    assert setup_refusal(_r(rsi=64.0), cfg) is None


def test_an_overbought_long_gets_no_card_and_is_counted():
    rows = [_r("ETH/USDT", rsi=82.0), _r("SOL/USDT", rsi=60.0),
            _r("XRP/USDT", dir="SHORT", rsi=20.0)]
    p = _build_scan_payload(rows, None)
    assert [c["symbol"] for c in p["entry_cards"]] == ["SOL"]
    read = p["entry_cards_read"]
    assert read["rsi_filtered"] == 2 and read["trend_filtered"] == 0
    assert read["above_floor"] == 3, "the count above the score floor is still the whole count"
    assert p["entry_cards"][0]["rsi"] == 60.0


# ── the optional 4h trend filter ────────────────────────────────────────


def test_the_row_trend_is_read_off_the_rows_own_averages():
    assert row_trend(_r(price=2000, sma20=1950, sma50=1900)) == "bullish"
    assert row_trend(_r(price=1800, sma20=1850, sma50=1900)) == "bearish"
    assert row_trend(_r(price=2000, sma20=1850, sma50=1900)) == ""      # mixed
    assert row_trend(_r(sma50=None)) == ""                              # under 50 bars


def test_the_trend_filter_is_off_by_default_and_refuses_only_a_read_opposition(scan_cfg):
    against = _r(dir="SHORT", rsi=55.0)                 # bullish row, short side
    assert CONFIG.scan.trend_align_enabled is False
    assert setup_refusal(against) is None
    cfg = scan_cfg(trend_align_enabled=True)
    assert setup_refusal(against, cfg) == FILTER_TREND
    assert setup_refusal(_r(), cfg) is None             # with the trend
    assert setup_refusal(_r(dir="SHORT", sma50=None), cfg) is None   # no trend read
    kept, dropped = split_setups([against, _r("SOL/USDT")], cfg)
    assert [r["sym"] for r in kept] == ["SOL/USDT"]
    assert dropped == {FILTER_RSI: 0, FILTER_TREND: 1}
    p = _build_scan_payload([against, _r("SOL/USDT")], None)
    assert p["entry_cards_read"]["trend_filtered"] == 1
    assert [c["symbol"] for c in p["entry_cards"]] == ["SOL"]


def test_the_rsi_refusal_is_the_one_named_when_both_apply(scan_cfg):
    cfg = scan_cfg(trend_align_enabled=True)
    both = _r(price=1800, sma20=1850, sma50=1900, rsi=75.0)      # bearish, overbought long
    assert setup_refusal(both, cfg) == FILTER_RSI


def test_the_note_names_what_was_dropped_and_is_empty_when_nothing_was():
    assert filter_note({FILTER_RSI: 0, FILTER_TREND: 0}) == ""
    note = filter_note({FILTER_RSI: 2, FILTER_TREND: 1})
    assert "2 past the RSI limit" in note and "no long above 70" in note
    assert "1 against their 4h trend" in note


# ── what a card now carries ─────────────────────────────────────────────


def test_a_card_carries_its_offset_its_bases_and_its_limit_deadline():
    r = _r()
    (card,) = _build_scan_payload([r], None)["entry_cards"]
    lv = row_levels(r)
    assert card["entry_offset_atr"] == CONFIG.scan.entry_offset_atr == 0.15
    assert float(card["entry"]) == pytest.approx(2000.0 - 0.15 * 40.0)
    assert float(card["stop_loss"]) == pytest.approx(lv.stop)
    assert float(card["tp1"]) == pytest.approx(lv.tp1)
    assert card["sl_basis"] == lv.sl_basis and card["tp_basis"] == lv.tp_basis
    assert float(card["rr"]) == pytest.approx(lv.rr, abs=0.01)
    assert card["expiry_basis"] == "bar_tied" and card["limit_rests_until"].endswith("UTC")
    assert card["sl_pct"] == pytest.approx(lv.stop_pct, abs=0.01)


def test_a_card_carries_one_badge_per_gate_and_none_claims_an_unread_pass():
    (card,) = _build_scan_payload([_r()], None)["entry_cards"]
    gates = {g["gate"]: g for g in card["gates"]}
    assert list(gates) == ["LIQUIDITY", "MTF_ALIGNMENT", "TAKER_3BAR",
                           "BID_DOMINANCE", "CONFIDENCE", "RISK_REWARD"]
    for g in card["gates"]:
        assert g["state"] in ("pass", "soft", "fail", "unread", "off") and g["note"]
    # Nobody read a book at scan time, so the two book gates say so.
    assert gates["LIQUIDITY"]["state"] == "unread"
    assert gates["BID_DOMINANCE"]["state"] == "unread"
    assert gates["TAKER_3BAR"]["state"] == "unread"
    assert gates["MTF_ALIGNMENT"]["state"] == "pass"       # bullish row, long side
    assert gates["CONFIDENCE"]["state"] == "pass"
    assert gates["RISK_REWARD"]["state"] == "pass"


def test_a_counter_trend_card_shows_the_gate_that_would_refuse_it():
    (card,) = _build_scan_payload([_r(dir="SHORT")], None)["entry_cards"]
    mtf = next(g for g in card["gates"] if g["gate"] == "MTF_ALIGNMENT")
    assert mtf["state"] == "fail" and "opposes SHORT" in mtf["note"]


#: The fields this change adds to a card. `test_no_added_card_field_is_a_size`
#: holds each to a level, a reading or a label.
ADDED_CARD_FIELDS = ("entry_offset_atr", "sl_basis", "tp_basis", "sl_pct", "rsi",
                     "limit_rests_until", "expiry_basis", "gates")


def test_no_added_card_field_is_a_size():
    """A public card carries levels and readings, never a size. The fields
    added here are an ATR multiple, two labels, a percent, an RSI, a UTC
    time and the gate badges."""
    import re
    (card,) = _build_scan_payload([_r()], None)["entry_cards"]
    assert set(ADDED_CARD_FIELDS) <= set(card)
    sized = re.compile(r"(contracts|quantity|qty|size|notional|margin|usd)", re.I)
    assert [k for k in ADDED_CARD_FIELDS if sized.search(k)] == []
    for g in card["gates"]:
        assert set(g) == {"gate", "state", "note"}
        assert "$" not in g["note"] and not sized.search(g["note"])


def test_the_card_levels_are_not_a_constant_ratio():
    """Two rows with different structure get different R:R, and neither is
    the old constant (2.5 ATR stop, 3.0 ATR target = 1.2; card said 1.5)."""
    flat = _r(price=100.0, atr=0.5, sma20=None, sma50=None)
    bars_hi = tuple(100.0 + 0.1 * i for i in range(20)) + (104.0,)
    bars_lo = tuple(99.0 + 0.1 * i for i in range(20)) + (99.6,)
    shaped = _r("SOL/USDT", price=100.0, atr=0.5, sma20=None, sma50=None,
                bar_highs=bars_hi, bar_lows=bars_lo)
    cards = _build_scan_payload([flat, shaped], None)["entry_cards"]
    rrs = [float(c["rr"]) for c in cards]
    assert len(set(rrs)) == 2, rrs
    assert all(rr >= 1.5 for rr in rrs)
    assert {c["tp_basis"] for c in cards} == {"r_multiple", "structure"}


def test_the_telegram_batch_and_the_website_card_use_one_floor_and_one_helper():
    """Both card sites and the button's idea read `row_levels`, and no site
    spells a level multiple or the floor as a literal again."""
    import ast
    import inspect

    from tests.source_scan import code_only

    src = inspect.getsource(scan_skill)
    code = code_only(src)
    assert code.count("row_levels(") >= 3          # def + payload + batch
    tree = ast.parse(src)

    def floats(name):
        fn = next(n for n in ast.walk(tree)
                  if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name)
        return {n.value for n in ast.walk(fn)
                if isinstance(n, ast.Constant) and isinstance(n.value, float)}

    # The old level literals: a 0.3 ATR pullback and a 2.5 ATR stop.
    for name in ("_build_scan_payload", "_scan_batch", "scan_row_idea"):
        assert not floats(name) & {0.3, 2.5}, (name, floats(name) & {0.3, 2.5})
    # And the 0.4 floor `_scan_batch` spelled a second time. (The payload's
    # own 0.4 is the ALERT grade of its symbols table, a different thing.)
    for name in ("_scan_batch", "scan_row_idea"):
        assert 0.4 not in floats(name), name
