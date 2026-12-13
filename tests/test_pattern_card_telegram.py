"""The Telegram pattern card: both layouts, long and short, pending and measured.

Golden geometry and golden strings, read through ``tests/png_text.py`` (every
string the card draws, with its fill). What each test pins:

* the canvas is the design's size (A 1080x1350, B 1080x1080), a PNG, < 2 MB;
* the amber badge says "PAPER SIGNAL — not a trade call" and the footer
  carries the 4h close and "Paper test · not financial advice";
* targets print as +R, the stop as -1.0R (U+2212), the entry as "E";
* LONG is drawn in the long green and SHORT in the short red;
* until the gate passes the tile says "Hit rate: pending paper replay" with
  no percentage and no n, and never "0%";
* once measured it says "<pct>% · n=<count> paper trades";
* no coin price, and no digit string that is not an R multiple, a count, a
  percentage or the UTC close, appears anywhere on the card.
"""
from __future__ import annotations

import io
import json
import re
from pathlib import Path

import pytest

PIL = pytest.importorskip("PIL")
from PIL import Image  # noqa: E402

from bot.formatters import pattern_card  # noqa: E402
from bot.patterns import view  # noqa: E402
from tests.png_text import drawn  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "patterns"
FONTS = ROOT / "bot" / "formatters" / "fonts"

LONG_GREEN = (53, 224, 168)
SHORT_RED = (255, 107, 129)
STOP_RED = (255, 93, 115)
AMBER = (245, 196, 81)
SIZES = {"A": (1080, 1350), "B": (1080, 1080)}


def _signals():
    return json.loads((FIXTURES / "signals.valid.json").read_text())["signals"]


def _sig(sid: str):
    for s in _signals():
        if s["id"] == sid:
            return s
    raise AssertionError(sid)


LONG_ID = "pat-20261213T1200Z-btc-flag"
SHORT_ID = "pat-20261213T0800Z-eth-hs"


def _measured_trades(pattern: str, direction: str, hits: int, misses: int):
    rows = []
    t0 = 1797120000000
    for i in range(hits + misses):
        rows.append({"signal_id": f"t-{pattern}-{i}", "pattern": pattern, "direction": direction,
                     "symbol": "BTC/USDT", "opened_ts": t0 + i * 3600000,
                     "closed_ts": t0 + i * 3600000 + 1800000,
                     "outcome": "tp1" if i < hits else "stop",
                     "net_r": 1.1 if i < hits else -1.05})
    return rows


def _card(sid: str, *, measured: bool = False, volume: bool = True):
    sig = dict(_sig(sid))
    sig["volume_confirmed"] = volume
    if measured:
        trades = _measured_trades(sig["pattern"], sig["direction"], 17, 13)
        return view.card_view(sig, gate_status="passed", trades=trades, results_state="ok")
    return view.card_view(sig, gate_status="pending", trades=(), results_state="absent")


def _rows(card, layout):
    return drawn(pattern_card.render_pattern_card, card, layout=layout)


def _texts(rows):
    return [t for t, _ in rows]


def _upper(rows):
    return [t.upper() for t in _texts(rows)]


def _fill(rows, needle):
    for text, fill in rows:
        if text == needle:
            return tuple(fill[:3])
    raise AssertionError(f"{needle!r} not drawn; drew {_texts(rows)!r}")


CASES = [(layout, sid) for layout in ("A", "B") for sid in (LONG_ID, SHORT_ID)]


@pytest.mark.parametrize("layout,sid", CASES)
def test_the_card_is_the_designs_size_and_a_small_png(layout, sid):
    png = pattern_card.render_pattern_card(_card(sid), layout=layout)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    assert len(png) < 2 * 1024 * 1024
    with Image.open(io.BytesIO(png)) as im:
        assert im.size == SIZES[layout]


@pytest.mark.parametrize("layout,sid", CASES)
def test_badge_footer_and_caption_say_paper(layout, sid):
    card = _card(sid)
    up = _upper(_rows(card, layout))
    assert "PAPER SIGNAL — NOT A TRADE CALL" in up
    assert "PAPER TEST · NOT FINANCIAL ADVICE" in up
    assert card["footer_right"] == "Paper test · not financial advice"
    sig = _sig(sid)
    assert card["footer_left"] == f"RUNECLAW · PAPER SIGNAL · 4H CLOSE {view.utc_text(sig['decision_close_ts'])}"
    assert card["footer_left"].upper() in up
    assert card["caption"] == f"DETECTED · {card['name'].upper()} · {sig['symbol']} 4H"
    assert card["caption"] in up
    # The old mockup wording is gone.
    assert not any("MOCKUP" in t for t in up)


def test_the_badge_reads_exactly_as_the_brief_says():
    assert view.BADGE == "PAPER SIGNAL — not a trade call"
    assert view.footer_left(1797163200000) == "RUNECLAW · PAPER SIGNAL · 4H CLOSE 2026-12-13 12:00 UTC"


@pytest.mark.parametrize("layout,sid", CASES)
def test_levels_are_r_multiples_targets_plus_stop_minus_one(layout, sid):
    card = _card(sid)
    rows = _rows(card, layout)
    texts = _texts(rows)
    sig = _sig(sid)
    for r in sig["targets_r"]:
        plus = "+" + f"{r:.1f}" + "R"
        assert plus in texts, plus
        assert _fill(rows, plus) == LONG_GREEN
    assert "−1.0R" in texts
    assert _fill(rows, "−1.0R") == STOP_RED
    assert "E" in texts
    # The chart's chips carry the same multiples.
    assert any(t.startswith("STOP ") and t.endswith("−1.0R") for t in texts)
    assert "ENTRY E" in texts


@pytest.mark.parametrize("layout", ["A", "B"])
def test_long_is_green_and_short_is_red(layout):
    rows_long = _rows(_card(LONG_ID), layout)
    rows_short = _rows(_card(SHORT_ID), layout)
    assert _fill(rows_long, "LONG") == LONG_GREEN
    assert _fill(rows_short, "SHORT") == SHORT_RED
    assert "SHORT" not in _texts(rows_long)
    assert "LONG" not in _texts(rows_short)


@pytest.mark.parametrize("layout,sid", CASES)
def test_until_the_gate_passes_the_tile_says_pending_with_no_figure(layout, sid):
    rows = _rows(_card(sid), layout)
    up = _upper(rows)
    assert "HIT RATE: PENDING PAPER REPLAY" in up
    joined = "\n".join(_texts(rows))
    assert "%" not in joined
    assert "n=" not in joined
    assert "0%" not in joined


@pytest.mark.parametrize("layout,sid", CASES)
def test_a_measured_tile_shows_pct_and_n(layout, sid):
    card = _card(sid, measured=True)
    assert card["hit"]["text"] == "57% · n=30 paper trades"
    texts = _texts(_rows(card, layout))
    assert "57%" in texts
    assert "n=30 paper trades" in texts
    assert "MEASURED HIT RATE" in [t.upper() for t in texts]


def test_twenty_nine_trades_is_not_a_percentage():
    sig = _sig(LONG_ID)
    trades = _measured_trades(sig["pattern"], sig["direction"], 20, 9)
    card = view.card_view(sig, gate_status="passed", trades=trades, results_state="ok")
    texts = _texts(_rows(card, "A"))
    assert not any("%" in t for t in texts)
    assert any("too few trades to judge" in t.lower() for t in texts)


@pytest.mark.parametrize("layout", ["A", "B"])
def test_volume_not_confirmed_is_amber_and_says_so(layout):
    rows = _rows(_card(LONG_ID, volume=False), layout)
    assert _fill(rows, "Volume not confirmed") == AMBER
    assert "VOLUME NOT CONFIRMED" in _texts(rows)
    rows_ok = _rows(_card(LONG_ID), layout)
    assert "Volume confirmed" in _texts(rows_ok)


_ALLOWED = [
    r"\d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC",  # the 4h close
    r"[+−]\d+\.\dR",                   # an R multiple
    r"\b\d{1,3}%",                           # a measured hit rate
    r"n=\d+",                                # a count
    r"\bTP[123]\b",
    r"\b(?:LOW|HIGH) [123]\b",
    r"\b\d{1,2}[HDW]\b",                     # a timeframe
    r"\bH[14]\b",
]


@pytest.mark.parametrize("layout,sid", CASES)
def test_no_price_or_unexplained_number_is_drawn(layout, sid):
    for card in (_card(sid), _card(sid, measured=True)):
        rows = _rows(card, layout)
        for text in _texts(rows):
            rest = text
            for pat in _ALLOWED:
                rest = re.sub(pat, " ", rest)
            assert not re.search(r"\d", rest), (text, rest)
        sig = _sig(sid)
        prices = [sig["entry"], sig["stop"], *sig["targets"]]
        joined = "\n".join(_texts(rows))
        for p in prices:
            assert str(int(p)) not in joined


def test_the_card_model_carries_no_price():
    sig = _sig(LONG_ID)
    card = _card(LONG_ID)
    blob = json.dumps(card)
    for p in [sig["entry"], sig["stop"], *sig["targets"]] + [row[4] for row in sig["candles"]]:
        assert str(p) not in blob
        assert str(int(p)) not in blob
    chart = card["chart"]
    assert chart["entry"] == 0.0 and chart["stop"] == -1.0
    assert chart["targets"] == sig["targets_r"]
    short = _card(SHORT_ID)["chart"]
    assert short["stop"] == 1.0
    assert short["targets"] == [-r for r in _sig(SHORT_ID)["targets_r"]]


def test_the_plain_text_caption_carries_the_same_fields():
    card = _card(SHORT_ID)
    text = view.caption_text(card)
    for needle in (card["badge"], card["name"], card["pair"], "4H", "SHORT", "Entry E",
                   "Stop −1.0R", "TP1 +", card["volume"]["text"],
                   "Hit rate: pending paper replay", card["caption"], card["footer_left"],
                   "Paper test · not financial advice"):
        assert needle in text, needle


def test_every_card_font_ships_with_its_licence():
    pairs = {
        "Orbitron-VariableFont_wght.ttf": "OFL-Orbitron.txt",
        "ChakraPetch-Regular.ttf": "OFL-ChakraPetch.txt",
        "ChakraPetch-Medium.ttf": "OFL-ChakraPetch.txt",
        "ChakraPetch-SemiBold.ttf": "OFL-ChakraPetch.txt",
        "JetBrainsMono-VariableFont_wght.ttf": "OFL-JetBrainsMono.txt",
    }
    for font, licence in pairs.items():
        assert (FONTS / font).is_file(), font
        text = (FONTS / licence).read_text()
        assert "SIL Open Font License" in text
        assert "Version 1.1" in text
    readme = (FONTS / "README.md").read_text()
    for font in pairs:
        assert font in readme


def test_the_card_draws_with_the_vendored_fonts_not_a_fallback():
    for family in ("orbitron", "chakra", "chakra-medium", "chakra-semibold", "mono", "inter"):
        path = pattern_card.font_path(family)
        assert Path(path).parent == FONTS, (family, path)
        assert Path(path).is_file()


def test_the_owl_is_the_websites_own_file():
    assert Path(pattern_card.OWL_PATH).resolve() == (
        ROOT / "app" / "public" / "mascot" / "runeclaw_owl_round.webp").resolve()


def test_a_name_too_long_for_one_line_is_split_not_cut():
    sig = dict(_sig(SHORT_ID))
    sig["direction"] = "long"
    sig["stop"], sig["entry"] = 3130.4, 3183.2
    card = view.card_view(sig, gate_status="pending")
    assert card["name"] == "Inverse Head & Shoulders"
    for layout in ("A", "B"):
        lines, size = pattern_card.fit_name(card["name"].upper(), layout)
        assert len(lines) == 2
        assert " ".join(lines) == "INVERSE HEAD & SHOULDERS"
        assert size >= 20
        texts = _texts(_rows(card, layout))
        for line in lines:
            assert line in texts, (line, texts)
    lines, _ = pattern_card.fit_name("BULL FLAG", "A")
    assert lines == ["BULL FLAG"]


def test_an_unknown_layout_is_refused():
    with pytest.raises(ValueError):
        pattern_card.render_pattern_card(_card(LONG_ID), layout="C")


# ── a pivot label is never drawn across the volume caption ───────────────────

def test_clear_of_moves_a_label_only_when_it_overlaps():
    box = (100.0, 90.0, 200.0, 102.0)
    # Clear of it, above or to the side: unchanged.
    assert pattern_card.clear_of(150.0, 40.0, 70.0, 14, box, 0.0, 600.0) == 150.0
    assert pattern_card.clear_of(260.0, 40.0, 100.0, 14, box, 0.0, 600.0) == 260.0
    # Across its left half: moved left, past it with a margin.
    x = pattern_card.clear_of(120.0, 40.0, 100.0, 14, box, 0.0, 600.0)
    assert x + 20 <= 100 - 6 + 1e-9
    # Across its right half: moved right.
    x = pattern_card.clear_of(190.0, 40.0, 100.0, 14, box, 0.0, 600.0)
    assert x - 20 >= 200 + 6 - 1e-9
    # Never pushed out of the plot.
    assert pattern_card.clear_of(120.0, 40.0, 100.0, 14, box, 90.0, 600.0) == 110.0


def _texts_and_caption(card, layout, monkeypatch):
    """Every centred label and the volume caption, as boxes, from one render."""
    labels, caption = [], []
    orig_center, orig_right = pattern_card._Draw.text_center, pattern_card._Draw.text_right

    def center(self, cx, baseline, text, fill, f):
        w = orig_center(self, cx, baseline, text, fill, f)
        labels.append((text, cx - w / 2, cx + w / 2, baseline, f.size / pattern_card.S))
        return w

    def right(self, r, baseline, text, fill, f):
        w = orig_right(self, r, baseline, text, fill, f)
        if text == card["volume"]["chart_text"]:
            caption.append((r - w, r, baseline, f.size / pattern_card.S))
        return w

    monkeypatch.setattr(pattern_card._Draw, "text_center", center)
    monkeypatch.setattr(pattern_card._Draw, "text_right", right)
    pattern_card.render_pattern_card(card, layout)
    return labels, caption


@pytest.mark.parametrize("layout", ["A", "B"])
@pytest.mark.parametrize("sid", [s["id"] for s in _signals()])
def test_no_pivot_label_crosses_the_volume_caption(sid, layout, monkeypatch):
    card = view.card_view(_sig(sid), gate_status="pending", trades=[], results_state="absent")
    labels, caption = _texts_and_caption(card, layout, monkeypatch)
    assert len(caption) == 1, caption
    cx0, cx1, cb, cs = caption[0]
    pivots = {p["label"] for p in _sig(sid)["pivots"]}
    drawn_pivots = [lb for lb in labels if lb[0] in pivots]
    assert {lb[0] for lb in drawn_pivots} == pivots
    for text, x0, x1, b, size in drawn_pivots:
        apart = x1 < cx0 or x0 > cx1 or b + 2 < cb - cs * 0.8 or b - size * 0.8 > cb + 2
        assert apart, (text, (x0, x1, b), (cx0, cx1, cb))


def test_the_ict_fixture_is_the_case_that_needed_the_move(monkeypatch):
    # The fixture must be able to produce the collision: without the move, the
    # ICT card's "LIQUIDITY GRAB" sits on the caption in layout A.
    monkeypatch.setattr(pattern_card, "clear_of", lambda x, *a, **k: x)
    card = view.card_view(_sig("pat-20261213T0400Z-btc-ict"), gate_status="pending", trades=[],
                          results_state="absent")
    labels, caption = _texts_and_caption(card, "A", monkeypatch)
    cx0, cx1, cb, cs = caption[0]
    lg = next(lb for lb in labels if lb[0] == "LIQUIDITY GRAB")
    assert not (lg[2] < cx0 or lg[1] > cx1 or lg[3] + 2 < cb - cs * 0.8 or lg[3] - lg[4] * 0.8 > cb + 2)
