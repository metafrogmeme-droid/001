"""
RUNECLAW User Store — file-backed user management with roles and tiers.
Persists to data/users.json. Thread-safe with file locking.

Roles control access (what you CAN do):
  admin > trader > viewer > pending

Tiers control features (what you GET):
  admin > elite > pro > basic

New users are auto-approved as trader/basic with paper trading.
Only admins (or users explicitly granted) can trade live.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime
from bot.compat import UTC
from pathlib import Path
from typing import Optional

from bot.utils.logger import audit, system_log

from bot.utils.atomic_write import atomic_write_json
from bot.utils.paths import state_path

# ── Roles: access control ──────────────────────────────────────
# Order is most-privileged first; /users renders in this order.
ROLES = ("admin", "trader", "paper", "viewer", "pending")

# Permissions whose commands mutate state SHARED BY EVERY ACCOUNT — the kill
# switch, the resume, the scan universe. Not a taste judgement; each is derived
# from what the handlers under it actually call, and
# tests/test_self_admission_is_not_vouched.py re-derives this set from the
# source on every run rather than trusting the list below:
#
#   halt   /halt /pause /emergency_stop and the destructive inline callbacks →
#          engine.risk.emergency_halt(), every per-user RiskEngine halted,
#          engine._pending_ideas cleared, engine._transition(HALTED)
#   reset  /reset /resume → engine.reset_circuit_breaker_all(), which by its own
#          docstring resets "the shared engine AND every per-user RiskEngine"
#          and clears engine._halted
#   mode   /mode → RUNTIME.asset_universe = ..., the universe every account's
#          scans run against
#
# `run` was a candidate and is NOT here. It writes engine._pending_ideas — but
# so do analyze_asset and pro_scan, and `scan` is in the VIEWER set, so the idea
# book is already shared by everyone who can scan. Removing `run` alone would be
# a refactor bought with no safety.
OPERATOR_CONTROL_PERMISSIONS = frozenset({"halt", "reset", "mode"})

# The OTHER kind of trader-only permission: one that reaches no shared state
# (so the operator-control derivation in
# tests/test_operator_controls_are_derived.py would rightly refuse it in the
# set above) but is withheld from the self-admission role because it moves
# the caller's own real money and nobody vouched for a self-admitted user. The
# two sets are pinned apart so neither reason can be borrowed for the other.
#
# EMPTY since 8 December 2026. Its one entry was `stake`. The owner's rule
# since then is that ordinary users paper trade and admins may trade live, and
# /stake and /unstake move real funds on a linked Bitget Earn account with no
# paper Earn path, so `trader` no longer holds `stake`: admin's wildcard does,
# and `is_admin_only_permission("stake")` is what keeps it expiring
# (tests/test_stake_is_admin_only.py).
VOUCHED_ONLY_PERMISSIONS: frozenset[str] = frozenset()

# A user who let themselves in through PAPER_AUTO_ACCEPT gets this role, and an
# admin's /approve grants "trader". They were the SAME role, which is the whole
# of H4: the door opened for the Arena on-ramp handed every stranger who
# messaged the bot the permission set a vouched-for teammate holds — including
# `reset`, whose /reset clears the operator's tripped circuit breaker globally.
#
# `authorize()` clamps to this role whenever the admitting party is
# SELF_ADMISSION_BY, so the separation does not depend on every call site
# remembering it.
SELF_ADMISSION_ROLE = "paper"
SELF_ADMISSION_BY = "auto-accept"


def is_vouchable(telegram_id) -> bool:
    """Whether an admin could EVER have approved this id by hand.

    Both admin admission surfaces — ``/approve`` and the ``admit:`` inline
    callback — take a raw id typed by a human and refuse anything non-numeric,
    because Telegram ids are numeric and a typo must not conjure a phantom
    account. Web-only identities (``web:<n>``, provisioned by the gateway on
    first request) therefore cannot reach either one.

    That makes this predicate load-bearing OUTSIDE those two handlers. It is
    the reason ``scripts/migrate_self_admitted_roles.py`` can say a ``web:``
    account carrying no ``admitted_by`` was provisioned by the door rather than
    merely predating the stamp — for a numeric id those two are genuinely
    indistinguishable, and for a web id only one of them is possible. It lives
    here, and the handlers call it, so that claim rests on the same function
    they enforce instead of on an inference about their source.

    ASCII is checked as well as digit-ness, which the two `isdigit()` calls
    this replaces did not. `"٣٤".isdigit()` and `"²".isdigit()` are both True,
    so `/approve ٣٤` opened a record under a key no Telegram id can ever equal
    — a phantom account, permanently unreachable by the person it names.
    """
    s = str(telegram_id)
    return s.isascii() and s.isdigit()

ROLE_PERMISSIONS: dict[str, set[str]] = {
    "admin": {"*"},  # everything
    # "lang" is in every role including pending: /lang is documented under
    # "Start here" for all users, and a person who cannot read the interface
    # cannot ask for permission to change its language. It sets a display
    # preference and touches nothing else.
    # `exposure`, `networth`, `research` and `rwa` were invented at the
    # @guard(...) decorator and never added here, so the permission string
    # existed and NO role held it: only admin (which holds "*") could run four
    # commands the catalog documents for everyone. All four are read-only and
    # either caller-scoped (`fetch_exposure(self._get_tg_id(update))`,
    # /networth's own docstring says "the caller's own") or pure market data
    # (/research a symbol, /rwa a sector radar) — nothing shared, nothing
    # mutable — so the PERMISSION was the error, not the catalogue.
    #
    # `token` (the contract detective) joins them on the same reasoning: it
    # reads public chain data, decides nothing, and writes nothing. It does
    # spend the shared explorer quota, which /research and /rwa already do
    # through their own upstreams — if that budget ever needs defending it
    # should be defended by a rate limit, not by hiding a safety check from
    # the users most likely to be handed a scam address.
    # `patterns` is held by no role but admin. Its card reads the engine's
    # learning store, where every account's closes are recorded with no
    # owner, so no caller's own book can be read out of it; viewers, paper
    # users and web chat were shown everyone's. `compliance` is the same
    # shape: a read of shared state, so the role gate is what refuses.
    # `costs` is the same again: /costs prints the deployment's model and
    # API spend, one ledger with no per-caller reading, and it was printing
    # the operator's bill to viewers and paper users beside their own equity.
    # `cgc` is the conservation-brake window table. It is read-only, like
    # `rwa`. The handler still refuses a non-admin; holding the permission
    # is what lets the role gate reach that check.
    "trader": {
        "lang",
        "start", "help", "dashboard", "scan", "deepscan", "analyze", "portfolio",
        "trade", "risk", "status", "connect", "enforcing", "rejected", "halt", "reset", "macro",
        "backtest", "walkforward", "journal", "run", "learn",
        "proposals", "optimize", "mode", "playbook",
        "exposure", "networth", "research", "rwa", "fvb", "cgc", "token", "memeplan",
        "nft", "spot", "airdrops", "etf",
        "replay", "letter", "venue_router", "meme_radar", "wallet", "defi", "price_alert",
        # Idle yield: the caller's linked wallet, read-only. Telegram's
        # /idleyield stays the operator scan via its own _is_admin check.
        "idleyield",
        # The caller's own dated chat note. It reads nothing shared.
        "memory",
        # /tier: the caller's own tier and what each tier includes. It reads
        # the caller's grant and the deployment's ladder, nothing shared.
        "tier",
        # /mystrategy: a trader's own tighten-only confirm gate — it can only
        # REFUSE that trader's confirms, touches nothing shared, so it belongs
        # to exactly the role that can confirm trades.
        "mystrategy",
        # NOT `stake`. /stake and /unstake move real money on a linked Bitget
        # Earn account and there is no paper Earn, so they are admin-only
        # under the owner's rule (ordinary users paper trade). See
        # VOUCHED_ONLY_PERMISSIONS.
    },
    # Self-admission (PAPER_AUTO_ACCEPT). "trader" minus OPERATOR_CONTROL_
    # PERMISSIONS and VOUCHED_ONLY_PERMISSIONS, written out rather than
    # computed as a set difference,
    # because the two directions fail differently and only one of them fails
    # safe. Derived, a permission added to "trader" would land here too — which
    # is exactly how a stranger got `reset`. Written out, a new trader
    # permission is WITHHELD until somebody decides, and the new feature being
    # invisible to self-admitted users is a complaint, not a breach.
    #
    # The maintenance cost of writing it out is paid by a test, not by
    # remembering: test_self_admission_is_not_vouched pins
    # `trader - paper == OPERATOR_CONTROL_PERMISSIONS | VOUCHED_ONLY_PERMISSIONS`
    # exactly, so adding to one set without deciding about the other fails
    # loudly instead of drifting.
    "paper": {
        "lang",
        "start", "help", "dashboard", "scan", "deepscan", "analyze", "portfolio",
        "trade", "risk", "status", "connect", "enforcing", "rejected", "macro",
        "backtest", "walkforward", "journal", "run", "learn",
        "proposals", "optimize", "playbook",
        "exposure", "networth", "research", "rwa", "fvb", "cgc", "token", "memeplan",
        "nft", "spot", "airdrops", "etf",
        "replay", "letter", "venue_router", "meme_radar", "wallet", "defi", "price_alert",
        "idleyield",
        "mystrategy", "memory", "tier",
    },
    "viewer": {
        "lang",
        "start", "help", "dashboard", "scan", "deepscan", "status", "connect", "risk", "enforcing",
        "portfolio", "macro", "journal", "learn",
        "exposure", "networth", "research", "rwa", "fvb", "cgc", "token", "memeplan",
        "nft", "spot", "airdrops", "etf",
        "replay", "letter", "venue_router", "meme_radar", "wallet", "defi", "price_alert",
        "idleyield",
        "memory", "tier",
    },
    # "journal" STAYS here even though /journal moved to an operator group.
    # It is not /journal's permission alone — `/daily_report` is `@guard("journal")`
    # too, and it is genuinely user-facing. Dropping the string to "tidy up"
    # after moving the catalogue entry silently revoked /daily_report from every
    # trader and viewer; the test caught it. /journal is restricted by its own
    # inline `if not self._is_admin(update)`, which is the layer that actually
    # decides. A role permission is necessary, not sufficient.
    "pending": {"start", "help", "lang"},
}

# ── Tiers ─────────────────────────────────────────────────────
# The tier an operator GRANTS (`/set_tier`), in rank order: basic < pro <
# elite < admin. What a tier buys is not written here. It is the ladder in
# `bot/token/tier_gate.py` (FEATURE_MIN_TIER, which the operator can retune)
# and the chat quota's exemption, and `tier_gate.plan_ladder()` renders both
# for every card that names a tier.
#
# A per-tier feature table used to sit here. Nothing read it (`has_feature`
# had no caller), `pro` was a copy of `basic` word for word, and `elite` listed
# `live_trading_eligible`, which the tier model rules out in so many words
# (docs/TIER_MODEL.md §6: live limits are never tier-gated). A table nothing
# enforces is a claim, and that one was printed on the website's plan card.
TIERS = ("basic", "pro", "elite", "admin")

#: Each tier's rank. An unknown word has no rank, so it is never a grant.
TIER_RANK: dict[str, int] = {name: i for i, name in enumerate(TIERS)}

# Default tier for new auto-approved users
DEFAULT_TIER = "basic"


def _now_ts() -> float:
    """Now, epoch seconds. One seam for a paid period's clock."""
    return datetime.now(UTC).timestamp()


def paid_tier_buys_nothing(held: Optional[str], until: Optional[float],
                           tier: str, now: float) -> bool:
    """Whether a paid period of ``tier`` would change nothing for a member
    holding ``held`` (ending ``until``, None for no end): the same or a higher
    tier with no end date, or a higher paid tier still running. The one
    reading both the checkout and the grant ask."""
    if held not in TIER_RANK or tier not in TIER_RANK or TIER_RANK[held] < TIER_RANK[tier]:
        return False
    if until is None:
        return True
    return now < float(until) and held != tier


# ── A card subscription's share of the tier (the website's Stripe Pro) ──────
#
# The website sells Pro by the month with Stripe (app/routes/billing.js) and
# tells the bot what each Stripe event says (`UserStore.apply_stripe_sync`).
# That state is kept on its own key, `stripe`, never in `tier`/`tier_until`:
# a subscription ending must end the subscription's Pro and nothing else, not
# an operator's grant and not a Stars period. `_holding` is the one reading
# that puts the two together.

#: Stripe subscription statuses that hold Pro. Every other status
#: (past_due, unpaid, canceled, incomplete, incomplete_expired, paused, or the
#: pseudo-status a failed invoice is sent as) holds nothing.
STRIPE_HOLDING_STATUSES = ("active", "trialing")

#: How long past its period end a RENEWING subscription keeps Pro while the
#: renewal is collected. Stripe opens the next invoice at the period end and
#: attempts it about an hour later; the subscription's new period arrives as
#: its own event after that. A day covers that window. A failed renewal is
#: its own event (invoice.payment_failed) and ends Pro at once, so this never
#: extends a period nobody paid for past the moment Stripe says so. A
#: subscription set to cancel at its period end gets no grace: nothing is
#: coming.
STRIPE_RENEWAL_GRACE_S = 86_400

#: Stripe event ids kept per member, for idempotency. Stripe retries a
#: delivery for up to three days; a member sees a handful of events a month.
STRIPE_EVENTS_KEPT = 200


def _stripe_holding(rec: dict, now: float) -> Optional[tuple[str, Optional[float]]]:
    """``("pro", end)`` while the member's subscription holds Pro, else None.

    ``end`` is None for a subscription that renews (it has no end a buyer
    can plan around), else its period end."""
    s = rec.get("stripe")
    if not isinstance(s, dict) or s.get("status") not in STRIPE_HOLDING_STATUSES:
        return None
    until = s.get("until")
    if until is None:
        return None
    renews = s.get("renews") is True
    if now >= float(until) + (STRIPE_RENEWAL_GRACE_S if renews else 0):
        return None
    return "pro", (None if renews else float(until))


def _holding(rec: dict, now: float) -> tuple[str, Optional[float]]:
    """``(tier, end)`` a member record holds at ``now``: the one reading
    ``get_tier``, ``tier_until``, the paid grant and the trial all ask.

    The stored grant or period (``tier``, ``tier_until``; an ended period is
    Basic), and a Stripe subscription's Pro above it. ``end`` is None for a
    grant with no end date or a renewing subscription."""
    tier = rec.get("tier", DEFAULT_TIER)
    raw = rec.get("tier_until")
    until: Optional[float] = None if raw is None else float(raw)
    if until is not None and now >= until:
        tier, until = DEFAULT_TIER, None
    sub = _stripe_holding(rec, now)
    if sub is None:
        return tier, until
    rank, pro = TIER_RANK.get(tier, -1), TIER_RANK["pro"]
    if rank > pro:
        return tier, until
    if rank < pro:
        return sub
    if until is None or sub[1] is None:
        return "pro", None
    return "pro", max(until, sub[1])
# Default role for new auto-approved users. Every caller of register() leaves
# auto_role empty, so this one name covers BOTH self-provisioning doors: a
# stranger messaging the bot on Telegram and a stranger signing up on the
# website (bot/web/user_gateway.py). Neither has been vouched for by a human,
# so neither gets the vouched-for role.
#
# The web door was found first and patched at the TRANSPORT: `halt` is absent
# from _WEB_SKILL_PERMISSION, with a comment saying the map cannot include it
# *because* "Web ids are auto-provisioned with DEFAULT_AUTO_ROLE, which holds
# the 'halt' permission". That workaround stays — defence in depth — but it is
# no longer the only thing standing between a signup and the shared kill
# switch, which is the wrong place for that load to sit.
DEFAULT_AUTO_ROLE = SELF_ADMISSION_ROLE

# F-14: a SENSITIVE permission is refused after this much inactivity, so a
# hijacked-but-idle chat cannot move money or arm live trading. Named because it
# was an unexplained 86400 inside has_permission and the message it produced
# named neither the rule nor the remedy.
#
# WHICH permissions is `is_sensitive_permission` below, and this comment used to
# answer it too -- it named "trade/halt/reset/mode/golive/approve/revoke", the
# same seven a function-local set inside `permission_denial` named. Two copies
# of one answer, and driven against the real gate table both were wrong in both
# directions at once. The reading is one function now and this comment points at
# it rather than restating it.
SESSION_MAX_AGE_SECONDS = 86400


#: The sensitive permissions neither derivation below reaches, each declared
#: with its reason rather than left to a list. `trade` opens a position:
#: `paper` holds it, so the operator-control derivation (`trader - paper`)
#: does not name it, and it is not admin-only either. `connect` WRITES the
#: caller's exchange API keys (/connect) and ERASES every linked venue
#: (/disconnect): every role that may read the engine may link an account, so
#: the same two derivations miss it for the same reason. A row belongs here
#: only when it is consequential AND no derivation reaches it -- the guard
#: caps the set at two, and a THIRD row is the sign that the derivations are
#: the thing to fix. The declaration is CHECKED rather than trusted:
#: `tests/test_the_credential_writes_have_their_own_permission.py` walks the
#: handler sources for every command whose body writes the credential store
#: and requires its permission to expire (or an admin gate), so the next
#: command that grows a `store.set_venue(...)` under a read permission fails
#: by name.
DECLARED_SENSITIVE_PERMISSIONS = frozenset({"trade", "connect"})


def is_admin_only_permission(permission: str) -> bool:
    """True when no role holding a specific permission list carries ``permission``.

    The derivation `tests/test_the_income_map_says_who_may_run_a_command.py`
    already makes, moved to where the gate can read it: `ROLE_PERMISSIONS`
    gives admin the literal `{"*"}`, so "what admin holds" answers the wildcard
    and nothing else -- a permission is admin-only when NO OTHER ROLE carries
    it. The WILDCARD is read rather than the role NAME, and the difference is
    narrower than it first looks: a second `*` role reads identically either
    way, because `permission in {"*"}` is False for every real permission. What
    it buys is a role NAMED "admin" that carries a SPECIFIC list -- an ordinary
    role, which a name check would skip and this reads. The mutation round is
    what established that; the first draft of the claim named the case that is
    not a difference.

    A name no role carries at all -- a typo, or a permission invented at a
    @guard decorator and never added to the table, which has happened here four
    times -- answers True. That is fail-CLOSED and is the only honest direction:
    for every non-admin the role check in `permission_denial` has already
    refused it, and for an admin (who holds `*`) treating an unrecognised
    authority as sensitive costs one /start.
    """
    return not any(permission in perms
                   for perms in ROLE_PERMISSIONS.values() if "*" not in perms)


def is_sensitive_permission(permission: str) -> bool:
    """Does this permission's consequence justify re-asserting presence?

    THREE SOURCES AND ONE DECLARED ROW rather than a hand-written set, because
    the set this replaces was a function-local literal with one reader, and
    driven against the real gate table it was wrong in both directions:

    `golive`, `approve` and `revoke` named NO COMMAND. /golive -- arm live
    trading -- had been re-gated onto the `admin` permission and `admin` was
    never added, so /golive, /liveclose, /autoconfirm, /forcescan and
    /calibration silently stopped expiring. The stale word was the TOMBSTONE,
    not merely dead: a reader asking "is arming live trading session-protected?"
    found `golive` in the set and stopped. /approve and /revoke are gated by an
    in-body `_is_admin` that never reaches this function at all, so those two
    could not have done anything in either direction.

    `stake` was MISSING. /stake and /unstake move real funds on the caller's own
    linked venue account, and `VOUCHED_ONLY_PERMISSIONS` sits 1,000 lines up in
    this file naming exactly that as its reason -- while `trade`, which opens a
    real position on the same account behind the same confirm card, was
    expired. Same account, same money, opposite treatment.

    WHAT THE PERMISSION UNIT COULD NOT EXPRESS was recorded here rather than
    hidden, and then split. `status` gated /connect, /disconnect and /exchange
    -- the first two write and erase exchange API credentials -- beside nine
    read cards, so expiring it would have expired "is the bot running" and not
    expiring it left credential writes unexpired: a hijacked-but-idle chat,
    the case F-14 exists for, could replace or erase the account's keys with
    no /start. The two WRITES carry `connect` now, held by exactly the roles
    that hold `status` (the slice moved WHICH permission, not WHO may link),
    and /exchange stays on `status` because it is a read and a read that
    expires is a bot that stops answering questions. The split is by
    CONSEQUENCE, and the unit is still the permission: a command that writes
    the store under a read permission is caught by the structural rule the
    declared set's comment names, not by anything here.
    """
    return (permission in OPERATOR_CONTROL_PERMISSIONS
            or permission in VOUCHED_ONLY_PERMISSIONS
            or permission in DECLARED_SENSITIVE_PERMISSIONS
            or is_admin_only_permission(permission))

# `touch()` writes to disk at most this often. Every guarded command records
# activity; without a floor that is a users.json rewrite per message.
TOUCH_PERSIST_SECONDS = 300


log = logging.getLogger("runeclaw.user_store")


class StoreWriteHeld(RuntimeError):
    """A change that is IN FORCE in memory and NOT on disk.

    `set_live_trading`, `set_max_margin` and `set_sim_opt_in` change the map
    and then write the whole file. When the write raises -- a full disk, a
    permission -- the map already holds the change, so for THIS process the
    user is revoked / capped / paused (or granted / uncapped / live). A
    restart forgets it and nothing re-applies it. Reading the raise as
    "nothing happened" is wrong in the loosening direction for a grant and
    for `/paper off`, so the callers say what is in force and what is not.

    Carries the exception's CLASS and never its text: an OSError names the
    path, and this reaches an operator's chat.
    """

    def __init__(self, what: str, exc: BaseException) -> None:
        self.what = what
        self.detail = type(exc).__name__
        super().__init__(
            f"{what} -- HELD IN MEMORY, NOT SAVED: users.json could not be "
            f"written ({self.detail}); a restart forgets it")


class UserStore:
    """JSON-file backed user database with roles and tiers."""

    def __init__(self, path: str | Path = "data/users.json") -> None:
        self._path = state_path(path)
        self._lock = threading.Lock()
        self._users: dict[str, dict] = {}
        self._load()

    #: True when this process started with an empty store because there was
    #: nothing to read — as opposed to a store that is empty because nobody has
    #: registered. Surfaced by /users, because the two are the same list.
    started_empty: bool = False

    def _empty_because(self, why: str) -> None:
        """Say, once and loudly, that the roster is starting from nothing.

        Observed 2026-08-19: /users listed two accounts where there had been
        eighteen. The store was not corrupt — the quarantine guard below had
        never fired — and there is no code path anywhere that deletes a user.
        What it can do is start empty and then save, and from that moment the
        file on disk legitimately contains only whoever has messaged since.

        Unlike a failed READ there is nothing to refuse: no file to protect,
        and refusing would strand a real first boot. So the defence is that it
        cannot happen quietly.
        """
        self.started_empty = True
        log.warning(
            "user store starting EMPTY — %s. On a first boot this is correct. "
            "Otherwise every registered user will appear unregistered, and the "
            "first person to message the bot will be saved into the empty "
            "store. Check the data/ symlink and any recent restore before "
            "letting the bot write.", why)

    def _load(self) -> None:
        """An unreadable store is not an empty one.

        This carried the exact defect bot/core/exchange_credentials.py was
        fixed for, and which tests/test_credential_store_never_self_destructs
        documents: an unreadable file became `{}`, and the next `_save()` —
        triggered by the very next person to message the bot, since register()
        saves — wrote that empty map over the real one. Every user gone, on a
        single transient read.

        The catch includes **OSError**, which is what moves this from exotic to
        likely: a disk-full, a permissions blip, an EINTR. No corruption
        required, and the loss is silent because registering a user looks like
        it worked.

        A MISSING file is legitimately empty — first boot — and still saves.
        """
        self._load_failed = False
        if not self._path.exists():
            self._empty_because("no file at %s" % self._path)
            self._users = {}
            return
        # A ZERO-BYTE file counts as fresh, not damaged. It is ambiguous in
        # principle — a truncated write looks identical to a `touch` — but
        # _save() now goes through atomic_write (temp file + rename), so the
        # destination is never partially written and 0 bytes means nobody has
        # written it yet. Callers legitimately create the path first:
        # tests/test_web_live_gate.py hands UserStore an mkstemp path, and
        # treating that as corruption moved the file aside mid-test.
        #
        # THAT REASONING ONLY COVERS WRITES THIS CODE MADE. atomic_write
        # protects the destination from a partial write by _save(); it says
        # nothing about a truncating `cp`, a restore script, a disk-full from
        # another writer, or a shell redirect. Those produce a zero-byte file
        # too, and this branch cannot tell them from a `touch`.
        #
        # Loading empty is still right (there is nothing to read) and SAVING is
        # still right (first boot must work, and refusing would strand a real
        # fresh install). What was missing is that either way it is a store
        # that started with nobody in it, which is indistinguishable from a
        # healthy one the moment the first person registers.
        try:
            if self._path.stat().st_size == 0:
                self._empty_because("zero-byte file at %s" % self._path)
                self._users = {}
                return
        except OSError:
            pass
        try:
            with open(self._path) as f:
                self._users = json.load(f)
        except (json.JSONDecodeError, OSError) as exc:
            # Preserve the bytes before anything can touch the path again.
            _kept = ""
            try:
                _damaged = self._path.with_suffix(self._path.suffix + ".corrupt")
                if not _damaged.exists():
                    os.replace(str(self._path), str(_damaged))
                    _kept = f" Original preserved at {_damaged.name}."
            except OSError:
                _kept = " Could not preserve the original."
            self._load_failed = True
            self._users = {}
            log.critical(
                "users.json unreadable (%s) — REFUSING to write this store "
                "until it is repaired, so a registration cannot overwrite the "
                "real user list with an empty file.%s Users will appear "
                "unregistered until this is resolved, and every live-permission "
                "read (revoke, per-trade cap) REFUSES rather than answering "
                "from an empty map.",
                exc.__class__.__name__, _kept)

    def _save(self) -> None:
        # Fail-closed: never persist a map built from a FAILED read. Writing
        # here is what turns one unreadable file into permanent user loss.
        #
        # Unlike the credential store this does NOT raise. register() runs on
        # the message path for every user, and an exception there would take
        # the bot down rather than degrade it. Refusing the write preserves the
        # file on disk; the CRITICAL log is the alarm.
        if getattr(self, "_load_failed", False):
            log.critical("refusing to save users.json: the store failed to "
                         "load, so writing would destroy the real user list")
            return
        atomic_write_json(self._path, self._users, indent=2, default=str)

    def _save_or_hold(self, what: str, action: str) -> None:
        """Save, or audit HELD and raise `StoreWriteHeld` -- the change stays.

        The map is already changed when this runs, and it is left changed:
        undoing it would put a revoke back to "live" because the disk was
        full, which is the wrong direction; keeping it means this process
        honours the decision and the next successful save of ANY kind
        (the map is written whole) persists it. The audit names the class.
        """
        try:
            self._save()
        except OSError as exc:
            audit(system_log,
                  f"{what} -- HELD IN MEMORY, NOT SAVED: users.json could not "
                  f"be written ({type(exc).__name__})",
                  action=action, result="HELD")
            raise StoreWriteHeld(what, exc) from exc

    # ── Public API ─────────────────────────────────────────────

    def get(self, telegram_id: int | str) -> Optional[dict]:
        """Get user record or None."""
        with self._lock:
            return self._users.get(str(telegram_id))

    def load_failed(self) -> bool:
        """Whether users.json failed to load, so `get` answers None for
        everyone: "no record" and "could not read" look the same through it.
        The engine asks this before a live fill (`practice_fill.admission_unread`).

        Not `unreadable`: `VenueScan.unreadable` has that name, and a name two
        classes share is one `tests/test_no_new_unreachable_functions.py`
        cannot check."""
        return bool(getattr(self, "_load_failed", False))

    def register(self, telegram_id: int | str, name: str = "",
                 auto_role: str = "") -> dict:
        """Register a new user or return existing.

        New users are auto-approved as trader/basic with paper trading.
        Never overwrites role/tier on existing users.
        """
        if not auto_role:
            auto_role = DEFAULT_AUTO_ROLE
        if auto_role not in ROLES:
            auto_role = DEFAULT_AUTO_ROLE
        key = str(telegram_id)
        with self._lock:
            if key in self._users:
                # Update last_seen and name
                self._users[key]["last_seen"] = datetime.now(UTC).isoformat()
                if name and not self._users[key].get("name"):
                    self._users[key]["name"] = name
                # Backfill tier for legacy users without one
                if "tier" not in self._users[key]:
                    role = self._users[key].get("role", "pending")
                    self._users[key]["tier"] = "admin" if role == "admin" else DEFAULT_TIER
                # Auto-upgrade legacy PENDING users on interaction — users who
                # registered before auto-approve existed and never had a
                # decision made about them.
                #
                # NOT users an admin revoked. Both states are `role: "pending",
                # authorized: False`, so this branch could not tell them apart
                # and cheerfully re-authorized anyone /revoke had just removed:
                # /start called register(), so revoking someone lasted exactly
                # until their next message. `revoked_at` is the distinction —
                # written by revoke(), absent on a legacy record — and a
                # deliberate decision outranks a migration.
                if (self._users[key].get("role") == "pending"
                        and not self._users[key].get("revoked_at")):
                    self._users[key]["role"] = auto_role
                    self._users[key]["authorized"] = True
                    self._users[key]["can_trade_live"] = False
                    if "tier" not in self._users[key] or self._users[key]["tier"] == "pending":
                        self._users[key]["tier"] = DEFAULT_TIER
                    audit(system_log,
                          f"Legacy pending user auto-upgraded on interaction: {key}",
                          action="user_auto_upgrade", result="OK")
                self._save()
                return self._users[key]

            # New user: auto-approve as trader with basic tier
            user = {
                "telegram_id": key,
                "name": name,
                "role": auto_role,
                "tier": DEFAULT_TIER,
                "authorized": True,  # auto-approved
                "can_trade_live": False,  # paper only by default
                "sim_opt_in": False,  # per-user PAPER (sim) practice mode opt-in
                "created_at": datetime.now(UTC).isoformat(),
                "last_seen": datetime.now(UTC).isoformat(),
            }
            self._users[key] = user
            self._save()
            audit(system_log,
                  f"New user auto-approved: {key} ({name}) role={auto_role} tier={DEFAULT_TIER}",
                  action="user_auto_approve", result="OK")
            return user

    def authorize(self, telegram_id: int | str, role: str = "trader",
                  by: str = "") -> bool:
        """Promote a user to an authorized role. Returns True on success.

        ``by`` is the Telegram id of the ADMIN performing the approval. When it
        is given, the record is also stamped ``admitted_at``/``admitted_by`` —
        the flag ``is_admitted()`` reads and the only thing besides the env
        allowlist that opens the bot's gate (see TelegramHandler._is_allowlisted).

        The parameter is not cosmetic and it is not optional by accident. F-2
        closed the hole where any /start made a stranger an authorized trader,
        by gating access on env vars alone. That left `authorized: True` — which
        register() sets for everyone — meaning nothing, and left /approve unable
        to grant the access it announces. Splitting the two restores /approve
        while keeping the hole shut: register() cannot name an approving admin,
        so it cannot admit anyone.

        ``by`` ALSO decides how much can be granted. F-2's remaining half was
        that it stamps ``admitted_by`` with whatever it is handed, so
        ``by="auto-accept"`` — a door that opens with no human on the other side
        — could name any role in ROLES. It named "trader", and a stranger's
        first message bought them /reset on the operator's circuit breaker.
        Self-admission is clamped to SELF_ADMISSION_ROLE here rather than at the
        call site, for the same reason F-2 put the admission stamp here: a rule
        that lives in one funnel cannot be forgotten by the next caller.

        For the same reason, an admitting party may only be recorded against an
        id a human could have typed (``is_vouchable``). Web-only identities are
        provisioned by the gateway and can never be approved by hand, and a
        migration relies on that being true of every path, not just the two
        that check it themselves.
        """
        key = str(telegram_id)
        if by and by != SELF_ADMISSION_BY and not is_vouchable(key):
            # A HUMAN ADMISSION CAN ONLY BE STAMPED ON AN ID A HUMAN COULD HAVE
            # TYPED. Both admin surfaces already refuse a non-numeric id, so
            # this changes nothing today — it makes the refusal structural
            # instead of duplicated, for the same reason the clamp below lives
            # here: a rule that lives in one funnel cannot be forgotten by the
            # next caller, and the next caller is what would break it.
            #
            # What depends on it is off in scripts/migrate_self_admitted_roles:
            # it reads an absent `admitted_by` on a "web:<n>" record as PROOF
            # the gateway provisioned that account, and downgrades it, where
            # the same absence on a numeric id is left alone as unknowable.
            # That inference is only sound while this is the one door.
            audit(system_log,
                  f"Refused to record an admission for un-vouchable id {key!r}",
                  action="admission_refused", result="DENIED")
            return False
        if by == SELF_ADMISSION_BY:
            # A REVOCATION OUTRANKS THE OPEN DOOR. `_guard` self-admits anyone
            # who is not on the allowlist while PAPER_AUTO_ACCEPT is on, and
            # this method cleared `revoked_at` for every admission, so an
            # admin's /revoke lasted exactly until the revoked person's next
            # command: they were admitted again as paper, with nobody asked.
            # register() already refuses to upgrade a revoked record for the
            # same reason. Only a human's /approve (any other `by`) lifts a
            # revocation; self-admission is refused and the caller is left
            # outside the allowlist, so `_guard` asks the operator instead.
            with self._lock:
                revoked = bool(self._users.get(key, {}).get("revoked_at"))
            if revoked:
                audit(system_log,
                      f"Self-admission refused for revoked user {key}",
                      action="self_admission_refused", result="REVOKED")
                return False
        if by == SELF_ADMISSION_BY and role != SELF_ADMISSION_ROLE:
            # Clamp DOWN and record it. Refusing outright would leave the caller
            # having asked for access and received silence, which on the
            # auto-accept path means the newcomer is turned away with no reason
            # — the friction this door exists to remove.
            audit(system_log,
                  f"Self-admission asked for role={role!r}; "
                  f"granted {SELF_ADMISSION_ROLE!r}",
                  action="self_admission_clamped", result="CLAMPED")
            role = SELF_ADMISSION_ROLE
        if role not in ROLES or role == "pending":
            return False
        with self._lock:
            if key not in self._users:
                # Auto-create if approving unknown ID
                tier = "admin" if role == "admin" else DEFAULT_TIER
                self._users[key] = {
                    "telegram_id": key,
                    "name": "",
                    "role": role,
                    "tier": tier,
                    "authorized": True,
                    "can_trade_live": role == "admin",
                    "created_at": datetime.now(UTC).isoformat(),
                    "last_seen": datetime.now(UTC).isoformat(),
                }
            else:
                self._users[key]["role"] = role
                self._users[key]["authorized"] = True
                # Auto-set tier for admin role
                if role == "admin":
                    self._users[key]["tier"] = "admin"
                    self._users[key]["can_trade_live"] = True
            # Approving somebody clears a previous revocation — otherwise
            # /revoke followed by /approve leaves a record that reads as both.
            self._users[key].pop("revoked_at", None)
            if by:
                self._users[key]["admitted_at"] = datetime.now(UTC).isoformat()
                self._users[key]["admitted_by"] = str(by)
            self._save()
            audit(system_log,
                  f"User authorized: {key} as {role}"
                  + (f" by {by}" if by else " (no admitting admin recorded)"),
                  action="user_authorize", result="OK")
            return True

    def revoke(self, telegram_id: int | str) -> bool:
        """Revoke a user's access (set to pending)."""
        key = str(telegram_id)
        with self._lock:
            if key not in self._users:
                return False
            self._users[key]["role"] = "pending"
            self._users[key]["authorized"] = False
            self._users[key]["can_trade_live"] = False
            # Mark this as a DECISION, not an un-migrated legacy record.
            # Without it, register()'s legacy-pending auto-upgrade cannot tell
            # the two apart and re-authorizes them on their next message.
            self._users[key]["revoked_at"] = datetime.now(UTC).isoformat()
            # Drop the admission too, or /revoke would leave the gate open: the
            # allowlist reads admitted_by, not role.
            self._users[key].pop("admitted_at", None)
            self._users[key].pop("admitted_by", None)
            # Let them ask again — the one-shot request flag is what stops a
            # stranger spamming the operator, not a permanent ban.
            self._users[key].pop("access_requested_at", None)
            self._save()
            audit(system_log, f"User revoked: {key}",
                  action="user_revoke", result="OK")
            return True

    def forget(self, telegram_id: int | str) -> bool:
        """Erase a user's record entirely. Returns True if one existed.

        REVOKE IS NOT ERASURE, AND THE STORE HAD NOTHING ELSE.

        `revoke` above sets a record to pending and drops its admission — the
        right answer for withdrawing access, and the wrong one for "delete my
        account", because everything identifying stays: telegram id, name,
        referrer, language, timestamps. Until this existed there was no way for
        the bot to forget anybody, which is half of why the product had no
        deletion path at all.

        The key IS the identifier here, so the record goes rather than being
        blanked. A tombstone keyed by telegram id would still be a record that
        this telegram id used the product.

        The audit line deliberately records only that a deletion happened and
        for which id — the id is needed to make the erasure itself auditable,
        and nothing else about the person is written on the way out.
        """
        key = str(telegram_id)
        with self._lock:
            # RC-2026-019. On a failed load `_users` is {} and `_save` refuses
            # to write, so this returned False -- "there was no such record" --
            # for a file it could not READ. On an erasure request that is the
            # audit's central defect on the surface where it is least
            # forgivable: the caller reports "none", the request is recorded as
            # satisfied, and the record may still be on disk. Raise instead;
            # every caller already maps an exception to `error`.
            if getattr(self, "_load_failed", False):
                raise RuntimeError(
                    "users.json failed to load; cannot honour an erasure "
                    "request against a store that could not be read")
            if key not in self._users:
                return False
            del self._users[key]
            self._save()
            audit(system_log, f"User erased: {key}",
                  action="user_forget", result="OK")
            return True

    def is_authorized(self, telegram_id: int | str) -> bool:
        """Check if user exists and is authorized."""
        user = self.get(telegram_id)
        return user is not None and user.get("authorized", False)

    # ── Admission: an admin deliberately let this person in ────

    def is_admitted(self, telegram_id: int | str) -> bool:
        """Whether an ADMIN explicitly approved this user onto the bot.

        Distinct from ``authorized``, which register() sets for every first
        contact and therefore cannot gate anything. Both stamps are required:
        a record carrying only ``admitted_at`` names nobody responsible, and an
        unattributable admission is exactly what F-2 was closed against.
        """
        user = self.get(telegram_id)
        if not user:
            return False
        return bool(user.get("admitted_at") and user.get("admitted_by")
                    and user.get("authorized", False))

    def mark_access_requested(self, telegram_id: int | str) -> bool:
        """Flag that this user has been turned away; True the FIRST time only.

        The operator gets one notification per person, not one per refused
        command — a stranger tapping through the menu would otherwise page them
        twenty times. Cleared by revoke() so a later re-request still lands.
        """
        key = str(telegram_id)
        with self._lock:
            rec = self._users.get(key)
            if rec is None or rec.get("access_requested_at"):
                return False
            rec["access_requested_at"] = datetime.now(UTC).isoformat()
            self._save()
            return True

    def record_referrer(self, telegram_id: int | str, ref_code: str) -> bool:
        """Attribute this user to whoever invited them. First writer wins.

        Write-once on purpose. A referral is a fact about how someone arrived,
        so a later `/start ref_<someone-else>` must not rewrite history — and
        without that rule the field is trivially farmable by resending your own
        link to an existing user.

        Self-referral is refused: the code is the referrer's, and crediting
        yourself is the first thing anyone tries.
        """
        key = str(telegram_id)
        code = str(ref_code or "").strip()
        if not code:
            return False
        with self._lock:
            record = self._users.get(key)
            if record is None or record.get("referred_by"):
                return False
            if code == record.get("referral_code") or code == key:
                return False
            record["referred_by"] = code
            record["referred_at"] = datetime.now(UTC).isoformat()
            self._save()
            audit(system_log, f"User {key} attributed to referrer {code}",
                  action="user_referral", result="OK")
            return True

    def touch(self, telegram_id: int | str) -> None:
        """Record activity for the F-14 session window, persisting it.

        _guard used to refresh ``last_seen`` by mutating the dict in place with
        no save, so the timestamp lived only in memory. Every restart reverted
        each user to whatever was last written — for most people their
        registration — and the first sensitive command after a redeploy was
        refused as a permission problem. The window only means "24h of
        inactivity" if inactivity survives a restart.

        Writes are throttled to TOUCH_PERSIST_SECONDS; a lag of minutes against
        a 24-hour window changes no decision.
        """
        key = str(telegram_id)
        now = datetime.now(UTC)
        with self._lock:
            rec = self._users.get(key)
            if rec is None:
                return
            previous = rec.get("last_seen") or ""
            rec["last_seen"] = now.isoformat()
            due = True
            if previous:
                try:
                    due = ((now - datetime.fromisoformat(previous)).total_seconds()
                           >= TOUCH_PERSIST_SECONDS)
                except (ValueError, TypeError):
                    due = True
            if due:
                self._save()

    # ── Live trading permission ────────────────────────────────

    def web_live_enabled(self, telegram_id: int | str) -> bool:
        """Dedicated per-user opt-in for WEB live trading (web:<id> only).

        Deliberately separate from ``can_trade_live``: that flag stays
        structurally False for web ids (below), so a stale/legacy
        ``can_trade_live`` value can never open the web live path. This is the
        one flag the web live gate reads, and it only ever means anything for a
        web-only identity that also passes every other precondition (operator
        feature switch, own keys, enforce-mode Authority Envelope).
        """
        if not str(telegram_id).startswith("web:"):
            return False
        user = self.get(telegram_id)
        if not user or not user.get("authorized", False):
            return False
        return bool(user.get("web_live_enabled", False))

    def set_web_live_enabled(self, telegram_id: int | str, enabled: bool) -> bool:
        """Set the web live opt-in flag (web:<id> only). Returns True on success."""
        key = str(telegram_id)
        if not key.startswith("web:"):
            return False
        with self._lock:
            if key not in self._users:
                return False
            self._users[key]["web_live_enabled"] = bool(enabled)
            self._save()
            audit(system_log,
                  f"Web live trading {'enabled' if enabled else 'disabled'} for {key}",
                  action="web_live_permission", result="OK")
            return True

    def get_lang(self, telegram_id: int | str):
        """The user's stored UI language, or None if never set (unset signal)."""
        with self._lock:
            u = self._users.get(str(telegram_id))
            return u.get("lang") if isinstance(u, dict) else None

    def set_lang(self, telegram_id: int | str, lang: str) -> bool:
        """Set the user's UI language. Returns True on success."""
        key = str(telegram_id)
        with self._lock:
            if key not in self._users:
                return False
            self._users[key]["lang"] = lang
            self._save()
            audit(system_log, f"Language set to {lang} for {key}",
                  action="set_lang", result="OK")
            return True

    def can_trade_live(self, telegram_id: int | str) -> bool:
        """Check if user is allowed to execute live trades.

        Only admins can trade live by default. Users with explicit
        'can_trade_live' flag override this. Non-admins always get
        paper execution even when the bot is in live mode.
        """
        # Web-only identities ("web:<id>", provisioned by the web gateway)
        # are structurally paper-only — even an explicit flag can't override.
        # (Web live execution rides the SEPARATE web_live_enabled flag + gate.)
        if str(telegram_id).startswith("web:"):
            return False
        user = self.get(telegram_id)
        if not user or not user.get("authorized", False):
            return False
        # Explicit flag takes priority
        if "can_trade_live" in user:
            return bool(user["can_trade_live"])
        # Default: only admins can trade live
        return user.get("role") == "admin"

    def live_trading_revoked(self, telegram_id: int | str) -> bool:
        """True only when an operator has EXPLICITLY turned live trading off.

        Distinct from ``not can_trade_live(...)``, which is also false for
        everyone who was simply never granted it. Once live trading opens to
        every key-holder, "never granted" stops being a denial and only an
        explicit revoke is — so the two questions need separate answers.

        It reads ``live_revoked_at`` and NOT ``can_trade_live is False``, which
        was the first attempt and was wrong: ``register()`` writes
        ``can_trade_live: False`` on every new account as the paper-only
        DEFAULT, so that test called every trader revoked and would have banned
        the entire user base the moment live opened. A default and a decision
        are different facts and the store has to record them separately.

        A store that FAILED TO LOAD raises rather than answering: its map is
        empty, so every user reads as never revoked, and under the open live
        policy (the shipped default) "not revoked" plus linked keys is a live
        order. Driven, a corrupt `users.json` placed a $500 ticket for a user
        whose revoke and per-trade cap were in the file that did not read.
        Every caller already maps an exception to a refusal, which is the
        erasure path's own rule one method down.
        """
        self._refuse_permission_read("live_trading_revoked")
        user = self.get(telegram_id)
        if not user:
            return False
        return bool(user.get("live_revoked_at"))

    def _refuse_permission_read(self, question: str) -> None:
        """A permission read off a store that failed to load is not a reading.

        `_users` is `{}` after a failed load and the writers already refuse;
        a READER answering from that map answers the most permissive value
        it has -- "not revoked", "no cap" -- for every person the file holds.
        Raised, never logged and swallowed, because the money path's callers
        (`per_user_live_eligibility`, `_per_user_margin_cap`,
        `_can_trade_live`) each read an exception as a refusal."""
        if getattr(self, "_load_failed", False):
            raise RuntimeError(
                f"users.json failed to load; {question} cannot be read "
                "(a store that could not be read is not a permissive one)")

    def set_live_trading(self, telegram_id: int | str, enabled: bool) -> bool:
        """Grant or revoke live trading permission for a user."""
        key = str(telegram_id)
        with self._lock:
            if key not in self._users:
                return False
            self._users[key]["can_trade_live"] = enabled
            # A DECISION, recorded apart from the flag. `can_trade_live: False`
            # is also what register() writes by default, so the flag alone
            # cannot say whether a human ruled on this account.
            if enabled:
                self._users[key].pop("live_revoked_at", None)
            else:
                self._users[key]["live_revoked_at"] = datetime.now(UTC).isoformat()
            what = f"Live trading {'enabled' if enabled else 'disabled'} for user {key}"
            self._save_or_hold(what, "live_trading_permission")
            audit(system_log, what, action="live_trading_permission", result="OK")
            return True

    def max_margin(self, telegram_id: int | str) -> Optional[float]:
        """Operator-set max margin (USD) a user may commit to a single live trade,
        or None if unset. Used by the engine to tighten the per-user position cap.

        Raises on a store that failed to load: `None` is "no cap was set", and
        nobody read the file to say so (`_refuse_permission_read`)."""
        self._refuse_permission_read("max_margin")
        user = self.get(telegram_id)
        if not user:
            return None
        v = user.get("max_margin_usd")
        if v is None:
            return None
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        return f if f > 0 else None

    def set_max_margin(self, telegram_id: int | str, usd: Optional[float]) -> bool:
        """Set (or clear, when usd is None) a user's per-trade max margin cap.
        Returns True on success, False if the user does not exist."""
        key = str(telegram_id)
        with self._lock:
            if key not in self._users:
                return False
            if usd is None:
                self._users[key].pop("max_margin_usd", None)
            else:
                self._users[key]["max_margin_usd"] = float(usd)
            what = (f"Max margin {'cleared' if usd is None else f'set to ${usd:.2f}'} "
                    f"for user {key}")
            self._save_or_hold(what, "user_max_margin")
            audit(system_log, what, action="user_max_margin", result="OK")
            return True

    def anomaly_prefs(self, telegram_id: int | str) -> dict:
        """This user's anomaly-alert scope and interval, with the defaults
        filled in.

        ALWAYS ANSWERS, including for a user this store has never seen: the
        alert path runs on a timer and must not fail closed into silence, nor
        open into the flood the defaults exist to stop. A stored value that
        is not usable is dropped rather than honoured — `normalise_*` answer
        None for junk, and the default is what a caller gets then, because a
        corrupt row should not be able to widen the scope.
        """
        from bot.core.anomaly_scope import (
            DEFAULT_BUDGET_PER_HOUR,
            DEFAULT_INTERVAL_SEC,
            SCOPE_HELD,
            normalise_budget,
            normalise_interval,
            normalise_scope,
        )

        user = self.get(telegram_id) or {}
        raw = user.get("anomaly_prefs") or {}
        if not isinstance(raw, dict):
            raw = {}
        return {
            "scope": normalise_scope(raw.get("scope")) or SCOPE_HELD,
            "interval": (normalise_interval(raw.get("interval"))
                         or DEFAULT_INTERVAL_SEC),
            # Same rule as the other two: a stored value that is not usable
            # is dropped, and the default is the QUIET one.
            "budget": (normalise_budget(raw.get("budget"))
                       or DEFAULT_BUDGET_PER_HOUR),
        }

    def set_anomaly_prefs(self, telegram_id: int | str, *,
                          scope: str | None = None,
                          interval: int | None = None,
                          budget: int | None = None) -> bool:
        """Set any dial, leaving the others alone. False if unknown user.

        The caller normalises and refuses; this stores what it is given, so a
        `None` here means "not being changed" rather than "clear it" — two
        dials with independent defaults have no meaningful cleared state.
        """
        key = str(telegram_id)
        with self._lock:
            if key not in self._users:
                return False
            prefs = self._users[key].get("anomaly_prefs")
            if not isinstance(prefs, dict):
                prefs = {}
            if scope is not None:
                prefs["scope"] = scope
            if interval is not None:
                prefs["interval"] = int(interval)
            if budget is not None:
                prefs["budget"] = int(budget)
            self._users[key]["anomaly_prefs"] = prefs
            self._save()
            audit(system_log,
                  f"Anomaly alert prefs for user {key}: {prefs}",
                  action="user_anomaly_prefs", result="OK")
            return True

    def sim_opt_in(self, telegram_id: int | str) -> bool:
        """Whether this user has opted into PAPER (sim) practice mode. When True
        (and PAPER_SIM_OPT_IN_ENABLED), their confirmed trades are simulated into
        their paper portfolio instead of sent to the exchange."""
        user = self.get(telegram_id)
        if not user or not user.get("authorized", False):
            return False
        return bool(user.get("sim_opt_in", False))

    def set_sim_opt_in(self, telegram_id: int | str, enabled: bool) -> bool:
        """Opt a user into or out of PAPER (sim) practice mode."""
        key = str(telegram_id)
        with self._lock:
            if key not in self._users:
                return False
            self._users[key]["sim_opt_in"] = enabled
            what = f"Paper sim mode {'enabled' if enabled else 'disabled'} for user {key}"
            self._save_or_hold(what, "sim_opt_in")
            audit(system_log, what, action="sim_opt_in", result="OK")
            return True

    # ── Tier management ────────────────────────────────────────

    def get_tier(self, telegram_id: int | str) -> str:
        """Get user's current tier. Returns 'basic' for unknown users.

        A paid period (``tier_until``, written by `grant_paid_tier` or
        `claim_trial`) that has ended answers Basic: the stored word is what
        was bought, not what is held now. A website Stripe subscription that
        holds Pro counts too (`_holding`, the one reading).
        """
        user = self.get(telegram_id)
        if not user:
            return DEFAULT_TIER
        return _holding(user, _now_ts())[0]

    def tier_until(self, telegram_id: int | str) -> Optional[float]:
        """When the tier the caller holds ends (epoch seconds), or None for a
        grant with no end (the operator's ``/set_tier``), a renewing Stripe
        subscription, or no record. An ended period is no period: None."""
        user = self.get(telegram_id)
        if not user:
            return None
        return _holding(user, _now_ts())[1]

    def grant_paid_tier(self, telegram_id: int | str, tier: str, days: int,
                        charge_id: str) -> Optional[dict]:
        """Record a paid period of ``tier`` for ``days``. None if refused.

        Idempotent on ``charge_id``: Telegram may deliver one payment twice,
        and a second delivery must not buy a second period. A period of the
        same tier still running is extended from its end; anything else
        starts now. Refused (None) when the record is missing, the tier is not
        sold (only Pro and Elite are), or the member already holds the same or
        a higher tier with no end date or a higher paid tier still running:
        the caller refunds, because selling it would buy nothing. What the
        member holds is `_holding`, so a renewing Stripe subscription is Pro
        with no end date, and a Stars Pro period is not sold on top of it.
        """
        if tier not in ("pro", "elite") or int(days) <= 0 or not charge_id:
            return None
        key = str(telegram_id)
        now = _now_ts()
        with self._lock:
            rec = self._users.get(key)
            if rec is None:
                return None
            charges = rec.setdefault("paid_charges", [])
            if charge_id in charges:
                return {"tier": rec.get("tier"), "until": rec.get("tier_until"),
                        "duplicate": True}
            held, until = _holding(rec, now)
            if paid_tier_buys_nothing(held, until, tier, now):
                return None
            start = now
            if until is not None and held == tier and now < until:
                start = until
            new_until = start + int(days) * 86_400
            charges.append(charge_id)
            rec["tier"] = tier
            rec["tier_until"] = new_until
            self._save()
            audit(system_log,
                  f"Paid tier: {key} {held} -> {tier} for {int(days)}d",
                  action="tier_paid", result="OK")
            return {"tier": tier, "until": new_until, "duplicate": False}

    @staticmethod
    def _trial_refusal(rec: Optional[dict], now: float) -> Optional[str]:
        """Why this record cannot take the trial now, or None: the one reading
        ``claim_trial`` grants on and ``trial_refusal`` reports."""
        if rec is None:
            return "no_member"
        if rec.get("trial_claimed_at") is not None:
            return "claimed"
        held, _until = _holding(rec, now)
        if TIER_RANK.get(held, -1) >= TIER_RANK["pro"]:
            return "has_plan"
        if rec.get("paid_charges"):
            return "has_paid"
        return None

    def trial_refusal(self, telegram_id: int | str) -> Optional[str]:
        """Why ``telegram_id`` could not claim the trial now (``no_member``,
        ``claimed``, ``has_plan``, ``has_paid``), or None when it could. Read,
        never written: the /upgrade card asks it before naming the trial."""
        with self._lock:
            return self._trial_refusal(self._users.get(str(telegram_id)), _now_ts())

    def claim_trial(self, telegram_id: int | str, days: int) -> dict:
        """Grant the one free trial of Pro for ``days``, once per member, ever.

        ``{"ok": True, "reason": "granted", "tier", "until"}`` on the claim
        that grants it. Otherwise ``{"ok": False, "reason": ...}``:

        ``no_trial``   ``days`` is not above zero: nothing is offered.
        ``no_member``  there is no record to hold the claim.
        ``claimed``    the trial was claimed before (``claimed_at`` says when).
                       Final: a lapse, an operator's ``/set_tier`` or a restart
                       never makes it claimable again.
        ``has_plan``   the member holds Pro or higher now, so a trial adds
                       nothing. The trial is NOT used up: it stays claimable
                       for when that plan ends.
        ``has_paid``   the member has bought a period before; the trial is for
                       trying Pro, and they have.

        Idempotent in the only sense that matters for a gift: a second call,
        however soon, grants nothing and moves no date. The trial is a period
        like a paid one (``tier_until``), so it lapses to Basic, a Pro period
        bought during it extends from its end, and Elite starts now.
        """
        if int(days) <= 0:
            return {"ok": False, "reason": "no_trial"}
        key = str(telegram_id)
        now = _now_ts()
        with self._lock:
            rec = self._users.get(key)
            why = self._trial_refusal(rec, now)
            if why is not None or rec is None:
                out: dict = {"ok": False, "reason": why or "no_member"}
                if why == "claimed" and rec is not None:
                    out["claimed_at"] = float(rec["trial_claimed_at"])
                return out
            held, _until = _holding(rec, now)
            until = now + int(days) * 86_400
            rec["trial_claimed_at"] = now
            rec["tier"] = "pro"
            rec["tier_until"] = until
            self._save()
            audit(system_log, f"Trial: {key} {held} -> pro for {int(days)}d",
                  action="tier_trial", result="OK")
            return {"ok": True, "reason": "granted", "tier": "pro", "until": until}

    # ── The website's Stripe subscription ──────────────────────────

    def stripe_checkout_refusal(self, member: int | str) -> Optional[str]:
        """Why a monthly Pro subscription must not be sold to ``member`` now,
        or None to sell it. Asked before the website opens a Checkout.

        ``no_member``   no record would hold it.
        ``subscribed``  a subscription already holds Pro: a second one would
                        bill twice for one plan.
        ``has_plan``    Pro or higher with no end date, or a higher plan still
                        running (`paid_tier_buys_nothing`, the reading the Stars
                        checkout asks). A trial or a Stars Pro period with an
                        end does not refuse: the subscription carries on past it.
        """
        now = _now_ts()
        with self._lock:
            rec = self._users.get(str(member))
            if rec is None:
                return "no_member"
            if _stripe_holding(rec, now) is not None:
                return "subscribed"
            held, until = _holding(rec, now)
        return "has_plan" if paid_tier_buys_nothing(held, until, "pro", now) else None

    def _member_for_subscription(self, subscription: str) -> Optional[str]:
        """The member whose record holds ``subscription``. Caller holds the lock."""
        for key, rec in self._users.items():
            s = rec.get("stripe")
            if isinstance(s, dict) and s.get("subscription") == subscription:
                return key
        return None

    def apply_stripe_sync(self, member: Optional[str], *, event_id: str, created: float,
                          subscription: str, customer: Optional[str], status: str,
                          until: Optional[float], renews: bool) -> dict:
        """Record what one Stripe event says of a member's Pro subscription.

        Sent by the website's webhook (app/routes/billing.js) through the
        gateway, one call per verified event. ``member`` is the id the
        Checkout was opened for (a Telegram id or ``web:<id>``), carried in
        the subscription's metadata; None looks the member up by
        ``subscription``. ``status`` is Stripe's subscription status (or
        ``payment_failed`` for a failed invoice), ``until`` the current period
        end, ``renews`` False once the subscription is set to cancel.

        ``{"ok": True, "reason": "applied" | "duplicate" | "stale", "tier"}``:
        - ``duplicate``: this event id was recorded already. Stripe delivers
          at least once, so a second delivery changes nothing.
        - ``stale``: an older event than the one last applied to this
          subscription. Stripe does not deliver in order; the newer state
          stands. The id is recorded.
        ``{"ok": False, "reason": ...}`` for ``bad_event``, ``no_member``, and
        ``other_subscription`` (a second subscription while one already holds
        Pro: recorded, not applied, and left for the operator to refund).

        Only the ``stripe`` key is written. An operator's grant, a Stars
        period and the trial are never touched, so a subscription ending ends
        the subscription's Pro and nothing else.
        """
        holds = status in STRIPE_HOLDING_STATUSES
        if (not isinstance(event_id, str) or not event_id or not isinstance(subscription, str)
                or not subscription or not isinstance(status, str) or not status
                or not isinstance(created, (int, float)) or isinstance(created, bool)
                or (holds and not isinstance(until, (int, float)))):
            return {"ok": False, "reason": "bad_event"}
        now = _now_ts()
        with self._lock:
            key = (str(member) if member is not None and str(member) in self._users
                   else None if member is not None
                   else self._member_for_subscription(subscription))
            if key is None:
                return {"ok": False, "reason": "no_member"}
            rec = self._users[key]
            seen = rec.setdefault("stripe_events", [])
            if event_id in seen:
                return {"ok": True, "reason": "duplicate", "tier": _holding(rec, now)[0]}
            seen.append(event_id)
            del seen[:-STRIPE_EVENTS_KEPT]
            cur = rec.get("stripe") if isinstance(rec.get("stripe"), dict) else None
            reason = "applied"
            if cur is not None and cur.get("subscription") != subscription:
                if _stripe_holding(rec, now) is not None:
                    reason = "other_subscription"
            elif cur is not None and float(cur.get("as_of", 0)) > float(created):
                reason = "stale"
            if reason == "applied":
                rec["stripe"] = {
                    "subscription": subscription,
                    "customer": customer if isinstance(customer, str) and customer else None,
                    "status": status,
                    "until": float(until) if holds and until is not None else None,
                    "renews": bool(renews) if holds else False,
                    "as_of": float(created),
                }
            self._save()
            tier = _holding(rec, now)[0]
            audit(system_log,
                  f"Stripe: {key} {status} ({reason}) -> {tier}",
                  action="tier_stripe", result="OK" if reason != "other_subscription" else "HELD")
            if reason == "other_subscription":
                return {"ok": False, "reason": reason, "tier": tier}
            return {"ok": True, "reason": reason, "tier": tier}

    def set_tier(self, telegram_id: int | str, tier: str) -> bool:
        """Set a user's tier. Admin only operation.

        An operator grant has no end date, so it clears any paid period.
        """
        if tier not in TIERS:
            return False
        key = str(telegram_id)
        with self._lock:
            if key not in self._users:
                return False
            old_tier = self._users[key].get("tier", DEFAULT_TIER)
            self._users[key]["tier"] = tier
            self._users[key].pop("tier_until", None)
            self._save()
            audit(system_log,
                  f"User tier changed: {key} {old_tier} -> {tier}",
                  action="tier_change", result="OK")
            return True

    def get_sol_wallet(self, telegram_id: int | str) -> str | None:
        """Return the user's linked Solana wallet address, or None.

        Used by the $RCLAW token-tier gate (bot/token/tier_gate.py) to read an
        on-chain stake. Draft feature — see docs/TOKEN_ROADMAP.md.
        """
        user = self.get(telegram_id)
        if not user:
            return None
        return user.get("sol_wallet") or None

    def set_sol_wallet(
        self,
        telegram_id: int | str,
        address: str | None,
        *,
        verified: bool = False,
    ) -> bool:
        """Link (or clear, with None) a user's Solana wallet address.

        ``verified`` records that the caller checked an ed25519 signature proving
        control of ``address``. It defaults to False so that any existing call
        site links an **unproven** address, which the tier gate refuses to honour
        (bot/token/tier_gate.py). Linking a different address always clears a
        previous proof — a proof is about one specific key, not about the user.
        """
        key = str(telegram_id)
        with self._lock:
            if key not in self._users:
                return False
            if address:
                self._users[key]["sol_wallet"] = str(address)
                if verified:
                    self._users[key]["sol_wallet_verified_at"] = datetime.now(UTC).isoformat()
                else:
                    self._users[key].pop("sol_wallet_verified_at", None)
            else:
                self._users[key].pop("sol_wallet", None)
                self._users[key].pop("sol_wallet_verified_at", None)
            self._save()
            audit(system_log,
                  f"User Solana wallet {'linked' if address else 'cleared'}: {key}"
                  f"{' (verified)' if address and verified else ''}",
                  action="sol_wallet_link", result="OK")
            return True

    def is_sol_wallet_verified(self, telegram_id: int | str) -> bool:
        """Whether the linked wallet has a recorded ownership proof.

        A record written before wallet verification existed has no timestamp and
        is therefore unverified, which is the intended fail-closed answer.
        """
        user = self.get(telegram_id)
        if not user:
            return False
        return bool(user.get("sol_wallet") and user.get("sol_wallet_verified_at"))

    def tier_label(self, telegram_id: int | str) -> str:
        """Human-readable tier label with icon."""
        tier = self.get_tier(telegram_id)
        labels = {
            "basic": "\U0001f7e2 Basic",
            "pro": "\U0001f535 Pro",
            "elite": "\U0001f7e1 Elite",
            "admin": "\U0001f534 Admin",
        }
        # A stored word this bot does not know is shown as itself, muted: it
        # is not Basic, it is a tier nobody can rank.
        return labels.get(tier, f"\u26aa {tier}")

    # ── Command permission check ───────────────────────────────

    def permission_denial(self, telegram_id: int | str,
                          command: str) -> Optional[str]:
        """Why ``command`` is refused for this user, or None when it is allowed.

        ``"role"``           the caller's role does not carry this command
        ``"stale_session"``  the role DOES carry it, but F-14 expires sensitive
                             PERMISSIONS after 24h of inactivity, and which
                             ones is `is_sensitive_permission` -- never a list
                             restated here, which is what this docstring and
                             the `SESSION_MAX_AGE_SECONDS` comment both used to
                             do while the set itself was a third copy

        Split out of has_permission because every caller printed the role reason
        for both causes. A trader idle for a day was told "your role (trader)
        cannot use /trade" — which is false, the role can — and the message
        named no remedy, so /start (the one thing that fixes it) was unguessable.
        A heuristic is never a verdict; neither is one branch of an `or`.
        """
        user = self.get(telegram_id)
        if not user:
            return None if command in ROLE_PERMISSIONS.get("pending", set()) else "role"
        role = user.get("role", "pending")
        perms = ROLE_PERMISSIONS.get(role, set())
        if "*" not in perms and command not in perms:
            return "role"
        # F-14: session timeout for sensitive permissions. The reading is
        # `is_sensitive_permission`, module-level, so a guard can drive it and
        # a second reader cannot answer differently -- this was a set literal
        # scoped to this function body, which is why nothing could see that
        # three of its seven names gated no command and `stake` was absent.
        if is_sensitive_permission(command):
            last_seen = user.get("last_seen", "")
            if last_seen:
                try:
                    from datetime import datetime as _dt
                    last_dt = _dt.fromisoformat(last_seen)
                    if (datetime.now(UTC) - last_dt).total_seconds() > SESSION_MAX_AGE_SECONDS:
                        return "stale_session"  # /start refreshes it
                except (ValueError, TypeError):
                    pass
        return None

    def has_permission(self, telegram_id: int | str, command: str) -> bool:
        """Check if user has permission for a specific command.

        F-14: a sensitive PERMISSION requires the user to have been active
        within the last 24 hours; if the session is stale only reads are
        permitted. `is_sensitive_permission` decides which -- this docstring
        named "(trade, halt, reset, mode, golive)" and was the FOURTH copy of
        a list that was wrong in both directions, `golive` included.

        THE REASON IS DISCARDED HERE, deliberately: this answers a boolean and
        `permission_denial` answers which of the two causes, because printing
        the role wording for a stale session told idle traders their role was
        insufficient for a command their role holds.
        """
        return self.permission_denial(telegram_id, command) is None

    # ── Listing and counting ───────────────────────────────────

    def list_users(self) -> list[dict]:
        """List all registered users."""
        with self._lock:
            return list(self._users.values())

    def count(self) -> dict[str, int]:
        """Count users by role."""
        with self._lock:
            counts: dict[str, int] = {}
            for u in self._users.values():
                r = u.get("role", "pending")
                counts[r] = counts.get(r, 0) + 1
            return counts

    def all_tiers(self) -> dict[str, str]:
        """{telegram_id: tier} for every registered user — the payload the
        website tier sync pushes so the web 'plan' mirrors the bot's tier
        authority.

        The tier HELD (`_holding`), not the stored word: a Stars period that
        ended mirrors as Basic, and a website member's Stripe Pro as Pro."""
        now = _now_ts()
        with self._lock:
            return {k: _holding(u, now)[0] for k, u in self._users.items()}

    def count_by_tier(self) -> dict[str, int]:
        """Count users by tier."""
        with self._lock:
            counts: dict[str, int] = {}
            for u in self._users.values():
                t = u.get("tier", DEFAULT_TIER)
                counts[t] = counts.get(t, 0) + 1
            return counts

    def migrate_pending_users(self) -> int:
        """One-time migration: upgrade legacy 'pending' users to auto-approved.

        Users registered before auto-approve was added are stuck as pending.
        This promotes them to trader/basic with paper trading, matching what
        new users get automatically.

        Skips anyone an admin REVOKED (``revoked_at``). This runs on every
        startup, so without the check a revocation survived exactly until the
        next restart — and unlike the register() path, silently, with no
        message from the person involved to prompt anyone to look.

        Returns the number of users migrated.
        """
        migrated = 0
        with self._lock:
            for key, user in self._users.items():
                if user.get("role") == "pending" and not user.get("revoked_at"):
                    user["role"] = DEFAULT_AUTO_ROLE
                    user["authorized"] = True
                    user["can_trade_live"] = False
                    if "tier" not in user:
                        user["tier"] = DEFAULT_TIER
                    migrated += 1
                    audit(system_log,
                          f"Legacy user migrated: {key} ({user.get('name', '')}) "
                          f"pending -> {DEFAULT_AUTO_ROLE}/{DEFAULT_TIER}",
                          action="user_migrate", result="OK")
            if migrated:
                self._save()
        return migrated

    def seed_admin(self, admin_ids: str) -> None:
        """Seed admin users from comma-separated TELEGRAM_CHAT_ID."""
        if not admin_ids:
            return
        for cid in admin_ids.split(","):
            cid = cid.strip()
            if cid:
                key = str(cid)
                with self._lock:
                    if key not in self._users:
                        self._users[key] = {
                            "telegram_id": key,
                            "name": "Admin",
                            "role": "admin",
                            "tier": "admin",
                            "authorized": True,
                            "can_trade_live": True,
                            "created_at": datetime.now(UTC).isoformat(),
                            "last_seen": datetime.now(UTC).isoformat(),
                        }
                    else:
                        if self._users[key].get("role") != "admin":
                            self._users[key]["role"] = "admin"
                        self._users[key]["tier"] = "admin"
                        self._users[key]["authorized"] = True
                        self._users[key]["can_trade_live"] = True
                    self._save()
