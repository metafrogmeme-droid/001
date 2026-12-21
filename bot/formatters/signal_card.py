"""
Signal card image renderer for RUNECLAW.

Generates a styled PNG trading signal card using Pillow.
Matches the dark-themed, grid-layout design with colored accents.
"""

from __future__ import annotations

import logging
import math
import re
from typing import Any, Dict, Optional

from bot.formatters.money import compact_signed_usd, signed_usd

log = logging.getLogger("runeclaw.signal_card")

# ── Color palette ───────────────────────────────────────────────
# The website's palette (`card_theme`, from app/public/embed.css). The NAMES
# are the contract the renderers and the tests share: green and red say a
# figure was measured, grey says it was not, and the accent marks a reading.
from bot.formatters import card_theme as _T  # noqa: E402

_BG = _T.BG                  # the ground
_CARD_BG = _T.SURFACE        # a tile
_BORDER = _T.LINE            # a hairline
_ACCENT_GOLD = _T.GOLD       # an insight card's stripe, the entry marker
_GREEN = _T.UP               # Profit / LONG
_RED = _T.DOWN               # Loss / SHORT
_WHITE = _T.TEXT             # Primary text
_GRAY = (138, 150, 172)      # Secondary text / labels / a figure nobody read
_CYAN = _T.ACCENT            # Accent highlights
_YELLOW = _T.WARN            # Warning / pattern badge
_DIM = _T.DIM                # Dimmed elements
# Deliberately NOT green and NOT red: an unreadable figure must not be
# coloured like a profit or a loss, because colour is a claim too and the
# accent stripe carries it across the full width of the card.
_MUTED = _T.MUTED            # A value we could not read

# CJK-capable fonts (cover Latin too) for cards whose labels are translated to
# Chinese. Tried in order; if none are present the renderer falls back to the
# Latin font (Chinese would show as tofu, but English cards are never affected).
_CJK_FONT_PATHS = _T.CJK_FONT_PATHS


#: Every close reason the code actually emits, mapped explicitly. Consulted
#: BEFORE any pattern matching, because the interesting reasons are exactly the
#: ones a pattern gets wrong: three of these contain the letters "SL" without
#: being a stop-loss hit, and "take_profit" contains no "TP" at all.
#:
#: The two guard aborts are deliberately NOT labelled as stop-outs. A stop-loss
#: hit is the market taking a position out; a guard abort is the bot refusing a
#: fill it had already made. Both end in a small loss, and reading one as the
#: other turns "the safety net worked" into "the trade went against us" in the
#: operator's own record.
_CLOSE_REASON_LABELS: dict[str, tuple[str, str]] = {
    "liquidation": ("\U0001f4a5", "Liquidated"),
    "liquidated": ("\U0001f4a5", "Liquidated"),
    "sl_hit": ("\U0001f6d1", "Stop-Loss Hit"),
    "stop_loss": ("\U0001f6d1", "Stop-Loss Hit"),
    "trailing_stop": ("\U0001f6d1", "Trailing Stop Hit"),
    "trailing_stop_hit": ("\U0001f6d1", "Trailing Stop Hit"),
    "time_stop": ("⏰", "Time Stop"),
    "tp_hit": ("\U0001f3af", "Take-Profit Hit"),
    "take_profit": ("\U0001f3af", "Take-Profit Hit"),
    # Guard aborts — the bot closed its own fresh fill on purpose.
    "slippage_guard": ("\U0001f6e1", "Entry Aborted — Slippage"),
    "leverage_overshoot": ("\U0001f6e1", "Entry Aborted — Leverage"),
    # NOT a stop-loss hit. The stop could not be PLACED, so the position was
    # closed rather than left unprotected. Reporting this as "Stop-Loss Hit"
    # inverted who acted and why.
    "sl_placement_failed": ("⚠️", "Closed — Stop Could Not Be Placed"),
    # Order-lifecycle reasons: no capital was ever at risk. bot/utils/close_reason.py
    # already excludes these from performance stats; they must not read as exits.
    "expired": ("\U0001f4c4", "Order Expired"),
    "canceled": ("\U0001f4c4", "Order Cancelled"),
    "cancelled": ("\U0001f4c4", "Order Cancelled"),
    "rejected": ("\U0001f4c4", "Order Rejected"),
    "price_drift": ("\U0001f4c4", "Order Cancelled — Price Drift"),
    "entry_halted": ("\U0001f4c4", "Order Cancelled — Entries Refused"),
    "stale_pending": ("\U0001f4c4", "Order Expired"),
    "duplicate_fill_suppressed": ("\U0001f4c4", "Duplicate Fill Suppressed"),
    "duplicate_merged": ("\U0001f4c4", "Duplicate Record Merged"),
}


#: `alpha_card.TREND_UNREAD`, re-exported so this card and the reading cannot
#: drift about the words for "nothing was read" — the same reason
#: `live_executor` re-exports `CLOSE_KEPT_OPEN_MARKERS`. The literal fallback
#: is for the one path that CANNOT ask: the lazy import below failing. A guard
#: pins the two equal.
try:
    from bot.core.alpha_card import TREND_UNREAD as _TREND_UNREAD
except Exception:  # pragma: no cover - the card must still render
    _TREND_UNREAD = "Trend not read"


from bot.core.position_telemetry import (  # noqa: E402
    format_rr,
    pct_on_record,
)
from bot.core.signal_confidence import (  # noqa: E402
    PATTERN_SCORE_WORD,
    SCORE_WORD,
    STAMP_TEXT,
    UNCALIBRATED_WORD,
    UNMEASURED_WORD,
    UNREAD_DASH,
    displayed_confidence,
    pattern_score_value,
    score_number,
    score_text,
)
from bot.core.signal_levels import printed_rr  # noqa: E402

#: What a card says where a percent nobody read would otherwise print
#: as a measured flat. Shared by the alpha, scan-grid and patterns
#: cards so three renderers cannot word one absence three ways.
CHANGE_UNREAD = "24h unread"


def _num(v):
    """A real number, or None. Bools and NaN are not readings."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return None if v != v else float(v)


def humanize_close_reason(raw_reason, pnl_usd=0.0) -> tuple[str, str]:
    """Map a raw internal close-reason string to (emoji, friendly_label).

    LiveExecutor's close-reason inference is deliberately honest: when the
    exit price doesn't clearly match either SL or TP, it reports the literal
    string "CLOSED (unknown)" rather than falsely asserting a manual close
    (see LiveExecutor._infer_close_reason). That honesty is the right call
    internally/in audit logs, but three separate user-facing renderers used
    to display that raw string verbatim (as "CLOSED (unknown)" or, upper-
    cased, "CLOSED (UNKNOWN)") -- reading as broken/placeholder text rather
    than a deliberate "we can't prove which trigger fired" signal. When the
    mechanism isn't confidently identified, this drops the technical
    qualifier entirely and just reports the plain outcome (win/loss is
    already conveyed by the PnL figure next to it).
    """
    r = (raw_reason or "").strip().lower()
    known = _CLOSE_REASON_LABELS.get(r)
    if known is not None:
        return known

    # Unknown reason: fall back to WHOLE-TOKEN matching, never substrings.
    #
    # This chain used to be `if "SL" in r or "STOP" in r`, and the comment above
    # the "TIME" branch shows the hazard was already known — a reason containing
    # the word "stop" was patched, one instance at a time. Substring matching
    # over an open vocabulary breaks in both directions, and on 2026-08-17 it
    # was breaking on four real reasons at once:
    #
    #   sl_placement_failed -> "Stop-Loss Hit"   the stop could NOT be placed
    #   slippage_guard      -> "Stop-Loss Hit"   the entry was aborted by a guard
    #   slow_bleed          -> "Stop-Loss Hit"   "SLOW" contains "SL"
    #   take_profit         -> "Closed"          "TAKE_PROFIT" contains no "TP"
    #
    # The first is an inversion and the worst of them: a position closed BECAUSE
    # its stop could not be placed was reported as that stop being hit. The
    # trade record then says the market took the position out, when in truth the
    # bot removed a position it could not protect. Those are opposite facts
    # about whose decision it was.
    #
    # Tokens, not substrings, and an explicit table above for everything the
    # code actually emits. A future reason containing SL, STOP or TP inside a
    # longer word now falls through to the honest generic label instead of
    # inventing a mechanism.
    tokens = {t for t in re.split(r"[^a-z0-9]+", r) if t}
    if any(t.startswith("liquid") for t in tokens):
        return "\U0001f4a5", "Liquidated"
    if "tp" in tokens or {"take", "profit"} <= tokens:
        return "\U0001f3af", "Take-Profit Hit"
    if "trailing" in tokens:
        return "\U0001f6d1", "Trailing Stop Hit"
    if "time" in tokens:
        return "⏰", "Time Stop"
    if "sl" in tokens or {"stop", "loss"} <= tokens:
        return "\U0001f6d1", "Stop-Loss Hit"
    if _num(pnl_usd) is None:
        # No PnL was read, so neither ✅ nor ❌ is available — each asserts an
        # outcome. The white circle says the trade closed and nothing more.
        return "\u26aa", "Closed"
    return ("✅", "Closed") if pnl_usd >= 0 else ("❌", "Closed")


def _has_cjk(s: str) -> bool:
    """True if the string contains any CJK ideograph (needs a CJK font)."""
    return any("㐀" <= ch <= "鿿" or "豈" <= ch <= "﫿" for ch in s)


def render_signal_card(data: Dict[str, Any]) -> bytes:
    """Render a trading signal as a PNG image.

    Args:
        data: Dict with keys:
            - rank: int (e.g. 1)
            - symbol: str (e.g. "BIO")
            - direction: str ("LONG" or "SHORT")
            - entry: float
            - stop_loss: float
            - tp1: float
            - tp2: float (optional)
            - margin_usd: float (optional)
            - rr: float (risk:reward ratio)
            - pattern: str (optional, e.g. "Double Bottom")
            - rsi: float (optional)
            - confidence: float (0-1 or 0-100)
            - volume_x: float (optional, e.g. 0.3)
            - summary: str (optional, one-line summary)

    Returns:
        PNG bytes
    """
    if not _T.pillow_available():
        log.warning("Pillow not installed, cannot render signal card")
        return b""

    # ── Dimensions ──
    W, H = 520, 420
    PAD = 20
    CELL_W = (W - PAD * 3) // 2  # Two columns
    CELL_H = 62
    CELL_GAP = 10

    img, draw = _T.new_card(W, H)

    # ── Fonts (use default if no TTF available) ──
    _font = _T.font

    font_title = _font(24, bold=True)
    font_label = _font(11)
    font_value = _font(16, bold=True)
    font_badge = _font(13, bold=True)
    font_small = _font(11)
    font_summary = _font(11)

    # ── Extract data ──
    rank = data.get("rank", 1)
    symbol = data.get("symbol", "???").replace(":USDT", "").replace("/USDT", "")
    direction = data.get("direction", "LONG").upper()
    entry = data.get("entry", 0)
    sl = data.get("stop_loss", 0)
    tp1 = data.get("tp1", data.get("take_profit", 0))
    tp2 = data.get("tp2", 0)
    margin = data.get("margin_usd", 0)
    rr = data.get("rr", 0)
    # The cell's words when the caller priced the fees (`card_rr_text`);
    # a caller that did not gets the price ratio alone, as before.
    rr_cell = data.get("rr_text") or (f"1:{rr:.1f}" if rr else "\u2014")
    pattern = data.get("pattern", "")
    rsi = data.get("rsi", 0)
    # `.get("confidence", 0)` is the shapes table's "absent field is zero",
    # and as a CONFIDENCE zero is a verdict -- the engine has none in this
    # setup -- drawn in the accent colour every measured figure on this card
    # wears, while every PRICE beside it abstains through `_fmt`, whose own
    # comment states the rule ten lines above. `confidence <= 1` also raised
    # on a `None`, so an explicit unread key took the card down.
    #
    # A SCORE, NOT A PERCENT. The cell drew ``72%`` under CONFIDENCE, which
    # reads as a probability, and the one figure this card is handed (the
    # caller passes `displayed_confidence(idea).value`) has never been
    # through a calibration curve. The label carries the two words the
    # reading prints and the value is the bare number.
    confidence = pct_on_record(data.get("confidence"))
    if confidence is not None and confidence > 1:
        confidence = confidence / 100
    conf_label = f"{SCORE_WORD} ({UNCALIBRATED_WORD})".upper()
    conf_text = UNREAD_DASH if confidence is None else score_number(confidence)
    conf_color = _GRAY if confidence is None else _CYAN
    vol_x = data.get("volume_x", 0)
    summary = data.get("summary", "")
    strategy_type = data.get("strategy_type", "").upper()

    is_long = direction == "LONG"
    dir_color = _GREEN if is_long else _RED

    # ── Price formatter ──
    def _fmt(price) -> str:
        # `not price` rather than `price == 0`: an unread price is None,
        # and `None == 0` is False, so it fell through to `None >= 100`
        # and raised. Guarded at the boundary so no call site has to
        # remember — the rule CLAUDE.md records for _fmt_price.
        if not price:
            return "—"
        if price >= 100:
            return f"${price:,.2f}"
        elif price >= 1:
            return f"${price:.4f}"
        elif price >= 0.01:
            return f"${price:.5f}"
        else:
            return f"${price:.6f}"

    y = PAD

    # ── Gold accent line at top ──
    draw.rectangle([0, 0, W, 3], fill=_ACCENT_GOLD)

    # ── Header row: #1 BIO  [LONG]   0.3x BID ──
    rank_text = f"#{rank}"
    draw.text((PAD, y + 2), rank_text, fill=_GRAY, font=font_badge)
    rank_w = draw.textlength(rank_text, font=font_badge)

    draw.text((PAD + rank_w + 6, y - 2), symbol, fill=_WHITE, font=font_title)
    sym_w = draw.textlength(symbol, font=font_title)

    # Direction badge
    badge_x = PAD + rank_w + 6 + sym_w + 12
    badge_h = 22
    badge_tw = draw.pill(badge_x, y + 1, direction, dir_color, font_badge, h=badge_h) - 4

    # Strategy type badge (after direction)
    if strategy_type:
        st_x = badge_x + badge_tw + 10
        st_color = {
            "SCALP": (180, 80, 220),    # purple
            "INTRADAY": (60, 140, 220),  # blue
            "SWING": (220, 160, 40),     # amber
            "POSITION": (40, 180, 120),  # teal
        }.get(strategy_type, _GRAY)
        draw.pill(st_x, y + 1, strategy_type, st_color, font_badge, h=badge_h)

    # Volume indicator (right side)
    if vol_x > 0:
        vol_text = f"{vol_x:.1f}x BID"
        vol_tw = draw.textlength(vol_text, font=font_badge)
        draw.text((W - PAD - vol_tw, y + 4), vol_text, fill=_CYAN, font=font_badge)

    y += 40

    # ── Separator ──
    draw.hairline(PAD, y, W - PAD)
    y += 12

    # ── Grid cells ──
    def _draw_cell(x: int, y: int, label: str, value: str,
                   value_color=_WHITE, w: int = CELL_W) -> None:
        draw.tile(x, y, w, CELL_H, label, value, value_color, font_label, font_value, label_color=_GRAY)

    # Row 1: Entry | Stop Loss
    col1_x = PAD
    col2_x = PAD + CELL_W + CELL_GAP
    _draw_cell(col1_x, y, "ENTRY", _fmt(entry), _WHITE)
    _draw_cell(col2_x, y, "STOP LOSS", _fmt(sl), _RED)
    y += CELL_H + CELL_GAP

    # Row 2: TP1 | TP2 (or R:R if no TP2)
    _draw_cell(col1_x, y, "TP1", _fmt(tp1), _GREEN)
    if tp2 and tp2 > 0:
        _draw_cell(col2_x, y, "TP2", _fmt(tp2), _GREEN)
    else:
        _draw_cell(col2_x, y, "R:R", rr_cell, _CYAN)
    y += CELL_H + CELL_GAP

    # Row 3: Margin | R:R (or Margin | Confidence)
    conf_drawn = False
    if margin and margin > 0:
        margin_text = f"${margin:,.1f}" if margin >= 1 else f"${margin:.2f}"
        _draw_cell(col1_x, y, "MARGIN", margin_text, _WHITE)
    else:
        _draw_cell(col1_x, y, conf_label, conf_text, conf_color)
        conf_drawn = True

    if tp2 and tp2 > 0:
        _draw_cell(col2_x, y, "R:R", rr_cell, _CYAN)
    else:
        if margin and margin > 0:
            _draw_cell(col2_x, y, conf_label, conf_text, conf_color)
        else:
            if rsi:
                _draw_cell(col2_x, y, "RSI", f"{rsi:.1f}", _YELLOW if rsi > 70 or rsi < 30 else _WHITE)
            elif not conf_drawn:
                # "SCORE" is a second LABEL for `confidence`, not a second
                # field: this renderer reads no `score` key and its docstring
                # lists only `confidence`. With no margin, no TP2 and no RSI
                # both cells were reached, so one reading was drawn twice
                # under two names -- which tells a reader they are two
                # readings that agree. `conf_drawn` is what the comment here
                # used to CLAIM and the code did not check; driving the card
                # is what said so.
                _draw_cell(col2_x, y, conf_label, conf_text, conf_color)
    y += CELL_H + CELL_GAP

    # ── Smart money row: a context line the website read (Nansen through
    # Flovia), printed as answered, three absences and three words; it feeds
    # nothing above it (`tests/test_smart_money_is_a_line_and_never_a_verdict.py`) ──
    sm_text, sm_color = _smart_money_cell(data)
    _draw_cell(PAD, y, "SMART MONEY 24H (NANSEN)", sm_text, sm_color, w=W - PAD * 2)
    y += CELL_H + CELL_GAP + 4

    # ── Pattern badge ──
    if pattern:
        badge_y = y
        icon = "\u26a0"  # ⚠
        draw.pill(PAD, badge_y, f"{icon} {pattern}", _YELLOW, font_badge, h=26, pad=12)
        y += 34

    # ── Summary line ──
    if summary:
        draw.text((PAD, y + 2), summary, fill=_GRAY, font=font_summary)
        y += 22
    elif rsi:
        bias = "LONG bias" if is_long else "SHORT bias"
        vol_part = f" | Vol {vol_x:.1f}x avg" if vol_x else ""
        # The FOURTH site of the same figure, and the one a scan for the three
        # cells would miss -- driving the card is what found it, by raising
        # on `None.__format__`. The score is OMITTED rather than printed as a
        # zero: the bias and the RSI beside it are real readings and must not
        # be lost with it, which is the `omit` strategy for a composite line.
        score_part = "" if confidence is None else f" | {score_text(confidence)}"
        auto_summary = f"{bias} | RSI {rsi:.1f}{score_part}{vol_part}"
        draw.text((PAD, y + 2), auto_summary, fill=_GRAY, font=font_summary)
        y += 22

    # ── Gold accent line at bottom, on a card trimmed to what it drew ──
    H = y + 30
    img = _T.crop(img, W, H)
    draw = _T.Draw(img)
    draw.rectangle([0, H - 3, W, H], fill=_ACCENT_GOLD)

    # ── RUNECLAW watermark ──
    draw.wordmark(W, H, PAD, font_small)

    # ── Export ──
    return _T.export(img)


def card_rr_text(idea) -> str:
    """The R:R cell: the price ratio and what the fees leave of it.

    `trade_costs.rr_words`, except where it would overflow the cell: a target
    the fees eat reads "loses after fees" rather than the full sentence. A
    dash where `printed_rr` says the levels print as one price.
    """
    from bot.core.trade_costs import net_reward_risk, rr_words
    if printed_rr(idea.entry_price, idea.stop_loss, idea.take_profit) is None:
        return "\u2014"
    costed = net_reward_risk(idea.entry_price, idea.stop_loss, idea.take_profit,
                             order_type=getattr(idea, "order_type", None))
    if costed is not None and costed.net is None:
        return f"{costed.gross:.1f} (loses after fees)"
    return rr_words(costed, suffix="")


def signal_card_from_idea(idea, rank: int = 1, scan_data: Optional[Dict] = None) -> bytes:
    """Build signal card data from a TradeIdea and render it.

    Args:
        idea: TradeIdea object
        rank: Position in scan results (1-based)
        scan_data: Optional dict with extra scan fields (rsi, volume, pattern, etc.)

    Returns:
        PNG bytes
    """
    import re as _re
    sd = scan_data or {}

    # Extract RSI from idea reasoning if not in scan_data
    rsi = sd.get("rsi", 0)
    if not rsi and hasattr(idea, "reasoning") and idea.reasoning:
        m = _re.search(r'RSI[=:\s]+(\d+\.?\d*)', idea.reasoning, _re.IGNORECASE)
        if m:
            rsi = float(m.group(1))

    # Extract pattern from reasoning
    pattern = sd.get("pattern", "")
    if not pattern and hasattr(idea, "reasoning") and idea.reasoning:
        # Look for common patterns mentioned
        _patterns = [
            "Double Bottom", "Double Top", "Head & Shoulders", "Inverse H&S",
            "Bull Flag", "Bear Flag", "Ascending Triangle", "Descending Triangle",
            "Cup & Handle", "Falling Wedge", "Rising Wedge", "Breakout",
            "Pullback", "Liquidity Sweep", "Elliott Wave",
        ]
        reasoning_lower = idea.reasoning.lower()
        for p in _patterns:
            if p.lower() in reasoning_lower:
                pattern = p
                break

    # Extract volume info
    vol_x = sd.get("volume_x", sd.get("vol_spike", 0))
    if not vol_x and hasattr(idea, "reasoning") and idea.reasoning:
        m = _re.search(r'vol[_\s]*spike[=:\s]*([\d.]+)', idea.reasoning, _re.IGNORECASE)
        if m:
            vol_x = float(m.group(1))
        else:
            m = _re.search(r'Vol\s+([\d.]+)x', idea.reasoning)
            if m:
                vol_x = float(m.group(1))

    # Extract regime/mode for summary
    regime = ""
    if hasattr(idea, "reasoning") and idea.reasoning:
        m = _re.search(r'Regime[=:\s]*(\w+)', idea.reasoning, _re.IGNORECASE)
        if m:
            regime = m.group(1)

    # Build summary line
    summary = sd.get("summary", "")
    if not summary:
        dir_str = idea.direction.value if hasattr(idea.direction, "value") else str(idea.direction)
        parts = [f"{dir_str} bias"]
        if rsi:
            parts.append(f"RSI {rsi:.1f}")
        # The card and its caption are built in one function
        # (`_send_idea_with_door`), and this line read `idea.confidence` --
        # the CALIBRATED figure -- while the caption read the raw blend. One
        # message, two numbers. `displayed_confidence` is the one reading.
        _conf_read = displayed_confidence(idea)
        if _conf_read.measured:
            parts.append(_conf_read.text())
        if vol_x:
            parts.append(f"Vol {vol_x:.1f}x avg")
        if regime:
            parts.append(regime)
        summary = " | ".join(parts)

    data = {
        "rank": rank,
        "symbol": idea.asset,
        "direction": idea.direction.value if hasattr(idea.direction, "value") else str(idea.direction),
        "entry": idea.entry_price,
        "stop_loss": idea.stop_loss,
        "tp1": idea.take_profit,
        "tp2": sd.get("tp2", 0),
        "margin_usd": sd.get("margin_usd", sd.get("position_size_usd", 0)),
        # `risk_reward_ratio` is the GATE's figure and stays what it is. What
        # a card may print is a different question: the ratio cancels the ATR,
        # so it read 4.8 over an entry, a stop and a target that were one
        # price at this card's own precision.
        "rr": printed_rr(idea.entry_price, idea.stop_loss, idea.take_profit),
        "rr_text": card_rr_text(idea),
        "pattern": pattern,
        "rsi": rsi,
        # The raw-scale reading every gate on this page compares against, so
        # the cell cannot show a number no gate used. None for a hand-typed
        # ticket's stamp, which `pct_on_record` then renders as a dash rather
        # than as the 100% `build_manual_idea` writes.
        "confidence": displayed_confidence(idea).value,
        "volume_x": vol_x,
        "summary": summary,
        "strategy_type": getattr(idea, "strategy_type", ""),
    }
    # The website's smart-money line for this symbol, printed as the website
    # answered it (read, or not read with the reason); a context line, never
    # an input to the score above it.
    if sd.get("smart_money") is not None:
        data["smart_money"] = sd["smart_money"]
    else:
        from bot.utils.context_pull import smart_money_reading
        data["smart_money"] = smart_money_reading(idea.asset)
    return render_signal_card(data)


# ═══════════════════════════════════════════════════════════════════
# SCAN RESULTS CARD — multi-setup overview for /fullscan & /deepscan
# ═══════════════════════════════════════════════════════════════════

def score_colour(score_pct, setup_floor: Optional[float] = None):
    """The colour of a scan card's score pill.

    With ``setup_floor`` (the /fullscan card passes `SETUP_SCORE_FLOOR`) green
    is the floor the card was listed for, the one reading the Telegram mark
    and the website's SETUP status use: a listed setup at 57 was painted red
    off a 75 nobody else read. Without one (a strategy's own setups) the card
    keeps its 75 / 60 scale. ``score_pct`` may be fractional, and should be
    when a floor is given: the pill's printed integer truncates (0.57 prints
    56), and a colour judged off it would miss a floor of 0.57.
    """
    if setup_floor is not None:
        # 1e-9: 0.55 x 100 is 55.000000000000007 in floating point.
        return _GREEN if score_pct >= setup_floor * 100.0 - 1e-9 else \
            _YELLOW if score_pct >= 40 else _RED
    return _GREEN if score_pct >= 75 else _YELLOW if score_pct >= 60 else _RED


def render_scan_results_card(
    setups: list[Dict[str, Any]],
    btc_gate: Optional[Dict[str, Any]] = None,
    scan_label: str = "LIVE SCAN",
    timestamp: str = "",
    setup_floor: Optional[float] = None,
) -> bytes:
    """Render a styled PNG card showing scan results overview.

    ``setup_floor`` keys the score colour to the floor the setups were listed
    for (`score_colour`)."""
    if not _T.pillow_available():
        log.warning("Pillow not installed, cannot render scan card")
        return b""

    W = 520
    PAD = 18
    ROW_H = 112
    GATE_H = 70
    HEADER_H = 50
    FOOTER_H = 30
    MAX_SETUPS = 6

    n = min(len(setups), MAX_SETUPS)
    H = HEADER_H + (GATE_H if btc_gate else 0) + n * ROW_H + FOOTER_H + PAD

    img, draw = _T.new_card(W, H)

    _font = _T.font

    f_header = _font(18, bold=True)
    f_rank = _font(14, bold=True)
    f_label = _font(10)
    f_value = _font(13, bold=True)
    f_badge = _font(11, bold=True)
    f_small = _font(10)
    f_gate_sub = _font(11)

    def _fmt(price) -> str:
        # `not price` rather than `price == 0`: an unread price is None,
        # and `None == 0` is False, so it fell through to `None >= 100`
        # and raised. Guarded at the boundary so no call site has to
        # remember — the rule CLAUDE.md records for _fmt_price.
        if not price:
            return "\u2014"
        if price >= 1000:
            return f"${price:,.2f}"
        elif price >= 1:
            return f"${price:.4f}"
        elif price >= 0.01:
            return f"${price:.5f}"
        else:
            return f"${price:.6f}"

    y = 0
    draw.rectangle([0, 0, W, 3], fill=_ACCENT_GOLD)
    y = 8

    title = f"RUNECLAW {scan_label}"
    draw.text((PAD, y + 4), title, fill=_WHITE, font=f_header)
    if timestamp:
        ts_w = draw.textlength(timestamp, font=f_small)
        draw.text((W - PAD - ts_w, y + 8), timestamp, fill=_GRAY, font=f_small)
    y += HEADER_H - 10

    if btc_gate:
        gate_y = y
        draw.rounded_rectangle(
            [PAD, gate_y, W - PAD, gate_y + GATE_H - 8],
            radius=8, fill=_CARD_BG, outline=_BORDER)
        g_price = btc_gate.get("price", 0)
        g_sma = btc_gate.get("sma20", 0)
        g_rsi = btc_gate.get("rsi", 0)
        g_vwap = btc_gate.get("vs_vwap", 0)
        g_label = btc_gate.get("label", "OPEN")
        gate_color = _GREEN if g_label == "OPEN" else _YELLOW if g_label == "CAUTION" else _RED
        draw.text((PAD + 12, gate_y + 8), "BTC GATE", fill=_GRAY, font=f_label)
        draw.text((PAD + 80, gate_y + 8), g_label, fill=gate_color, font=f_badge)
        gate_detail = (
            f"${g_price:,.0f}  |  SMA20 ${g_sma:,.0f}  "
            f"({'+' if g_vwap >= 0 else ''}{g_vwap:.1f}%)  RSI {g_rsi:.0f}"
        )
        draw.text((PAD + 12, gate_y + 30), gate_detail, fill=_WHITE, font=f_gate_sub)
        y += GATE_H

    for i, s in enumerate(setups[:MAX_SETUPS]):
        row_y = y + i * ROW_H
        sym = s.get("sym", "???").replace("/USDT", "").replace(":USDT", "")
        direction = s.get("dir", "LONG").upper()
        entry = s.get("entry", s.get("price", 0))
        sl = s.get("sl", 0)
        tp = s.get("tp", 0)
        rr = s.get("rr", 0)
        rsi = s.get("rsi", 0)
        # None, or absent, is a ratio nobody measured: the stat is left off
        # the card (omit), never drawn as 0x.
        vol_ratio = s.get("vol_ratio")
        if isinstance(vol_ratio, bool) or not isinstance(vol_ratio, (int, float)):
            vol_ratio = 0
        score = s.get("score", 0)
        score_pct = int(score * 100) if score <= 1 else int(score)
        dir_color = _GREEN if direction == "LONG" else _RED
        score_color = score_colour(score * 100 if score <= 1 else score, setup_floor)

        draw.rounded_rectangle(
            [PAD, row_y + 4, W - PAD, row_y + ROW_H - 4],
            radius=8, fill=_CARD_BG, outline=_BORDER)

        rx = PAD + 12
        ry = row_y + 12
        rank_text = f"#{i + 1}"
        draw.text((rx, ry + 2), rank_text, fill=_GRAY, font=f_badge)
        rx += draw.textlength(rank_text, font=f_badge) + 8
        draw.text((rx, ry - 2), sym, fill=_WHITE, font=f_rank)
        rx += draw.textlength(sym, font=f_rank) + 10
        draw.pill(rx, ry, direction, dir_color, f_badge, h=20)

        # Under the SCORE label, a bare number: a setup's confidence or the
        # scanner's momentum score, and neither is a probability, so the
        # percent sign this drew read as one.
        _score_txt = str(score_pct)
        pill_w = draw.textlength(_score_txt, font=f_rank) + 20
        score_x = W - PAD - 12 - pill_w
        draw.pill(score_x, ry - 2, _score_txt, score_color, f_rank, h=24, pad=10)
        sc_lbl_w = draw.textlength("SCORE", font=f_label)
        draw.text((score_x - 8 - sc_lbl_w, ry + 5), "SCORE", fill=_GRAY, font=f_label)

        dy = ry + 26
        col_w = (W - PAD * 2 - 24) // 3
        c1 = PAD + 12
        c2 = c1 + col_w
        c3 = c2 + col_w

        draw.text((c1, dy), "ENTRY", fill=_GRAY, font=f_label)
        draw.text((c1, dy + 14), _fmt(entry), fill=_WHITE, font=f_value)

        sl_dist = abs(entry - sl) / entry * 100 if entry > 0 and sl > 0 else 0
        draw.text((c2, dy), "STOP LOSS", fill=_GRAY, font=f_label)
        sl_text = _fmt(sl)
        if sl_dist > 0:
            sl_text += f" ({sl_dist:.1f}%)"
        draw.text((c2, dy + 14), sl_text, fill=_RED, font=f_value)

        tp_dist = abs(tp - entry) / entry * 100 if entry > 0 and tp > 0 else 0
        draw.text((c3, dy), "TAKE PROFIT", fill=_GRAY, font=f_label)
        tp_text = _fmt(tp)
        if tp_dist > 0:
            tp_text += f" ({tp_dist:.1f}%)"
        draw.text((c3, dy + 14), tp_text, fill=_GREEN, font=f_value)

        dy2 = dy + 36
        stats_parts = []
        if rr > 0:
            # Gross and after fees (`trade_costs.rr_words`), at the row's own
            # order type: a scan row is a pullback limit, a setup carries its
            # idea's.
            from bot.core.trade_costs import net_reward_risk, rr_words
            stats_parts.append("R:R " + rr_words(
                net_reward_risk(entry, sl, tp, order_type=s.get("order_type")), suffix=":1"))
        if rsi > 0:
            stats_parts.append(f"RSI {rsi:.0f}")
        if vol_ratio > 0:
            stats_parts.append(f"Vol {vol_ratio:.1f}x")
        draw.text((c1, dy2), "  |  ".join(stats_parts), fill=_DIM, font=f_small)

    footer_y = y + n * ROW_H + 4
    remaining = len(setups) - n
    if remaining > 0:
        draw.text((PAD, footer_y), f"+{remaining} more below threshold",
                  fill=_DIM, font=f_small)

    draw.rectangle([0, H - 3, W, H], fill=_ACCENT_GOLD)
    draw.wordmark(W, H, PAD, f_small)

    return _T.export(img)


# ═══════════════════════════════════════════════════════════════════
# PATTERNS CARD — styled PNG mirroring the deep-scan patterns readout
# ═══════════════════════════════════════════════════════════════════

def render_patterns_card(
    hits: list[Dict[str, Any]],
    scan_label: str = "DEEP SCAN",
    timestamp: str = "",
    subtitle: str = "",
    max_symbols: int = 8,
) -> bytes:
    """Render the deep-scan pattern observations as a PNG card.

    Mirrors the text readout: one block per symbol with a header
    (direction arrow, symbol, price, change %, RSI), the top chart patterns
    each with a confidence bar, and a row of candlestick badges.

    Args:
        hits: list of dicts with keys ``symbol``, ``price``, ``chg``, ``rsi``,
            ``vol_spike``, ``chart_patterns`` (list of {name, signal,
            confidence}), ``candle_patterns`` (dict name->signal).
        scan_label: e.g. "DEEP SCAN 4H".
        timestamp: right-aligned header timestamp.
        subtitle: small line under the title (e.g. "100 symbols · 4h").
        max_symbols: cap the number of symbol blocks drawn.

    Returns:
        PNG bytes (empty bytes if Pillow is unavailable).
    """
    if not _T.pillow_available():
        log.warning("Pillow not installed, cannot render patterns card")
        return b""

    W = 560
    PAD = 18
    HEADER_H = 64
    FOOTER_H = 26
    HDR_ROW = 26       # per-symbol header line
    PAT_ROW = 22       # per chart-pattern row
    CANDLE_ROW = 22    # candle badge line
    BLOCK_PAD = 22     # top+bottom padding inside a block panel
    GAP = 10           # gap between blocks

    shown = [h for h in (hits or [])][:max_symbols]

    def _block_h(h: Dict[str, Any]) -> int:
        n_pat = min(len(h.get("chart_patterns") or []), 3)
        has_candle = bool(h.get("candle_patterns"))
        return BLOCK_PAD + HDR_ROW + n_pat * PAT_ROW + (CANDLE_ROW if has_candle else 0)

    body_h = sum(_block_h(h) + GAP for h in shown) if shown else 60
    H = HEADER_H + body_h + FOOTER_H

    img, draw = _T.new_card(W, H)

    _font = _T.font

    f_header = _font(18, bold=True)
    f_sub = _font(10)
    f_sym = _font(14, bold=True)
    f_price = _font(12, bold=True)
    f_label = _font(10)
    f_pat = _font(11)
    f_small = _font(10)

    def _fmt(price) -> str:
        # This copy had NO zero guard at all, so an unread price reached the
        # comparison directly. Same fix as its seven siblings.
        if not price:
            return "—"
        if price >= 1000:
            return f"${price:,.2f}"
        elif price >= 1:
            return f"${price:.4f}"
        elif price >= 0.01:
            return f"${price:.5f}"
        return f"${price:.6f}"

    def _sig_color(sig: str):
        return _GREEN if sig == "bullish" else _RED if sig == "bearish" else _GRAY

    # ── Header ──
    draw.rectangle([0, 0, W, 3], fill=_ACCENT_GOLD)
    title = f"RUNECLAW {scan_label}"
    draw.text((PAD, 12), title, fill=_WHITE, font=f_header)
    if timestamp:
        ts_w = draw.textlength(timestamp, font=f_small)
        draw.text((W - PAD - ts_w, 16), timestamp, fill=_GRAY, font=f_small)
    if subtitle:
        draw.text((PAD, 38), subtitle, fill=_GRAY, font=f_sub)

    y = HEADER_H

    if not shown:
        draw.text((PAD, y + 8), "No actionable patterns detected.",
                  fill=_GRAY, font=f_pat)
    for h in shown:
        bh = _block_h(h)
        draw.rounded_rectangle(
            [PAD, y, W - PAD, y + bh], radius=8, fill=_CARD_BG, outline=_BORDER)

        sym = str(h.get("symbol", "?")).replace("/USDT", "").replace(":USDT", "")
        price = float(h.get("price", 0) or 0)
        chg = pct_on_record(h.get("chg"))
        rsi = float(h.get("rsi", 0) or 0)

        # Direction arrow from change. A MEASURED flat keeps the neutral dot
        # -- it is a reading -- and an UNREAD one gets the question mark,
        # because "flat" and "nobody looked" are different facts and the dot
        # said both.
        if chg is None:
            arrow, arrow_c = "?", _GRAY
        elif chg > 0:
            arrow, arrow_c = "▲", _GREEN     # ▲
        elif chg < 0:
            arrow, arrow_c = "▼", _RED       # ▼
        else:
            arrow, arrow_c = "●", _GRAY      # ●

        hx = PAD + 14
        hy = y + 12
        draw.text((hx, hy + 1), arrow, fill=arrow_c, font=f_price)
        hx += draw.textlength(arrow, font=f_price) + 8
        draw.text((hx, hy - 1), sym, fill=_WHITE, font=f_sym)
        hx += draw.textlength(sym, font=f_sym) + 12
        draw.text((hx, hy + 1), _fmt(price), fill=_CYAN, font=f_price)
        hx += draw.textlength(_fmt(price), font=f_price) + 12
        chg_c = _GRAY if chg is None else (
            _GREEN if chg > 0 else _RED if chg < 0 else _GRAY)
        chg_txt = CHANGE_UNREAD if chg is None else f"{chg:+.1f}%"
        draw.text((hx, hy + 1), chg_txt, fill=chg_c, font=f_price)

        # RSI badge, right aligned.
        rsi_tag = " OB" if rsi > 70 else " OS" if rsi < 30 else ""
        rsi_c = _RED if rsi > 70 else _GREEN if rsi < 30 else _GRAY
        rsi_txt = f"RSI {rsi:.0f}{rsi_tag}"
        if h.get("vol_spike"):
            rsi_txt += "  VOL"
        rsi_w = draw.textlength(rsi_txt, font=f_price)
        draw.text((W - PAD - 14 - rsi_w, hy + 1), rsi_txt, fill=rsi_c, font=f_price)

        ry = hy + HDR_ROW
        # ── Chart patterns with the detector's score ──
        # The number after the bar is the detector's 0-100 score, never a
        # percent (`pattern_score_text`); the footer names it once.
        bar_w = 96
        bar_x = W - PAD - 14 - 44 - bar_w  # leave room for the score after the bar
        for cp in (h.get("chart_patterns") or [])[:3]:
            sig = str(cp.get("signal", "neutral"))
            sc = _sig_color(sig)
            conf = pattern_score_value(cp.get("confidence"))
            # signal dot
            draw.ellipse([PAD + 16, ry + 4, PAD + 24, ry + 12], fill=sc)
            name = str(cp.get("name", ""))
            # truncate long names so they don't collide with the bar
            while name and draw.textlength(name, font=f_pat) > (bar_x - (PAD + 30) - 8):
                name = name[:-1]
            draw.text((PAD + 30, ry + 1), name, fill=_WHITE, font=f_pat)
            # bar track + fill
            draw.rounded_rectangle([bar_x, ry + 3, bar_x + bar_w, ry + 12],
                                   radius=4, fill=_DIM)
            fill_w = int(max(0.0, min(1.0, conf)) * bar_w) if conf is not None else 0
            if fill_w > 0:
                draw.rounded_rectangle([bar_x, ry + 3, bar_x + fill_w, ry + 12],
                                       radius=4, fill=sc)
            draw.text((bar_x + bar_w + 8, ry),
                      score_number(conf) if conf is not None else UNREAD_DASH,
                      fill=_GRAY, font=f_small)
            ry += PAT_ROW

        # ── Candlestick badges ──
        candles = h.get("candle_patterns") or {}
        if candles:
            cx = PAD + 16
            # Small drawn candlestick icon (DejaVu has no emoji glyph): a wick
            # line through a filled body.
            draw.line([cx + 4, ry + 1, cx + 4, ry + 15], fill=_YELLOW, width=1)
            draw.rectangle([cx + 1, ry + 4, cx + 7, ry + 12], fill=_YELLOW)
            cx += 14
            for k, v in list(candles.items())[:4]:
                cc = _sig_color(str(v))
                # colored dot + name
                draw.ellipse([cx, ry + 5, cx + 7, ry + 12], fill=cc)
                cx += 11
                label = str(k)
                draw.text((cx, ry + 1), label, fill=_GRAY, font=f_small)
                cx += draw.textlength(label, font=f_small) + 12

        y += bh + GAP

    # ── Footer ──
    draw.rectangle([0, H - 3, W, H], fill=_ACCENT_GOLD)
    # What the number beside each bar is: the detector's score, which nothing
    # has measured, and never a percent.
    foot = (f"Bars: {PATTERN_SCORE_WORD} 0-100, {UNMEASURED_WORD} · "
            f"observations, not signals")
    draw.text((PAD, H - 20), foot, fill=_DIM, font=f_small)
    draw.wordmark(W, H, PAD, f_small)

    return _T.export(img)


# ═══════════════════════════════════════════════════════════════════
# POSITION CARD — styled PNG for open/closed position monitoring
# ═══════════════════════════════════════════════════════════════════

def render_position_card(data: Dict[str, Any]) -> bytes:
    """Render a live position status as a styled PNG card.

    Args:
        data: Dict with keys:
            - symbol: str (e.g. "GRASS/USDT")
            - direction: str ("LONG" or "SHORT")
            - is_live: bool
            - entry: float
            - now: float (current price)
            - pnl_pct: float (e.g. -0.17)
            - pnl_usd: float (e.g. -0.87)
            - net_pnl: float (after fees)
            - fees: float
            - size_usd: float
            - leverage: float
            - hold_time: str (e.g. "2m", "1.4h")
            - rr: float (R:R ratio)
            - sl: float
            - tp: float
            - sl_pct: float (distance %)
            - tp_pct: float (distance %)
            - sl_status: str ("on exchange" or "bot-managed")
            - tp_status: str
            - rsi: float (optional)
            - rsi_label: str (optional, "oversold"/"neutral"/"overbought")
            - structure: str (optional, trend narrative)

    Returns:
        PNG bytes
    """
    if not _T.pillow_available():
        log.warning("Pillow not installed, cannot render position card")
        return b""

    W, H = 520, 480
    PAD = 20

    img, draw = _T.new_card(W, H)

    _font = _T.font

    f_title = _font(24, bold=True)
    f_label = _font(10)
    f_value = _font(14, bold=True)
    f_big = _font(18, bold=True)
    f_small = _font(10)
    f_badge = _font(12, bold=True)

    # ── Extract data ──
    symbol = data.get("symbol", "???").replace("/USDT", "").replace(":USDT", "")
    direction = data.get("direction", "LONG").upper()
    is_live = data.get("is_live", True)
    entry = data.get("entry", 0)
    now_px = data.get("now", 0)
    # NO DEFAULT on the three P&L reads. The `pnl_unknown` logic below tests
    # `is None` — correctly, per "test `is None`, not falsiness" — but a
    # `.get(key, 0)` default converts an ABSENT key to 0 before that test can
    # ever see it, so the muted/unknown path was reachable only when a caller
    # passed an explicit None. An omitted key rendered as a measured
    # break-even, in green, on a card about real money. The check was right and
    # the read upstream of it was throwing away the evidence.
    pnl_pct = data.get("pnl_pct")
    pnl_usd = data.get("pnl_usd")
    net_pnl = data.get("net_pnl")
    # `_num`, not `.get(k, default)`: the producer for an ORPHAN row
    # (bot/formatters/orphan_position.py) returns an explicit None for every
    # field the venue did not report, and a default never fires against a
    # stored None. `f"${size_usd:,.2f}"` and `leverage > 1` then raised — the
    # caller catches it, so the card silently vanished and the text fell
    # through instead, which is why this went unseen.
    fees = _num(data.get("fees"))
    size_usd = _num(data.get("size_usd"))
    leverage = _num(data.get("leverage"))
    hold_time = data.get("hold_time", "")
    rr = _num(data.get("rr"))
    sl = _num(data.get("sl"))
    tp = _num(data.get("tp"))
    sl_pct = _num(data.get("sl_pct"))
    tp_pct = _num(data.get("tp_pct"))
    sl_status = data.get("sl_status", "")
    tp_status = data.get("tp_status", "")
    rsi = data.get("rsi", 0)
    rsi_label = data.get("rsi_label", "")
    structure = data.get("structure", "")

    is_long = direction == "LONG"
    dir_color = _GREEN if is_long else _RED
    # GROSS sign (matches pnl_pct, the hero %, the current-price cell, and the
    # card's overall accent) -- kept separate from the NET-of-fees sign below.
    # A small favorable price move that fees eat into (net negative on a gross
    # positive move, or vice versa) previously showed the gross "+0.60%" in
    # red/loss color right next to a negative net dollar figure in the SAME
    # line, reading as self-contradictory even though both numbers were
    # individually correct.
    # An UNREADABLE live PnL is not a flat one.
    #
    # The caller sets these to None when the current price could not be
    # fetched. They used to arrive as 0.0, and 0.0 renders "+0.00%" beside a
    # green accent stripe — a position that may be 15% underwater presented as
    # exactly break-even, in an image, about real money. _fmt() already drew an
    # unreadable PRICE as "—"; the PnL derived from that same missing price
    # kept claiming a number.
    pnl_unknown = pnl_pct is None or pnl_usd is None
    if pnl_unknown:
        pnl_pct = 0.0 if pnl_pct is None else pnl_pct
        pnl_usd = 0.0 if pnl_usd is None else pnl_usd
    net_unknown = net_pnl is None
    if net_unknown:
        net_pnl = 0.0
    pnl_positive = pnl_pct >= 0
    # Neutral, not green: colour is a claim too, and the stripe runs the full
    # width of the card.
    pnl_color = _MUTED if pnl_unknown else (_GREEN if pnl_positive else _RED)
    # NET (after-fee) sign -- used ONLY for the dedicated "NET PnL" cell below,
    # which can legitimately disagree with the gross sign once fees are
    # subtracted.
    net_positive = net_pnl >= 0
    net_color = _MUTED if net_unknown else (_GREEN if net_positive else _RED)

    def _fmt(price) -> str:
        # `not price` rather than `price == 0`: an unread price is None,
        # and `None == 0` is False, so it fell through to `None >= 100`
        # and raised. Guarded at the boundary so no call site has to
        # remember — the rule CLAUDE.md records for _fmt_price.
        if not price:
            return "—"
        if price >= 100:
            return f"{price:,.2f}"
        elif price >= 1:
            return f"{price:.4f}"
        elif price >= 0.01:
            return f"{price:.5f}"
        else:
            return f"{price:.6f}"

    y = PAD

    # ── Accent stripe ──
    stripe_color = _MUTED if pnl_unknown else (_GREEN if pnl_positive else _RED)
    draw.rectangle([0, 0, W, 4], fill=stripe_color)

    # ── Header: SYMBOL  [LONG]  LIVE ──
    draw.text((PAD, y), symbol, fill=_WHITE, font=f_title)
    sym_w = draw.textlength(symbol, font=f_title)

    badge_x = PAD + sym_w + 12
    badge_tw = draw.pill(badge_x, y + 2, direction, dir_color, f_badge, h=20) - 4

    # Which book: a live position wears the accent of a real fill, a paper
    # one says so rather than saying nothing.
    mode_x = badge_x + badge_tw + 12
    if is_live:
        draw.pill(mode_x, y + 2, "LIVE", _GREEN, f_badge, h=20)
    else:
        draw.pill(mode_x, y + 2, "PAPER", _GRAY, f_badge, h=20)

    y += 34

    # ── PnL Hero Row ──
    pnl_sign = "+" if pnl_pct >= 0 else ""
    pnl_text = "—" if pnl_unknown else f"{pnl_sign}{pnl_pct:.2f}%"
    draw.text((PAD, y), pnl_text, fill=pnl_color, font=_T.font(34, weight="bold"))
    pnl_w = draw.textlength(pnl_text, font=_T.font(34, weight="bold"))

    # The producer names WHICH reading is missing; a mark that was read and a
    # margin that was not used to print "price unavailable" too.
    usd_text = (f"  ({data.get('pnl_unread') or 'price unavailable'})"
                if pnl_unknown else f"  ({signed_usd(pnl_usd)})")
    draw.text((PAD + pnl_w, y + 8), usd_text, fill=pnl_color, font=f_value)

    y += 42

    # ── Separator ──
    draw.hairline(PAD, y, W - PAD)
    y += 12

    # ── Entry / Now row ──
    CELL_W = (W - PAD * 3) // 2
    CELL_H = 52
    GAP = 10

    def _cell(x, cy, label, value, color=_WHITE, w=CELL_W):
        draw.tile(x, cy, w, CELL_H, label, value, color, f_label, f_value, label_color=_GRAY)

    c1 = PAD
    c2 = PAD + CELL_W + GAP

    _cell(c1, y, "ENTRY", _fmt(entry))
    _cell(c2, y, "NOW", _fmt(now_px), pnl_color)
    y += CELL_H + GAP

    # ── SL / TP row ──
    # A stop with no distance is still a stop: print the price and omit the
    # percentage rather than dropping the whole cell to an em dash.
    def _lvl(px, pct):
        if not px:
            return "—"
        return f"{_fmt(px)}  ({pct:.1f}%)" if pct is not None else _fmt(px)
    sl_text = _lvl(sl, sl_pct)
    tp_text = _lvl(tp, tp_pct)
    _cell(c1, y, f"STOP LOSS  {sl_status}", sl_text, _RED)
    _cell(c2, y, f"TAKE PROFIT  {tp_status}", tp_text, _GREEN)
    y += CELL_H + GAP

    # ── Size / Hold / R:R / Fees row ──
    lev_str = f" | {leverage:.0f}x" if leverage and leverage > 1 else ""
    size_text = "unread" if size_usd is None else f"${size_usd:,.2f}{lev_str}"
    _cell(c1, y, "SIZE", size_text)
    # THE ONE RENDERER. This carried `f"{rr:.1f}x" if rr else "\u2014"` -- and
    # `if rr` swallowed a MEASURED zero (both legs on record, the mark has
    # reached the target) along with the absence the dash is for. A second
    # spelling of the same three-valued rule is a second answer about what an
    # unreadable ratio looks like, so it asks `format_rr`.
    rr_str = format_rr(rr, "x", 1)
    _cell(c2, y, "R:R | HOLD", f"{rr_str} | {hold_time or '—'}")
    y += CELL_H + GAP

    # ── Score / Opened row: what the record says the signal scored, and when ──
    score_text_, score_color = _score_cell(data)
    _cell(c1, y, f"{SCORE_WORD} ({UNCALIBRATED_WORD})".upper(), score_text_, score_color)
    opened_text = _utc_text(data.get("opened_at"))
    _cell(c2, y, "OPENED", opened_text or "—", _WHITE if opened_text else _MUTED)
    y += CELL_H + GAP

    # ── Net PnL + Fees row ──
    net_text = "—" if net_unknown else f"{signed_usd(net_pnl)}"
    fees_text = "fees unread" if fees is None else f"fees ${fees:.2f}"
    full_w = W - PAD * 2
    _cell(c1, y, "NET PnL", f"{net_text}  ({fees_text})", net_color, w=full_w)
    y += CELL_H + GAP + 4

    # ── Market context line ──
    if rsi:
        ctx_parts = [f"RSI {rsi:.0f} ({rsi_label})"]
        if structure:
            ctx_parts.append(structure)
        ctx_text = " | ".join(ctx_parts)
        draw.text((PAD, y), ctx_text, fill=_GRAY, font=f_small)
        y += 18

    # ── Bottom stripe, on a card trimmed to what it drew ──
    H = y + 30
    img = _T.crop(img, W, H)
    draw = _T.Draw(img)
    draw.rectangle([0, H - 4, W, H], fill=stripe_color)

    # ── Watermark ──
    draw.wordmark(W, H, PAD, f_small)

    return _T.export(img)


def render_close_card(data: Dict[str, Any]) -> bytes:
    """Render a trade close confirmation as a styled PNG card.

    Args:
        data: Dict with keys:
            symbol, direction, reason, entry, exit, pnl_pct,
            pnl_usd (net), fees, size_usd, leverage, hold_time

    Returns:
        PNG bytes
    """
    if not _T.pillow_available():
        log.warning("Pillow not installed, cannot render close card")
        return b""

    W, H = 520, 400
    PAD = 20

    img, draw = _T.new_card(W, H)

    _font = _T.font

    f_title = _font(24, bold=True)
    f_label = _font(10)
    f_value = _font(14, bold=True)
    f_badge = _font(12, bold=True)
    f_small = _font(10)

    symbol = data.get("symbol", "???").replace("/USDT", "").replace(":USDT", "").replace("/", "")
    direction = data.get("direction", "LONG").upper()
    # TRI-STATE, the same conversion the POSITION card above already carries
    # and this one never got. Since the executor stopped substituting the entry
    # price for an unread exit, a close can legitimately carry a null PnL — and
    # `.get(k, 0)` only defaults a MISSING key, so a present None went straight
    # into `None >= 0`. Had that not raised, the accent would have been GREEN.
    pnl_usd = _num(data.get("pnl_usd"))
    _, reason = humanize_close_reason(data.get("reason", "closed"), pnl_usd)
    reason = reason.upper()
    entry = _num(data.get("entry"))
    exit_px = _num(data.get("exit"))
    # Hero %: prefer the LEVERAGED (margin) return so the close card matches
    # the live position card's basis. Live incident (TRIA 10x): the live card
    # showed +22.69% (margin) and the close card +2.66% (raw price move) for
    # the same winning trade — reading like the gain evaporated at close.
    #
    # NET FIRST. That fix picked the right BASIS and the wrong NUMBER on it:
    # `pnl_pct_margin` is price-move x leverage, so no fee has ever been inside
    # it. This file's own TRIA fixture is the proof and was self-consistent all
    # along — $1.89 net on $7.44 of margin is +25.40%, and the card printed
    # +26.62%, the 1.22-point gap being exactly its $0.09 of fees over that
    # margin. `_basis` names which question the hero answers so the two can
    # never again be told apart only by whoever wrote the producer.
    pnl_pct = _num(data.get("pnl_pct_margin_net"))
    _basis = "on margin, after fees"
    if pnl_pct is None:
        pnl_pct = _num(data.get("pnl_pct_margin"))
        _basis = "on margin, before fees"
    if pnl_pct is None:
        pnl_pct = _num(data.get("pnl_pct"))
        _basis = "price move"
    fees = _num(data.get("fees"))
    # `.get("size_usd", 0)` printed `SIZE $0.00` for a close whose margin the
    # venue never reported — a free position, stated as measured. It only ever
    # defaulted a MISSING key anyway, and the executor sends a present None.
    size_usd = _num(data.get("margin_usd"))
    if size_usd is None:
        size_usd = _num(data.get("size_usd"))
    leverage = _num(data.get("leverage")) or 1
    hold_time = data.get("hold_time", "")

    # Neutral, not green: colour is a claim, and this one runs the hero row,
    # the EXIT cell and the NET PnL cell.
    pnl_color = (_MUTED if pnl_usd is None
                 else (_GREEN if pnl_usd >= 0 else _RED))

    def _fmt(price) -> str:
        # `not price` rather than `price == 0`: an unread price is None,
        # and `None == 0` is False, so it fell through to `None >= 100`
        # and raised. Guarded at the boundary so no call site has to
        # remember — the rule CLAUDE.md records for _fmt_price.
        if not price:
            return "\u2014"
        if price >= 100:
            return f"{price:,.2f}"
        elif price >= 1:
            return f"{price:.4f}"
        elif price >= 0.01:
            return f"{price:.5f}"
        else:
            return f"{price:.6f}"

    y = PAD
    # The stripe runs the full width of the card and is read before any digit
    # on it, so it answers to the same tri-state as the numbers below.
    stripe_color = pnl_color
    draw.rectangle([0, 0, W, 4], fill=stripe_color)

    # ── Header: SYMBOL  [CLOSED]  reason ──
    draw.text((PAD, y), symbol, fill=_WHITE, font=f_title)
    sym_w = draw.textlength(symbol, font=f_title)

    badge_x = PAD + sym_w + 12
    badge_tw = draw.pill(badge_x, y + 2, "CLOSED", stripe_color, f_badge, h=20) - 4

    reason_x = badge_x + badge_tw + 16
    draw.text((reason_x, y + 5), reason, fill=_GRAY, font=f_badge)
    y += 34

    # ── PnL Hero Row ──
    pnl_text = ("unread" if pnl_pct is None
                else f"{'+' if pnl_pct >= 0 else ''}{pnl_pct:.2f}%")
    big_font = _T.font(34, weight="bold")
    draw.text((PAD, y), pnl_text, fill=pnl_color, font=big_font)
    pnl_tw = draw.textlength(pnl_text, font=big_font)
    usd_text = "" if pnl_usd is None else f"  ({signed_usd(pnl_usd)})"
    if usd_text:
        draw.text((PAD + pnl_tw, y + 8), usd_text, fill=pnl_color, font=f_value)
    # A percentage with no basis beside it is three different numbers wearing
    # one label — this card has shown the price move and the gross ROE under
    # the same 28pt type, for the same trade, on different days.
    y += 42
    if pnl_pct is not None:
        draw.text((PAD, y - 2), _basis, fill=_GRAY, font=f_small)
        y += 14

    draw.hairline(PAD, y, W - PAD)
    y += 12

    CELL_W = (W - PAD * 3) // 2
    CELL_H = 52
    GAP = 10
    c1 = PAD
    c2 = PAD + CELL_W + GAP

    def _cell(x, cy, label, value, color=_WHITE, w=CELL_W):
        draw.tile(x, cy, w, CELL_H, label, value, color, f_label, f_value, label_color=_GRAY)

    _cell(c1, y, "ENTRY", _fmt(entry or 0))
    _cell(c2, y, "EXIT",
          "unread" if exit_px is None else _fmt(exit_px), pnl_color)
    y += CELL_H + GAP

    lev_str = f" | {leverage:.0f}x" if leverage > 1 else ""
    # "MARGIN", not "SIZE". The cell prints the collateral and always did, and
    # the ambiguous word is how the same key came to carry the notional at some
    # producers and the margin at others — a factor of `leverage` apart.
    _cell(c1, y, "MARGIN",
          f"unread{lev_str}" if size_usd is None
          else f"${size_usd:,.2f}{lev_str}")
    # Every other cell in this block is three-valued -- EXIT, MARGIN and
    # NET PnL each say "unread" -- and this one printed `hold_time` raw, so
    # an absent hold drew a LABEL over an empty string: a section announcing
    # itself and then saying nothing, which is `_status_lines`' recorded
    # defect in an image.
    _cell(c2, y, f"{direction} | HOLD", hold_time or "unread")
    y += CELL_H + GAP

    # ── Score / Opened row ──
    score_text_, score_color = _score_cell(data)
    _cell(c1, y, f"{SCORE_WORD} ({UNCALIBRATED_WORD})".upper(), score_text_, score_color)
    opened_text = _utc_text(data.get("opened_at"))
    _cell(c2, y, "OPENED", opened_text or "—", _WHITE if opened_text else _MUTED)
    y += CELL_H + GAP

    net_text = "unread" if pnl_usd is None else f"{signed_usd(pnl_usd)}"
    fees_text = "fees unread" if fees is None else f"fees ${fees:.2f}"
    full_w = W - PAD * 2
    _cell(c1, y, "NET PnL", f"{net_text}  ({fees_text})", pnl_color, w=full_w)
    y += CELL_H + GAP + 4

    # ── Verification status row ──
    confirmed = data.get("confirmed", None)
    if confirmed is not None:
        verify_color = _GREEN if confirmed else (200, 150, 50)
        verify_text = "CONFIRMED" if confirmed else "UNCONFIRMED"
        verify_icon = "\u2705 " if confirmed else "\u26a0\ufe0f "
        draw.text((PAD, y), f"Verified: {verify_text}", fill=verify_color, font=f_small)
        y += 18

    H = y + 30
    img = _T.crop(img, W, H)
    draw = _T.Draw(img)
    draw.rectangle([0, H - 4, W, H], fill=stripe_color)
    draw.wordmark(W, H, PAD, f_small)

    return _T.export(img)


# ═══════════════════════════════════════════════════════════════════
# ORDERS CARD — styled PNG for open/pending orders display
# ═══════════════════════════════════════════════════════════════════

def render_orders_card(orders: list[Dict[str, Any]], timestamp: str = "",
                       source: str = "") -> bytes:
    """Render open orders as a styled PNG card.

    Args:
        orders: List of dicts with keys:
            sym, side, price, current_price, amount, ttl_str, oid, created,
            type ("limit"|"stop"|"take_profit"), dist_pct
        timestamp: UTC time string
        source: the venue the orders rest on (`open_orders.order_source`).
            No footer is drawn when no caller names one: the footer used to
            read "Bitget USDT-M Futures" for an order on any venue.

    Returns:
        PNG bytes
    """
    if not _T.pillow_available():
        log.warning("Pillow not installed, cannot render orders card")
        return b""

    W = 520
    PAD = 18
    HEADER_H = 50
    ROW_H = 110
    FOOTER_H = 30
    MAX_ORDERS = 6

    n = min(len(orders), MAX_ORDERS)
    if n == 0:
        return b""

    H = HEADER_H + n * ROW_H + FOOTER_H + PAD

    img, draw = _T.new_card(W, H)

    _font = _T.font

    f_header = _font(18, bold=True)
    f_rank = _font(14, bold=True)
    f_label = _font(10)
    f_value = _font(13, bold=True)
    f_badge = _font(11, bold=True)
    f_small = _font(10)

    def _fmt(price) -> str:
        # `not price` rather than `price == 0`: an unread price is None,
        # and `None == 0` is False, so it fell through to `None >= 100`
        # and raised. Guarded at the boundary so no call site has to
        # remember — the rule CLAUDE.md records for _fmt_price.
        if not price:
            return "\u2014"
        if price >= 1000:
            return f"${price:,.4f}"
        elif price >= 1:
            return f"${price:.4f}"
        elif price >= 0.01:
            return f"${price:.5f}"
        else:
            return f"${price:.6f}"

    y = 0
    # Purple accent for orders (different from gold for scans)
    _PURPLE = (140, 80, 220)
    draw.rectangle([0, 0, W, 3], fill=_PURPLE)
    y = 8

    title = f"OPEN ORDERS ({n})"
    draw.text((PAD, y + 4), title, fill=_WHITE, font=f_header)
    if timestamp:
        ts_w = draw.textlength(timestamp, font=f_small)
        draw.text((W - PAD - ts_w, y + 8), timestamp, fill=_GRAY, font=f_small)
    y += HEADER_H - 10

    for i, o in enumerate(orders[:MAX_ORDERS]):
        row_y = y + i * ROW_H
        sym = o.get("sym", "???").replace("/USDT", "").replace(":USDT", "")
        side = o.get("side", "BUY").upper()
        price = o.get("price", 0)
        # `_num`, not `.get(k, 0)`: a mark nobody read arrives as None, which
        # the `> 0` below raised on, and a default never fires for a stored
        # None. A failed read omits the CURRENT and TO FILL cells.
        cur_price = _num(o.get("current_price"))
        amount = _num(o.get("amount"))
        ttl = o.get("ttl_str", "")
        oid = o.get("oid", "")
        created = o.get("created", "")
        otype = o.get("type", "limit")
        dist_pct = _num(o.get("dist_pct"))

        is_buy = side == "BUY"
        dir_label = "LONG" if is_buy else "SHORT"
        dir_color = _GREEN if is_buy else _RED

        # Type label
        if "stop" in otype or "loss" in otype:
            type_label = "STOP LOSS"
            type_color = _RED
        elif "take" in otype or "profit" in otype:
            type_label = "TAKE PROFIT"
            type_color = _GREEN
        else:
            type_label = "LIMIT"
            type_color = _CYAN

        # Row background
        draw.rounded_rectangle(
            [PAD, row_y + 4, W - PAD, row_y + ROW_H - 4],
            radius=8, fill=_CARD_BG, outline=_BORDER)

        # Header: SYM  [SHORT]  LIMIT
        rx = PAD + 12
        ry = row_y + 12
        draw.text((rx, ry - 2), sym, fill=_WHITE, font=f_rank)
        rx += draw.textlength(sym, font=f_rank) + 10

        rx += draw.pill(rx, ry, dir_label, dir_color, f_badge, h=20) + 8
        draw.pill(rx, ry, type_label, type_color, f_badge, h=20)

        # Data row: Limit | Current | Distance
        dy = ry + 26
        col_w = (W - PAD * 2 - 24) // 3
        c1 = PAD + 12
        c2 = c1 + col_w
        c3 = c2 + col_w

        draw.text((c1, dy), "LIMIT PRICE", fill=_GRAY, font=f_label)
        draw.text((c1, dy + 14), _fmt(price), fill=_WHITE, font=f_value)

        if cur_price is not None and cur_price > 0:
            draw.text((c2, dy), "CURRENT", fill=_GRAY, font=f_label)
            draw.text((c2, dy + 14), _fmt(cur_price), fill=_CYAN, font=f_value)

            if dist_pct is not None:
                draw.text((c3, dy), "TO FILL", fill=_GRAY, font=f_label)
                dist_color = _GREEN if abs(dist_pct) < 0.5 else _YELLOW if abs(dist_pct) < 2 else _WHITE
                draw.text((c3, dy + 14), f"{dist_pct:+.2f}%", fill=dist_color, font=f_value)

        # Bottom: Qty | TTL | ID
        dy2 = dy + 36
        info_parts = ["Qty: unread" if amount is None else f"Qty: {amount:.4f}"]
        if ttl:
            # Strip emoji from ttl_str
            clean_ttl = ttl.replace(" | ", "").replace("\u23f0 ", "").strip()
            if clean_ttl:
                info_parts.append(clean_ttl)
        if oid:
            info_parts.append(f"ID: {oid}")
        draw.text((c1, dy2), "  |  ".join(info_parts), fill=_DIM, font=f_small)

        # Separator
        if i < n - 1:
            sep_y = row_y + ROW_H - 2
            draw.line([(PAD + 10, sep_y), (W - PAD - 10, sep_y)],
                      fill=_BORDER, width=1)

    # Footer
    footer_y = y + n * ROW_H + 4
    if source:
        draw.text((PAD, footer_y), f"Source: {source}", fill=_DIM, font=f_small)

    draw.rectangle([0, H - 3, W, H], fill=_PURPLE)
    draw.wordmark(W, H, PAD, f_small)

    return _T.export(img)


# ═══════════════════════════════════════════════════════════════════
# SCAN GRID CARD — breadth grid (all symbols + sparklines) + top setups
# ═══════════════════════════════════════════════════════════════════

def breadth_counts(changes) -> dict:
    """up / down / unread over a list of raw 24h changes.

    A SEAM because the alternative is arithmetic buried in a 400-line async
    handler, which is where `up = sum(1 for s in signals if (getattr(...) or
    0) > 0)` lived: two buckets over a set holding rows nobody read, so
    `up + down` was a partial total printed as the whole scan, and no test
    could reach it to say so. `skill_registry`'s TEXT scan card has counted
    the third bucket since it was written -- this is that reading, where the
    PNG's producer can ask it rather than keep its own.

    THE THREE DO NOT SUM TO THE INPUT, and that is deliberate: a MEASURED
    flat is a real reading in neither direction and is not unread either. It
    gets no row rather than a fourth, because a permanent `0 flat` on every
    card is what trains a reader to stop reading the line -- and the footer
    prints no denominator beside these, so nothing there invites the
    subtraction that would make the gap a false third number.
    """
    # `is not None and c > 0` rather than `(c or 0) > 0`: the two are
    # EQUIVALENT here, because `read` holds only `None` or a float -- a
    # mutation round proved it by surviving. The terse form is the shapes
    # table's own row and would read to the next reader as the defect, so the
    # explicit one stays and the property that makes them equivalent is
    # driven in the guard rather than the spelling being pinned.
    read = [pct_on_record(c) for c in (changes or [])]
    return {
        "up": sum(1 for c in read if c is not None and c > 0),
        "down": sum(1 for c in read if c is not None and c < 0),
        "unread": sum(1 for c in read if c is None),
    }


def render_scan_grid_card(data: Dict[str, Any]) -> bytes:
    """Render a market scan as a PNG card: a compact breadth GRID (every scanned
    symbol with a price sparkline) followed by an optional detailed SETUPS section.

    Args:
        data: dict with keys
            - title: str          (e.g. "US STOCK SCAN")
            - timestamp: str      (e.g. "08:20 UTC")
            - banner: str         (optional warning line, e.g. weekend liquidity)
            - grid: list of dicts, each:
                sym: str, price: float, change_pct: float,
                rsi: float | None, score: float | None (0-1),
                spark: list[float] | None   (recent closes for the sparkline)
            - setups: list of dicts (optional), each:
                sym, direction ("LONG"/"SHORT"), entry, stop_loss,
                take_profit, rr (optional), score (optional 0-1)
            - summary: dict (optional): up:int, down:int, vol_usd:float

    Returns:
        PNG bytes (b"" if Pillow unavailable or grid empty).
    """
    if not _T.pillow_available():
        log.warning("Pillow not installed, cannot render scan grid card")
        return b""

    grid = data.get("grid") or []
    if not grid:
        return b""

    setups = data.get("setups") or []
    title = str(data.get("title", "MARKET SCAN"))
    timestamp = str(data.get("timestamp", ""))
    banner = str(data.get("banner", "") or "")
    summary = data.get("summary") or {}

    W = 560
    PAD = 18
    HEADER_H = 46
    BANNER_H = 22 if banner else 0
    GRID_ROW_H = 30
    SETUP_ROW_H = 64
    SECTION_H = 24
    FOOTER_H = 30

    MAX_GRID = 20
    MAX_SETUPS = 6
    g_rows = grid[:MAX_GRID]
    s_rows = setups[:MAX_SETUPS]

    setups_block = (SECTION_H + len(s_rows) * SETUP_ROW_H) if s_rows else 0
    H = (HEADER_H + BANNER_H + SECTION_H + len(g_rows) * GRID_ROW_H
         + setups_block + FOOTER_H + PAD)

    img, draw = _T.new_card(W, H)

    _font = _T.font

    f_header = _font(18, bold=True)
    f_section = _font(11, bold=True)
    f_sym = _font(13, bold=True)
    f_value = _font(12, bold=True)
    f_label = _font(9)
    f_small = _font(10)

    def _fmt(price) -> str:
        # Annotation dropped with its siblings: this one already guarded, but
        # `price: float` was a lie for a function whose whole job is to render
        # the case where there is no price.
        if not price:
            return "—"
        if price >= 1000:
            return f"${price:,.2f}"
        if price >= 1:
            return f"${price:.2f}"
        if price >= 0.01:
            return f"${price:.4f}"
        return f"${price:.6f}"

    def _spark(vals, x, y, w, h, color):
        """Draw a tiny price polyline scaled into the (x,y,w,h) box."""
        pts = [float(v) for v in (vals or []) if isinstance(v, (int, float))]
        if len(pts) < 2:
            return
        lo, hi = min(pts), max(pts)
        rng = (hi - lo) or 1.0
        n = len(pts)
        coords = [
            (x + (i / (n - 1)) * w, y + h - ((v - lo) / rng) * h)
            for i, v in enumerate(pts)
        ]
        draw.line(coords, fill=color, width=1)

    _GOLD = _ACCENT_GOLD
    # ── Header ──
    draw.rectangle([0, 0, W, 3], fill=_GOLD)
    draw.text((PAD, 12), title, fill=_WHITE, font=f_header)
    if timestamp:
        tw = draw.textlength(timestamp, font=f_small)
        draw.text((W - PAD - tw, 16), timestamp, fill=_GRAY, font=f_small)
    y = HEADER_H

    # ── Optional banner ──
    if banner:
        draw.text((PAD, y), banner, fill=_YELLOW, font=f_small)
        y += BANNER_H

    # ── GRID section ──
    draw.text((PAD, y + 6), f"BREADTH — {len(grid)} symbols", fill=_GRAY, font=f_section)
    y += SECTION_H

    # Columns: dot | SYM | price | %chg | sparkline | RSI | score bar
    c_dot = PAD + 2
    c_sym = PAD + 16
    c_price = PAD + 92
    c_chg = PAD + 168
    c_spark = PAD + 238
    spark_w = 60
    c_rsi = c_spark + spark_w + 14
    c_score = c_rsi + 56

    for i, g in enumerate(g_rows):
        ry = y + i * GRID_ROW_H
        if i % 2 == 0:
            draw.rectangle([PAD, ry, W - PAD, ry + GRID_ROW_H], fill=_CARD_BG)
        sym = str(g.get("sym", "?")).replace("/USDT", "").replace(":USDT", "")
        price = float(g.get("price", 0) or 0)
        # `chg = float(... or 0)` with `up = chg >= 0` is the shapes table's
        # "unreadable WON" verbatim, and `col` paints the DIRECTION DOT as
        # well as the figure -- so a change nobody read drew a green dot, a
        # green sparkline and a measured `+0.0%`. `scan_skill.py` writes
        # `change_pct_24h=None` outright, and `skill_registry`'s TEXT scan
        # card has counted `unread` as its own bucket since it was written.
        chg = pct_on_record(g.get("change_pct"))
        col = _GRAY if chg is None else (_GREEN if chg >= 0 else _RED)
        mid = ry + GRID_ROW_H // 2

        draw.ellipse([c_dot, mid - 4, c_dot + 8, mid + 4], fill=col)
        draw.text((c_sym, mid - 7), sym[:7], fill=_WHITE, font=f_sym)
        draw.text((c_price, mid - 6), _fmt(price), fill=_WHITE, font=f_value)
        draw.text((c_chg, mid - 6),
                  CHANGE_UNREAD if chg is None else f"{chg:+.1f}%",
                  fill=col, font=f_value)

        _spark(g.get("spark"), c_spark, mid - 8, spark_w, 16, col)

        rsi = g.get("rsi")
        if isinstance(rsi, (int, float)) and rsi > 0:
            rsi_col = _RED if rsi >= 70 else _GREEN if rsi <= 30 else _GRAY
            draw.text((c_rsi, mid - 6), f"{rsi:.0f}", fill=rsi_col, font=f_value)

        score = g.get("score")
        if isinstance(score, (int, float)) and score > 0:
            bar_w = 44
            fill_w = int(max(0.0, min(1.0, score)) * bar_w)
            by = mid - 4
            draw.rectangle([c_score, by, c_score + bar_w, by + 8], fill=_DIM)
            sc_col = _GREEN if score >= 0.75 else _YELLOW if score >= 0.6 else _GRAY
            if fill_w > 0:
                draw.rectangle([c_score, by, c_score + fill_w, by + 8], fill=sc_col)

    y += len(g_rows) * GRID_ROW_H

    # ── SETUPS section ──
    if s_rows:
        draw.text((PAD, y + 6), f"TOP SETUPS ({len(s_rows)})", fill=_GRAY, font=f_section)
        y += SECTION_H
        for i, s in enumerate(s_rows):
            ry = y + i * SETUP_ROW_H
            draw.rounded_rectangle(
                [PAD, ry + 3, W - PAD, ry + SETUP_ROW_H - 3],
                radius=8, fill=_CARD_BG, outline=_BORDER)
            sym = str(s.get("sym", "?")).replace("/USDT", "").replace(":USDT", "")
            direction = str(s.get("direction", "LONG")).upper()
            is_long = direction == "LONG"
            col = _GREEN if is_long else _RED
            rx = PAD + 12
            ty = ry + 10
            draw.text((rx, ty), sym, fill=_WHITE, font=f_sym)
            rx += draw.textlength(sym, font=f_sym) + 10
            draw.pill(rx, ty, direction, col, f_section, h=18)
            rr = s.get("rr")
            if isinstance(rr, (int, float)) and rr > 0:
                rr_txt = f"R:R {rr:.1f}"
                rrw = draw.textlength(rr_txt, font=f_small)
                draw.text((W - PAD - 12 - rrw, ty + 2), rr_txt, fill=_CYAN, font=f_small)

            dy = ty + 26
            col_w = (W - PAD * 2 - 24) // 3
            for j, (lbl, val, vc) in enumerate([
                ("ENTRY", _fmt(float(s.get("entry", 0) or 0)), _WHITE),
                ("STOP", _fmt(float(s.get("stop_loss", 0) or 0)), _RED),
                ("TARGET", _fmt(float(s.get("take_profit", 0) or 0)), _GREEN),
            ]):
                cx = PAD + 12 + j * col_w
                draw.text((cx, dy), lbl, fill=_GRAY, font=f_label)
                draw.text((cx, dy + 12), val, fill=vc, font=f_value)
        y += len(s_rows) * SETUP_ROW_H

    # ── Footer ──
    fy = y + 6
    if summary:
        up_n = int(summary.get("up", 0) or 0)
        dn_n = int(summary.get("down", 0) or 0)
        # A row whose change nobody read is in NEITHER bucket, so `up + down`
        # is a partial total printed as the whole scan. It is said only when
        # it bites -- a permanent "0 unread" on every healthy card is the row
        # that trains a reader to stop reading the line.
        un_n = int(summary.get("unread", 0) or 0)
        vol = float(summary.get("vol_usd", 0) or 0)
        draw.text((PAD, fy), f"▲ {up_n} up", fill=_GREEN, font=f_small)
        ux = PAD + draw.textlength(f"▲ {up_n} up", font=f_small) + 12
        draw.text((ux, fy), f"▼ {dn_n} down", fill=_RED, font=f_small)
        if un_n > 0:
            dtxt = f"▼ {dn_n} down"
            nx = ux + draw.textlength(dtxt, font=f_small) + 12
            draw.text((nx, fy), f"● {un_n} unread", fill=_GRAY,
                      font=f_small)
        if vol > 0:
            vtxt = f"Vol ${vol / 1e6:.1f}M"
            vw = draw.textlength(vtxt, font=f_small)
            draw.text((W - PAD - vw, fy), vtxt, fill=_GRAY, font=f_small)

    draw.rectangle([0, H - 3, W, H], fill=_GOLD)
    draw.wordmark(W, H, PAD, f_small)

    return _T.export(img)


# ═══════════════════════════════════════════════════════════════════
# STATS CARD — hero number + tile grid for /portfolio /performance /risk
# ═══════════════════════════════════════════════════════════════════

_STAT_COLORS = {
    "green": _GREEN, "red": _RED, "white": _WHITE, "gray": _GRAY,
    "cyan": _CYAN, "yellow": _YELLOW, "gold": _ACCENT_GOLD,
}


def render_stats_card(data: Dict[str, Any]) -> bytes:
    """Render a status readout as a PNG card: an optional hero number plus a
    2-column grid of labelled stat tiles. Used by /portfolio, /performance, /risk.

    Args:
        data: dict with keys
            - title: str
            - subtitle: str (optional, e.g. "LIVE · 08:20 UTC")
            - hero: {label, value, color} (optional big number)
            - tiles: list of {label, value, color} (color is a key in _STAT_COLORS)
            - footer: str (optional)

    Returns:
        PNG bytes (b"" if Pillow unavailable).
    """
    if not _T.pillow_available():
        log.warning("Pillow not installed, cannot render stats card")
        return b""

    title = str(data.get("title", "STATS"))
    subtitle = str(data.get("subtitle", "") or "")
    hero = data.get("hero") or None
    tiles = data.get("tiles") or []
    footer = str(data.get("footer", "") or "")

    # Does any label/value need CJK glyphs? (e.g. zh-localized labels.) If so,
    # render the whole card with a CJK-capable font so Chinese doesn't tofu.
    # English cards never trip this, so their rendering is unchanged.
    _texts = [title, subtitle, footer]
    if hero:
        _texts += [str(hero.get("label", "")), str(hero.get("value", ""))]
    for _t in tiles:
        _texts += [str(_t.get("label", "")), str(_t.get("value", ""))]
    use_cjk = any(_has_cjk(s) for s in _texts)

    W = 520
    PAD = 18
    HEADER_H = 56
    HERO_H = 60 if hero else 0
    TILE_W = (W - PAD * 3) // 2
    TILE_H = 58
    GAP = 10
    rows = (len(tiles) + 1) // 2
    FOOTER_H = 28 if footer else 12
    H = HEADER_H + HERO_H + rows * (TILE_H + GAP) + FOOTER_H + PAD

    img, draw = _T.new_card(W, H)

    def _font(size: int, bold: bool = False):
        # A CJK-capable face first when the card has CJK text (it covers
        # Latin too, so numbers and $ still render).
        return _T.font(size, bold, cjk=use_cjk)

    f_title = _font(19, bold=True)
    f_sub = _font(10)
    f_hero = _font(30, bold=True)
    f_hlabel = _font(10)
    f_label = _font(10)
    f_value = _font(17, bold=True)

    def _col(key):
        return _STAT_COLORS.get(str(key or "white"), _WHITE)

    # ── Header ──
    draw.rectangle([0, 0, W, 3], fill=_ACCENT_GOLD)
    draw.text((PAD, 12), title, fill=_WHITE, font=f_title)
    if subtitle:
        sw = draw.textlength(subtitle, font=f_sub)
        draw.text((W - PAD - sw, 18), subtitle, fill=_GRAY, font=f_sub)
    y = HEADER_H

    # ── Hero number ──
    if hero:
        draw.text((PAD, y), str(hero.get("label", "")).upper(), fill=_GRAY, font=f_hlabel)
        draw.text((PAD, y + 14), str(hero.get("value", "")),
                  fill=_col(hero.get("color")), font=f_hero)
        y += HERO_H

    # ── Tile grid ──
    for i, tile in enumerate(tiles):
        r, c = divmod(i, 2)
        tx = PAD + c * (TILE_W + PAD)
        ty = y + r * (TILE_H + GAP)
        draw.tile(tx, ty, TILE_W, TILE_H, str(tile.get("label", "")).upper(),
                  str(tile.get("value", "")), _col(tile.get("color")), f_label, f_value,
                  label_color=_GRAY)
    y += rows * (TILE_H + GAP)

    # ── Footer ──
    if footer:
        draw.text((PAD, y + 2), footer, fill=_DIM, font=f_sub)

    draw.rectangle([0, H - 3, W, H], fill=_ACCENT_GOLD)
    draw.wordmark(W, H, PAD, f_sub)

    return _T.export(img)


def render_alpha_card(data: Dict[str, Any]) -> bytes:
    """Render the Daily Alpha insight (bot/core/alpha_card.build_alpha_insight
    output) as a RUNECLAW-styled PNG: gold accent, trend badge with per-TF
    dots, support/resistance cells, MACD/RSI/ADX strength tags, a long/short
    ratio bar (the crypto-native "general rating"), and sentiment footer.
    Sections whose data is missing are skipped, and the canvas is cropped to
    the drawn height. Returns b"" if Pillow is unavailable or on error data.
    """
    if not _T.pillow_available():
        log.warning("Pillow not installed, cannot render alpha card")
        return b""
    if data.get("error"):
        return b""

    W = 520
    PAD = 20
    CANVAS_H = 900  # tall working canvas; cropped to the final y at the end

    img, draw = _T.new_card(W, CANVAS_H)

    _font = _T.font

    f_title = _font(24, bold=True)
    f_badge = _font(12, bold=True)
    f_label = _font(10)
    f_value = _font(14, bold=True)
    f_small = _font(10)
    f_hero = _font(26, bold=True)

    def _fmt(price) -> str:
        # `not price` rather than `price == 0`: an unread price is None,
        # and `None == 0` is False, so it fell through to `None >= 100`
        # and raised. Guarded at the boundary so no call site has to
        # remember — the rule CLAUDE.md records for _fmt_price.
        if not price:
            return "—"
        if price >= 1000:
            return f"{price:,.2f}"
        if price >= 1:
            return f"{price:,.4f}"
        return f"{price:.6f}"

    symbol = str(data.get("symbol", "???")).replace("/USDT", "").replace(":USDT", "")
    price = float(data.get("price") or 0)
    # A 24h change nobody read is not a flat day, and `_GREEN if chg >= 0`
    # painted it the colour of a rise -- the shapes table's "unreadable WON",
    # three lines under a `$—` that abstains correctly. ccxt's `percentage` is
    # legitimately None for a market the venue reports no change for.
    chg = pct_on_record(data.get("change_24h_pct"))
    chg_color = _GRAY if chg is None else (_GREEN if chg >= 0 else _RED)
    chg_text = CHANGE_UNREAD if chg is None else f"{chg:+.2f}% 24h"

    # ── Top stripe (gold = insight, not P&L) ──
    draw.rectangle([0, 0, W, 4], fill=_ACCENT_GOLD)
    y = PAD

    # ── Header: SYMBOL [DAILY ALPHA] ──
    draw.text((PAD, y), symbol, fill=_WHITE, font=f_title)
    sym_w = draw.textlength(symbol, font=f_title)
    badge_x = PAD + sym_w + 12
    draw.pill(badge_x, y + 2, "DAILY ALPHA", _ACCENT_GOLD, f_badge, h=20)
    gen = data.get("generated")
    if gen is not None:
        try:
            ts = gen.strftime("%Y-%m-%d %H:%M UTC")
            ts_w = draw.textlength(ts, font=f_small)
            draw.text((W - PAD - ts_w, y + 7), ts, fill=_GRAY, font=f_small)
        except Exception:
            pass
    y += 34

    # ── Price hero ──
    draw.text((PAD, y), f"${_fmt(price)}", fill=_WHITE, font=f_hero)
    p_w = draw.textlength(f"${_fmt(price)}", font=f_hero)
    draw.text((PAD + p_w + 10, y + 10), chg_text, fill=chg_color, font=f_value)
    y += 40
    draw.hairline(PAD, y, W - PAD)
    y += 12

    # ── Trend badge + per-TF dots ──
    #
    # This block used to end `except Exception: label = "Range / Mixed"` — a
    # failed read printed as the calmest verdict on the card, under a heading
    # that says OVERALL TREND, in an image about a trade. Two things reached
    # it: the lazy import failing, and `int(data.get("bos_dir", 0))` raising on
    # a junk direction. Neither is a measurement of a range.
    #
    # A junk DIRECTION no longer takes the label down with it either — the
    # reading guards its own arguments, so the raw payload values go straight
    # in and an unreadable one abstains at 0 exactly as `_analyze_structure`'s
    # own starved default does.
    label = str(data.get("trend_label") or "")
    if not label:
        # Derive lazily so callers can pass either the label or the raw parts.
        try:
            from bot.core.alpha_card import overall_trend_label
            label = overall_trend_label(
                data.get("htf_trend", ""), data.get("bos_dir"),
                data.get("choch_dir"))
        except Exception:
            label = _TREND_UNREAD
    draw.text((PAD, y), "OVERALL TREND", fill=_GRAY, font=f_label)
    y += 16
    # Colour is a claim: an unread trend gets the muted one, never the accent
    # every measured verdict on this card wears.
    draw.text((PAD, y), label,
              fill=_GRAY if label == _TREND_UNREAD else _CYAN, font=f_value)
    # per-TF dots to the right of the label
    per_tf = data.get("per_tf") or {}
    dot_x = PAD + draw.textlength(label, font=f_value) + 24
    _dot_color = {"up": _GREEN, "down": _RED, "flat": _GRAY}
    for tf in ("1d", "4h", "1h"):
        if tf not in per_tf:
            continue
        c = _dot_color.get(per_tf[tf], _GRAY)
        draw.ellipse([dot_x, y + 4, dot_x + 9, y + 13], fill=c)
        draw.text((dot_x + 13, y + 2), tf.upper(), fill=_GRAY, font=f_label)
        dot_x += 13 + draw.textlength(tf.upper(), font=f_label) + 14
    y += 28

    # ── Support / Resistance cells ──
    lv = data.get("levels") or {}
    sups = lv.get("supports") or []
    ress = lv.get("resistances") or []
    if sups or ress:
        CELL_W = (W - PAD * 3) // 2
        CELL_H = 30 + 16 * max(len(sups), len(ress), 1)
        c1, c2 = PAD, PAD + CELL_W + 10
        for x, title, vals, color in ((c1, "SUPPORT", sups, _GREEN),
                                      (c2, "RESISTANCE", ress, _RED)):
            draw.rounded_rectangle([x, y, x + CELL_W, y + CELL_H],
                                   radius=6, fill=_CARD_BG, outline=_BORDER)
            draw.text((x + 10, y + 6), title, fill=_GRAY, font=f_label)
            yy = y + 22
            for v in vals[:3]:
                draw.text((x + 10, yy), _fmt(float(v)), fill=color, font=_font(12, bold=True))
                yy += 16
            if not vals:
                draw.text((x + 10, yy), "—", fill=_DIM, font=f_value)
        y += CELL_H + 10

    # ── Strength row ──
    st = data.get("strength") or {}
    if st:
        draw.text((PAD, y), "STRENGTH", fill=_GRAY, font=f_label)
        y += 16
        xx = PAD
        def _tag(text: str, good: bool):
            nonlocal xx
            color = _GREEN if good else _RED
            xx += draw.pill(xx, y, text, color, f_badge, h=20) + 10
        if "macd_1d" in st:
            _tag(f"MACD 1D {'Buy' if st['macd_1d'] > 0 else 'Sell'}", st["macd_1d"] > 0)
        if "macd_4h" in st:
            _tag(f"MACD 4H {'Buy' if st['macd_4h'] > 0 else 'Sell'}", st["macd_4h"] > 0)
        y += 26
        parts = []
        if "rsi_1h" in st:
            r = st["rsi_1h"]
            zone = "oversold" if r < 30 else ("overbought" if r > 70 else "neutral")
            parts.append(f"RSI(1H) {r:.1f} ({zone})")
        if "adx_1h" in st:
            a = st["adx_1h"]
            parts.append(f"ADX(1H) {a:.1f} ({'trending' if a >= 20 else 'weak'})")
        if parts:
            draw.text((PAD, y), "  |  ".join(parts), fill=_WHITE, font=f_small)
            y += 20
        y += 4

    # ── Positioning ──
    has_pos = any(k in data for k in
                  ("funding_rate", "open_interest_usd", "long_short_ratio"))
    if has_pos:
        draw.text((PAD, y), "POSITIONING", fill=_GRAY, font=f_label)
        y += 16
        row = []
        if "funding_rate" in data:
            f = data["funding_rate"] * 100
            payer = "longs pay" if f > 0 else ("shorts pay" if f < 0 else "flat")
            row.append(f"Funding {f:+.4f}% ({payer})")
        if data.get("open_interest_usd"):
            oi = data["open_interest_usd"]
            oi_s = (f"${oi / 1e9:.2f}B" if oi >= 1e9 else
                    f"${oi / 1e6:.1f}M" if oi >= 1e6 else f"${oi:,.0f}")
            row.append(f"OI {oi_s}")
        if row:
            draw.text((PAD, y), "   ".join(row), fill=_WHITE, font=f_value)
            y += 24
        # Long/short ratio bar — the crypto-native "general rating" bar.
        if data.get("long_short_ratio"):
            r = float(data["long_short_ratio"])
            long_frac = r / (1 + r)
            bar_w = W - PAD * 2
            bar_y = y + 4
            split = int(bar_w * (1 - long_frac))  # shorts (red) on the left
            draw.rounded_rectangle([PAD, bar_y, PAD + bar_w, bar_y + 8],
                                   radius=4, fill=_DIM)
            if split > 6:
                draw.rounded_rectangle([PAD, bar_y, PAD + split, bar_y + 8],
                                       radius=4, fill=_RED)
            if bar_w - split > 6:
                draw.rounded_rectangle([PAD + split, bar_y, PAD + bar_w, bar_y + 8],
                                       radius=4, fill=_GREEN)
            y = bar_y + 14
            draw.text((PAD, y), f"Short {100 - long_frac * 100:.0f}%",
                      fill=_RED, font=f_small)
            lbl = f"Long {long_frac * 100:.0f}%"
            draw.text((W - PAD - draw.textlength(lbl, font=f_small), y),
                      lbl, fill=_GREEN, font=f_small)
            y += 20
        y += 2

    # ── Sentiment footer line ──
    if data.get("fear_greed"):
        regime = str(data.get("sentiment_regime", "") or "")
        draw.text((PAD, y),
                  f"Fear&Greed {data['fear_greed']:.0f}"
                  + (f" ({regime})" if regime else ""),
                  fill=_YELLOW, font=f_small)
        y += 18

    draw.text((PAD, y), "Same data the bot trades on — not investment advice.",
              fill=_DIM, font=f_small)
    y += 22

    # ── Bottom stripe + watermark, then crop ──
    H = y + 10
    draw.rectangle([0, H - 4, W, H], fill=_ACCENT_GOLD)
    draw.wordmark(W, H, PAD, f_small)
    img = _T.crop(img, W, H)

    return _T.export(img)


#: The SCORE cell's word for a row written before the confidence was recorded.
NOT_RECORDED = "not recorded"


def _smart_money_cell(data: Dict[str, Any]):
    """(text, colour) for the SMART MONEY cell: three absences, three words.

    A read figure prints its sign and magnitude in the text colour: a flow is
    a market fact, and tinting it green or red would make the line a verdict
    on the trade, which it is not. "not read" (grey) when the website said so,
    with its reason when it gave one a reader can use; the dash (muted) when
    the caller passed nothing, as an older caller does.
    """
    sm = data.get("smart_money")
    if sm is None:
        return "\u2014", _MUTED
    if isinstance(sm, dict) and sm.get("read") is True:
        raw = sm.get("net_flow_usd")
        if raw is None:
            return "not read", _GRAY
        try:
            v = float(raw)
        except (TypeError, ValueError):
            return "not read", _GRAY
        word = "in" if v >= 0 else "out"
        return f"{compact_signed_usd(v)} net {word}", _WHITE
    reason = str((sm or {}).get("reason") or "") if isinstance(sm, dict) else ""
    return ("not read" + (f" ({reason})" if reason in ("not covered", "unconfigured") else "")), _GRAY


def _score_cell(data: Dict[str, Any]):
    """The SCORE cell's text and colour from what the record holds.

    A measured figure is the bare score in the accent colour; a hand-typed
    ticket's stamp says so (`STAMP_TEXT`); a field nobody could read is the
    dash; a row written before the confidence was recorded at entry says
    "not recorded". Three absences, three sentences, and none of them a 0.
    """
    basis = data.get("confidence_basis")
    if basis is None:
        return NOT_RECORDED, _GRAY
    if basis == "stamp":
        return STAMP_TEXT, _GRAY
    value = pct_on_record(data.get("confidence"))
    if value is None:
        return UNREAD_DASH, _MUTED
    if value > 1:
        value = value / 100
    return score_number(value), _CYAN


def _utc_text(v) -> str:
    """"17 Oct 2026 20:12 UTC" for a timestamp that parses, else empty: never a
    date the card made up."""
    from datetime import datetime, timezone

    if v is None or v == "":
        return ""
    try:
        dt = v if isinstance(v, datetime) else datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%-d %b %Y %H:%M UTC")


def _share_when(opened_at, closed_at) -> str:
    """"Opened 17 Oct 2026 20:12 UTC · Closed 19 Oct 2026 20:35 UTC": the moments
    a reader needs to check the call against a chart. Each half is printed
    only when its timestamp parses; neither is a date the card made up."""
    parts = []
    o, c = _utc_text(opened_at), _utc_text(closed_at)
    if o:
        parts.append("Opened " + o)
    if c:
        parts.append("Closed " + c)
    return " · ".join(parts)


def leverage_on_record(v: object) -> Optional[float]:
    """A leverage the caller stated (a finite multiple above zero), or None.

    None is "nobody sized it": the plan card then prints the price move alone
    and no multiplier, the rule `chartread.js::levelMove` follows on the site.
    """
    if v is None or isinstance(v, bool) or v == "":
        return None
    try:
        x = float(v)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) and x > 0 else None


def render_plan_card(data: Dict[str, Any]) -> bytes:
    """Render the social card for a PLAN (the dashboard's decision picture).

    The result card says what a closed trade returned; this one says what a
    plan aims at, and must never read like the other. So: a PLAN chip, the
    word TARGET over the figure, the figure in the accent colour and never
    the winning green (colour is a claim, and a target has won nothing), and
    "A plan, not a result." in the footer.

    PRIVACY CONTRACT, the result card's: symbol, direction and percent only.
    Never a dollar figure, a size, a margin or a price.

    Args:
        data: symbol, direction ("LONG"|"SHORT"), target_pct (the PRICE move
            from entry to the take-profit, signed by direction); optionally
            leverage (a multiple: the hero is then the move on margin, with
            the price move beside it) and at (the ISO instant it was shared).

    Returns:
        PNG bytes, or b"" if Pillow is unavailable.
    """
    if not _T.pillow_available():
        log.warning("Pillow not installed, cannot render plan card")
        return b""

    W, H = 800, 418
    PAD = 44
    img, draw = _T.new_card(W, H)
    _font = _T.font
    f_tag = _font(13)
    f_badge = _font(20, bold=True)
    f_symbol = _font(44, bold=True)
    f_label = _font(15, bold=True)
    f_hero = _font(88, bold=True)
    f_small = _font(13)

    symbol = str(data.get("symbol", "???")).replace(":USDT", "").replace("/USDT", "")
    direction = str(data.get("direction", "LONG")).upper()
    move = pct_on_record(data.get("target_pct"))
    lev = leverage_on_record(data.get("leverage"))
    dir_color = _GREEN if direction == "LONG" else _RED

    draw.asset("mascot", W - H, 0, H)
    draw.rectangle([0, 0, W, 4], fill=_ACCENT_GOLD)
    draw.rectangle([0, H - 4, W, H], fill=_ACCENT_GOLD)

    y = PAD - 8
    draw.logotype(PAD, y, 40)
    draw.text((PAD, y + 50), "AUTONOMOUS AI TRADING AGENT", fill=_GRAY, font=f_tag)

    draw.text((PAD, y + 86), symbol, fill=_WHITE, font=f_symbol)
    sym_w = draw.textlength(symbol, font=f_symbol)
    chip_x = PAD + sym_w + 14
    chip_x += draw.pill(chip_x, y + 98, direction, dir_color, f_badge, h=32, filled=True, pad=12) + 10
    draw.pill(chip_x, y + 98, "PLAN", _ACCENT_GOLD, f_badge, h=32, pad=12)

    when = _utc_text(data.get("at"))
    if when:
        draw.text((PAD, y + 144), "Planned " + when, fill=_GRAY, font=f_small)

    # TARGET, then the figure: on margin when a leverage was stated, with the
    # price move beside it; the price move alone when none was.
    draw.text((PAD, 206), "TARGET", fill=_ACCENT_GOLD, font=f_label)
    if move is None:
        hero, hero_color, sub = "target unread", _GRAY, ""
    elif lev is not None:
        hero, hero_color = f"{move * lev:+.2f}%", _ACCENT_GOLD
        lev_txt = f"{lev:g}"
        sub = f"on margin at {lev_txt}\u00d7 \u00b7 a {move:+.2f}% price move"
    else:
        hero, hero_color, sub = f"{move:+.2f}%", _ACCENT_GOLD, "the price move to the take-profit"
    draw.text((PAD - 4, 220), hero, fill=hero_color, font=f_hero)
    if sub:
        draw.text((PAD, 320), sub, fill=_GRAY, font=f_small)

    draw.text((PAD, H - 62), "A plan, not a result. Shared without account size \u2014 percent only.",
              fill=_GRAY, font=f_small)
    draw.wordmark(W, H, PAD, f_small, height=26)
    draw.text((PAD, H - 36), "Not investment advice.", fill=_GRAY, font=f_small)
    return _T.export(img)


def render_share_card(data: Dict[str, Any]) -> bytes:
    """Render the social share card for one closed trade: PNG bytes.

    PRIVACY CONTRACT (do not weaken): the card carries symbol, direction, and
    PnL PERCENT only. Never a dollar figure, position size, margin, equity, or
    entry/exit price — the share flow exists so a win can be shared without
    leaking account size. This renderer deliberately does not accept or read
    pnl_usd / size_usd / margin_usd / net_pnl keys; keep it that way.

    Args:
        data: symbol (str), direction ("LONG"|"SHORT"), pnl_pct (float);
            optionally opened_at / closed_at (ISO instants, so a reader can
            check the call) and book ("paper"|"live"). An absent book is not
            claimed either way: no chip, no "live" in the tagline.

    Returns:
        PNG bytes, or b"" if Pillow is unavailable.
    """
    if not _T.pillow_available():
        log.warning("Pillow not installed, cannot render share card")
        return b""

    # OG-friendly 1.91:1 canvas so the card previews crisply in social feeds.
    W, H = 800, 418
    PAD = 44

    img, draw = _T.new_card(W, H)

    _font = _T.font

    f_tag = _font(13)
    f_badge = _font(20, bold=True)
    f_symbol = _font(44, bold=True)
    f_hero = _font(96, bold=True)
    f_small = _font(13)

    symbol = str(data.get("symbol", "???")).replace(":USDT", "").replace("/USDT", "")
    direction = str(data.get("direction", "LONG")).upper()
    # `float(... or 0)` with `_GREEN if pnl_pct >= 0` would publish an
    # unreadable return as a 96px break-even in the winning colour, on the
    # one card that LEAVES the product. The `/share-card` route validates and
    # 400s a missing or non-finite figure, so nothing reaches this today --
    # which is why it is guarded at the BOUNDARY rather than left to the
    # route to keep remembering, the `_fmt_price(None)` rule.
    pnl_pct = pct_on_record(data.get("pnl_pct"))

    is_long = direction == "LONG"
    dir_color = _GREEN if is_long else _RED
    pnl_color = _GRAY if pnl_pct is None else (_GREEN if pnl_pct >= 0 else _RED)

    # ── The mascot on the right, fading into the card, under everything else ──
    draw.asset("mascot", W - H, 0, H)

    # ── Gold stripes top + bottom ──
    draw.rectangle([0, 0, W, 4], fill=_ACCENT_GOLD)
    draw.rectangle([0, H - 4, W, H], fill=_ACCENT_GOLD)

    # ── Brand header: the logotype, then the tag ──
    y = PAD - 8
    draw.logotype(PAD, y, 40)
    draw.text((PAD, y + 50), "AUTONOMOUS AI TRADING AGENT", fill=_GRAY, font=f_tag)

    # ── Symbol, direction chip, and which book, on the left under the header ──
    # The book is a claim: a chip only when the caller knows it. "Traded
    # autonomously" alone read as real money (review, 2026-10-19).
    book = str(data.get("book") or "").lower()
    draw.text((PAD, y + 86), symbol, fill=_WHITE, font=f_symbol)
    sym_w = draw.textlength(symbol, font=f_symbol)
    chip_x = PAD + sym_w + 14
    chip_x += draw.pill(chip_x, y + 98, direction, dir_color, f_badge, h=32, filled=True, pad=12) + 10
    if book == "paper":
        draw.pill(chip_x, y + 98, "PAPER", _GRAY, f_badge, h=32, pad=12)
    elif book == "live":
        draw.pill(chip_x, y + 98, "LIVE", _GREEN, f_badge, h=32, pad=12)

    # ── When: the moments a reader needs to check the call ──
    when = _share_when(data.get("opened_at"), data.get("closed_at"))
    if when:
        draw.text((PAD, y + 144), when, fill=_GRAY, font=f_small)

    # ── Hero PnL percent ──
    hero = "return unread" if pnl_pct is None else f"{pnl_pct:+.2f}%"
    draw.text((PAD - 4, 200), hero, fill=pnl_color, font=f_hero)

    # ── Footer ──
    traded = ("Paper trade, traded autonomously." if book == "paper"
              else "Live trade, traded autonomously." if book == "live"
              else "Traded autonomously.")
    draw.text((PAD, H - 62), traded + " Shared without account size — percent only.", fill=_GRAY, font=f_small)
    draw.wordmark(W, H, PAD, f_small, height=26)
    draw.text((PAD, H - 36), "Not investment advice.", fill=_GRAY, font=f_small)

    return _T.export(img)
