"""
RUNECLAW Proactive Alert Monitor.

Runs as a background coroutine alongside the engine, pushing unsolicited
alerts to the operator when thresholds are crossed:
  - Volume spikes on watched assets
  - Regime flips (TREND → CHOP, etc.)
  - Black-swan detector triggers
  - Circuit breaker state changes
  - Trade SL/TP proximity warnings
  - Macro event approaching

Gated behind /watch on|off toggle per chat.

AUDIENCE. This paragraph used to read "Only sends to authorized admin users in
the allow-list (F-04 compliant)", and that was never true of the code beneath
it: ``/watch`` is ``@guard("scan")``, so any scan-tier user who ran
``/watch on`` joined ``_enabled_chats`` and received every alert this module
produces. An operator noticed when users started being told to "add or rotate
an LLM API key" — an action only the operator can take, about an account only
the operator holds.

So the audience is now a property of the ALERT, not a claim in a docstring:
``Alert.audience`` is ``"all"`` (every watching chat) or ``"admin"``, and
``_admin_recipients`` resolves the second against an injected predicate — the
handler's ``_is_admin_id``, which stays the one definition of admin. Alerts
about the operator's own infrastructure carry ``audience="admin"``; alerts a
trader can act on stay ``"all"``.

Safety: the monitor is read-only. It observes engine state and emits
alerts. It never creates trades, modifies risk limits, or bypasses
any gate. Proposal alerts may ATTACH inline action buttons, but those
buttons route to already-guarded handlers (admin re-check + live-amount
recompute happen there) — the monitor itself still moves nothing.
"""

from __future__ import annotations

import asyncio
import html as _html
import logging
import os
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from bot.compat import UTC
from bot.formatters.money import signed_usd
from typing import Any, Callable, Optional, Set

from bot.config import CONFIG
from bot.core.sltp_reason import venue_reason
from bot.core.signal_confidence import displayed_confidence
from bot.core.position_telemetry import format_rr
from bot.core.signal_levels import printed_rr
from bot.core.signal_sources import CONFLUENCE_LABEL
from bot.llm import failure_cause as _fc
from bot.formatters import breaker_card
from bot.formatters.rich_cards import (
    _fmt_price,
    analyze_budget_line,
    position_watch_line,
    tick_error_line,
)
from bot.utils.logger import audit, system_log
from bot.utils.tg_retry import send_with_retry

from bot.utils.atomic_write import atomic_write_json
from bot.utils.paths import state_path

logger = logging.getLogger(__name__)

#: The period each once-a-period digest (morning brief, evening wrap, weekly
#: parity) last went out in. On disk because `_digest_sent` is memory, and a
#: redeploy inside the digest hour sent it again.
DIGEST_STAMP_PATH = state_path("data/digest_sent.json")


def _host_of(url: str) -> str:
    """Just the hostname from a URL — never the path, never a query.

    A probe result is a message to a person and a URL is the one field in this
    module most likely to carry a credential (a signed tunnel link, a token in
    a query string). The host is what identifies the origin; the rest is not
    needed to act on the alert.
    """
    try:
        from urllib.parse import urlparse
        # Always a usable label. An empty return renders as
        # "Host: <code></code>", which tells the reader nothing and looks like
        # a bug in the alert rather than a fact about the configuration.
        return urlparse(url).hostname or (url[:60] if url else "") \
            or "the configured URL"
    except Exception:
        return "the configured URL"


def effective_tier_model(tier: str) -> str:
    """The model a routed tier calls: its pinned name, else its provider's default.

    The probe looked only at the pinned name. A tier pinned to a provider
    with no model named still calls one (`resolve_tier_config` falls back to
    the catalogue's ``default_model``), and with no name the probe checked
    nothing and reported the model served. '' when there is no provider to
    ask either.
    """
    name = (os.environ.get(tier_model_env(tier)) or "").strip()
    if name:
        return name
    raw = (os.environ.get(f"LLM_TIER_{str(tier).upper()}_PROVIDER") or "").strip().lower()
    if not raw:
        return ""
    try:
        from bot.llm.provider import PROVIDER_CATALOG, LLMProvider
        return str(PROVIDER_CATALOG.get(LLMProvider(raw), {}).get("default_model") or "")
    except (ImportError, ValueError):
        return ""


def tier_model_env(tier: str) -> str:
    """The env var naming a routed tier's model — e.g. ``LLM_TIER_SCAN_MODEL``.

    One definition, read by the PROBE that decides the tier is broken and by
    the CARD that tells the operator how to fix it. It was written only in the
    probe, and the card said what was wrong without saying what to change:

        The endpoint answers and the key works, but the model
        <v14-real-14b> is not served there. It offers: ...

    Perfect diagnosis, no remedy — while the two neighbouring branches of the
    same card point at `scripts/cloudflared/README.md` and name both causes of
    a refused key. `/vault`'s fix-hint work is the precedent: a card an
    operator opens *because something is wrong* should name the thing to
    change, and naming it from a second hand-written copy is how the name goes
    stale (CLAUDE.md: a second copy of a map is a second answer).
    """
    return f"LLM_TIER_{str(tier or '').upper()}_MODEL"


#: Last probe per self-hosted base URL, published by the monitor and read by
#: the tier card and the dashboard. Empty until the first probe. A copy, so a
#: renderer cannot mutate the monitor's record.
_LATEST_LLM_PROBES: dict[str, dict] = {}


def latest_llm_probes() -> dict[str, dict]:
    """The probes the monitor has published. Empty is "none yet", not a failure."""
    return {url: dict(probe) for url, probe in _LATEST_LLM_PROBES.items()}


def _publish_llm_probes(probes: dict[str, dict]) -> None:
    global _LATEST_LLM_PROBES
    _LATEST_LLM_PROBES = {url: dict(probe) for url, probe in probes.items()}


#: Reachable and authenticated, with no model checked: not a fault and not
#: "the configured model is served". Each has its own words on the card.
UNCHECKED_PROBE_STATES = frozenset({"list_unreadable", "list_empty", "model_unchecked"})


def classify_model_list(served: list[str] | None,
                        wanted: list[tuple[str, str]]) -> tuple[str, str, str]:
    """`(state, missing_model, missing_tier)` for a `/models` body.

    `ok` means a wanted model was found in the list, and nothing else does.
    A list that could not be read, an empty list, and no model name to look
    for were all `ok`, which the card prints as "configured model is
    served": three cases where nothing was checked, reported as the one
    where it was. They are not evidence the model is absent either, so they
    are not `model_missing`. `wanted` is `(tier, model)` pairs.
    """
    if not wanted:
        return "model_unchecked", "", ""
    if served is None:
        return "list_unreadable", "", ""
    if not served:
        return "list_empty", "", ""
    for tier, model in wanted:
        if not any(ProactiveMonitor._same_model(model, s) for s in served):
            return "model_missing", model, tier
    return "ok", "", ""


# ── Alert types ───────────────────────────────────────────────────────

@dataclass
class Alert:
    """A single proactive alert to send to the operator."""
    alert_type: str       # VOLUME_SPIKE, REGIME_FLIP, BLACK_SWAN, CIRCUIT_BREAKER, etc.
    severity: str         # INFO, WARNING, CRITICAL
    title: str            # Short title for the alert
    body: str             # Full message (HTML formatted for Telegram)
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))
    dedup_key: str = ""   # For deduplication (same key = don't re-alert within cooldown)
    idea: Any = None      # optional TradeIdea — enables an attached setup chart
    # Optional inline action buttons as (label, callback_data) pairs. Kept as
    # plain tuples so this core module never imports telegram — the handler's
    # send_fn converts them to an InlineKeyboardMarkup. Callback data must be
    # an already-guarded route (e.g. "yld:s:USDT" re-checks admin + amounts).
    buttons: list = field(default_factory=list)
    # Who this alert is FOR: "all" (every watching chat) or "admin".
    #
    # The module docstring above has claimed "Only sends to authorized admin
    # users in the allow-list" since this file was written, and it was never
    # true: /watch is `@guard("scan")`, so any scan-tier user who ran
    # `/watch on` is in `_enabled_chats` and receives everything. An operator
    # asked why users were being told to "add or rotate an LLM API key".
    #
    # Default "all" on purpose. This field decides an AUDIENCE, and a default
    # of "admin" would silently narrow every existing alert — including the
    # position and drawdown ones a trader needs — the first time somebody
    # constructed an Alert without thinking about it. Narrowing is the change
    # that has to be written down, per alert, on purpose.
    audience: str = "all"
    # WHOSE MONEY THIS IS ABOUT. None = not about any one person, and then
    # `audience` decides exactly as it always has.
    #
    # AN AUDIENCE IS A CLASS AND A POSITION BELONGS TO A PERSON, which is the
    # one scope the field above cannot express. The comment on it records the
    # report that produced it — users being told to "add or rotate an LLM API
    # key" — and twelve types were narrowed to "admin" on the strength of it.
    # The position alerts were correctly judged "the ones a trader needs" and
    # left at "all": true of the trader who HOLDS the position, and there was
    # no way to say so. Driven with two user portfolios and three watching
    # chats, every chat received every alert — a chat holding nothing was told
    # "STOP LOSS APPROACHING — ETH/USDT · /positions — review open trades"
    # about somebody else's position, and a CRITICAL "place a stop on Bitget
    # manually now" about somebody else's naked live account.
    #
    # `None` NEVER means "the operator". The operator's own book is an
    # audience ("admin"), and letting one value mean both "nobody in
    # particular" and "the operator" is the two-meanings-under-one-name defect
    # `position_size_basis` was written to end.
    user_id: Optional[str] = None
    # The v2.1 receipts this message carries (bot/core/v21_receipts.py): when
    # there are any, `_dispatch` hands what each send returned to the
    # delivery hook, so the website can say when Telegram took the message.
    receipt_keys: tuple = ()


# ── Alert severity icons ──────────────────────────────────────────────

_SEVERITY_ICON = {
    "INFO": "\U0001f535",       # Blue circle
    "WARNING": "\U0001f7e0",    # Orange circle
    "CRITICAL": "\U0001f534",   # Red circle
}


# ── Proactive Monitor ─────────────────────────────────────────────────

def select_severe_cards(groups: dict, cap: int) -> tuple:
    """(cards to send, symbols only named in the overflow line).

    Pure, and module-level, so a test can drive it. The first version of this
    lived inline and its only test was a source scan — which duly passed
    against a mutation that made the overflow branch unreachable, because the
    string it grepped for was still sitting in the dead code.

    Most severe first: the cap must never be able to drop the worst condition
    of the pass.
    """
    ordered = sorted(groups.items(),
                     key=lambda kv: -max(float(a.severity) for a in kv[1]))
    shown, hidden = ordered[:cap], ordered[cap:]
    spill = sorted({str(a.symbol) for _k, g in hidden for a in g})
    return shown, spill


def apply_hourly_budget(shown: list, spill: list, sent_at: list,
                        now: float, per_hour: int, window: float) -> tuple:
    """Trim `shown` to what an hourly budget still allows.

    Returns `(shown, spill, sent_at)` — the cards to send, the spill list with
    anything demoted appended, and the pruned send-time list to persist.

    PURE, AND MODULE-LEVEL, for the reason stated on `select_severe_cards`
    directly above: the inline version of that helper was covered only by a
    source scan, which passed against a mutation that made its overflow branch
    unreachable. A rate limiter is exactly the kind of code where the
    interesting cases — budget exactly exhausted, window boundary, empty
    history — never occur in a manual test and never occur in production until
    the day they matter.

    THE DEMOTED CARDS ARE NAMED, NOT DROPPED. A budget that silently swallowed
    the ninth severe anomaly of the hour would be the flood traded for a worse
    defect: an operator reading a quiet channel and concluding the market is
    quiet. Over budget, a card stops being a notification and becomes a name in
    the overflow line, which is the same treatment the per-tick cap already
    gives and for the same reason.
    """
    fresh = [t for t in sent_at if now - t < window]
    room = max(0, per_hour - len(fresh))
    if room >= len(shown):
        return shown, spill, fresh + [now] * len(shown)
    kept, demoted = shown[:room], shown[room:]
    extra = {str(a.symbol) for _k, g in demoted for a in g}
    return kept, sorted(set(spill) | extra), fresh + [now] * len(kept)


def alert_trip_text(row: dict) -> str:
    """The Telegram message for one tripped alert: the website's own title and
    body (the sentence the push carried), escaped for Telegram's HTML parser.
    A row with neither is still a trip, and says so rather than sending an
    empty message."""
    title = _html.escape(str(row.get("title") or "").strip())
    body = _html.escape(str(row.get("body") or "").strip())
    if not title and not body:
        return "\u23f0 A price alert of yours tripped, and its words did not travel with it."
    return f"<b>{title}</b>\n{body}" if title and body else (title or body)


def _pos_asset(pos) -> str:
    """The symbol a position row names: a paper Position's ``asset``, a
    LivePosition's ``symbol`` (the bot's spot spelling, which is how the WS
    feed keys its prices)."""
    return str(getattr(pos, "asset", None) or getattr(pos, "symbol", "") or "")


def _pos_side(pos) -> str:
    """``LONG``/``SHORT``: a paper Position's direction is an enum, a
    LivePosition's a string."""
    d = getattr(pos, "direction", "")
    return str(getattr(d, "value", d) or "").upper()


#: How many rows a digest names before it counts the rest.
BOOK_NAMES_SHOWN = 6


def _book_names(rows: list) -> str:
    """``BTC LONG, ETH SHORT`` for a digest line, escaped, naming at most
    ``BOOK_NAMES_SHOWN`` rows and counting the rest: a bounded list printed
    without its total reads as the total."""
    bits = []
    for p in rows[:BOOK_NAMES_SHOWN]:
        sym = _pos_asset(p).replace("/USDT", "").replace(":USDT", "")
        bits.append(f"{sym} {_pos_side(p)}")
    more = len(rows) - len(bits)
    return _html.escape(", ".join(bits)) + (f" and {more} more" if more > 0 else "")


def _signal_buttons(idea) -> tuple:
    """``(buttons, door_sentence)`` for an engine idea's NEW SIGNAL card.

    The buttons are the signal image's own (`alerts_monitor._signal_card_fn`),
    with its owner tag: the configured operator chat(s). The callback handler
    refuses anyone else (`_callback_owner_ok`), so a watcher who is not the
    operator is shown the button and cannot take the operator's trade with it.
    With no operator chat configured there is no owner to tag and a button
    with an empty tag is refused anyway, so there is no button and the card
    names no door.
    """
    raw = str(getattr(CONFIG.telegram, "chat_id", "") or "")
    owner = ",".join(p.strip() for p in raw.split(",") if p.strip())
    if not owner or not getattr(idea, "id", None):
        return None, ""
    return ([("✅ Take it", f"confirm:{idea.id}:{owner}"),
             ("Skip", f"reject:{idea.id}:{owner}")],
            "\n\U0001f449 Operator: tap ✅ Take it below to approve it")


def _llm_decides() -> bool:
    """Whether the model's thesis decides a trade (`AnalyzerConfig.llm_decides`).

    A config without the field is read as the shipped default, off."""
    return bool(getattr(CONFIG.analyzer, "llm_decides", False))


def _llm_offline_head() -> str:
    if _llm_decides():
        return "\U0001f6a8 <b>LLM BRAIN OFFLINE — RUNNING ON RULES</b>"
    return "\U0001f6a8 <b>LLM OFFLINE — THE MODEL'S READ IS PAUSED</b>"


def _llm_offline_effect() -> str:
    """What an outage changes, which depends on who decides a trade.

    The card said "rule engine only — no AI thesis, weaker signals" in both
    cases. With LLM_DECIDES off (the default since 11 October) the rule engine
    already decides every trade, so an outage changes no decision; "weaker"
    was never measured either way.
    """
    if _llm_decides():
        return ("The bot is still scanning and trading, with the "
                "<b>rule engine</b> deciding in the model's place until a "
                "provider answers.")
    return ("<b>Trading is unchanged</b>: the rule engine decides every trade "
            "(LLM_DECIDES is off). What stops is the model's read beside each "
            "call and the calibration rows that measure it.")


def _llm_restored_effect() -> str:
    if _llm_decides():
        return "The model's thesis decides trades again."
    return "The model's read beside each call resumes."


class ProactiveMonitor:
    """Background monitor that generates alerts from engine state.

    Usage:
        monitor = ProactiveMonitor(engine)
        asyncio.create_task(monitor.run(send_fn))

    The send_fn is an async callable(chat_id: str, text: str) -> None
    that sends a Telegram message. The monitor calls it for each alert.
    """

    # How often to check (seconds)
    CHECK_INTERVAL = 30
    # A check that has raised on this many CONSECUTIVE ticks pages the admin.
    # Three, not one: a single transient (a lock held across a restart, one
    # exchange hiccup) is not an outage. At 30s ticks this is 90 seconds.
    CHECK_DOWN_ALERT_AFTER = 3
    # How often a still-failing check is re-logged at WARNING. The first
    # failure logs at once, with its traceback; the rest would be one line
    # per tick for as long as it stays broken.
    CHECK_FAILURE_RELOG_S = 600.0

    # Deduplication cooldown (don't re-alert same event within this window)
    DEDUP_COOLDOWN = 300  # 5 minutes

    # ANOMALIES ARE STANDING CONDITIONS, NOT EVENTS, and the 5-minute cooldown
    # treats them as events. A spread that stays widened for an hour re-pages
    # twelve times PER SYMBOL under DEDUP_COOLDOWN, saying nothing new each
    # time. Observed live alongside the missing type-clustering: the two
    # compound, so a single market-wide liquidity event produced dozens of
    # near-identical messages.
    #
    # An operator who is being told the same thing every five minutes stops
    # reading, and the next alert — the one that IS new — arrives into that
    # habit. Suppression here is not about noise, it is about keeping the
    # channel worth reading.
    #
    # Escalation still pages immediately: the suppression is keyed on the
    # severity TIER, so 0.2 -> 0.9 breaks through at once. Only a condition
    # that is both persisting AND unchanged waits.
    BLACK_SWAN_REPEAT = 1800  # 30 minutes for an unchanged, ongoing anomaly

    # SEVERE USED TO BE EXEMPT, AND "EXEMPT" TURNED OUT TO MEAN "METRONOME".
    # `_bs_is_news` returned True unconditionally at tier 2, on the reasoning
    # that the one page which must always arrive must never be held. It does
    # always arrive — and then arrives again on every DEDUP_COOLDOWN for as
    # long as the condition lasts. Observed live: a spread stuck at 12.9x
    # baseline re-paging beside a second one at 7.9x, thirty-three seconds
    # apart, saying exactly what the previous pair said.
    #
    # A standing condition is not news the ninth time either, whatever its
    # severity, and the operator who stops reading a severe alert is the exact
    # failure the exemption was meant to prevent. The FIRST sighting is still
    # immediate and unconditional, and so is any escalation into this tier;
    # only the unchanged repeat waits, and it waits half as long as a mild one.
    BLACK_SWAN_SEVERE_REPEAT = 900  # 15 minutes for an unchanged severe anomaly

    #: Severe anomaly CARDS per tick. Each is a distinct first-sighting and is
    #: individually correct; the flood is their number. The rest are named in
    #: one trailing line rather than dropped in silence.
    _SEVERE_CARDS_PER_TICK = 3

    # A PER-TICK CAP BOUNDS THE WIDTH OF A BURST AND NOT ITS RATE.
    #
    # Everything above suppresses a REPEAT: same key, unchanged tier, inside a
    # window. None of it touches a stream of genuinely NEW keys, and that is
    # what a market-wide event produces — every fresh `(type, symbol)` pair is a
    # first sighting, correctly exempt from every filter here, and pages at
    # once. With CHECK_INTERVAL at 30s and three cards a tick, the ceiling was
    # 360 severe cards an hour. Each one individually justified; the operator
    # still stops reading.
    #
    # So the tick cap gets an hourly budget behind it. Over budget, a card
    # becomes an entry in the overflow line instead of a message — the
    # information survives, the notification does not. The overflow line is
    # itself dedup-keyed and rate-limited, so the worst hour is now a handful of
    # messages rather than hundreds.
    #
    # Deliberately NOT exempting escalations. Tier only rises, so "escalation
    # bypasses the budget" is unbounded in exactly the scenario the budget
    # exists for: a market-wide move escalates dozens of conditions at once.
    # Escalations sort to the front and spend the budget first, which is the
    # bounded version of the same priority.
    # SIX, AND THE ORDERING FIX IS WHAT MAKES THE NUMBER MEAN ANYTHING.
    # Until the charge moved past the news filter this allowance was spent in
    # four minutes by one standing condition, so no value of it governed what
    # an operator saw — a smaller one simply locked out new conditions sooner.
    #
    # Charged at send, the arithmetic is legible. BLACK_SWAN_SEVERE_REPEAT
    # (900s) caps ONE unchanged condition at 4 cards an hour, so this budget
    # is denominated in conditions: 8 was two of them, 6 is one persisting
    # condition plus two new ones, and 4 would be exactly one — a single
    # standing anomaly starving every other symbol for the rest of the hour,
    # which is the failure mode just removed. Six is the smallest value that
    # still leaves room behind a persisting condition.
    #
    # It bounds DISTINCT conditions, not noise from one: persistence is the
    # repeat window's job. If a night is still loud with this at 6, the lever
    # is BLACK_SWAN_SEVERE_REPEAT, not this.
    #: Read from the env so an operator can widen it without patching this
    #: file. A bot box carrying a 3,349-line override to change one integer
    #: is a file that will drift, and it did — it fell three methods behind
    #: main and crashed on a method the override had deleted.
    _SEVERE_CARDS_PER_HOUR = int(os.getenv("SEVERE_CARDS_PER_HOUR", "6") or 6)
    _SEVERE_BUDGET_WINDOW = 3600

    def __init__(self, engine) -> None:
        self.engine = engine
        self._enabled_chats: Set[str] = set()   # Chat IDs with /watch on
        # NOTE: the persisted watch list is loaded (and the operator auto-
        # enrolled) by hydrate(), called from start_monitor — NOT here — so a
        # bare ProactiveMonitor(engine) in tests stays empty and deterministic.
        self._running = False
        # Own-loop heartbeat for the engine's reciprocal liveness watch.
        # None (NOT 0.0) sentinel — see the monotonic-epoch trap note below:
        # a fresh process has monotonic near zero, so a 0.0 "never ran" would
        # read as recent and suppress the very alarm this exists to raise.
        self.last_loop_ts: float | None = None
        # Edge-trigger state for the engine-tick stall watch.
        self._tick_stale_alerted = False
        # The _last_tick_started_ts a stall was alerted for. Re-arming keys on
        # this MOVING, not on the predicate momentarily reading healthy.
        self._tick_stale_alerted_for = None
        self._dedup_cache: dict[str, float] = {}  # dedup_key -> last_alert_time
        # The channel's advisory budget: send times inside the window, and how
        # many advisories it has held back since the last message went out.
        # Both also created on demand by their readers, because tests build
        # the monitor with __new__ -- the same reason `_check_failures` is.
        self._channel_sent_at: list[float] = []
        self._held_back: int = 0
        # Per-check failure accounting for _check_all: name -> record. A
        # check that raised on the last pass is "down" until it returns
        # normally. Also created on demand by _failure_records(), because
        # tests build the monitor with __new__ -- a legitimate pattern here.
        self._check_failures: dict[str, dict] = {}
        # dedup_key -> (last_alert_time, severity_tier) for anomalies only, so
        # a standing condition is not re-announced while it is unchanged.
        self._bs_last: dict[str, tuple[float, int]] = {}

        # State tracking for change detection
        self._last_regime: dict[str, str] = {}    # symbol -> last known regime
        # The last circuit-breaker state this monitor SAW. None until the
        # first pass: a breaker found open then was tripped before this
        # process started, and the card says so rather than announcing a
        # fresh trip at boot time (it did, "Triggered At: <boot>", on every
        # restart with the breaker persisted open).
        self._last_cb_state: Optional[bool] = None
        self._last_state: str = ""                 # last engine FSM state
        # Insertion-ORDERED (dict, not set) so the oldest really is the one
        # evicted — see _remember_once. Membership tests are unchanged.
        self._alerted_signals: dict = {}           # signal IDs already alerted
        # News stand-down PUSH: each fresh high-impact headline on a held asset
        # alerts EXACTLY once (the headline stays "fresh" for ~1h, so the generic
        # 5-min dedup would re-fire ~12×; this set is the once-only guard).
        self._news_alerted: dict = {}
        # Early-warning state (Tier 1a hardening): track the highest drawdown
        # tier already alerted (re-arms only after recovery), WS/health/balance
        # and warning-rate breaker last-states so each transition alerts once.
        self._last_dd_tier: int = 0                # 0=none, 50/75/85 = pct-of-limit tier
        self._last_ws_ok: bool = True              # last WS-connected state (live)
        self._ws_down_since: float = 0.0           # monotonic ts WS first seen down
        self._last_warn_rate: bool = False         # last warning-rate-breaker state
        self._last_tick_degraded: bool = False     # last tick-failure alert state
        self._scan_timeout_alerted_at: int | None = None
        # Last result of the public-gateway probe: the path the WEBSITE uses
        # to reach this bot. None until the first probe runs.
        self._gw_probe: dict | None = None
        self._gw_probe_at: float = 0.0
        # Same shape for the self-hosted LLM origin — see _probe_llm_endpoint.
        self._llm_probe: dict | None = None
        self._llm_probe_at: float = 0.0
        # The STATE last paged, not a bool: unreachable -> forbidden is a
        # different fault with a different fix, and must re-page rather
        # than be swallowed as 'already told them'. Same as _gw_alerted_state.
        self._llm_alerted_state: str = ""
        self._gw_alerted_state: str | None = None
        self._last_llm_degraded: bool = False       # last LLM-brain-offline state
        # Strangle watchdog: rolling (wall_ts, evaluated, approved, fails_by_gate)
        # snapshots of the risk engine's cumulative counters, plus our own
        # last-alert time (the condition PERSISTS, so the generic 5-min dedup
        # would spam — this re-alerts at most once per window).
        self._strangle_snaps: deque = deque()
        self._last_strangle_alert: float = 0.0
        # Learning readiness: last known per-component state, so a component
        # BECOMING ready alerts exactly once (not every tick it stays ready).
        self._readiness_states: dict[str, str] = {}
        self._readiness_next_check: float = 0.0
        # The assessment in flight on a worker thread, and the one it handed
        # back for the next pass to read (see `_check_learning_readiness`).
        self._readiness_job: Optional[asyncio.Task] = None
        self._readiness_result: Optional[dict] = None
        # Idle-cash nudge: when free margin sits stakeable for hours, propose
        # /stake with a confirm button (once per cooldown, re-arms on spend).
        self._idle_since: float = 0.0        # monotonic ts idle threshold first met
        self._last_idle_nudge: float = 0.0   # monotonic ts of the last nudge sent
        # Daily digest: morning plan + evening wrap, sent once per UTC day each.
        self._digest_sent: dict[str, str] = {}   # kind -> "YYYY-MM-DD" last sent
        # Funding-arb paper tracker: hourly background snapshot + per-coin
        # per-day big-spread alert dedup. The send_fn is captured by run()
        # so the background task can dispatch outside the check cycle.
        self._last_arb_snapshot: float = 0.0
        self._arb_alerted: set = set()
        self._arb_send_fn = None
        # The website's tripped price alerts, delivered here: a DM function
        # that RAISES on failure (so an ack can say sent or failed), the ids
        # sent whose ack did not land (so a row the website still lists is
        # not sent twice), and the last poll time (one poll a minute).
        self._dm_fn = None
        self._delivered_trip_ids: deque = deque(maxlen=500)
        self._last_trip_poll: float = 0.0
        # Web reports push: hourly funding/arb/parity/yield payload to the
        # website so the dashboard reaches parity with the Telegram reports.
        self._last_reports_push: float = 0.0
        # Optional async callback(chat_id, idea) -> None to push a setup chart
        # alongside a signal alert. Set via set_chart_fn(); never required.
        self._chart_fn: Optional[Callable] = None
        # Decides who is an admin, for audience="admin" alerts. Injected via
        # set_admin_fn() so this module keeps importing no telegram.
        self._admin_fn: Optional[Callable] = None
        # Puts a DELIVERED alert into that chat's own transcript, so the model
        # can be asked about it. Injected for the same reason `_admin_fn` is:
        # this module imports neither the conversation store nor the user
        # store, and whether a chat may HAVE a transcript is an admission
        # question only the handler can answer. Unset, nothing is recorded,
        # which is exactly what every build before this one did.
        self._record_fn: Optional[Callable] = None
        # Tells the website how a message that carries v2.1 receipts went:
        # callback(receipt_keys, [(landed, what Telegram answered), ...]),
        # one pair per chat it was sent to. Unset, nothing is reported.
        self._delivery_fn: Optional[Callable] = None

    def set_delivery_fn(self, delivery_fn) -> None:
        """Register the delivery hook for messages that carry v2.1 receipts
        (``bot/core/v21_receipts.py`` ``report_delivery``). It must not block:
        it is called after the sends, inside the monitor's pass."""
        self._delivery_fn = delivery_fn

    def set_record_fn(self, record_fn) -> None:
        """Register a callback(chat_id, kind, text) that records one DELIVERED
        alert in that chat's transcript.

        THE ALERT LOOP IS THE DOOR THAT SPEAKS FIRST, and it was the last one
        with no record: a slash command, a tapped button and a routed sentence
        each answer something the user did, and here nobody did anything, so
        there is no turn to hang the record on. "What was that about?" then
        reached a model with nothing in its history.
        """
        self._record_fn = record_fn

    def set_signal_prefs(self, prefs) -> None:
        """Register the per-source Telegram switches (``bot/core/signal_prefs.py``).

        Read by ``_recipients_for`` for a PUBLIC alert whose type a registered
        signal source owns (``config/signal_sources.json``): a chat whose
        linked account switched that source off is left out. Nothing else is
        narrowed, and a cache with nothing readable narrows nothing.
        """
        self._signal_prefs = prefs

    def set_signal_event_fn(self, event_fn) -> None:
        """Register a callback(source, key, title, at_iso) that hands a public
        signal to the website for signal email. Called once per dispatch of a
        registered source's public alert, with its title and never its body;
        a failure is logged by class and never stops the send."""
        self._signal_event_fn = event_fn

    def _signal_source(self, alert: Alert) -> Optional[str]:
        """The registered source of a PUBLIC alert, or None (not a signal, or
        not public: an admin alert or one person's own)."""
        if alert.user_id or alert.audience == "admin":
            return None
        from bot.core.signal_registry import source_for
        return source_for(alert.alert_type)

    def set_chart_fn(self, chart_fn) -> None:
        """Register an async callback(chat_id, idea) that pushes a setup chart
        for signal alerts. Optional — alerts work fine without it."""
        self._chart_fn = chart_fn

    def set_dm_fn(self, dm_fn) -> None:
        """Register an async callback(chat_id, text) that sends ONE message to
        ONE chat and RAISES when it could not, as the alert sender does,
        because here the answer is acked back to the website and "sent" has
        to mean sent. Unset, the delivery stage reads nothing."""
        self._dm_fn = dm_fn

    TRIP_POLL_INTERVAL = 60.0

    async def _deliver_web_alert_trips(self) -> None:
        """Deliver the website's tripped price alerts to linked Telegram accounts.

        The website holds the tripwires and evaluates them; when one trips it
        writes a row the bot reads here and stamps back. Three outcomes per
        row, each acked in its own words: sent; failed, with the exception's
        class name and never its text (a person who blocked the bot must not
        make the same trip retry forever, and a driver message can carry a
        token); and, when no DM function is wired, nothing read at all. An
        unreadable queue (None) sends nothing and acks nothing — "no trips"
        and "could not ask" are different facts. An ack that did not land
        keeps the sent ids here, so a row the website still lists is acked
        again rather than sent again; the memory is bounded.
        """
        if self._dm_fn is None:
            return
        now = time.monotonic()
        if now - self._last_trip_poll < self.TRIP_POLL_INTERVAL:
            return
        self._last_trip_poll = now
        from bot.utils.web_data_pull import ack_alert_trips, fetch_alert_trips
        rows = await asyncio.to_thread(fetch_alert_trips)
        if rows is None:
            return
        acks: list = []
        for row in rows:
            try:
                trip_id = int(row.get("id"))
            except (TypeError, ValueError):
                continue
            if trip_id in self._delivered_trip_ids:
                acks.append({"id": trip_id, "ok": True})
                continue
            chat = str(row.get("telegram_id") or "").strip()
            if not chat:
                acks.append({"id": trip_id, "ok": False, "error": "no telegram id"})
                continue
            _text = alert_trip_text(row)
            try:
                await self._dm_fn(chat, _text)
            except Exception as exc:
                acks.append({"id": trip_id, "ok": False, "error": type(exc).__name__})
                continue
            # THE THIRD UNPROMPTED SENDER, and the sweep for it is why this
            # line is here: `_dispatch` and the event hooks were the two the
            # slice started from, and a trip delivered here is as unprompted
            # as either - the user armed a tripwire on the website and is
            # being told, in this chat, that it fired. `_dm_fn` RAISES where
            # the alert sender swallows, so reaching this line is a delivery.
            _record = getattr(self, "_record_fn", None)
            if _record is not None:
                try:
                    _record(chat, "PRICE_ALERT", _text)
                except Exception as rexc:  # noqa: BLE001 - best-effort
                    logger.debug("alert transcript record skipped for "
                                 "%s: %s", chat, rexc)
            self._delivered_trip_ids.append(trip_id)
            acks.append({"id": trip_id, "ok": True})
        if acks and await asyncio.to_thread(ack_alert_trips, acks):
            landed = {a["id"] for a in acks}
            kept = [i for i in self._delivered_trip_ids if i not in landed]
            self._delivered_trip_ids.clear()
            self._delivered_trip_ids.extend(kept)

    def set_anomaly_prefs_fn(self, prefs_fn) -> None:
        """Inject the operator's anomaly dials, the way `set_admin_fn` injects
        the role check — so this module keeps importing neither telegram nor
        the user store.

        Unset is not an error: the module defaults apply, which are the quiet
        ones. A monitor wired without this still behaves the way an operator
        who never touched the setting expects.
        """
        self._anomaly_prefs_fn = prefs_fn

    def _anomaly_dials(self) -> dict:
        """`{"scope", "interval", "budget"}`, defaults when nothing is wired
        or the read fails. A fault must not widen anything: every default IS
        the narrow one, so falling back to it can only ever send less."""
        from bot.core.anomaly_scope import DEFAULT_BUDGET_PER_HOUR, DEFAULT_INTERVAL_SEC, SCOPE_HELD

        quiet = {"scope": SCOPE_HELD, "interval": DEFAULT_INTERVAL_SEC,
                 "budget": DEFAULT_BUDGET_PER_HOUR}
        fn = getattr(self, "_anomaly_prefs_fn", None)
        if fn is None:
            return quiet
        try:
            got = fn() or {}
            return {"scope": got.get("scope") or SCOPE_HELD,
                    "interval": int(got.get("interval") or DEFAULT_INTERVAL_SEC),
                    "budget": int(got.get("budget") or DEFAULT_BUDGET_PER_HOUR)}
        except Exception as exc:
            logger.debug("anomaly prefs read failed: %s", exc)
            return quiet

    def set_admin_fn(self, admin_fn) -> None:
        """Register ``callable(chat_id) -> bool`` deciding who is an admin.

        INJECTED rather than imported, for the reason this module imports no
        telegram: the one definition of "who is an admin" lives in
        ``TelegramHandler._is_admin_id`` (user-store role OR
        ``ADMIN_TELEGRAM_IDS``), and a second copy here is exactly the kind
        that drifts silently and grants or denies more than intended.

        Optional. When it is absent, ``_admin_recipients`` falls back to the
        CONFIGURED operator chats rather than guessing — see there.
        """
        self._admin_fn = admin_fn

    def enable_chat(self, chat_id: str) -> bool:
        """Enable proactive alerts for a chat. True when the change was
        written to the saved watch list; False when it holds in memory only
        (see `_save_enabled_chats`)."""
        self._enabled_chats.add(str(chat_id))
        saved = self._save_enabled_chats()
        audit(system_log, "Proactive alerts enabled for a chat",
              action="watch_on", data={"chat_id": chat_id, "saved": saved})
        return saved

    def disable_chat(self, chat_id: str) -> bool:
        """Disable proactive alerts for a chat. True when written, as for
        `enable_chat`."""
        self._enabled_chats.discard(str(chat_id))
        saved = self._save_enabled_chats()
        audit(system_log, "Proactive alerts disabled for a chat",
              action="watch_off", data={"chat_id": chat_id, "saved": saved})
        return saved

    # ── Watch-list persistence + admin auto-enroll ────────────────
    # The watch list was in-memory only, so every restart silenced CRITICAL
    # safety alerts until someone re-ran /watch on. Persist it and, on a fresh
    # deploy with an empty list, auto-enroll the operator so alerts flow by
    # default. All best-effort / fail-open — a persistence hiccup must never
    # break the monitor.

    def hydrate(self) -> None:
        """Load the persisted watch list and auto-enroll the operator if empty.

        Called once at startup (start_monitor). Kept out of __init__ so a bare
        monitor constructed in tests is deterministically empty.
        """
        self._load_enabled_chats()
        self._maybe_auto_enroll_admin()

    def _watch_state_path(self) -> str:
        try:
            from bot.config import CONFIG
            return str(state_path(CONFIG.proactive_watch_state_file))
        except Exception:
            return str(state_path("data/proactive_watch.json"))

    @property
    def watch_list_unreadable(self) -> bool:
        """True when the saved watch list existed at startup and could not be
        read, so the set in memory is not the list and nothing is written over
        the file this run."""
        return self._watch_read_failed

    #: True when the saved watch list was there and could not be read. AN
    #: UNREADABLE LIST IS NOT AN EMPTY ONE: the load used to swallow the
    #: failure at DEBUG and leave the set empty, so every chat that had run
    #: /watch on stopped getting alerts, the operator was not auto-enrolled
    #: (a file existed), and the next /watch on saved that one chat over the
    #: file, erasing everybody else for good.
    _watch_read_failed: bool = False

    def _load_enabled_chats(self) -> None:
        import json
        import os
        path = self._watch_state_path()
        # Whether a state file already exists distinguishes a FRESH deploy (no
        # file -> auto-enroll the operator) from an operator who explicitly
        # emptied the list (file present but empty -> respect their choice, do
        # NOT re-enroll on every restart).
        self._watch_state_existed = os.path.exists(path)
        if not self._watch_state_existed:
            return
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            chats = data.get("enabled_chats") if isinstance(data, dict) else data
            if not isinstance(chats, list):
                # Not the shape this module writes: a list nobody can read,
                # never an empty one.
                raise ValueError("no list of chats in the file")
            self._enabled_chats = {str(c) for c in chats if c not in (None, "")}
        except Exception as exc:
            self._watch_read_failed = True
            audit(system_log,
                  f"PROACTIVE WATCH LIST UNREADABLE ({type(exc).__name__}): "
                  f"{os.path.basename(path)} could not be read, so who was "
                  f"watching is unknown. The file is left as it was and will "
                  f"not be written over this run; /watch changes hold until "
                  f"restart.",
                  action="watch_load", result="UNREADABLE", level=logging.ERROR,
                  data={"error": type(exc).__name__})

    def _save_enabled_chats(self) -> bool:
        """Write the watch list. True when the write landed.

        Not while the saved list could not be read: writing this process's
        set over it would erase every chat the file named, and the set is not
        the list -- it is whatever this process added since. The change holds
        in memory until restart and the file stays as it was.
        """
        if self._watch_read_failed:
            logger.warning("proactive watch list NOT written: the saved list could "
                           "not be read at startup and is left as it was")
            return False
        path = self._watch_state_path()
        try:
            atomic_write_json(
                path, {"enabled_chats": sorted(self._enabled_chats)},
                indent=None)
            return True
        except Exception as exc:
            logger.warning("proactive watch-list save failed: %s", exc)
            return False

    def _maybe_auto_enroll_admin(self) -> None:
        """When nobody is watching on a FRESH deploy, enroll the operator chat
        so CRITICAL safety alerts still reach them. Bounded: only fires when no
        state file existed yet (never when the operator explicitly emptied the
        list) and only if TELEGRAM_CHAT_ID is configured."""
        if self._enabled_chats:
            return
        # Operator has interacted before (file present) — respect their empty
        # list instead of re-enrolling every restart. Unless the file could
        # not be READ: then nobody knows who was watching, and the operator is
        # enrolled for this process so CRITICAL alerts reach someone. The save
        # below refuses while the read failed, so this is not written over it.
        if getattr(self, "_watch_state_existed", False) and not self._watch_read_failed:
            return
        try:
            from bot.config import CONFIG
            if not CONFIG.proactive_auto_enroll_admin:
                return
            admin = str(CONFIG.telegram.chat_id or "").strip()
            if admin:
                self._enabled_chats.add(admin)
                saved = self._save_enabled_chats()
                why = ("empty watch list on startup" if saved else
                       "the saved watch list could not be read; this run only")
                audit(system_log,
                      f"Proactive alerts auto-enrolled operator chat {admin} ({why})",
                      action="watch_auto_enroll", data={"chat_id": admin, "saved": saved})
        except Exception as exc:
            logger.debug("proactive admin auto-enroll skipped: %s", exc)

    def is_enabled(self, chat_id: str) -> bool:
        return chat_id in self._enabled_chats

    @property
    def enabled_chat_count(self) -> int:
        return len(self._enabled_chats)

    async def run(self, send_fn) -> None:
        """Main monitor loop. Runs until stopped."""
        self._running = True
        self._arb_send_fn = send_fn
        logger.info("Proactive monitor started")

        while self._running:
            self.last_loop_ts = time.monotonic()
            try:
                # Keep the shared news radar fresh so the stand-down PUSH check
                # (below, in _check_all) sees current headlines. Throttled + never
                # raises; the only network I/O in the loop. Each stage is
                # isolated anyway: a probe that did raise would otherwise stop
                # _check_all from running at all, which is the defect
                # _check_all's docstring describes, one line earlier.
                for _stage in (self._refresh_news_radar,
                               self._probe_public_gateway,
                               self._probe_llm_endpoint,
                               self._deliver_web_alert_trips):
                    try:
                        await _stage()
                    except Exception as exc:
                        system_log.warning(
                            "Monitor stage %s failed: %s",
                            getattr(_stage, "__name__", _stage), exc)
                alerts = self._check_all()
                for alert in alerts:
                    # One alert that cannot be dispatched must not skip the
                    # rest of the pass; it is retried next tick, unmarked.
                    try:
                        if self._should_send(alert):
                            await self._dispatch(alert, send_fn)
                            self._mark_sent(alert)
                    except Exception as exc:
                        system_log.warning(
                            "Monitor: dispatch of %s failed: %s",
                            alert.alert_type, exc)
            except Exception as exc:
                # With every stage and check isolated above, nothing routine
                # lands here. WARNING with the traceback, not debug: the debug
                # line this replaced hid a total alert outage for as long as
                # one check kept raising.
                system_log.warning("Monitor loop pass failed: %s", exc, exc_info=True)

            await asyncio.sleep(self.CHECK_INTERVAL)

    def stop(self) -> None:
        self._running = False

    # ── Alert generation ──────────────────────────────────────────

    def _check_all(self) -> list[Alert]:
        """Run all alert checks and return any triggered alerts.

        EVERY CHECK IS ISOLATED. This was thirty bare calls in a row, and the
        loop's caller swallowed the exception at debug level. One check that
        raised -- every tick, for whatever reason -- ended the pass at that
        line: the alerts the checks before it had already built went out with
        the exception, the checks after it never ran, and the loop had stamped
        its heartbeat first, so the engine's liveness watch read a healthy
        monitor. A KeyError in one check was total silence from the circuit
        breaker, the halt notice, SL/TP proximity and the unprotected-position
        sweep alike, on a channel that looked calm because nothing could reach
        it. Two tests in tests/test_anomaly_alert_volume.py describe exactly
        this and fixed it for one check; this is the composite case from
        CLAUDE.md's table and the strategy is OMIT: a broken check leaves
        itself out, is counted, is logged at WARNING, and after
        CHECK_DOWN_ALERT_AFTER consecutive ticks says so through the same
        channel its own alerts would have used. /status shows the count.

        The method names stay literal in this body on purpose: tests grep this
        function's source for a check being REGISTERED, and a check that is
        written but never listed here is the same defect one level up.
        """
        checks = (
            ("circuit_breaker", self._check_circuit_breaker),
            ("drawdown_tiers", self._check_drawdown_tiers),
            ("tick_failures", self._check_tick_failures),
            ("scan_timeouts", self._check_scan_timeouts),
            ("public_gateway", self._check_public_gateway),
            ("llm_endpoint", self._check_llm_endpoint),
            ("engine_tick_stale", self._check_engine_tick_stale),
            ("warning_rate_breaker", self._check_warning_rate_breaker),
            ("llm_degraded", self._check_llm_degraded),
            ("ws_health", self._check_ws_health),
            ("stale_balance", self._check_stale_balance),
            ("macro_calendar_stale", self._check_macro_calendar_stale),
            ("news_standdown", self._check_news_standdown),
            ("unprotected_positions", self._check_unprotected_positions),
            ("slippage", self._check_slippage),
            ("volume_spikes", self._check_volume_spikes),
            ("black_swan", self._check_black_swan),
            ("state_changes", self._check_state_changes),
            ("trade_signals", self._check_trade_signals),
            ("v21_flips", self._check_v21_flips),
            ("sl_tp_proximity", self._check_sl_tp_proximity),
            ("time_stops", self._check_time_stops),
            ("signal_strangle", self._check_signal_strangle),
            ("learning_readiness", self._check_learning_readiness),
            ("new_listings", self._check_new_listings),
            ("self_audit", self._check_self_audit),
            ("idle_cash", self._check_idle_cash),
            ("daily_digest", self._check_daily_digest),
            ("parity_digest", self._check_parity_digest),
            ("arb_tracker", self._check_arb_tracker),
            ("reports_push", self._check_reports_push),
        )
        alerts: list[Alert] = []
        for name, fn in checks:
            alerts.extend(self._run_check(name, fn))
        alerts.extend(self._failure_alerts())
        return alerts

    # ── Per-check isolation ───────────────────────────────────────

    def _failure_records(self) -> dict:
        rec = getattr(self, "_check_failures", None)
        if rec is None:
            rec = self._check_failures = {}
        return rec

    def _run_check(self, name: str, fn: Callable) -> list:
        """One check, isolated: its alerts on success, [] and a record on
        failure. Recovery after a paged outage rides back on the same return
        as an INFO alert, so the operator hears both ends of it."""
        records = self._failure_records()
        try:
            out = fn()
        except Exception as exc:  # noqa: BLE001 -- isolating is the point
            now = time.monotonic()
            rec = records.get(name)
            if rec is None:
                rec = records[name] = {"count": 0, "since": now, "last_error": "",
                                       "last_logged": None, "alerted": False}
            rec["count"] += 1
            rec["last_error"] = f"{type(exc).__name__}: {exc}"[:200]
            if (rec["last_logged"] is None
                    or now - rec["last_logged"] >= self.CHECK_FAILURE_RELOG_S):
                rec["last_logged"] = now
                system_log.warning(
                    "Monitor check %s failed (%d consecutive): %s -- its alerts "
                    "are DOWN until it recovers; every other check still runs",
                    name, rec["count"], rec["last_error"],
                    exc_info=rec["count"] == 1)
            return []
        alerts = list(out or [])
        rec = records.pop(name, None)
        if rec is not None:
            system_log.info("Monitor check %s recovered after %d failing tick(s)",
                            name, rec["count"])
            if rec.get("alerted"):
                alerts.append(Alert(
                    alert_type="MONITOR_CHECK_UP", severity="INFO",
                    title=f"Monitor check recovered: {name}",
                    body=(f"\u2705 <b>MONITOR CHECK RECOVERED: {name}</b>\n"
                          f"Back after <code>{rec['count']}</code> failing "
                          "tick(s) -- its alerts are live again."),
                    dedup_key=f"monitor_check_up_{name}", audience="admin"))
        return alerts

    def _failure_alerts(self) -> list[Alert]:
        """Page once per outage, when a check has been down long enough."""
        alerts: list[Alert] = []
        now = time.monotonic()
        for name, rec in self._failure_records().items():
            if rec["count"] < self.CHECK_DOWN_ALERT_AFTER or rec.get("alerted"):
                continue
            rec["alerted"] = True
            alerts.append(Alert(
                alert_type="MONITOR_CHECK_DOWN", severity="CRITICAL",
                title=f"Monitor check down: {name}",
                body=(f"\U0001f6a8 <b>MONITOR CHECK DOWN: {name}</b>\n"
                      "\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500"
                      "\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\n"
                      f"- Failed <code>{rec['count']}</code> ticks in a row "
                      f"({now - rec['since']:.0f}s)\n"
                      f"- Last error: <code>{_html.escape(rec['last_error'])}</code>\n\n"
                      "Every alert this check produces is NOT being raised while "
                      "trading continues. The other checks still run. This pages "
                      "once per outage and says when it recovers.\n"
                      "\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500"
                      "\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\n"
                      "\U0001f449 /status \u2014 shows which checks are down\n"
                      "\U0001f449 /health \u2014 system vitals"),
                dedup_key=f"monitor_check_down_{name}", audience="admin"))
        return alerts

    def check_failures(self) -> dict[str, dict]:
        """name -> {count, since_s, last_error} for every check currently
        down. Empty when every check ran on the last pass. A snapshot of
        copies, so a surface cannot mutate the accounting."""
        now = time.monotonic()
        return {n: {"count": r["count"], "since_s": round(now - r["since"], 1),
                    "last_error": r["last_error"]}
                for n, r in self._failure_records().items()}

    # ── Web reports push: hourly Telegram↔web parity payload ──────

    def _check_reports_push(self) -> None:
        """Once an hour, build the web-reports payload (funding scan, arb
        paper tracker, parity headline, yield radar) in a worker thread and
        push it to the website's reports cache. Read-only everywhere; a dead
        website or venue just skips this cycle."""
        if os.environ.get("WEB_REPORTS_ENABLED", "true").strip().lower() \
                not in ("1", "true", "yes", "on"):
            return
        try:
            now = time.monotonic()
            interval_s = self._env_f("WEB_REPORTS_MIN", 60.0) * 60
            # 0.0 = never ran — fire immediately (same boot-pacing rule as
            # the arb tracker above; monotonic() starts near zero).
            if self._last_reports_push and now - self._last_reports_push < interval_s:
                return
            self._last_reports_push = now
            import asyncio as _aio

            engine = self.engine

            async def _build_and_push() -> None:
                try:
                    from bot.core.web_reports import build_reports_payload
                    from bot.utils.website_sync import sync_reports
                    payload = await _aio.to_thread(build_reports_payload, engine)
                    await _aio.to_thread(sync_reports, payload)
                except Exception as exc:
                    logger.debug("web reports push failed: %s", exc)

            _aio.get_running_loop().create_task(_build_and_push())
        except Exception as exc:
            logger.debug("web reports check skipped: %s", exc)

    # ── Funding-arb paper tracker: hourly snapshot + big-spread alert ─

    def _check_arb_tracker(self) -> list[Alert]:
        """Once an hour, snapshot cross-venue funding spreads (background
        thread — three public HTTP calls must never block the monitor loop)
        and alert when a coin's spread crosses the alert threshold. The
        tracker is 100% paper: it records and reports, never trades."""
        if os.environ.get("ARB_TRACKER_ENABLED", "true").strip().lower() \
                not in ("1", "true", "yes", "on"):
            return []
        alerts: list[Alert] = []
        try:
            now = time.monotonic()
            interval_s = self._env_f("ARB_SNAPSHOT_MIN", 60.0) * 60
            # 0.0 means "never ran" — fire immediately. (monotonic() starts
            # near zero at boot, so `now - 0 < interval` would wrongly pace
            # out the first snapshot for up to an hour after every restart.)
            if self._last_arb_snapshot and now - self._last_arb_snapshot < interval_s:
                return []
            self._last_arb_snapshot = now
            import asyncio as _aio

            async def _snap_and_alert() -> None:
                try:
                    from bot.core.arb_tracker import (load_snapshots,
                                                      snapshot_opportunities)
                    wrote = await _aio.to_thread(snapshot_opportunities)
                    if not wrote:
                        return
                    threshold = self._env_f("ARB_ALERT_SPREAD_APR", 10.0)
                    snaps = (await _aio.to_thread(load_snapshots))[-wrote:]
                    today = datetime.now(UTC).strftime("%Y-%m-%d")
                    for s in snaps:
                        spread = float(s.get("spread_apr", 0) or 0)
                        key = f"arb_{s.get('base')}_{today}"
                        if spread < threshold or not self._remember_arb(
                                self._arb_alerted, key, today):
                            continue
                        alert = Alert(
                            alert_type="FUNDING_ARB", severity="INFO",
                            title="Wide funding spread",
                            body=(f"⚖️ <b>Wide funding spread: "
                                  f"{s.get('base')}</b>\n\n"
                                  f"<code>{spread:.1f}%/yr</code> — long "
                                  f"{s.get('long_venue')} / short "
                                  f"{s.get('short_venue')}.\n"
                                  "<i>Info only — /arb shows the paper "
                                  "tracker; nothing is traded.</i>"),
                            dedup_key=key)
                        if self._should_send(alert) and self._arb_send_fn:
                            await self._dispatch(alert, self._arb_send_fn)
                            self._mark_sent(alert)
                except Exception as exc:
                    logger.debug("arb tracker snapshot failed: %s", exc)

            _aio.get_running_loop().create_task(_snap_and_alert())
        except Exception as exc:
            logger.debug("arb tracker check skipped: %s", exc)
        return alerts

    # ── Weekly live↔backtest parity digest ────────────────────────

    def _check_parity_digest(self) -> list[Alert]:
        """Once a week, surface whether live execution still matches the
        model: realized PF, fee drag vs the modeled commission, win rate.
        Drift here is the earliest sign the backtest no longer describes
        reality. Local file read only — no network, no orders."""
        if os.environ.get("PARITY_DIGEST_ENABLED", "true").strip().lower() \
                not in ("1", "true", "yes", "on"):
            return []
        try:
            now = datetime.now(UTC)
            dow = int(self._env_f("PARITY_DIGEST_DOW", 0))       # 0 = Monday
            hour = int(self._env_f("PARITY_DIGEST_HOUR_UTC", 7))
            week = now.strftime("%G-W%V")
            if now.weekday() != dow or now.hour < hour \
                    or self._digest_sent.get("parity") == week:
                return []
            # Memory first, so the file below is read once per week rather
            # than every tick; the claim on DISK is made only once there is a
            # digest to send (`_claim_digest_on_disk`), because it is what
            # stops a restart inside the hour from sending it again.
            self._digest_sent["parity"] = week
            from bot.backtest.parity import load_closed_trades, parity_summary
            path = getattr(getattr(self.engine, "live_executor", None),
                           "_closed_trades_file", None)
            if not path:
                return []
            trades = load_closed_trades(path)
            if not trades:
                return []
            s = parity_summary(trades, CONFIG.risk.commission_pct)
            # None when some closes carry no fee record: the ratio is
            # withheld, not zero. Comparing None here raised into the broad
            # except below and skipped the whole digest -- silently.
            fee_x = s.get("fee_vs_model")
            drift = " ⚠️ fees running above model — /parity for the breakdown" \
                if (fee_x is not None and fee_x > 1.5) else ""
            # Two decimals: the full card prints 0.46×, and a digest that
            # rounded the same reading to "0.5×" was a second answer.
            # The ratio is read over the closes whose round trip the VENUE
            # stated; withheld, the clause says how many those were, which is
            # the reason and not a count of closes carrying some commission.
            fee_clause = (f"(<code>{fee_x:.2f}×</code> the modeled rate)" if fee_x is not None
                          else f"(round trip stated by the venue on {s['fees_stated']} "
                               f"of {s['trades']} closes — ratio withheld)")
            from bot.backtest.parity import _pf_str, aborts_line, cause_clause
            v = s.get("verdict") or {}
            # The digest carries what the full card carries: the aborts kept
            # apart, the ticker-priced share (a net printed as measured over a
            # record 90% approximate is the claim the full card qualified and
            # this one did not), and the verdict's two words.
            extra = ""
            if aborts_line(s):
                extra += f"\n{_html.escape(aborts_line(s))}"
            if s.get("inferred_fills"):
                extra += (f"\n⚠ {s['inferred_fills']} of {s['trades']} strategy exits are "
                          f"ticker-priced — their PnL is approximate")
                causes = v.get("inferred_causes") or {}
                clause = cause_clause(causes) if causes else ""
                if clause:
                    # The most common NAMED cause, so the digest says what to
                    # fix and not only how much is approximate; a row with
                    # no cause on record is counted apart, never named as
                    # the thing to fix. Escaped: a cause carries an exception
                    # class name read off a venue driver, which is text this
                    # process did not write.
                    extra += f" ({_html.escape(clause)})"
            if v.get("edge_sentence"):
                extra += (f"\nVerdict: {_html.escape(v['edge_sentence'])}; "
                          f"{_html.escape(v.get('ballpark_sentence', ''))}")
            body = (
                "📏 <b>Weekly parity — live vs model</b>\n\n"
                f"Strategy exits: <b>{s['trades']}</b> · win rate "
                f"<code>{s['win_rate'] * 100:.0f}%</code> · PF "
                f"<code>{_pf_str(s['pf'])}</code>\n"
                f"Net <code>{signed_usd(s['net_pnl'])}</code> · fees "
                f"<code>${s['total_fees']:,.2f}</code> "
                f"{fee_clause}"
                f"{drift}{extra}\n\n<i>/parity for the full bucketed report.</i>")
            if not self._claim_digest_on_disk("parity", week):
                return []
            return [Alert(alert_type="PARITY_DIGEST", severity="INFO",
                          title="Weekly parity digest", body=body,
                          dedup_key=f"parity_{week}", audience="admin")]
        except Exception as exc:
            logger.debug("parity digest skipped: %s", exc)
            return []

    # ── Proactive proposals: idle cash → stake nudge ──────────────

    @staticmethod
    def _env_f(name: str, default: float) -> float:
        try:
            return float(os.environ.get(name, "") or default)
        except (TypeError, ValueError):
            return default

    def _check_idle_cash(self) -> list[Alert]:
        """Propose staking when free margin has sat idle for hours.

        Read-only: the alert only carries a button to the yld:s route, which
        re-checks admin and recomputes/clamps the amount from live balances
        at press time. Re-arms after the cooldown or once the cash is used.
        """
        if os.environ.get("IDLE_CASH_NUDGE_ENABLED", "true").strip().lower() \
                not in ("1", "true", "yes", "on"):
            return []
        try:
            from bot.core.yield_radar import MARGIN_RESERVE_PCT
            cache = getattr(self.engine, "_live_balance_cache", None) or {}
            free = float(cache.get("free", 0) or 0)
            stakeable = free * (1 - MARGIN_RESERVE_PCT)
            threshold = self._env_f("IDLE_CASH_NUDGE_USD", 25.0)
            now = time.monotonic()
            if stakeable < threshold:
                self._idle_since = 0.0   # cash got used — re-arm the timer
                return []
            if not self._idle_since:
                self._idle_since = now
            idle_hours = self._env_f("IDLE_CASH_NUDGE_HOURS", 6.0)
            cooldown_h = self._env_f("IDLE_CASH_NUDGE_COOLDOWN_H", 24.0)
            if (now - self._idle_since) < idle_hours * 3600:
                return []
            if self._last_idle_nudge and \
                    (now - self._last_idle_nudge) < cooldown_h * 3600:
                return []
            self._last_idle_nudge = now
            return [Alert(
                alert_type="IDLE_CASH",
                severity="INFO",
                # THE OPERATOR'S FREE MARGIN, IN DOLLARS, off
                # `engine._live_balance_cache`. `_dispatch`'s own comment names
                # "idle-cash balances" as the detail that must not reach a wider
                # audience, and guards the public feed with it while the
                # fan-out one line below sent the figure to every chat that ran
                # `/watch on` — which is `@guard("scan")`, so a viewer.
                audience="admin",
                title="Idle cash could be earning",
                body=(
                    "💤 <b>Idle cash could be earning</b>\n\n"
                    f"≈<code>${stakeable:,.2f}</code> of free margin has sat "
                    f"unused for {idle_hours:.0f}h+ (after the "
                    f"{MARGIN_RESERVE_PCT:.0%} reserve the engine keeps).\n"
                    "Flexible Earn redeems instantly, so it stays recallable.\n\n"
                    "<i>The button recomputes the exact amount from live "
                    "balances — /yield shows current rates, /unstake redeems.</i>"),
                dedup_key="idle_cash_nudge",
                buttons=[("✅ Stake idle USDT", "yld:s:USDT"),
                         ("Not now", "yld:x")],
            )]
        except Exception as exc:
            logger.debug("idle-cash check skipped: %s", exc)
            return []

    # ── Proactive digests: morning plan + evening wrap ────────────

    def _check_daily_digest(self) -> list[Alert]:
        """Send a morning plan and an evening wrap once per UTC day each."""
        if os.environ.get("DAILY_DIGEST_ENABLED", "true").strip().lower() \
                not in ("1", "true", "yes", "on"):
            return []
        alerts: list[Alert] = []
        try:
            now = datetime.now(UTC)
            today = now.strftime("%Y-%m-%d")
            schedule = {
                "brief": int(self._env_f("DAILY_BRIEF_HOUR_UTC", 6)),
                "wrap": int(self._env_f("DAILY_WRAP_HOUR_UTC", 20)),
            }
            for kind, hour in schedule.items():
                if now.hour >= hour and self._digest_sent.get(kind) != today:
                    self._digest_sent[kind] = today
                    body = self._digest_body(kind)
                    # A restart inside the hour re-sent both digests: the
                    # memory above is all that remembered them. The claim on
                    # disk is what a fresh process reads.
                    if body and self._claim_digest_on_disk(kind, today):
                        alerts.append(Alert(
                            alert_type=f"DAILY_{kind.upper()}",
                            severity="INFO",
                            # THE OPERATOR'S BOOK: its open positions, its
                            # closes and their net in dollars, its equity. It
                            # had no audience, so every `/watch on` chat -- a
                            # viewer's included -- was sent the evening wrap.
                            audience="admin",
                            title=f"Daily {kind}",
                            body=body,
                            dedup_key=f"digest_{kind}_{today}"))
        except Exception as exc:
            logger.debug("daily digest check skipped: %s", exc)
        return alerts

    def _claim_digest_on_disk(self, kind: str, period: str) -> bool:
        """True when the ``kind`` digest may go out in ``period``, and the
        claim is now on disk (bot/utils/day_stamp.py).

        Its outcomes are not all equal. A stamp file that will not read is
        NOT "not yet sent": it may say the digest already went, so nothing is
        sent and the operator log says why. A claim that could not be saved is
        sent anyway, because the memory in `_digest_sent` still holds it to
        once for this process, and the operator would otherwise get no digest
        at all on a box that cannot write; the log says a restart may repeat
        it.
        """
        from bot.utils.day_stamp import ALREADY, CLAIMED, UNWRITTEN, claim_period

        path = getattr(self, "_digest_stamp_path", None) or DIGEST_STAMP_PATH
        outcome, detail = claim_period(path, kind, period)
        if outcome == CLAIMED:
            return True
        if outcome == ALREADY:
            return False
        if outcome == UNWRITTEN:
            system_log.warning(
                "The %s digest for %s is sent, but its once-per-period stamp "
                "could not be saved (%s): a restart before %s ends may send it "
                "again.", kind, period, detail, period)
            return True
        system_log.warning(
            "The %s digest for %s is NOT sent: its once-per-period stamp file "
            "could not be read (%s), so whether it already went out cannot be "
            "known. It is not written over.", kind, period, detail)
        return False

    def _operator_book_rows(self) -> Optional[tuple[list, list]]:
        """``(positions, resting_orders)`` in the operator's book, or None when
        it could not be read.

        The digests counted ``open_positions``, which is open AND
        ``pending_fill``: one filled position and two resting limit orders read
        "Carrying 3 open position(s)". And a LIVE book with nothing in it fell
        through to the shared PAPER book, so a position an older build left
        there was reported as the operator's live position, its side printed
        as ``DIREC`` (``str()`` of the direction enum, cut at five).

        LIVE: the operator's executor, split by status. PAPER: the shared
        paper book, which holds no resting orders. A book that is not there,
        or whose read raised, is None: a count of zero is a reading.
        """
        e = self.engine
        try:
            if CONFIG.is_live():
                rows = list(e.live_executor.open_positions)
            else:
                rows = list(e.portfolio.open_positions)
        except Exception:
            return None

        def _resting(p) -> bool:
            return getattr(p, "status", "open") == "pending_fill"
        return [p for p in rows if not _resting(p)], [p for p in rows if _resting(p)]

    def _digest_body(self, kind: str) -> str:
        """Compact, truthful engine digest. Everything best-effort — a field
        we can't read is omitted, never invented."""
        e = self.engine
        lines: list[str] = []
        try:
            mode = "LIVE" if CONFIG.is_live() else "PAPER"
        except Exception:
            mode = "?"
        state = str(getattr(e, "state", "") or "").replace("EngineState.", "")

        # The operator's book: positions and resting orders apart, or None.
        book = self._operator_book_rows()

        # EQUITY WAS READ FROM A KEY NOTHING WRITES. `cache["equity"]` --
        # fetch_balance writes `total`/`free`/`used` -- so the line never
        # printed, on the live account it describes. The reading the engine
        # uses for the live total is `live_balance_cached` (age-gated) and
        # `_read_balance_total`; the free margin is `read_money_field`, which
        # tests presence, so an absent one is not a "$0.00 free". In LIVE mode
        # a balance that did not read says so; paper has no live balance.
        equity_bit = ""
        try:
            from bot.core.engine import _read_balance_total
            from bot.core.margin_clamp import read_money_field
            _cached = getattr(e, "live_balance_cached", None)
            bal = _cached() if callable(_cached) else None
            eq = _read_balance_total(bal)
            free = read_money_field(bal, "free")
            if eq is not None:
                equity_bit = f"Equity <code>${eq:,.2f}</code>"
                if free is not None:
                    equity_bit += f" · free margin <code>${free:,.2f}</code>"
            elif mode == "LIVE":
                equity_bit = "Equity <code>unread</code>"
        except Exception:
            if mode == "LIVE":
                equity_bit = "Equity <code>unread</code>"

        if kind == "brief":
            lines.append("🌅 <b>Morning brief — today's plan</b>")
            lines.append(f"Mode <b>{mode}</b>" + (f" · engine <code>{_html.escape(state)}</code>" if state else ""))
            if equity_bit:
                lines.append(equity_bit)
            if book is None:
                lines.append("Open positions <code>unread</code> — the "
                             "operator's book could not be read.")
            else:
                filled, resting = book
                lines.append(
                    f"Carrying <b>{len(filled)}</b> open position(s)"
                    + (f": {_book_names(filled)}" if filled else "")
                    + " — managing SL/TP and scanning the universe for setups "
                      "at or above the auto-trade confidence gate.")
                if resting:
                    lines.append(
                        f"<b>{len(resting)}</b> resting limit order(s), not yet "
                        f"filled: {_book_names(resting)}")
            lines.append("<i>/status for detail · /whynot SYMBOL to see why "
                         "something isn't being traded.</i>")
        else:
            lines.append("🌙 <b>Evening wrap</b>")
            lines.append(f"Mode <b>{mode}</b>" + (f" · engine <code>{_html.escape(state)}</code>" if state else ""))
            if equity_bit:
                lines.append(equity_bit)
            # Recent closed trades (live book) — count + net, best/worst.
            try:
                ex = getattr(e, "live_executor", None)
                # FILLS ONLY. A limit order that never filled is appended to
                # the closed record with a zero P&L, so five lapsed orders
                # beside three fills read "Recent closes: 8 (2 wins of 8
                # priced)". `is_filled_close` is the one reading of which rows
                # are trades (close_reason.NON_FILL_CLOSE_REASONS).
                from bot.utils.close_reason import is_filled_close
                from bot.utils.win_rate import trade_pnl
                closed = [t for t in list(getattr(ex, "closed_positions", []) or [])
                          if is_filled_close(getattr(t, "close_reason", None),
                                             trade_pnl(t))][-20:]
                if closed:
                    # `getattr(t, "pnl_usd", 0) or 0` over LivePosition, whose
                    # pnl_usd is Optional[float] = None: an unpriced close was
                    # summed as break-even AND counted as a non-win in a
                    # full-set denominator. bot/utils/win_rate.py exists to be
                    # the single answer to both and six other sites already
                    # use it; this digest went its own way.
                    from bot.utils.win_rate import pnl_stats, win_stats
                    ws = win_stats(closed)
                    ps = pnl_stats(closed)
                    net_bit = ("net <code>—</code>" if ps["total"] is None
                               else f"net <code>{signed_usd(ps['total'])}</code>")
                    unpriced = (f" · {ws['unscored']} unpriced"
                                if ws["unscored"] else "")
                    lines.append(
                        f"Recent closes: <b>{len(closed)}</b> "
                        f"(<b>{ws['wins']}</b> wins of {ws['scored']} priced) · "
                        f"{net_bit}{unpriced}")
                # "Recent" is the newest that READ: a record that did not
                # read in full may be missing the closes that matter most,
                # and one that would not parse at all shows none here.
                from bot.formatters.realized_totals import (
                    CLOSED_RECORD_UNREAD,
                    closed_record_partial,
                )
                if closed_record_partial(ex):
                    lines.append(f"<i>{CLOSED_RECORD_UNREAD}</i>")
            except Exception:
                pass
            if book is None:
                lines.append("Still open: <code>unread</code> — the "
                             "operator's book could not be read.")
            else:
                filled, resting = book
                lines.append(
                    f"Still open: <b>{len(filled)}</b>"
                    + (f" — {_book_names(filled)}" if filled else ""))
                if resting:
                    lines.append(
                        f"Resting limit orders: <b>{len(resting)}</b> — "
                        f"{_book_names(resting)}")
            lines.append("<i>/daily_report for the full report · "
                         "/yield checks what idle cash could earn.</i>")
        return "\n\n".join(lines)

    def _check_learning_readiness(self) -> list[Alert]:
        """Alert when a learner BECOMES validated-and-ready — the moment the
        operator can act on the learning loop instead of remembering to poll
        /readiness. Assessment reads the decision store, so it runs on a slow
        cadence (hourly), not every 30s tick.

        OFF THE EVENT LOOP. The assessment parses the whole decision log more
        than once and then resamples it, and it ran here, inline, on the
        monitor's FIRST pass: its pacing stamp starts at zero, so every boot
        paid for it right after Telegram started, and again every hour. That
        cost is linear in a file that only grows (measured 2026-11-17 on a
        synthetic log: about 0.14 s per 1,000 rows, 8.5 s at 60,000), and
        while it runs inline nothing else on the loop does: the gateway's
        health port, the price feed's handshake and every read in flight
        wait behind it. Two boots that day hung for about 78 s in exactly
        that window; whether this call accounts for all of it was not
        measured, because the production log was not available.

        On the loop the assessment now runs in a worker thread, and the pass
        that finds it finished reads it: the same alerts, one pass later. A
        caller with no running loop has nothing to block and assesses inline,
        as before.
        """
        if not CONFIG.analyzer.learning_readiness_alert_enabled:
            return []
        alerts: list[Alert] = []
        ready, self._readiness_result = self._readiness_result, None
        if ready is not None:
            alerts = self._readiness_alerts(ready)
        now = time.time()
        job = self._readiness_job
        if now < self._readiness_next_check or (job is not None and not job.done()):
            return alerts
        self._readiness_next_check = now + 3600.0
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            assessment = self._assess_readiness()
            return alerts if assessment is None else self._readiness_alerts(assessment)
        self._readiness_job = loop.create_task(self._assess_readiness_off_loop())
        return alerts

    @staticmethod
    def _assess_readiness() -> Optional[dict]:
        """One assessment, or None when it could not be made."""
        try:
            from bot.learning.readiness import assess_readiness
            return assess_readiness()
        except Exception as exc:
            logger.debug("readiness check failed: %s", exc)
            return None

    async def _assess_readiness_off_loop(self) -> None:
        """Assess on a worker thread and leave the result for the next pass."""
        self._readiness_result = await asyncio.to_thread(self._assess_readiness)

    def _readiness_alerts(self, assessment: dict) -> list[Alert]:
        """The alerts one assessment raises against the last known states."""
        from bot.learning.readiness import render_report
        alerts: list[Alert] = []
        for name, comp in assessment.get("components", {}).items():
            state = comp.get("state", "?")
            prev = self._readiness_states.get(name)
            self._readiness_states[name] = state
            # A READY THAT LAPSES IS SAID, TOO. The card that announced READY
            # recommended a live-money flag; when the same component stops
            # clearing its bar, silence would leave that recommendation
            # standing in the operator's chat as the last word on it. Applied
            # or not changes the advice, so the card says which.
            if prev == "READY" and state != "READY":
                applied = comp.get("applied") is True
                flag = comp.get("flag") or "its flag"
                advice = (f"It is still APPLIED ({flag} on): consider turning it "
                          "off until it clears again." if applied else
                          f"Leave {flag} off: the earlier READY card's advice no "
                          "longer holds.")
                alerts.append(Alert(
                    alert_type="LEARNING_NOT_READY",
                    severity="WARNING" if applied else "INFO",
                    title=f"Learning component no longer ready: {name}",
                    body=("\u26a0\ufe0f <b>LEARNING COMPONENT NO LONGER READY</b>\n"
                          "────────────────\n"
                          f"<b>{name}</b> no longer clears its evidence bar "
                          f"({state}). {advice}\n\n" + render_report(assessment) +
                          "\n\n\U0001f449 /readiness — full report"),
                    dedup_key=f"learning_not_ready_{name}", audience="admin",
                ))
                continue
            # First observation seeds the baseline silently; only a genuine
            # transition INTO READY (while not yet applied) alerts.
            if prev is None or state != "READY" or prev == "READY":
                continue
            if comp.get("applied") is True:
                continue
            alerts.append(Alert(
                alert_type="LEARNING_READY",
                severity="INFO",
                title=f"Learning component ready: {name}",
                body=("\U0001f9e0 <b>LEARNING COMPONENT VALIDATED</b>\n"
                      "────────────────\n"
                      f"<b>{name}</b> now clears its evidence bar and is "
                      "ready to apply.\n\n" + render_report(assessment) +
                      "\n\n\U0001f449 /readiness — full report"),
                dedup_key=f"learning_ready_{name}", audience="admin",
            ))
        return alerts

    _CLASS_ICON = {
        "Crypto": "\U0001fa99", "Stock": "\U0001f4c8", "ETF": "\U0001f4ca",
        "Commodity": "\U0001f6e2", "Metal": "⚙️",
        "Pre-IPO": "\U0001f680", "Forex": "\U0001f4b1",
    }

    def _check_new_listings(self) -> list[Alert]:
        """Surface new exchange listings the catalog watch queued during
        scans. New crypto / *STOCK perps already trade automatically; the
        point here is telling the operator the catalog changed — above all
        for bare-ticker TradFi listings that the classifier can only call
        Crypto until a config entry names them."""
        alerts: list[Alert] = []
        try:
            watch = getattr(getattr(self.engine, "scanner", None),
                            "_catalog_watch", None)
            if watch is None:
                return alerts
            events = watch.drain_pending()
            if not events:
                return alerts
            lines = []
            for ev in events[:25]:
                sym = str(ev.get("symbol", "?"))
                cat = str(ev.get("category", "Crypto"))
                icon = self._CLASS_ICON.get(cat, "\U0001fa99")
                vol = float(ev.get("vol_usd", 0.0) or 0.0)
                vol_s = f" · ${vol/1e6:.1f}M/day" if vol > 0 else ""
                lines.append(f"{icon} <code>{sym}</code> — {cat}{vol_s}")
            more = len(events) - 25
            if more > 0:
                lines.append(f"…and {more} more")
            syms = sorted(str(ev.get("symbol", "")) for ev in events)
            alerts.append(Alert(
                alert_type="NEW_LISTINGS",
                severity="INFO",
                title=f"{len(events)} new exchange listing(s)",
                body=("\U0001f195 <b>NEW EXCHANGE LISTINGS</b>\n"
                      "────────────────\n"
                      + "\n".join(lines) +
                      "\n────────────────\n"
                      "New crypto and *STOCK perps join the scan universe "
                      "automatically. If a name above is really a stock/"
                      "commodity/ETF but shows as Crypto, it needs a config "
                      "entry to get the right volume floor and session "
                      "sizing — say the word and I'll add it."),
                dedup_key="new_listings_" + ",".join(syms)[:120],
            ))
        except Exception as exc:
            logger.debug("new-listings check failed: %s", exc)
        return alerts

    def _check_self_audit(self) -> list[Alert]:
        """Deliver the nightly self-audit report the moment a run finishes.
        The audit itself runs in the engine (background task); this check
        only drains its queue — same pattern as the new-listings watch."""
        alerts: list[Alert] = []
        try:
            from bot.core.self_audit import SELF_AUDIT
            for item in SELF_AUDIT.drain_pending():
                report = str(item.get("report", "")).strip()
                if not report:
                    continue
                alerts.append(Alert(
                    alert_type="SELF_AUDIT",
                    severity="INFO",
                    title="Nightly self-audit report",
                    body=report + "\n\n\U0001f449 /audit — re-show this report",
                    dedup_key=f"self_audit_{int(item.get('ts', 0))}",
                    audience="admin",
                ))
        except Exception as exc:
            logger.debug("self-audit check failed: %s", exc)
        return alerts

    def _check_signal_strangle(self) -> list[Alert]:
        """Silent-strangle watchdog: ideas keep flowing but NOTHING has been
        approved for a whole window — the failure shape of a silently latched
        gate. (The soft loss-streak latch ran a production backtest dry for
        ~8 months with zero operator-visible signal: the bot scans, generates
        ideas, and rejects every one.) Names the top rejecting gate so the
        operator knows WHERE the flow died, not just that it died."""
        alerts: list[Alert] = []
        window_s = CONFIG.risk.strangle_alert_hours * 3600.0
        if window_s <= 0:
            return alerts
        try:
            stats = self.engine.risk.eval_stats()
            fails = {k: v.get("failed", 0)
                     for k, v in self.engine.risk.gate_stats().items()}
        except Exception:
            return alerts

        now = time.time()
        snaps = self._strangle_snaps
        snaps.append((now, stats["evaluated"], stats["approved"], fails))
        while snaps and now - snaps[0][0] > 2 * window_s:
            snaps.popleft()

        # Baseline = the newest snapshot that is at least one window old.
        base = None
        for s in snaps:
            if now - s[0] >= window_s:
                base = s
            else:
                break
        if base is None:
            return alerts

        evals_d = stats["evaluated"] - base[1]
        approved_d = stats["approved"] - base[2]
        if evals_d < CONFIG.risk.strangle_min_ideas or approved_d > 0:
            return alerts
        if now - self._last_strangle_alert < window_s:
            return alerts   # persists — re-alert once per window, not per tick

        gate_deltas = {k: v - base[3].get(k, 0) for k, v in fails.items()}
        top_gate, top_fails = max(gate_deltas.items(),
                                  key=lambda kv: kv[1], default=("?", 0))
        streak = {}
        try:
            streak = self.engine.risk.streak_state()
        except Exception:
            pass
        probe_line = ""
        if streak.get("latched"):
            p = streak.get("probe_in_seconds")
            probe_line = (
                f"- Loss streak: <code>{streak.get('consecutive_losses')}"
                f"/{streak.get('soft_limit')} soft</code>"
                + (f" — probe trade in <code>{p / 3600.0:.1f}h</code>\n"
                   if p is not None and p > 0 else
                   " — probe trade ALLOWED now\n" if p is not None else
                   " — probing disabled\n"))

        hours = CONFIG.risk.strangle_alert_hours
        self._last_strangle_alert = now
        alerts.append(Alert(
            alert_type="SIGNAL_STRANGLE",
            severity="WARNING",
            title="Signal flow strangled",
            body=(
                "⚠️ <b>SIGNAL FLOW STRANGLED</b>\n"
                "────────────────\n"
                f"<code>{evals_d}</code> ideas evaluated in the last "
                f"<code>{hours:.0f}h</code> — <b>zero approved</b>.\n\n"
                f"- Top rejecting gate: <code>{top_gate}</code> "
                f"(<code>{top_fails}</code> rejections)\n"
                + probe_line +
                "\nThe bot is scanning but cannot trade. If this is not "
                "intentional (breaker/streak protection doing its job), a "
                "gate may be latched or misconfigured.\n"
                "────────────────\n"
                "\U0001f449 /gates — per-gate pass/fail counters\n"
                "\U0001f449 /status — engine + breaker state\n"
                "\U0001f449 /whynot — why the last idea was rejected"
            ),
            dedup_key="signal_strangle",
        ))
        return alerts

    def _enforced_drawdown_reading(self) -> tuple:
        """``(dd, source, limit)``: the drawdown the breaker gates on, for the
        trip card and the tier card alike. In LIVE mode a ``paper`` source is
        not that reading -- after a restart no live equity has been read yet
        and `drawdown_status()` falls back to the paper snapshot -- so the
        figure is unread and the source says why (``paper_in_live``); the
        tier check already refused it and the trip card printed it."""
        from bot.formatters.drawdown_card import enforced_drawdown
        dd, source, limit = enforced_drawdown(self.engine.risk.drawdown_status())
        if source == "paper" and CONFIG.is_live():
            return None, "paper_in_live", limit
        return dd, source, limit

    def _check_circuit_breaker(self) -> list[Alert]:
        """Alert on circuit breaker state changes.

        The card reads what the gate READ (`bot/formatters/breaker_card.py`
        records the card it replaced): the enforced drawdown with its source
        and limit, the SIGNED daily P&L with its basis, the operator's book
        or "unread", and the trip's own recorded time. `_last_cb_state`
        starts as None: a breaker found open on the first pass was tripped
        before this process started.
        """
        alerts = []
        cb_active = self.engine.risk.circuit_breaker_active

        if cb_active and not self._last_cb_state:
            restored = self._last_cb_state is None
            risk = self.engine.risk
            cause = getattr(risk, 'circuit_trip_cause', '') or 'unknown'
            try:
                drawdown = self._enforced_drawdown_reading()
            except Exception:
                drawdown = (None, None, None)
            try:
                daily = risk.last_daily_pnl_reading()
            except Exception:
                daily = (None, "")
            # The operator's book, positions and resting orders apart, or
            # None for a book nobody read -- never a count of 0 for it.
            book = self._operator_book_rows()
            counts = None if book is None else (len(book[0]), len(book[1]))
            title, body = breaker_card.trip_card(
                cause=cause, drawdown=drawdown, daily=daily, book=counts,
                tripped_at=getattr(risk, "circuit_trip_at", None),
                noticed_at=time.time(), restored=restored)
            alerts.append(Alert(
                alert_type="CIRCUIT_BREAKER",
                severity="CRITICAL",
                title=title,
                body=body,
                # One key PER TRIP: a second trip inside the dedup cooldown
                # used to be swallowed as a repeat of the first.
                dedup_key=("cb_open_at_boot" if restored
                           else breaker_card.trip_dedup_key(
                               getattr(risk, "circuit_trip_at", None))),
            ))
        elif not cb_active and self._last_cb_state:
            # The card reads HOW it cleared (`last_breaker_clear`) and what
            # the entry gate says AFTER the clear, never "limits are back":
            # a manual /reset of a drawdown trip measures nothing back, it
            # discards the peak. Both reads tolerate an engine that lacks
            # them: a missing record is said to be missing.
            risk = self.engine.risk
            clear = getattr(risk, "last_breaker_clear", None)
            try:
                _g = getattr(risk, "trading_blocked_by", None)
                gate = _g if isinstance(_g, str) else None
            except Exception:
                gate = None
            title, body = breaker_card.cleared_card(
                clear=clear, gate=gate, noticed_at=time.time())
            alerts.append(Alert(
                alert_type="CIRCUIT_BREAKER",
                severity="INFO",
                title=title,
                body=body,
                dedup_key=breaker_card.clear_dedup_key(clear),
            ))

        self._last_cb_state = cb_active
        return alerts

    def _check_drawdown_tiers(self) -> list[Alert]:
        """Early-warning alerts as drawdown approaches the circuit-breaker limit.

        Fires once at 50%, 75%, 85% of the limit IN FORCE so the operator can
        act BEFORE the breaker halts trading. Re-arms only after drawdown
        recovers to a lower tier (tracked via _last_dd_tier), so it doesn't
        spam.

        IT NEVER FIRED. It read `risk.current_drawdown_pct`, which RiskEngine
        does not have, and divided by the PAPER `MAX_DRAWDOWN_PCT` (10%) where
        the live breaker halts at the live limit (7% by default); the only test
        planted the attribute on a stand-in, which is why it passed. Driven on
        a real engine at 3.5/6.0/6.5% of a 7% live limit, it returned nothing
        each time. The reading is `drawdown_status()` through
        `enforced_drawdown` -- the figure and the limit the breaker gates on,
        each validated -- and an unread one fires nothing and says nothing.
        In LIVE mode a `paper` source is not what the breaker gates on (the
        live gate refuses an unread live equity before this gate), so it is
        read as unread too.
        """
        alerts: list[Alert] = []
        try:
            dd, source, limit = self._enforced_drawdown_reading()
            if dd is None or limit is None:
                return alerts
            frac = float(dd) / limit
            tier = breaker_card.drawdown_tier(frac)
            if tier > self._last_dd_tier and tier > 0:
                # Past the limit the breaker has tripped (the trip card is the
                # card, and `tier_card` answers None) or trips on the next
                # entry evaluation. Read on its own, so an unreadable breaker
                # gets the louder sentence rather than no card.
                try:
                    breaker_open = bool(self.engine.risk.circuit_breaker_active)
                except Exception:
                    breaker_open = False
                try:
                    eq_src = self.engine.risk.drawdown_status().get("live_equity_source")
                except Exception:
                    eq_src = None
                card = breaker_card.tier_card(
                    frac=frac, dd=float(dd), source=source, limit=float(limit),
                    breaker_open=breaker_open, equity_source=eq_src)
                if card is not None:
                    title, body, sev = card
                    alerts.append(Alert(
                        alert_type="DRAWDOWN_TIER", severity=sev,
                        # The operator's own account's drawdown: the engine's
                        # breaker, read off the operator's risk engine.
                        audience="admin",
                        title=title, body=body,
                        dedup_key=f"dd_tier_{tier}"))
            # Re-arm tiers once we drop below them (frac fell).
            self._last_dd_tier = tier
        except Exception as exc:
            system_log.debug("drawdown-tier check failed: %s", exc)
        return alerts

    def _check_tick_failures(self) -> list[Alert]:
        """Alert when the engine's main loop has failed repeatedly — positions
        may be silently unmonitored (SL/TP not firing)."""
        alerts: list[Alert] = []
        try:
            fails = int(getattr(self.engine, "_tick_consecutive_failures", 0) or 0)
            degraded = fails >= 3
            if degraded and not self._last_tick_degraded:
                # Carry the CAUSE with the symptom. The engine already knows
                # which phase blew its cap; without this the operator reads
                # "failed 3 times in a row" and has to go find a log they may
                # have no way to reach.
                cause = ""
                pt = getattr(self.engine, "_last_phase_timeout", None)
                if isinstance(pt, dict) and pt.get("phase"):
                    cause = (f"Cause: phase <b>{pt['phase']}</b> exceeded its "
                             f"{float(pt.get('cap_s') or 0):.0f}s cap.\n")
                # The MEASURED remedy, not just the dying phase. "analyze
                # exceeded its 300s cap" tells an operator what broke and
                # nothing about what to change; the engine has already worked
                # out that N signals at Xs each cannot fit, and that number
                # names the setting to move. It lived on /status only — a
                # screen you have to go and open, from an alert that woke you.
                budget = ""
                try:
                    _b = analyze_budget_line(
                        getattr(self.engine, "_analyze_capacity", None))
                    if _b:
                        budget = f"{_b}\n"
                except Exception:
                    pass
                # Whether money is actually exposed. This alert said open
                # positions "could be unmonitored" — a hedge the process does
                # not have to make: _backstop_position_monitor records, every
                # tick, whether the SL/TP monitor ran. Same vocabulary as
                # /status, /positions and the runbook, deliberately: an
                # operator should not have to translate between the screen
                # that woke them and the screen they open next.
                watch_line = ""
                try:
                    _w = position_watch_line(
                        self.engine.position_watch()
                        if hasattr(self.engine, "position_watch") else None,
                        verbose=True)
                    if _w:
                        watch_line = f"{_w}\n"
                except Exception:
                    pass
                alerts.append(Alert(
                    alert_type="TICK_FAILURE", severity="CRITICAL",
                    title="Engine loop degraded",
                    body=(
                        "\U0001f6a8 <b>ENGINE LOOP DEGRADED</b>\n"
                        "────────────────\n"
                        f"The main loop has failed <b>{fails}</b> times in a row.\n"
                        f"{cause}"
                        f"{budget}"
                        # Scanning IS impaired — a failing tick is a tick that
                        # did not finish looking for entries, and that stays
                        # true whatever the stops are doing. The position half
                        # is no longer a guess, so it is no longer phrased as
                        # one; when nothing has been recorded the line says
                        # exactly that rather than reverting to "could be".
                        "Scanning is impaired — new entries may be missed.\n"
                        f"{watch_line}"
                        "────────────────\n"
                        "\U0001f449 /status — check engine state\n"
                        "\U0001f449 /positions — verify SL/TP are in place"),
                    dedup_key="tick_degraded", audience="admin"))
            self._last_tick_degraded = degraded
        except Exception as exc:
            system_log.debug("tick-failure check failed: %s", exc)
        return alerts

    # The one other piece of network I/O in this loop, same contract as the
    # news radar above: throttled, bounded, and it never raises.
    async def _probe_public_gateway(self) -> None:
        """Prove the WEBSITE's path to this bot still works, from this side.

        The website reaches the bot over a public URL. When that broke there
        was nothing to notice it: the website has no alert channel, and the
        bot never knew it was being reached until it wasn't — so the first
        report came from a person opening the page. An ephemeral tunnel URL
        rotating on restart breaks it silently and looks exactly like a
        firewall.

        Probing from HERE closes that, because this process is the one that
        can page an operator. The result distinguishes the two faults, which
        have different remedies:

          unreachable  the URL is wrong/expired or the path is blocked
          forbidden    reachable, but the shared secret no longer matches

        Never raises and never blocks the loop for long: one bounded request
        on a slow interval.
        """
        url = str(getattr(CONFIG.monitoring, "public_gateway_url", "") or "").strip()
        if not url:
            return
        every = float(getattr(CONFIG.monitoring, "public_gateway_probe_interval_s", 300.0) or 300.0)
        now = time.monotonic()
        if self._gw_probe_at and (now - self._gw_probe_at) < every:
            return
        self._gw_probe_at = now

        secret = (os.environ.get("WEB_GATEWAY_SECRET") or "").strip()
        result: dict = {"state": "unreachable", "status": None}
        try:
            import aiohttp
            timeout = aiohttp.ClientTimeout(total=10)
            headers = {"X-Gateway-Secret": secret} if secret else {}
            async with aiohttp.ClientSession(timeout=timeout) as sess:
                async with sess.get(url.rstrip("/") + "/gateway/health",
                                    headers=headers) as resp:
                    result["status"] = resp.status
                    if resp.status == 200:
                        result["state"] = "ok"
                    elif resp.status in (401, 403):
                        result["state"] = "forbidden"
                    else:
                        result["state"] = "error"
        except Exception as exc:
            result["state"] = "unreachable"
            system_log.debug("public gateway probe failed: %s", exc)

        prev = self._gw_probe or {}
        fails = int(prev.get("consecutive_failures") or 0)
        result["consecutive_failures"] = 0 if result["state"] == "ok" else fails + 1
        self._gw_probe = result

    # Consecutive probe failures before paging. One is a blip; two in a row on
    # a 5-minute interval is a real outage of the website's path to the bot.
    GATEWAY_PROBE_ALERT_AT = 2

    # ── Self-hosted LLM origin ──────────────────────────────────────
    #
    # THE GATEWAY PROBE'S DOCSTRING DESCRIBES THIS FAILURE EXACTLY, one service
    # over: "an ephemeral tunnel URL rotating on restart breaks it silently and
    # looks exactly like a firewall." The in-house model is served from a
    # machine the operator controls, reached over a tunnel, and when that URL
    # rotates every call to it fails — but the LLM fallback chain catches them,
    # so nothing surfaces. The symptom is not an error. It is the in-house
    # model quietly never being used again, and slightly slower analysis.
    #
    # Observed 2026-08-19: the configured URL had been dead long enough that
    # the tunnel it named no longer existed, with all three routed tiers
    # (chat, scan, thesis) pointing at it, and the logs showed nothing.

    #: Two consecutive failures before paging, matching the gateway probe: one
    #: is a blip, two on a five-minute interval is an outage.
    LLM_PROBE_ALERT_AT = 2
    #: The tiers an operator can pin to a provider, and the providers that mean
    #: "something you host yourself" — the only ones with an origin that can
    #: vanish. A hosted API going down is Anthropic's problem, not a tunnel.
    _LLM_TIERS = ("SCAN", "THESIS", "LEARNING", "CHAT")
    _SELF_HOSTED = ("runeclaw", "ollama")

    @staticmethod
    def _same_model(want: str, served: str) -> bool:
        """Do these two names mean the same model to the endpoint?

        Ollama's /v1/models reports full tags — `v14-real-14b:latest` — while
        LLM_TIER_*_MODEL carries what an operator types, `v14-real-14b`.
        Ollama resolves the bare name to `:latest` on every real call, so the
        two ALWAYS disagree here and NEVER disagree in practice.

        Compared as strings that is a permanent, unfalsifiable
        `model_missing`. On 2026-09-11 this card had fired 227 consecutive
        times against an endpoint answering every request, while the LLM
        status card beside it read "Brain: healthy — LLM answering" and
        counted 24 served calls. Two cards, one endpoint, opposite claims,
        and the card that was wrong is the one that pages.

        The tag is the last colon-separated piece of the FINAL path segment,
        so `pbdes2022/humanoid-traders:v13-14b` keeps its repo path and only a
        genuinely untagged name gains `:latest`.
        """
        def tagged(name: str) -> str:
            name = (name or "").strip()
            return name if ":" in name.rsplit("/", 1)[-1] else name + ":latest"
        return bool(want) and tagged(want) == tagged(served)

    def _llm_origins(self) -> list[tuple[str, str, tuple[str, ...], str]]:
        """Distinct `(base_url, api_key, tiers, key_env)` for self-hosted pins.

        SCAN on `runeclaw` and CHAT on `ollama` are two endpoints. Tiers that
        share a URL share one request. A pin with no base URL is not an
        origin: there is nothing to ask.
        """
        groups: dict[str, dict] = {}
        order: list[str] = []
        for t in self._LLM_TIERS:
            prov = (os.environ.get(f"LLM_TIER_{t}_PROVIDER") or "").strip().lower()
            if prov not in self._SELF_HOSTED:
                continue
            env = "RUNECLAW_LLM" if prov == "runeclaw" else "OLLAMA"
            url = (os.environ.get(f"{env}_BASE_URL") or "").strip()
            if not url:
                continue
            if url not in groups:
                groups[url] = {
                    "key": (os.environ.get(f"{env}_API_KEY") or "").strip(),
                    "tiers": [],
                    "key_env": f"{env}_API_KEY",
                }
                order.append(url)
            groups[url]["tiers"].append(t.lower())
        return [(url, groups[url]["key"], tuple(groups[url]["tiers"]),
                 groups[url]["key_env"]) for url in order]

    def _llm_origin(self) -> tuple[str, str, str]:
        """The first self-hosted origin, else ("","","").

        Kept for callers that ask "is anything self-hosted". The probe itself
        walks `_llm_origins`, because two base URLs are two endpoints.
        """
        origins = self._llm_origins()
        if not origins:
            return "", "", ""
        url, key, tiers, _key_env = origins[0]
        return url, key, tiers[0]

    async def _probe_llm_endpoint(self) -> None:
        """Ask the self-hosted model endpoint whether it is still there.

        PROBED WITH THE CREDENTIAL THE BOT WOULD SEND, which is the whole
        lesson of the gateway incident: an unauthenticated check returns the
        same 401 for a healthy endpoint and for one behind an Access policy the
        bot can never pass, so it cannot fail and proves nothing. Sending the
        key separates them.

        Four outcomes, because they have four different remedies:

          ok            reachable, authenticated, serving the configured model
          model_missing reachable and authenticated, but the model named by
                        LLM_TIER_*_MODEL is not on this server — every call
                        404s, and the endpoint looks perfectly healthy
          forbidden     reachable, key rejected (wrong key, or an Access policy
                        in front, in which case no key will ever work)
          unreachable   the URL is dead — the usual case, a rotated tunnel

        Never raises, never blocks the loop for long: one bounded request on a
        slow interval, and only when a tier is actually pinned to a self-hosted
        provider — operators on hosted APIs get no probe and no noise.
        """
        origins = self._llm_origins()
        if not origins:
            self._llm_probe = None      # nothing to claim about
            self._llm_probes = {}
            _publish_llm_probes({})
            return
        every = float(getattr(CONFIG.monitoring, "llm_probe_interval_s", 300.0) or 300.0)
        now = time.monotonic()
        if self._llm_probe_at and (now - self._llm_probe_at) < every:
            return
        self._llm_probe_at = now

        previous = getattr(self, "_llm_probes", None) or {}
        probes: dict[str, dict] = {}
        for url, key, tiers, key_env in origins:
            probes[url] = await self._fetch_llm_probe(
                url, key, tiers, key_env, previous.get(url) or {})
        self._llm_probes = probes
        self._llm_probe = next(iter(probes.values()), None)
        _publish_llm_probes(probes)

    async def _fetch_llm_probe(self, url: str, key: str, tiers: tuple[str, ...],
                               key_env: str, prev: dict) -> dict:
        """One bounded GET of `{url}/models`, with the credential this tier sends."""
        wanted = []
        for tier in tiers:
            name = effective_tier_model(tier)
            if name:
                wanted.append((tier, name))
        primary = tiers[0] if tiers else "?"
        result: dict = {
            "state": "unreachable", "status": None, "tier": primary,
            "tiers": list(tiers), "model": wanted[0][1] if wanted else "",
            "host": _host_of(url), "detail": "",
        }
        try:
            import aiohttp
            timeout = aiohttp.ClientTimeout(total=10)
            headers = {"Authorization": f"Bearer {key}"} if key else {}
            async with aiohttp.ClientSession(timeout=timeout) as sess:
                async with sess.get(url.rstrip("/") + "/models", headers=headers) as resp:
                    result["status"] = resp.status
                    if resp.status in (401, 403):
                        result["state"] = "forbidden"
                        result["detail"] = f"Set {key_env} and restart."
                    elif resp.status == 200:
                        result["state"] = "ok"
                        served: list[str] | None
                        try:
                            body = await resp.json()
                            served = [str(m.get("id", "")) for m in (body.get("data") or [])]
                        except Exception:
                            served = None  # unreadable list is not evidence of absence
                        state, missing, missing_tier = classify_model_list(served, wanted)
                        result["state"] = state
                        if state == "model_missing" and served is not None:
                            result["tier"] = missing_tier or primary
                            result["model"] = missing
                            result["served"] = sorted(served)[:6]
                            result["served_total"] = len(served)
                            result["detail"] = (
                                f"Set {tier_model_env(missing_tier)}. "
                                f"{missing} is not served there.")
                    else:
                        result["state"] = "error"
        except Exception as exc:
            result["state"] = "unreachable"
            logger.debug("llm endpoint probe failed: %s", exc)

        fails = int(prev.get("consecutive_failures") or 0)
        reachable = result["state"] == "ok" or result["state"] in UNCHECKED_PROBE_STATES
        result["consecutive_failures"] = 0 if reachable else fails + 1
        return result

    def _check_llm_endpoint(self) -> list[Alert]:
        """Page when a self-hosted model has been unreachable twice running.

        One alert per host. Two base URLs are two endpoints, and a fault on
        chat must not be swallowed because scan was already reported.
        """
        probes = self._probes_for_alerts()
        if not probes:
            return []
        by_host = getattr(self, "_llm_alerted_by_host", None)
        if not isinstance(by_host, dict):
            by_host = {}
            self._llm_alerted_by_host = by_host
        if len(probes) == 1:
            host = str(probes[0].get("host") or "the configured URL")
            legacy = getattr(self, "_llm_alerted_state", "") or ""
            if host not in by_host and legacy:
                by_host[host] = str(legacy)
        alerts: list[Alert] = []
        for probe in probes:
            alerts.extend(self._alerts_for_one_llm_probe(probe, by_host))
        return alerts

    def _probes_for_alerts(self) -> list[dict]:
        probes = getattr(self, "_llm_probes", None)
        if isinstance(probes, dict) and probes:
            return list(probes.values())
        one = getattr(self, "_llm_probe", None)
        return [one] if isinstance(one, dict) else []

    def _alerts_for_one_llm_probe(self, p: dict, by_host: dict) -> list[Alert]:
        """Page for one probe result. The host is named, never the key."""
        fails = int(p.get("consecutive_failures") or 0)
        state = str(p.get("state") or "")
        tier = str(p.get("tier") or "?")
        host = str(p.get("host") or "the configured URL")
        alerted = by_host.get(host, "")

        # An unchecked state answered and took the key, so for paging it is
        # reachable: not "no answer from the endpoint".
        if state == "ok" or state in UNCHECKED_PROBE_STATES:
            if alerted and alerted != "ok":
                by_host[host] = "ok"
                self._llm_alerted_state = "ok"
                return [Alert(
                    alert_type="STATE_CHANGE", severity="INFO",
                    title="Self-hosted model reachable again",
                    body=("\u2705 <b>IN-HOUSE MODEL BACK</b>\n"
                          f"The self-hosted endpoint at <code>{host}</code> is "
                          "answering again. Routed tiers are using it once more."),
                    dedup_key=f"llm_endpoint_recovered:{host}")]
            return []

        if fails < self.LLM_PROBE_ALERT_AT:
            return []
        if alerted == state:
            return []          # same fault, already said; dedup handles repeats
        by_host[host] = state
        self._llm_alerted_state = state

        if state == "model_missing":
            served_list = list(p.get("served") or [])
            served = ", ".join(served_list) or "none listed"
            total = int(p.get("served_total") or len(served_list))
            more = (f" (first {len(served_list)} of {total}, alphabetical)"
                    if total > len(served_list) else "")
            # NAME THE THING TO CHANGE. The other two branches of this card do;
            # this one described the fault exactly and left the operator to go
            # and find the setting. Both remedies are stated because both are
            # real and only the operator knows which they meant — retagging the
            # host is right when the model was supposed to be there, and
            # repointing the tier is right when it was not.
            why = (f"The endpoint answers and the key works, but the model "
                   f"<code>{p.get('model')}</code> is not served there.\n"
                   f"It offers{more}: <code>{served}</code>.\n"
                   "Every call to this tier will 404 while the endpoint looks "
                   "healthy.\n"
                   f"Fix: set <code>{tier_model_env(tier)}</code> to one of "
                   "those, or serve that model on the host.")
        elif state == "forbidden":
            why = ("The endpoint is reachable and REFUSED the key "
                   f"(HTTP {p.get('status')}).\n"
                   "Either the key is wrong, or an access policy sits in front "
                   "of the tunnel — in which case no API key will ever pass.")
        else:
            why = ("No answer from the self-hosted model endpoint.\n"
                   "A quick tunnel URL is bound to the cloudflared PROCESS and "
                   "changes whenever it restarts; a named tunnel's hostname does "
                   "not. See scripts/cloudflared/README.md.")

        # `sep` as a NAME, never "..." "\u2500" * 16 inline. Adjacent string
        # literals concatenate before `*` applies, so the line above gets
        # repeated sixteen times with it — which is exactly how the severe
        # anomaly card printed its header sixteen deep, in this file, and the
        # guard written for that was scoped to that one card.
        sep = "\u2500" * 16
        return [Alert(
            alert_type="STATE_CHANGE", severity="WARNING",
            title="Self-hosted model unreachable",
            body=("\u26a0\ufe0f <b>IN-HOUSE MODEL UNREACHABLE</b>\n"
                  f"{sep}\n"
                  f"- Host: <code>{host}</code>\n"
                  f"- Routed tier: <code>{tier}</code>\n"
                  f"- Failed checks: <code>{fails}</code>\n\n"
                  f"<i>{why}</i>\n"
                  f"{sep}\n"
                  # "Trading is UNAFFECTED" was too broad, and the breadth is
                  # what made it unhelpful on the day it fired. DECISIONS
                  # are unaffected — the fallback answers, and that is
                  # worth saying, because without it an operator hunts for
                  # a trading fault that is not there. LATENCY is a
                  # different claim: a 404 is not an auth error, so the
                  # analyzer's handler condemns nothing (only
                  # `looks_like_auth_error` marks a key), and every call to
                  # this tier pays the failed round trip before the
                  # fallback one. A card that reads "nothing to do here"
                  # while each analyzed symbol carries an extra dead hop is
                  # the same over-broad verdict this file exists to avoid,
                  # pointed the other way.
                  #
                  # Offered as a CANDIDATE, never a cause. The scan card
                  # beside it names "the per-symbol dependency (exchange
                  # fetch or a single provider call)" as one possibility;
                  # this is one of those, and saying which one it IS would
                  # need a measurement nobody here has taken.
                  "\u26a0\ufe0f Decisions are UNAFFECTED \u2014 the LLM "
                  "fallback chain is answering these tiers from another "
                  "provider, which is why nothing else looks wrong.\n"
                  "It is not free, though: a 404 is not an auth error, so "
                  "nothing condemns this endpoint, and every call to the "
                  "tier pays the failed round trip before the fallback "
                  "one. If scans are running slow, that is a candidate "
                  "\u2014 not a verdict."),
            dedup_key=f"llm_endpoint_down:{host}")]

    def _check_public_gateway(self) -> list[Alert]:
        """Page when the WEBSITE can no longer reach this bot, and say which
        fault it is. Edge-triggered on the STATE, so a recovery re-arms it and
        a change of fault (unreachable -> forbidden) pages again."""
        alerts: list[Alert] = []
        try:
            p = self._gw_probe
            if not isinstance(p, dict):
                return alerts
            state = str(p.get("state") or "")
            if state == "ok":
                if self._gw_alerted_state and self._gw_alerted_state != "ok":
                    self._gw_alerted_state = "ok"
                    sep = "\u2500" * 16
                    alerts.append(Alert(
                        alert_type="GATEWAY_OK", severity="INFO",
                        title="Website can reach the bot again",
                        body=("\u2705 <b>WEB GATEWAY RECOVERED</b>\n"
                              f"{sep}\n"
                              "The website's path to this bot is working again — "
                              "chat and web trade are back."),
                        dedup_key="gateway_recovered", audience="admin"))
                else:
                    self._gw_alerted_state = "ok"
                return alerts
            if int(p.get("consecutive_failures") or 0) < self.GATEWAY_PROBE_ALERT_AT:
                return alerts
            if self._gw_alerted_state == state:
                return alerts
            self._gw_alerted_state = state
            sep = "\u2500" * 16
            if state == "forbidden":
                why = ("The bot answered but REJECTED the shared secret.\n"
                       "WEB_GATEWAY_SECRET differs between the website and this bot.")
            elif state == "unreachable":
                why = ("No answer at the public gateway URL.\n"
                       "The URL has changed or expired (an ephemeral tunnel does this "
                       "on every restart), or the path is blocked.")
            else:
                why = f"The gateway answered with HTTP {p.get('status')}."
            alerts.append(Alert(
                alert_type="GATEWAY_DOWN", severity="WARNING",
                title="Website cannot reach the bot",
                body=("\U0001f7e0 <b>WEB GATEWAY UNREACHABLE</b>\n"
                      f"{sep}\n"
                      f"{why}\n"
                      "Web chat and web trade are down. Trading is unaffected — "
                      "this is the website's path to me, not the exchange.\n"
                      f"{sep}"),
                dedup_key=f"gateway_down_{state}", audience="admin"))
        except Exception as exc:
            system_log.debug("public-gateway check failed: %s", exc)
        return alerts

    def _check_scan_timeouts(self) -> list[Alert]:
        """WARNING when scans keep exceeding their cap.

        A scan timeout is deliberately non-fatal — a slow exchange must not
        take the tick loop down with it, because monitoring money already at
        risk matters more than finding new entries. But non-fatal must never
        mean invisible: the bot would look perfectly healthy while silently
        finding nothing, which is exactly the quiet degradation this codebase
        refuses to ship. Edge-triggered on the repeat count, so one slow scan
        says nothing and a PATTERN pages once.
        """
        alerts: list[Alert] = []
        try:
            pt = getattr(self.engine, "_last_phase_timeout", None)
            if not isinstance(pt, dict) or pt.get("phase") != "scan":
                self._scan_timeout_alerted_at = None
                return alerts
            count = int(pt.get("count") or 0)
            if count < self.SCAN_TIMEOUT_ALERT_AT:
                return alerts
            if self._scan_timeout_alerted_at == count:
                return alerts
            self._scan_timeout_alerted_at = count
            cap = float(pt.get("cap_s") or 0)
            sep = "\u2500" * 16
            alerts.append(Alert(
                alert_type="SCAN_TIMEOUT", severity="WARNING",
                title="Scans are timing out",
                body=(
                    "\U0001f7e0 <b>SCANS TIMING OUT</b>\n"
                    f"{sep}\n"
                    f"The market scan has exceeded its {cap:.0f}s cap "
                    f"<b>{count}</b> times in a row.\n"
                    "New entries are not being found. Open positions are "
                    "still monitored \u2014 the tick loop is intact.\n"
                    "Usually exchange/data latency rather than the bot.\n"
                    f"{sep}\n"
                    "\U0001f449 /status \u2014 engine health\n"
                    "\U0001f449 /fullscan \u2014 force a deep sweep"),
                dedup_key="scan_timeout", audience="admin"))
        except Exception as exc:
            system_log.debug("scan-timeout check failed: %s", exc)
        return alerts

    # A hung tick (a blocked await that never raises) increments no failure
    # counter and is invisible to _check_tick_failures above. This watches the
    # tick loop's START stamp instead. Threshold must clear the worst
    # LEGITIMATE gap — the tick loop backs off up to 300s between failed
    # ticks. The other legitimate gap — the smart-scan quiet-market sleep,
    # whose max (600s default, env-tunable higher) can meet or EXCEED this
    # threshold — is handled precisely instead of by inflating the constant:
    # the engine stamps _next_tick_due_ts before every inter-tick sleep, and
    # time inside a declared sleep (+ grace) never counts as a stall.
    # Root-caused from a production false alarm (15s tick + 600s planned
    # sleep = 615s "stall").
    # Consecutive scan timeouts before paging. One slow scan is weather;
    # three in a row is a condition.
    SCAN_TIMEOUT_ALERT_AT = 3
    TICK_STALL_THRESHOLD_S = 600.0
    TICK_DUE_GRACE_S = 120.0

    @staticmethod
    def _is_tick_stalled(last_started: "float | None", now: float,
                         threshold: float,
                         next_due: "float | None" = None,
                         grace: float = TICK_DUE_GRACE_S) -> bool:
        """Pure staleness predicate. None last_started = engine not started
        yet — never stale (the documented monotonic None-sentinel rule).
        next_due = the engine's declared wake-up time: being inside a planned
        sleep (+ grace) is healthy, not a stall; None falls back to the
        threshold-only rule."""
        if last_started is None or threshold <= 0:
            return False
        if (now - last_started) <= threshold:
            return False
        if next_due is not None and now <= next_due + grace:
            return False
        return True

    @staticmethod
    def _frame_summaries(frames: "list[Any]") -> "list[str]":
        """['engine.py:2182 in run', …] oldest → newest — the LAST line is
        the await the coroutine is parked on."""
        out: list[str] = []
        for f in frames:
            try:
                code = f.f_code
                fname = str(code.co_filename).replace("\\", "/").rsplit("/", 1)[-1]
                out.append(f"{fname}:{f.f_lineno} in {code.co_name}")
            except Exception:
                continue
        return out

    @staticmethod
    def _await_chain_frames(task: "Any", max_depth: int = 60) -> "list[Any]":
        """Every frame from the task's outermost coroutine down to the await
        it is actually parked on.

        WHY THIS EXISTS (production incident, 2026-07-28): the diagnosis used
        Task.get_stack() alone and reported a ONE-FRAME stack —
        "engine.py:2226 in run" — for a real 900s hang. That is the line
        `await self._tick_guarded()`: the outermost suspension point, and
        nothing about where the tick actually parked. get_stack() does NOT
        descend into nested awaited coroutines; a self-diagnosing alert that
        cannot name the culprit is a stall alert with the diagnosis missing.

        The chain has to be walked explicitly: a suspended coroutine exposes
        what it awaits as `cr_await` (async generators: `ag_await`, legacy
        generators: `gi_yieldfrom`). Following that link yields the real
        innermost frame. Cycle-guarded and depth-capped; a Future/Task at the
        end of the chain simply terminates the walk (it has no frame).
        """
        frames: list[Any] = []
        seen: set[int] = set()
        try:
            obj = task.get_coro()
        except Exception:
            return frames
        depth = 0
        while obj is not None and depth < max_depth and id(obj) not in seen:
            seen.add(id(obj))
            depth += 1
            fr = (getattr(obj, "cr_frame", None)
                  or getattr(obj, "gi_frame", None)
                  or getattr(obj, "ag_frame", None))
            if fr is not None:
                frames.append(fr)
            nxt = (getattr(obj, "cr_await", None)
                   or getattr(obj, "ag_await", None)
                   or getattr(obj, "gi_yieldfrom", None))
            if nxt is None:
                # A Task/Future ends the coroutine chain — but a Task wraps
                # its own coroutine, so step into it rather than stopping at
                # a name-less boundary.
                inner = getattr(obj, "get_coro", None)
                nxt = inner() if callable(inner) else None
            obj = nxt
        return frames

    def _stall_diagnosis(self) -> "list[str]":
        """Best-effort stack of the engine's hung run/tick task.

        The monitor shares the engine's event loop, so when TICK_STALL fires
        the loop is demonstrably alive and the hang is a parked await — whose
        suspended frames are readable in place. The engine task is the one
        whose OUTERMOST frame is Engine.run (a stuck post-tick maintenance
        await still matches; '_tick' alone would not).

        Task.get_stack() identifies the task but reports only that outermost
        frame, so the DEEP chain comes from _await_chain_frames — the line
        that actually names the parked call. Falls back to the shallow stack
        if the walk yields nothing. Fail-open: any error returns [].
        """
        try:
            for task in asyncio.all_tasks():
                try:
                    frames = task.get_stack()
                except Exception:
                    continue
                if not frames:
                    continue
                code = frames[0].f_code
                if code.co_name == "run" and str(code.co_filename).endswith("engine.py"):
                    deep = self._await_chain_frames(task)
                    return self._frame_summaries(deep or frames)
        except Exception:
            pass
        return []

    def _check_engine_tick_stale(self) -> list[Alert]:
        """CRITICAL when the engine tick loop has not STARTED a tick for far
        longer than any legitimate backoff — a hang, not a crash (crashes are
        counted and caught by _check_tick_failures). Edge-triggered: fires once
        per stall, re-arms when the loop moves again."""
        alerts: list[Alert] = []
        last = getattr(self.engine, "_last_tick_started_ts", None)
        stalled = self._is_tick_stalled(
            last, time.monotonic(), self.TICK_STALL_THRESHOLD_S,
            next_due=getattr(self.engine, "_next_tick_due_ts", None))
        # One hang, one page. The alert is edge-triggered, but re-arming on
        # "predicate reads healthy" let a moving _next_tick_due_ts re-arm it
        # DURING a hang: the operator got repeated CRITICAL pages 13s apart
        # for one stall (2026-07-28). Re-arm only when the tick has actually
        # MOVED — a changed _last_tick_started_ts is the only proof of that.
        if stalled and self._tick_stale_alerted_for != last:
            self._tick_stale_alerted_for = last
            self._tick_stale_alerted = True
            age = time.monotonic() - last
            # Self-diagnosing alert: capture WHERE the loop is parked. Full
            # chain to the system log; the innermost await into the alert so
            # the operator (and the next debugging session) see the culprit
            # line without shelling into the host.
            stack = self._stall_diagnosis()
            if stack:
                system_log.error(
                    "TICK_STALL stack (oldest → newest): %s", " <- ".join(stack))
            hung_at = (f"\n\nHung awaiting: {stack[-1]}" if stack else "")
            alerts.append(Alert(
                alert_type="TICK_STALL",
                severity="CRITICAL",
                title="Engine loop stalled",
                body=(f"The engine tick loop has not started a cycle for "
                      f"{age:.0f}s (threshold {self.TICK_STALL_THRESHOLD_S:.0f}s). "
                      f"This looks like a HANG, not a crash: positions are NOT "
                      f"being monitored. Check the process and consider a restart."
                      f"{hung_at}"),
                dedup_key="tick_stall", audience="admin",
            ))
        elif not stalled and last != self._tick_stale_alerted_for:
            self._tick_stale_alerted = False
            self._tick_stale_alerted_for = None
        return alerts

    def _check_warning_rate_breaker(self) -> list[Alert]:
        """Alert when the infrastructure warning-rate breaker trips — signal
        generation is being suppressed by repeated errors (API/auth/WS)."""
        alerts: list[Alert] = []
        try:
            tripped = bool(getattr(self.engine.risk, "warning_rate_breaker_active", False))
            if tripped and not self._last_warn_rate:
                key = getattr(self.engine.risk, "_warning_rate_trip_key", "")
                # What the engine MEASURED, instead of a subsystem guessed at.
                # This alert said "Usually transient (exchange API / WS)" —
                # naming a subsystem from nothing, on the alert that tells an
                # operator new entries are suppressed. For the commonest
                # trigger, engine_tick_failure, the truth was a phase timeout:
                # `_phase` re-raises on the analyze cap and the tick-failure
                # machinery counts it, so /status said "Tick phase timed out:
                # analyze x5" while this alert said "exchange". Two halves of
                # one event, on two surfaces, never joined.
                _tick = tick_error_line(
                    getattr(self.engine, "_last_tick_error", None))
                _cause = _tick or (
                    "No error detail was recorded for it. It clears as the "
                    "error rate falls.")
                alerts.append(Alert(
                    alert_type="WARNING_RATE", severity="WARNING",
                    title="Warning-rate breaker tripped",
                    body=(
                        "\U0001f7e0 <b>WARNING-RATE BREAKER TRIPPED</b>\n"
                        "────────────────\n"
                        "Repeated infrastructure warnings have <b>suppressed new "
                        "entries</b> (existing positions are still monitored).\n"
                        f"- Trigger: <code>{key or 'n/a'}</code>\n"
                        f"{_cause}\n\n"
                        "It clears as the error rate falls.\n"
                        "────────────────\n"
                        "\U0001f449 /status — review engine health"),
                    dedup_key="warn_rate_tripped", audience="admin"))
            self._last_warn_rate = tripped
        except Exception as exc:
            system_log.debug("warning-rate check failed: %s", exc)
        return alerts

    def _check_llm_degraded(self) -> list[Alert]:
        """Alert when the LLM brain has gone offline — every provider failed for
        N consecutive theses and the analyzer is running on the rule engine. This
        is the live "free-tier quota exhausted" signature that was previously
        silent: the bot keeps trading, but blind, on the rule engine only. Fires
        once when the streak crosses the threshold, and once more (INFO) when a
        live provider answers again. Rule-engine-by-design never trips it."""
        alerts: list[Alert] = []
        try:
            if not CONFIG.analyzer.llm_degraded_alert_enabled:
                return alerts
            analyzer = getattr(self.engine, "analyzer", None)
            if analyzer is None or not hasattr(analyzer, "llm_health"):
                return alerts
            health = analyzer.llm_health()
            streak = int(health.get("degraded_streak", 0) or 0)
            min_streak = int(getattr(
                CONFIG.analyzer, "llm_degraded_alert_min_streak", 3) or 3)
            degraded = streak >= min_streak
            if degraded and not self._last_llm_degraded:
                mins = float(health.get("degraded_seconds", 0.0) or 0.0) / 60.0
                # WHAT WAS TRIED, and WHAT THE ERROR READS AS. Both come from
                # bot/llm/failure_cause.py, and both replace a sentence this
                # card used to assert without measuring. The old headline said
                # "Every LLM provider has failed" for a chain in which a
                # provider with no key was `continue`d past and never
                # contacted; the old action line said "Add or rotate an LLM API
                # key (paid tier avoids the daily quota wall)" unconditionally,
                # and printed that under a Cloudflare 1033 — a tunnel that is
                # not connected, where no key changes anything. Worse, the
                # branch that ran when NO error was recorded asserted the quota
                # wall outright: the emptiest evidence produced the most
                # specific diagnosis.
                last_error = str(health.get("last_error") or "")
                aged = f" (~{mins:.0f} min)" if mins >= 1 else ""
                coverage = _fc.chain_coverage_sentence(
                    health.get("chain_walk"), streak, aged)
                alerts.append(Alert(
                    alert_type="LLM_DEGRADED", severity="CRITICAL",
                    title="LLM brain offline",
                    body=(
                        f"{_llm_offline_head()}\n"
                        "────────────────\n"
                        f"{coverage}\n"
                        f"{_llm_offline_effect()}\n\n"
                        + (("Primary provider's error: <code>"
                            + _html.escape(last_error[:160])
                            + "</code>\n") if last_error else "")
                        + _fc.cause_line(last_error) + "\n"
                        "────────────────\n"
                        "\U0001f449 " + _fc.cause_action(last_error) + "\n"
                        "\U0001f449 /llmstatus — current provider + key"),
                    dedup_key="llm_degraded",
                    # OPERATOR INFRASTRUCTURE. The two actions this card asks
                    # for — rotate an API key, run /llmstatus — are things only
                    # the operator can do, and `last_error` is a raw provider
                    # string that has no business on a user's screen. A trader
                    # who ran /watch on to hear about their positions was being
                    # told to top up somebody else's LLM billing.
                    audience="admin"))
            elif not degraded and self._last_llm_degraded:
                alerts.append(Alert(
                    alert_type="LLM_RESTORED", severity="INFO",
                    title="LLM brain restored",
                    body="✅ <b>LLM brain restored</b> — a provider answered "
                         "again. " + _llm_restored_effect(),
                    dedup_key="llm_restored",
                    # Same audience as the alert it clears. An all-clear that
                    # reaches a wider audience than the warning is its own
                    # small dishonesty: it answers a question those readers
                    # were never asked.
                    audience="admin"))
            self._last_llm_degraded = degraded
        except Exception as exc:
            system_log.debug("llm-degraded check failed: %s", exc)
        return alerts

    def _check_ws_health(self) -> list[Alert]:
        """Alert when the price WebSocket has been disconnected for a sustained
        window in live mode (SL/TP monitoring falls back to slower REST polling)."""
        alerts: list[Alert] = []
        try:
            if not CONFIG.is_live():
                return alerts
            ws = getattr(self.engine, "ws_feed", None)
            if ws is None:
                return alerts
            connected = bool(ws.is_connected())
            now = time.monotonic()
            if not connected:
                if self._ws_down_since == 0.0:
                    self._ws_down_since = now
                # Alert once it's been down for > 5 minutes.
                if (now - self._ws_down_since) > 300 and self._last_ws_ok:
                    self._last_ws_ok = False
                    alerts.append(Alert(
                        alert_type="WS_DOWN", severity="WARNING",
                        title="Price feed disconnected",
                        body=(
                            "\U0001f7e0 <b>PRICE WEBSOCKET DISCONNECTED</b>\n"
                            "────────────────\n"
                            "The real-time price feed has been down for "
                            "&gt;5 minutes. SL/TP monitoring is on slower REST "
                            "polling until it reconnects.\n"
                            "────────────────\n"
                            "\U0001f449 /health — check system vitals"),
                        dedup_key="ws_down", audience="admin"))
            else:
                if not self._last_ws_ok:
                    alerts.append(Alert(
                        alert_type="WS_UP", severity="INFO",
                        title="Price feed reconnected",
                        body="✅ <b>Price WebSocket reconnected</b> — "
                             "real-time monitoring restored.",
                        dedup_key="ws_up", audience="admin"))
                self._ws_down_since = 0.0
                self._last_ws_ok = True
        except Exception as exc:
            system_log.debug("ws-health check failed: %s", exc)
        return alerts

    @staticmethod
    def _stale_balance_threshold_s() -> float:
        """Alert only past the WORST legitimate refresh gap. The engine
        refreshes the cache once per tick, and the smart scan legitimately
        sleeps up to smart_scan_max_interval (default 600s) in quiet markets
        — plus the tick's own scan time on top. The previous fixed 300s
        threshold was HALF the configured quiet-market sleep, so every calm
        stretch re-fired a false 'stale balance' alarm (live incident,
        2026-07-20: two spurious alerts ~30min apart on a healthy bot). Same
        headroom reasoning as TICK_STALL_THRESHOLD_S (2x its cap)."""
        try:
            max_interval = float(getattr(
                CONFIG.adaptive, "smart_scan_max_interval", 600) or 600)
        except Exception:
            max_interval = 600.0
        return max(900.0, 1.5 * max_interval)

    def _check_stale_balance(self) -> list[Alert]:
        """Alert when the live balance cache is very stale — position sizing may
        be based on out-of-date equity."""
        alerts: list[Alert] = []
        try:
            if not CONFIG.is_live():
                return alerts
            ts = float(getattr(self.engine, "_live_balance_cache_ts", 0.0) or 0.0)
            if ts <= 0:
                return alerts
            age = time.monotonic() - ts
            if age > self._stale_balance_threshold_s():
                alerts.append(Alert(
                    alert_type="STALE_BALANCE", severity="WARNING",
                    title="Live balance stale",
                    body=(
                        "\U0001f7e0 <b>LIVE BALANCE CACHE STALE</b>\n"
                        "────────────────\n"
                        f"Exchange equity hasn't refreshed in <code>{age/60:.0f} min</code>. "
                        "Position sizing may use out-of-date equity.\n"
                        "────────────────\n"
                        "\U0001f449 /livebalance — force a refresh"),
                    dedup_key="stale_balance", audience="admin"))
        except Exception as exc:
            system_log.debug("stale-balance check failed: %s", exc)
        return alerts

    def _check_unprotected_positions(self) -> list[Alert]:
        """CRITICAL alert (live only) when an open position has NO exchange
        stop-loss after the grace window — i.e. SL placement / self-heal FAILED
        and the position is live with no venue-side protection. A naked leveraged
        perp is account-threatening and was otherwise only logged. Independent of
        the executor's check_positions message flow, so it can't be mislabeled or
        missed. Covers every executor (operator + per-user)."""
        alerts: list[Alert] = []
        try:
            if not CONFIG.is_live():
                return alerts
            grace = float(getattr(CONFIG.execution, "unprotected_alert_grace_seconds", 120.0))
            executors = []
            try:
                executors = list(self.engine._all_live_executors())
            except Exception:
                ex = getattr(self.engine, "live_executor", None)
                if ex is not None:
                    executors = [ex]
            now = datetime.now(UTC)
            for ex in executors:
                # WHOSE ACCOUNT THIS EXECUTOR IS. `account_risk_overview`
                # already reads it exactly this way and documents None as the
                # operator. A user's naked position is theirs to be told
                # about; the operator's is an operator fact and takes the
                # audience that already means that — the body carries the
                # venue's rejection of that account's order and tells the
                # reader to go and place a stop on it by hand, which is not a
                # thing any other watching chat can do.
                acct = getattr(ex, "user_id", None)
                for pos in (getattr(ex, "open_positions", []) or []):
                    if getattr(pos, "status", "") != "open":
                        continue
                    from bot.core.position_telemetry import entered_at
                    opened_at = entered_at(pos)
                    age = (now - opened_at).total_seconds() if opened_at else 1e9
                    has_sl = bool(getattr(pos, "sl_order_id", None))
                    marked = bool(getattr(pos, "unprotected", False))
                    # Unprotected = no exchange stop (or explicitly flagged) AND
                    # past the placement grace, so self-heal has had its chance.
                    if age < grace or (has_sl and not marked):
                        continue
                    sym = getattr(pos, "symbol", "?")
                    tid = getattr(pos, "trade_id", sym)
                    sl = getattr(pos, "stop_loss", 0.0) or 0.0
                    direction = getattr(pos, "direction", "")
                    # A stop of 0 is NONE ON RECORD, not a price. It printed as
                    # "Intended stop: $0.0000" above "Self-heal keeps retrying",
                    # and self-heal cannot place a stop it has no level for
                    # (8 October: a stale record of a position another executor
                    # had already closed). Say which of the two this is.
                    if sl > 0:
                        stop_line = f"- Intended stop: <code>${sl:,.4f}</code>\n"
                        heal_line = ("- Self-heal keeps retrying and the local price check is the "
                                     "only backstop — a gap/outage could run it unbounded.\n")
                    else:
                        stop_line = "- No stop on record: the bot has no level to place.\n"
                        heal_line = ("- Self-heal cannot place a stop it has no level for. If the "
                                     "exchange shows no such position, this is a stale record, "
                                     "not a live one.\n")
                    # Surface the LAST venue rejection reason for this symbol so
                    # the operator can tell a transient retry apart from a hard
                    # rejection (min-size / wrong-symbol / bad tick) that needs a
                    # different manual fix — not just "it's naked". Best-effort.
                    reason = ""
                    try:
                        _r = venue_reason(ex._last_sltp_reason(sym))
                        if _r:
                            # Not "the venue rejected it": three of the four
                            # things `_note_sltp_error` records are the bot's
                            # own words or a network fault.
                            reason = (f"- Stop placement was refused: "
                                      f"<code>{_r}</code>\n")
                    except Exception:
                        reason = ""
                    alerts.append(Alert(
                        alert_type="POSITION_UNPROTECTED", severity="CRITICAL",
                        # The account, and a CONSTANT audience for when there
                        # is none. `user_id` wins in `_recipients_for`, so a
                        # user's naked position reaches that user and the
                        # operator's reaches the operator.
                        #
                        # The audience must not be an expression. This file's
                        # own ratchet reads it by AST and scores any
                        # non-Constant as "all", so `"all" if acct else
                        # "admin"` records "all" while the runtime sends
                        # "admin" — a false acquittal inside the one test that
                        # owns the decision. That trap is written down in
                        # CLAUDE.md, from a conditional audience built and
                        # reverted for it, and the first draft of this line
                        # walked into it anyway.
                        user_id=str(acct) if acct else None,
                        audience="admin",
                        title=f"Unprotected: {sym}",
                        body=(
                            "\U0001f6a8 <b>POSITION UNPROTECTED — NO EXCHANGE STOP</b>\n"
                            "────────────────\n"
                            f"- {sym} <b>{direction}</b> "
                            f"open <code>{age/60:.0f} min</code> with NO venue stop-loss.\n"
                            + stop_line + reason + heal_line +
                            "────────────────\n"
                            "\U0001f449 Place a stop on Bitget manually now.\n"
                            "\U0001f449 /livepositions — review · /health — vitals"),
                        dedup_key=f"unprotected_{tid}"))
        except Exception as exc:
            system_log.debug("unprotected-position check failed: %s", exc)
        return alerts

    def _check_slippage(self) -> list[Alert]:
        """Alert (live only) when a symbol's mean absolute slippage drifts above
        the configured threshold, once it has enough recorded fills. Execution
        quality silently drains equity over many trades — surfacing it lets the
        operator switch to limit orders, trim size, or drop the symbol."""
        alerts: list[Alert] = []
        try:
            if not CONFIG.is_live():
                return alerts
            tracker = getattr(self.engine, "slippage", None)
            if tracker is None:
                return alerts
            _exec = getattr(CONFIG, "execution", None)
            if _exec is None:
                return alerts
            thresh = float(getattr(_exec, "slippage_alert_mean_pct", 0.20))
            min_trades = int(getattr(_exec, "slippage_alert_min_trades", 10))
            for symbol, stats in (tracker.get_all_stats() or {}).items():
                if stats.total_trades < min_trades:
                    continue
                if stats.mean_slippage_pct <= thresh:
                    continue
                alerts.append(Alert(
                    alert_type="SLIPPAGE_HIGH", severity="WARNING",
                    # Dollars lost on the OPERATOR's own fills — live-only,
                    # off `engine.slippage`, and this method's own docstring
                    # says it exists so "the operator" can switch to limit
                    # orders, trim size or drop the symbol. None of those is a
                    # thing another watching chat can do.
                    audience="admin",
                    title=f"High slippage: {symbol}",
                    body=(
                        "\U0001f7e0 <b>EXECUTION SLIPPAGE ELEVATED</b>\n"
                        "────────────────\n"
                        f"- Symbol: <code>{symbol}</code>\n"
                        f"- Mean slippage: <code>{stats.mean_slippage_pct:.3f}%</code> "
                        f"(&gt; {thresh:.3f}% limit)\n"
                        f"- p95: <code>{stats.p95_slippage_pct:.3f}%</code>\n"
                        f"- Fills: <code>{stats.total_trades}</code>, "
                        f"adverse <code>{stats.adverse_count}</code>\n"
                        f"- Est. lost: <code>${stats.total_slippage_usd:,.2f}</code>\n"
                        "────────────────\n"
                        "\U0001f449 Consider limit orders, smaller size, or dropping "
                        "this symbol.\n"
                        "\U0001f449 /slippage — full execution-quality report"),
                    # Dedup per symbol; the 5-min cooldown prevents repeat spam.
                    dedup_key=f"slippage_high_{symbol}"))
        except Exception as exc:
            system_log.debug("slippage check failed: %s", exc)
        return alerts

    def _check_macro_calendar_stale(self) -> list[Alert]:
        """Alert when the macro calendar is EXHAUSTED — the hardcoded schedule has
        aged out, so all macro event protection (FOMC/CPI lockdowns) has silently
        disappeared. With the fail-safe ON the risk engine is now blocking new
        entries (BLACKOUT); either way the operator must refresh the schedule."""
        alerts: list[Alert] = []
        try:
            cal = getattr(self.engine, "macro_calendar", None)
            if cal is None or not hasattr(cal, "is_exhausted"):
                return alerts
            if not cal.is_exhausted():
                return alerts
            fail_closed = bool(getattr(
                CONFIG.risk, "macro_calendar_fail_closed_when_stale", True))
            posture = (
                "New entries are <b>blocked</b> (BLACKOUT) until refreshed."
                if fail_closed else
                "Event protection is <b>OFF</b> (fail-closed disabled) — trades "
                "are running with no macro lockdown."
            )
            alerts.append(Alert(
                alert_type="MACRO_CALENDAR_STALE", severity="CRITICAL",
                title="Macro calendar exhausted",
                body=(
                    "\U0001f7e0 <b>MACRO CALENDAR EXHAUSTED</b>\n"
                    "────────────────\n"
                    "Every scheduled macro event is now in the past — there are "
                    "no future FOMC/CPI/PCE/NFP events to gate against. The "
                    "hardcoded schedule needs regenerating.\n"
                    f"{posture}\n"
                    "────────────────\n"
                    "\U0001f449 Refresh the macro schedule (extend the calendar "
                    "or wire a live feed)."),
                dedup_key="macro_calendar_stale", audience="admin"))
        except Exception as exc:
            system_log.debug("macro-calendar-stale check failed: %s", exc)
        return alerts

    def _held_base_assets(self) -> list[str]:
        """Symbols currently held across every book `_position_walk` reads
        (the live books in live mode too), as the analyzer sees them (e.g.
        'BTC/USDT'). Biases the news refresh toward what is held."""
        out: list[str] = []
        try:
            for _owner, _op, pos in self._position_walk():
                asset = _pos_asset(pos)
                if asset:
                    out.append(asset)
        except Exception:
            pass
        return out

    async def _refresh_news_radar(self) -> None:
        """Throttled, best-effort refresh of the shared news radar so the
        stand-down PUSH check has current headlines. The radar self-throttles
        (NEWS_REFRESH_MIN_SEC) and never raises; pulls only PUBLIC RSS (§4)."""
        try:
            from bot.core.news import NewsRadar
            if not NewsRadar.enabled():
                return
            radar = getattr(self.engine, "_news_radar", None)
            if radar is None:
                radar = self.engine._news_radar = NewsRadar()
            # Bias the symbol match toward what we hold; fall back to majors so
            # the radar still populates when the book is flat.
            held = self._held_base_assets() or ["BTC/USDT", "ETH/USDT", "SOL/USDT"]
            await radar.refresh(symbols=held)
        except Exception as exc:
            system_log.debug("news refresh failed: %s", exc)

    def _check_news_standdown(self) -> list[Alert]:
        """Advisory PUSH: when a FRESH (≤1h) HIGH-impact headline names an asset
        the book holds, nudge the operator to review it. Makes the existing
        pull-only stand-down proactive. Each headline alerts EXACTLY once.

        News stays ADVISORY — this NEVER blocks, sizes, or moves an order (that
        remains the macro gate's job). Gate: NEWS_STANDDOWN_ALERTS (default ON)."""
        alerts: list[Alert] = []
        try:
            from bot.core.news import NewsRadar
            if not NewsRadar.enabled():
                return alerts
            if str(os.getenv("NEWS_STANDDOWN_ALERTS", "1")).strip().lower() in (
                    "0", "false", "no", "off"):
                return alerts
            radar = getattr(self.engine, "_news_radar", None)
            if radar is None:
                return alerts
            # WHO HOLDS EACH BASE, not only what is held. The alert says "a
            # position YOU hold", and it went to every watching chat and the
            # public feed whoever held it: a practice book's PEPE reached a
            # watcher holding nothing, and "High-impact news · PEPE" reached
            # the landing page -- a symbol one person holds. One alert per
            # holder, scoped the way the proximity alerts are
            # (`_position_walk`): a person's book to that person, the
            # operator's live book to the operator, the shared paper book to
            # every watcher as before.
            from bot.core.news import _base_asset
            holders: dict = {}
            for owner, operator_book, pos in self._position_walk():
                base = _base_asset(_pos_asset(pos))
                if base and (owner, operator_book) not in holders.setdefault(base, []):
                    holders[base].append((owner, operator_book))
            if not holders:
                return alerts
            recs = radar.standdown(list(holders), time.time())
            for rec in recs[:5]:                     # cap per cycle — no burst spam
                url = rec.get("url", "") or ""
                sym = rec.get("symbol", "?")
                headline = _html.escape(rec.get("headline", "") or "")
                src = _html.escape(rec.get("source", "") or "")
                age_min = max(1, int(rec.get("age_sec", 0)) // 60)
                link = f'\n\U0001f517 {_html.escape(url)}' if url else ""
                title = f"High-impact news · {sym}"
                body = (
                    f"\U0001f4f0 <b>NEWS ON A POSITION YOU HOLD</b> — {_html.escape(sym)}\n"
                    "────────────────\n"
                    f"<b>{headline}</b>\n"
                    f"<i>{src} · {age_min}m ago</i>{link}\n"
                    "────────────────\n"
                    "\U0001f449 Review it — consider tightening the stop or "
                    "trimming. <b>Advisory only</b>; nothing was changed or "
                    "moved.\n"
                    "\U0001f449 /news — full radar")
                for owner, operator_book in holders.get(sym, []):
                    holder = "operator" if operator_book else (owner or "shared")
                    key = f"{url}|{sym}|{holder}"
                    if key in self._news_alerted:
                        continue
                    self._remember_once(self._news_alerted, key)
                    # Once-only via _news_alerted; dedup_key adds the 5-min floor.
                    if operator_book:
                        alerts.append(Alert(
                            alert_type="NEWS_STANDDOWN", severity="WARNING",
                            audience="admin", title=title, body=body,
                            dedup_key=f"news_standdown_{key}"))
                    else:
                        alerts.append(Alert(
                            alert_type="NEWS_STANDDOWN", severity="WARNING",
                            user_id=owner, title=title, body=body,
                            dedup_key=f"news_standdown_{key}"))
        except Exception as exc:
            system_log.debug("news-standdown check failed: %s", exc)
        return alerts

    @staticmethod
    def _remember_once(seen: dict, key: str, cap: int = 500) -> None:
        """Record `key` in an insertion-ordered once-only set, oldest evicted.

        A DICT, NOT A SET, AND THAT IS THE ENTIRE POINT. Both call sites used a
        `set` and both claimed to drop the oldest half:

            to_remove = list(self._alerted_signals)[:250]      # volume spikes
            self._news_alerted = set(list(self._news_alerted)[-250:])   # news

        A set has no insertion order, so `list(a_set)` is hash order and each
        of those dropped an ARBITRARY half. Driven: seeding 500 keys and adding
        one more evicted the newest and spared 6 of the 10 oldest. The cost is
        specific — every time the cap is crossed, a random half of the symbols
        become eligible to alert again, including ones alerted seconds ago, so
        the guard against repeats re-arms itself at random. That is a slow leak
        of exactly the duplicates it exists to stop.

        One implementation for both, because two copies of a rule are two
        answers to it, and these two had already drifted into opposite slices
        (`[:250]` vs `[-250:]`) of the same non-order.
        """
        seen[key] = None
        if len(seen) > cap:
            for old in list(seen)[:len(seen) - cap // 2]:
                seen.pop(old, None)

    def _check_volume_spikes(self) -> list[Alert]:
        """One digest for every volume spike in this pass, not one card each.

        THE ANOMALY PATH NEXT DOOR LEARNED THIS THREE TIMES AND THIS ONE NEVER
        DID. `_check_black_swan` clusters into `_anomaly_digest`, caps cards
        per tick, spends an hourly budget and attenuates a symbol whose
        reference market is shut. This method had none of it: one immediate
        Telegram card per spiking symbol, unbounded in width and in rate, with
        the only suppression being a once-per-symbol set.

        Reported live: 60+ overnight messages. The symbols were NFLX, DFEN and
        DIASTOCK — tokenised equities, which is also what `_detect_volume_spike`
        now carries a turnover floor for.

        Clustered, not dropped: every symbol still appears, on one line, in one
        message. A quiet channel must not be a claim that nothing moved — the
        same rule `_anomaly_digest` states for anomalies.
        """
        alerts: list[Alert] = []
        spiked: list[dict] = []
        try:
            # Check last scan results from the scanner cache
            if hasattr(self.engine, '_last_scan_signals'):
                for sig in self.engine._last_scan_signals:
                    if sig.volume_spike:
                        key = f"vol_spike_{sig.symbol}"
                        if key not in self._alerted_signals:
                            chg = f"{sig.change_pct_24h:+.1f}%" if sig.change_pct_24h else "N/A"
                            # None, not 0: the digest renders an em dash for a
                            # turnover nobody could read, and 0.0M is a claim.
                            vol_m = (sig.volume_usd_24h / 1_000_000
                                     if isinstance(sig.volume_usd_24h, (int, float))
                                     else None)
                            base = sig.symbol.split('/')[0] if '/' in sig.symbol else sig.symbol

                            # Direction hint from 24h change
                            if sig.change_pct_24h and sig.change_pct_24h > 0:
                                direction = "\U0001f7e2 Bullish momentum"
                            elif sig.change_pct_24h and sig.change_pct_24h < 0:
                                direction = "\U0001f534 Bearish pressure"
                            else:
                                direction = "\u26aa Neutral"

                            # Optional RSI
                            rsi = getattr(sig, 'rsi', None)
                            rsi_str = f"<code>{rsi:.1f}</code>" if rsi is not None else "—"

                            # Optional VWAP distance
                            vwap = getattr(sig, 'vwap', None)
                            if vwap and sig.price:
                                vwap_dist = ((sig.price - vwap) / vwap) * 100
                                vwap_str = f"<code>{vwap_dist:+.2f}%</code>"
                            else:
                                vwap_str = "—"

                            spiked.append({
                                "symbol": sig.symbol, "base": base, "chg": chg,
                                "vol_m": vol_m, "price": sig.price,
                                "rsi": rsi_str, "vwap": vwap_str,
                                "direction": direction,
                            })
                            self._remember_once(self._alerted_signals, key)
            if spiked:
                alerts.append(self._volume_spike_digest(spiked))
        except Exception as exc:
            logger.debug("_check_volume_spikes error: %s", exc)
        return alerts

    #: Spikes carded individually inside the digest before the tail collapses
    #: to a name list. Six rows is about a phone screen; past that the detail
    #: is not read and the message is just long.
    _SPIKE_ROWS_IN_DIGEST = 6

    @staticmethod
    def _volume_spike_digest(spiked: list[dict]) -> Alert:
        """One message for every spike this pass, loudest turnover first.

        STABLE DEDUP KEY, and that is the half the previous attempt at
        clustering anomalies got wrong — see `_anomaly_digest`, which records
        it: a key carrying the membership changes on every pass during exactly
        the event it is meant to suppress, so every digest reads as a first
        sighting and no repeat window ever applies. The membership is
        deliberately NOT in this key either.
        """
        # An unreadable turnover sorts LAST rather than as a zero. The honesty
        # ratchet caught `float(d.get("vol_m") or 0.0)` here on the commit that
        # added it — in the digest written to stop this very class of noise —
        # and a missing figure sorting as break-even alongside a measured 0.0
        # is the shape, even in a sort key: it decides which symbols get a card
        # and which collapse into the tail count.
        def _turnover(d: dict) -> tuple[int, float]:
            v = d.get("vol_m")
            if v is None:
                return (1, 0.0)               # unknown: after everything known
            try:
                f = float(v)
            except (TypeError, ValueError):
                return (1, 0.0)
            return (0, -f) if f == f else (1, 0.0)

        rows = sorted(spiked, key=_turnover)
        lines = []
        for d in rows[:ProactiveMonitor._SPIKE_ROWS_IN_DIGEST]:
            # GUARD AT THE BOUNDARY, not at each of four call sites — the
            # `_fmt_price(None)` lesson. Making the SORT three-valued and
            # leaving the RENDERER two-valued turns a wrong number into a
            # broken card: `f"{None:,.1f}"` raises, and this whole message is
            # inside the monitor's try/except, so the digest would vanish
            # silently and take every spike in the pass with it.
            known, neg = _turnover(d)
            vol_txt = "\u2014" if known else f"${-neg:,.1f}M"
            px = d.get("price")
            px_txt = f"${px:,.4g}" if isinstance(px, (int, float)) else "\u2014"
            lines.append(
                f"- <b>{d['symbol']}</b> {d['direction']}\n"
                f"  <code>{px_txt}</code> ({d['chg']}) · vol "
                f"<code>{vol_txt}</code> · RSI {d['rsi']} · "
                f"vs VWAP {d['vwap']}")
        tail = rows[ProactiveMonitor._SPIKE_ROWS_IN_DIGEST:]
        if tail:
            names = ", ".join(d["symbol"] for d in tail[:14])
            lines.append(f"<i>+{len(tail)} more: <code>{names}</code>"
                         + ("\u2026" if len(tail) > 14 else "") + "</i>")
        ts = datetime.now(UTC).strftime("%H:%M:%S UTC")
        top = rows[0]
        return Alert(
            alert_type="VOLUME_SPIKE",
            severity="WARNING",
            title=f"Volume spikes: {len(rows)} symbol"
                  f"{'' if len(rows) == 1 else 's'}",
            body=(
                "\U0001f4a5 <b>VOLUME SPIKE DIGEST</b>\n"
                + "\u2500" * 16 + "\n"
                f"- Symbols: <code>{len(rows)}</code>\n"
                f"- As of: <code>{ts}</code>\n\n"
                + "\n".join(lines) + "\n"
                + "\u2500" * 16 + "\n"
                "\u26a0\ufe0f OBSERVATIONS, not actions \u2014 nothing was traded, "
                "moved or halted. Turnover above its own recent average is a "
                "place to look, not a signal.\n"
                f"\U0001f449 Say \"analyze {top['base']}\" for the loudest one\n"
                "\U0001f449 /status \u2014 check engine state"
            ),
            # NOT keyed on the membership: that is the thing that churns.
            dedup_key="vol_spike_DIGEST",
        )

    def _check_black_swan(self) -> list[Alert]:
        """Alert on black-swan detector triggers.

        This ran on every pass of the alert pipeline and returned [] every
        time, because nothing ever set `engine.black_swan` — `hasattr` was
        always False. Now that the detector is constructed in Engine.__init__,
        this code executes for the first time, and it had a bug that could only
        have been found by executing it: `AnomalyAlert.severity` is a FLOAT in
        [0, 1] (`Field(ge=0.0, le=1.0)`), not the string "SEVERE". The
        comparison was always False, so a genuine flash-crash alert would have
        rendered as an orange WARNING. Compared against `_HALT_SEVERITY` — the
        same 0.8 the detector itself uses to decide `halt_recommended` — so the
        alert's colour and the detector's own escalation cannot disagree.
        """
        alerts: list[Alert] = []
        # Initialised BEFORE the try, not read out of `locals()` at the end:
        # it is set inside the block and read after it, which is the exact
        # shape that left `fw_verdict` undefined on the web gateway when
        # something finally read it. The same mistake twice in one session is
        # the one worth writing down.
        _scope_note = ""
        try:
            from bot.core.black_swan import _HALT_SEVERITY
            if not hasattr(self.engine, "black_swan"):
                return []
            raw_alerts = list(self.engine.black_swan.active_alerts)
            if not raw_alerts:
                return []

            # ── THE OPERATOR'S TWO DIALS, APPLIED ONCE ──────────────────────
            # Here, before the severity split, because every message this
            # method can produce — the severe cards, the "+N more" line and
            # the digest — derives from `raw_alerts`. Filtering downstream
            # would mean three filters and three chances to disagree.
            #
            # THE REPORT THAT CAUSED THIS: four messages in fifteen minutes
            # across WLFI, LAB, PENDLE, PUMP, RAVE, UNI, ATOM, BCH, BNB and
            # XPL, none of which the operator held. Every control this file
            # already had bounds VOLUME — per tick, per hour, per repeat — and
            # not one of them bounds RELEVANCE, so turning any of them down
            # only trades a real warning for a quieter flood of irrelevant
            # ones. `active_alerts` is the whole scanned universe and nothing
            # between it and the operator had ever asked whether the symbol
            # was one they had money in.
            from bot.core.anomaly_scope import held_symbols, is_due, scoped

            _dials = self._anomaly_dials()
            _now_dial = time.time()
            if not is_due(getattr(self, "_bs_last_message_at", None),
                       _now_dial, _dials["interval"]):
                # Nothing is LOST by waiting: `active_alerts` is a live set,
                # so a condition still standing at the next due window is
                # still reported then. The interval delays; it does not drop.
                return []
            _held = held_symbols(self.engine)
            raw_alerts, _dropped, _scope_note = scoped(
                raw_alerts, _held, _dials["scope"])
            if not raw_alerts:
                # Suppressed ENTIRELY by scope. Not a message: an operator who
                # asked to hear only about their own book has not asked to be
                # told hourly that the rest of the market exists.
                return []

            # SPLIT ON THE ONLY LINE THAT CHANGES WHAT AN OPERATOR SHOULD DO.
            # At/above _HALT_SEVERITY the detector advises HALT_NEW_TRADES and
            # the alert is worth interrupting someone for. Below it, every
            # anomaly says MONITOR or REDUCE_POSITION_SIZE — advisory, and the
            # engine acts on none of it.
            severe, mild = [], []
            for a in raw_alerts:
                (severe if float(a.severity) >= _HALT_SEVERITY else mild).append(a)

            # ── severe: one page per condition, immediately ──────────────
            # De-duplicated by symbol+type first. `active_alerts` holds one
            # row per DETECTION, not per condition, so the same symbol appears
            # several times in one pass and would otherwise page several times.
            # ONE CONDITION, ONE PAGE — and for a correlation breakdown the
            # condition is the HUB, not the symbol. A single asset decorrelating
            # from five others is five rows here and one market event; keying
            # those on the peer keeps the severe card prominent (never digested)
            # while still refusing to send it five times.
            groups: dict = {}
            for a in severe:
                kind = getattr(a.anomaly_type, "value", a.anomaly_type)
                peer = getattr(a, "peer", None)
                key = (f"bs_CORR_HUB_{peer}"
                       if kind == "CORRELATION_BREAKDOWN" and peer
                       else f"bs_{kind}_{a.symbol}")
                groups.setdefault(key, []).append(a)
            # A CAP, BECAUSE BREADTH IS ITS OWN FLOOD. The suppression above is
            # per-key and per-repeat: every group here is a FIRST sighting of a
            # distinct condition, so it pages immediately and correctly — and
            # six of them in one tick is still six messages thirty seconds
            # apart. Observed live on 2026-08-21.
            #
            # Ordered most-severe first and truncated, NOT digested: the
            # decision above to keep a severe card prominent is right, and the
            # loudest conditions are the ones worth a card each. What is
            # dropped is stated rather than silently omitted — a bounded list
            # published as though it were the whole one is the mistake this
            # repo keeps finding, and here it would read as "these are all the
            # anomalies", which is the opposite of true.
            shown, _more = select_severe_cards(
                groups, self._SEVERE_CARDS_PER_TICK)
            # …and then the hourly budget, which is what actually bounds a
            # market-wide event. See _SEVERE_CARDS_PER_HOUR for why the
            # per-tick cap alone could not: it limits how wide one burst is,
            # not how many bursts an hour holds.
            #
            # `getattr` rather than an __init__ default, matching `_bs_last`
            # above: `test_anomaly_credibility` builds this class with
            # `__new__` to exercise `_check_black_swan` without an engine, and
            # a missing attribute here would raise inside the alert path.
            #
            # THE BUDGET USED TO BE CHARGED HERE AND SPENT ON NOTHING. This
            # line assigned `self._bs_card_times` at BUILD time, and the
            # repeat filter (`_bs_is_news`, on this method's return) runs
            # AFTERWARDS. A standing severe condition is rebuilt on every
            # 30-second tick, so it was charged every tick and sent about once
            # per BLACK_SWAN_SEVERE_REPEAT — driven: one unchanged condition
            # drained the whole 8/hour allowance in FOUR MINUTES, of which one
            # card actually reached the operator. For the remaining 56 minutes
            # `room` was 0, so every genuinely NEW severe anomaly was demoted
            # to the "+N more" line and never got a card.
            #
            # That inverts the budget's purpose. It exists to stop a
            # market-wide event from paging fifty times; it was instead
            # letting the FIRST condition of the hour lock out every one after
            # it, and lowering the number would have made that strictly worse.
            #
            # The window is pruned here (cheap, and `shown` needs the room
            # count) but the CHARGE is committed at the bottom of this method,
            # against the cards that survived the news filter.
            _budget = getattr(self, "_bs_card_times", None)
            if _budget is None:
                _budget = []
            _now_ts = time.time()
            _fresh = [t for t in _budget
                      if _now_ts - t < self._SEVERE_BUDGET_WINDOW]
            shown, _more, _ = apply_hourly_budget(
                shown, _more, _fresh, _now_ts,
                self._SEVERE_CARDS_PER_HOUR, self._SEVERE_BUDGET_WINDOW)
            self._bs_card_times = _fresh
            for key, group in shown:
                alert_obj = max(group, key=lambda a: float(a.severity))
                kind = getattr(alert_obj.anomaly_type, "value", alert_obj.anomaly_type)
                syms = sorted({str(a.symbol) for a in group})
                clustered = (
                    f"- Clustered: <code>{len(syms)}</code> symbols on one event"
                    f" — <code>{', '.join(syms)}</code>\n" if len(syms) > 1 else "")
                ts = datetime.now(UTC).strftime("%H:%M:%S UTC")
                alerts.append(Alert(
                    alert_type="BLACK_SWAN",
                    severity="CRITICAL",
                    title=f"Anomaly: {kind}",
                    body=(
                        # The `+` is load-bearing. Without it the adjacent
                        # literals concatenate FIRST and `* 16` repeats the
                        # header sixteen times — rendered, caught, pinned.
                        "\U0001f6a8 <b>ANOMALY DETECTED</b>\n"
                        + "\u2500" * 16 + "\n"
                        f"- Type: <code>{kind}</code>\n"
                        f"- Symbol: <code>{alert_obj.symbol}</code>\n"
                        + clustered
                        + f"- Severity: \U0001f534 <code>{float(alert_obj.severity):.2f}</code>"
                        f" (advises {getattr(alert_obj, 'recommended_action', 'MONITOR')})\n"
                        f"- Detected At: <code>{ts}</code>\n\n"
                        f"<i>{alert_obj.description}</i>\n"
                        + "\u2500" * 16 + "\n"
                        # WAS: "Engine may auto-halt if severity is SEVERE."
                        # It does not, and never did — nothing reads
                        # `halt_recommended`. Telling an operator the bot may
                        # protect itself when it will not is the worst form of
                        # this defect class: they stand down waiting for an
                        # action nobody implemented.
                        "\u26a0\ufe0f This is an OBSERVATION, not an action. The engine "
                        "does NOT auto-halt on anomalies \u2014 use /halt to stop trading.\n"
                        "\U0001f449 /status — check engine state\n"
                        "\U0001f449 Say \"positions\" to review exposure"
                    ),
                    dedup_key=key,
                ))

            if _more:
                alerts.append(Alert(
                    alert_type="BLACK_SWAN",
                    severity="CRITICAL",
                    title="Anomaly: more severe conditions this pass",
                    body=(
                        "\U0001f6a8 <b>+" + str(len(_more)) + " more severe "
                        "anomal" + ("y" if len(_more) == 1 else "ies")
                        + " this pass</b>\n"
                        + "\u2500" * 16 + "\n"
                        "<i>The " + str(self._SEVERE_CARDS_PER_TICK) + " loudest "
                        "are carded above. Also flagged: <code>"
                        + ", ".join(_more[:12]) + "</code>"
                        + ("\u2026" if len(_more) > 12 else "") + "</i>\n"
                        + "\u2500" * 16 + "\n"
                        "\u26a0\ufe0f Still an OBSERVATION. The engine does NOT "
                        "auto-halt \u2014 use /halt to stop trading."
                    ),
                    dedup_key="bs_overflow",
                ))

            # ── everything else: ONE digest, not one message per type ────
            #
            # WHAT WAS HERE BEFORE, AND WHY IT FAILED IN PRODUCTION. Mild
            # anomalies were clustered per type and keyed
            # `bs_CLUSTER_{type}_{count}_{names}` — deliberately, so a new
            # symbol joining an event would re-page. During a market-wide
            # liquidity event the membership changes on EVERY 30-second pass,
            # so the key changed every pass, every cluster read as a first
            # sighting, and BLACK_SWAN_REPEAT never applied to anything.
            # Observed live: `PRICE_ACCELERATION x 31` at 16:27:47 and
            # `x 32` at 16:28:20, thirty-three seconds apart, plus a separate
            # SPREAD_WIDENING cluster and two severe singles in the same burst.
            #
            # A suppression key must be stable across exactly the churn the
            # event produces, or it suppresses nothing. Keyed on nothing but
            # the digest now: one message, then quiet for BLACK_SWAN_REPEAT,
            # with escalation and every severe alert still breaking through.
            if mild:
                alerts.append(self._anomaly_digest(mild))
        except Exception as exc:
            logger.debug("_check_black_swan error: %s", exc)
        out = [a for a in alerts if self._bs_is_news(a)]
        # CHARGE THE BUDGET FOR WHAT IS ACTUALLY SENT. See the note at the
        # apply_hourly_budget call: charging at build time spent the whole
        # allowance on cards the repeat filter then suppressed, so the first
        # standing condition of the hour locked out every new one behind it.
        # The overflow line is not a per-condition card and is rate-limited on
        # its own dedup key, so it does not draw on this.
        _charged = sum(1 for a in out
                       if a.severity == "CRITICAL" and a.dedup_key != "bs_overflow")
        if _charged:
            self._bs_card_times = (
                getattr(self, "_bs_card_times", None) or []) + [time.time()] * _charged

        # THE INTERVAL IS CHARGED AGAINST WHAT IS SENT, not what was built —
        # the same correction the card budget above records having needed. A
        # pass whose every alert was suppressed by the repeat filter has not
        # spoken to the operator, and starting their hour of quiet from it
        # would be the cure doing the disease's job.
        if out:
            self._bs_last_message_at = time.time()
            # What the scope removed, said ON the message that got through. A
            # channel filtered to the operator's own book must say so, or a
            # quiet hour is indistinguishable from a broken detector — the
            # argument the digest's own footer already makes about severity.
            note = _scope_note
            if note:
                for a in out:
                    a.body = f"{a.body}\n\u2139\ufe0f {note}"
        return out

    @staticmethod
    def _anomaly_digest(mild: list) -> Alert:
        """One advisory message for every non-severe anomaly in this pass.

        Per TYPE it reports DISTINCT SYMBOLS, not detector rows. The old
        cluster printed `x 31` from a list holding `OPEN/USDT:USDT` eight
        times and `INJ/USDT` five — a count of detections presented as a count
        of symbols, which overstates the breadth of the event on the one line
        an operator actually reads.
        """
        by_kind: dict = {}
        for a in mild:
            kind = getattr(a.anomaly_type, "value", a.anomaly_type)
            by_kind.setdefault(kind, []).append(a)

        rows, all_syms = [], set()
        top_overall = max(mild, key=lambda a: float(a.severity))
        for kind, group in sorted(by_kind.items(),
                                  key=lambda kv: -max(float(a.severity) for a in kv[1])):
            syms = sorted({str(a.symbol) for a in group})
            all_syms.update(syms)
            top = max(group, key=lambda a: float(a.severity))
            sev = float(top.severity)
            icon = "\U0001f7e0" if sev >= 0.3 else "\U0001f7e1"
            shown = ", ".join(syms[:6]) + (f" +{len(syms) - 6} more" if len(syms) > 6 else "")
            rows.append(f"- <code>{kind}</code> — {len(syms)} symbol"
                        f"{'' if len(syms) == 1 else 's'}, worst {icon} "
                        f"<code>{sev:.2f}</code> ({top.symbol})\n"
                        f"  <i>{shown}</i>")

        worst_sev = float(top_overall.severity)
        head_icon = "\U0001f7e0" if worst_sev >= 0.3 else "\U0001f7e1"
        ts = datetime.now(UTC).strftime("%H:%M:%S UTC")
        return Alert(
            alert_type="BLACK_SWAN",
            severity="WARNING",
            title=f"Anomaly digest: {len(all_syms)} symbols",
            body=(
                f"{head_icon} \U0001f440 <b>ANOMALY DIGEST</b>\n"
                + "\u2500" * 16 + "\n"
                f"- Symbols affected: <code>{len(all_syms)}</code> across "
                f"<code>{len(by_kind)}</code> type"
                f"{'' if len(by_kind) == 1 else 's'}\n"
                f"- As of: <code>{ts}</code>\n\n"
                + "\n".join(rows) + "\n\n"
                f"<i>{top_overall.description}</i>\n"
                + "\u2500" * 16 + "\n"
                "\u26a0\ufe0f OBSERVATIONS, not actions — nothing was traded, moved or "
                "halted. Advisory anomalies are collected into one message; "
                "anything at severity 0.80+ is sent separately and immediately, "
                "so a quiet channel is not a claim that the market is calm.\n"
                "\U0001f449 /status — check engine state"
            ),
            # STABLE BY CONSTRUCTION. The membership is deliberately NOT in the
            # key: it is the thing that churns, and putting it here is what
            # defeated the previous attempt at this.
            dedup_key="bs_DIGEST",
        )


    @staticmethod
    def _severity_tier(alert: Alert) -> int:
        """The three tiers the message itself already shows, as a number.

        Tiers rather than the raw float on purpose: a severity drifting
        0.31 -> 0.32 is not news, and keying suppression on the exact value
        would re-page on every jitter, which is the behaviour being fixed.
        """
        body = alert.body or ""
        if alert.severity == "CRITICAL":
            return 2
        return 1 if "\U0001f7e0" in body else 0

    def _bs_is_news(self, alert: Alert) -> bool:
        """Is this anomaly alert saying something the operator does not know?

        Returns True the first time a condition appears, whenever it escalates
        a tier, and once per repeat window while it persists unchanged —
        BLACK_SWAN_SEVERE_REPEAT at tier 2, BLACK_SWAN_REPEAT below it.

        THE WINDOW IS ONLY HALF OF THIS. The other half is that the dedup_key
        must stay the same while the condition does. A key carrying the
        membership of a cluster changes on every pass of a live market-wide
        event, so every pass reads as a first sighting and the window never
        applies — which is exactly what shipped and had to be corrected. This
        function cannot detect that: to it, a churning key is a stream of
        genuinely new conditions. Whoever mints the key owns the suppression.

        FAIL-OPEN, AND THE FIRST DRAFT ONLY SAID SO.

        It read `self._bs_last` directly. `test_anomaly_credibility` builds a
        monitor with `ProactiveMonitor.__new__(...)` — a deliberate, legitimate
        way to exercise `_check_black_swan` without an engine — so the attribute
        did not exist and this raised AttributeError.

        The raise is the serious part, not the test. This is called on
        `_check_black_swan`'s RETURN line, outside that method's try/except, so
        the error propagates into `_check_all()`, whose caller in the monitor
        loop swallows exceptions at debug level. A crash in the NOISE FILTER
        would therefore have silently taken out EVERY alert — halts, gateway
        outages, black swans — leaving a channel that looks calm because
        nothing can reach it. A suppression bug that suppresses everything is
        indistinguishable from a quiet market.

        So it is fail-open by construction now: unknown state is created on
        demand, and any unforeseen error sends the alert rather than eating it.
        The operator cannot see what they were not told.
        """
        try:
            if alert.alert_type != "BLACK_SWAN" or not alert.dedup_key:
                return True
            tier = self._severity_tier(alert)
            # Severe waits half as long as mild, and never waits on a first
            # sighting or on an escalation into this tier — see
            # BLACK_SWAN_SEVERE_REPEAT for why "never waits at all" was wrong.
            window = (self.BLACK_SWAN_SEVERE_REPEAT if tier >= 2
                      else self.BLACK_SWAN_REPEAT)
            seen = getattr(self, "_bs_last", None)
            if seen is None:
                seen = {}
                self._bs_last = seen
            prev = seen.get(alert.dedup_key)
            now = time.time()
            if prev is None or tier > prev[1] or (now - prev[0]) >= window:
                seen[alert.dedup_key] = (now, tier)
                self._forget_expired_bs(seen, now)
                return True
            return False
        except Exception as exc:
            logger.debug("anomaly repeat filter failed open: %s", exc)
            return True

    #: `_bs_last` entries past which expired ones are dropped. It kept one
    #: entry per (anomaly kind, symbol) ever paged, for the life of the
    #: process.
    _BS_LAST_PRUNE_AT = 1000

    def _forget_expired_bs(self, seen: dict, now: float) -> None:
        """Drop `_bs_last` entries older than the longer repeat window once
        there are more than `_BS_LAST_PRUNE_AT`. An entry that old already
        reads as "send": `_bs_is_news` sends when ``now - prev[0]`` reaches
        the window, whatever the tier, exactly as it does for a key it has
        never seen. So no page changes; only the dead entries go."""
        if len(seen) <= self._BS_LAST_PRUNE_AT:
            return
        horizon = max(self.BLACK_SWAN_REPEAT, self.BLACK_SWAN_SEVERE_REPEAT)
        for key in [k for k, v in seen.items() if now - v[0] >= horizon]:
            seen.pop(key, None)

    @staticmethod
    def _remember_arb(seen: set, key: str, today: str) -> bool:
        """Record a funding-arb alert ``key`` for ``today``; False when it was
        already sent today. Keys carry their day (``arb_{base}_{date}``) and
        were never dropped, so the set grew by a key per base per day for the
        life of the process. A key from an earlier day can never match again
        and is dropped here."""
        if key in seen:
            return False
        for old in [k for k in seen if not k.endswith(f"_{today}")]:
            seen.discard(old)
        seen.add(key)
        return True

    def _last_transition_into(self, state: str) -> tuple[Optional[str], str, Optional[float]]:
        """``(from_state, reason, epoch seconds)`` of the engine's latest
        recorded transition into ``state``, or ``(None, "", None)`` when the
        engine keeps no such record (a stand-in, or no transition yet).
        Read-only, and every field is checked before it is believed: a
        history that is not a list, or an entry without the fields, is no
        record, not a crash."""
        try:
            hist = getattr(self.engine, "state_history", None)
            if not isinstance(hist, list):
                return None, "", None
            for t in reversed(hist):
                to = getattr(t, "to_state", None)
                if str(getattr(to, "value", to)) != state:
                    continue
                frm = getattr(t, "from_state", None)
                prev = str(getattr(frm, "value", frm)) if frm is not None else None
                reason = getattr(t, "reason", "")
                ts = getattr(t, "timestamp", None)
                at: Optional[float] = None
                if ts is not None and callable(getattr(ts, "timestamp", None)):
                    at = float(ts.timestamp())
                return prev, (reason if isinstance(reason, str) else ""), at
        except Exception as exc:
            logger.debug("state history unreadable: %s", type(exc).__name__)
        return None, "", None

    def _check_state_changes(self) -> list[Alert]:
        """Alert on significant FSM state changes."""
        alerts = []
        current_state = self.engine.state.value if hasattr(self.engine.state, 'value') else str(self.engine.state)

        if current_state != self._last_state:
            # Only alert on interesting transitions
            if current_state == "HALTED" and self._last_state != "HALTED":
                # The engine's OWN transition into HALTED, not this pass's
                # notice time and last sample: the trip card learned the
                # same distinction (`tripped_at_line`).
                prev, reason, halted_at = self._last_transition_into("HALTED")
                title, body = breaker_card.halted_card(
                    prev_state=prev, reason=reason, halted_at=halted_at,
                    last_seen=self._last_state, noticed_at=time.time())
                alerts.append(Alert(
                    alert_type="STATE_CHANGE",
                    severity="CRITICAL",
                    title=title,
                    body=body,
                    dedup_key=(f"state_halted:{int(halted_at)}"
                               if isinstance(halted_at, (int, float)) and halted_at >= 0
                               else "state_halted"),
                ))
            elif current_state == "COOLING_DOWN" and self._last_state != "COOLING_DOWN":
                cooldown_sec = CONFIG.risk.cooldown_after_loss_seconds
                cooldown_min = cooldown_sec / 60
                alerts.append(Alert(
                    alert_type="STATE_CHANGE",
                    severity="WARNING",
                    title="Cooling Down",
                    body=(
                        f"\u23f8 <b>COOLDOWN ACTIVE</b>\n"
                        "────────────────\n"
                        f"- Duration: <code>{cooldown_min:.0f} min</code> ({cooldown_sec}s)\n"
                        f"- Previous State: <code>{self._last_state or 'UNKNOWN'}</code>\n\n"
                        "Post-loss cooldown period activated.\n"
                        "The engine will resume scanning automatically.\n"
                        "────────────────\n"
                        "\U0001f449 /status — check countdown\n"
                        "\U0001f449 /positions — review open trades"
                    ),
                    dedup_key="state_cooldown",
                ))

            self._last_state = current_state
        return alerts

    def _check_trade_signals(self) -> list[Alert]:
        """Alert when a new trade idea is generated and pending confirmation.

        Only higher-conviction ideas ping Telegram: confidence must clear
        ``risk.signal_display_min_confidence`` (default 0.70). Lower-conviction
        ideas (0.60-0.70) still queue and trade normally — they just don't
        message the operator, cutting notification noise. (Auto-execution is a
        separate, stricter gate: ``auto_confirm_threshold``, default 0.85.)
        """
        alerts = []
        try:
            min_alert_conf = CONFIG.risk.signal_display_min_confidence
            # THE ENGINE'S OWN IDEAS, AND NOBODY ELSE'S. `_pending_ideas` is
            # one book: a person's /trade ticket, their /scan and "analyze BTC"
            # all land in it beside the autonomous scan's ideas. This loop read
            # the whole book, so a hand-typed ticket (confidence stamped 1.0)
            # went to every watching chat as a NEW SIGNAL and to the public
            # channels as "RUNECLAW SIGNAL · AI-generated". `_engine_pending_ids`
            # is the ownership reading the rest of the engine already asks; an
            # engine that cannot answer it has signalled nothing.
            _owned = getattr(self.engine, "_engine_pending_ids", None)
            engine_ids = _owned() if callable(_owned) else set()
            for idea_id, idea in list(self.engine._pending_ideas.items()):
                if idea_id not in engine_ids:
                    continue
                key = f"signal_{idea_id}"
                if key in self._alerted_signals:
                    continue
                # Mark seen once so a sub-threshold idea isn't re-evaluated each tick.
                self._remember_once(self._alerted_signals, key)
                # Only higher-conviction ideas message the operator; lower ones
                # (0.60-0.70) still queue and trade, they just don't ping Telegram.
                # Change 1: gate on raw confidence — min_alert_conf (0.70) lives
                # on the raw scale; idea.confidence is calibrated when
                # CONFIDENCE_CALIBRATION_ENABLED is on.
                # One reading for the GATE and for the figure the card prints,
                # so a signal cannot be admitted on one number and described
                # with another. The old expression was `float(x or 0.0)`: a
                # blend of `True` read as 1.0 and cleared any bar, and a blend
                # of `False` read as a measured 0%. An idea nobody could read a
                # confidence for is not alerted on at all.
                _conf_read = displayed_confidence(idea)
                _conf_for_alert = _conf_read.value if _conf_read.measured else None
                if _conf_for_alert is not None and _conf_for_alert >= min_alert_conf:
                    d = "\U0001f7e2 LONG" if idea.direction.value == "LONG" else "\U0001f534 SHORT"
                    # A ratio of two ATR multiples is scale-free, so it
                    # reads the same over levels that have collapsed into
                    # one printed price. `printed_rr` answers None there
                    # and `format_rr` renders the dash that says so.
                    rr_ratio = printed_rr(idea.entry_price, idea.stop_loss,
                                          idea.take_profit)
                    # Beside the price ratio, what the fees leave of it
                    # (`trade_costs.idea_rr_words`), unless the levels print
                    # as one price, where neither ratio is shown.
                    from bot.core.trade_costs import idea_rr_words
                    rr_line = (f"<code>{format_rr(None, suffix='')}</code>" if rr_ratio is None
                               else idea_rr_words(idea, suffix="",
                                                  wrap=lambda s: f"<code>{s}</code>"))
                    base = idea.asset.split('/')[0] if '/' in idea.asset else idea.asset
                    # THE DOOR IS A BUTTON ON THIS CARD. The last line said
                    # `Say "confirm"`, and "confirm" routes nowhere: no router
                    # rule claims it and the social gate greets it. The real
                    # door is the Take-it button the signal image carries,
                    # and that image is best-effort (no PIL, no card), so the
                    # same two buttons ride on this message, tagged to the
                    # operator exactly as the image's are: an engine idea is
                    # the operator's to take. With no operator chat configured
                    # there is nobody to tag, so no button and no sentence.
                    buttons, door = _signal_buttons(idea)
                    # A RE-OFFER IS THE OPERATOR'S, AND SAYS WHAT IT IS. The
                    # engine re-reads the same setup when its pending idea
                    # lapses untaken, and the publish step stamps the new idea
                    # with the call it repeats (`repeat_of`). Every watching
                    # chat has already been sent that call; the one reader a
                    # re-offer is news to is the operator, whose Take-it on the
                    # earlier card points at an idea that has expired. So it
                    # is built with the admin audience, and the heading says
                    # it is the same call. A new call keeps the fan-out it
                    # has always had. Two constructors with CONSTANT
                    # audiences, because the audience ratchet reads the
                    # keyword by AST and scores an expression as "all".
                    _repeat = getattr(idea, "repeat_of", None)
                    reoffer = isinstance(_repeat, str) and bool(_repeat)
                    heading = (
                        f"\U0001f501 <b>SIGNAL RE-OFFERED — {idea.asset}</b>\n"
                        if reoffer else
                        f"\U0001f514 <b>NEW SIGNAL — {idea.asset}</b>\n")
                    reoffer_line = (
                        "\u2139\ufe0f The same call as one already sent: its "
                        "idea lapsed untaken and the engine read the same "
                        "setup again. This card carries the live button. "
                        "Watching chats are not sent it again.\n"
                        if reoffer else "")
                    signal_fields = dict(
                        severity="INFO",
                        title=f"Signal: {idea.asset}",
                        body=(
                            heading
                            + "────────────────\n"
                            + reoffer_line
                            +
                            # WHICH STRATEGY SAID SO. This card is the
                            # confluence scan's; the v2.1 flips beside it on
                            # this channel are another strategy's, and a
                            # reader must be able to tell the two apart.
                            f"- Source: {CONFLUENCE_LABEL}\n"
                            f"- Direction: {d}\n"
                            f"- Confidence: <code>{_conf_read.text()}</code>\n"
                            # The repo's adaptive formatter: `:,.2f` printed a
                            # DOGE idea at 0.1234/0.1201/0.1299 as
                            # $0.12/$0.12/$0.13 and a PEPE one as $0.00 three
                            # times, beside an R:R computed from real levels.
                            f"- Entry: <code>{_fmt_price(idea.entry_price)}</code>\n"
                            f"- Stop Loss: <code>{_fmt_price(idea.stop_loss)}</code>\n"
                            f"- Take Profit: <code>{_fmt_price(idea.take_profit)}</code>\n"
                            f"- R:R Ratio: {rr_line}\n"
                            "────────────────\n"
                            "\u23f3 Awaiting operator confirmation.\n"
                            f"\U0001f449 Say \"analyze {base}\" to review analysis"
                            + door
                        ),
                        dedup_key=key,
                        idea=idea,
                        buttons=buttons,
                    )
                    if reoffer:
                        alerts.append(Alert(alert_type="TRADE_SIGNAL",
                                            audience="admin", **signal_fields))
                    else:
                        alerts.append(Alert(alert_type="TRADE_SIGNAL",
                                            **signal_fields))
        except Exception as exc:
            logger.debug("_check_trade_signals error: %s", exc)
        return alerts

    def announces_v21_flips(self) -> bool:
        """Whether a v2.1 feed was started on this monitor's engine.

        ``/watch on`` promises the flip alerts only when this is true: the
        check below has nothing to announce on an engine nothing reads for.
        """
        from bot.core.v21 import feed as v21_feed

        return v21_feed.feed_started(getattr(self, "engine", None))

    def _check_v21_flips(self) -> list[Alert]:
        """v2.1 flips: one message per closed 15m candle, information only.

        The feed (``bot/core/v21/feed.py``) puts a flip on its record before
        it holds it for this check, so a flip is announced once. The alert
        carries no idea and no button: nothing can be taken from it, the
        forward hook in ``alerts_monitor`` leaves it alone, and it is not
        written to the signals ledger. Its title reaches the public feed, so
        it names markets and never a side.

        THIS CHECK RAISES ON PURPOSE when the feed cannot vouch for "no
        flip": the flip record could not be used, or no market was read for a
        whole 15m close. ``_run_check`` counts that, and after
        CHECK_DOWN_ALERT_AFTER ticks the admin is told this check is down,
        and later that it is back. Returning [] there would be a quiet
        channel read as a quiet market.

        An engine no feed was started on has nothing to say and no fault.
        """
        from bot.core.v21 import cards as v21_cards
        from bot.core.v21 import feed as v21_feed

        state = v21_feed.held_feed(getattr(self, "engine", None))
        if state is None:
            return []
        now_ms = v21_feed.wall_clock_ms()
        fault = v21_feed.feed_fault(state, now_ms)
        if fault is not None:
            raise RuntimeError(fault)
        from bot.core import v21_receipts

        flips = v21_feed.take_flips(state)
        card = v21_cards.flip_alert(flips, now_ms)
        if card is None:
            return []
        # Each flip's seal, minted on the website before this message was
        # built, or why it has none. Nothing while receipts are off.
        lines = v21_receipts.receipt_lines(flips)
        body = card["body"] + ("\n" + "\n".join(lines) if lines else "")
        return [Alert(alert_type="V21_FLIP", severity="INFO", title=card["title"],
                      body=body, dedup_key=card["key"],
                      receipt_keys=v21_receipts.receipt_keys(flips))]

    def _check_sl_tp_proximity(self) -> list[Alert]:
        """Alert when open positions approach their SL or TP levels.

        Each position with its OWNER (`_position_walk`). A per-user book's
        alert names its user (`user_id=owner`); the operator's LIVE book is
        the operator's (`audience="admin"`); the SHARED paper book keeps the
        fan-out it has always had -- its owner is None on purpose: the product
        broadcasts that book (its entries go out as TRADE_SIGNAL to every
        watching chat), so a single-user paper deploy is unchanged. The
        audience is a CONSTANT on each constructor, never an expression: the
        audience ratchet reads it by AST and scores an expression as "all".
        """
        alerts = []
        proximity_threshold = 0.015  # 1.5%
        try:
            all_positions = self._position_walk()
            if not all_positions:
                return alerts

            # Get current prices from WS feed. Apply the same staleness bound the
            # SL/TP monitor uses so a silently-stalled feed can't drive a
            # proactive alert off a frozen price (0 = no filter).
            ws_prices = {}
            if self.engine.ws_feed.is_connected():
                ws_prices = self.engine.ws_feed.get_prices(
                    max_age_sec=getattr(CONFIG.execution, "ws_max_tick_age_sec", 0)) or {}

            for owner, operator_book, pos in all_positions:
                asset = _pos_asset(pos)
                current_price = ws_prices.get(asset)
                if not current_price or current_price <= 0:
                    continue
                if not pos.stop_loss or not pos.take_profit or pos.entry_price <= 0:
                    continue
                base = asset.split('/')[0] if '/' in asset else asset

                # Check SL proximity
                sl_distance_pct = abs(current_price - pos.stop_loss) / current_price
                if sl_distance_pct <= proximity_threshold:
                    key = f"sl_prox_{asset}_{pos.trade_id}"
                    title = f"SL Proximity: {asset}"
                    body = (
                        f"\u26a0\ufe0f <b>STOP LOSS APPROACHING — {asset}</b>\n"
                        "────────────────\n"
                        f"- Current Price: <code>${current_price:,.4f}</code>\n"
                        f"- Stop Loss: <code>${pos.stop_loss:,.4f}</code>\n"
                        f"- Distance: <code>{sl_distance_pct:.2%}</code>\n"
                        f"- Entry: <code>${pos.entry_price:,.4f}</code>\n"
                        "────────────────\n"
                        f"\U0001f449 /positions — review open trades\n"
                        f"\U0001f449 Say \"analyze {base}\" for updated analysis"
                    )
                    if operator_book:
                        alerts.append(Alert(
                            alert_type="SL_PROXIMITY", audience="admin",
                            severity="WARNING", title=title, body=body,
                            dedup_key=key))
                    else:
                        alerts.append(Alert(
                            alert_type="SL_PROXIMITY", user_id=owner,
                            severity="WARNING", title=title, body=body,
                            dedup_key=key))

                # Check TP proximity
                tp_distance_pct = abs(current_price - pos.take_profit) / current_price
                if tp_distance_pct <= proximity_threshold:
                    key = f"tp_prox_{asset}_{pos.trade_id}"
                    title = f"TP Proximity: {asset}"
                    body = (
                        f"\U0001f3af <b>TAKE PROFIT APPROACHING — {asset}</b>\n"
                        "────────────────\n"
                        f"- Current Price: <code>${current_price:,.4f}</code>\n"
                        f"- Take Profit: <code>${pos.take_profit:,.4f}</code>\n"
                        f"- Distance: <code>{tp_distance_pct:.2%}</code>\n"
                        f"- Entry: <code>${pos.entry_price:,.4f}</code>\n"
                        "────────────────\n"
                        f"\U0001f449 /positions — review open trades\n"
                        f"\U0001f449 Say \"analyze {base}\" for updated analysis"
                    )
                    if operator_book:
                        alerts.append(Alert(
                            alert_type="TP_PROXIMITY", audience="admin",
                            severity="INFO", title=title, body=body,
                            dedup_key=key))
                    else:
                        alerts.append(Alert(
                            alert_type="TP_PROXIMITY", user_id=owner,
                            severity="INFO", title=title, body=body,
                            dedup_key=key))
        except Exception as exc:
            logger.debug("_check_sl_tp_proximity error: %s", exc)
        return alerts

    def _position_walk(self, *, live_only: bool = False) -> list:
        """``(owner, operator_book, pos)`` for every open position the monitor
        watches, each WITH ITS OWNER. The one walk the proximity, time-stop and
        news checks share.

        ``live_only``: the live executors' rows and nothing else -- no practice
        book and no shared paper book, and so nothing at all in paper mode.
        The time-stop alert asks for it: the time exits it describes run on
        the live books alone (`time_exits`).

        PAPER, as it always was: every per-user book with its uid, or -- when
        there are none -- the SHARED book with owner None, which the product
        broadcasts.

        LIVE: the live executors too, and that is the fix. These walks read
        the paper books alone, so in live mode no real position ever reached
        SL/TP proximity, the time stops or the news stand-down: a live BTC long
        0.48% from its stop and 60h old produced nothing, and the only news
        alert was about a practice book, sent to a watcher who held nothing and
        published to the public feed. The owner is read the way
        `_check_unprotected_positions` reads it: the operator's book by
        IDENTITY (`operator_book` True -- an operator fact, `audience="admin"`)
        and a per-user book by its `user_id`. A per-user executor with no id
        is not the operator's and reaches no chat, so it is skipped and said.
        A resting order is not a position. The shared paper book is not walked
        in live mode (live trades never land in it); per-user practice books
        still are, scoped to their owners as before.
        """
        rows: list = []
        if CONFIG.is_live():
            op = getattr(self.engine, "live_executor", None)
            try:
                executors = list(self.engine._all_live_executors())
            except Exception:
                executors = [op] if op is not None else []
            for ex in executors:
                is_op = ex is op
                owner = None if is_op else str(getattr(ex, "user_id", "") or "")
                if not is_op and not owner:
                    system_log.warning(
                        "A per-user live book with no account id was not walked "
                        "for position alerts: it reaches no chat, and it is not "
                        "the operator's.")
                    continue
                for pos in (getattr(ex, "open_positions", None) or []):
                    if getattr(pos, "status", "open") != "open":
                        continue
                    rows.append((owner, is_op, pos))
        if live_only:
            return rows
        up = getattr(self.engine, "user_portfolios", None)
        if up is not None and up.all_portfolios():
            for uid in up.all_portfolios():
                portfolio = up.get(uid)
                rows.extend((str(uid), False, p)
                            for p in (portfolio.open_positions or []))
        elif not CONFIG.is_live():
            pf = getattr(self.engine, "portfolio", None)
            rows.extend((None, False, p)
                        for p in (getattr(pf, "open_positions", None) or []))
        return rows

    # ── Deduplication ─────────────────────────────────────────────

    def _should_send(self, alert: Alert) -> bool:
        """Check if alert should be sent (dedup + budget + has enabled chats)."""
        if not self._enabled_chats:
            return False
        if alert.dedup_key:
            # Roadmap P0-1: the sentinel must be None, not 0. time.monotonic()'s
            # epoch is arbitrary (process uptime, often < DEDUP_COOLDOWN seconds),
            # so a 0 sentinel made `monotonic() - 0 < COOLDOWN` true on a fresh
            # process — silently suppressing the FIRST alert for any key during
            # the first ~5 minutes of uptime, exactly when a freshly-deployed bot
            # is most fragile (circuit-breaker trips, SL proximity).
            last_sent = self._dedup_cache.get(alert.dedup_key)
            if last_sent is not None and time.monotonic() - last_sent < self.DEDUP_COOLDOWN:
                return False
        # THE CHANNEL'S OWN BOUND, applied here because this is the one place
        # every one of the thirty check paths (and the arb tracker's) passes
        # through. The dedup above is PER KEY and thirteen of the twenty key
        # sites mint one per symbol or per trade, so it bounds repetition of
        # ONE condition and nothing bounds the total; twenty-plus an hour was
        # the second live report of exactly that. CRITICAL is never budgeted
        # — those name the reader's own risk. See anomaly_scope.py for the
        # whole argument, and for why a blanket cap would be the wrong fix.
        from bot.core.anomaly_scope import channel_budget_allows, is_budgeted
        if is_budgeted(alert.severity):
            budget = self._anomaly_dials()["budget"]
            allowed, fresh = channel_budget_allows(
                getattr(self, "_channel_sent_at", None) or [],
                time.monotonic(), budget)
            self._channel_sent_at = fresh
            if not allowed:
                # COUNTED, and said on the next message that goes through
                # (`_dispatch` attaches it; `_mark_sent` clears it). Silent
                # suppression here would be the flood traded for an operator
                # reading a quiet channel as a quiet market.
                self._held_back = int(getattr(self, "_held_back", 0)) + 1
                return False
        return True

    def _mark_sent(self, alert: Alert) -> None:
        """Record that alert was sent for dedup tracking."""
        if alert.dedup_key:
            self._dedup_cache[alert.dedup_key] = time.monotonic()
        # CHARGED ON WHAT WAS SENT, NOT ON WHAT WAS BUILT — the correction the
        # black-swan card budget records having needed: charging at decision
        # time spent the allowance on messages that then failed to send. And
        # the held-back count is cleared HERE rather than where the note is
        # attached, so a dispatch that raised keeps its count for the next
        # message rather than losing it.
        from bot.core.anomaly_scope import is_budgeted
        if is_budgeted(alert.severity):
            self._channel_sent_at = (
                getattr(self, "_channel_sent_at", None) or []) + [time.monotonic()]
        self._held_back = 0

        # Prune old dedup entries (keep last 200)
        if len(self._dedup_cache) > 200:
            sorted_keys = sorted(self._dedup_cache, key=self._dedup_cache.get)
            for k in sorted_keys[:100]:
                del self._dedup_cache[k]

        # Once-only sets are bounded by _remember_once at the write site.

    # ── Dispatch ──────────────────────────────────────────────────

    def _configured_operator_chats(self) -> set:
        """Operator chats straight out of config: TELEGRAM_CHAT_ID + ADMIN_IDS.

        Definitionally admin, and requires no lookup of anything that can be
        unavailable \u2014 which is what makes it the right floor when the admin
        predicate cannot answer.
        """
        out: set = set()
        try:
            from bot.config import CONFIG
            for raw in (CONFIG.telegram.chat_id, CONFIG.telegram.admin_ids):
                for part in str(raw or "").split(","):
                    if part.strip():
                        out.add(part.strip())
        except Exception as exc:
            logger.debug("operator chat lookup skipped: %s", exc)
        return out

    def _admin_recipients(self, alert: Alert) -> list:
        """The watching chats that may see an ``audience="admin"`` alert.

        There are three ways to get this wrong and only one of them looks like
        a bug in testing:

        * Send to everyone when the admin predicate is missing or raises. That
          is the leak this exists to close, arriving through the error path
          instead of the happy one.
        * Send to nobody, silently. LLM_DEGRADED is CRITICAL \u2014 the bot is
          trading blind \u2014 and an alert that evaporates because a user-store
          read failed is worse than the leak: nobody learns anything, and the
          logs say the alert was produced.
        * Trust the predicate's exception as a "no". Per chat, an unreadable
          role is not a verdict of "not an admin" \u2014 it is no answer at all.

        So: ask the predicate per chat, and treat a raise as UNKNOWN rather
        than as False. Then union in the CONFIGURED operator chats that are
        already watching, which need no lookup and cannot go unreadable. If
        that still leaves nobody, say so at WARNING \u2014 a silence that is
        recorded is a different thing from one that is not.
        """
        watching = list(self._enabled_chats)
        allowed: list = []
        unknown = 0
        if self._admin_fn is not None:
            for cid in watching:
                try:
                    if self._admin_fn(cid):
                        allowed.append(cid)
                except Exception as exc:
                    unknown += 1
                    logger.debug("admin check failed for %s: %s", cid, exc)

        # The floor. Config cannot be "unreadable per chat" the way a user
        # store can, so these are admins whether or not the predicate ran.
        operators = self._configured_operator_chats()
        for cid in watching:
            if cid in operators and cid not in allowed:
                allowed.append(cid)

        if not allowed:
            # NOT swallowed. An admin-only alert with no admin to send it to is
            # a configuration fact worth logging loudly, and the alternative —
            # falling back to "everyone" — is the leak.
            system_log.warning(
                "Admin-only alert %s had no admin recipient: %d watching chat(s), "
                "%d unreadable, %d operator chat(s) configured. Set "
                "TELEGRAM_CHAT_ID or ADMIN_TELEGRAM_IDS, or the alert goes "
                "nowhere.", alert.alert_type, len(watching), unknown, len(operators))
        return allowed

    def _recipients_for(self, alert: Alert) -> list:
        """Who this alert goes to \u2014 one reading, three cases.

        A PERSON-SCOPED alert (``alert.user_id``) goes to that person's chat
        and to nobody else, because the body describes their money: their
        entry, their stop, their naked live position and the venue's rejection
        of their order. On Telegram the portfolio key and the chat id are the
        same identifier \u2014 ``user_portfolios.get(tg_id)`` beside
        ``monitor.enable_chat(tg_id)`` \u2014 so the owner IS the address.

        WHEN THE OWNER IS NOT WATCHING IT GOES NOWHERE. Falling back to the
        watching chats is the leak itself, and a user who has never run
        ``/watch on``, or whose book is keyed by a web id with no Telegram
        chat behind it, is exactly the case that would take the fallback. It
        is said at WARNING rather than swallowed, the way an admin-only alert
        with no admin to send it to already is: a silence that is recorded is
        a different thing from one that is not.

        THE OPERATOR IS NOT ADDED BACK, and that is a decision rather than an
        omission. The body instructs the account holder ("place a stop on
        Bitget manually now") and the operator cannot act on somebody else's
        venue account; adding them would be the same cross-user leak in a
        narrower form, one recipient at a time. Platform-level oversight has
        its own door in `account_risk_overview` — a deliberate read, per
        account, rather than a push carrying one user's entry and stop.
        """
        if alert.user_id:
            owner = str(alert.user_id)
            if owner in self._enabled_chats:
                return [owner]
            system_log.warning(
                "Alert %s is about user %s, who is not watching: not sent. "
                "%d chat(s) watching. It is NOT broadcast \u2014 the body "
                "describes that user's own position.",
                alert.alert_type, owner, len(self._enabled_chats))
            return []
        if alert.audience == "admin":
            return self._admin_recipients(alert)
        chats = list(self._enabled_chats)
        # PER-SOURCE SWITCHES, for a public signal only: a linked member who
        # switched this source off is left out. `getattr`, as for
        # `_record_fn`: a monitor built with `__new__` has no cache, and no
        # cache, or nothing readable in it, narrows nothing.
        prefs = getattr(self, "_signal_prefs", None)
        if prefs is None:
            return chats
        source = self._signal_source(alert)
        off = prefs.off_for(source) if source is not None else None
        if off is None:
            return chats
        return [c for c in chats if str(c) not in off]

    def _hand_over_signal(self, alert: Alert) -> None:
        """Give a registered source's public signal to the website for signal
        email: its title, never its body. Best-effort, never on the send path."""
        event_fn = getattr(self, "_signal_event_fn", None)
        if event_fn is None or not alert.dedup_key:
            return
        source = self._signal_source(alert)
        if source is None:
            return
        try:
            at = alert.timestamp if alert.timestamp.tzinfo else alert.timestamp.replace(tzinfo=UTC)
            event_fn(source, alert.dedup_key, alert.title, at.isoformat())
        except Exception as exc:  # noqa: BLE001 - a hand-over is not the message
            logger.warning("Signal hand-over for %s skipped: %s", alert.alert_type, type(exc).__name__)

    async def _dispatch(self, alert: Alert, send_fn) -> None:
        """Send alert to its audience \u2014 every watching chat, or admins only."""
        icon = _SEVERITY_ICON.get(alert.severity, "\u2139\ufe0f")
        full_msg = f"{icon} {alert.body}"
        # What the budget held back since the last message, said ON the one
        # that got through — the same treatment `_check_black_swan` gives its
        # scope note. Read here, cleared in `_mark_sent` after the send.
        held = int(getattr(self, "_held_back", 0))
        if held > 0:
            from bot.core.anomaly_scope import held_back_note
            note = held_back_note(held, self._anomaly_dials()["budget"])
            if note:
                full_msg = f"{full_msg}\n\u2139\ufe0f {note}"

        # Public mind-stream: title + type only — alert BODIES can carry
        # operator-account detail (drawdown amounts, idle-cash balances) that
        # must not reach the public feed.
        #
        # An admin-audience alert is not emitted here AT ALL. Narrowing the
        # Telegram fan-out while still publishing the title to the landing
        # page would move the message to a WIDER audience than the one it was
        # taken away from — "LLM brain offline" is contract-clean by the feed's
        # own rules (no balance, no size), and it still announces to every
        # visitor that the bot is running blind.
        #
        # THE SAME ARGUMENT, WORD FOR WORD, FOR A PERSON-SCOPED ALERT, and
        # the title is where it bites: `SL Proximity: ETH/USDT` names a symbol
        # ONE person holds. Scoping the Telegram send to its owner and leaving
        # this emit would take the message from every watching chat and give it
        # to every visitor — the leak moved to a wider audience by the fix
        # for it.
        if alert.audience != "admin" and not alert.user_id:
            try:
                from bot.core.agent_feed import FEED
                _sev = {"INFO": "info", "WARNING": "warning",
                        "CRITICAL": "critical"}.get(alert.severity, "info")
                FEED.emit("alert", alert.title, severity=_sev,
                          data={"type": alert.alert_type})
            except Exception as _feed_exc:
                logger.debug("Agent feed alert event skipped: %s", _feed_exc)

        async def _send_to_chat(chat_id: str) -> tuple[bool, Any]:
            # Transport retry around the alert itself. Incident 2026-09-20
            # ~03:11 UTC: `telegram.error.NetworkError: Bad Gateway` — one
            # transient 502 — killed a nightly alert, and the except below
            # caught it at debug level. The message was built, addressed
            # and lost, and no surface said so. `send_with_retry` retries
            # the transient shape (NetworkError/TimedOut/RetryAfter) and
            # re-raises everything else, so the fallbacks and the failure
            # audit below stay exactly as live as before.
            try:
                if alert.buttons:
                    # 3-arg form only when needed, so existing 2-arg send_fns
                    # (tests, custom integrations) keep working untouched.
                    sent = await send_with_retry(
                        lambda: send_fn(chat_id, full_msg, alert.buttons),
                        logger=logger, what=f"alert {alert.alert_type}")
                else:
                    sent = await send_with_retry(
                        lambda: send_fn(chat_id, full_msg),
                        logger=logger, what=f"alert {alert.alert_type}")
                if alert.idea is not None and self._chart_fn is not None:
                    try:
                        await self._chart_fn(chat_id, alert.idea)
                    except Exception as cexc:  # noqa: BLE001 — charts are best-effort
                        logger.warning("proactive chart send failed: %s", cexc, exc_info=True)
                audit(system_log,
                      f"Proactive alert sent: {alert.alert_type}",
                      action="proactive_alert",
                      data={"type": alert.alert_type, "chat_id": chat_id,
                            "severity": alert.severity})
                # WHAT WAS SENT, not what was built, and per RECIPIENT: the
                # send above can fail for one chat and succeed for another,
                # and a record written before it would tell the model it said
                # something nobody received. Inside the `try` and below the
                # await for that reason - the same correction `_mark_sent`
                # already carries for the channel budget. The chart is not
                # recorded: a PNG is not something a transcript can hold, and
                # the card's text is this message.
                #
                # `getattr` rather than the attribute, and not for tidiness:
                # this block sits inside the send's own `try`, so an
                # AttributeError here would be caught below and logged as
                # "Failed to send alert" about a message that WAS sent. Tests
                # build the monitor with `__new__`, a legitimate pattern in
                # this file that several attributes already read this way.
                _record = getattr(self, "_record_fn", None)
                if _record is not None:
                    try:
                        _record(chat_id, alert.alert_type, full_msg)
                    except Exception as rexc:  # noqa: BLE001 - best-effort
                        logger.debug("alert transcript record skipped for "
                                     "%s: %s", chat_id, rexc)
                return True, sent
            except Exception as exc:
                # Warning, not debug: this is the line that swallowed the
                # 03:11 loss. And the CLASS NAME, not str(exc) — `logger`
                # here is a plain module logger with no redactor, and a
                # NetworkError message can carry the bot token via the
                # request URL (the reason telegram_handler's
                # `_operator_exc_detail` refuses to show one).
                logger.warning("Failed to send alert %s to %s: %s",
                               alert.alert_type, chat_id, type(exc).__name__)
                audit(system_log,
                      f"Proactive alert LOST after retries: {alert.alert_type}",
                      action="proactive_alert", result="failed",
                      data={"type": alert.alert_type, "chat_id": chat_id,
                            "severity": alert.severity,
                            "error": type(exc).__name__})
                return False, None

        # The switches are read off the alert path: a stale copy starts a
        # refresh on its own thread and this send uses what is held now.
        _prefs = getattr(self, "_signal_prefs", None)
        if _prefs is not None:
            try:
                _prefs.refresh_if_stale()
            except Exception as pexc:  # noqa: BLE001 - the held copy still answers
                logger.warning("Signal preferences refresh not started: %s", type(pexc).__name__)
        self._hand_over_signal(alert)
        recipients = self._recipients_for(alert)
        results = await asyncio.gather(*[_send_to_chat(cid) for cid in recipients])
        # A message that carries receipts says how it went: per chat, whether
        # the send landed and what Telegram answered. Never the chat itself.
        # `getattr`, as for `_record_fn`: monitors built with `__new__` have
        # no hook, and an alert without keys has nothing to report.
        _delivery = getattr(self, "_delivery_fn", None)
        if alert.receipt_keys and _delivery is not None:
            try:
                _delivery(alert.receipt_keys, list(results))
            except Exception as dexc:  # noqa: BLE001 - a report is not the message
                logger.warning("v2.1 delivery report skipped: %s", type(dexc).__name__)

    # ── Time Stops (Rules 6/17) ──────────────────────────────────

    def _check_time_stops(self) -> list[Alert]:
        """Tell a holder what the clock is about to do to a live position.

        THE THIRD READER OF `time_exits`. This alert judged "intraday or swing"
        off the stop distance (under 2% intraday) and warned and "closed" on
        four TIME_STOP_* hours that nothing else read, while the executor's
        time stop closes on the strategy table and four smart exits can close
        earlier. Driven: a swing trade with a 1.5% stop was CRITICAL "AUTO-CLOSE
        recommended" at 5h when nothing would close it before 48h; a scalp the
        executor closes at 2h was told "Auto-close in 2.0h ... at 4h"; a close
        up a sub-fee fraction read as in profit and got no alert before the
        executor closed it; an adopted position with no recorded strategy (no
        time exit applies, 2026-09-24) and a practice position (no time exit
        reads one) were told to close by hand with `/liveclose`, a command
        that is admin-only, for a close the bot makes by itself.

        Now the plan is `plan_for`, the reading is `clock_reading` (the fee-aware
        profit test the time stop takes), and the two verdicts are the plan's:

        * DUE (`due_exit`): a rule past its hour whose condition holds -- the
          one the exit code closes the position on. TIME_STOP_CLOSE says the
          bot closes it by itself, names the rule, and names no manual door.
        * WARN (`next_exit`): from the strategy table's warn hour, the first
          rule not yet at its hour that would close the position if the
          reading held. TIME_STOP_WARN names the rule and how long is left.

        A plan that is not armed (no recorded strategy, time stops off) runs
        no time exit, so nothing is said about one. Only the live books are
        walked: the practice books have no time exit, and the shared paper
        book's (the paper loop's own copy of the smart exits) is not a plan
        `time_exits` describes -- nothing in this build writes that book.
        """
        from bot.core.position_telemetry import price_on_record
        from bot.core.time_exits import (
            clock_reading,
            due_exit,
            exit_phrase,
            next_exit,
            plan_for,
            time_exit_line,
            warn_hour,
        )

        alerts: list[Alert] = []
        try:
            # Each position with its OWNER — see `_position_walk`, and the
            # same walk in `_check_sl_tp_proximity` for why the uid may not be
            # dropped and why the operator's live book is an audience rather
            # than a person.
            all_positions = self._position_walk(live_only=True)
            now = datetime.now(UTC)
            # Staleness-bounded, as in the SL/TP monitor, so a frozen WS price
            # cannot drive a verdict about a rule's condition.
            ws_prices = {}
            if self.engine.ws_feed.is_connected():
                ws_prices = self.engine.ws_feed.get_prices(
                    max_age_sec=getattr(CONFIG.execution, "ws_max_tick_age_sec", 0)) or {}

            for owner, operator_book, pos in all_positions:
                plan = plan_for(pos, CONFIG.time_stop, CONFIG.strategy_types)
                asset = _pos_asset(pos)
                # No fresh mark, no verdict: the exit code needs one too.
                mark = price_on_record(ws_prices.get(asset))
                if mark is None:
                    continue
                held_h, r_now, fee_clear = clock_reading(pos, mark, now)
                due = due_exit(plan, held_h, r_now, fee_clear)
                rule = due
                if due is None and held_h is not None and held_h >= warn_hour(
                        pos, CONFIG.strategy_types):
                    rule = next_exit(plan, held_h, r_now, fee_clear)
                if rule is None:
                    continue

                entry = price_on_record(getattr(pos, "entry_price", None))
                reading = []
                if r_now is not None:
                    reading.append(f"{r_now:+.2f}R")
                if fee_clear is not None:
                    reading.append("in profit after fees" if fee_clear
                                   else "not in profit after fees")
                phrase = _html.escape(exit_phrase(rule, held_h, r_now, fee_clear))
                rules_line = _html.escape(time_exit_line(
                    plan, held_h=held_h, r_now=r_now, fee_clear=fee_clear))
                # The two fields the rules are keyed on, so "after 8h" has a
                # reason on the card: a swing trade on a momentum signal.
                thesis = _html.escape(" · ".join(
                    str(getattr(pos, k, "") or "")
                    for k in ("strategy_type", "signal_type")))
                head = (
                    "────────────────\n"
                    f"- Held: <code>{held_h:.1f}h</code> · {thesis}\n"
                    f"- Entry: <code>{_fmt_price(entry)}</code>\n"
                    f"- Current: <code>{_fmt_price(mark)}</code>\n"
                    + (f"- Now: <code>{' · '.join(reading)}</code>\n" if reading else "")
                    + "────────────────\n")
                if due is not None:
                    key = f"time_close_{pos.trade_id}"
                    title = f"Time Exit Due: {asset}"
                    body = (
                        f"\u23f0 <b>TIME EXIT DUE — {_html.escape(asset)}</b>\n"
                        + head
                        + "The bot closes it at market by itself on this "
                          f"rule: <b>{phrase}</b>.\n"
                        f"{rules_line}\n"
                        "\U0001f449 /positions — review open trades"
                    )
                    if operator_book:
                        alerts.append(Alert(
                            alert_type="TIME_STOP_CLOSE", audience="admin",
                            severity="CRITICAL", title=title, body=body,
                            dedup_key=key))
                    else:
                        alerts.append(Alert(
                            alert_type="TIME_STOP_CLOSE",
                            user_id=owner,
                            severity="CRITICAL", title=title, body=body,
                            dedup_key=key))
                else:
                    key = f"time_warn_{pos.trade_id}"
                    title = f"Time Warning: {asset}"
                    body = (
                        f"\u23f3 <b>TIME WARNING — {_html.escape(asset)}</b>\n"
                        + head
                        + "As it stands, the bot closes it at market by "
                          f"itself on this rule: <b>{phrase}</b>.\n"
                        f"{rules_line}"
                    )
                    if operator_book:
                        alerts.append(Alert(
                            alert_type="TIME_STOP_WARN", audience="admin",
                            severity="WARNING", title=title, body=body,
                            dedup_key=key))
                    else:
                        alerts.append(Alert(
                            alert_type="TIME_STOP_WARN",
                            user_id=owner,
                            severity="WARNING", title=title, body=body,
                            dedup_key=key))
        except Exception as exc:
            logger.debug("_check_time_stops error: %s", exc)
        return alerts
