"""The proactive-alert loop — a slice out of the handler.

`start_monitor` wires the engine's ProactiveMonitor to Telegram: the alert
sender (with the signal-card sender it installs on the host as
`_signal_card_fn`), the hooks that forward new signals and closes to the
marketing channels, the adoption and close cards, and the watchdog that
restarts the loop if it dies. `stop_monitor` cancels it; `_notify_admins`
is the operator broadcast every alert path ends in. `start_monitor` also
starts the v2.1 signal feed (`bot/core/v21/feed.py`), which reads public
candles and places nothing, and `stop_monitor` stops it
(`tests/test_v21_alerts.py`). While the bot's V21_90M_VIEW_ENABLED is on it
starts the v2.1 90m feed beside it, which pushes each reading to the website
and announces nothing (`tests/test_v21_90m_feed_start.py`). Their behaviour is
covered where it always was (`test_proactive_alert_staleness`,
`test_monitor_one_broken_check_does_not_silence_the_rest`,
`test_graceful_stop_is_armed`, `test_health_reports_monitor_checks_down`,
`test_position_watch_reaches_the_operator`);
`tests/test_handler_mixins.py` holds this class to the split's rules.

A mixin, not a leaf: the loop reads `self.engine`, `self.monitor`,
`self.forwarder` and `self.users`, and answers through the bot the
application hands it. The task handle it owns (`_monitor_task`) is declared
on the mixin, not on the host.
"""
from __future__ import annotations

import asyncio
import functools
import html
import os
import re
from typing import TYPE_CHECKING, Awaitable, Callable, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes

from bot.config import CONFIG
from bot.core.order_state import close_did_not_happen, unfilled_order_heading
from bot.core.signal_confidence import displayed_confidence
from bot.formatters.money import signed_usd
from bot.marketing.public_text import close_outcome, public_close_line
from bot.skills.why_card import ALERT_KIND as WHY_CARD_KIND
from bot.skills.why_card import offer_why_card
from bot.utils.i18n import get_user_lang, t
from bot.utils.logger import _redact_string, audit, system_log

if TYPE_CHECKING:
    from bot.core.engine import RuneClawEngine
    from bot.core.proactive_monitor import ProactiveMonitor
    from bot.marketing.channel_forwarder import ChannelForwarder
    from bot.utils.user_store import UserStore


def close_card_for(msg: str, close_data):
    """The close-card payload this message may wear, or None for text only.

    Two independent reasons a card would misdescribe the message, and the
    slot is a shared last-write-wins one, so both have to be checked.

    1. WRONG POSITION (live incident 2026-07-07). With two closes in one
       sweep, THIS message's close may not be the slot's occupant, and the
       card would picture the other one. The symbol has to appear in the
       message. It is a weaker key than the trade id the slot now carries —
       the callback handler matches on that — but this callback receives only
       text, so the symbol is what there is to match on; two closes of the
       SAME symbol in one sweep are still indistinguishable here.
    2. NOT A CLOSE AT ALL. The slot is written only on success, so on a
       failed, kept-open or urgent message it holds an EARLIER close of
       possibly the same symbol: reason 1 passes and a green card swallows
       the only warning that a position is live and unprotected. The reading
       is `order_state`'s, derived from the close's own kept-open vocabulary
       plus the guards' headings — the hand-typed list it replaced knew the
       upper-case headings and missed the close's own "kept OPEN" answers,
       which the monitor loop forwards raw.
    """
    from bot.core.order_state import close_card_is_wrong

    if not close_data or not isinstance(close_data, dict) or close_card_is_wrong(msg):
        return None                     # an empty slot is no slot
    _cd_sym = str(close_data.get("symbol", "")).replace(
        "/", "").replace(":USDT", "").upper()
    _msg_norm = str(msg or "").replace("/", "").replace(":USDT", "").upper()
    if _cd_sym and _cd_sym not in _msg_norm:
        return None
    return close_data


def owner_chat_id(owner) -> Optional[int]:
    """The Telegram chat a per-user book's owner is reached at, or None.

    A per-user executor is keyed by the id its owner linked under: a Telegram
    id (digits) is also that person's private chat -- the same identity
    `user_portfolios.get(tg_id)` and `monitor.enable_chat(tg_id)` share --
    while a web-only account (`web:<uid>`) has no chat at all. None is an
    answer, never a fallback to somebody else's chat.
    """
    s = str(owner or "").strip()
    return int(s) if s.isdigit() else None


def signal_card_caption(idea, record_line: Optional[str] = None) -> str:
    """Caption a signal image with the same confidence the image renders.

    THE SIBLING CAPTION, in the other file. `telegram_handler`'s
    `_send_idea_with_door` was cured of printing the CALIBRATED figure beside
    an image drawn from the BLEND -- one `send_photo`, two numbers -- and this
    caption, the same claim about the same card one module over, was left
    reading `idea.confidence`. `displayed_confidence` is the one reading, so
    the caption and the image cannot disagree, and a hand-typed ticket's
    stamped 1.0 is not printed as a measurement.
    """
    pair = idea.asset.replace("/USDT", "")
    direction = (idea.direction.value if hasattr(idea.direction, "value")
                 else str(idea.direction))
    strategy = getattr(idea, "strategy_type", "").upper()
    strategy_text = f" [{strategy}]" if strategy else ""
    cap = (f"<b>{pair} {direction}</b>{strategy_text} | Conf "
           f"{displayed_confidence(idea).text()}")
    # The recipient's own live record in this idea's asset class
    # (`class_record_line`), computed by the sender, which knows who that is.
    return cap + (f"\n{html.escape(record_line)}" if record_line else "")


class AlertsMonitor:
    """The proactive-alert loop and the operator broadcast. Host contract below; methods after."""

    #: The running monitor task, created by `start_monitor` and cancelled by
    #: `stop_monitor` — the mixin's own state, declared so the type checker
    #: knows it exists.
    _monitor_task: Optional[asyncio.Task]
    #: The v2.1 signal feed's task, started beside the monitor and cancelled
    #: with it. None when the feed could not be started.
    _v21_feed_task: Optional[asyncio.Task]
    #: The v2.1 90m feed's task: started beside the monitor only while the
    #: bot's V21_90M_VIEW_ENABLED is on, cancelled with it. None otherwise.
    _v21_90m_feed_task: Optional[asyncio.Task]
    #: The signal-card sender `start_monitor` installs on the instance; the
    #: handler defaults it to None as a class attribute, and the trading
    #: group's contract names it under the same type.
    _signal_card_fn: Optional[Callable[..., Awaitable[None]]]

    if TYPE_CHECKING:
        # Provided by TelegramHandler, and ONLY declared here — declarations,
        # never bodies; tests/test_handler_mixins.py checks every name against
        # what the handler really defines.
        engine: RuneClawEngine
        monitor: ProactiveMonitor
        forwarder: ChannelForwarder
        users: UserStore

        def _is_admin_id(self, tg_id: str) -> bool: ...

        async def _bot_username(self, bot=None) -> Optional[str]: ...

        def _note_unprompted(self, chat_id: str, kind: str,
                             text: str) -> None: ...

        async def _fetch_chart_timeframes(self, asset: str, primary_data: dict | None) -> dict: ...

    def _signal_caption_for(self, chat_id: str, idea) -> str:
        """The signal image's caption for THIS recipient: the shared caption,
        with the recipient's own live record in the idea's asset class
        (`class_record_line`) and the idea's entry timing
        (`entry_timing_line`). The record is per recipient because the image
        goes to every watching chat, and the operator's record is the
        operator's to see; the timing is the idea's, the same for everyone."""
        from bot.formatters.idea_context import idea_context_lines
        lines = idea_context_lines(self.engine, chat_id, idea)
        return signal_card_caption(idea, "\n".join(lines) or None)

    async def start_monitor(self, bot) -> None:
        """Start the proactive monitor background task.
        Called from main.py after the Telegram app is initialized."""
        # Restore the persisted /watch list and auto-enroll the operator if it's
        # empty, so CRITICAL safety alerts survive restarts (previously the watch
        # list was in-memory only and every restart muted them until /watch on).
        try:
            self.monitor.hydrate()
        except Exception as exc:
            system_log.debug("proactive monitor hydrate skipped: %s", exc)
        # One boot-time tier push so the website's plan column converges with
        # the bot's tier authority even if it missed earlier /set_tier runs.
        try:
            from bot.utils.website_sync import sync_tiers_in_background
            sync_tiers_in_background(self.users.all_tiers())
        except Exception:
            pass
        # Wire up channel forwarder
        self.forwarder.set_bot(bot)
        async def _send_fn(chat_id: str, text: str, buttons=None):
            # `buttons` = optional (label, callback_data) pairs from proposal
            # alerts; the callbacks route to already-guarded handlers.
            #
            # RETURNS WHAT TELEGRAM ANSWERED AND RAISES WHAT IT REFUSED. This
            # sender swallowed every exception, so the one caller,
            # `ProactiveMonitor._dispatch`, could not see a failure: its
            # transport retry never retried, its "LOST after retries" audit
            # never ran, and a send that failed was recorded as sent. A v2.1
            # receipt reads Telegram's timestamp from the returned message,
            # and a receipt that said "delivered" for a send that failed
            # would be the worst kind of wrong.
            markup = None
            if buttons:
                markup = InlineKeyboardMarkup(
                    [[InlineKeyboardButton(lbl, callback_data=cb)]
                     for lbl, cb in buttons])
            return await bot.send_message(
                chat_id=int(chat_id), text=text, parse_mode="HTML",
                reply_markup=markup)

        async def _notify_chats(chat_ids, kind: str, text: str, *,
                                photo=None, reply_markup=None) -> list[str]:
            """Deliver one unprompted card to each chat, and record what LANDED.
            Returns the chats it landed in, for the one caller that must know.

            ONE WALK, because the record has to ride the delivery. These
            hooks had seven send loops between them, each with its own
            `try`/`except pass`, and a record added to six of them is the
            `/setllm` ten-of-eleven shape - the branch written next is the one
            that forgets. `text` is what the reader sees: a photo's CAPTION is
            its readable half, and the PNG is not something a transcript can
            hold.

            `chat_ids` is PASSED rather than read here, because these hooks do
            not agree about who to notify - five take `CONFIG.telegram.chat_id`
            and two read `ADMIN_CHAT_ID` from the environment first. That is a
            second copy, and it is recorded rather than swept: collapsing it
            would change who is notified on a deployment that sets the two
            differently, which is not this slice's subject.
            """
            landed: list[str] = []
            for cid in chat_ids:
                try:
                    if photo is not None:
                        await bot.send_photo(
                            chat_id=int(cid), photo=photo, caption=text,
                            parse_mode="HTML", reply_markup=reply_markup)
                    else:
                        await bot.send_message(
                            chat_id=int(cid), text=text, parse_mode="HTML",
                            reply_markup=reply_markup)
                except Exception as exc:
                    system_log.debug("%s notify to %s failed: %s",
                                     kind, cid, exc)
                    continue
                # AFTER the await and per RECIPIENT: the send can fail for one
                # chat and succeed for another, and a record written above it
                # would tell the model the bot said something nobody received.
                self._note_unprompted(str(cid), kind, text)
                landed.append(str(cid))
            return landed

        # Opt-in: push a setup chart (with entry/SL/TP lines) alongside each
        # proactive NEW SIGNAL alert. Renders off-thread; degrades silently.
        async def _chart_fn(chat_id: str, idea) -> None:
            try:
                system_log.info("proactive _chart_fn called for %s", idea.asset if idea else "None")
                if not CONFIG.telegram.send_charts:
                    system_log.info("proactive chart: disabled in config")
                    return
                from bot.skills import chart_renderer
                if not chart_renderer.charts_available():
                    system_log.info("proactive chart: libs not available")
                    return
                candles_by_tf = await self._fetch_chart_timeframes(idea.asset, None)
                system_log.info("proactive chart candles: %s", {k: len(v) for k, v in candles_by_tf.items()} if candles_by_tf else "empty")
                if not candles_by_tf:
                    return
                await chart_renderer.send_idea_charts_multi(
                    bot, int(chat_id), candles_by_tf, idea,
                    theme=CONFIG.telegram.chart_theme)
                system_log.info("proactive chart sent for %s", idea.asset)
            except Exception as exc:  # noqa: BLE001 — best-effort
                system_log.warning("proactive chart_fn skipped: %s", exc, exc_info=True)

        self.monitor.set_chart_fn(_chart_fn)

        # Who may see an audience="admin" alert. The monitor imports no
        # telegram, so it cannot ask this itself; `_is_admin_id` stays the ONE
        # definition of admin rather than the monitor carrying a second copy.
        self.monitor.set_admin_fn(self._is_admin_id)

        # The transcript door for the 34 alert types `_dispatch` delivers,
        # injected for the reason the two above are: the monitor imports
        # neither the conversation store nor the user store, and whether a
        # chat may HAVE a transcript is an admission question. One recorder
        # for both alert doors - this one and the hooks below.
        self.monitor.set_record_fn(self._note_unprompted)

        # Per-source signal switches (bot/core/signal_prefs.py): who switched
        # a registered source off on Telegram, read from the website and kept
        # a minute, and the hand-over of each public signal's title for
        # signal email. Injected because the monitor imports no website code.
        # A refresh is started off the alert path, now and when stale.
        from bot.core.signal_prefs import SignalPrefs
        from bot.utils import website_sync as _ws
        self.signal_prefs = SignalPrefs(_ws.fetch_signal_telegram_off)
        self.monitor.set_signal_prefs(self.signal_prefs)
        self.monitor.set_signal_event_fn(_ws.post_signal_event_in_background)
        self.signal_prefs.refresh_if_stale()

        # The operator's anomaly dials, same injection shape and for the same
        # reason: the monitor imports neither telegram nor the user store, so
        # it asks rather than reads. The OPERATOR's row is the one that counts
        # because these alerts go to the operator chats — a per-user version
        # belongs with per-user alerting, which does not exist yet.
        def _anomaly_prefs_fn() -> dict:
            from bot.core.anomaly_scope import DEFAULT_BUDGET_PER_HOUR, DEFAULT_INTERVAL_SEC, SCOPE_HELD
            for cid in sorted(self.monitor._configured_operator_chats()):
                got = self.users.anomaly_prefs(cid)
                if got:
                    return got
            return {"scope": SCOPE_HELD, "interval": DEFAULT_INTERVAL_SEC,
                    "budget": DEFAULT_BUDGET_PER_HOUR}

        self.monitor.set_anomaly_prefs_fn(_anomaly_prefs_fn)

        # Signal card image renderer — sends a styled PNG card for each signal
        _bot_ref = bot
        async def _signal_card_fn(chat_id: str, idea, rank: int = 1,
                                  scan_data: dict = None) -> None:
            try:
                from bot.formatters.signal_card import signal_card_from_idea
                png = signal_card_from_idea(idea, rank=rank, scan_data=scan_data or {})
                if png:
                    import io as _io
                    buf = _io.BytesIO(png)
                    buf.name = "signal.png"
                    uid = CONFIG.telegram.chat_id or chat_id
                    # Build confirm/reject buttons on the card image. This is an
                    # engine→user push path (no `update`); resolve lang from chat_id.
                    _sc_lang = get_user_lang(self.users, chat_id)
                    kb = InlineKeyboardMarkup([[
                        InlineKeyboardButton(t("btn_take_it", _sc_lang),
                            callback_data=f"confirm:{idea.id}:{uid}"),
                        InlineKeyboardButton(t("lbl_limit", _sc_lang),
                            callback_data=f"setlimit:{idea.id}:{uid}"),
                        InlineKeyboardButton(t("btn_skip", _sc_lang),
                            callback_data=f"reject:{idea.id}:{uid}"),
                    ]])
                    cap = self._signal_caption_for(chat_id, idea)
                    await _bot_ref.send_photo(
                        chat_id=int(chat_id), photo=buf,
                        caption=cap, parse_mode="HTML",
                        reply_markup=kb)
            except Exception as exc:
                system_log.debug("Signal card send failed: %s", exc)

        self._signal_card_fn = _signal_card_fn

        async def _why_card_send(chat_id: str, text: str) -> None:
            # A message of its own, through the outbound scrub and the one
            # walk, which records it in the chat's transcript once it has
            # landed, like every other card this loop sends unprompted.
            from bot.utils.outbound import reply_safe
            await _notify_chats([chat_id], WHY_CARD_KIND, reply_safe(text))

        # Hook: forward new signals to marketing channels + send signal card
        _forwarder = self.forwarder
        _original_dispatch = self.monitor._dispatch

        async def _dispatch_with_forward(alert, send_fn):
            await _original_dispatch(alert, send_fn)
            # Send signal card image for trade signals
            if alert.alert_type == "TRADE_SIGNAL" and alert.idea is not None:
                # The image goes where the text went: `_recipients_for` is the
                # one reading of an alert's audience. This loop walked every
                # watching chat, so a re-offer the text sends to the operator
                # alone still reached every watcher as a picture.
                for cid in list(self.monitor._recipients_for(alert)):
                    try:
                        await _signal_card_fn(cid, alert.idea, rank=1)
                    except Exception:
                        pass
                    # The "Why this trade" card (WHY_THIS_TRADE, off by
                    # default), AFTER this chat's signal text and image have
                    # gone: `offer_why_card` starts a task and returns, so
                    # the next chat's signal does not wait for a model.
                    offer_why_card(
                        alert.idea, host=self,
                        lang=functools.partial(get_user_lang, self.users, cid),
                        send=functools.partial(_why_card_send, str(cid)))
                # Forward to marketing channels
                try:
                    await _forwarder.post_signal(alert.idea)
                except Exception:
                    pass

        self.monitor._dispatch = _dispatch_with_forward

        async def _dm_fn(chat_id: str, text: str) -> None:
            # The website's tripped price alerts are acked back as sent or
            # failed, so this one RAISES (as `_send_fn` above now does too) —
            # and it goes through the outbound scrub, because it is a reply to
            # a person that `_send` never sees.
            from bot.utils.outbound import reply_safe
            await bot.send_message(chat_id=int(chat_id), text=reply_safe(text),
                                   parse_mode="HTML")
        self.monitor.set_dm_fn(_dm_fn)
        self._monitor_task = asyncio.create_task(self.monitor.run(_send_fn))

        # Task-death tripwire: a dead monitor task means ALL internal alerting
        # is down while trading continues. Audit CRITICAL immediately (normal
        # shutdown cancellation is not a death).
        def _monitor_task_died(task) -> None:
            if task.cancelled():
                return
            exc = task.exception()
            audit(system_log,
                  f"Proactive monitor task DIED: {exc!r} — internal alerting "
                  f"is DOWN until restarted",
                  action="monitor_task", result="DIED",
                  data={"error": repr(exc)})

        self._monitor_task.add_done_callback(_monitor_task_died)

        # Reciprocal liveness: hand the engine a reference so its tick loop
        # can watch the monitor's heartbeat, plus a monitor-INDEPENDENT
        # callback that tells the admin and restarts the task when it died.
        # The SAME monitor object must be reused on restart — it carries the
        # _dispatch forward hook above and all dedup/watch state.
        self.engine._proactive_monitor = self.monitor

        async def _on_monitor_stale(age_s: float) -> None:
            restarted = False
            task = self._monitor_task
            if task is not None and task.done():
                self._monitor_task = asyncio.create_task(self.monitor.run(_send_fn))
                self._monitor_task.add_done_callback(_monitor_task_died)
                restarted = True
            msg = (f"🚨 <b>MONITOR STALLED</b> — the proactive alert loop last "
                   f"ran {age_s:.0f}s ago. Internal safety alerting was DOWN."
                   + ("\n♻️ The monitor task had died and was RESTARTED."
                      if restarted else
                      "\n⚠️ The task is still running but not progressing — "
                      "a hung send may be blocking it. Consider a restart."))
            await _notify_chats(_notify_chat_ids, "MONITOR_STALLED", msg)

        self.engine._monitor_stale_callback = _on_monitor_stale

        # Register trade-close notification callback
        admin_chat_id = CONFIG.telegram.chat_id
        # Parse comma-separated admin chat IDs into list of ints
        _notify_chat_ids: list[int] = []
        if admin_chat_id:
            for cid in admin_chat_id.split(","):
                cid = cid.strip()
                if cid.isdigit():
                    _notify_chat_ids.append(int(cid))
        async def _on_trade_closed(msg: str) -> None:
            """Send a rich close confirmation to admin when the OPERATOR's
            book closes a trade -- the one book whose closes are the agent's
            own, and so the one that may reach the public channels."""
            if not _notify_chat_ids:
                return
            await _deliver_close(
                _notify_chat_ids, msg,
                getattr(self.engine.live_executor, '_last_close_data', None),
                public=True)

        async def _deliver_close(chat_ids, msg: str, close_slot, *,
                                 public: bool) -> None:
            """One close, rendered once, to `chat_ids` -- and to the public
            channels only when `public`.

            The renderer is shared with the owner's door below: a second copy
            of this card is a second answer about what a close looks like.
            `close_slot` is the last-close record of the book that CLOSED the
            trade, never assumed to be the operator's.

            A message reporting a close that did NOT happen (`order_state`'s
            reading, the one the card guard and the engine's audit take) is
            headed "Not closed", recorded under that word, and never posted
            publicly.
            """
            kept_open = close_did_not_happen(msg)
            # A RESTING ORDER THAT ENDED WITHOUT A POSITION IS NOT A CLOSE.
            # Every limit that expired or was cancelled reached this door as
            # one: headed "Closed", recorded TRADE_CLOSED and posted to the
            # public channels as "TRADE CLOSED ... #TradeResult". With an
            # earlier close of the same symbol in the slot, the card and the
            # public post were THAT close, published again as a new result.
            unfilled = unfilled_order_heading(msg)
            try:
                # Try to render a styled PNG close card. The decision of
                # WHETHER this message may wear a card is `close_card_for`,
                # a seam: inline, it was pinned by a source window that a
                # mutation adding `and False` to the guard walked straight
                # through.
                close_data = close_card_for(msg, close_slot)
                close_png = None
                if close_data:
                    try:
                        from bot.formatters.signal_card import render_close_card
                        close_png = render_close_card(close_data)
                    except Exception as exc:
                        system_log.debug("Close card render failed: %s", exc)

                if close_png:
                    # Send as photo with brief caption
                    from bot.formatters.signal_card import humanize_close_reason
                    sym = close_data.get("symbol", "").replace("/", "").replace(":USDT", "")
                    direction = close_data.get("direction", "")
                    # `.get(k, 0)` defaults a MISSING key only; a close booked
                    # UNPRICED carries a present None, which formats as a
                    # TypeError and, before that, would have read as $0.00 —
                    # a break-even nobody measured, in the caption under a
                    # card that says "unread".
                    pnl_usd = close_data.get("pnl_usd")
                    reason = close_data.get("reason", "closed")
                    pnl_emoji, reason_short = humanize_close_reason(reason, pnl_usd)
                    _pnl_txt = "unread" if pnl_usd is None else f"{signed_usd(pnl_usd)}"
                    cap = (f"{pnl_emoji} <b>{html.escape(sym)}</b> {direction} CLOSED\n"
                           f"PnL: {_pnl_txt} | {html.escape(reason_short)}")
                    # The share button re-renders in PERCENT; it never forwards
                    # this caption, which carries dollars and is private by
                    # design. close_share_button returns None when the close
                    # cannot be told honestly (no readable percent), and then
                    # there is simply no button — see formatters/share_invite.
                    _share_kb = None
                    try:
                        from bot.formatters.share_invite import close_share_button
                        _btn = close_share_button(
                            close_data, await self._bot_username(bot))
                        if _btn:
                            _share_kb = InlineKeyboardMarkup(
                                [[InlineKeyboardButton(_btn["text"], url=_btn["url"])]])
                    except Exception as _sx:
                        system_log.debug("share button skipped: %s", _sx)
                    await _notify_chats(chat_ids, "TRADE_CLOSED", cap,
                                        photo=close_png,
                                        reply_markup=_share_kb)
                else:
                    # Fallback to text — use reason-specific heading. close_data
                    # can be None here, so there's no pnl_usd to key the sign
                    # off; fall back to a text heuristic on msg in that case.
                    from bot.formatters.signal_card import humanize_close_reason
                    reason = close_data.get("reason", "") if close_data else ""
                    # No `, 0` default: an unpriced close must reach
                    # humanize_close_reason as None so it answers ⚪ rather
                    # than the ✅ that `0 >= 0` buys. With no record, the
                    # private text's own net figure is the sign when it has
                    # one ("+$" or "-$"); a text with neither (an unread P&L,
                    # a kept-OPEN notice) is no sign, where an absent "+$"
                    # used to read as a loss.
                    pnl_for_sign = (close_data.get("pnl_usd") if close_data
                                    else (1.0 if "+$" in msg
                                          else -1.0 if "-$" in msg else None))
                    emoji, heading = humanize_close_reason(reason, pnl_for_sign)
                    # A CLOSE THAT DID NOT HAPPEN IS NOT HEADED "CLOSED". A
                    # rejected flatten, a close kept OPEN, a position with no
                    # stop: the message reaches this renderer because the
                    # operator must read it, and it has no record, so the
                    # heading fell to the generic "⚪ Closed" (or "❌ Closed"
                    # off a "-$" in the text) above "the position is still
                    # OPEN". The reading is `order_state`'s, the one the card
                    # guard and the engine's audit already take.
                    if kept_open:
                        emoji, heading = "\u26a0\ufe0f", "Not closed"
                    elif unfilled:
                        emoji, heading = unfilled
                    sym = close_data.get("symbol", "") if close_data else ""
                    direction = close_data.get("direction", "") if close_data else ""
                    if sym and direction:
                        card = f"{emoji} <b>{html.escape(sym)}</b> {direction} {heading}\n\n"
                    else:
                        card = f"{emoji} <b>{heading}</b>\n\n"
                    for line in msg.strip().split("\n"):
                        card += f"{html.escape(line)}\n"
                    # The record's word too: "[TRADE_CLOSED] Not closed ...
                    # still OPEN" would hand the model two answers.
                    await _notify_chats(
                        chat_ids,
                        ("NOT_CLOSED" if kept_open
                         else "ORDER_NOT_FILLED" if unfilled else "TRADE_CLOSED"),
                        card.strip())
            except Exception as exc:
                system_log.debug("Close notify send failed: %s", exc)

            # Not a trade result: the public channels carry the agent's
            # closes, and a close that did not happen is an operator matter.
            # It was posted as "TRADE CLOSED #TradeResult", an unprotected
            # position's "No exchange stop-loss could be placed" included.
            if not public or kept_open or unfilled:
                return

            # Forward trade close to marketing channels — those groups are
            # PUBLIC, and `msg` is the private close text: "PnL: +$12.3456
            # (+1.23%)". Compose the public line from close_data instead, in
            # percent. close_data is None here when the shared last-write-wins
            # slot did not match this close (see the guard above) or on a
            # failure message; the forwarder's own scrubber covers that path.
            try:
                # `msg` is PLAIN TEXT (live_executor's close card carries no
                # tags), and post_trade_closed now takes ready HTML — so the
                # fallback is escaped HERE, where we know which of the two we
                # picked. The forwarder used to escape both and printed
                # `public_close_line`'s own tags to the channel as a result.
                #
                # The headline's win/loss icon is the close RECORD's net sign,
                # handed over here where the record is; the forwarder used to
                # read it off the text, and the text leads with the gross move.
                # No record (the fallback) is no sign, and no trophy.
                await _forwarder.post_trade_closed(
                    public_close_line(close_data) or html.escape(msg),
                    outcome=close_outcome(close_data))
            except Exception:
                pass

        self.engine.set_close_notify_callback(_on_trade_closed)
        # Looked up when a call is made, so it posts through whichever
        # forwarder the handler holds then.
        async def _post_sleeve_call(call_html, skip=None, claim=None,
                                    on_sent=None, on_fail=None):
            # Looked up when a call is made, so it posts through whichever
            # forwarder the handler holds then. One argument is the wiring
            # probe; a delivery passes the groups already sent.
            if skip is None and claim is None and on_sent is None and on_fail is None:
                return await self.forwarder.post_sleeve_call(call_html)
            return await self.forwarder.post_sleeve_call(
                call_html, skip=skip, claim=claim, on_sent=on_sent, on_fail=on_fail)

        self.engine.set_sleeve_call_callback(_post_sleeve_call)

        # Register limit-fill notification callback
        async def _on_limit_filled(msg: str) -> None:
            """Send a notification when a limit order is filled (position opened)."""
            if not _notify_chat_ids:
                return
            await _deliver_fill(_notify_chat_ids, msg)

        async def _deliver_fill(chat_ids, msg: str) -> None:
            try:
                from datetime import datetime as _dt, timezone as _tz
                card = "\U0001f4e5 <b>TRADE OPENED</b>\n"
                card += "\u2500" * 28 + "\n\n"
                for line in msg.strip().split("\n"):
                    card += f"{html.escape(line)}\n"
                card += "\n" + "\u2500" * 28
                card += f"\n\U0001f43e RUNECLAW | {_dt.now(_tz.utc).strftime('%H:%M')} UTC"
                card += "\n<a href='#'>#RUNECLAW #LimitFill</a>"
                await _notify_chats(chat_ids, "LIMIT_FILLED",
                                    card.strip())
            except Exception as exc:
                system_log.debug("Fill notify send failed: %s", exc)

        self.engine.set_fill_notify_callback(_on_limit_filled)

        # The public channel's TRADE OPENED post, made when the agent's
        # position OPENS (a fill at confirm, or a resting limit filling on a
        # later pass), off the row's levels -- `_announce_agent_open`.
        async def _on_agent_opened(levels: dict) -> None:
            await _forwarder.post_trade_opened(levels)

        self.engine.set_public_open_callback(_on_agent_opened)

        # Register periodic-sync adoption notification callback. These are
        # informational — the position/order is now TRACKED, nothing closed —
        # and were previously misrouted to the close path and rendered as
        # "❌ Closed — SYNC: Adopted untracked position B from exchange".
        async def _on_exchange_sync(msg: str) -> None:
            if not _notify_chat_ids:
                return
            await _deliver_sync(_notify_chat_ids, msg)

        async def _deliver_sync(chat_ids, msg: str) -> None:
            try:
                card = "\U0001f504 <b>EXCHANGE SYNC</b>\n"
                card += "─" * 28 + "\n\n"
                for line in msg.strip().split("\n"):
                    card += f"{html.escape(line)}\n"
                card += ("\nThe bot found this on the exchange and is now "
                         "tracking it (SL/TP monitoring active).")
                await _notify_chats(chat_ids, "EXCHANGE_SYNC",
                                    card.strip())
            except Exception as exc:
                system_log.debug("Sync notify send failed: %s", exc)

        self.engine.set_sync_notify_callback(_on_exchange_sync)

        # A PER-USER book's close, fill and sync messages. They used to reach
        # the three hooks above, which are the OPERATOR's: the close was
        # forwarded to the public channels as the agent's trade and shown to
        # the operator unlabelled, and the person whose money it was was told
        # nothing. See `engine._announce_executor_message`.
        async def _on_owner_event(owner: str, kind: str, msg: str,
                                  close_slot=None) -> None:
            chat = owner_chat_id(owner)
            if chat is None:
                # Said, never silent -- and NOT redirected to the operator,
                # which would be the leak this door exists to close. A web-only
                # account (`web:<uid>`) has no Telegram chat to reach.
                system_log.warning(
                    "%s on the account of %r reached no chat: the owner has no "
                    "Telegram chat on record, so nothing was sent", kind, owner)
                return
            if kind == "close":
                await _deliver_close([chat], msg, close_slot, public=False)
            elif kind == "fill":
                await _deliver_fill([chat], msg)
            elif kind == "sync":
                await _deliver_sync([chat], msg)
            elif kind == "paper":
                # A resting PAPER limit filled, expired or was cancelled
                # (`engine._sweep_paper_limits`). Not a TRADE OPENED card: no
                # venue order exists, and the sentence says so.
                await _notify_chats([chat], "PAPER_LIMIT", html.escape(msg))
            else:
                system_log.warning("unknown owner event kind %r for %r", kind, owner)

        self.engine.set_owner_notify_callback(_on_owner_event)

        # ── Adoption notification ─────────────────────────────────
        async def _on_positions_adopted(adopted_symbols: list[str]) -> None:
            """Notify admin when exchange positions are adopted on startup.

            The card body is a PURE renderer (rich_cards.render_adoption_card)
            because while it lived inline here it was unreachable by tests —
            which is precisely how #999's per-position SL/TP outcome shipped
            and never rendered once. A surface with no seam has no assertion.
            """
            try:
                from bot.formatters.rich_cards import render_adoption_card
                _ex = getattr(self.engine, "live_executor", None)
                _positions = list(getattr(_ex, "_positions", {}).values()) if _ex else []
                lines = render_adoption_card(adopted_symbols, _positions).split("\n")
                admin_chat_id = (os.environ.get("ADMIN_CHAT_ID")
                                 or os.environ.get("TELEGRAM_CHAT_ID") or "")
                await _notify_chats(
                    [c.strip() for c in admin_chat_id.split(",")
                     if c.strip().isdigit()],
                    "POSITIONS_ADOPTED", "\n".join(lines))
            except Exception as exc:
                system_log.debug("Adopt notify send failed: %s", exc)

        self.engine.set_adopt_notify_callback(_on_positions_adopted)

        # ── Auto-confirm notification ──────────────────────────────
        async def _on_auto_confirmed(idea, result_msg: str) -> None:
            """Notify admin when the engine auto-confirmed an idea -- and say
            whether anything was placed.

            The engine calls this WHATEVER `confirm_trade` answered, and the
            card used to be one card: "🤖 AUTO-CONFIRMED TRADE ... Confidence
            exceeded auto-confirm threshold" over "Trade REJECTED by risk:
            DAILY_LOSS ..." or "⏭️ Skipped: already have...", recorded in the
            transcript as AUTO_CONFIRMED. The model was then told a trade was
            placed that the risk gate had refused. `placed_nothing` is the one
            reading of that answer (bot/core/confirm_result.py), and a refusal
            gets its own heading, its own closing sentence and its own record.
            """
            try:
                from bot.core.confirm_result import outcome_unverified, placed_nothing
                from bot.formatters.rich_cards import _fmt_price
                unverified = outcome_unverified(result_msg)
                refused = placed_nothing(result_msg) and not unverified
                pair = idea.asset.replace("/USDT", "")
                direction = idea.direction.value if hasattr(idea.direction, "value") else str(idea.direction)
                # The measured reading, for the reason the caption above gives.
                conf_txt = displayed_confidence(idea).text()
                from datetime import datetime as _dt, timezone as _tz
                card_lines = [
                    ("\U0001f916 <b>AUTO-CONFIRM: OUTCOME UNVERIFIED</b>" if unverified
                     else "\U0001f916 <b>AUTO-CONFIRM: NOTHING PLACED</b>" if refused
                     else "\U0001f916 <b>AUTO-CONFIRMED TRADE</b>"),
                    "\u2500" * 28,
                    "",
                    f"\U0001f4b0 <b>{pair}</b> {direction} | Conf <b>{conf_txt}</b>",
                    f"Entry: <code>{_fmt_price(idea.entry_price)}</code>",
                    f"SL: <code>{_fmt_price(idea.stop_loss)}</code> | TP: <code>{_fmt_price(idea.take_profit)}</code>",
                    "",
                ]
                # Add result preview. The executor's line already carries HTML
                # (<b>\u2026</b>); html.escape() would turn those into literal "<b>"
                # text in the card. Strip the tags first, then escape the plain
                # text so it renders cleanly under parse_mode=HTML.
                first_line = (result_msg.strip().split("\n")[0]
                              if isinstance(result_msg, str) else "")
                _plain = html.escape(re.sub(r"<[^>]+>", "", first_line)) if first_line else ""
                if unverified:
                    card_lines.append(
                        "Auto-confirm sent this idea and the venue confirmed it neither "
                        "way: nothing is recorded as placed, nothing is re-sent, and the "
                        "next positions pass asks the venue by client id. "
                        + (_plain or "the answer could not be read") + ".")
                elif refused:
                    card_lines.append(
                        "Auto-confirm tried this idea and nothing was placed: "
                        + (_plain or "the answer could not be read") + ".")
                elif _plain:
                    card_lines.append(f"\u2192 {_plain}")
                card_lines.extend([
                    "",
                    "\u2500" * 28,
                    f"\U0001f43e RUNECLAW | {_dt.now(_tz.utc).strftime('%H:%M')} UTC",
                    ("<i>Confidence cleared the auto-confirm threshold; whether "
                     "the order landed is not yet known.</i>" if unverified
                     else "<i>Confidence cleared the auto-confirm threshold; the "
                     "trade did not go through.</i>" if refused
                     else "<i>Confidence exceeded auto-confirm threshold</i>"),
                ])
                a_chat = (os.environ.get("ADMIN_CHAT_ID")
                          or os.environ.get("TELEGRAM_CHAT_ID") or "")
                # A TRADE WAS PLACED and the model did not know. This is
                # `_REPLY_CAPTURE`'s own subject with the user removed
                # entirely: no command was typed and no button was tapped,
                # so neither of the two doors that already record could see
                # it, and "did that go through?" one turn later reached a
                # model with the confirmation missing from its history.
                await _notify_chats(
                    [c.strip() for c in a_chat.split(",")
                     if c.strip().isdigit()],
                    ("AUTO_CONFIRM_UNVERIFIED" if unverified
                     else "AUTO_CONFIRM_REFUSED" if refused else "AUTO_CONFIRMED"),
                    "\n".join(card_lines))
            except Exception as exc:
                system_log.debug("Auto-confirm notify send failed: %s", exc)

        self.engine.set_auto_confirm_notify_callback(_on_auto_confirmed)
        self._claw_watch_task = None
        try:
            from bot.drain_watch.service import start_poll
            self._claw_watch_task = start_poll(bot)
        except Exception as exc:
            system_log.warning("claw watch poll did not start: %s", type(exc).__name__)
        # The v2.1 signal feed: public candles in, one snapshot per closed 15m
        # candle out. Signals only, it asks the keyless market-data client for
        # candles and nothing else.
        #
        # ITS OWN TASK, not a stage of the monitor loop: the first reading is
        # some two hundred candle requests, and the circuit-breaker and
        # stop-proximity checks must not wait behind it. The monitor's
        # `_check_v21_flips` announces what the feed finds, and says so when
        # the feed has stopped reading.
        self._v21_feed_task = None
        try:
            from bot.core.v21.feed import feed_state, run_feed
            from bot.utils.website_sync import sync_v21_in_background
            get_exchange = self.engine.get_futures_exchange

            async def _reading_to_website(snapshot: dict) -> None:
                # Each new reading goes to the website on its own thread. The
                # cycle's scan push carries it too, and that one waits for a
                # cycle; the board should not.
                sync_v21_in_background(snapshot)

            from bot.core import v21_receipts

            # Each flip is sealed on the website before it is held for the
            # monitor (bot/core/v21_receipts.py, off unless
            # V21_RECEIPTS_ENABLED is set), and the monitor reports how its
            # message went.
            self.monitor.set_delivery_fn(v21_receipts.report_delivery)
            self._v21_feed_task = asyncio.create_task(run_feed(
                feed_state(self.engine), get_exchange, on_reading=_reading_to_website,
                on_record=v21_receipts.on_record))
        except Exception as exc:
            system_log.warning("v2.1 signal feed did not start: %s", type(exc).__name__)
        # The v2.1 90m feed (bot/core/v21_90m/feed.py): the live strategy's 90m
        # signal, read from public candles, for the read-only 90m view. Only
        # while the bot's V21_90M_VIEW_ENABLED is on; off, nothing of it is
        # loaded. Its own task, like the 4h feed's. Each reading goes to the
        # website; it announces nothing, seals nothing and places nothing.
        self._v21_90m_feed_task = None
        try:
            from bot.core.v21_90m.flag import flag_on as v21_90m_view_on
            if v21_90m_view_on():
                from bot.core.v21_90m import feed as v21_90m_feed
                from bot.utils import website_sync
                get_quotes = self.engine.get_futures_exchange

                async def _ninety_to_website(snapshot: dict) -> None:
                    website_sync.sync_v21_90m_in_background(snapshot)

                self._v21_90m_feed_task = asyncio.create_task(v21_90m_feed.run_feed90(
                    v21_90m_feed.feed90_state(self.engine), get_quotes,
                    on_reading=_ninety_to_website))
        except Exception as exc:
            system_log.warning("v2.1 90m feed did not start: %s", type(exc).__name__)
        # The keeper of the admin v2.1 trading path. With the path off (the
        # default) a pass reads the switch and returns; it asks no venue and
        # reads no key. With it on, it keeps the stops of positions the path
        # opened and tells the admin whose position it is. It opens nothing.
        self._v21_keeper_task = None
        try:
            from bot.core.v21_trade import cards as v21_cards
            from bot.core.v21_trade.desk import desk_for
            from bot.core.v21_trade.keeper import run_keeper
            from bot.skills.v21_trade_commands import markup_for
            from bot.utils.outbound import reply_safe

            async def _tell_admin(admin_id: str, line: str) -> None:
                # The admin's own private chat, through the one walk every
                # unprompted card goes through, so it is in their transcript.
                await _notify_chats([int(admin_id)], "V21_TRADE_KEEPER", reply_safe(line))

            async def _ticket_to_admin(admin_id: str, answer: dict) -> bool:
                # A ticket asked for on the website: its card and its two
                # buttons go to the admin's own chat, where the OK is tapped.
                # True only when it landed; the desk throws the ticket away
                # otherwise.
                text, buttons = v21_cards.render(answer)
                landed = await _notify_chats(
                    [int(admin_id)], "V21_TRADE_TICKET", reply_safe(text),
                    reply_markup=markup_for(buttons))
                return bool(landed)

            held_desk = desk_for(self.engine)
            held_desk.deps.tell = _ticket_to_admin
            self._v21_keeper_task = asyncio.create_task(run_keeper(held_desk, _tell_admin))
        except Exception as exc:
            system_log.warning("v2.1 trade keeper did not start: %s", type(exc).__name__)

        # Pattern signal alerts (bot/patterns/alerts.py): opt-in per chat, and
        # nothing is sent while PATTERN_SIGNALS_ENABLED is off. Reads the feed
        # the strategy lab writes; writes only its own choices file.
        self._pattern_alert_task = None
        try:
            from bot.skills.pattern_commands import run_pattern_alerts

            async def _pattern_card_to_chat(chat_id: str, png, caption: str, markup) -> bool:
                landed = await _notify_chats([chat_id], "PATTERN_SIGNAL", caption,
                                             photo=png, reply_markup=markup)
                return bool(landed)

            self._pattern_alert_task = asyncio.create_task(run_pattern_alerts(_pattern_card_to_chat))
        except Exception as exc:
            system_log.warning("pattern alerts did not start: %s", type(exc).__name__)

    async def stop_monitor(self) -> None:
        """Stop the proactive monitor."""
        self.monitor.stop()
        # Never started, or started and already cancelled: nothing to await.
        task = getattr(self, "_monitor_task", None)
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        # The v2.1 feed, started beside the monitor. It ends on cancellation
        # and on nothing else.
        feed_task = getattr(self, "_v21_feed_task", None)
        if feed_task is not None:
            feed_task.cancel()
            try:
                await feed_task
            except asyncio.CancelledError:
                pass
        ninety_task = getattr(self, "_v21_90m_feed_task", None)
        if ninety_task is not None:
            ninety_task.cancel()
            try:
                await ninety_task
            except asyncio.CancelledError:
                pass
        keeper_task = getattr(self, "_v21_keeper_task", None)
        if keeper_task is not None:
            keeper_task.cancel()
            try:
                await keeper_task
            except asyncio.CancelledError:
                pass
        pattern_task = getattr(self, "_pattern_alert_task", None)
        if pattern_task is not None:
            pattern_task.cancel()
            try:
                await pattern_task
            except asyncio.CancelledError:
                pass
        extra = getattr(self, "_claw_watch_task", None)
        if extra is not None:
            extra.cancel()
            try:
                await extra
            except asyncio.CancelledError:
                pass

    async def _notify_admins(self, text: str, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Send a notification to all admin users."""
        # Audit F-15 (defense-in-depth): this is a second legitimate direct-send
        # chokepoint alongside _send() (it targets every admin's chat_id, not
        # the current update's), so it needs its own redaction rather than
        # inheriting _send()'s.
        if text:
            try:
                text = _redact_string(text)
            except Exception:
                pass
        for u in self.users.list_users():
            if u.get("role") == "admin" and u.get("authorized"):
                try:
                    await ctx.bot.send_message(
                        chat_id=int(u["telegram_id"]),
                        text=text, parse_mode="HTML")
                except Exception:
                    pass
