"""
RUNECLAW — Web User Gateway
===========================
aiohttp sub-app (mounted at /gateway by dashboard_server.create_app) that lets
the website (app/ Express platform) talk to the LIVE bot process:

  POST /gateway/chat           — chatbot on the web (all authorized users)
  GET  /gateway/chat/history   — hydrate the web chat drawer
  GET  /gateway/portfolio      — caller's own PAPER portfolio snapshot
  POST /gateway/trade/propose  — manual trade -> pending idea (same as /trade)
  POST /gateway/trade/confirm  — engine.confirm_trade (THE single execution path)
  POST /gateway/trade/cancel   — withdraw own pending manual idea

Trust model: requests come ONLY from the Express server (app/routes/*.js),
which authenticates the browser user with JWT and injects the identity
server-side — the linked telegram_id, or "web:<user_id>" for web-only
accounts (auto-provisioned here as paper-only traders; structurally unable
to trade live). This gateway re-authenticates the service channel with
X-Gateway-Secret (WEB_GATEWAY_SECRET, >=32 chars, constant-time compare,
fail-closed 403 when unset) and re-authorizes the USER on every call against
the bot's own UserStore + allowlist + live gate — the website can never grant
live access the operator hasn't already granted.

No new execution code: trades ride the exact Telegram path
(parse_manual_trade -> build_manual_idea -> engine._pending_ideas ->
engine.confirm_trade), so every risk gate, drift check, and per-symbol lock
applies identically.
"""

from __future__ import annotations

import hmac
import html as _html
import json
import math
import os
import re
import time
from datetime import datetime, timezone
from typing import NamedTuple, Optional, cast, TYPE_CHECKING

from aiohttp import web

from bot.chartreader.gateway import handle_predict as handle_chartreader_predict
from bot.config import CONFIG
from bot.nlp.sanitize import MAX_CHAT_INPUT_LEN
if TYPE_CHECKING:  # pragma: no cover - typing only
    from bot.guardian.authority_ledger import AuthoritySpendLedger
    from bot.skills.telegram_handler import TelegramHandler

from bot.core.confirm_result import outcome_unverified, placed_nothing
from bot.core.paper_book_view import book_view
from bot.core.signal_confidence import displayed_confidence
from bot.core.trade_costs import idea_rr_fields
from bot.nlp.skill_memory import (
    not_run_memory,
    record_routed_turn,
    routed_answer_memory,
    skill_failure_memory,
    skill_result_memory,
    skill_unavailable_memory,
    web_answer_memory,
)
from bot.nlp.web_card_args import replay_stake, venue_base, wallet_chain
from bot.nlp.web_reads import WEB_READS, web_read_notice
from bot.skills.manual_trade import looks_like_manual_trade
from bot.skills.skill_permissions import (
    SKILL_PERMISSION,
    WEB_CHAT_SKILLS,
    WEB_ROUTED_PERMISSION,
)
from bot.utils.i18n import t, ui_lang
from bot.utils.logger import audit, system_log
from bot.utils.outbound import reply_safe

# Fail-closed: gateway refuses all requests unless the operator configured a
# strong shared secret on both sides (bot + Express).
_GATEWAY_SECRET: str = os.environ.get("WEB_GATEWAY_SECRET", "")
_MIN_SECRET_LEN = 32

# The same number the sanitizer cuts at (bot/nlp/sanitize.py), so a message
# this layer accepts is a message the model sees whole. Two numbers here
# were 2000 and 500, and the gap was dropped in silence.
_MAX_TEXT_LEN = MAX_CHAT_INPUT_LEN
#: The one ceiling on /chat/record's `reply`. A website card is a few
#: kilobytes at most and the memory layer keeps 1,500 characters of it with
#: the cut announced, so anything past this is a web-side fault worth a 400
#: in its log rather than a regex pass over whatever arrived.
_MAX_RECORD_REPLY_LEN = 8 * MAX_CHAT_INPUT_LEN
_MAX_PROPOSERS = 500  # bound the proposer map (pending ideas expire anyway)


# One mapping from a chat language code to the dictionary language, shared
# with the Telegram handler — a second copy is how the two surfaces came to
# disagree about the same person's language.
_ui_lang = ui_lang


def _secret() -> str:
    # Read the environment on every request (not only import time) so a vault
    # restore or an admin /setgateway repair takes effect WITHOUT a restart.
    # Falls back to the import-time value so tests can monkeypatch module state.
    return os.environ.get("WEB_GATEWAY_SECRET", "") or _GATEWAY_SECRET


@web.middleware
async def outbound_redaction_middleware(request: web.Request, handler):
    """THE outbound chokepoint for this transport. Telegram has had one since
    the F-15 audit; the web relied on every producer scrubbing itself.

    A MIDDLEWARE rather than a helper the seventeen `reply_html` returns each
    call, because a chokepoint seventeen call sites must remember is not a
    chokepoint — it is seventeen chances to forget, and a new route is the
    eighteenth. This is the `_fmt_price(None)` rule: guard at the boundary and
    new callers inherit the honest behaviour.

    JSON bodies only, and deliberately so. A `StreamResponse` has no body to
    rewrite here — its frames are scrubbed at `_sse_frame`, which is the one
    place they are built — and a `FileResponse` is not text. Anything this
    cannot read it leaves exactly as it found it: a scrub that can break a
    response is worse than the defence in depth it buys.

    `Content-Length` is reset by assigning `body`, which aiohttp recomputes.
    """
    resp = await handler(request)
    try:
        if (isinstance(resp, web.Response)
                and (resp.content_type or "").endswith("json")
                and resp.body):
            raw = resp.body.decode("utf-8")
            safe = reply_safe(raw)
            if safe != raw:
                resp.body = safe.encode("utf-8")
    except Exception:
        pass
    return resp


@web.middleware
async def secret_middleware(request: web.Request, handler):
    secret = _secret()
    if not secret or len(secret) < _MIN_SECRET_LEN:
        return web.json_response(
            {"error": "gateway_disabled",
             "detail": "WEB_GATEWAY_SECRET not configured (>=32 chars required)."},
            status=403)
    provided = request.headers.get("X-Gateway-Secret", "")
    if not provided or not hmac.compare_digest(provided, secret):
        return web.json_response({"error": "forbidden"}, status=403)
    return await handler(request)


# ── User authorization (mirrors TelegramHandler._guard, sans Update) ────────

# Web-only identities: "web:<website user id>". Provisioned automatically on
# first gateway request (paper-only trader), because the caller is already
# authenticated by the Express server's JWT layer. Real Telegram ids are
# numeric, and MultiUserPortfolio's key sanitizer strips ":" (web:5 -> web5),
# so these can never collide with a Telegram user's records.
# RC-2026-027: `\d` in a str pattern is UNICODE by default, so this gate --
# which exists to VALIDATE the identity -- accepted "web:\u0661\u0662"
# (Arabic-Indic) and "web:\uff11\uff12" (fullwidth). settings_user_id then
# mapped them onto the same row as "web:12", which holds llm_api_key.
# re.ASCII confines \d to [0-9]. `{1,19}` matches settings_user_id's own
# bound, so the two cannot disagree about what is acceptable.
_WEB_ID_RE = re.compile(r"^web:\d{1,19}$", re.ASCII)


def _is_web_id(tg_id: str) -> bool:
    return bool(_WEB_ID_RE.match(tg_id))


def _is_admin_id(tg_handler, tg_id: str) -> bool:
    """TelegramHandler._is_admin semantics keyed by raw telegram id."""
    user = tg_handler.users.get(tg_id)
    if user is not None and user.get("role") == "admin":
        return True
    raw = CONFIG.telegram.admin_ids
    if raw:
        return tg_id in {s.strip() for s in str(raw).split(",") if s.strip()}
    return False



# Skill -> the permission the equivalent Telegram command requires. Derived from
# telegram_handler's @guard decorators, not invented here: whatever /halt needs
# on Telegram is what "halt the bot" needs in web chat.
#
# WHY THIS EXISTS. The web chat path executed ANY registry skill by name with no
# per-skill authorisation: `_guard_user` is called without a `command`, so its
# role branch (`if command and not ...has_permission`) was dead code, and web ids
# deliberately skip the Telegram allowlist. A stranger who signed up on the
# website was auto-provisioned as role=trader and could POST "halt the bot" to
# /api/chat — tripping the GLOBAL circuit breaker, halting every per-user risk
# engine and clearing all pending ideas on the shared engine. The same person is
# refused /halt on Telegram, and refused even a self-scoped stop over HTTP.
#
# Unmapped skills DENY. A skill added later is unreachable from web chat until
# somebody decides what it needs, which is the safe direction — the alternative
# is exactly the defect above, arriving silently.
#
# THE TABLE MOVED (H3), and the contents did not. It now lives in
# bot/skills/skill_permissions.py, because this fix was scoped to one transport
# and the Telegram free-text path reached the same skills by the same English
# words with no gate at all — the same defect, twice, which is what a second
# copy of a table buys you. `halt`'s deliberate absence is preserved by
# construction (WEB_CHAT_SKILLS excludes it) rather than by remembering.
_WEB_SKILL_PERMISSION: dict[str, str] = {
    name: SKILL_PERMISSION[name] for name in sorted(WEB_CHAT_SKILLS)
}
# Routed intents the web answers itself still go through the SAME gate. A
# question answered above the permission check is a question with no gate.
_WEB_SKILL_PERMISSION.update(WEB_ROUTED_PERMISSION)


async def _seam_networth(tg_handler: "TelegramHandler", tg_id: str, kwargs: dict,
                         text: str = "") -> str:
    # The website chat no longer answers this itself. Both doors render the
    # net-worth card for THIS caller; surface="web" keeps the markup the
    # browser already shows. The read is that caller's exchange plus their
    # on-chain wallet, never the operator's book. Paper is labelled
    # simulated and never added in. Nothing here places, confirms, sizes,
    # or closes. Dollars stay on this private card.
    return await tg_handler.networth_card_text(tg_id, surface="web")


async def _seam_rwa(tg_handler: "TelegramHandler", tg_id: str, kwargs: dict,
                    text: str = "") -> str:
    # The website chat no longer answers this itself. Both doors render the
    # RWA radar's own card; surface="web" keeps the markup the browser
    # already shows. The radar is public venue tickers, for every caller.
    # web:<user_id> is not a second book.
    return await tg_handler.rwa_card_text(surface="web")


async def _seam_research(tg_handler: "TelegramHandler", tg_id: str, kwargs: dict,
                         text: str = "") -> str:
    # The website chat no longer answers this itself. Both doors render the
    # dossier's own card; surface="web" keeps the markup the browser already
    # shows. The symbol is the one the sentence names. Nothing here places,
    # confirms, sizes, or closes a trade. The sentence below is for a routed
    # ask that named no symbol, and it names no command.
    raw = kwargs.get("symbol")
    sym = raw.strip() if isinstance(raw, str) else ""
    if not sym:
        return "Which asset should I research? Name one ticker, e.g. research SOL."
    return await tg_handler.research_card_text(sym, surface="web")


async def _seam_nft(tg_handler: "TelegramHandler", tg_id: str, kwargs: dict,
                    text: str = "") -> str:
    # The website chat no longer answers this itself. Both doors render the
    # NFT radar's own card; surface="web" keeps the markup the browser
    # already shows. OpenSea collection stats are public, for every caller.
    # web:<user_id> is not a second book.
    return await tg_handler.nft_card_text(surface="web")


async def _seam_spot(tg_handler: "TelegramHandler", tg_id: str, kwargs: dict,
                     text: str = "") -> str:
    # The website chat no longer answers this itself. Both doors render the
    # spot market's own card; surface="web" keeps the markup the browser
    # already shows. Venue tickers are public, for every caller. Nothing
    # here places a spot order. web:<user_id> is not a second book.
    return await tg_handler.spot_card_text(surface="web")


async def _seam_airdrops(tg_handler: "TelegramHandler", tg_id: str, kwargs: dict,
                         text: str = "") -> str:
    # The website chat no longer answers this itself. Both doors render the
    # airdrop radar's own card for THIS caller; surface="web" keeps the
    # markup the browser already shows. A caller the website cannot map gets
    # the public radar, never somebody else's wallet. web:<user_id> is that
    # caller, never the operator's book.
    return await tg_handler.airdrops_card_text(tg_id, surface="web")


# The six cards below read their one argument from the WORDS
# (`bot/nlp/web_card_args.py`): the router's rules carry no kwargs for
# them. Replay, wallet and the venue router no longer have a Node
# intercept; the reader is the one copy of the capture those intercepts
# used to hold.
async def _seam_replay(tg_handler: "TelegramHandler", tg_id: str, kwargs: dict,
                       text: str = "") -> str:
    # The website chat no longer answers this itself. Both doors render the
    # what-if card; surface="web" keeps the markup the browser already shows.
    # The record is the operator agent's, for every caller; the stake is the
    # one the sentence names. web:<user_id> is not a second book.
    return await tg_handler.replay_card_text(replay_stake(text), surface="web")


async def _seam_letter(tg_handler: "TelegramHandler", tg_id: str, kwargs: dict,
                       text: str = "") -> str:
    # The website chat no longer answers this itself. Both doors render the
    # letter press's own card; surface="web" keeps the markup the browser
    # already shows. The card is the public letter, for every caller.
    return await tg_handler.letter_card_text(surface="web")


async def _seam_venue_router(tg_handler: "TelegramHandler", tg_id: str, kwargs: dict,
                             text: str = "") -> str:
    # The website chat no longer answers this itself. Both doors render the
    # funding-cost card; surface="web" keeps the markup the browser already
    # shows. The asset is the one the sentence names; an unnamed asset is
    # the top five. The table is public funding, for every caller.
    # web:<user_id> is not a second book.
    return await tg_handler.venue_router_card_text(venue_base(text), surface="web")


async def _seam_meme_radar(tg_handler: "TelegramHandler", tg_id: str, kwargs: dict,
                           text: str = "") -> str:
    # The website chat no longer answers this itself. Both doors render the
    # meme radar's own card; surface="web" keeps the markup the browser
    # already shows. The feed is public DEXScreener data, for every caller.
    # web:<user_id> is not a second book.
    return await tg_handler.meme_radar_card_text(surface="web")


async def _seam_wallet(tg_handler: "TelegramHandler", tg_id: str, kwargs: dict,
                       text: str = "") -> str:
    # The website chat no longer answers this itself. Both doors render the
    # wallet mirror's own card for THIS caller; surface="web" keeps the
    # markup the browser already shows. web:<user_id> is that caller, never
    # the operator's book.
    return await tg_handler.wallet_card_text(tg_id, wallet_chain(text), surface="web")


async def _seam_defi(tg_handler: "TelegramHandler", tg_id: str, kwargs: dict,
                     text: str = "") -> str:
    # The website chat no longer answers this itself. Both doors render the
    # DeFi card for THIS caller; surface="web" keeps the markup the browser
    # already shows. The read is that caller's linked wallet, never
    # somebody else's and never the operator's book. Nothing here repays,
    # withdraws, or manages a position.
    return await tg_handler.defi_card_text(tg_id, surface="web")


async def _seam_idleyield(tg_handler: "TelegramHandler", tg_id: str, kwargs: dict,
                          text: str = "") -> str:
    # The website chat no longer answers this itself. Both doors render the
    # idle-yield card for THIS caller; surface="web" keeps the markup the
    # browser already shows. The read is that caller's linked wallet, never
    # the operator's exchange book. Nothing here places, confirms, sizes,
    # or stakes. Dollars stay on this private card.
    return await tg_handler.idleyield_card_text(tg_id, surface="web")


async def _seam_exposure(tg_handler: "TelegramHandler", tg_id: str, kwargs: dict,
                         text: str = "") -> str:
    # The website chat no longer answers this itself. Both doors render the
    # cross-venue exposure card for THIS caller; surface="web" keeps the
    # markup the browser already shows. The read nets that caller's perps
    # against their on-chain spot, never the operator's book. Nothing here
    # resizes, hedges, or closes a position.
    return await tg_handler.exposure_card_text(tg_id, surface="web")


async def _seam_price_alert(tg_handler: "TelegramHandler", tg_id: str, kwargs: dict,
                           text: str = "") -> str:
    # The website chat no longer answers this itself. Both doors render the
    # alert engine's own card; surface="web" keeps the push sentence and the
    # markup the browser already shows.
    return await tg_handler.price_alert_card_text(tg_id, text or "my alerts", surface="web")


#: Routed intents the web answers from a SEAM on the Telegram handler — the
#: reading the slash command renders — keyed by intent. Every key is also in
#: `WEB_ROUTED_PERMISSION` (the gate the branch goes through) and in the
#: authorisation invariant's `ROUTED_INTENT_SEAM`; both equalities are pinned.
#: `status` keeps its own branch above: it predates the table and three
#: guards index that branch's literal. Airdrops, the venue router, the meme
#: radar, the NFT radar, the spot market, DeFi, cross-venue exposure, the
#: research dossier, net worth and idle yield left that table: both doors
#: render this seam rather than a door notice. The Node intercept table
#: is empty.
_WEB_SEAM = {
    "networth": _seam_networth,
    "rwa": _seam_rwa,
    "research": _seam_research,
    "nft": _seam_nft,
    "spot": _seam_spot,
    "airdrops": _seam_airdrops,
    "replay": _seam_replay,
    "letter": _seam_letter,
    "venue_router": _seam_venue_router,
    "meme_radar": _seam_meme_radar,
    "wallet": _seam_wallet,
    "price_alert": _seam_price_alert,
    "defi": _seam_defi,
    "exposure": _seam_exposure,
    "idleyield": _seam_idleyield,
}


#: The `error` codes `_web_skill_denied` answers with, as a sentence the next
#: turn can use. A refusal is not a failure and not a missing tool, and which
#: gate said no is the difference between "ask an admin" and "your session
#: timed out" — so it travels, from the verdict rather than from a guess.
_DENIAL_REASON: dict[str, str] = {
    "skill_not_web_enabled": "it is not reachable from web chat at all",
    "session_expired": "the caller's session is older than 24 hours and this "
                       "one can move money",
    "insufficient_permissions": "the caller's role does not hold the "
                                "permission it needs",
}


def _denial_reason(code: str) -> str:
    """The sentence for one `error` code, or an honest generic.

    The tier branch answers `f"tier_{reason}"` — a FAMILY of codes, not one —
    so a flat lookup would miss every paywall refusal and record the generic
    while the user was told about their plan. Prefix-matched here rather than
    by enumerating the reasons, which live in the tier gate.
    """
    if code.startswith("tier_"):
        return "the caller's plan does not include it"
    return _DENIAL_REASON.get(code, "a gate on this surface refused it")


def _web_skill_denied(tg_handler, tg_id: str, skill_name: str,
                      display: str = "") -> "web.Response | None":
    """None when this caller may run `skill_name` from the web, else a response.

    Two checks the web path was missing entirely:

      1. ROLE PERMISSION — the same one Telegram enforces for the equivalent
         command.
      2. THE $RCLAW TIER GATE — the web surface reached deepscan, patterns,
         analyze_asset, learning and optimize without it, so every paid feature
         was free through chat. The Telegram side gates all of them.
    """
    perm = _WEB_SKILL_PERMISSION.get(skill_name)
    if perm is None:
        return web.json_response(
            {"reply_html": "That is not available from the web chat.",
             "error": "skill_not_web_enabled"}, status=403)
    _denial = tg_handler.users.permission_denial(tg_id, perm)
    if _denial == "stale_session":
        return web.json_response(
            {"reply_html": ("That one can move money, so it locks after 24 hours "
                            "of inactivity. Send /start to the bot in Telegram, "
                            "then try again."),
             "error": "session_expired"}, status=403)
    if _denial:
        role = (tg_handler.users.get(tg_id) or {}).get("role", "pending")
        return web.json_response(
            {"reply_html": f"Your role ({role}) cannot use that.",
             "error": "insufficient_permissions"}, status=403)
    try:
        from bot.token import tier_gate
        # THE FEATURE, not the skill. `check_user` is keyed by FEATURE and
        # answers (True, 'ok') for any name it does not know, so passing a
        # SKILL name gated eight of the nine paid skills by coincidence — and
        # left `pro_scan` (sold as `premium_scan`) completely free. Telegram
        # passes the feature explicitly; this is the same reading, shared.
        _feature = tier_gate.feature_for(skill_name)
        allowed, reason = tier_gate.check_user(tg_handler.users, tg_id, _feature)
        if not allowed:
            # THREE NOUNS, and only two of them were ever distinguished here.
            # `_token_gate_blocks`'s own docstring: "`mode` is only ever shown
            # to the user; `feature` is what is actually checked." The web had
            # one name for both, so the sentence read "Pro_scan scan is a
            # staked-tier feature" — the internal skill name, capitalised, in
            # a refusal. `display` is the word Telegram shows for the same
            # refusal; it defaults to the skill name, which is what every
            # caller without one has always got.
            msg = tier_gate.refusal_message(reason, display or skill_name, _feature)
            return web.json_response({"reply_html": msg, "error": f"tier_{reason}"},
                                     status=402)
    except Exception as exc:  # never take the gateway down on a gate bug
        system_log.debug("web tier gate check skipped: %s", exc)
    return None


def _admit_web_caller_for_paper(tg_handler, tg_id: str, name: str) -> bool:
    """The handler's one paper door, when the handler has it. A stand-in
    handler without it admits nobody, which is the gate as it was."""
    admit = getattr(tg_handler, "_admit_for_paper", None)
    if not callable(admit):
        return False
    try:
        # `is True`, not truthiness: a stand-in whose method answers anything
        # but a real True has not admitted anybody.
        return admit(tg_id, name or "") is True
    except Exception as exc:  # an admission fault refuses, it never opens
        system_log.warning("web paper admission failed for %s: %s",
                           tg_id, type(exc).__name__)
        return False


def _guard_user(tg_handler, tg_id: str, command: str = "", name: str = ""):
    """Auth + role + rate limit for a web-originated request.

    Returns None when allowed, or a web.json_response error. Mirrors
    TelegramHandler._guard: allowlist -> registered+authorized -> role
    permission -> rate limit.

    Web-only identities ("web:<id>"): the Telegram allowlist does not apply
    (the Express JWT layer already authenticated the caller, and web ids are
    structurally locked out of live trading — see _can_trade_live guards);
    unknown web ids are auto-provisioned as paper-only traders via
    UserStore.register. Telegram-shaped ids keep the exact prior semantics.
    """
    if not tg_id:
        return web.json_response({"error": "telegram_id required"}, status=400)
    if tg_id.startswith("web:") and not _is_web_id(tg_id):
        return web.json_response({"error": "invalid_web_id"}, status=400)
    if _is_web_id(tg_id):
        # Auto-provision (or refresh last_seen for the 24h staleness check).
        # register() never overwrites role/tier on existing users.
        tg_handler.users.register(tg_id, name=name)
    else:
        # Same two doors as TelegramHandler._is_allowlisted: the env allowlist,
        # or an admin's /approve (UserStore.is_admitted). Reading env alone here
        # would mean an approved user works in Telegram and is refused on the
        # web — the same claim, answered two ways, which is the divergence this
        # repo keeps paying for.
        #
        # And the same paper door Telegram has: a Telegram-linked account that
        # reaches the bot from the website first is admitted to paper when
        # PAPER_AUTO_ACCEPT is on (`TelegramHandler._admit_for_paper`), instead
        # of being sent to Telegram to wait for an operator who is not asked.
        # The website has already authenticated the caller and proved the link.
        allow = tg_handler._allowlist_ids()
        if (allow and tg_id not in allow and not tg_handler.users.is_admitted(tg_id)
                and not _admit_web_caller_for_paper(tg_handler, tg_id, name)):
            return web.json_response(
                {"error": "not_allowlisted",
                 "detail": ("Not approved for this bot yet. Send /start to it in "
                            "Telegram — the operator gets a request and you'll "
                            "hear back there.")},
                status=403)
    user = tg_handler.users.get(tg_id)
    if not user or not user.get("authorized", False):
        return web.json_response(
            {"error": "not_authorized",
             "detail": "Not registered/approved on the bot. Use /start in Telegram."},
            status=403)
    if command:
        # "role" and "stale_session" are different problems with different
        # fixes; both used to print the role wording, so a user idle for a day
        # was told their role could not do something their role can.
        _denial = tg_handler.users.permission_denial(tg_id, command)
        if _denial == "stale_session":
            return web.json_response(
                {"error": "session_expired",
                 "detail": (f"{command} can move money, so it locks after 24h "
                            "of inactivity. Send /start in Telegram, then retry.")},
                status=403)
        if _denial:
            return web.json_response(
                {"error": "no_permission",
                 "detail": f"Your role cannot use {command}."},
                status=403)
    if not tg_handler._limiter.allow(f"web:{tg_id}"):
        return web.json_response({"error": "rate_limited"}, status=429)
    return None


async def _json_body(request: web.Request) -> dict:
    try:
        body = await request.json()
        return body if isinstance(body, dict) else {}
    except Exception:
        return {}


# ── Chat (all authorized users; LLM tier follows the caller's real role) ────

from bot.core import user_profile_store as _profile_store

# Aliases onto the store's canonical definitions. Kept as names because other
# modules and tests import them; kept as ALIASES because a second literal copy
# is how two surfaces start disagreeing about what a valid profile is.
_PROFILE_RISK_PREFS = _profile_store.RISK_PREFS
_PROFILE_WATCHLIST_MAX = _profile_store.WATCHLIST_MAX
_PROFILE_SYMBOL_RE = _profile_store.SYMBOL_RE


def build_profile_note(profile) -> str:
    """Compact, whitelisted context line from the web user's saved profile.

    The Express server already validates profile writes, but this re-filters
    (defense-in-depth) because the note lands in the LLM system prompt:
    risk_pref must be one of three known words and watchlist symbols must be
    bare uppercase tickers — nothing free-form can ride through here.

    DELEGATES rather than re-implementing. The Telegram path reads the same
    profile from `user_profile_store` and renders it for the same system
    prompt, so a second copy of the whitelist here would be two definitions of
    "valid" for one payload — and they would drift, which on a surface that
    feeds an LLM prompt is a security question, not a tidiness one. The
    constants above are kept as aliases so existing importers still resolve.
    """
    return _profile_store.render_note(profile)


def _sse_frame(event: str, payload: dict) -> bytes:
    """One frame. Every streamed frame this transport sends is built here,
    which is what makes it the right place to scrub — the streaming half of
    Telegram's own gap, where `TelegramStream` bypassed `_send`.

    The whole serialised frame goes through `reply_safe`, not just a field:
    the payload's shape varies by event (`delta`, `tool`, `final`, `error`)
    and naming the text field per event would be a list to keep in step with
    the emitters. A scrub over `key=value` shapes and the bot-token pattern
    cannot corrupt JSON — the replacement carries no quote, backslash or
    brace — and the frame is built here rather than anywhere else, so a new
    event kind inherits the scrub instead of having to remember it.
    """
    raw = (f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n")
    return reply_safe(raw).encode("utf-8")


async def _sse_turn(request: web.Request, turn) -> web.StreamResponse:
    """Run one chat turn as text/event-stream.

    `turn(request, on_event=...)` is the SAME function the JSON route runs;
    it answers with a web.Response like it always has, and every early
    return it makes (a refusal, a validation error, a local intercept) comes
    out here as the one `final` frame, status included. Between the request
    and that frame the turn's own events flow through as they happen:
    `delta` fragments, `tool` reads, `attempt` changes. So the browser reads
    one protocol whatever kind of answer this turned out to be, and nothing
    is JSON-parsed mid-stream.
    """
    resp = web.StreamResponse(status=200, headers={
        "Content-Type": "text/event-stream; charset=utf-8",
        "Cache-Control": "no-cache, no-transform",
        "X-Accel-Buffering": "no",
    })
    await resp.prepare(request)

    async def on_event(event: dict) -> None:
        try:
            await resp.write(_sse_frame(str(event.get("type") or "message"), event))
        except Exception:
            pass  # the client went away; the turn still finishes and records

    try:
        final = await turn(request, on_event=on_event)
        try:
            body = json.loads(final.text) if final.text else {}
        except (TypeError, ValueError):
            body = {"error": "unreadable reply"}
        await resp.write(_sse_frame("final", {"status": int(final.status), "body": body}))
    except Exception as exc:
        system_log.debug("streamed chat turn failed: %s", exc)
        try:
            await resp.write(_sse_frame("error", {"error": "chat failed"}))
        except Exception:
            pass
    try:
        await resp.write_eof()
    except Exception:
        pass
    return resp


async def handle_chat(request: web.Request) -> web.Response:
    return await _chat_turn(request)


async def handle_chat_stream(request: web.Request) -> web.StreamResponse:
    """POST /chat/stream — handle_chat as an event stream.

    The turn is `_chat_turn`, guard and all: `_guard_user` runs inside it
    before any model does, and a refusal comes out as the one `final` frame
    with its 4xx status. The delegation is written as a closure that RETURNS
    the turn rather than as the function passed through by value, so it is
    visible to scripts/guard_lint.py — which follows `return f(...)` edges
    and nothing else, by design: a transitive walk once called a route
    guarded whose guard had been deleted. The first draft passed
    `_chat_turn` as an argument, and the lint reported, correctly, that it
    could not see the guard being reached.
    """
    async def _turn(req: web.Request, on_event=None) -> web.Response:
        return await _chat_turn(req, on_event=on_event)
    return await _sse_turn(request, _turn)


#: How long a routed skill may spend before the web's own deadline makes the
#: answer worthless. `app/routes/chat.js` gives a non-streaming turn 45s
#: (CHAT_TIMEOUT_MS) and a streamed one 75s, and a routed skill emits no SSE
#: frames at all — so the stream is silent for its whole run and the absolute
#: deadline applies either way. nginx's `/gateway/` block caps it lower still,
#: at 60s.
#:
#: 30s leaves room for the rest of the turn inside the tightest of those. It
#: is a BUDGET and not a timeout: `deepscan` stops where it is and returns the
#: symbols it actually read, labelled as partial. Overrunning instead would
#: hand the caller "Chat isn't connected on this deployment yet" — a pairing
#: diagnosis manufactured from a slow scan, which is the exact sentence
#: `chatFailure` was rewritten to stop printing over a timeout.
_WEB_SCAN_BUDGET_SEC = 30.0


async def _chat_turn(request: web.Request, on_event=None) -> web.Response:
    engine = request.app["engine"]
    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()
    text = str(body.get("text") or "").strip()
    name = str(body.get("name") or "").strip()[:64]
    profile_note = build_profile_note(body.get("profile"))
    reply_lang = str(body.get("lang") or "").strip()[:12]

    # WEB-VISION: optional image attachments (chart / positions screenshots).
    # Admin/ULTRA-gated downstream in _llm_chat (is_admin and not public), so a
    # non-admin's images are simply ignored there — the text still answers.
    images = None
    _raw_imgs = body.get("images")
    if isinstance(_raw_imgs, list) and _raw_imgs:
        images = []
        for _it in _raw_imgs[:4]:
            if isinstance(_it, dict) and _it.get("data"):
                images.append({
                    "media_type": str(_it.get("media_type") or "image/png")[:40],
                    "data": str(_it["data"]),
                })
        images = images or None

    if not tg_id or (not text and not images):
        return web.json_response({"error": "telegram_id and text (or image) required"}, status=400)
    if len(text) > _MAX_TEXT_LEN:
        return web.json_response({"error": "message too long"}, status=400)

    err = _guard_user(tg_handler, tg_id, name=name)
    if err is not None:
        return err

    # Guardian firewall pre-scan — the web chat can ACT (propose trades,
    # dispatch skills) exactly like Telegram, so the same input-provenance gate
    # applies here. Telemetry-first + fail-open: the engine records a FIREWALL
    # verdict to the tamper-evident chain and returns it; a message is only
    # refused when the operator has opted into blocking HIGH verdicts.
    #
    # `guardian_firewall_enabled` defaults to TRUE, so this scan really runs on
    # a stock deploy; it is `guardian_firewall_block_high` that is off. This
    # comment used to say "Default OFF (no scan)", which named the wrong half
    # — and the half it named wrong is the one that makes the verdict matter,
    # because for months the ONLY reader of `fw_verdict` here was the refusal
    # branch that default keeps shut. The verdict is applied to the prompt at
    # every LLM call below now, which is what the scan was for.
    # Initialised BEFORE the try, or a scan that raises leaves the name
    # undefined at the LLM call below and the whole turn dies with an
    # UnboundLocalError. Telegram has carried `fw_verdict = None` above its
    # own try since its fix; the web did not need it while nothing after the
    # try read the name — which is the whole defect this change removes, so
    # wiring the reader without this line reintroduces the crash it prevents.
    # Found by driving a raising scan, not by reading; the first draft of this
    # very fix shipped without it.
    fw_verdict = None
    try:
        fw_verdict = engine.firewall_scan(text, source="web", user_id=tg_id)
        if fw_verdict and fw_verdict.get("risk") == "high" \
                and bool(getattr(CONFIG.risk, "guardian_firewall_block_high", False)):
            from bot.nlp.chat_turn import firewall_block_notice
            return web.json_response({
                "reply_html": firewall_block_notice(
                    fw_verdict.get("categories"), newlines=False),
                "intent": "firewall_blocked"})
    except Exception:
        pass

    # WEB-VISION: an image message goes straight to the vision-capable LLM path
    # and skips the trade / skill intercepts (which key off text commands), so a
    # pasted screenshot is always READ, never parsed as a command. Admin/ULTRA
    # only — it rides the operator's Claude key, exactly like the Telegram photo
    # handler; a non-admin gets a friendly note and no LLM spend.
    if images:
        if not _is_admin_id(tg_handler, tg_id):
            return web.json_response({
                "reply_html": "📷 Image analysis is available to the operator only.",
                "intent": "vision_denied"})
        # Same seam as the free-text path. The caption is user text on a turn
        # that also carries an image, so it is exactly as steerable; and when
        # the caption is empty `_q` is OUR OWN default, which the scan clears
        # and the seam returns byte-identical.
        from bot.guardian.firewall import hardened_prompt as _harden_v
        _q = text or (
            "Read this trading screenshot. If it's a chart, describe the "
            "structure, trend, key levels and any setup or risk you see. If "
            "it's a positions / PnL screen, summarise the positions, exposure "
            "and risks. Be concise and specific; note anything that looks off.")
        tg_handler.conversations.append(
            tg_id, "user", text or "[image]",
            metadata={"intent": "vision", "surface": "web"})
        answer, meta = await tg_handler._llm_chat(
            _harden_v(_q, fw_verdict), user_id=tg_id, user_name=name,
            is_admin=True, profile_note=profile_note, reply_lang=reply_lang,
            return_meta=True, images=images)
        tg_handler.conversations.append(
            tg_id, "assistant", answer,
            metadata={"surface": "web", **({"provider": meta["provider"],
                                            "model": meta["model"]} if meta
                                           else {"answered_by": "none"})})
        return web.json_response({"reply_html": answer, "intent": "vision",
                                  "model": (meta or {}).get("model", ""),
                                  "provider": (meta or {}).get("provider", "")})

    # Manual trade via natural language — the same reading as
    # `_handle_message`: `manual_trade.looks_like_manual_trade`, which answers
    # the BODY or None. "buy SOL 71 sl 70 tp 76" proposes a pending trade
    # (never executes).
    grammar = looks_like_manual_trade(text)
    if grammar is not None:
        return await _propose_from_text(request.app, tg_handler, engine, tg_id,
                                        grammar, name=name)
    # THE BARE-DIRECTIONAL BRANCH IS THE ROUTER'S NOW. It was a private
    # regex here — `^(?:paper\s+)?(?:long|short|buy|sell)\s+([a-z0-9]{2,12})$`
    # — so "long eth", "buy eth" and "short btc" got the agent's setup on the
    # web and a tool-less chat model on Telegram, and every other phrasing of
    # the same request ("go long eth", "market buy eth", "open a long on eth")
    # got the model on both. It also answered with the card and NO SENTENCE:
    # a caller who typed "buy eth" was shown a chart and never told nothing
    # had been bought, which is the silence the routed act intents exist to
    # end. `place_order` is that rule, `place_target` is the one reading of
    # which asset was named, and the branch below answers both surfaces.
    # Intent routing — same threshold as Telegram (confidence >= 0.8).
    intent = tg_handler.intent_router.classify_rules(text)
    # Stance intents are Telegram-flow only (a confirm-button proposal for
    # the OPERATOR's global mode). On the web, answer honestly instead of
    # silently falling through to generic LLM chat.
    if intent.matched and intent.confidence >= 0.8 \
            and intent.skill.startswith("stance_"):
        _want = intent.skill.removeprefix("stance_")
        _stance_reply = (
            f"Your <b>personal risk preference</b> lives on the Home view "
            f"(the 🛡/⚖️/🔥 chips under <i>Your agent</i>) — set it to "
            f"<b>{_html.escape(_want)}</b> there and I'll tailor how I talk "
            f"to you. The engine's <b>global</b> stance is an operator "
            f"control (admins: the stance buttons on Home, or /agent in "
            f"Telegram).")
        record_routed_turn(tg_handler.conversations, tg_id, text, intent.skill,
                           routed_answer_memory(intent.skill, _stance_reply),
                           surface="web")
        return web.json_response({"reply_html": _stance_reply,
                                  "intent": intent.skill})
    # A close request has no web door and must never reach the model, which
    # holds no tool that acts and would otherwise narrate one. The notice is
    # the runtime leaf's, so this reply and the Telegram card cannot drift.
    from bot.skills.chat_runtime import (
        ACT_INTENTS,
        ACT_KIND,
        HALT_INTENTS,
        act_intent_notice,
        halt_intent_notice,
        stake_verb,
    )
    if intent.matched and intent.confidence >= 0.8 and intent.skill in ACT_INTENTS:
        from bot.nlp.intent_router import place_target, symbol_mentioned
        _kind = ACT_KIND[intent.skill]
        if _kind == "place":
            # The door needs a key — the grammar it names demands an entry, a
            # stop and a target — so the asset's own read rides with it, the
            # way it did under the private regex this replaces, and the
            # "Trade this" button on that setup places nothing until tapped.
            # The read is attempted BEFORE the notice is built, so the
            # sentence about the card is written only when the card came.
            # FOUR states: `read`, `denied`, `failed` and `absent`. Only a
            # read may put the card sentence on the door; only a FAILED read
            # is a tool failure in the model's record (a build with no
            # analyzer registered attempted nothing); and `denied` IS THE
            # GATE EVERY OTHER WEB ROUTE TO THIS SKILL GOES THROUGH, asked
            # here because this branch calls the skill directly and would
            # otherwise hand a viewer a read their role forbids. The DOOR is
            # ungated on purpose — telling somebody how to open a trade is
            # not the gated read — so only the card is withheld, and the
            # refusal is `not_run_memory`: a gate saying no, which is neither
            # a failure inviting a retry nor an absent tool.
            _sym = place_target(intent.raw_text)
            _setup_txt, _setup, _state = None, None, "absent"
            _skill = tg_handler.registry.get("analyze_asset") if _sym else None
            if _skill is not None and _web_skill_denied(
                    tg_handler, tg_id, "analyze_asset") is not None:
                _skill, _state = None, "denied"
            if _skill is not None:
                _ideas_before = set(getattr(engine, "_pending_ideas", {}) or {})
                try:
                    _setup_txt = await _skill.execute(engine, user_id=tg_id, symbol=_sym)
                except Exception:
                    _setup_txt = None
                if _setup_txt:
                    _state = "read"
                    _setup = _setup_from_new_idea(engine, _ideas_before)
                else:
                    _setup_txt, _state = None, "failed"
            _act = act_intent_notice(
                "place", _sym, surface="web",
                also_asked=bool(intent.kwargs.get("also_asked")),
                setup_follows=_state == "read")
            _mem = routed_answer_memory(intent.skill, _act)
            if _setup_txt is not None:
                _mem += "\n" + skill_result_memory("analyze_asset", _setup_txt)
            elif _state == "failed":
                _mem += "\n" + skill_failure_memory("analyze_asset")
            elif _state == "denied":
                _mem += "\n" + not_run_memory(
                    "analyze_asset",
                    "the caller's role does not hold the permission it needs")
            record_routed_turn(tg_handler.conversations, tg_id, text, intent.skill,
                               _mem, surface="web")
            _resp = {"reply_html": _act, "intent": intent.skill}
            if _setup_txt is not None:
                _resp["analysis_html"] = _setup_txt
            if _setup is not None:
                _resp["setup"] = _setup
            return web.json_response(_resp)
        _act = act_intent_notice(_kind,
                                 symbol_mentioned(intent.raw_text), surface="web",
                                 also_asked=bool(intent.kwargs.get("also_asked")),
                                 verb=stake_verb(intent.raw_text) if _kind == "stake" else None)
        record_routed_turn(tg_handler.conversations, tg_id, text, intent.skill,
                           routed_answer_memory(intent.skill, _act), surface="web")
        return web.json_response({"reply_html": _act, "intent": intent.skill})
    # A halt has NO web CHAT door — `halt` is deliberately absent from
    # WEB_CHAT_SKILLS — and the 403 that used to answer it carried a
    # reply_html the client never renders (chat.js shows "Error:
    # skill_not_web_enabled" on any non-2xx). Name the doors instead, before
    # any alias or registry lookup: the dashboard's own Emergency stop and
    # Pause controls act on the caller's agent, and the operator's Telegram
    # /halt on every account. The first draft said "nothing here can" on a
    # page with an Emergency-stop button.
    if intent.matched and intent.confidence >= 0.8 and intent.skill in HALT_INTENTS:
        from bot.nlp.intent_router import casual_halt, halt_verb
        try:
            _live: "bool | None" = bool(CONFIG.is_live())
        except Exception:
            _live = None
        _door = halt_intent_notice(intent.skill, surface="web",
                                   verb=halt_verb(intent.raw_text), live=_live,
                                   casual=casual_halt(intent.raw_text))
        record_routed_turn(tg_handler.conversations, tg_id, text, intent.skill,
                           routed_answer_memory(intent.skill, _door), surface="web")
        return web.json_response({"reply_html": _door, "intent": intent.skill})
    # A read only the website answers, whose Node intercept missed this
    # phrasing — the Python path sees such an ask only then. The notice names
    # the words the intercept takes, so the caller is not handed to a model
    # that holds no such tool (`bot/nlp/web_reads.py`).
    if intent.matched and intent.confidence >= 0.8 and intent.skill in WEB_READS:
        _door = web_read_notice(intent.skill, surface="web")
        record_routed_turn(tg_handler.conversations, tg_id, text, intent.skill,
                           routed_answer_memory(intent.skill, _door), surface="web")
        return web.json_response({"reply_html": _door, "intent": intent.skill})
    if intent.matched and intent.confidence >= 0.8:
        # Router intents whose skills exist only as Telegram command handlers:
        # map them to the closest registered skill so a web ask ACTS instead
        # of degrading to generic chat. `get_orders` LEFT this map: it aliased
        # a question about ORDERS to the POSITIONS card, so "show my open
        # orders" answered "no positions" over resting limits. It is a
        # registered skill now and routes to itself.
        # DERIVED, not written out. This map, `telegram_handler`'s `scan_modes`
        # and a test each held a copy and they answered DIFFERENTLY — and the
        # capability card's reachability is computed from one of them, so a row
        # could be printed as reachable on the strength of a mapping no
        # dispatcher used. One table, in `skill_doors`, read by every reader.
        from bot.nlp.skill_doors import web_scan_aliases
        _INTENT_ALIASES = web_scan_aliases()
        # `help` is answered HERE and not from `_cmd_help`. Driven, the great
        # majority of the commands that card names for a non-admin reach the
        # tool-less chat model on the web, and the few that reach a skill do
        # it by incidental word matching (`/scan` lands on `analyze_asset`, a
        # read of ONE asset) — so reusing it would replace a false refusal
        # ("that tool is not available on this bot right now") with a
        # mostly-false answer. What this caller can ASK FOR is the honest
        # version, and it is derived from the same table that decides
        # reachability rather than written out.
        #
        # The exact counts used to be written here and went stale; they live
        # once, in `CLAUDE.md`, where a test reads them back out of the prose
        # and compares them to the walk in
        # `tests/test_the_bot_can_say_what_it_does.catalogue_on_the_web`.
        #
        # NOT gated, deliberately, and not in `WEB_ROUTED_PERMISSION`: every
        # role including `pending` holds `help`, and `_cmd_help` carries no
        # `@guard` for the same reason — somebody who cannot be told what the
        # product does cannot ask for access to it.
        if intent.skill == "onboarding":
            # The checklist, not the catalogue, and not a staged ticket.
            # Same reason as help: not gated, not in WEB_ROUTED_PERMISSION.
            # A person who cannot be told the first four steps cannot take
            # them. The card names Confirm and does not tap it.
            from bot.formatters.onboarding_checklist import onboarding_checklist
            _card = onboarding_checklist("web", tg_handler.users, tg_id)
            record_routed_turn(
                tg_handler.conversations, tg_id, text, "onboarding",
                routed_answer_memory("onboarding", _card), surface="web")
            return web.json_response(
                {"reply_html": _card, "intent": "onboarding"})
        if intent.skill == "help":
            from bot.formatters.capabilities import capability_answer
            from bot.nlp.chat_tools import skill_reach
            _role = str((tg_handler.users.get(tg_id) or {}).get("role", "")
                        if hasattr(tg_handler.users, "get") else "")
            # The TABLE's own order, not alphabetical: it is authored in
            # groups, and sorting scatters the account rows through the macro
            # ones for no gain.
            _can, _withheld = skill_reach(tg_handler.users, tg_id, "web",
                                          list(SKILL_PERMISSION))
            # THE MODEL'S REAL CATALOGUE, not the static tuple. Four of the
            # card's rows have no router rule at all, so a chat tool is their
            # only door — and `_chat_tools_for` is the only thing `_llm_chat`
            # reads, applying two filters the tuple knows nothing about.
            from bot.skills.telegram_handler import _chat_tools_for
            _tools = {t.name for t in
                      _chat_tools_for(tg_handler, tg_id, "web", False)}
            from bot.nlp.chat_turn import shared_door_sentences
            _card = capability_answer(_can, surface="web", role=_role,
                                      withheld=_withheld, tools=_tools,
                                      extras=[*_client_capabilities(body),
                                              *shared_door_sentences(
                                                  tg_handler.users, tg_id)])
            # The MARKER, not the card: every line of it is derived from the
            # model's own tool catalogue, which it already holds in full.
            # Telegram records the same thing for the same reason.
            from bot.nlp.skill_memory import card_shown_memory
            record_routed_turn(tg_handler.conversations, tg_id, text, "help",
                               card_shown_memory("help"), surface="web")
            return web.json_response({"reply_html": _card, "intent": "help"})

        # `status` LEFT this map. It aliased a question about the ENGINE —
        # is it running, is the breaker tripped, is the loop alive — to the
        # account card, which carries no halt, breaker, tick or drawdown
        # claim of any kind, and gated it under `portfolio` rather than its
        # own permission. Aliasing a question to the nearest answer is a
        # confident wrong answer; `get_orders` is the same lesson one intent
        # over. It reads `status_card_text` now, the seam /status renders.
        if intent.skill == "status":
            denied = _web_skill_denied(tg_handler, tg_id, "status")
            if denied is not None:
                _why = _denial_reason(
                    str(json.loads(denied.text or "{}").get("error", "")))
                record_routed_turn(tg_handler.conversations, tg_id, text,
                                   "status", not_run_memory("status", _why),
                                   surface="web")
                return denied
            try:
                _card = await tg_handler.status_card_text(
                    tg_id, _ui_lang(reply_lang), surface="web")
            except Exception:
                tg_handler.conversations.append(
                    tg_id, "assistant", skill_failure_memory("status"),
                    metadata={"skill": "status", "surface": "web",
                              "failed": True})
                from bot.skills.chat_runtime import skill_failure_notice
                return web.json_response(
                    {"reply_html": skill_failure_notice("status"),
                     "intent": "status"}, status=200)
            record_routed_turn(tg_handler.conversations, tg_id, text, "status",
                               skill_result_memory("status", _card),
                               surface="web", skill="status")
            return web.json_response({"reply_html": _card, "intent": "status"})

        # ── net worth / RWA / research → the seams the commands render ──
        # Net worth left the website's Node intercept, with research, RWA,
        # the airdrop radar, the venue router, the meme radar, the NFT
        # radar, the spot market, DeFi, cross-venue exposure and idle
        # yield: both doors render this seam. "what's my drawdown" stays
        # the risk engine. Nothing here places, confirms, sizes, or closes.
        # The branch answers every `_WEB_SEAM` intent with the same card
        # Telegram's routed branch renders, under the same gate, recorded
        # the same way — never by a model with no such tool. `_WEB_SEAM`
        # is the table the reachability ratchet asks, so a fourth entry is
        # a branch without anybody writing one.
        if intent.skill in _WEB_SEAM:
            denied = _web_skill_denied(tg_handler, tg_id, intent.skill)
            if denied is not None:
                _why = _denial_reason(
                    str(json.loads(denied.text or "{}").get("error", "")))
                record_routed_turn(tg_handler.conversations, tg_id, text,
                                   intent.skill, not_run_memory(intent.skill, _why),
                                   surface="web")
                return denied
            try:
                _card = await _WEB_SEAM[intent.skill](tg_handler, tg_id,
                                                      dict(intent.kwargs or {}),
                                                      intent.raw_text)
            except Exception:
                tg_handler.conversations.append(
                    tg_id, "assistant", skill_failure_memory(intent.skill),
                    metadata={"skill": intent.skill, "surface": "web",
                              "failed": True})
                from bot.skills.chat_runtime import skill_failure_notice
                return web.json_response(
                    {"reply_html": skill_failure_notice(intent.skill),
                     "intent": intent.skill}, status=200)
            record_routed_turn(tg_handler.conversations, tg_id, text, intent.skill,
                               skill_result_memory(intent.skill, _card),
                               surface="web", skill=intent.skill)
            return web.json_response({"reply_html": _card, "intent": intent.skill})
        skill_name = _INTENT_ALIASES.get(intent.skill, intent.skill)
        # THE ARGUMENTS, from the same table as the skill. The web dispatched
        # `**intent.kwargs`, and driven, `intent.kwargs` is `{}` for all five
        # scan intents — so pointing the web at `pro_scan` without this would
        # have run every scalp and swing request in its DEFAULT intraday mode
        # and rendered "RUNECLAW INTRADAY SCAN / Timeframe: 15M" over a scalp
        # ask, silently: the skills are `execute(self, engine, **kwargs)`, so
        # a missing `mode` raises nothing at all.
        from bot.nlp.skill_doors import dispatch_kwargs as _dispatch_kwargs
        _routed_kwargs = {**intent.kwargs, **_dispatch_kwargs(intent.skill)}
        # ...and a budget the TRANSPORT sets, not the table: the same intent
        # on Telegram may take as long as `/deepscan` allows it. A skill that
        # does not read `budget_sec` ignores it, which is why it is passed
        # only to the one that does rather than to every routed skill.
        if skill_name == "deepscan":
            _routed_kwargs.setdefault("budget_sec", _WEB_SCAN_BUDGET_SEC)
        # The word the REFUSAL shows, which is not the skill's name: Telegram
        # says "Scalp scan is a staked-tier feature", off the same `mode` this
        # dispatch carries. Empty for everything else, and the skill name is
        # then what it has always shown.
        _gate_word = str(_routed_kwargs.get("mode") or
                         ("deep" if skill_name == "deepscan" else ""))
        skill = tg_handler.registry.get(skill_name)
        if skill:
            denied = _web_skill_denied(tg_handler, tg_id, skill_name, _gate_word)
            if denied is not None:
                # The Telegram role refusal records `not_run_memory`; this one
                # answered with a 403 and wrote nothing, so "why did you
                # ignore me?" reached the model with neither the ask nor the
                # refusal. The REASON is read off the verdict the gate
                # actually returned rather than guessed — `error` comes from a
                # fixed vocabulary this function owns.
                _why = _denial_reason(
                    str(json.loads(denied.text or "{}").get("error", "")))
                record_routed_turn(tg_handler.conversations, tg_id, text,
                                   intent.skill,
                                   not_run_memory(intent.skill, _why),
                                   surface="web")
                return denied
            audit(system_log, f"Web NL intent routed: '{text[:50]}' -> {intent.skill}",
                  action="web_intent_dispatch", result=intent.skill,
                  data={"confidence": intent.confidence, "source": intent.source})
            # Per-user recall (bot/core/user_memory_store): remember the ASSET the
            # router resolved, not the sentence the user typed. Recorded here rather
            # than at the chat entry point because this is where the bot itself
            # decided what the message was about — a symbol scraped from prose would
            # be a guess written into a store that feeds a system prompt.
            #
            # The Telegram half is in telegram_handler.py; both call this,
            # so the same person is remembered whichever door they came
            # through. That was the whole point of user_profile_store one
            # layer down, and it is just as easy to half-wire.
            try:
                from bot.core import user_memory_store as _user_memory
                _user_memory.observe(tg_id, intent.skill, intent.kwargs)
            except Exception:
                # Recall is context, never a dependency. Instrumentation on
                # the dispatch path must not be the reason a dispatch fails.
                pass
            tg_handler.conversations.append(tg_id, "user", text,
                                            metadata={"intent": intent.skill,
                                                      "surface": "web"})
            # Snapshot queued ideas so an analysis that produces a concrete
            # setup (analyze_asset registers one in engine._pending_ideas) can
            # be offered to the web as a one-tap "Trade this".
            ideas_before = set(getattr(engine, "_pending_ideas", {}) or {})
            # A scan card while a batch is running. Do not take the scan
            # lock and do not call the exchange: both wait out the batch,
            # and the website cancels the request. The cache, or an honest
            # "not ready". An idle lane falls through and scans.
            #
            # Not the deep scan. The cache is the autonomous scan's selected
            # pairs, which is not a pattern read: "deepscan" answered with it
            # printed that pair list as a deep-scan result, and the deep scan
            # never ran (2026-10-18). The deep scan takes no scan lock; it
            # runs under its own web budget and one shared flight per
            # timeframe, so a batch is not in its way.
            if skill_name in ("scan_market", "pro_scan"):
                from bot.core.scan_lane import gateway_scan_read
                held = gateway_scan_read(engine)
                if held is not None:
                    _held_html = held.get("reply_html") if isinstance(held, dict) else ""
                    if not isinstance(_held_html, str):
                        _held_html = ""
                    record_routed_turn(
                        tg_handler.conversations, tg_id, text, intent.skill,
                        skill_result_memory(skill_name, _held_html),
                        surface="web", skill=skill_name)
                    _held_reason = held.get("reason") if isinstance(held, dict) else None
                    return web.json_response({
                        "reply_html": _held_html,
                        "intent": intent.skill,
                        "scan_read": _held_reason if isinstance(_held_reason, str) else "not_ready",
                    })
            try:
                result = await skill.execute(engine, user_id=tg_id,
                                             **_routed_kwargs)
            except Exception:
                # Same record as Telegram makes: a tool that raised is a fact,
                # and an unrecorded failure is a hole the next turn fills in.
                # `skill_name`, not `intent.skill`: the aliases above send
                # `status` to `get_portfolio` and every `scan_*` to
                # `scan_market`, so recording the router's name attributes the
                # outcome to a tool that was never called — the same
                # misattribution the Telegram scan branch carried one
                # transport over.
                tg_handler.conversations.append(
                    tg_id, "assistant", skill_failure_memory(skill_name),
                    metadata={"skill": skill_name, "surface": "web",
                              "failed": True})
                from bot.skills.chat_runtime import skill_failure_notice
                return web.json_response(
                    {"reply_html": skill_failure_notice(intent.skill),
                     "intent": intent.skill}, status=200)
            tg_handler.conversations.append(
                tg_id, "assistant",
                skill_result_memory(skill_name, result),
                metadata={"skill": skill_name, "surface": "web"})
            resp = {"reply_html": result, "intent": intent.skill}
            setup = _setup_from_new_idea(engine, ideas_before)
            if setup is not None:
                resp["setup"] = setup
            return web.json_response(resp)

        # ── The skill the router named cannot be run ──────────────────
        # `if skill:` had no else here either — the same hole the Telegram
        # surface had, and the corollary that says to check the other surface
        # before calling a fix done. A confident intent whose skill is neither
        # registered nor aliased above fell past this into the LLM chat
        # fallback, which has no tools and answers regardless.
        #
        # Narrower than Telegram's was, because _INTENT_ALIASES already maps
        # status and the scan modes: `help` is the one that still escaped.
        # Someone asking a trading platform what it can do got a language
        # model's guess at its own command list.
        from bot.formatters.onboarding import skill_unavailable_notice
        # The QUESTION was never recorded on this branch — only the answer.
        # A history holding "there is no such tool" with nothing asking for it
        # is the mirror of the hole above, and reads to the next turn as the
        # assistant volunteering a refusal.
        record_routed_turn(tg_handler.conversations, tg_id, text, intent.skill,
                           skill_unavailable_memory(intent.skill), surface="web",
                           skill=intent.skill)
        audit(system_log,
              f"Web NL intent matched an unavailable skill: {intent.skill}",
              action="web_intent_unavailable", result="UNAVAILABLE",
              data={"skill": intent.skill, "confidence": intent.confidence})
        return web.json_response(
            {"reply_html": skill_unavailable_notice(intent.skill),
             "intent": intent.skill, "unavailable": True}, status=200)

    # News radar intercept — "news"/"headlines" as free text must hit the real
    # RSS radar, not the tool-less chat LLM (which denies having a feed). Same
    # shared detector + digest helper the Telegram surface uses, so both behave
    # identically.
    from bot.core.news import looks_like_news_request
    if looks_like_news_request(text):
        # `"[news] radar digest"` was `"executed successfully"` in new clothes:
        # it told the model a digest happened and not one headline from it,
        # which is the shape skill_memory.py exists to have deleted. The digest
        # itself is what the user read, so it is what the history holds —
        # truncated with the marker if it is long, never silently.
        _news = await tg_handler._news_digest_text()
        record_routed_turn(tg_handler.conversations, tg_id, text, "news",
                           skill_result_memory("news", _news), surface="web",
                           skill="news")
        return web.json_response({"reply_html": _news, "intent": "news"})

    # Fallback: LLM chat — same append-around-call pattern as _handle_message.
    # Free-tier chat quota: bound the operator-funded chat budget (Claude Haiku
    # 5.5 on the operator's credit; Grok as its fallback). Only the
    # LLM fallback (this path) consumes a "question" — skill/news/trade intents
    # above are free. Admin + paid tiers (pro/elite) are exempt; a free user gets
    # N questions/day (default 5) then an upgrade prompt instead of an LLM call.
    _is_admin = _is_admin_id(tg_handler, tg_id)
    try:
        from bot.token.tier_gate import effective_tier
        # The tier the ladder reads (the grant, or a stake above it); None
        # when the grant could not be read, which the guard below leaves
        # unmetered.
        _tier = "admin" if _is_admin else effective_tier(tg_handler.users, tg_id)
    except Exception:
        # NOT "basic". `basic` is not quota-exempt, so a store read that threw
        # billed a pro or elite subscriber against the 5/day FREE cap and then
        # sold them an upgrade they had already bought — unreadable resolved
        # to the cheapest tier, on the one field that decides whether someone
        # has paid. None means "could not classify this caller", and an
        # unclassified caller is not metered: failing open for the length of a
        # store outage risks some free usage, while failing closed tells a
        # paying customer they are out of questions.
        _tier = "admin" if _is_admin else None
    from bot.web import chat_quota
    # `is_quota_exempt(None)` is False, so handing None to consume() would
    # still meter the caller — the guard has to be here, not in the predicate,
    # because making an ABSENT tier exempt would silently unmeter every caller
    # that omits the argument.
    _quota = (chat_quota.consume(tg_id, _tier) if _tier is not None
          else chat_quota.unmetered())
    if not _quota.get("allowed"):
        # Tell the capped user WHEN their free questions return, so the wall
        # reads as a wait, not a dead end — in their language. The card was
        # an English literal while the model replied in thirty-four languages.
        return web.json_response({
            "reply_html": chat_quota.exhausted_notice(
                _quota, lang=_ui_lang(reply_lang), surface="web"),
            "intent": "quota_exceeded", "quota": _quota}, status=200)

    # The scan's finding, then the denylist — the same seam Telegram reads.
    # The RAW text is what goes to memory and to the router, exactly as on
    # Telegram: hardening that rewrote the stored turn would change what a
    # later turn thinks the user asked for.
    from bot.guardian.firewall import hardened_prompt
    tg_handler.conversations.append(tg_id, "user", text,
                                    metadata={"intent": intent.skill or "chat",
                                              "surface": "web"})
    # is_admin MUST reflect the caller's real role: resolve_tier_config's
    # non-admin guard (operator Anthropic key stays admin-only) and the
    # fallback-chain gate in _llm_chat both key off this flag.
    answer, meta = await tg_handler._llm_chat(
        hardened_prompt(text, fw_verdict), user_id=tg_id, user_name=name,
        is_admin=_is_admin,
        profile_note=profile_note, reply_lang=reply_lang, return_meta=True,
        surface="web",
        # `intent` was classified above and carried the turn's shape; the
        # prompt that names its vocabulary reads it now.
        reply_mode=getattr(intent, "reply_mode", ""),
        ask_text=text,
        **({"on_event": on_event} if on_event is not None else {}))
    # `meta` is empty exactly when NO MODEL ANSWERED — `_chat_ret` builds it
    # from `cfg`, which is None on the FAQ short-circuit and on every failure
    # return (budget exhausted, deadline, all providers failed). Two things
    # follow, and both were missed:
    #
    # 1. The quota was already spent. `consume()` increments and persists
    #    BEFORE the call, so a free user asking "what is RUNECLAW" lost one of
    #    five daily questions to a canned paragraph that cost no tokens, and a
    #    user told "the AI is unavailable" was charged for the apology and
    #    then shown "Upgrade to keep chatting".
    # 2. Nothing recorded which model answered. The provider and model are
    #    RIGHT HERE and were shipped to the browser and dropped on the floor,
    #    so the durable record of a turn could not say what produced it.
    if not meta:
        chat_quota.refund(tg_id, _tier)
    # The tools that ran on the way to this answer ride the same record and
    # the same response: a reader of the store can tell an answer that read
    # the portfolio from one that recalled it, and the browser can say so.
    _tools_used = [t.get("name", "") for t in (meta or {}).get("tools", [])]
    tg_handler.conversations.append(
        tg_id, "assistant", answer,
        metadata={"surface": "web", **({"provider": meta["provider"],
                                        "model": meta["model"]} if meta else
                                       {"answered_by": "none"}),
                  **({"tools": _tools_used} if _tools_used else {})})
    # Model transparency: the web renders a small caption showing WHICH
    # model answered — the visible face of tier routing (and of a runeclaw
    # promotion via /settier). `quota` lets the UI show "N left today".
    # Fold whatever the cap just pruned into the rolling note, off the reply
    # path — the same call the Telegram surface makes after its reply.
    try:
        import asyncio as _asyncio
        _fold = getattr(tg_handler, "_summarize_if_due", None)
        if _fold is not None:
            _asyncio.create_task(_fold(tg_id, _is_admin))
    except Exception:
        pass
    from bot.nlp.chat_draft import offer as _offer_draft
    _draft = _offer_draft(tg_id)
    _body = {"reply_html": answer, "intent": "chat",
             "model": (meta or {}).get("model", ""),
             "provider": (meta or {}).get("provider", ""),
             "tools": (meta or {}).get("tools", []),
             "read_from": (meta or {}).get("read_from", ""),
             "quota": _quota}
    if _draft:
        _body["chat_draft"] = _draft
    return web.json_response(_body)


async def handle_chat_record(request: web.Request) -> web.Response:
    """POST /chat/record — the web answered a question ITSELF; the shared
    memory hears about it.

    app/routes/chat.js answers a dozen shapes of question without a bot
    round-trip — alerts, replay, the weekly letter, wallet and DeFi reads, net
    worth, research — and each of them returned to the browser and vanished.
    The conversation store, which both surfaces read history from, never saw
    the question or the answer. So "what's my net worth?" was answered by the
    web, and "and how does that compare to last week?" reached a model that
    had never seen the first question and answered as if it had.

    The reply is recorded as `web_answer_memory` — "[intent] shown by the
    website (its own reading; no bot tool ran)" — and NOT in the
    `[intent] result:` shape tool output takes. The first version took that
    shape on the argument that the website had measured something, which is
    true; what it did not weigh is that the shape is a claim the tool rules
    spell out for the model — "written by the runtime after a tool really
    ran" — and `[networth] result:` names a tool no surface holds, so on
    Telegram the model was told to call it again for a fresh figure. Two
    rows, user then assistant, same as a regex-dispatched skill.

    `reply` is bounded like `text`. It is the trusted Express side's own
    card, but it was the one field on this route with no ceiling at all,
    ahead of a regex pass and the store.

    Guarded like /chat/history: the caller is the trusted Express side, but
    the identity still has to be one this store may hold a conversation for.
    """
    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()
    text = str(body.get("text") or "").strip()
    reply = str(body.get("reply") or "").strip()
    intent = re.sub(r"[^a-z0-9_]", "",
                    str(body.get("intent") or "web_intercept").lower())[:40]
    if not tg_id or not text or not reply:
        return web.json_response(
            {"error": "telegram_id, text and reply required"}, status=400)
    if len(text) > _MAX_TEXT_LEN:
        return web.json_response({"error": "message too long"}, status=400)
    if len(reply) > _MAX_RECORD_REPLY_LEN:
        return web.json_response({"error": "reply too long"}, status=400)
    err = _guard_user(tg_handler, tg_id)
    if err is not None:
        return cast(web.Response, err)
    intent = intent or "web_intercept"
    tg_handler.conversations.append(
        tg_id, "user", text, metadata={"intent": intent, "surface": "web"})
    tg_handler.conversations.append(
        tg_id, "assistant", web_answer_memory(intent, reply),
        metadata={"skill": intent, "surface": "web", "via": "web_intercept"})
    return web.json_response({"ok": True, "recorded": 2})


# ── Public chat (anonymous website visitors; market Q&A only) ───────────────
#
# SAFETY BOUNDARY. This path is intentionally account-free and is the ONLY
# gateway endpoint reachable without a resolved user identity. It:
#   * NEVER calls _guard_user / users.register  → no user is provisioned;
#   * NEVER runs the manual-trade intercept       → no pending trade is created;
#   * NEVER dispatches an intent/skill            → no account/portfolio/order
#                                                    data and no engine action;
#   * only asks the LLM via _llm_chat(public=True), which uses a STATIC
#     market-only system prompt with no portfolio context, no conversation
#     history, and no admin-only provider.
# So no account data or trade action is reachable from this endpoint regardless
# of what the anonymous client sends. Skills/quick-actions for signed-in users
# stay on handle_chat. The Express side (routes/public_chat.js) rate-limits per
# IP per minute and sends an opaque visitor key; `public_chat_quota` counts
# each visitor's model-answered questions per UTC day, in this process's
# memory; and `_llm_chat(public=True)` stops at the public preview's own
# slice of chat's budget, so anonymous turns cannot spend signed-in chat's.

async def handle_public_chat(request: web.Request) -> web.Response:
    return await _public_chat_turn(request)


async def handle_public_chat_stream(request: web.Request) -> web.StreamResponse:
    """POST /chat/public/stream — handle_public_chat as an event stream. The
    same account-free boundary: the turn is the public turn, only the wire
    shape differs."""
    return await _sse_turn(request, _public_chat_turn)


async def handle_pi_coach(request: web.Request) -> web.Response:
    """POST /chat/pi-coach: Ask the Claw, the coach in the Pi Browser app.

    Called by the website only (behind `secret_middleware`, like every route
    here), for a signed-in Pi user whose daily allowance the website counts
    and refunds. The turn is the public one: account-free and tool-free
    (`_llm_chat(public=True)`), with the coach's prompt and the facts the
    website read for the person (bot/web/pi_coach.py). Two fixed answers come
    before any model (a token or sale question; a question that needs a live
    price the website could not read), and the model's reply passes the coach's output check or is
    withheld. `answered` says whether a model answered, which is what the
    website counts: a fixed sentence or an outage spends nothing.
    """
    from bot.nlp.intent_router import detect_reply_mode, needs_live_market_data
    from bot.web import pi_coach
    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    text = str(body.get("text") or "").strip()
    if not text:
        return web.json_response({"error": "text required"}, status=400)
    if len(text) > pi_coach.MAX_TEXT:
        return web.json_response({"error": "message too long"}, status=400)
    reply_lang = str(body.get("lang") or "").strip()[:12]

    def _reply(payload: dict) -> web.Response:
        # The website sends session_first only when the disclosure is on for
        # this caller. The bot applies the prefix only when its own reader is
        # on too, so a flag that is off leaves the reply unchanged.
        if body.get("session_first") is True and pi_coach.disclosure_on():
            payload = dict(payload)
            html = payload.get("reply_html")
            if isinstance(html, str):
                payload["reply_html"] = pi_coach.prefix_first_reply(html, True)
        return web.json_response(payload)

    if pi_coach.token_ask(text):
        return _reply({"reply_html": pi_coach.TOKEN_ANSWER,
                       "intent": "pi_coach_token", "answered": False})
    # A price question goes to the model only when the website could read
    # live prices for it; otherwise the coach says it could not.
    if needs_live_market_data(text) and not pi_coach.has_live_prices(body.get("context")):
        return _reply({"reply_html": pi_coach.NO_FEED_ANSWER,
                       "intent": "pi_coach_no_feed", "answered": False})

    # The same provenance scan the public turn runs, fail-open to the
    # denylist exactly as there.
    _engine = request.app.get("engine")
    _verdict = None
    try:
        if _engine is not None:
            _verdict = _engine.firewall_scan(text, source="pi_coach", user_id="")
    except Exception:
        _verdict = None
    from bot.guardian.firewall import hardened_prompt as _harden
    _res = await tg_handler._llm_chat(
        _harden(text, _verdict), user_id="", user_name="", is_admin=False,
        public=True, surface="pi_coach",
        coach_context=pi_coach.clean_context(body.get("context")),
        reply_lang=reply_lang, return_meta=True,
        reply_mode=detect_reply_mode(text))
    answer, meta = _res if isinstance(_res, tuple) else (_res, None)
    if not meta:
        # No model answered: a budget refusal or an outage. Its own wording
        # names the website's doors, so the coach says its own sentence.
        return _reply({"reply_html": pi_coach.UNAVAILABLE_ANSWER,
                       "intent": "pi_coach_unavailable", "answered": False})
    why = pi_coach.withheld_reason(answer)
    if why is not None:
        system_log.warning("Pi coach reply withheld (%s)", why)
        return _reply({"reply_html": pi_coach.WITHHELD_ANSWER,
                       "intent": "pi_coach_withheld", "answered": True,
                       "withheld": why})
    return _reply({"reply_html": answer, "intent": "pi_coach", "answered": True})


#: The most `client_capabilities` rows the card will print, and the longest
#: any one of them may be. The web route sends its own intercept table's
#: sentences (fifteen today, all short); these bounds exist because the field
#: arrives in a request BODY, so it is caller-controlled text however trusted
#: the caller. `capability_answer` escapes what it prints; this decides how
#: much of it there can be.
_MAX_CLIENT_CAPS = 40
_MAX_CLIENT_CAP_LEN = 160


def _client_capabilities(body) -> list[str]:
    """What the CLIENT answers for itself, from `client_capabilities`.

    `capability_answer(extras=...)` was built for exactly this — "capabilities
    a surface knows about and this module cannot see", in its own docstring —
    and for the life of the parameter nothing filled it: the intercept table
    is in `app/routes/chat.js`, the card is Python, and the payload carried
    telegram_id/name/text/profile/lang and nothing else. A socket with no
    cable, so the card built to stop the bot overstating what it can do was
    understating it by fifteen capabilities, on the one surface those
    capabilities exist for.

    Absent is ABSENT, never an assertion: a client that sends no field, or a
    field of the wrong shape, contributes no rows, and the card says what it
    always said. It is not an error, because Telegram is also a caller here
    and has no intercepts at all.
    """
    raw = (body or {}).get("client_capabilities")
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw[:_MAX_CLIENT_CAPS]:
        if not isinstance(item, str):
            continue
        line = " ".join(item.split())[:_MAX_CLIENT_CAP_LEN].strip()
        if line and line not in out:
            out.append(line)
    return out


async def _public_chat_turn(request: web.Request, on_event=None) -> web.Response:
    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    text = str(body.get("text") or "").strip()

    if not text:
        return web.json_response({"error": "text required"}, status=400)
    if len(text) > _MAX_TEXT_LEN:
        return web.json_response({"error": "message too long"}, status=400)

    reply_lang = str(body.get("lang") or "").strip()[:12]

    # Scan-shaped asks get an honest gate, not an LLM improvisation. The
    # public prompt already ORDERS the model never to state a live price —
    # and it was watched ignoring that order, publishing a full "BTC/USDT
    # Scan — Full Analysis" around an invented $93.06. An instruction is
    # advisory; this branch is structural: no live feed on this path means no
    # scan, said plainly, before any model runs.
    #
    # The predicate is the ROUTER's, not a second pattern kept here. A regex
    # in this file would be a copy of routing knowledge that has to be
    # updated twice — and symbol-first phrasing ("BTC scan") was added to the
    # router the same day this gate was, which is precisely the update a copy
    # would have missed while continuing to report itself as closed.
    from bot.nlp.intent_router import needs_live_market_data
    if needs_live_market_data(text):
        # In the visitor's language: the site sends its UI locale, and a
        # refusal in English wrapped around a Spanish drawer reads as a glitch.
        return web.json_response({
            "reply_html": t("chat_public_scan_gate", ui_lang(reply_lang)),
            "intent": "public_scan_gate"})

    # THE CAPABILITY ASK IS ANSWERED HERE, not by a model with no catalogue.
    #
    # `_chat_tools_for` returns `[]` for `public or not user_id`, so every
    # phrasing of "what can you do" on this surface reached `_llm_chat` with
    # no tools and no list, and the answer was a feature list improvised from
    # the static public prompt. That is exactly the failure the signed-in card
    # was built to remove, one door over — and the router had already worked
    # out the answer: `needs_live_market_data` above builds a full
    # `IntentResult` internally and keeps only its boolean.
    #
    # Asked HERE rather than reusing that discarded result, because the
    # discard is inside the predicate and reaching into it would make this
    # branch depend on that function's internals. One classify, read for what
    # it says.
    from bot.nlp.intent_router import IntentRouter, detect_reply_mode
    _pub_intent = IntentRouter().classify_rules(text)
    if _pub_intent.skill == "onboarding" and _pub_intent.confidence >= 0.8:
        # No account on this door, so the practice step says so. The card
        # names Confirm and does not tap it, and there is no executor here.
        from bot.formatters.onboarding_checklist import onboarding_checklist
        return web.json_response({
            "reply_html": onboarding_checklist("public"),
            "intent": "onboarding"})
    if _pub_intent.skill == "help" and _pub_intent.confidence >= 0.8:
        from bot.formatters.capabilities import toolless_capability_answer
        return web.json_response({
            "reply_html": toolless_capability_answer("public"),
            "intent": "help"})

    # This surface had NO input-provenance gate at all — the weaker version of
    # the defect one route up, where a verdict was computed and applied to
    # nothing. It cannot act (no tools, no account, no dispatch), which is why
    # it never got one; but it answers an anonymous visitor in the product's
    # voice, and a smuggled role turn steers THAT just as well. The scan is
    # pure regex and stdlib, so it costs a public request nothing measurable.
    #
    # Fail-open in the only direction that is safe: no engine on the app, or a
    # scan that raises, leaves the verdict None — and `hardened_prompt` with a
    # None verdict still runs the denylist, which is exactly what this path
    # had before. It cannot come out worse than it went in.
    _pub_engine = request.app.get("engine")
    _pub_verdict = None
    try:
        if _pub_engine is not None:
            _pub_verdict = _pub_engine.firewall_scan(
                text, source="web_public", user_id="")
    except Exception:
        _pub_verdict = None

    # THE PUBLIC PREVIEW'S DAILY LIMIT, per visitor. Counted here, after the
    # gate and the two cards (which run no model), and given back below when
    # no model answered — the signed-in quota's rule (`chat_quota.refund`).
    # The refusal names the preview's own limit: the bot's budget is not what
    # this visitor ran out of.
    from bot.web import public_chat_quota as preview_quota
    _visitor = preview_quota.visitor_key(body.get("visitor"))
    _pq = preview_quota.consume(_visitor)
    if not _pq.get("allowed"):
        return web.json_response({
            "reply_html": preview_quota.limit_notice(_pq, ui_lang(reply_lang)),
            "intent": "public_daily_limit"})

    from bot.guardian.firewall import hardened_prompt as _harden_pub
    _res = await tg_handler._llm_chat(
        _harden_pub(text, _pub_verdict), user_id="", user_name="",
        is_admin=False, public=True, reply_lang=reply_lang, return_meta=True,
        # Detected rather than read off `_pub_intent`, and the comment that
        # used to sit here was FALSE: it said "`_public_chat_turn` never
        # builds an `IntentResult`", three lines under a call that does. It
        # built one inside `needs_live_market_data` and threw the skill away,
        # which is how the capability ask went unanswered on this surface for
        # as long as it did. What is true is that an anonymous visitor has no
        # account to dispatch a skill AGAINST, so the classification is read
        # for the two things it can honestly decide here (the scan gate and
        # the capability card) and for nothing else. `_llm_chat` resolves the
        # reply mode against `public=True`, which is what keeps a scan-shaped
        # ask off a surface with no feed -- the gate above refuses the
        # phrasings its router predicate catches, and the contract answers the
        # ones it does not ("full analysis of ETH" is False there).
        reply_mode=detect_reply_mode(text),
        **({"on_event": on_event} if on_event is not None else {}))
    # `meta` is empty exactly when no model answered (`_chat_ret` builds it
    # from the candidate that did): a built-in answer, a budget refusal, a
    # failure. None of those spent the visitor's question.
    answer, meta = _res if isinstance(_res, tuple) else (_res, None)
    if not meta:
        preview_quota.refund(_visitor)
    return web.json_response({"reply_html": answer, "intent": "chat"})


async def handle_contract_studio(request: web.Request) -> web.Response:
    """AI smart-contract drafting: an NL spec → a Solidity DRAFT + heuristic
    security flags. Tier-routed LLM (admins/paid get the priority model); free
    users spend from the same daily quota as chat. The output is a DRAFT with
    FLAGS, NEVER an audit or a safety verdict — the disclaimer travels with every
    response (§4). No money-path: this generates + reviews text only."""
    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()
    spec = str(body.get("spec") or body.get("text") or "").strip()
    name = str(body.get("name") or "").strip()[:64]
    lic = (str(body.get("license") or "MIT").strip()[:40] or "MIT")
    pragma = (str(body.get("pragma") or "0.8.24").strip()[:16] or "0.8.24")

    if not tg_id or not spec:
        return web.json_response({"error": "telegram_id and spec required"}, status=400)
    if len(spec) > _MAX_TEXT_LEN:
        return web.json_response({"error": "spec too long"}, status=400)

    err = _guard_user(tg_handler, tg_id, name=name)
    if err is not None:
        return err

    _is_admin = _is_admin_id(tg_handler, tg_id)
    try:
        from bot.token.tier_gate import effective_tier
        # The tier the ladder reads (the grant, or a stake above it); None
        # when the grant could not be read, which the guard below leaves
        # unmetered.
        _tier = "admin" if _is_admin else effective_tier(tg_handler.users, tg_id)
    except Exception:
        # NOT "basic". `basic` is not quota-exempt, so a store read that threw
        # billed a pro or elite subscriber against the 5/day FREE cap and then
        # sold them an upgrade they had already bought — unreadable resolved
        # to the cheapest tier, on the one field that decides whether someone
        # has paid. None means "could not classify this caller", and an
        # unclassified caller is not metered: failing open for the length of a
        # store outage risks some free usage, while failing closed tells a
        # paying customer they are out of questions.
        _tier = "admin" if _is_admin else None
    from bot.web import chat_quota
    # `is_quota_exempt(None)` is False, so handing None to consume() would
    # still meter the caller — the guard has to be here, not in the predicate,
    # because making an ABSENT tier exempt would silently unmeter every caller
    # that omits the argument.
    _q = (chat_quota.consume(tg_id, _tier) if _tier is not None
          else chat_quota.unmetered())
    if not _q.get("allowed"):
        _lim = _q.get("limit") or chat_quota.free_daily_limit()
        return web.json_response({
            "reply_html": (
                f"🚀 <b>You've used your {_lim} free contract drafts for today.</b>"
                # The drafts share the chat cap, so the offer is the chat
                # cap's own reading of which plans it exempts, nothing more.
                f"<br><br>{chat_quota.reset_phrase(_q.get('reset_in_seconds'), 'en')}."
                f"{chat_quota.uncapped_offer('en')}"
                "<br><br><a href=\"/dashboard#account/aplan\">See plans →</a>"),
            "intent": "quota_exceeded", "quota": _q}, status=200)

    from bot.core.contract_studio import (
        build_generation_prompt, scan_security_flags, flags_summary,
        AUDIT_DISCLAIMER)
    # The denylist alone, DELIBERATELY — this is the one text-to-model path in
    # this file that does not go through `hardened_prompt`, and the reason is
    # what the text IS. A contract spec is a description of code: "system:"
    # names a Solidity role, `\u200b` does not occur in one, and `defang`
    # rewrites what it flags, so hardening here would edit the specification
    # the user is paying to have generated. The three chat paths above harden
    # because their text is a message; this one stays a document.
    from bot.nlp.sanitize import sanitize_chat_input
    prompt = build_generation_prompt(sanitize_chat_input(spec), license=lic,
                                     pragma=pragma)

    # Two-box split: when a dedicated smart-contract model is configured
    # (RUNECLAW_SC_BASE_URL + RUNECLAW_SC_MODEL), drafting routes there — a
    # code-base fine-tune drafts better Solidity than the trading model ever
    # will. Unset = inert: the chat tier serves exactly as before. On SC
    # failure the fallback to the chat tier is HONEST, not silent — the
    # response's provider field names whoever actually answered.
    answer = None
    meta: dict = {}
    from bot.llm.provider import sc_config
    _sc = sc_config()
    if _sc is not None:
        try:
            from bot.llm.provider import create_llm_client, llm_complete
            _sc_client = create_llm_client(_sc)
            answer = await llm_complete(
                _sc_client, _sc,
                "You are the Solidity engineer behind RUNECLAW Contract Studio.",
                prompt)
            meta = {"provider": "runeclaw-sc", "model": _sc.model}
        except Exception as exc:
            system_log.warning(
                "Contract Studio SC model failed (%s); falling back to chat tier", exc)
            answer = None
    if answer is None:
        answer, meta = await tg_handler._llm_chat(
            prompt, user_id=tg_id, user_name=name, is_admin=_is_admin,
            profile_note="", reply_lang="", return_meta=True)

    # Same rule as the chat path: `meta` is empty only when neither the SC
    # model nor the chat-tier fallback produced anything, and a question that
    # bought no completion must not be charged.
    if not meta:
        chat_quota.refund(tg_id, _tier)

    # Heuristic security pass over the model's own output — flags to review,
    # never a verdict. Serialised for the client.
    import dataclasses
    flags = scan_security_flags(answer or "")
    return web.json_response({
        "solidity": answer,
        "flags": [dataclasses.asdict(f) for f in flags],
        "summary": flags_summary(flags),
        "disclaimer": AUDIT_DISCLAIMER,
        "model": (meta or {}).get("model", ""),
        "provider": (meta or {}).get("provider", ""),
        "intent": "contract_studio",
        "quota": _q,
    })


async def handle_contract_compile(request: web.Request) -> web.Response:
    """Compile a Solidity draft and report whether it BUILDS, with its bytecode +
    ABI and any solc diagnostics. The prerequisite for the (separate, gated)
    testnet-deploy slice — you cannot deploy a draft that will not compile.

    Compilation is PURE computation — it signs nothing and moves no value — but
    solc is blocking + CPU-heavy, so it runs off the event loop. Fail-soft: if
    the operator hasn't installed the optional compiler, this returns a clear
    'compiler not available' rather than an error. Compiling ≠ safe: the audit
    disclaimer still travels with the result (§4)."""
    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()
    name = str(body.get("name") or "").strip()[:64]
    source = str(body.get("solidity") or body.get("source") or "").strip()
    optimize = bool(body.get("optimize", True))

    if not tg_id or not source:
        return web.json_response({"error": "telegram_id and solidity required"}, status=400)
    if len(source) > _MAX_TEXT_LEN:
        return web.json_response({"error": "source too long"}, status=400)

    err = _guard_user(tg_handler, tg_id, name=name)
    if err is not None:
        return err

    import asyncio as _asyncio
    from bot.core.contract_studio import (
        compile_source, summarize_compile, AUDIT_DISCLAIMER)
    result = await _asyncio.to_thread(compile_source, source, optimize=optimize)
    return web.json_response({
        "ok": bool(result.get("ok")),
        "available": bool(result.get("available")),
        "compile_error": result.get("error"),
        "diagnostics": result.get("diagnostics") or [],
        "contracts": result.get("contracts") or [],
        "summary": summarize_compile(result),
        "disclaimer": AUDIT_DISCLAIMER,
        "intent": "contract_compile",
    })


async def handle_contract_deploy(request: web.Request) -> web.Response:
    """Contract Studio slice 5 — admin-only, TESTNET-ONLY one-click deploy of a
    compiled contract's init bytecode. This is a contract-CREATION sign+broadcast
    (``to`` omitted, ``data`` = bytecode), run through the SAME fail-closed spine
    as the value-transfer signer: the feature switch (default ON) and the
    signing switch (default OFF) — setting the feature off, or leaving signing
    off, hard-disables — plus the operator's key + the eth-account
    library + an enforcing envelope, authorized through the Authority Envelope
    as a ``deploy``, mainnet refused regardless of any flag.
    NEVER returns or logs the signing key (F-15 on every error path)."""
    import time as _time
    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()
    if not tg_id:
        return web.json_response({"error": "telegram_id required"}, status=400)
    if not _is_admin_id(tg_handler, tg_id):
        return web.json_response({"error": "contract deploy is admin-only"}, status=403)

    from bot.web import web3_signer as _signer
    from bot.web import web3_exec_gate as _gate
    network = str(body.get("network") or "sepolia")
    bytecode = str(body.get("bytecode") or "").strip()
    cname = str(body.get("contract_name") or "").strip()[:64]
    # Init bytecode is a 0x hex blob — validate shape before touching the signer.
    _bc = bytecode[2:] if bytecode.startswith("0x") else bytecode
    if not _bc or len(_bc) % 2 != 0 or any(c not in "0123456789abcdefABCDEF" for c in _bc):
        return web.json_response({"error": "valid 0x contract bytecode required"}, status=400)
    if len(_bc) > 96000:                          # ~48KB — well past the 24KB EIP-170 limit
        return web.json_response({"error": "bytecode too large"}, status=400)
    bytecode = "0x" + _bc

    try:
        from bot.guardian.user_authority_store import get_user_authority_store
        _store = get_user_authority_store()
        enforcing = bool(_store.is_enforcing(tg_id))
    except Exception:
        _store, enforcing = None, False

    # 1) Signing preconditions — testnet-only, own flag, key + library present.
    decision = _signer.evaluate_sign(is_admin=True, network=network,
                                     envelope_enforcing=enforcing)
    if not decision.allowed:
        return web.json_response({"error": "web3_sign_denied", "reason": decision.reason,
                                  "checklist": decision.checklist}, status=403)

    # 2) The Authority Envelope authorizes THIS deploy (a distinct 'deploy' kind).
    try:
        from bot.guardian.authority import authorize
        env = _store.get(tg_id) if _store else None
        result = authorize(env, {"kind": "deploy", "asset": "ETH", "notional_usd": None,
                                 "dest": None, "network": network},
                           now_ts=_time.time(), spent_today_usd=0.0)
        if result.get("decision") != "allow":
            return web.json_response({"error": "authority_denied",
                                      "reasons": list(result.get("reasons") or ["not authorized"])},
                                     status=403)
        env_id = result.get("envelope_id")
    except Exception:
        return web.json_response({"error": "authority_check_failed"}, status=403)

    # 3) Prepare (nonce + estimated deploy gas + fees), sign the CREATE tx, broadcast.
    signer_addr = _signer.signer_address() or ""
    prep = await _signer.prepare_deploy(network=network, address=signer_addr, bytecode=bytecode)
    if not prep.get("ok"):
        return web.json_response({"error": "prepare_failed", "reason": prep.get("error")},
                                 status=400)
    nonce = int(prep["nonce"])
    signed = _signer.build_and_sign(
        network=network, to=None, value_wei=0, nonce=nonce, data=bytecode,
        # prepare_deploy guarantees a measured gas when ok is true, and returns
        # ok:False otherwise (checked above) — so there is nothing to fall back to.
        gas=int(prep["gas"]),
        max_fee_wei=int(prep.get("max_fee_wei") or 2_000_000_000),
        max_priority_wei=int(prep.get("max_priority_wei") or 1_000_000_000))
    if not signed.get("ok"):
        return web.json_response({"error": "sign_failed", "reason": signed.get("error")},
                                 status=400)
    net = decision.network or {}
    bcast = await _signer.broadcast(signed["raw"], _signer.rpc_url_for(network),
                                    net.get("chain_id"))
    # The CREATE address is deterministic in (deployer, nonce) — show it now.
    contract_addr = _signer.create_contract_address(signed.get("from") or signer_addr, nonce)
    tx_hash = bcast.get("tx_hash") or signed.get("tx_hash")

    # 4) Record to the Guardian review queue (fail-safe — never blocks the deploy).
    try:
        from bot.guardian.review_queue import get_review_queue
        get_review_queue().record({"user_id": tg_id, "kind": "contract_deploy", "network": network,
                                   "action": {"side": "deploy", "contract": cname or None,
                                              "address": contract_addr or None, "tx_hash": tx_hash,
                                              "broadcast": bool(bcast.get("ok"))},
                                   "envelope_id": env_id, "ts": _time.time()})
    except Exception:
        pass

    audit(system_log, f"Contract DEPLOY (admin) testnet {network}",
          action="contract_deploy", result="OK" if bcast.get("ok") else "SIGNED",
          data={"network": network, "broadcast": bool(bcast.get("ok"))})
    return web.json_response({
        "deployed": bool(bcast.get("ok")),
        "signed": True,
        "network": network,
        "chain_id": net.get("chain_id"),
        "testnet": True,
        "from": signed.get("from"),
        "contract_name": cname,
        "contract_address": contract_addr,
        "tx_hash": tx_hash,
        "explorer_tx_url": _gate.explorer_tx_url(network, tx_hash or ""),
        "explorer_address_url": _gate.explorer_address_url(network, contract_addr or ""),
        "envelope": {"id": env_id},
        "error": None if bcast.get("ok") else bcast.get("error"),
        "intent": "contract_deploy",
    })


async def handle_cross_plan(request: web.Request) -> web.Response:
    """CROSS-2 — guided cross-chain yield execution PREVIEW (admin-only, read-only).

    Compiles a single scanned move into an execution plan and runs the triple-
    gate (scanner-worth + yield-policy + Authority-Envelope) plus the locked
    hard-gates (stables-only, non-custodial, recallable). This ONLY decides and
    previews — it never signs or broadcasts. When it returns verdict=execute, the
    operator signs the first-leg transfer through the existing gated testnet
    signer (POST /web3/sign). Fail-closed; the signing key is never touched."""
    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()
    if not tg_id:
        return web.json_response({"error": "telegram_id required"}, status=400)
    if not _is_admin_id(tg_handler, tg_id):
        return web.json_response({"error": "yield execution is admin-only"}, status=403)

    move = body.get("move") if isinstance(body.get("move"), dict) else None
    to_chain = str(body.get("to_chain") or "").strip()
    dest = str(body.get("dest") or "").strip()
    if not move:
        return web.json_response({"error": "move object required"}, status=400)

    import time as _time
    from bot.guardian.yield_plan import evaluate_yield_move, DEFAULT_YIELD_POLICY
    try:
        from bot.guardian.user_authority_store import get_user_authority_store
        _store = get_user_authority_store()
        envelope = _store.get(tg_id) if _store else None
    except Exception:
        envelope = None

    # The day's spend under this authority, from the ONE ledger every envelope
    # reader shares (the web-live gate records into it, the risk sentry reads
    # it, the testnet signer records into it). It used to be the literal 0.0,
    # so both the envelope's daily cap and the policy's were measured against a
    # day with nothing spent. None on a failed read: both refuse it by name.
    _now = _time.time()
    try:
        spent: Optional[float] = _web_live_ledger().spent(tg_id, _now)
    except Exception:
        spent = None
    decision = evaluate_yield_move(
        move=move, to_chain=to_chain, dest=dest, envelope=envelope,
        now_ts=_now, spent_today_usd=spent)
    return web.json_response({
        "verdict": decision["verdict"],
        "gates": decision["gates"],
        "reasons": decision["reasons"],
        "first_leg": decision["first_leg"],
        "stables_only_ok": decision["stables_only_ok"],
        "horizon_days": decision["horizon_days"],
        "policy": [dict(r) for r in DEFAULT_YIELD_POLICY],
        "supplied_by_caller": decision["supplied_by_caller"],
        "read_only": True,
        "note": ("Preview only — nothing is signed here. When the verdict is "
                 "'execute', sign the first-leg transfer through the admin "
                 "testnet signer; bridge + deposit legs are a later slice. "
                 + decision["provenance"]),
        "intent": "cross_yield_plan",
    })


_SOL_MINT_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")


async def handle_meme_swap_build(request: web.Request) -> web.Response:
    """Preflight a meme buy and return an UNSIGNED transaction for review.

    NOTHING HERE SIGNS AND NOTHING HERE HOLDS A KEY. The transaction comes back
    as opaque base64 for the user's own wallet to approve; this process has no
    Solana signing library and `build_swap` takes no private key parameter.

    It is also not permission to trade. The response carries `signable`, which
    is False unless the operator has explicitly named mainnet — because Jupiter
    v6 quotes mainnet only, so the bytes are a mainnet transaction whatever the
    configured mode is called, and `simulate` therefore has to mean "review it,
    do not sign it" rather than "this one is harmless".

    Rides `/memeplan`'s preflight rather than a second copy of it: two
    fail-closed gates is one that stops being fail-closed where nobody looks.
    """
    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()
    denied = _guard_user(tg_handler, tg_id, command="memeplan",
                         name=str(body.get("name") or ""))
    if denied is not None:
        return denied

    mint = str(body.get("mint") or "").strip()
    if not _SOL_MINT_RE.match(mint):
        return web.json_response(
            {"error": "bad_mint",
             "detail": "Not a Solana mint (base58, 32-44 chars). Nothing was checked."},
            status=400)
    user_public_key = str(body.get("user_public_key") or "").strip()
    if not _SOL_MINT_RE.match(user_public_key):
        # Same alphabet and length as a mint — a Solana address is a Solana
        # address. Refusing early keeps a typo from reaching Jupiter and
        # returning a transaction bound to an account nobody controls.
        return web.json_response(
            {"error": "bad_wallet",
             "detail": "Connect a Solana wallet first — RUNECLAW signs nothing "
                       "and needs the wallet that will."},
            status=400)
    # `body.get("size_usd") or 25.0` was the first draft, and it turned a
    # request for $0 into a $25 trade — 0 is falsy and 0 is a real number the
    # user typed. Absent means "use the default"; present-but-unusable is a
    # refusal, never a silent substitution.
    raw_size = body.get("size_usd")
    if raw_size is None:
        size_usd = 25.0
    else:
        try:
            size_usd = float(raw_size)
        except (TypeError, ValueError):
            return web.json_response(
                {"error": "bad_size", "detail": "Size must be a number, in USD."},
                status=400)
        if not (size_usd > 0):
            return web.json_response(
                {"error": "bad_size", "detail": "Size must be greater than zero."},
                status=400)

    from bot.core import meme_executor, meme_swap
    from bot.core.meme_preflight import preflight

    try:
        plan = await preflight(mint, size_usd, tg_id=tg_id)
    except Exception as exc:                                      # noqa: BLE001
        # An unreadable market is not a safe market. This is a 503 rather than
        # an empty plan for the reason the whole repo keeps relearning: a
        # failed read rendered as a result is the defect, and a caller shown
        # "no preconditions failed" would read it as "everything passed".
        system_log.warning("meme swap preflight failed: %s", exc)
        return web.json_response(
            {"error": "preflight_unavailable",
             "detail": "Could not read this market — nothing was planned."},
            status=503)

    payload = {
        "plan": {
            "allowed": plan.get("allowed"),
            "would_execute": plan.get("would_execute"),
            "reason": plan.get("reason"),
            "preconditions": plan.get("preconditions"),
            "gate": plan.get("gate"),
            "market": plan.get("market"),
        },
        "human": meme_executor.human_readable(plan),
    }
    if plan.get("allowed") is not True:
        # No build at all. Saying so explicitly beats returning a build object
        # full of nulls that a page could render as a reviewable swap.
        payload["build"] = None
        payload["reason"] = "plan not allowed — nothing was built"
        return web.json_response(payload)

    try:
        build = await meme_swap.build_swap(
            plan, user_public_key=user_public_key,
            plan_created_at=plan.get("created_at"))
    except Exception as exc:                                      # noqa: BLE001
        system_log.warning("meme swap build failed: %s", exc)
        return web.json_response(
            {"error": "build_unavailable",
             "detail": "Could not build the transaction — nothing was signed."},
            status=503)

    payload["build"] = build
    payload["human"] = meme_swap.human_readable(build)
    return web.json_response(payload)


def _setup_from_new_idea(engine, ideas_before: set) -> dict | None:
    """A READ-ONLY setup hint for the web chat's one-tap "Trade this".

    If a skill (e.g. analyze_asset) just registered a fresh tradeable idea in
    engine._pending_ideas, return {symbol, direction, entry, sl, tp, rr,
    confidence} so the client can offer a "Trade this" button. That button
    re-proposes through the SAME manual /trade/propose -> confirm rails (which
    register the proposer and re-run every gate) — this hint never registers a
    proposer, mutates the money path, or makes any trade confirmable on its own.
    Returns None when no new idea with valid levels appeared.
    """
    pending = getattr(engine, "_pending_ideas", {}) or {}
    new_ids = [k for k in pending if k not in ideas_before]
    if not new_ids:
        return None
    idea = pending.get(new_ids[-1])
    try:
        entry = float(idea.entry_price)
        sl = float(idea.stop_loss)
        tp = float(idea.take_profit)
    except (TypeError, ValueError, AttributeError):
        return None
    if not (entry > 0 and sl > 0 and tp > 0):
        return None
    direction = (idea.direction.value if hasattr(idea.direction, "value")
                 else str(idea.direction)).upper()
    if direction not in ("LONG", "SHORT"):
        return None
    rr = getattr(idea, "risk_reward_ratio", None)
    # The one reading the analysis card above this hint shows: the two used to
    # print different figures for one idea, one under the other.
    conf = displayed_confidence(idea).value
    return {
        "symbol": str(getattr(idea, "asset", "")).split("/")[0],
        "direction": direction,
        "entry": entry,
        "sl": sl,
        "tp": tp,
        "rr": round(float(rr), 2) if isinstance(rr, (int, float)) else None,
        **idea_rr_fields(idea),
        # "Trade this" re-proposes with it: the order type decides the fees
        # the review nets out, and an omitted one is proposed as a limit.
        "order_type": getattr(idea, "order_type", None) or "limit",
        "confidence": round(float(conf), 2) if isinstance(conf, (int, float)) else None,
    }


async def handle_chat_history(request: web.Request) -> web.Response:
    engine = request.app["engine"]
    tg_handler = request.app["tg_handler"]
    tg_id = str(request.query.get("telegram_id") or "").strip()
    try:
        limit = min(int(request.query.get("limit", 30)), 100)
    except ValueError:
        limit = 30

    err = _guard_user(tg_handler, tg_id)
    if err is not None:
        return err

    msgs = tg_handler.conversations.get_recent(tg_id, limit=limit)
    return web.json_response({"messages": [
        {"role": m.role, "content": m.content, "timestamp": m.timestamp}
        for m in msgs
    ]})


async def handle_profile_sync(request: web.Request) -> web.Response:
    """POST /profile — the web pushes a user's saved agent profile down.

    The web `user_profiles` table stays the SOURCE OF TRUTH; this keeps a
    bot-side copy so the Telegram path can read it. Without it the profile
    only ever existed inside a web chat request body, and the same person got
    a personalised agent in the browser and an anonymous one in Telegram.

    Goes through `_guard_user` like every other route on this surface, and
    `set_profile` re-validates through the same `normalize()` the chat path
    uses — the caller is trusted (shared secret) but the CONTENT reaches an
    LLM system prompt, and that is validated on its own merits regardless of
    who sent it.

    An empty/invalid profile is a DELETE, which is what makes "the user
    cleared their watchlist" reach the bot rather than leaving a stale copy
    that outlives the preference it describes.
    """
    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()

    err = _guard_user(tg_handler, tg_id)
    if err is not None:
        return err

    stored = _profile_store.set_profile(tg_id, body.get("profile"))
    # `stored is None` covers "nothing valid was sent" AND "the write failed",
    # and the caller cannot act differently on those, so it is reported as
    # what it is: nothing is stored for this user now.
    return web.json_response({"stored": stored is not None, "profile": stored})


async def handle_research_web(request: web.Request) -> web.Response:
    """POST /research/web — AI-4: live, CITED web research for a coin, as an
    opt-in enrichment on the (otherwise local-sources-only) research dossier.

    ADMIN-ONLY: real-time web_search bills the operator's Anthropic key, so —
    exactly like the chat web_search path — only the operator can reach it; a
    non-admin gets a friendly note and zero spend. §4: this rides Anthropic's
    sanctioned server-side web_search tool (NOT scraping); the model returns
    cited public sources and is instructed never to reproduce paywalled or
    credential-gated content. Advisory context, never a verdict. Fail-soft."""
    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()
    base = re.sub(r"[^A-Za-z0-9]", "", str(body.get("base") or "")).upper()[:10]
    err = _guard_user(tg_handler, tg_id)
    if err is not None:
        return err
    if not base:
        return web.json_response({"error": "base required"}, status=400)
    if not _is_admin_id(tg_handler, tg_id):
        return web.json_response(
            {"error": "admin_only",
             "detail": "Live web research runs on the operator's AI key and is "
                       "available to the operator only."}, status=403)
    prompt = (
        f"Research the crypto asset {base} using live web search. In 4–6 concise "
        f"bullet points, cover only what's genuinely recent and material: notable "
        f"news or catalysts, protocol/tokenomics or listing developments, and any "
        f"security incidents or risk flags in roughly the last 30 days. Cite a "
        f"reputable primary source for each claim and note how recent it is. If "
        f"you can't verify something, say so rather than guessing. This is "
        f"advisory context for a trader — not financial advice and not a verdict. "
        f"Never reproduce paywalled or credential-gated content.")
    try:
        answer, meta = await tg_handler._llm_chat(
            prompt, user_id=tg_id, is_admin=True, return_meta=True)
    except Exception as exc:
        system_log.debug("research web (%s) failed: %s", base, exc)
        return web.json_response({"error": "research_unavailable"}, status=502)
    audit(system_log, f"Web research dossier: {base}",
          action="research_web", result="OK", data={"user": tg_id, "base": base})
    return web.json_response({
        "read_only": True,
        "base": base,
        "web_html": answer,
        "model": (meta or {}).get("model", ""),
        "provider": (meta or {}).get("provider", ""),
        "disclaimer": ("Live web research via the operator's AI with cited public "
                       "sources — advisory context, not financial advice, not a verdict."),
    })


# ── Manual trade propose / confirm / cancel ─────────────────────────────────

def _remember_proposer(app, trade_id: str, tg_id: str) -> None:
    proposers: dict = app["proposers"]
    if len(proposers) >= _MAX_PROPOSERS:
        # Drop oldest entries (insertion-ordered dict) — stale pending ideas
        # expire engine-side anyway.
        for k in list(proposers)[: _MAX_PROPOSERS // 5]:
            proposers.pop(k, None)
    proposers[trade_id] = tg_id


#: What a paper-only ticket answers a caller whose confirm would not be a
#: paper fill. The website's "Open paper trade" buttons ask for such a
#: ticket, so the button's word holds for whoever presses it.
PAPER_ONLY_NOT_PAPER = (
    "This ticket was opened as a paper trade, and a confirm of yours would not "
    "be a paper fill right now, so nothing was staged or placed. Use the plain "
    "trade ticket instead: its confirm card says which mode it places in.")


def _remember_paper_only(app, trade_id: str) -> None:
    """Mark a ticket PAPER ONLY: its confirm is refused unless it would be a
    paper fill, at this door and again by the engine (``expect_live=False``).
    Bounded like the proposer map; an entry outlives its idea by at most that
    bound, and an id is never reused."""
    held: dict = app["paper_only"]
    if len(held) >= _MAX_PROPOSERS:
        for k in list(held)[: _MAX_PROPOSERS // 5]:
            held.pop(k, None)
    held[trade_id] = True


def _is_paper_only(app, trade_id: str) -> bool:
    """Whether this ticket was staged PAPER ONLY. A caller with no gateway
    app (a card drawn outside it) has staged none."""
    try:
        return app["paper_only"].get(trade_id) is True
    except (KeyError, AttributeError, TypeError):
        return False


def _web_envelope_enforcing(app, tg_id: str) -> bool:
    """Is a bound Authority Envelope in ENFORCE mode for this web user?

    Reads the per-user Authority Envelope store. Fail-closed: no bound envelope,
    a revoked one, non-enforce mode, or any error → False, so the web live gate
    denies. There is deliberately no way to reach a live web order without an
    enforce-mode envelope.
    """
    try:
        from bot.guardian.user_authority_store import get_user_authority_store
        return bool(get_user_authority_store().is_enforcing(tg_id))
    except Exception:
        return False


def _web_live_decision(app, tg_handler, tg_id: str):
    """Evaluate the fail-closed web live gate for a web-only identity."""
    from bot.web import web_live_gate
    # READABLE keys, not merely stored ones. `has()` is a presence test, so a
    # record this bot can no longer decrypt satisfied a FAIL-CLOSED live gate on
    # evidence it did not have — the one direction a fail-closed gate must never
    # fail. Nothing downstream could recover: the executor build then returns
    # None and the order falls back or dies, after the gate already said yes.
    has_keys = False
    try:
        from bot.core.exchange_credentials import get_credential_store
        has_keys = get_credential_store().credential_state(tg_id) == "readable"
    except Exception:
        has_keys = False
    opt_in_fn = getattr(tg_handler.users, "web_live_enabled", None)
    try:
        user_opted_in = bool(opt_in_fn(tg_id)) if callable(opt_in_fn) else False
    except Exception:
        user_opted_in = False
    # The owner's rule that live trading is an admin's, asked of the engine's
    # one reading -- the one this caller's confirm is a paper fill by -- so
    # `/authority/status` cannot call a member live-ready.
    engine = app.get("engine") if hasattr(app, "get") else None
    return web_live_gate.evaluate(
        feature_enabled=web_live_gate.feature_enabled(),
        bot_is_live=CONFIG.is_live(),
        live_open_to_account=web_live_gate.live_open_to_account(engine, tg_id),
        routes_to_own_account=web_live_gate.routes_to_own_account(CONFIG),
        user_opted_in=user_opted_in,
        has_own_keys=has_keys,
        envelope_enforcing=_web_envelope_enforcing(app, tg_id),
    )


_WEB_LIVE_LEDGER = None


def _web_live_ledger():
    """Process-wide 24h notional spend ledger for authority checks — the one
    `authority_ledger.user_spend_ledger()`, so the meme preflight (which does
    not import the gateway) reads the same day this module records."""
    global _WEB_LIVE_LEDGER
    if _WEB_LIVE_LEDGER is None:
        from bot.guardian.authority_ledger import user_spend_ledger
        _WEB_LIVE_LEDGER = user_spend_ledger()
    return _WEB_LIVE_LEDGER


def _placement_leverage(engine, tg_id: str, idea, executor=None) -> tuple[Optional[int], Optional[str]]:
    """The leverage THIS user's order would be placed at, or why it cannot be read.

    Asked of the user's own executor -- `_compute_target_leverage` is the one
    number the venue is set to: the operator standard (the `/leverage`
    override under the MAX_LEVERAGE ceiling), lowered by the user's own
    preference and the idea's margin-risk cap. The caller hands the executor
    it already resolved; with none handed, `_own_account_executor` is asked --
    the ONE resolution under `bot/web/`, which refuses the operator's account
    by identity before anything is read off the answer, so a fallback that
    resolves for itself cannot read the operator's leverage for a user with
    no keys. Every failure is a reason and never a number: an envelope
    checked at a leverage nobody read is the defect this replaces.
    """
    ex = executor
    if ex is None:
        ex, why = _own_account_executor(engine, tg_id)
        if ex is None:
            return None, why
    # The READING is the leaf's (`order_authority.placement_leverage`), the
    # same one the engine asks right before the order: two readings of one
    # leverage are two notionals for one order.
    from bot.guardian.order_authority import placement_leverage
    return placement_leverage(ex, idea)


class WebLiveAuthorization(NamedTuple):
    """What the envelope answered, and whether THIS call recorded a spend.

    ``recorded`` is True only when this call added the trade's notional to
    the 24h ledger -- an allow with a notional the ledger had not seen. A
    deny, an auto-sized order with no notional, and a trade id the ledger
    already held (an earlier attempt's row) all answer False. It is the one
    fact the confirm handler needs to RELEASE a refused order's spend, and
    only the recorder can state it: a handler asking the ledger afterwards
    whether the ref is held would read an earlier attempt's row as this one."""
    ok: bool
    reasons: list
    recorded: bool


def _authorize_web_live_trade(app, engine, tg_id: str, trade_id: str,
                              executor=None) -> WebLiveAuthorization:
    """Authorize a specific web-live trade against the user's ENFORCE-mode
    Authority Envelope. FAIL-CLOSED: any missing piece → deny.

    Resolves the trade's inputs the web door knows -- the pending idea, the
    user's active venue, the typed margin, the user's OWN executor (the one
    the confirm handler resolved, or `_own_account_executor`'s answer, which
    refuses the operator's account by identity) -- and asks the ONE leaf
    (`bot.guardian.order_authority.authorize_order`) that the engine asks
    again right before the order. Returns ``(allowed, reasons, recorded)``;
    see :class:`WebLiveAuthorization`.

    THE NOTIONAL IS MARGIN × THE LEVERAGE THE ORDER IS SIZED AT, never the
    configured default. This read ``CONFIG.exchange.default_leverage`` (5)
    while the executor placed every order at the operator standard -- the
    `/leverage` override, up to the MAX_LEVERAGE ceiling -- lowered by the
    user's own preference. Driven under `/leverage set 10`: a $50 margin was
    authorized and recorded as $250 against the user's per-trade and 24h caps
    for an order the executor placed at $500. The leaf reads the executor's
    own sized leverage (`_compute_sized_leverage`; the venue may be set
    higher and lock less margin for the same notional), and a leverage it
    cannot read denies, recording nothing.
    """
    try:
        from bot.guardian.order_authority import NOT_PENDING, authorize_order
        # Whether an envelope is bound is the leaf's own first question; a
        # second read of the store here would be a second answer to it.
        idea = getattr(engine, "_pending_ideas", {}).get(trade_id)
        if idea is None:
            return WebLiveAuthorization(False, [NOT_PENDING], False)
        # Active venue for this user (their own connected keys).
        try:
            from bot.core.exchange_credentials import get_credential_store
            venue = get_credential_store().get_venue(tg_id)
        except Exception:
            venue = ""
        margin = getattr(engine, "_manual_margin_override", {}).get(trade_id)
        ex = executor
        if margin is not None and ex is None:
            # Auto-sized (no margin) → notional unknown → the envelope denies
            # against any per-trade cap, and no leverage is read for it.
            ex, why = _own_account_executor(engine, tg_id)
            if ex is None:
                return WebLiveAuthorization(
                    False, [why or "no account of your own could be resolved for this order"], False)
        auth = authorize_order(tg_id, trade_id, idea, margin=margin, executor=ex,
                               venue=venue, ledger=_web_live_ledger())
        return WebLiveAuthorization(auth.ok, list(auth.reasons), auth.recorded)
    except Exception as exc:
        # The CLASS and never the text: a store's exception names a path, a
        # venue's echoes the request.
        system_log.warning("Web-live authorization error for %s: %s", tg_id,
                           type(exc).__name__)
        return WebLiveAuthorization(False, ["authorization check failed"], False)


def _release_web_live_spend(tg_id: str, trade_id: str) -> None:
    """Take a REFUSED web-live order's notional back off the 24h ledger.

    Called only when THIS confirm attempt recorded the spend and
    `confirm_trade` then refused (`placed is False`): the order never
    happened, so the day's cap must not count it. Never for an UNVERIFIED
    outcome (`placed is None`). The release itself is the leaf's
    (`order_authority.release_order_spend`), over the web door's ledger."""
    from bot.guardian.order_authority import release_order_spend
    release_order_spend(tg_id, trade_id, ledger=_web_live_ledger())


def _own_account_executor(engine, tg_id: str) -> tuple[Optional[object], Optional[str]]:
    """``(executor, None)`` when this web id's live order would run on an
    account of its own, else ``(None, why)``. FAIL-CLOSED: a resolver that
    raises or answers nothing is a refusal, because "could not tell whose
    account" is not "the user's account".

    The web live gate's premise is that the order runs on the user's OWN keys.
    `engine._executor_for` is what decides that, and with per-user live off --
    or on, for a user whose keys it cannot use -- it answers
    `engine.live_executor`, the operator's account. ONE resolution: the
    confirm handler asks this once and hands the executor to the envelope
    authorization, which reads the leverage the order runs at off it.
    """
    operator = getattr(engine, "live_executor", None)
    try:
        ex = engine._executor_for(tg_id)
    except Exception as exc:
        system_log.warning("Web-live executor resolution failed for %s: %s",
                           tg_id, type(exc).__name__)
        # The exception's CLASS and never its text: a resolver's message can
        # carry a venue's request, and this sentence reaches the user.
        return None, ("the account this order would run on could not be "
                      f"resolved ({type(exc).__name__})")
    if ex is None:
        return None, "no account of your own could be resolved for this order"
    # The refusal sits BEFORE the answer is handed on, at this function's own
    # top level: `tests/test_the_web_positions_panel_reads_the_callers_book.py`
    # acquits an `_executor_for` read under `bot/web/` on exactly this shape.
    if ex is operator:
        return None, "this order would run on the operator's account, not yours"
    return ex, None


def _operator_account_refusal(engine, tg_id: str) -> Optional[str]:
    """None when this web id's live order would run on an account of its own,
    else why not -- `_own_account_executor`'s sentence, for a caller that
    needs only the verdict."""
    return _own_account_executor(engine, tg_id)[1]


def _confirm_is_practice(app, tg_handler, tg_id: str) -> bool:
    """Whether this caller's confirm opens a PRACTICE row: the engine's one
    reading (`RuneClawEngine.confirm_is_practice`), which is also what the
    confirm branch itself asks. A host built without that reading (a test
    double) falls back to the store's self-admission reading, the half of
    the answer the gateway used to read on its own. An unreadable answer is
    not practice: the live doors still refuse, and nothing is placed."""
    engine = app.get("engine") if hasattr(app, "get") else None
    fn = getattr(engine, "confirm_is_practice", None)
    if callable(fn):
        try:
            # `is True`: the engine answers a bool, and a stand-in that
            # answers anything else (a mock's attribute) has not answered.
            return fn(tg_id) is True
        except Exception as exc:
            system_log.warning("Practice reading for %s could not be made (%s): "
                               "not practice", tg_id, type(exc).__name__)
            return False
    from bot.core.practice_fill import self_admitted_paper_caller
    return self_admitted_paper_caller(tg_handler.users, tg_id)


def _confirm_would_be_live(app, tg_handler, tg_id: str) -> bool:
    """Whether a confirm by this caller would be placed LIVE: the engine's
    own `_live_fill` (`CONFIG.is_live() and not confirm_is_practice`). On a
    bot that is not live nothing is; on a live one, anyone whose confirm is
    not read as practice is, an unreadable practice reading included. A
    PAPER-ONLY ticket is refused to exactly these callers."""
    return bool(CONFIG.is_live()) and not _confirm_is_practice(app, tg_handler, tg_id)


def _trade_mode(app, tg_handler, tg_id: str) -> tuple[str, bool, str]:
    """(mode, live_allowed, reason) — the live-execution decision.

    A PRACTICE caller is PAPER first, whatever the gates below would say:
    the engine opens a practice row for their confirm, so a mode that read
    only the web live gate (keys + opt-in + envelope) or the Telegram
    key-holder policy answered LIVE over a confirm that landed on the
    practice book, and the browser's 2FA step-up keyed off it.

    Telegram identities follow the operator allowlist + UserStore flag exactly.
    Web-only identities are paper by default and can reach LIVE only through the
    separate, fail-closed web live gate (own keys + operator feature switch +
    per-user opt-in + enforce-mode Authority Envelope) — a tampered users.json
    entry alone (web:N with role=admin) never yields LIVE.
    """
    if _confirm_is_practice(app, tg_handler, tg_id):
        from bot.core.practice_fill import PRACTICE_MODE_REASON
        return "PAPER", False, PRACTICE_MODE_REASON
    if _is_web_id(tg_id):
        dec = _web_live_decision(app, tg_handler, tg_id)
        if dec.allowed and CONFIG.is_live():
            return "LIVE", True, dec.reason
        return "PAPER", False, dec.reason
    live_allowed = bool(_is_admin_id(tg_handler, tg_id)
                        or tg_handler._can_trade_live(tg_id))
    mode = "LIVE" if (CONFIG.is_live() and live_allowed) else "PAPER"
    return mode, live_allowed, ""


def _limit_clock(app, idea) -> Optional[str]:
    """What the confirm card may say of how long this ticket's limit rests."""
    from bot.core.bar_expiry import BAR_TIED
    from bot.core.paper_limits import rests_on_bar_clock
    if not _is_paper_only(app, idea.id):
        return None
    if getattr(idea, "order_type", None) != "limit":
        return None
    return BAR_TIED if rests_on_bar_clock(idea) else None


def _idea_payload(app, tg_handler, tg_id: str, idea, margin_usd,
                  copilot: Optional[dict] = None) -> dict:
    entry, sl, tp = idea.entry_price, idea.stop_loss, idea.take_profit
    mode, live_allowed, live_reason = _trade_mode(app, tg_handler, tg_id)
    return {
        # True for a ticket whose confirm can only be a paper fill.
        "paper_only": _is_paper_only(app, idea.id),
        # THE SECOND OPINION RIDES ON THE PROPOSAL. It used to live behind
        # `POST /trade/copilot`, whose only caller is the dashboard ticket's
        # Review BUTTON -- so the review was a property of one client's preview
        # and not of the idea, and every other door to a Confirm button (this
        # payload's chat card, its confirm modal, and `/trade` on Telegram)
        # offered the order with no review of any kind. `None` is a review that
        # could not be produced, and the renderers say so: the Confirm button
        # is live either way, so a block that simply vanished would leave the
        # card in exactly the state the co-pilot exists to remove.
        "copilot": copilot,
        "trade_id": idea.id,
        "symbol": idea.asset.split("/")[0],
        "direction": idea.direction.value if hasattr(idea.direction, "value") else str(idea.direction),
        "entry": entry,
        "sl": sl,
        "tp": tp,
        "rr": idea.risk_reward_ratio,
        # What the fees leave of it, at this idea's order type: the reading
        # the Telegram cards print (`trade_costs.rr_fields`).
        **idea_rr_fields(idea),
        "sl_pct": round(abs(entry - sl) / entry * 100, 2),
        "tp_pct": round(abs(tp - entry) / entry * 100, 2),
        "margin_usd": margin_usd,
        "order_type": getattr(idea, "order_type", "limit") or "limit",
        # "bar_tied" when this ticket's PAPER limit rests on the scanner's
        # clock (the close of the first full 4h bar after the confirm), by
        # the reading the fill itself asks. None for every other ticket, and
        # for one that is not paper only: a live limit never rests on it.
        "limit_clock": _limit_clock(app, idea),
        "mode": mode,
        "live_allowed": live_allowed,
        "live_reason": live_reason,
    }


def _scan_ticket_origin(paper_only: bool, levels_from, order_type: str) -> Optional[str]:
    """The ``origin`` a staged ticket carries for the scanner's clock, or None.

    Only a PAPER-ONLY limit ticket that says its levels are a Deep Scan
    sweep's gets one (`paper_limits.DEEPSCAN_TICKET_ORIGIN`): its paper limit
    then rests bar-tied, as the sweep's own plan does. The word is the page's,
    not a reading of ours, so it is trusted for nothing else: the ordinary
    ticket, which an operator may confirm live, never carries it, and all it
    moves is how long a limit rests on the caller's own paper book.
    """
    from bot.core.paper_limits import DEEPSCAN_TICKET_ORIGIN
    if paper_only is not True or order_type != "limit":
        return None
    if not isinstance(levels_from, str) or levels_from != DEEPSCAN_TICKET_ORIGIN:
        return None
    return DEEPSCAN_TICKET_ORIGIN


async def _propose_from_text(app, tg_handler, engine, tg_id: str, text: str,
                             name: str = "", order_type: str = "limit",
                             paper_only: bool = False,
                             levels_from=None) -> web.Response:
    """Register a manual idea and answer the Confirm card, WITH its review.

    Async because the review reads the caller's own book. That is the whole
    point of putting it here: this is the one place a manual idea is born on
    the web -- the chat grammar branch, the dashboard ticket and the api
    bridge all arrive through it -- so a door added tomorrow inherits the
    second opinion rather than having to remember it.
    """
    from bot.skills.manual_trade import (parse_manual_trade, build_manual_idea,
                                         register_manual_idea)
    err = _guard_user(tg_handler, tg_id, command="trade", name=name)
    if err is not None:
        return err
    # A PAPER-ONLY ticket is staged only for a caller whose confirm would
    # not be live (the engine's one reading). Asked before anything is
    # registered: a ticket that could only be refused is not offered.
    if paper_only and _confirm_would_be_live(app, tg_handler, tg_id):
        return web.json_response({"error": "paper_only_not_paper",
                                  "detail": PAPER_ONLY_NOT_PAPER}, status=409)
    parsed = parse_manual_trade(text)
    if isinstance(parsed, str):
        return web.json_response({"error": "invalid_trade", "detail": parsed},
                                 status=400)
    direction, symbol, entry, sl, tp, margin_usd = parsed
    try:
        idea = build_manual_idea(direction, symbol, entry, sl, tp,
                                 order_type=order_type,
                                 origin=_scan_ticket_origin(paper_only, levels_from, order_type))
    except ValueError as e:
        return web.json_response({"error": "invalid_trade",
                                  "detail": _html.escape(str(e))}, status=400)
    register_manual_idea(engine, idea, margin_usd)
    _remember_proposer(app, idea.id, tg_id)
    if paper_only:
        _remember_paper_only(app, idea.id)
    audit(system_log,
          f"Web manual trade created: {idea.id} {direction} {symbol}/USDT "
          f"entry={entry} sl={sl} tp={tp}",
          action="web_manual_trade_created", result="PENDING",
          data={"user": tg_id, "paper_only": bool(paper_only)})
    from bot.core.copilot_context import review_ticket
    rev = await review_ticket(engine, tg_id, {
        "direction": direction, "symbol": symbol,
        "entry": entry, "sl": sl, "tp": tp, "margin": margin_usd,
        "order_type": getattr(idea, "order_type", None)})
    return web.json_response(
        {"pending_trade": _idea_payload(app, tg_handler, tg_id, idea,
                                        margin_usd, copilot=rev)})


async def handle_trade_propose(request: web.Request) -> web.Response:
    engine = request.app["engine"]
    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()
    name = str(body.get("name") or "").strip()[:64]
    if not tg_id:
        return web.json_response({"error": "telegram_id required"}, status=400)

    # Accept raw text ("buy SOL 71 sl 70 tp 76") or structured fields; both are
    # normalized through the ONE shared parser so validation cannot drift.
    # Order type: 'market' (open now) or 'limit' (rest at entry). Default limit
    # keeps the platform's historical maker-only behaviour; the parser grammar
    # has no place for it, so it rides alongside the reassembled text.
    from bot.skills.manual_trade import normalize_order_type
    order_type = normalize_order_type(body.get("order_type"))

    text = str(body.get("text") or "").strip()
    # Where the ticket's levels came from rides only with structured fields:
    # free text is the chat grammar, which no scan card writes.
    levels_from = None if text else body.get("levels_from")
    if not text:
        try:
            direction = str(body.get("direction") or "").strip().upper()
            symbol = str(body.get("symbol") or "").strip().upper()
            entry = float(body.get("entry"))
            sl = float(body.get("sl"))
            tp = float(body.get("tp"))
            margin = body.get("margin")
            margin_txt = f" margin {float(margin)}" if margin not in (None, "", 0) else ""
        except (TypeError, ValueError):
            return web.json_response(
                {"error": "invalid_trade",
                 "detail": "direction, symbol, entry, sl, tp must be provided"},
                status=400)
        if direction not in ("LONG", "SHORT", "BUY", "SELL"):
            return web.json_response(
                {"error": "invalid_trade", "detail": "direction must be LONG or SHORT"},
                status=400)
        text = f"{direction} {symbol} {entry} sl {sl} tp {tp}{margin_txt}"
    # Only a real JSON `true` asks for a paper-only ticket.
    return await _propose_from_text(request.app, tg_handler, engine, tg_id, text,
                                    name=name, order_type=order_type,
                                    paper_only=body.get("paper_only") is True,
                                    levels_from=levels_from)


async def handle_trade_stage(request: web.Request) -> web.Response:
    """Register a chat draft and return the existing confirm card.

    The body carries the draft id only. Levels stay where the tool put them.
    Confirm is still the next door, and this handler does not call it.
    """
    engine = request.app["engine"]
    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()
    draft_id = str(body.get("draft_id") or "").strip()
    if not tg_id or not draft_id:
        return web.json_response({"error": "telegram_id and draft_id required"},
                                 status=400)
    err = _guard_user(tg_handler, tg_id, command="trade")
    if err is not None:
        return cast(web.Response, err)
    from bot.nlp.chat_draft import stage_draft
    staged = stage_draft(engine, draft_id, tg_id)
    if isinstance(staged, str):
        return web.json_response({"error": "no_draft", "detail": staged},
                                 status=404)
    _remember_proposer(request.app, staged.id, tg_id)
    from bot.core.copilot_context import review_ticket
    symbol = staged.asset.split("/")[0]
    direction = staged.direction.value if hasattr(staged.direction, "value") else str(staged.direction)
    rev = await review_ticket(engine, tg_id, {
        "direction": direction, "symbol": symbol,
        "entry": staged.entry_price, "sl": staged.stop_loss,
        "tp": staged.take_profit, "margin": None,
        "order_type": getattr(staged, "order_type", None)})
    return web.json_response(
        {"pending_trade": _idea_payload(request.app, tg_handler, tg_id, staged,
                                        None, copilot=rev)})


async def handle_trade_confirm(request: web.Request) -> web.Response:
    engine = request.app["engine"]
    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()
    trade_id = str(body.get("trade_id") or "").strip()
    if not tg_id or not trade_id:
        return web.json_response({"error": "telegram_id and trade_id required"},
                                 status=400)
    err = _guard_user(tg_handler, tg_id, command="trade")
    if err is not None:
        return err
    # Proposer isolation: a web user may only confirm ideas THEY proposed via
    # this gateway — never the engine's auto-generated pending ideas and never
    # another user's proposal.
    if request.app["proposers"].get(trade_id) != tg_id:
        return web.json_response({"error": "not_proposer"}, status=403)
    # Web-only identities reach LIVE only through the fail-closed web live gate
    # (operator feature switch + own keys + per-user opt-in + enforce-mode
    # Authority Envelope). By default the gate denies, so this stays paper-only
    # exactly as before — but a tampered users.json entry alone (web:N with
    # role=admin) can never satisfy the gate, so it never opens a live path.
    # The trade id whose notional THIS attempt recorded on the 24h ledger, so
    # a refusal below can release exactly that and nothing an earlier attempt
    # recorded.
    web_live_recorded: Optional[str] = None
    # A practice caller's confirm is practice (the engine's one reading, the
    # same one `_trade_mode` answers PAPER from). The live gates below stay
    # in force for everyone else, including a web id whose store says admin.
    _practice_caller = _confirm_is_practice(request.app, tg_handler, tg_id)
    # A PAPER-ONLY ticket (the website's "Open paper trade") is confirmed
    # only as a paper fill. Refused here when this caller's confirm would be
    # anything else, before any live gate is asked; and the engine is handed
    # the ticket's mode below, so a mode that moves after this line still
    # places nothing live.
    _paper_only = _is_paper_only(request.app, trade_id)
    if _paper_only and _confirm_would_be_live(request.app, tg_handler, tg_id):
        audit(system_log, f"Web paper-only confirm REFUSED: {trade_id}",
              action="web_trade_confirm", result="REFUSED",
              data={"user": tg_id, "reason": "paper_only_not_paper"})
        return web.json_response({"error": "paper_only_not_paper",
                                  "detail": PAPER_ONLY_NOT_PAPER}, status=409)
    if CONFIG.is_live() and _is_web_id(tg_id) and not _practice_caller:
        dec = _web_live_decision(request.app, tg_handler, tg_id)
        if not dec.allowed:
            return web.json_response(
                {"error": "live_not_enabled", "detail": dec.reason,
                 "checklist": dec.checklist}, status=403)
        # The gate says the order SHOULD route to the user's own account; this
        # asks the resolver where it WOULD route. Per-user live on is not a
        # measurement of the resolver, which still answers the operator's
        # executor for a user whose keys it cannot use. Asked BEFORE the
        # envelope authorizes, because authorizing records this order's
        # notional against the 24h cap, and an order refused here places
        # nothing.
        own_ex, why = _own_account_executor(engine, tg_id)
        if why is not None:
            audit(system_log, f"Web-live trade REFUSED: {trade_id} ({why})",
                  action="web_live_own_account", result="REFUSED",
                  data={"user": tg_id})
            return web.json_response(
                {"error": "not_own_account", "detail": why}, status=403)
        # Gate passed → this trade will route LIVE on the user's own keys. The
        # enforce-mode Authority Envelope must now authorize THIS specific order
        # (venue, symbol, notional, 24h spend) -- the notional at the leverage
        # THAT executor places at. Fail-closed: any deny blocks it.
        ok, reasons, recorded = _authorize_web_live_trade(
            request.app, engine, tg_id, trade_id, executor=own_ex)
        if not ok:
            audit(system_log, f"Web-live trade DENIED by authority: {trade_id}",
                  action="web_authority_deny", result="DENY", data={"user": tg_id})
            return web.json_response(
                {"error": "authority_denied", "detail": "; ".join(reasons),
                 "reasons": reasons}, status=403)
        if recorded:
            web_live_recorded = trade_id
    # Live gate — same H-18 check as the Telegram confirm path (non-web ids).
    # A paper account skips it and reaches confirm_trade, which opens a
    # practice fill and does not call the executor.
    elif (CONFIG.is_live() and not _practice_caller
          and not _is_admin_id(tg_handler, tg_id)):
        if not tg_handler._can_trade_live(tg_id):
            return web.json_response({"error": "live_not_enabled"}, status=403)
    if _paper_only:
        # The ticket's mode rides to the one reading the placement acts on.
        result = await engine.confirm_trade(trade_id, user_id=tg_id, expect_live=False)
    else:
        result = await engine.confirm_trade(trade_id, user_id=tg_id)
    # A REFUSAL IS NOT A CONFIRMED TRADE, and this handler used to answer
    # every sentence `confirm_trade` can write with a 200 `{result_html}` and
    # an audit line reading OK -- the risk gate's refusal, the duplicate skip,
    # "Paper trading is disabled", the chosen-strategy refusal, the practice
    # cooldown -- and both browser surfaces read a 200 as a trade: the modal
    # closed on a green "Trade confirmed." and the chat card printed the
    # refusal under nothing saying that nothing was placed. `placed_nothing`
    # is the one reading of that sentence (the Telegram Confirm button asks
    # it too), and `placed` rides beside the text so the browser never has
    # to guess from a status code that only says the request was handled.
    # THREE-VALUED: True placed, False refused, None when the venue confirmed
    # the order neither way (`outcome_unverified`) -- the browser's confirm
    # model paints neither colour over a `placed` that is not a boolean, and
    # the answer's own text says what is on record and what happens next.
    placed = None if outcome_unverified(result) else (not placed_nothing(result))
    # A REFUSED order's notional comes back off the 24h ledger. The envelope
    # records BEFORE `confirm_trade` runs (an allow is what lets the confirm
    # proceed), so every refusal after it -- the risk re-check, the strategy
    # gate, a price drift, an order the venue refused -- left the day's cap
    # counting an order that never happened, four refusals at the per-trade
    # cap being a day locked out. Only the spend THIS attempt recorded, and
    # only on a refusal: an UNVERIFIED outcome may be a filled order, and its
    # spend stands.
    if web_live_recorded is not None and placed is False:
        _release_web_live_spend(tg_id, web_live_recorded)
    # The proposer entry goes when the idea does. Most refusals leave the idea
    # pending (a price drift, the strategy gate, the risk re-check, an order
    # the venue refused), and dropping the entry anyway left a pending idea its
    # proposer could neither re-confirm nor CANCEL -- both doors check this
    # map -- until the engine's TTL swept it. A placement always takes the
    # idea off the book (C-05 in `_confirm_trade_inner`, and the practice
    # fill), so asking the book answers both cases with one reading.
    if trade_id not in getattr(engine, "_pending_ideas", {}):
        request.app["proposers"].pop(trade_id, None)
        if _paper_only:
            request.app["paper_only"].pop(trade_id, None)
    if placed is None:
        audit(system_log, f"Web trade confirm UNVERIFIED: {trade_id}",
              action="web_trade_confirm", result="UNVERIFIED",
              data={"user": tg_id, "reason": _refusal_line(result)})
    elif placed:
        audit(system_log, f"Web trade confirm: {trade_id}",
              action="web_trade_confirm", result="OK", data={"user": tg_id})
    else:
        audit(system_log, f"Web trade confirm REFUSED: {trade_id}",
              action="web_trade_confirm", result="REFUSED",
              data={"user": tg_id, "reason": _refusal_line(result)})
    # `practice` rides beside `placed`: a practice fill IS placed, on the
    # practice book, and the browser must not paint it as a live order.
    return web.json_response({"result_html": result, "placed": placed,
                              "practice": bool(_practice_caller),
                              "paper_only": bool(_paper_only)})


def _refusal_line(result) -> str:
    """The refusal's first line for the audit record: no markup, no dollar
    figure, no secret shape, bounded. A refusal can quote a price, a drift in
    dollars or an exception's text, and the record needs the WHY, not those."""
    from bot.marketing.public_text import scrub_money
    first = str(result or "").strip().split("\n", 1)[0]
    first = re.sub(r"<[^>]+>", "", first)
    first, _removed = scrub_money(first)
    return reply_safe(first)[:160]


async def handle_trade_live_mode(request: web.Request) -> web.Response:
    """Authoritative live-capability for an identity — the SAME decision the
    propose/confirm path makes (_trade_mode), covering both linked Telegram
    users (operator allowlist + /live) and web-only ids (fail-closed web-live
    gate). The web layer gates its 2FA step-up on THIS, not on a stale
    user_controls mirror that is empty for exactly those two live paths.
    Read-only; guarded like every other per-user endpoint."""
    tg_handler = request.app["tg_handler"]
    tg_id = str(request.query.get("telegram_id") or "").strip()
    if not tg_id:
        return web.json_response({"error": "telegram_id required"}, status=400)
    err = _guard_user(tg_handler, tg_id)
    if err is not None:
        return err
    mode, live_allowed, reason = _trade_mode(request.app, tg_handler, tg_id)
    # `practice` and `reason` beside the mode: a practice caller reads PAPER
    # here for a reason the live checklist cannot name (no key, opt-in or
    # envelope changes it), and the page should say which.
    return web.json_response({
        "mode": mode, "live_allowed": bool(live_allowed),
        "practice": _confirm_is_practice(request.app, tg_handler, tg_id),
        "reason": reason})


# ── The caller's own practice book: its drawdown gate, and the way out ───────
#
# Both routes act on `engine.user_portfolios.get(<the caller>)` and on that
# caller's PRACTICE risk engine, and on nothing else: the id is the one the
# website resolved for its signed-in account, there is no parameter that
# names another person's book, and `bot/core/practice_reset.py` never reaches
# the shared engine, a live engine or a live peak.

_PAPER_RESET_STATUS = {"rebaselined": 200, "not_flat": 409, "unreadable": 503,
                       "no_book": 400}


async def handle_paper_book(request: web.Request) -> web.Response:
    """GET /gateway/paper/book?telegram_id= — the caller's own practice book
    as its drawdown gate reads it: open positions, balance, the high-water
    mark, the drawdown against the cap, and whether the practice breaker is
    open and for what. Read-only. A book that cannot be read is a 503, never
    a flat book."""
    engine = request.app["engine"]
    tg_handler = request.app["tg_handler"]
    tg_id = str(request.query.get("telegram_id") or "").strip()
    err: Optional[web.Response] = _guard_user(tg_handler, tg_id)
    if err is not None:
        return err
    from bot.core import practice_reset
    seen = practice_reset.read(engine, tg_id)
    if not seen.readable:
        return web.json_response({"error": "paper_book_unreadable",
                                  "detail": seen.error}, status=503)
    return web.json_response({"paper_book": seen.book_payload()})


async def handle_paper_reset(request: web.Request) -> web.Response:
    """POST /gateway/paper/reset — re-baseline the caller's own practice book
    when it is flat. Body: {telegram_id}. The website's door of
    `/paper_reset`: same permission (`trade`), same one function."""
    engine = request.app["engine"]
    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()
    err: Optional[web.Response] = _guard_user(tg_handler, tg_id, command="trade")
    if err is not None:
        return err
    from bot.core import practice_reset
    result = practice_reset.rebaseline(engine, tg_id)
    audit(system_log, f"Web paper book re-baseline: {result.status}",
          action="web_paper_reset", result=result.status.upper(),
          data={"user": tg_id})
    return web.json_response({"paper_reset": result.reset_payload()},
                             status=_PAPER_RESET_STATUS.get(result.status, 500))


async def handle_trade_copilot(request: web.Request) -> web.Response:
    """POST /gateway/trade/copilot — a deterministic second opinion on a
    proposed trade BEFORE the user confirms. Read-only advice; places nothing.

    Body: ``{telegram_id, direction, symbol, entry, sl, tp, margin?}``. The
    review is ``copilot_context.review_ticket``'s — ONE assembly over ONE
    reading of the book this ticket executes on: its equity, this caller's own
    side on the symbol, and the engine's current lean, each with its own
    sentence when it could not be read, which the review prints rather than
    skipping in silence.

    This is the ticket form's Review button and nothing else. Every door that
    actually REGISTERS a manual idea carries the same review on the proposal
    (``_propose_from_text`` here, ``_cmd_trade`` on Telegram), because a review
    only this endpoint's caller can ask for is a property of one CLIENT rather
    than of the ticket.
    """
    tg_handler = request.app["tg_handler"]
    engine = request.app["engine"]
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()
    err = _guard_user(tg_handler, tg_id, command="trade")
    if err is not None:
        return err
    trade = {k: body.get(k) for k in ("direction", "symbol", "entry", "sl", "tp", "margin")}
    # The order type is a property of the TICKET, like its entry and its
    # stop, and it decides which side of the book the entry leg is -- so it
    # decides the fees the review nets out. It is normalised through the same
    # function `handle_trade_propose` uses, because the preview and the
    # proposal answering different ratios for one ticket is two answers: an
    # omitted field defaults to `limit` there, and a bare `body.get` here
    # would have priced the same ticket as a taker entry.
    from bot.skills.manual_trade import normalize_order_type
    trade["order_type"] = normalize_order_type(body.get("order_type"))
    # THE THREE INPUTS THE REVIEW CANNOT DERIVE ARE READ HERE, NOT TAKEN FROM
    # THE CLIENT. `engine_bias` and `existing_exposure` used to be read off this
    # request body, and driven, no caller in the tree has ever sent either --
    # `app/routes/webtrade.js` posts a fixed six-key body and the dashboard
    # builds the same six -- so two of the six subjects the co-pilot's own
    # header promises never ran in production. And the equity was
    # `user_portfolios.get(tg_id)`, the PAPER book, for a ticket that in live
    # mode opens a real position: the "$10,000 in live mode" bug
    # `resolve_display_equity` exists to have ended. A user's own exposure is
    # not a fact a client gets to assert about them either.
    # The assembly is `copilot_context.review_ticket` -- ONE reading, shared
    # with the two doors that actually register an idea, because a review this
    # endpoint assembled for itself would be a property of this CLIENT rather
    # than of the proposal.
    from bot.core.copilot_context import review_ticket
    rev = await review_ticket(engine, tg_id, trade)
    if rev is None:
        return web.json_response({"error": "copilot_unavailable"}, status=500)
    from bot.core.trade_copilot import human_readable
    rev["human_readable"] = human_readable(rev)
    return web.json_response(rev)


async def handle_trade_cancel(request: web.Request) -> web.Response:
    engine = request.app["engine"]
    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()
    trade_id = str(body.get("trade_id") or "").strip()
    if not tg_id or not trade_id:
        return web.json_response({"error": "telegram_id and trade_id required"},
                                 status=400)
    err = _guard_user(tg_handler, tg_id)
    if err is not None:
        return err
    if request.app["proposers"].get(trade_id) != tg_id:
        return web.json_response({"error": "not_proposer"}, status=403)
    idea = engine._pending_ideas.get(trade_id)
    if idea is not None and getattr(idea, "source", "") == "manual":
        engine._pending_ideas.pop(trade_id, None)
        if hasattr(engine, "_manual_margin_override"):
            engine._manual_margin_override.pop(trade_id, None)
    request.app["proposers"].pop(trade_id, None)
    audit(system_log, f"Web trade cancel: {trade_id}",
          action="web_trade_cancel", result="CANCELLED", data={"user": tg_id})
    return web.json_response({"cancelled": True})


# ── Per-user portfolio snapshot ──────────────────────────────────────────────

def _trade_row(t) -> dict:
    """Serialize a TradeExecution for the website (paper portfolio)."""
    return {
        "trade_id": t.trade_id,
        "symbol": t.asset,
        "direction": t.direction.value if hasattr(t.direction, "value") else str(t.direction),
        "entry_price": t.entry_price,
        "exit_price": t.exit_price,
        "quantity": t.quantity,
        "size_usd": round(t.entry_price * t.quantity, 2),
        "stop_loss": t.stop_loss,
        "take_profit": t.take_profit,
        "leverage": t.leverage,
        "pnl": t.pnl,
        "commission": t.commission,
        "strategy_type": t.strategy_type,
        "opened_at": t.opened_at.isoformat() if t.opened_at else None,
        "closed_at": t.closed_at.isoformat() if t.closed_at else None,
    }


async def handle_portfolio(request: web.Request) -> web.Response:
    """GET /gateway/portfolio?telegram_id=... — the caller's own PAPER
    portfolio truth (equity, open positions, recent closed trades) from
    engine.user_portfolios. This is what the website's per-user dashboard
    renders; the operator sync channel stays untouched."""
    engine = request.app["engine"]
    tg_handler = request.app["tg_handler"]
    tg_id = str(request.query.get("telegram_id") or "").strip()
    err = _guard_user(tg_handler, tg_id)
    if err is not None:
        return err
    try:
        tracker = engine.user_portfolios.get(tg_id)
        snap = tracker.snapshot()
        open_rows = [_trade_row(t) for t in tracker.open_positions]
        closed_rows = [_trade_row(t) for t in tracker.trade_history[-100:]]
    except Exception as exc:
        audit(system_log, f"Web portfolio read failed for {tg_id}: {exc}",
              action="web_portfolio", result="ERROR")
        return web.json_response({"error": "portfolio_unavailable"}, status=503)
    return web.json_response({
        "mode": "PAPER" if not CONFIG.is_live() or _is_web_id(tg_id) else "MIXED",
        "equity": snap.equity_usd,
        "balance": snap.balance_usd,
        "total_pnl": snap.total_pnl,
        "daily_pnl": snap.daily_pnl,
        "win_rate": snap.win_rate,
        "total_trades": snap.total_trades,
        "open_positions": open_rows,
        "closed_trades": closed_rows,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    })


# ── Open positions + stop-loss PROTECTION TRUTH (read-only) ──────────────────

def _protection_level(v) -> float | None:
    """A real protective price, or None. Never a default.

    RC-2026-016. `float(getattr(pos, "stop_loss", 0) or 0)` mapped every way of
    NOT KNOWING a stop -- an absent field, a venue that answered nothing, an
    adoption whose order-book read raised -- onto `0.0`, and every downstream
    expression then read that zero as a measurement. No traded asset has a stop
    at zero, so `<= 0` here is the ABSENCE of a reading and must not be
    rendered as one. Guard at the boundary so new callers inherit it.
    """
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):   # NaN / inf are not prices
        return None
    return f if f > 0 else None


def _protection_dists(entry: float, sl: float | None,
                      tp: float | None) -> tuple[float | None, float | None]:
    """Percent distance entry -> level, or None where either side is unknown.

    `0.0` is a REAL distance -- a stop sitting exactly at entry -- so it cannot
    also mean "no reading". That collision printed "0% away" for positions
    whose stop nobody had looked up.
    """
    def _d(level: float | None) -> float | None:
        if entry <= 0 or level is None:
            return None
        return round(abs(entry - level) / entry * 100, 2)
    return _d(sl), _d(tp)


def _live_position_row(pos) -> dict:
    """Serialize a LIVE LivePosition with stop-loss protection truth.

    The §4 truth field is ``pos.sl_order_id``: non-null ⇒ a stop order is tracked
    on the exchange (protected); None with a stop price set ⇒ the position is
    UNPROTECTED (real risk — the exact thing the operator fought to see). Mirrors
    Telegram's ``sl_order: 'exchange' if pos.sl_order_id else 'manual'``.
    """
    entry = float(getattr(pos, "entry_price", 0) or 0)
    sl = _protection_level(getattr(pos, "stop_loss", None))
    tp = _protection_level(getattr(pos, "take_profit", None))
    qty = float(getattr(pos, "quantity", 0) or 0)
    cost = float(getattr(pos, "cost_usd", 0) or 0) or (entry * qty)
    lev = float(getattr(pos, "leverage", 0) or 0) or 1.0
    sl_protected = bool(getattr(pos, "sl_order_id", None))
    tp_protected = bool(getattr(pos, "tp_order_id", None))
    marked = bool(getattr(pos, "unprotected", False))

    def _state(protected: bool, price: float | None) -> str:
        """exchange / manual / unknown -- three outcomes, not two.

        "manual" asserts a stop EXISTS and was placed by hand. Saying that
        about a position nobody could read a stop for is the reassuring
        direction of the mistake.
        """
        if protected:
            return "exchange"
        return "manual" if price is not None else "unknown"

    sl_order = _state(sl_protected, sl)
    tp_order = _state(tp_protected, tp)
    # THREE-VALUED, and the third value is the whole point. `False` here is a
    # claim -- the dashboard chips straight off this field -- so it may only be
    # said about a position we actually read. A stop nobody looked up is None:
    # not protected, not unprotected, NOT READ. Consumers must test `is None`
    # rather than falsiness, which is why the count below is explicit.
    if marked:
        unprotected = True
    elif sl_order == "unknown":
        unprotected = None
    else:
        unprotected = sl_order == "manual"
    sl_unknown = sl_order == "unknown" and not marked
    sl_d, tp_d = _protection_dists(entry, sl, tp)
    from bot.core.live_executor import entry_estimated_state, scale_out_reading
    from bot.core.position_telemetry import entered_at
    # When the POSITION opened, which for a limit entry is its fill.
    opened = entered_at(pos)
    return {
        "symbol": getattr(pos, "symbol", ""),
        "pair": str(getattr(pos, "symbol", "")).split("/")[0],
        "direction": getattr(pos, "direction", ""),
        "entry_price": round(entry, 6),
        # True when the entry is the pre-order ticker rather than a fill the
        # venue stated (see live_executor.ENTRY_ESTIMATED); False for a
        # stated fill, None for a record whose entry path recorded no source.
        "entry_estimated": entry_estimated_state(pos),
        "stop_loss": round(sl, 6) if sl is not None else None,
        "take_profit": round(tp, 6) if tp is not None else None,
        # Where the position SCALES OUT when its take-profit is the ladder's
        # backstop (`live_executor.scale_out_reading`), else None: the venue's
        # TP alone would read as a 4R target.
        "scale_out": scale_out_reading(pos),
        "sl_dist_pct": sl_d,
        "tp_dist_pct": tp_d,
        "size_usd": round(cost, 2),
        "leverage": round(lev, 2),
        "quantity": qty,
        "sl_order": sl_order,
        "tp_order": tp_order,
        "sl_protected": sl_protected,
        "tp_protected": tp_protected,
        "unprotected": unprotected,
        "sl_unknown": sl_unknown,
        "strategy_type": getattr(pos, "strategy_type", "") or "",
        "opened_at": opened.isoformat() if opened else None,
    }


def _paper_position_row(t) -> dict:
    """Serialize a PAPER TradeExecution. There is no exchange, so the stop is
    bot-managed in-sim — truthfully 'bot-managed', NOT an 'unprotected' alarm
    (that red state only means a live position missing its exchange stop)."""
    row = _trade_row(t)
    entry = float(getattr(t, "entry_price", 0) or 0)
    sl = float(getattr(t, "stop_loss", 0) or 0)
    tp = float(getattr(t, "take_profit", 0) or 0)
    sl_d, tp_d = _protection_dists(entry, sl, tp)
    row["pair"] = str(getattr(t, "asset", "")).split("/")[0]
    row["sl_dist_pct"] = sl_d
    row["tp_dist_pct"] = tp_d
    row["sl_order"] = "manual"
    row["tp_order"] = "manual"
    row["sl_protected"] = False
    row["tp_protected"] = False
    row["unprotected"] = False
    return row


async def handle_positions(request: web.Request) -> web.Response:
    """GET /gateway/positions?telegram_id=... — the caller's OPEN positions with
    stop-loss PROTECTION TRUTH: is each stop actually live on the exchange, or
    bot-managed? Read-only mirror of Telegram /open_positions — NOTHING here
    places, moves, sizes, or closes an order.

    Live users read from their own executor (protection truth = pos.sl_order_id);
    paper/web-only users read the in-sim tracker (stops are bot-managed).

    TWO BOOKS, AND NEITHER HIDES THE OTHER (`bot/core/paper_book_view.py`, the
    reading Telegram's /positions and /orders share). ``positions`` is the
    caller's main book: the live one when ``live``, else their practice book.
    Beside a live book, ``paper_positions`` carries the practice positions
    this door used to leave out, and ``paper_pending`` the resting paper
    limits it never listed in either state. ``paper_read`` is False when that
    practice read failed: the lists are then unknown, not empty.
    ``venue_not_asked`` marks a caller whose confirms are paper and for whom
    the bot tracks nothing live: their executor was not read."""
    engine = request.app["engine"]
    tg_handler = request.app["tg_handler"]
    tg_id = str(request.query.get("telegram_id") or "").strip()
    err = _guard_user(tg_handler, tg_id)
    if err is not None:
        return err
    rows: list[dict] = []
    live = False
    # WHETHER THE BOOK WAS READ AT ALL. `positions: []` used to be the answer
    # for a flat account, for an account whose executor could not be
    # resolved, and for an executor with no book -- and the website rendered
    # every one of them as "No open positions", a confident negative about
    # the reader's own money assembled from a read that never happened. The
    # list stays [] in all three cases (an older client keeps working); the
    # FLAG says which, and the client's empty state is reachable only when
    # it is True. Absent is never a measurement.
    book_read = True
    paper_positions: list[dict] = []
    paper_pending: list[dict] = []
    paper_read: Optional[bool] = None
    venue_not_asked = False
    try:
        # The executor this caller may VIEW, never the one an order would be
        # PLACED on. `_executor_for` falls back to the operator's executor for
        # a caller with no linked keys, which is right for nothing on a read
        # path: this panel showed such a caller the operator's live positions
        # as "your open positions". `viewer_executor` answers None for anybody
        # but the operator who has no account of their own, in both modes, and
        # that caller is shown their own PRACTICE book below.
        executor = (engine.viewer_executor(tg_id)
                    if CONFIG.is_live() and not _is_web_id(tg_id) else None)
        if executor is not None and not book_view(engine, tg_id, executor)[1]:
            venue_not_asked = True
            executor = None
        if executor is not None:
            book = getattr(executor, "open_positions", None)
            if book is None:
                book_read = False
                live_positions: list = []
            else:
                live_positions = list(book or [])
            rows = [_live_position_row(p) for p in live_positions]
            live = True
        else:
            tracker = engine.user_portfolios.get(tg_id)
            rows = [dict(_paper_position_row(t), paper=True)
                    for t in tracker.open_positions]
    except Exception as exc:
        audit(system_log, f"Web positions read failed for {tg_id}: {exc}",
              action="web_positions", result="ERROR")
        return web.json_response({"error": "positions_unavailable"}, status=503)
    # The caller's own practice book beside the main one: its positions when
    # the main book is the live one, and its resting limits always. Its own
    # try, so a practice book that will not open is SAID (`paper_read` False)
    # and never takes the main listing down or reads as an empty book.
    try:
        from bot.core.paper_limits import practice_pending_rows
        _book = engine.user_portfolios.get(tg_id)
        if live:
            paper_positions = [dict(_paper_position_row(t), paper=True)
                               for t in _book.open_positions]
        paper_pending = [dict(r, paper=True) for r in practice_pending_rows(
            _book.pending_limits, _book._last_prices)]
        paper_read = True
    except Exception as exc:
        paper_positions, paper_pending, paper_read = [], [], False
        audit(system_log,
              f"Web positions: practice book unread for {tg_id}: {type(exc).__name__}",
              action="web_positions", result="PAPER_UNREAD")
    return web.json_response({
        "live": live,
        "read_only": True,
        "book_read": book_read,
        "positions": rows,
        "paper_positions": paper_positions,
        "paper_pending": paper_pending,
        "paper_read": paper_read,
        "venue_not_asked": venue_not_asked,
        "count": len(rows),
        "protected_count": sum(1 for r in rows if r.get("sl_protected")),
        # `is True` / `is None`, not truthiness: `unprotected` is three-valued
        # now, and the two counts used not to sum to `count` -- an unreadable
        # position fell into neither and so read as safe.
        "unprotected_count": sum(1 for r in rows if r.get("unprotected") is True),
        "unknown_count": sum(1 for r in rows if r.get("unprotected") is None),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    })


# ── Cross-venue net worth (read-only) ────────────────────────────────────────

async def handle_networth(request: web.Request) -> web.Response:
    """GET /gateway/networth?telegram_id=... — the caller's own cross-venue
    snapshot: paper equity plus (when they connected an exchange) ONE
    read-only balance fetch on their stored venue.

    Credentials are decrypted in-process for the fetch and never appear in
    the response; nothing here can place, modify, or cancel an order — it is
    the same read-only call the connect-time validators make.
    """
    engine = request.app["engine"]
    tg_handler = request.app["tg_handler"]
    tg_id = str(request.query.get("telegram_id") or "").strip()
    err = _guard_user(tg_handler, tg_id)
    if err is not None:
        return err

    # ONE reading. This handler and /networth carried byte-for-byte copies
    # of the same read and had drifted on the branch that matters — a
    # credential store that raised — see bot/core/networth_reading.py.
    from bot.core.networth_reading import networth_reading
    reading = await networth_reading(engine, tg_id)
    return web.json_response({
        "read_only": True,
        "paper": reading["paper"],
        "cex": reading["cex"],
        # When the venue answered, for a balance served from memory too.
        "updated_at": (reading["cex"].get("read_at")
                       or datetime.now(timezone.utc).isoformat()),
    })


async def handle_holdings(request: web.Request) -> web.Response:
    """GET /gateway/holdings?telegram_id=... — per-venue read-only balances across
    ALL of the caller's connected venues (not just the active one), for the
    "funds by venue & wallet" view.

    One read-only balance fetch per connected venue, bounded concurrency. Same
    trust surface as handle_networth: credentials decrypted in-process only, never
    in the response; nothing here can place, modify, or cancel an order. A venue
    that errors returns its error row — never a fabricated zero.
    """
    import asyncio

    tg_handler = request.app["tg_handler"]
    tg_id = str(request.query.get("telegram_id") or "").strip()
    err = _guard_user(tg_handler, tg_id)
    if err is not None:
        return err

    rows: list[dict] = []
    try:
        from bot.core.exchange_credentials import get_credential_store
        from bot.core.venue_balance_read import read_balance
        store = get_credential_store()
        venues = store.list_venues(tg_id)          # every connected venue
        active = store.get_venue(tg_id)
        sem = asyncio.Semaphore(4)                  # bound concurrent upstream sockets

        async def _one(venue: str) -> dict:
            fields = store.get_for_venue(tg_id, venue)
            if not fields:
                return {"venue": venue, "ok": False, "equity_usd": None,
                        "detail": "credentials unreadable"}
            # The shared read (bot/core/venue_balance_read.py): the net-worth
            # card and /networth ask the same venue for the same balance.
            async with sem:
                snap = await read_balance(tg_id, venue, fields, timeout=25)
            return {"venue": venue, "active": venue == active, **snap}

        if venues:
            rows = list(await asyncio.gather(*[_one(v) for v in venues]))
    except Exception as exc:
        audit(system_log, f"Holdings read failed for {tg_id}: {type(exc).__name__}",
              action="web_holdings", result="ERROR")
        return web.json_response({"read_only": True, "venues": [],
                                  "error": "holdings_unavailable"})

    # A total over the venues that answered is a partial total: printed only
    # when every venue answered, and the count of the ones that did not says
    # why it is absent.
    unread = [r for r in rows
              if not (r.get("ok") is True and isinstance(r.get("equity_usd"), (int, float)))]
    total = (round(sum(float(r["equity_usd"]) for r in rows), 2)
             if rows and not unread else None)
    # As of the OLDEST reading: a balance served from memory is as old as the
    # read it came from, never as new as the reply.
    read_times = sorted(str(r["read_at"]) for r in rows if r.get("read_at"))
    return web.json_response({
        "read_only": True,
        "venues": rows,
        "venue_total_usd": total,
        "venues_unread": len(unread),
        "venue_count": len(rows),
        "updated_at": (read_times[0] if read_times
                       else datetime.now(timezone.utc).isoformat()),
    })


async def handle_sentry(request: web.Request) -> web.Response:
    """GET /gateway/sentry?telegram_id=... — proactive risk watch over the
    caller's standing book (envelope drift, over-cap, concentration, crowding,
    daily-spend). DETECTION-ONLY; nothing is closed or resized."""
    import time as _time
    engine = request.app["engine"]
    tg_handler = request.app["tg_handler"]
    tg_id = str(request.query.get("telegram_id") or "").strip()
    err = _guard_user(tg_handler, tg_id)
    if err is not None:
        return err
    # None until the book is actually read. `[]` is a FLAT book and produces
    # "nothing flagged"; a failed read must not borrow that answer.
    positions: list[dict] | None = None
    equity = None
    try:
        _read: list[dict] = []
        pf = engine.user_portfolios.get(tg_id)
        for t in pf.open_positions:
            price = float(getattr(t, "entry_price", 0) or 0)
            qty = float(getattr(t, "quantity", 0) or 0)
            side = getattr(getattr(t, "direction", None), "value", None) or str(getattr(t, "direction", ""))
            _read.append({"symbol": getattr(t, "asset", ""), "side": side,
                          "notional_usd": price * qty})
        equity = float(pf.snapshot().equity_usd)
        # Assigned only once every row is built: a partial list is not the
        # book either.
        positions = _read
    except Exception:
        positions, equity = None, None
    envelope = None
    # None, not 0.0: an unread ledger folded to zero can never reach
    # `spent >= 0.8 * cap`, so the daily-cap warning was unreachable on any
    # ledger fault — the guard silently absent rather than clear.
    spent: float | None = None
    try:
        from bot.guardian.user_authority_store import get_user_authority_store
        envelope = get_user_authority_store().get(tg_id)
    except Exception:
        envelope = None
    try:
        spent = _web_live_ledger().spent(tg_id, _time.time())
    except Exception:
        spent = None
    try:
        from bot.guardian.risk_sentry import assess
        report = assess(positions, envelope=envelope, equity_usd=equity,
                        spent_today_usd=spent)
    except Exception as exc:
        system_log.debug("Risk sentry failed for %s: %s", tg_id, exc)
        return web.json_response({"error": "sentry_unavailable"}, status=500)
    report["read_only"] = True
    report["envelope_bound"] = envelope is not None
    report["updated_at"] = datetime.now(timezone.utc).isoformat()
    return web.json_response(report)


async def handle_news(request: web.Request) -> web.Response:
    """GET /gateway/news?telegram_id=... — NEWS-1c web surface. Public-RSS
    headline radar with high-impact flags on the caller's held positions.
    READ-ONLY / advisory: nothing here moves, sizes, or blocks a trade."""
    import time as _time

    from bot.core.news import NewsRadar, headline_view, unlisted_undated
    engine = request.app["engine"]
    tg_handler = request.app["tg_handler"]
    tg_id = str(request.query.get("telegram_id") or "").strip()
    err = _guard_user(tg_handler, tg_id)
    if err is not None:
        return err

    enabled = NewsRadar.enabled()
    radar = getattr(engine, "_news_radar", None)
    if radar is None:
        radar = NewsRadar()
        try:
            engine._news_radar = radar
        except Exception:
            pass

    held: list = []
    try:
        pf = engine.user_portfolios.get(tg_id)
        for t in pf.open_positions:
            s = getattr(t, "asset", "") or getattr(t, "symbol", "")
            if s:
                held.append(s)
    except Exception:
        held = []

    if enabled:
        try:
            await radar.refresh(
                symbols=held or ["BTC/USDT", "ETH/USDT", "SOL/USDT", "XRP/USDT"])
        except Exception as exc:
            system_log.debug("news web refresh failed: %s", exc)

    now = _time.time()

    # NEWS-2: if the caller has connected their own paid news key, enrich THEIR
    # feed with it — never the operator's cost, never seen by other users. §4:
    # headline + source + link only (fetch_byon_news maps public fields only),
    # fail-soft to [] so a bad key silently falls back to the public radar.
    byon: list[dict] = []
    byon_active = False
    try:
        from bot.core import news_byon
        from bot.db.models import get_user_news_key, settings_user_id
        uid = settings_user_id(tg_id)
        if uid is not None:
            provider, key = get_user_news_key(uid)
            if provider and key:
                byon_active = True
                byon = await news_byon.fetch_byon_news(
                    provider, key,
                    held or ["BTC/USDT", "ETH/USDT", "SOL/USDT", "XRP/USDT"],
                    now)
    except Exception as exc:
        system_log.debug("byon news enrich failed: %s", exc)

    recent = radar.recent(12)
    _unlisted, _unlisted_from = unlisted_undated(radar.undated(), recent)
    return web.json_response({
        "enabled": enabled,
        "read_only": True,
        "recent": [headline_view(i, now) for i in recent],
        # Held headlines whose time could not be read, not in `recent`: they
        # list after every dated one. A count, so the page can say so.
        "undated_unlisted": _unlisted,
        "undated_unlisted_sources": _unlisted_from,
        "high_impact": [headline_view(i, now) for i in radar.high_impact(8)],
        "standdown": radar.standdown(held, now) if held else [],
        "byon": byon,
        "byon_active": byon_active,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    })


def _proofofpnl_payload() -> dict:
    """Read the latest sealed Proof-of-PnL publication and re-verify it. Shared by
    the per-user and public handlers — the publication is public-safe by
    construction (``build_publication`` refuses anything else), so the same
    payload is safe to serve with or without auth."""
    import time as _time
    try:
        from bot.proofofpnl.publish import (get_publication_store, verify_publication,
                                            is_fresh)
        pub = get_publication_store().read()
    except Exception as exc:
        system_log.debug("Proof-of-PnL read failed: %s", exc)
        return {"published": False, "error": "unavailable"}
    if not pub:
        return {
            "published": False,
            "note": "No Proof-of-PnL statement has been published yet. The "
                    "publisher seals one each epoch from raw fills.",
        }
    ok, problems = verify_publication(pub)
    now = int(_time.time())
    return {
        "published": True,
        "publication": pub,
        "verified": ok,
        "problems": problems,
        "fresh": is_fresh(pub, now),
        "age_seconds": max(0, now - int(pub.get("published_at") or now)),
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


async def handle_proofofpnl(request: web.Request) -> web.Response:
    """GET /gateway/proofofpnl — the latest CONTINUOUSLY-PUBLISHED Proof-of-PnL
    statement: the public-safe bundle, its freshness, re-derived integrity, and
    the anchor's (honest) UNVERIFIED status. 'Don't trust the dashboard — verify
    the fills.'"""
    tg_handler = request.app["tg_handler"]
    tg_id = str(request.query.get("telegram_id") or "").strip()
    err = _guard_user(tg_handler, tg_id)
    if err is not None:
        return err
    return web.json_response(_proofofpnl_payload())


async def handle_proofofpnl_public(request: web.Request) -> web.Response:
    """GET /gateway/public/proofofpnl — the SAME sealed statement, no auth. The
    whole point of the moat is that anyone can verify it without trusting us or
    logging in; the bundle is public-safe by construction, so this is deliberate,
    not a leak. The visitor's browser re-derives the hash on the public page."""
    return web.json_response(_proofofpnl_payload())


def _leaderboard_payload(season: str = "") -> dict:
    """The public verifiable leaderboard: opted-in agents ranked by their
    RE-VERIFIABLE record. Each row is anonymous (handle only), size-agnostic (no
    dollar figure), and carries the publish_hash so anyone can re-derive it.
    Rows that fail re-verification are excluded by the ranker.

    With ``season`` (e.g. '2026-07'): the FROZEN standings for that calendar
    month — statements as sealed during the window, ranked through the same
    re-verify-or-exclude path (bot/proofofpnl/seasons.py). An unknown or
    malformed season yields an empty board, never an error.

    A FAILED READ, however, is not an empty board and must not be served as
    one. This used to ``except Exception: rows = []`` and return 200, so a
    crashed registry read reached /leaderboard as "0 verified agents" — the
    exact shape CLAUDE.md names (a 503 rendered as "No venues found"). Every
    consumer already had the honest path wired and unreachable: the proxy
    relays non-2xx and refuses to cache it, the page shows "temporarily
    unavailable", board_watch bails rather than reporting that the whole board
    vanished. So the read is allowed to raise and the handler answers 503.

    The season tab strip is different — it is chrome, and losing it hides no
    measurement — so it degrades to empty on its own."""
    try:
        floor = int(str(os.environ.get("PROOFOFPNL_LEADERBOARD_MIN_TRIPS", "") or 1))
    except (TypeError, ValueError):
        floor = 1
    floor = max(1, floor)
    season = str(season or "").strip()
    rows: list = []
    seasons: list = []
    from bot.proofofpnl.seasons import get_season_store
    store = get_season_store()
    try:
        seasons = store.season_ids()[:24]
    except Exception as exc:                 # chrome only — no claim is lost
        system_log.debug("Leaderboard season list unavailable: %s", exc)
    if season:
        rows = store.ranked(season, min_round_trips=floor, limit=50)
    else:
        from bot.proofofpnl.leaderboard import get_leaderboard_registry
        rows = get_leaderboard_registry().ranked(min_round_trips=floor, limit=50)
    payload = {"format": "runeclaw.proofofpnl.leaderboard.v0",
               "rows": rows, "count": len(rows), "seasons": seasons}
    if season:
        payload["season"] = season
    return payload


async def handle_leaderboard_public(request: web.Request) -> web.Response:
    """GET /gateway/public/leaderboard[?season=YYYY-MM] — the ranked, anonymous,
    verifiable board (live, or a season's frozen standings), no auth. Same
    discipline as the public Proof-of-PnL feed: every row is public-safe by
    construction and independently re-verifiable, so serving it openly is the
    point, not a leak."""
    season = (request.query.get("season") or "").strip()[:7]
    if season and not re.match(r"^\d{4}-\d{2}$", season):
        season = ""
    try:
        payload = _leaderboard_payload(season)
    except Exception as exc:
        # Coarse code only. The driver's message never reaches a caller — same
        # rule /readyz follows, and this endpoint is unauthenticated.
        system_log.warning("Leaderboard read failed: %s", exc)
        return web.json_response({"error": "leaderboard_unavailable"},
                                 status=503)
    return web.json_response(payload)


async def handle_user_strategy_get(request: web.Request) -> web.Response:
    """Per-user bot strategy — the web mirror of Telegram's /mystrategy.
    Returns the caller's selection plus the catalogue with each preset's
    honest confirm-time vs scan-time gate split (describe_gates — the same
    function the veto enforces, so no surface can overclaim)."""
    tg_handler = request.app["tg_handler"]
    tg_id = str(request.query.get("telegram_id") or "").strip()
    if not tg_id:
        return web.json_response({"error": "telegram_id required"}, status=400)
    err = _guard_user(tg_handler, tg_id)
    if err is not None:
        return err
    from bot.core import user_strategy_store
    from bot.core.strategy_gate import backtest_gates, describe_gates, not_run_live
    from bot.skills.skill_registry import RunStrategySkill
    try:
        entry = user_strategy_store.get_entry(tg_id)
    except user_strategy_store.StoreUnreadable:
        # Not `selected: null`: that reads as "no strategy armed", and nobody
        # read the file to say so. The confirm path refuses meanwhile.
        return web.json_response(
            {"error": "strategy_store_unreadable",
             "detail": user_strategy_store.UNREAD_SENTENCE}, status=503)
    selected = entry if isinstance(entry, str) else None
    presets = []
    for key in sorted(RunStrategySkill.PRESETS):
        cfg = RunStrategySkill.PRESETS[key]
        confirm, scan = describe_gates(cfg)
        presets.append({
            "key": key, "slug": key.replace(" ", "-"),
            "label": cfg.get("label", key), "icon": cfg.get("icon", ""),
            "desc": cfg.get("desc", ""),
            "confirm_gates": confirm, "scan_gates": scan,
            "backtest_gates": backtest_gates(cfg),
            "armable": not not_run_live(cfg),
        })
    sel_cfg = RunStrategySkill.PRESETS.get(selected) if selected else None
    if isinstance(entry, dict):
        # A community snapshot: report WHEN it was taken, so the UI can say
        # plainly that it is a copy of the rules, not a live link.
        return web.json_response({
            "selected": entry["slug"], "selected_slug": entry["slug"],
            "selected_label": entry.get("label"), "kind": "community",
            "armed_at": entry.get("armed_at"), "gates": entry.get("gates") or {},
            "presets": presets,
            "snapshot_note": ("Armed from a SNAPSHOT of this strategy's rules — "
                              "editing it on the site does not change your bot "
                              "until you arm it again."),
            "note": ("A selection is a tighten-only veto on trades YOU confirm: it can "
                     "refuse an idea that breaks its rules, it never places trades and "
                     "never touches the operator's global stance."),
        })
    return web.json_response({
        "selected": selected,
        "selected_slug": selected.replace(" ", "-") if selected else None,
        "selected_label": (sel_cfg or {}).get("label") if sel_cfg else None,
        "presets": presets,
        # The contract, stated where the UI reads it — tighten-only, veto-only.
        "note": ("A selection is a tighten-only veto on trades YOU confirm: it can "
                 "refuse an idea that breaks its rules, it never places trades and "
                 "never touches the operator's global stance."),
    })


async def handle_user_strategy_set(request: web.Request) -> web.Response:
    """POST {telegram_id, strategy} — set or clear ('' / 'off') the caller's
    strategy. Accepts key, slug or alias; a name that resolves to no real
    preset is refused, never stored. Same permission as Telegram's
    /mystrategy (trader-role) — the surfaces stay one product."""
    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()
    if not tg_id:
        return web.json_response({"error": "telegram_id required"}, status=400)
    err = _guard_user(tg_handler, tg_id, command="mystrategy")
    if err is not None:
        return err
    from bot.core import user_strategy_store
    from bot.core.strategy_gate import resolve_key
    from bot.skills.skill_registry import RunStrategySkill
    raw = str(body.get("strategy") or "").strip().lower()
    # A write refused over an unreadable file, or one that did not land, left
    # the selection where it was; answering `selected: null` or the new key
    # over either would be a claim about a file nothing changed.
    _unread = web.json_response(
        {"error": "strategy_store_unreadable",
         "detail": user_strategy_store.UNREAD_SENTENCE}, status=503)
    if raw in ("", "off", "none", "clear"):
        try:
            user_strategy_store.clear(tg_id)
        except user_strategy_store.StoreUnreadable:
            return _unread
        except OSError:
            return web.json_response({"error": "store_failed"}, status=500)
        audit(system_log, f"Web strategy cleared for {tg_id}",
              action="web_user_strategy", result="CLEARED")
        return web.json_response({"selected": None})
    # A COMMUNITY strategy arrives as a snapshot: the website validated and
    # projected its signal-checkable rules (the same rulesToGates the picks
    # feed runs) and sends them here, because the bot cannot read the web
    # database. The store re-validates — a caller's projection is never
    # trusted blindly — and the snapshot is explicitly a copy, not a link.
    if str(body.get("kind") or "").lower() == "community":
        try:
            stored = user_strategy_store.set_custom(
                tg_id, body.get("slug"), body.get("label"), body.get("gates"))
        except user_strategy_store.StoreUnreadable:
            return _unread
        if stored is None:
            return web.json_response({"error": "bad_snapshot"}, status=400)
        audit(system_log, f"Web community strategy armed for {tg_id}: {stored['slug']}",
              action="web_user_strategy", result="SET_COMMUNITY")
        return web.json_response({
            "selected": stored["slug"], "selected_slug": stored["slug"],
            "selected_label": stored["label"], "kind": "community",
            "armed_at": stored["armed_at"], "gates": stored["gates"],
            "snapshot_note": ("Armed from a SNAPSHOT of this strategy's rules — "
                              "editing it on the site does not change your bot "
                              "until you arm it again."),
        })
    key = resolve_key(raw, RunStrategySkill.PRESETS, RunStrategySkill.ALIASES)
    if key is None:
        return web.json_response({"error": "unknown_strategy"}, status=404)
    from bot.core.strategy_gate import arm_refusal
    refused = arm_refusal(key, RunStrategySkill.PRESETS[key])
    if refused:
        return web.json_response({"error": "not_run_live", "detail": refused}, status=409)
    try:
        stored = user_strategy_store.set_pref(tg_id, key, RunStrategySkill.PRESETS.keys())
    except user_strategy_store.StoreUnreadable:
        return _unread
    if stored is None:
        return web.json_response({"error": "store_failed"}, status=500)
    audit(system_log, f"Web strategy set for {tg_id}: {stored}",
          action="web_user_strategy", result="SET")
    cfg = RunStrategySkill.PRESETS[stored]
    return web.json_response({"selected": stored,
                              "selected_slug": stored.replace(" ", "-"),
                              "selected_label": cfg.get("label", stored)})


async def handle_pricing_public(request: web.Request) -> web.Response:
    """GET /gateway/public/pricing — the price list the website's /pricing
    page renders (``stars.price_list``): Pro and Elite in Telegram Stars for
    one period, what each adds here, and whether /upgrade sells it now.

    Public-safe by construction: no account and no user store is in scope.
    The ladder is read for the role a newcomer is admitted with
    (``SELF_ADMISSION_ROLE``), because the page speaks to people with no
    account yet. A list that cannot be read is a 503 naming the exception
    class, never an empty list and never a default price.
    """
    from bot.token import stars, tier_gate
    from bot.utils.user_store import SELF_ADMISSION_ROLE
    try:
        body = stars.price_list(tier_gate.plan_ladder(role=SELF_ADMISSION_ROLE))
    except Exception as exc:  # noqa: BLE001
        return web.json_response({"error": "unreadable", "detail": type(exc).__name__},
                                 status=503)
    return web.json_response(body)


async def handle_strategies_public(request: web.Request) -> web.Response:
    """GET /gateway/public/strategies — the Strategy-Agent marketplace catalogue,
    no auth. Public-safe by construction: each card is one of the real engine
    presets, describing DESIGN + regime + qualitative risk only — never a dollar
    figure and never a fabricated return. Verified performance lives on the
    honest Strategy Lab + the verifiable leaderboard."""
    from bot.core import strategy_catalog
    return web.json_response({
        "read_only": True,
        "public": True,
        "agents": strategy_catalog.catalog(),
        "note": strategy_catalog.catalogue_note(),
    })


async def handle_strategy_scan_public(request: web.Request) -> web.Response:
    """GET /gateway/public/strategy-scan?id=<slug> — one strategy's board now,
    no auth. A preset the live bot does not run, read on its markets' last
    closed 1h bars by its own rule (`strategy_scan`): market prices, the
    rule's sides and scores, and markets it could not read. Public-safe by
    construction: no account, no user store and no position is in scope, and
    nothing is placed. The board is one per preset per closed hour, so a
    spike of requests reads the venue once.
    """
    from bot.core import strategy_scan
    from bot.core.strategy_gate import resolve_key
    from bot.skills.skill_registry import RunStrategySkill
    key = resolve_key(request.query.get("id", ""), RunStrategySkill.PRESETS,
                      RunStrategySkill.ALIASES)
    if key is None or strategy_scan.scan_command(key) is None:
        return web.json_response(
            {"error": "no_scan",
             "detail": "No scan for this name: it is not a strategy, or the live "
                       "bot runs it every cycle."}, status=404)
    engine = request.app.get("engine")
    if engine is None:
        return web.json_response({"error": "engine_unavailable"}, status=503)
    try:
        board = await strategy_scan.scan(engine, key)
    except Exception as exc:  # noqa: BLE001 -- named by class, never by message
        return web.json_response({"error": "scan_failed", "detail": type(exc).__name__},
                                 status=502)
    return web.json_response({"public": True, "board": board})


# ── Public agent directory (ERC-8004 identity card) ──────────────────────────

_AGENT_ADDR_RE = re.compile(r"^0x[0-9a-f]{40}$")


async def handle_agent_card_public(request: web.Request) -> web.Response:
    """GET /gateway/public/agent/{address} — the agent's ERC-8004 identity card,
    no auth. Serves the card ALREADY embedded in the latest public-safe
    publication (the same bundle /proof serves openly), re-verified at read
    time: the returned ``verified`` flag is a fresh hash+signature check, never
    a stored claim. 404 for any address that is not the published agent —
    the directory only ever states what a sealed publication backs.

    A publication that could not be READ is a 503, never that 404: the relay
    caches a 404 and the website calls ``unknown_agent`` a measured absence,
    and nobody read the file that would say whether this agent is published."""
    addr = str(request.match_info.get("address") or "").strip().lower()
    if not _AGENT_ADDR_RE.match(addr):
        return web.json_response({"error": "invalid_address"}, status=400)
    try:
        from bot.proofofpnl.erc8004 import human_readable, verify_card
        from bot.proofofpnl.publish import get_publication_store
        pub = get_publication_store().read()
    except Exception as exc:
        system_log.warning("Public agent card: publication unreadable (%s)",
                           type(exc).__name__)
        return web.json_response({"error": "unavailable"}, status=503)
    card = ((pub or {}).get("bundle") or {}).get("identity_card")
    card_addr = str(((card or {}).get("identity") or {}).get("agent_address") or "")
    if not card or card_addr.lower() != addr:
        return web.json_response({"error": "unknown_agent"}, status=404)
    ok, problems = verify_card(card)
    return web.json_response({
        "card": card,
        "verified": bool(ok),
        "problems": problems,
        "human": human_readable(card),
        "publication": {
            "publish_hash": pub.get("publish_hash"),
            "published_at": pub.get("published_at"),
            "trust_tier": pub.get("trust_tier"),
            "reconciliation": pub.get("reconciliation"),
        },
    })


# ── Share card (privacy-safe PNG for the web share flow) ─────────────────────

_SHARE_SYMBOL_RE = re.compile(r"^[A-Z0-9]{1,15}$")


def _share_plan_card(request: web.Request, symbol: str, direction: str) -> web.Response:
    """kind=plan: the decision picture's card. target_pct (the price move to
    the take-profit) is required and finite; leverage (a multiple, 0 < x <= 200)
    and at (an ISO instant) are optional and either parse or are a 400."""
    try:
        target_pct = float(request.query.get("target_pct") or "")
    except (TypeError, ValueError):
        return web.json_response({"error": "bad_target"}, status=400)
    if not math.isfinite(target_pct):
        return web.json_response({"error": "bad_target"}, status=400)
    data: dict = {"symbol": symbol, "direction": direction,
                  "target_pct": max(-100000.0, min(100000.0, target_pct))}
    raw_lev = (request.query.get("leverage") or "").strip()
    if raw_lev:
        try:
            lev = float(raw_lev)
        except ValueError:
            return web.json_response({"error": "bad_leverage"}, status=400)
        if not math.isfinite(lev) or lev <= 0 or lev > 200:
            return web.json_response({"error": "bad_leverage"}, status=400)
        data["leverage"] = lev
    raw_at = (request.query.get("at") or "").strip()
    if raw_at:
        try:
            dt = datetime.fromisoformat(raw_at.replace("Z", "+00:00"))
        except ValueError:
            return web.json_response({"error": "bad_time"}, status=400)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        data["at"] = dt.astimezone(timezone.utc).isoformat()
    try:
        from bot.formatters.signal_card import render_plan_card
        png = render_plan_card(data)
    except Exception:
        png = b""
    if not png:
        return web.json_response({"error": "render_unavailable"}, status=503)
    return web.Response(body=png, content_type="image/png",
                        headers={"Cache-Control": "public, max-age=300"})


async def handle_share_card(request: web.Request) -> web.Response:
    """GET /gateway/share-card?symbol=&direction=&pnl_pct=[&opened_at=&closed_at=&book=] — PNG bytes.

    The card is a pure function of public inputs (symbol, direction, PnL
    percent, and optionally the open and close instants and which book);
    no account, user store, or dollar figure is ever in scope on
    this path, which is exactly why it is safe to render on request. Inputs are
    clamped hard because they are caller-supplied. This is the gateway's only
    binary (non-JSON) response; callers must not route it through JSON relays.
    """
    symbol = (request.query.get("symbol") or "").upper().strip()
    direction = (request.query.get("direction") or "").upper().strip()
    if not _SHARE_SYMBOL_RE.match(symbol) or direction not in ("LONG", "SHORT"):
        return web.json_response({"error": "invalid"}, status=400)
    if (request.query.get("kind") or "").strip().lower() == "plan":
        return _share_plan_card(request, symbol, direction)
    try:
        pnl_pct = float(request.query.get("pnl_pct") or "")
    except (TypeError, ValueError):
        return web.json_response({"error": "bad_pnl"}, status=400)
    if not math.isfinite(pnl_pct):
        return web.json_response({"error": "bad_pnl"}, status=400)
    pnl_pct = max(-100000.0, min(100000.0, pnl_pct))
    # Optional: when the trade was opened and closed, and which book. Each is
    # caller-supplied and either parses or is a 400; a card never carries a
    # date or a book it was not given.
    extra: dict = {}
    for key in ("opened_at", "closed_at"):
        raw = (request.query.get(key) or "").strip()
        if not raw:
            continue
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return web.json_response({"error": "bad_time"}, status=400)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        extra[key] = dt.astimezone(timezone.utc).isoformat()
    book = (request.query.get("book") or "").strip().lower()
    if book:
        if book not in ("paper", "live"):
            return web.json_response({"error": "bad_book"}, status=400)
        extra["book"] = book
    try:
        from bot.formatters.signal_card import render_share_card
        png = render_share_card(
            {"symbol": symbol, "direction": direction, "pnl_pct": pnl_pct, **extra})
    except Exception:
        png = b""
    if not png:
        return web.json_response({"error": "render_unavailable"}, status=503)
    return web.Response(body=png, content_type="image/png",
                        headers={"Cache-Control": "public, max-age=300"})


# ── Idle-Asset Yield Optimizer (read-only recommendation) ────────────────────
#
# One brain, one language: the optimizer lives in Python (bot.core.idle_yield);
# the web POSTs the caller's idle holdings and gets back the best cross-source
# rate per asset — non-custodial (Lido/Aave, live) preferred honestly over a
# marginally-higher custodial CEX Earn rate. Recommendation-only: this endpoint
# never moves a cent (there is no execution code here at all).

_NONCUSTODIAL_CACHE: dict = {"at": 0.0, "options": []}
_NONCUSTODIAL_TTL_SEC = 900.0        # 15 min — DeFi rates move slowly


def _noncustodial_options_cached() -> list:
    """Live non-custodial options with a 15-min in-process cache. Honest-empty
    on a fetch failure (never a stale-forever or fabricated rate)."""
    now = time.monotonic()
    if now - _NONCUSTODIAL_CACHE["at"] < _NONCUSTODIAL_TTL_SEC and _NONCUSTODIAL_CACHE["options"]:
        return _NONCUSTODIAL_CACHE["options"]
    try:
        from bot.core.idle_yield_feeds import fetch_noncustodial_options
        opts = fetch_noncustodial_options()
    except Exception as exc:
        system_log.debug("Idle-yield non-custodial fetch failed: %s", exc)
        opts = []
    if opts:                              # only cache a good result
        _NONCUSTODIAL_CACHE["at"] = now
        _NONCUSTODIAL_CACHE["options"] = opts
    return opts


def _sanitize_holdings(raw: object) -> list:
    """Accept only well-shaped {asset, usd_value} rows from the client; drop
    everything else. The optimizer is pure, but this keeps a malformed body
    from reaching it."""
    out = []
    if not isinstance(raw, list):
        return out
    for h in raw[:200]:                   # bound the work
        if not isinstance(h, dict):
            continue
        asset = str(h.get("asset") or "").upper().strip()[:20]
        try:
            usd = float(h.get("usd_value"))
        except (TypeError, ValueError):
            continue
        if not asset or not (usd == usd) or usd <= 0 or usd in (float("inf"), float("-inf")):
            continue
        row = {"asset": asset, "usd_value": usd}
        if h.get("location"):
            row["location"] = str(h.get("location"))[:40]
        out.append(row)
    return out


async def handle_idle_yield(request: web.Request) -> web.Response:
    """POST /gateway/idleyield — best cross-source rate per idle asset.

    Body: ``{telegram_id, holdings:[{asset,usd_value,location?}], prefer_noncustodial?}``.
    Builds options from LIVE non-custodial feeds (Lido/Aave via DefiLlama) and
    runs the pure optimizer. Read-only; nothing is moved.
    """
    import asyncio

    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()
    err = _guard_user(tg_handler, tg_id)
    if err is not None:
        return err

    holdings = _sanitize_holdings(body.get("holdings"))
    prefer_nc = body.get("prefer_noncustodial")
    prefer_nc = True if prefer_nc is None else bool(prefer_nc)
    if not holdings:
        return web.json_response({"read_only": True, "recommendations": [],
                                  "total_idle_usd": 0.0, "total_deployable_usd": 0.0,
                                  "total_est_year_usd": 0.0, "unmatched": [],
                                  "note": "No idle assets supplied."})
    try:
        options = await asyncio.to_thread(_noncustodial_options_cached)
        from bot.core.idle_yield import optimize
        report = optimize(holdings, options, prefer_noncustodial=prefer_nc)
    except Exception as exc:
        audit(system_log, f"Idle-yield optimize failed for {tg_id}: {exc}",
              action="web_idleyield", result="ERROR")
        return web.json_response({"read_only": True, "error": "idleyield_unavailable"})
    report["read_only"] = True
    report["sources"] = {"noncustodial": len(options)}
    report["updated_at"] = datetime.now(timezone.utc).isoformat()
    return web.json_response(report)


# ── Authority Envelope authoring (per-user, SELF-SERVE) ──────────────────────
#
# A user describes, in plain words, what their agent may do — "only majors, max
# $500 a trade, $2k a day, only on Bitget" — and this compiles it to a hashed,
# tighten-only Authority Envelope bound to THEIR id. An enforce-mode envelope is
# the custody precondition the web live gate requires. Every step is
# deterministic + fail-open (a hiccup never binds a looser envelope than typed);
# apply RECOMPILES from the text bot-side (never trusts a client blob).

_AUTHORITY_TEXT_MAX = 600


def _compile_user_envelope(text: str, mode: str = "shadow"):
    """NL → compiled, clamped Authority Envelope for a self-serve user."""
    from bot.guardian.authority_nl import compile_nl_envelope
    from bot.guardian.authority import compile_envelope
    try:
        from bot.core.venues import valid_venue_ids
        universe = list(valid_venue_ids())
    except Exception:
        universe = None
    parsed = compile_nl_envelope(text)
    spec = dict(parsed["spec"])
    spec["mode"] = mode if mode in ("off", "shadow", "enforce") else "shadow"
    spec.setdefault("label", "My trading authority")
    env = compile_envelope(spec, venue_universe=universe)
    return env, parsed


def _authority_unreadable(action: str, tg_id: str) -> web.Response:
    """The answer for an authority store that could not be read: nothing was
    changed and nothing reads as bound. A 503 and a sentence, never the
    "no envelope" answer, which is a claim about a file nobody read."""
    from bot.guardian.user_authority_store import UNREAD_SENTENCE
    audit(system_log, "Authority store could not be read — nothing changed",
          action=action, result="UNREADABLE", data={"user": tg_id})
    return web.json_response({"ok": False, "error": "authority_store_unreadable",
                              "detail": UNREAD_SENTENCE}, status=503)


def _held_in_memory(store, tg_id: str, *, envelope_id=None, mode=None,
                    revoked=None) -> bool:
    """Did a store write that returned False leave its change IN MEMORY?

    `UserAuthorityStore`'s writers return False both for "nothing to change"
    and for "changed in memory, and the write did not land". Only the second
    is a change that will be undone on restart, and only the store's current
    reading can tell them apart. Unreadable reads False — the caller then
    answers with its ordinary refusal rather than claiming a change."""
    try:
        held = store.get(tg_id)
    except Exception:
        return False
    if not held:
        return False
    if envelope_id is not None and held.get("envelope_id") != envelope_id:
        return False
    if mode is not None and str(held.get("mode", "")).lower() != mode:
        return False
    if revoked is not None and bool(held.get("revoked")) != revoked:
        return False
    return True


async def handle_authority_preview(request: web.Request) -> web.Response:
    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()
    err = _guard_user(tg_handler, tg_id)
    if err is not None:
        return err
    text = str(body.get("text") or "").strip()[:_AUTHORITY_TEXT_MAX]
    if not text:
        return web.json_response({"error": "text required"}, status=400)
    try:
        from bot.guardian.authority import human_readable
        env, parsed = _compile_user_envelope(text, "shadow")
        return web.json_response({
            "ok": True, "human_readable": human_readable(env),
            "matched": parsed["matched"], "pending": parsed["pending"],
            "unmatched": parsed["unmatched"], "envelope_id": env.get("envelope_id"),
            "warnings": env.get("warnings", []),
        })
    except Exception as exc:
        system_log.debug("Authority preview failed: %s", exc)
        return web.json_response({"error": "compile_failed"}, status=500)


async def handle_authority_apply(request: web.Request) -> web.Response:
    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()
    err = _guard_user(tg_handler, tg_id)
    if err is not None:
        return err
    text = str(body.get("text") or "").strip()[:_AUTHORITY_TEXT_MAX]
    mode = str(body.get("mode") or "shadow").lower()
    if mode not in ("off", "shadow", "enforce"):
        mode = "shadow"
    if not text:
        return web.json_response({"error": "text required"}, status=400)
    try:
        from bot.guardian.authority import human_readable
        from bot.guardian.user_authority_store import StoreUnreadable, get_user_authority_store
        env, parsed = _compile_user_envelope(text, mode)
        if parsed["unmatched"]:
            return web.json_response(
                {"ok": False, "error": "no_rules",
                 "detail": "I couldn't turn that into any limits. Try phrasings "
                           "like “only majors”, “max $500 per trade”, “$2000 a "
                           "day”, “only on bitget”."}, status=400)
        _astore = get_user_authority_store()
        try:
            bound = _astore.bind(tg_id, env)
        except StoreUnreadable:
            return _authority_unreadable("web_authority_apply", tg_id)
        if not bound and _held_in_memory(_astore, tg_id,
                                         envelope_id=env.get("envelope_id")):
            audit(system_log, f"User bound authority envelope ({mode}) "
                  f"{env.get('envelope_id')} IN MEMORY ONLY",
                  action="web_authority_apply", result="NOT_PERSISTED",
                  data={"user": tg_id})
            return web.json_response(
                {"ok": False, "error": "not_persisted", "persisted": False,
                 "mode": mode, "envelope_id": env.get("envelope_id"),
                 "detail": "Saved in memory only — not persisted; the previous "
                           "authority comes back on restart."}, status=500)
        audit(system_log, f"User bound authority envelope ({mode}) {env.get('envelope_id')}",
              action="web_authority_apply", result=mode, data={"user": tg_id})
        return web.json_response({"ok": bound, "mode": mode,
                                  "human_readable": human_readable(env),
                                  "envelope_id": env.get("envelope_id")})
    except Exception as exc:
        system_log.debug("Authority apply failed: %s", exc)
        return web.json_response({"error": "apply_failed"}, status=500)


async def handle_authority_mode(request: web.Request) -> web.Response:
    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()
    err = _guard_user(tg_handler, tg_id)
    if err is not None:
        return err
    mode = str(body.get("mode") or "").lower()
    if mode not in ("off", "shadow", "enforce"):
        return web.json_response({"error": "bad_mode"}, status=400)
    from bot.guardian.user_authority_store import StoreUnreadable, get_user_authority_store
    _astore = get_user_authority_store()
    try:
        ok = _astore.set_mode(tg_id, mode)
    except StoreUnreadable:
        return _authority_unreadable("web_authority_mode", tg_id)
    if not ok:
        if _held_in_memory(_astore, tg_id, mode=mode):
            audit(system_log, f"User set authority mode {mode} IN MEMORY ONLY",
                  action="web_authority_mode", result="NOT_PERSISTED",
                  data={"user": tg_id})
            return web.json_response(
                {"ok": False, "error": "not_persisted", "persisted": False,
                 "mode": mode,
                 "detail": f"Mode set to {mode} in memory only — not persisted; "
                           "it reverts on restart."}, status=500)
        return web.json_response({"error": "no_envelope"}, status=404)
    audit(system_log, f"User set authority mode {mode}", action="web_authority_mode",
          result=mode, data={"user": tg_id})
    return web.json_response({"ok": True, "mode": mode})


async def handle_authority_status(request: web.Request) -> web.Response:
    tg_handler = request.app["tg_handler"]
    tg_id = str(request.query.get("telegram_id") or "").strip()
    err = _guard_user(tg_handler, tg_id)
    if err is not None:
        return err
    from bot.guardian.user_authority_store import StoreUnreadable, get_user_authority_store
    from bot.guardian.authority import human_readable
    store = get_user_authority_store()
    try:
        env = store.get(tg_id)
        mode = store.mode(tg_id)
    except StoreUnreadable:
        # Not "bound: false": that is a claim about the file, and nobody read
        # it. The panel's error state and the readiness axis's "not yet
        # observed" are both reached from a non-200.
        return _authority_unreadable("web_authority_status", tg_id)
    dec = _web_live_decision(request.app, tg_handler, tg_id)
    return web.json_response({
        "bound": env is not None,
        "mode": mode,
        "human_readable": human_readable(env) if env else "",
        "envelope_id": (env or {}).get("envelope_id", ""),
        "live_ready": dec.allowed,
        "live_checklist": dec.checklist,
        "live_reason": dec.reason,
    })


async def handle_authority_revoke(request: web.Request) -> web.Response:
    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()
    err = _guard_user(tg_handler, tg_id)
    if err is not None:
        return err
    from bot.guardian.user_authority_store import StoreUnreadable, get_user_authority_store
    _astore = get_user_authority_store()
    try:
        revoked = _astore.revoke(tg_id)
    except StoreUnreadable:
        return _authority_unreadable("web_authority_revoke", tg_id)
    if not revoked and _held_in_memory(_astore, tg_id, revoked=True):
        # The kill-switch's one unforgivable answer is "revoked" over a write
        # that did not land: this process stays revoked, and the next restart
        # reads the file and comes back ENFORCING. Say that, as a failure.
        audit(system_log, "User revoked authority envelope IN MEMORY ONLY",
              action="web_authority_revoke", result="NOT_PERSISTED",
              data={"user": tg_id})
        return web.json_response(
            {"ok": False, "revoked": True, "persisted": False,
             "error": "not_persisted",
             "detail": "Revoked in memory only — not persisted; it will come "
                       "back on restart. Revoke again once the store is "
                       "writable."}, status=500)
    audit(system_log, "User revoked authority envelope", action="web_authority_revoke",
          result=str(bool(revoked)), data={"user": tg_id})
    return web.json_response({"ok": True, "revoked": bool(revoked),
                              "persisted": bool(revoked)})


# ── Intent Compiler authoring (OPERATOR only) ────────────────────────────────
#
# Web parity for the Telegram /policy compile→preview→confirm→bind loop. These
# mutate a GLOBAL engine control, so every handler re-verifies the caller is the
# operator/admin BOT-SIDE (_is_admin_id) — the Express layer's plan==='admin'
# check is defense-in-depth, not the authority (the web proposes; the bot
# decides, exactly like the stance control). Preview never writes; apply
# RECOMPILES from the text bot-side (never trusts a client-sent policy blob) and
# is the only path that binds. Every step is deterministic + fail-open.

_POLICY_TEXT_MAX = 600
_POLICY_NO_RULES_NOTE = (
    "I couldn't turn that into any rules. Try phrasings like "
    "“max 5% per trade”, “only majors”, “no shorts”, "
    "“min confidence 70%”, “stop if down 8%”.")


def _compile_policy_preview(engine, text: str) -> dict:
    """Compile NL → a previewable, clamped policy WITHOUT binding it. Pure read."""
    from bot.guardian import intent_policy as ip
    parsed = ip.compile_nl(text)
    if not parsed.get("rules"):
        return {"ok": True, "rules": [], "human_readable": "", "note": _POLICY_NO_RULES_NOTE}
    policy = ip.compile_policy({
        "mode": "shadow", "source_text": text, "label": "Operator policy",
        "rules": parsed["rules"],
    }, engine._intent_engine_caps())
    return {
        "ok": True,
        "human_readable": ip.human_readable(policy),
        "rules": policy.get("rules", []),
        "warnings": policy.get("warnings", []),
        # compile_nl's own notes. It raises one when a clause was AMBIGUOUS and
        # therefore yielded no rule — "only trade btc not eth" sets no symbol
        # restriction rather than one that permits ETH — and a refusal nobody
        # is shown is the silent half of the defect it replaced.
        "notes": [n for n in (parsed.get("matched") or []) if str(n).startswith("note:")],
        "policy_id": policy.get("policy_id", ""),
    }


def _compile_and_bind_policy(engine, text: str, mode: str) -> dict:
    """Recompile from the TEXT (authoritative, never a client blob) with the
    chosen mode and bind it. The SOLE web path that writes a policy."""
    from bot.guardian import intent_policy as ip
    parsed = ip.compile_nl(text)
    if not parsed.get("rules"):
        return {"ok": False, "error": "no_rules"}
    policy = ip.compile_policy({
        "mode": mode, "source_text": text, "label": "Operator policy",
        "rules": parsed["rules"],
    }, engine._intent_engine_caps())
    bound = engine.write_intent_policy(policy)
    return {"ok": True, "mode": mode, "bound": bound is not None,
            "summary": engine._intent_policy_summary()}


async def _policy_op_guard(request):
    """Return (engine, tg_id, body) for an operator caller, or (None, None, err)."""
    engine = request.app["engine"]
    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()
    if not tg_id or not _is_admin_id(tg_handler, tg_id):
        return None, None, web.json_response({"error": "operator_only"}, status=403)
    return engine, tg_id, body


async def handle_policy_preview(request: web.Request) -> web.Response:
    engine, tg_id, body = await _policy_op_guard(request)
    if engine is None:
        return body
    text = str(body.get("text") or "").strip()[:_POLICY_TEXT_MAX]
    if not text:
        return web.json_response({"error": "text required"}, status=400)
    try:
        return web.json_response(_compile_policy_preview(engine, text))
    except Exception as exc:
        system_log.debug("Web policy preview failed: %s", exc)
        return web.json_response({"error": "compile_failed"}, status=500)


async def handle_policy_apply(request: web.Request) -> web.Response:
    engine, tg_id, body = await _policy_op_guard(request)
    if engine is None:
        return body
    text = str(body.get("text") or "").strip()[:_POLICY_TEXT_MAX]
    mode = str(body.get("mode") or "shadow").lower()
    if mode not in ("shadow", "enforce"):
        mode = "shadow"
    if not text:
        return web.json_response({"error": "text required"}, status=400)
    try:
        result = _compile_and_bind_policy(engine, text, mode)
        if not result.get("ok"):
            return web.json_response(result, status=400)
        audit(system_log, f"Web operator bound intent policy ({mode})",
              action="web_policy_apply", result=mode)
        return web.json_response(result)
    except Exception as exc:
        system_log.debug("Web policy apply failed: %s", exc)
        return web.json_response({"error": "apply_failed"}, status=500)


async def handle_policy_mode(request: web.Request) -> web.Response:
    engine, tg_id, body = await _policy_op_guard(request)
    if engine is None:
        return body
    mode = str(body.get("mode") or "").lower()
    if mode not in ("off", "shadow", "enforce"):
        return web.json_response({"error": "bad_mode"}, status=400)
    try:
        engine.set_intent_policy_mode(mode)
    except FileNotFoundError:
        return web.json_response({"error": "no_policy"}, status=404)
    except Exception as exc:
        system_log.debug("Web policy mode failed: %s", exc)
        return web.json_response({"error": "mode_failed"}, status=500)
    audit(system_log, f"Web operator set intent policy mode {mode}",
          action="web_policy_mode", result=mode)
    return web.json_response({"ok": True, "mode": mode,
                             "summary": engine._intent_policy_summary()})


async def handle_policy_clear(request: web.Request) -> web.Response:
    engine, tg_id, body = await _policy_op_guard(request)
    if engine is None:
        return body
    # THREE OUTCOMES, and the browser was already built for all three.
    # dashboard.js renders removed:true as "Policy cleared.", removed:false as
    # "No policy was set.", and !ok as "Clear failed." This handler swallowed
    # the exception, left `removed` at its initialiser and answered
    # `ok: True, removed: False` — so a clear that THREW told the operator
    # there had been no policy, while the policy stayed bound and stayed
    # enforcing. The consumer was ready and the producer never sent the third
    # state.
    try:
        removed = bool(engine.clear_intent_policy())
    except Exception as exc:
        system_log.debug("Web policy clear failed: %s", exc)
        audit(system_log, "Web operator intent-policy clear FAILED",
              action="web_policy_clear", result="ERROR")
        return web.json_response(
            {"ok": False, "removed": None,
             # Class name only: this reaches an operator surface.
             "error": type(exc).__name__,
             "detail": "The policy could not be cleared. It may still be "
                       "bound and still enforcing."},
            status=500)
    audit(system_log, "Web operator cleared intent policy",
          action="web_policy_clear", result=str(removed))
    return web.json_response({"ok": True, "removed": removed})


# ── Admin page: the operator's settings (OPERATOR only) ──────────────────────
#
# The website's Admin page reads and writes the bot's operator settings through
# these two handlers and nothing else. Both re-check BOT-SIDE that the caller
# is an admin (`_policy_op_guard`); the website's plan check is a second lock,
# not the authority. A write goes through `settings_registry.apply`/`reset`,
# the path every Telegram door takes, so a change made on the page is bounded,
# saved and recorded exactly as one made on Telegram is. Live trading and the
# venue are refused by name (`settings_registry.LOCKED`), whatever the page
# sends.

async def handle_admin_settings(request: web.Request) -> web.Response:
    engine, tg_id, body = await _policy_op_guard(request)
    if engine is None:
        refusal: web.Response = body
        return refusal
    from bot.core import settings_registry
    try:
        return web.json_response(settings_registry.snapshot(engine))
    except Exception as exc:
        system_log.warning("Admin settings read failed: %s", type(exc).__name__)
        return web.json_response({"error": "read_failed",
                                  "detail": type(exc).__name__}, status=500)


#: What the website door refuses by name, whatever a request asks: live
#: trading is granted from Telegram only (`/grant_live`), and so is the
#: operator's role (`/approve <id> admin`).
_MEMBER_TELEGRAM_ONLY = {
    "grant_live": "Live trading is granted from Telegram only (/grant_live).",
    "grant_admin": "The admin role is granted from Telegram only (/approve <id> admin).",
}
_MEMBER_ACTIONS = ("approve", "revoke", "set_tier", "revoke_live")
_ROSTER_SHOWN = 500


def _member_refusal_text(res) -> str:
    """One sentence for a refused change, from the same words Telegram prints
    (`bot/utils/i18n.py`), as plain text: the page shows it with textContent."""
    from bot.core import member_admin
    from bot.utils.i18n import t
    if res.error == member_admin.ROLE_TELEGRAM_ONLY:
        return "The admin role is granted from Telegram only (/approve <id> admin)."
    if res.error == member_admin.ADMIN_TELEGRAM_ONLY:
        return ("This account holds the admin role or tier, so it is changed from "
                "Telegram only (/approve, /set_tier, /revoke).")
    if res.error == member_admin.TIER_TELEGRAM_ONLY:
        return ("The admin tier makes an account the website's operator, so it is "
                "set from Telegram only (/set_tier).")
    if res.error == "invalid_role":
        # Telegram's sentence lists the admin role as valid; from here it is not.
        return (f"Invalid role: {(res.params or {}).get('role', '')}. The website "
                f"grants {', '.join(member_admin.ROLES_WEB)}.")
    params = {k: (", ".join(v) if isinstance(v, list) else v)
              for k, v in (res.params or {}).items()}
    try:
        text = t(res.error, "en", **params)
    except Exception:  # noqa: BLE001
        text = res.error
    return re.sub(r"<[^>]+>", "", str(text or res.error)).strip()


async def handle_admin_members(request: web.Request) -> web.Response:
    """The admin page's member roster and the recent member changes. Each part
    that could not be read is None with the class of what went wrong, so one
    dead source does not blank the other."""
    engine, tg_id, body = await _policy_op_guard(request)
    if engine is None:
        refusal: web.Response = body
        return refusal
    from bot.core import member_admin
    from bot.utils.user_store import TIERS
    tg_handler = request.app["tg_handler"]
    out: dict = {"members": None, "members_total": None, "members_error": None,
                 "changes": None, "changes_error": None,
                 "web_roles": list(member_admin.ROLES_WEB),
                 "web_tiers": [x for x in TIERS if x != "admin"],
                 "telegram_only": dict(_MEMBER_TELEGRAM_ONLY),
                 "you": tg_id,
                 # The caveat /users prints: an empty start is a roster of
                 # who has messaged since. None when the store does not say.
                 "store_started_empty": getattr(tg_handler.users, "started_empty", None)}
    try:
        rows = member_admin.roster(tg_handler.users, tg_handler._can_trade_live)
        # The newest few hundred, and how many there are: a cut list is said
        # to be one, never shown as the whole roster.
        out["members"], out["members_total"] = rows[:_ROSTER_SHOWN], len(rows)
    except Exception as exc:  # noqa: BLE001
        out["members_error"] = type(exc).__name__
    out["changes"], out["changes_error"] = member_admin.recent_changes(30)
    return web.json_response(out)


async def handle_admin_members_act(request: web.Request) -> web.Response:
    """One change to one member from the admin page, through the same write
    path as the Telegram command for it (`bot/core/member_admin.py`), as the
    website door: it cannot grant live trading or the admin role or tier."""
    engine, tg_id, body = await _policy_op_guard(request)
    if engine is None:
        refusal: web.Response = body
        return refusal
    from bot.core import member_admin
    action = str(body.get("action") or "").strip()
    if action in _MEMBER_TELEGRAM_ONLY:
        return web.json_response({"ok": False, "error": "telegram_only",
                                  "detail": _MEMBER_TELEGRAM_ONLY[action]}, status=403)
    if action not in _MEMBER_ACTIONS:
        return web.json_response({"ok": False, "error": "unknown_action",
                                  "detail": "Unknown change."}, status=400)
    tg_handler = request.app["tg_handler"]
    users = tg_handler.users
    target = str(body.get("target") or "").strip()
    kw = {"by": tg_id, "via": member_admin.WEBSITE}
    try:
        if action == "approve":
            res = member_admin.approve(users, target, body.get("role"), **kw)
        elif action == "revoke":
            res = member_admin.revoke(users, target, **kw)
        elif action == "set_tier":
            res = member_admin.set_tier(users, target, body.get("tier"), **kw)
        else:
            res = member_admin.revoke_live(users, target, **kw)
    except Exception as exc:  # noqa: BLE001
        # The write may have landed before whatever raised, so this does not
        # say "nothing changed": it says to read the member back.
        audit(system_log, f"Web member change {action} FAILED",
              action="web_member", result="ERROR")
        return web.json_response({"ok": False, "error": "change_failed",
                                  "detail": type(exc).__name__}, status=500)
    audit(system_log, f"Web member change {action} on {target}: "
          f"{'OK' if res.ok else res.error}", action="web_member",
          result="OK" if res.ok else "REFUSED")
    payload = res.as_dict()
    if not res.ok:
        payload["detail"] = _member_refusal_text(res)
        # A held write is in force and not saved: not a refusal of the change.
        return web.json_response(payload, status=200 if res.held else 400)
    bot = getattr(getattr(tg_handler, "app", None), "bot", None)
    if action == "approve":
        payload["notified"] = await member_admin.notify_approved(
            bot, users, target, str(res.params.get("role") or ""))
    elif action == "set_tier":
        payload["notified"] = await member_admin.notify_tier(
            bot, users, target, str(res.params.get("tier") or ""),
            previous=res.params.get("from"))
    return web.json_response(payload)


async def handle_admin_settings_set(request: web.Request) -> web.Response:
    engine, tg_id, body = await _policy_op_guard(request)
    if engine is None:
        refusal: web.Response = body
        return refusal
    from bot.core import settings_registry
    key = str(body.get("key") or "").strip()
    if key in settings_registry.LOCKED:
        return web.json_response({"ok": False, "error": "not_web_editable",
                                  "detail": settings_registry.LOCKED[key]},
                                 status=403)
    if body.get("reset") is not True and "value" not in body:
        return web.json_response({"ok": False, "error": "value_required",
                                  "detail": "Send a value, or reset."}, status=400)
    who = f"telegram:{tg_id}"
    try:
        if body.get("reset") is True:
            res = settings_registry.reset(key, actor=who, via="website",
                                          engine=engine)
        else:
            res = settings_registry.apply(key, body.get("value"), actor=who,
                                          via="website", engine=engine)
    except Exception as exc:
        # The write may have landed before whatever raised, so this does not
        # say "nothing changed": it says to read the value back.
        audit(system_log, f"Web operator setting {key} FAILED",
              action="web_setting", result="ERROR")
        return web.json_response(
            {"ok": False, "error": type(exc).__name__,
             "detail": "The change may or may not have been made. Reload the "
                       "page to read the value in force."}, status=500)
    if not res.get("ok"):
        return web.json_response(res, status=400)
    res["saved_sentence"] = settings_registry.saved_sentence(res)
    audit(system_log, f"Web operator changed {key}", action="web_setting",
          result=str(res.get("effect")),
          data={"key": key, "before": res.get("before"), "after": res.get("after")})
    return web.json_response(res)


# ── LLM connect (WEB-1: per-user BYOK key + admin ULTRA control) ─────────────
#
# The website is the primary surface (operator rule 2026-07-20), so the LLM
# layer must be connectable from it: any user can plug in their OWN provider
# key (Fernet-encrypted in the bot's user_settings store — the same rail
# Telegram BYOK uses), and the ADMIN can flip ULTRA routing. The operator's
# Anthropic key stays admin-only throughout — a user's own key serves only
# their own chat/analysis and never enters any shared routing table.

# Providers a user may connect from the web. Local/keyless providers (ollama,
# the self-hosted runeclaw model, custom base URLs) are operator-infrastructure
# concerns and stay off this surface.
_WEB_LLM_PROVIDERS = ("openai", "anthropic", "gemini", "groq", "mistral",
                      "deepseek", "together", "openrouter", "alibaba")
_MAX_LLM_KEY_LEN = 512


# Human labels for the catalogue's qualitative cost tier — so the BYOK panel
# can show a user roughly what their own key will cost BEFORE they connect it.
# Qualitative (not live prices) on purpose: honest and low-maintenance; the
# per-provider `notes` carry the concrete $/MTok figures for those who want them.
_LLM_COST_LABEL = {
    "zero": "free (self-hosted)",
    "very_low": "very low cost",
    "low": "low cost",
    "medium": "mid cost",
    "high": "premium",
    "variable": "varies by model",
}
_LLM_SPEED_LABEL = {
    "very_fast": "very fast",
    "fast": "fast",
    "medium": "medium",
    "variable": "varies",
}


def _llm_provider_rows() -> list[dict]:
    from bot.llm.provider import PROVIDER_CATALOG, LLMProvider
    rows = []
    for name in _WEB_LLM_PROVIDERS:
        cat = PROVIDER_CATALOG.get(LLMProvider(name), {})
        cost = cat.get("cost", "")
        speed = cat.get("speed", "")
        rows.append({
            "id": name,
            "default_model": cat.get("default_model", ""),
            "free_tier": bool(cat.get("free_tier")),
            "get_key_url": cat.get("get_key_url") or "",
            "notes": cat.get("notes", ""),
            "cost": cost,
            "cost_label": _LLM_COST_LABEL.get(cost, ""),
            "speed": speed,
            "speed_label": _LLM_SPEED_LABEL.get(speed, ""),
        })
    return rows


def _llm_fingerprint(key: str) -> str:
    """Same safe-display format as LLMConfig.key_fingerprint — never the key."""
    import hashlib
    if not key:
        return ""
    return f"{key[:6]}...{hashlib.sha256(key.encode()).hexdigest()[:8]}"


async def handle_tier(request: web.Request) -> web.Response:
    """GET /gateway/tier?telegram_id=... — the caller's tier and what each
    tier includes here: the two readings `/tier` renders in Telegram
    (`tier_gate.tier_reading`, `tier_gate.plan_ladder`).

    The website's plan card listed benefits from a hand-written table in
    dashboard.js ("Higher live caps", "Live trading eligibility", "Early
    access") that nothing granted; it renders this instead, so the site and
    the bot cannot describe two different tiers. No wallet, no stake amount:
    the tier each reading names, and the reason a stake earns none.
    """
    tg_handler = request.app["tg_handler"]
    tg_id = str(request.query.get("telegram_id") or "").strip()
    denied: Optional[web.Response] = _guard_user(tg_handler, tg_id)
    if denied is not None:
        return denied
    from bot.token import tier_gate
    reading = tier_gate.tier_reading(tg_handler.users, tg_id)
    return web.json_response({
        "reading": {k: reading.get(k) for k in (
            "tier", "granted", "granted_known", "granted_readable",
            "stake", "stake_reason")},
        "ladder": tier_gate.plan_ladder(tg_handler.users, tg_id),
    })


async def handle_tier_check(request: web.Request) -> web.Response:
    """GET /gateway/tier/check?telegram_id=...&feature=... — whether this
    member may use one feature on the ladder: ``tier_gate.check_user``, the
    reading every door here asks, for a door that is the website's.

    The website's alert store asks it for ``custom_alerts`` before it arms a
    new alert (``tier_gate.WEBSITE_GATED``), so Telegram /price_alert and the
    dashboard panel, which both write there, are one door. Answers
    ``{"allowed", "reason", "tier", "tier_name"}``: the reason is the gate's
    own (``insufficient`` and ``tier_unreadable`` are different sentences),
    and the tier is the one the feature needs here, so the website names it
    rather than assuming Pro. A feature the ladder does not name is a 400,
    never an allow: ``check_user`` answers ``(True, 'ok')`` for any name it
    does not know, and a misspelt feature must not read as free.
    """
    tg_handler = request.app["tg_handler"]
    tg_id = str(request.query.get("telegram_id") or "").strip()
    from bot.token import tier_gate
    feature = tier_gate.feature_for(str(request.query.get("feature") or "").strip())
    if feature not in tier_gate.FEATURE_COMMANDS and feature not in tier_gate.FEATURE_MIN_TIER:
        return web.json_response({"error": "unknown_feature"}, status=400)
    denied: Optional[web.Response] = _guard_user(tg_handler, tg_id)
    if denied is not None:
        return denied
    allowed, reason = tier_gate.check_user(tg_handler.users, tg_id, feature)
    need = tier_gate.FEATURE_MIN_TIER.get(feature)
    return web.json_response({
        "allowed": bool(allowed), "reason": str(reason), "tier": need,
        "tier_name": tier_gate.TIER_NAMES.get(need, need) if need else None,
    })


#: A member key the website's Stripe Checkout may name: a Telegram id or a
#: website-only member (`web:<id>`), the two ids `lib/identity.js` resolves.
_TELEGRAM_ID_RE = re.compile(r"^-?[0-9]{1,20}$")


def _billing_member(raw) -> Optional[str]:
    member = str(raw or "").strip()
    return member if (_TELEGRAM_ID_RE.match(member) or _is_web_id(member)) else None


async def handle_stripe_eligible(request: web.Request) -> web.Response:
    """GET /gateway/billing/stripe/eligible?member=... — whether the website
    may open a Checkout for a monthly Pro subscription for this member
    (``UserStore.stripe_checkout_refusal``): ``{"eligible", "reason"}``.

    Asked by the website's ``POST /api/billing/checkout`` for the signed-in
    member, behind the shared secret. Admission is the same as every member
    route (``_guard_user``), so a website-only member is provisioned here and
    has a record for the subscription's events to land on.
    """
    tg_handler = request.app["tg_handler"]
    member = _billing_member(request.query.get("member"))
    if member is None:
        return web.json_response({"error": "invalid_member"}, status=400)
    denied: Optional[web.Response] = _guard_user(tg_handler, member)
    if denied is not None:
        return denied
    why = tg_handler.users.stripe_checkout_refusal(member)
    return web.json_response({"eligible": why is None, "reason": why})


async def handle_stripe_sync(request: web.Request) -> web.Response:
    """POST /gateway/billing/stripe/sync — what one verified Stripe event says
    of a member's Pro subscription (``UserStore.apply_stripe_sync``).

    Sent by the website's webhook (app/routes/billing.js) after it has checked
    Stripe's signature, behind the shared secret. Body: ``member`` (the key
    the website's Checkout wrote on the subscription; an event naming none is
    not ours and never sent), ``event_id``, ``created``, ``subscription``,
    ``customer``, ``status``, ``until``, ``renews``.

    The member is authorised as on every member route here (``_guard_user``:
    admitted, authorised, within its rate), after it is found: never a member
    created here, since the record was made when the Checkout was opened.

    200 for an event recorded (applied, a duplicate, or stale), so the
    website answers Stripe 2xx and Stripe stops retrying. 400 for a body that
    is not an event, 404 for no such member, 403 for a member the guard no
    longer authorises, 409 for a second subscription while one holds Pro
    (recorded, not applied: the operator refunds it). Any other failure is a
    503 naming the class, which the website passes on to Stripe as a 5xx so
    Stripe delivers the event again.
    """
    tg_handler = request.app["tg_handler"]
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return web.json_response({"ok": False, "reason": "bad_event"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"ok": False, "reason": "bad_event"}, status=400)
    member = _billing_member(body.get("member"))
    if member is None:
        return web.json_response({"ok": False, "reason": "bad_member"}, status=400)
    try:
        known = tg_handler.users.get(member) is not None
    except Exception as exc:  # noqa: BLE001
        return web.json_response({"ok": False, "reason": "unreadable",
                                  "detail": type(exc).__name__}, status=503)
    if not known:
        return web.json_response({"ok": False, "reason": "no_member"}, status=404)
    denied: Optional[web.Response] = _guard_user(tg_handler, member)
    if denied is not None:
        return denied
    try:
        got = tg_handler.users.apply_stripe_sync(
            member, event_id=body.get("event_id"), created=body.get("created"),
            subscription=body.get("subscription"), customer=body.get("customer"),
            status=body.get("status"), until=body.get("until"),
            renews=body.get("renews") is True)
    except Exception as exc:  # noqa: BLE001
        return web.json_response({"ok": False, "reason": "unreadable",
                                  "detail": type(exc).__name__}, status=503)
    status = {"bad_event": 400, "no_member": 404, "other_subscription": 409}.get(
        str(got.get("reason")), 200)
    return web.json_response(got, status=status)


async def handle_llm_status(request: web.Request) -> web.Response:
    """GET /gateway/llm?telegram_id=... — the caller's LLM connection status.
    Never returns the key itself — only a fingerprint."""
    tg_handler = request.app["tg_handler"]
    tg_id = str(request.query.get("telegram_id") or "").strip()
    err = _guard_user(tg_handler, tg_id)
    if err is not None:
        return err
    from bot.db.models import get_user_settings, settings_user_id
    connected, provider, fingerprint = False, "", ""
    key_status = "none"
    uid = settings_user_id(tg_id)
    if uid is not None:
        try:
            s = get_user_settings(uid)
            key = (s.llm_api_key or "").strip()
            if key:
                connected = True
                provider = s.llm_provider
                fingerprint = _llm_fingerprint(key)
                key_status = "ok"
            else:
                # NOT-CONNECTED HAS TWO CAUSES AND THEY NEED DIFFERENT ACTIONS.
                # A stored key that will not decrypt used to arrive here as the
                # ciphertext itself: non-empty, so connected:True with a
                # fingerprint of the ciphertext, while every call 401s. It is
                # dropped upstream now, which makes this branch "no key" — and
                # "you never set one" is different advice from "the one you set
                # can no longer be read", so the raw column is asked which.
                if getattr(s, "llm_key_status", "") == "unreadable":
                    key_status = "unreadable"
                    provider = s.llm_provider
        except Exception as exc:
            system_log.debug("LLM status read failed for %s: %s", tg_id, exc)
    from bot.llm.provider import is_ultra_mode
    resp = {
        "connected": connected,
        # "none" | "ok" | "unreadable". `connected` alone cannot say that a key
        # IS stored and cannot be read, which is the one state where re-entering
        # it is the fix and waiting is not.
        "key_status": key_status,
        "detail": ("A key is stored but could not be decrypted — re-enter it."
                   if key_status == "unreadable" else ""),
        "provider": provider,
        "fingerprint": fingerprint,
        "per_user_enabled": bool(getattr(CONFIG.analyzer,
                                         "per_user_llm_enabled", False)),
        "providers": _llm_provider_rows(),
        "is_admin": _is_admin_id(tg_handler, tg_id),
    }
    if resp["is_admin"]:
        resp["ultra"] = is_ultra_mode()
    return web.json_response(resp)


async def handle_llm_set(request: web.Request) -> web.Response:
    """POST /gateway/llm — connect the caller's OWN LLM key.
    Body: {telegram_id, provider, api_key}. The key goes straight into the
    bot's Fernet-encrypted user_settings store; it is never logged and never
    echoed back (only a fingerprint)."""
    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()
    provider_str = str(body.get("provider") or "").strip().lower()
    api_key = str(body.get("api_key") or "").strip()
    err = _guard_user(tg_handler, tg_id)
    if err is not None:
        return err
    if provider_str not in _WEB_LLM_PROVIDERS:
        return web.json_response(
            {"error": "bad_provider",
             "detail": f"provider must be one of: {', '.join(_WEB_LLM_PROVIDERS)}"},
            status=400)
    if not api_key or len(api_key) > _MAX_LLM_KEY_LEN:
        return web.json_response({"error": "bad_key",
                                  "detail": "api_key required (<=512 chars)"},
                                 status=400)
    from bot.llm.provider import BYOKManager, LLMProvider
    provider = LLMProvider(provider_str)
    if not BYOKManager._validate_key_format(provider, api_key):
        return web.json_response(
            {"error": "bad_key_format",
             "detail": "That key looks malformed — check for extra spaces or "
                       "line breaks from copy/paste, and that it's the full key."},
            status=400)
    from bot.db.models import (IdentityCollision, ensure_settings_parent,
                               get_user_settings,
                               save_user_settings, settings_user_id)
    uid = settings_user_id(tg_id)
    if uid is None:
        return web.json_response({"error": "bad_identity"}, status=400)
    try:
        ensure_settings_parent(uid)
    except IdentityCollision:
        # RC-2026-026: the users row at this id holds a bot-native account, so
        # writing this identity's settings into it would hand one person
        # another's. A coarse reason code, per the /readyz precedent -- the
        # driver message names the other account's id and must not reach a
        # caller.
        system_log.error("identity collision writing settings for %s", tg_id)
        return web.json_response({"error": "identity_conflict"}, status=409)
    s = get_user_settings(uid)
    s.llm_provider = provider_str
    s.llm_api_key = api_key
    save_user_settings(s)
    fingerprint = _llm_fingerprint(api_key)
    audit(system_log, f"Web LLM key connected: {tg_id} -> {provider_str}",
          action="web_llm_connect", result="OK",
          data={"user": tg_id, "provider": provider_str,
                "fingerprint": fingerprint})
    return web.json_response({"connected": True, "provider": provider_str,
                              "fingerprint": fingerprint})


async def handle_llm_clear(request: web.Request) -> web.Response:
    """POST /gateway/llm/clear — disconnect the caller's own LLM key."""
    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()
    err = _guard_user(tg_handler, tg_id)
    if err is not None:
        return err
    from bot.db.models import (IdentityCollision, ensure_settings_parent,
                               get_user_settings,
                               save_user_settings, settings_user_id)
    uid = settings_user_id(tg_id)
    if uid is None:
        return web.json_response({"error": "bad_identity"}, status=400)
    try:
        ensure_settings_parent(uid)
    except IdentityCollision:
        # RC-2026-026: the users row at this id holds a bot-native account, so
        # writing this identity's settings into it would hand one person
        # another's. A coarse reason code, per the /readyz precedent -- the
        # driver message names the other account's id and must not reach a
        # caller.
        system_log.error("identity collision writing settings for %s", tg_id)
        return web.json_response({"error": "identity_conflict"}, status=409)
    s = get_user_settings(uid)
    s.llm_api_key = ""
    save_user_settings(s)
    audit(system_log, f"Web LLM key cleared: {tg_id}",
          action="web_llm_connect", result="CLEARED", data={"user": tg_id})
    return web.json_response({"connected": False})


def _purge_audit_payload(stores: dict) -> dict:
    """Per-store verdicts in a shape the audit redactor cannot eat.

    RC-2026-019. `audit()` runs `_redact_dict` over `data`, and
    `_SENSITIVE_KEY_RE` (bot/utils/logger.py:35) matches `token`, `credential`
    and friends by KEY. Reporting the verdicts as `{"link_tokens": "deleted",
    "exchange_credentials": "deleted"}` logged two of the seven as
    `***REDACTED***` -- the store's outcome erased from the record that IS the
    legal artifact for an erasure request. The values were never secret; the
    key names merely looked like it.

    A list of {"store": name, "result": verdict} carries the same facts under
    keys the redactor has no opinion about. Pinned by a test that redacts a
    real payload and asserts nothing was eaten.
    """
    return {"count": len(stores),
            "verdicts": [{"store": k, "result": v} for k, v in sorted(stores.items())]}


async def handle_account_purge(request: web.Request) -> web.Response:
    """POST /gateway/account/purge — erase everything the BOT holds for a user.

    THE WEB CANNOT DELETE AN ACCOUNT ON ITS OWN, AND THAT IS THE WHOLE POINT.
    A user's exchange API keys live in this process's encrypted vault, not in
    the web database. Their agent profile, their user record and their language
    preference live here too. Deleting the MySQL rows and reporting success
    would leave the bot holding the credentials that move real money, under a
    message telling the person their account was removed. That is the worst
    version of this repo's central defect: a confident report of a state that
    is not true.

    REPORTS PER STORE, NEVER A BLANKET OK. Each store answers separately and
    each answer is returned, because "deleted" and "there was nothing to
    delete" and "this store raised" are three different facts and the caller
    must be able to tell them apart. The web half refuses to proceed unless
    every store it asked about came back resolved — see the DELETE route in
    app/auth.js, which aborts rather than half-deleting.

    An exception in any single store is caught and reported as `error` for that
    store rather than failing the whole request: the caller needs to know
    exactly which one did not clear, and a 500 here would say only "something".
    """
    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()

    err = _guard_user(tg_handler, tg_id)
    if err is not None:
        return err

    result: dict = {}

    # Credentials first: this is the one that matters most if the rest fails.
    try:
        from bot.core.exchange_credentials import get_credential_store
        result["exchange_credentials"] = (
            "deleted" if get_credential_store().delete(tg_id) else "none")
    except Exception as exc:                      # pragma: no cover - defensive
        system_log.warning("purge: credentials failed for %s: %s", tg_id, exc)
        result["exchange_credentials"] = "error"

    try:
        result["agent_profile"] = (
            "deleted" if _profile_store.clear(tg_id) else "none")
    except Exception as exc:                      # pragma: no cover - defensive
        system_log.warning("purge: profile failed for %s: %s", tg_id, exc)
        result["agent_profile"] = "error"

    # The OBSERVED half. `agent_profile` above is what the user typed; this is
    # what the agent watched them do, and a purge that deletes the first and
    # keeps the second has not forgotten them — it has kept the record they
    # never wrote. Added in the same commit that started recording it, because
    # a store that outlives its delete path for even one release is a store
    # somebody's deletion silently missed.
    try:
        from bot.core import user_memory_store as _memory_store
        result["agent_memory"] = (
            "deleted" if _memory_store.clear(tg_id) else "none")
    except Exception as exc:                      # pragma: no cover - defensive
        system_log.warning("purge: memory failed for %s: %s", tg_id, exc)
        result["agent_memory"] = "error"

    # The CONVERSATION. Every turn on both surfaces — what they asked, what
    # the tools read back, the rolling summary, the "last discussed" recall —
    # lives in `tg_handler.conversations`, replayed from an append-only JSONL
    # on every boot. It is a CLASS in bot/nlp, so the module sweep in
    # tests/test_account_purge.py could not see it, and `clear_user` had no
    # caller outside a test: a purged account's whole chat history came back
    # with the next restart. A handler with no store is a store that could
    # not be asked, never an empty one.
    try:
        _convs = getattr(tg_handler, "conversations", None)
        if _convs is None:
            result["conversation_memory"] = "error"
        else:
            result["conversation_memory"] = (
                "deleted" if _convs.clear_user(tg_id) else "none")
    except Exception as exc:                      # pragma: no cover - defensive
        system_log.warning("purge: conversation failed for %s: %s", tg_id, exc)
        result["conversation_memory"] = "error"

    # The AUTHORITY ENVELOPE — what this person authorised the bot to do with
    # their money, compiled and bound per user and read by the web live gate
    # at trade time (`_web_envelope_enforcing`, same key). Found by the same
    # widened sweep. A binding that outlives the account is this docstring's
    # own worst case one store over: a Telegram id is stable, and an ENFORCE
    # envelope left behind would be waiting for whoever links that id next.
    try:
        from bot.guardian.user_authority_store import get_user_authority_store
        _astore = get_user_authority_store()
        # "none" is a claim that nothing was bound. A binding cleared in memory
        # whose write did not land comes back on restart, so it is an error,
        # never "deleted" and never "none".
        _had = _astore.get(tg_id) is not None
        if _astore.clear(tg_id):
            result["live_authority"] = "deleted"
        elif _had:
            system_log.warning("purge: authority cleared in memory only for %s — "
                               "the write did not land", tg_id)
            result["live_authority"] = "error"
        else:
            result["live_authority"] = "none"
    except Exception as exc:                      # pragma: no cover - defensive
        system_log.warning("purge: authority failed for %s: %s", tg_id, exc)
        result["live_authority"] = "error"

    # Two more per-user preference stores, found by the enumeration in
    # tests/test_account_purge.py rather than by anybody remembering them. The
    # purge named three stores and five existed: a pinned leverage and a pinned
    # strategy are settings a person chose, and a deletion that leaves them
    # behind is a deletion that did not happen. Neither holds a secret, which
    # is exactly why neither was near the credential path that gets audited.
    try:
        from bot.core import user_leverage_store as _leverage_store
        result["leverage_preference"] = (
            "deleted" if _leverage_store.clear(tg_id) else "none")
    except Exception as exc:                      # pragma: no cover - defensive
        system_log.warning("purge: leverage failed for %s: %s", tg_id, exc)
        result["leverage_preference"] = "error"

    try:
        from bot.core import user_strategy_store as _strategy_store
        result["strategy_preference"] = (
            "deleted" if _strategy_store.clear(tg_id) else "none")
    except Exception as exc:                      # pragma: no cover - defensive
        system_log.warning("purge: strategy failed for %s: %s", tg_id, exc)
        result["strategy_preference"] = "error"

    try:
        # `.users`, not `.user_store`. TelegramHandler binds the store as
        # `self.users` (bot/skills/telegram_handler.py:846) and every other
        # call site in this file reads it that way (_is_admin_id, _guard_user,
        # _web_skill_denied). The probe here named an attribute that has never
        # existed, so it resolved to None on every real request and reported
        # `error` — a deletion the user asked for, never attempted, and
        # reported as a partial failure rather than as not-run.
        store = getattr(tg_handler, "users", None)
        if store is None:
            result["user_record"] = "error"
        else:
            result["user_record"] = "deleted" if store.forget(tg_id) else "none"
    except Exception as exc:                      # pragma: no cover - defensive
        system_log.warning("purge: user record failed for %s: %s", tg_id, exc)
        result["user_record"] = "error"

    # The bot's OWN SQLite. RC-2026-019: this database was not reached at all,
    # so a purge answered `purged: true` having changed zero rows in seven
    # tables holding llm_api_key, the news key, the trade history and the
    # user's own pasted notes.
    from bot.db.models import purge_user_data, settings_user_id
    _uid = settings_user_id(tg_id)
    if _uid is None:
        # Not mappable to a settings key -- and that is a fact about the
        # request, not an empty database. It must not read as "nothing here".
        result["bot_database"] = "error"
    else:
        try:
            for _table, _verdict in purge_user_data(_uid).items():
                result[f"db_{_table}"] = _verdict
        except Exception as exc:                      # pragma: no cover
            system_log.warning("purge: bot database failed for %s: %s", tg_id, exc)
            result["bot_database"] = "error"

    # The Telegram link, keyed by the caller's OWN authenticated chat id rather
    # than by a resolved user id. `user_telegram.chat_id` is TEXT UNIQUE, so
    # this cannot reach another person's row even when the id spaces collide --
    # it is the safest key in this handler, and it is the correct partial
    # answer in the comingled case: the link goes, the disputed account stays.
    try:
        from bot.db.models import get_db as _get_db
        with _get_db() as _db:
            _cur = _db.execute(
                "DELETE FROM user_telegram WHERE chat_id = ?", (str(tg_id),))
            result["db_telegram_link"] = "deleted" if _cur.rowcount > 0 else "none"
    except Exception as exc:                          # pragma: no cover
        system_log.warning("purge: telegram link failed for %s: %s", tg_id, exc)
        result["db_telegram_link"] = "error"

    ok = all(v in ("deleted", "none") for v in result.values())
    audit(system_log, f"Account purge requested: {tg_id}",
          action="account_purge", result="OK" if ok else "PARTIAL",
          data={"user": tg_id, "stores": _purge_audit_payload(result)})
    # 409, not 500: the request was well-formed and was partly carried out.
    # The caller must not read this as "retry the whole thing blindly", and
    # must not read it as success either.
    return web.json_response({"purged": ok, "stores": result},
                             status=200 if ok else 409)


async def handle_news_key_save(request: web.Request) -> web.Response:
    """POST /gateway/news/key — connect the caller's own BYON news-provider key
    (NEWS-2). Body: {telegram_id, provider, api_key}. The key is validated for
    format, stored ENCRYPTED, and never echoed back (F-15)."""
    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()
    provider = str(body.get("provider") or "").strip().lower()
    api_key = str(body.get("api_key") or "").strip()
    err = _guard_user(tg_handler, tg_id)
    if err is not None:
        return err
    from bot.core import news_byon
    if not news_byon.validate_provider(provider):
        return web.json_response(
            {"error": "bad_provider",
             "detail": "provider must be one of: "
                       + ", ".join(p["id"] for p in news_byon.providers())}, status=400)
    if not news_byon.validate_key(provider, api_key):
        return web.json_response(
            {"error": "bad_key",
             "detail": "That key looks malformed — check for stray spaces or "
                       "line breaks from copy/paste, and that it's the full key."},
            status=400)
    from bot.db.models import (IdentityCollision, ensure_settings_parent,
                               save_user_news_key,
                               settings_user_id)
    uid = settings_user_id(tg_id)
    if uid is None:
        return web.json_response({"error": "bad_identity"}, status=400)
    try:
        ensure_settings_parent(uid)
    except IdentityCollision:
        # RC-2026-026: the users row at this id holds a bot-native account, so
        # writing this identity's settings into it would hand one person
        # another's. A coarse reason code, per the /readyz precedent -- the
        # driver message names the other account's id and must not reach a
        # caller.
        system_log.error("identity collision writing settings for %s", tg_id)
        return web.json_response({"error": "identity_conflict"}, status=409)
    save_user_news_key(uid, provider, api_key)
    audit(system_log, f"BYON news key connected: {tg_id} -> {provider}",
          action="news_byon_connect", result="OK",
          data={"user": tg_id, "provider": provider,
                "fingerprint": news_byon.key_fingerprint(api_key)})
    return web.json_response({"connected": True, "provider": provider,
                             "fingerprint": news_byon.key_fingerprint(api_key)})


async def handle_news_key_clear(request: web.Request) -> web.Response:
    """POST /gateway/news/key/clear — disconnect the caller's BYON news key."""
    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()
    err = _guard_user(tg_handler, tg_id)
    if err is not None:
        return err
    from bot.db.models import clear_user_news_key, settings_user_id
    uid = settings_user_id(tg_id)
    if uid is None:
        return web.json_response({"error": "bad_identity"}, status=400)
    clear_user_news_key(uid)
    audit(system_log, f"BYON news key cleared: {tg_id}",
          action="news_byon_connect", result="CLEARED", data={"user": tg_id})
    return web.json_response({"connected": False})


async def handle_news_key_status(request: web.Request) -> web.Response:
    """GET /gateway/news/key/status?telegram_id= — whether a BYON key is set,
    which provider, and the masked fingerprint. NEVER returns the key."""
    tg_handler = request.app["tg_handler"]
    tg_id = str(request.query.get("telegram_id") or "").strip()
    err = _guard_user(tg_handler, tg_id)
    if err is not None:
        return err
    from bot.core import news_byon
    from bot.db.models import get_user_news_key, settings_user_id
    uid = settings_user_id(tg_id)
    provider, key = ("", "")
    if uid is not None:
        provider, key = get_user_news_key(uid)
    return web.json_response({
        "connected": bool(provider and key),
        "provider": provider or None,
        "fingerprint": news_byon.key_fingerprint(key) if key else None,
        "providers": news_byon.providers(),
    })


# ── NEWS-3: personal ingest (share-to-agent) ────────────────────────────────
# Text the caller CHOSE to share with THEIR OWN agent. PRIVATE per user: every
# handler is _guard_user-gated and scoped by the caller's mapped id, so nobody
# can read or delete another user's notes. §4: the platform never fetches this
# (user-supplied only — no paywalled-scraping path), and it never lands on a
# public / community surface. Never redistributed.

def _ingest_preview(body: str, n: int = 160) -> str:
    b = " ".join(str(body or "").split())
    return (b[:n] + "…") if len(b) > n else b


async def handle_ingest_add(request: web.Request) -> web.Response:
    """POST /gateway/ingest — save a note the caller shares with their agent.
    Body: {telegram_id, title?, body, source?}. Private + encrypted at rest."""
    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()
    err = _guard_user(tg_handler, tg_id)
    if err is not None:
        return err
    text = str(body.get("body") or "").strip()
    if not text:
        return web.json_response({"error": "empty", "detail": "Nothing to save."},
                                 status=400)
    from bot.db.models import (IdentityCollision, add_user_ingest_note,
                               ensure_settings_parent, settings_user_id)
    uid = settings_user_id(tg_id)
    if uid is None:
        return web.json_response({"error": "bad_identity"}, status=400)
    try:
        ensure_settings_parent(uid)
    except IdentityCollision:
        # RC-2026-026: the users row at this id holds a bot-native account, so
        # writing this identity's settings into it would hand one person
        # another's. A coarse reason code, per the /readyz precedent -- the
        # driver message names the other account's id and must not reach a
        # caller.
        system_log.error("identity collision writing settings for %s", tg_id)
        return web.json_response({"error": "identity_conflict"}, status=409)
    note_id = add_user_ingest_note(uid, str(body.get("title") or ""), text,
                                   str(body.get("source") or ""))
    if note_id is None:
        return web.json_response({"error": "empty"}, status=400)
    # F-15: never log the shared content — only that a note was saved.
    audit(system_log, f"Personal ingest note saved: {tg_id}",
          action="ingest_add", result="OK",
          data={"user": tg_id, "note_id": note_id, "chars": len(text)})
    return web.json_response({"saved": True, "id": note_id})


async def handle_ingest_list(request: web.Request) -> web.Response:
    """GET /gateway/ingest?telegram_id= — the caller's OWN shared notes,
    newest first (id, title, source, preview, created_at). Private only."""
    tg_handler = request.app["tg_handler"]
    tg_id = str(request.query.get("telegram_id") or "").strip()
    err = _guard_user(tg_handler, tg_id)
    if err is not None:
        return err
    from bot.db.models import list_user_ingest_notes, settings_user_id
    uid = settings_user_id(tg_id)
    notes = list_user_ingest_notes(uid) if uid is not None else []
    return web.json_response({
        "read_only": True,
        "private": True,
        "notes": [{"id": n["id"], "title": n["title"], "source": n["source"],
                   "preview": _ingest_preview(n["body"]),
                   "created_at": n["created_at"]} for n in notes],
    })


async def handle_ingest_delete(request: web.Request) -> web.Response:
    """POST /gateway/ingest/delete — forget one note (or all). Body:
    {telegram_id, id?}. Scoped to the caller's own rows."""
    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()
    err = _guard_user(tg_handler, tg_id)
    if err is not None:
        return err
    from bot.db.models import (clear_user_ingest_notes,
                               delete_user_ingest_note, settings_user_id)
    uid = settings_user_id(tg_id)
    if uid is None:
        return web.json_response({"error": "bad_identity"}, status=400)
    nid = body.get("id")
    if nid in (None, "", "all"):
        removed = clear_user_ingest_notes(uid)
        return web.json_response({"cleared": True, "removed": removed})
    ok = delete_user_ingest_note(uid, int(nid) if str(nid).isdigit() else -1)
    return web.json_response({"deleted": ok})


async def handle_llm_ultra(request: web.Request) -> web.Response:
    """POST /gateway/llm/ultra — ADMIN-only ULTRA routing toggle (web mirror
    of /ultra). Body: {telegram_id, enabled}. Refreshes the analyzer's cached
    admin tier clients so the flip reaches the brain without a restart."""
    engine = request.app["engine"]
    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()
    err = _guard_user(tg_handler, tg_id)
    if err is not None:
        return err
    if not _is_admin_id(tg_handler, tg_id):
        return web.json_response({"error": "admin_only"}, status=403)
    from bot.llm.provider import (BYOK, LLMConfig, LLMProvider, is_ultra_mode,
                                  set_ultra_mode)
    env_config = LLMConfig(
        provider=(LLMProvider(CONFIG.llm.provider)
                  if CONFIG.llm.provider else LLMProvider.OPENAI),
        api_key=CONFIG.llm.api_key,
        model=CONFIG.llm.model,
        base_url=CONFIG.llm.base_url,
    )
    ok, detail = set_ultra_mode(bool(body.get("enabled")),
                                BYOK.get_active_config(env_config))
    if ok:
        analyzer = getattr(engine, "analyzer", None)
        if analyzer is not None and hasattr(analyzer, "refresh_llm_client"):
            try:
                analyzer.refresh_llm_client()
            except Exception as exc:
                system_log.warning("ULTRA toggle: analyzer refresh failed: %s", exc)
        audit(system_log,
              f"ULTRA routing {'ON' if body.get('enabled') else 'OFF'} via web",
              action="ultra", result="OK",
              data={"user": tg_id, "state": bool(body.get("enabled"))})
    return web.json_response({"ok": ok, "ultra": is_ultra_mode(),
                              "detail": detail},
                             status=200 if ok else 400)


# ── Fixed-term staking (WEB-2: operator-only, double-confirm, lock END date) ─
#
# The website is the primary surface, so the /stake fixed flow ships here
# too — under the SAME hard line as Telegram: locked staking is
# OPERATOR-only behind an explicit double-confirm that shows the lock END
# date. The second confirm is enforced SERVER-side: the execute request
# must echo the exact lock end date the UI displayed; if the screen went
# stale across midnight UTC the dates diverge and the request refuses.

async def handle_staking_fixed_options(request: web.Request) -> web.Response:
    """GET /gateway/staking/fixed?telegram_id= — live lock options (ADMIN)."""
    import asyncio
    tg_handler = request.app["tg_handler"]
    tg_id = str(request.query.get("telegram_id") or "").strip()
    err = _guard_user(tg_handler, tg_id)
    if err is not None:
        return err
    if not _is_admin_id(tg_handler, tg_id):
        return web.json_response({"error": "admin_only"}, status=403)
    client = tg_handler._yield_client()
    if client is None:
        return web.json_response({"available": False,
                                  "detail": "No operator Bitget keys configured."})
    from bot.core.yield_radar import (MIN_IDLE_USD, STAKEABLE_COINS,
                                      build_report, lock_end_date)
    report = await asyncio.to_thread(
        build_report, client, tg_handler._engine_free_usdt())
    if report.error:
        return web.json_response({"available": False, "detail": report.error})
    rows = []
    for r in report.rows:
        if (r.coin not in STAKEABLE_COINS or not r.fixed_terms
                or r.stakeable_usd < MIN_IDLE_USD):
            continue
        rows.append({
            "coin": r.coin,
            "stakeable_usd": round(r.stakeable_usd, 2),
            "terms": [{"days": int(t["days"]), "apy": t["apy"],
                       "product_id": str(t["product_id"]),
                       "lock_end": lock_end_date(t["days"])}
                      for t in r.fixed_terms[:6]],
        })
    return web.json_response({
        "available": True, "rows": rows,
        "note": ("Locked funds are NOT redeemable, tradeable, or usable as "
                 "margin until the term ends. The margin reserve stays free."),
    })


async def handle_staking_fixed_execute(request: web.Request) -> web.Response:
    """POST /gateway/staking/fixed — the SECOND confirm executes.
    Body: {telegram_id, coin, product_id, days, confirm_lock_end}."""
    import asyncio
    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()
    err = _guard_user(tg_handler, tg_id)
    if err is not None:
        return err
    if not _is_admin_id(tg_handler, tg_id):
        return web.json_response({"error": "admin_only"}, status=403)
    coin = str(body.get("coin") or "").upper().strip()
    product_id = str(body.get("product_id") or "").strip()
    try:
        days = int(body.get("days"))
    except (TypeError, ValueError):
        return web.json_response({"error": "bad_days"}, status=400)
    if not coin or not product_id or days <= 0:
        return web.json_response({"error": "bad_request"}, status=400)
    from bot.core.yield_radar import execute_stake_fixed, lock_end_date
    expected_end = lock_end_date(days)
    if str(body.get("confirm_lock_end") or "").strip() != expected_end:
        # The confirm MUST restate the lock end date the user saw. A stale
        # screen (midnight rollover) re-shows rather than silently locking
        # to a different date than the one confirmed.
        return web.json_response(
            {"error": "lock_end_mismatch", "expected_lock_end": expected_end},
            status=409)
    client = tg_handler._yield_client()
    if client is None:
        return web.json_response({"error": "no_operator_keys"}, status=503)
    res = await asyncio.to_thread(
        execute_stake_fixed, client, coin, product_id, days,
        tg_handler._engine_free_usdt())
    audit(system_log, f"Earn FIXED lock {coin} {days}d via web double-confirm",
          action="earn_action_fixed", result="OK" if res.ok else "FAIL",
          data={"user": tg_id, "coin": coin, "days": days,
                "detail": res.message})
    return web.json_response({"ok": res.ok, "detail": res.message},
                             status=200 if res.ok else 400)


# ── App factory ──────────────────────────────────────────────────────────────

async def handle_web3_execute(request: web.Request) -> web.Response:
    """WEB3-LIVE-EXEC slice 1 — admin-only, envelope-gated DRY-RUN PREVIEW of an
    on-chain action. It NEVER signs or broadcasts: it proves the full gate +
    Authority-Envelope authorization path and returns a preview (the way the
    proof-of-PnL anchor dry-run does). Signing and broadcast go through the
    separate, testnet-only signer (``handle_web3_sign``) — this handler must
    never call a signer or send a tx.

    Its notional is the CALLER's: a token swap's dollar size cannot be read here
    without pricing arbitrary tokens, so the preview authorizes the figure it
    was given and says so (``amount_basis``) rather than presenting it as a
    reading. The day's spend IS read — from the one authority ledger.

    The on-chain action is authorized as a TRANSFER: value leaving the account to
    a destination, so the envelope must have withdraw_allowed AND the destination
    (router/recipient) on its allowlist — the correct discipline for any real
    outflow, exercised here before a single wei can ever move.
    """
    import time as _time
    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()
    if not tg_id:
        return web.json_response({"error": "telegram_id required"}, status=400)
    # Admin-only in this phase.
    if not _is_admin_id(tg_handler, tg_id):
        return web.json_response({"error": "web3 execution is admin-only"}, status=403)

    from bot.web import web3_exec_gate as _gate
    network = str(body.get("network") or "sepolia")
    broadcast = bool(body.get("broadcast"))
    action_in = {
        "side": str(body.get("side") or "swap"),
        "from_token": str(body.get("from_token") or "").upper(),
        "to_token": str(body.get("to_token") or "").upper(),
        "amount_usd": body.get("amount_usd"),
        "dest": str(body.get("dest") or ""),
    }

    try:
        from bot.guardian.user_authority_store import get_user_authority_store
        _store = get_user_authority_store()
        enforcing = bool(_store.is_enforcing(tg_id))
    except Exception:
        _store, enforcing = None, False

    # 1) Preconditions (feature flag, admin, testnet-first, preview-only, envelope).
    decision = _gate.evaluate(is_admin=True, network=network,
                              envelope_enforcing=enforcing, broadcast=broadcast)
    if not decision.allowed:
        return web.json_response({"error": "web3_gate_denied", "reason": decision.reason,
                                  "checklist": decision.checklist}, status=403)

    # 2) The Authority Envelope authorizes THIS specific outflow (transfer).
    env_id = None
    try:
        from bot.guardian.authority import authorize
        env = _store.get(tg_id) if _store else None
        notional = None
        try:
            if action_in["amount_usd"] is not None:
                notional = float(action_in["amount_usd"])
        except (TypeError, ValueError):
            notional = None
        auth_action = {"kind": "transfer",
                       "asset": action_in["to_token"] or action_in["from_token"],
                       "notional_usd": notional, "dest": action_in["dest"] or None}
        _now = _time.time()
        try:
            _spent: Optional[float] = _web_live_ledger().spent(tg_id, _now)
        except Exception:
            _spent = None           # refused by name under a daily cap, never 0
        result = authorize(env, auth_action, now_ts=_now, spent_today_usd=_spent)
        if result.get("decision") != "allow":
            return web.json_response({"error": "authority_denied",
                                      "reasons": list(result.get("reasons") or ["not authorized"])},
                                     status=403)
        env_id = result.get("envelope_id")
    except Exception:
        return web.json_response({"error": "authority_check_failed"}, status=403)

    # 3) DRY-RUN PREVIEW ONLY — no signer exists and none is called here.
    net = decision.network or {}
    audit(system_log, f"Web3 exec PREVIEW (admin) {action_in['side']} on {network}",
          action="web3_exec_preview", result="OK", data={"network": network})
    # Guardian pre-trade review: record this proposed action so a human can
    # review it (and TIGHTEN the envelope) before any future signer slice acts on
    # it. Observe-only — recording never blocks or alters this preview.
    try:
        from bot.guardian.review_queue import get_review_queue
        get_review_queue().record({"user_id": tg_id, "kind": "web3_transfer",
                                    "network": network, "action": action_in,
                                    "envelope_id": env_id, "ts": _time.time()})
    except Exception:
        pass
    return web.json_response({
        "dry_run": True,
        "broadcast": False,
        "network": net.get("label"),
        "chain_id": net.get("chain_id"),
        "testnet": net.get("testnet"),
        "action": action_in,
        "envelope": {"id": env_id, "mode": (_store.mode(tg_id) if _store else "off")},
        "estimate": {"note": "no on-chain route quote or gas estimate is made for a "
                             "preview; this proves the gate + envelope path"},
        "amount_basis": ("supplied by the caller — the preview did not price the "
                         "tokens it names"),
        "note": "Preview only — RUNECLAW did not sign or broadcast anything. "
                "Native-value transfers are signed through the separate, "
                "testnet-only signer, which prices what it signs itself.",
    })


async def handle_guardian_review(request: web.Request) -> web.Response:
    """Admin-only, READ-ONLY view of the pre-trade review queue: every proposed
    high-risk action (currently the on-chain execution preview) recorded for a
    human to review before any signer slice acts on it."""
    tg_handler = request.app["tg_handler"]
    tg_id = str(request.query.get("telegram_id") or "").strip()
    if not tg_id:
        return web.json_response({"error": "telegram_id required"}, status=400)
    if not _is_admin_id(tg_handler, tg_id):
        return web.json_response({"error": "review queue is admin-only"}, status=403)
    try:
        from bot.guardian.review_queue import get_review_queue
        q = get_review_queue()
        return web.json_response({"read_only": True, "pending": q.pending_count(),
                                  "entries": q.list(limit=50)})
    except Exception:
        return web.json_response({"error": "review queue unavailable"}, status=502)


async def handle_guardian_review_tighten(request: web.Request) -> web.Response:
    """Admin-only: TIGHTEN a target user's Authority Envelope. The only mutation
    this surface exposes — and it can only make the envelope MORE restrictive
    (property-tested), never authorize or loosen. Marks the user's pending review
    entries reviewed. No signer, no broadcast — this only narrows authority."""
    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()          # the admin acting
    if not tg_id:
        return web.json_response({"error": "telegram_id required"}, status=400)
    if not _is_admin_id(tg_handler, tg_id):
        return web.json_response({"error": "tightening is admin-only"}, status=403)
    target = str(body.get("target_user") or "").strip()
    if not target:
        return web.json_response({"error": "target_user required"}, status=400)
    spec = body.get("tighten") if isinstance(body.get("tighten"), dict) else {}
    try:
        from bot.guardian.user_authority_store import StoreUnreadable, get_user_authority_store
        from bot.guardian.review_queue import tighten_envelope, get_review_queue
        store = get_user_authority_store()
        cur = store.get(target)
        if not cur:
            return web.json_response({"error": "no authority envelope bound for that user"},
                                     status=404)
        new_env = tighten_envelope(cur, spec)
        if not store.bind(target, new_env):
            # Tightened in memory, not on disk: the looser envelope comes back
            # on restart, so nothing is marked reviewed and the answer is a
            # failure that says why.
            audit(system_log, f"Guardian envelope TIGHTENED for {target} by admin "
                  f"{tg_id} IN MEMORY ONLY", action="guardian_tighten",
                  result="NOT_PERSISTED",
                  data={"target": target, "envelope_id": new_env.get("envelope_id")})
            return web.json_response(
                {"ok": False, "error": "not_persisted", "persisted": False,
                 "envelope_id": new_env.get("envelope_id"),
                 "detail": "Tightened in memory only — not persisted; the looser "
                           "envelope comes back on restart."}, status=500)
        reviewed = get_review_queue().mark_reviewed(target, note="envelope tightened")
        audit(system_log, f"Guardian envelope TIGHTENED for {target} by admin {tg_id}",
              action="guardian_tighten", result="OK",
              data={"target": target, "envelope_id": new_env.get("envelope_id")})
        return web.json_response({"ok": True, "envelope_id": new_env.get("envelope_id"),
                                  "reviewed": reviewed,
                                  "envelope": {"allowed_venues": new_env.get("allowed_venues"),
                                               "max_notional_per_trade_usd": new_env.get("max_notional_per_trade_usd"),
                                               "max_notional_daily_usd": new_env.get("max_notional_daily_usd"),
                                               "withdraw_allowed": new_env.get("withdraw_allowed"),
                                               "revoked": new_env.get("revoked")}})
    except StoreUnreadable:
        return _authority_unreadable("guardian_tighten", target)
    except Exception:
        # F-15: never leak an exception string (it can carry secrets) to the caller.
        return web.json_response({"error": "tightening failed"}, status=400)


def _release_web3_spend(ledger: "AuthoritySpendLedger | None", tg_id: str, ref: str,
                        now: float) -> Optional[bool]:
    """Take a FAILED signature's notional back off the 24h ledger.

    True: released. False: the ledger held no such row (an exact retry of a
    ref an earlier attempt still holds, or a ledger nobody could reach at
    record time -- which refused the sign before this). None: the release
    raised, and the spend stays counted for the rest of the window; said with
    the exception's CLASS, since a store's text names a path."""
    try:
        if ledger is None:
            return False
        released = bool(ledger.release(tg_id, ref, now))
    except Exception as exc:
        system_log.warning("web3 spend for a failed signature could not be released (%s); "
                           "it stays counted against the 24h cap", type(exc).__name__)
        audit(system_log, f"Web3 spend KEPT after a failed signature: {ref}",
              action="web3_spend", result="KEPT",
              data={"user": tg_id, "error": type(exc).__name__})
        return None
    audit(system_log,
          f"Web3 spend {'RELEASED' if released else 'NOT_HELD'} after a failed signature: {ref}",
          action="web3_spend", result="RELEASED" if released else "NOT_HELD",
          data={"user": tg_id})
    return released


async def handle_web3_sign(request: web.Request) -> web.Response:
    """WEB3-LIVE-EXEC slice 2 — admin-only, TESTNET-ONLY live SIGN + broadcast of
    a native-value transfer to an envelope-allowlisted destination. Gated by
    WEB3_LIVE_EXEC_ENABLED (default ON) and WEB3_LIVE_EXEC_SIGN_ENABLED
    (default OFF) — setting the feature off, or leaving signing off,
    hard-disables — and, in practice, by what only the operator
    can supply: a configured signer key, the eth-account library, and an
    enforcing envelope. Mainnet is refused here regardless of any flag. NEVER
    returns or logs the signing key; F-15 on every error path.

    THE ENVELOPE IS ASKED ABOUT WHAT IS SIGNED. The notional is computed here
    from the ``value_wei`` that goes into the transaction and a native-coin mark
    this process reads (``onchain_value``); the asset is the network's own
    coin. The wire's ``amount_usd`` and ``asset`` are IGNORED — they used to be
    what was authorized, while a different ``value_wei`` was signed — and are
    still accepted so an older client keeps working. The day's spend is read
    from the one authority ledger and this transfer is recorded into it before
    the signature is made."""
    import time as _time
    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()
    if not tg_id:
        return web.json_response({"error": "telegram_id required"}, status=400)
    if not _is_admin_id(tg_handler, tg_id):
        return web.json_response({"error": "web3 signing is admin-only"}, status=403)

    from bot.web import onchain_value as _value
    from bot.web import web3_signer as _signer
    network = str(body.get("network") or "sepolia")
    dest = str(body.get("to") or body.get("dest") or "").strip()
    try:
        from bot.guardian.user_authority_store import get_user_authority_store
        _store = get_user_authority_store()
        enforcing = bool(_store.is_enforcing(tg_id))
    except Exception:
        _store, enforcing = None, False

    # 1) Signing preconditions — testnet-only, own flag, key + library present.
    decision = _signer.evaluate_sign(is_admin=True, network=network,
                                     envelope_enforcing=enforcing)
    if not decision.allowed:
        return web.json_response({"error": "web3_sign_denied", "reason": decision.reason,
                                  "checklist": decision.checklist}, status=403)

    # 2) What is signed, read before anything is authorized. `value_wei` is
    #    REQUIRED — it used to be `int(body.get("value_wei") or 0)`, parsed only
    #    AFTER the envelope had been asked about a different number.
    try:
        value_wei = int(body["value_wei"])
        nonce = int(body.get("nonce"))
    except (KeyError, TypeError, ValueError):
        return web.json_response({"error": "value_wei and nonce are required integers"},
                                 status=400)
    if value_wei < 0:
        return web.json_response({"error": "value_wei cannot be negative"}, status=400)
    net = decision.network or {}
    chain_id = net.get("chain_id")
    native = _value.native_asset(network)
    mark: Optional[float] = None
    mark_why = ""
    if value_wei > 0:
        mark, mark_why = await _value.read_native_mark(request.app["engine"], native)
    notional = _value.notional_usd(value_wei, mark)
    if notional is None:
        # Unpriced is refused BY NAME. It is never $0: $0 clears every cap.
        return web.json_response(
            {"error": "unpriced",
             "reason": (f"{mark_why or 'this transfer could not be priced'} — its "
                        "dollar size is unknown, so the authority envelope cannot "
                        "be asked about it. Nothing was signed.")},
            status=503)

    # 3) The Authority Envelope authorizes THIS outflow — the value that is
    #    signed, in the network's own coin, against the day's recorded spend.
    now = _time.time()
    try:
        ledger = _web_live_ledger()
        spent: Optional[float] = ledger.spent(tg_id, now)
    except Exception:
        ledger, spent = None, None
    try:
        from bot.guardian.authority import authorize
        env = _store.get(tg_id) if _store else None
        result = authorize(env, {"kind": "transfer", "asset": native,
                                 "notional_usd": notional, "dest": dest or None,
                                 "value_wei": str(value_wei), "chain_id": chain_id,
                                 "network": network},
                           now_ts=now, spent_today_usd=spent)
        if result.get("decision") != "allow":
            return web.json_response({"error": "authority_denied",
                                      "reasons": list(result.get("reasons") or ["not authorized"])},
                                     status=403)
        env_id = result.get("envelope_id")
    except Exception:
        return web.json_response({"error": "authority_check_failed"}, status=403)

    # 4) Sign (audited eth-account) + broadcast to the configured testnet RPC.
    # Prefer the prepared EIP-1559 fees (from /web3/sign/prepare) when present; the
    # signer falls back to its safe defaults otherwise.
    #
    # gas is REQUIRED, never defaulted. A hardcoded 21000 here is Ethereum's
    # intrinsic floor, not every chain's — MegaETH rejects anything under 60000
    # — so a missing gas is a client bug to surface, not a number to invent.
    # The only caller already sends the prepared value.
    try:
        _sign_kw = {"gas": int(body["gas"])}
    except (KeyError, TypeError, ValueError):
        return web.json_response(
            {"error": "gas is required — run /web3/sign/prepare first"}, status=400)
    for _k, _bk in (("max_fee_wei", "max_fee_wei"), ("max_priority_wei", "max_priority_wei")):
        try:
            if body.get(_bk) is not None:
                _sign_kw[_k] = int(body.get(_bk))
        except (TypeError, ValueError):
            pass
    # Measure the ACTUAL transaction before signing it. This is the first point
    # in the flow that knows both `dest` and `value_wei`: /web3/sign/prepare runs
    # before a destination is entered, so the gas it returned is the chain's
    # intrinsic floor — exact for a transfer to an EOA, and short for a transfer
    # to a CONTRACT, whose receive/fallback runs on arrival. The two differ only
    # in what code lives at the destination, which is not knowable from a table.
    #
    # Refuse rather than silently raise the limit: the operator reviewed a
    # specific transaction, and re-preparing is one click. When the estimate is
    # unavailable (no RPC, or the endpoint refused) we proceed — build_and_sign
    # still enforces the floor — because signing offline without an RPC is a
    # supported path and must not become collateral damage.
    _est = await _signer.estimate_tx_gas(network=network,
                                         from_address=_signer.signer_address() or "",
                                         to=dest, value_wei=value_wei)
    if _est is not None and int(_sign_kw["gas"]) < int(_est):
        return web.json_response(
            {"error": "gas_below_estimate",
             "reason": "the destination needs more gas than was prepared — it is "
                       "probably a contract, not a wallet. Re-run prepare.",
             "gas_supplied": int(_sign_kw["gas"]), "gas_required": int(_est)},
            status=400)

    # The spend is recorded BEFORE the signature, keyed by what makes this
    # transaction this transaction — an exact retry dedupes, a different value
    # on the same nonce counts again. Recording on approval can only over-count
    # (the ledger's own stated bias); a spend that cannot be recorded is not
    # signed, because the next request would read a day without it.
    _ref = f"web3:{chain_id}:{nonce}:{value_wei}:{dest.lower()}"
    if notional > 0:
        try:
            if ledger is None:
                raise RuntimeError("authority ledger unavailable")
            ledger.record(tg_id, notional, now, ref=_ref)
        except Exception:
            return web.json_response(
                {"error": "spend_unrecorded",
                 "reason": "this transfer could not be recorded against the "
                           "day's spend under your authority. Nothing was signed."},
                status=503)

    signed = _signer.build_and_sign(network=network, to=dest, value_wei=value_wei,
                                    nonce=nonce, **_sign_kw)
    if not signed.get("ok"):
        # NOTHING WAS HANDED TO THE NETWORK, so the day must not count it:
        # the spend recorded above is taken back, the refused web-live
        # confirm's rule. A release that could not land keeps counting and
        # says so (KEPT, the exception's class), which errs strict. The
        # broadcast failure one step down is the other fact and keeps its
        # spend: a transaction handed to the network is neither confirmed
        # nor refused.
        released = _release_web3_spend(ledger, tg_id, _ref, now) if notional > 0 else None
        return web.json_response({"error": "sign_failed", "reason": signed.get("error"),
                                  "spend_released": released},
                                 status=400)
    bcast = await _signer.broadcast(signed["raw"], _signer.rpc_url_for(network), chain_id)

    # 5) Record to the Guardian review queue (fail-safe — never blocks the send).
    #    `amount_usd` is the bot's own reading now, beside the wei it came from.
    if value_wei == 0:
        amount_basis = "0 wei — no value moves, a measured $0"
    else:
        amount_basis = (f"value_wei × the {native} mark read by the bot"
                        + (f"; {_value.TESTNET_PRICING}" if net.get("testnet") else ""))
    try:
        from bot.guardian.review_queue import get_review_queue
        get_review_queue().record({"user_id": tg_id, "kind": "web3_sign", "network": network,
                                   "action": {"side": "transfer", "to": dest,
                                              "asset": native, "chain_id": chain_id,
                                              "value_wei": str(value_wei),
                                              "amount_usd": round(notional, 2),
                                              "mark_usd": mark,
                                              "amount_basis": amount_basis,
                                              "tx_hash": signed.get("tx_hash"),
                                              "broadcast": bool(bcast.get("ok"))},
                                   "envelope_id": env_id, "ts": _time.time()})
    except Exception:
        pass

    audit(system_log, f"Web3 SIGN (admin) testnet {network} -> {dest[:10]}",
          action="web3_sign", result="OK" if bcast.get("ok") else "SIGNED",
          data={"network": network, "chain_id": chain_id, "asset": native,
                "value_wei": str(value_wei), "notional_usd": round(notional, 2),
                "broadcast": bool(bcast.get("ok"))})
    _txh = bcast.get("tx_hash") or signed.get("tx_hash")
    from bot.web.web3_exec_gate import explorer_tx_url as _explorer_tx_url
    return web.json_response({
        "signed": True,
        "broadcast": bool(bcast.get("ok")),
        "network": net.get("label"),
        "chain_id": net.get("chain_id"),
        "testnet": net.get("testnet"),
        "from": signed.get("from"),
        "to": dest,
        "tx_hash": _txh,
        # One-click on-chain record: the block-explorer tx URL (empty when the
        # network/hash can't build a valid link).
        "explorer_url": _explorer_tx_url(network, _txh) if bcast.get("ok") else "",
        "envelope": {"id": env_id},
        "asset": native,
        "value_wei": str(value_wei),
        "notional_usd": round(notional, 2),
        "amount_basis": amount_basis,
        "note": bcast.get("error") or "Signed and broadcast to testnet. Testnet-only in "
                "this slice — mainnet signing is a separate, later, separately-gated slice.",
    })


async def handle_web3_sign_status(request: web.Request) -> web.Response:
    """WEB3-LIVE-EXEC slice 2 — admin-only, read-only signer STATUS for the web UI.
    Returns the signing flags, whether the library + key are present, the signer's
    PUBLIC address, and per-testnet RPC readiness. NEVER returns the signing key."""
    tg_handler = request.app["tg_handler"]
    tg_id = str(request.query.get("telegram_id") or "").strip()
    if not tg_id:
        return web.json_response({"error": "telegram_id required"}, status=400)
    if not _is_admin_id(tg_handler, tg_id):
        return web.json_response({"error": "web3 signing is admin-only"}, status=403)
    from bot.web import web3_signer as _signer
    try:
        from bot.guardian.user_authority_store import get_user_authority_store
        enforcing = bool(get_user_authority_store().is_enforcing(tg_id))
    except Exception:
        enforcing = False
    status = _signer.signer_status()
    status["envelope_enforcing"] = enforcing
    return web.json_response(status)


async def handle_web3_prepare(request: web.Request) -> web.Response:
    """WEB3-LIVE-EXEC slice 2 — admin-only, TESTNET-ONLY tx PREPARE: auto-fetch the
    next nonce + EIP-1559 gas fees for the signer address on a testnet, so the send
    form never needs a hand-computed nonce. Read-only RPC; never signs, never
    touches the key. Runs the same signing gate first (fail-closed)."""
    import time as _time
    tg_handler = request.app["tg_handler"]
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()
    if not tg_id:
        return web.json_response({"error": "telegram_id required"}, status=400)
    if not _is_admin_id(tg_handler, tg_id):
        return web.json_response({"error": "web3 signing is admin-only"}, status=403)

    from bot.web import web3_signer as _signer
    network = str(body.get("network") or "sepolia")
    try:
        from bot.guardian.user_authority_store import get_user_authority_store
        enforcing = bool(get_user_authority_store().is_enforcing(tg_id))
    except Exception:
        enforcing = False
    # Same fail-closed gate as the sign path — prepare is a step toward signing.
    decision = _signer.evaluate_sign(is_admin=True, network=network,
                                     envelope_enforcing=enforcing)
    if not decision.allowed:
        return web.json_response({"error": "web3_sign_denied", "reason": decision.reason,
                                  "checklist": decision.checklist}, status=403)
    addr = _signer.signer_address()
    prep = await _signer.prepare_tx(network=network, address=addr or "")
    if not prep.get("ok"):
        return web.json_response({"error": "prepare_failed", "reason": prep.get("error")},
                                 status=400)
    net = decision.network or {}
    audit(system_log, f"Web3 PREPARE (admin) testnet {network}", action="web3_prepare",
          result="OK", data={"network": network, "nonce": prep.get("nonce")})
    return web.json_response({
        "ok": True, "network": net.get("label"), "chain_id": net.get("chain_id"),
        "testnet": net.get("testnet"), "from": addr,
        "nonce": prep.get("nonce"), "gas": prep.get("gas"),
        "max_fee_wei": prep.get("max_fee_wei"),
        "max_priority_wei": prep.get("max_priority_wei"),
        "base_fee_wei": prep.get("base_fee_wei"),
        "prepared_ts": _time.time(),
    })


async def handle_health(request: web.Request) -> web.Response:
    """Liveness for the website's path to this bot. Reached only past
    `secret_middleware`, so a 200 means BOTH the route exists and the caller's
    shared secret matched.

    IT ANSWERS EXACTLY ONE QUESTION and must not grow a second. "The gateway is
    reachable and authenticated" is not "the engine is healthy" — a heuristic is
    never a verdict, and a probe that starts reporting engine state will be read
    as an all-clear for the engine the first time somebody is in a hurry. Coarse
    and fixed, for the same reason `/readyz` is: nothing here is derived from
    config, credentials or internal state, so there is nothing to leak.

    THIS ROUTE DID NOT EXIST UNTIL 2026-08-17, and two things depended on it.
    `bot/core/proactive_monitor.py` probes `PUBLIC_GATEWAY_URL + /gateway/health`
    every five minutes to page when the WEBSITE can no longer reach the bot —
    the watchdog for the 2026-07-28 tunnel outage. `scripts/cloudflared/README.md`
    documents the same URL as the way to verify a new tunnel.

    Both got a 404, because the sub-app has 56 routes and none of them was this
    one. The monitor maps any non-200/401/403 to `state="error"`, so the probe
    failed on every pass, hit GATEWAY_PROBE_ALERT_AT after two, and paged — for
    a bot that was working. A watchdog that fires constantly is not a noisy
    watchdog, it is a disabled one: the operator learns to dismiss it, and the
    real outage it exists to catch arrives looking exactly like the noise.

    The failure was invisible from inside: `secret_middleware` runs BEFORE
    routing, so the documented unauthenticated check returns 403 whether or not
    any route exists behind it. Only a probe carrying the secret could tell a
    working gateway from an empty one, and the README's verification never
    sent it.
    """
    return web.json_response({"ok": True, "service": "gateway"})


# ── Admin v2.1 trading: the website's door (bot/core/v21_trade) ─────────────
#
# Three routes, and what is NOT here matters as much as what is. The website
# can read the caller's own status, ask for a ticket and throw the kill
# switch. It cannot confirm a ticket, cancel one, close a position or release
# the switch. This gateway takes the website's word for WHO is asking (a
# request's `telegram_id`, behind the shared secret), so it does not take the
# website's word for an OK: a ticket asked for here is handed to the admin's
# own Telegram chat and the tap there is the OK (`desk.propose_from_web`).
# `tests/test_v21_trade_gateway.py` reads these handlers and fails when a
# fifth call on the desk appears.

#: The longest market text handed to the desk. A market is a few letters.
_V21_MARKET_MAX = 24


async def _v21_trade_answer(request: web.Request, tg_id: str, ask) -> web.Response:
    """Decide who may reach the admin v2.1 desk from the website, then ask it.

    A linked Telegram id only. The path's identity is the Telegram admin
    allowlist, so a ``web:`` id is refused BEFORE `_guard_user`, which would
    provision it as a paper trader on its way to refusing it. The desk asks
    the same admin rule again after this (a user-store role ``admin`` or
    ``ADMIN_TELEGRAM_IDS``, over the engine's own user store). ``ask`` is handed
    the one desk of this engine and answers with what the desk said, which
    leaves here as the card the bot would draw for it, in plain text.
    """
    from bot.core.v21_trade import cards as v21_cards
    from bot.core.v21_trade import desk as v21_desk
    tg_handler = request.app["tg_handler"]
    if not (tg_id.isascii() and tg_id.isdigit()):
        return web.json_response({"error": "telegram_link_required"}, status=403)
    err: web.Response | None = _guard_user(tg_handler, tg_id, "admin")
    if err is not None:
        return err
    if not _is_admin_id(tg_handler, tg_id):
        return web.json_response({"error": "admin_only"}, status=403)
    answer = await ask(v21_desk.desk_for(request.app["engine"]))
    # The website is handed the card's words and which kind of answer it is,
    # and nothing it could act on: no ticket id, no order id, no record.
    said = {"state": answer.get("state"), "text": v21_cards.web_text(answer)}
    if "ok_in" in answer:
        said["ok_in"] = answer["ok_in"]
    return web.json_response(said)


async def handle_v21trade_status(request: web.Request) -> web.Response:
    """GET /gateway/v21trade/status?telegram_id= — the caller's own mode,
    limits and positions on the admin v2.1 path."""
    from bot.core.v21_trade import desk as v21_desk
    tg_id = str(request.query.get("telegram_id") or "").strip()

    async def ask(held) -> dict:
        return v21_desk.status(held, tg_id)

    return await _v21_trade_answer(request, tg_id, ask)


async def handle_v21trade_ticket(request: web.Request) -> web.Response:
    """POST /gateway/v21trade/ticket — ask for a ticket.
    Body: {telegram_id, market, close}.

    Nothing is placed, and nothing this route answers with can be confirmed:
    the ticket goes to the caller's own Telegram chat and the OK is the tap
    there. `close` is a close of the caller's own position, only when it is a
    real `true`.
    """
    from bot.core.v21_trade import desk as v21_desk
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()
    market = body.get("market")
    market = market[:_V21_MARKET_MAX] if isinstance(market, str) else ""

    async def ask(held) -> dict:
        return await v21_desk.propose_from_web(held, tg_id, market,
                                               close=body.get("close") is True)

    return await _v21_trade_answer(request, tg_id, ask)


async def handle_v21trade_kill(request: web.Request) -> web.Response:
    """POST /gateway/v21trade/kill — throw the kill switch. Body: {telegram_id}.

    One way only, whatever else the body says. Releasing it is
    `/v21trade resume` in Telegram.
    """
    from bot.core.v21_trade import desk as v21_desk
    body = await _json_body(request)
    tg_id = str(body.get("telegram_id") or "").strip()

    async def ask(held) -> dict:
        return v21_desk.engage_kill(held, tg_id)

    return await _v21_trade_answer(request, tg_id, ask)


def build_gateway(engine, tg_handler) -> web.Application:
    """Build the /gateway sub-app. Caller mounts it under the dashboard app."""
    # Order matters: aiohttp runs middlewares outermost-first, so the
    # redactor must sit BEFORE the auth gate to wrap the responses the gate
    # itself returns — `{"error": "gateway_disabled", "detail": "..."}` names
    # an env var, and a refusal is outbound text like any other.
    app = web.Application(
        middlewares=[outbound_redaction_middleware, secret_middleware])
    app["engine"] = engine
    app["tg_handler"] = tg_handler
    app["proposers"] = {}
    app["paper_only"] = {}
    app.router.add_get("/health", handle_health)
    # Admin v2.1 trading: status, a ticket for Telegram, the kill switch. No
    # route here confirms, closes or releases; see the handlers.
    app.router.add_get("/v21trade/status", handle_v21trade_status)
    app.router.add_post("/v21trade/ticket", handle_v21trade_ticket)
    app.router.add_post("/v21trade/kill", handle_v21trade_kill)
    # ChartReader beta (docs/chartreader-beta.md): a picture in, a reading
    # out. 404 while CHARTREADER_BETA is off. The handler lives in its own
    # package and reads the request only, never the engine on this app.
    app.router.add_post("/chartreader/predict", handle_chartreader_predict)
    app.router.add_post("/chat", handle_chat)
    app.router.add_post("/chat/stream", handle_chat_stream)
    app.router.add_post("/chat/public", handle_public_chat)
    app.router.add_post("/chat/public/stream", handle_public_chat_stream)
    app.router.add_post("/chat/pi-coach", handle_pi_coach)
    app.router.add_post("/contract/studio", handle_contract_studio)
    app.router.add_post("/contract/compile", handle_contract_compile)
    app.router.add_post("/contract/deploy", handle_contract_deploy)
    app.router.add_post("/cross/plan", handle_cross_plan)
    app.router.add_get("/chat/history", handle_chat_history)
    app.router.add_post("/chat/record", handle_chat_record)
    # AI-4: admin-only cited web research enrichment for the coin dossier.
    app.router.add_post("/profile", handle_profile_sync)
    app.router.add_post("/account/purge", handle_account_purge)
    app.router.add_post("/research/web", handle_research_web)
    app.router.add_get("/portfolio", handle_portfolio)
    app.router.add_get("/positions", handle_positions)
    app.router.add_get("/networth", handle_networth)
    app.router.add_get("/holdings", handle_holdings)
    app.router.add_get("/sentry", handle_sentry)
    app.router.add_get("/news", handle_news)
    app.router.add_get("/proofofpnl", handle_proofofpnl)
    app.router.add_get("/public/proofofpnl", handle_proofofpnl_public)
    app.router.add_get("/public/leaderboard", handle_leaderboard_public)
    # Strategy-Agent marketplace catalogue (public, read-only, §4-safe).
    app.router.add_get("/public/strategies", handle_strategies_public)
    app.router.add_get("/public/pricing", handle_pricing_public)
    app.router.add_get("/public/strategy-scan", handle_strategy_scan_public)
    # Per-user bot strategy — the web mirror of /mystrategy (user-authed).
    app.router.add_get("/user/strategy", handle_user_strategy_get)
    app.router.add_post("/user/strategy", handle_user_strategy_set)
    app.router.add_get("/share-card", handle_share_card)
    app.router.add_get("/public/agent/{address}", handle_agent_card_public)
    app.router.add_post("/idleyield", handle_idle_yield)
    # Fixed-term staking (WEB-2): operator-only, double-confirm w/ lock end.
    app.router.add_get("/staking/fixed", handle_staking_fixed_options)
    app.router.add_post("/staking/fixed", handle_staking_fixed_execute)
    # WEB3-LIVE-EXEC slice 1: admin-only, envelope-gated on-chain PREVIEW (no
    # signer, no broadcast — the safety spine for future live signing).
    app.router.add_post("/web3/execute", handle_web3_execute)
    # WEB3-LIVE-EXEC slice 2: admin-only, TESTNET-ONLY live sign + broadcast, plus
    # the read-only signer status and the nonce/gas prepare step that drive the UI.
    app.router.add_post("/web3/sign", handle_web3_sign)
    app.router.add_get("/web3/sign/status", handle_web3_sign_status)
    app.router.add_post("/web3/sign/prepare", handle_web3_prepare)
    # Guardian pre-trade review queue: admin-only read + tighten-only mutation.
    app.router.add_get("/guardian/review", handle_guardian_review)
    app.router.add_post("/guardian/review/tighten", handle_guardian_review_tighten)
    # LLM connect (WEB-1): per-user BYOK key + admin ULTRA toggle.
    app.router.add_get("/tier", handle_tier)
    app.router.add_get("/tier/check", handle_tier_check)
    # The website's Stripe Pro subscription (app/routes/billing.js): whether a
    # Checkout may open, and what each verified webhook event says.
    app.router.add_get("/billing/stripe/eligible", handle_stripe_eligible)
    app.router.add_post("/billing/stripe/sync", handle_stripe_sync)
    app.router.add_get("/llm", handle_llm_status)
    app.router.add_post("/llm", handle_llm_set)
    app.router.add_post("/llm/clear", handle_llm_clear)
    app.router.add_post("/llm/ultra", handle_llm_ultra)
    # BYON news (NEWS-2): per-user paid news-provider key, enriches THEIR feed.
    app.router.add_post("/news/key", handle_news_key_save)
    app.router.add_post("/news/key/clear", handle_news_key_clear)
    app.router.add_get("/news/key/status", handle_news_key_status)
    # NEWS-3: personal ingest — text the user shares with THEIR own agent.
    app.router.add_post("/ingest", handle_ingest_add)
    app.router.add_get("/ingest", handle_ingest_list)
    app.router.add_post("/ingest/delete", handle_ingest_delete)
    # Authority Envelope authoring (per-user, self-serve; _guard_user-gated).
    app.router.add_post("/authority/preview", handle_authority_preview)
    app.router.add_post("/authority/apply", handle_authority_apply)
    app.router.add_post("/authority/mode", handle_authority_mode)
    app.router.add_get("/authority/status", handle_authority_status)
    app.router.add_post("/authority/revoke", handle_authority_revoke)
    app.router.add_post("/meme/swap/build", handle_meme_swap_build)
    app.router.add_post("/trade/propose", handle_trade_propose)
    app.router.add_post("/trade/stage", handle_trade_stage)
    app.router.add_post("/trade/confirm", handle_trade_confirm)
    # The caller's own practice book: its drawdown gate and the flat-only
    # re-baseline (`bot/core/practice_reset.py`).
    app.router.add_get("/paper/book", handle_paper_book)
    app.router.add_post("/paper/reset", handle_paper_reset)
    app.router.add_get("/trade/live_mode", handle_trade_live_mode)
    app.router.add_post("/trade/cancel", handle_trade_cancel)
    app.router.add_post("/trade/copilot", handle_trade_copilot)
    # Intent Compiler authoring (operator-only; _is_admin_id-gated per handler).
    app.router.add_post("/policy/preview", handle_policy_preview)
    app.router.add_post("/policy/apply", handle_policy_apply)
    app.router.add_post("/policy/mode", handle_policy_mode)
    app.router.add_post("/policy/clear", handle_policy_clear)
    app.router.add_post("/admin/settings", handle_admin_settings)
    app.router.add_post("/admin/settings/set", handle_admin_settings_set)
    app.router.add_post("/admin/members", handle_admin_members)
    app.router.add_post("/admin/members/act", handle_admin_members_act)
    return app
