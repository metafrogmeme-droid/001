"""The v2.1 90m signal card: Marketing's locked look, drawn from the snapshot.

Driven through ``tests/png_text.py``: every string the card draws, with its
fill, read on the way into ``ImageDraw.text``. The snapshot is the website
contract fixture (``tests/fixtures/v21_90m/web_snapshot.json``), one reading
by the real feed that holds every row state: a fresh flip, a stale side, a
flip the chop gate holds, one that waits for the next bar, and a pair that
could not be read. Its record is the measured stats fixture.
"""
from __future__ import annotations

import copy
import io
import json
import re
from pathlib import Path

import pytest

# Pillow is pinned in requirements.lock: a missing one is a broken
# environment, so this import fails the file rather than skipping it
# (tests/dep_policy.py).
from PIL import Image

from bot.core.v21_90m import cards
from bot.core.v21_90m.signal import STATE_FRESH, STATE_HELD, STATE_STALE, STATE_WAITS
from bot.core.v21_90m.stats import read_record
from bot.formatters import rc_card_kit as kit
from bot.formatters import v21_strategy_card as card
from tests.png_text import drawn, strings

REPO = Path(__file__).resolve().parent.parent
FIXTURE = REPO / "tests" / "fixtures" / "v21_90m" / "web_snapshot.json"
LAYOUTS = {"A": (1080, 1350), "B": (1080, 1080)}
TWO_MB = 2 * 1024 * 1024


def snapshot() -> dict:
    return copy.deepcopy(json.loads(FIXTURE.read_text(encoding="utf-8"))["snapshot"])


def first(snap: dict, state: str) -> str:
    return next(r["symbol"] for r in snap["rows"] if r.get("signal_state") == state)


def unread(snap: dict) -> str:
    return next(r["symbol"] for r in snap["rows"] if r.get("state") != "read")


def data_for(state: str, snap: dict | None = None, *, side: str | None = None) -> dict:
    snap = snap or snapshot()
    symbol = first(snap, state)
    if side is not None:
        row = next(r for r in snap["rows"] if r["symbol"] == symbol)
        row["side"] = side
    data = card.card_data(snap, symbol, snap["now_ms"])
    assert data is not None
    return data


def pending_snapshot(tmp_path) -> dict:
    snap = snapshot()
    snap["record"] = read_record(snap["now_ms"], tmp_path / "none.json")
    return snap


def fill_of(rows, text):
    hits = [fill for drawn_text, fill in rows if drawn_text == text]
    assert len(hits) == 1, f"{text!r} drawn {len(hits)} times"
    return hits[0]


def rgb(fill) -> tuple:
    return tuple(fill[:3])


# --- the picture ------------------------------------------------------------------


@pytest.mark.parametrize("layout", sorted(LAYOUTS))
@pytest.mark.parametrize("state", [STATE_FRESH, STATE_STALE, STATE_HELD, STATE_WAITS])
def test_each_layout_is_its_size_and_under_two_megabytes(layout, state):
    png = card.render_v21_card(data_for(state), layout)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    assert len(png) < TWO_MB
    with Image.open(io.BytesIO(png)) as im:
        assert im.size == LAYOUTS[layout]


def test_an_unknown_layout_is_refused():
    with pytest.raises(ValueError):
        card.render_v21_card(data_for(STATE_FRESH), "C")


def test_without_pillow_the_card_is_empty_and_the_caller_sends_text(monkeypatch):
    monkeypatch.setattr(card, "pillow_available", lambda: False)
    assert card.render_v21_card(data_for(STATE_FRESH), "A") == b""


def test_a_pair_that_was_not_read_has_no_card():
    snap = snapshot()
    assert card.card_data(snap, unread(snap), snap["now_ms"]) is None


# --- what every card says ---------------------------------------------------------


@pytest.mark.parametrize("layout", sorted(LAYOUTS))
@pytest.mark.parametrize("state", [STATE_FRESH, STATE_STALE, STATE_HELD, STATE_WAITS])
def test_every_card_carries_the_footer_the_badge_and_the_name(layout, state):
    said = strings(card.render_v21_card, data_for(state), layout)
    assert said.count(cards.SHADOW_FOOTER) == 1
    assert said.count(cards.BADGE) == 1
    assert said.count(cards.SIGNAL_NAME) == 1
    assert "RUNECLAW" in said
    joined = "\n".join(said)
    # The template's own mockup words never ride along.
    for word in ("Mockup", "Paper test", "hit rate", "Chart-Pattern"):
        assert word.lower() not in joined.lower()


@pytest.mark.parametrize("layout", sorted(LAYOUTS))
def test_the_footer_names_the_close_it_was_read_on(layout):
    data = data_for(STATE_FRESH)
    said = strings(card.render_v21_card, data, layout)
    assert f"RUNECLAW · V2.1 90M · 15M CLOSE {cards.clock_text(data['as_of_ms'])}" in said


@pytest.mark.parametrize("layout", sorted(LAYOUTS))
def test_the_badge_is_amber(layout):
    rows = drawn(card.render_v21_card, data_for(STATE_FRESH), layout)
    assert rgb(fill_of(rows, cards.BADGE)) == kit.AMBER


# --- the side and its colour ------------------------------------------------------


@pytest.mark.parametrize("layout", sorted(LAYOUTS))
@pytest.mark.parametrize("side, word, colour", [("long", "LONG", kit.LONG), ("short", "SHORT", kit.SHORT)])
def test_the_direction_is_green_for_long_and_red_for_short(layout, side, word, colour):
    rows = drawn(card.render_v21_card, data_for(STATE_FRESH, side=side), layout)
    assert rgb(fill_of(rows, word)) == colour


def test_the_direction_box_is_tinted_in_the_sides_colour_in_the_pixels():
    """Colour is a claim: read it out of the picture, not only the fill handed in."""
    for side, colour in (("long", kit.LONG), ("short", kit.SHORT)):
        png = card.render_v21_card(data_for(STATE_FRESH, side=side), "A")
        with Image.open(io.BytesIO(png)) as im:
            box = card.LAYOUT_A["direction_box"]
            region = im.convert("RGB").crop(tuple(v * kit.S for v in box))
            hits = sum(count for count, p in region.getcolors(maxcolors=1 << 20)
                       if all(abs(a - b) < 40 for a, b in zip(p, colour)))
        assert hits > 200, f"{side}: the direction box is not drawn in {colour}"


# --- the states -------------------------------------------------------------------


@pytest.mark.parametrize("layout", sorted(LAYOUTS))
def test_a_fresh_card_says_until_when_and_draws_the_levels(layout):
    data = data_for(STATE_FRESH)
    said = strings(card.render_v21_card, data, layout)
    assert f"FRESH until {cards.clock_text(data['fresh_until_ms'])}" in said
    for chip in card.level_chips(data):
        assert chip in said
    assert data["labels"]["stop_r"] in said
    assert data["labels"]["tp1_r"] in said


@pytest.mark.parametrize("layout", sorted(LAYOUTS))
@pytest.mark.parametrize("state, chip", [
    (STATE_STALE, "STALE · close-only"),
    (STATE_HELD, "HELD · chop gate"),
    (STATE_WAITS, "WAITS · next 90m bar"),
])
def test_a_card_that_is_not_an_entry_never_looks_like_one(layout, state, chip):
    data = data_for(state)
    rows = drawn(card.render_v21_card, data, layout)
    said = [text for text, _ in rows]
    assert chip in said
    assert not any(text.startswith("FRESH") for text in said)
    assert card.level_chips(data) == []
    # The entry tile says there is none, and says it in a colour that is not cyan.
    entry = card.entry_value(data)
    assert entry.startswith("none")
    assert rgb(fill_of(rows, entry)) != kit.CYAN_SOFT


def test_a_fresh_flip_read_after_its_reading_stopped_being_current_is_not_offered():
    snap = snapshot()
    symbol = first(snap, STATE_FRESH)
    late = snap["fresh_until_ms"] + 1
    row = next(r for r in snap["rows"] if r["symbol"] == symbol)
    row["fresh_until_ms"] = late + 10 * 60 * 1000  # the row's own window would still be open
    data = card.card_data(snap, symbol, late)
    assert data["state"] == STATE_STALE
    assert card.level_chips(data) == []


@pytest.mark.parametrize("layout", sorted(LAYOUTS))
def test_the_gate_tag_is_amber_when_it_holds_and_teal_when_it_passes(layout):
    held = data_for(STATE_HELD)
    passed = data_for(STATE_FRESH)
    assert held["gate_pass"] is False and passed["gate_pass"] is True
    assert rgb(fill_of(drawn(card.render_v21_card, held, layout), held["gate"])) == kit.AMBER
    assert rgb(fill_of(drawn(card.render_v21_card, passed, layout), passed["gate"])) == kit.TEAL_TEXT


def test_the_gate_and_the_multiplier_are_the_rows_own():
    snap = snapshot()
    symbol = first(snap, STATE_HELD)
    row = next(r for r in snap["rows"] if r["symbol"] == symbol)
    data = card.card_data(snap, symbol, snap["now_ms"])
    assert row["slope"] in data["gate"]
    assert snap["recipe"]["labels"]["gate"] in data["gate"]
    assert data["multiplier"] == f"x{row['trend_multiplier']}"


# --- the shadow record ------------------------------------------------------------


@pytest.mark.parametrize("layout", sorted(LAYOUTS))
def test_a_read_record_shows_both_windows_with_n_and_dates(layout):
    snap = snapshot()
    data = data_for(STATE_FRESH, snap)
    said = "\n".join(strings(card.render_v21_card, data, layout))
    by_id = {w["id"]: w for w in snap["record"]["windows"]}
    assert len(snap["record"]["shown"]) == 2
    for window_id in snap["record"]["shown"]:
        window = by_id[window_id]
        assert f"PF {window['profit_factor']}" in said
        assert f"n {window['closed_trades']}" in said
        assert cards.span_text(window["from_ms"], window["to_ms"]) in said
    hidden = [w for w in snap["record"]["windows"] if w["id"] not in snap["record"]["shown"]]
    for window in hidden:
        assert f"PF {window['profit_factor']}" not in said


@pytest.mark.parametrize("layout", sorted(LAYOUTS))
def test_a_pending_record_prints_no_figure(layout, tmp_path):
    snap = pending_snapshot(tmp_path)
    symbol = first(snap, STATE_FRESH)
    said = "\n".join(strings(card.render_v21_card, card.card_data(snap, symbol, snap["now_ms"]), layout))
    assert "Shadow record: pending" in said
    assert "PF " not in said
    # No return figure (a signed percent) and no count: never a 0% for a record nobody read.
    assert not re.search(r"[+\-\u2212]\d[\d.]*%", said)
    assert not re.search(r"\bn \d", said)


def test_a_record_with_only_one_window_on_show_prints_no_figure():
    """Showing only the favourable window is the defect the contract names."""
    snap = snapshot()
    snap["record"]["shown"] = snap["record"]["shown"][:1]
    data = card.card_data(snap, first(snap, STATE_FRESH), snap["now_ms"])
    said = "\n".join(strings(card.render_v21_card, data, "A"))
    assert "PF " not in said
    assert "Shadow record: pending" in said


# --- no price ---------------------------------------------------------------------


@pytest.mark.parametrize("layout", sorted(LAYOUTS))
@pytest.mark.parametrize("state", [STATE_FRESH, STATE_STALE])
def test_the_card_draws_no_price_and_no_chart_value(layout, state):
    snap = snapshot()
    symbol = first(snap, state)
    data = card.card_data(snap, symbol, snap["now_ms"])
    said = "\n".join(strings(card.render_v21_card, data, layout))
    chart = snap["charts"][symbol]
    values = {v for bar in chart["bars_r"] for v in bar[1:]} | set(chart["trail_r"])
    assert not [v for v in values if v in said and v not in ("0.0000",)]
    assert "$" not in said and "USD " not in said


def test_a_card_whose_chart_was_not_handed_in_says_so():
    snap = snapshot()
    symbol = first(snap, STATE_FRESH)
    del snap["charts"][symbol]
    said = strings(card.render_v21_card, card.card_data(snap, symbol, snap["now_ms"]), "A")
    assert card.NO_CHART in said


# --- the kit ----------------------------------------------------------------------


def test_the_brand_fonts_and_their_licences_are_vendored():
    folder = REPO / "bot" / "formatters" / "fonts"
    for name in kit.BRAND_FONT_FILES.values():
        assert (folder / name).is_file(), name
    for licence in ("OFL-Orbitron.txt", "OFL-ChakraPetch.txt", "OFL-JetBrainsMono.txt"):
        text = (folder / licence).read_text(encoding="utf-8")
        assert "SIL OPEN FONT LICENSE" in text.upper()


@pytest.mark.parametrize("family, weight, name", [
    ("orbitron", 700, "Orbitron"),
    ("chakra", 600, "Chakra Petch"),
    ("mono", 600, "JetBrains Mono"),
])
def test_the_brand_font_loads_the_named_family(family, weight, name):
    font = kit.brand_font(family, 12, weight)
    assert font.getname()[0] == name


def test_a_variable_font_is_set_to_the_weight_asked_for():
    bold = kit.brand_font("orbitron", 20, 700)
    regular = kit.brand_font("orbitron", 20, 400)
    assert bold is not regular
    # Orbitron keeps its advance widths across weights; the ink is what grows.
    assert sum(bold.getmask("RUNECLAW")) > sum(regular.getmask("RUNECLAW")) * 1.2


def test_an_unknown_family_is_refused():
    with pytest.raises(ValueError):
        kit.brand_font("comic", 12, 400)
