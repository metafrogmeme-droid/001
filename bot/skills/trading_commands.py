"""The trading command group — a slice out of the handler.

The commands that open, close, list and stop: `/trade`, `/buy`, `/sell`,
`/paper`, `/latest_signal`, `/orders`, `/open_positions` (and its
`/positions` alias), `/livepositions`, `/venues`, `/mystrategy`, `/halt`,
`/pause`, `/resume`, `/reset` and `/emergency_stop`, with the manual-trade
parser, the live-position card renderer, the pending-order reconciliation
helpers and the resume-gate read. This is the money path: every mutating
command sits behind `guard(...)`, the stop/start ones resolve
`self._control_scope` so a shared operator engine is never halted by a
non-operator, and the position views route through `self._caller_executor`
so nobody lists a book that is not theirs. Their behaviour is covered where
it always was (`test_telegram_commands`, `test_openorders_reconcile`,
`test_pending_order_desync`, `test_pending_orders_are_not_positions`,
`test_orphan_row_survives_an_unread_venue`,
`test_unreadable_orders_are_not_a_missing_stop`,
`test_resume_card_does_not_claim_enabled_while_blocked`,
`test_shared_engine_controls_are_operator_only`, `test_user_strategy`,
`test_venue_card`, `test_manual_trade_parser`);
`tests/test_handler_mixins.py` holds this class to the split's rules.

The leveraged return helpers the position cards use went to
`bot/utils/leveraged_return.py`, a leaf, because the position-detail
callback on the handler reads them too and a mixin must not import from
the handler.

A mixin, not a leaf: every method reads `self.engine` and answers through
`self._send` (or `_reply`, its alias, and `_send_photo`). `_signal_card_fn`
is the card sender `start_monitor` installs on the host once the bot is
running; it is `None` until then, and `/latest_signal` checks before it
calls.
"""
from __future__ import annotations

import asyncio
import html
import logging
import time
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from bot.config import CONFIG
from bot.core import practice_reset
from bot.core.live_executor import display_symbol as pair_symbol
from bot.core.live_executor import take_profit_note
from bot.core.open_orders import (
    open_orders_for,
    order_source,
    reconcile_open_orders,
    render_open_orders_html,
    render_paper_orders_html,
    resolve_desync_orders,
    synth_order_from_tracked,
)
from bot.core.paper_book_view import (
    PAPER_TAG,
    PRACTICE_VENUE_NOT_ASKED,
    book_view,
    paper_ident,
)
from bot.core.paper_limits import practice_pending_rows
from bot.core.position_telemetry import (
    confidence_on_entry,
    entered_at,
    format_level,
    format_rr,
    live_rr,
    price_on_record,
)
from bot.core.practice_fill import self_admitted_paper_caller
from bot.core.signal_confidence import displayed_confidence
from bot.core.signal_levels import record_level
from bot.core.sltp_reason import venue_reason
from bot.core.time_exits import TimeExitPlan, position_time_exit_line, time_exit_line
from bot.core.trade_costs import (
    entry_rate_pct,
    exit_rate_pct,
    fee_usd,
    idea_rr_words,
    net_reward_risk,
)
from bot.formatters.money import signed_usd
from bot.formatters.rich_cards import position_watch_line, render_open_positions
from bot.formatters.thesis_text import split_counter_case, thesis_prose
from bot.skills.chat_runtime import live_account_absence, practice_view_note
from bot.skills.command_guard import guard
from bot.skills.scan_hints import _background_scan_is_fresh, _scan_timeout_hint, _skipped_symbols_note
from bot.utils.candles import drop_forming_candle
from bot.utils.exc_text import _safe_exc_text
from bot.utils.i18n import t
from bot.utils.leveraged_return import (
    _leveraged_pnl_usd,
    _leveraged_return_pct,
    position_leverage,
)
from bot.utils.logger import audit, system_log
from bot.utils.user_store import StoreWriteHeld
from bot.warroom.warroom_bot import render_emergency_stop as wr_emergency_stop
from bot.warroom.warroom_bot import render_pause as wr_pause
from bot.warroom.warroom_bot import render_resume as wr_resume

if TYPE_CHECKING:
    from bot.core.engine import RuneClawEngine
    from bot.skills.skill_registry import SkillRegistry
    from bot.utils.user_store import UserStore

logger = logging.getLogger(__name__)


def _code(text: str) -> str:
    """Inline code: the figure a card line leads with."""
    return f"<code>{text}</code>"


def _venue_leverage_now() -> int:
    """The venue standard as `/leverage` reads it (override or default, under
    the ceiling). The notice printed a literal 5x."""
    from bot.config import RUNTIME as _RT
    from bot.core.leverage import operator_standard
    return operator_standard(CONFIG.exchange, _RT.leverage_override).leverage


def position_fee_estimate(pos: dict) -> dict:
    """Round-trip fee and funding for one open-position row — or Nones.

    THE TWO LEGS ARE NOT THE SAME RATE, and this took one. It was
    ``position_fee_estimate(pos, comm_pct)`` where every caller passed the
    row's ``comm_pct`` and every row writer wrote
    ``CONFIG.risk.commission_pct`` — the TAKER rate — so a position entered by
    a resting limit order was charged the taker rate on a maker leg and its
    ``net_pnl`` was short by the difference on every card that prints one.
    ``trade_costs`` is the one rule: the entry leg's rate comes from the row's
    own ``order_type``, and an absent one is taker, which is what this
    function already did for every row.

    A FEE IS A FRACTION OF A NOTIONAL. That sentence was already the comment
    over this arithmetic when it lived inline in `_cmd_open_positions`, and the
    line under it took the fraction of ``size_usd``:

        entry_fee    = size_usd      * (comm_pct / 100.0)
        exit_fee     = exit_notional * (comm_pct / 100.0)
        funding_paid = size_usd      * (0.01 / 100.0) * (hold_h / 8.0)

    ``size_usd`` on the live branch is ``cost`` — the MARGIN — while
    ``exit_notional`` one line below is the real notional. So the two halves of
    a single round trip were computed on bases a factor of ``leverage`` apart,
    three lines apart, under a comment naming the right one; at 20x the entry
    fee and the funding came out at a twentieth of what was paid, and both feed
    the ``net_pnl`` the detail card prints.

    Extracted because a fix that lands only inline is a fix nothing can drive.
    The block sat in a 400-line async handler behind a Telegram update, so the
    only available check was a grep for the expression — and a grep cannot tell
    which quantity a name holds, which is the entire defect.

    Every value is None-able and they fail INDEPENDENTLY: a position whose mark
    cannot be read still has a knowable entry fee. Zero is never substituted —
    ``$0.00 fees`` reads as a free position, and no position is free.
    """
    entry = pos.get("entry")
    current = pos.get("current")
    qty = pos.get("quantity")
    hold_h = pos.get("hold_hours")

    # `entry` is written as `pos.get("entry", 0)` by both row builders, so 0 is
    # its ABSENT value here, not a price. A positive test is the one that means
    # "we have it"; `is not None` passes on the absent case and yields a
    # notional of 0, which prints as the free position above.
    def _notional(price: object) -> Optional[float]:
        try:
            p = float(price)  # type: ignore[arg-type]
            q = float(qty)    # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None
        if p != p or q != q:          # NaN
            return None
        return p * q if p > 0 and q > 0 else None

    entry_notional = pos.get("notional_usd") or _notional(entry)
    # The EXIT leg is charged on the exit price. Falling back to the entry
    # notional is an approximation and is marked as one rather than presented
    # as a reading of the current book.
    exit_notional = _notional(current) or entry_notional

    if not entry_notional or not exit_notional:
        return {"entry_fee": None, "exit_fee": None,
                "total_fees": None, "funding_paid": None}

    entry_fee = fee_usd(entry_notional, entry_rate_pct(pos.get("order_type")))
    exit_fee = fee_usd(exit_notional, exit_rate_pct())
    # Funding is charged on the position held — notional — every 8 hours, and
    # is unknowable without an age. It is the one of the four that stays None
    # when the others are readable.
    funding_paid = (None if hold_h is None
                    else entry_notional * (0.01 / 100.0) * (float(hold_h) / 8.0))
    return {"entry_fee": entry_fee, "exit_fee": exit_fee,
            "total_fees": entry_fee + exit_fee, "funding_paid": funding_paid}


def level_status(price: object, order_id: object) -> str:
    """Where a stop or target is held: on the venue, by the bot, or nowhere.

    "bot-managed" says the level exists and the bot will close at it, and both
    position cards printed it for every level with no order id -- including a
    stop the record does not hold at all, which an adopted position carries as
    ``0.0``. That is a stop the card vouches for and nothing will act on.
    """
    if order_id:
        return "on exchange"
    if price_on_record(price) is not None:
        return "bot-managed"
    return "none on record"


def pnl_unread_cause(entry: Optional[float], mark: Optional[float],
                     leverage: Optional[float],
                     margin: Optional[float]) -> Optional[str]:
    """Which reading an open position's P&L is missing, or None when none is.

    The cards printed "price unavailable" for every P&L they could not show,
    including a position whose mark WAS read and whose margin the venue never
    stated. The remedy differs by cause, so the sentence names it. The order
    is the order the arithmetic needs them: a mark, an entry, a leverage for
    the percent, and a margin for the dollars.
    """
    if mark is None:
        return "price unavailable"
    if entry is None:
        return "entry unread"
    if leverage is None:
        return "leverage unread"
    if margin is None:
        return "margin unread"
    return None


def _hold_text(hold_h: Optional[float]) -> str:
    """A hold time, or empty for an age nobody recorded (the card prints its dash)."""
    if hold_h is None:
        return ""
    mins = int(hold_h * 60)
    return f"{mins}m" if mins < 60 else f"{mins // 60}h {mins % 60}m"


def live_position_card_data(pos: Any, mark: object, now: Any) -> dict:
    """What the /livepositions picture card prints for one open position.

    Built from the same readings /positions uses, because this card had its
    own and they were placeholders: ``rr`` read an attribute ``LivePosition``
    does not have (every card printed ``R:R 0.0x``), fees were the literal
    ``0.0`` and the net was the gross, the size was ``0`` when the margin was
    unread, and a stop the record holds was printed ``(0.0%)`` away whenever
    the mark could not be read. Every figure here is None when it cannot be
    read, and the renderer prints its own word for each.
    """
    from bot.core.live_executor import position_size_basis

    margin, notional = position_size_basis(pos)
    lev = position_leverage(getattr(pos, "leverage", None), margin, notional)
    entry = price_on_record(getattr(pos, "entry_price", None))
    cur = price_on_record(mark)
    direction = getattr(pos, "direction", "LONG")
    pnl_usd = pnl_pct = None
    if entry is not None and cur is not None:
        pnl_usd = _leveraged_pnl_usd(entry, cur, direction, margin, lev)
        pnl_pct = _leveraged_return_pct(entry, cur, direction, lev)
    opened = entered_at(pos)
    hold_h = ((now - opened).total_seconds() / 3600
              if opened is not None else None)
    fees = position_fee_estimate({
        "entry": entry, "current": cur,
        "quantity": getattr(pos, "quantity", None),
        "hold_hours": hold_h, "order_type": getattr(pos, "order_type", ""),
        "notional_usd": notional,
    })
    total, funding = fees["total_fees"], fees["funding_paid"]
    net = (None if pnl_usd is None or total is None or funding is None
           else pnl_usd - total - funding)
    sl = price_on_record(getattr(pos, "stop_loss", None))
    tp = price_on_record(getattr(pos, "take_profit", None))
    conf = confidence_on_entry(pos)
    return {
        "symbol": getattr(pos, "symbol", ""), "direction": direction,
        "opened_at": opened,
        "confidence": conf.value if conf else None,
        "confidence_basis": conf.basis if conf else None,
        "is_live": True, "entry": entry, "now": cur,
        "pnl_pct": pnl_pct, "pnl_usd": pnl_usd, "net_pnl": net,
        "fees": None if total is None or funding is None else total + funding,
        "pnl_unread": pnl_unread_cause(entry, cur, lev, margin),
        "size_usd": margin, "leverage": lev, "hold_time": _hold_text(hold_h),
        "rr": live_rr(cur, sl, tp),
        "sl": sl, "tp": tp,
        "sl_pct": (abs(cur - sl) / cur * 100
                   if cur is not None and sl is not None else None),
        "tp_pct": (abs(tp - cur) / cur * 100
                   if cur is not None and tp is not None else None),
        "sl_status": level_status(sl, getattr(pos, "sl_order_id", None)),
        "tp_status": level_status(tp, getattr(pos, "tp_order_id", None)),
    }


def live_pending_order_row(pos: Any, mark: object) -> dict:
    """One row of the /livepositions pending-orders card.

    A mark nobody read is None, never ``0.0``: the renderer compared the
    ``None`` a failed ticker read answers with ``> 0`` and raised, which
    discarded the positions picture already sent and sent the text readout
    after it.
    """
    entry = price_on_record(getattr(pos, "entry_price", None))
    cur = price_on_record(mark)
    qty = price_on_record(getattr(pos, "quantity", None))
    return {
        "sym": getattr(pos, "symbol", ""),
        "side": "BUY" if getattr(pos, "direction", "") == "LONG" else "SELL",
        "price": entry, "current_price": cur, "amount": qty, "type": "limit",
        "dist_pct": (abs(cur - entry) / entry * 100
                     if cur is not None and entry is not None else None),
        "oid": str(getattr(pos, "trade_id", "")),
    }


#: Telegram refuses a photo caption past 1024 characters and ``_send_photo``
#: cuts at that bound; the margin keeps an escaped entity off the edge.
_CAPTION_BUDGET = 1000


def _caption_with_time_exits(cap: str, positions: list, now: Any, lang: str,
                             marks: Optional[dict] = None) -> str:
    """``cap`` with one time-exit line per position, inside the caption bound.

    A line that does not fit is not cut and the rest are not skipped past it:
    the positions left out are COUNTED and the reader is told where to open
    them, because a list truncated in silence reads as the whole list.
    """
    marks = marks or {}
    lines = []
    for p in positions:
        sym = str(getattr(p, "symbol", "")).replace("/", "").replace(":USDT", "")
        text = position_time_exit_line(
            p, marks.get(getattr(p, "trade_id", None)), now,
            CONFIG.time_stop, CONFIG.strategy_types, lang=lang)
        lines.append(f"{html.escape(sym)} {html.escape(text)}")
    reserve = len(t("tx_more", lang, n=len(lines))) + 1
    out = cap
    for i, line in enumerate(lines):
        rest = len(lines) - i
        fits_all = len(out) + 1 + len(line) <= _CAPTION_BUDGET and rest == 1
        if not fits_all and len(out) + 1 + len(line) + reserve > _CAPTION_BUDGET:
            return out + "\n" + html.escape(t("tx_more", lang, n=rest))
        out += "\n" + line
    return out


def pending_order_card(po: dict) -> str:
    """One resting limit order, as the card a person reads before cancelling it.

    EXTRACTED BECAUSE A CARD BUILT INLINE IS A CARD NOTHING CAN DRIVE. It sat
    in a 400-line async handler behind a Telegram update, so the only
    available check was a grep -- and the defect this slice is about is not a
    spelling, it is which quantity a figure holds. Live on 2026-09-17 this
    card said, four lines apart::

        R:R at fill: 3.1
        Est. fees: $0.2030 (entry + exit)

    The ratio had no fee term, and the fee was not the fee: both legs were
    charged ``commission_pct`` (the TAKER rate) although a resting limit
    order is a MAKER entry by construction, so this card now says $0.1354 --
    exactly 1.5x less, because 0.12% is 1.5x 0.08%. Net of what is really
    charged, that 3.13 is 1.88.

    Pure: every value comes off the row, and the Cancel button stays with the
    handler that knows who may press it.
    """
    pair = po.get("pair", "N/A")
    direction = po.get("direction", "LONG")
    limit_price = po.get("entry", 0)
    current = po.get("current", limit_price)
    sl = po.get("sl", 0)
    tp = po.get("tp", 0)
    size_usd = po.get("size_usd", 0)
    notional_usd = po.get("notional_usd", size_usd)
    leverage = po.get("leverage", 1)
    hold_h = po.get("hold_hours", 0)
    quantity = po.get("quantity", 0)
    order_type = po.get("order_type", "")
    sl_order = po.get("sl_order", "")
    tp_order = po.get("tp_order", "")

    _sl_px = price_on_record(sl)
    _tp_px = price_on_record(tp)
    _fill_px = price_on_record(limit_price)
    _now_px = price_on_record(current)

    # ── WILL IT FILL, AND INTO WHAT ──
    # Two facts on one line, and it carried neither. It was
    #
    #     if limit_price > 0 and current > 0: dist_pct = ...
    #     fill_hint = "⬇️" if current > limit_price else "✅"
    #
    # over a `current` the row builder publishes as **None** whenever the mark
    # could not be read -- so `None > 0` RAISED, and the pending loop has no
    # try/except, which deletes the whole PENDING ORDERS listing on the
    # command an operator runs because they do not know what is out there.
    # (`status_position_row`'s `Exposure:` was this exact shape.) Had it not
    # raised, a `0` mark took the else arm and printed ✅ READY beside
    # `+0.00% to fill` for a price nobody read.
    #
    # And ✅ is a claim about the FILL, never about what the fill opens. With
    # the mark already at or through the planned STOP, this order fills into a
    # position that is stopped out on arrival -- which on the live ARBUSDT
    # order of 2026-09-17 is the thing the reader most needed and the most
    # reassuring glyph on the card said nothing about.
    _breached = False
    if _now_px is None or _fill_px is None:
        fill_line = "<i>current price unread</i>"
    else:
        _ready = _now_px <= _fill_px if direction == "LONG" else _now_px >= _fill_px
        if _sl_px is not None:
            _breached = (_now_px <= _sl_px if direction == "LONG"
                         else _now_px >= _sl_px)
        _glyph = ("\u26a0\ufe0f" if _breached else "\u2705" if _ready
                  else "\u2b07\ufe0f" if direction == "LONG" else "\u2b06\ufe0f")
        _dist = (_now_px - _fill_px) / _now_px * 100
        fill_line = (f"<code>${_now_px:,.4f}</code>  {_glyph} "
                     f"{_dist:+.2f}% to fill")
    sl_dist_pct = (abs(_fill_px - _sl_px) / _fill_px * 100
                   if _sl_px is not None and _fill_px else None)
    tp_dist_pct = (abs(_tp_px - _fill_px) / _fill_px * 100
                   if _tp_px is not None and _fill_px else None)

    # R:R at fill, through the one reading. This card OMITTED the
    # row when the ratio came out 0, which is three facts wearing
    # one silence -- no stop planned, no target planned, and a
    # limit sitting on its own target.
    rr_at_fill = live_rr(limit_price, sl, tp)
    # AND THE RATIO THE READER ACTS ON IS THE ONE NET OF FEES.
    # This card printed `R:R at fill: 3.1` and, two lines under
    # it, `Est. fees $0.2030` -- and the second number was not in
    # the first. On the live ARB/USDT order of 2026-09-17 (a LONG
    # limit, stop 0.18% below, target 0.58% above) the round trip
    # is 43% of the distance to the stop, so the 3.13 is 1.88 once
    # the venue has been paid.
    costed = net_reward_risk(limit_price, sl, tp,
                             order_type=order_type)

    # Fee estimate — fees are charged on notional, not margin, and
    # THE TWO LEGS ARE NOT THE SAME RATE. Both took
    # `commission_pct` (the taker rate) although a resting limit
    # order is a MAKER entry by construction: $0.2030 printed
    # where the venue charges $0.1354 -- 1.5x, on the one figure
    # this card exists to quote.
    entry_notional = notional_usd if notional_usd > 0 else (limit_price * quantity if quantity else size_usd * leverage)
    entry_fee = fee_usd(entry_notional, entry_rate_pct(order_type))
    exit_notional = entry_notional  # assume same notional on exit
    exit_fee = fee_usd(exit_notional, exit_rate_pct())
    total_fees = entry_fee + exit_fee

    d_icon = "\U0001f7e2" if direction == "LONG" else "\U0001f534"
    dir_label = "LONG" if direction == "LONG" else "SHORT"

    # Age display
    if hold_h < 1:
        age_str = f"{hold_h * 60:.0f}m"
    elif hold_h < 24:
        age_str = f"{hold_h:.1f}h"
    else:
        age_str = f"{hold_h / 24:.1f}d"

    sl_tag = "on exchange" if sl_order == "exchange" else "bot-managed"
    tp_tag = "on exchange" if tp_order == "exchange" else "bot-managed"
    strategy_type = po.get("strategy_type", "swing").upper()

    lines = [
        f"{d_icon} <b>{html.escape(pair)} {dir_label}</b> \u2014 Limit Order \u2022 {strategy_type}",
        "",
        f"\U0001f4cd <b>Limit Price:</b> <code>${limit_price:,.4f}</code>",
        f"\U0001f4b2 <b>Current:</b>    {fill_line}",
        "",
        # An adopted resting order records no margin and a leverage of 0,
        # which the row builder publishes as None: `{None:.0f}` raised here and
        # the pending loop has no try, so every order after it went unshown.
        "\U0001f4b0 <b>Size:</b> "
        + ("<i>margin unread</i>" if size_usd is None
           else f"<code>${size_usd:,.2f}</code> margin")
        + " | "
        + ("<i>leverage unread</i>" if leverage is None
           else f"<b>{leverage:.0f}x</b> leverage"),
    ]
    if quantity > 0:
        lines.append(f"   Qty: <code>{quantity:.4f}</code> contracts")

    lines.append("")

    # NAMED, NOT OMITTED. A limit order with no stop planned is
    # the row a reader most needs on this card, and dropping it
    # is indistinguishable from a card that shows no stops at all.
    _sl_dist = f"  ({sl_dist_pct:.2f}% from entry) [{sl_tag}]" if sl_dist_pct is not None else ""
    _tp_dist = f"  ({tp_dist_pct:.2f}% from entry) [{tp_tag}]" if tp_dist_pct is not None else ""
    lines.append(
        f"\U0001f6d1 <b>SL:</b> {format_level(_sl_px, '$', 4)}{_sl_dist}")
    lines.append(
        f"\U0001f3af <b>TP:</b> {format_level(_tp_px, '$', 4)}{_tp_dist}")
    # BOTH RATIOS, ALWAYS, so the gap between them needs no
    # threshold to be visible and no second sentence to explain
    # it. `format_rr`'s dash is the honest answer for a leg that
    # could not be read AND for a target that does not clear the
    # round trip -- so when the net one is a dash the fee line
    # below says which, rather than this row guessing.
    _rr_net = None if costed is None or costed.net is None else costed.net
    lines.append(
        f"\u2696\ufe0f <b>R:R at fill:</b> {format_rr(_rr_net, '', 2)}"
        f" after fees  ({format_rr(rr_at_fill, '', 2)} on price)")
    if _breached:
        lines.append(
            "   \u26a0\ufe0f The mark is already past the planned stop \u2014 "
            "this order would fill into a position that is stopped out on "
            "arrival.")

    lines.append("")
    lines.append(
        f"\U0001f4b8 <b>Est. fees:</b> ${total_fees:.4f} "
        f"({entry_rate_pct(order_type):g}% in + "
        f"{exit_rate_pct():g}% out)")
    if costed is not None and costed.fee_losing:
        lines.append(
            "   \u26a0\ufe0f The target does not clear that round "
            "trip: filling this order and hitting the target is a "
            "loss.")
    elif costed is not None:
        lines.append(
            f"   Fees are {costed.cost_over_stop:.0%} of the "
            "distance to the stop.")
    lines.append(f"\u23f3 <b>Waiting:</b> {age_str}")
    return "\n".join(lines)


def _paper_held(enabled: bool, cls: str) -> str:
    """`/paper`'s sentence for a switch that is in force and not on disk."""
    if enabled:
        now = ("your confirmed trades are <b>SIMULATED</b> for this bot process "
               "only")
        later = ("after the next restart they execute <b>LIVE</b> again unless "
                 "<code>/paper on</code> is run again once the disk is writable")
    else:
        now = ("your confirmed trades execute <b>LIVE</b> (real orders) for this "
               "bot process")
        later = ("after the next restart they are simulated again unless "
                 "<code>/paper off</code> is run again once the disk is writable")
    return (f"\u26a0\ufe0f <b>PAPER mode {'ON' if enabled else 'OFF'} — NOT SAVED</b>\n\n"
            f"The setting could not be written ({cls}), so {now}; {later}.")



def _r4(v: Optional[float]) -> Optional[float]:
    """round(v, 4), with an absence kept an absence."""
    return None if v is None else round(v, 4)



#: What a member reads when a Telegram command would steer live trading. The
#: website's controls route says the same thing (app/routes/controls.js).
LIVE_CONTROL_REFUSAL = (
    "🔒 Blocked by your rule: live trading is admin-only, so your "
    "account paper trades and nothing was changed.")


def live_control_refusal(engine, tg_id: str) -> Optional[str]:
    """The refusal for a command that steers live trading (``/venues`` with a
    selection, ``/paper off``), or None when the caller may.

    Asked of `live_admin_only.refuses` over the engine's reading
    (`RuneClawEngine.live_admin_only_refuses`): the one fail-closed answer the
    control pull and the web live gate also ask, and the reading a member's
    confirm is a paper fill by. With no engine to ask, LIVE_ADMIN_ONLY alone
    decides.
    """
    from bot.utils import live_admin_only
    if live_admin_only.refuses(live_admin_only.reading_of(engine), tg_id):
        return LIVE_CONTROL_REFUSAL
    return None


def paper_mode_reason(engine, tg_id: str) -> Optional[str]:
    """Why this caller's confirms are paper because of the bot's mode, as the
    card says it, or None when the mode does not make them paper.

    Two readings, both from the bot's state rather than the caller's switch:
    live turned off (`/golive OFF`), and a non-operator on a live bot under
    LIVE_ADMIN_ONLY. Each is asked of `engine.confirm_is_practice`, the one
    reading, so the card cannot say paper over a confirm that places live.
    A suspension that cannot be read is turned off (fail closed).
    """
    from bot.config import RUNTIME
    fn = getattr(engine, "confirm_is_practice", None)
    if not callable(fn):
        return None
    try:
        practice = fn(tg_id) is True
    except Exception:
        return None
    if not practice:
        return None
    try:
        turned_off = bool(RUNTIME.live_suspended)
    except Exception:
        turned_off = True
    where = ("Open paper positions: <code>/positions</code> · balance and "
             "history: <code>/portfolio</code>.")
    if turned_off:
        owner = getattr(engine, "_unattended_paper_owner", None)
        try:
            own = callable(owner) and owner() == str(tg_id)
        except Exception:
            own = False
        return ("📝 <b>Your confirms are paper.</b> Live trading is turned off "
                "(<code>/golive OFF</code>), so every confirm you tap opens on your "
                "paper book and nothing reaches an exchange."
                + (" The bot's own confirms open there too." if own else "")
                + "\n" + where)
    if getattr(CONFIG, "live_admin_only", True) and CONFIG.is_live():
        return ("📝 <b>Your confirms are paper.</b> Live trading on this bot is "
                "for admins only, so every confirm you tap opens on your own "
                "paper book and nothing reaches an exchange.\n" + where)
    return None

class TradingCommands:
    """Open, close, list and stop. Host contract below; methods after."""

    if TYPE_CHECKING:
        # Provided by TelegramHandler, and ONLY declared here — declarations,
        # never bodies; tests/test_handler_mixins.py checks every name against
        # what the handler really defines.
        engine: RuneClawEngine
        registry: SkillRegistry
        users: UserStore
        _signal_card_fn: Optional[Callable[..., Awaitable[None]]]

        async def _send(self, update: Update, text: str,
                        reply_markup=None, edit: bool = False) -> None: ...

        async def _reply(self, update: Update, text: str, reply_markup=None) -> None: ...

        async def _send_photo(self, update: Update, png: bytes, caption: str,
                              reply_markup=None) -> bool: ...

        async def _guard(self, update: Update, command: str = "", ctx=None) -> bool: ...

        async def _refuse_shared_control(self, update: Update, command: str) -> None: ...

        def _get_tg_id(self, update: Update) -> str: ...

        def _lang(self, update: Update) -> str: ...

        def _is_operator(self, update: Update) -> bool: ...

        def _control_scope(self, update: Update): ...

        def _caller_executor(self, update: Update): ...

    @guard("mystrategy")
    async def _cmd_mystrategy(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/mystrategy — choose which strategy preset YOUR confirms run through.

        ``/mystrategy`` shows the catalogue and your current selection;
        ``/mystrategy <name>`` pins a preset (aliases work: dip, momentum,
        scalp); ``/mystrategy off`` clears it. The selection is a TIGHTEN-ONLY
        veto on trades you confirm: it can refuse an idea that breaks your
        strategy's rules, it never creates trades and never touches the
        operator's global stance. Confirm-time enforces the symbols list and
        the confidence floor; RSI/regime/volume gates apply in the scan
        (where those facts exist) — stated, never silently claimed.
        """
        from bot.core import user_strategy_store as _store
        from bot.skills.skill_registry import RunStrategySkill as _RS
        _tg_id = self._get_tg_id(update)
        args = [a.lower() for a in (ctx.args or [])]
        if args[:1] in (["off"], ["clear"], ["reset"]):
            # A clear that could not read the file, or whose write did not
            # land, left the selection armed. "Nothing to clear" over either
            # is a false answer about a veto that is still on disk.
            try:
                _cleared = _store.clear(_tg_id)
            except _store.StoreUnreadable:
                await self._reply(update, _store.UNREAD_SENTENCE)
                return
            except OSError:
                await self._reply(update,
                    "⚠️ Your strategy could not be cleared — the write "
                    "did not land. It is still set; try again.")
                return
            if _cleared:
                await self._reply(update,
                    "\U0001f513 Strategy cleared — your confirms are ungated again.")
            else:
                await self._reply(update, "No strategy was set — nothing to clear.")
            return
        if args:
            _raw = " ".join(args)
            # The one resolver the web gate uses: key, alias or slug, and a
            # renamed preset's old name ("safe scalper") reaches its new key.
            _key = _RS._resolve(_raw)
            from bot.core.strategy_gate import arm_refusal, not_run_live
            if _key is None or _key not in _RS.PRESETS:
                _names = " · ".join(sorted(k for k in _RS.PRESETS
                                           if not not_run_live(_RS.PRESETS[k])))
                await self._reply(update,
                    f"Unknown strategy \u2014 pick one of: {_names} (or /mystrategy off).")
                return
            _refused = arm_refusal(_key, _RS.PRESETS[_key])
            if _refused:
                await self._reply(update, "\u26aa " + html.escape(_refused))
                return
            try:
                _stored = _store.set_pref(_tg_id, _key, _RS.PRESETS.keys())
            except _store.StoreUnreadable:
                await self._reply(update, _store.UNREAD_SENTENCE)
                return
            if _stored is None:
                await self._reply(update,
                    "Could not save the selection \u2014 nothing changed. Try again.")
                return
            _cfg = _RS.PRESETS[_key]
            # The split the confirm gate enforces (describe_gates), not a
            # copy of it: a copy missed the side rule and RSI floor that
            # Dip Sniper, Momentum Hunter and Scalper carry.
            from bot.core.strategy_gate import backtest_gates, describe_gates, gate_words
            _enf, _scan = describe_gates(_cfg)
            _bt = backtest_gates(_cfg)
            _lines = [
                f"{_cfg.get('icon', '')} <b>{html.escape(_cfg.get('label', _key))}</b> "
                "is now YOUR strategy.",
                "Trades you confirm that break its confirm-time rules will be refused "
                "(tighten-only \u2014 it never places trades).",
                ("Enforced at confirm: " + ", ".join(gate_words(_cfg, g) for g in _enf))
                if _enf
                else "This preset carries no confirm-time gate \u2014 it filters in the scan only.",
            ]
            if _scan:
                _lines.append("Applied when /run scans (not at confirm): "
                              + ", ".join(gate_words(_cfg, g) for g in _scan) + ".")
            if _bt:
                _lines.append("Checked in the backtest only (not by /run, not at confirm): "
                              + ", ".join(gate_words(_cfg, g) for g in _bt) + ".")
            _lines.append("/mystrategy off clears it any time \u2014 revocable is the point.")
            await self._reply(update, "\n".join(_lines))
            return
        try:
            _cur = _store.get(_tg_id)
            _unread = False
        except _store.StoreUnreadable:
            _cur, _unread = None, True
        from bot.core.strategy_gate import not_run_live
        _lines = ["\u2694\ufe0f <b>Your bot, your strategy</b>"]
        _unrun: list[str] = []
        for _k in sorted(_RS.PRESETS):
            _c = _RS.PRESETS[_k]
            _mark = " \u2b05 <b>yours</b>" if _k == _cur else ""
            if not_run_live(_c):
                # No command for a preset that cannot be armed: a listed
                # command is a claim that it works.
                _unrun.append(html.escape(_c.get("label", _k)) + _mark)
                continue
            _lines.append(f"{_c.get('icon', '')} <code>/mystrategy {html.escape(_k)}</code> "
                          f"\u2014 {html.escape(_c.get('desc', ''))}{_mark}")
        if _unrun:
            _lines.append("Not run by the live bot, so not armable: " + ", ".join(_unrun) + ".")
        if _unread:
            # Not "none selected": nobody read the file to say so.
            _lines.append("\n" + _store.UNREAD_SENTENCE)
        else:
            _lines.append("" if _cur else "\nNone selected \u2014 your confirms run ungated.")
        _lines.append("A selection is a tighten-only veto on YOUR confirms; "
                      "the operator loop keeps its own stance. /mystrategy off clears.")
        await self._reply(update, "\n".join(x for x in _lines if x))

    @guard("trade")
    async def _cmd_venues(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/venues — choose which of your connected venues actually trade.

        ``/venues`` shows the current state; ``/venues bitget bybit`` sets the
        selection; ``/venues none`` returns to a single venue.

        DELIBERATELY THIN. Everything a reader could be misled by lives in
        ``bot/formatters/venue_card.py`` where a test can plant state and read
        the card back — the seam #999 is about. This method's only job is to
        gather facts and pass a refusal through verbatim.
        """
        import asyncio as _aio

        from bot.core.exchange_credentials import get_credential_store
        from bot.core.venue_selection import ENFORCE_IMPLEMENTED, get_venue_selection_store, routing_decision
        from bot.formatters.venue_card import venue_card

        tg_id = self._get_tg_id(update)
        store = get_venue_selection_store()
        creds = get_credential_store()

        def _connected(uid):
            return creds.list_venues(uid)

        def _open_on(uid, venue):
            """Open positions on ONE venue, or raise.

            RAISING is the point. `set_selection` treats an exception as
            "could not check" and refuses the deselect; returning 0 on failure
            would read as "there are none" and strand real positions.
            """
            # With per-user live off the bot places nothing on this user's
            # own accounts, so there is no bot-managed position there to
            # strand. `_executor_for` answers the OPERATOR's executor in that
            # state, and counting it refused a deselect over positions on
            # somebody else's account.
            if not getattr(CONFIG, "per_user_live_enabled", False):
                return 0
            ex = self.engine._executor_for(uid, venue)
            if ex is None:
                # No executor for this venue: its keys are gone or will not
                # decrypt. That is "none" only if no saved book holds a
                # position there; otherwise nobody can say how many.
                from bot.core.live_executor import saved_book_holds_positions
                from bot.core.venue_key import executor_state_dir
                if saved_book_holds_positions(uid, executor_state_dir(venue)):
                    raise RuntimeError(
                        f"{venue} holds a saved book this bot cannot open")
                return 0
            return len(getattr(ex, "open_positions", None) or [])

        args = [a.strip().lower() for a in (ctx.args or []) if a.strip()]
        if args:
            # Choosing venues routes live orders: an admin's, under
            # LIVE_ADMIN_ONLY, as POST /api/controls/venues is. Reading the
            # selection (no arguments) stays open.
            _refused = live_control_refusal(getattr(self, "engine", None), tg_id)
            if _refused is not None:
                await self._send(update, _refused)
                return
            wanted = [] if args[0] in ("none", "off", "clear", "single") else args
            ok, why = await _aio.to_thread(
                store.set_selection, tg_id, wanted,
                connected=_connected, open_positions=_open_on)
            if not ok:
                # Verbatim. The store's refusals already name the venue and the
                # count; rewording them here would be a second place for the
                # reason to drift from the rule that produced it.
                await self._send(update, f"\U0001f534 <b>Not changed</b> — {why}")
                return

        try:
            rd = routing_decision(tg_id, connected=_connected)
            conn = _connected(tg_id)
        except Exception as exc:
            system_log.warning("/venues state read failed for %s: %s", tg_id, exc)
            await self._send(update,
                "\U0001f534 Could not read your venue setup just now. Nothing "
                "was changed. Try again in a moment.")
            return

        pos = {}
        for v in (rd.get("venues") or ()):
            try:
                pos[v] = _open_on(tg_id, v)
            except Exception:
                # Omitted rather than zeroed: an unreadable count must not
                # print as "0 open" beside a venue that may hold positions.
                pass

        try:
            selected = store.raw_selection(tg_id)
        except Exception:
            selected = None     # the card says it could not be read
        await self._send(update, venue_card(
            connected=conn, selected=selected,
            dropped=rd.get("dropped") or (), mode=rd.get("mode") or "off",
            enforce_available=ENFORCE_IMPLEMENTED, positions=pos))

    @guard("portfolio")
    async def _cmd_livepositions(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/livepositions — show live positions and pending orders separately."""
        # Per-user isolation: route through the CALLER's executor so a user
        # only ever sees their own account's positions (resolves to the
        # shared operator executor when PER_USER_LIVE_ENABLED is off --
        # byte-identical default). Mirrors _cmd_open_positions / the pos_close
        # button callback, which already do this.
        executor = self._caller_executor(update)
        if executor is None:
            await self._send(update,
                "\U0001f512 <b>Access denied</b>\n\n"
                "No linked exchange account for this user.")
            return
        positions = executor._positions
        filled_pos = [p for p in positions.values() if p.status == "open"]
        pending_pos = [p for p in positions.values() if p.status == "pending_fill"]

        # ── Visual card path (position cards + pending-orders card). Best-effort:
        #    any failure falls through to the rich text readout below. ──
        if await self._render_livepositions_cards(update, filled_pos, pending_pos, executor):
            return

        # Current prices, in the venue's own spelling (`last_price`). A mark
        # that could not be read is None, which every row below prints as
        # unread; the recorded spelling read the SPOT book on Bitget and no
        # market at all on Hyperliquid.
        current_prices: dict = {}
        for p in filled_pos + pending_pos:
            if p.symbol not in current_prices:
                try:
                    current_prices[p.symbol] = await executor.last_price(p.symbol)
                except Exception:
                    current_prices[p.symbol] = None

        # Best-effort: liquidation price + margin mode per symbol (read-only,
        # one guarded fetch — never blocks the card if it fails).
        ex_pos_map: dict = {}
        if filled_pos:
            try:
                exchange = await executor._get_exchange()
                _ex_positions = await exchange.fetch_positions(
                    params={"productType": "USDT-FUTURES"})
                for _ep in (_ex_positions or []):
                    if isinstance(_ep, dict) and _ep.get("symbol"):
                        ex_pos_map[_ep["symbol"]] = _ep
            except Exception:
                pass

        # Best-effort: ROLLING ATR per active symbol (Wilder, 1h candles) so the
        # trail-read threshold drifts tick-for-tick like the Playbook instead of
        # using the static atr_at_entry. Guarded — falls back to atr_at_entry.
        # Window matches the Playbook EXACTLY: kline_interval '1h', atr_period 14,
        # Wilder smoothing, limit = max(period + 5, 30) = 30 candles, so the ATR
        # number on the card equals the Playbook's _wilder_atr(bars, 14).
        _ATR_PERIOD = 14
        _ATR_LIMIT = max(_ATR_PERIOD + 5, 30)
        rolling_atr: dict = {}
        if filled_pos:
            try:
                exchange = await executor._get_exchange()
                from bot.core import position_telemetry as _pt
                for _p in filled_pos:
                    if _p.symbol in rolling_atr:
                        continue
                    try:
                        _ohlcv = drop_forming_candle(await exchange.fetch_ohlcv(
                            _p.symbol, timeframe="1h", limit=_ATR_LIMIT), "1h")
                        if _ohlcv and len(_ohlcv) > 2:
                            _h = [float(c[2]) for c in _ohlcv]
                            _lo = [float(c[3]) for c in _ohlcv]
                            _cl = [float(c[4]) for c in _ohlcv]
                            _a = _pt.atr_from_candles(_h, _lo, _cl, period=_ATR_PERIOD)
                            if _a > 0:
                                rolling_atr[_p.symbol] = _a
                    except Exception:
                        pass
            except Exception:
                pass

        # Fallback: check exchange directly if no local positions at all
        if not filled_pos and not pending_pos:
            try:
                exchange = await executor._get_exchange()
                ex_positions = await exchange.fetch_positions(
                    params={"productType": "USDT-FUTURES"})
                ex_open = [p for p in (ex_positions or [])
                           if isinstance(p, dict) and float(p.get("contracts") or 0) > 0]
                if ex_open:
                    SEP = "\u2500" * 16
                    lines = [f"\U0001f4ca <b>LIVE POSITIONS</b> (from exchange)\n{SEP}\n"]
                    # One pure row per position; absent fields are dashes.
                    from bot.formatters.orphan_position import exchange_position_lines
                    for p in ex_open:
                        lines.append(exchange_position_lines(p))
                    lines.append("\n<i>\u26a0\ufe0f Showing exchange data \u2014 local tracking out of sync</i>")
                    await self._send(update, "\n".join(lines))
                    return
            except Exception:
                pass

        if not filled_pos and not pending_pos:
            await self._send(update, "\U0001f4ad No live positions or pending orders.")
            return

        SEP = "\u2500" * 16
        lines: list = []

        # ── Section 1: Active (filled) positions ──
        if filled_pos:
            lines.append(f"\U0001f4c8 <b>ACTIVE POSITIONS ({len(filled_pos)})</b>\n{SEP}\n")
            for p in filled_pos:
                dir_icon = "\U0001f7e2" if p.direction == "LONG" else "\U0001f534"
                sym_display = p.symbol.replace("/", "").replace(":USDT", "")
                sl_str = f"${p.stop_loss:,.4f}" if p.stop_loss > 0 else "\u26a0\ufe0f NOT SET"
                tp_str = (f"${p.take_profit:,.4f}{html.escape(take_profit_note(p))}"
                          if p.take_profit > 0 else "\u26a0\ufe0f NOT SET")
                # `getattr(p, 'leverage', 10)` INVENTED A TEN. It was printed
                # as fact on the row ("LONG BTC 10x") and multiplied into the
                # percent below, so a record that never carried a leverage
                # showed a tenfold return beside a confident multiple.
                # Defaults of None, not 0: `getattr(p, 'cost_usd', 0)` is the
                # absent-field-is-zero shape, and `position_leverage` already
                # reads None/0/negative as "not recorded".
                _margin = getattr(p, 'cost_usd', None)
                _qty = getattr(p, 'quantity', None)
                _notional = (p.entry_price * _qty
                             if p.entry_price > 0 and isinstance(_qty, (int, float))
                             and _qty > 0 else None)
                lev = position_leverage(getattr(p, 'leverage', None), _margin, _notional)
                lev_str = f" {lev:.0f}x" if lev else ""
                cost = _margin if isinstance(_margin, (int, float)) and _margin > 0 else 0

                # Calculate uPnL
                _mark = current_prices.get(p.symbol)
                cur = _mark if _mark is not None else 0.0  # read as `cur > 0` below
                upnl_str = ""
                pnl_pct_str = ""
                # AND THE DOLLAR HERE WAS UNLEVERAGED WHILE THE PERCENT WAS NOT.
                # `(cur - entry) / entry * cost` is the price move on the
                # MARGIN — the exact pairing `_leveraged_pnl_usd` was written
                # to end ("a leveraged % can never sit beside an unleveraged $
                # again"), still live in this list builder because the fix was
                # applied to the card paths and this row was not one of them.
                # A 20x position showed a +2.0% beside a $0.05 that belonged
                # to a +0.1% move.
                if cur > 0 and p.entry_price > 0 and lev is not None:
                    upnl = _leveraged_pnl_usd(p.entry_price, cur, p.direction, cost, lev)
                    pnl_pct = _leveraged_return_pct(p.entry_price, cur, p.direction, lev)
                    if upnl is not None and pnl_pct is not None:
                        sign = "+" if upnl >= 0 else ""
                        upnl_str = (f"- uPnL: <code>{sign}${upnl:,.2f}</code> "
                                    f"({sign}{pnl_pct:.1f}%)\n")

                cur_str = f"- Current: <code>${cur:,.4f}</code>\n" if cur > 0 else ""

                # ── Read-only telemetry (matches the external Playbook readout) ──
                from bot.core import position_telemetry as _pt
                # Liquidation + margin mode (best-effort, from the exchange map).
                liq_line = ""
                _ep = ex_pos_map.get(p.symbol)
                if _ep and cur > 0:
                    _liq = _ep.get("liquidationPrice")
                    _mm = (_ep.get("marginMode") or _ep.get("marginType") or "").upper()
                    try:
                        _liqf = float(_liq) if _liq else None
                    except (TypeError, ValueError):
                        _liqf = None
                    if _liqf:
                        _ld = _pt.liq_distance_pct(cur, _liqf)
                        liq_line = (f"- Liq: <code>${_liqf:,.4f}</code>"
                                    + (f" ({_ld:.1f}% away)" if _ld is not None else "")
                                    + (f" | {_mm}" if _mm else "") + "\n")
                # Trail read (local — entry/SL/ATR + mark; never demands an order).
                # Prefer the rolling ATR (Playbook-style, drifts each tick); fall
                # back to atr_at_entry if the candle fetch was unavailable.
                trail_block = ""
                if cur > 0 and p.stop_loss > 0 and p.entry_price > 0:
                    _ts = getattr(p, "trailing_state", None)
                    _atr_val = rolling_atr.get(p.symbol) or (getattr(p, "atr_at_entry", 0.0) or 0.0)
                    _read = _pt.trail_read(
                        p.direction, p.entry_price, p.stop_loss, cur,
                        atr=_atr_val,
                        trailing_active=(_ts.get("trailing_active") if _ts else None))
                    trail_block = "\n".join(_pt.format_trail_read(_read)) + "\n"

                # What the clock can do to it, from the reading the exit code
                # takes (time_exits.py).
                from datetime import datetime as _dt
                from datetime import timezone as _tz
                _tx = position_time_exit_line(
                    p, cur if cur > 0 else None, _dt.now(_tz.utc),
                    CONFIG.time_stop, CONFIG.strategy_types, lang=self._lang(update))

                lines.append(
                    f"{dir_icon} <b>{p.direction} {sym_display}</b>{lev_str}\n"
                    f"- Entry: <code>${p.entry_price:,.4f}</code>\n"
                    f"{cur_str}"
                    f"- Size: <code>${cost:,.2f}</code> | Qty: <code>{p.quantity:.6f}</code>\n"
                    f"- SL: <code>{sl_str}</code>\n"
                    f"- TP: <code>{tp_str}</code>\n"
                    f"{liq_line}"
                    f"{upnl_str}"
                    f"{trail_block}"
                    f"- {html.escape(_tx)}\n"
                    f"- ID: <code>{p.trade_id}</code>\n"
                )

        # ── Section 2: Pending limit orders ──
        if pending_pos:
            if filled_pos:
                lines.append("")  # spacer
            lines.append(f"\u23f3 <b>PENDING ORDERS ({len(pending_pos)})</b>\n{SEP}\n")
            for p in pending_pos:
                dir_icon = "\U0001f7e2" if p.direction == "LONG" else "\U0001f534"
                sym_display = p.symbol.replace("/", "").replace(":USDT", "")
                sl_str = f"${p.stop_loss:,.4f}" if p.stop_loss > 0 else "\u26a0\ufe0f NOT SET"
                tp_str = (f"${p.take_profit:,.4f}{html.escape(take_profit_note(p))}"
                          if p.take_profit > 0 else "\u26a0\ufe0f NOT SET")
                # `getattr(p, 'leverage', 10)` INVENTED A TEN. It was printed
                # as fact on the row ("LONG BTC 10x") and multiplied into the
                # percent below, so a record that never carried a leverage
                # showed a tenfold return beside a confident multiple.
                # Defaults of None, not 0: `getattr(p, 'cost_usd', 0)` is the
                # absent-field-is-zero shape, and `position_leverage` already
                # reads None/0/negative as "not recorded".
                _margin = getattr(p, 'cost_usd', None)
                _qty = getattr(p, 'quantity', None)
                _notional = (p.entry_price * _qty
                             if p.entry_price > 0 and isinstance(_qty, (int, float))
                             and _qty > 0 else None)
                lev = position_leverage(getattr(p, 'leverage', None), _margin, _notional)
                lev_str = f" {lev:.0f}x" if lev else ""
                cost = _margin if isinstance(_margin, (int, float)) and _margin > 0 else 0

                # Distance to fill
                _mark = current_prices.get(p.symbol)
                cur = _mark if _mark is not None else 0.0  # read as `cur > 0` below
                dist_str = ""
                if cur > 0 and p.entry_price > 0:
                    dist_pct = abs(cur - p.entry_price) / p.entry_price * 100
                    dist_str = f" ({dist_pct:+.2f}% away)"

                # Time waiting + expiry countdown (the limit auto-cancels at the
                # 4h expiry \u2014 surface the countdown like the Playbook does).
                age_str = ""
                expiry_str = ""
                if hasattr(p, 'opened_at') and p.opened_at:
                    from datetime import datetime, timezone

                    from bot.config import CONFIG as _CFG
                    from bot.core import position_telemetry as _pt
                    now = datetime.now(timezone.utc)
                    delta = now - p.opened_at
                    mins = int(delta.total_seconds() // 60)
                    if mins < 60:
                        age_str = f"- Placed: <code>{mins}m ago</code>\n"
                    else:
                        hrs = mins // 60
                        age_str = f"- Placed: <code>{hrs}h {mins % 60}m ago</code>\n"
                    _rem = _pt.expiry_remaining_seconds(
                        p.opened_at.timestamp(),
                        _CFG.limit_orders.expire_seconds, now.timestamp())
                    expiry_str = f"- {_pt.format_expiry(_rem)}\n"

                cur_line = f"- Current: <code>${cur:,.4f}</code>{dist_str}\n" if cur > 0 else ""

                lines.append(
                    f"{dir_icon} <b>{p.direction} {sym_display}</b> \u2014 Limit Order\n"
                    f"- Limit: <code>${p.entry_price:,.4f}</code>\n"
                    f"{cur_line}"
                    f"- Size: <code>${cost:,.2f}</code>{' | Lev:' + lev_str if lev_str else ''}\n"
                    f"- SL: <code>{sl_str}</code>\n"
                    f"- TP: <code>{tp_str}</code>\n"
                    f"{age_str}"
                    f"{expiry_str}"
                    f"- ID: <code>{p.trade_id}</code>\n"
                )

        await self._send(update, "\n".join(lines))

    async def _render_livepositions_cards(self, update, filled_pos, pending_pos, executor) -> bool:
        """Render /livepositions as PNG cards: one position card per open position
        (composited into a single image) plus the pending-orders card.

        Best-effort and display-only: returns True if at least one card was sent;
        False (or on any error) lets the caller fall back to the text readout.

        executor: the CALLER's resolved executor (see _cmd_livepositions).
        REQUIRED. It used to default to the shared operator executor "for any
        other caller that hasn't been updated to resolve one" -- a door that
        hands a caller the operator's book by forgetting an argument, which is
        how the Details button's fallback came to show the operator's position
        to whoever tapped it. The one caller passes its own; a new caller has
        to decide whose book it is rendering.
        """
        if not filled_pos and not pending_pos:
            return False
        try:
            from datetime import datetime, timezone

            from bot.formatters.signal_card import render_orders_card, render_position_card
            from bot.skills.chart_renderer import _composite_pngs

            async def _last(sym):
                """Current price, or None when we could not read it.

                None, not 0.0. A zero here used to flow into the position
                card as pnl_pct=0.0, which renders "+0.00%" beside a green
                stripe — a position that may be well underwater presented as
                exactly break-even, in an image, about real money. Read in
                the venue's own spelling (`last_price`): the recorded one is
                Bitget's SPOT book and names nothing on Hyperliquid.
                """
                try:
                    return await executor.last_price(sym)
                except Exception:
                    return None

            now = datetime.now(timezone.utc)
            sent_any = False

            # ── Position cards (one per open position, composited) ──
            pos_pngs: list = []
            _marks: dict = {}
            for p in filled_pos:
                # No exchange client is the same fact as a failed ticker:
                # we do not know the current price (`_last` answers None).
                cur = await _last(p.symbol)
                _marks[p.trade_id] = cur
                # One reading of what the card prints, the one /positions'
                # figures come from; see `live_position_card_data` for what
                # this loop used to hand the renderer instead.
                png = render_position_card(live_position_card_data(p, cur, now))
                if png:
                    pos_pngs.append(png)
            if pos_pngs:
                combined = _composite_pngs(pos_pngs) if len(pos_pngs) > 1 else pos_pngs[0]
                # Surface WHY a stop is bot-managed (live incident follow-up):
                # the card shows the [bot-managed] label but not the venue's
                # rejection reason, so a persistent SL placement failure looked
                # like a design choice. Pull the recorded per-symbol reason.
                _why_lines = []
                for p in filled_pos:
                    if not getattr(p, "sl_order_id", None):
                        try:
                            _why = executor._last_sltp_reason(p.symbol)
                        except Exception:
                            _why = ""
                        # `venue_reason` escapes and truncates once. This
                        # said "venue said", which is false of most of what
                        # `_note_sltp_error` records -- the bot's own reading
                        # of a venue response, and a network exception that is
                        # nobody saying anything.
                        _safe = venue_reason(_why)
                        if _safe:
                            _sym_short = p.symbol.replace("/", "").replace(":USDT", "")
                            _held = level_status(
                                getattr(p, "stop_loss", None), None)
                            _why_lines.append(
                                f"⚠️ {html.escape(_sym_short)} SL {_held} — "
                                f"placement was refused: <code>{_safe}</code>")
                _cap = f"\U0001f4c8 <b>ACTIVE POSITIONS ({len(pos_pngs)})</b>"
                if _why_lines:
                    _cap += "\n" + "\n".join(_why_lines[:4])
                _cap = _caption_with_time_exits(
                    _cap, filled_pos, now, self._lang(update), _marks)
                if combined and await self._send_photo(update, combined, _cap):
                    sent_any = True

            # ── Pending limit orders card ──
            # Its own try: a failure here used to reach the outer handler,
            # which answered False over a positions picture already sent, so
            # the caller sent the text readout after it.
            if pending_pos:
                try:
                    order_rows = [
                        live_pending_order_row(
                            p, await _last(p.symbol))
                        for p in pending_pos]
                    opng = render_orders_card(
                        order_rows, timestamp=f"{now.strftime('%H:%M')} UTC",
                        source=order_source(executor))
                    if opng and await self._send_photo(
                            update, opng,
                            f"⏳ <b>PENDING ORDERS ({len(order_rows)})</b>"):
                        sent_any = True
                except Exception as exc:
                    system_log.warning(
                        "livepositions pending-orders card failed: %s",
                        type(exc).__name__)
                    if sent_any:
                        await self._send(
                            update,
                            f"⏳ {len(pending_pos)} pending order(s): the card "
                            "could not be drawn. /orders lists them.")

            return sent_any
        except Exception as exc:
            system_log.debug("livepositions card render failed: %s", exc)
            return False

    @guard("trade")
    async def _cmd_buy(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/buy — DISABLED (futures-only mode)."""
        await self._send(update,
            "\u274c <b>Spot trading is disabled</b>\n\n"
            f"RUNECLAW operates in <b>futures-only mode</b> (USDT-M perpetuals at "
            f"{_venue_leverage_now()}x leverage).\n\n"
            "The bot automatically opens positions via AI analysis. "
            "Use <code>/livepositions</code> to view open positions.")

    @guard("trade")
    async def _cmd_sell(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/sell — DISABLED (futures-only mode)."""
        await self._send(update,
            "\u274c <b>Spot trading is disabled</b>\n\n"
            f"RUNECLAW operates in <b>futures-only mode</b> (USDT-M perpetuals at "
            f"{_venue_leverage_now()}x leverage).\n\n"
            # The door a trader can actually open. This said /liveclose, which
            # is admin-only and closes with no confirmation — the same wrong
            # door the chat notice (chat_runtime.close_intent_notice) avoids.
            "To close a futures position, open it on <code>/positions</code> "
            "and tap <b>Close</b>.")

    @guard("trade")
    async def _cmd_paper_reset(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/paper_reset — re-baseline YOUR OWN practice book when it is flat.

        The way out of a paper drawdown lock (`bot/core/practice_reset.py`):
        a practice book that fell past the drawdown cap and then went flat
        refused every further practice confirm, and nothing its owner could
        do moved the high-water mark the gate measures from. This moves that
        mark to the current paper balance and closes a practice breaker that
        is open for drawdown.

        Guarded by `trade`, the permission a practice confirm needs, so
        whoever may open a paper trade may clear their own paper lock; it is
        not `/reset`, which stops and starts engines and stays the
        operator's. The book and the breaker are looked up by the caller's
        own id and by nothing they typed: arguments are ignored, so no
        spelling of this command reaches another person's book, a live
        engine or the shared one.
        """
        tg_id = self._get_tg_id(update)
        result = practice_reset.rebaseline(self.engine, tg_id)
        await self._send(update, practice_reset.card_text(result))

    @guard("portfolio")
    async def _cmd_paper(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/paper [on|off] — toggle risk-free PAPER practice mode for YOUR trades.

        When ON, your confirmed trades are simulated into your paper portfolio
        (full SL/TP monitoring, no real orders). Other users are unaffected.

        A self-admitted account is practice already: its confirms open on its
        own practice book whatever this switch or the flag says
        (`engine.confirm_is_practice`, the one reading). This command used to
        answer such an account from the flag and the opt-in alone — "not
        enabled", or "OFF — trades live" — a surface saying LIVE over a confirm
        that lands on the practice book. It reads the admission first now.
        """
        tg_id = self._get_tg_id(update)
        if self_admitted_paper_caller(self.users, tg_id):
            await self._send(update,
                "📝 <b>Your confirms are already practice.</b> This account was "
                "admitted on first contact, so every confirm opens on your own "
                "practice book and nothing reaches an exchange; <code>/paper</code> "
                "changes nothing for it. An admin's vouch is what moves an account "
                "to live trading.")
            return
        # Paper because of the bot's mode, not this switch: live turned off
        # (`/golive OFF`), or a member on a live bot where live is the
        # operator's alone. It answered "not enabled on this bot" here while
        # every confirm the caller tapped was opening on their paper book
        # (2026-10-18). `engine.confirm_is_practice` is the one reading.
        _why_paper = paper_mode_reason(getattr(self, "engine", None), tg_id)
        if _why_paper is not None:
            await self._send(update, _why_paper)
            return
        if not CONFIG.paper_sim_opt_in_enabled:
            await self._send(update,
                "📝 Paper practice mode is not enabled on this bot "
                "(<code>PAPER_SIM_OPT_IN_ENABLED</code> is off).")
            return
        action = (ctx.args[0].lower() if ctx.args else "status")
        if action in ("on", "enable", "start", "sim"):
            try:
                _saved = self.users.set_sim_opt_in(tg_id, True)
            except StoreWriteHeld as exc:
                await self._send(update, _paper_held(True, exc.detail))
                return
            if _saved:
                await self._send(update,
                    "📝 <b>PAPER mode ON</b> — your confirmed trades will be "
                    "<b>SIMULATED</b> (no real orders). Risk-free practice.\n"
                    "Switch back with <code>/paper off</code>.")
            else:
                await self._send(update, "⚠️ Could not enable paper mode (unknown user — use /start first).")
        elif action in ("off", "disable", "stop", "live"):
            # Leaving paper is an admin's under LIVE_ADMIN_ONLY, as it is on
            # the website (`paused: false`). On a live engine the paper reason
            # above already answered; on a paper engine this wrote the switch
            # and promised LIVE.
            _refused = live_control_refusal(getattr(self, "engine", None), tg_id)
            if _refused is not None:
                await self._send(update, _refused)
                return
            try:
                _saved = self.users.set_sim_opt_in(tg_id, False)
            except StoreWriteHeld as exc:
                # OFF means LIVE: a person told "something broke" over a
                # switch that is in force would confirm the next trade
                # believing it is still simulated.
                await self._send(update, _paper_held(False, exc.detail))
                return
            if _saved:
                await self._send(update,
                    "🔴 <b>PAPER mode OFF</b> — your confirmed trades will execute "
                    "<b>LIVE</b> (real orders), subject to your live-trading permission.")
            else:
                await self._send(update, "⚠️ Could not change paper mode (unknown user — use /start first).")
        else:
            on = self.users.sim_opt_in(tg_id)
            state = "🟢 ON — trades simulated" if on else "🔴 OFF — trades live"
            await self._send(update,
                f"📝 <b>PAPER practice mode: {state}</b>\n"
                f"<code>/paper on</code> — risk-free simulation  •  "
                f"<code>/paper off</code> — live trading")

    async def _cmd_trade(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Manual trade placement: /trade buy SOL 71.42 sl 70.05 tp 76.42 [margin 250]"""
        if not update.message:
            return
        # Audit F-12: route through the standard guard so /trade enforces the
        # allowlist (F-2), the `trade` role permission, and the 24h session
        # staleness check \u2014 the prior inline `authorized`-only check skipped all
        # three, letting any authorized user (incl. a viewer role) queue trades.
        if not await self._guard(update, "trade"):
            return
        tg_id = self._get_tg_id(update)
        uid = str(update.effective_user.id) if update.effective_user else ""
        lang = self._lang(update)  # i18n: resolve once for this command

        text = (update.message.text or "").strip()
        # Remove /trade prefix
        args = text.split(None, 1)
        if len(args) < 2:
            await self._send(update, f"\U0001f4dd {t('trade_help', lang)}")
            return

        body = args[1].strip()
        parsed = self._parse_manual_trade(body)
        if isinstance(parsed, str):
            await self._send(update, f"\u26a0\ufe0f {parsed}")
            return

        direction, symbol, entry, sl, tp, margin_usd = parsed
        display_pair = f"{symbol}/USDT"

        # Build + register TradeIdea via the shared helpers (same code path as
        # the web gateway)
        from bot.skills.manual_trade import build_manual_idea, register_manual_idea
        try:
            idea = build_manual_idea(direction, symbol, entry, sl, tp)
        except ValueError as e:
            await self._send(update, f"\u26a0\ufe0f {t('trade_invalid', lang, detail=_safe_exc_text(e))}")
            return

        register_manual_idea(self.engine, idea, margin_usd)

        # THE SECOND OPINION, ON THE CARD THAT PLACES THE ORDER. `/trade` --
        # the door the act-intent notice NAMES, and the door the free-text
        # grammar path delegates to -- rendered a Confirm button under
        # `trade_reduced_checks` ("Reduced risk checks for manual orders"), a
        # claim ABOUT checking with no statement of what was checked, while the
        # product's own deterministic reviewer was never asked. The review is
        # an ADDITION beside that line rather than a replacement for it: the
        # line is TRUE -- `_confirm_trade_inner`'s `is_manual` branch really
        # does skip the price-drift and stale-R:R checks -- and the block below
        # is what fills the silence it leaves.
        #
        # `review_ticket` is the ONE assembly the web's propose path and the
        # co-pilot endpoint also use, so the two surfaces cannot disagree about
        # one ticket. It answers None when the review could not be produced at
        # all, and `review_card_html` says so rather than printing nothing.
        from bot.core.copilot_context import review_ticket
        from bot.core.trade_copilot import review_card_html
        # `order_type` rides along because it decides which side of the book
        # the ENTRY leg is, and therefore what the round trip costs: a resting
        # limit entry is maker, a market entry is taker, and on a tight-stop
        # ticket that is the difference between a reward:risk of 1.88 and one
        # of 1.50. It is the idea's OWN field rather than a literal, so the
        # review prices the order this card is about to place.
        _review = await review_ticket(self.engine, tg_id, {
            "direction": direction, "symbol": symbol,
            "entry": entry, "sl": sl, "tp": tp, "margin": margin_usd,
            "order_type": getattr(idea, "order_type", None)})

        sl_dist = abs(entry - sl) / entry * 100
        tp_dist = abs(tp - entry) / entry * 100

        margin_text = f"${margin_usd:,.0f}" if margin_usd else t("trade_margin_auto", lang)

        card = (
            f"\U0001f4cb <b>{t('lbl_manual_trade', lang)} \u2014 {html.escape(display_pair)} {direction}</b>\n"
            f"{'━' * 30}\n"
            f"{t('entry', lang)}:  <code>${entry:,.4f}</code>\n"
            f"{t('lbl_sl', lang)}:     <code>${sl:,.4f}</code> ({sl_dist:.1f}%)\n"
            f"{t('lbl_tp', lang)}:     <code>${tp:,.4f}</code> (+{tp_dist:.1f}%)\n"
            f"{t('lbl_rr', lang)}:    {idea_rr_words(idea, places=2, suffix='', wrap=_code)}\n"
            f"{t('lbl_margin', lang)}: <code>{margin_text}</code>\n"
            f"{t('lbl_type', lang)}:   LIMIT\n"
            f"{'━' * 30}\n"
            f"{review_card_html(_review)}\n"
            f"{'━' * 30}\n"
            f"<i>{t('trade_reduced_checks', lang)}</i>"
        )
        # A hand-typed ticket was never analysed, so it carries the class
        # record alone (`idea_context_lines`): the line a person typing a stock
        # ticket most needs beside its Confirm.
        from bot.formatters.idea_context import idea_context_lines
        for _line in idea_context_lines(self.engine, uid, idea):
            card += f"\n{html.escape(_line)}"

        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("\u2705 " + t('confirm', lang), callback_data=f"confirm:{idea.id}:{uid}"),
             InlineKeyboardButton("\u274c " + t('cancel', lang), callback_data=f"reject:{idea.id}:{uid}")],
        ])

        await self._send(update, card, reply_markup=kb)
        audit(system_log, f"Manual trade created: {idea.id} {direction} {display_pair} entry={entry} sl={sl} tp={tp}",
              action="manual_trade_created", result="PENDING")

    @guard("trade")
    async def _cmd_arbpair(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/arbpair BASE [usd] — the delta-neutral funding pair for one coin,
        sized over the CALLER's own linked venues and priced against the fee
        bar: long the venue where funding is lowest, short where it is
        highest, one notional per leg at 1x, the round-trip fee on that size,
        the break-even hold at today's spread, and the paper record's verdict
        beside it. A PROPOSAL: this build places no pair orders, and the card
        says so. The radar (/fundingscan) names the direction and the tracker
        (/arb) scores the record; this is the first reading that asks which
        of the two venues this caller can actually put the legs on."""
        from bot.core.arb_tracker import arb_reading
        from bot.core.exchange_credentials import get_credential_store
        from bot.core.funding_arb import (
            format_pair_card,
            no_pair_card,
            parse_pair_args,
            propose_pair,
            read_leg_margin,
        )
        from bot.core.funding_radar import build_comparison

        parsed = parse_pair_args(list(ctx.args or []))
        if isinstance(parsed, str):
            await self._send(update, "\u26a0\ufe0f " + parsed)
            return
        base, requested = parsed
        await self._send(update, f"\u23f3 Reading {base} funding across venues\u2026")
        try:
            rows = await asyncio.to_thread(build_comparison, [base])
            row = next((r for r in rows if r.base == base), None)
            if row is None:
                await self._send(update, no_pair_card(base))
                return
            uid = self._get_tg_id(update)
            try:
                store = get_credential_store()
            except Exception as exc:
                # Both legs read `unavailable` off a None store — the words
                # for "could not be asked", never "not linked".
                system_log.warning("/arbpair: credential store unavailable: %s",
                                   type(exc).__name__)
                store = None
            long_m, short_m = await asyncio.gather(
                read_leg_margin(row.long_venue, uid, store),
                read_leg_margin(row.short_venue, uid, store))
            _carries, verdict = await asyncio.to_thread(arb_reading)
            proposal = propose_pair(row, long_m, short_m, requested_usd=requested)
        except Exception as exc:
            system_log.warning("/arbpair failed: %s", _safe_exc_text(exc))
            await self._send(update, "\U0001f534 The funding pair could not be built "
                                     "\u2014 see logs. Nothing was placed.")
            return
        await self._send(update, format_pair_card(proposal, verdict))
        audit(system_log,
              f"Funding pair proposed: {base} long {row.long_venue} / short "
              f"{row.short_venue} spread={row.spread_apr:.2f} placeable={proposal.placeable}",
              action="arb_pair_proposed", result="PROPOSED")

    def _parse_manual_trade(self, text: str):
        """Parse manual trade text. Returns (direction, symbol, entry, sl, tp, margin) or error string.

        Delegates to the shared parser (bot/skills/manual_trade.py) used by both
        Telegram and the web user gateway, so the two surfaces can't drift.
        """
        from bot.skills.manual_trade import parse_manual_trade
        return parse_manual_trade(text)

    @guard("halt")
    async def _cmd_halt(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        # Operator only, and there is no scoped variant to offer instead:
        # HaltSkill trips the shared breaker AND every per-user engine, clears
        # the shared idea book and transitions the whole engine to HALTED. None
        # of that has a per-account meaning, so `_control_scope` is not the
        # right tool — this is simply not a user's command.
        if not self._is_operator(update):
            await self._refuse_shared_control(update, "halt")
            return
        result = await self.registry.dispatch("halt", self.engine)
        await self._send(update, result)

    @guard("reset")
    async def _cmd_reset(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        risk, scope = self._control_scope(update)
        if risk is None:
            await self._refuse_shared_control(update, "reset")
            # The one reset a member does have: their own flat practice
            # book's drawdown lock. Named only when that is the state the
            # book is in, so the line is never a guess.
            way_out = practice_reset.lock_hint(self.engine, self._get_tg_id(update))
            if way_out:
                await self._send(update, way_out.strip())
            return
        was_active = risk.circuit_breaker_active
        streak_before = risk.consecutive_losses
        if scope == "shared":
            # Operator: reset the shared engine AND every per-user risk engine,
            # so resuming after a global halt clears every account's breaker.
            self.engine.reset_circuit_breaker_all()
            # The governor's PAUSE too, on the same engines (operator decision,
            # 2026-09-26): the reset does not touch it, and a /reset that left
            # every entry refused behind a "reset" card was the other half of
            # the 2026-09-25 report.
            gov_cleared = self._clear_governors_shared()
        else:
            # This caller's own engine, and only theirs. The operator's breaker
            # — and every other user's — is untouched.
            risk.reset_circuit_breaker()
            gov_cleared = self._clear_governor(risk)
        own_gov = gov_cleared.get("")
        lang = self._lang(update)
        if was_active:
            msg = f"\U0001f7e2 {t('reset_cb_done', lang)}"
        elif streak_before >= 3:
            msg = f"\U0001f7e2 {t('reset_streak_cleared', lang, n=streak_before)}"
        elif own_gov is None and not gov_cleared:
            msg = f"\U0001f7e1 {t('reset_nothing', lang, n=streak_before)}"
        else:
            msg = ""
        # "Nothing to reset" is a claim, and it is false of a reset that
        # cleared a governor pause; so the pause gets its own sentence and the
        # nothing-card is printed only when there was nothing at all.
        if own_gov is not None:
            msg += ("\n\n" if msg else "\U0001f7e2 ") + t(
                "reset_gov_cleared", lang, wins=own_gov["wins"],
                n=own_gov["samples"], min=own_gov["min_samples"])
        others = len(gov_cleared) - (1 if own_gov is not None else 0)
        if others > 0:
            msg += ("\n\n" if msg else "\U0001f7e2 ") + t(
                "reset_gov_cleared_others", lang, k=others)
        # The card must not let a personal reset read as a global one. Same rule
        # as every other surface here: the scope of a claim is part of the claim.
        if scope == "own":
            msg += f"\n\n<i>{t('control_scope_own', lang)}</i>"
        await self._send(update, msg)

    @guard("scan")
    async def _cmd_latest_signal(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Show all pending trade signals with action buttons.

        If no signals are pending, auto-triggers a fresh scan cycle
        so the user always sees current opportunities.
        """

        # Filter to only show ideas above the display threshold (default 70%)
        from bot.config import CONFIG
        _display_min = CONFIG.risk.signal_display_min_confidence
        # Change 1: compare raw confidence against the display threshold.
        # When CONFIDENCE_CALIBRATION_ENABLED is on, idea.confidence is the
        # calibrated value (~0.18-0.56); _display_min lives on the raw scale.
        # The fourth hand-written copy of this question, and the one whose
        # `float(v)` read a blend of `True` as 1.0. `displayed_confidence` is
        # the reading the card, the caption and the alert gate all take, so a
        # row shown here carries the number those surfaces will print. An idea
        # nobody could read a confidence for does not clear a threshold.
        def _clears_display(i: object) -> bool:
            read = displayed_confidence(i)
            return read.measured and read.value is not None and read.value >= _display_min
        all_pending = list(self.engine.pending_ideas)
        pending = [i for i in all_pending if _clears_display(i)]

        # If nothing clears the display threshold but the BACKGROUND loop already
        # found lower-confidence setups (full analysis), show those instantly
        # instead of triggering a slow interactive re-scan. Only re-scan when
        # there is genuinely nothing pending at all.
        below_note = ""
        if not pending and all_pending:
            pending = sorted(all_pending, key=lambda i: i.confidence, reverse=True)[:5]
            below_note = (f"ℹ️ <i>Best current setups (below the "
                          f"{_display_min:.0%} high-confidence line):</i>")

        if not pending:
            # Responsiveness gate: if the continuous background sweep ran
            # recently, its emptiness IS the current answer — a fresh re-scan
            # would just re-confirm "nothing" after another slow, throttle-
            # exposed pass (the live "bot seems slow" symptom). Serve an instant
            # honest status and only fall through to a live re-scan when the
            # background data is genuinely stale (loop stalled/throttled).
            _grace = int(getattr(CONFIG, "interactive_scan_fresh_grace_sec", 0) or 0)
            _last = float(getattr(self.engine, "_last_scan_time", 0.0) or 0.0)
            _interval = float(getattr(self.engine, "_current_scan_interval", 0.0)
                              or CONFIG.scan_interval_seconds)
            # How long a sweep actually takes, measured. None until one
            # finishes. Without it the window is sized as if a sweep were
            # instantaneous, which is the bug — see _background_scan_is_fresh.
            _sweep = getattr(self.engine, "_last_sweep_duration_s", None)
            _sweep = float(_sweep) if _sweep is not None else None
            _fresh, _next_in = _background_scan_is_fresh(
                _last, _interval, _grace, time.monotonic(), _sweep)
            _age = (time.monotonic() - _last) if _last > 0 else 0
            _skipped_note = _skipped_symbols_note(
                getattr(self.engine, "_last_analysis_timeout", None),
                time.monotonic())
            if _fresh:
                await self._send(update,
                    f"✅ <b>No setups above {_display_min:.0%} confidence "
                    f"right now.</b>\n\n"
                    # NOT "Full sweep". A sweep that skipped symbols on a
                    # per-symbol analysis timeout still lands here, and calling
                    # it full asserts coverage nobody measured — the same
                    # overclaim as printing a partial total as a whole one. The
                    # skipped count is appended below when there is one.
                    f"\U0001f4e1 Sweep ran {int(_age)}s ago — next in "
                    f"~{_next_in}s. The agent watches ~{CONFIG.top_movers_count} "
                    f"pairs continuously; a quiet tape means no high-conviction "
                    f"edge, not a stall.{_skipped_note}\n\n"
                    f"Try <code>/fullscan</code> for a deep multi-symbol pass now.")
                return
            await self._send(update,
                "\U0001f50d <b>No signals queued — running a quick scan...</b>")
            try:
                # Lightweight: skip the order-flow + multi-timeframe fetches so a
                # tap returns in seconds even under exchange throttling (the full
                # pipeline still runs in the background loop for auto-trading).
                #
                # The scan is SHIELDED from this timeout. force_scan
                # auto-confirms what clears the bar, so when the timeout ran
                # out it could be inside confirm_trade -> LiveExecutor.execute,
                # and wait_for's cancel landed there: between an entry order
                # the venue had filled and the stop placed for it, or before
                # the position was recorded at all. The tap stops WAITING at
                # the timeout; the scan finishes in the background and its
                # ideas are pending for the next tap, which is what the
                # timeout sentence below already tells the user.
                _scan = asyncio.ensure_future(self.engine.force_scan(
                    max_symbols=CONFIG.interactive_scan_count, lightweight=True))
                _scan.add_done_callback(_note_background_scan)
                result = await asyncio.wait_for(
                    asyncio.shield(_scan),
                    timeout=CONFIG.interactive_scan_timeout_sec,
                )
                pending = [i for i in self.engine.pending_ideas if _clears_display(i)]
                if not pending and result.get("skipped"):
                    # Nothing was scanned by this tap; "no setups found" would
                    # be a verdict about a scan that did not happen.
                    await self._send(update,
                        "⏳ <b>A scan is already running.</b> Its setups "
                        "arrive when it finishes — tap again in a minute.")
                    return
                if not pending:
                    sig_count = result.get("signals", 0)
                    placed = result.get("auto_confirmed")
                    msg = f"No trade setups above {_display_min:.0%} confidence found."
                    if sig_count > 0:
                        msg += f"\n\n\U0001f4e1 Scanned {sig_count} pairs"
                        # "N were auto-confirmed but none passed confidence
                        # threshold" contradicted itself, and counted refusals
                        # as confirms. A count here is orders PLACED (only a
                        # full scan this tap joined can place any).
                        if isinstance(placed, int) and not isinstance(placed, bool) and placed > 0:
                            msg += (f"; auto-confirm placed {placed}, which no "
                                    "longer show as pending")
                        msg += "."
                    msg += "\n\nTry <code>/fullscan</code> for deep multi-symbol analysis."
                    await self._send(update, msg)
                    return
            except asyncio.TimeoutError:
                pending = [i for i in self.engine.pending_ideas if _clears_display(i)]
                if not pending:
                    await self._send(update,
                        "⏳ <b>Scan is taking longer than usual.</b> Try "
                        "<code>/latest_signal</code> again in a moment, or "
                        "<code>/fullscan</code> for the deep sweep."
                        + _scan_timeout_hint(getattr(self.engine, "analyzer", None),
                                             self.engine))
                    return
            except Exception as exc:
                await self._send(update,
                    f"Scan failed: {_safe_exc_text(exc)}\n"
                    f"Try <code>/fullscan</code> instead.")
                return

        uid = update.effective_user.id if update.effective_user else ""

        # Show ALL pending ideas, not just the last one.
        #
        # And SAY when some were filtered out. `pending` is the >= display-line
        # subset; `/status` counts `engine._pending_ideas` unfiltered, so the
        # two headline numbers disagree by exactly the ideas below the line —
        # "1 Trade Setup Found" beside "Pending Ideas: 2", with nothing on
        # either card explaining the gap. `below_note` already covers the case
        # where NOTHING clears the bar; the mixed case had no words at all,
        # which reads as "the engine found one idea" when it found two.
        #
        # Re-read the engine here rather than trusting the `all_pending` taken
        # at entry: the re-scan branches above refresh `pending` and not it.
        _all_now = list(self.engine.pending_ideas)
        _hidden = max(0, len(_all_now) - len(pending))
        _header = (f"\U0001f4a1 <b>{len(pending)} Trade Setup"
                   f"{'s' if len(pending) > 1 else ''} Found</b>")
        if _hidden and not below_note:
            _header += (f"\n<i>{_hidden} more below the {_display_min:.0%} "
                        f"confidence line, not shown — /status counts all "
                        f"{len(_all_now)}.</i>")
        _header += f"\n{'━' * 28}"
        if below_note:
            _header = f"{below_note}\n{_header}"
        await self._send(update, _header)

        # Cluster pending ideas by asset category (Crypto, Metal, Stock, …) so
        # /latest_signal reads grouped like the scan commands. TradeIdea has no
        # asset_category field, so derive it from the symbol via the shared
        # classifier. A lightweight header is sent when the category changes.
        from bot.core.market_scanner import (
            category_for_symbol,
            category_icon,
            group_by_category,
        )
        pending = [idea for _grp in
                   group_by_category(pending, lambda x: category_for_symbol(x.asset)).values()
                   for idea in _grp]
        _last_cat = None

        for i, idea in enumerate(pending, 1):
            # A single geometry-incomplete idea must not blow up the whole
            # command. The below-70% fallback surfaces lower-confidence ideas
            # straight from the background loop, and some carry a None
            # entry/SL/TP (a forming/watch setup) — `None > 0` and `${None:,.4f}`
            # both raise, which used to abort /latest_signal mid-list after the
            # first card rendered (live 2026-07-21: BTC shown, then "Something
            # broke on my end"). Render each idea defensively and skip a bad one.
            try:
                _cat = category_for_symbol(idea.asset)
                if _cat != _last_cat:
                    await self._send(update, f"{category_icon(_cat)} <b>{_cat}</b>")
                    _last_cat = _cat
                kb = InlineKeyboardMarkup([[
                    InlineKeyboardButton(t("btn_take_it", self._lang(update)), callback_data=f"confirm:{idea.id}:{uid}"),
                    InlineKeyboardButton(t("lbl_limit", self._lang(update)), callback_data=f"setlimit:{idea.id}:{uid}"),
                    InlineKeyboardButton(t("btn_skip", self._lang(update)), callback_data=f"reject:{idea.id}:{uid}"),
                ]])

                _dir = getattr(idea.direction, "value", str(idea.direction or "")) or ""
                d_icon = "\U0001f7e2" if _dir == "LONG" else "\U0001f534"

                def _num(v):
                    try:
                        return float(v)
                    except (TypeError, ValueError):
                        return 0.0
                entry, sl, tp = _num(idea.entry_price), _num(idea.stop_loss), _num(idea.take_profit)
                sl_pct = abs(entry - sl) / entry * 100 if entry > 0 else 0
                tp_pct = abs(tp - entry) / entry * 100 if entry > 0 else 0
                pair = (idea.asset or "").replace("/USDT", "")
                _otype = getattr(idea, 'order_type', 'market') or 'market'
                _otype = str(_otype).upper()
                _otype_tag = f" {_otype}" if _otype == "LIMIT" else ""
                _st = str(getattr(idea, 'strategy_type', '') or '').upper()
                _st_tag = f" [{_st}]" if _st else ""

                # Try to send signal card image if available
                card_sent = False
                if hasattr(self, '_signal_card_fn') and self._signal_card_fn:
                    try:
                        chat_id = str(update.effective_chat.id) if update.effective_chat else ""
                        if chat_id:
                            await self._signal_card_fn(chat_id, idea, rank=i)
                            card_sent = True
                    except Exception:
                        pass

                if not card_sent:
                    # Text fallback. `idea.reasoning` opens with a provenance
                    # tag and is therefore never empty, so slicing it to 150
                    # printed "[gpt-4o|TREND_UP|swing|C=0.68]" in italics as
                    # the rationale whenever the model returned none. The line
                    # is dropped instead — the card's other four facts stand on
                    # their own.
                    # The counter-case is written last, so the 150-character
                    # cut removes it first: it gets its own line.
                    _why, _against = split_counter_case(thesis_prose(idea.reasoning))
                    msg = (
                        f"{d_icon} <b>#{i} {html.escape(pair)}</b> — {_dir}{_st_tag}{_otype_tag}\n"
                        f"Entry: <code>${entry:,.4f}</code> | SL: <code>${sl:,.4f}</code> (-{sl_pct:.1f}%) | TP: <code>${tp:,.4f}</code> (+{tp_pct:.1f}%)\n"
                        f"R:R {idea_rr_words(idea)} | Conf <b>{displayed_confidence(idea).text()}</b>"
                        + (f"\n<i>{html.escape(_why[:150])}</i>" if _why is not None else "")
                        + (f"\n⚖️ Against: {html.escape(_against[:150])}" if _against is not None else "")
                    )
                    # What every card offering an idea carries for the person
                    # deciding, as the image path's caption does
                    # (`idea_context_lines`).
                    from bot.formatters.idea_context import idea_context_lines
                    for _line in idea_context_lines(self.engine, uid, idea):
                        msg += f"\n{html.escape(_line)}"
                    await self._send(update, msg, reply_markup=kb)
            except Exception as exc:
                system_log.debug("latest_signal: skipped idea %s render: %s",
                                 getattr(idea, "id", "?"), exc)
            # The card already kept for this signal, when it has one
            # (WHY_THIS_TRADE, off by default). A list of signals sent before
            # writes none: `may_write=False` makes no model call.
            from bot.skills.why_card import offer_why_card
            offer_why_card(idea, host=self, lang=lambda: self._lang(update),
                           send=lambda text: self._send(update, text),
                           may_write=False)

            # Rate limit: avoid flooding Telegram
            if i < len(pending):
                await asyncio.sleep(0.3)  # asyncio is module-level imported

    @staticmethod
    def _synth_order_from_tracked(p) -> dict:
        """See bot/core/open_orders.py — kept as a name two suites drive."""
        return synth_order_from_tracked(p)

    @staticmethod
    def _reconcile_open_orders(exchange_orders, tracked_pending, per_symbol_orders):
        """See bot/core/open_orders.py — kept as a name two suites drive."""
        return reconcile_open_orders(exchange_orders, tracked_pending, per_symbol_orders)

    async def _resolve_desync_orders(self, exchange, tracked_pending):
        """See bot/core/open_orders.py — kept as a name two suites drive."""
        return await resolve_desync_orders(exchange, tracked_pending)

    @guard("portfolio")
    async def _cmd_orders(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Show open/pending orders as the exchange reports them.

        One read (`open_orders_for`, the caller's OWN account), then the
        `get_orders` SKILL is dispatched for the text with that reading handed
        in — so the words on this card are the words the web and the chat
        tool get, and this guard is the reference point the web permission
        for `get_orders` is measured against
        (tests/test_web_and_scan_authorization.py derives it from exactly
        this dispatch). The PNG card is this command's add-on, built from the
        same reading.

        Two things changed on the way. THE ACCOUNT: this read
        `self.engine.live_executor` — the operator's book — for every caller,
        the leak `GetPortfolioSkill` records having fixed with
        `viewer_executor`; the resolver lives in the read now. THE THIRD
        OUTCOME: an unreadable order book is said to be unreadable, in words
        that rule out "no orders".

        And the caller's own resting PAPER limits ride on the same reading
        (`[PAPER]`): they lead it when the caller's confirms are paper, and
        follow the venue's orders otherwise (`open_orders_for`).
        """
        uid = str(update.effective_user.id) if update.effective_user else ""
        # Not "from the exchange": a caller whose confirms are paper is read
        # their practice book, and the exchange is then not asked at all.
        await self._send(update, "<i>Reading your open orders...</i>")
        reading = await open_orders_for(self.engine, uid)
        if reading.unavailable == "unreadable":
            logger.error("Orders fetch error: %s", reading.error_kind)
        text = await self.registry.dispatch("get_orders", self.engine,
                                            user_id=uid, reading=reading)
        if reading.state != "read":
            await self._send(update, text)
            return
        if reading.notes:
            await self._send(update,
                "\U0001f50e <b>Pending order status</b>\n\n" + "\n".join(reading.notes))
            text = render_open_orders_html(reading)

        # ── Render orders card image ──
        # Rows whose price the venue did not state stay OUT of the PNG (its
        # renderer prints a float, and 0.0 there is the defect the seam
        # exists to stop) and the text goes out beside the card when any
        # row was left off it, so nothing resting goes unshown.
        card_sent = False
        priced = [o for o in reading.orders if o["price"] is not None and o["price"] > 0]
        try:
            from bot.formatters.signal_card import render_orders_card
            card_data = []
            for o in priced[:6]:
                cur = reading.prices.get(o["sym"])
                dist = ((cur - o["price"]) / cur * 100) if cur is not None and cur > 0 else None
                # An unread mark or amount goes to the card as None: the card
                # omits the one and prints "Qty: unread" for the other, where
                # a 0 printed a measured "Qty: 0.0000".
                card_data.append({
                    "sym": o["sym"], "side": o["side"], "price": o["price"],
                    "current_price": cur,
                    "amount": o["amount"],
                    "ttl_str": o.get("ttl_str", ""), "oid": o["oid"],
                    "created": o.get("created", ""), "type": o["type"],
                    "dist_pct": dist,
                })
            now_str = reading.read_at.strftime('%H:%M UTC')
            card_png = (render_orders_card(card_data, timestamp=now_str, source=reading.source)
                        if card_data else None)
            if card_png:
                import io as _io
                buf = _io.BytesIO(card_png)
                buf.name = "orders.png"
                chat_id = str(update.effective_chat.id) if update.effective_chat else ""
                if chat_id:
                    await update.get_bot().send_photo(
                        chat_id=int(chat_id), photo=buf,
                        caption=f"\U0001f4cb <b>Open Orders</b> \u2014 {now_str}",
                        parse_mode="HTML")
                    card_sent = True
        except Exception as exc:
            system_log.warning("Orders card render failed: %s", exc)
        if not card_sent or len(priced[:6]) < len(reading.orders):
            await self._send(update, text)
        elif render_paper_orders_html(reading):
            # The picture holds the venue's orders only. The caller's [PAPER]
            # limits (or the sentence that their practice book could not be
            # read) go out beside it, never dropped because a card was sent.
            await self._send(update, render_paper_orders_html(reading))
        if card_sent:
            # Compact text with order IDs for copy-paste into cancel
            id_lines = ["<b>Order IDs</b> (for cancel):"]
            for o in priced[:6]:
                dir_l = "LONG" if o["side"] == "BUY" else "SHORT"
                id_lines.append(f"  {o['sym']} {dir_l} \u2014 <code>{o['oid']}</code>")
            await self._send(update, "\n".join(id_lines))

    @guard("portfolio")
    async def _cmd_open_positions(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Show open positions in rich format — per-user."""
        user_id = self._get_tg_id(update)
        portfolio = self.engine.user_portfolios.get(user_id)

        positions_data = []

        # LIVE FIX: in LIVE mode, show positions from LiveExecutor.
        # Per-user isolation: route through the CALLER's executor so each user
        # sees only their own account's positions. A caller with no live
        # account to view (every self-admitted paper user, and anybody not
        # linked under per-user live) is shown their own PRACTICE book below,
        # with a line saying so; this card used to list the operator's
        # positions to them while per-user live was off.
        #
        # WHICH BOOKS (`bot/core/paper_book_view.py`, the reading /orders
        # shares). This asked the exchange and nothing else whenever the
        # caller resolved to an executor, so an admin with `/paper on` holding
        # a paper position or a resting paper limit was told "No open
        # positions or pending orders right now" (19 December 2026,
        # `TI-15b817c9`). The practice book is now read for everyone. The
        # venue is asked unless the caller's confirms are paper AND the bot
        # tracks nothing live for them; a caller with both is shown both,
        # each under its own heading, and neither hides the other.
        _bot_live = CONFIG.is_live()
        _viewer_ex = self._caller_executor(update) if _bot_live else None
        _practice, _ask_venue = (book_view(self.engine, user_id, _viewer_ex)
                                 if _bot_live else (False, False))
        _live_ex = _viewer_ex if _ask_venue else None
        if _viewer_ex is not None and not _ask_venue:
            _practice_note = PRACTICE_VENUE_NOT_ASKED
        elif _bot_live and _live_ex is None:
            _practice_note = practice_view_note(live_account_absence(user_id))
        else:
            _practice_note = ""
        # The venue's own answer when the tracked book is empty: read, or not.
        _venue_unread = ""
        if _live_ex is not None:
            executor = _live_ex
            live_positions = executor.open_positions
            if live_positions:
                # Marks in the venue's own spelling (`last_price`); a mark
                # that could not be read is simply absent from the map.
                prices: dict[str, float] = {}
                for p in live_positions:
                    if p.symbol not in prices:
                        try:
                            last = await executor.last_price(p.symbol)
                        except Exception:
                            last = None
                        if last is not None:
                            prices[p.symbol] = last

                for pos in live_positions:
                    # A failed ticker fetch used to fall back to the ENTRY
                    # price, which makes every derived number exactly 0.0:
                    # the card then printed "+0.0% ($0.00)" on a position
                    # whose current price was unknown. That is the sentence
                    # this repo's own doctrine opens with — an unfetchable
                    # price shown as +0.00% — and 0.0 is indistinguishable
                    # from a real, measured, break-even position. Carry the
                    # gap instead of papering over it.
                    _price_read = prices.get(pos.symbol)
                    # The entry and the mark are READ, and every figure that
                    # divides by one of them is None when it is not. An entry
                    # adoption could not read is `0.0`, and dividing by it
                    # raised ZeroDivisionError, which ended the command before
                    # it sent anything.
                    _entry_px = price_on_record(pos.entry_price)
                    _mark_px = price_on_record(_price_read)
                    last_price = (_mark_px if _mark_px is not None
                                  else (_entry_px or 0.0))
                    _move_pct = None
                    if _entry_px is not None and _mark_px is not None:
                        if pos.direction == "LONG":
                            _move_pct = (_mark_px - _entry_px) / _entry_px * 100
                        else:
                            _move_pct = (_entry_px - _mark_px) / _entry_px * 100
                    from datetime import datetime, timezone
                    hold_h = (datetime.now(timezone.utc) - entered_at(pos)).total_seconds() / 3600
                    # MARGIN AND NOTIONAL, SEPARATELY. `cost_usd if > 0 else
                    # entry * qty` put the margin and a quantity twenty times
                    # larger under one name, and `notional / cost` then read
                    # that name as the margin — so for an ORPHAN, where
                    # cost_usd is 0 and the fallback is the only route, it
                    # divided the notional by itself and got 1.0x. At 1.0x the
                    # ROE collapses to the raw price move, which is the
                    # -0.13%-vs--2.56% incident `leveraged_return`'s docstring
                    # is about. `position_leverage` answers None instead.
                    _margin = pos.cost_usd if pos.cost_usd > 0 else None
                    notional = last_price * pos.quantity
                    leverage = position_leverage(
                        getattr(pos, 'leverage', 0), _margin, notional)
                    _roe_pct = (_move_pct * leverage
                               if _move_pct is not None and leverage is not None
                               else None)
                    # Dollar P&L on the SAME (leveraged) basis as pnl_pct — the old
                    # (last-entry)*quantity understated it by the leverage multiple.
                    upnl_usd = _leveraged_pnl_usd(
                        _entry_px or 0.0, _mark_px or 0.0, pos.direction,
                        _margin if _margin is not None else 0.0,
                        leverage if leverage is not None else 0.0)
                    # The LEVELS are three-valued too. `orphan_position_row`
                    # -- the sibling producer for the positions this bot did
                    # not open -- already publishes `None` for a level the
                    # book did not state, and this producer published the raw
                    # `0.0` that the adoption path writes. One wire, two
                    # answers about the same absence.
                    _sl_px = price_on_record(pos.stop_loss)
                    _tp_px = price_on_record(pos.take_profit)
                    # From the MARK, and None without one. These three were
                    # measured from the entry when the mark was not read and
                    # printed as distances from a price nobody read.
                    sl_dist = (abs(_mark_px - _sl_px) / _mark_px * 100
                               if _mark_px is not None and _sl_px is not None else None)
                    tp_dist = (abs(_tp_px - _mark_px) / _mark_px * 100
                               if _mark_px is not None and _tp_px is not None else None)
                    rr_live = live_rr(_mark_px, pos.stop_loss, pos.take_profit)
                    # Everything downstream of the mark is None when the mark
                    # was never read. Absent renders as "unknown"; zero renders
                    # as a claim.
                    _unread = _mark_px is None

                    def _r(v, n):
                        """round(), but an absence stays an absence.

                        These values became three-valued when
                        `_leveraged_pnl_usd` stopped fabricating 0.0, and
                        `round(None, 2)` raises — so a wrong number would have
                        become a crashed card, which is worse.
                        """
                        return None if v is None else round(v, n)
                    _conf_rec = confidence_on_entry(pos)
                    positions_data.append({
                        "pair": pair_symbol(pos.symbol),
                        # The position's own symbol, for the card's chart and
                        # analysis: the pair is a display name and not its inverse.
                        "asset": pos.symbol,
                        "direction": pos.direction,
                        "opened_at": entered_at(pos),
                        "confidence": _conf_rec.value if _conf_rec else None,
                        "confidence_basis": _conf_rec.basis if _conf_rec else None,
                        "entry": record_level(pos.entry_price),
                        "price_unavailable": _unread,
                        # Which reading the P&L is missing, for the sentence
                        # the cards print in its place.
                        "pnl_unread": pnl_unread_cause(
                            _entry_px, _mark_px, leverage, _margin),
                        "current": None if _unread else record_level(last_price),
                        "pnl_pct": None if _unread else _r(_roe_pct, 2),
                        "pnl_usd": None if _unread else _r(upnl_usd, 4),
                        "sl": None if _sl_px is None else record_level(_sl_px),
                        "tp": None if _tp_px is None else record_level(_tp_px),
                        "sl_dist_pct": None if sl_dist is None else round(sl_dist, 2),
                        "tp_dist_pct": None if tp_dist is None else round(tp_dist, 2),
                        # THE MARGIN OR NOTHING. This fell back to the
                        # notional, so a position whose margin the venue never
                        # stated printed its notional as its SIZE, and
                        # `open_book_return` and the text card derived its
                        # dollars as notional x ROE: leverage times too large.
                        "size_usd": None if _margin is None else round(_margin, 2),
                        "notional_usd": round(notional, 2),
                        "leverage": _r(leverage, 2),
                        # Three-valued at the wire: `None` covers the
                        # unread mark AND either leg the record does
                        # not hold, and a measured 0.0 survives.
                        "rr_live": None if rr_live is None else round(rr_live, 2),
                        "quantity": pos.quantity,
                        # WHICH SIDE OF THE BOOK THE ENTRY WAS. The row was
                        # built from a `LivePosition` that carries it and
                        # dropped it, so every card downstream priced a
                        # resting limit entry at the taker rate — and a
                        # `pending_fill` row IS a resting limit order by
                        # construction, which is the card this matters most
                        # on. Read, never inferred from `status`.
                        "order_type": getattr(pos, "order_type", ""),
                        "hold_hours": round(hold_h, 1),
                        "sl_order": "exchange" if pos.sl_order_id else "manual",
                        "tp_order": "exchange" if pos.tp_order_id else "manual",
                        "trade_id": pos.trade_id,
                        "status": getattr(pos, "status", "open"),
                        "strategy_type": getattr(pos, "strategy_type", "swing"),
                        # Adoption provenance for the card: whether this row is
                        # an adopted position and which ladder rung supplied
                        # its SL/TP ("exchange"/"inherited"/"default"/""), so
                        # "review the adopted position" doesn't require a code
                        # read to tell a strategy stop from a 3% safety default.
                        "origin": getattr(pos, "origin", ""),
                        "sl_tp_source": getattr(pos, "sl_tp_source", ""),
                        # What the clock can do to it (time_exits.py), read
                        # where the exit code reads it. A resting order has
                        # not filled, so no time exit applies to it yet.
                        "time_exit_line": (
                            position_time_exit_line(
                                pos, _price_read, datetime.now(timezone.utc),
                                CONFIG.time_stop, CONFIG.strategy_types,
                                lang=self._lang(update))
                            if getattr(pos, "status", "open") == "open" else None),
                    })
            elif executor:
                # No locally-tracked positions — fall back to exchange API
                # to catch orphans (positions opened outside bot or lost on restart)
                try:
                    exchange = await executor._get_exchange()
                    ex_positions = await exchange.fetch_positions()
                    open_ex = [p for p in (ex_positions or [])
                               if isinstance(p, dict) and float(p.get("contracts") or 0) > 0]
                    if open_ex:
                        syms = [p.get("symbol", "") for p in open_ex]
                        tickers = await exchange.fetch_tickers(syms)
                        prices = {s: float(t.get("last", 0)) for s, t in tickers.items() if t.get("last")}
                        # Try to fetch open trigger/conditional orders for SL/TP
                        sl_tp_map = {}  # symbol -> {"sl": price, "tp": price}
                        # WHETHER WE LOOKED, kept separate from what we found.
                        # This fetch is wrapped in `except: pass`, and an empty
                        # map is indistinguishable from "this book has no stop
                        # orders" — so one failed call reported EVERY orphan as
                        # unprotected. On a list of positions the bot did not
                        # open and is discovering, "SL: None" is the line that
                        # makes an operator act.
                        _orders_read = True
                        try:
                            open_orders = await exchange.fetch_open_orders()
                            for o in (open_orders or []):
                                osym = o.get("symbol", "")
                                otype = (o.get("type") or "").lower()
                                oside = (o.get("side") or "").lower()
                                trigger = float(o.get("triggerPrice") or o.get("stopPrice") or 0)
                                if trigger <= 0:
                                    continue
                                if osym not in sl_tp_map:
                                    sl_tp_map[osym] = {"sl": 0, "tp": 0}
                                # For a LONG: sell stop = SL, sell limit/take-profit = TP
                                # For a SHORT: buy stop = SL, buy limit/take-profit = TP
                                if "stop" in otype or "loss" in otype:
                                    sl_tp_map[osym]["sl"] = trigger
                                elif "take" in otype or "profit" in otype:
                                    sl_tp_map[osym]["tp"] = trigger
                                elif oside == "sell":
                                    # Closing sell = likely SL or TP for a long
                                    # Use price relative to entry to guess
                                    sl_tp_map[osym].setdefault("_sells", []).append(trigger)
                                elif oside == "buy":
                                    sl_tp_map[osym].setdefault("_buys", []).append(trigger)
                        except Exception:
                            # Not critical to the listing, but fatal to any
                            # claim about stops: absent is not "none".
                            _orders_read = False
                        from bot.formatters.orphan_position import (
                            orphan_position_row,
                        )
                        for p in open_ex:
                            sym = p.get("symbol", "")
                            sym_orders = sl_tp_map.get(sym, {})
                            # None = the conditional-order book could not be
                            # read, which is NOT the answer "this position has
                            # no stop". The row keeps them apart; one failed
                            # fetch used to report every orphan as unprotected.
                            _row = orphan_position_row(
                                p,
                                mark=prices.get(sym),
                                sl_price=(sym_orders.get("sl", 0) if _orders_read else None),
                                tp_price=(sym_orders.get("tp", 0) if _orders_read else None),
                            )
                            # No record here, so no time exit runs on it.
                            _row["time_exit_line"] = time_exit_line(
                                TimeExitPlan("untracked"), lang=self._lang(update))
                            positions_data.append(_row)
                except Exception as exc:
                    logger.warning("Exchange position fallback failed: %s", exc)
                    # Unreadable is not "none": the card says which it was.
                    _venue_unread = type(exc).__name__

        # THE PRACTICE BOOK, read for every caller. It is the whole card for a
        # caller the venue was not asked for, and a `[PAPER]` section of its
        # own beside the live book for a caller who holds both. Beside a live
        # book a practice book that will not open is said and the live listing
        # stands; alone, the fault is the command's, as it was.
        paper_rows: list[dict] = []
        _paper_unread = ""
        try:
                open_pos = portfolio.open_positions
                if open_pos:
                    try:
                        exchange = await self.engine.scanner._get_exchange()
                        syms = list({p.asset for p in open_pos})
                        tickers = await exchange.fetch_tickers(syms)
                        fresh = {s: float(t.get("last", 0)) for s, t in tickers.items() if t.get("last")}
                        if fresh:
                            portfolio.mark_to_market(fresh)
                    except Exception:
                        pass

                with portfolio._lock:
                    for tid, pos in portfolio._positions.items():
                        # NO ENTRY-PRICE FALLBACK. `.get(asset, pos.entry_price)`
                        # made an unpriced position render as exactly 0.00% and
                        # $0.00 — a position that may be 15% underwater presented as
                        # measured break-even, because the mark could not be read.
                        # The card ALREADY handles None correctly (pnl_unknown →
                        # "—", muted accent instead of green); the default was what
                        # stopped it ever seeing one.
                        _mark = portfolio._last_prices.get(pos.asset)
                        _priced = _mark is not None and _mark > 0
                        last_price = (_mark if _mark is not None and _mark > 0
                                      else pos.entry_price)
                        # Hoisted: the size basis below needs it whether or not the
                        # mark could be read, and a leverage is a property of the
                        # position rather than of our ability to price it.
                        pos_lev = getattr(pos, 'leverage', 1) or 1
                        if _priced:
                            if pos.direction.value == "LONG":
                                pnl_pct_raw = ((last_price - pos.entry_price) / pos.entry_price) * 100
                            else:
                                pnl_pct_raw = ((pos.entry_price - last_price) / pos.entry_price) * 100
                            pnl_pct = pnl_pct_raw * pos_lev
                        else:
                            pnl_pct = None
                        from datetime import datetime, timezone
                        hold_h = (datetime.now(timezone.utc) - pos.opened_at).total_seconds() / 3600
                        _rr_paper = live_rr(last_price, pos.stop_loss, pos.take_profit)
                        _conf_rec = confidence_on_entry(pos)
                        paper_rows.append({
                            # ONE reading of the pair, the live rows' (`pair_symbol`:
                            # strip the slash AND the settle suffix). This row kept
                            # the suffix, so a swap-spelled practice position
                            # (QNTSTOCK/USDT:USDT, 2026-10-20) was listed as
                            # "QNTSTOCKUSDT:USDT", its Details button carried that
                            # id, the handler matched it against "QNTSTOCKUSDT" and
                            # answered "position closed" for an open position, and
                            # the chart's symbol was derived from it as
                            # "QNTSTOCK/USDT:/USDT", which no venue has.
                            "pair": pair_symbol(pos.asset),
                            "asset": pos.asset,
                            "direction": pos.direction.value,
                            "opened_at": entered_at(pos),
                            "confidence": _conf_rec.value if _conf_rec else None,
                            "confidence_basis": _conf_rec.basis if _conf_rec else None,
                            "entry": record_level(pos.entry_price),
                            # None, never the entry price (that would assert the
                            # market sits exactly there) and never 0: the photo
                            # card prints a falsy price as "—", but the text card
                            # tests `is not None` and printed 0 as a mark of
                            # $0.000000. `price_unavailable` says why, as the
                            # live rows do.
                            "current": record_level(last_price) if _priced else None,
                            "price_unavailable": not _priced,
                            "pnl_pct": round(pnl_pct, 2) if pnl_pct is not None else None,
                            # THE DOLLARS BESIDE THE PERCENT, on the same basis.
                            # This row carried no `pnl_usd`, and the card shows a
                            # P&L only when it has both, so every paper position
                            # with a fresh mark printed "price unavailable" beside
                            # its own NOW price while the header summed it
                            # (2026-10-18). `_leveraged_pnl_usd` is the reading
                            # the live rows use; None when unpriced.
                            "pnl_usd": (None if not _priced else _r4(_leveraged_pnl_usd(
                                pos.entry_price, last_price, pos.direction.value,
                                pos.quantity * pos.entry_price / pos_lev, pos_lev))),
                            # Guarded on the RATIO, which also fails on a leg the
                            # record does not hold; and on the mark, since an
                            # unpriced row's `last_price` is the entry.
                            "rr_live": (None if _rr_paper is None or not _priced
                                        else round(_rr_paper, 2)),
                            "sl_dist_pct": (round(abs(last_price - pos.stop_loss) / last_price * 100, 2)
                                            if _priced and price_on_record(pos.stop_loss) is not None
                                            else None),
                            "tp_dist_pct": (round(abs(pos.take_profit - last_price) / last_price * 100, 2)
                                            if _priced and price_on_record(pos.take_profit) is not None
                                            else None),
                            "sl": record_level(pos.stop_loss),
                            "tp": record_level(pos.take_profit),
                            # MARGIN, matching the live branch above, because both
                            # lists go to one `open_book_return` and its docstring
                            # says in as many words that `size_usd` is the margin
                            # and that "notional would understate the return by the
                            # leverage multiple". `PortfolioTracker.open_position`
                            # sets `quantity = size_usd * leverage / entry`, so
                            # `quantity * entry` is the NOTIONAL — the two branches
                            # were filling one key with quantities a factor of
                            # `leverage` apart. With no `pnl_usd` on this row the
                            # book derives one as `size_usd * pnl_pct / 100`, and
                            # `pnl_pct` here is already the ROE (l.1539), so the
                            # dollars came out `leverage` times too large.
                            "size_usd": round(
                                pos.quantity * pos.entry_price / pos_lev, 2),
                            "notional_usd": round(pos.quantity * pos.entry_price, 2),
                            "leverage": pos_lev,
                            "hold_hours": round(hold_h, 1),
                            # A practice book: no time exit reads it.
                            "time_exit_line": time_exit_line(
                                TimeExitPlan("practice"), lang=self._lang(update)),
                        })
                    # Resting paper limits (`bot/core/paper_limits.py`): unfilled
                    # orders, listed where live lists its own, with a Cancel.
                    paper_rows.extend(practice_pending_rows(
                        portfolio.pending_limits, portfolio._last_prices))
        except Exception as exc:
            if _live_ex is None:
                raise
            system_log.warning("/positions: the caller's practice book could not "
                               "be read beside their live book: %s", type(exc).__name__)
            paper_rows = []
            _paper_unread = type(exc).__name__

        # ── One section per book, the caller's paper book first when their
        # confirms are paper ──
        if _live_ex is None:
            _books = [(paper_rows, True)]
        elif _practice:
            _books = [(paper_rows, True), (positions_data, False)]
        else:
            _books = [(positions_data, False), (paper_rows, True)]
        if _practice_note:
            await self._send(update, _practice_note)
        if _paper_unread:
            await self._send(
                update,
                f"\u26a0\ufe0f <b>{PAPER_TAG} Practice book: COULD NOT BE READ</b> "
                f"({_paper_unread}). Whether you hold a paper position or a resting "
                "paper limit is not known. This is not \"none\".")
        _venue_unread_line = (
            "\u26a0\ufe0f <b>Live positions: COULD NOT BE READ</b> \u2014 the exchange "
            f"did not answer ({_venue_unread}). This is not \"no positions\".")

        if not positions_data and not paper_rows:
            await self._send(update, _venue_unread_line if _venue_unread
                             else t("positions_none", self._lang(update)))
            return

        from bot.formatters.signal_card import render_position_card

        for _rows, _is_paper in _books:
            # ── Split into filled positions vs pending orders ──
            filled_positions = [p for p in _rows if p.get("status", "open") != "pending_fill"]
            pending_orders = [p for p in _rows if p.get("status") == "pending_fill"]
            if not _rows:
                # The live book, empty beside a paper book that is not: said,
                # so the `[PAPER]` rows are not read as the whole account.
                if not _is_paper:
                    await self._send(update, _venue_unread_line if _venue_unread else (
                        "<b>LIVE</b> \u2014 no open live positions or pending live "
                        "orders are tracked for you right now."))
                continue
            # A paper section says so in its heading, on every button and on
            # every card (`paper_book_view`).
            _tag = f"{PAPER_TAG} " if _is_paper else ""

            # ── SECTION 1: Open Positions (filled) ──
            _pos_lang = self._lang(update)
            if filled_positions:
                from bot.utils.portfolio_return import coverage_note, open_book_return
                _book = open_book_return(filled_positions)
                total_pnl = _book["pct"]
                pnl_icon = ("" if total_pnl is None
                            else "\U0001f7e2" if total_pnl > 0
                            else "\U0001f534" if total_pnl < 0 else "")
                _total = ("\u2014" if total_pnl is None
                          else f"{total_pnl:+.2f}% {t('lbl_total', _pos_lang)}")
                header = (f"\U0001f4ca <b>{_tag}{t('hdr_open_positions_title', _pos_lang)} "
                          f"({len(filled_positions)})</b> {pnl_icon} {_total}")
                header += coverage_note(_book)
                # The other surface the degraded alert points at, and the one
                # whose entire subject is whether the stops are in place. verbose
                # is on here: /status may omit the healthy line to stay short, but
                # a positions card that says nothing about the monitor leaves the
                # reader to infer it ran, and inferring is what the alert asked
                # them not to do.
                _watch_line = position_watch_line(
                    self.engine.position_watch()
                    if hasattr(self.engine, "position_watch") else None,
                    _pos_lang, verbose=True)
                # The monitor's line is about the book it watches. Under a
                # `[PAPER]` section that follows a live one it would be said
                # twice, the second time about a book it does not watch.
                if _is_paper and len(_books) > 1:
                    header += ("\n<i>Your practice book. Nothing in this section "
                               "is on the exchange.</i>")
                elif _watch_line:
                    header += f"\n{_watch_line}"
                await self._send(update, header)
            elif not pending_orders:
                await self._send(update, t("positions_none_short", _pos_lang))

            for pos in filled_positions:
                tid = pos.get('trade_id', pos['pair'])
                pair = pos.get("pair", "N/A")
                direction = pos.get("direction", "LONG")
                entry = pos.get("entry", 0)
                current = pos.get("current", entry)
                # `.get(k, 0)` was manufacturing a measured break-even from an
                # absent field. The producers now send None when the mark could not
                # be read, and the card already renders that honestly — so the
                # default has to stop overriding it. Absent and None are the same
                # thing here: we do not know.
                pnl_pct = pos.get("pnl_pct")
                pnl_usd = pos.get("pnl_usd")
                _pnl_known = pnl_pct is not None and pnl_usd is not None
                # NO `, 0` / `, 1` DEFAULTS HERE, and that is not tidying.
                # `orphan_position_row` returns an explicit None for every field it
                # could not read — margin, leverage, R:R, age, the stop distances —
                # and `.get(key, default)` DOES NOT SUBSTITUTE FOR A STORED None.
                # So each default below was dead, the None flowed on, and
                # `if hold_h < 1:` raised TypeError on the first orphan with an
                # unreadable age. This loop has no try/except, so that killed the
                # WHOLE listing — on the command an operator runs precisely because
                # they do not know what is out there.
                #
                # The pnl_pct/pnl_usd reads directly above were fixed for exactly
                # this, with a comment saying so. Fixing the two lines left the
                # surface half-cured; these are the rest of the row.
                sl = pos.get("sl")
                tp = pos.get("tp")
                sl_dist = pos.get("sl_dist_pct")
                tp_dist = pos.get("tp_dist_pct")
                size_usd = pos.get("size_usd")
                leverage = pos.get("leverage")
                rr_live = pos.get("rr_live")
                hold_h = pos.get("hold_hours")
                sl_order = pos.get("sl_order", "")
                tp_order = pos.get("tp_order", "")

                # Hold time display. An age of "0m" reads as JUST OPENED, which is
                # a specific and wrong claim about a position of unknown age.
                if hold_h is None:
                    hold_str = "unknown"
                elif hold_h < 1:
                    hold_str = f"{hold_h * 60:.0f}m"
                elif hold_h < 24:
                    hold_str = f"{hold_h:.1f}h"
                else:
                    hold_str = f"{hold_h / 24:.1f}d"

                # Fees, on the notional both legs are actually charged against —
                # see `position_fee_estimate` for what this used to take the
                # fraction of and what that cost at 20x.
                _fees = position_fee_estimate(pos)
                total_fees = _fees["total_fees"]
                funding_paid = _fees["funding_paid"]
                # Net is only knowable if gross is. Subtracting fees from an
                # unreadable gross would print a confident negative — the position
                # shown as down exactly the fee total, which reads as a real
                # measured loss rather than "we could not price this". The card
                # renders None here as "—" via its own net_unknown branch.
                # `funding_paid` is tested separately from `total_fees` now that
                # the two can fail apart: a position of unknown AGE still has a
                # knowable fee, and the old guard only worked because every value
                # went None together. Subtracting a None raises; the honest answer
                # when the funding cannot be known is that the net cannot be known.
                net_pnl = (None if (pnl_usd is None or total_fees is None
                                    or funding_paid is None)
                           else pnl_usd - total_fees - funding_paid)

                sl_tag = level_status(sl, sl_order == "exchange")
                tp_tag = level_status(tp, tp_order == "exchange")

                pos_card_data = {
                    "pnl_unread": pos.get("pnl_unread"),
                    "opened_at": pos.get("opened_at"),
                    "confidence": pos.get("confidence"),
                    "confidence_basis": pos.get("confidence_basis"),
                    # The position's own symbol; the inverse of a display name
                    # (`pair.replace("USDT", "/USDT")`) mangles a settle suffix.
                    "symbol": pos.get("asset") or (pair.replace("USDT", "/USDT") if "USDT" in pair else pair),
                    "direction": direction,
                    "is_live": not _is_paper,
                    "entry": entry,
                    "now": current,
                    "pnl_pct": pnl_pct,
                    "pnl_usd": pnl_usd,
                    "net_pnl": net_pnl,
                    "fees": (None if total_fees is None or funding_paid is None
                             else total_fees + funding_paid),
                    "size_usd": size_usd,
                    "leverage": leverage,
                    "hold_time": hold_str,
                    "rr": rr_live,
                    "sl": sl,
                    "tp": tp,
                    "sl_pct": sl_dist,
                    "tp_pct": tp_dist,
                    "sl_status": sl_tag,
                    "tp_status": tp_tag,
                }

                try:
                    card_png = render_position_card(pos_card_data)
                except Exception as exc:
                    system_log.debug("Position card render failed for %s: %s", pair, exc)
                    card_png = None

                d_emoji = "\U0001f7e2" if direction == "LONG" else "\U0001f534"
                # A white circle, not green or red. Colour is a claim: a green dot
                # beside an unreadable position asserts it is winning, and red
                # asserts it is losing, on the strength of a price we never got.
                pnl_emoji = ("⚪" if not _pnl_known
                             else "\U0001f7e2" if pnl_pct >= 0 else "\U0001f534")
                _pnl_txt = ((pos.get("pnl_unread") or "price unavailable")
                            if not _pnl_known
                            else f"{pnl_pct:+.2f}% ({signed_usd(pnl_usd)})")
                # Owner-tag the destructive Close callback (RC-AUD-004 style IDOR
                # guard) so only the user who owns this position can close it.
                # A `[PAPER]` card's buttons name the practice book, so
                # the handlers never try the caller's live executor or the
                # venue for them (a paper position's ident is its pair, and
                # the same pair may be open live).
                _btn = paper_ident(tid) if _is_paper else tid
                kb = InlineKeyboardMarkup([[
                    InlineKeyboardButton(f"{pair}", callback_data=f"pos_details_{_btn}"),
                    InlineKeyboardButton("Close", callback_data=f"pos_close_{_btn}:{user_id}"),
                ]])

                if card_png:
                    mode_tag = PAPER_TAG if _is_paper else "LIVE"
                    st_tag = pos.get("strategy_type", "").upper()
                    st_str = f" [{st_tag}]" if st_tag else ""
                    cap = (f"<b>{html.escape(pair)}</b> {mode_tag}\n"
                           f"{d_emoji} {direction}{st_str} | {pnl_emoji} {_pnl_txt}")
                    if pos.get("time_exit_line"):
                        cap += "\n" + html.escape(pos["time_exit_line"])
                    await self._send_photo(update, card_png, cap, reply_markup=kb)
                else:
                    # Fallback to text if PNG render fails
                    msg = render_open_positions([pos], lang=self._lang(update))
                    if _is_paper:
                        msg = f"\U0001f4dd <b>{PAPER_TAG}</b>\n{msg}"
                    await self._send(update, msg, reply_markup=kb)

            # ── SECTION 2: Pending Orders (unfilled limit orders) ──
            if pending_orders:
                from datetime import datetime, timezone
                pend_header = (f"\u2694\ufe0f <b>{_tag}PENDING ORDERS ({len(pending_orders)})</b>")
                await self._send(update, pend_header)

                for po in pending_orders:
                    tid = po.get("trade_id") or po.get("pair", "N/A")

                    _btn = paper_ident(tid) if _is_paper else tid
                    kb = InlineKeyboardMarkup([[
                        InlineKeyboardButton("Cancel", callback_data=f"pos_close_{_btn}:{user_id}"),
                    ]])
                    _card = pending_order_card(po)
                    if _is_paper:
                        _card = (f"\U0001f4dd <b>{PAPER_TAG}</b> resting on your practice "
                                 f"book, not on the exchange\n{_card}")
                    await self._send(update, _card, reply_markup=kb)

            elif not filled_positions:
                await self._send(update, "No pending orders.")

    @guard("halt")
    async def _cmd_pause(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Pause trading — activates circuit breaker."""
        risk, scope = self._control_scope(update)
        if risk is None:
            await self._refuse_shared_control(update, "pause")
            return
        risk.emergency_halt("pause_telegram")
        # And the engine this caller's own entries are gated on, when it is
        # another one: while live is off the operator's confirms open on the
        # practice book and are re-checked on ITS engine alone, so a pause of
        # the shared engine left paper entries opening under a "paused" card.
        # An engine that cannot be read is said; the shared halt stands.
        _entry, _entry_unread = self._entry_risk_beside(update, risk)
        if _entry is not None:
            _entry.emergency_halt("pause_telegram")
        elif _entry_unread:
            system_log.warning("/pause: the caller's entry engine could not be read; "
                               "only the shared engine was halted")
        rendered = wr_pause(scope=scope)
        await self._send(update, rendered["text"])
        audit(system_log, "Bot paused via /pause", action="pause", result="OK",
              data={"scope": scope})

    @guard("reset")
    async def _cmd_resume(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Resume trading — deactivates circuit breaker."""
        risk, scope = self._control_scope(update)
        if risk is None:
            await self._refuse_shared_control(update, "resume")
            return
        risk.reset_circuit_breaker()
        # And the governor's PAUSE on the same engine (operator decision,
        # 2026-09-26: start fresh). Before the gate is read below, so the card
        # reads the gate the clear left.
        _gov = self._clear_governor(risk).get("")
        # Honest resume: if the daily-loss/drawdown condition still holds, the
        # breaker re-trips on the next evaluation — warn instead of showing a
        # clean CLEAR that the next status card contradicts with "Paused".
        _retrip = ""
        try:
            _retrip = risk.pending_retrip_reason() or ""
        except Exception:
            _retrip = ""
        # And the gate the reset does NOT clear: the warning-rate breaker and
        # the loss-streak gate sit outside reset_circuit_breaker(), so "Trading
        # ENABLED" was printed over entries still being refused (live, 13:59
        # on 2026-09-03). Read AFTER the reset, through the seam.
        _gate = self._resume_gate_state(risk)
        # THE ENGINE THIS CALLER'S OWN ENTRIES ARE GATED ON, when it is not
        # the one reset above. While live is off the operator's confirms open
        # on their PRACTICE book, whose own engine (`practice_risk_for`) the
        # confirm re-checks and /start reads; /resume reset the shared engine
        # alone, and printed "Trading ENABLED / CLEAR" over a practice breaker
        # still refusing every entry (2026-11-08, /start "Paused" a second
        # later). `caller_risk` is /start's own reading of which engine that is.
        _entry, _entry_unread = self._entry_risk_beside(update, risk)
        if _entry_unread:
            _gate = None
        elif _entry is not None:
            _entry.reset_circuit_breaker()
            _gov_entry = self._clear_governor(_entry).get("")
            if _gov is None:
                _gov = _gov_entry
            try:
                _retrip = _retrip or (_entry.pending_retrip_reason() or "")
            except Exception:
                pass
            _entry_gate = self._resume_gate_state(_entry)
            if _entry_gate is None:
                _gate = None
            elif _gate == "":
                _gate = _entry_gate
        # The kill switch sits outside every risk engine: /reset clears it,
        # /resume does not, and a card that said ENABLED over it was false.
        if getattr(self.engine, "_halted", None) is True and _gate is not None:
            _gate = _gate or "kill_switch"
        rendered = wr_resume(retrip_warning=_retrip, scope=scope, gate=_gate,
                             governor_cleared=_gov)
        await self._send(update, rendered["text"])
        audit(system_log, "Bot resumed via /resume", action="resume", result="OK",
              data={"retrip_warning": _retrip or None, "scope": scope,
                    "gate_after_reset": _gate,
                    "governor_cleared": _gov is not None})

    @staticmethod
    def _clear_governor(risk) -> dict:
        """Clear one engine's governor PAUSE: ``{"": counts}`` when it was
        paused and is not now, ``{}`` otherwise. A clear that raises is
        logged and cleared nothing, so the card falls back to what the gate
        says; the resume or reset around it goes ahead either way."""
        try:
            info = risk.clear_governor_pause()
        except Exception as exc:
            system_log.warning("governor clear failed: %s", type(exc).__name__)
            return {}
        return {} if info is None else {"": info}

    def _clear_governors_shared(self) -> dict:
        """The operator's clear: the shared engine (key "") and every per-user
        engine (keyed by user id), as `engine.clear_governor_pauses` walks
        them. ``{}`` when the walk itself raised."""
        try:
            return dict(self.engine.clear_governor_pauses())
        except Exception as exc:
            system_log.warning("governor clear failed: %s", type(exc).__name__)
            return {}

    def _entry_risk_beside(self, update: Update, risk) -> tuple[Any, bool]:
        """The RiskEngine this caller's own entries are gated on, when it is
        not ``risk``: ``(engine, False)``, ``(None, False)`` when it is ``risk``
        itself, ``(None, True)`` when it could not be read. The reading is
        `trade_gate.caller_risk`, the one /start's headline asks."""
        from bot.core.trade_gate import caller_risk
        own = caller_risk(self.engine, str(self._get_tg_id(update) or ""))
        if own is None:
            return None, callable(getattr(self.engine, "risk_for", None))
        return (None, False) if own is risk else (own, False)

    @staticmethod
    def _resume_gate_state(risk) -> Optional[str]:
        """trading_blocked_by after the reset: "" open, a reason string when
        entries are still refused, None when it could not be read."""
        try:
            return str(getattr(risk, "trading_blocked_by", "") or "")
        except Exception as exc:
            system_log.warning("/resume: entry gate unreadable after reset: %s", exc)
            return None

    @guard("halt")
    async def _cmd_emergency_stop(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Emergency stop confirmation prompt."""
        # Operator only. The confirm button runs engine.emergency_halt_all(),
        # which halts every engine, clears queued ideas and FLATTENS EVERY
        # ACCOUNT — operator and per-user alike. Gated here as well as on the
        # callback so the button is never offered to somebody who cannot press
        # it: a confirm prompt that refuses on confirm is its own defect.
        if not self._is_operator(update):
            await self._refuse_shared_control(update, "emergency_stop")
            return
        rendered = wr_emergency_stop(live=CONFIG.is_live())
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("\u26d4 CONFIRM STOP", callback_data="emergency_confirm"),
             InlineKeyboardButton("\u21a9\ufe0f Cancel", callback_data="emergency_cancel")],
        ])
        await self._send(update, rendered["text"], reply_markup=kb)


def _note_background_scan(task: "asyncio.Future") -> None:
    """Retrieve the outcome of an interactive scan nobody may be awaiting.

    `/latest_signal` stops waiting at its timeout and leaves the scan running
    (see the shield there). A scan that then fails has no caller to raise to,
    and an exception nobody retrieves is reported by asyncio as "never
    retrieved" at garbage collection, long after and far from its cause. The
    class name is logged, never the text: a driver message can carry a URL
    or a request.
    """
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.warning("Interactive scan failed: %s", type(exc).__name__)
