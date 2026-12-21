"""The chat's runtime pieces that are not the handler.

`bot/skills/telegram_handler.py` is 15,000-plus lines, 138 commands, and the
chat brain in one file. This is the first slice out of it, chosen for what
it does NOT touch: everything here is a leaf. The per-user rate limiter, the
chain's two timing constants, the thinking phrases, the two tool rules the
system prompt carries, the Telegram edit-stream, the event fan-out and the
reply funnel (`_chat_ret`) read nothing from the handler and are read by it.

What stays behind, and why: `_llm_chat` and `_chat_tools_for` read the
handler's module globals — `CONFIG`, `llm_complete`, `create_llm_client`,
`resolve_tier_config`, `resolve_profile_note` — and eighteen test files
monkeypatch exactly those names on the handler module to plant a provider,
a budget or a tier. Move the brain and every one of those patches lands on
a namespace the brain no longer reads. So the brain stays where its seams
are, and its plumbing moved here.

The handler re-exports every name below under its original spelling; ninety
test files import from the handler, and none of them had to change. A test
pins both facts: the definitions live here, the names still resolve there.
"""
from __future__ import annotations

import html as _html
import logging
import re
import threading
import time
from collections import defaultdict

from bot.utils.i18n import chat_language_name, t
from bot.utils.logger import audit, system_log
from bot.utils.outbound import reply_safe

logger = logging.getLogger(__name__)


class RateLimiter:
    def __init__(self, max_per_minute: int = 20) -> None:
        self._limit = max_per_minute
        self._calls: dict[int, list[float]] = defaultdict(list)
        self._lock = threading.Lock()

    def allow(self, user_id: int) -> bool:
        with self._lock:
            now = time.time()
            window = [t for t in self._calls[user_id] if now - t < 60]
            self._calls[user_id] = window
            if len(window) >= self._limit:
                return False
            self._calls[user_id].append(now)
            # F-13 FIX: prune stale user entries to prevent unbounded dict growth
            if len(self._calls) > 500:
                stale = [uid for uid, ts in self._calls.items()
                         if not ts or now - ts[-1] > 300]
                for uid in stale:
                    del self._calls[uid]
            return True


# Floor on a chat attempt whose timeout has been clamped to the remaining chain
# deadline. Once less than this is left, starting one more provider buys a
# near-certain timeout: it still bills the prompt tokens, still spends the
# user's patience, and cannot plausibly return a 1024-token answer (flash-class
# p50 ~2-4s). 0.2s left is not an attempt, it is a slower way to fail. Below
# this the chain stops and SAYS it stopped.
#
# A constant rather than a second env knob deliberately: one dial per decision.
# A floor an operator can raise above the deadline is a way to configure a chain
# that never tries anything.
CHAT_MIN_ATTEMPT_SEC = 6.0

# A tool-calling attempt is one model call, then a tool, then another model
# call — so it is allowed more wall-clock than the per-attempt LLM timeout, up
# to this, and never more than what is LEFT of the chain's deadline. A constant
# for the same reason CHAT_MIN_ATTEMPT_SEC is one: a second knob that can be
# raised past the deadline is a way to configure an attempt that never ends.
CHAT_TOOL_ATTEMPT_SEC = 30.0

#: The thinking phrases, as dictionary keys: the chat's first words to a user
#: were an English literal while the answer that followed was in their
#: language. `thinking_phrase()` draws one in the caller's dictionary language.
THINKING_PHRASE_KEYS: tuple[str, ...] = tuple(f"chat_thinking_{i}" for i in range(9))


def thinking_phrase(lang: str = "en") -> str:
    """A varied "working on it" line, in the user's dictionary language."""
    import random
    return t(random.choice(THINKING_PHRASE_KEYS), lang)


def _say(lang: str, key: str, en: str) -> str:
    """The chat's own words in the user's dictionary language.

    The ENGLISH text stays at the call site, as the default — two source-scan
    suites pin these sentences to the branches that produce them (a reply
    that blames availability for an empty completion sent an operator to
    check a tunnel), and a key would hide the words from them. The
    dictionary's English entry is the same wording; a test pins that.
    """
    if lang and lang != "en":
        out = t(key, lang)
        if out and out != key:
            return out
    return en


# The tool rule in the chat system prompt, in its two states. Exactly one of
# them is in the prompt on any turn — `_llm_chat` substitutes the second for
# the first when it attaches tools — so the model is never told both that it
# cannot run a tool and that it should.
_CHAT_NO_TOOLS_RULE = (
    "- Earlier assistant turns may contain blocks like '[analyze_asset] "
    "result: ...'. Those are outputs from tools that ALREADY RAN, kept so "
    "you can refer back to them. Each carries its age ('[recorded 2 h ago "
    "— as of then, not now]'): a figure in one is as of that moment, so say "
    "when it is from rather than presenting it as current, and say a fresh "
    "reading is needed when the user asks about now. NEVER write such a "
    "block yourself. You "
    "cannot run a tool from this chat, so a '[scan_symbol] result:' or a "
    "'[PENDING] scanning...' written by you is a claim that something "
    "executed when nothing did. If a fresh scan is needed, say so in your "
    "own words.\n\n"
)
#: The boundary the LIVE prompt never stated. The public prompt has always
#: said "You canNOT place, propose, size or modify any trade"; the live one —
#: the surface with the money — said nothing, so a user typing "close my ETH"
#: reached a model with no tool that acts and no rule against narrating one.
#: The fabrication guard (`bot/nlp/fabricated_tool_calls.py`) strips the
#: `[skill] result:` block shape; a prose "Done, closed" is not that shape.
#:
#: Both doors, because a rule that names only the close door sends "buy ETH"
#: to the positions card. Each claim was read off the code: /trade renders a
#: Confirm/Cancel card and `register_manual_idea` places nothing
#: (`trading_commands._cmd_trade`); the web's trade ticket and the "Trade
#: this" button under a setup both go through /api/trade/propose -> confirm
#: (`chat.js appendSetupAction`, `dashboard.js ticketForm`); and /liveclose
#: is deliberately NOT named — admin-only, and it closes unconfirmed.
#: THE DOOR TO OPENING A TRADE, per surface. The GRAMMAR half is true of
#: both — `manual_trade.looks_like_manual_trade` is the one reading and both
#: handlers consult it before the router — and only the button half differs.
#: Written here because `_CHAT_CANNOT_ACT_RULE` above makes the same claims to
#: the MODEL, and two copies of a door are two answers the day one moves.
_TRADE_GRAMMAR = "buy SOL 71 sl 70 tp 76"
_TELEGRAM_OPEN_DOOR = (f"type it with its levels \u2014 <code>{_TRADE_GRAMMAR}</code> "
                       "(entry, stop, target) \u2014 or use <code>/trade</code>")
_WEB_OPEN_DOOR = (f"type it with its levels \u2014 <code>{_TRADE_GRAMMAR}</code> "
                  "(entry, stop, target) \u2014 or use the trade ticket, or the "
                  "<b>Trade this</b> button under a setup")


_CHAT_CANNOT_ACT_RULE = (
    "- You cannot place, modify, cancel or close trades or orders from this "
    "chat, and no tool here can. If asked to, say so and name the door. To "
    f"OPEN a trade: type it in this chat as `{_TRADE_GRAMMAR}` (entry, "
    "stop, target — Telegram or web) or use /trade in Telegram; a Confirm "
    "card appears and nothing is placed until Confirm is tapped. On the web "
    "the trade ticket and the 'Trade this' button under a setup do the "
    "same. To CLOSE a position or CANCEL a pending order: open it on the "
    "positions card and tap Close or Cancel. A stop or target on an open "
    "position cannot be changed by any command — say so plainly. Never say a "
    "trade was placed, changed, cancelled or closed unless a tool result in "
    "THIS turn says so.\n"
    "- You also cannot halt, pause, stop or resume the trading engine from "
    "this chat, and no tool here can. If asked to, say so and name the door: "
    "in Telegram, /halt halts every account at once (operator only), /pause "
    "pauses the caller's own account where per-user trading is on (/resume "
    "restarts it), /emergency_stop asks first and then halts every account "
    "and, on a live deployment only, closes every open live position, and "
    "/reset clears a halt. On the web, the Controls panel's Emergency stop "
    "and Pause act on the caller's own agent. Never say the bot was halted, "
    "paused, stopped or resumed unless a tool result in THIS turn says so.\n"
    "- You cannot stake, unstake or move funds into or out of Earn from this "
    "chat, and no tool here can. If asked to, say so and name the door: "
    "/stake and /unstake in Telegram act on the Bitget account the caller "
    "linked to the bot (admins only: for anyone else it is Blocked by your "
    "rule, because ordinary users paper trade and there is no paper Earn; "
    "an admin who linked none acts on the operator's account) and show a "
    "plan card that moves "
    "nothing until Confirm is tapped; the website's chat can say where a "
    "caller's own idle assets could earn (a recommendation, never a move). "
    "Never say funds were staked or redeemed unless a tool result in THIS "
    "turn says so.\n"
)

#: The door to a linked exchange account, per surface. A slash command told
#: to a web caller is a door painted on a wall: the web chat cannot run
#: /connect, and the dashboard has its own step — Account -> "Connect an
#: exchange" (API keys), which is also where the key state is shown.
#: Telegram and the operator's API bridge get the commands. Keyed by the
#: transport the turn arrived on (`_llm_chat`'s ``surface``), never guessed
#: from the id. ONE table for the prompt's no-account block and the stake
#: notice, and the rule above names no linking command at all: it is one
#: string every surface reads, and its first draft said "linked with
#: /connect" — the guard against exactly that shape caught it on the full
#: run, and no suite the slice had been running could have.
#:
#: TWO MORE KEYS, and they are DICTIONARY KEYS rather than sentences, because
#: what they name reaches a person in their own language, not the model:
#: ``fallback`` is what still works on that surface when no chat model
#: answered (the budget, deadline and empty-reply messages end with it), and
#: ``diagnose`` is the operator's own next step for an empty reply, or "" on a
#: surface where none can be taken. Those messages told web and public
#: visitors to use /scan, /positions and /llmstatus (admin only, and no slash
#: command runs in a web chat), and every reader that "your key and endpoint
#: are fine", a key most of them never gave.
LINK_DOOR: dict[str, dict[str, str]] = {
    "web": {"link": "the dashboard's Account > Connect an exchange step links "
                    "exchange keys",
            "state": "the dashboard's Account > API keys page shows the key "
                     "state, and re-entering the keys there replaces them",
            "linked": "on the dashboard's Account > Connect an exchange step",
            "fallback": "chat_door_words",
            "diagnose": ""},
    "telegram": {"link": "/connect links exchange keys",
                 "state": "/exchange shows the key state, and re-linking with "
                          "/connect replaces them",
                 "linked": "with /connect",
                 "fallback": "chat_door_commands",
                 "diagnose": "chat_empty_operator_note"},
    # The anonymous website visitor (`_llm_chat(public=True)`): no account, no
    # command, no read of their own until they sign in.
    "public": {"link": "signing in (free), then the dashboard's Account > "
                       "Connect an exchange step, links exchange keys",
               "state": "after signing in, the dashboard's Account > API keys "
                        "page shows the key state",
               "linked": "on the dashboard's Account > Connect an exchange "
                         "step, after signing in",
               "fallback": "chat_door_public",
               "diagnose": ""},
}


def link_door(surface: str) -> dict[str, str]:
    """The surface's own linking door. A transport the table does not name
    (the api bridge, an empty string) gets Telegram's commands, as the
    no-account block always has: the bridge is the operator's."""
    return LINK_DOOR.get(surface, LINK_DOOR["telegram"])


def fallback_door(surface: str, lang: str = "en", *, operator: bool = False) -> str:
    """What still works on this surface when no chat model answered, in the
    reader's dictionary language (`ui_lang`).

    ``operator`` adds the surface's ``diagnose`` step first, for the reader
    who can take it (the caller decides: the empty-reply message, to an
    admin). A surface with no such step adds nothing, so a web admin is not
    sent to a slash command either.
    """
    door = link_door(surface)
    out = t(door["fallback"], lang)
    if operator and door["diagnose"]:
        out = t(door["diagnose"], lang) + " " + out
    return out

def live_account_absence(user_id: str) -> str:
    """WHY the engine mapped this caller to no live account: ``"absent"``
    (never linked), ``"unreadable"`` (linked, and the stored keys will not
    decrypt — a different sentence and a different remedy; the /exchange
    lesson), ``"operator_only"`` (linked and readable, and per-user live is
    off, so this bot reads no account but the operator's) or ``"unresolved"``
    (the store could not be asked, or it says readable under per-user live
    and the engine still bound no executor).

    Never raises, and an exception here is not "absent": a status read must not
    take a card down, and it must not dress a fault as a clean bill. The chat
    prompt's block and the record cards read this ONE function, because "you
    hold nothing" is true of the first absence and a fabrication for the
    second, and two copies of that judgement are two answers.
    """
    try:
        from bot.core.exchange_credentials import get_credential_store
        state = get_credential_store().credential_state(user_id)
    except Exception:
        return "unresolved"
    if state in ("absent", "unreadable"):
        return state
    # Readable keys and still no account to view. Under per-user live that is
    # a fault ("unresolved"); with PER_USER_LIVE_ENABLED off it is the design:
    # this bot trades one live account, the operator's, and nobody else's book
    # is read (`RuneClawEngine.viewer_executor`). Telling that person "the
    # credential store could not be asked" would be a fault manufactured
    # from a setting.
    if state == "readable" and not per_user_live_on():
        return "operator_only"
    return "unresolved"


def per_user_live_on() -> bool:
    """Whether linking keys gives a person a live account of their own here
    (PER_USER_LIVE_ENABLED). Off, this bot trades one account, the operator's,
    so naming the link door to a stranger would point at a door that opens
    onto nothing they can see. Read from `bot.config` at call time."""
    from bot import config as _config
    return bool(getattr(_config.CONFIG, "per_user_live_enabled", False))


def no_live_account_line(absence: str, surface: str = "telegram") -> str:
    """One sentence for a CARD whose account could not be resolved.

    `telegram_handler._no_live_account_block` is the same reading in the shape
    a MODEL reads; this is the shape a person reads. Neither says "none" or
    "$0.00": a flat book is a measurement and no book is not. The door is the
    surface's own — a web caller is never told a slash command.
    """
    door = link_door(surface)
    if absence == "unreadable":
        return ("\U0001F512 Your exchange keys are stored but could not be decrypted, "
                "so nothing of your account could be read — not an empty account. "
                f"Re-link to fix it ({door['link']}). Nothing was measured.")
    if absence == "absent":
        return ("\U0001F512 No exchange account is linked to you, so there is no equity, "
                "P&L, win rate or trade count of yours on record here — "
                f"{door['link']}. Nothing was measured.")
    if absence == "operator_only":
        return ("\U0001F512 Your exchange keys are linked, but this bot trades one live "
                "account, the operator's, so your account's positions and record are "
                "not read here — not an empty account. Nothing was measured.")
    # Any other word — including one this function does not know — is the
    # sentence that claims least. A reading nobody recognises is not a reading
    # that somebody never linked.
    return ("\U0001F512 The credential store could not be asked, so which account "
            "to read could not be resolved — unknown, not empty. Nothing was "
            "measured.")



def practice_view_note(absence: str, surface: str = "telegram") -> str:
    """The line above a PRACTICE book shown on a LIVE bot to a caller who has
    no live account to view.

    Everyone but the operator sees their own book (`viewer_executor`), so on a
    live bot a self-admitted user's /portfolio, /positions and /risk show their
    practice book. The cards used to print the operator's account there, and
    then, for a caller with no account, only `no_live_account_line`. A person
    whose keys exist but could not be read still needs that sentence: it is the
    remedy, and the practice book below it is not their exchange account.
    """
    if absence == "absent":
        # The door only where linking gives this person an account of their
        # own to see (`per_user_live_on`).
        link = link_door(surface)["link"]
        door = f" {link[:1].upper()}{link[1:]}." if per_user_live_on() else ""
        return ("\U0001F3AF Your practice book. No live account of yours is "
                "linked here; the live account on this bot is the operator's." + door)
    return no_live_account_line(absence, surface) + " Your practice book is below."


_MENTION_EDGE = " ,:;!-\u2013\u2014\t"


def strip_bot_mention(text: str, username: str | None) -> str:
    """The message with THIS bot's @handle removed once from its start or its
    end. "@RuneClawBot halt" in a group is "halt" addressed to this bot, and
    the router's anchored rules — the whole fix for "matched inside any
    sentence" — cannot see past a handle they were never told about.

    Only this bot's handle, compared case-insensitively as Telegram does,
    and only as a whole token: "@RuneClawBotty halt" and "x@RuneClawBot"
    are left alone, and so is a mention of any OTHER bot, which is part of
    the sentence. With no handle known (the API never answered) nothing is
    stripped — the message reaches the router as typed, which is what it
    always did."""
    if not username or not text:
        return text
    handle = "@" + str(username).lstrip("@")
    s = text.strip()
    low, h = s.lower(), handle.lower()
    n = len(h)
    if low.startswith(h) and (len(s) == n or not (s[n].isalnum() or s[n] == "_")):
        return s[n:].lstrip(_MENTION_EDGE).strip()
    if low.endswith(h) and (len(s) == n or not (s[-n - 1].isalnum() or s[-n - 1] == "_")):
        return s[:-n].rstrip(_MENTION_EDGE).strip()
    return s


#: The routed ACTION intents: `intent_router` names them, neither transport
#: dispatches them, and both answer with `act_intent_notice`. A request to
#: act on a surface that cannot act meets a door and never a narrator.
ACT_INTENTS: tuple[str, ...] = ("close_position", "cancel_order", "modify_position",
                                "stake_request", "place_order")
ACT_KIND: dict[str, str] = {
    "close_position": "close", "cancel_order": "cancel", "modify_position": "modify",
    "stake_request": "stake", "place_order": "place",
}

_UNSTAKE_VERB = re.compile(r"\b(?:unstake|redeem|withdraw)\b", re.IGNORECASE)


def stake_verb(text: str) -> str:
    """Which way a staking request points — "unstake" for a redemption
    ("unstake my usdc", "redeem my earn"), "stake" for everything else — so
    the notice names the door that matches (/unstake or /stake) and the
    Telegram branch dispatches the operator's matching plan card. Read from
    the words, once, for both surfaces."""
    return "unstake" if _UNSTAKE_VERB.search(str(text or "")) else "stake"

_ACT_WORDING: dict[str, dict[str, str]] = {
    # verb phrase for the refusal, the door, and the closing claim
    "close": {"cannot": "I don't close positions from chat",
              "what": "position", "button": "Close",
              "claim": "Nothing has been closed."},
    "cancel": {"cannot": "I don't cancel orders from chat",
               "what": "order", "button": "Cancel",
               "claim": "Nothing has been cancelled."},
}


_TELEGRAM_CLOSE_DOOR = ("To CLOSE a position or CANCEL a pending order: open it on the "
                        "positions card and tap Close or Cancel.")
_WEB_CLOSE_DOOR = ("To CLOSE a position or CANCEL a pending order: that is done from "
                   "the positions card in the Telegram bot — open it there and tap "
                   "Close or Cancel; nothing in this web chat can.")


def cannot_act_rule(surface: str = "telegram") -> str:
    """`_CHAT_CANNOT_ACT_RULE` with the close/cancel door named for THIS
    surface.

    The constant says "open it on the positions card and tap Close or
    Cancel" — Telegram's door, on a page that has no such card: the web has
    the trade ticket and the 'Trade this' button (both named) and no chat
    door for closing, and `act_intent_notice` already sends a web caller to
    "the positions card in Telegram". The prompt rule and the routed notice
    now name the same door, which is the reason the notice was one function.
    Asserted rather than searched, so a reworded constant fails here instead
    of silently shipping the Telegram sentence to the web again.
    """
    if surface != "web":
        return _CHAT_CANNOT_ACT_RULE
    assert _TELEGRAM_CLOSE_DOOR in _CHAT_CANNOT_ACT_RULE, "the close door moved"
    return _CHAT_CANNOT_ACT_RULE.replace(_TELEGRAM_CLOSE_DOOR, _WEB_CLOSE_DOOR)


def act_intent_notice(kind: str, symbol: str | None = None,
                      surface: str = "telegram", *, also_asked: bool = False,
                      verb: str | None = None, setup_follows: bool = False) -> str:
    """What a routed request to act is told, on both surfaces.

    One function so the Telegram card, the web reply and the prompt rule
    above name the same door in the same words. Every notice ends by saying
    nothing acted, because a routed request that silently shows a list reads
    as "it did not understand me" — and a request to act that is answered at
    all must say whether anything acted.

    `modify` has NO door: nothing in the product changes a stop or target on
    an open position, so the notice says that rather than naming a command
    that does not exist. An unknown kind raises — a notice for an action
    nobody designed is a narration.

    `also_asked` is set when the message carried a SECOND request beside the
    action ("close my ETH and scan the market"). One card answering a message
    with two asks, and no sentence about the other, reads as though both were
    handled — the same silence the routed action itself exists to end.

    `place` is the FIFTH kind and the one whose door needs a key. Its door
    is a GRAMMAR that demands an entry, a stop and a target
    (`looks_like_manual_trade` refuses a line with no ` sl `, deliberately),
    and a caller who typed "buy eth" has none of the three — so a bare door
    would be a door they cannot open. When the message named exactly one
    asset (`intent_router.place_target`), that asset's own read follows and
    `setup_follows` adds the sentence tying the two together; the sentence is
    written only when the card really came, because a notice promising a card
    that failed is the `/vault` hint shape one turn long. When no asset was
    named — "place a limit order", a bare "long" — the notice stands alone:
    there is nothing to read a setup for, and naming an asset nobody named
    would be the invention the door exists to prevent.

    `stake` is the fourth kind and its door is not a button: /stake and
    /unstake show a plan card over the Bitget account the caller LINKED (the
    operator's, for an admin who linked none), and it moves nothing until
    Confirm is tapped — so the notice names the door (`verb` picks which),
    says whose account it is over, how it was linked (the SURFACE's own
    door, `link_door`: /connect here, the dashboard's step on the web,
    where a slash command is a door painted on a wall), what the role gate is,
    says where a caller's OWN idle assets can be read about (the website's
    idle-yield read, a recommendation and never a move), and that nothing
    was staked or redeemed. The Telegram branch follows it with the plan
    card for a caller whose role holds `stake` (admin alone, since the
    owner's rule of 8 December 2026 that ordinary users paper trade) and
    with nothing for anyone else.
    """
    rest = (" You asked for something else in the same message; that part "
            "has not been run \u2014 send it on its own and I will."
            if also_asked else "")
    if kind == "stake":
        door = "/unstake" if verb == "unstake" else "/stake"
        here = ("nothing here can" if surface == "web"
                else "nothing in this conversation can")
        where = ("in the Telegram bot" if surface == "web" else "here")
        read = ("ask here: " if surface == "web"
                else "the web app's chat has a read: ")
        linked = link_door(surface)["linked"]
        return ("I don't stake or redeem funds from chat, and " + here + ". "
                f"Staking {where} is <code>{door}</code> \u2014 a plan card over the "
                f"idle stables of the Bitget account you linked {linked} (an "
                "admin who linked none gets the operator's account), and it "
                "moves nothing until Confirm is tapped. Blocked by your rule: "
                "only admins stake, because ordinary users paper trade and "
                "there is no paper Earn. For "
                "where YOUR idle assets could earn, " + read
                + "\u201c<i>put my idle cash to work</i>\u201d \u2014 a recommendation, never a "
                f"move. Nothing has been staked or redeemed.{rest}")
    if kind == "place":
        here = ("nothing here can" if surface == "web"
                else "nothing in this conversation can")
        door = _WEB_OPEN_DOOR if surface == "web" else _TELEGRAM_OPEN_DOOR
        card = ((f" The current read on {symbol} is below \u2014 the entry, stop and "
                 "target it names are what that line takes, and its buttons place "
                 "nothing until you tap one.") if setup_follows else "")
        return ("I don't place, size or open trades from chat, and " + here + ". "
                f"To open one, {door}; a Confirm card appears and nothing is "
                f"placed until Confirm is tapped.{card} "
                f"Nothing has been placed.{rest}")
    if kind == "modify":
        where = ("are below" if surface != "web"
                 else "are on the positions card in Telegram")
        return ("I can't change a stop or target from chat, and there is no "
                "command that does: RUNECLAW manages SL/TP on the positions it "
                f"opens. Your positions and their current protection {where}. "
                f"Nothing has been changed.{rest}")
    w = _ACT_WORDING[kind]
    if surface == "web":
        what = f"your {symbol} {w['what']}" if symbol else f"a {w['what']}"
        admin = (" (an admin can also use <code>/liveclose TRADE_ID</code>)"
                 if kind == "close" else "")
        return (f"{w['cannot']}, and nothing here can. "
                f"{'Closing' if kind == 'close' else 'Cancelling'} {what} is done "
                "from the positions card in Telegram: open the "
                f"{w['what']} and tap <b>{w['button']}</b>{admin}. {w['claim']}{rest}")
    which = f"the {symbol} one" if symbol else "the one you mean"
    rows = "positions" if kind == "close" else "pending orders"
    return (f"{w['cannot']}, and nothing in this conversation can. Your {rows} "
            f"are below \u2014 open {which} and tap <b>{w['button']}</b>. "
            f"{w['claim']}{rest}")


def skill_failure_notice(skill: str) -> str:
    """What the USER is told when a tool they asked for raised.

    Both surfaces already write the honest sentence into MEMORY —
    `skill_memory.skill_failure_memory`: "[get_portfolio] FAILED — the tool
    raised an error and returned no result. Nothing was measured." — and then
    told the person "Something went wrong. Try again or use a command.", which
    names neither what was attempted nor that nothing was read. The model's
    record was more honest than the human's screen.

    Carries no detail from the exception, for the reason the memory version
    gives: a driver message can hold a URL, a host or a config value, and this
    goes straight to a user.
    """
    name = str(skill or "").strip() or "that tool"
    return (f"I could not run <b>{_html.escape(name)}</b> — it raised an error and returned "
            "nothing, so nothing was measured. Nothing about it is known from "
            "this turn; ask again and I will retry it.")


def close_intent_notice(symbol: str | None = None, surface: str = "telegram") -> str:
    """The close notice — `act_intent_notice("close", …)`, kept by name."""
    return act_intent_notice("close", symbol, surface)


#: The routed HALT intents `intent_router` names. `halt`, `emergency_stop`
#: and `pause` are routed to their guarded Telegram commands
#: (DANGEROUS_SKILLS); `halt_ambiguous` — a bare stop/kill/pause with nothing
#: named — is dispatched nowhere and answered with the door on both surfaces.
#: The web dispatches none of them and answers all four with its own doors.
HALT_INTENTS: tuple[str, ...] = ("halt", "halt_ambiguous", "emergency_stop", "pause")


def emergency_stop_claim(live: bool | None) -> str:
    """What /emergency_stop DOES, true for the deployment it is said on.

    Its flatten is `flatten_all_positions`, whose first statement is
    `if not CONFIG.is_live(): return results` — on a paper deployment the
    command halts and clears queued ideas and closes NOTHING, while four
    surfaces (this notice, the web reply, the prompt bullet, the halt card)
    said it "closes every open position". Three outcomes: live, paper, and a
    mode nobody read, which names the halt and qualifies the flatten.
    """
    if live is True:
        return ("<code>/emergency_stop</code> asks first, then halts every account "
                "and closes every open live position the bot tracks.")
    if live is False:
        return ("<code>/emergency_stop</code> asks first, then halts every account "
                "and clears queued ideas — on this paper deployment it closes "
                "nothing; the paper book stays open and monitored.")
    return ("<code>/emergency_stop</code> asks first, then halts every account "
            "and, on a live deployment, closes every open live position.")


def _telegram_halt_door(scope: str | None, live: bool | None) -> str:
    """The door THIS caller can walk through, by control scope
    (`TelegramHandler._control_scope`): "shared" is the operator, "own" a
    caller with a per-user engine, "" a caller with neither — a refusal,
    not a no-op — and None a scope nobody could read. A door named to
    somebody who cannot open it is the /vault hint shape."""
    if scope == "shared":
        return ("To halt every account, type <code>halt the bot</code> or "
                "<code>/halt</code>: it takes effect at once with no confirmation, "
                f"and <code>/reset</code> clears it. {emergency_stop_claim(live)}")
    if scope == "own":
        return ("To pause your own account's trading, use <code>/pause</code>: new "
                "entries stop, open positions stay managed, and <code>/resume</code> "
                "restarts it. Halting every account is the operator's "
                "<code>/halt</code>.")
    if scope == "":
        return ("There is no engine control you can run from here: "
                "<code>/halt</code> and <code>/pause</code> stop the engine for every "
                "account on this deployment and are the operator's to run.")
    return ("The doors are <code>/halt</code> (every account; the operator's, no "
            "confirmation) and <code>/pause</code> (your own account, where per-user "
            f"trading is on; <code>/resume</code> restarts it). "
            f"{emergency_stop_claim(live)}")


def _halted_claim(engine_state: str | None) -> str:
    """What THIS message did and, when it was read, what the engine is doing.

    "Nothing has been halted." was a statement about the WORLD, and false the
    moment the breaker was already tripped by something else — the state the
    guard test plants. The message halted nothing; the engine may well be
    halted, and an operator reading the card is told which, with the cause,
    so they do not re-trip it blind. `engine_state` is "running",
    "halted[:cause]" or None (could not be read), from the caller.
    """
    if engine_state is None:
        return "This message halted nothing."
    if engine_state == "running":
        return "This message halted nothing; the engine is running."
    cause = engine_state.split(":", 1)[1].strip() if ":" in engine_state else ""
    why = f" (breaker tripped: {cause})" if cause else ""
    return (f"This message halted nothing — the engine is already halted{why}; "
            "<code>/reset</code> clears it.")


_WEB_HALT_DOOR = (
    "To stop YOUR agent: the Controls panel's <b>Emergency stop</b> disables live "
    "trading, pauses your agent and queues a close of your open live positions; "
    "its <b>Pause</b> toggle routes your confirmed trades to paper instead. "
    "Halting EVERY account is the operator's Telegram command: <code>/halt</code> "
    "takes effect at once with no confirmation. ")


def halt_intent_notice(kind: str, surface: str = "telegram", verb: str | None = None, *,
                       live: bool | None = None, scope: str | None = None,
                       engine_state: str | None = None, casual: bool = False) -> str:
    """What a routed halt-shaped message is told when it is NOT dispatched.

    Telegram answers only the bare verb (`halt_ambiguous`): a stop-word with
    nothing named is too easy to send by accident for a switch that stops
    every account, and `_cmd_halt` has no confirmation. The three real
    intents are routed to their guarded commands there, so a sentence for
    them from here would be a narration — that call RAISES. The web
    dispatches nothing and names ITS OWN doors — the dashboard's Emergency
    stop and Pause act on the caller's agent — beside the operator's
    Telegram command; its first draft said "nothing here can" on a page
    with an Emergency-stop button. `live` picks the true /emergency_stop
    claim; `scope` picks the Telegram door this caller can open;
    `engine_state` lets the closing sentence say the engine is ALREADY
    halted rather than claim the world is running. `verb` is the rule's own
    vocabulary, never free input; None is worded as a stop-word, never as a
    default verb. `casual` is `intent_router.casual_halt`'s reading: the
    message reached this door behind a social lead ("bro stop the bot"),
    which may well have named the bot — so the sentence says it was read
    as casual, not that nothing was named.
    """
    if kind not in HALT_INTENTS:
        raise KeyError(kind)
    if casual:
        bare = ((f"a casual <code>{verb}</code>" if verb is not None else "a casual sentence")
                + " \u2014 a halt that stops every account is the command itself, typed on its own")
    else:
        bare = (f"a bare <code>{verb}</code> with nothing named" if verb is not None
                else "a stop-word with nothing named")
    if surface == "web":
        lead = (f"I wouldn't act on {bare} anywhere — too easy to send by accident "
                "for a switch that stops every account. "
                if kind == "halt_ambiguous" else "")
        return (f"{lead}I don't halt trading from the web chat, and nothing here "
                f"can. {_WEB_HALT_DOOR}{emergency_stop_claim(live)} "
                f"{_halted_claim(engine_state)}")
    if kind != "halt_ambiguous":
        raise KeyError(kind)
    return (f"I don't halt trading on {bare} — too easy to send by accident for a "
            "switch that stops every account — and nothing in this conversation "
            f"has acted on it. {_telegram_halt_door(scope, live)} "
            f"{_halted_claim(engine_state)}")


def forwarded_halt_notice(engine_state: str | None = None) -> str:
    """A halt-shaped message that arrived FORWARDED, on Telegram.

    A forward carries somebody else's words under the forwarder's authority:
    the operator forwarding "halt the bot" from a group to the bot reached
    `_cmd_halt` as their own request, unconfirmed. Never dispatched; the
    sentence says why and what did not happen.
    """
    return ("That was a forwarded message, not your own request, and I don't act "
            "on forwarded text: a halt is the operator's own sentence, typed by "
            f"them. If you mean it, type it yourself. {_halted_claim(engine_state)}")


_CHAT_TOOLS_RULE = (
    "- You have TOOLS in this conversation (they are listed in the API tool "
    "definitions). When the answer depends on the user's account, positions, "
    "open or pending orders, PnL, risk state, costs, the macro calendar, what "
    "is moving, the engine's read on a symbol, or why the engine did not "
    "trade, and a tool offered on this turn "
    "reads it, CALL the tool and answer from what it returns. A "
    "tool's output is a measurement; your memory of an earlier turn is not — "
    "positions close and prices move. Earlier assistant turns may contain "
    "blocks like '[get_portfolio] result: ...': those were written by the "
    "runtime after a tool really ran. Every earlier turn older than a minute "
    "is prefixed with its age ('[3 d ago]'), and a recorded result with "
    "'[recorded 3 d ago — as of then, not now]': a figure in an aged record "
    "describes THAT moment. Never restate one as the current state — call "
    "the tool again, or say when the figure is from. "
    "NEVER write such a block yourself, and "
    "never claim a tool ran unless you called it in this turn. If a tool "
    "answers UNAVAILABLE, FAILED, TIMED OUT or NOT RUN, say so plainly and "
    "do not fill the gap with a guess. Deeper work — a full analysis, a "
    "backtest, a deep scan — is not a tool here; tell the user to ask for "
    "it directly, e.g. 'analyze BTC'.\n\n"
)


def tools_rule_for(offered) -> str:
    """The tools rule for ONE turn: `_CHAT_TOOLS_RULE` plus the names that
    are actually attached, or the no-tools rule when none is.

    `_CHAT_TOOLS_RULE` lists subjects — costs, the macro calendar, why a
    trade was rejected — as though every caller held a tool for each, while
    `tools_for()` filters the catalogue per role, tier and surface. A viewer
    with three tools was told to CALL one for a subject none of them read,
    which is an instruction to invent the call or its answer. The rule now
    carries the offered names, so "not offered" is something the model can
    read rather than discover by trying.

    Empty means the no-tools rule, which is what a turn with nothing attached
    IS — the vision path attaches images instead of tools and used to keep
    the tools rule anyway (see `_llm_chat`).
    """
    names = sorted({str(n) for n in (offered or ()) if n})
    if not names:
        return _CHAT_NO_TOOLS_RULE
    # Appended as its own rule line, so `_CHAT_TOOLS_RULE` itself stays a
    # verbatim substring of the prompt and every pin on it still holds.
    return (_CHAT_TOOLS_RULE
            + "- The tools offered on THIS turn are: " + ", ".join(names)
            + ". A subject none of them reads cannot be measured from here — "
            "say so rather than guessing.\n\n")


#: THE RESPONSE CONTRACT FOR ONE TURN, and the rule is the one
#: `_CHAT_TOOLS_RULE` states about itself two blocks up: exactly one of these
#: is in the prompt on any turn, so the model is never told two answer shapes
#: at once.
#:
#: It was told five. `_CHAT_SYSTEM_PROMPT` carried "Keep answers short and
#: actionable", "Quick questions = 2-4 lines", "Scans = ~10-15 lines", "Keep
#: Quick Mode under 50 words, Full Scan under 300 words" and a six-section
#: SCAN FORMAT — every one of them, on every turn, including "thanks". It also
#: named "Quick Mode" and "Full Scan" as though the model knew which it was in.
#:
#: IT COULD HAVE KNOWN. `intent_router._detect_reply_mode` classifies every
#: free-text message into one of these six modes with five regex sets, and
#: `IntentResult.reply_mode` has carried the answer since it was written --
#: read by NOTHING outside that module, on any surface. The value was computed
#: at `telegram_handler.py` line ~2616, sat in a local, and was dropped three
#: hundred lines before the `_llm_chat` call that names its vocabulary.
#:
#: The numbers below are the prompt's OWN numbers. Nothing here is a new
#: opinion about length; the change is that exactly one of them now applies.
_REPLY_CONTRACTS: dict[str, str] = {
    "quick": (
        "THIS TURN: a short, direct question. Lead with the answer in the "
        "first sentence, then at most one line of why. Under 50 words, 2-4 "
        "lines, no headers, no sections. Do not add a closing prompt."
    ),
    # The six headings this replaced asked for "Momentum — RSI, volume, order
    # flow" and "Setup quality, 1-10" on every full analysis. No block and no
    # tool supplies an RSI, an order-flow read or a quality grade, so a model
    # obeying the shape had to invent them. Each part below names the reading
    # that fills it, and a part with no reading is left out.
    "full_scan": (
        "THIS TURN: a full analysis was asked for. If market_read is offered, "
        "call it for the symbol first and build on what it returns. Under 300 "
        "words, in this order, each part ONLY where a reading supplies it:\n"
        "  1. Verdict: the engine read's direction, or that it found none\n"
        "  2. Regime and confluence, as the read states them\n"
        "  3. Price: from LIVE MARKET, with its age\n"
        "  4. Your position, if ACTIVE POSITIONS holds one on this symbol\n"
        "  5. What would change the read\n"
        "Print no RSI, no timeframe-by-timeframe read, no order flow and no "
        "setup-quality score: nothing on this turn measures them. If no "
        "reading of this market is on the turn, say so first and give no "
        "verdict. For levels, the full analysis is 'analyze <SYMBOL>'."
    ),
    "execution": (
        "THIS TURN: they are asking to act. If their own message asks for a "
        "ticket, call draft_trade and do not write an entry, a stop or a "
        "target yourself. The tool's reading is the ticket. Stage is a button "
        "you cannot press, and you cannot place or confirm. Otherwise give "
        "entry, stop, target, the size basis, and the ONE condition that "
        "would invalidate it — each on its own line, under 120 words. Every "
        "price must come from a block in this prompt or from that tool; if "
        "one is missing, say which and stop rather than completing the plan "
        "with an estimate. End with what to watch."
    ),
    "bot": (
        "THIS TURN: about AUTOMATION — bot settings, DCA or grid logic, or "
        "whether a setup suits an automated entry. Answer in RULES and "
        "PARAMETERS (what triggers, what sizes, what stops it), not as a "
        "discretionary market call. Under 150 words. Name any parameter you "
        "could not read rather than supplying a typical value for it."
    ),
    "beginner": (
        "THIS TURN: they sound new. One idea per sentence, and define each "
        "term inline the first time it appears ('swept the lows — took out "
        "the stops sitting under support'). No stacked jargon. Under 150 "
        "words. End with the single next thing they should look at."
    ),
    "standard": (
        "THIS TURN: answer the question that was asked, in 3-8 lines. Add a "
        "closing 'what to watch' line ONLY if the answer was about a market "
        "or an open position — on anything else it is filler, and a line "
        "that appears whether or not it means anything is one the reader "
        "learns to skip."
    ),
}

#: The mode used when none was supplied. It is a REAL mode, not a stand-in for
#: a missing measurement: the contract shapes how an answer reads and asserts
#: nothing to the user, so defaulting costs no honesty. That is why this may
#: default where a price or a P&L may not.
DEFAULT_REPLY_MODE = "standard"

#: THE TWO MODES WHOSE CONTRACT IS A REQUEST FOR NUMBERS. `full_scan` asks for
#: six sections of structure and momentum; `execution` asks for an entry, a
#: stop and a target. Both are answerable only where a reading can be sourced.
DATA_BACKED_MODES = frozenset({"full_scan", "execution"})

#: ...AND PUBLIC CHAT HAS NO READING TO SOURCE. `_llm_chat(public=True)` serves
#: an anonymous visitor from a STATIC prompt: no portfolio, no positions, and
#: no live ticker block. `_public_chat_turn` already refuses the scan-shaped
#: asks its router predicate catches — but that predicate is about LIVE MARKET
#: DATA and the mode is about ANSWER SHAPE, and the two disagree on real
#: sentences: `needs_live_market_data` says False for "full analysis of ETH"
#: and for "trade plan for btc", both of which detect as a data-backed mode.
#:
#: So handing the base contract to the public path would put a six-heading
#: scan skeleton, or an entry/stop/target, into the prompt on the ONE surface
#: that cannot source a single number — which is the thing the public gate
#: exists to prevent, reintroduced one layer under it. The override says the
#: same thing the gate says, in the model's voice, for the phrasings the
#: predicate does not reach.
_PUBLIC_REPLY_CONTRACTS: dict[str, str] = {
    "full_scan": (
        "THIS TURN: a full analysis was asked for, and you have NO live market "
        "feed on this page. Say that in your first line — plainly, once, not "
        "as an apology. Then give what you actually have: which signals a scan "
        "reads and why, in under 150 words. Print no headings, no scores and "
        "no levels; an empty scan skeleton reads as an analysis that found "
        "nothing. Close by telling them a signed-in account gets the live one."
    ),
    "execution": (
        "THIS TURN: they are asking for a trade plan, and you can neither read "
        "a price nor place an order from this page. Say so in your first line. "
        "Do NOT print an entry, a stop, a target or a size, including as an "
        "example — a number in that shape is read as a plan whatever it is "
        "labelled. Under 150 words: explain how the plan WOULD be built, then "
        "point them to signing in and connecting their own exchange keys."
    ),
}


#: `standard` IS THE FALLTHROUGH, and that is the whole of this reading.
#: `_detect_reply_mode` tries five regex sets in order and returns `standard`
#: when none of them fires — no pattern produces the word, which
#: `tests/test_the_shape_of_a_turn_nobody_could_read.py` pins by driving every
#: branch. So the same value carries two different facts:
#:
#:   in English   — the five had a fair chance and none matched, which is a
#:                  real reading: this is a general question;
#:   in any other — the patterns are English and could not have matched
#:   language      whatever was typed, so nothing was measured at all.
#:
#: Asserting "answer in 3-8 lines, add a closing what-to-watch line only if…"
#: off the second one is a shape claimed from no evidence, on thirteen of the
#: fourteen languages this product ships in. It is the quiet half of the defect
#: this module already fixed loudly: absent rendered as a measurement.
#:
#: A POSITIVE MATCH IS STILL TRUSTED in every language. "scan BTC" typed by a
#: Spanish reader really did match `_SCAN_PATTERNS`, and a match is evidence
#: wherever it happens; only the fallthrough is empty.
_UNREAD_CONTRACT = (
    "THIS TURN: the shape of this question was NOT classified. The detector "
    "that picks an answer shape reads English patterns, this turn is in "
    "another language, and it fell through rather than measuring anything — "
    "so no length or structure is being prescribed here, because none was "
    "read. Match the answer to what was actually asked: a one-line question "
    "gets a one-line answer, a request for a full analysis gets sections, "
    "somebody who sounds new gets terms defined inline. Everything else "
    "holds — any number you cannot source from a block in this prompt is one "
    "you leave out, not one you estimate, and a closing 'what to watch' line "
    "is earned only when the answer was about a market or an open position."
)


#: ...AND ON THE PUBLIC PAGE THE UNREAD TURN IS STILL ON A PAGE WITH NO
#: FEED. `_UNREAD_CONTRACT` tells the model to pick the shape itself, and one
#: of the shapes it names is "a request for a full analysis gets sections".
#: The public scan gate (`needs_live_market_data`) reads the ROUTER's English
#: patterns, so "análisis completo de BTC con entrada, stop y objetivo" passed
#: the gate, fell through to `standard`, and was handed that sentence on the
#: one surface that can source no number at all. The public contract is
#: chosen FIRST now, and a public turn whose shape was not read gets this one:
#: the same honesty about the shape, and the public page's no-levels rule
#: whatever the question turns out to be.
_PUBLIC_UNREAD_CONTRACT = (
    "THIS TURN: the shape of this question was NOT classified. The detector "
    "that picks an answer shape reads English patterns, this turn is in "
    "another language, and it fell through rather than measuring anything. "
    "Whatever it asks, this is a public page with NO live market feed and no "
    "account: you can neither read a price nor place an order here. So print "
    "no entry, stop, target, size, price level, score or scan headings, not "
    "even as an example: a number in that shape is read as a plan whatever "
    "it is labelled. If they asked for an analysis, a scan or a trade plan, "
    "say in your first line that this page has no live data, explain in "
    "under 150 words how one WOULD be built, and tell them a signed-in "
    "account gets the live one. Otherwise answer what was asked at the "
    "length it needs: a one-line question gets a one-line answer, somebody "
    "who sounds new gets terms defined inline."
)


def reply_contract(mode: str = "", public: bool = False,
                   reply_lang: str = "") -> str:
    """The one response contract for this turn.

    Unknown or empty falls back to `standard` rather than to nothing: a turn
    with no contract is a turn back under the five-at-once prompt this
    replaced.

    ``public`` is the anonymous-website surface, and it SELECTS a different
    contract rather than suppressing one — see `_PUBLIC_REPLY_CONTRACTS`. A
    visitor who asks for a scan still gets an answer; what they do not get is
    a document shaped like a reading nobody took. It is decided before the
    language is: a public turn whose shape was not read gets
    `_PUBLIC_UNREAD_CONTRACT`, never the members' `_UNREAD_CONTRACT`.

    ``reply_lang`` is the language the model has been told to answer in, and
    it decides whether the FALLTHROUGH means anything — see
    `_UNREAD_CONTRACT`. The test is `chat_language_name`, which is already the
    reading `_llm_chat` uses to decide whether to issue a LANGUAGE directive
    at all: it answers "" for English, for empty, and for a code it does not
    know — exactly the cases where the reply comes back in English and the
    English detector therefore had a fair chance. Reusing it rather than
    writing a second language test is the rule `winrate-bar.js` states about
    `MIN_RATED`: a second copy of a threshold is a second answer.
    """
    key = str(mode or "").strip().lower()
    if key not in _REPLY_CONTRACTS:
        key = DEFAULT_REPLY_MODE
    unread = key == DEFAULT_REPLY_MODE and bool(chat_language_name(reply_lang))
    if public:
        # The public surface FIRST: what it can source decides the contract
        # before the language does (`_PUBLIC_UNREAD_CONTRACT`).
        if key in _PUBLIC_REPLY_CONTRACTS:
            body = _PUBLIC_REPLY_CONTRACTS[key]
        elif unread:
            body = _PUBLIC_UNREAD_CONTRACT
        else:
            body = _REPLY_CONTRACTS[key]
    elif unread:
        body = _UNREAD_CONTRACT
    else:
        body = _REPLY_CONTRACTS[key]
    return "\n\nHOW LONG AND WHAT SHAPE\n" + body + "\n"



async def _emit_event(on_event, event: dict) -> None:
    """Deliver one streaming event to a listener that may be sync or async.
    A listener observes a reply; it is never allowed to break one."""
    if on_event is None:
        return
    try:
        import inspect
        result = on_event(event)
        if inspect.isawaitable(result):
            await result
    except Exception as exc:
        logger.debug("chat stream listener failed: %s", exc)


class TelegramStream:
    """Turn one Telegram message into the streamed reply, edit by edit.

    Telegram has no stream; it has `edit_message_text`, rate-limited to about
    one edit a second per chat. So the thinking message is edited with the
    provisional text as fragments arrive — at most every MIN_INTERVAL seconds
    and only once at least MIN_GROWTH new characters exist — and edited one
    last time with the FINAL, checked answer. The provisional text is shown
    plain (tags stripped) because a fragment can end inside a tag; the final
    edit carries the HTML.

    An edit that fails (rate limit, message deleted) turns editing off for
    the rest of the turn rather than retrying into the same limit; the final
    answer then goes out as a fresh message, as it always did.
    """
    MIN_INTERVAL = 1.5
    MIN_GROWTH = 40
    CARET = " ▍"

    def __init__(self, message, clock=time.monotonic):
        self.message = message
        self.text = ""
        self.edits = 0
        self.dead = message is None
        self._last_edit = 0.0
        self._last_len = 0
        self._clock = clock

    async def on_event(self, event: dict) -> None:
        kind = event.get("type")
        if kind == "delta":
            self.text += str(event.get("text") or "")
            await self._maybe_edit()
        elif kind == "attempt":
            # A new candidate: whatever the last one streamed did not finish.
            self.text = ""
            self._last_len = 0

    def _plain(self, limit: int = 3900) -> str:
        return re.sub(r"<[^>]+>", "", self.text)[:limit]

    async def _maybe_edit(self) -> None:
        if self.dead:
            return
        now = self._clock()
        if (now - self._last_edit < self.MIN_INTERVAL
                or len(self.text) - self._last_len < self.MIN_GROWTH):
            return
        plain = self._plain()
        if not plain.strip():
            return
        try:
            await self.message.edit_text(reply_safe(plain) + self.CARET,
                                         parse_mode=None)
            self.edits += 1
            self._last_edit = now
            self._last_len = len(self.text)
        except Exception as exc:
            self.dead = True
            logger.debug("telegram stream edit stopped: %s", exc)

    async def finish(self, final_html: str) -> bool:
        """Replace the provisional message with the final answer. True when
        the edit landed; False means the caller must send it the usual way."""
        if self.dead or not final_html or len(final_html) > 4000:
            return False
        # THE DEFAULT PATH. `_send` describes itself as the single chokepoint
        # for outbound text and this returns True above it, so for as long as
        # streaming has been on the model's own answer has been the one reply
        # nobody scrubbed. Both edits below go through the seam, including
        # the tag-stripped retry — a fallback that skipped it would be the
        # same hole one branch deeper.
        final_html = reply_safe(final_html)
        try:
            await self.message.edit_text(final_html, parse_mode="HTML")
            return True
        except Exception:
            try:
                await self.message.edit_text(
                    re.sub(r"<[^>]+>", "", final_html), parse_mode=None)
                return True
            except Exception as exc:
                logger.debug("telegram stream final edit failed: %s", exc)
                return False

    async def retract(self) -> str:
        """Take the provisional message off the screen when `finish` could
        not turn it into the answer.

        `finish` declines a dead stream and an answer over 4000 characters,
        and the caller then sends the checked answer as a fresh message — so
        the message this class had been editing stayed exactly as its last
        edit left it: the model's RAW output, before `_chat_ret` checked it
        for a fabricated tool result or a wrong risk:reward, with a caret on
        the end. The one reply nobody had checked was the one that stayed on
        screen, directly above the checked one. Deleted when Telegram allows
        it, edited down to an ellipsis when it does not (a message the user
        already deleted fails both, and then there is nothing left to show).

        Returns what happened — ``deleted`` / ``edited`` / ``failed`` /
        ``nothing`` (no provisional message was ever sent) — so the caller
        can log a screen it could not clean rather than assume it did.
        """
        if self.message is None:
            return "nothing"
        delete = getattr(self.message, "delete", None)
        if callable(delete):
            try:
                await delete()
                return "deleted"
            except Exception as exc:
                logger.debug("telegram stream retract delete failed: %s", exc)
        try:
            # Through the seam like every other edit here: an ellipsis carries
            # nothing to scrub, and a guard that admits one exception is a
            # guard with a second thing to remember.
            await self.message.edit_text(reply_safe("…"), parse_mode=None)
            return "edited"
        except Exception as exc:
            logger.debug("telegram stream retract edit failed: %s", exc)
            return "failed"


def compose_telegram_answer(answer: str, meta, *, is_social: bool = False) -> str:
    """The Telegram chat reply as sent: the model's HTML kept or its text
    escaped, the RUNECLAW header on a substantive reply, and the reading
    footer (``telegram_read_from_html``) when the turn read something.

    Lifted out of `_handle_message`, where the footer was one line of a
    long handler and its only test a scan for the call's NAME: dropping the
    `+=` left the call standing and every test passing while no Telegram
    user saw the footer.
    """
    from bot.nlp.grounding import telegram_read_from_html
    answer = answer or ""
    # Don't escape if the model produced HTML formatting tags.
    if any(tag in answer for tag in ['<b>', '<i>', '<code>', '<pre>']):
        formatted = answer
    else:
        formatted = _html.escape(answer)
    # No rigid header on a short or social reply.
    if len(answer) < 80 or is_social:
        final = formatted
    else:
        final = f"\u2694\ufe0f <b>RUNECLAW</b>\n{'─' * 16}\n\n{formatted}"
    return final + telegram_read_from_html(meta)


#: Where a sentence ends, in the scripts the chat answers in.
#: CJK full stops end a sentence with no space after them; the others need
#: one (or the end), so "1.5" and "e.g." mid-sentence are not taken for ends.
_SENTENCE_END = re.compile(
    r"(?:[\u3002\uff01\uff1f]|[.!?\u0964\u061f](?=(?:</(?:b|strong|i|em|code)>)?(?:\s|$)))"
    r"(?:</(?:b|strong|i|em|code)>)?")


def trim_cut_reply(text: str) -> str:
    """A reply the provider cut at its output cap, made honest: back to its
    last whole sentence, then "…" so it never reads as a finished answer.

    With no whole sentence to go back to, the half-written tag (``<b>NE``)
    is dropped and the "…" goes on what is left: a fragment marked as one is
    still more than nothing, and is never passed off as complete.
    """
    t = (text or "").rstrip()
    ends = list(_SENTENCE_END.finditer(t))
    if ends:
        t = t[:ends[-1].end()]
    else:
        # A half-written tag, then an emphasis opened and never closed with
        # the half-word inside it: both are the part that was being written.
        t = re.sub(r"<[^>]*$", "", t)
        t = re.sub(r"<(b|strong|i|em|code)>(?:(?!</\1>).)*$", "", t, flags=re.S).rstrip()
    return t + " …"


def _chat_ret(text: str, cfg, return_meta: bool, tool_events=None,
              is_admin: bool = False, given=None, cut: bool = False,
              question: str | None = None):
    """Shape _llm_chat's return: plain string (default, every existing caller),
    or (string, meta) when the caller wants model transparency (the web
    gateway shows which model answered). Module-level — several test suites
    invoke _llm_chat with a SimpleNamespace stand-in for self, so this must
    not live on the class.

    ALSO the one place a stated risk:reward gets checked against the levels
    it sits beside. Every return in _llm_chat funnels through here and there
    are eight-plus callers across two surfaces, so this is the only spot
    where the correction is reached on all of them — a guard applied at call
    sites is a guard that is missing from the next one somebody adds.

    v12 approved three trades under the 1.2 floor while printing ratios that
    clear it (1.17 shown as 1.25, 1.14 as 1.41, 1.18 as 1.40), and a whole
    training generation aimed at that did not fix it. Division is not a
    language problem: the levels are in the text, so the number is computed
    here rather than believed.

    AND the one place a claim that a TOOL RAN gets checked. Same seam for the
    same reason: both surfaces return through it. On 2026-08-31 v12 answered
    "Doji BTC" by writing its own `[analyze_asset] result:` block and a
    `[PENDING] scanning...` that nothing would ever resolve — it had copied
    the format `skill_memory` uses to record REAL tool output into the
    history. A fabricated result is worse than the empty reply that fix
    replaced: an empty reply is a failure the bot can see and report, and
    this one is indistinguishable from a real execution.

    ORDER MATTERS, and precisely: the fabrication check runs FIRST so that no
    `rr_corrected` audit event is written for a ratio inside a block that is
    about to be discarded. The user-visible text is the same either way — the
    truncation removes whatever the correction did — so the difference lives
    entirely in the record, which is the reason to care. A log saying the bot
    corrected a risk:reward, for a number nobody was ever shown, is a false
    account of what happened on exactly the surface built to be audited.
    (The first draft of this docstring claimed the reordering changed the
    reply. A mutation that swapped the two blocks passed all 22 tests and said
    otherwise.)
    """
    if cut:
        text = trim_cut_reply(text)
        audit(system_log, "Chat reply was cut at the output cap; trimmed and marked",
              action="chat_cut", result="TRIMMED",
              data={"model": getattr(cfg, "model", "") or ""})
    try:
        from bot.nlp.fabricated_tool_calls import strip_fabricated_tool_results
        cleaned, n = strip_fabricated_tool_results(text)
        if n:
            text = cleaned
            audit(system_log,
                  "Dropped a fabricated tool-result claim from a model reply",
                  action="fabricated_tool_result", result="REFUSED",
                  data={"count": n})
    except Exception as exc:  # never let a display fix break a reply
        logger.debug("fabricated tool-result check skipped: %s", exc)

    try:
        from bot.nlp.rr_honesty import correct_stated_rr
        fixed, n = correct_stated_rr(text)
        if n:
            text = fixed
            audit(system_log,
                  f"Corrected {n} stated risk:reward value(s) the levels contradict",
                  action="rr_corrected", result="CORRECTED", data={"count": n})
    except Exception as exc:  # never let a display fix break a reply
        logger.debug("risk:reward correction skipped: %s", exc)

    # Shadow grounding. Figures with a unit are checked against this turn's
    # tool results, or, on a turn that called no tool, against what the model
    # was GIVEN (``given``: its prompt, history and question). That turn was
    # never checked: the check sat behind `if tool_events:`, so a reply built
    # from the prompt's price and position sections, or made up with no tool
    # call at all, went out with no figure looked at. The rate is recorded
    # per model. The reply is annotated only once that rate is already below
    # the line; until then the words the model wrote are what the user sees.
    try:
        from bot.nlp.grounding import rate, shadow_check, unverified_note
        if tool_events:
            support = [str(e.get("result") or "") for e in tool_events
                       if isinstance(e, dict)]
            basis = "tools"
        else:
            support, basis = list(given or []), "prompt"
        if support:
            model = getattr(cfg, "model", "") or ""
            sc = shadow_check(text, support, model, bool(is_admin))
            if sc.checked and model:
                audit(system_log,
                      f"Chat grounding {model}: "
                      f"{len(sc.unverified)} of {sc.checked} unverified",
                      action="chat_grounding", result="SHADOW",
                      data={"model": model, "checked": sc.checked,
                            "unverified": len(sc.unverified),
                            "basis": basis, "rate": rate(model)})
            if sc.annotate:
                text = text.rstrip() + "\n\n" + unverified_note(sc.unverified)
    except Exception as exc:  # never let a display fix break a reply
        logger.debug("grounding check skipped: %s", exc)

    # The deterministic guardrail wrapper (`LLM_GUARDRAIL_WRAPPER`, off by
    # default; `docs/RUNECLAW_LLM_GUARDRAILS.md`). Last, so it reads the reply
    # the fixes above left. ``question`` is the user's own text where the
    # caller hands it over; without it only the checks that read the reply
    # alone run. The LIVE CONTEXT block, where the prompt carried one, is read
    # from ``given`` (its first text is the system prompt), so a reply is held
    # to the snapshot its model was shown. The audit line carries the names of
    # the fixes and nothing of the question, the reply or the snapshot.
    try:
        from bot.llm.flags import GUARDRAIL_WRAPPER, flag_on
        if flag_on(GUARDRAIL_WRAPPER):
            from bot.nlp.llm_guardrails import guard_reply, live_context_in
            guarded = guard_reply(question, text,
                                  live_context=live_context_in(given, question))
            if guarded.changed:
                text = guarded.text
            if guarded.actions:
                audit(system_log,
                      "LLM guardrail wrapper: " + ", ".join(guarded.actions),
                      action="llm_guardrail",
                      result="CORRECTED" if guarded.changed else "SKIPPED",
                      data={"actions": list(guarded.actions)})
    except Exception as exc:  # never let a display fix break a reply
        logger.debug("guardrail wrapper skipped: %s", exc)

    if not return_meta:
        return text
    meta = ({"provider": cfg.provider.value, "model": cfg.model}
            if cfg is not None else {})
    if meta and cut:
        meta["cut"] = True
    # What ran on the way to this answer, for the surface to show and the
    # store to keep. Name and outcome only — the result stays out of the
    # payload a browser receives. The footer is the same sentence both
    # surfaces render.
    if meta and tool_events:
        from bot.nlp.grounding import tools_footer
        meta["tools"] = [{"name": str(e.get("name", "")),
                          "ok": bool(e.get("ok")),
                          "ms": int(e.get("ms", 0) or 0)}
                         for e in tool_events if isinstance(e, dict)]
        footer = tools_footer(tool_events)
        if footer:
            meta["read_from"] = footer
    return text, meta
