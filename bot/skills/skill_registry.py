"""
RUNECLAW Skill System v6 — rich Telegram cards.
Clean separators, emoji headers, bullet-point key-value pairs,
<b>bold</b> section headers, <code>code</code> for prices/numbers.
"""

from __future__ import annotations

import asyncio
import html as _html
import json
import math
import re
import time
from abc import ABC, abstractmethod
from datetime import datetime
from pathlib import Path
from bot.compat import UTC
from bot.formatters.money import signed_usd
from typing import Any, Optional

from bot.core.signal_confidence import (
    ConfidenceReading,
    displayed_confidence,
    pattern_score_text,
    pattern_score_value,
)
from bot.core.live_executor import (
    committed_margin,
    committed_margin_note,
    normalize_symbol,
    position_size_basis,
)
from bot.core.live_readiness import mode_label
from bot.utils.leveraged_return import position_leverage
from bot.core.position_telemetry import (
    entered_at,
    format_level,
    format_rr,
    live_rr,
    price_on_record,
)
from bot.formatters.rich_cards import display_symbol, mode_badge
from bot.core.trade_costs import idea_rr_words
from bot.formatters.thesis_text import provenance_tag, split_counter_case, thesis_prose

from bot.config import CONFIG, TRADFI_PERPETUALS
from bot.core.engine import RuneClawEngine
from bot.core.strategy_gate import idea_side, side_rule, signal_clears_volume_min
from bot.utils.logger import audit, system_log
from bot.utils.candles import ohlc_on_record, volume_on_record as _vol_on_record

# THE COUNT IS GONE, AND ITS OWN COMMENT SAID WHY IT HAD TO GO: "update this
# constant when adding or removing checks" is a number maintained by hand
# against a file that changes, and it drifted. `risk_engine.py` emits 36
# distinct check labels; every surface claimed 23 — the landing page, the
# onboarding ladder, chat, three Telegram messages, two i18n keys in fourteen
# languages, and a test that pinned the string.
#
# A number nothing derives is a claim nobody can check, and it was understating
# the product by a third. The real count is measured per trade and already
# shown where it is measured (`checks_passed` on the trade card, /risk); the
# marketing copy now says what is true without a figure attached to nothing.

def _practice_note_for(user_id: str) -> str:
    """The line above a caller's PRACTICE book on a live bot
    (`chat_runtime.practice_view_note`), imported where it is used because
    chat_runtime is a sibling these skills are imported beside."""
    from bot.skills.chat_runtime import live_account_absence, practice_view_note
    return practice_view_note(live_account_absence(str(user_id or "")))


def _practice_prefix(note: str) -> str:
    return f"{note}\n\n" if note else ""


def _get_portfolio(engine: RuneClawEngine, **kwargs):
    """Return per-user portfolio if user_id provided, else system portfolio."""
    user_id = kwargs.get("user_id")
    if user_id:
        return engine.user_portfolios.get(user_id)
    return engine.portfolio


#: Why a Deep Scan hit shows no levels, in the words its card uses.
_NO_LEVELS_WORDS = {
    "mixed": "patterns disagree, no direction",
    "rsi": "RSI is past the limit for this side",
    "volume": "volume is under the filter",
    "atr": "volatility could not be read",
}


def deepscan_hit_lines(h: dict, *, show_tf: bool = False) -> list[str]:
    """The direction and levels lines under a Deep Scan hit's header.

    A hit with no ``direction`` key is one nobody ranked (an older cached
    run): it gets no lines, not a made-up side.
    """
    if "direction" not in h:
        return []
    side = h.get("direction")
    c = h.get("consensus")
    agree = "unread" if c is None else f"{abs(c):.0%}"
    tf = f" \u00b7 {_esc(str(h.get('tf')))}" if show_tf and h.get("tf") else ""
    clash = " \u00b7 timeframes disagree" if h.get("tf_conflict") else ""
    icon = _OK if side == "LONG" else _BAD if side == "SHORT" else _NEU
    out = [f"  {icon} <b>{side or 'MIXED'}</b> \u00b7 agreement <code>{agree}</code>{tf}{clash}"]
    if h.get("no_levels"):
        why = _NO_LEVELS_WORDS.get(str(h["no_levels"]), "not available")
        out.append(f"  <i>No levels: {why}.</i>")
    elif all(k in h for k in ("entry", "stop_loss", "tp1", "rr")):
        how = "swing" if h.get("sl_basis") == "swing" else "capped"
        out.append(
            f"  Limit <code>{h['entry']:,.6g}</code> \u00b7 SL <code>{h['stop_loss']:,.6g}</code> "
            f"({how}) \u00b7 TP <code>{h['tp1']:,.6g}</code> \u00b7 R:R <code>{h['rr']:.2f}</code>")
    return out


def normalize_deepscan_scores(hits: list[dict]) -> None:
    """Add a "score_norm" (0-1) field to each hit, in place.

    DeepScanSkill's raw "score" is an UNBOUNDED point count
    (len(chart_patterns)*2 + len(candle_patterns)*1 + RSI/volume bonuses --
    up to 16 chart-pattern detectors and 14 candlestick patterns can each
    independently contribute), not a 0-1 confidence. A fixed divisor
    (previously score/10.0, clamped to 1.0) assumed raw scores rarely exceed
    10, but a symbol matching several detectors at once routinely scores
    well above that -- every displayed hit then saturated at 1.0 (rendered
    as "100%") regardless of how it actually compared to the rest of the
    scan. Normalizing relative to THIS batch's own best hit instead gives a
    meaningful relative ranking that self-adjusts if detectors are added,
    removed, or retuned later.
    """
    # One implementation (`deepscan_score.normalize`): against the batch's
    # best FINAL score where the hits were ranked by one, else the count.
    from bot.core.deepscan_score import normalize
    normalize(hits)


# ── Visual vocabulary ─────────────────────────────────────────
_OK = "\U0001f7e2"        # green circle
_WARN = "\U0001f7e1"      # yellow circle
_BAD = "\U0001f534"       # red circle
_UNREAD = "\u26aa"        # white circle — nobody looked
_NEU = "\u26aa"           # white circle
_SHIELD = "\U0001f6e1"    # shield (risk dashboard)
_BOOK = "\U0001f4d6"      # book (explanation)
_CHART = "\U0001f4ca"     # chart (backtest)

_BLOCKS = "\u2581\u2582\u2583\u2584\u2585\u2586\u2587\u2588"  # ▁▂▃▄▅▆▇█

def entry_gate(engine, user_id: str = "") -> "str | None":
    """Why entries are refused for this caller right now, "" if they are not,
    None if unread.

    `circuit_breaker_active` is the NARROW gate — daily loss / drawdown /
    streak / manual — and three cards printed it as "Circuit Breaker: CLEAR"
    while the warning-rate breaker was turning every entry away. That exact
    contradiction was relayed to an operator twice on 2026-07-29, and it is
    what `trading_blocked_by` was added for; these cards had never been moved
    onto it. None (not "") on a raised read: an unreadable gate is not an
    open one.

    It read `engine.risk` alone, the SHARED engine. Under per-user live a
    caller's own breaker is a second engine, and the pre-execute gate refuses
    on either (`trade_gate.risk_engines`), so /risk printed "Circuit Breaker:
    CLEAR" off the operator's engine above "Gate: blocking new entries" off
    the caller's. Both engines are read now, in the walk the gate uses.
    """
    from bot.core.trade_gate import risk_engines
    unread = False
    for risk in risk_engines(engine, user_id):
        if risk is None:
            unread = True
            continue
        try:
            blocked = str(risk.trading_blocked_by or "")
        except Exception:
            unread = True
            continue
        if blocked:
            return blocked
    return None if unread else ""


def gate_words(gate: "str | None") -> str:
    """The breaker line's icon + words for a gate reading."""
    if gate is None:
        return f"{_UNREAD} UNREAD"
    if not gate:
        return f"{_OK} CLEAR"
    if gate.startswith("warning_rate:"):
        return (f"{_BAD} REFUSING ENTRIES — warning-rate breaker "
                f"({gate.split(':', 1)[1]})")
    if gate == "loss_streak":
        return f"{_BAD} REFUSING ENTRIES — loss-streak gate"
    return f"{_BAD} TRIPPED ({gate})"


def _status(v: Optional[float]) -> str:
    # _NEU is a MEASURED flat. An unread value gets _WARN, because "neither
    # up nor down" and "nobody looked" are not the same claim and must not
    # share a glyph.
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        return _WARN
    return _OK if v > 0 else _BAD if v < 0 else _NEU

def _spark(v: Optional[float]) -> str:
    # "◇" is FLAT — a measured zero — so it cannot also stand for "the venue
    # reported no percentage". Those were the same glyph for as long as the
    # field was a float that defaulted to 0.
    if v is None: return "?"
    if v > 2: return "\u25b2"   # ▲
    if v > 0: return "\u25b3"   # △
    if v < -2: return "\u25bc"  # ▼
    if v < 0: return "\u25bd"   # ▽
    return "\u25c7"             # ◇


def _chg(v: Optional[float]) -> str:
    """The 24h move as text. `+0.0%` is a claim; an unread move gets none."""
    return "—" if v is None else f"{v:+.1f}%"


def _maybe_pct(raw: object) -> Optional[float]:
    """A reported percentage, or None. Never a manufactured zero.

    `float(ticker.get("percentage", 0) or 0)` collapsed absent, null, empty
    string and a genuine 0.0% into one value — and the `or 0` swallowed a
    real, reported 0.0 as well, so even the readable flat case arrived here
    indistinguishable from the unreadable one.
    """
    if raw is None:
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None


#: A direction the scan pipeline could not determine.
#:
#: `dir` was a two-valued contract and every consumer's `else` branch meant
#: SHORT, so absence had nowhere to go but the short side. That is why the
#: producer below carried a "KNOWN DEFECT, DELIBERATELY NOT FIXED HERE" note:
#: widening it needed those consumers audited first. They now have been.
DIR_UNKNOWN = "UNKNOWN"


def _dir_from_change(change_pct: Optional[float]) -> str:
    """LONG / SHORT / UNKNOWN from a 24h move.

    `"LONG" if x > 0 else "SHORT"` held two defects in one expression: an
    unreadable move became SHORT, and so did a genuinely flat 0.0%.
    """
    if change_pct is None:
        return DIR_UNKNOWN
    return "LONG" if change_pct > 0 else "SHORT" if change_pct < 0 else DIR_UNKNOWN

def _bar(val: float, mx: float = 1.0, w: int = 10) -> str:
    """Gradient progress bar using ━ filled and ╌ empty."""
    r = min(max(val / mx, 0), 1.0) if mx > 0 else 0
    f = int(r * w)
    return "\u2501" * f + "\u254c" * (w - f)  # ━ filled, ╌ empty

def _gauge(label: str, val: Optional[float], mx: float, unit: str = "%", w: int = 12) -> str:
    """Visual gauge with gradient bar and inline value.

    An unread value gets NO BAR: an empty one reads as zero, and on a
    drawdown or exposure gauge zero is the all-clear.
    """
    if not isinstance(val, (int, float)) or isinstance(val, bool):
        _empty = "\u254c" * w
        return f"  {_WARN} {label:<10} \u2502{_empty}\u2502 not read"
    bar = _bar(val, mx, w)
    # Pick endpoint emoji based on fill level
    r = val / mx if mx > 0 else 0
    tip = "\U0001f7e2" if r < 0.5 else "\U0001f7e1" if r < 0.8 else "\U0001f534"
    if unit == "%":
        return f"  {tip} {label:<10} \u2502{bar}\u2502 {val:.1f}%\u2009/\u2009{mx:.0f}%"
    return f"  {tip} {label:<10} \u2502{bar}\u2502 {val:.0f}\u2009/\u2009{mx:.0f}"

def _hbar(label: str, val: float, mx: float, w: int = 8) -> str:
    """Compact horizontal bar with label."""
    r = min(max(val / mx, 0), 1.0) if mx > 0 else 0
    f = int(r * w)
    filled = "\u2588" * f          # █
    empty = "\u2591" * (w - f)     # ░
    return f"  {label}  {filled}{empty}  {val:.0f}"

def _divider(char: str = "\u2500", w: int = 28) -> str:
    """Visual section separator: ────────────────────────────"""
    return f"  {char * w}"

def _header(emoji: str, title: str, w: int = 24) -> str:
    """Decorated card header with title bar."""
    return f"{emoji} <b>{title}</b> {'━' * w}"

SEP = "\u2500" * 16  # ────────────────

def _kv(key: str, val: str, w: int = 28) -> str:
    """Clean key-value line: '- Label: value'."""
    return f"- {key}: {val}"

def _pill(text: str) -> str:
    """Inline code badge."""
    return f"<code>\u2009{text}\u2009</code>"

def _code(text: str) -> str:
    """Inline code, no padding: the figure a line leads with."""
    return f"<code>{text}</code>"

def _sparkline(values: list[float], w: int = 12) -> str:
    """Mini sparkline from block characters ▁▂▃▄▅▆▇█."""
    if not values:
        return "\u2500" * w
    # Sample or pad to width
    if len(values) > w:
        step = len(values) / w
        sampled = [values[int(i * step)] for i in range(w)]
    else:
        sampled = values
    mn, mx = min(sampled), max(sampled)
    rng = mx - mn if mx > mn else 1.0
    out = []
    for v in sampled:
        idx = int((v - mn) / rng * 7)
        idx = max(0, min(7, idx))
        out.append(_BLOCKS[idx])
    return "".join(out)

def _mini_chart(vals: list[float], w: int = 16) -> str:
    """Mini chart using block characters, wrapped in <code>."""
    return f"<code>{_sparkline(vals, w)}</code>"

def _traffic_light(passed: int, total: int) -> str:
    """Visual check display as dots: 🟢🟢🟢🟡🔴"""
    failed = total - passed
    return _OK * passed + _BAD * failed

def _progress_ring(pct: float) -> str:
    """Circular progress indicator using Unicode."""
    rings = ["\u25cb", "\u25d4", "\u25d1", "\u25d5", "\u25cf"]  # ○◔◑◕●
    idx = int(min(max(pct, 0), 100) / 25)
    idx = min(idx, 4)
    return rings[idx]

def _stars(v: float) -> str:
    if v >= 2.0: return "\u2605\u2605\u2605"
    if v >= 1.5: return "\u2605\u2605\u2606"
    return "\u2605\u2606\u2606"

def _esc(s: str) -> str:
    return _html.escape(str(s))

def _setup_record_line(engine: Any, idea: Any) -> str:
    """What this kind of setup has returned per trade, for the analyze card.

    Net R per trade with the interval its verdict needs (bot/core/
    setup_record.py), rather than the win count the expectancy nudge reads --
    a win count flatters a setup that loses money. The regime is read through
    the same `_outcome_regime` the journal tags its closes with, so the key and
    the record speak one vocabulary. A journal that would not load is said to
    be unreadable, never read as a setup with no trades; a surface with no
    journal, or a fault here, says nothing, because the card is a composite
    and one unreadable source must not cost it the rest.
    """
    from bot.core.setup_record import setup_record, setup_record_line
    from bot.core.trade_journal import KEEPS
    journal = getattr(engine, "journal", None)
    if journal is None:
        return ""
    try:
        if getattr(journal, "read_failed", False):
            return ("📒 Record: the trade journal could not be read, so this "
                    "setup's record is unknown.")
        entries = journal.closed_entries()
        rec = setup_record(entries, idea.asset,
                           engine._outcome_regime(idea.asset), idea.direction)
        line = setup_record_line(rec)
        if len(entries) >= KEEPS:
            line += f" (the journal keeps its newest {len(entries)} closes)"
        return line
    except Exception as exc:
        system_log.debug("setup record unavailable for %s: %s",
                     getattr(idea, "asset", "?"), exc)
        return ""


def _thesis_bq(reasoning: object, limit: int = 250, tail: str = "") -> str:
    """A blockquote of what the MODEL said, or nothing at all.

    `idea.reasoning` always opens with a machine provenance tag —
    ``[gpt-4o|TREND_UP|swing|momentum|C=0.68] `` — so it is truthy even on the
    calls where the model returned a direction and a confidence and no reason
    whatsoever. Three cards here quoted that tag as if it were the rationale,
    and `if idea.reasoning:` passed on every one of them. See
    bot/formatters/thesis_text.py for how the string is built and why it lies.

    Absent is never a measurement. A card with no reason to give gives none.
    """
    prose = thesis_prose(reasoning)
    if prose is None:
        return ""
    # The counter-case is written LAST, so it is the part `limit` cuts; it gets
    # a line of its own, under the same bound.
    body, against = split_counter_case(prose)
    out = f"<blockquote>{_esc(body[:limit])}</blockquote>" if body else ""
    if against:
        out += f"{chr(10) if out else ''}⚖️ <i>Against:</i> {_esc(against[:limit])}"
    return f"{out}{tail}"

def paper_position_row(pos: Any) -> str:
    """One paper position on the status card.

    Prices go through `fmt_price`: at two decimals a coin under a dollar
    printed its entry and its stop as the same `$0.07`. The figure is the
    notional at entry and says so (it was labelled `Size`, which read as
    margin beside an exposure cap). A stop or target of 0.0 is no level on
    record (`price_on_record`), not a level at zero.
    """
    from bot.core.position_telemetry import price_on_record
    from bot.formatters.price_text import fmt_price
    d_val = pos.direction.value if hasattr(pos.direction, 'value') else str(pos.direction)
    d_icon = _OK if d_val == "LONG" else _BAD
    d_arrow = "\u25b2" if d_val == "LONG" else "\u25bc"
    entry = price_on_record(pos.entry_price)
    qty = price_on_record(pos.quantity)
    notional = entry * qty if entry is not None and qty is not None else None

    def _level(v: Any) -> str:
        p = price_on_record(v)
        return f"<code>{fmt_price(p)}</code>" if p is not None else "<i>none on record</i>"
    return (f"  {d_icon}{d_arrow} <b>{_esc(pos.asset)}</b>\n"
            f"  - Entry: {_level(pos.entry_price)}\n"
            f"  - Notional at entry: <code>{_money(notional)}</code>\n"
            f"  - SL: {_level(pos.stop_loss)}\n"
            f"  - TP: {_level(pos.take_profit)}")


def status_position_row(pos: Any, mark: Optional[float],
                        display_equity: Optional[float],
                        now: Optional[datetime] = None) -> list[str]:
    """One LIVE position on the /status card, as lines.

    A SEAM, because nothing could stand where this code stands. It was
    ninety-odd lines inside an async skill behind an engine, a user store, two
    exchange handles and a ticker fetch, so the only instrument that could
    reach it was a source scan -- and two of those scans failed on this
    slice's rename while the property they guard still held, which is the
    scan measuring the spelling rather than the claim.

    Extracting it bought two defects on the first drive, both the shape this
    file is about:

      * `Exposure: {exp_pct:.1f}%` was UNCONDITIONAL over an `exp_pct` that is
        `None` whenever the equity could not be read -- so an unreadable
        equity did not print a dash, it raised, and the whole ACTIVE POSITIONS
        block went with it.
      * `leverage = getattr(pos, 'leverage', 0) or (notional / cost ...)`
        answered `0.0x` for an adopted position with no stored leverage and no
        mark, because `notional` is `0.0` when unpriced. `position_leverage`
        is the reading, and it answers None rather than 1.0 for the reason its
        own docstring gives.

    `mark` is the last price if it was read, else None. `display_equity` is
    the caller's own equity, or None when it could not be read.
    """
    d_icon = _OK if pos.direction == "LONG" else _BAD
    d_arrow = "\u25b2" if pos.direction == "LONG" else "\u25bc"
    # ONE unread mark fabricated SIX figures here: PnL, current
    # price, notional, both SL/TP distances and the live R:R —
    # every one of them derived from `cur_price`, which silently
    # became the entry price. The position then reads as sitting
    # exactly at entry, perfectly break-even, with its stop a
    # measured distance away.
    _mark = mark
    _priced = _mark is not None and _mark > 0
    cur_price = _mark if _priced else pos.entry_price
    # TWO DIFFERENT QUANTITIES UNDER ONE NAME. `cost` was
    # `cost_usd if cost_usd > 0 else entry * quantity` -- the MARGIN, or the
    # NOTIONAL, selected by the falsy check whose zero means "the venue never
    # told us", i.e. the orphan. So an adopted 10x position printed its
    # notional as `Size` and an `Exposure` ten times what it is, on the row an
    # operator reads to decide whether they are over-committed.
    # `position_size_basis` answers both separately, and unrecorded stays
    # unrecorded rather than becoming the other one.
    margin, entry_notional = position_size_basis(pos)
    # The CELL is the notional right now, so it needs a mark; falling back to
    # the entry notional would put two different quantities under one label,
    # selected by whether a ticker fetch happened to succeed -- which is the
    # defect this row is being cured of, one cell over. Qty is the size figure
    # that means one thing with or without a price.
    notional = cur_price * pos.quantity if _priced else None

    # Unrealized PnL
    if not _priced:
        upnl = None
        upnl_pct = None
        pnl_icon = "⚪"      # neither green nor red
    elif pos.direction == "LONG":
        upnl = (cur_price - pos.entry_price) * pos.quantity
        upnl_pct = ((cur_price - pos.entry_price) / pos.entry_price * 100) if pos.entry_price else 0
        pnl_icon = "\U0001f7e2" if upnl >= 0 else "\U0001f534"
    else:
        upnl = (pos.entry_price - cur_price) * pos.quantity
        upnl_pct = ((pos.entry_price - cur_price) / pos.entry_price * 100) if pos.entry_price else 0
        pnl_icon = "\U0001f7e2" if upnl >= 0 else "\U0001f534"

    # Hold time
    from datetime import timezone
    hold_secs = ((now or datetime.now(timezone.utc)) - entered_at(pos)).total_seconds()
    if hold_secs < 3600:
        hold_str = f"{hold_secs / 60:.0f}m"
    elif hold_secs < 86400:
        hold_str = f"{hold_secs / 3600:.1f}h"
    else:
        hold_str = f"{hold_secs / 86400:.1f}d"

    # Distance to SL/TP — price facts, so unknown without a
    # mark. "1.0% away" computed off the entry price is a
    # statement about where the market is right now.
    # A LEVEL IS THREE-VALUED INDEPENDENTLY OF THE MARK. The
    # `_priced` branch answered the mark's question for all
    # three, so an adopted position -- built with
    # `stop_loss=0, take_profit=0` -- printed its stop as
    # `$0.000000`, `100.0% away`, and `Live R:R 0.00x`, which
    # are three confident statements about a position nobody
    # had recorded a stop for.
    _sl_px = price_on_record(pos.stop_loss)
    _tp_px = price_on_record(pos.take_profit)
    sl_dist_pct = (abs(cur_price - _sl_px) / cur_price * 100
                   if _priced and cur_price and _sl_px is not None else None)
    tp_dist_pct = (abs(_tp_px - cur_price) / cur_price * 100
                   if _priced and cur_price and _tp_px is not None else None)
    rr_live = live_rr(cur_price if _priced else None,
                      pos.stop_loss, pos.take_profit)

    # Leverage. The old fallback was `notional / cost`, and `notional` is
    # `0.0` when the mark was not read -- so an adopted position with no
    # stored leverage printed `Leverage: 0.0x`, a figure no venue reports and
    # no reader can act on. `position_leverage` answers None for the reason
    # its own docstring gives: 1.0x is a real leverage that a spot position
    # has, so "unlevered" and "nobody could say" must not share a number.
    # Derived against the ENTRY notional, not the current one: leverage is
    # fixed when the position opens, and `current_notional / entry_margin`
    # is that leverage times the price move.
    leverage = position_leverage(getattr(pos, 'leverage', 0), margin,
                                 entry_notional)

    # Exposure % of equity -- of the MARGIN committed, which is the number a
    # reader is deciding about. Unrecorded margin is not an exposure of zero
    # and it is not the notional either.
    exp_pct = (margin / display_equity * 100
               if display_equity and margin is not None else None)

    # SL/TP order status
    sl_status = "\u2705" if pos.sl_order_id else "\u26a0\ufe0f manual"
    tp_status = "\u2705" if pos.tp_order_id else "\u26a0\ufe0f manual"

    # Built as a list so the price-dependent lines can simply
    # be omitted. Every one of these is derived from cur_price;
    # without a mark they are claims about where the market is,
    # not facts about the position.
    _row = [
        f"  {d_icon}{d_arrow} <b>{_esc(pos.symbol)}</b>  \u00b7  {hold_str}",
        (f"  {pnl_icon} PnL: <code>{_money(upnl, sign=True)} "
         f"({upnl_pct:+.2f}%)</code>" if _priced else
         f"  {pnl_icon} PnL: <i>price unavailable \u2014 not computed</i>"),
        f"  - Entry: <code>${pos.entry_price:,.6f}</code>",
        (f"  - Current: <code>${cur_price:,.6f}</code>" if _priced
         else "  - Current: <code>\u2014</code>"),
        # NAMED. "Size" said neither margin nor notional, which is how the
        # two came to share a variable in the first place.
        (f"  - Margin: <code>{_money(margin)}</code> \u00b7 Notional: "
         f"<code>{_money(notional)}</code>"),
        # BOTH HALVES WERE FORMATTED UNCONDITIONALLY over values that are
        # three-valued. `exp_pct` is None whenever the equity could not be
        # read, and `{None:.1f}` RAISES -- so an unreadable equity did not
        # print a dash here, it deleted the whole ACTIVE POSITIONS block.
        ("  - Leverage: <code>"
         + (f"{leverage:.1f}x" if leverage is not None else "\u2014")
         + "</code> \u00b7 Exposure: <code>"
         + (f"{exp_pct:.1f}%" if exp_pct is not None else "\u2014")
         + "</code>"),
        # TWO CONDITIONS, NOT ONE. The first draft gated the distance on the
        # LEVEL -- and `sl_dist_pct` is None whenever the MARK was not read,
        # so a position with a real stop and no mark raised on `{None:.1f}`.
        # That is the `exp_pct` defect three lines down, rebuilt inside the
        # fix for it; the drive found it, and no scan of this row could have.
        # The order tag is a fact about the ORDER, so it rides with the level.
        (f"  - SL: {format_level(_sl_px, '$')}"
         + (f" ({sl_dist_pct:.1f}% away)" if sl_dist_pct is not None else "")
         + (f" {sl_status}" if _sl_px is not None else "")),
        (f"  - TP: {format_level(_tp_px, '$')}"
         + (f" ({tp_dist_pct:.1f}% away)" if tp_dist_pct is not None else "")
         + (f" {tp_status}" if _tp_px is not None else "")),
        # ALWAYS PRINTED. Dropping the row for an unpriced
        # mark took the Qty with it and said nothing about
        # why; the dash says the ratio was attempted and the
        # two rows above say which leg was missing.
        (f"  - Live R:R: <code>{format_rr(rr_live, 'x', 2)}</code> \u00b7 "
         f"Qty: <code>{pos.quantity:,.4f}</code>"),
    ]
    return _row


def _money(v: Optional[float], sign: bool = False) -> str:
    """Money, or an em dash when nobody could read it.

    Guarded HERE rather than at each call site, the way _fmt_price(None) is:
    a dozen callers each remembering to check is a dozen chances to forget,
    and the one that forgets prints "$0.00" for an unread balance.
    """
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        return "--"
    if sign:
        return f"{signed_usd(v)}"
    return f"${v:,.2f}"

def _price(v: float) -> str:
    """Adaptive price formatting — more decimals for sub-penny tokens."""
    if v >= 1.0:
        return f"${v:,.2f}"
    elif v >= 0.01:
        return f"${v:,.4f}"
    elif v >= 0.0001:
        return f"${v:,.6f}"
    else:
        return f"${v:.8f}"

def _row(label: str, value: str, w: int = 28) -> str:
    """Right-aligned row inside <pre>: '  Label     $1,234.56'"""
    gap = w - len(label) - len(value) - 4
    if gap < 1: gap = 1
    return f"  {label}{' ' * gap}{value}"

def _pnl_arrow(v: float) -> str:
    """Directional PnL indicator."""
    if v > 0: return "\U0001f7e2\u25b2"
    if v < 0: return "\U0001f534\u25bc"
    return "\u26aa\u25c7"


def _record_time(rec: dict, iso_key: str, epoch_key: str) -> Optional[float]:
    """When a record was made, as epoch seconds; None when it does not say."""
    at = rec.get(epoch_key)
    if isinstance(at, (int, float)) and not isinstance(at, bool):
        return float(at)
    try:
        return datetime.fromisoformat(str(rec[iso_key])).timestamp()
    except (KeyError, TypeError, ValueError):
        return None


def declined_analysis_reason(symbol: str, since: float,
                             analyzer_diag: Optional[dict],
                             rejections: dict) -> dict:
    """Why THIS analysis of `symbol` produced no idea, from records made during it.

    Two stores can say, and neither is about this call by construction. The
    analyzer keeps ONE diagnostic for the last rejection of ANY symbol, and a
    background scan writes it constantly, so reading it bare explained "analyze
    BTC" with another symbol's regime, bias and score. The risk gate keeps its
    last refusal per symbol, and an old one is not this call's. A record counts
    only when it names this symbol AND was made at or after `since`.

    The gate is asked first: it refuses an idea the analyzer has already
    produced, so a refusal made during this call is why this call has no idea.
    Neither fresh is ``unrecorded``, never a guessed cause: the old fallback
    read "regime filter or low confluence" whatever had happened.
    """
    key = normalize_symbol(symbol)
    rej = rejections.get(key) if isinstance(rejections, dict) else None
    if isinstance(rej, dict):
        at = _record_time(rej, "timestamp", "at")
        if at is not None and at >= since:
            return {"source": "risk", "reason": str(rej.get("reason") or ""),
                    "failed": [str(c) for c in rej.get("checks_failed") or []]}
    d = analyzer_diag if isinstance(analyzer_diag, dict) else None
    if d is not None and normalize_symbol(str(d.get("symbol") or "")) == key:
        at = _record_time(d, "ts", "at")
        if at is not None and at >= since:
            return {"source": "analyzer", "diag": d}
    return {"source": "unrecorded"}


class BaseSkill(ABC):
    name: str = "unnamed"
    description: str = ""
    @abstractmethod
    async def execute(self, engine: RuneClawEngine, **kwargs: Any) -> str: ...


class SkillRegistry:
    def __init__(self) -> None:
        self._skills: dict[str, BaseSkill] = {}
    def register(self, skill: BaseSkill) -> None:
        self._skills[skill.name] = skill
        audit(system_log, f"Skill registered: {skill.name}", action="register")
    def get(self, name: str) -> BaseSkill | None:
        return self._skills.get(name)

    async def dispatch(self, name: str, engine: "RuneClawEngine", **kwargs: Any) -> str:
        """Look up `name` and run it, returning its result string.

        The codebase called ``registry.get(name).execute(...)`` in ~30 places
        with no ``Optional`` check — a mistyped or unregistered skill name would
        raise ``AttributeError: 'NoneType' has no attribute 'execute'`` and crash
        the command. This resolves the skill first and returns a clean,
        user-facing error (and an audit record) when it is missing, instead.
        """
        skill = self._skills.get(name)
        if skill is None:
            audit(system_log, f"Skill dispatch failed: '{name}' not registered",
                  action="dispatch", result="MISSING")
            return f"{_BAD} Internal error: command '{name}' is unavailable."
        return await skill.execute(engine, **kwargs)

    def list_skills(self) -> list[str]:
        return [f"{s.name} -- {s.description}" for s in self._skills.values()]


# ══════════════════════════════════════════════════════════════
# SCAN
# ══════════════════════════════════════════════════════════════

def _sweep_failed(errs: dict) -> bool:
    """Every venue the sweep asked failed: a failed read, not a quiet market."""
    failed = [k for k, v in errs.items() if v]
    return bool(errs) and len(failed) == len(errs)


async def market_sweep(engine: RuneClawEngine):
    """The market sweep every on-demand door reads, through one flight
    (`bot/core/scan_flight.py`): callers who ask together share one read,
    and a finished read is served for `MARKET_TTL_S` with its age. The value
    is ``(signals, errors)``, and the errors are captured with the read they
    belong to, not re-read off the scanner after another caller's sweep has
    overwritten them. A sweep in which every venue failed is not kept."""
    from bot.config import RUNTIME
    from bot.core.scan_flight import FLIGHTS, MARKET_TTL_S

    async def _sweep():
        signals = await engine.scanner.scan()
        errs = dict(getattr(engine.scanner, "last_fetch_errors", None) or {})
        return list(signals or []), errs

    shared = await FLIGHTS.run(
        ("market", str(RUNTIME.asset_universe), id(engine)), _sweep,
        ttl_s=MARKET_TTL_S, keep=lambda v: not _sweep_failed(v[1]))
    # Each caller gets its own copies. The doors sort the list in place and
    # some annotate a signal, and the read is shared: one caller's sort must
    # not reorder another's card.
    import copy as _copy

    from bot.core.scan_flight import Shared
    signals, errs = shared.value
    return Shared(([_copy.copy(x) for x in signals], dict(errs)),
                  shared.how, shared.age_s)


class ScanMarketSkill(BaseSkill):
    name = "scan_market"
    description = "Scan exchange for top movers"

    async def execute(self, engine: RuneClawEngine, **kwargs: Any) -> str:
        from bot.core.scan_flight import MARKET_TTL_S, shared_note
        shared = await market_sweep(engine)
        signals, errs = shared.value
        # Which venue answered. `scan()` folds a venue that did not answer
        # into an empty half of the universe, so an empty list is two
        # different facts: a quiet market, or nothing read. Both failing is
        # a failed read — the card says so and the last good scan is kept
        # for every other reader, because an absence must not erase a
        # measurement. One failing is a partial, and the card carries it.
        failed = [f"{k}: {v}" for k, v in errs.items() if v]
        if errs and failed and all(errs.get(k) for k in errs):
            return (f"{_BAD} <b>SCANNER</b>\n\n<i>Could not read the market — "
                    f"{_esc('; '.join(failed))}. Nothing was read; this is not a "
                    f"quiet market.</i>")
        # Stash structured results so the Telegram handler can render the grid
        # card from them (non-breaking: this method still returns its text).
        try:
            engine._last_scan_signals = signals or []
        except Exception:
            pass
        partial = (f"\n<i>\u26a0 {_esc('; '.join(failed))} — that venue was not read, "
                   f"so this scan covers part of the universe.</i>") if failed else ""
        _note = shared_note(shared, MARKET_TTL_S)
        if _note:
            partial += f"\n<i>{_esc(_note)}</i>"
        if not signals:
            return f"{_NEU} <b>SCANNER</b>\n\n<i>No signals detected.</i>{partial}"

        now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
        top = signals[:10]

        from bot.core.market_scanner import group_by_category, category_icon

        lines = [
            f"\U0001f50e <b>MARKET SCANNER</b>\n{SEP}",
            f"<i>\u23f0 {now}  \u2022  {len(signals)} pairs detected</i>{partial}\n",
        ]

        # Group by category (shared helper \u2014 identical ordering everywhere)
        by_cat = group_by_category(top, lambda s: s.asset_category)

        for cat in by_cat:
            cat_icon = category_icon(cat)
            cat_sigs = by_cat[cat]
            lines.append(f"{cat_icon} <b>{cat}</b>")
            lines.append("<pre>")
            for s in cat_sigs:
                arrow = _spark(s.change_pct_24h)
                vol_m = s.volume_usd_24h / 1_000_000 if s.volume_usd_24h else 0
                chg = _chg(s.change_pct_24h)
                spike = " \U0001f4a5" if s.volume_spike else ""
                display_sym = s.symbol.replace(":USDT", "")
                lines.append(
                    f" {arrow} {_esc(display_sym):<12s}"
                    f"  {_price(s.price):<12s}"
                    f"  {chg:>7}"
                    f"  ${vol_m:,.0f}M{spike}"
                )
            lines.append("</pre>")

        # Summary line
        # `bearish = len(top) - bullish` is CLAUDE.md's own banned shape: every
        # row that is not provably bullish becomes a bearish one, so a symbol
        # the venue reported no percentage for was COUNTED and DISPLAYED as
        # bearish. A genuinely flat 0.0% was too. Both are now counted as what
        # they are, and the two tallies no longer have to sum to the total.
        bullish = sum(1 for s in top if s.change_pct_24h is not None and s.change_pct_24h > 0)
        bearish = sum(1 for s in top if s.change_pct_24h is not None and s.change_pct_24h < 0)
        unread = sum(1 for s in top if s.change_pct_24h is None)
        spikes = sum(1 for s in top if s.volume_spike)
        cats_found = len(by_cat)
        _unread_txt = f"  ?  {unread} unread" if unread else ""
        lines.append(f"\n{_OK} {bullish} bullish  {_BAD} {bearish} bearish{_unread_txt}"
                     f"  \u2022  {cats_found} categories")
        if spikes:
            lines.append(f"\U0001f4a5 {spikes} volume spike{'s' if spikes != 1 else ''} detected")
        lines.append("\n<i>\U0001f504 /mode all_markets \u2022 say \"deep scan\" for full analysis</i>")
        return "\n".join(lines)


# ══════════════════════════════════════════════════════════════
# ANALYZE
# ══════════════════════════════════════════════════════════════

class AnalyzeAssetSkill(BaseSkill):
    name = "analyze_asset"
    description = "Run AI analysis on a specific asset"

    async def execute(self, engine: RuneClawEngine, **kwargs: Any) -> str:
        symbol = kwargs.get("symbol", "BTC/USDT")
        from bot.utils.models import MarketSignal
        from bot.core.market_scanner import _classify_symbol

        # Build candidate symbol formats to try:
        # User may pass "ANTHROPICUSDT/USDT" but exchange lists "ANTHROPIC/USDT:USDT"
        candidates = [symbol]
        base = symbol.split("/")[0]
        # If base ends with USDT (e.g. ANTHROPICUSDT), strip it for the real base
        real_base = base[:-4] if base.endswith("USDT") and len(base) > 4 else base
        if real_base != base:
            # Add swap format: ANTHROPIC/USDT:USDT
            candidates.append(f"{real_base}/USDT:USDT")
            candidates.append(f"{real_base}/USDT")
        # Also try swap suffix if not present
        if ":USDT" not in symbol:
            candidates.append(f"{symbol}:USDT")

        # Deduplicate while preserving order
        seen = set()
        unique_candidates = []
        for c in candidates:
            if c not in seen:
                seen.add(c)
                unique_candidates.append(c)

        # Try to classify — check all candidates against known TradFi sets
        category = "Crypto"
        resolved_symbol = symbol
        for cand in unique_candidates:
            cat = _classify_symbol(cand)
            if cat != "Crypto":
                category = cat
                resolved_symbol = cand
                break

        sig = MarketSignal(symbol=resolved_symbol, price=0, change_pct_24h=None,
                           volume_usd_24h=0, asset_category=category,
                           timestamp=datetime.now(UTC))
        try:
            # Use futures exchange for non-Crypto categories
            if category != "Crypto":
                exchange = await engine.scanner._get_futures_exchange()
            else:
                exchange = await engine.scanner._get_exchange()

            # Try each candidate format until one works
            ticker = None
            working_symbol = resolved_symbol
            for cand in unique_candidates:
                try:
                    ticker = await exchange.fetch_ticker(cand)
                    if ticker and float(ticker.get("last", 0) or 0) > 0:
                        working_symbol = cand
                        break
                except Exception:
                    continue

            # If spot exchange failed, try futures exchange too
            if not ticker and category == "Crypto":
                try:
                    fut_exchange = await engine.scanner._get_futures_exchange()
                    for cand in unique_candidates:
                        try:
                            ticker = await fut_exchange.fetch_ticker(cand)
                            if ticker and float(ticker.get("last", 0) or 0) > 0:
                                working_symbol = cand
                                # Re-classify with resolved symbol
                                category = _classify_symbol(working_symbol)
                                if category == "Crypto" and ":USDT" in working_symbol:
                                    category = _classify_symbol(working_symbol)
                                break
                        except Exception:
                            continue
                except Exception:
                    pass

            if not ticker:
                raise ValueError(f"No ticker data for any of: {unique_candidates}")

            sig = MarketSignal(
                symbol=working_symbol, price=float(ticker.get("last", 0)),
                change_pct_24h=_maybe_pct(ticker.get("percentage")),
                volume_usd_24h=float(ticker.get("quoteVolume", 0) or 0),
                asset_category=category,
                timestamp=datetime.now(UTC),
            )
        except Exception:
            return f"{_BAD} <b>ANALYSIS</b>\n\n<i>Could not fetch data for</i> <code>{_esc(symbol)}</code>"

        # C2-21 FIX: Guard against zero/negative price reaching the analyzer
        if sig.price <= 0:
            return f"{_BAD} <b>ANALYSIS</b>\n\n<i>Invalid price (0 or negative) for</i> <code>{_esc(symbol)}</code>"

        _since = time.time()
        idea = await engine._analyze_signal(sig, is_admin=kwargs.get("is_admin", False),
                                            user_id=kwargs.get("user_id"),
                                            user_tier=kwargs.get("user_tier"))
        if idea is None:
            vol_m = sig.volume_usd_24h / 1_000_000 if sig.volume_usd_24h else 0
            arrow = _spark(sig.change_pct_24h)
            why = declined_analysis_reason(
                sig.symbol, _since,
                getattr(engine.analyzer, "_last_rejection_diag", None),
                getattr(engine, "_last_rejections", None) or {})
            diag = why.get("diag") or {}
            diag_lines = []
            if diag.get("regime"):
                diag_lines.append(f"Regime: <code>{diag['regime']}</code>")
            if diag.get("direction"):
                diag_lines.append(f"Bias: <code>{diag['direction']}</code>")
            # Bullishness, oriented to the bias: printed bare it read "30%"
            # beside "Bias: SHORT" for a strongly confirmed short. And `is not
            # None`: a confluence of 0.0 is the most bearish reading there is.
            if (isinstance(diag.get("confluence"), (int, float))
                    and not isinstance(diag.get("confluence"), bool)):
                from bot.formatters.confluence import confluence_words
                diag_lines.append("Confluence: <code>" + _esc(confluence_words(
                    diag["confluence"], diag.get("direction"))) + "</code>")
            if diag.get("blended") is not None:
                diag_lines.append(f"Final score: <code>{diag['blended']:.0%}</code>")
            if diag.get("threshold"):
                diag_lines.append(f"Threshold: <code>{diag['threshold']:.0%}</code>")
            if diag.get("regime_penalty") and diag["regime_penalty"] > 0:
                diag_lines.append(f"Regime penalty: <code>-{diag['regime_penalty']:.0%}</code>")
            if why["source"] == "risk":
                reason_text = "Refused by the risk gate"
                failed = why["failed"] or [why["reason"] or "no check named"]
                diag_lines = [_esc(c) for c in failed[:6]]
                if len(failed) > 6:
                    diag_lines.append(f"and {len(failed) - 6} more")
            elif why["source"] == "analyzer":
                reason_text = str(diag.get("reason") or "the analyzer gave no reason")
            else:
                reason_text = "nothing recorded why during this analysis"
            diag_detail = "\n".join(f"  {l}" for l in diag_lines)
            msg = (
                f"{_NEU} <b>{_esc(symbol)}</b>  {arrow}\n{SEP}\n\n"
                f"- Price: <code>{_price(sig.price)}</code>\n"
                f"- 24h: <code>{_chg(sig.change_pct_24h)}</code>\n"
                f"- Volume: <code>${vol_m:,.0f}M</code>\n\n"
            )
            if diag_lines:
                msg += f"<i>\u25c7 {_esc(reason_text)}</i>\n\n{diag_detail}"
            else:
                msg += f"<i>\u25c7 No actionable signal \u2014 {_esc(reason_text)}</i>"
            return msg

        # Dedup: replace an existing pending idea for the same asset -- but
        # never the ENGINE's own: that one belongs to the autonomous scan and
        # its card's Confirm, and a person asking about the same coin used to
        # delete it. (Two people's analyses still share this dedup: ideas
        # carry no owner, so one person's can replace another's.)
        _owned = getattr(engine, "_engine_pending_ids", None)
        _engine_ids = _owned() if callable(_owned) else set()
        for eid in list(engine._pending_ideas):
            if eid in _engine_ids:
                continue
            if engine._pending_ideas[eid].asset == idea.asset:
                engine._pending_ideas.pop(eid)
                engine._pending_atr.pop(eid, None)
                break
        engine._pending_ideas[idea.id] = idea

        d = idea.direction.value
        d_icon = _OK if d == "LONG" else _BAD
        d_arrow = "\u25b2" if d == "LONG" else "\u25bc"
        rr = idea.risk_reward_ratio
        # The one reading every card of this signal shows (signal_confidence):
        # the blend the floors compare against. `idea.confidence` is what the
        # setup-expectancy nudge and the calibration curve left on the field,
        # so this card said one figure while the signal row and the alert
        # caption for the same idea said another.
        _conf = displayed_confidence(idea)
        sl_d = abs(idea.entry_price - idea.stop_loss)
        tp_d = abs(idea.take_profit - idea.entry_price)

        # Price ladder with box drawing. ADAPTIVE PRECISION: `:,.2f` printed a
        # DOGE setup at 0.1234 / 0.1209 / 0.1284 as TP $0.13 (+$0.00), IN
        # $0.12, SL $0.12 (-$0.00) -- two levels that read the same and two
        # distances that read as nothing, on the text that is the web answer,
        # the Telegram caption and the model's transcript. `_price` is this
        # file's own adaptive reading, for the levels and the distances alike.
        _tp, _in, _sl = _price(idea.take_profit), _price(idea.entry_price), _price(idea.stop_loss)
        if d == "LONG":
            ladder = (
                f"  \U0001f3af TP    \u2502 {_tp:>11}  (+{_price(tp_d)})\n"
                f"  \u2500\u2500\u2500\u2500\u2500\u2500\u253c{'─' * 28}\n"
                f"  {d_arrow}  IN   \u2502 {_in:>11}\n"
                f"  \u2500\u2500\u2500\u2500\u2500\u2500\u253c{'─' * 28}\n"
                f"  \U0001f6d1 SL    \u2502 {_sl:>11}  (-{_price(sl_d)})"
            )
        else:
            ladder = (
                f"  \U0001f6d1 SL    \u2502 {_sl:>11}  (-{_price(sl_d)})\n"
                f"  \u2500\u2500\u2500\u2500\u2500\u2500\u253c{'─' * 28}\n"
                f"  {d_arrow}  IN   \u2502 {_in:>11}\n"
                f"  \u2500\u2500\u2500\u2500\u2500\u2500\u253c{'─' * 28}\n"
                f"  \U0001f3af TP    \u2502 {_tp:>11}  (+{_price(tp_d)})"
            )

        # Confidence bar using gradient blocks. A figure nobody measured draws
        # no fill: an empty bar is a reading of zero.
        conf_w = 12
        if _conf.value is not None:
            conf_fill = int(_conf.value * conf_w)
            conf_bar = _BLOCKS[7] * conf_fill + _BLOCKS[0] * (conf_w - conf_fill)
            conf_ring = _progress_ring(_conf.value * 100)
        else:
            conf_bar = "\u00b7" * conf_w
            conf_ring = "\u2012"
        thesis_bq = _thesis_bq(idea.reasoning, 250, tail="\n\n")
        _record = _setup_record_line(engine, idea)
        # Beside the setup's record, what every card offering an idea carries
        # for the person deciding (`idea_context_lines`): their own live record
        # in the class, and whether the turn is confirmed on the closed bars.
        from bot.formatters.idea_context import idea_context_lines
        _ctx = idea_context_lines(engine, kwargs.get("user_id"), idea)
        _rec_lines = [_esc(x) for x in [_record, *_ctx] if x]
        record_line = ("\n".join(_rec_lines) + "\n\n") if _rec_lines else ""

        return (
            f"{d_icon} <b>{d}  {_esc(idea.asset)}</b>\n{SEP}\n\n"
            f"<pre>"
            f"{ladder}"
            f"</pre>\n\n"
            f"  {conf_ring} Confidence \u2502{conf_bar}\u2502 {_pill(_conf.text())}\n"
            f"  \u2606 Risk:Reward {_stars(rr)} {_pill(idea_rr_words(idea, places=2))}\n\n"
            f"{record_line}"
            f"{thesis_bq}"
            f"\U0001f4ce {_pill(idea.id)}"
        )


# ══════════════════════════════════════════════════════════════
# STATUS / RISK
# ══════════════════════════════════════════════════════════════

class CheckRiskSkill(BaseSkill):
    name = "check_risk"
    description = "Risk dashboard"

    async def execute(self, engine: RuneClawEngine, **kwargs: Any) -> str:
        mode = kwargs.get("mode", "risk")
        user_id = str(kwargs.get("user_id", "") or "")
        portfolio = _get_portfolio(engine, **kwargs)
        state = portfolio.snapshot()
        # THIS caller's breaker and streak. `engine.risk` is the shared
        # operator engine; under per-user live a linked user has their own
        # (`risk_for`), and the card said TRIPPED/CLEAR about the wrong one.
        # Per-user off, or an engine without the seam, is the shared engine,
        # byte-identical to before.
        _risk_for = getattr(engine, "risk_for", None)
        risk = _risk_for(user_id) if (user_id and callable(_risk_for)) else engine.risk
        cb = risk.circuit_breaker_active
        gate = entry_gate(engine, user_id)
        streak = risk.consecutive_losses
        cost = engine.cost.snapshot()

        # The closed-trade record did not read in full: the daily figure,
        # the total and the win rate cover the rows that read.
        record_note = ""
        # LIVE FIX: use real exchange equity and live positions in LIVE mode
        # The book THIS caller may view, through the same isolation guard
        # GetPortfolioSkill and the chat prompt read. This was
        # `engine.live_executor` — the operator's positions, exposure and
        # realized P&L, in dollars, on the risk card of every stranger whose
        # "what's my risk" the chat model answered with this tool. A caller
        # with no live account to view is shown their own PRACTICE book (the
        # paper branch below reads `_get_portfolio`, theirs), with a line
        # saying so.
        _live_ex = engine.viewer_executor(user_id) if CONFIG.is_live() else None
        _practice_note = (_practice_note_for(user_id)
                          if CONFIG.is_live() and _live_ex is None else "")
        if _live_ex is not None:
            executor = _live_ex
            # `live_eq if live_eq > 0 else state.equity_usd` was the second
            # door onto the paper book: an unreadable live balance fell
            # through to the PAPER snapshot, so fixing the engine helper alone
            # would have changed nothing here. None travels.
            display_equity = await engine.get_effective_equity_async(user_id)
            live_open = executor.open_positions
            live_closed = executor.closed_positions
            _exp = committed_margin(live_open)
            total_exp = _exp.total
            exp_note = committed_margin_note(_exp)
            display_open = len(live_open)
            display_total_trades = len(live_closed)
            # `sum((p.pnl_usd or 0) ...)` books every unpriced close as a
            # measured break-even and prints the partial as a whole — and the
            # comment explaining exactly that was already sitting on the next
            # three lines, applied to the win rate only.
            from bot.formatters.realized_totals import closed_record_partial as _partial_fn
            from bot.formatters.realized_totals import closes_on_utc_day as _today_fn
            from bot.formatters.realized_totals import realized_totals as _rt_fn
            from bot.utils.win_rate import win_stats as _win_stats
            # "Daily PnL" on both panes, and this was the realized total of
            # every close ever recorded. The paper branch below reads the
            # day's figure; the live one reads the day's closes now, the one
            # day reading /status and /daily_report share.
            _today_closed, _ = _today_fn(live_closed, datetime.now(UTC))
            display_pnl = _rt_fn(_today_closed)["net"]
            if _partial_fn(executor):
                from bot.formatters.realized_totals import CLOSED_RECORD_UNREAD
                record_note = CLOSED_RECORD_UNREAD
            # Scored over scorable: pnl_usd is Optional, and `or 0` filed
            # every unpriced close as a defeat while len() kept it in the
            # denominator.
            _ws = _win_stats(live_closed)
            # ...and then the tri-state was folded back at the display. A live
            # account with no scorable close read "Win Rate: 0%", a measured
            # record of total failure built from no measurement.
            display_win_rate = _ws["rate"]
        else:
            display_equity = state.equity_usd
            total_exp = sum(p.entry_price * p.quantity for p in portfolio.open_positions)
            exp_note = ""
            display_open = state.open_positions
            display_total_trades = state.total_trades
            display_pnl = state.daily_pnl
            display_win_rate = state.win_rate
        # A LIVE numerator over a PAPER denominator understated exposure and
        # then coloured a gauge with it. Unreadable equity means the ratio is
        # unknown, not zero.
        # `total_exp` is Optional now: a live book where no margin could be
        # read has no exposure to take a ratio of, and 0% is the reassuring
        # end of that range - the reading this gauge is coloured from.
        exp_pct = (total_exp / display_equity * 100
                   if display_equity and total_exp is not None else None)

        from bot.risk.risk_engine import _CORRELATION_GROUPS
        groups: dict[str, int] = {}
        for pos in portfolio.open_positions:
            g = _CORRELATION_GROUPS.get(pos.asset, pos.asset)
            groups[g] = groups.get(g, 0) + 1

        # THE DRAWDOWN THE BREAKER ENFORCES, read ONCE for both panes so they
        # cannot disagree. Both scored off `state.max_drawdown_pct` — the
        # PAPER snapshot — and neither called drawdown_status() at all, one
        # step behind /status, which at least tried. risk_engine's own comment
        # records why that is wrong: live fills never touch the paper
        # portfolio, so in pure-live operation the number does not move. The
        # status pane could therefore print "System Health 100%" beside its
        # own correct "TRIPPED (drawdown)".
        from bot.formatters.drawdown_card import resolve_display_drawdown
        # The CALLER's engine: `engine.risk` is the operator's, and under
        # per-user live the card printed the operator's drawdown beside this
        # caller's equity.
        try:
            _st = risk.drawdown_status()
        except Exception:
            _st = None
        dd = resolve_display_drawdown(state.max_drawdown_pct, _st,
                                      CONFIG.risk.max_drawdown_pct)

        if mode == "status":
            # The operating spend is the deployment's ledger, so its rows are
            # the operator's (`CostBreakdownSkill` says why); anyone else's
            # status card leaves them out rather than print another's dollars.
            own_cost = cost if _caller_is_operator(engine, user_id) else None
            return _practice_prefix(_practice_note) + self._status(
                engine, state, cb, streak, own_cost, exp_pct,
                display_equity, display_open, display_total_trades,
                display_pnl, display_win_rate, gate=gate, dd=dd,
                record_note=record_note)
        return _practice_prefix(_practice_note) + self._risk(
            state, cb, streak, total_exp, exp_pct, groups,
            display_equity, display_open, display_pnl, gate=gate,
            dd=dd, exp_note=exp_note, record_note=record_note)

    def _status(self, engine, state, cb, streak, cost, exp_pct,
                display_equity, display_open, display_total_trades,
                display_pnl, display_win_rate, gate=None, dd=(None, None, 0.0),
                record_note=""):
        # Two-valued off `simulation_mode` alone announced LIVE on an
        # IDLE real account — sim off, live never armed — on a card fed
        # to the LLM as engine state. `mode_label` is the reading and
        # `mode_badge` the one rendering of it.
        mode = mode_badge(mode_label())
        cb_s = gate_words(gate)
        macro = engine.macro_calendar.evaluate()
        macro_icons = {
            "NORMAL": _OK, "PRE_EVENT_CAUTION": _WARN,
            "EVENT_LOCKDOWN": _BAD, "POST_EVENT_VOLATILITY": "\U0001f7e0",
            "BLACKOUT": "\u26ab",
        }
        m_icon = macro_icons.get(macro.state.value, _NEU)
        # The condition behind the state, not the state alone: "Blackout"
        # for an exhausted schedule and for a crashed evaluation read alike.
        from bot.macro.calendar import macro_state_words
        m_label = macro_state_words(macro)
        pnl_icon = _status(display_pnl)

        # THE DRAWDOWN THE BREAKER ENFORCES. This scored System Health off
        # `state.max_drawdown_pct` — the PAPER snapshot — and never called
        # drawdown_status() at all, one step behind /status, which at least
        # tried. risk_engine's own comment records the fact that makes it
        # wrong: live fills never touch the paper portfolio, so in pure-live
        # operation that number does not move. The card could therefore print
        # "System Health 100%" beside its own correct "TRIPPED (drawdown)".
        from bot.formatters.drawdown_card import drawdown_source_note
        _dd_pct, _dd_src, _dd_lim = dd

        # Health score: combine drawdown headroom + streak safety. Three
        # outcomes, not two — an unread drawdown cannot be scored, and
        # scoring it as full headroom is the all-clear this file exists to
        # refuse.
        dd_health = (max(0, 100 - (_dd_pct / _dd_lim * 100))
                     if _dd_pct is not None and _dd_lim > 0 else None)
        streak_health = max(0, 100 - (streak / CONFIG.risk.max_consecutive_losses * 100)) if CONFIG.risk.max_consecutive_losses > 0 else 100
        overall = (dd_health + streak_health) / 2 if dd_health is not None else None
        health_ring = _progress_ring(overall) if overall is not None else _WARN
        _health_txt = _pill(f"{overall:.0f}%") if overall is not None else _pill("not measured")

        return (
            f"\U0001f43e <b>RUNECLAW STATUS</b>\n{SEP}\n\n"
            f"  {cb_s}  \u2502  {mode}  \u2502  {m_icon} {m_label}\n"
            f"  {health_ring} System Health {_health_txt}\n\n"
            # ── Capital card ──
            f"\U0001f4b0 <b>Capital</b>\n"
            + (f"<i>{record_note}</i>\n" if record_note else "")
            + f"- Equity: <code>{_money(display_equity)}</code>\n"
            # "Net" was this caller's equity minus the deployment's operating
            # spend for the day: one person's balance less another's bill,
            # a stock less a day's flow. It is gone, not reworded.
            f"- Daily PnL: <code>{_money(display_pnl, sign=True)}</code>\n"
            f"- Drawdown: <code>{'--' if _dd_pct is None else f'{_dd_pct:.1f}%'}</code>"
            f"{drawdown_source_note(_dd_src)}\n\n"
            # ── Positions card ──
            f"\U0001f4ca <b>Positions</b>\n"
            f"- Open: <code>{display_open} / {CONFIG.risk.max_open_positions}</code>\n"
            f"- Total: <code>{display_total_trades}</code>\n"
            f"- Win Rate: <code>{'--' if display_win_rate is None else f'{display_win_rate:.0%}'}</code>\n"
            f"- Exposure: <code>{'--' if exp_pct is None else f'{exp_pct:.0f}%'}</code>\n\n"
            # ── Risk gate ──
            f"\U0001f6e1 <b>Risk Gate</b>\n"
            f"- Breaker: <code>{gate_words(gate)}</code>\n"
            f"- Streak: <code>{streak} / {CONFIG.risk.max_consecutive_losses}</code>\n"
            # A ROW OF GREEN DOTS IS A CLAIM ABOUT CHECK RESULTS. This drew
            # one dot per check from the BREAKER STATE and the loss streak —
            # neither of which is a check outcome — so a clear breaker painted
            # a full set of passes that nothing had run. The breaker is what
            # this card actually knows, and it is stated above.
            f"- Gate: <code>{'fail-closed — blocking new entries' if cb else 'fail-closed — armed'}</code>"
            # ── Costs: the operator's ledger, on the operator's card only ──
            + (f"\n\n\u26a1 <b>Costs today (UTC)</b>\n"
               f"- LLM: <code>${cost.llm_cost_usd:,.4f}</code>\n"
               f"- Infra: <code>${cost.infra_cost_usd:,.4f}</code>"
               if cost is not None else "")
        )

    def _risk(self, state, cb, streak, total_exp, exp_pct, groups,
              display_equity, display_open, display_pnl, gate=None,
              dd=(None, None, 0.0), exp_note="", record_note=""):
        _gw = gate_words(gate)
        cb_icon, cb_label = _gw.split(" ", 1)
        grp = ", ".join(f"{g}={c}" for g, c in groups.items()) if groups else "none"

        from bot.formatters.drawdown_card import drawdown_source_note
        _dd_pct, _dd_src, _dd_lim = dd

        # Compute an overall risk health score. Two of the three inputs can be
        # unread, and an unread input scored as zero risk is the all-clear
        # this file exists to refuse — so the score is withheld instead.
        dd_r = (_dd_pct / _dd_lim if _dd_pct is not None and _dd_lim > 0
                else None)
        exp_r = (exp_pct / CONFIG.risk.max_portfolio_exposure_pct
                 if exp_pct is not None
                 and CONFIG.risk.max_portfolio_exposure_pct > 0 else None)
        str_r = streak / CONFIG.risk.max_consecutive_losses if CONFIG.risk.max_consecutive_losses > 0 else 0
        _known = [r for r in (dd_r, exp_r, str_r) if r is not None]
        _scorable = dd_r is not None and exp_r is not None
        risk_score = (max(0, 100 - int(sum(_known) / len(_known) * 100))
                      if _scorable else None)
        health_bar = _bar(risk_score, 100, 14) if risk_score is not None else "\u254c" * 14
        _score_txt = _pill(f"{risk_score}%") if risk_score is not None else _pill("not measured")

        return (
            f"{_SHIELD} <b>RISK DASHBOARD</b>\n{SEP}\n\n"
            f"  {cb_icon} Circuit Breaker: <b>{cb_label}</b>\n"
            f"  \u25cf Health Score \u2502{health_bar}\u2502 {_score_txt}\n\n"
            # ── Visual gauges ──
            f"{_gauge('Drawdown', _dd_pct, _dd_lim)}{drawdown_source_note(_dd_src)}\n"
            f"{_gauge('Exposure', exp_pct, CONFIG.risk.max_portfolio_exposure_pct)}\n"
            f"{_gauge('Streak', streak, CONFIG.risk.max_consecutive_losses, unit='#')}\n\n"
            # ── Capital breakdown ──
            f"\U0001f4b0 <b>Capital</b>\n"
            + (f"<i>{record_note}</i>\n" if record_note else "")
            + f"- Equity: <code>{_money(display_equity)}</code>\n"
            f"- Daily PnL: <code>{_money(display_pnl, sign=True)}</code>\n"
            f"- Exposure: <code>{_money(total_exp)}</code>{exp_note}\n"
            f"- Positions: <code>{display_open} / {CONFIG.risk.max_open_positions}</code>\n"
            f"- Groups: <code>{grp}</code>\n\n"
            # ── Configured limits ──
            f"\U0001f512 <b>Limits</b>\n"
            f"- Min Conf: <code>{CONFIG.risk.min_confidence:.0%}</code>\n"
            f"- Min R:R: <code>{CONFIG.risk.min_risk_reward}x</code>\n"
            f"- Max DD: <code>{CONFIG.risk.max_drawdown_pct}%</code>\n"
            f"- Max Daily: <code>{CONFIG.risk.max_daily_loss_pct}%</code>\n"
            f"- Vol Guard: <code>{CONFIG.risk.volatility_guard_atr_pct}% ATR</code>\n"
            f"- Gate: <code>{'fail-closed — blocking new entries' if cb else 'fail-closed — armed'}</code>"
        )


# ══════════════════════════════════════════════════════════════
# PORTFOLIO
# ══════════════════════════════════════════════════════════════

class GetOrdersSkill(BaseSkill):
    """Open and pending orders as the exchange reports them, for the caller's
    OWN account.

    THE ROUTER NAMED THIS SKILL FOR MONTHS AND NOTHING ANSWERED TO IT.
    `intent_router` sends "my open orders", "what's pending", "my limit
    orders" to `get_orders`; Telegram special-cased that to /orders, the web
    aliased it to `get_portfolio` (a positions card, for a question about
    orders), and no chat tool could ask the exchange at all — the prompt's
    own words were "/orders asks the exchange", to a model that cannot run a
    slash command. One registered skill, one permission (the one /orders is
    guarded with), and every surface reaches the same read.

    Three outcomes, and the third is the point: the exchange's list, the
    exchange's NONE, and an exchange that did not answer — said in words
    that rule out "no orders", because a model handed an empty list would
    tell the user nothing is resting.
    """
    name = "get_orders"
    description = "Open/pending orders as the exchange reports them"

    async def execute(self, engine: RuneClawEngine, **kwargs: Any) -> str:
        from bot.core.open_orders import open_orders_for, render_open_orders_html
        # /orders reads once for its PNG card and hands the reading in, then
        # DISPATCHES this skill for the text — so the command's words are
        # this skill's words, and the Telegram guard on /orders is the
        # reference point the web permission is measured against.
        reading = kwargs.get("reading")
        if reading is None:
            reading = await open_orders_for(engine, kwargs.get("user_id", "") or "")
        out = render_open_orders_html(reading)
        if reading.notes:
            out = ("\U0001f50e <b>Pending order status</b>\n" + "\n".join(reading.notes)
                   + "\n\n" + out)
        return out


class GetPortfolioSkill(BaseSkill):
    name = "get_portfolio"
    description = "Portfolio with PnL waterfall"

    async def execute(self, engine: RuneClawEngine, **kwargs: Any) -> str:
        from bot.config import CONFIG

        # LIVE mode: show real exchange data
        # Route to the SAME account the caller's other cards (/start, /risk)
        # show — via the shared viewer resolver — so the two never disagree
        # about which book they describe. A caller with no live account to view
        # is shown their own PRACTICE book below, with a line saying so; this
        # used to hard-code engine.live_executor and leak the operator account
        # to every caller.
        _pf_uid = str(kwargs.get("user_id", "") or "")
        _live_ex = (engine.viewer_executor(_pf_uid)
                    if CONFIG.is_live() and hasattr(engine, 'live_executor') else None)
        _practice_note = (_practice_note_for(_pf_uid)
                          if CONFIG.is_live() and _live_ex is None else "")
        if _live_ex is not None:
            executor = _live_ex
            live_open = executor.open_positions

            # Win rate + real-trade set from the single shared source of truth
            # (bot.skills.live_stats) so this card and every other card compute
            # it identically — no more 38%-vs-52% drift between cards.
            from bot.skills.live_stats import live_win_stats
            _stats = live_win_stats(executor.closed_positions)
            live_closed = _stats["trades"]

            # Get real equity
            user_id = kwargs.get("user_id", "")
            # The `<= 0` fallback was the second door onto the paper book:
            # it caught the unreadable case (now None) AND a genuinely empty
            # live account, and answered both with the paper baseline.
            display_equity = None
            try:
                display_equity = await engine.get_effective_equity_async(user_id)
            except Exception:
                pass

            # NOT sum(p.pnl_usd or 0 ...): that books every unpriced close as
            # a measured break-even and prints the partial result as a whole
            # total, and on an empty book prints $+0.00 in green. The canonical
            # stats carry the tri-state; None means "no measurement" and the
            # renderer paints neither a figure nor an accent for it.
            live_total_pnl = _stats["realized_pnl"]
            _exp = committed_margin(live_open)
            live_exposure = _exp.total
            total_closed = _stats["total"]
            wr = _stats["win_rate"]

            # PURE renderer, so the window on each number can be asserted by
            # rendering the card instead of grepping this file. A source scan
            # sees the label; only a render sees what sits NEXT to it — and
            # the defect was an unlabelled lifetime total printed above a
            # "Recent:" list of green closes.
            from bot.formatters.rich_cards import render_live_portfolio_summary
            lines = render_live_portfolio_summary(
                equity=display_equity, open_count=len(live_open),
                exposure=live_exposure,
                exposure_note=committed_margin_note(_exp),
                realized_pnl=live_total_pnl,
                total_closed=total_closed, win_rate=wr,
                unscored=_stats.get("unscored", 0),
                read_failed=bool(getattr(
                    executor, "closed_trades_read_failed", False)))

            if live_open:
                lines.append("")
                for lp in live_open:
                    d_icon = "\U0001f7e2" if lp.direction == "LONG" else "\U0001f534"
                    lev_str = f" {lp.leverage}x" if (getattr(lp, 'leverage', 0) or 0) > 1 else ""
                    lines.append(f"{d_icon} <b>{lp.symbol}</b> {lp.direction}{lev_str} | ${lp.cost_usd:,.2f}")

            if live_closed:
                lines.extend(["", "<b>Recent:</b>"])
                for t in live_closed[-5:]:
                    # The TOTAL above was rewritten around realized_totals();
                    # these rows kept `or 0`, so an unpriced close renders
                    # "$+0.00" in GREEN — a measured break-even, in the colour
                    # that means profit, on a row nobody could price. The
                    # comment 30 lines up says exactly this about the total.
                    _raw = getattr(t, "pnl_usd", None)
                    pnl_val = (float(_raw) if isinstance(_raw, (int, float))
                               and not isinstance(_raw, bool) else None)
                    icon = ("\u26aa" if pnl_val is None
                            else "\U0001f7e2" if pnl_val >= 0 else "\U0001f534")
                    _cell = ("no recorded P&amp;L" if pnl_val is None
                             else f"<code>{signed_usd(pnl_val)}</code>")
                    lines.append(f"  {icon} {t.symbol} {t.direction} {_cell}")

            if not live_open and not live_closed:
                lines.append("\nNo trades yet. Say \"scan\" to find setups.")

            return "\n".join(lines)

        # PAPER mode: original behavior
        portfolio = _get_portfolio(engine, **kwargs)
        state = portfolio.snapshot()
        # The waterfall ended in the deployment's LLM and infra spend, a "NET"
        # of this book's equity less that spend, and the spend over this
        # book's trade count: the operator's bill against the caller's book,
        # shown to every caller. The book's own P&L stops at Trading; the
        # spend is /costs, the operator's card.
        pnl_icon = _pnl_arrow(state.total_pnl)

        lines = [
            f"\U0001f4b0 <b>PORTFOLIO</b>\n{SEP}",
            f"   {pnl_icon} {_pill(_money(state.total_pnl, sign=True))}\n",
            # ── Balance card ──
            "\U0001f4b3 <b>Balance</b>",
            f"- Equity: <code>{_money(state.equity_usd)}</code>",
            f"- Available: <code>{_money(state.balance_usd)}</code>",
            f"- Win Rate: <code>{state.win_rate:.0%}</code>\n",
            # ── PnL waterfall ──
            "\U0001f4c8 <b>PnL Waterfall</b>",
            "<pre>",
            f"  \u25b8 Gross    {_money(state.total_gross_pnl, sign=True):>14}",
            f"  \u25b8 Commiss  {_money(state.total_commission):>14}",
            f"  {'━' * 30}",
            f"  \u25b6 Trading  {_money(state.total_pnl, sign=True):>14}",
            "</pre>",
        ]

        open_pos = portfolio.open_positions
        if open_pos:
            lines.append(f"\n\U0001f4ca <b>Open Positions</b>  ({len(open_pos)})")
            lines.append(SEP)
            for pos in open_pos:
                d_icon = _OK if pos.direction.value == "LONG" else _BAD
                d_arrow = "\u25b2" if pos.direction.value == "LONG" else "\u25bc"
                size = pos.entry_price * pos.quantity
                lines.append(
                    f"\n  {d_icon}{d_arrow} <b>{_esc(pos.asset)}</b>  {pos.direction.value}\n"
                    f"  - Entry: <code>${pos.entry_price:,.2f}</code>\n"
                    f"  - Size: <code>${size:,.0f}</code>"
                )
        else:
            lines.append(f"\n<i>\u25c7 {state.total_trades} trades \u2022 no open positions</i>")

        # Session tally
        lines.append(f"\n{SEP}")
        lines.append(
            # "Session" here was lifetime: the paper book's state file is
            # loaded at init (tests/test_pnl_window_labels.py, one card over).
            f"<i>All-time: {state.total_trades} trades \u2022 "
            f"Trading {_money(state.total_pnl, sign=True)}</i>"
        )

        return _practice_prefix(_practice_note) + "\n".join(lines)


# ══════════════════════════════════════════════════════════════
# EXECUTE / EXPLAIN
# ══════════════════════════════════════════════════════════════

class ExecutePaperTradeSkill(BaseSkill):
    name = "execute_paper_trade"
    description = "Confirm and execute a pending paper trade"
    async def execute(self, engine: RuneClawEngine, **kwargs: Any) -> str:
        trade_id = kwargs.get("trade_id") or kwargs.get("symbol", "")
        if not trade_id:
            return "Provide a trade_id to confirm."
        return await engine.confirm_trade(trade_id)

#: The votes the explain card prints, strongest first. The analyzer hands
#: the model its top six (`_top_votes`); the card shows the same depth.
_EXPLAIN_VOTES = 6


def _explain_votes_line(idea: Any) -> str:
    """The voters that drove this call, or what is known about why none print.

    Read off the idea's own breakdown (`_confluence_votes`, which the analyzer
    attaches and the flight recorder seals) through the recorder's ranking, so
    the card and the sealed record name the same voters. Three cases, three
    sentences: no breakdown on the idea (a hand-typed ticket, or an idea made
    before the analyzer attached one), a breakdown in which no vote moved the
    score, and the votes.
    """
    from bot.guardian.flight_recorder import compact_votes
    raw = getattr(idea, "_confluence_votes", None)
    if raw is None:
        return "- Votes: <i>not recorded on this idea</i>\n"
    rows = compact_votes(raw)
    if not rows:
        return "- Votes: <i>recorded, and none moved the score</i>\n"
    shown = rows[:_EXPLAIN_VOTES]
    more = f" \u00b7 +{len(rows) - len(shown)} more" if len(rows) > len(shown) else ""
    votes = " \u00b7 ".join(f"{_esc(r['name'])} {r['contribution']:+.2f}" for r in shown)
    return (f"- Votes that drove it (vote \u00d7 weight, strongest first): "
            f"<code>{votes}</code>{more}\n")


class ExplainTradeSkill(BaseSkill):
    """One PENDING idea, explained from what the analyzer recorded on it.

    It claimed more than it did. The MCP tool, its one door, said "a pending
    or historical trade idea" and "omit to list pending ideas": the skill
    searched the pending book only, and an omitted id answered "Trade  not
    found". Its "Signals:" line printed `idea.signals_used`, which the
    analyzer fills with `list(indicators.keys())`: every key it computed,
    `session_high` and `_top_votes` among them, not the signals behind the
    call. The votes that were behind it are on the idea, and
    `_explain_votes_line` prints them. `signals_used` itself is unchanged:
    the risk gate's HTF fallback, the journal, the flight recorder and the
    backtest read it.

    Pending only, and said so. A closed trade's record is the post-mortem,
    which reads the caller's own book; this skill is reached with no caller
    identity (the MCP adapter passes none), so it reaches for no book.
    An omitted id lists the ENGINE's own pending ideas: a ticket a person
    opened carries no owner this skill could check a caller against.
    """
    name = "explain_trade"
    description = "Explain a pending trade idea (omit the id to list the engine's)"

    async def execute(self, engine: RuneClawEngine, **kwargs: Any) -> str:
        trade_id = str(kwargs.get("trade_id") or "").strip()
        try:
            pending = list(engine.pending_ideas)
        except Exception as exc:
            return (f"{_BAD} The pending ideas could not be read "
                    f"({type(exc).__name__}).")
        if not trade_id:
            return self._list(engine, pending)
        for idea in pending:
            if idea.id == trade_id:
                d_icon = _OK if idea.direction.value == "LONG" else _BAD
                # The card whose entire subject is the reason. It quoted the
                # provenance tag when the model gave none — an EXPLANATION
                # header over a machine stamp. Provenance is real and stays,
                # under its own label; the blockquote is now the model's words
                # or nothing, and the card says which.
                tag = provenance_tag(idea.reasoning)
                prose_bq = _thesis_bq(idea.reasoning, 2000)
                return (
                    f"{_BOOK} <b>EXPLANATION</b>\n{SEP}\n\n"
                    f"  {d_icon} {_pill(idea.id)}\n"
                    f"  {idea.direction.value} {_esc(idea.asset)}\n\n"
                    f"- Confidence: <code>{displayed_confidence(idea).text()}</code>\n"
                    + _explain_votes_line(idea)
                    + (f"- Provenance: <code>{_esc(tag)}</code>\n" if tag else "")
                    + "\n"
                    + (prose_bq or
                       "<i>No written rationale was recorded for this idea — "
                       "the model returned a direction and a confidence "
                       "without one.</i>")
                )
        return (f"\u2718 No pending idea {_pill(_esc(trade_id))}. Only an idea "
                "still pending is explained here; one that was confirmed, "
                "skipped or expired has left the pending book, and a closed "
                "trade's record is <code>/postmortem</code>.")

    @staticmethod
    def _list(engine: Any, pending: list) -> str:
        """The engine's own pending ideas, by id, for the caller to pick one."""
        head = f"{_BOOK} <b>PENDING IDEAS</b>\n{SEP}\n"
        try:
            mine = set(engine._engine_pending_ids())
        except Exception as exc:
            return (f"{head}\n{_BAD} Could not tell the engine's ideas from "
                    f"people's tickets ({type(exc).__name__}), so none are "
                    "listed. An idea can still be explained by its id.")
        ideas = [i for i in pending if i.id in mine]
        others = len(pending) - len(ideas)
        lines = [head]
        if not ideas:
            lines.append("No idea of the engine's is pending right now.")
        for i in ideas:
            d_icon = _OK if i.direction.value == "LONG" else _BAD
            lines.append(f"  {d_icon} <code>{_esc(i.id)}</code> "
                         f"{i.direction.value} {_esc(i.asset)} \u00b7 "
                         f"{displayed_confidence(i).text()}")
        if others:
            lines.append(f"\n<i>{others} pending ticket(s) opened by a person "
                         "are not listed: each is theirs.</i>")
        if ideas:
            lines.append("\nExplain one by its id.")
        return "\n".join(lines)


# ══════════════════════════════════════════════════════════════
# BACKTEST
# ══════════════════════════════════════════════════════════════

class RunBacktestSkill(BaseSkill):
    name = "run_backtest"
    description = "Backtest a symbol on a frozen benchmark snapshot (chat: 'backtest SOL')"

    # An OVERRIDE, not the location. None means "resolve at call time" — see
    # bot.backtest.snapshot.benchmark_root for why the snapshots had to move
    # out from under the data/ symlink. Kept as a settable class attribute
    # because tests point it at a tmp_path; replacing it with a bare function
    # removed that seam and broke six of them.
    _BENCH_DIR = None

    @classmethod
    def _bench_dir(cls) -> Path:
        if cls._BENCH_DIR is not None:
            return Path(cls._BENCH_DIR)
        from bot.backtest.snapshot import benchmark_root
        return benchmark_root()

    _TIMEOUT_SEC = 240.0
    _LAST_BARS = 600           # ~25 days of 1h — fast enough for a chat reply
    _running = False           # single-flight: a backtest saturates a core

    @classmethod
    def find_dataset_for_symbol(cls, symbol: str):
        """(dataset_name, canonical_symbol) for the first frozen snapshot whose
        manifest contains ``symbol`` (base-coin match: 'sol' / 'SOLUSDT' →
        'SOL/USDT:USDT'), or None. Pure filesystem read, fail-soft."""
        want = re.sub(r"[^A-Z0-9]", "", (symbol or "").upper())
        if want.endswith("USDT"):
            want = want[:-4]
        if not want:
            return None
        try:
            for d in sorted(cls._bench_dir().iterdir()):
                man_path = d / "manifest.json"
                if not d.is_dir() or not man_path.exists():
                    continue
                syms = json.loads(man_path.read_text()).get("symbols", {})
                for s in sorted(syms):
                    base = re.sub(r"[^A-Z0-9]", "", s.upper().split("/")[0])
                    if base == want:
                        return d.name, s
        except Exception:
            return None
        return None

    async def _run_dataset_backtest(self, dataset: str, symbol: str) -> Optional[str]:
        """Run the REAL frozen-snapshot backtest (same subprocess isolation as
        the web Strategy Lab) and render a compact scorecard. None on any
        failure — the caller falls back to the synthetic smoke test."""
        import asyncio as _aio
        import sys as _sys
        import uuid as _uuid
        # Repo-root anchored (bot/utils/paths.py) so the runner and this
        # caller agree on where the result lands regardless of cwd.
        from bot.utils.paths import state_path as _state_path
        out_file = _state_path("data/lab") / f"chat_{_uuid.uuid4().hex[:10]}.json"
        out_file.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            _sys.executable, "-m", "bot.backtest.runner",
            "--dataset", str(self._bench_dir() / dataset),
            "--symbols", symbol,
            "--last-bars", str(self._LAST_BARS),
            "--honest", "--strict-data",
            "--output", str(out_file),
        ]
        try:
            proc = await _aio.create_subprocess_exec(
                *cmd, stdout=_aio.subprocess.DEVNULL,
                stderr=_aio.subprocess.DEVNULL)
            try:
                await _aio.wait_for(proc.wait(), timeout=self._TIMEOUT_SEC)
            except _aio.TimeoutError:
                proc.kill()
                return None
            if proc.returncode != 0 or not out_file.exists():
                return None
            r = json.loads(out_file.read_text())
        except Exception:
            return None
        finally:
            try:
                out_file.unlink(missing_ok=True)
            except OSError:
                pass

        def _f(key, default=0.0):
            try:
                return float(r.get(key, default) or default)
            except (TypeError, ValueError):
                return default

        wr = _f("win_rate")
        wr_pct = wr * 100 if wr <= 1.0 else wr
        pf = _f("profit_factor")
        display = display_symbol(symbol)
        return (
            f"{_CHART} <b>BACKTEST — {display}</b>\n{SEP}\n"
            f"<i>Frozen snapshot <code>{dataset}</code> · last {self._LAST_BARS} bars · "
            f"honest fees/fills · real recorded data</i>\n\n"
            f"<pre>"
            f"  Return     {_f('total_return_pct'):>+8.2f}%\n"
            f"  Net PnL    {_money(_f('net_pnl'), sign=True):>12}\n"
            f"  Win rate   {wr_pct:>7.0f}%  ({int(_f('total_trades'))}t)\n"
            f"  Profit F   {pf:>8.2f}\n"
            f"  Max DD     {_f('max_drawdown_pct'):>7.2f}%"
            f"</pre>\n\n"
            f"<i>Past simulated performance ≠ future results. The web "
            f"dashboard's Lab view has curves, per-symbol splits and longer "
            f"windows.</i>"
        )

    async def execute(self, engine: RuneClawEngine, **kwargs: Any) -> str:
        # Real frozen-dataset run when the ask names a symbol we have a
        # snapshot for (this is what "backtest SOL" in chat should mean).
        symbol_ask = str(kwargs.get("symbol") or "").strip()
        if symbol_ask and not RunBacktestSkill._running:
            hit = self.find_dataset_for_symbol(symbol_ask)
            if hit is not None:
                RunBacktestSkill._running = True
                try:
                    rendered = await self._run_dataset_backtest(*hit)
                finally:
                    RunBacktestSkill._running = False
                if rendered is not None:
                    return rendered
                # fall through to the synthetic smoke test on failure

        from bot.backtest.data_loader import DataLoader
        from bot.backtest.engine import BacktestEngine
        from bot.backtest.models import BacktestConfig

        bars_count = min(int(kwargs.get("bars", 720)), 5000)
        seed = int(kwargs.get("seed", 42))
        config = BacktestConfig(symbol="BTC/USDT", timeframe="1h")
        bars = DataLoader.generate_synthetic(bars=bars_count, seed=seed)
        # This runs inside the long-lived Telegram process: a /backtest that
        # raised used to leave the LIVE bot analysing with calibration,
        # setup-expectancy and external sentiment silently off until restart.
        bt = BacktestEngine(config)
        try:
            r = await bt.run(bars)
        finally:
            bt.cleanup()

        ret_icon = _status(r.total_return_pct)

        # Performance factor bars. `scorecard` is pure and unit-tested — it is
        # a module because this function runs a live engine, so nothing could
        # plant a result and read what the operator would actually see.
        from bot.backtest import scorecard as _sc
        from bot.backtest.funding import funding_figure, funding_note

        wr_bar = _sc.bar(r.win_rate, 1.0, 8)
        pf_bar = _sc.bar(min(r.profit_factor, 3.0), 3.0, 8)
        # More filled = better, like the three rows around it. Passing the raw
        # percentage in drew the BEST outcome as the emptiest bar.
        dd_bar = _sc.drawdown_bar(r.max_drawdown_pct, 20.0, 8)
        sharpe_bar = _sc.bar(min(max(r.sharpe_ratio, 0), 3.0), 3.0, 8)
        # A bar cannot show 3.0 apart from 3.76 apart from 30.0, and on
        # synthetic data an absurd Sharpe is the signal worth seeing.
        pf_cap = _sc.capped(r.profit_factor, 3.0)
        sharpe_cap = _sc.capped(r.sharpe_ratio, 3.0)
        low_sample = _sc.sample_note(r.total_trades)
        # Top-level stages get the bullet; indented sub-rows carry their own
        # tree glyph, and printing both reads as two markers on one line.
        pipeline = "\n".join(
            (f"- {label}: <code>{_esc(value)}</code>" if not label.startswith(" ")
             else f"{label}: <code>{_esc(value)}</code>")
            for label, value in _sc.pipeline_rows(r))

        return (
            f"{_CHART} <b>BACKTEST</b>\n{SEP}\n"
            f"<i>\u25c7 Synthetic data \u2014 tests plumbing, not alpha</i>\n\n"
            # ── Scorecard ──
            f"\U0001f3c6 <b>Scorecard</b>\n"
            f"<pre>"
            f"  Return     {ret_icon} {r.total_return_pct:>+8.2f}%\n"
            f"  Equity         {_money(r.final_equity):>12}\n"
            f"  Net PnL        {_money(r.net_pnl, sign=True):>12}\n"
            f"  Commission     {_money(r.total_commission):>12}\n"
            f"  Slippage       {_money(r.total_slippage):>12}\n"
            # A scorecard that prints a net with no funding row reads as a
            # complete net. Three-valued, from the backtest's own reading.
            f"  Funding        "
            f"{funding_figure(getattr(r, 'funding_state', 'unpriced'), getattr(r, 'total_funding', None)):>12}"
            f"</pre>\n"
            f"<i>{funding_note(getattr(r, 'funding_state', 'unpriced'), getattr(r, 'total_funding', None))}</i>\n\n"
            # ── Factor bars ──
            f"\U0001f4ca <b>Quality Factors</b>\n"
            f"<pre>"
            f"  Win Rate  \u2502{wr_bar}\u2502 {r.win_rate:.0%}   ({r.total_trades}t)\n"
            f"  Profit F  \u2502{pf_bar}\u2502 {r.profit_factor:.2f}{pf_cap}\n"
            f"  Max DD    \u2502{dd_bar}\u2502 {r.max_drawdown_pct:.2f}%\n"
            f"  Sharpe    \u2502{sharpe_bar}\u2502 {r.sharpe_ratio:.2f}{sharpe_cap}\n"
            f"  Sortino                {r.sortino_ratio:>6.2f}"
            f"</pre>\n"
            # Said out loud because the drawdown row reads BACKWARDS without it,
            # and because a saturated bar silently hides the value past its end.
            f"<i>Fuller is better on every bar — drawdown included. "
            f"“+” means the value ran past the end of its bar.</i>\n"
            + (f"<i>⚠ {_esc(low_sample)}</i>\n" if low_sample else "")
            + "\n"
            # ── Pipeline ──
            f"\U0001f504 <b>Pipeline</b>\n"
            f"{pipeline}\n\n"
            f"<i>\u23f1 {r.bars_processed} bars \u2022 {r.duration_seconds:.1f}s \u2022 "
            f"{r.start_date} \u2192 {r.end_date}</i>"
        )


# ══════════════════════════════════════════════════════════════
# REJECTED
# ══════════════════════════════════════════════════════════════

class RejectedTradesSkill(BaseSkill):
    name = "rejected_trades"
    description = "Recent risk-rejected trades"

    async def execute(self, engine: RuneClawEngine, **kwargs: Any) -> str:
        # The CALLER's risk engine when there is one (per-user live), else the
        # shared engine — and the card says which, because a stranger reading
        # the operator's rejections as their own is the shape #86 recorded.
        user_id = str(kwargs.get("user_id") or "")
        risk = engine.risk_for(user_id) if user_id and hasattr(engine, "risk_for") else engine.risk
        scope = "" if (not user_id or risk is not engine.risk) else "  <i>(engine-wide record)</i>"
        history = risk.rejection_history
        if not history:
            # A count, never a verdict: an empty record says the gate has had
            # nothing to judge since it started — not that it is working.
            return (f"{_NEU} <b>REJECTED TRADES</b>{scope}\n\n"
                    "<i>No rejections recorded since this risk engine started. "
                    "That is a count, not a verdict on the gate — a gate with "
                    "nothing to judge rejects nothing.</i>")

        count = int(kwargs.get("count", 5))
        recent = history[-count:]

        lines = [f"{_WARN} <b>REJECTED TRADES</b>  ({len(recent)}/{len(history)}){scope}\n{SEP}"]
        lines.append("")
        for r in reversed(recent):
            d_icon = _OK if r["direction"] == "LONG" else _BAD
            d_arrow = "\u25b2" if r["direction"] == "LONG" else "\u25bc"
            fails = r["checks_failed"]
            fail_str = _esc(fails[0]) if fails else "unknown"
            extra = f" +{len(fails) - 1}" if len(fails) > 1 else ""
            conf_val = r["confidence"]
            ts = r.get("timestamp", "")
            ts_fmt = ""
            if ts:
                try:
                    dt = datetime.fromisoformat(ts)
                    ts_fmt = f"  \u23f0 {dt.strftime('%H:%M')}"
                except Exception:
                    ts_fmt = ""
            lines.append(
                f"  {d_icon}{d_arrow} <b>{_esc(r['asset'])}</b>  {r['direction']}\n"
                f"  - Confidence: <code>{conf_val:.0%}</code>{ts_fmt}\n"
                f"  - Reason: <code>{fail_str}</code>{extra}"
            )
        return "\n".join(lines)


# ══════════════════════════════════════════════════════════════
# HALT
# ══════════════════════════════════════════════════════════════

def _emergency_stop_line() -> str:
    """The halt card's /emergency_stop sentence, true for THIS deployment.

    The card said "or /emergency_stop to close everything" on paper too,
    where that command's flatten returns before closing anything.
    """
    from bot.skills.chat_runtime import emergency_stop_claim
    try:
        live: "bool | None" = bool(CONFIG.is_live())
    except Exception:
        live = None
    return emergency_stop_claim(live)


class HaltSkill(BaseSkill):
    name = "halt"
    description = "Emergency kill-switch"

    async def execute(self, engine: RuneClawEngine, **kwargs: Any) -> str:
        from bot.utils.models import AgentState
        # `reason` is for a caller that is not the operator's /halt (the swarm):
        # the same halt, said honestly in the audit row.
        reason = str(kwargs.get("reason") or "manual halt via /halt command")
        engine.risk.emergency_halt(reason)
        # Halt every per-user risk engine too, so no account can open new trades
        # (default per-user OFF → _user_risk empty → identical to before).
        for _uid, _eng in list(getattr(engine, "_user_risk", {}).items()):
            try:
                _eng.emergency_halt(reason)
            except Exception:
                pass
        cancelled = list(engine._pending_ideas.keys())
        engine._pending_ideas.clear()
        engine._pending_atr.clear()
        engine._transition(AgentState.HALTED, reason)
        label = f"HALT ({reason})" if kwargs.get("reason") else "MANUAL HALT"
        audit(system_log, f"{label}: {len(cancelled)} ideas cancelled",
              action="halt", result="HALTED", data={"cancelled_ids": cancelled})
        return (
            f"\U0001f6a8 <b>EMERGENCY HALT</b>\n{SEP}\n\n"
            f"- Circuit Breaker: {_BAD} <b>TRIPPED</b>\n"
            f"- Ideas Cancelled: <code>{len(cancelled)}</code>\n"
            f"- Engine: <code>HALTED</code>\n\n"
            f"<i>\u26a0 All trading paused. Open positions are not closed — their "
            f"stops and targets stay managed. Use /reset to resume. "
            f"{_emergency_stop_line()}</i>"
        )


# ══════════════════════════════════════════════════════════════
# WALK FORWARD
# ══════════════════════════════════════════════════════════════

class WalkForwardSkill(BaseSkill):
    name = "walk_forward"
    description = "Walk-forward backtest"

    async def execute(self, engine: RuneClawEngine, **kwargs: Any) -> str:
        from bot.backtest.data_loader import DataLoader
        from bot.backtest.engine import walk_forward_backtest
        from bot.backtest.models import BacktestConfig

        bars_count = min(int(kwargs.get("bars", 1440)), 5000)
        seed = int(kwargs.get("seed", 42))
        folds = int(kwargs.get("folds", 3))
        config = BacktestConfig(symbol="BTC/USDT", timeframe="1h")
        bars = DataLoader.generate_synthetic(bars=bars_count, seed=seed)
        result = await walk_forward_backtest(bars, config, n_folds=folds)

        lines = [
            f"\U0001f4c8 <b>WALK-FORWARD</b>\n{SEP}",
            "",
            "<pre>",
            f"  {'FOLD':>4}  {'TRAIN':>8}  {'TEST':>8}  {'TRADES':>7}",
            f"  {'━'*4}  {'━'*8}  {'━'*8}  {'━'*7}",
        ]
        for f in result.folds:
            lines.append(
                f"  {f['fold']:>4}  {f['train_return_pct']:>+7.2f}%"
                f"  {f['test_return_pct']:>+7.2f}%"
                f"  {f['train_trades'] + f['test_trades']:>7}"
            )
        gap = result.train_test_gap
        gap_icon = _OK if abs(gap) <= 2 else _WARN if abs(gap) <= 5 else _BAD
        lines.append(f"  {'━' * 33}")
        lines.append(f"  Avg Train  {result.aggregate_train_return:>+7.2f}%")
        lines.append(f"  Avg Test   {result.aggregate_test_return:>+7.2f}%")
        lines.append(f"  Gap        {gap:>+7.2f}%  {gap_icon}")
        cons_bar = _bar(result.consistency_score, 1.0, 8)
        lines.append(f"  Consist.   \u2502{cons_bar}\u2502 {result.consistency_score:>5.0%}")
        lines.append("</pre>")
        if gap > 2:
            lines.append(f"\n{_WARN} <i>\u26a0 Overfitting risk detected</i>")
        return "\n".join(lines)


# ══════════════════════════════════════════════════════════════
# MACRO
# ══════════════════════════════════════════════════════════════

_MACRO_STATE_ICONS = {
    "NORMAL": _OK, "PRE_EVENT_CAUTION": _WARN,
    "EVENT_LOCKDOWN": _BAD, "POST_EVENT_VOLATILITY": "\U0001f7e0",
    "BLACKOUT": "\u26ab",
}
_IMPACT_ICONS = {"LOW": "\U0001f7e2", "MEDIUM": "\U0001f7e1", "HIGH": "\U0001f534",
                 "CRITICAL": "\u26a0\ufe0f"}


def _macro_gate_lines(ctx) -> list[str]:
    """What the ENTRY GATE reads, from the v2 provider's context — the risk
    engine sizes off `macro_provider.get_context()` (check #18) and only falls
    back to the hardcoded calendar when that is absent, so a card that shows
    the calendar alone can say "Normal" while the gate is refusing entries off
    a stale seed. ``ctx`` is the context, ``None`` when no provider is wired,
    or an Exception when the read raised. Three-valued per field (`_present`):
    an unreadable size multiplier is not full size.
    """
    from bot.skills.macro_skills import _present
    if ctx is None:
        return ["- Entry gate: <code>unavailable</code> — no v2 macro provider is "
                "wired, so the gate reads this calendar alone"]
    if isinstance(ctx, Exception):
        return ["- Entry gate: <code>could not be read</code> — the macro provider "
                "raised; do not tell the user the gate is clear"]
    out = [f"- Entry gate: risk state <code>{_esc(str(getattr(ctx, 'risk_state', 'unknown')))}"
           f"</code>, size multiplier <code>{_esc(_present(ctx, 'size_multiplier'))}</code>"]
    if getattr(ctx, "is_blind", False):
        out.append("  \u26a0\ufe0f the gate's calendar is BLIND — no seed loaded")
    if getattr(ctx, "is_stale", False):
        out.append("  \u26a0\ufe0f the gate's calendar is STALE — past its max age")
    expl = str(getattr(ctx, "explanation", "") or "")
    if expl:
        out.append(f"  <i>{_esc(expl[:200])}</i>")
    return out


def render_macro_calendar(snap, upcoming, gate_ctx, *, has_events: "bool | None",
                          format_times=None) -> str:
    """The MACRO CALENDAR card, pure: the state with the condition behind it
    (`macro_state_words` — exhausted, unreadable, empty), the schedule, and
    the entry gate's own reading. ``upcoming`` is the listing, or ``None``
    when the listing could not be read — which prints as unread, never as an
    empty schedule.

    The card read `snap.state` alone: an exhausted schedule rendered
    "🟢 Normal" (fail-closed off) or "⚫ Blackout" (on) with no events and no
    sentence, and a crashed evaluation rendered "⚫ Blackout" with no reason.
    `if upcoming:` had no else, so "no future event remains" looked like a
    short list. Every event's icon came from `getattr(ev, "severity",
    "medium")` — a field MacroEvent does not have — so every row was yellow
    from a default; `impact` is the record's field. And `ev.timestamp` does
    not exist either (`scheduled_utc` does), so the day never printed.
    """
    from bot.macro.calendar import MacroCalendar, macro_state_words
    fmt = format_times or MacroCalendar.format_event_times
    state = str(getattr(snap.state, "value", snap.state))
    icon = _MACRO_STATE_ICONS.get(state, _NEU)
    lines = [f"\U0001f4c5 <b>MACRO CALENDAR</b>\n{SEP}", "",
             f"  {icon} <b>{_esc(macro_state_words(snap, has_events))}</b>"]
    if getattr(snap, "active_event", None):
        lines.append(f"- Active: <code>{_esc(snap.active_event.label)}</code>")
    tun = getattr(snap, "time_until_next", None)
    if tun:
        hours = tun.total_seconds() / 3600
        if hours < 1:
            t = f"{tun.total_seconds() / 60:.0f}min"
        elif hours < 24:
            t = f"{hours:.1f}h"
        else:
            t = f"{hours / 24:.1f}d"
        lines.append(f"- Next event in: <code>{t}</code>")

    lines.extend(_macro_gate_lines(gate_ctx))

    if getattr(snap, "unreadable", False) or upcoming is None:
        lines.append("\n\U0001f4cb <b>Upcoming</b>: could not be read — the calendar "
                     "did not evaluate; do not say the schedule is clear")
    elif upcoming:
        lines.append("\n\U0001f4cb <b>Upcoming</b>")
        for ev in upcoming:
            times = fmt(ev)
            impact = str(getattr(ev, "impact", "") or "").upper()
            imp_icon = _IMPACT_ICONS.get(impact, _NEU)
            when = getattr(ev, "scheduled_utc", None)
            day_str = when.strftime("%a %b %d") if isinstance(when, datetime) else ""
            lines.append(f"  {imp_icon} <b>{_esc(ev.label)}</b>"
                         + (f" ({_esc(impact.lower())} impact)" if impact else " (impact not on record)"))
            _day = f"{day_str} \u2022 " if day_str else ""
            lines.append(f"    {_day}<code>{times['utc']}</code>")
            lines.append(f"    <code>{times['et']}</code>")
    elif getattr(snap, "stale", False):
        lines.append("\n\U0001f4cb <b>Upcoming</b>: none — the schedule is exhausted "
                     "(every event on it is in the past). Macro event protection "
                     "from this calendar has lapsed until it is regenerated.")
    elif has_events is False:
        lines.append("\n\U0001f4cb <b>Upcoming</b>: none — no calendar is loaded, so "
                     "this card protects against nothing")
    else:
        lines.append("\n\U0001f4cb <b>Upcoming</b>: none scheduled")
    return "\n".join(lines)


class MacroCalendarSkill(BaseSkill):
    name = "macro_calendar"
    description = "Macro event calendar"

    async def execute(self, engine: RuneClawEngine, **kwargs: Any) -> str:
        cal = engine.macro_calendar
        snap = cal.evaluate()
        # None, not []: a listing that RAISED is not an empty schedule, and
        # the card's else-branch for [] says "none scheduled".
        upcoming: Any
        try:
            upcoming = list(cal.upcoming(limit=5))
        except Exception:
            upcoming = None
        _has = getattr(cal, "has_events", None)
        try:
            has_events: "bool | None" = bool(_has()) if callable(_has) else None
        except Exception:
            has_events = None
        # The gate's own reading. `None` when no provider is wired; the
        # exception itself when the read raised, so the card can say which.
        provider = getattr(engine, "macro_provider", None)
        gate_ctx: Any = None
        if provider is not None:
            try:
                gate_ctx = provider.get_context()
            except Exception as exc:
                gate_ctx = exc
        return render_macro_calendar(snap, upcoming, gate_ctx, has_events=has_events,
                                     format_times=getattr(cal, "format_event_times", None))


# ══════════════════════════════════════════════════════════════
# JOURNAL
# ══════════════════════════════════════════════════════════════

class TradePostmortemSkill(BaseSkill):
    """One closed trade of the caller's, read from the record and told
    three-valued. `bot/core/trade_postmortem.py` is the seam; this resolves
    the CALLER's book and hands the journal over, so a trade id can only ever
    name a close the caller owns.

    Which book is the same question GetPortfolioSkill and TradeJournalSkill
    answer, and it is answered the same way: live mode reads the caller's
    linked executor through the shared viewer resolver (never the operator's
    book — the leak GetPortfolioSkill records fixing); anything else reads
    the caller's own PAPER portfolio, the rows `/journal` renders. The first
    draft read `viewer_executor` unconditionally, which with per-user live
    OFF is the shared operator executor for every caller — so on a paper
    deployment a stranger's "review my last trade" was answered with the
    operator's most recent live close, dollars and all, while their own
    paper closes were reported as "No closed trades on your account".

    Three outcomes on the way to the book, not two: a resolver that RAISES
    is told as could-not-read (the leaf's own sentence), and only a resolver
    that answers None is told as no-linked-account. Folding the first into
    the second manufactured a confident negative from a read that never
    happened.
    """
    name = "trade_postmortem"
    description = "Post-mortem of one closed trade"

    async def execute(self, engine: RuneClawEngine, **kwargs: Any) -> str:
        from bot.config import CONFIG
        from bot.core.trade_postmortem import postmortem_for, render_postmortem, valid_trade_id
        user_id = str(kwargs.get("user_id") or "")
        symbol = kwargs.get("symbol") or None
        raw_id = kwargs.get("trade_id")
        trade_id = valid_trade_id(raw_id) if raw_id else None
        if raw_id and trade_id is None:
            return "\U0001f4cb That is not a trade id I can look up."
        journal = getattr(engine, "journal", None)
        if CONFIG.is_live() and hasattr(engine, "live_executor"):
            try:
                executor = engine.viewer_executor(user_id)
            except Exception:
                return render_postmortem("unreadable", None, book="live")
            if executor is None:
                return ("\U0001f4cb No linked live account on this user, so there "
                        "are no live closes to post-mortem. Use <code>/connect</code> "
                        "to link your exchange keys.")
            return postmortem_for(executor, journal, symbol=symbol, trade_id=trade_id,
                                  user_id=user_id, book_kind="live")
        try:
            portfolio = _get_portfolio(engine, user_id=user_id)
        except Exception:
            portfolio = None
        if portfolio is None:
            return render_postmortem("unreadable", None, book="paper")
        return postmortem_for(portfolio, journal, symbol=symbol, trade_id=trade_id,
                              user_id=user_id, book_kind="paper")


class TradeJournalSkill(BaseSkill):
    name = "trade_journal"
    description = "Trade history"

    async def execute(self, engine: RuneClawEngine, **kwargs: Any) -> str:
        portfolio = _get_portfolio(engine, **kwargs)
        history = portfolio._history
        if not history:
            return f"{_NEU} <b>TRADE JOURNAL</b>\n\n<i>\u25c7 No closed trades yet.</i>"

        count = int(kwargs.get("count", 10))
        recent = history[-count:]

        lines = [f"\U0001f4d3 <b>TRADE JOURNAL</b>  ({len(recent)}/{len(history)})\n{SEP}"]
        lines.append("")

        total_pnl = 0.0
        wins = 0
        losses = 0
        flat = 0
        for trade in reversed(recent):
            # Three outcomes: the paper book always prices a close, and a
            # measured 0.0 is a break-even — it used to be filed as a LOSS,
            # and the record line counted it in the L column.
            is_win = trade.pnl > 0
            is_loss = trade.pnl < 0
            if is_win:
                wins += 1
            elif is_loss:
                losses += 1
            else:
                flat += 1
            total_pnl += trade.pnl
            icon = _OK if is_win else (_BAD if is_loss else _NEU)
            arrow = "\u25b2" if is_win else ("\u25bc" if is_loss else "\u25ac")
            tag = "WIN" if is_win else ("LOSS" if is_loss else "FLAT")
            dur = ""
            if trade.closed_at and trade.opened_at:
                h = (trade.closed_at - trade.opened_at).total_seconds() / 3600
                dur = f" \u2022 {h:.1f}h"
            exit_p = f"${trade.exit_price:,.2f}" if trade.exit_price else "open"
            size = trade.entry_price * trade.quantity

            lines.append(
                f"  {icon}{arrow} <b>{_esc(trade.asset)}</b>  {trade.direction.value}  {tag}\n"
                f"  - Entry: <code>${trade.entry_price:,.2f}</code> \u2192 Exit: <code>{exit_p}</code>\n"
                f"  - PnL: <code>{signed_usd(trade.pnl)}</code>  |  Size: <code>${size:,.0f}</code>{dur}"
            )

        # The rate is over DECIDED closes (a flat is neither), and the line
        # says it is the last N shown — the window, not the record.
        decided = wins + losses
        wr = wins / decided if decided else None
        wr_bar = _bar(wr if wr is not None else 0.0, 1.0, 8)
        flat_s = f" / {flat}F" if flat else ""
        rate_s = (f"<code>{wr:.0%}</code> of {decided} decided" if wr is not None
                  else "<code>\u2014</code> (no decided close)")
        lines.append(f"\n{SEP}")
        lines.append(
            f"<b>Last {len(recent)} closes</b>\n"
            f"- Record: <b>{wins}W / {losses}L{flat_s}</b>  "
            f"\u2502{wr_bar}\u2502 {rate_s}\n"
            f"- Net PnL: <code>{signed_usd(total_pnl)}</code>"
        )
        return "\n".join(lines)


# ══════════════════════════════════════════════════════════════
# COSTS
# ══════════════════════════════════════════════════════════════

class CostBreakdownSkill(BaseSkill):
    """Today's model and API spend against the daily budget: the operator's.

    THREE CLAIMS ON ONE CARD WERE ABOUT TWO PEOPLE. "Net" was the CALLER's
    equity minus the OPERATOR's operating cost, "Per Trade" the operator's
    cost over the caller's trade count, and the breakdown walked five
    categories and skipped `chat` while the total counted it, so the parts did
    not add up to the whole. The chat tool said "against the daily budget" and
    the card printed no budget. And `costs` was held by viewers, self-admitted
    paper users and web chat, who were shown the operator's spend.

    The spend is one ledger for the deployment (`engine.cost`); there is no
    per-caller reading of it, so the card is the operator's: `costs` is held
    by no role but admin, and the card asks again. Every category the ledger
    books is printed, so the parts sum to the total, and the budget lines are
    `cost.budget_reading`, built from the functions the gates call. A call on
    a model with no price on record has an unknown cost, so a ledger holding
    one makes every dollar here a floor, and the card says so.
    """
    name = "costs"
    description = "Today's model and API spend against the daily budget (operator)"

    async def execute(self, engine: RuneClawEngine, **kwargs: Any) -> str:
        from bot.core.cost import COST_CATEGORIES, budget_reading
        head = f"\U0001f4b0 <b>MODEL &amp; API SPEND \u00b7 TODAY (UTC)</b>\n{SEP}"
        if not _caller_is_operator(engine, str(kwargs.get("user_id") or "")):
            return (f"{head}\n\nThe model and API spend is the deployment's, one "
                    "ledger for every account, so it is shown to the operator "
                    "only.")
        try:
            cost = engine.cost.snapshot()
            b = budget_reading(cost, CONFIG.llm)
        except Exception as exc:
            return (f"{head}\n\n{_BAD} The cost ledger could not be read "
                    f"({type(exc).__name__}), so today's spend is unknown.")

        # An unpriced call's cost is unknown: what was spent is a floor and
        # what is left a ceiling, on every line.
        floor = "at least " if b["unpriced_calls"] else ""
        ceil = "at most " if b["unpriced_calls"] else ""
        lines = [head, ""]
        if b["unpriced_calls"]:
            lines.append(
                f"{_WARN} {b['unpriced_calls']} call(s) used a model with no "
                "price on record. Their cost is unknown, so every dollar "
                "figure below is a floor.\n")
        # What the day's figures cover: the whole day, or only since a start.
        from bot.core.cost import SPEND_OFF, SPEND_UNREADABLE
        _kept = getattr(engine.cost, "persistence", None)
        if _kept == SPEND_UNREADABLE:
            lines.append(
                f"{_WARN} Today's spend before the last restart could not be "
                "read, so these figures count from that restart, and today's "
                "caps can be spent past their budget.\n")
        elif _kept == SPEND_OFF:
            lines.append("<i>These figures are this process's own, counted "
                         "from its start.</i>\n")
        lines.extend([
            "\u26a1 <b>LLM</b>",
            f"- Spent: <code>{floor}${cost.llm_cost_usd:,.4f}</code> "
            f"({cost.llm_calls} calls)",
            f"- Tokens in / out: <code>{cost.prompt_tokens:,}</code> / "
            f"<code>{cost.completion_tokens:,}</code>",
        ])

        # Every category the ledger booked, in its own order, then any it
        # does not name: a part left out is a total the parts do not reach.
        cats = list(COST_CATEGORIES) + sorted(
            set(cost.cost_by_category) - set(COST_CATEGORIES))
        booked = [(c, cost.cost_by_category[c], cost.calls_by_category.get(c))
                  for c in cats if c in cost.cost_by_category
                  and (cost.cost_by_category[c] or cost.calls_by_category.get(c))]
        if booked:
            lines.append("\n\U0001f4ca <b>By category</b>")
            for c, usd, n in booked:
                calls = f"({n})" if n is not None else "(calls not recorded)"
                lines.append(f"- {_esc(c.replace('_', ' ').title())}: "
                             f"<code>${usd:,.4f}</code> {calls}")
            summed = sum(usd for _c, usd, _n in booked)
            if abs(summed - float(cost.llm_cost_usd)) > 1e-9:
                lines.append(
                    f"<i>The categories add up to ${summed:,.4f} of the "
                    f"${cost.llm_cost_usd:,.4f} total; the rest was booked "
                    "under no category.</i>")

        lines.append("\n\U0001f3af <b>Budget</b>")
        lines.append(
            f"- Daily: <code>{floor}${b['spent']:,.4f}</code> of "
            f"<code>${b['daily_budget']:,.2f}</code> \u00b7 "
            f"<code>{ceil}${b['daily_left']:,.4f}</code> left")
        cap_src = ("its own cap" if b["chat_cap_is_own"]
                   else f"{b['chat_share']:.0%} of the daily budget")
        lines.append(
            f"- Chat: <code>{floor}${b['chat_spent']:,.4f}</code> of "
            f"<code>${b['chat_cap']:,.2f}</code> ({cap_src}) \u00b7 "
            f"<code>{ceil}${b['chat_left']:,.4f}</code> left \u00b7 "
            f"{b['chat_calls']} of {b['call_limit']} calls")
        if b["chat_bound"] and not b["admin_chat_bound"]:
            # A dollar bound, and an admin's chat is not held to it
            # (`cost.admin_chat_exempt`): "chat has stopped" would be false
            # of the operator reading this card.
            lines.append(f"  {_BAD} Chat has stopped for members today: "
                         f"{_esc(b['chat_bound'])} reached.")
            lines.append("  Admin chat is exempt from the dollar bounds: it "
                         "still answers on a paid model, and what it spends "
                         "is still booked here.")
        elif b["chat_bound"]:
            lines.append(f"  {_BAD} Chat has stopped for today: "
                         f"{_esc(b['chat_bound'])} reached.")
        # One signed-in user's slice of chat (admins are not held to it).
        # Amounts only: the card never names who spent what.
        _busiest = ("no signed-in user booked yet" if b["busiest_user_spent"] is None
                    else f"busiest <code>{floor}${b['busiest_user_spent']:,.4f}</code>")
        lines.append(
            f"- Per user: up to <code>${b['user_cap']:,.4f}</code> "
            f"({b['user_share']:.0%} of chat) · {b['users_today']} "
            f"user(s) today · {_busiest}")
        if b["user_split_since"]:
            lines.append(f"  <i>Each user's figures count from "
                         f"{_esc(b['user_split_since'])}: the day's ledger was "
                         "kept without them before then.</i>")
        if b["thesis_cap"] is None:
            lines.append("- Analysis: no cap of its own; it counts against "
                         "the daily total.")
        elif b["thesis_spent"] is None:
            lines.append(
                f"- Analysis: cap <code>${b['thesis_cap']:,.2f}</code>; its "
                "share of the spend could not be split from chat's, so what "
                "is left is unknown.")
        else:
            lines.append(
                f"- Analysis: <code>{floor}${b['thesis_spent']:,.4f}</code> of "
                f"<code>${b['thesis_cap']:,.2f}</code> \u00b7 "
                f"<code>{ceil}${b['thesis_left']:,.4f}</code> left")
        if b["thesis_exhausted"]:
            lines.append(f"  {_BAD} Trade analysis is on the rule engine for "
                         "the rest of the day.")

        lines.extend([
            "\n\U0001f4b3 <b>Operating total</b>",
            f"- LLM: <code>{floor}${cost.llm_cost_usd:,.4f}</code>",
            f"- Infra: <code>${cost.infra_cost_usd:,.4f}</code>",
            f"- Total: <code>{floor}${cost.operating_cost_usd:,.4f}</code>",
        ])

        # The "Why this trade" card books its model calls in a ledger of its
        # own, in USDT, so that it cannot spend the analysis budget. It is
        # shown here read-only and apart: none of it is in the figures above.
        from bot.skills.why_card import costs_lines
        lines.extend(costs_lines())

        # ── Cache hit-rate section ──
        try:
            cache_snap = engine.analyzer._llm_cache.snapshot()
            hit_pct = cache_snap["hit_rate"] * 100
            lines.extend([
                "\n\U0001f9e0 <b>LLM Cache</b>",
                f"- Hits: <code>{cache_snap['hits']}</code>",
                f"- Misses: <code>{cache_snap['misses']}</code>",
                f"- Hit Rate: <code>{hit_pct:.1f}%</code>",
                f"- Evictions: <code>{cache_snap['evictions']}</code>",
                f"- Expirations: <code>{cache_snap['expirations']}</code>",
                f"- Est. Saved: <code>${cache_snap['estimated_cost_saved_usd']:,.4f}</code>",
                f"- TTL: <code>{cache_snap['default_ttl']:.0f}s</code>",
            ])
        except Exception:
            lines.append("\n<i>LLM cache: not read.</i>")

        try:
            rate_stats = engine.analyzer._rate_limiter.stats
            lines.append(
                f"\n<i>\u26a1 Rate limiter: {rate_stats['total_calls']} calls, "
                f"{rate_stats['total_waits']} throttled</i>")
        except Exception:
            lines.append("\n<i>Rate limiter: not read.</i>")
        return "\n".join(lines)


# ══════════════════════════════════════════════════════════════
# STRATEGY
# ══════════════════════════════════════════════════════════════

class RunStrategySkill(BaseSkill):
    name = "run_strategy"
    description = "Execute a strategy preset"

    PRESETS: dict[str, dict[str, Any]] = {
        "dip sniper": {
            "label": "Dip Sniper", "icon": "\U0001f3af",
            "desc": ("All pairs \u2022 TREND_DOWN \u2022 short only \u2022 conf \u2265 70% "
                     "\u2022 RSI \u2265 35 in the backtest only"),
            # RSI at or above 35, not below it. The old ceiling kept only the
            # oversold shorts, and every one of those stopped out: selling
            # capitulation is the bounce. The short waits until RSI has lifted.
            "symbols": None, "rsi_threshold": None, "rsi_min": 35,
            "regime": "TREND_DOWN", "confidence_threshold": 0.70,
            "direction": "short_only",
            "volume_spike_min": None, "sl_atr_mult": None, "tp_atr_mult": None,
        },
        "momentum hunter": {
            "label": "Momentum Hunter", "icon": "\U0001f680",
            "desc": "All pairs \u2022 vol spike \u2265 3x \u2022 long only",
            # No TREND_UP filter. That label arrives after the move is already
            # a trend, so the spike it kept was the late one — and one of the
            # three fills was a short against the spike. Long the spike itself.
            "symbols": None, "rsi_threshold": None, "rsi_min": None,
            "regime": None, "confidence_threshold": None,
            "direction": "long_only", "volume_spike_min": 3.0,
            "sl_atr_mult": None, "tp_atr_mult": None,
        },
        # Renamed from "safe scalper" on 9 December 2026: the public site
        # never calls anything safe. A selection stored under the old key is
        # read under this one (`user_strategy_store.RENAMED_KEYS`).
        "scalper": {
            "label": "Scalper", "icon": "\u26a1",
            "desc": ("Top 3 vol \u2022 tight SL 1.5 ATR \u2022 conf \u2265 75% "
                     "\u2022 RSI \u2265 35 in the backtest only"),
            "symbols": "top3_volume", "rsi_threshold": None, "rsi_min": 35,
            "regime": None, "confidence_threshold": 0.75,
            "direction": None, "volume_spike_min": None,
            "sl_atr_mult": 1.5, "tp_atr_mult": 2.0,
        },
        "full scan": {
            "label": "Full Scan", "icon": "\U0001f50d",
            "desc": "All defaults \u2022 standard pipeline",
            "symbols": None, "rsi_threshold": None, "rsi_min": None,
            "regime": None, "confidence_threshold": None,
            "direction": None, "volume_spike_min": None,
            "sl_atr_mult": None, "tp_atr_mult": None,
        },
        # Pixels of the source playbook: leverage 1× (the typed "10×" disagreed),
        # margin budget and starting capital $10,000 (the typed budget was $1,000).
        # Those dollar amounts stay on this dict. The public catalogue does not
        # render them. signal_confidence is the signal's stated 0.7, not a gate.
        "eth ma trend": {
            "label": "ETH Moving-Average Trend", "icon": "\U0001f4c8",
            "desc": ("ETHUSDT only \u2022 closed-bar 50/200 moving average \u2022 "
                     "reverse only when the relationship changes \u2022 gross at most 1\u00d7"),
            "symbols": ["ETHUSDT"],
            "rsi_threshold": None, "rsi_min": None,
            "regime": None, "confidence_threshold": None,
            "direction": None, "volume_spike_min": None,
            "sl_atr_mult": None, "tp_atr_mult": None,
            "fast_period": 50, "slow_period": 200,
            "target_weight": 1, "max_gross_leverage": 1,
            "leverage": 1, "utilization": 1,
            "margin_budget_usd": 10_000, "starting_capital_usd": 10_000,
            "schedule_hours": 4, "ma_timeframe": "4h",
            "ma_source_timeframe": "1h",
            "signal_confidence": 0.7,
        },
        # Daily is the bar size: closed 1d groups resampled from 1h, 24 source
        # bars to a day, trailing unfinished day dropped. Momentum 0.5 is the
        # close-to-close ratio (a 50% rise), not 0.5%. The percent exits are
        # recorded and not applied. Leverage and utilization do not size a fill.
        "daily vol rotation": {
            "label": "Daily Volatility Rotation", "icon": "\U0001f501",
            "desc": ("BTC ETH SOL XRP ADA AVAX \u2022 closed daily bars from 1h \u2022 "
                     "long only above the 50-bar average when the 20-bar momentum "
                     "ratio is at least 0.5 \u2022 8% trail, 5% target and 4% stop "
                     "recorded and not applied"),
            "symbols": ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "ADAUSDT", "AVAXUSDT"],
            "rsi_threshold": None, "rsi_min": None,
            "regime": None, "confidence_threshold": None,
            "direction": "long_only", "volume_spike_min": None,
            "sl_atr_mult": None, "tp_atr_mult": None,
            "momentum_period": 20, "atr_period": 20, "trend_period": 50,
            "momentum_threshold": 0.5,
            "trailing_stop_pct": 0.08, "take_profit_pct": 0.05,
            "hard_stop_loss_pct": 0.04,
            "leverage": 5, "utilization": 0.95,
            "bar_timeframe": "1d", "bar_source_timeframe": "1h",
        },
        # Direction reuses the one closed-bar reading (fast above slow is long,
        # fast below slow is short, unreadable or equal is neither side, and a
        # held side reverses only when that relationship changes). No schedule
        # was given, so this preset names no bar size. The trail, the six
        # scale-outs, the risk ratio, isolated margin and the position counts
        # are recorded here; the book does not apply them.
        "alt sweep": {
            "label": "ALT Sweep", "icon": "\U0001f30d",
            "desc": (
                "15 alts \u2022 closed-bar 36/144 moving average \u2022 "
                "long when fast is above slow, short when below, "
                "neither when unreadable or equal \u2022 "
                "a held side reverses only when the relationship changes \u2022 "
                "leverage 5\u00d7, isolated margin, risk ratio 0.015, "
                "at most 8 positions, minimum target 6, a 4% trail and a "
                "six-stage scale-out are recorded and not applied"
            ),
            "symbols": [
                "ADAUSDT", "VETUSDT", "ALGOUSDT", "HBARUSDT", "GRTUSDT",
                "CHZUSDT", "SANDUSDT", "MANAUSDT", "GALAUSDT", "PYTHUSDT",
                "CROUSDT", "ZILUSDT", "WIFUSDT", "IOTAUSDT", "XLMUSDT",
            ],
            "rsi_threshold": None, "rsi_min": None,
            "regime": None, "confidence_threshold": None,
            "direction": None, "volume_spike_min": None,
            "sl_atr_mult": None, "tp_atr_mult": None,
            "fast_period": 36, "slow_period": 144,
            "trailing_stop_pct": 0.04,
            "take_profit_ladder": [
                {"trigger_pct": 0.05, "close_fraction": 0.20},
                {"trigger_pct": 0.10, "close_fraction": 0.20},
                {"trigger_pct": 0.15, "close_fraction": 0.15},
                {"trigger_pct": 0.22, "close_fraction": 0.15},
                {"trigger_pct": 0.30, "close_fraction": 0.10},
                {"trigger_pct": 0.40, "close_fraction": 0.20},
            ],
            "risk_per_trade": 0.015,
            "leverage": 5,
            "margin_mode": "isolated",
            "max_portfolio_positions": 8,
            "minimum_target_positions": 6,
        },
        # The GetAgent "1h Multi-Symbol Momentum Trend Perpetuals" playbook as
        # its page states it (`bot/core/momentum_trend.py`). The live bot does
        # not run it and no frozen backtest evaluates it; /multitrend scans it
        # on the last closed bars. Its page hid the fast period: 9 is a
        # reading, fixed before any result of it was measured. Its page set
        # 20x; the preset records 10x, the owner's ceiling for every preset
        # (7 Dec 2026), and neither is applied.
        "multi trend": {
            "label": "Multi-Symbol Momentum Trend", "icon": "\U0001f4c8",
            "desc": ("5 perpetuals \u2022 closed 1h bars \u2022 the 9/21 average and "
                     "3-bar momentum agree on a side \u2022 stop 1.2%, target 2.4%, an "
                     "opposite signal closes \u2022 leverage 10\u00d7 recorded and not "
                     "applied (its source page set 20\u00d7) \u2022 the live bot does "
                     "not run it"),
            "symbols": ["PONSUSDT", "BTCUSDT", "BTWUSDT", "SOLUSDT", "ETHUSDT"],
            "rsi_threshold": None, "rsi_min": None,
            "regime": None, "confidence_threshold": None,
            "direction": None, "volume_spike_min": None,
            "sl_atr_mult": None, "tp_atr_mult": None,
            "momentum_trend": {"fast_period": 9, "slow_period": 21, "momentum_period": 3,
                               "stop_loss_pct": 1.2, "take_profit_pct": 2.4},
            "leverage": 10,
        },
        # The daily trend sleeve: the one rule in this project's pre-registered
        # studies that passed its bar (the engineering log, "THE DAILY TREND
        # RULE PASSED ON KRAKEN'S HISTORY": 2014-2021 development Sharpe 2.12,
        # 2021-2026 holdout 0.63, long only). Its sixteen markets are the ones
        # with daily history before June 2021 on the venue it was measured on;
        # the live bot does not run it and no frozen backtest evaluates it.
        # /dailytrend reads it on the last closed daily bars. The sizing is the
        # rule's own and is recorded, not applied.
        "daily trend": {
            "label": "Daily Trend Sleeve", "icon": "\U0001f4cf",
            "desc": ("16 USDT perpetuals \u2022 closed daily bars \u2022 long a market "
                     "whose 20/60/120-day returns lean up, sized by its 30-day vol "
                     "toward 20% a year across the book \u2022 no shorts, no stop, sold when "
                     "the trend score falls to zero \u2022 the live bot does not run it"),
            "symbols": [
                "ADAUSDT", "ALGOUSDT", "ATOMUSDT", "BCHUSDT", "BTCUSDT", "DOGEUSDT",
                "DOTUSDT", "ETCUSDT", "ETHUSDT", "FILUSDT", "LINKUSDT", "LTCUSDT",
                "TRXUSDT", "UNIUSDT", "XLMUSDT", "XRPUSDT",
            ],
            "rsi_threshold": None, "rsi_min": None,
            "regime": None, "confidence_threshold": None,
            "direction": None, "volume_spike_min": None,
            "sl_atr_mult": None, "tp_atr_mult": None,
            "daily_trend": {"lookbacks": [20, 60, 120], "vol_window": 30,
                            "target_vol": 0.20, "band": 0.10, "cap": 1.0},
            "bar_timeframe": "1d", "bar_source_timeframe": "1h",
        },
        # The RUNECLAW Limit Entry Scanner playbook, ported onto closed 1h
        # bars: its rules are `bot/core/limit_scanner.py`, one reading for the
        # frozen backtest and the confirm gate. BTC is the regime leader and
        # is never traded. Every number here is the scanner's own, its exits
        # included; its playbook's leverage and budget are not on this preset
        # until the engine applies them to it.
        "limit scanner": {
            "label": "Limit Entry Scanner", "icon": "\U0001fa9d",
            "desc": ("27 crypto perpetuals behind BTC and 5 metals behind gold \u2022 "
                     "each leader is a gate, never traded \u2022 scored out of 100, 70 to "
                     "act \u2022 one pullback limit a pass per class, long or short, "
                     "only with its market's own 4h trend"),
            "symbols": [
                "BTCUSDT", "ETHUSDT", "SOLUSDT", "LABUSDT", "ZECUSDT", "XRPUSDT",
                "DOGEUSDT", "TAOUSDT", "HYPEUSDT", "BNBUSDT", "SUIUSDT", "ADAUSDT",
                "LINKUSDT", "ENAUSDT", "ONDOUSDT", "BCHUSDT", "AVAXUSDT", "NEARUSDT",
                "AAVEUSDT", "WLDUSDT", "XPLUSDT", "XLMUSDT", "TRUMPUSDT", "MUSDT",
                "INJUSDT", "SEIUSDT", "PEPEUSDT", "SHIBUSDT",
                "XAUUSDT", "XAGUSDT", "XPTUSDT", "XPDUSDT", "PAXGUSDT", "XAUTUSDT",
            ],
            "rsi_threshold": None, "rsi_min": None,
            "regime": None, "confidence_threshold": None,
            "direction": None, "volume_spike_min": None,
            "sl_atr_mult": None, "tp_atr_mult": None,
            "scanner": "limit_entry",
            # Each class behind its own leader, with its own volume floor. The
            # metals floor is 0.25M USDT a day: XPT and XPD trade a median of
            # 0.9M and 0.5M on Bitget (measured 10 October), thin markets.
            "classes": [
                {"name": "crypto", "leader": "BTCUSDT", "min_quote_volume": 10_000_000,
                 "members": [
                     "ETHUSDT", "SOLUSDT", "LABUSDT", "ZECUSDT", "XRPUSDT", "DOGEUSDT",
                     "TAOUSDT", "HYPEUSDT", "BNBUSDT", "SUIUSDT", "ADAUSDT", "LINKUSDT",
                     "ENAUSDT", "ONDOUSDT", "BCHUSDT", "AVAXUSDT", "NEARUSDT", "AAVEUSDT",
                     "WLDUSDT", "XPLUSDT", "XLMUSDT", "TRUMPUSDT", "MUSDT", "INJUSDT",
                     "SEIUSDT", "PEPEUSDT", "SHIBUSDT"]},
                {"name": "metals", "leader": "XAUUSDT", "min_quote_volume": 250_000,
                 "members": ["XAGUSDT", "XPTUSDT", "XPDUSDT", "PAXGUSDT", "XAUTUSDT"]},
            ],
            "min_score": 70,
            "max_vwap_ext_pct": 5.0,
            "atr_limit_mult": 0.5,
            "limit_chase_pct": 3.0,
            "funding_skip_bps": 30,
            "tp1_pct": 5.0,
            "stop_floor_pct": {"BTC": 1.5, "ETH": 1.5, "SOL": 1.2, "BNB": 1.2},
            "alt_stop_floor_pct": 2.5,
            "allow_short": True,
            # Its own exits: a 35% scale-out at +3.5%, half the rest at TP1,
            # the rest at TP2, step locks, a 2-ATR trail after the scale-out,
            # and two time stops (`limit_scanner.step_exit`).
            "scale_out_trigger_pct": 3.5,
            "scale_out_fraction": 0.35,
            "tp1_fraction": 0.5,
            "tp2_pct": 20.0,
            "trail_atr_mult": 2.0,
            "step_locks": [[2.0, 1.5], [4.0, 3.0], [6.0, 4.5]],
            "pullback_time_stop_hours": 4,
            "time_stop_hours": 12,
            # Its portfolio layer (`limit_scanner.portfolio_cap`): at most 5
            # markets and 2 of one class's alts, open or resting. Its own
            # per-trade loss cap (15% of its budget) and daily circuit (30%
            # pause, 40% stop) are looser than the house risk gate's and are
            # not on this preset: the gate sizes and refuses every entry.
            "max_concurrent": 5,
            "max_correlated_alts": 2,
            # Enter only on the side of the market's own 4h trend, as the
            # v2.1 recipe reads it; a market against it, or whose trend is
            # unread or names no side, is passed over for the class's next
            # best (`limit_scanner.admit_plan`). Accepted out of sample on
            # 7 Dec 2026 under a sealed rule
            # (`docs/research/prereg/preset_revision_2026-12`). Only a
            # literal True turns it on (`limit_scanner.trend_filter_on`).
            "trend_4h": True,
            # Where its card is measured: its own frozen universe, every bar.
            "scorecard_window": {"dataset": "limit_scanner_1h", "last_bars": 6000},
        },
    }
    ALIASES: dict[str, str] = {
        "dip": "dip sniper", "momentum": "momentum hunter",
        "scalp": "scalper", "scan all": "full scan",
        "ethma": "eth ma trend",
        "volrotation": "daily vol rotation",
        "altsweep": "alt sweep",
        "limitscan": "limit scanner",
        "multitrend": "multi trend",
        "dailytrend": "daily trend",
    }

    @classmethod
    def _resolve(cls, raw: str) -> str | None:
        # The same spelling the web gate accepts: key, alias, or slug.
        from bot.core.strategy_gate import resolve_key
        return resolve_key(raw, cls.PRESETS, cls.ALIASES)

    @classmethod
    def _list(cls) -> str:
        lines = [f"\U0001f3af <b>STRATEGY PRESETS</b>\n{SEP}"]
        lines.append("")
        for key, cfg in cls.PRESETS.items():
            aliases = [a for a, t in cls.ALIASES.items() if t == key]
            # The door that reaches this preset, on every surface: "run" and
            # the alias, as the footer says. It printed "/altsweep", and
            # "/ethma" and "/volrotation" too, slash commands nothing
            # registers, so the tap was "unknown command".
            a = f"  <i>run {aliases[0]}</i>" if aliases else ""
            # A rule the live bot does not run has a scan door: its alias as
            # a command, reading the last closed bars (`strategy_scan`).
            from bot.core.strategy_scan import scan_command
            door = scan_command(key)
            if door:
                a += f" \u2022 /{door} scans it now"
            lines.append(f"  {cfg['icon']} <b>{cfg['label']}</b>{a}")
            lines.append(f"     <i>{cfg['desc']}</i>")
        lines.append("\n<i>\u25b8 Say \"run\" + name \u2022 full risk gate on every entry</i>")
        lines.append("<i>\u25b8 Or: say \"run BTC\", \"run SOL\", etc.</i>")
        return "\n".join(lines)

    @classmethod
    async def _run_symbol_scan(cls, engine: "RuneClawEngine", raw_symbol: str) -> str:
        """Targeted scan for a specific symbol (e.g. /run BTC -> BTC/USDT)."""
        sym = raw_symbol.strip().upper()
        # Normalize: add /USDT if not already a pair
        if "/" not in sym:
            sym = f"{sym}/USDT"

        audit(system_log, f"Targeted scan: {sym}", action="run_strategy",
              data={"symbol": sym, "type": "targeted"})

        signals, _sweep_errs = (await market_sweep(engine)).value
        if not signals:
            return f"\U0001f50e <b>Targeted: {_esc(sym)}</b>\n\n<i>No market data available</i>"

        # Filter to matching symbol
        matched = [s for s in signals if s.symbol == sym]
        if not matched:
            # Try partial match (e.g. "BTC" matches "BTC/USDT")
            base = sym.split("/")[0]
            matched = [s for s in signals if s.symbol.startswith(base + "/")]

        if not matched:
            return (
                f"\U0001f50e <b>Targeted: {_esc(sym)}</b>\n\n"
                f"<i>No signals found for {_esc(sym)}.</i>\n"
                f"<i>Say \"scan\" for all pairs or \"analyze {_esc(sym)}\" for deep analysis.</i>"
            )

        results = []
        ideas = 0
        for sig in matched[:3]:
            idea = await engine._analyze_signal(sig)
            if not idea:
                continue
            engine._pending_ideas[idea.id] = idea
            ideas += 1
            d_icon = _OK if idea.direction.value == "LONG" else _BAD
            results.append(
                f"  {d_icon} <b>{_esc(idea.asset)}</b>  "
                f"<code>{displayed_confidence(idea).text()}</code>  "
                f"R:R {idea_rr_words(idea, places=2, wrap=_code)}"
            )

        lines = [
            f"\U0001f50e <b>Targeted: {_esc(sym)}</b>",
            f"  Matched <code>{len(matched)}</code> signal(s) \u2022 Ideas <code>{ideas}</code>\n",
        ]
        lines.extend(results or ["  <i>No actionable ideas passed analysis</i>"])
        if ideas > 0:
            lines.append("\n<i>Say \"trade\" to review and confirm</i>")
        return "\n".join(lines)

    async def execute(self, engine: RuneClawEngine, **kwargs: Any) -> str:
        strat = kwargs.get("strategy", "")
        if not strat:
            return self._list()
        key = self._resolve(strat)
        if not key:
            # Fallback: treat input as a symbol for targeted scan
            return await self._run_symbol_scan(engine, strat)

        cfg = self.PRESETS[key]
        audit(system_log, f"Strategy: {cfg['label']}", action="run_strategy", data=cfg)
        # Reset the stash up-front so an early "no signals" return can't surface a
        # stale setups card from a previous run.
        try:
            engine._last_strategy_setups = []
        except Exception:
            pass

        # The moving-average preset is a reading, not a scan of the house
        # ideas. This command does not open, resize, or close a position.
        from bot.core.strategy_catalog import live_runs
        if not live_runs(cfg):
            from bot.core.strategy_catalog import _how_it_trades
            return (
                f"{cfg['icon']} <b>{cfg['label']}</b>\n"
                f"{_how_it_trades(cfg)}\n"
                "<i>No order is placed and no position is closed.</i>"
            )

        signals, _sweep_errs = (await market_sweep(engine)).value
        if not signals:
            return f"{cfg['icon']} <b>{cfg['label']}</b>\n\n<i>No signals</i>"

        if cfg["symbols"] == "top3_volume":
            signals.sort(key=lambda s: s.volume_usd_24h, reverse=True)
            signals = signals[:3]
        elif cfg["symbols"] is not None:
            signals = [s for s in signals if s.symbol in set(cfg["symbols"])]

        unmeasured = 0
        if cfg["volume_spike_min"] is not None:
            # A signal with no measured ratio does not clear the gate, and
            # the answer says how many were refused for that rather than
            # for a low ratio: the scanner measures the ratio against three
            # prior scans of the symbol, so right after a restart every
            # signal reads unmeasured and "no signals matched" alone would
            # read as a quiet market.
            unmeasured = sum(
                1 for s in signals
                if getattr(s, "volume_spike_ratio", None) is None)
            signals = [s for s in signals
                       if signal_clears_volume_min(s, cfg["volume_spike_min"])]

        if not signals:
            note = ""
            if unmeasured:
                note = (f"\n<i>{unmeasured} signal(s) carried no volume ratio yet: "
                        f"the scanner measures it against three prior scans of "
                        f"the symbol, so a fresh start reads unmeasured, not quiet.</i>")
            return f"{cfg['icon']} <b>{cfg['label']}</b>\n\n<i>No signals matched filters</i>{note}"

        results = []
        setups: list = []
        ideas = 0
        for sig in signals[:5]:
            idea = await engine._analyze_signal(sig)
            if not idea:
                continue
            ct = cfg.get("confidence_threshold")
            # The MEASURED reading: a preset's threshold is on the raw scale
            # like every confidence threshold here, and a stamped confidence
            # must not clear a caller's own floor. Unmeasured does not pass.
            if ct:
                _pc = displayed_confidence(idea)
                if not _pc.clears(ct):
                    continue
            # Same side and regime the frozen scorecard gates on, through the
            # side reading the confirm gate and the backtest share. RSI still
            # needs the candle window, which this scan does not hold; the
            # backtest gate is where rsi_min binds, and the desc says so.
            _need = side_rule(cfg.get("direction"))
            if _need is not None and idea_side(idea.direction) != _need:
                continue
            _regime_want = str(cfg.get("regime") or "").strip().upper()
            if _regime_want:
                _regimes = getattr(getattr(engine, "analyzer", None),
                                   "_current_regimes", None) or {}
                _reg = _regimes.get(getattr(sig, "symbol", None))
                _reg_val = (getattr(_reg, "value", "") or "").upper()
                if _reg_val != _regime_want:
                    continue
            engine._pending_ideas[idea.id] = idea
            ideas += 1
            d_icon = _OK if idea.direction.value == "LONG" else _BAD
            results.append(
                f"  {d_icon} <b>{_esc(idea.asset)}</b>  "
                f"<code>{displayed_confidence(idea).text()}</code>  "
                f"R:R {idea_rr_words(idea, places=2, wrap=_code)}"
            )
            setups.append({
                "sym": idea.asset, "dir": idea.direction.value,
                "price": idea.entry_price, "entry": idea.entry_price,
                "sl": idea.stop_loss, "tp": idea.take_profit,
                "rr": idea.risk_reward_ratio, "score": idea.confidence,
                "order_type": getattr(idea, "order_type", None),
                # The ratio as the scanner measured it, or None: the card's
                # renderer omits the stat it cannot read rather than print
                # a 0x minted here.
                "rsi": 0, "vol_ratio": getattr(sig, "volume_spike_ratio", None),
            })
        # Stash structured setups so the handler can render the setups card
        # (non-breaking: this method still returns its text).
        try:
            engine._last_strategy_setups = setups
        except Exception:
            pass

        lines = [
            f"{cfg['icon']} <b>{cfg['label']}</b>",
            f"  Scanned <code>{len(signals)}</code> \u2022 Ideas <code>{ideas}</code>\n",
        ]
        lines.extend(results or ["  <i>No actionable ideas passed filters</i>"])
        if ideas > 0:
            lines.append("\n<i>Say \"trade\" to review and confirm</i>")
        return "\n".join(lines)


# ══════════════════════════════════════════════════════════════
# LEARNING
# ══════════════════════════════════════════════════════════════

class LearningDashboardSkill(BaseSkill):
    name = "learning"
    description = "AI learning dashboard (/learn)"

    async def execute(self, engine: RuneClawEngine, **kwargs: Any) -> str:
        # The text is built in bot/learning/panel.py so a test can render it
        # without a Telegram update. It copies closed trades into the scoring
        # record first; that copy does not write decision memory.
        from bot.learning.panel import collect_facts, render_learning_panel
        return render_learning_panel(collect_facts(engine))


# ══════════════════════════════════════════════════════════════
# FEEDBACK / PATTERNS / PROPOSALS / OPTIMIZER
# ══════════════════════════════════════════════════════════════

class FeedbackSkill(BaseSkill):
    name = "feedback"
    description = "Submit feedback"
    async def execute(self, engine: RuneClawEngine, **kwargs: Any) -> str:
        did = kwargs.get("decision_id", "")
        ft = kwargs.get("feedback_type", "")
        text = kwargs.get("text", "")
        if not did or not ft:
            return (
                "\U0001f4ac <b>FEEDBACK</b>\n\n"
                "Say <code>feedback &lt;id&gt; &lt;type&gt; [text]</code>\n\n"
                "Types: <code>correct</code>, <code>incorrect</code>, "
                "<code>too_risky</code>, <code>too_conservative</code>, "
                "<code>good_rejection</code>, <code>good_explanation</code>"
            )
        fb = engine.learning.submit_feedback(decision_audit_id=did, feedback_type=ft, feedback_text=text)
        return (f"{_OK} Feedback recorded: <code>{fb.audit_id}</code>\n"
                f"Type: <code>{_esc(ft)}</code>")


def _caller_is_operator(engine: Any, user_id: str) -> bool:
    """Whether this caller is the person who owns the deployment.

    `engine._is_operator_user` is the reading (store role, TELEGRAM_CHAT_ID,
    ADMIN_TELEGRAM_IDS). No caller is nobody, never the operator, and a check
    that raises is not a yes.
    """
    if not user_id:
        return False
    check = getattr(engine, "_is_operator_user", None)
    if not callable(check):
        return False
    try:
        return bool(check(user_id))
    except Exception:  # noqa: BLE001 -- an unread identity is not the operator
        return False


#: How a group's dimension reads on the card.
_GROUP_LABEL = {"regime": "Regime", "macro_state": "Macro state",
                "volatility": "Volatility"}


class PatternsSkill(BaseSkill):
    """The learning store's closes, grouped by the condition each recorded.

    It named groups after patterns nobody checked for (a losing range group
    was a "BREAKOUT_FAILURE"), printed a win rate restated as a confidence,
    and an average in dollars, to anyone who held the `patterns` permission:
    viewers, self-admitted paper users and web chat. The groups and their
    counts are `bot/learning/patterns.py`; this prints them with the interval
    each rate carries and the window they were read from.

    OPERATOR ONLY. The store is the engine's: every account's closes land in
    it with no owner (`_on_live_position_closed` records per-user live closes
    there too), so no caller's own book can be read out of it. The
    `patterns` permission is held by no role but admin, and the card asks
    again here, because a permission is necessary, not sufficient.
    """
    name = "patterns"
    description = "The learning store's closes grouped by condition (operator)"
    async def execute(self, engine: RuneClawEngine, **kwargs: Any) -> str:
        from bot.learning.patterns import MIN_GROUP_CLOSES
        head = f"\U0001f50d <b>OUTCOMES BY CONDITION</b>\n{SEP}"
        if not _caller_is_operator(engine, str(kwargs.get("user_id") or "")):
            return (f"{head}\n\nThis card reads the engine's learning store, "
                    "where every account's closes are recorded without an "
                    "owner, so it is shown to the operator only.")
        try:
            reading = engine.learning.outcome_groups()
        except Exception as exc:
            return (f"{head}\n\n{_BAD} The learning store's decision log could "
                    f"not be read ({type(exc).__name__}), so nothing is known "
                    "about these groups.")
        unscored = (f", {reading.unscored} more with a result that could not be "
                    "scored" if reading.unscored else "")
        read_line = (f"<i>Read: the newest {reading.window:,} rows of the "
                     f"decision log ({reading.rows_read:,} returned); "
                     f"{reading.closes} of them are closes with a result"
                     f"{unscored}. A group is listed from {MIN_GROUP_CLOSES} "
                     "scored closes.</i>")
        if not reading.groups:
            return (f"{head}\n\n{_NEU} No condition has {MIN_GROUP_CLOSES} "
                    f"scored closes in what was read.\n\n{read_line}")
        lines = [head, ""]
        shown = reading.groups[:8]
        for g in shown:
            iv = g.win_rate_interval
            rate = g.historical_win_rate
            rate_s = (f"won {rate:.0%} (95%: {iv[0]:.0%}\u2013{iv[1]:.0%})"
                      if rate is not None and iv is not None else "no rate")
            flat_s = f" {g.flat}F" if g.flat else ""
            lines.append(
                f"  <b>{_GROUP_LABEL.get(g.pattern_type, _esc(g.pattern_type))} "
                f"{_esc(g.market_regime)}</b> \u00b7 {g.sample_size} closes\n"
                f"    {g.wins}W {g.losses}L{flat_s} \u00b7 {rate_s}")
        if len(reading.groups) > len(shown):
            lines.append(f"  <i>+{len(reading.groups) - len(shown)} more "
                         "group(s) not shown</i>")
        lines.append("")
        lines.append(read_line)
        lines.append(
            "<i>A win is a close with positive P&amp;L; a flat close is not a "
            "win. A group is what happened under that condition, not a signal. "
            "No return per trade is shown: these rows hold P&amp;L in dollars "
            "with no stop or size, from every account.</i>")
        return "\n".join(lines)


class ProposalsSkill(BaseSkill):
    name = "proposals"
    description = "Improvement proposals"
    async def execute(self, engine: RuneClawEngine, **kwargs: Any) -> str:
        proposals = engine.learning.store.get_proposals()
        if not proposals:
            return f"{_NEU} <b>PROPOSALS</b>\n\n<i>\u25c7 No proposals yet.</i>"
        lines = [f"\U0001f4cb <b>PROPOSALS  ({len(proposals)})</b>\n{SEP}"]
        lines.append("")
        for p in proposals[-6:]:
            icons = {"approved": _OK, "pending": _WARN, "rejected": _BAD, "blocked": "\u26ab"}
            s = icons.get(p.status, _NEU)
            lines.append(
                f"  {s} <b>[{_esc(p.classification)}]</b> {p.status}\n"
                f"     {_esc(p.problem[:70])}\n"
                f"     \u2192 {_esc(p.proposed_change[:70])}"
            )
        return "\n".join(lines)


class OptimizationSkill(BaseSkill):
    name = "optimize"
    description = "Token optimizer stats"
    async def execute(self, engine: RuneClawEngine, **kwargs: Any) -> str:
        opt = engine.analyzer.optimization_stats
        cost = engine.cost.snapshot()
        cache = opt.get("cache", {})
        tiers = opt.get("tier_distribution", {})
        adaptive = opt.get("adaptive_frequency", {})
        savings = opt.get("savings", {})
        total = tiers.get("total", 0)

        lines = [
            f"\u26a1 <b>TOKEN OPTIMIZER</b>\n{SEP}",
            "",
            "\U0001f4be <b>Cache</b>",
            f"- Size: <code>{cache.get('size', 0)}/{cache.get('max_size', 0)}</code>",
            f"- Hit Rate: <code>{cache.get('hit_rate', 0):.0%}</code>",
            f"- Evictions: <code>{cache.get('evictions', 0)}</code>",
            "\n\U0001f4ca <b>Tier Distribution</b>",
            f"- T1 Rules: <code>{tiers.get('tier1_rules', 0)}</code> (free)",
            f"- T2 Mini: <code>{tiers.get('tier2_mini', 0)}</code> (cheap)",
            f"- T3 Full: <code>{tiers.get('tier3_full', 0)}</code> (best)",
        ]
        if total > 0:
            lines.append(f"- Free %: <code>{tiers.get('tier1_rules', 0) / total * 100:.0f}%</code>")

        saved = savings.get("total_estimated_cost_saved_usd", 0)
        lines.extend([
            "\n\U0001f4b0 <b>Savings</b>",
            f"- Tokens: <code>~{savings.get('total_estimated_tokens_saved', 0):,}</code>",
            f"- Cost: <code>~${saved:,.4f}</code>",
        ])
        if cost.llm_cost_usd > 0:
            would_have = cost.llm_cost_usd + saved
            pct = (saved / would_have * 100) if would_have > 0 else 0
            lines.append(f"- Reduction: <code>{pct:.0f}%</code>")
        return "\n".join(lines)


# ── Setup Quality helpers ──


def _setup_quality_score(confidence: Optional[float], rr: float, rsi: float,
                          vol_confirmed: bool, structure_clear: bool,
                          ) -> tuple[int, str, int]:
    """Rate setup quality, and say what the rating was made from.

    ``confidence`` is the MEASURED figure or ``None`` -- `displayed_confidence`
    answers None for a hand-typed ticket's stamp and for a field nobody could
    read, and this function's four confidence rungs are on the RAW scale like
    every confidence threshold here. It used to take `idea.confidence`, which
    once a calibration curve is applied is an estimated win rate on a different
    scale, so a measured 0.95 blend left at 0.31 on the field scored **zero** of
    the four points its own reading had earned.

    Returns ``(score, label, max_score)``. With no confidence to read, the four
    confidence rungs are NOT awarded and ``max_score`` is what the measurable
    rungs could reach -- 6 rather than 10 -- because six points out of a
    reachable six printed as ``6/10`` is a partial total presented as a whole
    one, which is the shape this repo tabulates. The LABEL then states the basis
    rather than grading on it: the rungs below are cut for a 0-10 scale, and
    reading them off a 0-6 one would call the maximum measurable score
    "Tradable with confirmation".
    """
    score = 0
    conf_read = confidence is not None
    #: What the measurable rungs can reach: structure 2 + momentum 2 + R:R 2,
    #: plus the four confidence rungs when there is a confidence to read.
    max_score = 10 if conf_read else 6
    # Structure clarity (0-2)
    if structure_clear:
        score += 2
    # Momentum confirmation (0-2)
    if vol_confirmed:
        score += 1
    if 30 < rsi < 70:
        score += 0  # neutral RSI = no bonus
    elif rsi <= 30 or rsi >= 70:
        score += 1  # extreme RSI = momentum signal
    # Entry location via confidence (0-2)
    if confidence is not None and confidence >= 0.8:
        score += 2
    elif confidence is not None and confidence >= 0.6:
        score += 1
    # Risk-to-reward (0-2)
    if rr >= 3.0:
        score += 2
    elif rr >= 2.0:
        score += 1
    # Invalidation quality = confidence proxy (0-1)
    if confidence is not None and confidence >= 0.7:
        score += 1
    # Timeframe alignment bonus (0-1)
    if structure_clear and confidence is not None and confidence >= 0.6:
        score += 1

    score = min(max_score, score)

    if not conf_read:
        return score, f"graded on {max_score} of 10 — no confidence read", max_score

    if score <= 3:
        label = "No-Trade"
    elif score <= 5:
        label = "Weak Setup"
    elif score <= 7:
        label = "Tradable with confirmation"
    elif score <= 9:
        label = "High-Quality Setup"
    else:
        label = "Rare Premium Setup"

    return score, label, max_score


def _status_label(confidence: Optional[float], rr: float, rsi: float,
                 in_midrange: bool) -> tuple[str, str]:
    """Return (icon, label) for the setup status.

    ``confidence`` is the MEASURED figure or ``None``, and its three rungs are on
    the RAW scale. An unread or stamped confidence reaches NONE of them and must
    not fall through to "Stand Down", which is this card's verdict for a setup
    whose confidence was measured and found low -- a confident negative
    assembled from a figure nobody read. The in-midrange and RSI rungs are facts
    about the market and still apply.
    """
    if in_midrange and 40 < rsi < 60:
        return "⛔", "No-Trade Zone"
    if confidence is None:
        if rsi > 80 or rsi < 20:
            return "⚠️", "Elevated Risk"
        return "⚪", "Confidence Unread"
    if confidence >= 0.75 and rr >= 2.0:
        return "🎯", "Execution Ready"
    if confidence >= 0.7 and rr >= 1.5:
        return "✅", "Valid Setup"
    if confidence >= 0.5:
        return "🟡", "Confirmation Pending"
    if rsi > 80 or rsi < 20:
        return "⚠️", "Elevated Risk"
    return "🔒", "Stand Down"


def conviction_row(read: ConfidenceReading, rr: float) -> tuple[str, str]:
    """The conviction BAR and the risk BAND, from one reading.

    A seam because the card is 400 lines inside an async skill behind a scanner,
    an analyzer and a venue, and both halves are claims a reader acts on: the bar
    is a length and the band is a COLOUR. Drawn off `idea.confidence` the bar was
    a picture of the calibrated figure beside a band computed from it, and a
    stamped 1.0 filled the bar to ten blocks under "LOWER RISK".

    An unmeasured reading fills no blocks and gets a word of its own, because a
    band is a verdict and "ELEVATED RISK" over a figure nobody read is the
    confident negative this file is about.
    """
    # `read.value is not None` narrows for mypy; the producer's invariant is
    # measured <=> value is not None, so it cannot decide anything here.
    fill = int(read.value * 10) if read.measured and read.value is not None else 0
    fill = max(0, min(10, fill))
    bar = _BLOCKS[7] * fill + _BLOCKS[0] * (10 - fill)
    if not read.measured:
        return bar, "\u26aa RISK UNKNOWN"
    if read.clears(0.7) and rr >= 2:
        return bar, "\U0001f7e2 LOWER RISK"
    if read.clears(0.5):
        return bar, "\U0001f7e1 MODERATE RISK"
    return bar, "\U0001f534 ELEVATED RISK"


# ══════════════════════════════════════════════════════════════
# WHYNOT — explain why a trade was rejected
# ══════════════════════════════════════════════════════════════

class ProScanSkill(BaseSkill):
    """Rich multi-section scan: account header, live tickers, regime narrative, verdict.

    Modes:
      - scalp:    5m candles, tight SL/TP, top-3 by volume
      - intraday: 15m candles, medium SL/TP, top-5 movers
      - swing:    4h candles, wide SL/TP, top-5 movers
    """
    name = "pro_scan"
    description = "Rich scan with regime analysis"

    MODE_CFG: dict[str, dict] = {
        "scalp": {
            "label": "SCALP SCAN",
            "icon": "\u26a1",
            "timeframe": "5m",
            "top_n": 3,
            "desc": "5m candles \u2022 tight SL \u2022 top 3 volume",
            "sort": "volume",
        },
        "intraday": {
            "label": "INTRADAY SCAN",
            "icon": "\U0001f4ca",
            "timeframe": "15m",
            "top_n": 5,
            "desc": "15m candles \u2022 top 5 movers",
            "sort": "change",
        },
        "swing": {
            "label": "SWING SCAN",
            "icon": "\U0001f30a",
            "timeframe": "4h",
            "top_n": 5,
            "desc": "4h candles \u2022 wide SL/TP \u2022 trend-based",
            "sort": "change",
        },
    }

    async def execute(self, engine: RuneClawEngine, **kwargs) -> str:
        mode = kwargs.get("mode", "intraday")
        cfg = self.MODE_CFG.get(mode, self.MODE_CFG["intraday"])

        # ── Account Status ──
        portfolio = _get_portfolio(engine, **kwargs)
        state = portfolio.snapshot()
        sim = mode_badge(mode_label())

        # LIVE FIX: use real exchange equity and live positions in LIVE mode
        if CONFIG.is_live():
            _uid = str(kwargs.get("user_id", "") or "")
            scan_equity = await engine.get_effective_equity_async(_uid)
            # The book THIS caller may view, through the same isolation guard
            # `check_risk`, `playbook`, `get_portfolio`, `/positions` and the
            # chat prompt all read. This was `engine.live_executor` — the
            # OPERATOR's open positions and realized P&L, in dollars, in the
            # header of every caller's scan card, one line under the CALLER's
            # own equity. Five siblings were cured of exactly this and the
            # scan header was missed; it is reachable from Telegram today and
            # the web retarget would have added a second door to it.
            executor = engine.viewer_executor(_uid)
            scan_pnl_partial = False
            if executor is None:
                # No book to describe is not a flat book. The scan itself does
                # not need an account, so the card still runs — it says the
                # header could not be read rather than printing zeros, which
                # would read as "you hold nothing, you have made nothing".
                scan_open = None
                scan_pnl = None
            else:
                scan_open = len(executor.open_positions)
                live_closed = executor.closed_positions
                # `or 0` books every unpriced close as a measured break-even
                # and prints the partial as a whole. The same file gets this
                # right 600 lines down, with pnl_stats().
                from bot.formatters.realized_totals import closed_record_partial as _partial_scan
                from bot.formatters.realized_totals import realized_totals as _rt_scan
                scan_pnl = _rt_scan(live_closed)["net"]
                # A total over part of the record is marked on the cell it
                # qualifies; the header has one line and no room for the
                # sentence.
                scan_pnl_partial = _partial_scan(executor)
        else:
            scan_equity = state.equity_usd
            scan_open = state.open_positions
            scan_pnl = state.daily_pnl
            scan_pnl_partial = False

        header = (
            f"\u2694\ufe0f <b>RUNECLAW {cfg['label']}</b>\n{SEP}\n"
            f"  {sim}  \u2502  Equity: <code>{_money(scan_equity)}</code>\n"
            # `None` is a book that could not be read, never a zero: an
            # unlinked caller printing `Open: 0/5 | PnL: $+0.00` is told two
            # measurements about an account nobody looked at.
            "  Open: <code>"
            + (f"{scan_open}/{CONFIG.risk.max_open_positions}"
               if scan_open is not None else "not linked")
            + "</code>"
            + "  \u2502  PnL: <code>"
            + (_money(scan_pnl, sign=True) if scan_pnl is not None
               else "not linked") + "</code>"
            + (" <i>(record partly unread)</i>" if scan_pnl_partial else "") + "\n"
            f"  Timeframe: <code>{cfg['timeframe'].upper()}</code>"
            f"  \u2502  Scan Mode: <code>Swing-by-swing</code>\n"
        )

        # ── Fetch live tickers ──
        signals, _sweep_errs = (await market_sweep(engine)).value
        if not signals:
            return (
                header +
                "\n\u2694\ufe0f <b>Executive Read</b>\n"
                "<i>The Claw sees no actionable movement. Market is compressed.\n"
                "No trigger, no trade. Stand down until structure resolves.</i>\n\n"
                "<b>Claw Verdict:</b> Observation mode.\n\n"
                "<i>\u26a0\ufe0f Not financial advice. Use your own risk management.</i>"
            )

        # Sort by mode preference
        if cfg["sort"] == "volume":
            signals.sort(key=lambda s: s.volume_usd_24h, reverse=True)
        else:
            # Unknown moves sort LAST rather than as the smallest move. With
            # a manufactured 0.0 they were indistinguishable from flat, and
            # `reverse=True` put both at the bottom by accident rather than on
            # purpose — which stops being true the moment the default changes.
            signals.sort(reverse=True, key=lambda s: (
                s.change_pct_24h is not None,
                abs(s.change_pct_24h) if s.change_pct_24h is not None else 0.0))

        # Stash structured signals so the handler can render the grid card
        # (non-breaking: this method still returns its rich text).
        try:
            engine._last_scan_signals = signals
        except Exception:
            pass

        top = signals[:cfg["top_n"]]

        # ── Categorized Live Tickers ──
        from bot.core.market_scanner import group_by_category, category_icon
        ticker_lines = ["\U0001f4e1 <b>Live Tickers</b>"]

        # Group signals by category (shared helper — identical ordering everywhere)
        by_cat = group_by_category(top, lambda s: s.asset_category)

        for cat in by_cat:
            cat_icon = category_icon(cat)
            cat_sigs = by_cat[cat]
            ticker_lines.append(f"\n{cat_icon} <b>{cat}</b>")
            ticker_lines.append("<pre>")
            ticker_lines.append(
                f" {'PAIR':<12s}  {'PRICE':>12s}  {'24h':>7s}  {'VOL':>8s}"
            )
            ticker_lines.append(f" {'─'*12}  {'─'*12}  {'─'*7}  {'─'*8}")
            for s in cat_sigs:
                arrow = _spark(s.change_pct_24h)
                vol_m = s.volume_usd_24h / 1_000_000 if s.volume_usd_24h else 0
                chg = f"{s.change_pct_24h:+.1f}%"
                spike = "\U0001f4a5" if s.volume_spike else " "
                # Clean symbol display: strip :USDT suffix for futures
                display_sym = s.symbol.replace(":USDT", "")
                ticker_lines.append(
                    f" {arrow} {_esc(display_sym):<11s}"
                    f"  {_price(s.price):<12s}"
                    f"  {chg:>6}"
                    f"  ${vol_m:,.0f}M {spike}"
                )
            ticker_lines.append("</pre>")
        ticker_lines.append("")

        # ── Structure Read per Asset ──
        structure_lines = []
        ideas_found: list = []
        # What the loop below MEASURED per asset, keyed by symbol: the card
        # grades each idea off its own asset's reading, and the website push
        # sends these (or None) rather than a stamped RSI 50 and a 24h dollar
        # volume in millions under the name `vol_ratio`.
        asset_read: dict = {}

        # Pre-fetch all OHLCV in parallel
        spot_exchange = await engine.scanner._get_exchange()
        # For futures symbols, use futures exchange
        futures_exchange = None
        has_futures = any(s.asset_category != "Crypto" for s in top)
        if has_futures:
            try:
                futures_exchange = await engine.scanner._get_futures_exchange()
            except Exception:
                pass

        async def _fetch_ohlcv(sym, category):
            # Hygiene at the WRAPPER rather than in each branch: both venues
            # answer the same question and the structure lines below are all
            # measurement, so one drop covers whichever branch ran.
            from bot.utils.candles import drop_forming_candle
            try:
                # ONE read and ONE drop. The venue choice was two branches each
                # with its own fetch, which is two candle-read sites in one
                # body -- and the hygiene ratchet counts per scope, so two
                # reads behind one drop reads as one of them unhygiened. It is
                # right to object: a branch added later would inherit nothing.
                _ex = (futures_exchange
                       if (category != "Crypto" and futures_exchange)
                       else spot_exchange)
                rows = await _ex.fetch_ohlcv(sym, cfg["timeframe"], limit=100)
                return sym, drop_forming_candle(rows, cfg["timeframe"])
            except Exception:
                return sym, None

        ohlcv_results = dict(await asyncio.gather(
            *[_fetch_ohlcv(s.symbol, s.asset_category) for s in top]
        ))

        for sig in top:
            ohlcv = ohlcv_results.get(sig.symbol)
            if ohlcv is None:
                structure_lines.append(
                    f"  {_BAD} <b>{_esc(sig.symbol)}</b> \u2014 data unavailable\n"
                )
                continue

            if len(ohlcv) < 20:
                structure_lines.append(
                    f"  {_WARN} <b>{_esc(sig.symbol)}</b> \u2014 insufficient bars\n"
                )
                continue

            # A null price, or a volume the venue did not state inside the
            # window the VWAP and the volume ratio read, is a missing series,
            # not a reading: `float(None)` raised here and took the whole scan
            # down with it.
            volumes = [_vol_on_record(c[5] if len(c) > 5 else None) for c in ohlcv]
            if not ohlc_on_record(ohlcv) or any(v is None for v in volumes[-20:]):
                structure_lines.append(
                    f"  {_BAD} <b>{_esc(sig.symbol)}</b> \u2014 candles unreadable\n"
                )
                continue

            # Compute quick indicators for regime narrative
            closes = [float(c[4]) for c in ohlcv]
            highs = [float(c[2]) for c in ohlcv]
            lows = [float(c[3]) for c in ohlcv]

            # RSI-14. `avg_loss` fell back to 0.001 only for an EMPTY list, and
            # the list is never empty -- it holds zeros -- so fourteen rising
            # closes divided by zero and the whole scan failed (a flat series
            # too). No loss with gains is RSI 100; no move at all is 50.
            deltas = [closes[i] - closes[i-1] for i in range(1, len(closes))]
            gains = [max(d, 0) for d in deltas[-14:]]
            losses = [abs(min(d, 0)) for d in deltas[-14:]]
            avg_gain = sum(gains) / 14
            avg_loss = sum(losses) / 14
            if avg_loss > 0:
                rsi = 100 - (100 / (1 + avg_gain / avg_loss))
            else:
                rsi = 100.0 if avg_gain > 0 else 50.0

            # VWAP approx (typical price * volume / cumulative volume)
            recent = ohlcv[-20:]
            # Every volume here was read (the check above); the filter only
            # narrows the type.
            recent_vol = [v for v in volumes[-20:] if v is not None]
            tp_vol = sum(
                ((float(c[2]) + float(c[3]) + float(c[4])) / 3) * v
                for c, v in zip(recent, recent_vol)
            )
            cum_vol = sum(recent_vol)
            vwap = tp_vol / cum_vol if cum_vol > 0 else closes[-1]

            # Support / Resistance from recent swing H/L
            recent_20h = highs[-20:]
            recent_20l = lows[-20:]
            resistance = max(recent_20h)
            support = min(recent_20l)

            # EMA20 for trend direction
            ema20 = closes[-1]
            if len(closes) >= 20:
                k = 2 / 21
                ema20 = closes[-20]
                for p in closes[-19:]:
                    ema20 = p * k + ema20 * (1 - k)

            # ── Premium structure analysis ──
            price = closes[-1]
            midrange = (resistance + support) / 2
            above_ema = price > ema20
            above_vwap = price > vwap
            in_midrange = abs(price - midrange) < (resistance - support) * 0.25

            # Structural bias
            if above_ema and above_vwap:
                struct_bias = "Bullish structure"
                struct_icon = _OK
            elif not above_ema and not above_vwap:
                struct_bias = "Bearish structure"
                struct_icon = _BAD
            elif in_midrange:
                struct_bias = "Range-bound \u2022 Compression"
                struct_icon = _WARN
            else:
                struct_bias = "Confirmation pending"
                struct_icon = _NEU

            # Risk state
            if rsi > 80 or rsi < 20:
                risk_state = "ELEVATED RISK"
                risk_icon = "\U0001f534"
            elif in_midrange:
                risk_state = "NO-TRADE ZONE"
                risk_icon = "\u26d4"
            elif rsi > 70 or rsi < 30:
                risk_state = "MODERATE RISK"
                risk_icon = "\U0001f7e1"
            else:
                risk_state = "LOWER RISK"
                risk_icon = "\U0001f7e2"

            # Momentum. A window that traded nothing has no ratio: `else 1`
            # read it as exactly average volume.
            vol_avg = cum_vol / len(recent_vol)
            vol_ratio = recent_vol[-1] / vol_avg if vol_avg > 0 else None
            if vol_ratio is None:
                momentum_note = "No volume in the window \u2022 No confirmation read"
            elif vol_ratio > 1.5:
                momentum_note = "Momentum expansion \u2022 Volume confirmed"
            elif vol_ratio < 0.5:
                momentum_note = "Momentum fade \u2022 Weak follow-through"
            else:
                momentum_note = "Neutral volume \u2022 Awaiting confirmation"

            rsi_label = "overbought" if rsi > 70 else "oversold" if rsi < 30 else "neutral"

            # Adaptive price decimals for sub-penny tokens
            pd = 2
            if price < 1.0:
                pd = 4
            if price < 0.01:
                pd = 6
            if price < 0.0001:
                pd = 8
            pf = f"{{:>10,.{pd}f}}"  # price format for <pre> block
            pf2 = f"{{:,.{pd}f}}"     # price format inline

            # Build premium card
            structure_lines.append(
                f"\n{struct_icon} <b>{_esc(sig.symbol)}</b>  {risk_icon} {risk_state}\n"
            )
            structure_lines.append(
                f"<b>Structural Bias:</b> {struct_bias}\n"
                f"<pre>"
                f"  Price    ${pf.format(price)}  \u2502  EMA20  ${pf.format(ema20)}\n"
                f"  VWAP     ${pf.format(vwap)}  \u2502  RSI    {rsi:>10.0f} ({rsi_label})"
                f"</pre>"
            )
            structure_lines.append(
                f"<b>Liquidity Map:</b>\n"
                f"  \u25b8 Buy-side: <code>${pf2.format(resistance)}</code> (swing high)\n"
                f"  \u25b8 Sell-side: <code>${pf2.format(support)}</code> (swing low)\n"
                f"  \u25b8 Midrange: <code>${pf2.format(midrange)}</code>\n"
            )
            structure_lines.append(f"<b>Momentum:</b> {momentum_note}\n")

            # Tactical scenarios
            if above_ema and above_vwap:
                structure_lines.append(
                    f"<b>\u25b2 Long scenario:</b> Reclaim ${pf2.format(ema20)} + retest + hold. "
                    f"Target: sweep above ${pf2.format(resistance)}.\n"
                    f"<b>Invalidation:</b> Close below ${pf2.format(ema20)}.\n"
                )
                if rsi > 70:
                    structure_lines.append(
                        f"<i>\u26a0\ufe0f Overextended. Buyer exhaustion risk near ${pf2.format(resistance)}. "
                        f"Do not chase the wick. Wait for the close.</i>\n"
                    )
            elif not above_ema and not above_vwap:
                structure_lines.append(
                    f"<b>\u25bc Short scenario:</b> Rejection at ${pf2.format(ema20)} + breakdown. "
                    f"Target: sweep below ${pf2.format(support)}.\n"
                    f"<b>Invalidation:</b> Close above ${pf2.format(ema20)}.\n"
                )
                if rsi < 30:
                    structure_lines.append(
                        f"<i>\u26a0\ufe0f Oversold. Seller exhaustion possible. "
                        f"A sweep with reclaim at ${pf2.format(support)} is a reversal trigger.</i>\n"
                    )
            else:
                structure_lines.append(
                    f"<b>\u26d4 No-trade condition:</b> Price in decision zone "
                    f"${pf2.format(support)} \u2014 ${pf2.format(resistance)}.\n"
                    f"<i>The range is still in control. "
                    f"No trigger, no trade. Wait for clean break or sweep.</i>\n"
                )

            # What this asset MEASURED, which the idea below is graded off.
            # The idea's grade used to stamp midrange=False, volume confirmed
            # and structure clear, so one card read "NO-TRADE ZONE, Setup
            # Quality 0/10" for an asset and "Execution Ready, Quality 9/10"
            # for its idea.
            vol_conf = vol_ratio is not None and vol_ratio > 1.5
            structure_clear = not in_midrange
            read = {"rsi": rsi, "vol_ratio": vol_ratio,
                    "in_midrange": in_midrange,
                    "vol_conf": vol_conf,
                    "structure_clear": structure_clear}
            asset_read[sig.symbol] = read

            # Run full analysis pipeline with mode-specific timeframe
            idea = await engine._analyze_signal(sig, timeframe=cfg["timeframe"])
            # Setup Quality is graded on the SETUP: the analyzer's confidence
            # and R:R, beside this asset's readings. It was graded before the
            # analysis on a stamped confidence of 0.5 and R:R of 1.0.
            if idea:
                _sl_d = abs(idea.entry_price - idea.stop_loss)
                _rr_q = abs(idea.take_profit - idea.entry_price) / _sl_d if _sl_d > 0 else 0
                _q_read = displayed_confidence(idea)
                sq_score, sq_label, sq_max = _setup_quality_score(
                    _q_read.value if _q_read.measured else None,
                    _rr_q, rsi, vol_conf, structure_clear)
                sq_bar = "█" * sq_score + "░" * (sq_max - sq_score)
                structure_lines.append(
                    f"  Setup Quality: {sq_bar} "
                    f"<code>{sq_score}/{sq_max}</code> — <i>{sq_label}</i>\n")
                engine._pending_ideas[idea.id] = idea
                ideas_found.append((idea, read))
            else:
                structure_lines.append(
                    "  Setup Quality: — <i>no setup from the analyzer to grade</i>\n")

        # ── Claw Verdict ──
        verdict_lines = [f"\n\u2694\ufe0f <b>Claw Verdict</b>\n{SEP}"]
        if not ideas_found:
            verdict_lines.append(
                f"\n  <b>Verdict:</b> No actionable setups on {cfg['timeframe'].upper()}.\n"
                f"  <i>The Claw does not force trades in low-quality conditions.\n"
                f"  Stand down until structure resolves.\n"
                f"  Confirmation first, execution second.</i>\n"
                f"\n  <i>A missed trade is better than a forced trade.</i>"
            )
        else:
            for idea, idea_read in ideas_found:
                idea_rsi = idea_read["rsi"]
                d_icon = _OK if idea.direction.value == "LONG" else _BAD
                d_arrow = "\u25b2" if idea.direction.value == "LONG" else "\u25bc"
                sl_d = abs(idea.entry_price - idea.stop_loss)
                tp_d = abs(idea.take_profit - idea.entry_price)
                rr = tp_d / sl_d if sl_d > 0 else 0
                # One reading for the bar and the bands below it, so a card
                # cannot draw a bar off one figure and label it off another.
                _sc = displayed_confidence(idea)
                conf_bar, setup_risk = conviction_row(_sc, rr)

                # Status label and quality, off this asset's own readings and
                # the MEASURED confidence: both compare against raw-scale bars.
                _conf_graded = _sc.value if _sc.measured else None
                status_icon, status_text = _status_label(
                    _conf_graded, rr, idea_rsi, idea_read["in_midrange"])
                _idea_sq_score, _idea_sq_label, _idea_sq_max = _setup_quality_score(
                    _conf_graded, rr, idea_rsi,
                    idea_read["vol_conf"], idea_read["structure_clear"])
                _idea_sq_bar = ("█" * _idea_sq_score
                                + "░" * (_idea_sq_max - _idea_sq_score))

                verdict_lines.append(
                    f"\n  {status_icon} <b>{status_text}</b>\n"
                    f"  {d_icon}{d_arrow} <b>{idea.direction.value} {_esc(idea.asset)}</b>  "
                    f"{setup_risk}\n"
                    f"  \u2502{conf_bar}\u2502 {_pill(displayed_confidence(idea).text())}\n"
                    f"<pre>"
                    # `_price` carries its own "$"; a second one in front
                    # printed "$     $100.30" and "(-$$1.00)".
                    f"  Entry Zone    {_price(idea.entry_price):>13s}\n"
                    f"  Stop Loss     {_price(idea.stop_loss):>13s}  (-{_price(sl_d)})\n"
                    f"  Take Profit   {_price(idea.take_profit):>13s}  (+{_price(tp_d)})\n"
                    f"  R:R           {idea_rr_words(idea, places=2)}"
                    f"</pre>"
                    f"  Quality: {_idea_sq_bar} "
                    f"<code>{_idea_sq_score}/{_idea_sq_max}</code> — <i>{_idea_sq_label}</i>"
                )
                # `if idea.reasoning:` was already here and already passed on
                # every idea, because the string is never empty — it opens with
                # the provenance tag. The guard was real and guarded nothing.
                _reason_bq = _thesis_bq(idea.reasoning, 200)
                if _reason_bq:
                    verdict_lines.append(
                        f"  {_reason_bq}"
                    )
                verdict_lines.append(
                    f"  <i>Entry is conditional, not automatic. "
                    f"Wait for confirmation trigger.</i>\n"
                    f"  {_pill(idea.id)}"
                )

            verdict_lines.append(
                "\n<i>\u25b8 Say \"trade\" to review \u2022 \"why not\" for rejections</i>"
            )

        # Risk note
        risk_note = (
            "\n\n<i>\u26a0\ufe0f Not financial advice. Use your own risk management.\n"
            "Protect capital first. Opportunity comes second.</i>"
        )

        # One-Glance Verdict
        one_glance_lines = []
        if ideas_found:
            best, _best_read = max(ideas_found, key=lambda i: i[0].confidence)
            _best_sl_d = abs(best.entry_price - best.stop_loss)
            _best_tp_d = abs(best.take_profit - best.entry_price)
            _best_rr = _best_tp_d / _best_sl_d if _best_sl_d > 0 else 0
            # The one-glance verdict reads the same measured figure the card
            # beside it prints. `ideas_found` is ranked by `best.confidence`,
            # which for an analyzer idea is monotone in the blend, so the ORDER
            # is unchanged; what moved is which quantity the verdict compares.
            _gl_read = displayed_confidence(best)
            _gl_icon, _gl_text = _status_label(
                _gl_read.value if _gl_read.measured else None,
                _best_rr, _best_read["rsi"], _best_read["in_midrange"])
            one_glance_lines.append(f"\n{_gl_icon} <b>One-Glance Verdict: {_gl_text}</b>")
            one_glance_lines.append(
                f"  {len(ideas_found)} actionable setup(s) detected  •  "
                f"Best: <b>{_esc(best.asset)}</b> \u2014 confidence "
                f"{displayed_confidence(best).text()}, R:R {idea_rr_words(best)}\n"
            )
        else:
            one_glance_lines.append("\n🔒 <b>One-Glance Verdict: Stand Down</b>")
            one_glance_lines.append(
                "  No actionable setups. The Claw watches structure.\n"
            )

        # Next Best Action
        next_action_lines = []
        next_action_lines.append("\n🎯 <b>Next Best Action</b>")
        if ideas_found:
            best_idea, _ = ideas_found[0]
            if best_idea.direction.value == "LONG":
                next_action_lines.append(f"  Wait for confirmation above <code>${best_idea.entry_price:,.6g}</code> before entry.")
            else:
                next_action_lines.append(f"  Wait for rejection below <code>${best_idea.entry_price:,.6g}</code> before entry.")
            next_action_lines.append("  <i>Entry is conditional. No trigger, no trade.</i>")
        else:
            next_action_lines.append("  Stand down. No actionable setups detected.")
            next_action_lines.append("  <i>The Claw watches structure. Patience is edge.</i>")

        # ── Assemble ──
        parts = [
            header,
            "\n".join(one_glance_lines),
            "\n".join(ticker_lines),
            "\n".join(structure_lines),
            "\n".join(verdict_lines),
            "\n".join(next_action_lines),
            risk_note,
        ]

        # Push scan data to website dashboard
        try:
            from bot.skills.scan_skill import _build_scan_payload
            from bot.utils.website_sync import sync_scan_in_background
            # Convert signals to scan_skill format
            scan_results = []
            for sig in signals:
                _m = asset_read.get(sig.symbol) or {}
                scan_results.append({
                    "sym": sig.symbol,
                    "price": sig.price,
                    # The audit that note asked for is done. Every consumer
                    # of `dir` in _build_scan_payload now handles UNKNOWN
                    # explicitly, so the third value has somewhere to go
                    # instead of falling into an `else` that means SHORT.
                    "dir": _dir_from_change(sig.change_pct_24h),
                    "score": max(sig.momentum_score, 0),
                    # What the loop above measured, or None: `rsi: 50.0` was a
                    # stamp the payload derived BTC's regime from, and the
                    # "vol_ratio" was 24h dollar volume in millions. This loop
                    # measures no ATR, and `_build_scan_payload` builds no
                    # entry card off a volatility nobody measured.
                    "rsi": _m.get("rsi"),
                    "atr": None,
                    "vol_ratio": _m.get("vol_ratio"),
                    "patterns": [],
                })
            payload = _build_scan_payload(scan_results, engine)
            # Enhance with ideas if available
            if ideas_found:
                for idea, idea_read in ideas_found:
                    sym_key = idea.asset.replace("/", "")
                    atr_val = abs(idea.entry_price - idea.stop_loss) / 2.5
                    payload["entry_cards"].append({
                        "symbol": idea.asset.replace("/USDT", ""),
                        "direction": idea.direction.value,
                        "score": idea.confidence,
                        "entry": str(idea.entry_price),
                        "stop_loss": str(idea.stop_loss),
                        "tp1": str(idea.take_profit),
                        "tp2": str(round(idea.entry_price + (idea.take_profit - idea.entry_price) * 1.5, 6)),
                        "margin": str(round(idea.entry_price * 0.01, 2)),
                        "rr": str(idea.risk_reward_ratio),
                        "book_ratio": (None if idea_read["vol_ratio"] is None
                                       else round(idea_read["vol_ratio"], 2)),
                        "trigger": f"Confidence {displayed_confidence(idea).text()}",
                        # The website's scan card labels this "thesis". Send
                        # the model's words or an empty string — never the
                        # provenance tag, which the old truthiness check let
                        # through on every idea the model gave no reason for.
                        "thesis": (thesis_prose(idea.reasoning) or "")[:200],
                    })
            sync_scan_in_background(payload)
        except Exception as exc:
            system_log.warning("Dashboard scan push failed: %s", exc)

        return "\n".join(parts)


class WhyNotSkill(BaseSkill):
    name = "whynot"
    description = ("Why the engine did not trade: every analysis's outcome by "
                   "stage over a stated window, then the risk gate's detail")

    async def execute(self, engine: RuneClawEngine, **kwargs: Any) -> str:
        """Two readings, in the order the question needs them.

        The head is `bot/core/why_not.py`: every analysis of the window counted
        by the stage that ended it, the analyzer's skips (below the bar, the
        regime gate, the direction guard) beside the risk gate's refusals, and
        the caller's own confirms that placed nothing. It used to be absent,
        and this card answered from the risk gate's refusals alone, so a day
        of analyzer skips read "No trades rejected".

        The risk gate's detail card follows, for the symbol or the latest
        refusal. A process that is not the bot gets neither: its engine never
        ran the bot's analyses or its gate.
        """
        from bot.core import why_not
        symbol = (kwargs.get("symbol") or "").strip().upper()
        reading = why_not.reading_for(engine, symbol=symbol or None,
                                      user_id=kwargs.get("user_id") or "")
        card = why_not.render(reading)
        if reading.get("why") != why_not.UNREAD_NOT_THE_BOT:
            card += "\n\n" + self._risk_card(engine, symbol)
        if kwargs.get("tagged") is True:
            # The chat tool's reading line: the head's state, not "read" for
            # any return (`chat_tools._TAGGED_RESULTS`).
            tag = {"read": "READ", "absent": "ABSENT"}.get(reading["state"], "UNREAD")
            return f"{tag}\n{card}"
        return card

    @staticmethod
    def _risk_card(engine: RuneClawEngine, symbol: str) -> str:
        """The risk gate's last refusal for ``symbol``, or its latest one."""
        rejections = engine._last_rejections

        if not rejections:
            # The store is this process's memory, so "none" is since the bot
            # last started, not ever. It is the RISK GATE's store: the head
            # above is where the analyzer's skips are counted.
            return (f"{_NEU} <b>NO RISK-GATE REJECTIONS</b>\n\n"
                    "<i>The risk gate has rejected no idea since the bot last "
                    "started. The analyses it never saw are counted above.</i>")

        if symbol:
            # Normalize: strip /USDT if provided
            # The same normaliser the engine keys with (`HYPE/USDT:USDT` → HYPE),
            # so a perpetual's rejection is found by the name the user types.
            from bot.core.live_executor import normalize_symbol
            sym_key = normalize_symbol(symbol)
            rej = rejections.get(sym_key)
            if not rej:
                # Newest first, in refusal order (`_remember_rejection` keeps
                # the dict that way). This was `sorted(...)[-10:]`: the last
                # ten ALPHABETICALLY, under the word "Recent".
                available = ", ".join(reversed(list(rejections)[-10:]))
                return (f"{_BAD} No rejection found for <code>{_esc(sym_key)}</code> "
                        "in the risk gate's record\n\n"
                        f"Recent rejections: <code>{_esc(available)}</code>")
        else:
            # Most recent rejection: the dict is kept in refusal order.
            sym_key = list(rejections.keys())[-1]
            rej = rejections[sym_key]

        # Build the formatted card
        d_icon = _OK if rej["direction"] == "LONG" else _BAD
        d_arrow = "\u25b2" if rej["direction"] == "LONG" else "\u25bc"
        conf = rej["confidence"]
        conf_ring = _progress_ring(conf * 100)

        lines = [
            f"\u2718 <b>REJECTED  {_esc(rej['symbol'])}</b>\n{SEP}",
            "",
            f"  {d_icon}{d_arrow} <b>{rej['direction']}</b>  "
            f"{conf_ring} {_pill(f'{conf:.0%}')}",
            "",
        ]

        # Price info
        lines.append(f"- Entry: <code>${rej['entry_price']:,.2f}</code>")
        lines.append(f"- Stop: <code>${rej['stop_loss']:,.2f}</code>")
        lines.append(f"- Target: <code>${rej['take_profit']:,.2f}</code>")

        # Failed checks (detailed)
        failed = rej.get("checks_failed", [])
        if failed:
            lines.append(f"\n{_BAD} <b>Failed Checks</b> ({len(failed)})")
            lines.append("<pre>")
            for check in failed:
                # Each check is like "CONFIDENCE: 0.3 < 0.6 minimum"
                parts = check.split(":", 1)
                name = parts[0].strip()
                reason = parts[1].strip() if len(parts) > 1 else "failed"
                lines.append(f"  \u2718 {name}")
                lines.append(f"    {reason}")
            lines.append("</pre>")

        # Passed checks (abbreviated)
        passed = rej.get("checks_passed", [])
        if passed:
            lines.append(f"\n{_OK} <b>Passed Checks</b> ({len(passed)})")
            # Show just the check names, compact
            names = []
            for check in passed:
                parts = check.split(":", 1)
                names.append(parts[0].strip())
            # Wrap names in rows of ~4
            chunks = [names[i:i+4] for i in range(0, len(names), 4)]
            lines.append("<pre>")
            for chunk in chunks:
                lines.append(f"  \u2713 {', '.join(chunk)}")
            lines.append("</pre>")

        # Timestamp
        ts = rej.get("timestamp", "")
        if ts:
            try:
                dt = datetime.fromisoformat(ts)
                ts_fmt = dt.strftime("%Y-%m-%d %H:%M:%S UTC")
            except Exception:
                ts_fmt = ts
            lines.append(f"\n<i>\u23f0 {ts_fmt}</i>")

        return "\n".join(lines)


# ══════════════════════════════════════════════════════════════
# DEEPSCAN UNIVERSE — crypto spot; the TradFi perps are added to it
# at scan time. Counted where it is printed, never spelled: this
# comment said 67+ while the swept universe was nearly twice that.
# ══════════════════════════════════════════════════════════════

DEEPSCAN_UNIVERSE: list[str] = [
    # Majors
    "BTC/USDT", "ETH/USDT", "SOL/USDT", "BNB/USDT", "XRP/USDT",
    "ADA/USDT", "DOGE/USDT", "DOT/USDT", "LINK/USDT", "AVAX/USDT",
    "LTC/USDT", "BCH/USDT", "ETC/USDT", "XLM/USDT", "TRX/USDT",
    "ATOM/USDT", "NEAR/USDT", "ICP/USDT", "FIL/USDT", "XMR/USDT",
    # L1/L2 & Infra
    "SUI/USDT", "APT/USDT", "SEI/USDT", "TON/USDT", "HBAR/USDT",
    "OP/USDT", "ARB/USDT", "INJ/USDT", "TIA/USDT", "ALGO/USDT",
    # DeFi
    "UNI/USDT", "AAVE/USDT", "CRV/USDT", "LDO/USDT", "PENDLE/USDT",
    "DYDX/USDT", "JUP/USDT", "RENDER/USDT", "FET/USDT",
    # AI & Narrative
    "TAO/USDT", "VIRTUAL/USDT",
    # Memes & Community
    "1000BONK/USDT", "WIF/USDT", "APE/USDT", "TRUMP/USDT",
    "FARTCOIN/USDT", "PENGU/USDT", "ORDI/USDT",
    # Mid-caps
    "ENA/USDT", "ONDO/USDT", "WLD/USDT",
    "HYPE/USDT", "JTO/USDT", "DASH/USDT",
    # Micro / Emerging
    "LAB/USDT", "ZEC/USDT", "SKYAI/USDT", "SIREN/USDT", "PUMP/USDT",
    "WLFI/USDT", "ASTER/USDT", "XPLUS/USDT", "RAVE/USDT",
    "VVV/USDT", "BIO/USDT", "M/USDT", "CHIP/USDT", "B/USDT",
]

DEEPSCAN_TIMEFRAMES = ["4h", "1h", "5m"]


# ══════════════════════════════════════════════════════════════
# PLAYBOOK — GetClaw-style narrative briefing
# ══════════════════════════════════════════════════════════════

class PlaybookSkill(BaseSkill):
    """Full system briefing: scanner → AI brain → rulebook → live execution → positions."""
    name = "playbook"
    description = "GetClaw-style narrative playbook"

    async def execute(self, engine: RuneClawEngine, **kwargs: Any) -> str:
        portfolio = _get_portfolio(engine, **kwargs)
        state = portfolio.snapshot()
        gate = entry_gate(engine, str(kwargs.get("user_id", "") or ""))
        sim = mode_badge(mode_label())
        now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")

        lines: list[str] = []

        # ── Section 1: Scanner Status ──
        lines.append(f"\U0001f4e1 <b>SCANNER SWEEP</b>\n{SEP}")
        lines.append(f"- Universe: <code>{len(DEEPSCAN_UNIVERSE)} symbols</code>")
        lines.append("- Timeframes: <code>4H \u00b7 1H \u00b7 15M \u00b7 5M</code>")
        lines.append("- Batch Mode: <code>Parallel async</code>")
        lines.append(f"- Last Scan: <code>{now}</code>")

        # Show recent scan results if available
        signals, _sweep_errs = (await market_sweep(engine)).value
        n_signals = len(signals) if signals else 0
        movers = [s for s in (signals or [])
                  if s.change_pct_24h is not None and abs(s.change_pct_24h) > 3.0]
        spikes = [s for s in (signals or []) if s.volume_spike]
        lines.append(f"  {_OK} {n_signals} signals detected")
        lines.append(f"  {_spark(3.0)} {len(movers)} movers (>3%)")
        lines.append(f"  💥 {len(spikes)} volume spikes")
        lines.append("")

        # ── Section 2: AI Brain ──
        lines.append(f"\n\U0001f9e0 <b>AI BRAIN</b>\n{SEP}")
        lines.append("- Profiles: <code>6 strategy modes</code>")
        lines.append("- Indicators: <code>14+ (RSI/MACD/BB/EMA/ADX/ATR/OBV/VWAP/MFI/Fib)</code>")
        lines.append("- Candle Patterns: <code>15 detected</code>")
        lines.append("- Chart Patterns: <code>13 (H&amp;S/DT/DB/Flags/Tri/Wedge)</code>")
        lines.append("- Elliott Waves: <code>5-wave impulse count</code>")
        lines.append("- Market Structure: <code>HH/HL/BOS/CHoCH/Sweep</code>")
        lines.append("- MTF Alignment: <code>1H \u00b7 4H \u00b7 1D</code>")
        lines.append("- Order Flow: <code>CVD \u00b7 Book \u00b7 Whale \u00b7 Funding</code>")

        # LLM status
        #
        # `... else "groq"` invented a provider name. An unset or unreadable
        # CONFIG.llm.provider rendered as a confident `GROQ` on the card that
        # describes the system to its user — the string form of
        # `.get("pnl", 0)`, and worse than a zero because a name carries no
        # hint that it was defaulted.
        #
        # It also says PRIMARY, not "where this runs": every tier can be routed
        # elsewhere by LLM_TIER_*_PROVIDER, the admin table or /settier, so the
        # name is labelled rather than left to read as the answer. /llmtiers is
        # the surface that resolves it.
        _prov = getattr(getattr(CONFIG, "llm", None), "provider", "") or ""
        _prov = str(_prov).strip()
        lines.append(
            f"  🤖 LLM primary: <b>{_esc(_prov.upper())}</b> + cascading fallback"
            if _prov else
            "  🤖 LLM primary: <b>not configured</b> — running on the rule engine"
            " unless a tier is routed (<code>/llmtiers</code>)")
        lines.append("")

        # ── Section 3: Rulebook ──
        lines.append(f"\n\U0001f6e1 <b>RULEBOOK</b>\n{SEP}")
        risk = engine.risk
        lines.append("- Risk Checks: <code>fail-closed gates, every entry</code>")
        lines.append(f"- Min Confidence: <code>{CONFIG.risk.min_confidence:.0%}</code>")
        lines.append(f"- Min R:R: <code>{CONFIG.risk.min_risk_reward}x</code>")
        lines.append(f"- Max Drawdown: <code>{CONFIG.risk.max_drawdown_pct:.0f}%</code>")
        lines.append(f"- Max Positions: <code>{CONFIG.risk.max_open_positions}</code>")
        lines.append(f"- Max Exposure: <code>{CONFIG.risk.max_portfolio_exposure_pct:.0f}%</code>")
        from bot.core.testnet_book import cooldown_card_line
        lines.append(cooldown_card_line(CONFIG.risk.cooldown_after_loss_seconds))
        lines.append(f"- Circuit Breaker: {gate_words(gate)}")
        lines.append("")

        # ── Section 4: Live Execution ──
        lines.append(f"\u26a1 <b>LIVE EXECUTION</b>\n{SEP}")
        lines.append(f"- Mode: <code>{sim}</code>")
        lines.append("- Exchange: <code>Bitget</code>")

        # LIVE FIX: show real exchange equity in LIVE mode
        _user_id = str(kwargs.get("user_id", "") or "")
        # The book THIS caller may view (viewer_executor), as on the risk and
        # portfolio cards: `engine.live_executor` printed the operator's
        # equity, exposure, closed trades and open positions to any caller.
        # `is_live` is read ONCE for both live sections below so the
        # "LIVE EXECUTION" figures and "ACTIVE POSITIONS (LIVE)" cannot
        # describe two books.
        is_live = CONFIG.is_live()
        executor = engine.viewer_executor(_user_id) if is_live else None
        if is_live and executor is None:
            lines.append("- Equity: <code>no linked live account</code>")
            lines.append("- Open Positions: <code>none of yours on record — "
                         "use /connect to link exchange keys</code>")
        elif is_live and executor is not None:
            display_equity = await engine.get_effective_equity_async(_user_id)
            live_pos = executor.open_positions
            live_open_count = len(live_pos)
            _exp = committed_margin(executor.open_positions)
            total_exposure = _exp.total
            closed_trades = executor.closed_positions
            # Tri-state, not a sum: `or 0` books an unpriced close as a
            # measured break-even, and an empty book as $+0.00.
            from bot.utils.win_rate import pnl_stats as _pnl_stats
            _rp = _pnl_stats(closed_trades)
            realized_pnl = _rp["total"]
            from bot.formatters.realized_totals import closed_record_partial as _partial_pb
            realized_partial = _partial_pb(executor)
            # None, not 0: with the equity unread the ratio is unknown, and
            # "0% utilised" is the reassuring end of the range.
            utilization_pct = (total_exposure / display_equity * 100
                               if display_equity and total_exposure is not None
                               else None)
            # Age-gated, and the balance OF THE BOOK ABOVE (engine.live_view):
            # the direct cache read showed an hours-old "Available" as current
            # when venue fetches kept failing, and it was the OPERATOR's
            # cache whoever asked. Unknown renders as "unavailable", never
            # $0.00 — zero reads as "no margin left", a different (alarming)
            # claim.
            _view_fn = getattr(engine, "live_view", None)
            _bal = (_view_fn(_user_id) or {}).get("balance") if callable(_view_fn) else None
            free_bal = _bal.get("free") if isinstance(_bal, dict) else None

            lines.append(f"- Equity: <code>{_money(display_equity)}</code>")
            lines.append("- Available: <code>"
                         + (_money(float(free_bal)) if free_bal is not None
                            else "unavailable") + "</code>")
            lines.append(f"- Open Positions: <code>{live_open_count}</code>")
            lines.append(f"- Total Exposure: <code>{_money(total_exposure)}</code>"
                         f"{committed_margin_note(_exp)}")
            # `{utilization_pct:.1f}` raised TypeError on the None the line
            # above it deliberately produces — the card crashed on exactly
            # the unread-equity case it was written to word.
            lines.append("- Utilization: <code>"
                         + (f"{utilization_pct:.1f}%" if utilization_pct is not None
                            else "unavailable (equity unread)") + "</code>")
            # An em-dash where nothing could be priced. This card already
            # qualifies its denominator with "(N trades)"; printing $+0.00
            # beside "(0 trades)" made the pair read as a measured flat book.
            _rp_cell = "—" if realized_pnl is None else _money(realized_pnl, sign=True)
            lines.append(f"- Realized PnL: <code>{_rp_cell}</code> ({len(closed_trades)} trades)")
            if _rp["unscored"]:
                lines.append(
                    f"  <i>covers {_rp['scored']} of {_rp['count']} closes — "
                    f"{_rp['unscored']} carry no recorded P&L</i>")
            if realized_partial:
                from bot.formatters.realized_totals import CLOSED_RECORD_UNREAD
                lines.append(f"  <i>{CLOSED_RECORD_UNREAD}</i>")
            # The bounds this account is actually held to, and WHICH figure
            # produced them. They were three flat constants, so the line said
            # the same thing to a $200 account and a $20,000 one; `why` names
            # the bound that bit, because "$41.20/trade" alone sends an
            # operator to raise a percentage that was never binding.
            from bot.core.live_executor import (
                MICRO_MAX_OPEN_POSITIONS,
                size_bounds_for,
            )
            _lim = size_bounds_for(
                float(free_bal) if free_bal is not None else None)
            lines.append(
                f"- Limits: <code>{_money(_lim.per_trade_usd)}/pos · "
                f"{_money(_lim.total_usd)} total · "
                f"{MICRO_MAX_OPEN_POSITIONS} max</code>")
            if _lim.basis != "flat":
                lines.append(f"  <i>{_lim.why}</i>")
        else:
            lines.append(f"- Equity: <code>{_money(state.equity_usd)}</code>")
            lines.append(f"- Open Positions: <code>{state.open_positions}</code>")
            # The PAPER book's daily P&L. It was printed under the live
            # equity too — a paper figure beneath a real balance, on a card
            # headed "LIVE" — so it stays on the paper card only.
            lines.append(f"- Daily PnL: <code>{_money(state.daily_pnl, sign=True)}</code>")

        lines.append("- Trailing Stop: <code>Active (shared logic)</code>")
        lines.append("")

        # ── Section 5: Active Positions ──
        # LIVE FIX: in LIVE mode, show positions from THIS caller's executor
        # (the one resolved above). A live caller with NO account gets the
        # absence said again here, never the paper arm below: a paper book
        # printed under "LIVE" for a live caller is the prompt builder's
        # "paper arms reachable when live" mutant, one card over.
        if is_live and executor is None:
            lines.append(f"\U0001f4ca <b>ACTIVE POSITIONS</b>\n{SEP}")
            lines.append(f"  {_NEU} <i>none of yours on record — no linked live account</i>")
        elif is_live and executor is not None:
            live_positions = executor.open_positions
            if live_positions:
                # Fetch fresh prices for unrealized PnL (route by asset category)
                live_prices: dict[str, float] = {}
                try:
                    from bot.core.market_scanner import _classify_symbol as _cls
                    _spot_syms = [p.symbol for p in live_positions if _cls(p.symbol) == "Crypto"]
                    _futures_syms = [p.symbol for p in live_positions if _cls(p.symbol) != "Crypto"]
                    if _spot_syms:
                        _ex = await engine.scanner._get_exchange()
                        _tickers = await _ex.fetch_tickers(list(set(_spot_syms)))
                        live_prices.update({s: float(t.get("last", 0)) for s, t in _tickers.items() if t.get("last")})
                    if _futures_syms:
                        _fex = await engine.scanner._get_futures_exchange()
                        _ftickers = await _fex.fetch_tickers(list(set(_futures_syms)))
                        live_prices.update({s: float(t.get("last", 0)) for s, t in _ftickers.items() if t.get("last")})
                except Exception:
                    pass

                lines.append(f"\U0001f4ca <b>ACTIVE POSITIONS (LIVE)</b>\n{SEP}")
                for pos in live_positions[:5]:
                    lines.append("\n".join(status_position_row(
                        pos, live_prices.get(pos.symbol), display_equity)))
            else:
                lines.append(f"\U0001f4ca <b>ACTIVE POSITIONS</b>\n{SEP}")
                lines.append(f"  {_NEU} <i>No open positions</i>")
        else:
            positions = portfolio._positions
            if positions:
                lines.append(f"\U0001f4ca <b>ACTIVE POSITIONS</b>\n{SEP}")
                for pid, pos in list(positions.items())[:5]:
                    lines.append(paper_position_row(pos))
            else:
                lines.append(f"\U0001f4ca <b>ACTIVE POSITIONS</b>\n{SEP}")
                lines.append(f"  {_NEU} <i>No open positions</i>")

        lines.append("")

        # ── Pending Ideas ──
        pending = engine._pending_ideas
        if pending:
            lines.append(f"\n\U0001f3af <b>QUEUED IDEAS ({len(pending)})</b>\n{SEP}")
            for tid, idea in list(pending.items())[:3]:
                d = "\u25b2" if idea.direction.value == "LONG" else "\u25bc"
                lines.append(
                    f"  {d} <b>{_esc(idea.asset)}</b>  "
                    f"{_pill(displayed_confidence(idea).text())}  "
                    f"R:R {idea_rr_words(idea, places=2)}"
                )
            lines.append("")

        # ── Footer ──
        lines.append(f"<i>🕐 {now}  ·  say \"deep scan\" for full universe scan</i>")

        return "\n".join(lines)


# ══════════════════════════════════════════════════════════════
# DEEPSCAN — comprehensive multi-timeframe scan
# ══════════════════════════════════════════════════════════════

def deepscan_universe_size() -> int:
    """How many symbols a deep scan sweeps, counted.

    One reading, because there were three spellings of it — this file's
    `description`, the router's rule explanation and the Telegram waiting
    message — and two were stale. A count in prose is the part that rots
    first, and all three are claims made to the caller.
    """
    return len(DEEPSCAN_UNIVERSE) + len(TRADFI_PERPETUALS)


class DeepScanSkill(BaseSkill):
    """Scan the full DEEPSCAN_UNIVERSE across multiple timeframes with chart patterns."""
    name = "deepscan"
    # DERIVED. This was the literal `"Deep scan 67+ symbols with chart
    # patterns"` — the exact string `test_scan_coverage` forbids, sitting in
    # the file that guard does not read (it scans `telegram_handler.py`, and
    # the skill's description has always lived here). It is the sentence the
    # MODEL is given for this tool and the one a capability card prints, so
    # the stale count was being quoted to the caller by two surfaces.
    description = f"Deep scan {deepscan_universe_size()} symbols with chart patterns"

    async def execute(self, engine: RuneClawEngine, **kwargs: Any) -> str:
        """One deep scan per (timeframe, size, budget) at a time, shared.

        A deep scan is the same for everyone who asks for the same timeframe:
        115 symbols of closed bars. It was run once per caller, so a group
        asking together queued 115 fetches each. Callers now share one run
        (`bot/core/scan_flight.py`), and a finished complete run is served
        for `DEEPSCAN_TTL_S` with its age on the card. A run the time budget
        cut short is not kept, so the next caller reads again.
        """
        from bot.core.scan_flight import DEEPSCAN_TTL_S, FLIGHTS, shared_note
        # The budget in the key is read the way `_sweep` reads it: a falsy
        # budget is no budget, so 0 and None are one scan.
        _raw_budget = kwargs.get("budget_sec")
        key = ("deepscan", str(kwargs.get("timeframe", "4h")),
               int(kwargs.get("max_results", 15)),
               float(_raw_budget) if _raw_budget else None, id(engine))

        async def _read():
            meta: dict = {}
            text = await self._sweep(engine, _meta=meta, **kwargs)
            return text, meta.get("top"), bool(meta.get("keep"))

        shared = await FLIGHTS.run(key, _read, ttl_s=DEEPSCAN_TTL_S,
                                   keep=lambda v: v[2])
        text: str
        text, top, _kept = shared.value
        if shared.reused and top is not None:
            # The card is drawn from this; a deep scan of another timeframe
            # may have replaced it since the shared run finished.
            engine._last_deepscan_hits = [dict(h) for h in top]
        note = shared_note(shared, DEEPSCAN_TTL_S)
        # The patterns card drops the text when it renders, so the note rides
        # beside the hits it describes.
        engine._last_deepscan_note = note
        return text + (f"\n<i>{_esc(note)}</i>" if note else "")

    async def _sweep(self, engine: RuneClawEngine, **kwargs: Any) -> str:
        import numpy as np
        from bot.core.chart_patterns import scan_all_chart_patterns
        from bot.core.analyzer import _detect_candlestick_patterns

        timeframe = kwargs.get("timeframe", "4h")
        max_results = int(kwargs.get("max_results", 15))

        # Multi-timeframe on-demand sweep: "all" expands to every supported
        # timeframe (5m\u21921d); a single tf scans just that one. Bounded by the
        # same Semaphore below so the tf-product stays batched.
        from bot.core import deepscan_score as _ds
        from bot.utils.candles import resolve_timeframes
        # Deep Scan's own modes first: "90m" and "90m+4h" (and a plain "4h"
        # with DEEPSCAN_90M_ENABLED) read 90m bars built from 15m candles.
        _own = _ds.deepscan_timeframes(timeframe)
        two_pass = _own is not None and len(_own) > 1
        tf_list = _own or resolve_timeframes(timeframe) or ["4h"]
        multi_tf = len(tf_list) > 1
        tf_label = (_ds.TF_BOTH.upper() if two_pass
                    else "ALL TIMEFRAMES" if multi_tf else tf_list[0].upper())
        tf_desc = (_ds.TF_BOTH if two_pass
                   else "5m\u21921d" if multi_tf else tf_list[0])

        now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")

        # Build full universe: crypto spot + TradFi perpetuals
        from bot.core.market_scanner import _classify_symbol as _cls_sym
        full_universe = list(DEEPSCAN_UNIVERSE) + list(TRADFI_PERPETUALS)

        lines: list[str] = []
        lines.append(_header("\U0001f52c", f"DEEP SCAN \u2014 {tf_label}"))
        lines.append(f"  {len(full_universe)} symbols \u00b7 {tf_desc} \u00b7 chart + candle patterns")
        lines.append("")

        spot_exchange = await engine.scanner._get_exchange()
        futures_exchange = await engine.scanner._get_futures_exchange()

        hits: list[dict] = []
        errors = 0
        scanned = 0
        # UNREACHED, kept apart from `errors` on purpose: a symbol the budget
        # ran out before is not a symbol that failed, and a card that folded
        # the two would report a healthy exchange as a wall of errors.
        unreached = 0
        # The venue answered with fewer candles than the detectors need. Not
        # an error, not a reading — see the third bucket below.
        too_short = 0

        # AN OVERALL BUDGET, because the per-symbol `wait_for(15)` below is not
        # one. The universe through a Semaphore(10) is twelve sequential
        # batches, so the worst case is 12 x 15s = 180s with every fetch
        # "succeeding" at its own timeout — measured, and more than the web's
        # 45s chat deadline, more than its 75s streaming deadline and more
        # than nginx's 60s /gateway/ read timeout. A routed skill emits no SSE
        # frames, so nothing resets an inactivity timer while it runs and the
        # caller is shown a DEPLOYMENT-PAIRING sentence manufactured from a
        # timeout.
        #
        # `None` is unbounded and stays the default: Telegram's `/deepscan`
        # wraps the dispatch in its own `wait_for(CONFIG.deepscan_timeout_sec)`
        # and has done for a long time. A caller that can afford the wait says
        # so by not passing a budget.
        #
        # Bound to a float ONCE. `kwargs.get` is `Any`, and every later use
        # (the deadline, the sentence on the card) would otherwise re-coerce
        # it — three chances for two of them to disagree about what "no
        # budget" is.
        _raw_budget = kwargs.get("budget_sec")
        _budget: float | None = float(_raw_budget) if _raw_budget else None
        _deadline = (time.monotonic() + _budget) if _budget else None

        # Parallel OHLCV fetch with rate limiting. The semaphore is shared across
        # timeframes so the whole (symbol × timeframe) sweep stays bounded.
        sem = asyncio.Semaphore(10)  # max 10 concurrent
        from bot.formatters.rich_cards import compute_atr
        from bot.utils.candles import drop_forming_candle, resample_ohlcv

        async def _fetch_one(sym, tf):
            async with sem:
                try:
                    ex = futures_exchange if _cls_sym(sym) != "Crypto" else spot_exchange
                    if tf == _ds.TF_90M:
                        # No venue serves a 90m candle: closed 15m candles,
                        # grouped into the 90m periods that have fully elapsed.
                        src = await asyncio.wait_for(
                            ex.fetch_ohlcv(sym, _ds.SOURCE_TF_90M,
                                           limit=_ds.SOURCE_LIMIT_90M),
                            timeout=15,
                        )
                        if src is None:
                            return sym, None
                        src = drop_forming_candle(src, _ds.SOURCE_TF_90M)
                        return sym, resample_ohlcv(src, _ds.SOURCE_TF_90M, _ds.TF_90M)
                    ohlcv = await asyncio.wait_for(
                        ex.fetch_ohlcv(sym, tf, limit=100),
                        timeout=15,  # 15s per symbol max
                    )
                    return sym, ohlcv
                except (asyncio.TimeoutError, Exception):
                    return sym, None

        for _tf in tf_list:
          # `asyncio.wait` rather than `gather`, because a budget has to be
          # able to STOP: gather either completes or raises, and raising loses
          # every symbol already scanned. What is wanted is the partial —
          # honestly labelled — so the pending fetches are cancelled and
          # counted rather than thrown away silently.
          _tasks = [asyncio.ensure_future(_fetch_one(s, _tf))
                    for s in full_universe]
          _left = (None if _deadline is None
                   else max(0.0, _deadline - time.monotonic()))
          _done, _pending = await asyncio.wait(_tasks, timeout=_left)
          for _t in _pending:
              _t.cancel()
          unreached += len(_pending)
          if _pending:
              # AWAITED. `cancel()` only REQUESTS cancellation; a task that is
              # never awaited afterwards is still unwinding when this returns,
              # still holding its semaphore slot and its open request. The
              # next timeframe would then contend with the batch that was
              # supposed to have been abandoned, and the loop teardown logs
              # "Task was destroyed but it is pending".
              await asyncio.gather(*_pending, return_exceptions=True)
          # `asyncio.wait` hands back a SET, so iterating it orders the sweep
          # by whichever fetch happened to finish first. `hits.sort` is stable,
          # so that order decides every tie and the same universe would produce
          # a different top-10 run to run. Walk the tasks in UNIVERSE order and
          # keep the ones that finished.
          fetch_results = []
          for _t in _tasks:
              if _t not in _done:
                  continue
              try:
                  fetch_results.append(_t.result())
              except Exception as _exc:      # noqa: BLE001 - mirrors gather
                  fetch_results.append(_exc)

          for result in fetch_results:
            # Handle return_exceptions=True — skip any exceptions
            if isinstance(result, Exception):
                errors += 1
                continue
            symbol, ohlcv = result
            # Repaint guard (audit fix): patterns computed on the in-progress
            # candle can vanish at bar close — same policy as the live path.
            if ohlcv and _tf != _ds.TF_90M:      # the 90m bars are closed ones already
                ohlcv = drop_forming_candle(ohlcv, _tf)
            if ohlcv is None or len(ohlcv) < 30:
                if ohlcv is None:
                    errors += 1
                else:
                    # A THIRD BUCKET, and it had no row. The venue answered
                    # and the answer was too short to score (a fresh listing,
                    # a thin book), which is neither an error nor a symbol
                    # that was read — so a `Scanned` count beside `Errors 0`
                    # said a complete sweep had found nothing in symbols
                    # nobody could measure.
                    too_short += 1
                continue

            scanned += 1

            opens = np.array([c[1] for c in ohlcv], dtype=float)
            highs = np.array([c[2] for c in ohlcv], dtype=float)
            lows = np.array([c[3] for c in ohlcv], dtype=float)
            closes = np.array([c[4] for c in ohlcv], dtype=float)
            volumes = np.array([c[5] for c in ohlcv], dtype=float)

            price = float(closes[-1])
            chg = (closes[-1] - closes[-2]) / closes[-2] * 100 if closes[-2] != 0 else 0

            # Chart patterns
            chart_patterns = scan_all_chart_patterns(
                opens, highs, lows, closes, volumes=volumes,
            )

            # Candlestick patterns
            candle_patterns = _detect_candlestick_patterns(opens, highs, lows, closes)

            # RSI
            deltas = np.diff(closes)
            gain = np.where(deltas > 0, deltas, 0.0)
            loss = np.where(deltas < 0, -deltas, 0.0)
            period = min(14, len(gain))
            avg_gain = float(np.mean(gain[-period:])) if period > 0 else 0
            avg_loss = float(np.mean(loss[-period:])) + 1e-10 if period > 0 else 1
            rsi = 100 - 100 / (1 + avg_gain / avg_loss)

            # Volume spike
            vol_avg = float(np.mean(volumes[-20:])) if len(volumes) >= 20 else float(np.mean(volumes))
            vol_spike = float(volumes[-1]) > vol_avg * 2.0
            # The last closed bar against its 20-bar mean: MEASURED, or None
            # when the mean is zero. (The old push sent exactly 2.5 or 1.0.)
            vol_ratio = (float(volumes[-1]) / vol_avg) if vol_avg > 0 else None

            # The pattern COUNT: what admits a hit, and what `raw_score` keeps.
            score = _ds.raw_count(chart_patterns, candle_patterns, rsi, vol_spike)

            if score > 0 or abs(chg) > 3.0:
                hit = {
                    "symbol": symbol,
                    "price": price,
                    "chg": float(chg),
                    "rsi": rsi,
                    "vol_spike": vol_spike,
                    "vol_ratio": vol_ratio,
                    "chart_patterns": chart_patterns,
                    "candle_patterns": candle_patterns,
                    "score": score,
                    "tf": _tf,
                }
                # Which way the patterns point and how far they agree, then
                # levels from the /fullscan helper off these same bars, or
                # the reason there are none. The ATR is read here and not
                # kept on the hit: nothing downstream reads it.
                _ds.score_hit(hit)
                _atr = compute_atr(highs, lows, closes)
                _ds.stamp_levels(hit, atr=_atr if _atr > 0 else None,
                                 highs=highs.tolist(), lows=lows.tolist())
                hits.append(hit)

        # One hit a symbol when two timeframes were read, then the rank:
        # final score, agreement, count, and on a full tie the universe's own
        # order (majors first). Never the fetch order.
        if two_pass:
            hits = _ds.merge_timeframes(hits)
        hits = _ds.rank(hits, universe=full_universe)
        top = hits[:max_results]
        normalize_deepscan_scores(top)

        # Recording only: each hit with levels goes to Deep Scan's OWN shadow
        # ledger (source "deepscan"), never the gate ledger. Fail-open.
        if getattr(CONFIG, "shadow_book_enabled", False):
            try:
                from bot.core.deepscan_shadow import record_hits
                record_hits(top)
            except Exception as _sb_exc:  # noqa: BLE001
                system_log.debug("deepscan shadow record skipped: %s", type(_sb_exc).__name__)

        # Store structured hits for card rendering
        engine._last_deepscan_hits = top
        # What the shared run hands its sharers: the hits, and whether this
        # run read the whole universe (a budget-cut partial is not kept).
        _meta = kwargs.get("_meta")
        if isinstance(_meta, dict):
            _meta.update(top=[dict(h) for h in top],
                         keep=(not unreached and scanned > 0))

        # ── Stats card ───────────────────────────────────────
        lines.append("<pre>")
        def _ds_kv(k: str, v: str, w: int = 22) -> str:
            dots = "\u00b7" * max(1, w - len(k) - len(str(v)))
            return f"  {k} {dots} {v}"
        _total = len(full_universe) * len(tf_list)
        lines.append(_ds_kv("Scanned", f"{scanned}/{_total}"))
        lines.append(_ds_kv("Hits", str(len(hits))))
        lines.append(_ds_kv("Errors", str(errors)))
        # THE PARTIAL SAYS IT IS ONE. A `Scanned` row alone reads as a
        # complete sweep that found little; the row below is the difference
        # between "the market is quiet" and "we ran out of time". Printed only
        # when something really was left unreached, because a row that appears
        # when nothing is wrong is how a reader learns to skip the next one.
        if unreached:
            lines.append(_ds_kv("Not reached", f"{unreached} (time budget)"))
        if too_short:
            lines.append(_ds_kv("Too little history", str(too_short)))
        lines.append("</pre>")
        if unreached:
            lines.append(
                f"\u23f1 <i>Stopped at the {_budget or 0:.0f}s budget — "
                f"{scanned} of {_total} symbols were read. "
                f"The {unreached} not reached are unknown, not quiet.</i>")
            lines.append("")

        if not top:
            # "No actionable patterns detected" is a claim about the UNIVERSE.
            # Over a partial sweep it is a claim about symbols nobody looked
            # at — the confident negative this file's rule is named for — so
            # the sentence is scoped to what was actually read.
            lines.append(
                f"\n  {_NEU} <i>No actionable patterns detected.</i>"
                if not unreached else
                f"\n  {_NEU} <i>No actionable patterns in the {scanned} read."
                f" The {unreached} not reached are unknown.</i>")
            lines.append(f"\n<i>\U0001f551 {now}</i>")
            return "\n".join(lines)

        # ── Results ─────────────────────────────────────────
        # Reorder hits into asset-category groups (shared helper) and emit a
        # category header whenever the category changes — so /deepscan results
        # read grouped (Crypto, Metal, Stock, …) like the other scan commands.
        from bot.core.market_scanner import (
            group_by_category, category_icon, category_for_symbol,
        )
        top = [h for _hits in
               group_by_category(top, lambda x: category_for_symbol(x["symbol"])).values()
               for h in _hits]
        _last_cat = None
        for h in top:
            _cat = category_for_symbol(h["symbol"])
            if _cat != _last_cat:
                lines.append(f"{category_icon(_cat)} <b>{_cat}</b>")
                _last_cat = _cat
            arrow = _spark(h["chg"])
            rsi_val = h["rsi"]
            rsi_tag = " OB" if rsi_val > 70 else " OS" if rsi_val < 30 else ""
            rsi_icon = _BAD if rsi_val > 70 else _OK if rsi_val < 30 else _NEU
            spike = " \U0001f4a5" if h["vol_spike"] else ""

            sym_clean = h["symbol"].replace("/USDT", "")
            # Timeframe badge — only shown on a multi-timeframe ("all") sweep so
            # the user can see which timeframe each setup fired on.
            tf_badge = (f" <code>[{h['tf']}]</code>"
                        if multi_tf and not two_pass and h.get("tf") else "")
            # Symbol header line
            lines.append(
                f"{arrow} <b>{_esc(sym_clean)}</b>{tf_badge}  "
                f"<code>${h['price']:,.4f}</code>  {h['chg']:+.1f}%  "
                f"{rsi_icon} RSI <code>{rsi_val:.0f}{rsi_tag}</code>{spike}"
            )

            lines.extend(deepscan_hit_lines(h, show_tf=two_pass))

            # Chart patterns with the detector's score. A score, never a
            # percent: each detector writes a hand-set figure and nothing has
            # measured how a pattern's calls turned out (`pattern_score_text`).
            if h["chart_patterns"]:
                for cp in h["chart_patterns"][:3]:
                    sig_icon = _OK if cp["signal"] == "bullish" else _BAD if cp["signal"] == "bearish" else _NEU
                    conf = pattern_score_value(cp.get("confidence"))
                    bar_str = ""
                    if conf is not None:
                        filled = int(max(0.0, min(1.0, conf)) * 6)
                        bar_str = "\u2588" * filled + "\u2591" * (6 - filled) + " "
                    lines.append(
                        f"  {sig_icon} {cp['name']}  "
                        f"{bar_str}<code>{pattern_score_text(conf)}</code>"
                    )

            # Candlestick patterns — compact badges
            if h["candle_patterns"]:
                parts = []
                for k, v in list(h["candle_patterns"].items())[:4]:
                    c_icon = _OK if v == "bullish" else _BAD if v == "bearish" else _NEU
                    parts.append(f"{c_icon}{k}")
                lines.append(f"  \U0001f56f {', '.join(parts)}")

            lines.append("")

        lines.append(f"<i>\U0001f551 {now}  \u00b7  say \"playbook\" for full briefing</i>")

        # Push the pattern readout to the website dashboard, and nothing else.
        #
        # A deep scan measures PATTERNS, so it sends no entry cards, no
        # symbols table and no market-bias headline. What it now adds to its
        # own block is measured too: a direction that is the sign of its
        # patterns' weights, a volume ratio off the bars, and levels from the
        # /fullscan helper or the reason there are none. It used to build
        # scan rows from values it made up: a direction of "LONG if RSI
        # < 50 or the last bar closed up", a volume ratio of exactly 2.5 or 1.0,
        # and an ATR of 2% of price when none was read. Those rows became the
        # public Setups panel's entry cards and the "Market bias" line, as if
        # a scan had found them. `scanned=False` is the push that scanned
        # nothing: the ingest carries the last real scan's cards forward, and
        # the deep-scan block rides beside them.
        try:
            from bot.skills.scan_skill import _build_scan_payload
            from bot.utils.website_sync import sync_scan_in_background
            payload = _build_scan_payload([], engine, deepscan_hits=top, scanned=False)
            sync_scan_in_background(payload)
        except Exception as exc:
            system_log.warning("Dashboard scan push failed: %s", exc)

        return "\n".join(lines)


# ══════════════════════════════════════════════════════════════
# REGISTRY
# ══════════════════════════════════════════════════════════════

def build_default_registry() -> SkillRegistry:
    from bot.skills.getclaw_wrapper import register_getclaw_wrapper
    from bot.skills.quant_skill import QuantAnalyzeSkill
    from bot.skills.macro_skills import build_v2_skills

    registry = SkillRegistry()
    for cls in (ScanMarketSkill, AnalyzeAssetSkill, CheckRiskSkill,
                ExecutePaperTradeSkill, GetPortfolioSkill, GetOrdersSkill, ExplainTradeSkill,
                RunBacktestSkill, RejectedTradesSkill, HaltSkill,
                WalkForwardSkill, MacroCalendarSkill, TradeJournalSkill,
                TradePostmortemSkill,
                CostBreakdownSkill, RunStrategySkill,
                LearningDashboardSkill, FeedbackSkill, PatternsSkill,
                ProposalsSkill, OptimizationSkill, QuantAnalyzeSkill,
                WhyNotSkill, ProScanSkill,
                PlaybookSkill, DeepScanSkill):
        registry.register(cls())
    register_getclaw_wrapper(registry)
    from bot.nlp.chat_draft import DraftTradeSkill
    registry.register(DraftTradeSkill())
    from bot.nlp.chat_memory import MemoryNoteSkill
    registry.register(MemoryNoteSkill())
    from bot.nlp.chat_market_read import MarketReadSkill
    registry.register(MarketReadSkill())
    # v2 upgrade: macro intelligence, compliance, audit, kill-switch
    for skill in build_v2_skills():
        registry.register(skill)
    return registry
