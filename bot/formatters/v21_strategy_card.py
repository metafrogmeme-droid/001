"""The v2.1 90m signal card, in Marketing's locked RUNECLAW look.

Two layouts from one :func:`card_data`: ``A`` portrait 1080x1350 and ``B``
square 1080x1080, the template's own sizes. The fields map onto the
template's slots:

=========================  ===================================================
template                   this card
=========================  ===================================================
``Chart-Pattern Signal``   ``V2.1 STRATEGY VIEW``
paper badge                ``STRATEGY SIGNAL — not a trade call`` (amber)
pattern name               ``UT BOT · 90M FLIP``
PAIR / TF chips            the pair, ``90M``
direction box              the side the strategy stands on
chart                      the last closed 90m bars and the one forming, the
                           UT trail, in R around the latest close (no price)
ENTRY / STOP / TP1-3       ENTRY, STOP ``−1.0R``, TP ``+1.67R · 50%``, REST
                           ``next flip``, SIZE ``x1.0``/``x0.5``
volume tag                 the state chip and the chop gate tag
measured hit rate          the shadow paper record: two windows, or pending
footer                     ``RUNECLAW · V2.1 90M · 15M CLOSE HH:MM UTC`` and
                           ``Shadow paper results · not financial advice``
=========================  ===================================================

What the card never does:

* draw an entry for a flip that is not fresh. Only a fresh card draws the
  entry line, the level lines, the zones and the level chips; a stale, held
  or waiting card draws the bars and the trail, says ``none`` in the entry
  tile, and colours nothing as if an entry were open;
* draw a price. The chart is in R units (1R is the stop distance) around the
  latest 15m close, which is a reference, not a fill;
* draw a record figure the record did not deliver, or one window alone.

There is no volume strip: the 90m recipe has no volume rule, and a strip
would claim one.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from bot.core.v21_90m import cards
from bot.core.v21_90m.signal import STATE_FRESH, STATE_HELD, STATE_STALE, STATE_WAITS
from bot.core.v21_90m.snapshot import STATE_READ, snapshot_current_at
from bot.formatters import rc_card_kit as kit
from bot.formatters.card_theme import pillow_available

LAYOUTS = ("A", "B")
SUB_LINE = "V2.1 STRATEGY VIEW"
KICKER = "ACTIVE SIGNAL"
NO_CHART = "Chart not handed in with this reading"

#: Fixed boxes the tests read pixels from (logical px).
LAYOUT_A = {"size": (540, 675), "direction_box": (370, 131, 510, 181)}
LAYOUT_B = {"size": (540, 540), "direction_box": (428, 137, 508, 163)}

_ENTRY_NONE = {
    STATE_STALE: "none · close-only",
    STATE_HELD: "none · gate holds",
    STATE_WAITS: "none · next bar",
}
#: The state tag's tone, by state.
STATE_TONE = {STATE_FRESH: "cyan", STATE_STALE: "muted", STATE_HELD: "amber", STATE_WAITS: "amber"}


def card_data(snapshot: Mapping, symbol: str, now_ms: int) -> dict | None:
    """What the card draws for ``symbol`` at ``now_ms``; ``None`` for a pair that was not read."""
    row = next((r for r in snapshot["rows"] if r.get("symbol") == symbol), None)
    if row is None or row.get("state") != STATE_READ or row.get("side") not in cards.SIDE_WORD:
        return None
    labels = snapshot["recipe"]["labels"]
    current = snapshot_current_at(snapshot, now_ms)
    state = cards.state_at(row, now_ms, current)
    gate, gate_pass = cards.gate_line(row, labels)
    charts = snapshot.get("charts") or {}
    return {
        "symbol": symbol,
        "pair": cards.pair_text(row),
        "side": row["side"],
        "ut_side": row.get("ut_side"),
        "state": state,
        "state_chip": cards.state_chip(row, state, labels),
        "gate": gate,
        "gate_pass": gate_pass,
        "multiplier": cards.multiplier_text(row),
        "trend": cards.trend_text(row),
        "trend_word": cards.trend_word(row),
        "fresh_until_ms": row.get("fresh_until_ms"),
        "first_seen_ms": row.get("first_seen_ms"),
        "as_of_ms": snapshot["as_of_ms"],
        "labels": dict(labels),
        "tp_r": snapshot["recipe"]["tp_r"],
        "chart": charts.get(symbol),
        "record": cards.record_view(snapshot["record"]),
    }


def _fresh(data: Mapping) -> bool:
    state: object = data["state"]
    return state == STATE_FRESH


def level_chips(data: Mapping) -> list[str]:
    """The chips a card draws at the chart's right edge: only a fresh card has levels."""
    if not _fresh(data):
        return []
    labels = data["labels"]
    return ["E", labels["stop_r"], labels["tp1_r"]]


def entry_value(data: Mapping) -> str:
    """The entry tile's value."""
    if _fresh(data):
        return "E · 15m close"
    return _ENTRY_NONE.get(data["state"], "none")


def stop_value(data: Mapping) -> str:
    """The stop tile's value: ``−1.0R · 3 ATR``."""
    labels = data["labels"]
    return f"{labels['stop_r']} \u00b7 {labels['stop_atr']} ATR"


def tp_value(data: Mapping) -> str:
    """The take-profit tile's value: ``+1.67R · 50%``."""
    labels = data["labels"]
    return f"{labels['tp1_r']} \u00b7 {labels['tp_percent']}%"


def footer_left(data: Mapping) -> str:
    return (f"RUNECLAW · V2.1 {data['labels']['bar'].upper()} · 15M CLOSE "
            f"{cards.clock_text(data['as_of_ms'])}")


def gate_tone(data: Mapping) -> str:
    """The gate tag's tone: teal when the gate passed, amber when it holds, muted unread."""
    if data["gate_pass"] is True:
        return "teal"
    return "amber" if data["gate_pass"] is False else "muted"


def render_v21_card(data: Mapping, layout: str = "A") -> bytes:
    """The card as PNG bytes; ``b""`` when Pillow is not installed (the caller sends text)."""
    if layout not in LAYOUTS:
        raise ValueError(f"no card layout {layout!r}")
    if not pillow_available():
        return b""
    return _layout_a(data) if layout == "A" else _layout_b(data)


# --- the chart --------------------------------------------------------------------


def _chart_values(chart: Any) -> tuple[list, list, list] | None:
    """Bars, closed flags and trail as numbers; ``None`` when the chart cannot be read."""
    if not isinstance(chart, Mapping):
        return None
    try:
        bars = [tuple(float(v) for v in bar[1:5]) for bar in chart["bars_r"]]
        trail = [float(v) for v in chart["trail_r"]]
        closed = [flag is True for flag in chart["closed"]]
    except (KeyError, TypeError, ValueError, IndexError):
        return None
    if not bars or len(trail) != len(bars) or len(closed) != len(bars):
        return None
    return bars, closed, trail


def _draw_chart(img, d, data: Mapping, box: tuple, caption_size: float, chip_size: float) -> None:
    kit.chart_box(img, d, box)
    labels = data["labels"]
    cap = f"READING · UT BOT {labels['bar'].upper()} · {data['pair']}"
    unit = f"R UNITS · 1R = {labels['stop_atr']} ATR"
    unit_font = kit.brand_font("chakra", caption_size * 0.9, 400)
    d.text((box[2] - 11, box[1] + 13), unit, fill=kit.DIM, font=unit_font, anchor="rm")
    room = (box[2] - box[0]) - 22 - d.width_of(unit, unit_font) - 10
    cap_font = kit.fit_font(d, cap, "chakra", 500, caption_size, caption_size * 0.7, room)
    d.text((box[0] + 11, box[1] + 13), cap, fill=kit.MUTED, font=cap_font, anchor="lm")
    values = _chart_values(data.get("chart"))
    if values is None:
        font = kit.brand_font("chakra", caption_size, 500)
        d.text(((box[0] + box[2]) / 2, (box[1] + box[3]) / 2), NO_CHART, fill=kit.MUTED, font=font,
               anchor="mm")
        return
    bars, closed, trail = values
    side = data["side"]
    fresh = _fresh(data)
    upward = 1.0 if side == "long" else -1.0
    stop = -upward
    target = upward * float(data["tp_r"])
    span = [v for bar in bars for v in bar] + trail
    if fresh:
        span += [stop, target, 0.0]
    low, high = min(span), max(span)
    pad = (high - low) * 0.08 or 0.1
    # A fresh card leaves room right of the newest bar for the levels to run into.
    ahead = 6 if fresh else 0
    plot = kit.Plot(box=box, low=low - pad, high=high + pad, count=len(bars) + ahead,
                    pad_right=62 if fresh else 14)
    last = plot.x(len(bars) - 1)
    if fresh:
        kit.zone(d, plot, last, 0.0, target, kit.LONG, 0.10)
        kit.zone(d, plot, last, 0.0, stop, kit.STOP, 0.10)
        kit.level_line(d, plot, target, kit.LONG, start=last - 7)
        kit.level_line(d, plot, stop, kit.STOP, start=last - 7)
    kit.step_line(d, plot, trail, kit.CYAN_SOFT, 0.55)
    kit.candles(d, plot, bars, closed)
    if not fresh:
        return
    kit.level_line(d, plot, 0.0, kit.CYAN, start=plot.left, dashed=False, alpha=0.75)
    y0 = plot.y(0.0)
    d.ellipse([last - 6.5, y0 - 6.5, last + 6.5, y0 + 6.5], outline=kit.rgba(kit.CYAN, 0.75), width=1)
    d.ellipse([last - 2.5, y0 - 2.5, last + 2.5, y0 + 2.5], fill=kit.CYAN)
    kit.level_chips(d, plot, [(0.0, "E", kit.CYAN_SOFT), (stop, labels["stop_r"], kit.STOP),
                              (target, labels["tp1_r"], kit.LONG)], chip_size)


# --- the shadow record ------------------------------------------------------------


def _record_window(d, window: Mapping, x0: float, x1: float, top: float,
                   sizes: tuple[float, float, float]) -> float:
    label_size, figure_size, facts_size = sizes
    width = x1 - x0
    label_font = kit.brand_font("chakra", label_size, 600)
    d.text((x0, top + label_size / 2), kit.clip(d, window["label"], label_font, width), fill=kit.CYAN_SOFT,
           font=label_font, anchor="lm")
    y = top + label_size + 3
    figure_font = kit.fit_font(d, window["figures"], "mono", 600, figure_size, figure_size * 0.65, width)
    d.text((x0, y + figure_size / 2), window["figures"], fill=kit.TEXT, font=figure_font, anchor="lm")
    y += figure_size + 3
    facts_font = kit.fit_font(d, window["facts"], "chakra", 400, facts_size, facts_size * 0.7, width)
    d.text((x0, y + facts_size / 2), window["facts"], fill=kit.MUTED, font=facts_font, anchor="lm")
    return y + facts_size


def _draw_record(img, d, record: Mapping, box: tuple, *, columns: bool, sizes: tuple) -> None:
    kit.panel(img, d, box)
    x0, y0, x1, y1 = box
    k_size = sizes[0]
    k_font = kit.brand_font("chakra", k_size, 500)
    d.text((x0 + 11, y0 + 6 + k_size / 2), "SHADOW PAPER RECORD", fill=kit.CYAN, font=k_font, anchor="lm")
    if not record["shown"]:
        head = kit.brand_font("mono", sizes[1] + 2, 600)
        mid = (y0 + y1) / 2 + k_size / 2
        d.text((x0 + 11, mid - 3), record["heading"], fill=kit.TEXT, font=head, anchor="lm")
        note_font = kit.fit_font(d, record["note"], "chakra", 400, sizes[2], sizes[2] * 0.7, (x1 - x0) - 22)
        d.text((x0 + 11, mid + sizes[1] - 1), record["note"], fill=kit.MUTED, font=note_font, anchor="lm")
        return
    as_of = kit.brand_font("chakra", sizes[2], 400)
    d.text((x1 - 11, y0 + 6 + k_size / 2), record["heading"], fill=kit.DIM, font=as_of, anchor="rm")
    top = y0 + 6 + k_size + 5
    first, second = record["shown"][0], record["shown"][1]
    if columns:
        mid = (x0 + x1) / 2
        _record_window(d, first, x0 + 11, mid - 6, top, sizes)
        d.line([(mid, top), (mid, y1 - 6)], fill=kit.LINE, width=1)
        _record_window(d, second, mid + 6, x1 - 11, top, sizes)
        return
    end = _record_window(d, first, x0 + 11, x1 - 11, top, sizes)
    _record_window(d, second, x0 + 11, x1 - 11, end + 5, sizes)


# --- the two layouts --------------------------------------------------------------


def _tiles(img, d, data: Mapping, boxes: Mapping, *, label_size: float, value_size: float,
           stacked_exits: bool) -> None:
    fresh = _fresh(data)
    kit.level_tile(img, d, boxes["entry"], kit.CYAN, "ENTRY", entry_value(data),
                   kit.CYAN_SOFT if fresh else kit.MUTED, label_size=label_size, value_size=value_size,
                   tint=kit.CYAN if fresh else None)
    kit.level_tile(img, d, boxes["stop"], kit.STOP, "STOP", stop_value(data),
                   kit.STOP if fresh else kit.MUTED, label_size=label_size, value_size=value_size,
                   tint=kit.STOP if fresh else None)
    kit.level_tile(img, d, boxes["tp"], kit.LONG, "TP", tp_value(data),
                   kit.LONG if fresh else kit.MUTED, label_size=label_size, value_size=value_size,
                   stacked=stacked_exits)
    kit.level_tile(img, d, boxes["rest"], kit.CYAN_SOFT, "REST", "next flip", kit.TEXT if fresh else kit.MUTED,
                   label_size=label_size, value_size=value_size, stacked=stacked_exits)
    kit.level_tile(img, d, boxes["size"], kit.TEAL, "SIZE", data["multiplier"], kit.TEXT,
                   label_size=label_size, value_size=value_size, stacked=stacked_exits)


def _layout_a(data: Mapping) -> bytes:
    W, H = LAYOUT_A["size"]
    img, d = kit.new_canvas(W, H)
    kit.ground(img, data["side"])
    kit.frame(d, W, H)
    x0, x1 = 30, 510
    kit.brand(img, d, x0, 25, 52, 19, SUB_LINE, 9.5)
    kit.badge(d, x1, 51, cards.BADGE, 9, tone="amber")

    top = 91
    d.text((x0, top + 5), KICKER, fill=kit.MUTED, font=kit.brand_font("chakra", 10, 400), anchor="lm")
    name = kit.fit_font(d, cards.SIGNAL_NAME, "orbitron", 700, 30, 16, 328)
    d.text((x0, top + 38), cards.SIGNAL_NAME, fill=kit.BRIGHT, font=name, anchor="lm")
    left = x0 + kit.chip(d, x0, top + 68, "PAIR", data["pair"], 12) + 6
    left += kit.chip(d, left, top + 68, "TF", data["labels"]["bar"].upper(), 12) + 6
    kit.chip(d, left, top + 68, f"{data['labels']['trend_bar'].upper()} TREND", data["trend_word"], 12)
    kit.direction_box(img, d, LAYOUT_A["direction_box"], data["side"], cards.SIDE_WORD[data["side"]], 22,
                      caption="DIRECTION")

    _draw_chart(img, d, data, (x0, 193, x1, 451), 8.5, 9)

    col = (x1 - x0 - 14) / 3
    boxes = {
        "entry": (x0, 461, x0 + (x1 - x0 - 7) / 2, 491),
        "stop": (x1 - (x1 - x0 - 7) / 2, 461, x1, 491),
        "tp": (x0, 498, x0 + col, 536),
        "rest": (x0 + col + 7, 498, x0 + col * 2 + 7, 536),
        "size": (x1 - col, 498, x1, 536),
    }
    _tiles(img, d, data, boxes, label_size=11, value_size=13, stacked_exits=True)

    kit.tag(img, d, (x0, 544, 250, 570), data["state_chip"], STATE_TONE.get(data["state"], "muted"), 11)
    kit.tag(img, d, (257, 544, x1, 570), data["gate"], gate_tone(data), 11)
    _draw_record(img, d, data["record"], (x0, 577, x1, 633), columns=True, sizes=(8.5, 9.5, 7.5))
    kit.footer(d, x0, x1, 641, footer_left(data), cards.SHADOW_FOOTER, 9)
    return kit.finish(img)


def _layout_b(data: Mapping) -> bytes:
    W, H = LAYOUT_B["size"]
    img, d = kit.new_canvas(W, H)
    kit.ground(img, data["side"])
    kit.frame(d, W, H)
    x0, x1 = 24, 516
    kit.brand(img, d, x0, 22, 42, 17, SUB_LINE, 9)
    tf_left = kit.badge(d, x1, 43, data["labels"]["bar"].upper(), 8.5)
    kit.badge(d, tf_left - 5, 43, cards.BADGE, 8.5, tone="amber")
    d.line([(x0, 73), (x1, 73)], fill=kit.LINE, width=1)

    _draw_chart(img, d, data, (x0, 83, 298, 381), 7.5, 8)
    _draw_record(img, d, data["record"], (x0, 388, 298, 493), columns=False, sizes=(8, 9, 7))

    px0 = 309
    head = (px0, 83, x1, 171)
    kit.panel(img, d, head, colour=kit.SIDE_COLOUR.get(data["side"], kit.CYAN), start=0.13)
    kicker = kit.brand_font("chakra", 8, 400)
    d.text((px0 + 10, 95), KICKER, fill=kit.MUTED, font=kicker, anchor="lm")
    d.text((x1 - 10, 95), data["labels"]["bar"].upper(), fill=kit.CYAN_SOFT, font=kicker, anchor="rm")
    name = kit.fit_font(d, cards.SIGNAL_NAME, "orbitron", 700, 17, 10, x1 - px0 - 20)
    d.text((px0 + 10, 118), cards.SIGNAL_NAME, fill=kit.BRIGHT, font=name, anchor="lm")
    pair = kit.fit_font(d, data["pair"], "mono", 600, 10.5, 7, 428 - px0 - 18)
    d.text((px0 + 10, 150), data["pair"], fill=kit.TEXT, font=pair, anchor="lm")
    kit.direction_box(img, d, LAYOUT_B["direction_box"], data["side"], cards.SIDE_WORD[data["side"]], 12,
                      radius=6)

    boxes = {
        "entry": (px0, 178, x1, 211),
        "stop": (px0, 216, x1, 249),
        "tp": (px0, 266, x1, 299),
        "rest": (px0, 304, x1, 337),
        "size": (px0, 342, x1, 375),
    }
    sec = kit.brand_font("chakra", 7.5, 400)
    d.text((px0 + 2, 258), "EXITS · R MULTIPLE", fill=kit.DIM, font=sec, anchor="lm")
    _tiles(img, d, data, boxes, label_size=10.5, value_size=11.5, stacked_exits=False)
    kit.tag(img, d, (px0, 382, x1, 410), data["state_chip"], STATE_TONE.get(data["state"], "muted"), 10)
    kit.tag(img, d, (px0, 415, x1, 443), data["gate"], gate_tone(data), 10)
    trend = kit.fit_font(d, data["trend"], "chakra", 500, 8.5, 6, x1 - px0)
    d.text((px0 + 2, 456), data["trend"], fill=kit.MUTED, font=trend, anchor="lm")
    note = kit.fit_font(d, cards.NOT_A_TRADE, "chakra", 400, 8, 5.5, x1 - px0)
    d.text((px0 + 2, 474), cards.NOT_A_TRADE, fill=kit.DIM, font=note, anchor="lm")
    kit.footer(d, x0, x1, 500, footer_left(data), cards.SHADOW_FOOTER, 8.5)
    return kit.finish(img)
