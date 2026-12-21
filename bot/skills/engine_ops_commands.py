"""The engine-ops command group — a slice out of the handler.

The operator's controls over the running engine: `/accounts`, `/venue`,
`/leverage`, `/drawdownlimit`, `/autoconfirm`, `/forcescan`, `/golive`,
`/liveclose`, `/closeall`, `/audit`, `/shadow`, `/parity`, `/gates`,
`/flags`, `/strategy`, `/journal`, and the read-only attribution, equity
curve, cross-asset and slippage reports. Every one of these either changes
what the engine will do next or reports on what it did, which is why the
mutating ones sit behind `guard('admin')` and an audit line. Their behaviour
is covered where it always was (`test_venue_switch`, `test_telegram_commands`,
`test_closeall_confirm_tg2b`, `test_class_evidence_tuning`,
`test_strategy_cmd_regime`, `test_journal_gap_honesty`,
`test_balance_fields_beyond_free_are_three_valued`);
`tests/test_handler_mixins.py` holds this class to the split's rules.

Three module-level helpers moved with the group because the group is their
only caller. `venue_balance_line` is the three-valued balance line under a
"venue switched" banner (RC-2026-017); `_journal_gap_closes` counts the
closes the executor recorded in a window the journal shows as empty, so
`/journal` can tell a recording gap from a quiet week; `_each_executor`
walks the operator executor and every per-user one once each.

A mixin, not a leaf: every method reads `self.engine` and answers through
`self._send` (or `_reply`, its alias, and `_send_error`, the friendly-reply
chokepoint for a failed operator call).
"""
from __future__ import annotations

import html as _html
from typing import TYPE_CHECKING, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from bot.config import CONFIG
from bot.core.live_book import live_book_open
from bot.core.margin_clamp import read_money_field
from bot.formatters.drift_offer import flatten_venue_note
from bot.formatters.money import signed_usd
from bot.skills.command_guard import guard
from bot.utils.exc_text import _safe_exc_text
from bot.utils.i18n import t
from bot.utils.logger import audit, system_log


def _leverage_words() -> str:
    """The venue and sizing standards in one phrase, as /leverage reads them:
    "10x venue leverage, sized at 5x"; one figure where they are one."""
    from bot.config import RUNTIME as _RT
    from bot.core.leverage import order_standards
    pair = order_standards(CONFIG.exchange, _RT.leverage_override)
    if pair.sized == pair.venue:
        return f"{pair.venue}x leverage"
    return f"{pair.venue}x venue leverage, sized at {pair.sized}x"

# The scoreboard's last line. A card that names a command claims the command
# does something, so `/shadow ladder` is driven by the guard that reads this.
LADDER_POINTER = ("<i>/shadow ladder — what the quality ladder would have done to "
                  "size and leverage, and did where a half is on. /shadow bounds — "
                  "what the balance-relative bounds would have done to every live "
                  "order, and did where the flag is on.</i>")

if TYPE_CHECKING:
    from bot.core.engine import RuneClawEngine
    from bot.marketing.channel_forwarder import ChannelForwarder


def venue_balance_line(acct: object, coin: str) -> str:
    """The balance line under a "venue switched" banner, three-valued.

    RC-2026-017, extracted so it can be exercised. Inline in the handler,
    nothing could plant a venue that answered without a balance-coin entry and
    read what the operator would see -- and what they would have seen was

        • Balance: 0.00 USDC (free 0.00)

    directly beneath a green "Venue switched" heading, because the reads were
    `float(acct.get("free") or 0)`. A confident zero, assembled from an absent
    entry, shown at the moment somebody is deciding whether the switch worked.

    Each half is stated only when it was read; a venue that reports a total but
    no free margin says so rather than printing a zero for the half nobody
    measured.
    """
    total = read_money_field(acct, "total")
    free = read_money_field(acct, "free")
    if total is None and free is None:
        return (f"\n• Balance: <i>could not be read</i> — the venue answered "
                f"without a {coin} entry")
    _t = f"{total:,.2f} {coin}" if total is not None else f"unknown {coin}"
    _f = f"{free:,.2f}" if free is not None else "unknown"
    return f"\n• Balance: <b>{_t}</b> (free {_f})"


def _each_executor(engine):
    """The operator executor plus any per-user ones, de-duplicated by id."""
    seen: set = set()
    for ex in (getattr(engine, "live_executor", None),
               *(getattr(engine, "_user_executors", None) or {}).values()):
        if ex is not None and id(ex) not in seen:
            seen.add(id(ex))
            yield ex


def _r_tag(r, reason: Optional[str] = None) -> str:
    """One trade's R, or a mark that it has none. Never a formatted `None`.

    A journal entry carries `r_multiple = None` when the close had no stop on
    record, because R is a ratio AGAINST the stop (`trade_journal
    .r_multiple_for` has the full argument). The card printed `{r:.1f}R`,
    which is a TypeError on None — and before that, on an R the arithmetic had
    invented from `pnl / entry_price`.
    """
    if r is None:
        if reason == "no_quantity":
            return "R unknown — size not on record (journaled before sizes were)"
        return "R unknown — no stop on record"
    try:
        return f"{float(r):.1f}R"
    except (TypeError, ValueError):
        return "R unknown"


def _avg_r_line(review: dict) -> str:
    """The weekly average R with its coverage, or a statement that there is none.

    `scored`/`unscored` travel with the mean for the reason `win_stats` carries
    them: an average over the subset that could be measured is a different
    claim from an average over the window, and only the counts distinguish
    them. Reads the keys with `.get` so an older cached review — one recorded
    before the split — degrades to the bare figure rather than raising.
    """
    avg = review.get("avg_r_multiple")
    scored = review.get("r_scored")
    unscored = review.get("r_unscored")
    if avg is None:
        n = review.get("trades")
        over = f" of {n}" if n else ""
        return ("<b>—</b> <i>no close in the window had a stop on record"
                f"{(' (0' + over + ' scoreable)') if n else ''}</i>")
    line = f"<code>{float(avg):+.2f}R</code>"
    if scored is not None and unscored:
        line += f" <i>over {scored} of {scored + unscored} closes</i>"
    return line


def _outcome_line(review: dict) -> str:
    """The window's closes, broken into buckets that ADD UP to the total.

    It read `Trades: 5 (2W / 1L)`, and 2 + 1 is not 5. `wins` was
    `pnl > 0` and `losses` was `pnl < 0`, so every close the record priced at
    exactly 0.00 was in the total and in neither bucket — and the repair a
    reader makes from two numbers and a total is `5 - 2 = 3 losses`, which
    files those closes as defeats. A measured break-even is a real outcome
    and it is not a loss, so it is named.

    A bucket at zero is OMITTED rather than printed: a permanent `0 flat` on
    every healthy week is the row that trains a reader to stop reading the
    line. A review recorded before the split carries no `flat` key at all and
    gets the bare `W / L` it always had — an older record must say LESS, never
    something false.
    """
    # `wins` and `losses` are on every non-empty review this journal has ever
    # produced, so `.get(k, 0)` would be a default nothing can reach dressed
    # as a measurement -- and an absent count is not a count of zero. The
    # optional keys below are read with `.get` and NO default, because those
    # really can be missing from an older record and absence is the state.
    n = review["trades"]
    parts = [f"{review['wins']}W", f"{review['losses']}L"]
    flat = review.get("flat")
    if flat:
        parts.append(f"{flat} flat")
    unscored = review.get("unscored")
    if unscored:
        parts.append(f"{unscored} unpriced")
    return f"<b>{n}</b> ({' / '.join(parts)})"


def _win_rate_line(review: dict) -> str:
    """The rate over what could be SCORED, or a statement that nothing could.

    `None` is not 0%. "Every scorable close in this window lost" and "nothing
    in this window could be priced" are different readings and a bare `0%`
    tells them apart for nobody — the argument `win_stats` makes about its own
    return value, arriving on the surface that prints it.
    """
    rate = review.get("win_rate")
    if rate is None:
        return "<b>—</b> <i>no close in the window could be priced</i>"
    line = f"<b>{float(rate):.0f}%</b>"
    scored, unscored = review.get("scored"), review.get("unscored")
    if scored is not None and unscored:
        line += f" <i>of the {scored} of {scored + unscored} we could price</i>"
    return line


def _total_pnl_line(review: dict) -> str:
    """The realized total with its coverage, or a statement that there is none.

    A sum over the rows that could be read is a real quantity; printed with no
    coverage beside it, it is a partial total rendered as a whole. And a total
    over zero measurements is not a measurement, which is why `pnl_stats`
    answers None rather than `0.0` there.
    """
    total = review.get("total_pnl")
    if total is None:
        return "<b>—</b> <i>nothing in the window could be priced</i>"
    line = f"<b>{signed_usd(float(total), grouped=False)}</b>"
    scored, unscored = review.get("pnl_scored"), review.get("pnl_unscored")
    if scored is not None and unscored:
        line += f" <i>over the {scored} of {scored + unscored} we could price</i>"
    return line


def _window_coverage_line(executor_closes: int, journal_trades: int) -> str:
    """Says so when the EXECUTOR recorded more closes than the journal holds.

    `/journal`'s empty branch has always checked this — `_journal_gap_closes`
    exists precisely because "the journal has no entries" is a claim about the
    JOURNAL and was being read as a claim about TRADING. The non-empty branch
    made the same claim, `Trades: N` over a window, and checked nothing: a
    close the venue could not price is never journaled at all (the write is
    gated on a P&L that is not None), so the count silently excluded it. Same
    command, same two stores, one of the two branches guarded.

    ONE-DIRECTIONAL on purpose. The journal is fed by paper closes too, so on
    a paper deployment it legitimately holds more than any executor recorded,
    and the reverse difference is not a gap. It says nothing unless the
    executor recorded MORE.

    Returns "" for no gap — including when the executor could not be read at
    all, which `_journal_gap_closes` reports as 0. That is the OMIT strategy
    on a composite card: one dead source must not blank the rest, and the
    alternative here would be a line asserting a gap nobody measured.
    """
    try:
        missing = int(executor_closes) - int(journal_trades)
    except (TypeError, ValueError):
        return ""
    if missing <= 0:
        return ""
    return (f"\n\u26a0\ufe0f <i>{missing} more position(s) closed in this "
            f"window than the journal holds — a recording gap, not a quiet "
            f"stretch. Closes the venue could not price are not journaled, "
            f"and neither are closes from while the bot was down. "
            f"<code>/portfolio</code> reads the executor directly.</i>")


def _journal_gap_closes(engine, *, days: int = 7) -> int:
    """Closes the EXECUTOR recorded in the window, for a journal that has none.

    The two stores answer different questions, and the journal's emptiness has
    never been evidence about the other one. Returns 0 on any error: this
    exists to make a message more honest and must never be why /journal fails.
    """
    try:
        from datetime import datetime, timedelta
        from bot.compat import UTC
        cutoff = datetime.now(UTC) - timedelta(days=max(1, int(days)))
        n = 0
        for ex in _each_executor(engine):
            for pos in (getattr(ex, "closed_positions", None) or []):
                closed = getattr(pos, "closed_at", None)
                if closed is None:
                    continue
                if getattr(closed, "tzinfo", None) is None:
                    closed = closed.replace(tzinfo=UTC)
                if closed >= cutoff:
                    n += 1
        return n
    except Exception:
        return 0


def autoconfirm_placement_line(engine, *, is_live: bool) -> str:
    """What happens to an idea that clears the auto-confirm bar.

    The card used to say such ideas "auto-execute". In live mode an order with
    no human tap is placed only when the flag is on AND an eligibility record
    exists for the running strategy (`engine._autonomous_live_refusal`, the
    reading the Lock-5 mint takes), and no record ships. In paper mode the
    confirm places nothing at all: this bot places no paper trades of its own.
    A reading that raises is said as one, never read as "placed".
    """
    if not is_live:
        return ("Paper mode: this bot places no paper trades of its own, so an "
                "auto-confirm places nothing.")
    try:
        why = engine._autonomous_live_refusal()
    except Exception as exc:  # noqa: BLE001 -- a failed read is said, not passed
        why = f"the live gate could not be read ({type(exc).__name__})"
    if why is None:
        line = "Live: an idea that clears the bar is placed with no tap."
        from bot.core.stock_trading import EQUITY_PERP_CLASSES
        if not CONFIG.stocks.enabled:
            names = (", ".join(EQUITY_PERP_CLASSES[:-1])
                     + " or " + EQUITY_PERP_CLASSES[-1])
            line += (f" Not a {names} perp: STOCK_TRADING_ENABLED is off, so "
                     f"its card waits for a tap.")
        return line
    return (f"\u26d4 Live: no order is placed without a tap, because "
            f"{_html.escape(str(why))}. The Confirm button on each card is "
            f"the door.")


def autoconfirm_status_line(engine, threshold: float, *, is_live: bool) -> str:
    """The /autoconfirm card's headline, then what an idea that clears the bar
    does (`autoconfirm_placement_line`).

    GREEN SAID IT PLACED ORDERS. A live bot with no eligibility record read a
    green "ON -- ideas with confidence >= 90% are confirmed with no tap" over
    the line saying no order is placed without a tap. The colour is a claim,
    and it was the false one. Green is said only when an order is placed with
    no tap: live, with the live gate open. A threshold that is set and held
    (by the gate, or in paper mode, which places nothing) is yellow, and so
    is a gate that could not be read.
    """
    if threshold >= 1.0:
        return "\U0001f534 <b>OFF</b> — all trades require manual confirmation"
    places = False
    if is_live:
        try:
            places = engine._autonomous_live_refusal() is None
        except Exception:  # noqa: BLE001 -- unread is not "placing"
            places = False
    pct = f"<b>{threshold*100:.0f}%</b>"
    head = (f"\U0001f7e2 <b>ON</b> — ideas with confidence \u2265 {pct}"
            if places else
            f"\U0001f7e1 <b>SET</b> at {pct}, placing nothing on its own")
    return head + "\n" + autoconfirm_placement_line(engine, is_live=is_live)


def signal_path_error_lines() -> list[str]:
    """The /gates section for errors the signal path swallowed this session.

    Each enrichment on the analysis path is fail-open on purpose; these are the
    sites where one failed, with how often and the last exception's class
    (`bot/core/signal_path_errors.py`). "None" is a reading of the counter, and
    says so: it is not a claim that every enrichment ran.
    """
    from bot.core.signal_path_errors import signal_path_error_counts
    counts = signal_path_error_counts()
    head = "\U0001f9ef <b>Signal-path errors swallowed</b> (fail-open enrichments)"
    if not counts:
        return [head, "None recorded this session."]
    rows = sorted(counts.items(), key=lambda kv: (-kv[1][0], kv[0]))
    return [head] + [f"<code>{_html.escape(site)}</code>: {n}× "
                     f"({_html.escape(cls)})" for site, (n, cls) in rows]


def forcescan_outcome_lines(result: dict) -> list[str]:
    """What became of the confirms a force scan ran, beyond the ones it placed.

    "Auto-confirmed" counts orders PLACED. A confirm the risk gate refused,
    one whose outcome the venue left unverified, one that raised, and a scan
    whose auto-confirm did not run at all are different facts, each said when
    it happened and left out when it did not.
    """
    def _n(key: str) -> int:
        v = result.get(key)
        return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else 0

    out: list[str] = []
    if result.get("auto_confirm_skipped") == "lightweight":
        out.append("\U0001f6ab Auto-confirm not run: a lightweight scan (technicals "
                   "only). Each setup is pending; its Confirm button is the door.")
    if _n("auto_refused"):
        out.append(f"⛔ Auto-confirm refused: <b>{_n('auto_refused')}</b> (nothing placed)")
    if _n("auto_unverified"):
        out.append(f"❓ Auto-confirm outcome unverified: <b>{_n('auto_unverified')}</b> "
                   "— check /positions")
    if _n("auto_errored"):
        out.append(f"⚠️ Auto-confirm errored: <b>{_n('auto_errored')}</b> "
                   "(nothing counted; see the trade log)")
    return out


def forcescan_withheld_line(result: dict) -> Optional[str]:
    """The ideas a /forcescan held back from auto-confirm, and why.

    None when none were: a permanent "withheld: 0" row is the one that trains
    a reader to skip the line.
    """
    n = result.get("auto_withheld")
    if not isinstance(n, int) or isinstance(n, bool) or n <= 0:
        return None
    why = result.get("auto_withheld_why")
    reason = (f": {_html.escape(str(why))}" if isinstance(why, str) and why
              else "")
    return (f"\u26d4 Held back from auto-confirm: <b>{n}</b>{reason}. "
            f"Each is still pending; its Confirm button is the door.")


class EngineOpsCommands:
    """Operator controls over the running engine. Host contract below; methods after."""

    if TYPE_CHECKING:
        # Provided by TelegramHandler, and ONLY declared here — declarations,
        # never bodies; tests/test_handler_mixins.py checks every name against
        # what the handler really defines.
        engine: RuneClawEngine
        forwarder: ChannelForwarder

        async def _send(self, update: Update, text: str,
                        reply_markup=None, edit: bool = False) -> None: ...

        async def _reply(self, update: Update, text: str, reply_markup=None) -> None: ...

        async def _send_error(self, update: Update, command_name: str, exc: Exception) -> None: ...

        def _get_tg_id(self, update: Update) -> str: ...

        def _lang(self, update: Update) -> str: ...

        def _is_admin(self, update: Update) -> bool: ...

        def _caller_executor(self, update: Update): ...

    async def _cmd_accounts(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Admin only: /accounts — live risk snapshot per trading account.

        One row per active account (operator + every per-user account): live
        equity, open positions, margin exposure, and circuit-breaker state. This
        is the per-user live observability view — what /users (a registration
        roster) does not show.
        """
        if not self._is_admin(update):
            await self._send(update, f"\U0001f512 {t('admin_only', self._lang(update))}")
            return
        try:
            rows = await self.engine.account_risk_overview()
        except Exception as exc:
            await self._send(update,
                             f"❌ Account overview failed: {_safe_exc_text(exc)}")
            return
        if not rows:
            await self._send(update, "📋 No active trading accounts.")
            return

        _dash = "─"
        lines = ["🛡 <b>ACCOUNT RISK</b>", "<pre>"]
        lines.append(f" {'ACCT':<10}{'EQUITY':>9}{'POS':>4}{'EXPOSURE':>10}{'CB':>4}{'STRK':>5}")
        lines.append(f" {_dash*10}{_dash*9}{_dash*4}{_dash*10}{_dash*4}{_dash*5}")
        n_live = n_halted = n_unread = n_partial = n_faulted = n_error = 0
        for r in rows:
            acct = r["account"][:10]
            if r.get("error"):
                # This row is in `len(rows)` and in none of the counters below,
                # because it `continue`s before all of them. That was invisible
                # while the footer said three things; with the clauses added
                # here it reads as exhaustive, and a reader counting glyphs
                # against the account total finds one missing — the subtraction
                # a partial taxonomy invites. Counted, and the clause says
                # exactly which figures it is absent from.
                n_error += 1
                lines.append(f" {acct:<10}  ERROR: {str(r['error'])[:24]}")
                continue
            eq = r["equity_usd"]
            eq_s = f"${eq:,.0f}" if eq is not None else "—"
            pos = r["open_positions"]
            # The margin total is the sum over the positions whose margin the
            # venue STATED. A row where none was readable prints a dash rather
            # than $0, and a partial one is marked, because "$120 committed"
            # over two positions and over the one of two that could be priced
            # are different claims that used to render identically.
            exp_v = r.get("exposure_usd")
            # `or 0` here would mark EVERY row of an older payload partial,
            # because an absent count is not a count of zero — the honesty
            # gate said so on the line added to fix that very shape one column
            # over. Absent means the producer did not state it, and a total
            # nobody qualified is printed as it stands.
            scored = r.get("exposure_scored")
            if exp_v is None:
                exp = "—"
            elif isinstance(scored, int) and scored < pos:
                exp = f"${exp_v:,.0f}*"
                n_partial += 1
            else:
                exp = f"${exp_v:,.0f}"
            # `·` is a CLAIM that this account is not halted. It is printed only
            # for a breaker somebody read; `?` is the account whose safety state
            # this process has never opened, which after a restart is every
            # per-user account until it next trades.
            read = r.get("breaker_read")
            if read == "read":
                cb = "⛔" if r["circuit_open"] else "·"
                strk = str(r["consecutive_losses"])
                if r["circuit_open"]:
                    n_halted += 1
            elif read == "not_resident":
                # Nobody has opened this account's safety state in this
                # process. It resolves itself the next time the account trades.
                cb, strk = "?", "—"
                n_unread += 1
            else:
                # The engine was there and would not answer — a fault, with a
                # different remedy, so it keeps a glyph of its own rather than
                # being folded in with the accounts nobody asked about.
                cb, strk = "!", "—"
                n_faulted += 1
            if eq is not None:
                n_live += 1
            lines.append(f" {acct:<10}{eq_s:>9}{pos:>4}{exp:>10}{cb:>4}{strk:>5}")
        lines.append("</pre>")
        # `N halted` is a count over the rows whose breaker was READ, so the
        # unread count travels with it or the footer reads as an all-clear over
        # accounts nobody opened. Both extra clauses print only when they bite:
        # a permanent "0 unread" is the row that trains a reader to skip the
        # line.
        foot = (f"{len(rows)} account(s) · {n_live} with live equity · "
                f"{n_halted} halted (⛔)")
        if n_unread:
            foot += (f" · {n_unread} breaker not read (?) — no risk engine is "
                     f"bound for these in this process")
        if n_faulted:
            foot += (f" · {n_faulted} breaker read FAILED (!) — the engine is "
                     f"bound and would not answer")
        if n_partial:
            foot += (f" · {n_partial} exposure partial (*) — some positions' "
                     f"margin was never stated by the venue")
        if n_error:
            foot += (f" · {n_error} not read at all (ERROR) — counted in the "
                     f"total above and in none of the figures beside it")
        lines.append(f"\n<i>{foot}</i>")
        # 🏦 The venue router's read of each account's VENUE (VENUE_ROUTER_ENABLED),
        # beside the executor's own record above. Absent keys mean the router
        # did not run, and then nothing is printed. A venue that did not answer
        # says so; it is never drawn as an empty book.
        venue_rows = [r for r in rows if r.get("venue_note")]
        if venue_rows:
            lines.append("\n🏦 <b>Venue read:</b>")
            for r in venue_rows:
                lat = r.get("venue_latency_ms")
                lat_s = (f" · {lat:.0f} ms"
                         if isinstance(lat, (int, float)) and not isinstance(lat, bool)
                         else "")
                held = r.get("venue_open")
                rec = ""
                if isinstance(held, int) and held != r.get("open_positions"):
                    rec = f" · bot record {r.get('open_positions')}"
                lines.append(f"<code>{r['account'][:10]}</code> "
                             f"{_html.escape(str(r['venue_note']))}{lat_s}{rec}")
        # ⚙ Live-performance governor — surface only accounts it is actively
        # throttling (REDUCE/PAUSE) so the size changes aren't invisible. Quiet
        # when nothing is throttled or the governor is off.
        throttled = []
        for r in rows:
            g = r.get("governor")
            if g and g.get("status") in ("REDUCE", "PAUSE"):
                throttled.append((r["account"], g))
        if throttled:
            lines.append("\n⚙ <b>Governor throttling:</b>")
            for acct, g in throttled:
                icon = "⏸" if g["status"] == "PAUSE" else "🔻"
                lines.append(
                    f"{icon} <code>{acct[:10]}</code> {g['status']} "
                    f"(×{g['multiplier']:.2f} · win {g['win_rate']*100:.0f}% · "
                    f"net ${g['net_pnl']:,.0f} · n={g['samples']}"
                    + (" since cleared" if g.get("cleared_at") is not None else "")
                    + ")")
        # 🎛 Continuous equity throttle — same quiet-unless-acting rule.
        pf_throttled = []
        for r in rows:
            th = r.get("throttle")
            if th and th.get("status") == "THROTTLED":
                pf_throttled.append((r["account"], th))
        if pf_throttled:
            lines.append("\n🎛 <b>Equity throttle:</b>")
            for acct, th in pf_throttled:
                pf_s = f"{th['pf']:.2f}" if th.get("pf") is not None else "—"
                lines.append(
                    f"🔻 <code>{acct[:10]}</code> ×{th['multiplier']:.2f} "
                    f"(rolling PF {pf_s} · n={th['samples']})")
        # 🎚 Per-user margin caps (/setcap) — show only accounts that have one set.
        capped = [(r["account"], r["cap_usd"]) for r in rows
                  if r.get("cap_usd") and r["cap_usd"] > 0]
        if capped:
            lines.append("\n🎚 <b>Per-trade caps:</b> " + " · ".join(
                f"<code>{a[:10]}</code> ${c:,.0f}" for a, c in capped))
        await self._send(update, "\n".join(lines))

    async def _cmd_drawdownlimit(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Admin only: /drawdownlimit <pct | off | status> — temporarily override
        the LIVE max-drawdown breaker limit at runtime, without a redeploy.

        Purpose: after the account has drawn down past the default live cap the
        drawdown breaker keeps re-tripping (correctly). To keep testing live with
        tiny size, an admin can loosen the cap here. Bounded hard in config
        (never disables the breaker); 'off' reverts to the configured default.
        This does NOT itself resume — run /resume after loosening.
        """
        if not self._is_admin(update):
            await self._send(update, f"\U0001f512 {t('admin_only', self._lang(update))}")
            return
        from bot.config import RUNTIME, CONFIG as _CFG

        def _status_lines() -> list:
            # Two layers used to swallow this — `drawdown_status()` is itself
            # "best-effort; returns empty on any error", and this wrapped it in
            # another try/except — with one outcome: a heading and nothing
            # under it, on the control that decides how much real money is lost
            # before the bot halts. The renderer refuses to produce that.
            from bot.formatters.drawdown_card import render_drawdown_status
            try:
                st = self.engine.risk.drawdown_status()
            except Exception:
                st = {}
            return render_drawdown_status(st)

        args = ctx.args or []
        if not args or args[0].strip().lower() in ("status", "show"):
            lines = _status_lines()
            lines.append("")
            lines.append("Usage: <code>/drawdownlimit 15</code> · "
                         "<code>/drawdownlimit off</code>")
            lines.append(f"Bounded {RUNTIME.LIVE_DRAWDOWN_OVERRIDE_MIN:.0f}–"
                         f"{RUNTIME.LIVE_DRAWDOWN_OVERRIDE_MAX:.0f}%. "
                         "Loosening accepts larger real losses before the bot halts.")
            await self._send(update, "\n".join(lines))
            return

        raw = args[0].strip().lower()
        # Through the settings registry: one write path for Telegram and the
        # admin page, which saves the override with the risk state (where it
        # always lived) and writes the audit line. The answer says whether
        # the save landed, which this door used to log at debug and not say.
        from bot.core import settings_registry as _settings
        if raw in ("off", "none", "clear", "default", "reset"):
            res = _settings.reset("live_drawdown_override_pct",
                                  actor=f"telegram:{self._get_tg_id(update)}",
                                  via="telegram", engine=self.engine)
            audit(system_log, "Live drawdown override cleared via /drawdownlimit",
                  action="drawdown_override", result="CLEARED")
            lines = ["🟢 Live drawdown override <b>cleared</b> — back to the "
                     f"configured {_CFG.risk.live_max_drawdown_pct:.1f}% cap.",
                     _settings.saved_sentence(res), ""]
            lines += _status_lines()
            await self._send(update, "\n".join(lines))
            return

        try:
            pct = float(raw)
        except ValueError:
            await self._send(update,
                "🔴 Value must be a number (percent), <code>off</code>, or "
                "<code>status</code>.")
            return

        lo, hi = RUNTIME.LIVE_DRAWDOWN_OVERRIDE_MIN, RUNTIME.LIVE_DRAWDOWN_OVERRIDE_MAX
        res = _settings.apply("live_drawdown_override_pct", pct,
                              actor=f"telegram:{self._get_tg_id(update)}",
                              via="telegram", engine=self.engine)
        if not res.get("ok"):
            await self._send(update, f"🔴 {_html.escape(str(res.get('detail')))}")
            return
        applied = RUNTIME.live_drawdown_override_pct
        clamped = bool(res.get("clamped"))
        audit(system_log, "Live drawdown override set via /drawdownlimit",
              action="drawdown_override", result="SET",
              data={"requested_pct": pct, "applied_pct": applied})
        lines = [f"🟠 Live drawdown limit override set to <b>{applied:.1f}%</b>."]
        if clamped:
            lines.append(f"   (clamped into the {lo:.0f}–{hi:.0f}% safe band)")
        lines.append(_settings.saved_sentence(res))
        lines += ["", *_status_lines(), "",
                  "⚠️ Real money is down — a looser cap means the bot tolerates "
                  "<b>more loss</b> before halting. Pair with tiny per-trade margin. "
                  "Run <code>/resume</code> to lift the current halt."]
        await self._send(update, "\n".join(lines))

    def _venue_status_lines(self) -> list:
        """Status block for /venue: active venue, source, per-venue
        credential readiness, and the open-position switch blocker."""
        from bot.core.venues import get_venue, get_venue_override, valid_venue_ids
        try:
            active = self.engine.live_executor._venue
        except Exception:
            active = get_venue()
        override = get_venue_override()
        lines = ["🏦 <b>Trading venue</b>",
                 f"• Active: <b>{active.display_name}</b> "
                 f"({active.quote}-margined perps)",
                 "• Source: " + ("runtime override (set via /venue)"
                                 if override else ".env VENUE setting")]
        for vid in valid_venue_ids():
            v = get_venue(vid)
            ready = v.has_operator_credentials(CONFIG.exchange)
            mark = "🟢 credentials ready" if ready else "⚪ no credentials"
            cur = " ← active" if v.id == active.id else ""
            lines.append(f"• {v.display_name}: {mark} · "
                         f"min order ${v.min_notional_usd:.0f}{cur}")
        try:
            open_count = len(self.engine.live_executor.open_positions)
            if open_count:
                # The COUNT is right — an unfilled limit order blocks a venue
                # switch just as a held position does, so it belongs in this
                # total. Only the wording was wrong: `open_positions` includes
                # pending_fill records, and calling them all "open position(s)"
                # tells the operator they hold something they may not.
                lines.append(f"• ⚠️ {open_count} open position(s) or unfilled "
                             "order(s) — switching is blocked until they are "
                             "closed or cancelled.")
        except Exception:
            pass
        return lines

    async def _cmd_venue(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Admin only: /venue [bitget | hyperliquid | status] — show or switch
        the live trading venue at runtime. No .env edit, no restart: the
        switch preflights the target venue with a read-only balance call,
        hot-swaps the operator executor, and persists the choice across
        restarts. Blocked while positions are open. It moves the OPERATOR's
        executor only: a per-user (/connect) executor trades the venue its
        user linked, where an executor is built for that venue at all
        (`PER_USER_EXECUTION_VENUES`).
        """
        if not self._is_admin(update):
            await self._send(update, f"\U0001f512 {t('admin_only', self._lang(update))}")
            return
        from bot.core.venues import (get_venue, set_venue_override,
                                     valid_venue_ids)

        args = ctx.args or []
        raw = (args[0].strip().lower() if args else "")
        if not raw or raw in ("status", "show"):
            lines = self._venue_status_lines()
            lines += ["", "Usage: <code>/venue hyperliquid</code> · "
                          "<code>/venue bitget</code>",
                      "Switching preflights the target venue and refuses "
                      "while positions are open."]
            await self._send(update, "\n".join(lines))
            return

        if raw in ("clear", "env", "default", "reset"):
            raw = getattr(CONFIG.exchange, "venue", "bitget").strip().lower()

        if raw not in valid_venue_ids():
            await self._send(update,
                             "🔴 Unknown venue <code>" + raw + "</code>. "
                             "Valid: " + ", ".join(
                                 f"<code>{v}</code>" for v in valid_venue_ids()))
            return

        target = get_venue(raw)
        active = self.engine.live_executor._venue
        if target.id == active.id:
            await self._send(update,
                             f"✅ Already trading on <b>{target.display_name}</b>.")
            return

        if not target.has_operator_credentials(CONFIG.exchange):
            await self._send(update,
                             f"🔴 <b>{target.display_name}</b> has no credentials "
                             f"configured.\n{target.missing_credentials_error(False)}")
            return

        # ── Preflight: read-only balance call against the TARGET venue ──
        acct: object = {}
        coin = target.balance_coin
        probe = None
        try:
            probe = target.create_exchange(CONFIG.exchange)
            try:
                bal = await probe.fetch_balance(target.balance_fetch_params())
            except Exception:
                bal = await probe.fetch_balance()
            # RC-2026-017, same shape as `fetch_balance`'s `free`/`used`:
            # `or 0` cannot tell an absent balance-coin entry from an empty
            # account, and the answer is printed under a GREEN "venue
            # switched" banner. The raw entry goes to the renderer, which does
            # the reading -- there is nowhere left here to mint a zero.
            acct = bal.get(coin, {}) if isinstance(bal, dict) else {}
        except Exception as exc:
            await self._send(update,
                             f"🔴 <b>Preflight failed</b> — {target.display_name} "
                             f"did not accept the credentials:\n<code>"
                             f"{_safe_exc_text(exc)}</code>\nVenue NOT switched — "
                             f"still on {active.display_name}.")
            return
        finally:
            if probe is not None:
                try:
                    await probe.close()
                except Exception:
                    pass

        result = await self.engine.switch_venue(target.id)
        if not result.startswith("switched"):
            await self._send(update, f"🔴 {result}")
            return
        # Switching back to the .env-configured venue clears the override so
        # .env stays the single source of truth when they agree.
        if target.id == getattr(CONFIG.exchange, "venue", "bitget").strip().lower():
            try:
                set_venue_override(None)
            except Exception:
                pass
        bal_line = venue_balance_line(acct, coin)
        await self._send(update,
                         f"🟢 <b>Venue switched: {active.display_name} → "
                         f"{target.display_name}</b>{bal_line}\n"
                         f"• Min order notional: ${target.min_notional_usd:.0f}\n"
                         f"• Persisted — survives restarts. "
                         f"<code>/venue {active.id}</code> switches back.\n"
                         f"• This moves the operator's account only. Per-user "
                         f"/connect accounts trade the venue each user linked.")

    async def _cmd_audit(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Admin only: /audit — show the last nightly self-audit report;
        /audit run — trigger an audit now (background; the report arrives
        via the proactive monitor when the benchmark runs finish)."""
        if not self._is_admin(update):
            await self._send(update, f"\U0001f512 {t('admin_only', self._lang(update))}")
            return
        try:
            from bot.core.self_audit import SELF_AUDIT
            args = [a.lower() for a in (ctx.args or [])]
            if args and args[0] == "run":
                if SELF_AUDIT._running:
                    await self._send(update, "\U0001f9fe Self-audit already running.")
                    return
                import asyncio as _aio
                _aio.get_running_loop().create_task(SELF_AUDIT.run(self.engine))
                await self._send(
                    update,
                    "\U0001f9fe Self-audit started — evidence → LLM proposals "
                    "→ benchmark measurement. Report arrives here when the "
                    "runs finish (a few minutes). Nothing is auto-applied.")
                return
            report = SELF_AUDIT.last_report()
            if report:
                await self._send(update, report)
            else:
                await self._send(
                    update,
                    "\U0001f9fe No self-audit report yet. It runs nightly at "
                    f"{CONFIG.self_audit_hour_utc:02d}:00 UTC, or start one "
                    "now with /audit run.")
        except Exception as exc:
            await self._send(update,
                             f"Self-audit unavailable: {_safe_exc_text(exc)}")

    async def _cmd_shadow(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Admin only: /shadow — the counterfactual shadow book scoreboard.
        Every gate-rejected idea trades on paper; a gate whose blocked
        trades net POSITIVE R is eating edge, negative is saving money.

        ``/shadow ladder`` — the quality ladder's record: what the rungs would
        have done to size and leverage on every sized evaluation, and what they
        did where a half is on (bot/risk/ladder_shadow.py). The two flags
        default OFF and "shadow when off", and the shadow used to reach an
        audit line nobody read back; this is the reader.

        ``/shadow bounds`` — the balance-relative bounds' record: what they
        would have done to every live order the preflight saw, and did where
        the flag is on (bot/core/bounds_shadow.py).
        """
        if not self._is_admin(update):
            await self._send(update, f"\U0001f512 {t('admin_only', self._lang(update))}")
            return
        args = [str(a).lower() for a in (getattr(ctx, "args", None) or [])]
        if args[:1] == ["ladder"]:
            try:
                from bot.risk import ladder_shadow
                await self._send(update, ladder_shadow.render_ladder_report(
                    ladder_shadow.LADDER_LEDGER, CONFIG.risk))
            except Exception as exc:
                await self._send(update,
                                 f"Ladder record unavailable: {_safe_exc_text(exc)}")
            return
        if args[:1] == ["bounds"]:
            try:
                from bot.core import bounds_shadow
                from bot.core import live_executor as _lx
                await self._send(update, bounds_shadow.render_bounds_report(
                    bounds_shadow.BOUNDS_LEDGER, CONFIG.execution,
                    flat_per_trade=_lx.MICRO_MAX_POSITION_USD,
                    flat_total=_lx.MICRO_MAX_TOTAL_EXPOSURE))
            except Exception as exc:
                await self._send(update,
                                 f"Bounds record unavailable: {_safe_exc_text(exc)}")
            return
        try:
            from bot.core.deepscan_shadow import tag_line
            from bot.core.shadow_book import SHADOW_BOOK
            _ds = tag_line()
            await self._send(update, SHADOW_BOOK.render_report()
                             + (f"\n\n{_ds}" if _ds else "") + "\n\n" + LADDER_POINTER)
        except Exception as exc:
            await self._send(update,
                             f"Shadow book unavailable: {_safe_exc_text(exc)}")

    @guard("leverage")
    async def _cmd_leverage(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/leverage — the standard leverage, runtime-adjustable (admin).

        ``/leverage`` shows the standard, where it comes from and the
        MAX_LEVERAGE ceiling; ``/leverage set <n>`` overrides it at runtime
        (clamped 1-20x, and never above the ceiling; applies to every NEW
        position on every venue); ``/leverage reset`` returns to the
        configured default. Open positions keep the leverage they were
        opened with — the exchange cannot change it under an open position.

        Every figure here is `operator_standard`, the reading the executor
        places at: the card used to print the override as the standard while
        `MAX_LEVERAGE` sat in the config unread, so `/leverage set 20` under a
        ceiling of 10 was shown as 20x and set on the venue as 20x.
        """
        from bot.config import CONFIG as _CFG, RUNTIME as _RT
        from bot.core.leverage import (leverage_ceiling, margin_risk_cap_pct,
                                       operator_standard, order_standards)
        args = [a.lower() for a in (ctx.args or [])]
        _top = min(_RT.LEVERAGE_OVERRIDE_MAX, leverage_ceiling(_CFG.exchange))
        # NB3: a non-admin BYOK user manages their OWN standard leverage
        # (reduce-only vs the operator default); the GLOBAL standard stays
        # admin-only. A user setting/resetting only touches their per-user pref.
        if args and not self._is_admin(update):
            from bot.core import user_leverage_store as _lev_store
            from bot.core.leverage import resolve_user_leverage
            _tg_id = self._get_tg_id(update)
            if args[:1] == ["reset"]:
                # A clear that could not read the file, or whose write did not
                # land, left the preference where it was. "Cleared" over that is
                # the one false answer, so each gets its own sentence.
                try:
                    _lev_store.clear(_tg_id)
                except _lev_store.StoreUnreadable:
                    await self._reply(update, _lev_store.UNREAD_SENTENCE)
                    return
                except OSError:
                    await self._reply(update,
                        "⚠️ Your leverage preference could not be cleared — the "
                        "write did not land. Nothing was changed; try again.")
                    return
                try:
                    _ex = self.engine._user_executors.get(str(_tg_id))
                    if _ex is not None:
                        _ex._user_leverage_pref = None
                except Exception:
                    pass
                _std = operator_standard(_CFG.exchange, _RT.leverage_override)
                await self._reply(update,
                    "⚙️ Your leverage preference is cleared — back to the "
                    f"operator standard (<b>{_std.leverage}x</b>).")
                return
            if args[:1] == ["set"] and len(args) >= 2:
                try:
                    _val = int(float(args[1].rstrip("x")))
                except ValueError:
                    await self._reply(update, "Usage: /leverage set <n>")
                    return
                if _val < _lev_store.TIGHTEST_PREF:
                    await self._reply(update,
                        "Couldn't save that — use a whole number ≥ 1, "
                        "e.g. <code>/leverage set 3</code>.")
                    return
                try:
                    _stored = _lev_store.set_pref(_tg_id, _val)
                except _lev_store.StoreUnreadable:
                    await self._reply(update, _lev_store.UNREAD_SENTENCE)
                    return
                if _stored is None:
                    await self._reply(update,
                        "⚠️ Your leverage preference could not be saved — the "
                        "write did not land. Nothing was changed; try again.")
                    return
                try:
                    _ex = self.engine._user_executors.get(str(_tg_id))
                    if _ex is not None:
                        _ex._user_leverage_pref = _stored
                except Exception:
                    pass
                # The cap a preference is measured against is the standard the
                # executor places at -- override or default, under the ceiling
                # -- which is what `_standard_leverage` hands
                # `resolve_user_leverage` on every order.
                _std = operator_standard(_CFG.exchange, _RT.leverage_override)
                _eff = resolve_user_leverage(_stored, _std.leverage)
                _sized = resolve_user_leverage(
                    _stored, order_standards(_CFG.exchange, _RT.leverage_override).sized)
                _note = "" if _eff == _stored else \
                    f" (capped at the operator {_std.leverage}x)"
                await self._reply(update,
                    f"⚙️ Your standard leverage is now <b>{_eff}x</b>{_note}.\n"
                    f"Each trade is sized at {_sized}x: its notional is the "
                    f"sized margin × {_sized}, and the venue locks that notional "
                    f"÷ {_eff}.\n"
                    "Applies to your NEW live positions; open positions keep "
                    "theirs. Reset with <code>/leverage reset</code>.")
                return
            await self._reply(update, "Usage: /leverage set <n> · /leverage reset")
            return
        if args[:1] == ["set"] and len(args) >= 2:
            try:
                val = int(float(args[1].rstrip("x")))
            except ValueError:
                await self._reply(update, f"Usage: /leverage set <1-{_top}>")
                return
            from bot.core import settings_registry as _settings
            _res = _settings.apply("leverage_override", val,
                                   actor=f"telegram:{self._get_tg_id(update)}",
                                   via="telegram", engine=self.engine)
            if not _res.get("ok"):
                await self._reply(update, f"Usage: /leverage set <1-{_top}>")
                return
            applied = _RT.leverage_override
            _std = operator_standard(_CFG.exchange, applied)
            notes = []
            if applied != val:
                notes.append(f"clamped from {val}x to the {_RT.LEVERAGE_OVERRIDE_MAX}x "
                             "override backstop")
            if _std.capped:
                # The figure the operator typed is NOT the figure the venue is
                # set to, and the card says both -- "set to 20x" over a venue
                # at 10x is the one false answer.
                notes.append(f"{_std.requested}x asked; MAX_LEVERAGE caps every new "
                             f"position at {_std.ceiling}x")
            note = f" ({'; '.join(notes)})" if notes else ""
            _sz = order_standards(_CFG.exchange, applied).sized
            await self._reply(
                update,
                f"⚙️ Venue leverage set to <b>{_std.leverage}x</b>{note}.\n"
                f"Trades stay sized at {_sz}x (SIZING_LEVERAGE): the same "
                "notional and loss at the stop, with the margin the venue "
                "locks moving with the leverage.\n"
                "Applies to every NEW position on every venue. Open positions "
                "keep the leverage they were opened with.\n"
                + _settings.saved_sentence(_res))
            return
        if args[:1] == ["reset"]:
            from bot.core import settings_registry as _settings
            _res = _settings.reset("leverage_override",
                                   actor=f"telegram:{self._get_tg_id(update)}",
                                   via="telegram", engine=self.engine)
            _std = operator_standard(_CFG.exchange, None)
            await self._reply(
                update,
                f"⚙️ Standard leverage reset to the configured default "
                f"(<b>{_std.leverage}x</b>"
                + (f", {_std.source_note()}" if _std.capped else "") + ").\n"
                + _settings.saved_sentence(_res))
            return
        _std = operator_standard(_CFG.exchange, _RT.leverage_override)
        _pair = order_standards(_CFG.exchange, _RT.leverage_override)
        _cap = margin_risk_cap_pct(_CFG.risk.max_margin_risk_pct, _pair)
        dyn = getattr(_CFG.exchange, "dynamic_leverage_enabled", False)
        lines = [
            "⚙️ <b>Leverage standard</b>",
            f"• Venue: <b>{_std.leverage}x</b> ({_std.source_note()}) — what new "
            "positions are set to",
            f"• Sized at: <b>{_pair.sized}x</b> (SIZING_LEVERAGE) — a trade's "
            f"notional is its margin × {_pair.sized}, so the notional and the "
            f"loss at the stop are the {_pair.sized}x figures; the venue locks "
            f"notional ÷ {_std.leverage}",
            f"• Stop cap: the loss at a stop is at most {_cap:g}% of the venue's "
            f"margin (MAX_MARGIN_RISK_PCT), a {_cap / max(_std.leverage, 1):g}% stop",
            f"• Ceiling: <b>{_std.ceiling}x</b> (MAX_LEVERAGE) — no new position is set "
            f"above it; <code>/leverage set</code> takes 1-{_top}",
            f"• Dynamic vol scaling: {'ON — can only REDUCE below the standard' if dyn else 'OFF — uniform everywhere'}",
            "• Unconfirmed leverage: orders PROCEED with a warning (the stop is "
            "the backstop); a venue confirmed above the overshoot limit aborts. "
            "LEVERAGE_FAIL_CLOSED=1 aborts on any unconfirmed read",
            "",
            f"Change: <code>/leverage set {_std.leverage}</code> · reset: "
            "<code>/leverage reset</code>",
        ]
        await self._reply(update, "\n".join(lines))

    @guard("admin")
    async def _cmd_sleeve(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Admin only: /sleeve — the paper sleeve's record, and its call queue.

        With no arguments, the record card: it reads the record
        `bot/sleeve/paper.py` writes and runs nothing. A record that does not
        read is said to, never shown as an empty book. ``/sleeve calls`` lists
        the channel-call queue, ``/sleeve approve ID`` posts that one call,
        and ``/sleeve reject ID`` drops it. Nothing is posted that was not
        approved.
        """
        import asyncio as _aio

        from bot.sleeve.channel_queue import handle_admin
        from bot.sleeve.paper import card_text, load_record, sleeve_paper_enabled

        args = list(ctx.args or [])
        if args:
            await self._send(update, await handle_admin(self.forwarder, args))
            return
        record = await _aio.to_thread(load_record)
        await self._send(update, card_text(record, flag_on=sleeve_paper_enabled()))

    async def _cmd_parity(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Admin only: /parity — the live↔backtest parity report, on demand
        from Telegram (previously shell-only: bot/backtest/parity.py). Live
        realized PF/fees vs the modeled benchmark, bucketed by signal type,
        setup, exit reason, AND asset class — the tool for dissecting the
        crypto bleed the /classpf card surfaced."""
        if not self._is_admin(update):
            await self._send(update, f"\U0001f512 {t('admin_only', self._lang(update))}")
            return
        import asyncio as _aio
        import html as _html
        from bot.backtest.parity import (_bucket_lines, class_rows,
                                         format_report, load_closed_trades,
                                         parity_summary)

        path = self.engine.live_executor._closed_trades_file
        try:
            trades = await _aio.to_thread(load_closed_trades, path)
        except Exception as exc:
            await self._send(update,
                             f"🔴 Could not read closed trades "
                             f"({_safe_exc_text(exc, limit=120)})")
            return
        if not trades:
            await self._send(update, "📏 No closed live trades yet — the parity "
                                     "report needs at least a few closes.")
            return
        summary = await _aio.to_thread(parity_summary, trades,
                                       CONFIG.risk.commission_pct)
        report = format_report(summary)
        # Evidence extension: the per-asset-class bucket (classpf's view,
        # inside the parity framing). The rows are the headline's own —
        # `strategy_exits` is the ONE rule (never-filled, unscored and the
        # execution aborts each excluded there) — because this bucket used to
        # apply its own copy of the filter, and a bucket over a different
        # population than the headline it sits under is a second answer to
        # "how many trades" (25 vs 18, once). `class_rows` is that reading,
        # and the idea cards quote it too.
        cls_lines = _bucket_lines("By asset class", class_rows(trades))
        if cls_lines:
            report += "\n" + "\n".join(cls_lines)
        text = f"📏 <b>Live ↔ backtest parity</b>\n<pre>{_html.escape(report)}</pre>"
        if len(text) > 4000:
            text = text[:3990] + "\n…</pre>"
        await self._send(update, text)

    async def _cmd_duplicates(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Admin only: /duplicates — a close booked in the operator's book AND
        in a second book of the operator's account (8 October: keys for the
        same sub-account linked with /connect). Lists each with what it
        duplicates; a tap strikes it (`dupstrike:`), which re-reads the books
        first. The reading and the strike are `bot.core.duplicate_closes`.

        The operator ids' Bitget links are re-read first: a book is searched
        only when its keys are proven to open the operator's account, and the
        proof was otherwise only taken at boot and every six hours, and only
        with per-user live on."""
        if not self._is_admin(update):
            await self._send(update, f"\U0001f512 {t('admin_only', self._lang(update))}")
            return
        from bot.core.duplicate_closes import (
            duplicates_card,
            find_duplicate_closes,
            refresh_operator_links,
        )

        failed = await refresh_operator_links(self.engine)
        report = find_duplicate_closes(self.engine)
        report.link_check_failed = failed
        text, buttons = duplicates_card(report)
        kb = (InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=f"dupstrike:{tok}")]
                                    for label, tok in buttons])
              if buttons else None)
        await self._send(update, text, reply_markup=kb)

    @guard("admin")
    async def _cmd_autoconfirm(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/autoconfirm — view or set auto-confirm threshold.

        Usage:
          /autoconfirm         — show current threshold
          /autoconfirm 0.75    — set to 75% confidence
          /autoconfirm off     — disable (set to 1.0)
        """

        from bot.config import RUNTIME
        args = ctx.args or []

        if not args:
            # Show current state
            # RUNTIME, not CONFIG: `/autoconfirm 0.75` and the adaptive
            # threshold both move RUNTIME, and the frozen CONFIG value is the
            # boot default a card read back after either had changed it.
            threshold = RUNTIME.auto_confirm_threshold
            if threshold >= 1.0:
                status = "\U0001f534 <b>OFF</b> — all trades require manual confirmation"
            else:
                status = autoconfirm_status_line(
                    self.engine, threshold, is_live=CONFIG.is_live())
            await self._send(update,
                f"\U0001f916 <b>Auto-Confirm Status</b>\n\n"
                f"{status}\n\n"
                f"<b>Commands:</b>\n"
                f"\u2022 <code>/autoconfirm 0.75</code> — auto-confirm \u2265 75%\n"
                f"\u2022 <code>/autoconfirm off</code> — disable\n"
                f"\u2022 <code>/autoconfirm 0.60</code> — aggressive (60%+)")
            return

        arg = args[0].lower()
        # Through the settings registry, so the value survives a restart and
        # the change is on the admin page's record, as the website's is.
        from bot.core import settings_registry as _settings
        _who = f"telegram:{self._get_tg_id(update)}"
        if arg in ("off", "disable", "manual"):
            _res = _settings.apply("auto_confirm_threshold", 1.0, actor=_who,
                                   via="telegram", engine=self.engine)
            audit(system_log, "Auto-confirm DISABLED via /autoconfirm off",
                  action="autoconfirm", result="DISABLED",
                  data={"user": self._get_tg_id(update)})
            await self._send(update,
                "\U0001f534 <b>Auto-Confirm DISABLED</b>\n\n"
                "All trades now require manual confirmation.\n"
                + _settings.saved_sentence(_res))
            return

        try:
            new_threshold = float(arg)
            if not (0.5 <= new_threshold <= 1.0):
                await self._send(update,
                    "\u274c Threshold must be between 0.50 and 1.00\n"
                    "Example: <code>/autoconfirm 0.75</code>")
                return
            _res = _settings.apply("auto_confirm_threshold", new_threshold,
                                   actor=_who, via="telegram", engine=self.engine)
            audit(system_log, f"Auto-confirm threshold set to {new_threshold}",
                  action="autoconfirm", result="SET",
                  data={"user": self._get_tg_id(update), "threshold": new_threshold})
            await self._send(update,
                "\U0001f916 <b>Auto-Confirm Updated</b>\n\n"
                + autoconfirm_status_line(self.engine, new_threshold,
                                          is_live=CONFIG.is_live())
                + "\nLower confidence ideas still require manual confirmation.\n"
                + _settings.saved_sentence(_res))
        except ValueError:
            await self._send(update,
                "\u274c Invalid value. Use a number (0.50-1.00) or 'off'.\n"
                "Example: <code>/autoconfirm 0.75</code>")

    @guard("admin")
    async def _cmd_forcescan(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/forcescan — force immediate scan bypassing cooldown and pending gates."""

        await self._send(update,
            "\U0001f50d <b>Force scan starting...</b>\n"
            "Clearing pending ideas, bypassing cooldown.")

        try:
            result = await self.engine.force_scan()
        except Exception as exc:
            await self._send(update,
                f"\u274c <b>Force scan failed:</b> {_safe_exc_text(exc)}")
            return

        if result.get("error"):
            await self._send(update,
                f"\u274c <b>Scan error:</b> {result['error']}")
            return
        if result.get("skipped"):
            # Not "Signals found: 0": nothing was scanned by this call.
            await self._send(update,
                "\u23f3 <b>A scan is already running</b> and this one did not "
                "start. Its results arrive when it finishes; /status shows "
                "its progress.")
            return

        lines = [
            "\u2705 <b>Force Scan Complete</b>"
            + (" <i>(joined the scan already running)</i>"
               if result.get("joined") else ""),
            "",
            f"\U0001f4e1 Signals found: <b>{result.get('signals', 0)}</b>",
            f"\U0001f4a1 Ideas generated: <b>{result.get('ideas', 0)}</b>",
            f"\U0001f916 Auto-confirmed (placed): <b>{result.get('auto_confirmed', 0)}</b>",
            f"\u23f3 Pending confirmation: <b>{result.get('pending', 0)}</b>",
        ]
        lines.extend(forcescan_outcome_lines(result))
        if result.get('cleared_pending', 0) > 0:
            lines.append(f"\U0001f9f9 Cleared old pending: <b>{result['cleared_pending']}</b>")
        _withheld = forcescan_withheld_line(result)
        if _withheld:
            lines.append(_withheld)

        await self._send(update, "\n".join(lines))

    async def _cmd_attribution(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Show trade signal attribution — which indicators contribute to wins."""
        if not self._is_admin(update):
            return
        chat_id = update.effective_chat.id

        try:
            from bot.core.metrics import MetricsEngine
            trades = self.engine.portfolio._history
            _me = MetricsEngine()
            attribution = _me.compute_attribution(trades)

            if not attribution:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text="\u26a0\ufe0f No signal attribution data yet. Need closed trades with signal tracking.",
                )
                return

            lines = [
                "\U0001f4ca <b>Signal Attribution Report</b>",
                "\u2500" * 28,
                "",
            ]

            # Sort by edge score
            sorted_signals = sorted(attribution.items(), key=lambda x: x[1].get("edge_score", 0), reverse=True)

            for name, stats in sorted_signals[:15]:
                wr = stats.get("win_rate", 0) * 100
                total = stats.get("total", 0)
                avg = stats.get("avg_pnl", 0)
                edge = stats.get("edge_score", 0)
                emoji = "\u2705" if wr >= 55 else "\u26a0\ufe0f" if wr >= 45 else "\u274c"
                lines.append(f"{emoji} <b>{name}</b>: {wr:.0f}% WR ({total} trades) avg=${avg:.2f} edge={edge:.1f}")

            lines.extend(["", "\u2500" * 28, "\U0001f43e RUNECLAW Attribution Engine"])

            await context.bot.send_message(
                chat_id=chat_id,
                text="\n".join(lines),
                parse_mode="HTML",
            )
        except Exception as exc:
            await self._send_error(update, "signal attribution", exc)

    async def _cmd_equitycurve(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Show equity curve circuit breaker status."""
        if not self._is_admin(update):
            return
        chat_id = update.effective_chat.id

        try:
            risk = self.engine.risk
            eq_mult = risk.equity_curve_size_multiplier
            in_recovery = risk.in_drawdown_recovery

            if eq_mult <= 0:
                status = "\U0001f6d1 PAUSED — equity below 2\u03c3 of MA"
                status_emoji = "\U0001f6d1"
            elif eq_mult < 1.0:
                status = f"\u26a0\ufe0f HALVED — equity below MA (sizing at {eq_mult:.0%})"
                status_emoji = "\u26a0\ufe0f"
            else:
                status = "\u2705 HEALTHY — equity above MA"
                status_emoji = "\u2705"

            # "equity above MA" ASSERTS A COMPARISON. equity_curve_size_multiplier
            # returns 1.0 whenever neither breaker flag is set, and those flags
            # are only ever written inside `if len(self._equity_history) >=
            # ma_period:` — so with fewer snapshots than the period, which is
            # the state after every restart, the verdict above is the initial
            # value of two booleans and no moving average exists to be above.
            # The card printed it directly over its own "Equity snapshots: 0".
            _snaps = len(risk._equity_history)
            _ma_period = int(CONFIG.risk.equity_curve_ma_period or 0)
            if _snaps < _ma_period:
                status = ("\u26aa NOT YET MEASURED — "
                          f"{_snaps} of {_ma_period} snapshots")
                status_emoji = "\u26aa"

            lines = [
                "\U0001f4c8 <b>Equity Curve Health</b>",
                "\u2500" * 28,
                "",
                f"Status: {status}",
                f"Size multiplier: <code>{eq_mult:.0%}</code>",
                f"Equity snapshots: <code>{_snaps}</code>",
                f"MA period: <code>{_ma_period}</code>",
                "",
            ]
            if _snaps < _ma_period:
                lines.insert(4, "<i>The moving average needs a full window "
                                "before this gate can say anything. Sizing is "
                                "at 100% because nothing has told it "
                                "otherwise — not because the curve was "
                                "checked and found healthy.</i>\n")
            _dr_str = "<b>ACTIVE</b> ⚠️" if in_recovery else "Inactive ✅"
            lines.append(f"Drawdown recovery: {_dr_str}")

            if in_recovery:
                lines.append(f"  Min confidence: <code>{CONFIG.risk.drawdown_recovery_conf_min}</code>")
                lines.append(f"  Size multiplier: <code>{CONFIG.risk.drawdown_recovery_size_mult:.0%}</code>")

            lines.extend(["", "\u2500" * 28, "\U0001f43e RUNECLAW Risk Management"])

            await context.bot.send_message(
                chat_id=chat_id,
                text="\n".join(lines),
                parse_mode="HTML",
            )
        except Exception as exc:
            await self._send_error(update, "the equity curve report", exc)

    async def _cmd_crossasset(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Show cross-asset correlation context."""
        if not self._is_admin(update):
            return
        chat_id = update.effective_chat.id
        try:
            ctx = self.engine.cross_asset.get_context(force=True)
            lines = [
                "\U0001f310 <b>Cross-Asset Context</b>",
                "\u2500" * 28,
                "",
                f"BTC Dominance: <b>{ctx.btc_dominance_trend}</b> ({ctx.btc_dominance_change_1h:+.2f}%)",
                f"ETH/BTC: <b>{ctx.eth_btc_trend}</b> (ratio: {ctx.eth_btc_ratio:.6f})",
                f"Alt-BTC Correlation: <code>{ctx.alt_correlation:.2f}</code>",
                f"Market Regime: <b>{ctx.market_regime.upper()}</b>",
                "",
                f"Confidence adj: <code>{ctx.confidence_adjustment:+.3f}</code>",
                f"Size multiplier: <code>{ctx.size_multiplier:.0%}</code>",
                "",
                f"\U0001f4dd {ctx.description}",
                "",
                "\u2500" * 28,
                "\U0001f43e RUNECLAW Cross-Asset Engine",
            ]
            await context.bot.send_message(chat_id=chat_id, text="\n".join(lines), parse_mode="HTML")
        except Exception as exc:
            await self._send_error(update, "the cross-asset context", exc)

    async def _cmd_slippage(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Show slippage statistics."""
        if not self._is_admin(update):
            return
        chat_id = update.effective_chat.id
        try:
            all_stats = self.engine.slippage.get_all_stats()
            if not all_stats:
                await context.bot.send_message(chat_id=chat_id, text="\u26a0\ufe0f No slippage data recorded yet.")
                return

            lines = [
                "\U0001f4ca <b>Slippage Report</b>",
                "\u2500" * 28,
                "",
            ]

            total_lost = 0
            for symbol, stats in sorted(all_stats.items(), key=lambda x: x[1].total_slippage_usd, reverse=True)[:10]:
                lines.append(
                    f"<b>{symbol}</b>: mean={stats.mean_slippage_pct:.3f}% "
                    f"p95={stats.p95_slippage_pct:.3f}% "
                    f"({stats.total_trades} fills, ${stats.total_slippage_usd:.2f} lost)"
                )
                total_lost += stats.total_slippage_usd

            lines.extend([
                "",
                f"\U0001f4b8 Total slippage cost: <b>${total_lost:.2f}</b>",
                "",
                "\u2500" * 28,
                "\U0001f43e RUNECLAW Execution Quality",
            ])

            await context.bot.send_message(chat_id=chat_id, text="\n".join(lines), parse_mode="HTML")
        except Exception as exc:
            await self._send_error(update, "the slippage report", exc)

    @guard("admin")
    async def _cmd_golive(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/golive — enable live trading with double confirmation."""

        args = ctx.args or []
        if args and args[0].upper() == "OFF":
            # Live off, for real. It used to clear only the runtime arm and the
            # LIVE_TRADE permission: a deployment that sets live in its
            # environment stayed live, the operator's next confirm took the
            # live branch and was refused for the permission just removed, and
            # the reply said "Reverted to paper-trade mode" (2026-10-18). The
            # suspension now outranks the environment in `CONFIG.is_live()`,
            # survives a restart, and makes every confirm a paper fill
            # (`confirm_is_practice`).
            from bot.config import RUNTIME
            _by = self._get_tg_id(update)
            _open = live_book_open(getattr(self.engine, "live_executor", None))
            if _open is None or _open:
                _what = ("the live book could not be read, so whether a position is "
                         "open is unknown" if _open is None else
                         "live positions or resting entries are open: "
                         + ", ".join(_html.escape(x) for x in _open))
                audit(system_log, "LIVE OFF REFUSED via /golive OFF — book not flat",
                      action="golive", result="REFUSED",
                      data={"user": _by, "open": _open})
                await self._send(update,
                    "\u26a0\ufe0f <b>Live stays ON.</b>\n\n"
                    f"Not turned off: {_what}. Turning live off over them would leave "
                    "them unmanaged as live.\n\n"
                    "Close them first (<code>/livepositions</code>, "
                    "<code>/liveclose &lt;id&gt;</code>), then send "
                    "<code>/golive OFF</code> again. Nothing was changed.")
                return
            RUNTIME.live_mode = False
            _saved = RUNTIME.set_live_suspended(True, by=_by)
            from bot.compliance.compliance_engine import Permission
            self.engine.compliance_profile.permissions.discard(Permission.LIVE_TRADE)
            audit(system_log, "LIVE TRADING OFF via /golive OFF",
                  action="golive", result="DISABLED",
                  data={"user": _by, "saved": _saved})
            await self._send(update,
                "\U0001f534 <b>LIVE TRADING OFF</b>\n\n"
                "The engine trades on paper now: every confirm tapped, yours included, "
                "opens on the paper book, and no live order is placed.\n"
                + ("It stays off across restarts, whatever the environment says.\n"
                   if _saved else
                   "\u26a0\ufe0f It could not be saved to disk, so a restart would "
                   "arm live again from the environment. Set "
                   "<code>SIMULATION_MODE=true</code> before restarting.\n")
                + "\nUse <code>/golive CONFIRM</code> to arm live again.")
            return

        # Readiness is read BEFORE anything is armed, and shown on the preview
        # as well as the confirm. The preview used to advertise "real order
        # execution on Bitget" and list leverage limits without checking one
        # precondition.
        from bot.core.live_readiness import from_engine as _live_readiness
        from bot.core.live_readiness import render as _render_readiness
        readiness = _live_readiness(self.engine)

        if not args or args[0].upper() != "CONFIRM":
            _limits = (
                f"\nIf armed, the limits are:\n"
                f"\u2022 Max {CONFIG.risk.max_open_positions} concurrent positions\n"
                f"\u2022 Max {CONFIG.risk.max_symbol_exposure_pct:.0f}% per symbol\n"
                f"\u2022 USDT-M perpetual futures\n"
                f"\u2022 {_leverage_words()}\n")
            await self._send(update,
                "\u26a0\ufe0f <b>LIVE TRADING ACTIVATION</b>\n\n"
                + _render_readiness(readiness) + "\n"
                + _limits
                + ("\nTo confirm, type:\n<code>/golive CONFIRM</code>"
                   if readiness["can_execute"] else
                   "\n<i>Clear the blockers above first \u2014 "
                   "<code>/golive CONFIRM</code> will refuse until they are "
                   "gone.</i>"))
            return

        # REFUSE to arm when no order could execute anyway. The old code set
        # RUNTIME.live_mode, granted Permission.LIVE_TRADE and replied "Real
        # orders will execute on Bitget" \u2014 on a default install SIMULATION_MODE,
        # the empty chat allow-list and the absent credentials each made that
        # false on their own. Granting a real authorization on a false premise
        # is worse than the wrong message.
        if not readiness["can_execute"]:
            audit(system_log, "LIVE TRADING REFUSED via /golive \u2014 preconditions",
                  action="golive", result="REFUSED",
                  data={"user": self._get_tg_id(update),
                        "blockers": [b["code"] for b in readiness["blockers"]]})
            await self._send(update, _render_readiness(readiness)
                + "\n\n<i>Nothing was armed and no permission was granted.</i>")
            return

        # Enable live mode via RuntimeState (CONFIG is frozen). The saved
        # `/golive OFF` goes first: while it stands `is_live()` answers no,
        # so a reply saying live is armed would be false.
        from bot.config import RUNTIME
        if not RUNTIME.set_live_suspended(False, by=self._get_tg_id(update)):
            audit(system_log, "LIVE TRADING NOT ARMED via /golive — saved OFF could not be cleared",
                  action="golive", result="REFUSED", data={"user": self._get_tg_id(update)})
            await self._send(update,
                "\u26a0\ufe0f <b>Live is still OFF.</b>\n\n"
                "The saved <code>/golive OFF</code> could not be cleared from disk, so "
                "live would stay off; nothing was armed and no permission was granted.")
            return
        RUNTIME.live_mode = True

        # Grant LIVE_TRADE permission on the engine's compliance profile
        # so Lock 1 passes. This is the explicit human authorization.
        from bot.compliance.compliance_engine import Permission
        self.engine.compliance_profile.permissions.add(Permission.LIVE_TRADE)

        audit(system_log, "LIVE TRADING ENABLED via /golive",
              action="golive", result="ENABLED",
              data={"user": self._get_tg_id(update),
                    "unverified": [u["code"] for u in readiness["unverified"]]})
        await self._send(update,
            _render_readiness(readiness) + "\n\n"
            f"Limits: {CONFIG.risk.max_open_positions} positions, "
            f"{_leverage_words()}.\n\n"
            "\u2022 <code>/livebalance</code> — check USDT balance\n"
            "\u2022 <code>/livepositions</code> — view open positions\n"
            "\u2022 <code>/liveclose &lt;id&gt;</code> — close a position\n"
            "\u2022 <code>/golive OFF</code> — live off: paper from then on, across restarts")

    @guard("admin")
    async def _cmd_liveclose(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/liveclose <trade_id> — manually close a live position."""
        args = ctx.args or []
        if not args:
            await self._send(update, "Usage: <code>/liveclose TRADE_ID</code>")
            return
        trade_id = args[0]
        # Per-user isolation: close via the CALLER's executor, same as
        # _cmd_livepositions and the pos_close button callback (resolves to
        # the shared operator executor when PER_USER_LIVE_ENABLED is off --
        # byte-identical default) so a user can only ever close their OWN
        # account's positions.
        executor = self._caller_executor(update)
        if executor is None:
            await self._send(update,
                "\U0001f512 <b>Access denied</b>\n\nNo linked exchange account for this user.")
            return
        result = await executor.close_position(trade_id, "manual_telegram")
        await self._send(update, f"\U0001f510 {result}")

    async def _cmd_gates(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/gates — per-gate pass/fail/skip telemetry (threshold tuning evidence)."""
        if not self._is_admin(update):
            return
        stats = self.engine.risk.gate_stats()
        lines: list[str] = []
        if not stats:
            lines.append("No gate evaluations recorded yet this session.")
        else:
            lines += ["\U0001f6a6 <b>Risk Gate Telemetry</b>", "\u2500" * 28, ""]
            for name, rec in stats.items():
                total = rec["passed"] + rec["failed"] + rec["skipped"]
                if total == 0:
                    continue
                fail_pct = rec["failed"] / total * 100
                lines.append(
                    f"<b>{name}</b>: {rec['passed']}P/{rec['failed']}F/{rec['skipped']}S"
                    f"  ({fail_pct:.0f}% fail)")
            lines += ["", "Skips = fail-open (no data). High skip rates mean a gate",
                      "is not really running; high fail rates mean it may be too strict."]
        # Said even when no gate has run: an enrichment that fails on every
        # symbol is exactly the session in which nothing reaches the gate.
        lines += [""] + signal_path_error_lines()
        await self._send(update, "\n".join(lines))

    async def _cmd_journal(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Show weekly trade journal review."""
        if not self._is_admin(update):
            return
        chat_id = update.effective_chat.id
        try:
            review = self.engine.journal.get_weekly_review()

            if review.get("trades", 0) == 0:
                # "No trades in the last 7 days" is a claim about TRADING,
                # derived from the emptiness of the JOURNAL. Two different
                # stores: the journal is fed by _on_live_position_closed and
                # persists to data/trade_journal.json, while /portfolio counts
                # the executor's closed_positions. The operator saw this pair
                # on one screen -- /journal saying no trades in a week beside
                # /portfolio saying 104 -- and only one was talking about
                # trades.
                #
                # The bot holds both, so it can check rather than assert.
                #
                # Deliberately NOT back-filled. An entry carries the regime
                # and strategy that were live at the close; those cannot be
                # recovered afterwards, and inventing them would put
                # fabricated context under a heading that reads as recorded
                # fact. Explain the gap, never paper over it.
                # A journal file that would not load is not an empty week.
                if getattr(self.engine.journal, "read_failed", False):
                    await ctx.bot.send_message(
                        chat_id=chat_id,
                        text=("\u26a0\ufe0f The trade journal could not be read, "
                              "so this week's review is unknown \u2014 not empty."))
                    return
                _gap = _journal_gap_closes(self.engine, days=7)
                if _gap > 0:
                    await ctx.bot.send_message(
                        chat_id=chat_id, parse_mode="HTML",
                        text=(
                            "\u26a0\ufe0f <b>The journal has no entries for the "
                            "last 7 days</b> \u2014 but "
                            f"<b>{_gap}</b> position(s) closed in that "
                            "window.\n\n"
                            "That is a recording gap, not a quiet week. The "
                            "journal is written when a position closes, so "
                            "closes from before it was wired \u2014 or while "
                            "the bot was down \u2014 have no entry.\n\n"
                            "<i>Not back-filled on purpose: an entry carries "
                            "the regime and strategy that were live at the "
                            "close, and those cannot be recovered later. "
                            "<code>/portfolio</code> and "
                            "<code>/performance</code> read the executor "
                            "directly and cover the whole history.</i>"))
                    return
                await ctx.bot.send_message(
                    chat_id=chat_id,
                    text="\u26a0\ufe0f No trades in the last 7 days.")
                return

            # The EMPTY branch above asks whether the journal's silence is a
            # recording gap. This branch made the same kind of claim -- a
            # count for the window -- and asked nothing, so a partial week
            # read as a whole one. Same seam, same window.
            _coverage = _window_coverage_line(
                _journal_gap_closes(self.engine, days=7),
                review.get("trades", 0))

            lines = [
                "\U0001f4d3 <b>Weekly Trade Review</b>",
                "\u2500" * 28,
                "",
                f"Period: {review['period']}",
                f"Trades: {_outcome_line(review)}",
                f"Win Rate: {_win_rate_line(review)}",
                f"Total PnL: {_total_pnl_line(review)}{_coverage}",
                # THREE OUTCOMES. `avg_r_multiple` is None when no close in
                # the window had a stop on record to measure R against, and
                # the coverage rides beside it when only some did — "0.42R
                # over 20" and "0.42R over the 6 of 20 we could price" are
                # different readings and `+0.42R` alone tells them apart for
                # nobody. It used to be a bare `:+.2f` over an average that
                # counted an unpriceable close as 0R.
                f"Avg R-Multiple: {_avg_r_line(review)}",
                f"Avg Hold: <code>{review['avg_holding_hours']:.1f}h</code>",
                "",
            ]

            # OMITTED, not rendered with a junk figure, when nothing in the
            # window could be priced -- the two lines above have already said
            # so, so a third sentence here would be repetition rather than
            # disclosure. An older review always carries both.
            for _icon, _key in (("\U0001f3c6", "best_trade"),
                                ("\U0001f4a9", "worst_trade")):
                _t = review.get(_key)
                if not isinstance(_t, dict):
                    continue
                lines.append(
                    f"{_icon} {'Best' if _key == 'best_trade' else 'Worst'}: "
                    f"{_t['symbol']} {signed_usd(_t['pnl'], grouped=False)} "
                    f"({_r_tag(_t.get('r'), _t.get('r_reason'))})")

            # Top lessons
            if review.get("top_lessons"):
                lines.extend(["", "<b>Recurring Lessons:</b>"])
                for lesson, count in review["top_lessons"][:3]:
                    lines.append(f"  \u2022 {lesson} ({count}x)")

            lines.extend(["", "\u2500" * 28, "\U0001f43e RUNECLAW Trade Journal"])

            await ctx.bot.send_message(chat_id=chat_id, text="\n".join(lines), parse_mode="HTML")
        except Exception as exc:
            await self._send_error(update, "the trade journal", exc)

    async def _cmd_close_all(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Admin only: /closeall — flatten all open positions on EVERY account.

        Two-step (TG-2b): this shows a confirm keyboard; the closeall_confirm
        callback runs the actual flatten. /emergency_stop already confirmed;
        /closeall used to flatten immediately, so a fat-finger market-closed
        every operator and per-user position with no undo."""
        if not self._is_admin(update):
            await self._send(update, "🔒 Admin only.")
            return
        # Live, or live turned off over a book that still holds positions
        # (the engine winds it down): either has something to flatten.
        _winding = getattr(self.engine, "_winding_down_executors", None)
        _held = _winding() if callable(_winding) and not CONFIG.is_live() else []
        if not hasattr(self.engine, 'live_executor') or not (
                CONFIG.is_live() or (isinstance(_held, list) and _held)):
            await self._send(update, "No live executor available.")
            return
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("⛔ Confirm — flatten ALL", callback_data="closeall_confirm"),
            InlineKeyboardButton("↩️ Cancel", callback_data="closeall_cancel"),
        ]])
        await self._send(update,
            "⚠️ <b>Flatten ALL open positions on EVERY account?</b>\n"
            "This market-closes every operator and per-user position immediately "
            "— it cannot be undone.",
            reply_markup=kb)

    async def _flatten_all_accounts(self, update: Update) -> None:
        """The actual /closeall flatten, run only after the confirm button."""
        await self._send(update, "⏳ Closing all positions (every account)...", edit=True)
        try:
            # Flatten EVERY account (operator + per-user), not just the operator.
            accounts = await self.engine.flatten_all_positions(reason="admin_closeall")
            if not accounts:
                await self._send(update, "No live accounts to close.", edit=True)
                return
            lines = ["⛔ <b>Close All Results:</b>"]
            for acct in accounts:
                lines.append(f"\n<b>{acct['account']}:</b>")
                lines.extend(f"• {m[:120]}" for m in acct["messages"][:10])
                # The venue router's read-back, when it ran: whether the
                # VENUE holds anything, or could not be read.
                venue_note = flatten_venue_note(acct)
                if venue_note:
                    lines.append(f"↳ {venue_note[:160]}")
            await self._send(update, "\n".join(lines), edit=True)
        except Exception as exc:
            await self._send(update,
                             f"❌ Close all failed: {_safe_exc_text(exc)}",
                             edit=True)

    async def _cmd_flags(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Show which deep-audit opt-in flags are ON/OFF (admin)."""
        if not self._is_admin(update):
            return
        chat_id = update.effective_chat.id
        try:
            from bot.core.flag_status import format_flag_report
            await ctx.bot.send_message(chat_id=chat_id, text=format_flag_report(),
                                       parse_mode="HTML")
        except Exception as exc:
            await self._send_error(update, "the feature flags", exc)

    def _representative_regime(self) -> str:
        """A real market regime to display for /strategy. The risk engine's
        _current_regime stays "UNKNOWN" unless REGIME_SIZING_ENABLED (the
        regime→sizing bridge is gated), but the analyzer detects a regime per
        symbol regardless. Return the most common real regime the analyzer
        currently sees, falling back to the risk engine's value."""
        try:
            regimes = getattr(getattr(self.engine, "analyzer", None), "_current_regimes", None)
            if regimes:
                from collections import Counter
                vals = [str(getattr(r, "value", r)) for r in regimes.values()
                        if str(getattr(r, "value", r) or "").upper() not in ("", "UNKNOWN")]
                if vals:
                    return Counter(vals).most_common(1)[0][0]
        except Exception:
            pass
        return str(getattr(self.engine.risk, "_current_regime", "UNKNOWN") or "UNKNOWN")

    async def _cmd_strategy(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Show active strategy and regime-based routing, or a register card for /strategy <ID>."""
        if not self._is_admin(update):
            return
        chat_id = update.effective_chat.id
        args = list(getattr(ctx, "args", None) or [])
        if args:
            try:
                from bot.strategies_register import render_strategy_detail
                await ctx.bot.send_message(
                    chat_id=chat_id,
                    text=render_strategy_detail(" ".join(args)),
                    parse_mode="HTML",
                )
            except Exception as exc:
                await self._send_error(update, "the strategy card", exc)
            return
        try:
            from bot.core.strategy_router import select_strategy
            regime = self._representative_regime()
            vol_state = self.engine.risk._current_vol_state
            profile = select_strategy(regime, vol_state)

            lines = [
                "\U0001f3af <b>Strategy Router</b>",
                "\u2500" * 28,
                "",
                f"Current Regime: <b>{regime}</b>",
                f"Volatility: <b>{vol_state}</b>",
                "",
                f"Active Strategy: <b>{profile.name}</b>",
                f"Type: <code>{profile.strategy_type}</code>",
                f"SL: <code>{profile.sl_atr_mult}x ATR</code>",
                f"TP: <code>{profile.tp_atr_mult}x ATR</code>",
                f"Size: <code>{profile.size_multiplier:.0%}</code>",
                f"Min Confidence: <code>{profile.min_confidence:.0%}</code>",
                "",
                f"\U0001f4dd {profile.description}",
                "",
                "\u2500" * 28,
                "\U0001f43e RUNECLAW Strategy Engine",
            ]

            await ctx.bot.send_message(chat_id=chat_id, text="\n".join(lines), parse_mode="HTML")
        except Exception as exc:
            await self._send_error(update, "the strategy settings", exc)

    async def _cmd_rxb(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Recursion look-through for an admin. Ratios only. Nothing is sent."""
        if not self._is_admin(update):
            await self._send(update, f"\U0001f512 {t('admin_only', self._lang(update))}")
            return
        raw = ""
        message = getattr(update, "message", None)
        if message is not None and getattr(message, "text", None):
            raw = str(message.text)
        try:
            from bot.rxb.report import admin_text
            await self._send(update, admin_text(raw))
        except Exception as exc:
            await self._send_error(update, "the recursion reading", exc)
