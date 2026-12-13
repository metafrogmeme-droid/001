"""The one card model both surfaces draw: the Telegram PNG and the web card.

:func:`card_view` turns one validated signal into a plain dict of strings and
R-multiples. ``bot/formatters/pattern_card.py`` draws it with Pillow and the
website's ``app/public/js/pattern-cards.js`` draws the same dict as HTML and
SVG, so the two cannot disagree about a word: every user-visible string on a
card is in this dict, and ``tests/test_pattern_card_parity.py`` renders both
from one fixture and compares them.

NO PRICES LEAVE THIS FUNCTION. The feed carries coin prices so the validator
can check the levels against each other; the card shows levels in R
(1.0R = |entry - stop|), so the chart here is in R from the entry: the entry
at 0, the stop at -1 (long) or +1 (short), targets at +/-targets_r, candles
rescaled the same way. The y axis keeps the market's direction, so a short
chart is the long one mirrored. Timestamps become bar indexes. The only
clock time on a card is the 4h close the signal was decided at, in UTC.
"""
from __future__ import annotations

import datetime as _dt
from typing import Any, Dict, Iterable, List, Optional

from bot.patterns import scoreboard
from bot.patterns.families import name_for
from bot.patterns.feed import TIMEFRAMES

BRAND = "RUNECLAW"
BRAND_SUB = "Chart-Pattern Signal"
BADGE = "PAPER SIGNAL — not a trade call"
FOOTER_RIGHT = "Paper test · not financial advice"
KICKER_OPEN = "Active pattern"
KICKER_CLOSED = "Closed pattern"
DIRECTION_LABEL = "Direction"
TARGETS_HEAD = "Targets · R multiple"
VOLUME_CONFIRMED = "Volume confirmed"
VOLUME_NOT_CONFIRMED = "Volume not confirmed"
MINUS = "−"
ENTRY_TEXT = "E"
STOP_TEXT = MINUS + "1.0R"
#: The refusal for any attempt to trade a pattern signal, on every surface.
TRADE_REFUSAL = "Blocked by your rule: pattern signals are paper only."


def fmt_r(r: float) -> str:
    """A target as the card prints it: always positive, one decimal."""
    return "+" + f"{float(r):.1f}" + "R"


def tf_label(timeframe: str) -> str:
    return timeframe.upper()


def utc_text(ms: int) -> str:
    """``2026-12-13 12:00 UTC``."""
    at = _dt.datetime.fromtimestamp(ms / 1000, tz=_dt.timezone.utc)
    return at.strftime("%Y-%m-%d %H:%M") + " UTC"


def footer_left(decision_close_ts: int) -> str:
    return f"{BRAND} · PAPER SIGNAL · 4H CLOSE {utc_text(decision_close_ts)}"


def _callout(entry_kind: str, direction: str) -> Dict[str, str]:
    if entry_kind == "entry_zone":
        return {"word": "ENTRY", "arrow": ""}
    if direction == "long":
        return {"word": "BREAKOUT", "arrow": "↑"}
    return {"word": "BREAKDOWN", "arrow": "↓"}


def _volume(entry_kind: str, direction: str, confirmed: bool) -> Dict[str, Any]:
    if entry_kind == "entry_zone":
        tag, chart = "Displacement", "DISPLACEMENT VOLUME ↑"
    elif direction == "long":
        tag, chart = "Breakout", "BREAKOUT VOLUME ↑"
    else:
        tag, chart = "Breakdown", "BREAKDOWN VOLUME ↑"
    if not confirmed:
        return {"confirmed": False, "text": VOLUME_NOT_CONFIRMED, "tag": "",
                "chart_text": "VOLUME NOT CONFIRMED", "icon": "!"}
    return {"confirmed": True, "text": VOLUME_CONFIRMED, "tag": tag,
            "chart_text": chart, "icon": "✓"}


def _chart(sig: Dict[str, Any]) -> Dict[str, Any]:
    """The candles, lines and pivots in R from the entry, x in bar indexes."""
    entry, stop = float(sig["entry"]), float(sig["stop"])
    unit = abs(entry - stop)
    step = TIMEFRAMES[sig["timeframe"]]
    rows = sig["candles"]
    first = rows[0][0]

    def r(p: float) -> float:
        return round((float(p) - entry) / unit, 4)

    def x(ts: int) -> float:
        return round(float(ts - first) / step, 4)

    vmax = max(float(row[5]) for row in rows)
    bars = []
    for row in rows:
        _ts, o, h, lo, c, v = row
        bars.append({"o": r(o), "h": r(h), "l": r(lo), "c": r(c),
                     "v": round(float(v) / vmax, 4) if vmax > 0 else 0.0})
    lines = [{"a": [x(line["points"][0][0]), r(line["points"][0][1])],
              "b": [x(line["points"][1][0]), r(line["points"][1][1])],
              "style": line["style"], "tone": line["tone"]} for line in sig["lines"]]
    index = {row[0]: i for i, row in enumerate(rows)}
    pivots = []
    for piv in sig["pivots"]:
        i = index[piv["ts"]]
        bar = bars[i]
        y = r(piv["price"])
        pivots.append({"x": i, "y": y, "label": piv["label"],
                       "below": y <= (bar["h"] + bar["l"]) / 2})
    d = 1 if sig["direction"] == "long" else -1
    return {
        "bars": bars,
        "breakout_index": len(bars) - 1,
        "entry": 0.0,
        "stop": float(-d),
        "targets": [round(d * float(t), 4) for t in sig["targets_r"]],
        "lines": lines,
        "pivots": pivots,
    }


def card_view(sig: Dict[str, Any], *, gate_status: Optional[str],
              trades: Iterable[Dict[str, Any]] = (), results_state: str = "absent") -> Dict[str, Any]:
    """The card for one signal the feed validator accepted."""
    direction = sig["direction"]
    name = name_for(sig["pattern"], direction) or sig["pattern"]
    tf = tf_label(sig["timeframe"])
    pair = sig["symbol"]
    tile = scoreboard.hit_rate_tile(sig["pattern"], trades, gate_status=gate_status,
                                    results_state=results_state)
    measured = tile["state"] == "measured"
    hit = {
        "state": tile["state"],
        "kicker": "Measured hit rate" if measured else "Paper results",
        "text": tile["text"],
        "pct_text": f"{tile['pct']}%" if measured else "",
        "rest_text": f"n={tile['n']} paper trades" if measured else tile["text"],
        "sub": f"{name} · {pair} · {tf}",
    }
    return {
        "id": sig["id"],
        "pattern": sig["pattern"],
        "name": name,
        "direction": direction,
        "dir_word": direction.upper(),
        "dir_label": DIRECTION_LABEL,
        "pair": pair,
        "timeframe": tf,
        "status": sig["status"],
        "entry_kind": sig["entry_kind"],
        "decision_close": utc_text(sig["decision_close_ts"]),
        "brand": BRAND,
        "brand_sub": BRAND_SUB,
        "badge": BADGE,
        "kicker": KICKER_OPEN if sig["status"] == "open" else KICKER_CLOSED,
        "caption": f"DETECTED · {name.upper()} · {pair} {tf}",
        "levels": {"entry": ENTRY_TEXT, "stop": STOP_TEXT,
                   "targets": [fmt_r(t) for t in sig["targets_r"]]},
        "targets_head": TARGETS_HEAD,
        "volume": _volume(sig["entry_kind"], direction, sig["volume_confirmed"]),
        "callout": _callout(sig["entry_kind"], direction),
        "hit": hit,
        "footer_left": footer_left(sig["decision_close_ts"]),
        "footer_right": FOOTER_RIGHT,
        "chart": _chart(sig),
    }


def caption_text(card: Dict[str, Any]) -> str:
    """The plain-text card: the same fields, for a chat where the picture
    cannot be drawn or sent, and as the photo's caption."""
    lv = card["levels"]
    lines: List[str] = [
        f"{card['badge']}",
        f"{card['kicker']}: {card['name']} · {card['pair']} · {card['timeframe']} · {card['dir_word']}",
        f"Entry {lv['entry']} · Stop {lv['stop']} · "
        + " · ".join(f"TP{i + 1} {t}" for i, t in enumerate(lv["targets"])),
        f"{card['volume']['text']} · {card['hit']['text']}",
        card["caption"],
        f"{card['footer_left']} · {card['footer_right']}",
    ]
    return "\n".join(lines)


__all__ = [
    "BADGE", "FOOTER_RIGHT", "TRADE_REFUSAL", "STOP_TEXT", "ENTRY_TEXT",
    "card_view", "caption_text", "fmt_r", "footer_left", "utc_text",
]
