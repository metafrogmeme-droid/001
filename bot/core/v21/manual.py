"""The two texts ``/v21 help`` and ``/v21 signals`` answer with.

``_HELP_COPY`` is the manual: what ``/v21`` can be asked, and how the main
live strategy trades. ``_SIGNALS_COPY`` is the legend: what each word on a
board or a flip alert means. Both are the owner's copy of 30 Dec 2026, from
the live rule export of that date, kept word for word: a change to either is a
change of copy, and ``tests/test_v21_manual.py`` pins each by SHA-256.

They are text and nothing else. Neither needs a reading, so both answer where
no feed runs, and neither is built from ``recipe.py``: the manual describes
the live execution bot, whose rules (coins, caps, filters) this repository
does not hold. Where the manual repeats a number a recipe here does hold, that
test file compares the two.

``HELP_TEXT`` and ``SIGNALS_TEXT`` are what is sent: the copy as Telegram
HTML. The copy carries no tag of its own.
"""
from __future__ import annotations

import html


def telegram_html(copy: str) -> str:
    """``copy`` with ``&``, ``<`` and ``>`` escaped for Telegram's HTML mode."""
    return html.escape(copy, quote=False)


_HELP_COPY = "\n".join((
    "\U0001f4d6 RUNECLAW Bot v2.1 — manual",
    "",
    "What you can call:",
    ("• /v21 — the signal board (4h recipe): side, price, 4h trend and entry window for each "
     "market"),
    "• /v21 BTC — one market in detail",
    "• /v21 recipe — the rules behind that board",
    "• /v21 90m — the 90-minute board, when available (/v21 90m BTC, /v21 90m recipe)",
    "• /v21 help — this manual",
    "• /v21 signals — what each signal word means",
    "",
    "The boards show signals, not open positions, and place no orders.",
    "How the main live strategy trades:",
    ("• Coins. 11 live: BTC, ETH, SOL, BNB, ZEC, ARB, AVAX, LINK, DOT, WIF and ADA. The 8 "
     "non-crypto markets are close-only."),
    ("• Short-only. It opens shorts only when the coin's 4h trend is also down. A long signal can "
     "only close an existing short; it never opens a long."),
    ("• Flips. It checks a 90-minute trend signal every 15 minutes. A flip older than 30 minutes "
     "cannot open a trade."),
    ("• Maker-first entries. New entries and signal-based closes start as post-only limit orders, "
     "re-quoted up to three times about 30 seconds apart. After about 90 seconds, the remainder "
     "goes to market, but a new entry only does so if the signal and all entry checks are still "
     "valid."),
    ("• Skip filter. It skips new entries when BTC's 24h volatility is between the 20th and 80th "
     "percentile of the past 30 days, or from 18:00 to 20:00 UTC."),
    ("• Exits. New positions get a market stop-loss and a limit take-profit for 50% of the "
     "position at 6× ATR (the whole position if half would be too small). At 35% ROE, the stop "
     "starts locking in profit."),
    ("• Risk caps. 10× leverage, isolated margin per position, initial stop at 3× ATR or a price "
     "move of 2%, whichever is closer (−20% ROE), and at most 5 positions in one direction."),
    ("• Drawdown. At −10% from the 30-day high, new positions are half-sized. At −25%, new entries "
     "halt."),
    ("• Daily kill-line. Reset each day from 00:00 UTC to 5% below that day's starting account "
     "value (or a higher minimum floor). Below it, new entries stop. A 10% daily loss closes the "
     "strategy's positions at market."),
    "",
    ("BTC hedge: a separate BTC short hedges part of the account's long exposure from other "
     "strategies. v2.1 signals do not close it."),
    "",
    ("Probation (paper only): ONDO, NEAR and UNI, plus ENA, HYPE, SUI and APT. This strategy opens "
     "no new live positions in these 7 coins; it can still close any v2.1 position it already "
     "holds in them. The board does not tag them as probation."),
    "",
    "Not financial advice.",
))

_SIGNALS_COPY = "\n".join((
    "\U0001f50e Reading the board",
    "",
    ("SHORT / LONG — \U0001f534 SHORT or \U0001f7e2 LONG is the current side of the UT Bot signal (above or below "
     "its ATR trailing line), not an open position. Live is short-only, so a LONG flip can only "
     "close a short, never open a long."),
    "trend up / trend down — the 4h trend: EMA20 compared with EMA50.",
    ("×1.0 / ×0.5 — ×1.0 means with the 4h trend; ×0.5 means against it. Live opens no "
     "counter-trend trades; such a flip can only close an existing position."),
    ("entry until HH:MM UTC — the 30-minute window after a flip. Other live filters can still "
     "block the entry."),
    "waits for the next bar — live acts on one flip per signal bar.",
    "\u26aa not read — the market could not be read, so no side is shown.",
    ("FLIP — the signal changed sides (shown in /v21 flip alerts as, for example, SHORT … from "
     "long). Stops, take-profits and emergency exits can also close a trade."),
    ("ATR — average true range, a measure of recent price movement. Stop ref and Take-profit ref "
     "are based on the signal price."),
    ("ROE ladder 35/20 — ROE is return on the margin used. At +35% ROE the stop moves to lock "
     "+15%; at +45%, +25%; at +55%, +35%; and so on, 20 points behind each 10-point step. The stop "
     "only tightens."),
    ("SL / TP — SL is a market stop triggered by the mark price. Initial SL: 3× ATR, at most 2% "
     "from entry (−20% ROE at 10×). TP: post-only limit for 50% at 6× ATR (full position if half "
     "is too small)."),
    ("HELD · chop gate — on the 90m view: the 90-minute trend is too flat, so the flip waits and "
     "is rechecked every 15 minutes. Nothing opens or closes while held."),
    "",
    "Internal rules (not shown as labels on /v21):",
    "• noct — no new counter-trend entries; closes are still allowed.",
    ("• SKIPFILTER — new entry skipped for mid-range BTC volatility or 18:00–20:00 UTC; closes "
     "still happen."),
    "• GATE-HOLD — the chop gate held a flip.",
    "• PROBATION — 7 coins are paper-only for new trades.",
    ("• flip guard — under 6 hours old, a position is not closed by a flip unless it has lost at "
     "least its initial risk."),
    ("• HWM latch — a −25% drawdown from the 30-day high halts new entries; −10% halves new "
     "positions."),
    "• same-dir cap — at most 5 v2.1 positions open in one direction.",
    ("• kill-line — daily halt for new entries, 5% below the UTC-day starting account value "
     "(subject to a floor)."),
    "",
    "Not financial advice.",
))

#: ``/v21 help`` (and ``/v21 manual``).
HELP_TEXT = telegram_html(_HELP_COPY)
#: ``/v21 signals`` (and ``/v21 legend``).
SIGNALS_TEXT = telegram_html(_SIGNALS_COPY)

#: The one word after ``/v21`` that asks for each text, lower-case.
WORDS = {
    "help": HELP_TEXT,
    "manual": HELP_TEXT,
    "signals": SIGNALS_TEXT,
    "legend": SIGNALS_TEXT,
}
