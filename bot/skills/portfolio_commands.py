"""The portfolio-and-record command group — a slice out of the handler.

`/portfolio`, `/performance`, `/daily_report`, `/risk`, `/enforcing`,
`/rejected`, `/costs`, `/holdtime`, `/signals`, `/classpf`, `/networth` and
`/exposure`: the cards that tell an operator what the book holds, what it
made, and what is refusing trades. Every one of them is a read; nothing here
places or closes an order. Their behaviour is covered where it always was
(`test_daily_report_risk_is_measured`, `test_trade_gate_parity`,
`test_win_rate_disclosure`, `test_telegram_web_parity`,
`test_universe_expansion`, `test_i18n_portfolio`, `test_paper_numbers_under_a_live_label`);
`tests/test_handler_mixins.py` holds this class to the split's rules.

`_unpriced_tag` moved with the group because `/portfolio` is its only
caller: the " (+N unpriced)" suffix on a W/L line, silent on a clean set,
that #1020 added so a corrected win rate cannot read as covering the whole
total beside it.

A mixin, not a leaf: every method reads `self.engine` and answers through
`self._send`, `self._send_photo` or `self._send_error`. `_format_networth`,
`_format_exposure` and `_format_research` are gone, the way `_format_rwa`
went: the card the website renders is fetched rendered rather than
formatted twice. `_format_exposure` used `or 0` on a missing total, which
is a confident zero for a book that was not read. `_format_networth`
printed a second copy of the same book the website already rendered.
"""
from __future__ import annotations

import html
from datetime import datetime
from typing import TYPE_CHECKING, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from bot.compat import UTC
from bot.config import CONFIG
from bot.core.live_executor import committed_margin, committed_margin_note, take_profit_note
from bot.core.trade_gate import caller_risk, entry_gate
from bot.formatters.money import signed_usd
from bot.formatters.realized_totals import (
    CLOSED_RECORD_UNREAD,
    closed_record_partial,
    closes_on_utc_day,
)
from bot.skills.chat_runtime import (
    live_account_absence,
    no_live_account_line,
    practice_view_note,
)
from bot.skills.command_guard import guard
from bot.utils.i18n import t
from bot.utils.logger import system_log
from bot.utils.paths import state_path
from bot.utils.trade_filter import ORPHAN_PREFIXES as _ORPHAN_PREFIXES
from bot.utils.win_rate import pnl_stats as _pnl_stats
from bot.utils.win_rate import trade_pnl as _trade_pnl
from bot.utils.win_rate import win_stats as _win_stats
from bot.warroom.warroom_bot import render_daily_report as wr_daily_report
from bot.warroom.warroom_bot import render_performance as wr_performance
from bot.warroom.warroom_bot import render_risk as wr_risk

if TYPE_CHECKING:
    from bot.core.engine import RuneClawEngine
    from bot.marketing.channel_forwarder import ChannelForwarder
    from bot.skills.skill_registry import SkillRegistry
    from bot.utils.user_store import UserStore


def _caller_dd_status(engine, user_id) -> dict:
    """``drawdown_status()`` of THIS caller's risk engine; ``{}`` if unread.

    Three cards here read `engine.risk`, the shared operator engine, so under
    per-user live /portfolio, /risk and /daily_report printed the operator's
    drawdown beside the caller's own equity and positions. ``{}`` is that
    reader's own word for unreadable, never the shared engine in its place.
    """
    risk = caller_risk(engine, str(user_id or ""))
    return (risk.drawdown_status() or {}) if risk is not None else {}


async def _send_journal_debrief(handler: "PortfolioCommands", update: Update,
                                user_id: str, *, own_account: bool) -> None:
    """The day's journal debrief after `/daily_report` (`LLM_SUMMARY_HOOKS`,
    off by default): three explain-only lines, sent to the caller alone.

    WHOSE DAY follows the card above it: the journal's own book for an admin
    whose card read the operator's (or the paper engine's), and for everyone
    else the rows that carry their own id. Never the operator's book for a
    member. The admin read here chooses a book; it is not a gate on the
    command, which `@guard("journal")` already is, so it lives outside the
    handler the gate record reads. Off, nothing is read, and a failure costs
    the card nothing.
    """
    try:
        from bot.core.summary_hooks import hooks_on, journal_debrief_text
        if hooks_on():
            debrief = await journal_debrief_text(
                handler.engine, caller_id=str(user_id),
                is_operator=handler._is_admin(update) and not own_account)
            if debrief:
                await handler._send(update, debrief)
    except Exception as exc:
        system_log.debug("journal debrief skipped: %s", type(exc).__name__)


def leverage_in_use(rows) -> tuple[Optional[float], int]:
    """The highest leverage among these open positions, and how many could
    not be read. ``(None, 0)`` for no rows, and for a book nobody read.

    The /risk card drew its leverage gauge from a literal ``1.0``, so it told
    every reader, in green, that the account ran at 1x whatever its positions
    ran at. A live position's leverage is read through `position_leverage`,
    which refuses the stored ``0``/``1`` an adopted position carries and
    derives it from the margin and notional when both were stated. A paper
    position's stored leverage is its real one, 1x included.
    """
    from bot.utils.leveraged_return import position_leverage
    if not rows:
        return None, 0
    read: list[float] = []
    unread = 0
    for p in rows:
        stored = getattr(p, "leverage", None)
        if not hasattr(p, "cost_usd"):          # paper: the stored leverage is the leverage
            try:
                lev: Optional[float] = float(stored) if stored is not None else None
            except (TypeError, ValueError):
                lev = None
            if lev is not None and not (lev >= 1.0 and lev != float("inf")):
                lev = None
        else:
            entry, qty = getattr(p, "entry_price", None), getattr(p, "quantity", None)
            notional: Optional[float] = None
            if entry is not None and qty is not None:
                try:
                    notional = float(entry) * float(qty)
                except (TypeError, ValueError):
                    notional = None
            lev = position_leverage(stored, getattr(p, "cost_usd", None), notional)
        if lev is None:
            unread += 1
        else:
            read.append(lev)
    return (max(read) if read else None), unread


def _unpriced_tag(stats: dict) -> str:
    """" (+N unpriced)" for a W/L line, or "" when everything scored.

    #1020 corrected the arithmetic on ten win counts and then showed the
    corrected rate with no hint that it covers fewer trades than the total
    beside it -- a field written and never read, which is the exact rule
    #1018 added ("a tally nothing reads answers nothing"). Silent on a clean
    set, because a caveat on every healthy line is how a real one is skipped.
    """
    try:
        n = int((stats or {}).get("unscored", 0) or 0)
    except (AttributeError, TypeError, ValueError):
        return ""
    return f" <i>(+{n} unpriced)</i>" if n > 0 else ""


#: The UTC day the agent's daily report was last posted to the public
#: channels. A claim written BEFORE the post (bot/utils/day_stamp.py).
PUBLIC_DAILY_POST_STAMP = state_path("data/public_daily_report.json")


def _claim_public_daily_post() -> bool:
    """True when today's public daily report may go out, and it is now
    recorded as gone.

    At most once per UTC day, across restarts. A stamp file that will not
    read is NOT "not yet posted" -- it may say it was -- and a claim that
    could not be saved would let the next call post again, so both answer
    False and say why. The private card has already been sent by then.
    """
    from bot.utils.day_stamp import ALREADY, CLAIMED, claim_period

    day = datetime.now(UTC).strftime("%Y-%m-%d")
    outcome, detail = claim_period(PUBLIC_DAILY_POST_STAMP, "daily_report", day)
    if outcome == CLAIMED:
        return True
    if outcome != ALREADY:
        system_log.warning(
            "Public daily report NOT posted: its once-a-day stamp is %s (%s), "
            "so whether it already went out today cannot be known.",
            outcome, detail)
    return False



def paper_windows(trades, now=None) -> dict:
    """Today's and the last seven days' net P&L on a paper book, from closes.

    The live branch's windows: today from 00:00 UTC, the week from seven days
    before that. A close with no `closed_at` cannot be placed in a window, so
    it counts toward the all-time total only. A window with no closes in it
    is a measured $0.00: the paper book prices every close it books.
    """
    from datetime import datetime as _dt
    from datetime import timedelta as _td

    from bot.compat import UTC as _UTC
    now = now or _dt.now(_UTC)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = today_start - _td(days=7)
    today = week = total = 0.0
    n_today = 0
    for row in trades:
        pnl = getattr(row, "pnl", None)
        if pnl is None:
            continue
        total += float(pnl)
        at = getattr(row, "closed_at", None)
        if at is None:
            continue
        if at.tzinfo is None:
            at = at.replace(tzinfo=_UTC)
        if at >= today_start:
            today += float(pnl)
            n_today += 1
        if at >= week_start:
            week += float(pnl)
    return {"today_pnl": round(today, 2), "week_pnl": round(week, 2),
            "total_pnl": round(total, 2), "trades_today": n_today}


def paper_exposure_pct(portfolio, state) -> Optional[float]:
    """The paper book's committed exposure, as the risk gate measures it.

    `PortfolioState.portfolio_exposure_pct` is a field nothing fills (its own
    comment says so), and the /portfolio card printed it: "EXPOSURE 0%" over
    two open paper positions (2026-10-18). The gate's reading is
    `get_position_value()` (margin plus unrealized) over equity
    (`RiskEngine`, PORTFOLIO_EXPOSURE), so the card asks the same one. None,
    never 0, when the equity is not positive or a position has no mark: the
    value then falls back to entry prices and is a partial, not a reading.
    """
    try:
        equity = float(state.equity_usd)
        if equity <= 0 or state.unpriced_positions:
            return None
        return float(portfolio.get_position_value()) / equity * 100.0
    except Exception:
        return None

class PortfolioCommands:
    """The book, the record and the gates, as cards. Host contract below; methods after."""

    if TYPE_CHECKING:
        # Provided by TelegramHandler, and ONLY declared here — declarations,
        # never bodies; tests/test_handler_mixins.py checks every name against
        # what the handler really defines.
        engine: RuneClawEngine
        registry: SkillRegistry
        forwarder: ChannelForwarder
        users: UserStore
        _WEB_LINK_HINT: str

        async def _send(self, update: Update, text: str,
                        reply_markup=None, edit: bool = False) -> None: ...

        async def _send_error(self, update: Update, command_name: str, exc: Exception) -> None: ...

        async def _send_photo(self, update: Update, png: bytes, caption: str,
                              reply_markup=None) -> bool: ...

        def _get_tg_id(self, update: Update) -> str: ...

        def _is_admin(self, update: Update) -> bool: ...

        async def _web_card_text(self, name: str, surface: str,
                                 telegram_id: str = "", params: Optional[dict] = None,
                                 unlinked: Optional[str] = None,
                                 keep_markup: bool = False) -> str: ...

        @staticmethod
        def _unlinked_hint(surface: str = "telegram") -> str: ...

        def _lang(self, update: Update) -> str: ...

        def _caller_executor(self, update: Update): ...

    @guard("portfolio")
    async def _cmd_classpf(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Live performance bucketed by asset class (Crypto / Metal /
        Commodity / ETF / Pre-IPO / Stock) — the evidence base for growing
        or pruning the non-crypto universe.

        ONE POPULATION. The rows are `/parity`'s own: `parity.class_rows` over
        the caller's closed positions in the shape the executor writes them
        (`closed_trade_row`), which is `strategy_exits` (filled, priced, not an
        execution abort). This card counted every filled close, execution
        aborts included, so its Stock row could say 60 trades beside
        `/parity`'s 52 and the idea card's line quoting it. What it leaves out
        is counted in its header (`parity.partition`), and a class's unpriced
        closes are said on its line, never scored either way."""
        from bot.core.market_scanner import category_for_symbol, category_icon

        # The book THIS caller may view, not the operator's. `live_view` is the
        # same reading the chat prompt and /positions take, and it answers None
        # rather than falling back — a per-class record of somebody else's
        # trades is not this caller's evidence base.
        user_id = self._get_tg_id(update)
        executor = self.engine.live_view(user_id).get("executor")
        if executor is None:
            await self._send(update, no_live_account_line(live_account_absence(user_id)))
            return
        trades = list(executor.closed_positions or [])
        # A record the executor could not read in full holds only the rows it
        # could read, and a file that would not parse at all arrives as [].
        # "No closed live trades yet" over that is the failed read printed as
        # an empty history.
        partial = closed_record_partial(executor)
        if not trades:
            await self._send(update, (f"📊 <i>{CLOSED_RECORD_UNREAD}</i>" if partial
                                      else "📊 No closed live trades yet — "
                                           "per-class stats appear after the first close."))
            return

        from bot.backtest.parity import class_rows, partition
        from bot.core.live_executor import closed_trade_row

        rows = [closed_trade_row(p) for p in trades]
        parts = partition(rows)
        classes = class_rows(rows)
        unpriced: dict[str, int] = {}
        for row in parts["unscored"]:
            cat = category_for_symbol(row.get("symbol", "") or "")
            unpriced[cat] = unpriced.get(cat, 0) + 1

        n_exits = sum(r["trades"] for r in classes.values())
        lines = ["📊 <b>Live performance by asset class</b>",
                 f"({n_exits} strategy exits, net PnL: the trades /parity counts)"]
        left_out = [f"{n} {word}" for n, word in (
            (len(parts["aborts"]), "execution aborts"),
            (len(parts["unscored"]), "unpriced"),
            (len(parts["non_fills"]), "never filled")) if n]
        if left_out:
            lines.append("Left out: " + " · ".join(left_out))
        if partial:
            lines.append(f"<i>{CLOSED_RECORD_UNREAD}</i>")
        # `class_rows` comes largest net first; a class nobody could price
        # last, because it has no place on that scale.
        for cat, r in classes.items():
            pf_s = "—" if r["pf"] is None else f"{r['pf']:.2f}"
            unpriced_s = f" · {unpriced[cat]} unpriced" if unpriced.get(cat) else ""
            n = r["trades"]
            lines.append(
                f"{category_icon(cat)} <b>{cat}</b>: {n} trade{'' if n == 1 else 's'} · "
                f"PF <b>{pf_s}</b> · WR {100.0 * r['win_rate']:.0f}% · "
                f"net {signed_usd(r['net'], grouped=False)}{unpriced_s}")
        for cat in [c for c in unpriced if c not in classes]:
            lines.append(
                f"{category_icon(cat)} <b>{cat}</b>: 0 priced trades · PF <b>—</b> · "
                f"WR — · net — · {unpriced[cat]} unpriced")
        lines.append("")
        lines.append("PF &gt; 1 = profitable class. Small samples lie — "
                     "judge classes on 20+ trades.")
        await self._send(update, "\n".join(lines))

    @guard("networth")
    async def _cmd_networth(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/networth — the caller's own read-only book: the connected exchange
        plus the on-chain wallet, paper labelled simulated and never added in.

        The card is `networth_card_text`, the seam the routed "my net worth"
        renders on both surfaces. Website chat no longer answers the sentence
        itself. Nothing here places, confirms, sizes, or closes."""
        await self._send(update,
                         await self.networth_card_text(self._get_tg_id(update)))

    async def networth_card_text(self, user_id: str, *,
                                 surface: str = "telegram") -> str:
        """The net-worth card — the website's own rendering, both surfaces,
        for THIS caller's book.

        ``surface="web"`` keeps the card's own markup. Telegram's tag strip
        turns ``<br>`` into a newline a browser collapses, which is right on
        Telegram and wrong on the page that used to render this card itself.
        The read is that caller's exchange plus their on-chain wallet, never
        the operator's book. Paper is labelled simulated and never added in.
        Nothing here places, confirms, sizes, or closes. Dollars stay on
        this private card.
        """
        return await self._web_card_text(
            "networth", surface=surface, telegram_id=str(user_id or ""),
            keep_markup=(surface == "web"))

    # ── The website chat's own cards, as commands ─────────────────────────
    # /replay and /letter are the operator agent's RECORD, rendered by the
    # website for every reader; /wallet and /defi are the CALLER's linked
    # on-chain wallet, which the website maps from their Telegram id. Each
    # fetches the card the website renders (one renderer, two
    # surfaces) through `_web_card_text`; nothing here re-formats a payload.

    @guard("replay")
    async def _cmd_replay(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                          *, stake: Optional[float] = None) -> None:
        """/replay [stake] — what every recorded agent trade would have made
        at your stake, mirrored from the real record (hypothetical, never a
        forecast). The card is `replay_card_text`, the seam the routed
        "replay every signal with $1k" renders on both surfaces; ``stake`` is
        how the free-text branch hands the figure in."""
        from bot.nlp.web_card_args import stake_from_token
        args = getattr(ctx, "args", None) or []
        want = stake if stake is not None else (stake_from_token(args[0]) if args else None)
        await self._send(update, await self.replay_card_text(want))

    async def replay_card_text(self, stake: Optional[float] = None, *,
                               surface: str = "telegram") -> str:
        """The what-if replay card — the website's own rendering, both
        surfaces; ``stake`` None lets the website apply its own default. The
        figure travels at twelve significant digits: ``:g`` keeps six, which
        sent ``12345.67`` as ``12345.7`` and ``999999.99`` as a round million
        — the caller's own number, printed back on the card as a different
        one — while twelve round-trips anything a human types.

        ``surface="web"`` keeps the card's own markup. Telegram's tag strip
        turns ``<br>`` into a newline a browser collapses, which is right on
        Telegram and wrong on the page that used to render this card itself.
        """
        return await self._web_card_text(
            "replay", surface=surface,
            params={"stake": (f"{stake:.12g}" if stake is not None else None)},
            keep_markup=(surface == "web"))

    @guard("letter")
    async def _cmd_letter(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/letter — the agent's letter for the last completed week, composed
        by the website from the recorded data (a week whose record could not
        be read says so inside the letter). The card is `letter_card_text`,
        the seam the routed "this week's letter" renders on both surfaces."""
        await self._send(update, await self.letter_card_text())

    async def letter_card_text(self, *, surface: str = "telegram") -> str:
        """The weekly letter card — the website's own rendering, both surfaces.

        ``surface="web"`` keeps the card's own markup. Telegram's tag strip
        turns ``<br>`` into a newline a browser collapses, which is right on
        Telegram and wrong on the page that used to render this card itself.
        """
        return await self._web_card_text(
            "letter", surface=surface, keep_markup=(surface == "web"))

    @guard("wallet")
    async def _cmd_wallet(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                          *, chain: str = "") -> None:
        """/wallet [chain] — the caller's linked on-chain wallet, mirrored
        read-only by the website (balances read straight from the chain;
        nothing here can move them). A caller whose Telegram account is not
        linked to a web account is told so, never shown somebody else's
        wallet. The card is `wallet_card_text`, the seam the routed "my
        wallet" renders on both surfaces."""
        args = getattr(ctx, "args", None) or []
        want = str(chain or (args[0] if args else "")).strip().lower()
        await self._send(update, await self.wallet_card_text(self._get_tg_id(update), want))

    async def wallet_card_text(self, user_id: str, chain: str = "", *,
                               surface: str = "telegram") -> str:
        """The wallet mirror card — the website's own rendering, both
        surfaces, for THIS caller's linked wallet; ``chain`` narrows it.

        ``surface="web"`` keeps the card's own markup. Telegram's tag strip
        turns ``<br>`` into a newline a browser collapses, which is right on
        Telegram and wrong on the page that used to render this card itself.
        """
        return await self._web_card_text(
            "wallet", surface=surface, telegram_id=str(user_id or ""),
            params={"chain": chain or ""}, keep_markup=(surface == "web"))

    @guard("defi")
    async def _cmd_defi(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/defi — the caller's Aave, Lido and Uniswap positions with their
        liquidation risk, read by the website straight from the protocols'
        contracts for the wallet linked to their web account. The card is
        `defi_card_text`, the seam the routed "my defi positions" renders on
        both surfaces. Website chat no longer answers the sentence itself.
        Nothing here repays, withdraws, or manages a position."""
        await self._send(update, await self.defi_card_text(self._get_tg_id(update)))

    async def defi_card_text(self, user_id: str, *, surface: str = "telegram") -> str:
        """The DeFi positions card — the website's own rendering, both
        surfaces, for THIS caller's linked wallet.

        ``surface="web"`` keeps the card's own markup. Telegram's tag strip
        turns ``<br>`` into a newline a browser collapses, which is right on
        Telegram and wrong on the page that used to render this card itself.
        The read is that caller's wallet, never somebody else's. Nothing
        here repays, withdraws, or manages a position.
        """
        return await self._web_card_text(
            "defi", surface=surface, telegram_id=str(user_id or ""),
            keep_markup=(surface == "web"))

    @guard("exposure")
    async def _cmd_exposure(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/exposure — net per-asset exposure across perps + on-chain spot,
        the same netting the web Exposure panel shows. The card is
        `exposure_card_text`, the seam the routed "my exposure" renders on
        both surfaces. Website chat no longer answers the sentence itself.
        The read is this caller's book. Nothing here resizes, hedges, or
        closes a position."""
        await self._send(update, await self.exposure_card_text(self._get_tg_id(update)))

    async def exposure_card_text(self, user_id: str, *, surface: str = "telegram") -> str:
        """The cross-venue exposure card — the website's own rendering, both
        surfaces, for THIS caller's book.

        ``surface="web"`` keeps the card's own markup. Telegram's tag strip
        turns ``<br>`` into a newline a browser collapses, which is right on
        Telegram and wrong on the page that used to render this card itself.
        The read nets that caller's perps against their on-chain spot, never
        the operator's book. Nothing here resizes, hedges, or closes a
        position.
        """
        return await self._web_card_text(
            "exposure", surface=surface, telegram_id=str(user_id or ""),
            keep_markup=(surface == "web"))

    @guard("journal")
    async def _cmd_holdtime(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Show hold-time analytics by strategy type."""
        try:
            from bot.formatters.market_cards import render_holdtime
            await self._send(update, render_holdtime(
                self.engine.hold_analytics.summary()))
        except Exception as exc:
            await self._send_error(update, "the hold-time analysis", exc)

    @guard("portfolio")
    async def _cmd_portfolio(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        user_id = self._get_tg_id(update)
        lang = self._lang(update)  # i18n: resolve once for this render
        # Use per-user portfolio if it exists, otherwise show shared
        if self.engine.user_portfolios.has_user(user_id):
            portfolio = self.engine.user_portfolios.get(user_id)
        else:
            portfolio = self.engine.user_portfolios.get(user_id)  # creates new one

        positions = portfolio.open_positions

        # Fetch fresh prices before rendering so PnL is accurate
        if positions:
            try:
                exchange = await self.engine.scanner._get_exchange()
                syms = list({p.asset for p in positions})
                tickers = await exchange.fetch_tickers(syms)
                fresh_prices = {s: float(t.get("last", 0)) for s, t in tickers.items() if t.get("last")}
                if fresh_prices:
                    portfolio.mark_to_market(fresh_prices)
            except Exception:
                pass  # fall back to whatever prices we have

        state = portfolio.snapshot()
        history = portfolio.trade_history

        # LIVE FIX: in LIVE mode, show real exchange balance prominently
        mode_str = "LIVE" if CONFIG.is_live() else "PAPER"
        # Everyone but the operator sees their own book. On a live bot a caller
        # with no live account to view (`live_view` scope "none": every
        # self-admitted paper user, and anybody not linked under per-user
        # live) gets their PRACTICE book, with a line saying so, where this
        # card used to print the operator's account.
        _practice_note = ""
        if mode_str == "LIVE" and self.engine.live_view(user_id).get("executor") is None:
            mode_str = "PAPER"
            _practice_note = practice_view_note(live_account_absence(user_id))
        # ── Values for the PNG stats card, set by BOTH branches ──────────
        # `state` is the PAPER tracker. The card below rendered six tiles
        # straight off it under a hero that was the real exchange equity, so a
        # live-only account read "$+0.00" IN GREEN, "0%" win rate, 0 trades and
        # "0.0%" drawdown in gray — every one of them a paper fact wearing a
        # live label, and `_pnl >= 0` is the table's "unreadable won" shape.
        # The text lines under it had already been rewritten around
        # realized_totals()/win_stats(); the PNG returns before they are ever
        # sent, so the honest half only ran when Pillow failed.
        #
        # None means NOT MEASURED and renders as an em dash in gray. It is
        # never the same value as a measured zero.
        _card_pnl: Optional[float] = None
        _card_wr: Optional[float] = None
        _card_open = 0
        _card_trades = 0
        _card_exposure: Optional[float] = None
        _card_dd: Optional[float] = None
        _card_dd_src: Optional[str] = None
        # Set when the realized figures on the card and in the text cover
        # part of the closed-trade record, because the record did not read
        # in full. The PNG returns before the text is sent, so its caption
        # has to carry it too.
        _record_note = ""
        sep = "─" * 16

        if mode_str == "LIVE":
            # ── LIVE MODE: show real exchange data ──
            # Truthful equity: None means the live balance is unreadable —
            # render "unavailable", never the paper baseline.
            display_equity, _eq_source = await self.engine.resolve_display_equity(user_id)
            _eq_str = (f"${display_equity:,.2f}" if display_equity is not None
                       else "unavailable")

            # The equity line above is already this caller's; the positions
            # below were the OPERATOR's, so one card carried two accounts —
            # the shape the status card was cured of. One reading now.
            executor = self.engine.live_view(user_id).get("executor")
            if executor is None:
                await self._send(update, no_live_account_line(live_account_absence(user_id)))
                return
            live_open = executor.open_positions
            all_closed = executor.closed_positions
            if closed_record_partial(executor):
                _record_note = t("closed_record_unread", lang)

            # Exclude adopted orphan trades and injected diagnostic artifacts
            # so Portfolio matches Performance numbers
            from bot.utils.trade_filter import NON_TRADE_CLOSE_REASONS as _NON_TRADE_REASONS
            live_closed = [t for t in all_closed
                           if not any(getattr(t, "trade_id", "").startswith(p) for p in _ORPHAN_PREFIXES)
                           and getattr(t, "close_reason", "") not in _NON_TRADE_REASONS]
            adopted_trades = [t for t in all_closed
                              if any(getattr(t, "trade_id", "").startswith(p) for p in _ORPHAN_PREFIXES)]

            # Calculate live PnL from closed positions (net of fees).
            #
            # THE LINE THE COMMENT BELOW WAS WRITTEN FOR. Five lines down, the
            # UNREALIZED total was rewritten to count what marked and say so
            # when the count was short, under the sentence "a partial sum
            # presented as a whole one is a wrong number wearing a measured
            # number's authority". This line was left as
            #
            #     sum((p.pnl_usd or 0) for p in live_closed)
            #
            # which is that exact defect on the REALIZED total — the bigger of
            # the two claims, because it is the money already gone.
            #
            # `pnl_usd` is None by design, not by accident: live_executor's
            # loader preserves a JSON null verbatim, under its own comment
            # recording that `float(x or 0)` reading it back as 0.0 "silently
            # converted 'we could not price this' into 'this broke even'".
            #
            # This function already KNOWS: `_win_stats` + `_unpriced_tag` below
            # print the unpriced count on the Session line. So the card
            # disclosed the unpriced closes for the W/L counts and folded the
            # same rows into Net as break-even, on one line, in one message.
            from bot.formatters.realized_totals import realized_totals
            _rt = realized_totals(live_closed)
            _pnl_known = _rt["net"] is not None
            _fees_known = _rt["fees"] is not None
            _unpriced_closes = _rt["unpriced"]
            # Kept as floats for the existing format strings; the display
            # branches below gate on the *_known flags, so a None total can
            # never reach a `:+,.2f`.
            live_total_pnl = _rt["net"] if _pnl_known else 0.0
            live_total_fees = _rt["fees"] if _fees_known else 0.0
            live_total_gross = _rt["gross"] if _rt["gross"] is not None else 0.0
            # Unrealized P&L for open positions -- the SAME rule /open_positions
            # now enforces, because this surface was left with the disease
            # after that one was cured. Two bugs sat in the old two lines:
            #
            #   `and lp.pnl_usd` is a falsiness test, so a position marked at
            #   exactly break-even was skipped alongside one that was never
            #   marked at all; and an unmarked position then contributed 0 to
            #   the sum, so the survivors were rendered as THE unrealized
            #   total with a colour on it.
            #
            # A partial sum presented as a whole one is a wrong number wearing
            # a measured number's authority. Count what marked, and say so
            # when the count is short.
            #
            # Scope, stated rather than implied: this separates "no mark" from
            # "a mark", not "fresh" from "stale". A position carrying an old
            # pnl_usd still counts here. Detecting staleness needs a mark
            # timestamp the executor does not currently carry, and claiming
            # more than that would be the defect one level up.
            live_unrealized = 0.0
            _marked = 0
            for lp in live_open:
                _u = getattr(lp, "pnl_usd", None)
                if _u is None:
                    continue
                live_unrealized += float(_u)
                _marked += 1
            _unmarked = len(live_open) - _marked

            # Live exposure
            _exp = committed_margin(live_open)
            live_exposure = _exp.total

            # Count filled vs pending for display
            _filled_count = sum(1 for lp in live_open if lp.status != "pending_fill")
            _pending_count = sum(1 for lp in live_open if lp.status == "pending_fill")
            _pos_display = f"{_filled_count}"
            if _pending_count > 0:
                _pos_display += f" + {_pending_count} pending"

            # The realized line, built the way the unrealized one below is:
            # three outcomes, and the shortfall said out loud when it is
            # partial. Colour is a claim — a green accent asserts "in profit"
            # as loudly as the number, and `>= 0` would have painted the
            # manufactured 0.00 green, which is the reading that costs most.
            if not _pnl_known:
                _net_pnl_line = (f"- {t('lbl_net_pnl', lang)}: "
                                 f"<code>{t('pnl_unknown', lang)}</code> ⚠️")
            else:
                _net_pnl_line = (f"- {t('lbl_net_pnl', lang)}: "
                                 f"<code>{signed_usd(live_total_pnl)}</code> "
                                 f"{'🟢' if live_total_pnl >= 0 else '🔴'}")
                if _unpriced_closes:
                    _net_pnl_line += (f" ⚠️ <i>"
                                      f"{t('total_partial', lang, n=_unpriced_closes)}</i>")

            lines = [
                f"\U0001f4bc <b>{t('portfolio_title', lang)}</b> (LIVE)",
                sep,
                "",
                f"- {t('lbl_equity', lang)}: <code>{_eq_str}</code>",
                f"- {t('lbl_open_positions', lang)}: <code>{_pos_display}</code>",
                (f"- {t('lbl_exposure', lang)}: <code>"
                 + (f"${live_exposure:,.2f}" if live_exposure is not None
                    else t('pnl_unknown', lang))
                 + "</code>" + committed_margin_note(_exp)),
                *([f"<i>{_record_note}</i>"] if _record_note else []),
                _net_pnl_line,
                (f"- {t('lbl_fees_paid', lang)}: <code>${live_total_fees:,.2f}</code>"
                 if _fees_known else
                 f"- {t('lbl_fees_paid', lang)}: "
                 f"<code>{t('pnl_unknown', lang)}</code> ⚠️"),
            ]
            if live_open and _marked == 0:
                # Every mark missing. A "$0.00" here, or the old silent
                # omission, both read as "nothing is riding on the book".
                lines.append(
                    f"- {t('lbl_unrealized_pnl', lang)}: "
                    f"<code>{t('pnl_unknown', lang)}</code> \u26a0\ufe0f")
            elif _marked:
                _u_line = (f"- {t('lbl_unrealized_pnl', lang)}: "
                           f"<code>{signed_usd(live_unrealized)}</code> "
                           f"{'🟢' if live_unrealized >= 0 else '🔴'}")
                if _unmarked:
                    _u_line += (f" \u26a0\ufe0f <i>"
                                f"{t('total_partial', lang, n=_unmarked)}</i>")
                lines.append(_u_line)

            # Open positions from LiveExecutor
            # Separate filled positions from pending limit orders
            filled_positions = [lp for lp in live_open if lp.status != "pending_fill"]
            pending_limits = [lp for lp in live_open if lp.status == "pending_fill"]

            if filled_positions:
                lines.extend(["", sep, "", f"<b>{t('hdr_open_positions', lang)}</b>"])
                for lp in filled_positions:
                    d_icon = "🟢" if lp.direction == "LONG" else "🔴"
                    lev_str = f" {lp.leverage}x" if (lp.leverage or 1) > 1 else ""
                    lines.append(
                        f"\n{d_icon} <b>{lp.symbol}</b> {lp.direction}{lev_str}"
                    )
                    lines.append(f"  {t('entry', lang)}: <code>${lp.entry_price:,.6f}</code>")
                    lines.append(f"  {t('lbl_size', lang)}: <code>${lp.cost_usd:,.2f}</code>")
                    if lp.stop_loss:
                        lines.append(f"  {t('lbl_sl', lang)}: <code>${lp.stop_loss:,.6f}</code> | {t('lbl_tp', lang)}: <code>${lp.take_profit:,.6f}</code>"
                                     f"{html.escape(take_profit_note(lp))}")

            if pending_limits:
                lines.extend(["", sep, "", f"⏳ <b>{t('hdr_pending_limits', lang)}</b>"])
                for lp in pending_limits:
                    d_icon = "🟢" if lp.direction == "LONG" else "🔴"
                    lev_str = f" {lp.leverage}x" if (lp.leverage or 1) > 1 else ""
                    pair = lp.symbol.replace("/", "").replace(":USDT", "")
                    # Calculate time since placed
                    if lp.opened_at:
                        # The module's own `datetime`. A local `from datetime
                        # import datetime` here made the name local to the
                        # WHOLE function, so the stats picture below raised
                        # UnboundLocalError whenever no limit order was
                        # resting, and /portfolio fell back to text.
                        age_secs = (datetime.now(UTC) - lp.opened_at).total_seconds()
                        if age_secs < 3600:
                            age_str = f"{age_secs / 60:.0f}m ago"
                        else:
                            age_str = f"{age_secs / 3600:.1f}h ago"
                    else:
                        age_str = "unknown"
                    lines.append(
                        f"\n{d_icon} <b>{pair}</b> {lp.direction}{lev_str} — LIMIT"
                    )
                    lines.append(f"  {t('lbl_limit', lang)}: <code>${lp.entry_price:,.6f}</code> | {t('lbl_placed', lang)}: {age_str}")
                    if lp.stop_loss:
                        lines.append(f"  {t('lbl_sl', lang)}: <code>${lp.stop_loss:,.6f}</code> | {t('lbl_tp', lang)}: <code>${lp.take_profit:,.6f}</code>"
                                     f"{html.escape(take_profit_note(lp))}")

            # Recent closed trades from LiveExecutor
            if live_closed:
                recent = live_closed[-5:]
                lines.extend(["", sep, "", f"<b>{t('hdr_recent_trades_net', lang)}</b>"])
                # `tr`, not `t`: `t` is the module-level i18n function, and a
                # statement-level `for t in ...` makes Python treat t as LOCAL
                # for the whole function — so every t('key', lang) call above
                # raises UnboundLocalError before this loop is ever reached.
                for tr in recent:
                    # Per-row, the same rule as the total. `tr.pnl_usd or 0`
                    # with `>= 0` rendered an unpriced close as
                    # "✅ BTCUSDT LONG → $+0.00" — a tick and a measured
                    # break-even for a trade nobody could price. ⚪ and an em
                    # dash say the one true thing instead.
                    _p = getattr(tr, "pnl_usd", None)
                    fee_val = tr.commission or 0
                    pair = tr.symbol.replace("/", "").replace(":USDT", "")
                    fee_note = f" (fee ${fee_val:.2f})" if fee_val > 0 else ""
                    if _p is None:
                        lines.append(f"  ⚪ {pair} {tr.direction} → <code>—</code>{fee_note}")
                    else:
                        pnl_val = float(_p)
                        pnl_icon = "✅" if pnl_val >= 0 else "❌"
                        lines.append(f"  {pnl_icon} {pair} {tr.direction} → "
                                     f"<code>{signed_usd(pnl_val)}</code>{fee_note}")

            # Session tally from LiveExecutor
            if live_closed:
                # `losses = len(...) - wins` is the same defect in its
                # second form: a close nobody could price was displayed as an
                # L. Losses are now the scored non-wins.
                _ws = _win_stats(live_closed)
                wins = _ws["wins"]
                # Read, not subtracted. `scored - wins` files every MEASURED
                # BREAK-EVEN as a loss -- the fix above reached the unpriced
                # close and stopped one outcome short of the flat one.
                losses = _ws["losses"]
                # `else 0` printed "0%" when NOTHING was scorable. A 0% win
                # rate is a claim that everything lost — the public daily post
                # says so in its own comment and renders 'n/a'; this line, on
                # the surface the operator actually reads, still printed the
                # confident negative.
                _rate = _ws["rate"]
                _wr_str = "n/a" if _rate is None else f"{_rate * 100:.0f}%"
                _net_str = (f"{signed_usd(live_total_pnl)}" if _pnl_known
                            else "unreadable")
                lines.extend([
                    "", sep, "",
                    f"<b>{t('lbl_session', lang)}</b> {wins}W/{losses}L"
                    + _unpriced_tag(_ws) + " | "
                    + f"{t('lbl_net', lang)}: <code>{_net_str}</code> | "
                    + f"{t('lbl_win_rate_lc', lang)}: <code>{_wr_str}</code>",
                ])
                if adopted_trades:
                    # THE ONE LINE ON THIS CARD THAT WAS NOT CONVERTED. 180
                    # lines above, the realized total, the fees, the per-row
                    # P&L, the W/L split and the win rate were all rewritten
                    # around realized_totals()/win_stats() with explicit
                    # unknown states. This parenthetical kept `or 0`, so
                    # "($+0.00)" read as "excluding them changed nothing" —
                    # which is exactly the reassuring reading, on the rows the
                    # bot did not open and knows least about.
                    _ad = realized_totals(adopted_trades)
                    _ad_str = ("P&L not recorded" if _ad["net"] is None
                               else f"{signed_usd(_ad['net'])}")
                    lines.append(
                        f"<i>⚠️ Excluded {len(adopted_trades)} adopted orphans ({_ad_str})</i>")
            else:
                lines.extend(["", f"<i>{t('portfolio_no_live_trades', lang)}</i>"])

            # Card values from the readers this branch already built. `_rt`
            # and `_lws` are the same objects the text lines print, so the
            # picture and the text cannot disagree about the same book.
            _lws = _win_stats(live_closed)
            _card_pnl = _rt["net"]
            _card_wr = _lws["rate"]
            _card_open = len(live_open)
            _card_trades = len(live_closed)
            _card_exposure = ((live_exposure / display_equity * 100.0)
                              if display_equity and live_exposure is not None
                              else None)
            from bot.formatters.drawdown_card import enforced_drawdown as _ed
            try:
                _card_dd, _card_dd_src, _ = _ed(_caller_dd_status(self.engine, user_id))
            except Exception:
                _card_dd, _card_dd_src = None, None

        else:
            # ── PAPER MODE: show paper portfolio data ──
            display_equity = state.equity_usd
            lines = [
                *([_practice_note, ""] if _practice_note else []),
                f"\U0001f4bc <b>{t('portfolio_title', lang)}</b> (PAPER)",
                sep,
                "",
                f"- {t('lbl_equity', lang)}: <code>${display_equity:,.2f}</code>",
                f"- {t('lbl_cash', lang)}: <code>${state.balance_usd:,.2f}</code>",
                f"- {t('lbl_open_positions', lang)}: <code>{state.open_positions}</code>",
                f"- {t('lbl_daily_pnl', lang)}: <code>{'+' if state.daily_pnl >= 0 else '-'}${abs(state.daily_pnl):.2f}</code> {'🟢' if state.daily_pnl >= 0 else '🔴'}",
                f"- {t('lbl_drawdown', lang)}: <code>{state.max_drawdown_pct:.2f}%</code>",
            ]

            if positions:
                lines.extend(["", sep, "", f"<b>{t('hdr_open_positions', lang)}</b>"])
                for pos in positions:
                    d_icon = "🟢" if pos.direction.value == "LONG" else "🔴"
                    # No entry-price fallback: an unpriced position rendered as
                    # exactly 0.00% beside a green circle and a "→ $entry"
                    # current price — three separate claims built from a mark we
                    # never read.
                    _mark = portfolio._last_prices.get(pos.asset)
                    _priced = _mark is not None and _mark > 0
                    last = _mark if _priced else pos.entry_price
                    size_usd = pos.quantity * pos.entry_price
                    if _priced:
                        if pos.direction.value == "LONG":
                            pnl_pct = ((last - pos.entry_price) / pos.entry_price) * 100
                        else:
                            pnl_pct = ((pos.entry_price - last) / pos.entry_price) * 100
                        pnl_usd = size_usd * pnl_pct / 100
                        pnl_icon = "🟢" if pnl_pct >= 0 else "🔴"
                        arrow = "▲" if pnl_pct > 0 else "▼" if pnl_pct < 0 else "◇"
                        _pnl_line = f"{pnl_icon} {'+' if pnl_pct >= 0 else ''}{pnl_pct:.2f}%"
                    else:
                        pnl_pct = None
                        pnl_usd = None
                        pnl_icon = "⚪"          # not green, not red — unknown
                        arrow = "◇"
                        _pnl_line = "price unavailable"
                    lines.append(
                        f"\n{pnl_icon}{arrow} <b>{pos.asset}</b> {pos.direction.value} | "
                        f"{_pnl_line}"
                    )
                    _cur_txt = (f"<code>${last:,.4f}</code>" if _priced else "—")
                    lines.append(f"  {t('entry', lang)}: <code>${pos.entry_price:,.4f}</code> → {t('lbl_current', lang)}: {_cur_txt}")
                    lines.append(f"  {t('lbl_sl', lang)}: <code>${pos.stop_loss:,.4f}</code> | {t('lbl_tp', lang)}: <code>${pos.take_profit:,.4f}</code>"
                                 f"{html.escape(take_profit_note(pos))}")
                    _pnl_usd_txt = ("—" if pnl_usd is None else f"<code>{signed_usd(pnl_usd)}</code>")
                    lines.append(f"  {t('lbl_size', lang)}: <code>${size_usd:,.2f}</code> | {t('lbl_pnl', lang)}: {_pnl_usd_txt}")

            if history:
                lines.extend(["", sep, "", f"<b>{t('hdr_recent_trades', lang)}</b>"])
                for tr in history[-5:]:
                    pnl_icon = "✅" if tr.pnl > 0 else "❌"
                    lines.append(f"  {pnl_icon} {tr.asset} {tr.direction.value} → "
                                 f"<code>{signed_usd(tr.pnl, grouped=False)}</code>")

            # Session tally
            if state.total_trades > 0:
                # `state.total_trades - wins` is the defect the LIVE branch of
                # this same card was cured of, left standing on the paper one:
                # the remainder after wins is losses PLUS every break-even and
                # every close nobody could price, all displayed as an L. Same
                # reader as the live branch (bot/utils/win_rate.py), so the two
                # halves of one card cannot disagree.
                _ws = _win_stats(history)
                wins = _ws["wins"]
                # Read, not subtracted. `scored - wins` files every MEASURED
                # BREAK-EVEN as a loss -- the fix above reached the unpriced
                # close and stopped one outcome short of the flat one.
                losses = _ws["losses"]
                lines.extend([
                    "", sep, "",
                    f"<b>{t('lbl_session', lang)}</b> {wins}W/{losses}L"
                    + _unpriced_tag(_ws) + " | "
                    f"{t('lbl_net', lang)}: <code>{signed_usd(state.total_pnl, grouped=False)}</code> | "
                    f"{t('lbl_win_rate_lc', lang)}: <code>{state.win_rate:.0%}</code>",
                ])
            else:
                lines.extend(["", f"<i>{t('portfolio_no_trades', lang)}</i>"])

            # On the paper book the snapshot IS the measurement, so these are
            # real — except the win rate, which PortfolioState computes as
            # `... if total > 0 else 0.0`. A fresh account has no rate, and
            # "0%" on a card reads as a measured record of total failure.
            _pws = _win_stats(history)
            _card_pnl = state.total_pnl
            _card_wr = _pws["rate"]
            _card_open = state.open_positions
            _card_trades = state.total_trades
            _card_exposure = paper_exposure_pct(portfolio, state)
            _card_dd = state.max_drawdown_pct
            _card_dd_src = "paper" if _card_dd is not None else None

        # Visual stats card (guarded — any error falls back to the text above).
        try:
            from bot.formatters.drawdown_card import drawdown_tile as _dd_tile
            from bot.formatters.signal_card import render_stats_card
            # Tri-state tiles. `drawdown_tile` is the seam the /risk PNG
            # already uses — an unread drawdown is "--" in gray, and a MEASURED
            # 0.0 keeps its green, because a flat book is a real reading and
            # the commonest state the bot is ever in.
            _dd_val, _dd_col = _dd_tile(_card_dd)
            _dd_lbl = t("lbl_max_drawdown", lang) + (
                f" ({_card_dd_src})" if _card_dd_src else "")
            _png = render_stats_card({
                "title": t("portfolio_card_title", lang),
                "subtitle": f"{mode_str} · {datetime.now(UTC).strftime('%H:%M')} UTC",
                "hero": {"label": t("lbl_equity", lang),
                         "value": (f"${display_equity:,.2f}" if display_equity is not None
                                   else "unavailable"),
                         "color": "white"},
                "tiles": [
                    {"label": t("lbl_realized_pnl", lang),
                     "value": ("--" if _card_pnl is None
                               else f"{signed_usd(_card_pnl)}"),
                     # Colour is a claim: green says "in profit". A book
                     # with nothing closed has a realized $0.00, which is
                     # not a profit, so zero takes the muted colour.
                     "color": ("gray" if _card_pnl is None or _card_pnl == 0
                               else "green" if _card_pnl > 0 else "red")},
                    {"label": t("lbl_win_rate", lang),
                     "value": "--" if _card_wr is None else f"{_card_wr:.0%}",
                     "color": "gray" if _card_wr is None else "cyan"},
                    {"label": t("lbl_open_positions", lang),
                     "value": str(_card_open), "color": "white"},
                    {"label": t("lbl_total_trades", lang),
                     "value": str(_card_trades), "color": "white"},
                    {"label": t("lbl_exposure", lang),
                     "value": ("--" if _card_exposure is None
                               else f"{_card_exposure:.0f}%"),
                     "color": "gray" if _card_exposure is None else "yellow"},
                    {"label": _dd_lbl, "value": _dd_val, "color": _dd_col},
                ],
            })
            _caption = f"\U0001f4ca <b>{t('portfolio_card_title', lang)}</b>" + (
                f"\n<i>{_record_note}</i>" if _record_note else "") + (
                f"\n{_practice_note}" if _practice_note else "")
            if _png and await self._send_photo(update, _png, _caption):
                return
        except Exception as exc:
            system_log.debug("portfolio card render failed: %s", exc)

        await self._send(update, "\n".join(lines))

    @guard("risk")
    async def _cmd_risk(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        user_id = self._get_tg_id(update)
        lang = self._lang(update)  # i18n: resolve once for this command
        portfolio = self.engine.user_portfolios.get(user_id)
        state = portfolio.snapshot()
        # LIVE FIX: use real open position count (per-user: the caller's own).
        #
        # A caller with no live account to view is shown their own PRACTICE
        # book's positions, with a line saying which live absence it is,
        # never the operator's. That caller used to get "book not read", and
        # before that 0 open positions, the reading of a flat account. The
        # renderer still takes None (`open_trades`) for a book nobody read.
        _open_rows: Optional[list]
        open_count: Optional[int]
        _risk_ex = (self._caller_executor(update)
                    if CONFIG.is_live() and hasattr(self.engine, 'live_executor')
                    else None)
        _practice_note = (practice_view_note(live_account_absence(user_id))
                          if CONFIG.is_live() and _risk_ex is None else "")
        if _risk_ex is not None:
            # An executor holding no book is a book nobody read, not a flat one
            # (the web positions panel's `book_read`).
            _book = getattr(_risk_ex, "open_positions", None)
            _open_rows = list(_book) if _book is not None else None
            open_count = len(_open_rows) if _open_rows is not None else None
        else:
            _open_rows = list(getattr(portfolio, "open_positions", None) or [])
            open_count = state.open_positions
        _lev_used, _lev_unread = leverage_in_use(_open_rows)
        # Source every number from the control that ENFORCES it. This card
        # previously reported `state.max_drawdown_pct` as "current drawdown" —
        # the PAPER portfolio's monotonic worst-EVER, which never recovers and
        # never moves in pure-live operation — and the renderer then measured
        # it against the DAILY-LOSS cap to produce the HEALTHY/WARNING verdict,
        # the health score and the drawdown gauge. Two different controls, so
        # /risk could read HEALTHY with the drawdown breaker about to trip.
        # NOT `state.max_drawdown_pct` as the fallback. That is the PAPER
        # snapshot, and substituting it when the enforced reading cannot be had
        # re-creates precisely what `drawdown_status()`'s own comment records:
        # "an operator could read ~0% from a gate that was refusing trades at
        # 9%". The seed is None, so a failed read stays a failed read and the
        # renderer says UNKNOWN instead of scoring the card from a number that
        # describes a different book.
        _dd_now = None
        _dd_limit = CONFIG.risk.max_drawdown_pct
        try:
            _st = _caller_dd_status(self.engine, user_id)
            if _st.get("drawdown_pct") is not None:
                _dd_now = round(float(_st["drawdown_pct"]), 2)
            if _st.get("effective_limit_pct"):
                _dd_limit = float(_st["effective_limit_pct"])
        except Exception:
            pass
        # In LIVE mode two independent caps bound the position count — the risk
        # engine's and the executor's — so the BINDING one is the lower. Showing
        # only the higher would promise room the other refuses. That min() has
        # ONE home now, `RiskEngine.slot_status`, which the website's backstop
        # panel reads too, so the two cards cannot disagree about the cap; the
        # configured risk cap stays the fallback when the reading fails.
        _max_trades = CONFIG.risk.max_open_positions
        try:
            _cap = (self.engine.risk.slot_status(open_count) or {}).get("cap")
            if isinstance(_cap, int) and not isinstance(_cap, bool):
                _max_trades = _cap
        except Exception:
            pass
        from bot.config import RUNTIME as _RT
        from bot.core.leverage import leverage_ceiling, operator_standard
        _lev_ceiling = leverage_ceiling(CONFIG.exchange)
        _lev_standard = operator_standard(CONFIG.exchange, _RT.leverage_override).leverage
        data = {
            "daily_loss_limit": CONFIG.risk.max_daily_loss_pct,
            "drawdown_limit": _dd_limit,
            "current_drawdown": _dd_now,
            "max_open_trades": _max_trades,
            "open_trades": open_count,
            # The CEILING (MAX_LEVERAGE), which is what a field named "cap" has
            # to carry: it used to hold the standard, back when the ceiling
            # bound nothing. The standard rides beside it under its own name.
            "leverage_cap": _lev_ceiling,
            "leverage_standard": _lev_standard,
            "leverage_in_use": _lev_used,
            "leverage_unread": _lev_unread,
            # WHY trades are being rejected, or "" — so this card cannot score
            # a halted engine as HEALTHY. Without it the text renderer knew
            # only the drawdown reading, and a restart-erased high-water mark
            # made that read 0.0% while the breaker was open.
            # WHY entries are being refused, or "" — from the full gate, not
            # the shared engine's breaker field alone. The text renderer scored
            # a HALTED engine as HEALTHY when the cause was the caller's own
            # breaker or the venue auth halt, neither of which appears in
            # self.engine.risk.trading_blocked_by.
            "trading_blocked_by": "; ".join(
                entry_gate(self.engine, str(user_id or ""))["reasons"]),
        }
        rendered = wr_risk(data)
        if _practice_note:
            await self._send(update, _practice_note)
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(t("btn_safe_mode", lang), callback_data="risk_safe_mode"),
             InlineKeyboardButton(t("btn_pause", lang), callback_data="risk_pause")],
            [InlineKeyboardButton(t("btn_stop_bot", lang), callback_data="risk_emergency_stop")],
        ])
        # Visual stats card (guarded — falls back to text + same keyboard).
        try:
            from bot.formatters.signal_card import render_stats_card
            # Same widening as /status, and now from the same helper: this
            # tile read OK while the warning-rate breaker was rejecting
            # trades, because that breaker is not part of
            # circuit_breaker_active — and it kept reading OK for the two
            # gates discovered after that fix.
            cb = bool(data["trading_blocked_by"])
            dd = data["current_drawdown"]
            from bot.formatters.drawdown_card import drawdown_tile
            _dd_txt, _dd_col = drawdown_tile(dd)
            _png = render_stats_card({
                "title": t("lbl_risk_title", lang),
                "subtitle": f"{datetime.now(UTC).strftime('%H:%M')} UTC",
                "tiles": [
                    {"label": t("lbl_daily_loss_limit", lang), "value": f"{data['daily_loss_limit']:.1f}%", "color": "yellow"},
                    {"label": t("lbl_current_drawdown", lang), "value": _dd_txt,
                     "color": _dd_col},
                    {"label": t("lbl_open_trades", lang),
                     "value": ("—" if data["open_trades"] is None else str(data["open_trades"]))
                     + f"/{data['max_open_trades']}",
                     "color": "gray" if data["open_trades"] is None else "white"},
                    {"label": t("lbl_leverage_cap", lang), "value": f"{data['leverage_cap']}x", "color": "cyan"},
                    {"label": t("lbl_circuit_breaker", lang), "value": t("val_tripped", lang) if cb else t("val_ok", lang),
                     "color": "red" if cb else "green"},
                ],
            })
            if _png and await self._send_photo(update, _png, f"\U0001f6e1️ <b>{t('lbl_risk_title', lang)}</b>", reply_markup=kb):
                return
        except Exception as exc:
            system_log.debug("risk card render failed: %s", exc)
        await self._send(update, rendered["text"], reply_markup=kb)

    @guard("enforcing")
    async def _cmd_enforcing(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Which controls would refuse a bad trade right now.

        `/risk` shows the drawdown backstop; `/guardian` shows the guardian
        suite. Neither shows the SET, and the set is the question worth asking
        before real money: 27 flags live in RiskLimits and no surface listed
        them together, so "what is enforcing?" was an investigation rather than
        a glance.

        Read fresh on every call, never cached. A cached enforcement posture is
        a claim about the past presented as the present, and the whole card is
        an answer to "right now".
        """
        from bot.formatters.gate_card import render_gate_card
        from bot.guardian.gate_inventory import inventory, refusal_summary
        try:
            rows = inventory(getattr(CONFIG, "risk", None))
            text = render_gate_card(rows, refusal_summary(rows))
        except Exception as exc:
            # Never swallow into an empty card. A heading with nothing under it
            # reads as "nothing to report", which on THIS screen means "nothing
            # is wrong" — the third thing the guard/omit table warns about.
            system_log.debug("gate card render failed: %s", exc)
            text = ("🛡 <b>Enforcement inventory</b>\n\n"
                    "⚪ Could not read the control configuration, so the "
                    "posture is unknown. This is NOT the same as 'no controls "
                    "are active' — it means nobody looked successfully.")
        await self._send(update, text)

    @guard("rejected")
    async def _cmd_rejected(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        result = await self.registry.dispatch("rejected_trades", self.engine, user_id=self._get_tg_id(update))
        await self._send(update, result)

    @guard("costs")
    async def _cmd_costs(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        result = await self.registry.dispatch("costs", self.engine, user_id=self._get_tg_id(update))
        await self._send(update, result)

    @guard("portfolio")
    async def _cmd_postmortem(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/postmortem [SYMBOL | TRADE_ID] — one closed trade of yours, read
        from the record; no argument means your most recent close.

        The `trade_postmortem` skill is DISPATCHED for its words rather than
        rendered here, so the web's permission for the skill is measured
        against this guard (test_web_and_scan_authorization). A trade id is
        recognised before a symbol is guessed from it: `t-eth-1` names a
        trade, and the symbol reader would happily find ETH in it.
        """
        from bot.core.trade_postmortem import valid_trade_id
        from bot.nlp.intent_router import symbol_from_token
        args = list(getattr(ctx, "args", None) or [])
        arg = str(args[0]).strip() if args else ""
        kwargs: dict = {}
        if arg:
            # A bare ticker is a ticker by this command's own grammar, on the
            # list or not: `/postmortem HYPE` used to fall through to the
            # trade-id branch because the free-text reader will not read an
            # unknown all-caps token without a command word beside it.
            sym = symbol_from_token(arg)
            if sym:
                kwargs["symbol"] = sym
            elif valid_trade_id(arg):
                kwargs["trade_id"] = valid_trade_id(arg)
            else:
                await self._send(update, "Usage: <code>/postmortem [SYMBOL or trade id]</code>")
                return
        result = await self.registry.dispatch("trade_postmortem", self.engine,
                                              user_id=self._get_tg_id(update), **kwargs)
        await self._send(update, result)

    @guard("portfolio")
    async def _cmd_performance(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Performance summary — per-user."""
        user_id = self._get_tg_id(update)

        # LIVE mode: use real trade data from executor + exchange fallback.
        # "Performance summary — per-user", and it read the operator's book for
        # every caller: win rate, all-time net, today and this week, in
        # dollars. `live_view` answers the book this caller may see; a caller
        # with none is shown their own PRACTICE book below, with a line saying
        # so.
        _perf_ex = (self.engine.live_view(user_id).get("executor")
                    if CONFIG.is_live() and hasattr(self.engine, 'live_executor')
                    else None)
        _practice_note = (practice_view_note(live_account_absence(user_id))
                          if CONFIG.is_live() and _perf_ex is None else "")
        if _perf_ex is not None:
            executor = _perf_ex
            live_closed = executor.closed_positions

            # An "exchange trade history fallback" stood here, for a record
            # that was empty: it asked `fetch_my_trades(symbol=None)`, which
            # Bitget's ccxt client refuses before sending anything
            # (ArgumentsRequired), and then built each row as
            # `LivePosition(side=..., qty=..., sl_price=...)`, none of which
            # are fields. It raised every time it ran and audited an ERROR on
            # every /performance of an empty record. It never loaded a trade,
            # so deleting it changes no card.
            record_partial = closed_record_partial(executor)

            # ── Separate adopted/injected vs user-initiated trades ──
            # Exclude: TI-adopted (orphan positions), TI-injected (diagnostic artifacts),
            # canceled/expired/price_drift (never-filled limit orders with $0 PnL)
            from bot.utils.trade_filter import NON_TRADE_CLOSE_REASONS as _NON_TRADE_REASONS_PERF
            user_trades = [t for t in live_closed
                           if not any(getattr(t, "trade_id", "").startswith(p) for p in _ORPHAN_PREFIXES)
                           and getattr(t, "close_reason", "") not in _NON_TRADE_REASONS_PERF]
            adopted_trades = [t for t in live_closed
                              if any(getattr(t, "trade_id", "").startswith(p) for p in _ORPHAN_PREFIXES)]
            # Third copy of the same parenthetical (see /balance and
            # /portfolio). The win rate six lines below was carefully made to
            # pass None through; this total beside it was not.
            from bot.formatters.realized_totals import realized_totals
            adopted_pnl = realized_totals(adopted_trades)["net"]

            total_trades = len(user_trades)
            _ws = _win_stats(user_trades)
            # None travels. `... if rate is not None else 0` converted "nothing
            # could be scored" into "everything lost" one layer ABOVE the
            # renderer, so no amount of care in render_performance could
            # recover it — the card was handed a measured-looking 0.0 and had
            # no way to know. win_stats returns None for a reason; pass it on.
            win_rate = (_ws["rate"] * 100) if _ws["rate"] is not None else None
            _tot = realized_totals(user_trades)
            # `if ... is not None else 0.0` and then a `_total_known` flag that
            # NOTHING READ — the one occurrence of that name in this file. The
            # fold happened first and the flag recorded it happening, so a book
            # where nothing could be priced published `All-time $+0.00` in
            # green. `realized_totals` returns None precisely so it cannot, and
            # `render_performance` already draws None as an em dash with a
            # neutral arrow: the renderer was waiting and the caller filled the
            # hole before it got there.
            total_pnl = _tot["net"]

            # ── Date-filtered PnL ──
            from datetime import datetime as _dt, timedelta as _td
            from bot.compat import UTC as _UTC
            _now = _dt.now(_UTC)
            _today_start = _now.replace(hour=0, minute=0, second=0, microsecond=0)
            _week_start = _today_start - _td(days=7)

            today_pnl = 0.0
            week_pnl = 0.0
            trades_today = 0
            _today_priced = _today_unpriced = 0
            _week_priced = _week_unpriced = 0
            for t in user_trades:
                closed_at = getattr(t, "closed_at", None)
                if closed_at:
                    if isinstance(closed_at, str):
                        try:
                            closed_at = _dt.fromisoformat(closed_at)
                        except (ValueError, TypeError):
                            closed_at = None
                    if closed_at is not None:
                        # Ensure timezone-aware
                        if closed_at.tzinfo is None:
                            closed_at = closed_at.replace(tzinfo=_UTC)
                        # An unpriced close contributes NOTHING and is
                        # counted as unpriced, rather than contributing 0 and
                        # being counted as a measurement. `or 0` made an
                        # all-unpriced day print "$+0.00" in green (>= 0 picks
                        # green for the manufactured zero) and, worse, fed the
                        # `today_pnl == 0 and week_pnl == 0` fallback below,
                        # which then silently re-labels the ALL-TIME total as
                        # this week's.
                        _p = getattr(t, "pnl_usd", None)
                        if closed_at >= _today_start:
                            trades_today += 1
                            if _p is None:
                                _today_unpriced += 1
                            else:
                                today_pnl += float(_p)
                                _today_priced += 1
                        if closed_at >= _week_start:
                            if _p is None:
                                _week_unpriced += 1
                            else:
                                week_pnl += float(_p)
                                _week_priced += 1
                        continue
                # Fallback: if no closed_at, count in total only
            # If no date info at all, fall back to total for both
            # Guard the fallback on "nothing was PRICED", not on the sum being
            # zero: a genuinely flat week and a week nobody could price both
            # gave 0.0, and only the second should borrow the all-time figure.
            if (_today_priced == 0 and _week_priced == 0
                    and _today_unpriced == 0 and _week_unpriced == 0
                    and total_pnl):
                week_pnl = total_pnl
                trades_today = total_trades
            # A window whose closes could not be priced is not a flat window.
            # These accumulate only PRICED closes, so 0.0 with nothing priced
            # is the sum of an empty set — `$+0.00 today` in green over a day
            # of unreadable closes.
            if _today_priced == 0 and _today_unpriced > 0:
                today_pnl = None
            if _week_priced == 0 and _week_unpriced > 0:
                week_pnl = None

            best_pair = "N/A"
            worst_pair = "N/A"
            # A SORT KEY IS USUALLY NOT A CLAIM — but here the ORDER ITSELF is
            # published, as "Best 🏆" and "Worst". `t.pnl_usd or 0` maps every
            # unpriced close to 0.0, so on a book of losses the row nobody
            # could price sorts HIGHEST and gets crowned best. Rank only what
            # was actually priced; if nothing was, the honest answer is the
            # "N/A" both already default to.
            from bot.formatters.realized_totals import best_and_worst
            _best_t, _worst_t = best_and_worst(user_trades)
            best_pnl = worst_pnl = None
            if _best_t is not None:
                worst_pair = _worst_t.symbol.replace("/USDT", "").replace(":USDT", "")
                best_pair = _best_t.symbol.replace("/USDT", "").replace(":USDT", "")
                best_pnl = getattr(_best_t, "pnl_usd", None)
                worst_pnl = getattr(_worst_t, "pnl_usd", None)
            data = {
                "today_pnl": None if today_pnl is None else round(today_pnl, 2),
                "week_pnl": None if week_pnl is None else round(week_pnl, 2),
                "total_pnl": None if total_pnl is None else round(total_pnl, 2),
                "today_unpriced": _today_unpriced,
                "week_unpriced": _week_unpriced,
                "win_rate": win_rate,
                # How many closes the rate actually covers. The card shows
                # "Win Rate" and "Trades" as neighbouring tiles, so without
                # this the two together imply a denominator the rate never
                # used.
                "win_rate_scored": _ws["scored"],
                "win_rate_unscored": _ws["unscored"],
                "trades_today": trades_today,
                "total_trades": total_trades,
                "best_pair": best_pair,
                "worst_pair": worst_pair,
                "best_pnl": best_pnl,
                "worst_pnl": worst_pnl,
                "adopted_count": len(adopted_trades),
                # None when adopted closes exist and none could be priced, the
                # ordinary case for an orphan whose entry the venue never
                # stated. `round(None, 2)` raised and the caller got no card.
                "adopted_pnl": None if adopted_pnl is None else round(adopted_pnl, 2),
                "record_note": CLOSED_RECORD_UNREAD if record_partial else "",
            }
        else:
            portfolio = self.engine.user_portfolios.get(user_id)
            trades = portfolio.trade_history
            # RC-2026-010. `sum(1 for t in trades if t.pnl > 0)` raises on a
            # close carrying no recorded P&L, and `... else 0` mapped "no
            # trades" onto a MEASURED 0% win rate -- a claim that everything
            # lost. `_win_stats` (module-level, line 684) is the helper the
            # live branch already uses and answers None when nothing could be
            # scored. NOT re-imported here: a function-local import binds the
            # name for the WHOLE function, which made the live branch's call
            # above an unbound local.
            _ws = _win_stats(trades)
            win_rate = (_ws["rate"] * 100) if _ws["rate"] is not None else None
            best_pair = None
            worst_pair = None
            best_pnl = worst_pnl = None
            _scored = [t for t in trades if getattr(t, "pnl", None) is not None]
            if _scored:
                sorted_t = sorted(_scored, key=lambda t: t.pnl)
                worst_pair = sorted_t[0].asset.replace("/USDT", "")
                best_pair = sorted_t[-1].asset.replace("/USDT", "")
                worst_pnl, best_pnl = sorted_t[0].pnl, sorted_t[-1].pnl
            # THE PAPER BOOK'S WINDOWS, from its own closes. RC-2026-009 made
            # the week an honest dash because nothing computed one; and
            # "Trades" was `len(trade_history)`, the all-time count, sent as
            # `trades_today` beside a Today PnL of $0.00 (2026-10-19: five
            # closes this week read "Week —, Trades 5, Today $+0.00"). Read
            # off `closed_at` the way the live branch reads its closes.
            _win = paper_windows(trades)
            data = {
                "today_pnl": _win["today_pnl"],
                "week_pnl": _win["week_pnl"],
                "total_pnl": _win["total_pnl"],
                "win_rate": win_rate,
                "win_rate_scored": _ws["scored"],
                "win_rate_unscored": _ws["unscored"],
                "trades_today": _win["trades_today"],
                "total_trades": len(trades),
                "best_pair": best_pair,
                "worst_pair": worst_pair,
                "best_pnl": best_pnl,
                "worst_pnl": worst_pnl,
            }

        rendered = wr_performance(data)
        if _practice_note:
            await self._send(update, _practice_note)
        # Visual stats card (guarded — falls back to the text readout).
        try:
            from bot.formatters.performance_card import performance_card_payload
            from bot.formatters.signal_card import render_stats_card
            # The tiles were built inline here, which is why three defects sat
            # in them that no test could reach: a hardcoded week in green, the
            # hero publishing TODAY'S figure under a "Total PnL" label whenever
            # total_pnl was absent, and `f"{None:.0f}%"` raising on the honest
            # unscored rate so the `except` below deleted the entire card.
            # bot/formatters/performance_card.py is the seam.
            _png = render_stats_card(performance_card_payload(
                data, subtitle=f"{datetime.now(UTC).strftime('%H:%M')} UTC"))
            if _png and await self._send_photo(update, _png, "\U0001f4c8 <b>PERFORMANCE</b>"):
                return
        except Exception as exc:
            system_log.debug("performance card render failed: %s", exc)
        await self._send(update, rendered["text"])

    @guard("journal")
    async def _cmd_daily_report(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Daily trading report."""
        user_id = self._get_tg_id(update)

        # WHOSE DAY THIS IS decides whether it may be published as the
        # agent's (the forward block below). Only the operator's own live
        # book is RUNECLAW's record; a linked trader's own account and every
        # practice book are a person's, and never a public post.
        agent_book = False
        # LIVE mode: use real trade data from executor. The day's closes, wins
        # and losses — this caller's, not the operator's; a caller with no live
        # account to view gets their own PRACTICE day below, with a line
        # saying so.
        _view = (self.engine.live_view(user_id)
                 if CONFIG.is_live() and hasattr(self.engine, 'live_executor')
                 else {})
        _daily_ex = _view.get("executor")
        _practice_note = (practice_view_note(live_account_absence(user_id))
                          if CONFIG.is_live() and _daily_ex is None else "")
        if _daily_ex is not None:
            executor = _daily_ex
            agent_book = _view.get("scope") == "operator"
            from datetime import datetime as _dt_daily

            from bot.compat import UTC as _UTC_daily
            from bot.utils.trade_filter import NON_TRADE_CLOSE_REASONS as _non_trade_reasons_daily
            record_partial = closed_record_partial(executor)
            closed, untimed = closes_on_utc_day(
                [t for t in executor.closed_positions
                 if not any(getattr(t, "trade_id", "").startswith(p)
                            for p in _ORPHAN_PREFIXES)
                 and getattr(t, "close_reason", "") not in _non_trade_reasons_daily],
                _dt_daily.now(_UTC_daily))
            today_trades = len(closed)
            _ws = _win_stats(closed)
            wins = _ws["wins"]
            # Read, not subtracted: `scored - wins` counts a measured
            # break-even as a loss.
            losses = _ws["losses"]
            # `sum((t.pnl_usd or 0) for t in closed)` was a PARTIAL TOTAL
            # PRINTED AS WHOLE: every close the record could not price added
            # 0.00 and the result went out as the day's net. Reachable in
            # production now that an unpriced close persists a null rather
            # than a fabricated break-even. `pnl_stats` sums only what it
            # could read and says how much of the set that was.
            _ps = _pnl_stats(closed)
            net_pnl = _ps["total"]                       # None when unpriceable
            unscored = _ps["unscored"]
            best_trade = "N/A"
            best_pnl = None
            worst_trade = "N/A"
            worst_pnl = None
            # Rank over the SCORABLE closes only. The old sort key resolved an
            # unreadable P&L to 0, so an unpriced close could be named the
            # day's best or worst trade — at $0.00, which is also the value
            # that would make it neither.
            # Carry the figure ALONGSIDE the row rather than re-reading it in
            # the sort key: the filter guarantees it is a float, and pairing
            # is what lets the reader (and the type checker) see that.
            _scored = [(p, t) for t in closed
                       if (p := _trade_pnl(t)) is not None]
            if _scored:
                _scored.sort(key=lambda pt: pt[0])
                worst_pnl = round(_scored[0][0], 2)
                worst_trade = _scored[0][1].symbol.replace("/USDT", "").replace(":USDT", "")
                best_pnl = round(_scored[-1][0], 2)
                best_trade = _scored[-1][1].symbol.replace("/USDT", "").replace(":USDT", "")

            # `dd = 0.0` and `risk_status = "Healthy"` were HARDCODED here —
            # not a reading that failed, a verdict with no reading behind it,
            # on the LIVE branch, printed under a shield icon. The paper
            # branch below actually computes both.
            #
            # `drawdown_status()` is documented "best-effort; returns empty on
            # any error", so {} is the unreadable case and must not collapse
            # into the calmest verdict. It reports the drawdown the breaker
            # ACTUALLY gates on (live high-water mark in live mode) plus the
            # limit in force, so the bands come off the real gate instead of
            # the two constants the paper branch carries.
            from bot.formatters.drawdown_card import live_risk_status
            try:
                _dd_st = _caller_dd_status(self.engine, user_id)
            except Exception:
                _dd_st = {}
            dd, risk_status = live_risk_status(_dd_st)
        else:
            portfolio = self.engine.user_portfolios.get(user_id)
            from datetime import datetime as _dt_daily

            from bot.compat import UTC as _UTC_daily
            trades, untimed = closes_on_utc_day(portfolio.trade_history,
                                                _dt_daily.now(_UTC_daily))
            record_partial = False
            today_trades = len(trades)
            # The PAPER twin of the live branch above, and it carried the same
            # two defects in a different shape: `t.pnl > 0` raises rather than
            # mis-scores when pnl is None, and `today_trades - wins` shows an
            # unpriced close as an L. Found by the source test written for the
            # live sites -- a grep for `pnl_usd` never reached this one.
            _ws = _win_stats(trades)
            wins = _ws["wins"]
            # Read, not subtracted: `scored - wins` counts a measured
            # break-even as a loss.
            losses = _ws["losses"]
            net_pnl = sum(t.pnl for t in trades)
            best_trade = "N/A"
            best_pnl = 0.0
            worst_trade = "N/A"
            worst_pnl = 0.0
            if trades:
                sorted_t = sorted(trades, key=lambda t: t.pnl)
                worst_trade = sorted_t[0].asset.replace("/USDT", "").replace(":USDT", "")
                worst_pnl = round(sorted_t[0].pnl, 2)
                best_trade = sorted_t[-1].asset.replace("/USDT", "").replace(":USDT", "")
                best_pnl = round(sorted_t[-1].pnl, 2)

            state = portfolio.snapshot()
            dd = state.max_drawdown_pct if state.max_drawdown_pct else 0
            risk_status = "Healthy" if dd < 2.0 else "Warning" if dd < 3.0 else "Critical"
            # Paper trades are priced atomically on close (see the note in
            # CLAUDE.md on `Trade.model_copy`), so there is no unscorable row
            # to disclose here. Set explicitly so the renderer never has to
            # infer which branch built the dict.
            unscored = 0

        data = {
            "trades": today_trades, "wins": wins, "losses": losses,
            "net_pnl": None if net_pnl is None else round(net_pnl, 2),
            "best_trade": best_trade, "best_pnl": best_pnl,
            "worst_trade": worst_trade, "worst_pnl": worst_pnl,
            "risk_status": risk_status, "drawdown_pct": dd,
            "unscored": unscored,
            "untimed": untimed,
            "flat": _ws["flat"],
            "record_note": CLOSED_RECORD_UNREAD if record_partial else "",
        }
        rendered = wr_daily_report(data)
        if _practice_note:
            await self._send(update, _practice_note)
        await self._send(update, rendered["text"])

        # Forward daily report to marketing channels. §4: those groups are
        # PUBLIC, so percent / ratio / count only — Net PnL, Best and Worst
        # were all dollar amounts. The private reply above (rendered["text"])
        # keeps them; this copy names the symbols and drops the figures.
        #
        # Two other things were wrong in the same six lines:
        #
        #   * `wins / today_trades` counted every close in the denominator,
        #     while `losses` came from `_ws["scored"]`. An unpriced close was
        #     therefore excluded from the W/L pair but included in the rate —
        #     the two numbers on one line disagreed about the same day.
        #     win_rate.py exists to settle that; use its rate.
        #   * a day with zero closes posted "W/L: 0/0 | Win Rate: 0%". A 0%
        #     win rate is a claim that everything lost. Nothing traded is a
        #     different statement, and it does not need a post at all.
        #
        # And a record that did not read in full is not posted. The day's count
        # would be the closes that read, published as the day's; the website
        # sync withholds a partial record for the same reason, and the private
        # card above says so.
        #
        # And it is the AGENT's report, so it is posted when the book read is
        # the agent's and at most once per UTC day. It used to go out on
        # every call, from whoever called: `journal` is held by viewer, paper
        # and trader, so a linked trader's own day was published as
        # RUNECLAW's, once per /daily_report. The claim is on disk before the
        # post (`claim_period`), so a restart does not post the day again,
        # and a stamp file that will not read is not "not yet posted".
        try:
            if today_trades > 0 and not record_partial and agent_book \
                    and _claim_public_daily_post():
                _rate = _ws.get("rate")
                _lines = [
                    f"Trades: <code>{today_trades}</code> | "
                    f"W/L: <code>{wins}/{losses}</code> | "
                    f"Win Rate: <code>"
                    f"{'n/a' if _rate is None else format(_rate * 100, '.0f') + '%'}"
                    f"</code>"
                ]
                if _ws.get("unscored"):
                    _lines.append(
                        f"<i>Rate covers {_ws.get('scored', 0)} of "
                        f"{today_trades} closes — {_ws['unscored']} carry no "
                        f"recorded P&amp;L and are scored neither way.</i>")
                if best_trade != "N/A":
                    _lines.append(f"Best: <code>{html.escape(best_trade)}</code> | "
                                  f"Worst: <code>{html.escape(worst_trade)}</code>")
                _lines.append(f"Risk: {html.escape(str(risk_status))}")
                await self.forwarder.post_daily_report("\n".join(_lines))
        except Exception:
            pass

        # After the public post, so a slow model delays nothing.
        await _send_journal_debrief(
            self, update, user_id,
            own_account=_daily_ex is not None and not agent_book)

    @guard("scan")
    async def _cmd_signals(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """What the published calls did, per pair, from the outcome ledger.

        It read ``SignalTracker``, which nothing recorded into, so it answered
        "No signals recorded yet" whatever had been published. The ledger the
        engine resolves on hourly candles is the record, and an unreadable one
        is said, never shown as an empty history.

        The per-pair table is the ``full_scorecard`` feature (Pro, while the
        ladder is enforced). Below it, the card keeps the totals, their basis
        and the span, and ends with the refusal sentence: the command answers
        every member. Fail-open on a gate fault, as ``_token_gate_blocks``.
        """
        import asyncio

        from bot.core.signal_outcomes import ledger_summary
        from bot.formatters.signal_history_card import render

        per_pair, note = True, ""
        try:
            from bot.token import tier_gate
            allowed, reason = tier_gate.check_user(
                self.users, self._get_tg_id(update), "full_scorecard")
            if not allowed:
                per_pair = False
                note = tier_gate.refusal_message(reason, "the per-pair breakdown",
                                                 "full_scorecard")
        except Exception as exc:  # noqa: BLE001
            system_log.debug("scorecard tier check skipped: %s", type(exc).__name__)
        args = list(getattr(ctx, "args", None) or [])
        if args and str(args[0]).lower() == "settings":
            await self._signal_settings(update)
            return
        from bot.skills.signal_settings import FOOTER

        summary = await asyncio.to_thread(ledger_summary)
        # The card as it was, and one line naming the settings: the only
        # change a bare `/signals` shows.
        await self._send(update, f"{render(summary, per_pair=per_pair, note=note)}\n\n{FOOTER}")

    async def _signal_settings(self, update: Update, edit: bool = False) -> None:
        """`/signals settings`: this chat's linked account's per-source
        switches, read from the website. Unlinked and unreadable are said, and
        neither offers a switch: an unreadable read is not the defaults."""
        import asyncio

        from bot.skills import signal_settings as ss
        from bot.utils import website_sync

        try:
            answer = await asyncio.to_thread(website_sync.fetch_member_signal_prefs,
                                             self._get_tg_id(update))
        except website_sync.SignalPrefsUnreadable as exc:
            system_log.warning("signal settings unreadable: %s", exc.reading)
            await self._send(update, ss.UNREADABLE, edit=edit)
            return
        if answer.get("linked") is not True:
            await self._send(update, ss.UNLINKED, edit=edit)
            return
        try:
            text, markup = ss.card(answer), ss.keyboard(answer)
        except (KeyError, TypeError) as exc:
            system_log.warning("signal settings answer unreadable: %s", type(exc).__name__)
            await self._send(update, ss.UNREADABLE, edit=edit)
            return
        await self._send(update, text, reply_markup=markup, edit=edit)

    async def _signal_settings_tap(self, update: Update, data: str) -> None:
        """A ``sigp:<source>:<0|1>`` tap: the TAPPER's own Telegram switch for
        that source, on the website. Gated on ``scan`` before the dispatcher
        branches, as ``/signals`` is. Email is never switched here."""
        import asyncio

        from bot.skills import signal_settings as ss
        from bot.utils import website_sync

        tap = ss.parse_tap(data)
        if tap is None:
            await self._send(update, ss.NOT_A_SWITCH)
            return
        source, on = tap
        tg = self._get_tg_id(update)
        answer = await asyncio.to_thread(website_sync.set_member_signal_pref, tg, source, on)
        if answer.status == 404:
            await self._send(update, ss.UNLINKED, edit=True)
            return
        if not answer.ok:
            await self._send(update, ss.NOT_SAVED, edit=True)
            return
        prefs = getattr(self, "signal_prefs", None)
        if prefs is not None:
            prefs.note(tg, source, on)
        await self._signal_settings(update, edit=True)
