"""The inline-button dispatcher — a slice out of the handler.

`_handle_callback` is where every button tap lands: trade confirm and
reject, the drift-retry offer, position close and detail, the War Room
menu and the dashboard panes, pause/resume/stop, the yield actions, the
policy confirm, the duel picks, the language picker, and the admission
buttons. It authenticates the tap (`_check_auth`, the owner check on
trade callbacks, `_control_scope` on the stop/start ones) and then hands
off to the command that owns the surface — which is why its host contract
below names methods on five other groups as well as the handler's own.
Its behaviour is covered where it always was (`test_callback_owner_guard_is_fail_closed`,
`test_closeall_confirm_tg2b`, `test_pending_order_desync`, `test_audit_fixes_batch_1`,
`test_shared_engine_controls_are_operator_only`, `test_user_admission`);
`tests/test_handler_mixins.py` holds this class to the split's rules.
`tests/test_journal_records_live_closes.py` drives the exchange-direct
close: a priced fill is journaled, an unpriced one is not.

`safe_mode_notice` moved with it because the Safe Mode button is its only
caller: the text says the button is wired to nothing and points at the two
controls that act, and `tests/test_risk_controls_report_what_happened.py`
reads it from here.

A mixin, not a leaf: everything here reads `self.engine` or `self.users`
and answers through `self._send`. The two pieces of state it owns — the
confirmed-callback ids that make a double tap idempotent, and the pending
limit-price prompts the free-text intercept completes — are declared on the
mixin, not on the host.
"""
from __future__ import annotations

import asyncio
import html
import logging
from typing import TYPE_CHECKING, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from bot.config import CONFIG
from bot.core.earn_account import EarnAccount, earn_account_line
from bot.core.live_executor import display_symbol as pair_symbol
from bot.core.paper_book_view import PAPER_TAG, paper_ident, split_paper_ident
from bot.core.position_telemetry import (
    confidence_on_entry,
    entered_at,
    format_level,
    format_rr,
    live_rr,
    price_on_record,
)
from bot.core.time_exits import TimeExitPlan, position_time_exit_line, time_exit_line
from bot.core.trade_costs import entry_rate_pct, exit_rate_pct, fee_usd
from bot.formatters.drift_offer import (
    atr_from_ohlcv,
    flatten_headline,
    flatten_venue_note,
    paper_close_price,
    reanalyzed_idea,
    render_reanalyzed_offer,
    venue_fill_price,
)
from bot.formatters.money import signed_usd
from bot.formatters.rich_cards import display_symbol, fetch_analysis_data, market_context_line, rsi_label
from bot.nlp.button_actions import required_permission
from bot.skills.menu_keyboards import _KB_DASH, _KB_WARROOM
from bot.skills.scan_skill import callback_confirm_reject as _scan_callback
from bot.utils.candles import drop_forming_candle
from bot.utils.exc_text import _safe_exc_text
from bot.utils.i18n import SUPPORTED_LANGS, get_user_lang, set_user_lang, t
from bot.utils.leveraged_return import (
    _leveraged_pnl_usd,
    _leveraged_return_pct,
    position_leverage,
)
from bot.utils.logger import audit, system_log
from bot.utils.user_store import is_vouchable
from bot.warroom.warroom_bot import render_emergency_stop as wr_emergency_stop
from bot.warroom.warroom_bot import render_pause as wr_pause
from bot.warroom.warroom_bot import render_start as wr_start
from bot.warroom.warroom_bot import render_strategy_mode as wr_strategy_mode

if TYPE_CHECKING:
    from bot.core.engine import RuneClawEngine
    from bot.marketing.channel_forwarder import ChannelForwarder
    from bot.skills.chat_runtime import RateLimiter
    from bot.utils.user_store import UserStore

logger = logging.getLogger(__name__)


def safe_mode_notice() -> str:
    """What the "Safe Mode" button says, now that it says something true.

    IT CHANGED NO STATE. The handler sent "Safe mode is on. I'll only take
    high-confidence setups from here." and wrote an audit record with
    result="OK" — a tamper-evident entry asserting a risk control was
    activated, for a control that does not exist. No threshold moved, no flag
    was set, nothing read it afterwards.

    The button sits between Pause and Stop Bot, both of which really act. That
    is what made it dangerous rather than merely wrong: an operator reaching
    for "make me safer" during a drawdown could press it, be told they were
    safer, and NOT press the one that works. A decoy on a risk panel costs
    more than a missing button.

    So it names what it is and routes to the controls that do act. Building a
    real safe mode — a reduce-only latch, a confidence floor — is a product
    decision about what the words should mean, and inventing one here would be
    the same overclaim wearing a different hat.
    """
    return (
        "⚠️ <b>Safe Mode is not wired to anything.</b>\n\n"
        "This button changed no setting. It previously reported that it had, "
        "which is worse than doing nothing — so it now says so instead.\n\n"
        "<b>What actually reduces risk right now:</b>\n"
        "• <b>Pause</b> — stops new entries. Open positions stay open "
        "and stay monitored.\n"
        "• <b>Stop Bot</b> — trips the breaker, clears queued ideas and "
        "flattens every account.\n\n"
        "<i>Use /risk to see what is currently blocking trades.</i>"
    )


def _level_row(label: str, price: Optional[float],
               dist_pct: Optional[float], tag: str) -> str:
    """One SL / TP row on the position card, or the absence of one.

    `price` has already been through `price_on_record`, so ``None`` here is a
    level THE RECORD DOES NOT HOLD. Printing it as a price said two false
    things at once: `SL <code>0.000000</code>` reads as a stop placed at zero,
    and the distance beside it -- `abs(mark - 0) / mark` -- said that stop was
    100% away, i.e. this position has the whole price to fall before it is
    touched. On a card an operator opens because they do not know what is out
    there, that is the most reassuring possible rendering of the least
    protected possible position.

    THE TAG GOES WITH IT. "bot-managed" is the tag for an SL the bot holds
    locally rather than on the venue; over a level nobody recorded it claims
    the bot is managing a stop that does not exist -- the same "bot-managed
    beside stop none on record" shape the instrument row was cured of.
    """
    if price is None:
        return f"{label} {format_level(None)}"
    _d = f" ({dist_pct:.1f}%)" if dist_pct is not None else ""
    return f"{label} {format_level(price)}{_d} {tag}"


def book_untracked_exchange_close(engine, executor, pos) -> None:
    """Ledger a close the executor was not tracking, and journal it when priced.

    The Close button's exchange-direct fallback handles a position that was
    never in ``open_positions``. The executor's own close paths journal by
    firing ``on_position_closed``. This one appended the ledger row and
    stopped, so a fill the venue priced while the bot was up sat in the
    executor — and in the weekly review's gap — and not in the journal.

    An unpriced close (``pnl_usd is None``) is still ledgered and still not
    journaled. The gap counts executor rows the journal does not hold;
    writing it as $0 would make that gap read 0.

    A duplicate the ledger refuses is not a second close, so it is not a
    second journal row either. This does not call ``_on_live_position_closed``:
    that hook also feeds the account loss breakers, and this path did not.
    """
    from bot.core.engine import RuneClawEngine

    kept = bool(executor._append_closed_trade(pos))
    tid = getattr(pos, "trade_id", None)
    in_book = any(
        getattr(row, "trade_id", None) == tid
        for row in (getattr(executor, "_closed_trades", None) or ()))
    if not kept and not in_book:
        return
    uid = str(getattr(executor, "user_id", "") or "")
    RuneClawEngine.journal_live_close(engine, pos, uid)


def record_exchange_direct_close(engine, executor, *, ep, ep_sym, ep_clean, side,
                                 entry_price, contracts, margin, leverage,
                                 fill_price, gross_pnl, commission, net_pnl,
                                 now=None) -> bool:
    """Book the Close button's exchange-direct close. True when it booked.

    Lifted out of `_handle_callback` so a test can drive it: the call that
    journals a priced close sat inside a 400-line handler no test runs, and
    restoring a bare `executor._append_closed_trade` there would have passed
    every test. A close reconciliation already recorded for the same symbol
    and side in the last five minutes is not booked a second time under a
    different trade id. Unpriced figures stay None (see
    `book_untracked_exchange_close`).
    """
    from datetime import datetime, timezone

    from bot.core.live_executor import LivePosition

    now = now or datetime.now(timezone.utc)
    for ct in executor._closed_trades:
        ct_clean = ct.symbol.replace("/", "").replace(":USDT", "")
        if ct_clean == ep_clean and ct.direction == side:
            ct_closed = ct.closed_at
            if ct_closed and (now - ct_closed).total_seconds() < 300:
                return False
    ts = ep.get("timestamp")
    opened_at = datetime.fromtimestamp(ts / 1000, tz=timezone.utc) if ts else now
    closed_pos = LivePosition(
        trade_id=f"TI-manual-{ep_clean}-{int(now.timestamp())}",
        symbol=ep_sym,
        direction=side,
        entry_price=entry_price,
        quantity=contracts,
        cost_usd=margin,
        stop_loss=0,
        take_profit=0,
        leverage=leverage,
        status="closed",
        close_price=fill_price,
        gross_pnl=(None if gross_pnl is None else round(gross_pnl, 4)),
        commission=(None if commission is None else round(commission, 4)),
        pnl_usd=(None if net_pnl is None else round(net_pnl, 4)),
        opened_at=opened_at,
        closed_at=now,
    )
    book_untracked_exchange_close(engine, executor, closed_pos)
    return True



def paper_close_emoji(pnl) -> str:
    """Green for a gain, red for a loss, and white for a close at exactly
    zero: green says "in profit", which a flat close is not."""
    if pnl is None:
        return "\u26aa"
    return "\U0001f7e2" if pnl > 0 else "\U0001f534" if pnl < 0 else "\u26aa"


def paper_close_size_line(notional: float, leverage) -> str:
    """The SIZE line of a paper close: the margin, as /positions prints it,
    with the leverage and the notional beside it.

    It printed the notional alone as "Size", so a position /positions showed
    as "$283.61 | 5x" closed as "Size: $1,418.05" (2026-10-19). With no
    leverage on record the notional is all there is, and it is named so.
    """
    lev = leverage if isinstance(leverage, (int, float)) and not isinstance(leverage, bool) else None
    if lev is None or lev <= 0:
        return f"- Notional: <code>${notional:,.2f}</code>"
    return (f"- Size: <code>${notional / lev:,.2f}</code> | {lev:g}x "
            f"(<code>${notional:,.2f}</code> notional)")


def paper_close_card_data(pair: str, closed_trade, hold_h: float) -> dict:
    """What the close card is handed for a PAPER close.

    The live close has sent `render_close_card` a picture since the card
    existed; the paper close sent text alone, so the two books closed in two
    voices (2026-10-19). This is the paper book's record in the keys the
    card reads: margin is the collateral (notional / leverage), as
    `/positions` and the size line print it; the hero percent is the net
    return on that margin, the basis the card prefers; an exit the book did
    not record stays None, which the card prints as "unread".
    """
    lev = getattr(closed_trade, "leverage", None)
    if isinstance(lev, bool) or not isinstance(lev, (int, float)) or lev <= 0:
        lev = None
    notional = float(closed_trade.quantity) * float(closed_trade.entry_price)
    margin = notional / lev if lev else notional
    net = closed_trade.pnl
    direction = getattr(closed_trade.direction, "value", closed_trade.direction)
    conf = confidence_on_entry(closed_trade)
    return {
        "symbol": pair,
        "opened_at": entered_at(closed_trade),
        "confidence": conf.value if conf else None,
        "confidence_basis": conf.basis if conf else None,
        "direction": str(direction).upper(),
        "reason": "manual",
        "entry": closed_trade.entry_price,
        "exit": closed_trade.exit_price,
        "pnl_usd": net,
        "fees": closed_trade.commission,
        "margin_usd": margin,
        "leverage": lev or 1,
        "hold_time": f"{hold_h:.1f}h" if hold_h > 0 else "",
        "pnl_pct_margin_net": (net / margin * 100.0) if margin > 0 and net is not None else None,
    }


class CallbackHandler:
    """Every button tap, authenticated and routed. Host contract below; methods after."""

    #: Callback ids already acted on, so a double tap on Confirm cannot place
    #: a second order — the mixin's own state, declared so the type checker
    #: knows it exists (created on first use).
    _confirmed_ids: set[str]
    #: Users mid-way through typing a limit price for a pending idea, keyed by
    #: user id; the free-text intercept on the host completes them.
    _pending_limit_input: dict

    if TYPE_CHECKING:
        # Provided by TelegramHandler or one of the groups it is composed of,
        # and ONLY declared here — declarations, never bodies;
        # tests/test_handler_mixins.py checks every name against what the
        # composed handler really provides.
        engine: RuneClawEngine
        forwarder: ChannelForwarder
        users: UserStore
        _limiter: RateLimiter
        _last_pane: dict[int, str]

        async def _send(self, update: Update, text: str,
                        reply_markup=None, edit: bool = False) -> None: ...

        async def _send_photo(self, update: Update, png: bytes, caption: str,
                              reply_markup=None) -> bool: ...

        async def _refuse_shared_control(self, update: Update, command: str) -> None: ...

        async def _v21trade_tap(self, update: Update, data: str) -> None: ...

        async def _v21open_tap(self, update: Update, data: str) -> None: ...

        async def _request_operator_admission(self, tg_id: str, name: str, ctx) -> bool: ...

        async def _render_pane(self, pane: str, user_id: Optional[str] = None) -> str: ...

        def _get_tg_id(self, update: Update) -> str: ...

        def _lang(self, update: Update) -> str: ...

        def _is_admin(self, update: Update) -> bool: ...

        def _is_operator(self, update: Update) -> bool: ...

        def _check_auth(self, update: Update) -> bool: ...

        def _admit_newcomer(self, update: Update) -> bool: ...

        def _caller_executor(self, update: Update): ...

        def _control_scope(self, update: Update): ...

        def _can_trade_live(self, tg_id) -> bool: ...
        def _confirm_is_practice(self, tg_id) -> bool: ...

        def _live_refusal_key(self) -> str: ...

        def _footer(self) -> str: ...

        @staticmethod
        def _callback_owner_ok(caller_uid: str | None, expected_uid: str | None) -> bool: ...

        @staticmethod
        def _uid_matches(caller_uid: str | None, expected_uid: str | None) -> bool: ...

        @staticmethod
        def _split_pos_close_owner(rest: str) -> tuple[str, str | None]: ...

        # On the other groups: the surfaces a button hands off to.
        async def _apply_policy_callback(self, update: Update, data: str) -> None: ...

        async def _handle_duel_callback(self, update, data: str) -> None: ...

        async def _flatten_all_accounts(self, update: Update) -> None: ...

        async def _cmd_latest_signal(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None: ...

        async def _first_minute_language_tap(self, update: Update, code: str) -> None: ...

        async def _first_minute_signal_tap(self, update: Update) -> None: ...

        async def _first_minute_alerts_tap(self, update: Update) -> None: ...

        async def _pattern_alerts_tap(self, update: Update, choice: str) -> None: ...

        async def _signal_settings_tap(self, update: Update, data: str) -> None: ...

        async def _send_full_help(self, update: Update) -> None: ...

        async def _cmd_open_positions(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None: ...

        async def _cmd_orders(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None: ...

        async def _cmd_performance(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None: ...

        async def _cmd_risk(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None: ...

        async def _cmd_strategy(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None: ...

        def _engine_free_usdt(self) -> Optional[float]: ...

        async def _free_usdt_for(self, acct: EarnAccount) -> Optional[float]: ...

        async def _earn_button_account(self, update: Update, tag: str) -> Optional[EarnAccount]: ...

        def _yield_client(self): ...

    async def _report_manual_close(self, update: Update, executor, lp, pair: str,
                                   result) -> bool:
        """Tell the user what a "close X" request did, from close_position's ANSWER.

        close_position signals failure by RETURN VALUE and answers "kept OPEN"
        for a close it could not complete. This used to know only "CLOSE
        FAILED", so a kept-open answer rendered a "closed" card with a $0.00
        PnL nobody measured; then its closed branch trusted the shared close
        slot on the SYMBOL alone, so an earlier close of the same symbol — or
        none at all, for a close booked without a card or a cancelled pending
        order — rendered as this one, and its text fallback rebuilt a card
        from the position record with ``pnl_usd or 0``.

        Three rules: read the verdict first; render a card only for THIS
        trade's close (the slot carries the trade id, and the answer itself
        says when no card was built); otherwise print the answer, which is
        the honest text — it carries the fill, the PnL line (or UNPRICED) and
        how the close was verified.

        Returns whether the position is GONE. The caller strips the message's
        buttons on the strength of it: extracting this block dropped the two
        `break`s that used to skip that, so a failed close answered "the
        position is still open" on a message whose Close button had just been
        taken away — the one path where the operator needs it most.
        """
        from bot.core.order_state import close_card_is_wrong, flatten_outcome

        _outcome = flatten_outcome(result)
        shown = html.escape(str(result)[:700])
        if _outcome == "failed":
            await self._send(
                update,
                f"\u274c Close failed for <b>{html.escape(pair)}</b> "
                f"\u2014 the position is still open.\n"
                f"<code>{shown}</code>",
                edit=True)
            return False
        if _outcome == "kept_open":
            # One bucket, two truths: kept open in whole or in part, OR not
            # this request's to close — already closed, or closing under
            # another path (a second tap while the first close holds the
            # per-trade lock lands here). Quote the answer; asserting "kept
            # it open" over a position another path just closed was false.
            await self._send(
                update,
                f"\u26a0\ufe0f <b>{html.escape(pair)}</b> was NOT closed by this "
                f"request \u2014 close_position answered:\n"
                f"<code>{shown}</code>\n"
                f"Review it on the venue.",
                edit=True)
            return False
        # closed. Only THIS close's card: the slot is last-write-wins and is
        # written only when a card was built, so match on the trade id and
        # honour an answer that says no card exists.
        close_data = getattr(executor, "_last_close_data", None)
        _slot_id = close_data.get("trade_id") if isinstance(close_data, dict) else None
        _this_id = getattr(lp, "trade_id", None)
        if (not isinstance(close_data, dict)
                or _slot_id is None or _this_id is None or _slot_id != _this_id
                or close_card_is_wrong(result)):
            # `!=` alone let two ABSENT ids match and render the card; the
            # guard exists to establish identity, and absent is not identity.
            close_data = None
        close_png = None
        if close_data:
            try:
                from bot.formatters.signal_card import render_close_card
                close_png = render_close_card(close_data)
            except Exception:
                pass
        if close_png:
            from bot.formatters.signal_card import humanize_close_reason
            # Tri-state — see the /close caption above.
            pnl_val = close_data.get("pnl_usd")
            pnl_emoji, reason_short = humanize_close_reason(
                close_data.get("reason", "manual"), pnl_val)
            _pnl_txt = ("unread" if pnl_val is None
                        else f"{signed_usd(pnl_val)}")
            cap = (f"{pnl_emoji} <b>{html.escape(pair)}</b> CLOSED\n"
                   f"PnL: {_pnl_txt} | {html.escape(reason_short)}")
            await self._send_photo(update, close_png, cap)
            return True
        # No card for THIS close: the answer is the record. It already says
        # CLOSED (or CANCELLED, for a pending order that never filled) and
        # carries the numbers that were measured — nothing is rebuilt from
        # the position record, where a missing PnL used to print as $+0.00.
        await self._send(update, html.escape(str(result)[:3500]), edit=True)
        return True

    async def _handle_callback(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        try:
            await query.answer()
        except Exception:
            # Telegram expires callback queries after ~15s; a tap retried after
            # a lag (or redelivered after a TimedOut) raises BadRequest "query
            # is too old" HERE — before any real work. Answering only clears
            # the client's loading spinner, so a stale one is cosmetic: never
            # abort the button's actual action for it, and never page the
            # operator with "Something broke" over an expired tap.
            pass

        # M-18 FIX: rate limit callback buttons
        uid = update.effective_user.id if update.effective_user else 0
        if not self._limiter.allow(uid):
            return  # rate limited

        # A button is a door too: a newcomer tapping one on a forwarded card is
        # admitted to paper like any other first touch (PAPER_AUTO_ACCEPT).
        if not self._check_auth(update) and self._admit_newcomer(update):
            pass
        if not self._check_auth(update):
            # "Your account is not linked. Use /start to register." was wrong
            # for the common case: they usually ARE registered — /start created
            # the record — and the allowlist is what refused them. Sending them
            # to re-run the command that already worked reads as a broken bot.
            from bot.formatters.onboarding import access_denied_notice
            _cb_id = self._get_tg_id(update)
            _notified = await self._request_operator_admission(
                _cb_id,
                (update.effective_user.first_name
                 if update.effective_user else ""),
                ctx)
            # THROUGH THE CHOKEPOINT. `query.edit_message_text` by hand
            # skips `reply_safe`, the 4000-char split, the HTML->plain
            # fallback and the transcript capture — `_send` has all four
            # and already takes this exact edit path.
            await self._send(
                update,
                access_denied_notice(_cb_id, operator_notified=_notified,
                                     lang=self._lang(update)),
                edit=True)
            return

        data = query.data or ""
        chat_id = update.effective_chat.id

        # ── Audit F-11: destructive callbacks require role permission ──
        # _check_auth (allowlist-gated) above stops strangers; this stops an
        # authorized non-privileged user from pausing, emergency-stopping,
        # switching strategy mode or CLOSING A POSITION via an inline button.
        #
        # The map moved to `bot/nlp/button_actions.py` beside `BUTTON_ACTIONS`.
        # It was five literals local to this method, so nothing could read the
        # rule a caller is gated by and nothing could notice a door missing
        # from it -- `pos_close_` was, and a `viewer` closed the operator's
        # live position with it. The module states that history; the guard is
        # `tests/test_a_close_button_needs_a_permission.py`, which requires
        # every `BUTTON_ACTIONS` row to be declared gated or declared harmless
        # WITH A REASON, so the next branch added here cannot be acquitted by
        # nobody having thought about it.
        _required_perm = required_permission(data)
        if _required_perm and not self.users.has_permission(self._get_tg_id(update), _required_perm):
            role = (self.users.get(self._get_tg_id(update)) or {}).get("role", "pending")
            await self._send(update,
                f"\U0001f512 Your role (<code>{role}</code>) cannot perform this action.",
                edit=True)
            audit(system_log, f"Destructive callback denied: {data}",
                  action="callback_denied", result="DENIED",
                  data={"data": data, "role": role})
            return

        # ── Admit a user who was turned away (admin only) ────
        # The operator's half of the access request. Same authority as
        # /approve — _is_admin-gated, attributed, audited — so a person can be
        # let in with one tap instead of an env edit and a redeploy, which is
        # what "add a user" used to cost.
        if data.startswith("admit:"):
            target_id = data.split(":", 1)[1].strip()
            if not self._is_admin(update):
                await self._send(update,
                                 f"\U0001f512 {t('admin_only', self._lang(update))}",
                                 edit=True)
                return
            if not is_vouchable(target_id):
                await self._send(update,
                                 f"\U0001f534 {t('invalid_tg_id_numeric', self._lang(update))}",
                                 edit=True)
                return
            granted = self.users.authorize(target_id, role="trader",
                                           by=self._get_tg_id(update))
            if not granted:
                await self._send(update,
                                 f"\U0001f534 {t('approve_failed', self._lang(update), id=html.escape(target_id))}",
                                 edit=True)
                return
            _target = self.users.get(target_id) or {}
            await self._send(update,
                f"✅ <b>{html.escape(_target.get('name') or 'User')}</b> "
                f"(<code>{target_id}</code>) is in — role <code>trader</code>, "
                f"paper trading.\n"
                f"<i>Live trading is a separate permission; this does not "
                f"grant it.</i>", edit=True)
            try:
                await ctx.bot.send_message(
                    chat_id=int(target_id),
                    text=t("reg_admitted_notice",
                           get_user_lang(self.users, target_id), role="trader"),
                    parse_mode="HTML")
            except Exception as exc:
                # Say the ping failed rather than letting the operator assume
                # the person knows. The admission itself already succeeded.
                system_log.warning("admit notice to %s failed: %s", target_id, exc)
                await self._send(update,
                    "⚠️ Approved, but I couldn't message them — "
                    "they may not have opened a chat with me yet.")
            return

        # ── Language switch callback ─────────────────────────
        if data.startswith("lang:"):
            new_lang = data.split(":", 1)[1]
            tg_id = self._get_tg_id(update)
            if new_lang in SUPPORTED_LANGS:
                set_user_lang(self.users, tg_id, new_lang)
                # THROUGH THE CHOKEPOINT. `query.edit_message_text` by hand
                # skips `reply_safe`, the 4000-char split, the HTML->plain
                # fallback and the transcript capture — `_send` has all four
                # and already takes this exact edit path.
                await self._send(update, t("lang_switched", new_lang), edit=True)
            return

        # ── The first minute (start_commands): language, signal, alerts ──
        # The signal and alert taps were gated above on the permission their
        # commands ask (`CALLBACK_PERMISSION`); the language tap needs none,
        # as `lang:` needs none.
        if data.startswith("onb:lang:"):
            await self._first_minute_language_tap(update, data.split(":", 2)[2])
            return
        if data == "onb:v21":
            await self._first_minute_signal_tap(update)
            return
        if data == "onb:alerts":
            await self._first_minute_alerts_tap(update)
            return

        # ── Pattern signals: the card's "Alerts: on/off" button ──
        # Gated above on `scan`, what /chartpatterns asks; the branch applies the
        # flag and the admin preview (`PatternCommands._pattern_alerts_tap`).
        if data.startswith("patal:"):
            await self._pattern_alerts_tap(update, data.split(":", 1)[1])
            return

        # ── /signals settings: one source's Telegram switch ──
        # Gated above on `scan`, what /signals asks; the branch flips the
        # TAPPER's own switch on the website and never email.
        if data.startswith("sigp:"):
            await self._signal_settings_tap(update, data)
            return

        # ── More, under /help: the whole reference ──
        if data == "help:more":
            await self._send_full_help(update)
            return

        # ── Daily Duel: a call on one of today's rounds ──
        if data.startswith("duel:"):
            await self._handle_duel_callback(update, data)
            return

        # ── Guardian intent-policy authoring confirm buttons ──
        if data.startswith("policy_"):
            await self._apply_policy_callback(update, data)
            return

        # ── Stance proposal declined ─────────────────────────
        if data == "stance_keep":
            from bot.config import RUNTIME as _rt
            await self._send(update,
                f"👍 Keeping <b>{_rt.strategy_mode.capitalize()}</b> — "
                "nothing changed.", edit=True)
            return

        # ── Fixed-term Earn LOCK buttons (a money path, DOUBLE-confirm) ──
        # Step 1 (yldf:1:...) re-fetches the live catalog and shows the FINAL
        # confirm with the lock END date; step 2 (yldf:2:...) is the only
        # place a fixed-term subscription executes. Buttons carry
        # coin/productId/days and the account's owner tag, never an amount —
        # execute_stake_fixed recomputes, reserve-clamps, and re-validates
        # the product live, and `_earn_button_account` re-resolves WHOSE
        # account at press time and refuses a tag that is not the presser's.
        if data.startswith("yldf:"):
            parts = data.split(":")
            if len(parts) < 5 or parts[1] not in ("1", "2"):
                await self._send(update,
                    "Cancelled — nothing was moved.", edit=True)
                return
            step, f_coin, f_pid = parts[1], parts[2].upper(), parts[3]
            try:
                f_days = int(parts[4])
            except ValueError:
                await self._send(update,
                    "Bad lock term — nothing was moved.", edit=True)
                return
            earn = await self._earn_button_account(
                update, parts[5] if len(parts) > 5 else "")
            if earn is None:
                return
            from bot.core.yield_radar import MIN_IDLE_USD, build_report, execute_stake_fixed, lock_end_date
            client = earn.client
            if step == "1":
                report = await asyncio.to_thread(
                    build_report, client, await self._free_usdt_for(earn))
                row = (None if report.error else
                       next((r for r in report.rows if r.coin == f_coin), None))
                term = next(
                    (t_ for t_ in ((row.fixed_terms if row else []) or [])
                     if str(t_.get("product_id")) == f_pid
                     and int(t_.get("days", 0)) == f_days), None)
                if (report.error or row is None or term is None
                        or row.stakeable_usd < MIN_IDLE_USD):
                    await self._send(update,
                        "🟡 That fixed-term option is no longer available "
                        "(or nothing stakeable after the reserve) — nothing "
                        "was moved. /stake fixed shows live terms.", edit=True)
                    return
                end = lock_end_date(f_days)
                kb = InlineKeyboardMarkup([
                    [InlineKeyboardButton(
                        f"🔒 YES — lock until {end}",
                        callback_data=f"yldf:2:{f_coin}:{f_pid}:{f_days}:{earn.tag}")],
                    [InlineKeyboardButton("❌ Cancel", callback_data="yld:x")],
                ])
                await self._send(update,
                    "⚠️ <b>FINAL CONFIRM — fixed-term lock</b>\n"
                    + earn_account_line(earn) + "\n\n"
                    f"Lock ≈<code>${row.stakeable_usd:,.2f}</code> "
                    f"<b>{f_coin}</b> @ <code>{term['apy']:.2f}%</code> for "
                    f"<b>{f_days} days</b>.\n"
                    f"⛔ <b>NOT redeemable until {end} (UTC)</b> — the funds "
                    "cannot be withdrawn, traded, or used as margin before "
                    "that date.\n"
                    "<i>The exact amount is recomputed and reserve-clamped "
                    "when you press the button.</i>",
                    reply_markup=kb, edit=True)
                return
            # step == "2" — the ONLY place a fixed-term lock executes.
            await self._send(update, "⏳ Executing fixed-term lock…", edit=True)
            res = await asyncio.to_thread(
                execute_stake_fixed, client, f_coin, f_pid, f_days,
                await self._free_usdt_for(earn))
            # The sealed record names the account it acted on — the owner
            # and a key fingerprint, never the key — beside who tapped.
            audit(system_log, f"Earn FIXED lock {f_coin} {f_days}d via double-confirm",
                  action="earn_action_fixed", result="OK" if res.ok else "FAIL",
                  data={"cb": data, "detail": res.message,
                        "by": self._get_tg_id(update), **earn.record()})
            icon = "✅" if res.ok else "🔴"
            await self._send(update,
                f"{icon} <b>Fixed-term lock {f_coin}</b>\n"
                + earn_account_line(earn) + "\n"
                f"{html.escape(res.message)}\n\n"
                "<i>/yield shows the radar. Fixed terms cannot be redeemed "
                "early.</i>", edit=True)
            return

        # ── Earn stake/redeem confirm buttons (a money path) ──
        # The /stake and /unstake commands only PROPOSE; this is the sole
        # place funds actually move. Buttons carry the coin/productId and the
        # account's owner tag, never an amount — execute_* recomputes and
        # clamps from live balances, so a stale button can never over-stake,
        # and `_earn_button_account` re-resolves WHOSE account at press time:
        # the presser's role, the presser's linked keys, and the tag the plan
        # was built with, so nobody executes a plan over somebody else's book.
        if data.startswith("yld:"):
            parts = data.split(":")
            action = parts[1] if len(parts) > 1 else ""
            if action == "x" or len(parts) < 3:
                await self._send(update,
                    "Cancelled — nothing was moved.", edit=True)
                return
            if action not in ("s", "r"):
                await self._send(update, "Unknown Earn action.", edit=True)
                return
            earn = await self._earn_button_account(
                update, parts[3] if len(parts) > 3 else "")
            if earn is None:
                return
            from bot.core.yield_radar import execute_stake, execute_unstake
            client = earn.client
            await self._send(update, "⏳ Executing Earn action…", edit=True)
            if action == "s":
                verb = f"Stake {parts[2]}"
                res = await asyncio.to_thread(
                    execute_stake, client, parts[2], await self._free_usdt_for(earn))
            else:
                verb = "Redeem"
                res = await asyncio.to_thread(execute_unstake, client, parts[2])
            audit(system_log, f"Earn {verb} via confirm button",
                  action="earn_action", result="OK" if res.ok else "FAIL",
                  data={"cb": data, "detail": res.message,
                        "by": self._get_tg_id(update), **earn.record()})
            icon = "✅" if res.ok else "🔴"
            await self._send(update,
                f"{icon} <b>{verb}</b>\n" + earn_account_line(earn) + "\n"
                f"{html.escape(res.message)}\n\n"
                "<i>/stake shows the plan · /unstake redeems.</i>", edit=True)
            return

        # ── War Room menu callbacks ──────────────────────────

        if data == "open_warroom":
            rendered = wr_start()
            kb = _KB_WARROOM
            # THROUGH THE CHOKEPOINT. `query.edit_message_text` by hand
            # skips `reply_safe`, the 4000-char split, the HTML->plain
            # fallback and the transcript capture — `_send` has all four
            # and already takes this exact edit path.
            await self._send(update, rendered["text"], reply_markup=kb, edit=True)
            return

        if data == "latest_signal":
            # Delegate to the command handler
            await self._cmd_latest_signal(update, ctx)
            return

        if data == "performance":
            await self._cmd_performance(update, ctx)
            return

        if data == "risk_control":
            await self._cmd_risk(update, ctx)
            return

        if data == "strategy_mode":
            await self._cmd_strategy(update, ctx)
            return

        if data == "positions":
            await self._cmd_open_positions(update, ctx)
            return

        if data == "orders":
            await self._cmd_orders(update, ctx)
            return

        # ── Risk panel callbacks ─────────────────────────────

        if data == "risk_safe_mode":
            await self._send(update, safe_mode_notice(), edit=True)
            # NOT "activated", and not result="OK". The old line sealed a
            # claim that a risk control had been switched on into the
            # tamper-evident chain, every time somebody pressed a button that
            # did nothing.
            audit(system_log, "Safe mode button pressed — no state change "
                              "(not implemented)",
                  action="safe_mode", result="NOOP")
            return

        if data == "risk_pause":
            # Same authority as /pause. The permission map above gates this on
            # `halt`, which is a ROLE check — it says the caller may pause
            # something, not that they may pause EVERYBODY. The button and the
            # command must not disagree about that, or the gate is decorative.
            _risk, _scope = self._control_scope(update)
            if _risk is None:
                await self._refuse_shared_control(update, "pause")
                return
            _risk.emergency_halt("pause_risk_panel")
            rendered = wr_pause(scope=_scope)
            await self._send(update, rendered["text"], edit=True)
            audit(system_log, "Bot paused via risk panel", action="pause",
                  result="OK", data={"scope": _scope})
            return

        if data == "risk_emergency_stop":
            rendered = wr_emergency_stop(live=CONFIG.is_live())
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("Yes, stop everything", callback_data="emergency_confirm"),
                 InlineKeyboardButton("Cancel", callback_data="emergency_cancel")],
            ])
            await self._send(update, rendered["text"], reply_markup=kb, edit=True if query.message else False)
            return

        if data == "emergency_confirm":
            # GLOBAL KILL-SWITCH: halt the shared engine AND every per-user risk
            # engine, clear queued ideas, and flatten EVERY account (operator +
            # per-user) — not just the operator.
            #
            # Operator only, mirroring /emergency_stop and the closeall_confirm
            # button beside it. The `halt` permission gate above is a role
            # check; this is the one that says whose accounts may be flattened.
            if not self._is_operator(update):
                await self._refuse_shared_control(update, "emergency_stop")
                return
            summary = await self.engine.emergency_halt_all("emergency_stop_telegram")

            close_summary = ""
            if summary.get("accounts"):
                parts = []
                for acct in summary["accounts"]:
                    parts.append(f"\n<b>{acct['account']}:</b>")
                    parts.extend(f"• {m[:100]}" for m in acct["messages"][:10])
                    venue_note = flatten_venue_note(acct)
                    if venue_note:
                        parts.append(f"\n↳ {venue_note[:160]}")
                close_summary = "\n\n<b>Position closes:</b>" + "".join(parts)

            await self._send(update,
                f"⛔ <b>EMERGENCY STOP</b>\n\n"
                f"• Circuit breaker: ON ({summary.get('engines_halted', 0)} engine(s))\n"
                f"• Pending ideas: cleared ({summary.get('pending_cleared', 0)})\n"
                f"• {flatten_headline(summary.get('accounts', []))}"
                f"{close_summary}\n\n"
                f"Use /reset when ready to restart — /resume clears only the shared "
                f"breaker and leaves the emergency halt flag set.",
                edit=True)
            audit(system_log, "EMERGENCY STOP executed", action="emergency_stop", result="OK")
            return

        if data == "emergency_cancel":
            await self._send(update,
                "\u21a9\ufe0f Emergency stop cancelled. Bot continues.",
                edit=True)
            return

        if data == "closeall_confirm":
            # TG-2b: the actual /closeall flatten runs ONLY after this confirm.
            # Perm-gated above (halt) AND admin-gated when the command was issued.
            if not self._is_admin(update):
                await self._send(update, "\ud83d\udd12 Admin only.", edit=True)
                return
            await self._flatten_all_accounts(update)
            audit(system_log, "closeall confirmed + executed",
                  action="close_all", result="OK")
            return

        if data.startswith("v21t:"):
            # The OK or Cancel of an admin v2.1 trading ticket. Role-gated
            # above (`admin`); the branch asks admin and private chat again,
            # and the desk finds a ticket only under the presser's own id.
            await self._v21trade_tap(update, data)
            return

        if data.startswith("v21o:"):
            # v2.1 Open: a board's Open button, or a card's Confirm or Cancel.
            # Role-gated above (`trade`); the branch asks the flag and a
            # private chat again, keeps a LIVE card an admin's (`_is_admin`
            # and the live permission), and finds a card only under the
            # presser's own id. Confirm is `engine.confirm_trade`.
            await self._v21open_tap(update, data)
            return

        if data.startswith("dupstrike:"):
            # /duplicates' tap: strike one close booked in a second book of
            # the operator's account. Admin only; the strike re-reads every
            # book before it takes anything out, and is audited.
            if not self._is_admin(update):
                await self._send(update, "\ud83d\udd12 Admin only.", edit=True)
                return
            from bot.core.duplicate_closes import (
                duplicates_card,
                find_duplicate_closes,
                strike_duplicate,
                strike_outcome_line,
            )
            outcome = strike_duplicate(self.engine, data.removeprefix("dupstrike:"),
                                       struck_by=self._get_tg_id(update))
            rest, buttons = duplicates_card(find_duplicate_closes(self.engine))
            dup_kb = (InlineKeyboardMarkup(
                [[InlineKeyboardButton(label, callback_data=f"dupstrike:{tok}")]
                 for label, tok in buttons]) if buttons else None)
            await self._send(update, f"{strike_outcome_line(outcome)}\n\n{rest}",
                             reply_markup=dup_kb, edit=True)
            return

        if data == "closeall_cancel":
            await self._send(update,
                "\u21a9\ufe0f Close-all cancelled. All positions untouched.",
                edit=True)
            return

        # ── Strategy mode callbacks ──────────────────────────

        if data.startswith("mode_"):
            # M-21 FIX: validate strategy mode against allowed values
            VALID_MODES = {"defensive", "balanced", "aggressive", "manual"}
            mode = data.removeprefix("mode_")
            if mode not in VALID_MODES:
                await self._send(update, "Invalid strategy mode.", edit=True)
                return
            from bot.core import settings_registry as _settings
            _settings.apply("strategy_mode", mode,
                            actor=f"telegram:{self._get_tg_id(update)}",
                            via="telegram", engine=self.engine)
            rendered = wr_strategy_mode(mode)
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("\U0001f6e1 Defensive", callback_data="mode_defensive"),
                 InlineKeyboardButton("\u2694\ufe0f Balanced", callback_data="mode_balanced")],
                [InlineKeyboardButton("\U0001f525 Aggressive", callback_data="mode_aggressive"),
                 InlineKeyboardButton("\U0001f9d8 Manual", callback_data="mode_manual")],
            ])
            # THROUGH THE CHOKEPOINT. `query.edit_message_text` by hand
            # skips `reply_safe`, the 4000-char split, the HTML->plain
            # fallback and the transcript capture — `_send` has all four
            # and already takes this exact edit path.
            await self._send(
                update,
                rendered["text"] + f"\n\n\u2705 Switched to <b>{mode.capitalize()}</b>",
                reply_markup=kb, edit=True)
            audit(system_log, f"Strategy mode: {mode}", action="mode_switch", result="OK")
            # Public mind-stream: stance changes are part of the agent's
            # visible personality (mode name only, no account detail).
            try:
                from bot.core.agent_feed import FEED
                FEED.emit("stance", f"Stance changed to {mode.capitalize()}",
                          data={"mode": mode})
            except Exception:
                pass
            return

        # ── Signal action callbacks ──────────────────────────

        if data.startswith("signal_watch_"):
            pair = data.removeprefix("signal_watch_")
            await self._send(update,
                f"\U0001f441 <b>Watching {html.escape(pair)}</b>\n\n"
                "You will be notified on trigger.",
                edit=True)
            return

        # ── Position callbacks ───────────────────────────────

        if data.startswith("pos_details_"):
            # A button on a `[PAPER]` card names the practice book
            # (`bot/core/paper_book_view.py`): the caller's live executor and
            # the venue are then never asked, so the same pair open live is
            # not the position this card describes.
            ident, _paper_only = split_paper_ident(data.removeprefix("pos_details_"))
            # ident can be a trade_id (TI-xxxx) or a pair name (EDGEUSDT)
            is_trade_id = ident.startswith("TI-")
            pair = ident  # fallback for display
            # Find the open position — check LIVE executor first
            user_id = self._get_tg_id(update)
            portfolio = self.engine.user_portfolios.get(user_id)
            pos_match = None
            is_live_pos = False

            _detail_ex = None if _paper_only else self._caller_executor(update)
            if CONFIG.is_live() and _detail_ex is not None:
                ident_clean = ident.replace("/", "").replace(":USDT", "")
                for lp in _detail_ex.open_positions:
                    if is_trade_id:
                        if lp.trade_id == ident:
                            pos_match = lp
                            is_live_pos = True
                            pair = lp.symbol.replace("/", "").replace(":USDT", "")
                            break
                    else:
                        lp_clean = lp.symbol.replace("/", "").replace(":USDT", "")
                        if lp_clean == ident_clean:
                            pos_match = lp
                            is_live_pos = True
                            pair = lp_clean
                            break

            if pos_match is None:
                # Both sides through the one pair reading: the id a card sent
                # may carry the settle suffix (a card sent before 2026-10-20
                # did, and so does a crafted one) and the asset always does.
                for p in portfolio.open_positions:
                    if pair_symbol(p.asset) == pair_symbol(ident):
                        pos_match = p
                        pair = pair_symbol(p.asset)
                        break

            # The button passes a trade_id (TI-xxxx). When local tracking has
            # gone stale — booked closed while the exchange still holds the
            # position (the "local tracking out of sync" case that made this
            # button say "position closed" while /livepositions showed it OPEN)
            # — resolve the SYMBOL from any local record (open OR closed) so the
            # exchange fallback below can match it by symbol instead of failing.
            _resolved_sym = None
            if is_trade_id and _detail_ex is not None:
                _rec = getattr(_detail_ex, "_positions", {}).get(ident)
                if _rec is None:
                    try:
                        _rec = next((c for c in _detail_ex.closed_positions
                                     if getattr(c, "trade_id", None) == ident), None)
                    except Exception:
                        _rec = None
                if _rec is not None:
                    _resolved_sym = getattr(_rec, "symbol", None)

            # Fallback: check exchange directly for untracked positions --
            # on the CALLER's account. This read `self.engine.live_executor`,
            # so with per-user live on, the `None` `_caller_executor` answered
            # above for a caller with no linked account (its whole isolation)
            # was walked past, and that caller was shown the OPERATOR's
            # position; a linked trader's stale position was looked up on the
            # operator's account too. The close branch below says why in its
            # own comment and was already right. Single-account mode is
            # unchanged: `_detail_ex` IS the operator's executor there.
            is_untracked = False
            if pos_match is None and CONFIG.is_live() and _detail_ex is not None:
                try:
                    exchange_fallback = await _detail_ex._get_exchange()
                    ex_positions = await exchange_fallback.fetch_positions()
                    ident_clean = ident.replace("/", "").replace(":USDT", "")
                    for ep in (ex_positions or []):
                        if not isinstance(ep, dict):
                            continue
                        contracts = float(ep.get("contracts") or 0)
                        if contracts <= 0:
                            continue
                        ep_sym = ep.get("symbol", "")
                        ep_clean = ep_sym.replace("/", "").replace(":USDT", "")
                        _rs_clean = (_resolved_sym or "").replace("/", "").replace(":USDT", "")
                        if (ep_clean == ident_clean or ep_sym == ident
                                or (_rs_clean and ep_clean == _rs_clean)):
                            # Build a lightweight mock object for rendering
                            from datetime import datetime, timezone
                            from types import SimpleNamespace
                            ts = ep.get("timestamp")
                            opened = datetime.fromtimestamp(ts / 1000, tz=timezone.utc) if ts else datetime.now(timezone.utc)
                            pos_match = SimpleNamespace(
                                entry_price=float(ep.get("entryPrice") or ep.get("info", {}).get("openPriceAvg") or 0),
                                quantity=contracts,
                                direction=(ep.get("side") or "long").upper(),
                                stop_loss=0,
                                take_profit=0,
                                opened_at=opened,
                                cost_usd=float(ep.get("initialMargin") or ep.get("collateral") or 0),
                                leverage=float(ep.get("leverage") or 1),
                                sl_order_id=None,
                                tp_order_id=None,
                                trade_id=ep_sym,
                                symbol=ep_sym,
                            )
                            is_live_pos = True
                            is_untracked = True
                            pair = ep_clean
                            break
                except Exception:
                    pass

            # Fetch live analysis data
            try:
                exchange = await self.engine.get_exchange()
            except Exception:
                exchange = None

            # The matched position's own symbol. The inverse of the display
            # name (`pair.replace("USDT", "/USDT")`) is kept only for a pair
            # nothing matched; on "QNTSTOCKUSDT:USDT" it made
            # "QNTSTOCK/USDT:/USDT", and no chart or analysis came back.
            _own = ((getattr(pos_match, "asset", None) or getattr(pos_match, "symbol", None))
                    if pos_match is not None else None)
            symbol = _own if _own else (pair.replace("USDT", "/USDT") if "USDT" in pair else pair)
            adata = None
            if exchange:
                adata = await fetch_analysis_data(exchange, symbol, timeframe="1h")

            if adata and pos_match:
                last_px = adata["price"]

                # Extract fields uniformly from live or paper position
                if is_live_pos:
                    _entry = pos_match.entry_price
                    _qty = pos_match.quantity
                    _dir = pos_match.direction  # already a string
                    _sl = pos_match.stop_loss
                    _tp = pos_match.take_profit
                    _opened = entered_at(pos_match)
                    # Margin when the venue recorded one, None when it did not
                    # — the two must not share a name (see `position_leverage`).
                    # `_cost` keeps the old margin-or-notional value for the fee
                    # estimates below, which are on the NOTIONAL and were
                    # already reading it that way.
                    _margin = pos_match.cost_usd if pos_match.cost_usd > 0 else None
                    _cost = _margin if _margin is not None else _entry * _qty
                    _sl_oid = pos_match.sl_order_id
                    _tp_oid = pos_match.tp_order_id
                else:
                    portfolio.mark_to_market({pos_match.asset: last_px})
                    _entry = pos_match.entry_price
                    _qty = pos_match.quantity
                    _dir = pos_match.direction.value if hasattr(pos_match.direction, 'value') else str(pos_match.direction)
                    _sl = pos_match.stop_loss
                    _tp = pos_match.take_profit
                    _opened = pos_match.opened_at
                    # THE MARGIN IS THE NOTIONAL OVER THE LEVERAGE. This said
                    # "the paper book is unlevered, so notional IS the
                    # margin", and it is not: `PortfolioTracker.open_position`
                    # sets `quantity = size_usd * leverage / entry`, so
                    # `entry * qty` is the notional. Read as the margin, the
                    # dollar P&L below came out `leverage` times too large: a
                    # 5x paper short read "+17.41% ($+459.56)" on Refresh and
                    # closed for a gross $+93.42 a minute later (2026-10-18).
                    # `_cost` stays the notional, which the fee estimates read.
                    _cost = _entry * _qty
                    _paper_lev = getattr(pos_match, "leverage", None)
                    _margin = (_cost / _paper_lev
                               if isinstance(_paper_lev, (int, float))
                               and not isinstance(_paper_lev, bool) and _paper_lev > 0
                               else None)
                    _sl_oid = None
                    _tp_oid = None

                pnl_pct = ((last_px - _entry) / _entry * 100)
                if _dir == "SHORT":
                    pnl_pct = -pnl_pct
                sz = _cost
                exit_notional = _qty * last_px
                # None, not 0.0. A placeholder break-even that a later branch
                # may fail to overwrite is the shape this whole change is
                # about, and it also made mypy infer `float` for a name that
                # is now three-valued.
                pnl_usd = None
                d_emoji = "\U0001f7e2" if _dir == "LONG" else "\U0001f534"
                pnl_emoji = "\U0001f7e2" if pnl_pct >= 0 else "\U0001f534"
                # THE LEVELS ARE THREE-VALUED. An adopted position is built
                # with `stop_loss=0, take_profit=0`, so a zero here is a level
                # the record does not hold -- and a distance measured against
                # it said the stop was 100% away, which is a specific and
                # wrong claim about how much room this position has.
                _sl_px = price_on_record(_sl)
                _tp_px = price_on_record(_tp)
                sl_dist = (abs(last_px - _sl_px) / last_px * 100
                           if last_px and _sl_px is not None else None)
                tp_dist = (abs(_tp_px - last_px) / last_px * 100
                           if last_px and _tp_px is not None else None)

                # R:R from current price, through the one reading. `0` was
                # three different facts -- no stop, no target, and a mark that
                # has reached a readable target -- and the card printed all
                # three as the same damning verdict.
                rr_live = live_rr(last_px, _sl, _tp)

                # Leverage — prefer the stored value, else derive it from the
                # MARGIN, else say so.
                #
                # The fallback here was `notional_now / sz`, and `sz` came from
                # `cost_usd if cost_usd > 0 else _entry * _qty` — margin, or
                # the notional, under one name. So it was right exactly when
                # `cost_usd > 0`, which is exactly when a stored leverage is
                # also present and the fallback is never reached; and for the
                # ORPHAN, the one case that does reach it, it divided the
                # notional by itself and returned 1.0x. At 1.0x the ROE below
                # collapses to the raw price move — the -0.13%-beside--2.56%
                # incident `leveraged_return`'s docstring was written about,
                # coming back through the basis rather than the formula.
                notional_now = _qty * last_px
                leverage = position_leverage(
                    getattr(pos_match, 'leverage', 0), _margin, notional_now)

                # Real leveraged dollar P&L (was _qty×price-delta, which understated
                # it by the leverage multiple for a margin-based quantity).
                pnl_usd = _leveraged_pnl_usd(_entry, last_px, _dir, _margin, leverage)
                # SIZE IS THE MARGIN, as /positions prints it. On a paper row
                # `sz` is the notional (the fee estimates read it), and this
                # card printed "$2,639.40" for the position /positions showed
                # as "$527.88 | 5x". The notional only with no margin on record.
                _size_shown = _margin if _margin is not None else sz
                # ...and put the PERCENT on the same basis as that dollar.
                #
                # It was computed ~50 lines above as a raw price move, because
                # that is the only place it could be: leverage is not resolved
                # until just now. So this card rendered "-0.13% ($-0.64)" — an
                # unleveraged percent beside a leveraged dollar — while
                # /open_positions rendered "-2.56% ($-0.64)" for the same
                # position a minute earlier. Read in sequence, a 2.4-point
                # recovery that never happened.
                #
                # Rescaled rather than recomputed so the raw move above keeps
                # driving sl_dist/tp_dist/R:R, which are genuinely price-based
                # and must NOT be multiplied by leverage.
                pnl_pct = _leveraged_return_pct(_entry, last_px, _dir, leverage)
                # BOTH ARE THREE-VALUED NOW, and `None >= 0` RAISES in Python
                # rather than quietly picking a side — which is the one mercy
                # in this language and the reason this had to be handled
                # rather than left to fall through. A card that cannot state a
                # return says so; it does not paint a colour. Colour is a
                # claim: green here reads "in profit", and an unknown gets the
                # muted one.
                _priced = pnl_pct is not None and pnl_usd is not None
                pnl_emoji = (("\U0001f7e2" if pnl_pct >= 0 else "\U0001f534")
                             if _priced else "⚪")
                # ONE rendering, read from three places below. Repeating the
                # conditional at each would be three chances to forget it, and
                # forgetting it is a TypeError on a live card rather than a
                # wrong number — `{None:+.2f}` raises.
                _pnl_str = (f"{pnl_pct:+.2f}% ({signed_usd(pnl_usd)})" if _priced
                            else "return unknown — no margin on record for this "
                                 "position")

                # Fee calculations. THE TWO LEGS ARE NOT THE SAME RATE:
                # `commission_pct` is the taker one and a position entered by
                # a resting limit order paid the maker one going in, so every
                # figure below overstated the entry leg threefold.
                _entry_rate = entry_rate_pct(getattr(pos_match, 'order_type', None))
                entry_fee = fee_usd(sz, _entry_rate)
                exit_fee_est = fee_usd(exit_notional, exit_rate_pct())
                total_fees = entry_fee + exit_fee_est

                # Funding rate estimate
                from datetime import datetime, timezone
                hold_hours = (datetime.now(timezone.utc) - _opened).total_seconds() / 3600
                funding_sessions = hold_hours / 8.0
                funding_rate = 0.01
                funding_paid = sz * (funding_rate / 100.0) * funding_sessions

                # Net PNL after all fees — and no net of an unknown gross.
                net_pnl = (pnl_usd - total_fees - funding_paid) if _priced else None
                _net_str = f"{signed_usd(net_pnl)}" if net_pnl is not None else "\u2014"

                # Hold time display
                if hold_hours < 1:
                    hold_str = f"{hold_hours * 60:.0f}m"
                elif hold_hours < 24:
                    hold_str = f"{hold_hours:.1f}h"
                else:
                    hold_str = f"{hold_hours / 24:.1f}d"

                # SL/TP order status
                if _sl_oid:
                    sl_tag = "on exchange"
                else:
                    sl_tag = "bot-managed"
                if _tp_oid:
                    tp_tag = "on exchange"
                else:
                    tp_tag = "bot-managed"

                mode_tag = " LIVE" if is_live_pos else f" {PAPER_TAG}"
                # `leverage` is three-valued now and `None > 1` RAISES —
                # mypy caught this as a type error and it is a live crash on
                # the card, not a complaint about annotations.
                lev_str = f" | {leverage:.0f}x" if leverage and leverage > 1 else ""

                # What the clock can do to it, read where the exit code reads
                # it (time_exits.py): the hold time alone said nothing about a
                # swing trade the hard hold limit closes at 16h whatever the R.
                _tx_lang = self._lang(update)
                if not is_live_pos:
                    _time_line = time_exit_line(TimeExitPlan("practice"), lang=_tx_lang)
                elif is_untracked:
                    _time_line = time_exit_line(TimeExitPlan("untracked"), lang=_tx_lang)
                else:
                    _time_line = position_time_exit_line(
                        pos_match, last_px, datetime.now(timezone.utc),
                        CONFIG.time_stop, CONFIG.strategy_types, lang=_tx_lang)

                lines = [
                    f"<b>{html.escape(pair)}</b>{mode_tag}",
                    f"{d_emoji} {_dir} | {pnl_emoji} {_pnl_str}",
                    "",
                    f"Entry <code>{_entry:,.6f}</code> / Now <code>{last_px:,.6f}</code>",
                    f"Size <code>${_size_shown:,.2f}</code>{lev_str} | Hold {hold_str} | R:R {format_rr(rr_live)}",
                    _level_row("SL", _sl_px, sl_dist, sl_tag),
                    _level_row("TP", _tp_px, tp_dist, tp_tag),
                    html.escape(_time_line),
                    f"Net PnL <code>{_net_str}</code> (fees ${total_fees + funding_paid:.2f})",
                ]

                # Add market context on one line if available
                if adata:
                    # Through the seam: an absent or short-history RSI is
                    # "unread", not 0 (oversold) or 50 (neutral).
                    lines.append(market_context_line(adata))

                # Use trade_id for buttons if we have a live position
                # ...and the practice book's marker when it is a paper one,
                # so Close and Refresh stay on the book this card read.
                btn_id = pos_match.trade_id if is_live_pos else paper_ident(pair)
                kb = InlineKeyboardMarkup([[
                    InlineKeyboardButton("Close", callback_data=f"pos_close_{btn_id}:{user_id}"),
                    InlineKeyboardButton("Refresh", callback_data=f"pos_details_{btn_id}"),
                ]])

                # ── Render styled position card PNG ──
                pos_card_png = None
                try:
                    from bot.formatters.signal_card import render_position_card
                    _conf_rec = confidence_on_entry(pos_match)
                    pos_card_data = {
                        "symbol": symbol,
                        "opened_at": entered_at(pos_match),
                        "confidence": _conf_rec.value if _conf_rec else None,
                        "confidence_basis": _conf_rec.basis if _conf_rec else None,
                        "direction": _dir,
                        "is_live": is_live_pos,
                        "entry": _entry,
                        "now": last_px,
                        "pnl_pct": pnl_pct,
                        "pnl_usd": pnl_usd,
                        "net_pnl": net_pnl,
                        "fees": total_fees + funding_paid,
                        "size_usd": _size_shown,
                        "leverage": leverage,
                        "hold_time": hold_str,
                        "rr": rr_live,
                        "sl": _sl,
                        "tp": _tp,
                        "sl_pct": sl_dist,
                        "tp_pct": tp_dist,
                        "sl_status": sl_tag,
                        "tp_status": tp_tag,
                    }
                    if adata:
                        # None passes through: the card image omits the RSI
                        # cell rather than drawing a number nobody measured.
                        pos_card_data["rsi"] = adata.get("rsi")
                        pos_card_data["rsi_label"] = rsi_label(adata.get("rsi"))
                        pos_card_data["structure"] = adata.get("structure", "")
                    pos_card_png = render_position_card(pos_card_data)
                except Exception as exc:
                    system_log.debug("Position card render failed: %s", exc)

                # Try to build a position chart
                chart_png = None
                try:
                    from bot.skills.chart_renderer import build_position_chart
                    # C4: pass direction + entry ATR so the chart can draw the
                    # Playbook ratchet threshold (the "Trig" line) alongside the
                    # static entry/SL/TP. liq/trail are left to the renderer's
                    # defaults (drawn only when a caller supplies them).
                    _pos_atr = (getattr(pos_match, "atr_at_entry", 0.0) or 0.0) \
                        if is_live_pos else 0.0
                    chart_png = await build_position_chart(
                        None, symbol, entry=_entry, sl=_sl, tp=_tp,
                        direction=_dir, atr=_pos_atr)
                except Exception as exc:
                    system_log.warning("build_position_chart failed for %s: %s", symbol, exc)

                if pos_card_png:
                    # Send the styled position card as a photo with buttons
                    mode_tag = "LIVE" if is_live_pos else PAPER_TAG
                    cap = (f"<b>{html.escape(pair)}</b> {mode_tag}\n"
                           f"{d_emoji} {_dir} | {pnl_emoji} {_pnl_str}")
                    await self._send_photo(update, pos_card_png, cap, reply_markup=kb)
                    # Also send chart below if available
                    if chart_png:
                        chart_cap = (f"<b>{html.escape(pair)}</b> · 1h\n"
                                     f"Entry <code>{_entry:,.6f}</code> | "
                                     f"Now <code>{last_px:,.6f}</code>")
                        await self._send_photo(update, chart_png, chart_cap)
                elif chart_png:
                    card_text = "\n".join(lines)
                    await self._send(update, card_text, edit=True)
                    cap = (f"<b>{html.escape(pair)}</b> · 1h\n"
                           f"Entry <code>{_entry:,.6f}</code> | Now <code>{last_px:,.6f}</code>\n"
                           f"{pnl_emoji} {_pnl_str}")
                    await self._send_photo(update, chart_png, cap, reply_markup=kb)
                else:
                    await self._send(update, "\n".join(lines), edit=True, reply_markup=kb)
            elif pos_match:
                # No market data — show position info only
                if is_live_pos:
                    _entry = pos_match.entry_price
                    _qty = pos_match.quantity
                    _dir = pos_match.direction
                    _sl = pos_match.stop_loss
                    _tp = pos_match.take_profit
                    _opened = entered_at(pos_match)
                    _cost = pos_match.cost_usd if pos_match.cost_usd > 0 else _entry * _qty
                else:
                    _entry = pos_match.entry_price
                    _qty = pos_match.quantity
                    _dir = pos_match.direction.value if hasattr(pos_match.direction, 'value') else str(pos_match.direction)
                    _sl = pos_match.stop_loss
                    _tp = pos_match.take_profit
                    _opened = pos_match.opened_at
                    _cost = _entry * _qty

                d_emoji = "\U0001f7e2" if _dir == "LONG" else "\U0001f534"
                sz = _cost
                _entry_rate = entry_rate_pct(getattr(pos_match, 'order_type', None))
                _exit_rate = exit_rate_pct()
                entry_fee = fee_usd(sz, _entry_rate)
                exit_fee_est = fee_usd(sz, _exit_rate)
                from datetime import datetime, timezone
                hold_hours = (datetime.now(timezone.utc) - _opened).total_seconds() / 3600
                funding_sessions = hold_hours / 8.0
                funding_paid = sz * (0.01 / 100.0) * funding_sessions

                mode_tag = " \U0001f534 LIVE" if is_live_pos else ""
                lines = [
                    f"\U0001f4cb <b>{html.escape(pair)} \u2014 Position Detail</b>{mode_tag}",
                    "",
                    f"- Direction: {d_emoji} {_dir}",
                    f"- Entry: <code>{_entry:,.6f}</code>",
                    f"- SL: <code>{_sl:,.6f}</code>",
                    f"- TP: <code>{_tp:,.6f}</code>",
                    f"- Qty: <code>{_qty:,.4f}</code> | Size: <code>${sz:,.2f}</code>",
                    f"- Hold: <code>{hold_hours:.1f}h</code>",
                    "",
                    "<b>Fees & Costs:</b>",
                    f"- Entry fee ({_entry_rate:g}%): <code>${entry_fee:.4f}</code>",
                    f"- Exit fee ({_exit_rate:g}%, est): <code>${exit_fee_est:.4f}</code>",
                    f"- Funding ({hold_hours:.1f}h hold): <code>${funding_paid:.4f}</code>",
                    f"- Total costs: <code>${entry_fee + exit_fee_est + funding_paid:.4f}</code>",
                    "",
                    "<i>Market data unavailable \u2014 say \"trade\" for full analysis</i>",
                ]
                await self._send(update, "\n".join(lines), edit=True)
            else:
                # Nothing matched. That is "not found", not "closed": a
                # position this handler cannot find is not thereby closed
                # (the stale-sync incident and the suffix mismatch above both
                # printed a tick over an open position).
                await self._send(update,
                    f"\u26a0\ufe0f <b>{html.escape(pair)}</b> — not found among your open positions.\n\n"
                    "If it closed, say \"positions\" to see the current state.",
                    edit=True)
                # Remove stale buttons
                try:
                    if update.callback_query and update.callback_query.message:
                        await update.callback_query.message.edit_reply_markup(reply_markup=None)
                except Exception:
                    pass
            return

        if data.startswith("pos_close_"):
            ident, owner_uid = self._split_pos_close_owner(
                data.removeprefix("pos_close_"))
            # A `[PAPER]` card's Close/Cancel names the practice book. Its
            # ident is a pair, and the live branches below match by pair on
            # the caller's executor and then on the venue itself, so without
            # the marker a paper BTCUSDT's Close closed a LIVE BTCUSDT.
            ident, _paper_only = split_paper_ident(ident)
            is_trade_id = ident.startswith("TI-")
            pair = ident  # fallback for display
            user_id = self._get_tg_id(update)
            # IDOR guard (RC-AUD-004 style): if the button carries an owner tag,
            # only that user may close it. The per-user executor routing below is
            # the primary isolation; this is defense-in-depth against a crafted /
            # replayed callback.
            if owner_uid is not None and not self._uid_matches(user_id, owner_uid):
                await self._send(update,
                    "\U0001f512 <b>Access denied</b>\n\n"
                    "Only the user who owns this position can close it.",
                    edit=True)
                audit(system_log,
                      f"pos_close IDOR blocked: caller={user_id} owner={owner_uid}",
                      action="callback_idor_block", result="DENIED")
                return

            portfolio = self.engine.user_portfolios.get(user_id)

            closed_trade = None
            live_closed = False

            # LIVE mode: close via the CALLER's executor so a user can only ever
            # close their OWN account's positions (resolves to the shared operator
            # executor when PER_USER_LIVE_ENABLED is off — byte-identical default).
            # None for a button that names the practice book: nothing below
            # reaches an executor or a venue for it, and the close lands on
            # the caller's own practice book or nowhere.
            executor = None if _paper_only else self._caller_executor(update)

            # H-18, the OPEN door's authority, on the CLOSE door.
            # `confirm:` refuses a live PLACEMENT to a caller without live
            # authority and this branch refused nothing, so a role that may
            # not OPEN a live position could still CLOSE one -- and with
            # per-user live off, `_caller_executor` handed every caller the
            # OPERATOR's book, so the position closed was not theirs. (It now
            # hands a non-operator None in both modes, and their close lands
            # on their own practice book below.)
            #
            # It asks AFTER the executor is resolved and only when there is
            # one, which is not tidiness. With per-user live ON a caller with
            # no live account resolves to None and falls through to their own
            # PAPER book below; refusing there would take a paper user's own
            # positions away from them over an authority that book never
            # needed -- the over-strict half of a fix being its own defect.
            if (CONFIG.is_live() and executor is not None
                    and not self._is_admin(update)
                    and not self._can_trade_live(str(user_id or ""))):
                await self._send(update,
                    f"\U0001f512 {t(self._live_refusal_key(), self._lang(update))}",
                    edit=True)
                audit(system_log,
                      f"Non-admin live close blocked: caller={user_id}",
                      action="admin_gate", result="DENIED")
                return

            if CONFIG.is_live() and executor is not None:
                for lp in list(executor.open_positions):
                    if is_trade_id:
                        matched = lp.trade_id == ident
                    else:
                        lp_clean = lp.symbol.replace("/", "").replace(":USDT", "")
                        ident_clean = ident.replace("/", "").replace(":USDT", "")
                        matched = lp_clean == ident_clean
                    if matched:
                        pair = lp.symbol.replace("/", "").replace(":USDT", "")
                        try:
                            result = await executor.close_position(lp.trade_id, "manual_nlp")
                            live_closed = True
                            # The answer is read and rendered in ONE place —
                            # _report_manual_close — so a test can plant a
                            # kept-open answer beside a stale close slot and
                            # read what the user is told. Inline, this block
                            # was pinned by a source window only.
                            _gone = await self._report_manual_close(
                                update, executor, lp, pair, result)
                            # Remove buttons only when the position is GONE.
                            # A close that failed or was kept open leaves the
                            # operator needing the Close button they just
                            # tapped, and a vanished button reads as "done".
                            if _gone:
                                try:
                                    if update.callback_query and update.callback_query.message:
                                        await update.callback_query.message.edit_reply_markup(
                                            reply_markup=None)
                                except Exception:
                                    pass
                        except Exception as e:
                            live_closed = True  # prevent fallthrough to "not found"
                            await self._send(update,
                                f"Couldn't close {html.escape(pair)}.\n\n"
                                f"The exchange answered {type(e).__name__}.\n"
                                "You can try again or close it on the exchange directly.",
                                edit=True)
                        break

            if live_closed:
                return  # Already sent response (success or error) — do not fall through

            # LIVE mode fallback: close untracked exchange positions directly.
            # Use the caller's executor/exchange so this can't reach into the
            # operator's (or another user's) account.
            if CONFIG.is_live() and not live_closed and executor is not None:
                try:
                    exchange = await executor._get_exchange()
                    ex_positions = await exchange.fetch_positions()
                    for ep in (ex_positions or []):
                        if not isinstance(ep, dict):
                            continue
                        contracts = float(ep.get("contracts") or 0)
                        if contracts <= 0:
                            continue
                        ep_sym = ep.get("symbol", "")
                        ep_clean = ep_sym.replace("/", "").replace(":USDT", "")
                        ident_clean = ident.replace("/", "").replace(":USDT", "")
                        if ep_clean == ident_clean or ep_sym == ident:
                            # Found it on exchange — close directly
                            side = (ep.get("side") or "long").upper()
                            close_side = "sell" if side == "LONG" else "buy"
                            entry_price = float(ep.get("entryPrice") or 0)
                            margin = float(ep.get("initialMargin") or ep.get("collateral") or 0)
                            leverage = int(float(ep.get("leverage") or 1))
                            close_params = {"productType": "USDT-FUTURES"}
                            hedge = getattr(executor, '_hedge_mode', False)
                            if hedge:
                                close_params["tradeSide"] = "close"
                            try:
                                order = await exchange.create_order(
                                    symbol=ep_sym, type="market",
                                    side=close_side, amount=contracts,
                                    params=close_params,
                                )
                                # The venue's fill, then the last price, then
                                # NOTHING. `fill_price = entry_price` booked a
                                # round trip whose PnL is exactly the fees --
                                # a measured-looking number for a close nobody
                                # read. The reconciler books the real fill from
                                # Bitget history on its next sweep.
                                fill_price = venue_fill_price(order)
                                fill_source = "fill" if fill_price is not None else None
                                if fill_price is None:
                                    try:
                                        ticker = await exchange.fetch_ticker(ep_sym)
                                        fill_price = paper_close_price(ticker)
                                        fill_source = "last" if fill_price is not None else None
                                    except Exception:
                                        fill_price = None

                                if fill_price is None:
                                    gross_pnl = commission = net_pnl = None
                                else:
                                    if side == "LONG":
                                        gross_pnl = (fill_price - entry_price) * contracts
                                    else:
                                        gross_pnl = (entry_price - fill_price) * contracts
                                    # A venue position row carries no order
                                    # type, so the entry leg is priced TAKER
                                    # -- the venue's default and the one
                                    # direction that cannot flatter a close.
                                    commission = (
                                        fee_usd(entry_price * contracts,
                                                entry_rate_pct(None))
                                        + fee_usd(fill_price * contracts,
                                                  exit_rate_pct()))
                                    net_pnl = gross_pnl - commission

                                # Record the close in the executor's ledger, and
                                # the journal when priced: `record_exchange_direct_close`,
                                # a seam a test drives (this handler is not).
                                record_exchange_direct_close(
                                    self.engine, executor, ep=ep, ep_sym=ep_sym,
                                    ep_clean=ep_clean, side=side,
                                    entry_price=entry_price, contracts=contracts,
                                    margin=margin, leverage=leverage,
                                    fill_price=fill_price, gross_pnl=gross_pnl,
                                    commission=commission, net_pnl=net_pnl)

                                # Colour is a claim: green says "in profit" as
                                # loudly as the number does, and an unread fill
                                # is neither.
                                if net_pnl is None:
                                    pnl_emoji = "\u26aa"
                                    _exit_s = "<code>unread</code>"
                                    _pnl_s = ("Net PnL: unread — the venue returned no fill "
                                              "price; the reconciler records the real fill "
                                              "and PnL")
                                else:
                                    pnl_emoji = "\U0001f7e2" if net_pnl >= 0 else "\U0001f534"
                                    _approx = (" (≈ last price — fill not returned)"
                                               if fill_source == "last" else "")
                                    _exit_s = f"<code>{fill_price:,.6f}</code>{_approx}"
                                    _pnl_s = (f"Net PnL: <code>{signed_usd(net_pnl)}</code> "
                                              f"(fees ${commission:.2f})")
                                lines = [
                                    f"\u2705 <b>{html.escape(ep_clean)} — Position Closed</b>",
                                    "",
                                    f"Entry <code>{entry_price:,.6f}</code> / Exit {_exit_s}",
                                    f"Size <code>${margin:,.2f}</code> | {leverage}x",
                                    f"{pnl_emoji} {_pnl_s}",
                                ]
                                await self._send(update, "\n".join(lines), edit=True)
                                # Remove buttons
                                try:
                                    if update.callback_query and update.callback_query.message:
                                        await update.callback_query.message.edit_reply_markup(reply_markup=None)
                                except Exception:
                                    pass
                            except Exception as e:
                                await self._send(update,
                                    f"Couldn't close {html.escape(ep_clean)} on exchange.\n\n"
                                    f"The exchange answered {type(e).__name__}.\n"
                                    "Try closing it on the exchange directly.",
                                    edit=True)
                            live_closed = True
                            break
                except Exception as exc:
                    logger.warning("Exchange direct close fallback failed: %s", exc)

            if live_closed:
                return

            if not live_closed:
                # A resting PAPER limit (`bot/core/paper_limits.py`): Cancel
                # takes it off the practice book. Nothing was open, so nothing
                # closes and no P&L is booked.
                for resting in list(portfolio.pending_limits):
                    if resting["trade_id"] == ident or (
                            not is_trade_id
                            and pair_symbol(resting["idea"].get("asset", "")) == pair_symbol(ident)):
                        portfolio.drop_limit(resting["trade_id"], "cancelled")
                        await self._send(update,
                            f"\U0001f4dd <b>{html.escape(pair_symbol(resting['idea'].get('asset', '')))}"
                            "</b> paper limit cancelled. It had not filled, so nothing was "
                            "open and nothing closed.", edit=True)
                        return
                # Paper mode close
                for pos in list(portfolio.open_positions):
                    if pair_symbol(pos.asset) == pair_symbol(ident):
                        pair = pair_symbol(pos.asset)
                        close_price = None
                        try:
                            # The perp's price, the market the practice book
                            # is marked on; the recorded spelling asked spot.
                            close_price = await self.engine.market_price(pos.asset)
                        except Exception as e:
                            system_log.warning("Close position error for %s: %s", pair, e)
                        if close_price is None:
                            # Closing at entry_price books a PnL of exactly zero
                            # and RETIRES the position -- the trade is gone from
                            # the book at a price nothing quoted. Leave it open
                            # and say why.
                            await self._send(update,
                                f"\u26aa Could not read a price for <b>{html.escape(pair)}</b> — "
                                "position <b>NOT</b> closed. Try again in a moment.",
                                edit=True)
                            return
                        closed_trade = portfolio.close_position(pos.trade_id, close_price)
                        break

            if closed_trade:
                pnl_emoji = paper_close_emoji(closed_trade.pnl)
                sz = closed_trade.quantity * closed_trade.entry_price
                from datetime import datetime, timezone
                hold_h = 0.0
                if closed_trade.opened_at and closed_trade.closed_at:
                    hold_h = (closed_trade.closed_at - closed_trade.opened_at).total_seconds() / 3600
                funding_paid = sz * (0.01 / 100.0) * (hold_h / 8.0) if hold_h > 0 else 0

                lines = [
                    f"\u2705 <b>{html.escape(pair)} — Position Closed</b>",
                    "",
                    f"- Entry: <code>{closed_trade.entry_price:,.4f}</code>",
                    f"- Exit: <code>{closed_trade.exit_price:,.4f}</code>",
                    paper_close_size_line(sz, getattr(closed_trade, "leverage", None)),
                    "",
                    "<b>PNL Breakdown:</b>",
                    f"- Gross PNL: <code>{signed_usd(closed_trade.gross_pnl)}</code>",
                    f"- Commission: <code>${closed_trade.commission:.2f}</code>",
                    f"- <b>Net PNL: {pnl_emoji} <code>{signed_usd(closed_trade.pnl)}</code></b>",
                    # Funding is an ESTIMATE the paper book never books: Net
                    # is gross less commission. Listed inside the breakdown
                    # it read as a cost Net had paid (2026-10-19, BUSDT:
                    # $38.52 - $2.80 = $35.72, with "$0.12" beside them).
                    f"<i>Funding est. ({hold_h:.1f}h): ${funding_paid:.2f}, not booked "
                    "on the paper book.</i>",
                    "",
                    "Say \"my portfolio\" for updated balance.",
                ]
                # The same picture the live close sends, with the breakdown
                # as its caption; the text alone when no card could be drawn.
                close_png = None
                try:
                    from bot.formatters.signal_card import render_close_card
                    close_png = render_close_card(paper_close_card_data(pair, closed_trade, hold_h))
                except Exception:
                    close_png = None
                if close_png:
                    await self._send_photo(update, close_png, "\n".join(lines))
                else:
                    await self._send(update, "\n".join(lines), edit=True)
            else:
                # Nothing matched, so nothing was closed; "already closed" was
                # a claim this branch had no reading for (the suffix mismatch
                # of 2026-10-20 printed it over an open practice position).
                await self._send(update,
                    f"\u26a0\ufe0f <b>{html.escape(pair)}</b> — not found among your open positions; "
                    "nothing was closed.\n\n"
                    "Say \"positions\" to see the current state.",
                    edit=True)
                # Remove stale buttons
                try:
                    if update.callback_query and update.callback_query.message:
                        await update.callback_query.message.edit_reply_markup(reply_markup=None)
                except Exception:
                    pass
            return

        # ── Legacy pane callbacks (backward compat) ──────────

        if data.startswith("pane:"):
            pane = data.split(":", 1)[1]
            if pane == "refresh":
                pane = self._last_pane.get(self._get_tg_id(update), "status")
            self._last_pane[self._get_tg_id(update)] = pane
            body = await self._render_pane(pane, user_id=self._get_tg_id(update))
            text = body + self._footer()
            # THROUGH THE CHOKEPOINT. `query.edit_message_text` by hand
            # skips `reply_safe`, the 4000-char split, the HTML->plain
            # fallback and the transcript capture — `_send` has all four
            # and already takes this exact edit path. `_render_pane`
            # dispatches SKILLS, so this is the one of the six whose
            # text is a card the scrub was written for.
            await self._send(update, text, reply_markup=_KB_DASH, edit=True)
            return

        if data.startswith("nav:"):
            cmd = data.split(":", 1)[1]
            pane_map = {
                "scan": "scan", "status": "status",
                "risk": "risk", "portfolio": "portfolio",
                "backtest": "scan",
            }
            pane = pane_map.get(cmd, "status")
            self._last_pane[self._get_tg_id(update)] = pane
            body = await self._render_pane(pane, user_id=self._get_tg_id(update))
            text = body + self._footer()
            # THROUGH THE CHOKEPOINT. `query.edit_message_text` by hand
            # skips `reply_safe`, the 4000-char split, the HTML->plain
            # fallback and the transcript capture — `_send` has all four
            # and already takes this exact edit path. `_render_pane`
            # dispatches SKILLS, so this is the one of the six whose
            # text is a card the scrub was written for.
            await self._send(update, text, reply_markup=_KB_DASH, edit=True)
            return

        # ── Scan skill callbacks (scan_confirm: / scan_reject: / scan_limit:) ──
        if data.startswith("scan_confirm:") or data.startswith("scan_reject:") or data.startswith("scan_limit:"):
            await _scan_callback(update, ctx)
            return

        # ── Trade confirm/reject ─────────────────────────────

        # ── Set custom limit price ──
        if data.startswith("setlimit:"):
            parts = data.split(":")
            trade_id = parts[1]
            expected_uid = parts[2] if len(parts) > 2 else None
            caller_uid = str(update.effective_user.id) if update.effective_user else None
            if not self._callback_owner_ok(caller_uid, expected_uid):
                await self._send(update,
                    "\U0001f512 <b>Access denied</b>", edit=True)
                return

            # Look up the idea to show current entry
            idea = self.engine._pending_ideas.get(trade_id)
            if not idea:
                await self._send(update,
                    t('trade_expired_rescan', self._lang(update)), edit=True)
                return

            pair = display_symbol(idea.asset)
            direction = idea.direction.value if hasattr(idea.direction, 'value') else str(idea.direction)

            # ARM FIRST, ASK ONLY IF ARMED. This door always created the
            # state before writing it, so it worked — its twin in
            # `scan_skill` only TESTED for it and asked anyway. One seam now,
            # because a second copy of this sequence is a second answer and
            # the copy that broke read perfectly correct on its own.
            from bot.core.limit_input import (
                arm_limit_input,
                limit_prompt_text,
                limit_unarmed_text,
            )
            lang = self._lang(update)
            armed = arm_limit_input(
                self, caller_uid,
                trade_id=trade_id, asset=idea.asset, pair=pair,
                direction=direction, current_entry=idea.entry_price,
            )
            # ONE send, as its twin does: the prompt is only ever the
            # ARMED branch's text.
            if not armed:
                said = limit_unarmed_text(lang)
            else:
                said = limit_prompt_text(
                    lang, asset=pair, direction=direction,
                    entry=idea.entry_price, stop_loss=idea.stop_loss,
                    take_profit=idea.take_profit)
            await self._send(update, said, edit=True)
            return

        if data.startswith("stg:"):
            parts = data.split(":")
            draft_id = parts[1] if len(parts) > 1 else ""
            expected_uid = parts[2] if len(parts) > 2 else None
            caller_uid = str(update.effective_user.id) if update.effective_user else None
            if not self._callback_owner_ok(caller_uid, expected_uid):
                await self._send(update,
                    "\U0001f512 <b>Access denied</b>\n\n"
                    "Only the person who asked for this ticket can stage it.",
                    edit=True)
                return
            owner = caller_uid or ""
            from bot.nlp.chat_draft import stage_draft
            staged = stage_draft(self.engine, draft_id, owner)
            if isinstance(staged, str):
                await self._send(update, staged, edit=True)
                return
            from bot.core.copilot_context import review_ticket
            from bot.core.trade_copilot import review_card_html
            from bot.core.trade_costs import idea_rr_words
            direction = (staged.direction.value if hasattr(staged.direction, "value")
                         else str(staged.direction))
            symbol = staged.asset.split("/")[0]
            rev = await review_ticket(self.engine, owner, {
                "direction": direction, "symbol": symbol,
                "entry": staged.entry_price, "sl": staged.stop_loss,
                "tp": staged.take_profit, "margin": None,
                "order_type": getattr(staged, "order_type", None)})
            card = (
                f"\U0001f4cb <b>Staged draft — {html.escape(symbol)} {html.escape(direction)}</b>\n"
                f"Entry: <code>{staged.entry_price}</code>\n"
                f"SL: <code>{staged.stop_loss}</code>\n"
                f"TP: <code>{staged.take_profit}</code>\n"
                # The co-pilot block drops its levels row for a card that
                # carries its own; this one carried no ratio at all, so the
                # net figure showed only when it tripped a flag or a note.
                f"R:R: {idea_rr_words(staged, places=2, suffix='', wrap=lambda t: f'<code>{t}</code>')}\n"
                f"{review_card_html(rev)}\n"
                f"<i>Nothing is placed until you confirm.</i>"
            )
            # The person's own record in the class (`idea_context_lines`); a
            # draft was never analysed, so there is no timing to say.
            from bot.formatters.idea_context import idea_context_lines
            for _line in idea_context_lines(self.engine, owner, staged):
                card += f"\n{html.escape(_line)}"
            kb = InlineKeyboardMarkup([[
                InlineKeyboardButton("\u2705 Confirm",
                                     callback_data=f"confirm:{staged.id}:{owner}"),
                InlineKeyboardButton("\u274c Cancel",
                                     callback_data=f"reject:{staged.id}:{owner}"),
            ]])
            await self._send(update, card, reply_markup=kb, edit=True)
            return

        if data.startswith("confirm:"):
            parts = data.split(":")
            trade_id = parts[1]

            # OWNERSHIP FIRST, THEN THE DOUBLE-TAP GUARD. The order was the
            # other way round, and the guard CONSUMES the id: a stranger's
            # `confirm:<id>` was added to _confirmed_ids and only then denied,
            # so the trade's real owner tapping Confirm afterwards hit the
            # guard and was told "Already confirmed" — for a trade that never
            # executed. Anyone who could guess or observe a trade_id could burn
            # it, and the message told the owner it had gone through.
            #
            # A denial must not spend the thing it is denying. `reject:` had
            # the identical ordering and shares this set, so a stranger's
            # reject also burned the confirm.
            #
            # M3 FIX: validate callback belongs to requesting user.
            # RC-AUD-004: fail-closed. Every legitimate confirm button is built as
            # "confirm:<id>:<uid>" (see button construction sites), so a missing
            # owner tag means a crafted/replayed callback — deny rather than allow.
            expected_uid = parts[2] if len(parts) > 2 else None
            caller_uid = str(update.effective_user.id) if update.effective_user else None
            if not self._callback_owner_ok(caller_uid, expected_uid):
                await self._send(update,
                    "\U0001f512 <b>Access denied</b>\n\n"
                    "Only the user who requested this trade can approve it.",
                    edit=True)
                audit(system_log,
                      f"Callback IDOR blocked: caller={caller_uid} expected={expected_uid}",
                      action="callback_idor_block", result="DENIED")
                return

            # Double-tap guard: skip if this trade was already confirmed
            if not hasattr(self, '_confirmed_ids'):
                self._confirmed_ids: set[str] = set()
            if trade_id in self._confirmed_ids:
                try:
                    await query.answer("Already confirmed")
                except Exception:
                    pass
                return
            self._confirmed_ids.add(trade_id)
            # Cap the set to prevent unbounded growth
            if len(self._confirmed_ids) > 100:
                self._confirmed_ids = set(list(self._confirmed_ids)[-50:])

            # H-18 FIX: LIVE mode — check per-user live trading permission.
            # A self-admitted paper account does not take this refusal: their
            # confirm is a practice fill (the engine branch), never a live
            # order. A trader or viewer who may not trade live still stops here.
            if CONFIG.is_live() and not self._is_admin(update):
                caller_uid_str = str(update.effective_user.id) if update.effective_user else ""
                if not self._can_trade_live(caller_uid_str):
                    if not self._confirm_is_practice(caller_uid_str):
                        await self._send(update,
                            f"\U0001f512 {t(self._live_refusal_key(), self._lang(update))}",
                            edit=True)
                        audit(system_log,
                              f"Non-admin trade confirm blocked: caller={caller_uid_str}",
                              action="admin_gate", result="DENIED")
                        return

            # The idea this button is for, read BEFORE the confirm pops it.
            # Both uses below used to read `engine._last_confirmed_idea`, ONE
            # slot for the whole engine, which any other confirm (the
            # autonomous loop, another person) could overwrite in between.
            confirming_idea = self.engine._pending_ideas.get(trade_id)
            try:
                result = await self.engine.confirm_trade(trade_id, user_id=caller_uid or "")
            except Exception as exc:
                audit(system_log, f"confirm_trade raised: {exc}",
                      action="confirm_trade", result="ERROR")
                await self._send(update,
                    f"\u274c <b>Trade execution failed:</b> {_safe_exc_text(exc)}",
                    edit=True)
                return

            # ── Auto re-analyze on price drift ──
            # If price moved since analysis, rebuild the idea at current price and retry once
            if "price drifted" in result.lower() and "re-analyze" in result.lower():
                original_idea = confirming_idea
                if original_idea:
                    try:
                        await self._send(update,
                            f"\u26a0\ufe0f <b>Price moved — auto re-analyzing {original_idea.asset}...</b>")
                        exchange = await self.engine.scanner._get_exchange()
                        # The perp's price (`market_price`), the reading the
                        # confirm's drift check just refused on; a ticker that
                        # states none offers nothing rather than a price of 0.
                        new_price = await self.engine.market_price(original_idea.asset)
                        new_idea = (reanalyzed_idea(original_idea, new_price)
                                    if new_price is not None else None)
                        if new_idea is not None:
                            ohlcv = drop_forming_candle(
                                await exchange.fetch_ohlcv(original_idea.asset, "4h", limit=30),
                                "4h")
                            self.engine._pending_ideas[new_idea.id] = new_idea
                            self.engine._pending_atr[new_idea.id] = atr_from_ohlcv(ohlcv)
                            # OFFERED, not executed. The rebuilt idea has a
                            # different entry, flat placeholder levels and no
                            # analysis behind it -- executing it spends money on
                            # a thesis the user never saw, on the strength of a
                            # button they pressed for a different one.
                            _uid = update.effective_user.id if update.effective_user else ""
                            _lang = self._lang(update)
                            kb = InlineKeyboardMarkup([[
                                InlineKeyboardButton(t("btn_take_it", _lang),
                                    callback_data=f"confirm:{new_idea.id}:{_uid}"),
                                InlineKeyboardButton(t("lbl_limit", _lang),
                                    callback_data=f"setlimit:{new_idea.id}:{_uid}"),
                                InlineKeyboardButton(t("btn_skip", _lang),
                                    callback_data=f"reject:{new_idea.id}:{_uid}"),
                            ]])
                            from bot.formatters.idea_context import idea_context_lines
                            await self._send(update,
                                render_reanalyzed_offer(original_idea, new_idea)
                                + "".join(f"\n{html.escape(x)}" for x in
                                          idea_context_lines(self.engine, _uid, new_idea)),
                                reply_markup=kb)
                            audit(system_log,
                                  f"Drift re-analysis offered for {new_idea.asset} "
                                  f"@ {new_price} (NOT executed)",
                                  action="auto_reanalyze", result="OFFERED")
                            return
                    except Exception as retry_exc:
                        audit(system_log, f"Auto re-analyze failed: {retry_exc}",
                              action="auto_reanalyze", result="ERROR")

            # One reading of what the answer placed (`confirm_result`): the
            # private prefix list here missed every refusal `confirm_trade`
            # writes without "REJECTED" -- the chosen-strategy refusal, the
            # duplicate skip, paper-disabled, the practice cooldown -- and
            # each was announced "✅ executed" and posted publicly.
            from bot.core.confirm_result import left_resting, outcome_unverified, placed_nothing
            if outcome_unverified(result):
                # THE THIRD OUTCOME: the venue confirmed the order neither
                # way. Not "\u2705 executed" (nothing is on the book and the
                # public channel has nothing to announce) and not "\u274c
                # failed" (a claim about the venue nobody could make). The
                # answer itself says what the executor recorded and what the
                # next positions pass does about it.
                msg = f"\u26a0\ufe0f {t('trade_outcome_unverified', self._lang(update))}\n\n{result}"
            elif left_resting(result):
                # A limit order placed to REST: not a trade yet, and "Trade
                # executed!" over it was a claim about a fill nobody had.
                msg = f"\u23f3 {t('trade_order_resting', self._lang(update))}\n\n{result}"
            elif not placed_nothing(result):
                # No public post from here: the agent's open is announced by
                # the engine when the operator's row is open, at confirm or on
                # the pass the limit fills (`_announce_agent_open`).
                msg = f"\u2705 {t('trade_executed_ok', self._lang(update))}\n\n{result}"
            else:
                msg = f"\u274c {t('trade_executed_fail', self._lang(update))}\n\n{result}"
            # Try edit first (works for text messages), fall back to new message
            # (needed when buttons are on a photo message from chart flow)
            try:
                await self._send(update, msg, edit=True)
            except Exception:
                await self._send(update, msg)
            # Remove buttons from the original message (best-effort)
            try:
                if update.callback_query and update.callback_query.message:
                    await update.callback_query.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
        elif data.startswith("reject:"):
            parts = data.split(":")
            trade_id = parts[1]

            # OWNERSHIP FIRST — see the note in the confirm branch. This set is
            # shared with `confirm:`, so denying a stranger here after
            # consuming the id would burn the owner's confirm as well.
            #
            # M3 FIX: validate callback belongs to requesting user.
            # RC-AUD-004: fail-closed — a missing owner tag means a crafted
            # callback (legitimate buttons are always "reject:<id>:<uid>").
            expected_uid = parts[2] if len(parts) > 2 else None
            caller_uid = str(update.effective_user.id) if update.effective_user else None
            if not self._callback_owner_ok(caller_uid, expected_uid):
                await self._send(update,
                    "\U0001f512 <b>Access denied</b>\n\n"
                    "Only the user who requested this trade can reject it.",
                    edit=True)
                audit(system_log,
                      f"Callback IDOR blocked: caller={caller_uid} expected={expected_uid}",
                      action="callback_idor_block", result="DENIED")
                return

            # Double-tap guard
            if not hasattr(self, '_confirmed_ids'):
                self._confirmed_ids: set[str] = set()
            if trade_id in self._confirmed_ids:
                try:
                    await query.answer("Already processed")
                except Exception:
                    pass
                return
            self._confirmed_ids.add(trade_id)
            try:
                result = self.engine.reject_trade(trade_id)
            except Exception as exc:
                audit(system_log, f"reject_trade raised: {exc}",
                      action="reject_trade", result="ERROR")
                await self._send(update,
                    f"\u274c <b>Trade execution failed:</b> {_safe_exc_text(exc)}",
                    edit=True)
                return
            msg = f"\u274c Got it, trade skipped.\n\n{result}"
            try:
                await self._send(update, msg, edit=True)
            except Exception:
                await self._send(update, msg)
            try:
                if update.callback_query and update.callback_query.message:
                    await update.callback_query.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass

        audit(system_log, f"Callback: {data}", action="telegram_callback")
