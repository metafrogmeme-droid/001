"""
Pull pending live-control changes from the website and apply them (Stage 3a).

Users set their own live-trading controls on the website (live on/off, per-trade
margin cap, pause-to-paper). The web queues a `pending_controls` row; this PULLS
it over the shared-secret channel and applies it via the bot's UserStore (the
source of truth), then ACKs the APPLIED state back so the web UI mirrors it.

LIVE IS NEVER TURNED ON FROM HERE (8 Dec 2026). Every queued row is the user's own
request, and applying ``live_enabled = 1`` flipped their own ``can_trade_live``
flag. Owner rule: ordinary users paper trade, admins may trade live, and a grant is
an admin's ``/grant_live`` on Telegram. An enable is acked with the stored value and
``live_rejected: "admin_only"``; a disable still applies, because it only de-risks
and the website's Emergency stop relies on it. The ack reports ``allowlisted``
separately, as before.

THE OTHER LIVE-TRADING CONTROLS ARE AN ADMIN'S TOO (owner rule above). A member's
live margin cap (the engine reads it only for their live orders), their request
to leave paper, and the venues their live orders route to were applied for
whoever's row it was. Each is now applied only for a caller ``live_control_refused``
does not refuse: the engine hands in ``live_admin_only_refuses``, LIVE_ADMIN_ONLY in
force and the caller not an operator, the reading that makes a member's live
confirm a paper fill. A refused control is not applied and the ack says
``<control>_rejected: "admin_only"`` beside what the store holds. No reading
handed in means nobody can be read as an admin; a reading that raises refuses;
only a real ``False`` admits. The website refuses the same four first
(``app/routes/controls.js``); this does not trust it to have.

PAUSE-TO-PAPER IS GATED THE SAME WAY, AND WAS NOT
--------------------------------------------------
``paused`` sets ``sim_opt_in``, which ``engine.confirm_trade`` honours only when
``CONFIG.paper_sim_opt_in_enabled`` is true — and that env flag defaults to
**False**. So on a default deployment this stored the preference, acked
``paused: True``, and the website showed the user as paused while every confirmed
trade still went to the exchange. Believing your trades are simulated when they
are real is the worst direction for this to fail in.

Telegram never had the bug: ``/paper`` refuses up front and says the flag is off.
The web path just never asked. It now applies the same precondition and reports
``paper_mode_available`` alongside ``paused`` — the same shape as
``live_enabled``/``allowlisted`` above, for the same reason — plus
``paused_effective``, which is the only field that answers "will my next trade be
simulated?".

Turning pause OFF is applied whatever that flag says. Only the direction that
claims protection needs the feature to exist; refusing to clear a stale opt-in
would strand a user in a paper mode they asked to leave. It is refused only
under LIVE_ADMIN_ONLY, for a member (below): leaving paper is a live-trading
control, and under that rule a member's confirms are paper either way.
"""

from __future__ import annotations

import logging
from typing import Callable, Optional

from bot.utils.credential_pull import _request, SYNC_SECRET  # reuse the channel
from bot.utils.user_store import StoreWriteHeld

log = logging.getLogger(__name__)


def _coerce_bool(v):
    return None if v is None else bool(int(v)) if not isinstance(v, bool) else v


def _paper_mode_available() -> bool:
    """Will the engine actually honour ``sim_opt_in``?

    Imported lazily and fail-CLOSED: if the config cannot be read we report the
    feature as unavailable, so the ack never claims a protection whose status is
    unknown. `bot.utils` is imported early enough that a module-level
    `from bot.config import CONFIG` risks a cycle, hence the local import.
    """
    try:
        from bot.config import CONFIG
        return bool(CONFIG.paper_sim_opt_in_enabled)
    except Exception as exc:                                  # pragma: no cover
        log.warning("control pull: cannot read paper-mode config (%s) — "
                    "reporting paper mode UNAVAILABLE", exc)
        return False


def _live_admin_only_in_force() -> bool:
    """LIVE_ADMIN_ONLY as configured; a config that cannot be read is in force."""
    try:
        from bot.config import CONFIG
        return bool(getattr(CONFIG, "live_admin_only", True))
    except Exception:                                         # pragma: no cover
        return True


def _live_control_refused(check: Optional[Callable[[str], bool]], tg: str) -> bool:
    """Whether ``tg``'s live-trading controls are refused. Fail closed: with no
    reading nobody can be read as an admin, so the rule alone decides; a
    reading that raises refuses; only a real ``False`` admits."""
    if check is None:
        return _live_admin_only_in_force()
    try:
        return check(tg) is not False
    except Exception as exc:
        log.warning("control pull: who %s is could not be read (%s) -- their "
                    "live-trading controls are refused", tg, type(exc).__name__)
        return True


def process_pending_controls(rows, store,
                             allowlist_check: Optional[Callable[[str], bool]] = None,
                             on_change: Optional[Callable[[str], None]] = None,
                             live_control_refused: Optional[Callable[[str], bool]] = None,
                             ) -> list[dict]:
    """Apply each pending control row to ``store``; return acks with applied state.

    NULL columns mean "leave unchanged". ``allowlist_check(telegram_id) -> bool``
    reports operator pre-approval (does NOT change behaviour here — the bot's gate
    enforces it — it's surfaced to the UI). ``on_change(telegram_id)`` fires after
    a successful apply so the caller can refresh per-user state.
    ``live_control_refused(telegram_id) -> bool`` decides the live-trading
    controls (margin cap, leaving paper, venues): True refuses them. See the
    module docstring; None means LIVE_ADMIN_ONLY alone decides.
    """
    acks: list[dict] = []
    paper_available = _paper_mode_available()
    for r in rows:
        uid = r.get("user_id")
        tg = str(r.get("telegram_id") or "")
        if uid is None or not tg:
            continue
        try:
            live = _coerce_bool(r.get("live_enabled"))
            paused = _coerce_bool(r.get("paused"))
            margin = r.get("max_margin")
            raw_venues = r.get("venues")
            # Asked once per row, and only when the row holds a live-trading
            # control: a row that only turns live off or pauses is never
            # refused, whatever the reading would say.
            asks_live_control = (margin is not None or paused is False
                                 or raw_venues is not None)
            refused = asks_live_control and _live_control_refused(live_control_refused, tg)
            refused_what: list[str] = []
            live_rejected = None
            if live is not None:
                # ENABLING IS NEVER APPLIED FROM HERE. Every row is the user's
                # own `POST /api/controls` (the table has no "requested by"
                # column), so applying `True` let a web user grant themselves
                # live trading. Owner rule since 8 Dec 2026: ordinary users
                # paper trade, and a grant is an admin's act (`/grant_live` on
                # Telegram). DISABLING still applies: it only de-risks, and the
                # website's Emergency stop (/api/controls/stop) relies on it.
                # The ack below re-reads the store, so it reports what the bot
                # holds, never what was asked for.
                if live:
                    live_rejected = "admin_only"
                    log.warning(
                        "control pull: user %s asked the website to turn live "
                        "trading ON — NOT applied; live access is granted by "
                        "an admin with /grant_live", tg)
                else:
                    store.set_live_trading(tg, False)
            paused_rejected = None
            if paused is not None:
                # Storing a True the engine will ignore is what made the website
                # show "paused" over a live account. Refuse it instead, and say
                # so. Clearing the opt-in applies for anyone LIVE_ADMIN_ONLY
                # admits: leaving paper is a live-trading control.
                if paused is False and refused:
                    paused_rejected = "admin_only"
                    refused_what.append("leaving paper")
                elif paused and not paper_available:
                    paused_rejected = "paper_mode_disabled"
                    log.warning(
                        "control pull: user %s asked to pause to paper, but "
                        "PAPER_SIM_OPT_IN_ENABLED is off — NOT applied; their "
                        "confirmed trades still execute live", tg)
                else:
                    store.set_sim_opt_in(tg, paused)
            margin_rejected = None
            if margin is not None:
                if refused:
                    # The engine reads a member's cap only for their live
                    # orders: setting, lowering and clearing it are all an
                    # admin's under LIVE_ADMIN_ONLY.
                    margin_rejected = "admin_only"
                    refused_what.append("margin cap")
                else:
                    m = float(margin)
                    store.set_max_margin(tg, m if m > 0 else None)  # 0 clears the cap
            applied_margin = store.max_margin(tg)
            stored_pause = bool(store.sim_opt_in(tg))
            # MULTI-VENUE. `None` means the row proposed no venue change — the
            # user touched some other control — and must NOT be read as "clear
            # my venues". '' DOES mean clear. Collapsing the two would drop
            # somebody's selection every time they moved their margin cap.
            # A refused proposal is read back as None: nothing is applied and
            # the ack carries the selection the bot holds.
            venues_rejected = None
            if raw_venues is not None and refused:
                venues_rejected = "admin_only"
                refused_what.append("venues")
                raw_venues = None
            applied_venues = _apply_venue_selection(tg, raw_venues)
            if refused_what:
                log.warning(
                    "control pull: user %s is not an admin under LIVE_ADMIN_ONLY "
                    "-- NOT applied: %s", tg, ", ".join(refused_what))
            ack = {
                "user_id": uid,
                "live_enabled": bool(store.can_trade_live(tg)),
                "max_margin": applied_margin,
                "paused": stored_pause,
                # A stored opt-in from when the feature WAS enabled still reads
                # back True after the operator turns it off, so the stored flag
                # alone cannot answer the only question the user is asking.
                "paper_mode_available": paper_available,
                "paused_effective": stored_pause and paper_available,
                "allowlisted": bool(allowlist_check(tg)) if allowlist_check else False,
                # What the bot ACTUALLY holds, re-read from the store rather
                # than echoed from the request. Echoing would make the website
                # show whatever was asked for, which is the pause-to-paper
                # failure this module's docstring already records: the site said
                # "paused" while every confirmed trade went to the exchange.
                "venues": applied_venues,
                # WHETHER THE SELECTION IS IN FORCE, alongside the selection
                # itself — the same shape as paper_mode_available above, for
                # the same reason. A stored selection reads back identically
                # whether multi-venue is enforcing or off, so the selection
                # alone cannot answer the only question the user is asking:
                # "is my book actually spread across these?"
                "venues_mode": _multi_venue_mode(),
                "ok": True,
            }
            if live_rejected:
                ack["live_rejected"] = live_rejected
            if paused_rejected:
                ack["paused_rejected"] = paused_rejected
            if margin_rejected:
                ack["margin_rejected"] = margin_rejected
            if venues_rejected:
                ack["venues_rejected"] = venues_rejected
            acks.append(ack)
            if on_change:
                on_change(tg)
        except StoreWriteHeld as exc:
            # In force for this process, not on disk. The row is NOT acked
            # as applied, so the website keeps it pending and the next pull
            # applies it again -- which is what persists it once the disk
            # is writable. `exc` carries the class, never a path.
            log.warning("control pull: user %s: %s -- the row stays pending "
                        "and is re-applied on the next pull", uid, exc)
            acks.append({"user_id": uid, "ok": False, "error": "not persisted"})
        except Exception as exc:
            log.warning("control pull: failed row user=%s: %s", uid, exc)
            acks.append({"user_id": uid, "ok": False, "error": "processing error"})
    return acks


def _multi_venue_mode() -> str:
    """``off`` | ``shadow`` | ``enforce`` — what the bot will ACTUALLY do.

    Read through ``routing_decision``'s own rules rather than off the config,
    so the website cannot report ``enforce`` while the bot is quietly running
    as shadow (an unrecognised mode string, or a build where routing is not
    wired). One answer, one source.
    """
    try:
        from bot.core.venue_selection import routing_decision
        return str(routing_decision("", connected=lambda _u: []).get("mode") or "off")
    except Exception as exc:
        log.debug("multi-venue mode read failed: %s", exc)
        # Unknown reads as OFF: the direction that claims LESS is happening.
        return "off"

def _apply_venue_selection(telegram_id, raw) -> Optional[str]:
    """Apply a proposed venue selection and return what is now STORED.

    Returns a comma-separated string for the ack — always the store's own
    answer, never the request's, so a refusal cannot be reported as a success.
    None when the stored selection could not be read: the website writes a
    null ``venues`` as "we have not been told", where ``''`` would claim the
    bot cleared it.

    ``raw is None`` → nothing proposed. The selection is left alone and its
    CURRENT value is returned, because the ack mirrors state and an omitted
    field would blank the website's copy.
    """
    from bot.core.venue_selection import get_venue_selection_store
    from bot.utils.json_store import StoreUnreadable

    store = get_venue_selection_store()
    uid = str(telegram_id)
    if raw is not None:
        wanted = [v.strip().lower() for v in str(raw).split(",") if v.strip()]
        ok, why = store.set_selection(uid, wanted)
        if not ok:
            # The bot is the source of truth for what is connected, so a web
            # refusal here is the real one. Logged and NOT applied; the ack
            # below reports the unchanged selection, so the site shows what is
            # actually in force rather than what was asked for.
            log.warning("control pull: venue selection refused for %s: %s", uid, why)
    try:
        return ",".join(store.raw_selection(uid))
    except StoreUnreadable as exc:
        log.warning("control pull: venue selection unreadable for %s: %s", uid, exc)
        return None

def pull_and_apply_controls(store=None, allowlist_check=None, on_change=None,
                            live_control_refused=None) -> int:
    """Fetch pending control changes, apply, ack. Returns #acked. No-op when the
    sync secret is unset (default deployment unaffected)."""
    if not SYNC_SECRET or store is None:
        return 0
    resp = _request("/api/bot/sync/controls/pending")
    rows = (resp or {}).get("pending", []) if resp else []
    if not rows:
        return 0
    acks = process_pending_controls(rows, store, allowlist_check=allowlist_check,
                                    on_change=on_change,
                                    live_control_refused=live_control_refused)
    if acks:
        _request("/api/bot/sync/controls/ack", {"acks": acks})
    return len(acks)


VALID_STANCE_MODES = frozenset({"defensive", "balanced", "aggressive", "manual"})


def pull_and_apply_stance(store=None) -> bool:
    """Fetch a web-queued strategy-stance change and apply it — ADMIN ONLY.

    Stance (RUNTIME.strategy_mode) is a GLOBAL operator setting, so this is
    deliberately stricter than the per-user controls above: the request is
    applied only when the requesting telegram user's tier in the bot's own
    UserStore (the tier authority) is 'admin'. Anything else is acked away
    (dropped) so a non-admin request can't sit in the queue forever. Returns
    True when a stance was actually applied.
    """
    if not SYNC_SECRET or store is None:
        return False
    resp = _request("/api/bot/sync/stance/pending")
    row = (resp or {}).get("pending") if resp else None
    if not row:
        return False
    mode = str(row.get("mode") or "").lower()
    tg = str(row.get("telegram_id") or "")
    applied = False
    try:
        if mode in VALID_STANCE_MODES and tg and store.get_tier(tg) == "admin":
            from bot.core import settings_registry
            applied = bool(settings_registry.apply(
                "strategy_mode", mode, actor=f"telegram:{tg}",
                via="website-queue").get("ok"))
            log.info("Web stance change applied: %s (by tg=%s)", mode, tg)
            try:
                from bot.core.agent_feed import FEED
                FEED.emit("stance", f"Stance changed to {mode.capitalize()}",
                          data={"mode": mode, "via": "web"})
            except Exception:
                pass
        else:
            log.warning("Web stance change REJECTED: mode=%r tg=%r tier=%r",
                        mode, tg, store.get_tier(tg) if tg else None)
    except Exception as exc:
        log.warning("stance pull: apply failed: %s", exc)
    # Always ack so the row clears — rejected requests must not retry forever.
    _request("/api/bot/sync/stance/ack", {"applied": applied, "mode": mode})
    return applied


def fetch_flatten_pending() -> list[dict]:
    """Fetch queued emergency-stop flatten requests. Empty when unconfigured."""
    if not SYNC_SECRET:
        return []
    resp = _request("/api/bot/sync/flatten/pending")
    return (resp or {}).get("pending", []) if resp else []


def ack_flatten(acks: list[dict]) -> None:
    """Clear completed flatten requests on the website (only ok=True rows clear)."""
    if acks and SYNC_SECRET:
        _request("/api/bot/sync/flatten/ack", {"acks": acks})
