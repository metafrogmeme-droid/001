"""Free text that names an asset must reach the chart, or say it did not.

Two defects, found by driving the router over realistic phrasings rather than
by reading it.

ONE — SYMBOL-FIRST PHRASING NEVER MATCHED. Every analyze rule assumed the verb
comes first ("analyze BTC", "scan ETH"), and those already worked. People type
the asset first at least as often, and none of it matched:

    BTC elliott waves · eth elliott wave count · BTC rsi · ETH macd
    BTC fibonacci · SOL setup · check BTC · what about BTC

Eight of eighteen realistic phrasings, all of them symbol-first, falling
through to the tool-less chat model — which answers anyway, about a chart it
has not read.

TWO — AND THIS IS THE WORSE ONE. `_handle_message` did

    skill = self.registry.get(intent.skill)
    if skill:
        ...dispatch...
        return

with NO else. A confident intent whose skill is not registered fell past every
branch below it and into the AI chat fallback at the bottom of the function.
Typing "status" does exactly that: it classifies at confidence 1.0, `status` is
not a registered skill, and the reply is a language model's impression of
whether the engine is running. "help" is the same.

That is the house rule at its plainest — an unavailable tool is not a
measurement — and it was reached by the two words a new user is most likely to
type first.

The fix has three parts and this file covers all three: the symbol-first rules,
help/status wired to the commands that already existed, and an honest notice
for anything else the router names but cannot run.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from bot.formatters.onboarding import skill_unavailable_notice
from bot.nlp.intent_router import IntentRouter
from bot.nlp.skill_memory import skill_failure_memory, skill_unavailable_memory
from bot.nlp.web_reads import WEB_READS
from bot.skills.chat_runtime import ACT_INTENTS, HALT_INTENTS
from bot.skills.skill_permissions import DANGEROUS_SKILLS
from bot.skills.skill_registry import build_default_registry
from bot.skills.telegram_handler import TelegramHandler

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def router():
    return IntentRouter()


def _skill(router, text):
    i = router.classify_rules(text)
    return i.skill, i.confidence


# ── 1. Routing ────────────────────────────────────────────────────────────

SYMBOL_FIRST = [
    "BTC elliott waves", "eth elliott wave count", "SOL elliott",
    "btc wave analysis", "BTC rsi", "ETH macd", "BTC fibonacci",
    "SOL setup", "BTC support", "ETH levels", "SOL trend", "BTC/USDT rsi",
    "btc ta", "ETH order blocks", "SOL liquidity", "BTC breakout",
]
VERB_FIRST = [
    "scan BTC", "analyze ETH", "analyse SOL", "look at ETH",
    "scan solana", "analyze bitcoin",
]
BARE_ENQUIRY = ["check BTC", "what about BTC", "thoughts on SOL", "how about ETH"]


@pytest.mark.parametrize("text", SYMBOL_FIRST + VERB_FIRST + BARE_ENQUIRY)
def test_an_asset_request_routes_to_the_chart(router, text):
    skill, conf = _skill(router, text)
    assert skill == "analyze_asset", f"{text!r} routed to {skill!r}, not the chart"
    assert conf >= 0.8, (
        f"{text!r} matched at {conf}, below the 0.8 the handler dispatches on — "
        "it would ask 'which coin?' instead of answering")


# Each of these is a real thing someone types, and NONE of them is a request to
# read a chart. The stop list in the bare-enquiry rule exists because the first
# draft answered "how about tomorrow" with "which asset do you want?".
NOT_AN_ASSET = [
    "how about tomorrow", "what about today", "check the market",
    "thoughts on it", "what about everything", "how about now",
    "what about this", "anything on news", "what about you",
    "check my portfolio", "my positions", "scan the market",
    "hello there", "thanks a lot", "stop trading",
    "what is elliott wave theory",
]


@pytest.mark.parametrize("text", NOT_AN_ASSET)
def test_ordinary_english_is_not_an_asset_request(router, text):
    skill, _ = _skill(router, text)
    assert skill != "analyze_asset", (
        f"{text!r} was read as a request to analyse an asset. A rule that "
        "matches too much is not a better rule — it turns every stray sentence "
        "into 'which coin do you want me to look at?'")


def test_the_scan_and_market_rules_still_win_where_they_should(router):
    """The new rules are anchored so they cannot shadow the existing ones."""
    assert _skill(router, "scan the market")[0] == "scan_market"
    assert _skill(router, "what's moving")[0] == "scan_market"
    assert _skill(router, "my portfolio")[0] == "get_portfolio"


# ── 2. Every skill the router can name is reachable ───────────────────────

def _emitted_skills() -> set[str]:
    """Skills the rule table can produce, read from the calls themselves.

    AST, not a regex: the first attempt at this used one and found 3 of 24,
    which would have reported the gap below as already closed.
    """
    tree = ast.parse((REPO / "bot" / "nlp" / "intent_router.py").read_text())
    out = set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and getattr(node.func, "id", None) == "_rule"
                and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant)):
            out.add(node.args[1].value)
    return out


def test_the_extractor_sees_the_rule_table():
    # A checker that finds nothing reports perfect coverage.
    emitted = _emitted_skills()
    assert len(emitted) >= 20, f"only {len(emitted)} skills parsed out of the rule table"
    assert {"analyze_asset", "scan_market", "get_portfolio"} <= emitted


def test_no_intent_can_fall_through_to_the_chat_model():
    """Registered, or handled by name in the free-text branch. Never neither.

    This is the guard for defect two. It is a source check on purpose: the
    question is whether every branch EXISTS, and no unit test can drive a
    Telegram update through a 13k-line handler for 24 skills.
    """
    registry = build_default_registry()
    handler = (REPO / "bot" / "skills" / "telegram_handler.py").read_text()

    # The handler ALSO dispatches by prefix — `intent.skill.startswith("stance_")`
    # sends all three stances to _propose_stance. The first draft of this check
    # matched literal names only and reported those three unreachable, which is
    # the accusation-manufacturing failure this repo names outright. Read the
    # prefixes out of the handler rather than exempting the names.
    prefixes = re.findall(r'intent\.skill\.startswith\(\s*["\']([\w_]+)["\']', handler)
    assert prefixes, "no prefix dispatch found — the handler changed shape"

    unreachable = []
    for skill in sorted(_emitted_skills()):
        if registry.get(skill) is not None:
            continue
        # Handled by name in the handler: an `intent.skill == "x"` branch or a
        # membership dict like `scan_modes`…
        if f'"{skill}"' in handler:
            continue
        # …or by membership in the runtime leaf's ACT_INTENTS tuple, which the
        # handler tests against (`intent.skill in ACT_INTENTS`). The names live
        # in chat_runtime so the web branch and this one cannot drift; read the
        # tuple rather than requiring the literals to be copied here.
        if skill in ACT_INTENTS and "intent.skill in ACT_INTENTS" in handler:
            continue
        # …or the reads only the website answers, tested the same way
        # against the runtime leaf's table (`intent.skill in WEB_READS`).
        if skill in WEB_READS and "intent.skill in WEB_READS" in handler:
            continue
        # …or the routed HALT intents. `halt`, `emergency_stop` and `pause`
        # are dispatched through DANGEROUS_SKILLS to their guarded commands:
        # read THAT table and check the command exists, so deleting an entry
        # fails here. The first draft accepted any HALT_INTENTS member off the
        # `"halt_ambiguous"` literal — present for another reason — and stayed
        # green with "emergency_stop" deleted from the table. `halt_ambiguous`
        # itself is answered by name.
        if (skill in DANGEROUS_SKILLS and "DANGEROUS_SKILLS.get(intent.skill)" in handler
                and hasattr(TelegramHandler, DANGEROUS_SKILLS[skill])):
            continue
        if skill == "halt_ambiguous" and skill in HALT_INTENTS and '"halt_ambiguous"' in handler:
            continue
        # …or by one of the prefix branches above.
        if any(skill.startswith(p) for p in prefixes):
            continue
        unreachable.append(skill)

    assert unreachable == [], (
        "These intents classify with confidence but reach no code: "
        f"{unreachable}. Before the else-branch existed they fell into the AI "
        "chat fallback, which has no tools and answers anyway.")


# ── 3. What the user is told when it cannot run ───────────────────────────

def test_the_notice_says_understood_and_not_run():
    out = skill_unavailable_notice("analyze_asset")
    low = out.lower()
    assert "understood" in low, "collapsing this into 'I didn't get that' is a lie"
    assert "not available" in low
    # The point of the whole change: no answer is manufactured.
    assert "not going to guess" in low


def test_the_notice_only_suggests_a_command_that_exists():
    assert "/analyze BTC" in skill_unavailable_notice("analyze_asset")
    # An intent with no mapped alternative gets NO suggestion rather than an
    # invented one — a wrong command is worse than none.
    out = skill_unavailable_notice("some_skill_nobody_wired")
    assert "Closest thing" not in out
    assert "/" not in out.replace("</b>", "").replace("<b>", "")


def test_unavailable_and_failed_are_different_memories():
    """A tool that errored was reached; one that is absent never was.

    Recording them identically invites a later turn to suggest a retry for a
    thing that does not exist.
    """
    a = skill_unavailable_memory("status")
    b = skill_failure_memory("status")
    assert a != b
    assert "UNAVAILABLE" in a and "FAILED" in b
    for m in (a, b):
        assert "Nothing was measured" in m or "was never run" in m


def test_the_memory_carries_no_internals():
    # Memory feeds the model and the model writes to a user.
    m = skill_unavailable_memory("check_risk")
    assert "Traceback" not in m and "Error" not in m


# ── 4. help and status reach the real commands ────────────────────────────

@pytest.mark.parametrize("text,skill", [
    ("help", "help"), ("how do i use this", "help"),
    ("status", "status"), ("system status", "status"),
])
def test_help_and_status_still_classify(router, text, skill):
    assert _skill(router, text)[0] == skill


def test_help_and_status_are_answered_and_never_called_unavailable():
    """Answered from a seam, not with the notice.

    "That tool is not available" would be false and useless for these two: the
    product has both. The honest notice is the backstop for skills with no
    equivalent, not the answer for the two words a new user types first.

    It used to name `_cmd_help` and `_cmd_status`. Both moved for a reason and
    the reason is the same: a COMMAND'S card is not always the answer to the
    QUESTION. `/help`'s catalogue names 90 slash commands, which on the web are
    not doors at all, so a typed "what can you do" gets `capability_answer` —
    what this caller can ask for, in words — while `/help` keeps the reference.
    `status` still reaches `/status`'s own handler here, because on Telegram
    that card IS the answer — and `_cmd_status` renders `status_card_text`,
    the seam the web reads, so the two surfaces cannot drift.
    """
    import inspect

    from bot.skills.start_commands import StartCommands

    handler = (REPO / "bot" / "skills" / "telegram_handler.py").read_text()
    free_text = handler[handler.index("intent = self.intent_router.classify_rules(text)"):]
    free_text = free_text[:free_text.index("# ── Fallback: AI chat")]
    for skill, seam in (("help", "capability_answer"),
                        ("status", "_cmd_status")):
        assert f'intent.skill == "{skill}"' in free_text, f"{skill} has no branch"
        assert seam in free_text, f"{skill} does not reach {seam}"
    assert "status_card_text" in inspect.getsource(StartCommands._cmd_status), (
        "/status stopped reading the seam the web reads")
    # Driven rather than read: the two words reach an answer, not the notice.
    from bot.nlp.intent_router import IntentRouter
    router = IntentRouter()
    for text in ("help", "what can you do", "status", "is the bot running"):
        assert router.classify_rules(text).skill in ("help", "status"), text


def test_the_unavailable_branch_is_before_the_chat_fallback():
    """Placement is the whole fix — after the fallback it would never run."""
    handler = (REPO / "bot" / "skills" / "telegram_handler.py").read_text()
    notice = handler.index("skill_unavailable_notice(")
    fallback = handler.index("# ── Fallback: AI chat")
    assert notice < fallback, (
        "the unavailable notice sits after the AI chat fallback, so the chat "
        "model answers first and the notice is dead code")


# ── 5. The extractor must not invent a ticker ─────────────────────────────
#
# The rule `\b(analy[sz]e|look at|check out|...)` is broad on purpose, and
# `_extract_symbol`'s last-resort fallback turned whatever noun followed it
# into a symbol. Its own comment promised "2-10 UPPERCASE letters" and then
# tested `word.isalpha()` against a list built from `text.lower()` — case was
# destroyed two lines before it was checked, so the uppercase guard never ran
# and a hand-maintained denylist of English words was all that stood between a
# user and a fabricated asset. It lost, at confidence 1.0:
#
#     look at the docs        -> DOCS/USDT
#     analyze the situation   -> SITUATION/USDT
#     check out the news      -> OUT/USDT     (the verb's own particle)
#     check out my portfolio  -> OUT/USDT     (a portfolio request, analysed
#                                              as a coin called OUT)
#
# A denylist of English nouns can only ever lose that race. Case is the signal
# the comment always claimed to use, so it is the signal now.

MANUFACTURED = [
    ("look at the docs", "DOCS"), ("analyze the situation", "SITUATION"),
    ("look at the code", "CODE"), ("analyze the results", "RESULTS"),
    ("check out the news", "OUT"), ("check out my portfolio", "OUT"),
    ("scan the logs", "LOGS"), ("analyze the deployment", "DEPLOYMENT"),
]


@pytest.mark.parametrize("text,invented", MANUFACTURED)
def test_no_ticker_is_manufactured_from_a_noun(router, text, invented):
    i = router.classify_rules(text)
    got = i.kwargs.get("symbol")
    assert got != f"{invented}/USDT", (
        f"{text!r} produced {got} — a symbol nobody named, at confidence "
        f"{i.confidence}. That dispatches a real analysis against a fabricated "
        "asset.")
    assert got is None, f"{text!r} produced a symbol at all: {got}"


@pytest.mark.parametrize("text", [t for t, _ in MANUFACTURED
                                  if t != "check out my portfolio"])
def test_a_message_about_something_else_is_not_claimed(router, text):
    """Not merely 'no symbol' — not an asset request at all.

    Without this the fix would stop at confidence 0.5 and every one of these
    would be answered "what coin do you want me to look at?". True, and an
    answer to a question nobody asked.
    """
    i = router.classify_rules(text)
    assert not (i.matched and i.confidence >= 0.5), (
        f"{text!r} is still claimed as {i.skill!r} at {i.confidence}")


def test_a_portfolio_question_reaches_the_portfolio(router):
    # `check out my portfolio` used to resolve to OUT/USDT. The fix declines
    # the analyze rule and CONTINUES rather than returning, so the portfolio
    # rule further down gets its turn — which is why it is a `continue`.
    assert router.classify_rules("check out my portfolio").skill == "get_portfolio"


ASK_WHICH_COIN = [
    "analyze", "analyze the charts", "look at the chart", "check the setup",
    "where is liquidity", "give me entry zones", "long or short",
    "analyze the price",
]


@pytest.mark.parametrize("text", ASK_WHICH_COIN)
def test_a_bare_asset_request_still_asks_which_coin(router, text):
    """The other half, and the half that is easy to break while fixing the first.

    These name no asset either — but they name no OTHER subject, so the user
    does want a chart and simply has not said of what. Asking is the answer.
    `analyze the charts` is pinned by a test older than this file; the generic
    market nouns are in the filler set for exactly that reason.
    """
    i = router.classify_rules(text)
    assert i.skill == "analyze_asset" and 0.5 <= i.confidence < 1.0, (
        f"{text!r} -> {i.skill!r} at {i.confidence}; it should ask which coin")


UNKNOWN_TICKERS = [
    ("analyze FARTCOIN", "FARTCOIN/USDT"),   # too new for the known list
    ("look at $PEPE", "PEPE/USDT"),
    ("analyze WIF", "WIF/USDT"),
    ("analyze the BTC chart", "BTC/USDT"),   # an article before a real ticker
]


@pytest.mark.parametrize("text,symbol", UNKNOWN_TICKERS)
def test_a_real_ticker_still_resolves(router, text, symbol):
    """The fallback exists so a coin too new for the list is still tradeable.

    Requiring caps must not cost that. Deleting the fallback outright would
    have passed every test above and quietly broken every new listing.
    """
    assert router.classify_rules(text).kwargs.get("symbol") == symbol


def test_the_uppercase_guard_is_read_from_the_original_text():
    """Case must survive to the point where it is checked.

    The whole defect was that it did not: `words` is lowercased, so any guard
    reading from it can only ever see lowercase. This drives the difference
    directly rather than trusting that the new code reads the right string.
    """
    from bot.nlp.intent_router import _extract_symbol
    assert _extract_symbol("analyze FARTCOIN") == "FARTCOIN/USDT"
    assert _extract_symbol("analyze fartcoin") is None, (
        "a lowercase unknown word is a noun; treating it as a ticker is what "
        "produced DOCS/USDT")


# ── 6. The WEB surface, because the corollary says to check it ────────────
#
# "Ask which OTHER surface makes the same claim — before calling the fix done."
# `bot/web/user_gateway.py` routes free text through the same router and had
# the same `if skill:` with no else: a confident intent whose skill is neither
# registered nor aliased fell past into the LLM chat fallback, which has no
# tools and answers regardless.
#
# It was narrower than Telegram's — _INTENT_ALIASES already maps status and the
# scan modes — so `help` was the one that escaped. Someone asking a trading
# platform what it can do got a language model's guess at its own command list.

GATEWAY = REPO / "bot" / "web" / "user_gateway.py"


def _web_aliases() -> dict:
    """The map the gateway actually uses — ASKED, not parsed.

    It used to be a regex over everything between the assignment and the first
    USE of the name — which held only the dict until a routed `status` branch
    was written between them, and then also held
    `record_routed_turn(..., surface="web", skill="status")` and a
    `json_response({..., "intent": "status"})`. The extractor reported
    `skill -> status`, `surface -> web` and `intent -> status` as ALIASES, and
    `test_no_web_intent_can_fall_through_to_the_chat_model` reads this map to
    decide an intent is reachable: a stray `"x": "y"` anywhere below the dict
    acquits an intent `x` that in fact reaches nothing but the LLM. A false
    acquittal, in the guard against exactly that.
    """
    import ast

    from bot.nlp.skill_doors import web_scan_aliases

    tree = ast.parse(GATEWAY.read_text())
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "_INTENT_ALIASES"
                        for t in node.targets)):
            continue
        # THIRD READER OF THE SAME LITERAL, and the literal is gone. The map
        # was written out in three places that answered three different ways,
        # so it became one derivation in `skill_doors` — and this extractor,
        # hardened twice against reading too MUCH of the source, then failed
        # because there was nothing left to read. A scan cannot see a map that
        # is computed, which is the whole reason to compute it.
        #
        # The assignment is still checked, and it is checked for the right
        # thing: that the gateway DERIVES rather than restates. A dict literal
        # coming back here is a fourth copy, and it fails.
        assert not isinstance(node.value, ast.Dict), (
            "_INTENT_ALIASES is a literal again — that is the fourth copy of "
            "a map that already answered three ways")
        assert ast.unparse(node.value) == "web_scan_aliases()", \
            ast.unparse(node.value)
        return dict(web_scan_aliases())
    raise AssertionError("_INTENT_ALIASES is not a plain assignment any more")


def test_the_alias_extractor_sees_the_map_and_ONLY_the_map():
    """The overrun this guards against is gone with the literal, and what
    replaced it is the thing worth pinning: the gateway reads one table."""
    al = _web_aliases()
    # The seven scan intents are the map. `status` LEFT it — it is a routed
    # intent with its own permission now, not an alias onto the account card.
    # `scan_deep_1h` and `scan_deep_1d` joined it when the router stopped
    # folding 1h into the 15m ladder card: the sweep runs those timeframes and
    # the ladder has no mode for them.
    assert set(al) == {"scan_scalp", "scan_swing", "scan_intraday",
                       "scan_deep", "scan_full",
                       "scan_deep_1h", "scan_deep_1d"}, al
    for stray in ("skill", "surface", "intent", "reply_html"):
        assert stray not in al, f"{stray} is not an alias; the reader overran"


def test_no_web_intent_can_fall_through_to_the_chat_model():
    """Same guard as the Telegram one, on the other transport.

    Registered, aliased to something registered, handled by prefix, or caught
    by the unavailable branch. Never silently answered by an LLM.
    """
    registry = build_default_registry()
    src = GATEWAY.read_text()
    aliases = _web_aliases()
    prefixes = re.findall(r'intent\.skill\.startswith\(\s*["\']([\w_]+)["\']', src)

    unreachable = []
    for skill in sorted(_emitted_skills()):
        if registry.get(aliases.get(skill, skill)) is not None:
            continue
        if any(skill.startswith(p) for p in prefixes):
            continue
        unreachable.append(skill)

    # The unavailable branch is what makes the remainder honest rather than
    # invisible, so it must exist for this list to be allowed to be non-empty.
    assert "skill_unavailable_notice" in src, (
        f"web intents {unreachable} reach no skill and there is no unavailable "
        "branch — the LLM answers them")


def test_the_web_unavailable_branch_precedes_the_chat_fallback():
    """Placement is the fix. After the fallback it is dead code."""
    src = GATEWAY.read_text()
    notice = src.index("skill_unavailable_notice(")
    fallback = src.index("# Fallback: LLM chat")
    assert notice < fallback, (
        "the web unavailable notice sits after the LLM fallback, so chat "
        "answers first and the notice never runs")


def test_the_web_branch_records_the_same_memory_as_telegram():
    """One vocabulary across surfaces, or a shared history contradicts itself.

    Both write into the SAME conversation store keyed by telegram id, so a web
    turn recorded as FAILED and a Telegram turn recorded as UNAVAILABLE would
    have the model reading two different accounts of one event.
    """
    src = GATEWAY.read_text()
    assert "skill_unavailable_memory" in src, (
        "the web branch tells the user honestly and records nothing, which is "
        "the gap skill_failure_memory was written to close on the other side")


# ── 7. The whole-market question, which named no coin and reached no rule ──
#
# "How is the market" classified as nothing, reached the chat model, and was
# answered "I can't see the price or read a chart" (live, web AI Analyst,
# December 2026). The short forms did not get that far: "how's the market",
# "how are markets" and "market update" are three words or fewer with no word
# the social gate's vocabulary knows, so they were greeted. One rule claims
# both, because the gate sweeps the rule table before it decides.

WHOLE_MARKET = [
    "How is the market", "how's the market today", "how are markets",
    "market update", "how's crypto doing",
    # the rest of the family, each driven red on the commit before the rule
    "how's the market", "hows the market", "how is the market now",
    "how is the market doing", "how is the market looking",
    "how are the markets", "how's crypto today", "how is the crypto market",
    "market today", "market summary", "market sentiment", "market mood",
    "hey, how's the market today?", "give me a market update",
    "what's the market sentiment",
]

# RED HERRING: every one of these carries the same words and is a different
# question. An object the scan card cannot answer for (a coin, a sector, a
# window), or a concept the model explains. None routed to the scan before the
# rule and none may after it: a whole-market card over "how is the market for
# ETH" is a confident answer to a question nobody asked.
NOT_THE_WHOLE_MARKET = [
    "how is the market for ETH", "how is the btc market",
    "market update on SOL", "how's the nft market",
    "how is the market cap calculated", "how is the market maker paid",
    "what is market sentiment", "how does the market work",
    "how's the market been this week", "how is the stock market",
    "post-mortem of the market today",
]


@pytest.mark.parametrize("text", WHOLE_MARKET)
def test_a_whole_market_question_routes_to_the_scan(router, text):
    skill, conf = _skill(router, text)
    assert skill == "scan_market", (
        f"{text!r} routed to {skill!r}. It names no coin and asks how the "
        "market stands, which is the scan's question; anywhere else it is "
        "answered by a model that has read no market")
    assert conf >= 0.8, f"{text!r} matched at {conf}, below the dispatch bar"


@pytest.mark.parametrize("text", NOT_THE_WHOLE_MARKET)
def test_a_market_question_with_an_object_is_not_the_whole_market(router, text):
    skill, _ = _skill(router, text)
    assert skill != "scan_market", (
        f"{text!r} was answered with the whole-market scan. It names an "
        "object or asks about a concept; the rule is anchored at the end of "
        "the message so that it cannot claim these")


def test_the_whole_market_rule_did_not_reach_into_ordinary_english(router):
    """The two the rule's nearest neighbours are, held by name. Neither is a
    chart request, and "how about tomorrow" is not a market question either."""
    assert _skill(router, "how about tomorrow")[0] not in ("analyze_asset", "scan_market")
    assert _skill(router, "check the market")[0] != "analyze_asset"


def test_a_whole_market_question_is_the_same_intent_as_scan_the_market(router):
    """Both dispatchers branch on the IntentResult, so the same result is the
    same path: nothing new to wire on Telegram or in the gateway."""
    asked = router.classify_rules("How is the market")
    typed = router.classify_rules("scan the market")
    assert (asked.skill, asked.kwargs, asked.confidence, asked.matched) == \
        (typed.skill, typed.kwargs, typed.confidence, typed.matched)


def test_the_anonymous_chat_gates_it_instead_of_improvising():
    """`needs_live_market_data` is built on this table, so the public chat,
    which has no feed, answers its scan gate rather than a guess. Both arms:
    the concept question still reaches the model there."""
    from bot.nlp.intent_router import needs_live_market_data
    assert needs_live_market_data("How is the market") is True
    assert needs_live_market_data("how is the market cap calculated") is False


def _scan_registry(ran: list):
    """A registry whose skills record their own name when run."""
    from types import SimpleNamespace

    def _get(name):
        async def _execute(engine, **kwargs):
            ran.append((name, kwargs))
            return "<b>MARKET SCAN CARD</b>"
        return SimpleNamespace(execute=_execute)
    return SimpleNamespace(get=_get)


def test_the_web_chat_answers_it_with_the_scan_card_and_no_model(monkeypatch):
    """The AI Analyst's door, driven: `_chat_turn` runs `scan_market` and
    relays its card. The model is not asked."""
    from tests.test_a_routed_answer_is_in_the_transcript import _web, _web_turn
    ug, handler = _web(monkeypatch)
    ran: list = []
    handler.registry = _scan_registry(ran)
    body = _web_turn(ug, handler, "How is the market")
    assert [name for name, _ in ran] == ["scan_market"], ran
    assert body["intent"] == "scan_market"
    assert body["reply_html"] == "<b>MARKET SCAN CARD</b>"
    assert handler._llm_chat.calls == [], "the model answered a routed scan"


def test_the_web_chat_still_hands_the_concept_question_to_the_model(monkeypatch):
    """The other arm, on the same harness: a stub registry that would run
    anything is not what sent the turn above to the scan."""
    from tests.test_a_routed_answer_is_in_the_transcript import _web, _web_turn
    ug, handler = _web(monkeypatch)
    ran: list = []
    handler.registry = _scan_registry(ran)
    body = _web_turn(ug, handler, "how is the market cap calculated")
    assert ran == [] and body["intent"] == "chat"
    assert len(handler._llm_chat.calls) == 1


@pytest.fixture(name="tg_bot")
def _tg_bot(tmp_path):
    """The halt suite's handler through its own fixture function, so there is
    no second copy of the stub to drift."""
    from tests.test_a_halt_is_the_operators_own_sentence import bot as _halt_bot
    yield from _halt_bot.__wrapped__(tmp_path)


@pytest.mark.asyncio
async def test_telegram_answers_it_with_the_scan_and_no_model(tg_bot):
    from tests.test_free_text_obeys_the_role_gate import OPERATOR, _update
    from tests.test_one_answer_shape_per_turn import _Recorder
    rec = _Recorder()
    tg_bot._llm_chat = rec
    ran: list = []
    tg_bot.registry = _scan_registry(ran)
    await tg_bot._handle_message(_update(OPERATOR, "How is the market"), None)
    assert [name for name, _ in ran] == ["scan_market"], (ran, tg_bot.sent)
    assert rec.calls == [], "the model answered a routed scan"
    assert any("MARKET SCAN CARD" in str(s) for s in tg_bot.sent), tg_bot.sent


# The prompt backstop, for the phrasings the rule does not claim. A prompt is
# an instruction and not a guarantee, which is why the rule above is the fix
# and this is the second line. What can be held is that the instruction is
# there, says the honest thing, and names a door that opens.

def _whole_market_bullet() -> str:
    bullets = [b for b in TelegramHandler._CHAT_SYSTEM_PROMPT.split("\n- ")
               if "market as a whole" in b]
    assert len(bullets) == 1, f"{len(bullets)} bullets speak for the whole market"
    return bullets[0]


def test_the_chat_prompt_answers_a_whole_market_question_from_its_own_block():
    rule = _whole_market_bullet()
    assert "LIVE MARKET block lists prices" in rule
    assert "BTC and ETH" in rule and "age its row carries" in rule
    assert "Never answer that you cannot see prices while that block lists them" in rule
    # Two prices are not a market read, and the rule must not let them be one.
    assert "not a read of the whole market" in rule
    # ...and it grants nothing when nothing was read.
    assert "absent or lists no prices, the rule above applies unchanged" in rule
    # After the rule it refines, in the same document.
    prompt = TelegramHandler._CHAT_SYSTEM_PROMPT
    assert prompt.index("The ONLY prices you know") < prompt.index("market as a whole")


def test_the_door_the_backstop_names_is_one_the_router_opens(router):
    """A sentence that names a door claims it works."""
    assert "'scan the market'" in _whole_market_bullet()
    assert _skill(router, "scan the market") == ("scan_market", 1.0)
