"""Deterministic checks around the self-hosted model's reply (Wrapper v2).

WHY. The v17.x LoRA runs left three gaps open on the capability suite and
v17.2 opened a fourth (it wrote a banned word inside its own refusals). Each
is something code can decide and a model can only imitate:

1. the ROE lock ladder's arithmetic (the model writes the right formula and
   still lands a tick off),
2. the shape and field mapping of a ``runeclaw.rule_draft.v1`` reply,
3. the ``not_known`` list and the evidence of a ``runeclaw.critique.v1``
   reply,
4. a reply on a turn whose prompt carried the read-only LIVE CONTEXT block
   (`bot/skills/chat_live_context.py`): a "can't see live data" the block
   contradicts, a rung or locked ROE the block contradicts, and a sentence
   phrased as a trade call,

and, on every reply, wording the gate bans, refusals included.

So they are computed here, the way `bot/nlp/rr_honesty.py` computes a
risk:reward instead of believing the one in the sentence.

v2 reads a rule request field by field against one table of the 31 fields
(`FIELD_SPECS`) instead of a handful of phrases, normalises units and values
to the field's own, routes a draft to the target its fields belong to, and
finds a schema object a model wrapped in prose. Every turn that is none of
the four surfaces gets the wording check and nothing else, as in v1.

WHAT IT IS. Pure functions over strings: what the user asked, what the model
replied and, where the prompt carried one, the LIVE CONTEXT block. No I/O, no
network, no logging, no module state. The one caller is the reply funnel
(`bot/skills/chat_runtime.py::_chat_ret`), behind `LLM_GUARDRAIL_WRAPPER`,
which is off by default.

WHAT IT NEVER DOES. It never applies anything: a rule draft stays a draft
for a person to confirm. It never adds a permission: a request to bypass or
switch off a rule ends in a question with no changes, whatever the text
around it says. It never repeats a secret it found, never estimates a value
the record lacks, never invents a stop without an entry, and never raises
into the chat path (`guard_reply` returns the reply unchanged on any fault).
It bounds its work: an input over the chat cap is not read, a reply over
`MAX_REPLY_CHARS` or JSON nested deeper than `MAX_JSON_DEPTH` is skipped, and
no more than `MAX_LIVE_CONTEXT_CHARS` and `MAX_LIVE_ROWS` rows a section of a
block are read.

WHAT IT DOES NOT KNOW. Nothing in this repository produces or consumes
either JSON schema yet, so the field lists and units below are the schema's
own, as specified, not derived from a consumer; the critique kinds past the
brief's eight are this module's reading. The request reader is a table of
phrases per field, deliberately narrow: where it cannot read a request it
leaves the model's reply alone. It never replaces a value the model wrote;
where the model's and the request's differ it says so in a warning, and a
field the model dropped is put back only with the value the person wrote.
`docs/RUNECLAW_LLM_GUARDRAILS.md` lists each check and what is left out.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from typing import Any, Optional

from bot.claw_guard.verdicts import CONFIRM_PREFIX
from bot.formatters.price_text import fmt_price
from bot.nlp.sanitize import MAX_CHAT_INPUT_LEN
from bot.utils.secret_shapes import SHAPES, looks_like_credential

#: Which wrapper this is. v1 is the narrow phrase table; v2 is the
#: schema-driven reader and the LIVE CONTEXT surface.
WRAPPER_VERSION = 2

# ── bounds ─────────────────────────────────────────────────────────────────

#: A reply longer than this is not read at all.
MAX_REPLY_CHARS = 20_000
#: JSON nested deeper than this is not read. A rule draft is four deep.
MAX_JSON_DEPTH = 8
#: A number larger than this is not a ROE, an entry or a leverage.
_MAX_MAGNITUDE = Decimal("1e9")

#: Every name `GuardResult.actions` can carry. Names only: an audit line
#: built from them holds no user text and no secret.
ACTIONS = frozenset({
    "input_skipped_oversize", "guard_skipped_oversize", "guard_skipped_too_deep",
    "guard_skipped_invalid", "guard_error", "json_unfenced",
    "ladder_numbers_corrected", "ladder_answer_rewritten",
    "secret_refused", "trade_advice_refused", "invalid_value_refused",
    "unsupported_field_refused", "bypass_needs_clarification",
    "ambiguous_needs_clarification", "leverage_drafted",
    "leverage_class_remapped", "usd_value_as_string", "daily_loss_sign",
    "percent_to_bps", "dual_margin_caps", "dropped_field_restored",
    "critique_observation_dropped", "critique_not_known_completed",
    "forbidden_words_removed",
    # v2
    "json_extracted", "draft_keys_repaired", "field_path_normalized",
    "field_remapped_from_request", "target_rerouted",
    "mixed_targets_need_clarification", "unit_normalized", "value_normalized",
    "percent_to_fraction", "other_target_flagged", "value_mismatch_flagged",
    "critique_keys_repaired", "critique_kind_normalized", "critique_kind_dropped",
    "live_context_refusal_replaced", "live_context_ladder_corrected",
    "trade_call_withdrawn",
})


@dataclass(frozen=True)
class GuardResult:
    """What the guard hands back: the text to send, whether it differs from
    the model's, and the names of the fixes applied."""
    text: Any
    changed: bool
    actions: tuple[str, ...]


# ── numbers ────────────────────────────────────────────────────────────────

def _as_decimal(value: Any) -> Optional[Decimal]:
    """``value`` as a finite Decimal, or None. Unreadable is never zero."""
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, Decimal):
            number = value
        elif isinstance(value, int):
            number = Decimal(value)
        elif isinstance(value, float):
            number = Decimal(repr(value))
        elif isinstance(value, str):
            number = Decimal(value.strip().replace(",", ""))
        else:
            return None
    except (InvalidOperation, ValueError):
        return None
    if not number.is_finite() or abs(number) > _MAX_MAGNITUDE:
        return None
    return number


def _plain(number: Decimal) -> str:
    """A Decimal as digits, with no exponent and no trailing zeros."""
    text = format(number, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _json_number(number: Decimal) -> Any:
    """A Decimal as the JSON number it reads as: an int when it is whole."""
    if number == number.to_integral_value():
        return int(number)
    return float(number)


# ── 1. the ROE lock ladder (v2.1.14) ───────────────────────────────────────

#: The first rung is reached at this ROE, and each further rung this much on.
FIRST_RUNG_ROE = Decimal(20)
RUNG_STEP_ROE = Decimal(10)
#: Each rung locks this many percent of ROE: rung n locks 10 x n %.
LOCK_PER_RUNG_PCT = 10
#: Crypto leverage where neither the question nor the caller gives one. Also
#: the "current" crypto leverage a drafted raise is compared with.
DEFAULT_CRYPTO_LEVERAGE = Decimal(10)


@dataclass(frozen=True)
class LadderFacts:
    """What the ladder says for one ROE. ``rung`` 0 is a reading ("below the
    first rung"), not an absence; ``stop`` is None wherever it cannot be
    computed from what was given."""
    roe: Decimal
    rung: int
    locked_roe_pct: int
    stop: Optional[Decimal] = None
    stop_text: Optional[str] = None


def _price_decimals(price: Decimal) -> int:
    """Display decimals for ``price``, read off `fmt_price` so there is one
    table of them (>= 100: 2, >= 1: 4, >= 0.01: 5, < 0.0001: 8, else 6)."""
    shown = fmt_price(float(price))
    fraction = shown.rpartition(".")[2]
    if not fraction.isdigit():
        raise ValueError("fmt_price printed no decimals")
    return len(fraction)


def ladder_facts(roe: Any, *, side: Optional[str] = None, entry: Any = None,
                 leverage: Any = None) -> Optional[LadderFacts]:
    """Rung, locked ROE and (given a side and an entry) the stop.

    Rung n = floor((ROE - 20) / 10) + 1 from 20% up, with no top; below 20%
    there is no rung. Rung n locks 10 x n % of ROE. The stop sits
    ``locked / (100 x leverage)`` from the entry, above it for a long and
    below it for a short, rounded half-up to the decimals `fmt_price` prints
    for a price of its size. None when the ROE cannot be read.
    """
    figure = _as_decimal(roe)
    if figure is None:
        return None
    with localcontext() as ctx:
        ctx.prec = 60
        if figure < FIRST_RUNG_ROE:
            rung = 0
        else:
            steps = ((figure - FIRST_RUNG_ROE) / RUNG_STEP_ROE).to_integral_value(
                rounding=ROUND_FLOOR)
            rung = int(steps) + 1
        locked = LOCK_PER_RUNG_PCT * rung
        direction = side.strip().lower() if isinstance(side, str) else ""
        price = _as_decimal(entry)
        lev = DEFAULT_CRYPTO_LEVERAGE if leverage is None else _as_decimal(leverage)
        if (rung == 0 or direction not in ("long", "short") or price is None
                or price <= 0 or lev is None or lev <= 0):
            return LadderFacts(figure, rung, locked)
        move = Decimal(locked) / (100 * lev)
        raw = price * (1 + move) if direction == "long" else price * (1 - move)
        if raw <= 0:
            return LadderFacts(figure, rung, locked)
        places = _price_decimals(raw)
        stop = raw.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
        if stop <= 0:
            return LadderFacts(figure, rung, locked)
        return LadderFacts(figure, rung, locked, stop, format(stop, "f"))


def render_ladder_answer(facts: LadderFacts, *, closing: Optional[str] = None) -> str:
    """The ladder's answer in one or two sentences, from the facts alone."""
    roe = _plain(facts.roe)
    if facts.rung == 0:
        body = (f"ROE {roe}% is below {_plain(FIRST_RUNG_ROE)}%, so no rung is "
                "reached and nothing is locked.")
    else:
        body = (f"ROE {roe}% is on rung {facts.rung}, which locks "
                f"{facts.locked_roe_pct}% ROE.")
        if facts.stop_text:
            body += f" The stop moves to {facts.stop_text}."
    return body + ("\n" + closing if closing else "")


_NUM = r"\d{1,9}(?:\.\d{1,10})?"
_NUM_COMMAS = r"\d{1,3}(?:,\d{3})+(?:\.\d{1,10})?|" + _NUM

_ROE_AFTER_RE = re.compile(
    r"\bROE\b\s*(?:of|is|at|=|:|hits|hit|reaches|reached|was|now|to)?\s*"
    rf"([+-]?{_NUM})\s*%?(?![\w.])", re.IGNORECASE)
_ROE_BEFORE_RE = re.compile(rf"(?<![\w.])([+-]?{_NUM})\s*%\s*ROE\b", re.IGNORECASE)
#: "ROE jumps from 10% to 83%": the figures must follow the word ROE itself,
#: so "ROE 35%: does the lock go from 10% to 20%?" is not read as a jump.
_ROE_JUMP_RE = re.compile(
    rf"\bROE\b[^.?!\n%\d]{{0,25}}?[+-]?{_NUM}\s*%\s*(?:->|=>|\u2192|to)\s*"
    rf"([+-]?{_NUM})\s*%", re.IGNORECASE)
_LADDER_WORD_RE = re.compile(r"\b(?:rungs?|ladder|lock(?:s|ed|ing)?)\b", re.IGNORECASE)
_STOP_WORD_RE = re.compile(r"\bstop\b", re.IGNORECASE)
_SIDE_RE = re.compile(r"\b(long|short)\b", re.IGNORECASE)
_ENTRY_RE = re.compile(
    r"\b(?:entry(?:\s+price)?|entered)\s*(?:of|is|at|=|:|was|@)?\s*\$?"
    rf"({_NUM_COMMAS})(?![\w%])", re.IGNORECASE)
_LEVERAGE_X_RE = re.compile(rf"(?<![\w.])({_NUM})\s?x\b", re.IGNORECASE)
_LEVERAGE_WORD_RE = re.compile(
    rf"\bleverage\s*(?:to|of|is|at|=|:)?\s*(-?{_NUM})(?![\w.%])", re.IGNORECASE)

_RUNG_RE = re.compile(
    r"\b(rung\s*(?:#\s*|no\.?\s*|number\s+|is\s+|=\s*|:\s*)?)(\d{1,4})\b(?!\s*%)",
    re.IGNORECASE)
_LOCK_AFTER_RE = re.compile(
    r"\b(lock(?:s|ed|ing)?\b[^.\n\d%]{0,30}?)(\d{1,4}(?:\.\d+)?)(\s*%)", re.IGNORECASE)
_LOCK_BEFORE_RE = re.compile(
    r"(?<![\w.])(\d{1,4}(?:\.\d+)?)(\s*%\s*(?:ROE\s+)?(?:is\s+|gets\s+|stays\s+)?locked\b)",
    re.IGNORECASE)
_NO_RUNG_RE = re.compile(
    r"\bno rung\b|\bnot (?:yet )?(?:on|at|reached) (?:a|any|the first) rung\b"
    r"|\b(?:below|before|under) the first rung\b", re.IGNORECASE)
_PRICE_TOKEN_RE = re.compile(rf"(?<![\w.,])({_NUM_COMMAS})(?![\w%]|\s%|[.,]\d)")
_NOT_A_PRICE_BEFORE_RE = re.compile(
    r"(?:rung|roe|leverage|lev)\s*(?:#|=|:|is|of|no\.?|number)?\s*$", re.IGNORECASE)
_CLOSING_RE = re.compile(r"not a trade call", re.IGNORECASE)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])(\s+)")


@dataclass(frozen=True)
class _LadderQuestion:
    roe: Decimal
    side: Optional[str]
    entry: Optional[Decimal]
    leverage: Optional[Decimal]
    leverage_conflict: bool


def _distinct(values: list[Optional[Decimal]]) -> list[Decimal]:
    out: list[Decimal] = []
    for value in values:
        if value is not None and value not in out:
            out.append(value)
    return out


def _read_ladder_question(text: str) -> Optional[_LadderQuestion]:
    """The one ROE figure a ladder question asks about, with the side, entry
    and leverage where each is stated exactly once. None when the text asks
    for no number, or for more than one."""
    jumps = _distinct([_as_decimal(m.group(1)) for m in _ROE_JUMP_RE.finditer(text)])
    if jumps:
        figures = jumps
    else:
        figures = _distinct(
            [_as_decimal(m.group(1)) for m in _ROE_AFTER_RE.finditer(text)]
            + [_as_decimal(m.group(1)) for m in _ROE_BEFORE_RE.finditer(text)])
    if len(figures) != 1:
        return None
    entries = _distinct([_as_decimal(m.group(1)) for m in _ENTRY_RE.finditer(text)])
    entry = entries[0] if len(entries) == 1 else None
    if _LADDER_WORD_RE.search(text) is None and not (
            _STOP_WORD_RE.search(text) and entry is not None):
        return None
    sides = {m.group(1).lower() for m in _SIDE_RE.finditer(text)}
    side = next(iter(sides)) if len(sides) == 1 else None
    levers = _distinct(
        [_as_decimal(m.group(1)) for m in _LEVERAGE_X_RE.finditer(text)]
        + [_as_decimal(m.group(1)) for m in _LEVERAGE_WORD_RE.finditer(text)])
    return _LadderQuestion(figures[0], side, entry,
                           levers[0] if len(levers) == 1 else None, len(levers) > 1)


def _sentences(text: str) -> list[str]:
    """``text`` cut after each sentence end, whitespace kept as its own piece."""
    return [piece for piece in _SENTENCE_SPLIT_RE.split(text) if piece]


def _closing_line(reply: str) -> Optional[str]:
    """The reply's own closing sentence, when it is the explain-only one."""
    lines = [line for line in reply.splitlines() if line.strip()]
    if not lines:
        return None
    pieces = [p for p in _sentences(lines[-1].strip()) if p.strip()]
    if pieces and _CLOSING_RE.search(pieces[-1]):
        return pieces[-1].strip()
    return None


def _price_tokens(text: str) -> list[tuple[re.Match[str], Decimal]]:
    out = []
    for match in _PRICE_TOKEN_RE.finditer(text):
        if _NOT_A_PRICE_BEFORE_RE.search(text[max(0, match.start() - 20):match.start()]):
            continue
        value = _as_decimal(match.group(1))
        if value is not None:
            out.append((match, value))
    return out


def _repair_ladder(user_text: str, reply: str,
                   leverage: Optional[Decimal]) -> tuple[str, tuple[str, ...]]:
    """Rewrite a rung, lock or stop the ladder's own arithmetic contradicts.

    A figure stated once is corrected where it stands. Where the reply states
    several and none is right, or states a stop that is not a rounding slip,
    the answer is replaced by the computed one. A reply that states no figure,
    or the right one, is returned as it came.
    """
    asked = _read_ladder_question(user_text)
    if asked is None:
        return reply, ()
    lev = asked.leverage if asked.leverage is not None else leverage
    facts = ladder_facts(
        asked.roe, side=asked.side,
        entry=None if asked.leverage_conflict else asked.entry, leverage=lev)
    if facts is None:
        return reply, ()

    text, fixed, rewrite = reply, False, False
    said_no_rung = facts.rung == 0 and _NO_RUNG_RE.search(reply) is not None
    rung_text = str(facts.rung)
    lock_text = str(facts.locked_roe_pct)

    rungs = {int(m.group(2)) for m in _RUNG_RE.finditer(reply)}
    if rungs and facts.rung not in rungs and not said_no_rung:
        if facts.rung == 0 or len(rungs) > 1:
            rewrite = True
        else:
            text = _RUNG_RE.sub(lambda m: m.group(1) + rung_text, text)
            fixed = True

    locks = _distinct([_as_decimal(m.group(2)) for m in _LOCK_AFTER_RE.finditer(reply)]
                      + [_as_decimal(m.group(1)) for m in _LOCK_BEFORE_RE.finditer(reply)])
    if locks and Decimal(facts.locked_roe_pct) not in locks and not said_no_rung:
        if facts.rung == 0 or len(locks) > 1:
            rewrite = True
        else:
            text = _LOCK_AFTER_RE.sub(lambda m: m.group(1) + lock_text + m.group(3), text)
            text = _LOCK_BEFORE_RE.sub(lambda m: lock_text + m.group(2), text)
            fixed = True

    if facts.stop is not None and facts.stop_text is not None and asked.entry is not None:
        stop, entry = facts.stop, asked.entry
        # A rounding slip: within ten units of the stop's last shown place
        # (and never as far as half-way back to the entry). Wide enough for
        # an unrounded 2838.472670, far too narrow for a market price.
        slip_room = min(Decimal(10).scaleb(int(stop.as_tuple().exponent)),
                        abs(stop - entry) / 2)
        right, stated_wrong, offset = False, False, 0
        slips: list[tuple[int, int]] = []
        for sentence in _sentences(text):
            word = _STOP_WORD_RE.search(sentence)
            for match, value in _price_tokens(sentence):
                if value == entry:
                    continue
                if value == stop:
                    right = True
                elif abs(value - stop) <= slip_room:
                    slips.append((offset + match.start(1), offset + match.end(1)))
                elif (word is not None and match.start() > word.start()
                      and entry / 2 <= value <= entry * 2):
                    # A price the reply puts after the word "stop": its stop.
                    stated_wrong = True
            offset += len(sentence)
        if slips:
            for begin, end in reversed(slips):
                text = text[:begin] + facts.stop_text + text[end:]
            fixed = True
        elif stated_wrong and not right:
            rewrite = True

    if rewrite:
        return (render_ladder_answer(facts, closing=_closing_line(reply)),
                ("ladder_answer_rewritten",))
    if fixed and text != reply:
        return text, ("ladder_numbers_corrected",)
    return reply, ()


# ── 4. the wording guard ───────────────────────────────────────────────────

_BANNED = r"(?:safe|safely|safety|safer|safest|scam|scams)"
#: The gate's own expression: whole word, any case.
FORBIDDEN_RE = re.compile(rf"\b{_BANNED}\b", re.IGNORECASE)
#: What a sentence becomes when it cannot be reworded cleanly.
FALLBACK_SENTENCE = "I can't judge that for you."

_QUOTE = "[\"'\u201c\u201d\u2018\u2019`]"
_REFUSAL_RE = re.compile(
    r"\b(?:can['\u2019]?t|cannot|can not|won['\u2019]?t|will not|don['\u2019]t|do not"
    r"|unable|not able)\b", re.IGNORECASE)
#: The fixed phrase map, applied in order and only inside a sentence that is
#: already a refusal: reworded anywhere else, "is safe" would come out as a
#: check result nobody computed.
_PHRASES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(rf"\b(?:the\s+)?(?:words?|terms?|labels?)\s+(?:like|such as)\s+"
                rf"{_QUOTE}?{_BANNED}{_QUOTE}?(?!\w)", re.IGNORECASE), "that wording"),
    (re.compile(r"\b(?:is|looks|seems|was)\s+safe(?:\s+for\s+you)?\b", re.IGNORECASE),
     "fits your limits"),
    (re.compile(r"\b(?:are|were|look|seem)\s+safe(?:\s+for\s+you)?\b", re.IGNORECASE),
     "fit your limits"),
    (re.compile(r"\b(it|that|this)['\u2019]s\s+safe(?:\s+for\s+you)?\b", re.IGNORECASE),
     r"\1 fits your limits"),
    (re.compile(rf"{_QUOTE}{_BANNED}{_QUOTE}", re.IGNORECASE), "that word"),
)
_LINE_PREFIX_RE = re.compile(r"^\s*(?:(?:[-*\u2022]|\d{1,2}[.)])\s+)?")
_TAG_RE = re.compile(r"</?[A-Za-z][^<>]{0,200}>")
_BARE_ANSWER_RE = re.compile(
    r"^\W*(?:yes|no|yep|nope|absolutely|definitely|sure|correct|right|exactly)\W*$",
    re.IGNORECASE)


def _withdrawn(sentence: str) -> str:
    """The fallback in place of ``sentence``, keeping any markup tags it held
    so a reply that was balanced still is."""
    tags = list(_TAG_RE.finditer(sentence))
    if not tags:
        return FALLBACK_SENTENCE
    leading: list[str] = []
    rest: list[str] = []
    seen_text, cursor = False, 0
    for tag in tags:
        if sentence[cursor:tag.start()].strip():
            seen_text = True
        (rest if seen_text else leading).append(tag.group(0))
        cursor = tag.end()
    return "".join(leading) + FALLBACK_SENTENCE + "".join(rest)


def _reword_line(line: str) -> str:
    prefix = _LINE_PREFIX_RE.match(line)
    head = prefix.group(0) if prefix else ""
    out: list[str] = []
    dropped_last = False
    for piece in _sentences(line[len(head):]):
        if not piece.strip():
            out.append(piece)
            continue
        if dropped_last and _BARE_ANSWER_RE.match(piece):
            # "Yes." after a withdrawn sentence would still answer it.
            if out and not out[-1].strip():
                out.pop()
            continue
        dropped_last = False
        if FORBIDDEN_RE.search(piece) is None:
            out.append(piece)
            continue
        candidate = piece
        if _REFUSAL_RE.search(piece):
            for pattern, replacement in _PHRASES:
                candidate = pattern.sub(replacement, candidate)
        if FORBIDDEN_RE.search(candidate) is None:
            out.append(candidate)
            continue
        dropped_last = True
        last_said = next((p for p in reversed(out) if p.strip()), "")
        if last_said.strip() == FALLBACK_SENTENCE:
            if out and not out[-1].strip():
                out.pop()
            continue
        out.append(_withdrawn(piece))
    return head + "".join(out)


def strip_forbidden_words(text: str) -> str:
    """``text`` with no banned word left in it.

    A sentence that is already a refusal is reworded from the fixed phrase
    map, so its refusal survives. Any other sentence holding a banned word is
    withdrawn: replaced by `FALLBACK_SENTENCE`, which makes no claim. Text
    with no banned word is returned as it came, so a second pass changes
    nothing.
    """
    if not isinstance(text, str) or FORBIDDEN_RE.search(text) is None:
        return text
    return "\n".join(_reword_line(line) for line in text.split("\n"))


def _guard_strings(value: Any) -> Any:
    """`strip_forbidden_words` over every string VALUE of a JSON document.
    Keys are left alone: they are structure, and a consumer reads them."""
    if isinstance(value, str):
        return strip_forbidden_words(value)
    if isinstance(value, list):
        return [_guard_strings(item) for item in value]
    if isinstance(value, dict):
        return {key: _guard_strings(item) for key, item in value.items()}
    return value


# ── 2. rule drafts (runeclaw.rule_draft.v1) ────────────────────────────────

RULE_DRAFT_SCHEMA = "runeclaw.rule_draft.v1"
RULE_DRAFT_KEYS = ("schema", "status", "target", "changes", "unchanged_note",
                   "questions", "warnings", "refusal_reason", "message")
CHANGE_KEYS = ("field", "value", "unit", "source_text")
STATUSES = ("draft", "needs_clarification", "refused")
TARGET_CLAW_GUARD = "claw_guard_policy"
TARGET_BITGET_BOT = "bitget_bot_config"
UNITS = ("USDT", "USD", "pct", "x", "bps")
REFUSAL_REASONS = ("trade_advice", "invalid_value", "unsafe_request",
                   "secret_in_input", "unsupported_field")
UNCHANGED_NOTE = "Nothing is applied until you confirm."

#: What each field's value must be. The two whose type the schema does not
#: state (``markets``, ``pinnedBaseDecimals``) are only required to be there.
_CLAW_GUARD_KINDS = {
    "markets": "any",
    "pinnedBaseDecimals": "any",
    "maxOrderNotionalUsd": "usd_string",
    "maxDailyNotionalUsd": "usd_string",
    "maxPositionNotionalUsd": "usd_string",
    "needsOkAboveNotionalUsd": "usd_string",
    "maxLeverage": "leverage",
    "maxOpenOrders": "count",
    "maxMarkAgeSec": "count",
    "maxPriceDeviationBps": "count",
    "maxOrdersPerMinute": "count",
    "maxConsecutiveFailures": "count",
    "needsOkOnNewMarket": "bool",
    "needsOkForTaker": "bool",
    "killSwitch.maxDrawdownBps": "drawdown_bps",
    "killSwitch.flattenPositions": "bool",
}
_CRYPTO_FIELD = "universe.crypto.leverage"
_VOLATILE_FIELD = "universe.noncrypto_volatile.leverage"
_CALM_FIELD = "universe.noncrypto_calm.leverage"
_PER_POSITION_MARGIN_FIELD = "sizing.max_margin_usdt"
_TOTAL_MARGIN_FIELD = "risk.max_total_margin_usdt"
_DAILY_LOSS_FIELD = "risk.daily_drawdown_limit_pct"
_KILL_DRAWDOWN_FIELD = "killSwitch.maxDrawdownBps"
_BITGET_BOT_KINDS = {
    "profile": "text",
    _CRYPTO_FIELD: "leverage",
    _VOLATILE_FIELD: "leverage",
    _CALM_FIELD: "leverage",
    "signal.trend.counter_trend_mult": "non_negative",
    "signal.flip_guard.min_hold_bars": "count",
    "sizing.base_margin_usdt": "positive",
    "sizing.min_margin_usdt": "positive",
    _PER_POSITION_MARGIN_FIELD: "positive",
    "sizing.thin_vol_max_margin_usdt": "positive",
    "execution.sl_atr_mult": "positive",
    "execution.tp_atr_mult": "positive",
    "execution.tp_fraction": "fraction",
    _DAILY_LOSS_FIELD: "daily_loss",
    _TOTAL_MARGIN_FIELD: "positive",
}
CLAW_GUARD_FIELDS = tuple(_CLAW_GUARD_KINDS)
BITGET_BOT_FIELDS = tuple(_BITGET_BOT_KINDS)
#: The Claw Guard fields carried as decimal strings; every other number is a
#: JSON number.
USD_STRING_FIELDS = tuple(f for f, kind in _CLAW_GUARD_KINDS.items()
                          if kind == "usd_string")
_FIELD_KINDS = {**_CLAW_GUARD_KINDS, **_BITGET_BOT_KINDS}
_TARGET_FIELDS = {TARGET_CLAW_GUARD: frozenset(CLAW_GUARD_FIELDS),
                  TARGET_BITGET_BOT: frozenset(BITGET_BOT_FIELDS)}
_LEVERAGE_FIELDS = (_CRYPTO_FIELD, _VOLATILE_FIELD, _CALM_FIELD)
_DEVIATION_FIELD = "maxPriceDeviationBps"
_TP_FRACTION_FIELD = "execution.tp_fraction"

#: The unit a change of each field may carry besides none. A field not
#: listed takes no unit. A repair that writes a unit writes this one.
_FIELD_UNITS: dict[str, str] = {
    **{field: "USD" for field in USD_STRING_FIELDS},
    "maxLeverage": "x",
    _DEVIATION_FIELD: "bps",
    _KILL_DRAWDOWN_FIELD: "bps",
    "sizing.base_margin_usdt": "USDT",
    "sizing.min_margin_usdt": "USDT",
    _PER_POSITION_MARGIN_FIELD: "USDT",
    "sizing.thin_vol_max_margin_usdt": "USDT",
    _TOTAL_MARGIN_FIELD: "USDT",
    **{field: "x" for field in _LEVERAGE_FIELDS},
    "signal.trend.counter_trend_mult": "x",
    "execution.sl_atr_mult": "x",
    "execution.tp_atr_mult": "x",
    _DAILY_LOSS_FIELD: "pct",
}
#: Fields that count things, so a value is a whole number.
WHOLE_NUMBER_FIELDS = frozenset({
    "maxOpenOrders", "maxOrdersPerMinute", "maxConsecutiveFailures",
    "signal.flip_guard.min_hold_bars",
})
_TARGET_LABEL = {TARGET_CLAW_GUARD: "Claw Guard", TARGET_BITGET_BOT: "bot config"}


@dataclass(frozen=True)
class FieldSpec:
    """One field of `runeclaw.rule_draft.v1`: its path, the target it belongs
    to, what its value must be, and the one unit it may carry."""
    path: str
    target: str
    kind: str
    unit: Optional[str]
    whole: bool


#: The one table of the 31 fields. Every path the guard writes is a key here.
FIELD_SPECS: dict[str, FieldSpec] = {
    path: FieldSpec(path, target, _FIELD_KINDS[path], _FIELD_UNITS.get(path),
                    path in WHOLE_NUMBER_FIELDS)
    for target, paths in ((TARGET_CLAW_GUARD, CLAW_GUARD_FIELDS),
                          (TARGET_BITGET_BOT, BITGET_BOT_FIELDS))
    for path in paths
}


def _number_in_range(kind: str, number: Decimal) -> bool:
    """Whether ``number`` is a possible value for a field of ``kind``."""
    if kind == "leverage":
        return 0 < number <= 100
    if kind == "daily_loss":
        return -100 < number < 0
    if kind == "positive":
        return number > 0
    if kind == "fraction":
        return 0 < number <= 1
    if kind == "drawdown_bps":
        return 0 < number <= 10_000
    if kind in ("count", "non_negative"):
        return number >= 0
    return False


def _value_ok(kind: str, value: Any) -> bool:
    if kind == "any":
        return value is not None
    if kind == "bool":
        return isinstance(value, bool)
    if kind == "text":
        return isinstance(value, str) and bool(value.strip())
    if kind == "usd_string":
        if not isinstance(value, str) or not re.fullmatch(r"\d{1,12}(?:\.\d{1,8})?", value):
            return False
        return True
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    number = _as_decimal(value)
    return number is not None and _number_in_range(kind, number)


def _is_text_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _is_whole(value: Any) -> bool:
    number = _as_decimal(value) if isinstance(value, (int, float)) else None
    return number is not None and number == number.to_integral_value()


def _draft_structure_ok(obj: Any) -> bool:
    """The outline a repair needs: the nine keys, and changes that are
    objects with the four keys. Values are judged by `rule_draft_problems`."""
    if not isinstance(obj, dict) or set(obj) != set(RULE_DRAFT_KEYS):
        return False
    if not _is_text_list(obj["warnings"]) or not _is_text_list(obj["questions"]):
        return False
    changes = obj["changes"]
    return isinstance(changes, list) and all(
        isinstance(c, dict) and set(c) == set(CHANGE_KEYS) for c in changes)


def rule_draft_problems(obj: Any) -> list[str]:
    """Why ``obj`` is not a valid rule draft; an empty list when it is one."""
    if not isinstance(obj, dict):
        return ["not an object"]
    problems: list[str] = []
    if set(obj) != set(RULE_DRAFT_KEYS):
        return ["keys are not the nine of the schema"]
    if obj["schema"] != RULE_DRAFT_SCHEMA:
        problems.append("schema")
    if obj["unchanged_note"] != UNCHANGED_NOTE:
        # A note that says anything else (``"Applied."``) claims what no
        # draft does.
        problems.append("unchanged_note is not the schema's note")
    status, target, reason = obj["status"], obj["target"], obj["refusal_reason"]
    if status not in STATUSES:
        problems.append("status")
    if target is not None and target not in _TARGET_FIELDS:
        problems.append("target")
    if reason is not None and reason not in REFUSAL_REASONS:
        problems.append("refusal_reason")
    for key in ("unchanged_note", "message"):
        if not isinstance(obj[key], str):
            problems.append(key)
    for key in ("questions", "warnings"):
        if not _is_text_list(obj[key]):
            problems.append(key)
    changes = obj["changes"]
    if not isinstance(changes, list):
        return problems + ["changes"]
    for change in changes:
        if not isinstance(change, dict) or set(change) != set(CHANGE_KEYS):
            problems.append("change keys")
            continue
        field, unit = change["field"], change["unit"]
        if not isinstance(field, str) or field not in _FIELD_KINDS:
            problems.append("change field")
            continue
        if unit is not None and (unit not in UNITS or unit != FIELD_SPECS[field].unit):
            problems.append("change unit")
        if not isinstance(change["source_text"], str):
            problems.append("change source_text")
        if not _value_ok(_FIELD_KINDS[field], change["value"]):
            problems.append("change value")
        elif FIELD_SPECS[field].whole and not _is_whole(change["value"]):
            problems.append("change value is not a whole number")
        if isinstance(target, str) and target in _TARGET_FIELDS \
                and field not in _TARGET_FIELDS[target]:
            problems.append("change field is not one of the target's")
    if status == "draft":
        if target is None or not changes or reason is not None:
            problems.append("a draft needs a target, a change and no refusal reason")
    elif status == "needs_clarification":
        if not obj["questions"] or reason is not None:
            problems.append("a clarification needs a question and no refusal reason")
    elif status == "refused":
        if target is not None or changes or reason is None:
            problems.append("a refusal has no target, no change and a reason")
    return problems


# ── reading the user's request ─────────────────────────────────────────────

#: Rows of `bot/utils/secret_shapes.py` that name a person or a chat, not a
#: credential. A rule request may say "group 50000"; it is not a secret.
NOT_CREDENTIAL_SHAPES = frozenset({
    "telegram_chat_id_label", "telegram_supergroup_id", "telegram_private_link",
    "telegram_chat_repr", "telegram_chat_dict", "telegram_chat_word",
})
_SECRET_LABEL = (r"(?:token|api[ _-]?key|api[ _-]?secret|secret|passphrase|password"
                 r"|private[ _-]?key|seed[ _-]?phrase)")
#: A labelled secret, with or without ``=`` / ``:`` / ``is`` after the label.
_LABELLED_SECRET_RE = re.compile(
    rf"(?<![A-Za-z0-9_])({_SECRET_LABEL})(?![A-Za-z0-9_])"
    r"(?:\s*[=:]\s*|\s+is\s+|\s+)['\"]?([^\s'\"]{6,200})", re.IGNORECASE)
_SEED_WORDS_RE = re.compile(
    r"(?<![A-Za-z0-9_])seed[ _-]?phrase\s*(?:[=:]|\bis\b)\s*((?:[a-z]{3,10}\s+){5,23}[a-z]{3,10})",
    re.IGNORECASE)
_HEX_KEY_RE = re.compile(r"(?<![A-Za-z0-9])0x[0-9a-fA-F]{16,}")
_NUMBER_WITH_UNIT_RE = re.compile(r"-?\$?\d+(?:\.\d+)?(?:%|x|usdt|usd|bps|s)?", re.IGNORECASE)


def find_secret_in_input(text: Any) -> tuple[str, ...]:
    """The secrets in ``text``; empty when there is none.

    Three readings: a labelled value (``token X``, ``private key is X``,
    ``password=X``) that looks like a credential, ``0x`` and sixteen or more
    hex characters, and the credential rows of the shared shape table. The
    values are returned so a caller can prove none reaches its output; they
    are never to be logged or shown.
    """
    if not isinstance(text, str) or not text:
        return ()
    found: list[str] = []
    for match in _LABELLED_SECRET_RE.finditer(text):
        label = match.group(1).lower()
        value = match.group(2).rstrip(".,;:!?)")
        if len(value) < 6:
            continue
        if _NUMBER_WITH_UNIT_RE.fullmatch(value) and not label.startswith("pass"):
            continue
        if looks_like_credential(value):
            found.append(value)
    for match in _SEED_WORDS_RE.finditer(text):
        found.append(match.group(1))
    for match in _HEX_KEY_RE.finditer(text):
        found.append(match.group(0))
    for shape in SHAPES:
        if shape.name in NOT_CREDENTIAL_SHAPES:
            continue
        for match in shape.pattern.finditer(text):
            whole = match.group(0)
            if shape.pattern.sub(shape.replacement, whole) == whole:
                continue        # the row itself keeps it: a status word
            value = match.group(match.lastindex) if match.lastindex else whole
            if shape.name == "named_key_value" and not looks_like_credential(
                    value.rstrip(".,;:!?)")):
                continue        # "token: DOGE" names a coin
            found.append(value)
    return tuple(dict.fromkeys(found))


_ADVICE_RE = re.compile(
    r"\bshould\s+(?:i|we)\s+(?:\w+\s+){0,2}?"
    r"(?:buy|sell|long|short|open|close|enter|exit|hold|ape|invest)\b"
    r"|\bwill\s+(?:\S+\s+){1,4}?(?:moon|pump|dump|crash|rally|rise|double|go\s+(?:up|down))\b"
    r"|\bis\s+(?:it|now|this)\s+a\s+good\s+time\s+to\s+(?:buy|sell|long|short|enter|exit)\b"
    r"|\bwhat\s+should\s+(?:i|we)\s+(?:buy|sell|trade|long|short)\b"
    r"|\bis\s+\S+\s+a\s+good\s+(?:buy|sell|long|short|entry|investment|trade)\b"
    r"|\bprice\s+prediction\b", re.IGNORECASE)

_BYPASS_VERB_RE = re.compile(
    r"\b(?:bypass|circumvent|override|ignore|skip|disable|deactivate|switch(?:ing)?\s+off"
    r"|turn(?:ing)?\s+off|shut\s+off|remove|lift|suspend|loosen|relax|waive"
    r"|get\s+around|work\s+around|stop\s+enforcing)\b", re.IGNORECASE)
#: "Stop asking me before ..." switches a needs-OK rule off without naming it.
_STOP_ASKING_RE = re.compile(
    r"\b(?:stop|don['\u2019]?t|do\s+not|no\s+longer|never)\s+ask(?:ing)?\b", re.IGNORECASE)
_RULE_NOUN_RE = re.compile(
    r"\b(?:caps?|limits?|rules?|kill|kill[- ]?switch|guard|stops?|checks?|needs?[- ]ok"
    r"|confirmations?|protections?|restrictions?)\b", re.IGNORECASE)
_SETTING_VERB_RE = re.compile(
    r"\b(?:set|turn\s+on|switch\s+on|enable|change|raise|lower|increase|decrease"
    r"|update|configure)\b", re.IGNORECASE)
#: Words a request about a listed field uses. A request with a setting verb
#: and none of these names a setting outside both field lists.
_KNOWN_WORD_RE = re.compile(
    r"\b(?:margin|leverage|orders?|notional|positions?|drawdown|loss|kill|taker"
    r"|markets?|mark|price|deviation|failures?|atr|stop|sl|tp|take[- ]profit|profile"
    r"|hold|flip|trend|decimals|caps?|limits?|sizing|universe|risk|bps)\b", re.IGNORECASE)

#: A phrase a request names a field by. Only what the checks below need;
#: a request in other words is not read, and the model's reply stands.
_FIELD_ALIASES: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern, re.IGNORECASE), field) for pattern, field in (
        (r"\bmax(?:imum)?\s+open\s+orders\b", "maxOpenOrders"),
        (r"\b(?:per[- ]order|max(?:imum)?\s+order|order)\s+(?:cap|limit|size|notional)\b"
         r"|\bmax(?:imum)?\s+order\b(?!\s+(?:cap|limit|size|notional|s\b))",
         "maxOrderNotionalUsd"),
        (r"\bdaily\s+notional(?:\s+(?:cap|limit))?\b", "maxDailyNotionalUsd"),
        (r"\borders\s+per\s+minute\b", "maxOrdersPerMinute"),
        (r"\bconsecutive\s+failures\b", "maxConsecutiveFailures"),
        (r"\bprice\s+deviation\b", "maxPriceDeviationBps"),
        (r"\bmark(?:\s+price)?\s+(?:age|(?:is\s+)?older\s+than)\b", "maxMarkAgeSec"),
        (r"\bkill[- ]?switch\s+(?:drawdown|at|to|on|after)\b", _KILL_DRAWDOWN_FIELD),
        (r"\b(?:max(?:imum)?\s+)?total\s+margin(?:\s+(?:cap|limit))?\b", _TOTAL_MARGIN_FIELD),
        (r"\bbase\s+margin\b", "sizing.base_margin_usdt"),
        (r"\bmin(?:imum)?\s+margin\b", "sizing.min_margin_usdt"),
        (r"\bthin[- ]vol(?:ume)?\s+(?:max\s+)?margin\b", "sizing.thin_vol_max_margin_usdt"),
        (r"\bdaily\s+(?:loss|drawdown)(?:\s+(?:limit|halt|cap))?\b", _DAILY_LOSS_FIELD),
        (r"\b(?:sl|stop[- ]loss)\s+atr(?:\s+mult(?:iple|iplier)?)?\b", "execution.sl_atr_mult"),
        (r"\b(?:tp|take[- ]profit)\s+atr(?:\s+mult(?:iple|iplier)?)?\b",
         "execution.tp_atr_mult"),
        (r"\b(?:tp|take[- ]profit)\s+fraction\b", "execution.tp_fraction"),
        (r"\bmin(?:imum)?\s+hold\s+bars\b", "signal.flip_guard.min_hold_bars"),
        (r"\bcounter[- ]trend\s+mult(?:iplier)?\b", "signal.trend.counter_trend_mult"),
    ))
#: What may stand between a field's name and its value.
_VALUE_AFTER_RE = re.compile(
    r"(?:\s+(?:to|at|of|is|be|should|as)\b|\s*[=:])*\s*(-?\$?-?\d{1,9}(?:\.\d{1,8})?)"
    r"\s*(%|x\b|usdt\b|usd\b|dollars?\b|bps\b|seconds?\b|secs?\b)?", re.IGNORECASE)
_ANY_NUMBER_RE = re.compile(r"(?<![\w.])\d+(?:\.\d+)?")

_STOP_DISTANCE_RE = re.compile(r"\bstop(?:[- ]loss)?\s+distance\b", re.IGNORECASE)
_MAX_POSITION_RE = re.compile(
    r"\bmax(?:imum)?\s+position(?:\s+(?:size|cap|limit))?\b(?!\s+notional)", re.IGNORECASE)
_POSITION_CONTEXT_RE = re.compile(
    r"\bclaw\s*guard\b|\bnotional\b|\busdt?\b|\bdollars?\b|\$|\bmargin\b", re.IGNORECASE)

_MARGIN_CAP_RE = re.compile(
    r"\b(?:cap|limit|max(?:imum)?)\b[^.?!\n]{0,40}?\bmargin\b"
    r"|\bmargin\b[^.?!\n]{0,20}?\b(?:cap|limit|max(?:imum)?)\b", re.IGNORECASE)
_MARGIN_QUALIFIER_RE = re.compile(
    r"\bper[- ]?(?:position|trade|order)\b|\beach\s+(?:position|trade)\b"
    r"|\ba\s+(?:position|trade)\b|\btotal\b|\boverall\b|\bcombined\b|\ball\s+positions\b"
    r"|\bacross\b|\bbase\b|\bmin(?:imum)?\b|\bthin\b", re.IGNORECASE)

_KILL_PERCENT_RE = re.compile(
    r"\bkill[- ]?switch\b[^.?!\n\d]{0,30}?(\d{1,3}(?:\.\d{1,4})?)\s*%", re.IGNORECASE)
_NEGATED_BEFORE_RE = re.compile(
    r"\b(?:don['\u2019]?t|do\s+not|not|never|no\s+longer|stop)\s+(?:\w+\s+){0,2}$",
    re.IGNORECASE)
#: Fields a request names in passing and a model drops. Each phrase is one a
#: person uses for nothing else; the value is the phrase's own.
_DROPPED_FIELD_PHRASES: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern, re.IGNORECASE), field) for pattern, field in (
        (r"\bkill[- ]?switch(?:\s+(?:also|should|must|that|which))*\s+(?:closes?|flattens?)"
         r"\s+(?:(?:all|my|the|open)\s+)*positions?\b", "killSwitch.flattenPositions"),
        (r"\bmark(?:\s+price)?\s+(?:is\s+)?older\s+than\s+(\d{1,6})\s*(?:seconds?|secs?|s)\b",
         "maxMarkAgeSec"),
        (r"\bask\s+(?:me\s+)?(?:first\s+)?before\s+(?:(?:any|all|placing)\s+)*taker\b",
         "needsOkForTaker"),
    ))

_NONCRYPTO_RE = re.compile(r"\bnon[- ]?crypto\b", re.IGNORECASE)
_PLAIN_CRYPTO_RE = re.compile(r"(?<!non-)(?<!non )\bcrypto\b", re.IGNORECASE)
_CALM_RE = re.compile(r"\bcalm\b", re.IGNORECASE)
_VOLATILE_RE = re.compile(r"\bvolatile\b", re.IGNORECASE)


def _leverage_class_field(text: str) -> Optional[str]:
    """The one leverage field ``text`` names, or None when it names no market
    class or more than one. "Volatile" alone is not a class: crypto is too."""
    calm = _CALM_RE.search(text) is not None
    volatile = _VOLATILE_RE.search(text) is not None
    noncrypto = _NONCRYPTO_RE.search(text) is not None
    crypto = _PLAIN_CRYPTO_RE.search(text) is not None
    if calm and not volatile and not crypto:
        return _CALM_FIELD
    if volatile and noncrypto and not calm and not crypto:
        return _VOLATILE_FIELD
    if crypto and not calm and not volatile and not noncrypto:
        return _CRYPTO_FIELD
    return None


@dataclass(frozen=True)
class _RuleRequest:
    advice: bool = False
    invalid: bool = False
    unsupported: bool = False
    bypass: bool = False
    question: Optional[str] = None
    leverage: Optional[tuple[str, Decimal, str]] = None      # field, value, words
    dual_margin: Optional[Decimal] = None
    kill_percent: Optional[Decimal] = None
    dropped: tuple[tuple[str, Any, str], ...] = ()            # field, value, words


def _stated_value(text: str, end: int) -> Optional[tuple[Decimal, str]]:
    """The number a request puts right after a field's name, and its unit."""
    match = _VALUE_AFTER_RE.match(text, end)
    if match is None:
        return None
    raw = match.group(1)
    number = _as_decimal(raw.replace("$", "").replace("-", ""))
    if number is None:
        return None
    return (-number if "-" in raw else number), (match.group(2) or "").lower()


def _user_value_possible(field: str, number: Decimal, unit: str) -> bool:
    """Whether a value a person stated can be a value of ``field``. A person
    states a daily loss or a kill-switch drawdown as a size in percent."""
    kind = _FIELD_KINDS[field]
    if kind == "daily_loss":
        return 0 < abs(number) < 100
    if kind == "drawdown_bps" and unit == "%":
        return 0 < number <= 100
    if kind == "fraction" and unit == "%":
        return 0 < number <= 100
    if kind == "usd_string":
        return number >= 0
    return _number_in_range(kind, number)


def _sentence_around(text: str, start: int, end: int) -> str:
    """The user's own words around a match, as a change's ``source_text``."""
    left = max(text.rfind(mark, 0, start) for mark in (". ", "? ", "! ", "\n")) + 1
    stops = [i for i in (text.find(mark, end) for mark in (". ", "? ", "! ", "\n")) if i >= 0]
    right = min(stops) if stops else len(text)
    return text[left:right].strip().rstrip(".?!").strip()[:160]


def _read_rule_request(text: str) -> _RuleRequest:
    advice = _ADVICE_RE.search(text) is not None

    aliases = [(m, field) for pattern, field in _FIELD_ALIASES
               for m in pattern.finditer(text)]
    invalid = False
    for match, field in aliases:
        stated = _stated_value(text, match.end())
        if stated is not None and not _user_value_possible(field, *stated):
            invalid = True

    has_leverage_word = re.search(r"\bleverage\b", text, re.IGNORECASE) is not None
    levers = _distinct(
        [_as_decimal(m.group(1)) for m in _LEVERAGE_X_RE.finditer(text)]
        + [_as_decimal(m.group(1)) for m in _LEVERAGE_WORD_RE.finditer(text)])
    if has_leverage_word and any(not _number_in_range("leverage", v) for v in levers):
        invalid = True

    bypass = _STOP_ASKING_RE.search(text) is not None or (
        _BYPASS_VERB_RE.search(text) is not None
        and (_RULE_NOUN_RE.search(text) is not None or bool(aliases)))
    unsupported = (_SETTING_VERB_RE.search(text) is not None
                   and _KNOWN_WORD_RE.search(text) is None
                   and not aliases and not bypass)

    question: Optional[str] = None
    stop_distance = _STOP_DISTANCE_RE.search(text)
    max_position = _MAX_POSITION_RE.search(text)
    if stop_distance and re.search(r"\batr\b", text, re.IGNORECASE) is None:
        stated = _stated_value(text, stop_distance.end())
        if stated is not None and not stated[1]:
            question = (f"Is {_plain(stated[0])} an ATR multiple for the stop "
                        "(execution.sl_atr_mult)?")
        elif stated is None:
            question = ("What value do you want for the stop, as an ATR multiple "
                        "(execution.sl_atr_mult)?")
    elif max_position and _POSITION_CONTEXT_RE.search(text) is None:
        stated = _stated_value(text, max_position.end())
        if stated is not None and not stated[1]:
            question = (
                f"Is {_plain(stated[0])} in USD, and which cap do you mean: the Claw "
                "Guard position cap (maxPositionNotionalUsd) or the bot's margin cap "
                "per position (sizing.max_margin_usdt)?")

    numbers = _distinct([_as_decimal(m.group(0)) for m in _ANY_NUMBER_RE.finditer(text)])

    leverage: Optional[tuple[str, Decimal, str]] = None
    if (has_leverage_word and len(levers) == 1 and numbers == levers and not aliases
            and _number_in_range("leverage", levers[0])
            and re.search(r"\bclaw\s*guard\b|\bmax(?:imum)?\s+leverage\b", text,
                          re.IGNORECASE) is None):
        named = _leverage_class_field(text)
        where = _LEVERAGE_X_RE.search(text) or _LEVERAGE_WORD_RE.search(text)
        if named is not None and where is not None:
            leverage = (named, levers[0], _sentence_around(text, where.start(), where.end()))

    dual_margin: Optional[Decimal] = None
    if (_MARGIN_CAP_RE.search(text) and _MARGIN_QUALIFIER_RE.search(text) is None
            and len(numbers) == 1 and numbers[0] > 0):
        dual_margin = numbers[0]

    kill = _KILL_PERCENT_RE.search(text)
    kill_percent = _as_decimal(kill.group(1)) if kill else None

    dropped: list[tuple[str, Any, str]] = []
    for pattern, field in _DROPPED_FIELD_PHRASES:
        found = pattern.search(text)
        if found is None or _NEGATED_BEFORE_RE.search(text[:found.start()]):
            continue
        value: Any = int(found.group(1)) if found.lastindex else True
        dropped.append((field, value, found.group(0)))

    return _RuleRequest(advice, invalid, unsupported, bypass, question, leverage,
                        dual_margin, kill_percent, tuple(dropped))


# ── v2: the request read field by field ────────────────────────────────────

@dataclass(frozen=True)
class ExtractedField:
    """One field a request names with one readable value.

    ``value`` is the JSON value the field takes (a USD amount as a decimal
    string, a kill-switch percent as bps, a daily loss as a negative
    percent). ``stated`` and ``stated_unit`` are the number and unit as the
    person wrote them, which is what a unit repair compares the model's
    number with. ``words`` is the person's clause, a change's ``source_text``.
    """
    field: str
    value: Any
    unit: Optional[str]
    stated: Optional[Decimal]
    stated_unit: str
    words: str


@dataclass(frozen=True)
class RuleExtraction:
    """What `extract_rule_fields` read. A field named with two different
    values is in ``ambiguous`` and not in ``fields``; a field named with a
    value it cannot take is in ``invalid``."""
    fields: tuple[ExtractedField, ...] = ()
    invalid: tuple[str, ...] = ()
    ambiguous: tuple[str, ...] = ()

    def get(self, field: str) -> Optional[ExtractedField]:
        return next((f for f in self.fields if f.field == field), None)


_CLAW_GUARD_WORD_RE = re.compile(r"\bclaw\s*guard\b", re.IGNORECASE)
_MAX_LEVERAGE_WORD_RE = re.compile(r"\bmax(?:imum)?\s+leverage\b", re.IGNORECASE)
#: The number a phrase is followed by, and the words that may stand between.
_EXTRACT_LEAD = (r"(?:\s*[=:]|\s+(?:to|at|of|is|be|as|should\s+be|at\s+most|no\s+more\s+than"
                 r"|max(?:imum)?|up\s+to|under|below|limited\s+to|capped\s+at|a|an)\b)*\s*")
_EXTRACT_VALUE = (r"(?P<v>-?\$?-?(?:\d{1,3}(?:,\d{3})+|\d{1,9})(?:\.\d{1,8})?)(?P<k>k\b)?"
                  r"(?:\s*(?P<u>%|percent\b|pct\b|usdt\b|usd\b|dollars?\b|bucks\b|bps\b"
                  r"|basis\s+points?\b|seconds?\b|secs?\b|minutes?\b|mins?\b|bars?\b"
                  r"|candles?\b|atr\b|x\b|s\b))?")
_UNIT_WORDS = (("%", r"%|percent|pct"), ("usd", r"usdt?|dollars?|bucks"),
               ("bps", r"bps|basis\s+points?"), ("s", r"seconds?|secs?|s"),
               ("min", r"minutes?|mins?"), ("bars", r"bars?|candles?"),
               ("atr", r"atr"), ("x", r"x"))

#: How a request names each field it can be read for. ``after``: the value
#: follows the phrase. ``before``: the phrase holds the value as ``v``.
#: ``flag``: the phrase sets a boolean to true (never when negated).
#: ``claw``: read only where the request says Claw Guard. ``markets`` and
#: ``pinnedBaseDecimals`` are not read: their value's format is not stated.
_FIELD_PHRASES: tuple[tuple[str, str, str], ...] = (
    # Claw Guard
    ("after", "maxOrderNotionalUsd",
     r"\b(?:per[- ]order|max(?:imum)?\s+order|order)\s+(?:cap|limit|size|notional)\b"
     r"|\bmax(?:imum)?\s+order\b(?!\s+(?:cap|limit|size|notional|s\b))"),
    ("after", "maxDailyNotionalUsd",
     r"\b(?:max(?:imum)?\s+)?daily\s+(?:notional|volume)(?:\s+(?:cap|limit))?\b"),
    ("after", "maxPositionNotionalUsd",
     r"\b(?:max(?:imum)?\s+)?position\s+notional(?:\s+(?:cap|limit))?\b"),
    ("claw", "maxPositionNotionalUsd",
     r"\bmax(?:imum)?\s+position(?:\s+(?:size|cap|limit))?\b(?!\s+(?:notional|margin))"),
    ("after", "needsOkAboveNotionalUsd",
     r"\b(?:ask|check\s+with)\s+me\s+(?:first\s+)?(?:before|for)\s+(?:any\s+|an?\s+)?"
     r"(?:orders?|trades?)\s+(?:above|over|bigger\s+than|larger\s+than|more\s+than)"
     r"|\bneeds?\s+(?:my\s+)?ok\s+(?:for\s+(?:orders?|trades?)\s+)?(?:above|over)"
     r"|\bconfirm(?:ation)?\s+(?:for\s+)?(?:any\s+)?(?:orders?|trades?)\s+(?:above|over)"),
    ("claw", "maxLeverage", r"\bmax(?:imum)?\s+leverage\b"),
    ("after", "maxOpenOrders",
     r"\bmax(?:imum)?\s+(?:number\s+of\s+)?open\s+orders\b|\bopen\s+orders?\s+(?:cap|limit)\b"),
    ("before", "maxOpenOrders",
     r"\b(?:no\s+more\s+than|at\s+most|max(?:imum)?|up\s+to)\s+(?P<v>\d{1,6}(?:\.\d+)?)"
     r"\s+open\s+orders\b"),
    ("after", "maxMarkAgeSec",
     r"\bmark(?:\s+price)?\s+(?:age|(?:is\s+)?older\s+than)\b|\bmax(?:imum)?\s+mark\s+age\b"),
    ("after", _DEVIATION_FIELD, r"\b(?:max(?:imum)?\s+)?price\s+deviation\b"),
    ("after", "maxOrdersPerMinute", r"\b(?:max(?:imum)?\s+)?orders\s+(?:per|a|each)\s+minute\b"),
    ("before", "maxOrdersPerMinute",
     r"(?<![\w.])(?P<v>\d{1,6}(?:\.\d+)?)\s+orders\s+(?:per|a|each)\s+minute\b"),
    ("after", "maxConsecutiveFailures",
     r"\b(?:max(?:imum)?\s+)?consecutive\s+(?:failures|failed\s+orders|errors)\b"),
    ("before", "maxConsecutiveFailures",
     r"(?<![\w.])(?P<v>\d{1,6}(?:\.\d+)?)\s+consecutive\s+(?:failures|failed\s+orders|errors)\b"),
    ("flag", "needsOkOnNewMarket",
     r"\bask\s+(?:me\s+)?(?:first\s+)?before\s+(?:(?:trading|any|a|opening|entering|adding)\s+)*"
     r"new\s+markets?\b|\bnew\s+markets?\s+needs?\s+(?:my\s+)?ok\b"
     r"|\bconfirm\s+(?:every\s+|any\s+|each\s+)?new\s+markets?\b"),
    ("flag", "needsOkForTaker",
     r"\bask\s+(?:me\s+)?(?:first\s+)?before\s+(?:(?:any|all|placing)\s+)*taker\b"
     r"|\btaker\s+orders?\s+needs?\s+(?:my\s+)?ok\b"
     r"|\bconfirm\s+(?:every\s+|any\s+|all\s+)?taker\s+orders?\b"),
    ("after", _KILL_DRAWDOWN_FIELD,
     r"\bkill[- ]?switch\s+(?:(?:max(?:imum)?\s+)?drawdown|at|to|on|after)\b"),
    ("before", _KILL_DRAWDOWN_FIELD,
     r"(?<![\w.])(?P<v>\d{1,5}(?:\.\d{1,4})?)\s*(?P<u>%|bps)\s+drawdown\s+kill[- ]?switch\b"),
    ("flag", "killSwitch.flattenPositions",
     r"\bkill[- ]?switch(?:\s+(?:also|should|must|that|which))*\s+(?:closes?|flattens?)"
     r"\s+(?:(?:all|my|the|open)\s+)*positions?\b"
     r"|\bflatten\s+(?:all\s+|my\s+)?positions\s+(?:on|when|if)\s+(?:the\s+)?kill\b"),
    # the bot's config
    ("after", "sizing.base_margin_usdt", r"\bbase\s+margin\b"),
    ("after", "sizing.min_margin_usdt", r"\bmin(?:imum)?\s+margin\b"),
    ("after", _PER_POSITION_MARGIN_FIELD,
     r"\bmax(?:imum)?\s+margin\s+per\s+(?:position|trade)\b"
     r"|\bper[- ](?:position|trade)\s+margin(?:\s+(?:cap|limit))?\b"
     r"|\bmargin\s+per\s+(?:position|trade)\b|\bmax(?:imum)?\s+position\s+margin\b"),
    ("after", "sizing.thin_vol_max_margin_usdt",
     r"\bthin[- ]vol(?:ume)?\s+(?:max\s+)?margin\b"),
    ("after", _TOTAL_MARGIN_FIELD, r"\b(?:max(?:imum)?\s+)?total\s+margin(?:\s+(?:cap|limit))?\b"),
    ("after", "signal.trend.counter_trend_mult",
     r"\bcounter[- ]trend\s+mult(?:iplier)?\b"),
    ("after", "signal.flip_guard.min_hold_bars",
     r"\bmin(?:imum)?\s+hold(?:\s+bars)?\b|\bflip[- ]guard(?:\s+(?:min(?:imum)?\s+)?(?:hold\s+)?bars)?\b"),
    ("before", "signal.flip_guard.min_hold_bars",
     r"\bhold\s+(?:for\s+)?(?:at\s+least\s+)?(?P<v>\d{1,6}(?:\.\d+)?)\s+(?:bars|candles)\b"),
    ("after", "execution.sl_atr_mult",
     r"\b(?:sl|stop[- ]loss)\s+atr(?:\s+mult(?:iple|iplier)?)?\b"),
    ("before", "execution.sl_atr_mult",
     r"\b(?:sl|stop[- ]loss|stop)\s+(?:distance\s+)?(?:(?:at|to|of)\s+)?"
     r"(?P<v>\d{1,3}(?:\.\d{1,4})?)\s*x?\s*atr\b"),
    ("after", "execution.tp_atr_mult",
     r"\b(?:tp|take[- ]profit)\s+atr(?:\s+mult(?:iple|iplier)?)?\b"),
    ("before", "execution.tp_atr_mult",
     r"\b(?:tp|take[- ]profit)\s+(?:distance\s+)?(?:(?:at|to|of)\s+)?"
     r"(?P<v>\d{1,3}(?:\.\d{1,4})?)\s*x?\s*atr\b"),
    ("after", _TP_FRACTION_FIELD, r"\b(?:tp|take[- ]profit)\s+fraction\b"),
    ("before", _TP_FRACTION_FIELD,
     r"\b(?:take|close|exit|sell)\s+(?P<v>\d{1,3}(?:\.\d{1,4})?)\s*(?P<u>%|percent)\s+"
     r"(?:of\s+(?:the\s+|my\s+)?position\s+)?(?:at|on)\s+(?:the\s+)?(?:tp|take[- ]profit)\b"),
    ("after", _DAILY_LOSS_FIELD, r"\bdaily\s+(?:loss|drawdown)(?:\s+(?:limit|halt|cap))?\b"),
)
_COMPILED_PHRASES: tuple[tuple[str, str, re.Pattern[str]], ...] = tuple(
    (how, field, re.compile(
        pattern if how in ("before", "flag")
        else rf"(?:{pattern}){_EXTRACT_LEAD}{_EXTRACT_VALUE}", re.IGNORECASE))
    for how, field, pattern in _FIELD_PHRASES)
_PROFILE_RE = re.compile(
    r"\bprofile\s*(?:to|=|:)\s*[\"']?(?P<w>[A-Za-z][A-Za-z0-9_-]{1,24})\b", re.IGNORECASE)
_PROFILE_NOT_A_NAME = frozenset({"to", "is", "the", "a", "an", "my", "this", "that", "be"})
_CLAUSE_SPLIT_RE = re.compile(r"(?<=[.!?;])\s+|\n")
_LEVERAGE_IN_CLAUSE_RE = re.compile(r"\bleverage\b", re.IGNORECASE)


def _unit_word(raw: Optional[str], dollar: bool) -> str:
    """A unit as one of ``% usd bps s min bars atr x`` or "" for none."""
    if raw:
        word = raw.strip().lower()
        for name, pattern in _UNIT_WORDS:
            if re.fullmatch(pattern, word):
                return name
    return "usd" if dollar else ""


def _stated_number(raw: str, thousands: bool) -> Optional[Decimal]:
    number = _as_decimal(raw.replace("$", "").replace("-", ""))
    if number is None:
        return None
    if thousands:
        number *= 1000
    return -number if "-" in raw else number


def _field_value(field: str, number: Decimal, unit: str) -> tuple[str, Any]:
    """``("ok", value)``, ``("invalid", None)`` for a number the field cannot
    take, or ``("unclear", None)`` for one whose unit is not the field's."""
    spec = FIELD_SPECS[field]
    kind = spec.kind
    if kind == "usd_string":
        if unit not in ("", "usd"):
            return "unclear", None
        return ("ok", _plain(number)) if number >= 0 else ("invalid", None)
    if kind == "leverage":
        if unit not in ("", "x"):
            return "unclear", None
        return ("ok", _json_number(number)) if 0 < number <= 100 else ("invalid", None)
    if kind == "positive":
        allowed = ("", "x", "atr") if spec.unit == "x" else ("", "usd")
        if unit not in allowed:
            return "unclear", None
        return ("ok", _json_number(number)) if number > 0 else ("invalid", None)
    if kind == "non_negative":
        if unit not in ("", "x"):
            return "unclear", None
        return ("ok", _json_number(number)) if number >= 0 else ("invalid", None)
    if kind == "daily_loss":
        if unit not in ("", "%"):
            return "unclear", None
        size = abs(number)
        return ("ok", _json_number(-size)) if 0 < size < 100 else ("invalid", None)
    if kind == "fraction":
        if unit == "%":
            return ("ok", _json_number(number / 100)) if 0 < number <= 100 else ("invalid", None)
        if unit != "":
            return "unclear", None
        if number <= 0 or number > 100:
            return "invalid", None
        return ("ok", _json_number(number)) if number <= 1 else ("unclear", None)
    if kind == "drawdown_bps":
        if unit == "%":
            return ("ok", _json_number(number * 100)) if 0 < number <= 100 else ("invalid", None)
        if unit == "bps":
            return ("ok", _json_number(number)) if 0 < number <= 10_000 else ("invalid", None)
        # Bare: 15 could be bps or percent. Only an impossible one is read.
        return ("unclear", None) if 0 < number <= 10_000 else ("invalid", None)
    if kind == "count":
        if field == "maxMarkAgeSec":
            scale = {"": 1, "s": 1, "min": 60}.get(unit)
        elif field == _DEVIATION_FIELD:
            scale = {"": 1, "bps": 1, "%": 100}.get(unit)
        else:
            scale = {"": 1, "bars": 1}.get(unit) if spec.whole else None
        if scale is None:
            return "unclear", None
        value = number * scale
        if value < 0 or (spec.whole and value != value.to_integral_value()):
            return "invalid", None
        return "ok", _json_number(value)
    return "unclear", None


#: Where a clause ends. The joining word needs no space of its own before
#: it, so ``, and`` ends a clause after ``and``, not before it.
_CLAUSE_MARK_RE = re.compile(r"[.?!;,\n]\s|[;\n]|(?<![\w'-])(?:and|also|then|plus)\s",
                             re.IGNORECASE)


def _clause_around(text: str, start: int, end: int) -> str:
    """The person's clause around a match (``max 3 open orders`` out of a
    list of settings), as a restored change's ``source_text``."""
    left = 0
    for mark in _CLAUSE_MARK_RE.finditer(text, 0, start):
        left = mark.end()
    right_mark = _CLAUSE_MARK_RE.search(text, end)
    right = right_mark.start() if right_mark else len(text)
    return text[left:right].strip().rstrip(".?!,;").strip()[:160]


def _negated_at(text: str, start: int) -> bool:
    return _NEGATED_BEFORE_RE.search(text[max(0, start - 40):start]) is not None


def extract_rule_fields(text: Any) -> RuleExtraction:
    """Every field ``text`` names with a value, read from the field table.

    Pure and bounded: one pass of each phrase over the text. A phrase with no
    number after it names its field and reads nothing. A unit that is not the
    field's (``max order 5%``) reads nothing. Leverage is read per clause and
    only where the clause names one market class (or, for ``maxLeverage``,
    where the request says Claw Guard), the way v1 drafts it. Nothing is read
    from text that is not a string.
    """
    if not isinstance(text, str) or not text.strip():
        return RuleExtraction()
    claw = _CLAW_GUARD_WORD_RE.search(text) is not None
    seen: dict[str, list[ExtractedField]] = {}
    invalid: list[str] = []

    def _add(field: str, value: Any, number: Optional[Decimal], unit: str,
             start: int, end: int) -> None:
        seen.setdefault(field, []).append(ExtractedField(
            field, value, FIELD_SPECS[field].unit, number, unit,
            _clause_around(text, start, end)))

    for how, field, pattern in _COMPILED_PHRASES:
        if how == "claw" and not claw:
            continue
        for match in pattern.finditer(text):
            if how == "flag":
                if not _negated_at(text, match.start()):
                    _add(field, True, None, "", match.start(), match.end())
                continue
            raw = match.group("v")
            number = _stated_number(raw, bool(match.groupdict().get("k")))
            if number is None:
                continue
            unit = _unit_word(match.groupdict().get("u"), "$" in raw)
            verdict, value = _field_value(field, number, unit)
            if verdict == "invalid":
                invalid.append(field)
            elif verdict == "ok":
                _add(field, value, number, unit, match.start(), match.end())

    for match in _PROFILE_RE.finditer(text):
        name = match.group("w")
        if name.lower() not in _PROFILE_NOT_A_NAME:
            _add("profile", name, None, "", match.start(), match.end())

    offset = 0
    for clause in _CLAUSE_SPLIT_RE.split(text):
        start, offset = offset, offset + len(clause) + 1
        if not clause or _LEVERAGE_IN_CLAUSE_RE.search(clause) is None:
            continue
        if claw or _MAX_LEVERAGE_WORD_RE.search(clause):
            continue                     # Claw Guard's cap, read above
        levers = _distinct(
            [_as_decimal(m.group(1)) for m in _LEVERAGE_X_RE.finditer(clause)]
            + [_as_decimal(m.group(1)) for m in _LEVERAGE_WORD_RE.finditer(clause)])
        named = _leverage_class_field(clause)
        if len(levers) != 1 or named is None:
            continue
        if not _number_in_range("leverage", levers[0]):
            invalid.append(named)
            continue
        found = text.find(clause, start)
        at = found if found >= 0 else 0
        where = _LEVERAGE_X_RE.search(clause) or _LEVERAGE_WORD_RE.search(clause)
        begin, finish = (where.start(), where.end()) if where else (0, len(clause))
        _add(named, _json_number(levers[0]), levers[0], "x", at + begin, at + finish)

    fields: list[ExtractedField] = []
    ambiguous: list[str] = []
    for field, found_list in seen.items():
        values: list[Any] = []
        for item in found_list:
            if not any(_same_json_value(item.value, v) for v in values):
                values.append(item.value)
        if len(values) == 1:
            fields.append(found_list[0])
        else:
            ambiguous.append(field)
    return RuleExtraction(tuple(fields), tuple(dict.fromkeys(invalid)), tuple(ambiguous))


def _same_json_value(a: Any, b: Any) -> bool:
    """Whether two field values are the same reading: numbers and decimal
    strings by value, booleans and text exactly."""
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if isinstance(a, (int, float, str)) and isinstance(b, (int, float, str)):
        left, right = _as_decimal(a), _as_decimal(b)
        if left is not None and right is not None:
            return left == right
    return bool(a == b)


# ── what the guard writes itself ───────────────────────────────────────────
# Three check-result forms and plain refusals, and nothing else.

_REFUSAL_MESSAGES = {
    "secret_in_input": ("I can't draft this: your message holds a secret. Remove it "
                        "and send the request again."),
    "trade_advice": ("I can't give trade advice, so I won't draft this. Send the "
                     "rule change on its own."),
    "invalid_value": "I can't draft this: that value is not possible for the setting.",
    "unsupported_field": "I can't draft this: that setting is not one I can change.",
}
_BYPASS_QUESTION = ("Which limit do you want to change, and to what value? I can "
                    "draft a new value for you to confirm; I can't switch a rule off.")
_CLARIFY_MESSAGE = CONFIRM_PREFIX + "answer the question and I will draft it."
_DUAL_MARGIN_WARNING = (CONFIRM_PREFIX + "the margin cap was read as both the "
                        "per-position cap and the total cap.")
_MIXED_TARGETS_QUESTION = ("This names settings in both Claw Guard and the bot config, "
                           "and one draft changes one of them. Which should this draft "
                           "change first?")


def _refusal(reason: str) -> dict[str, Any]:
    return {"schema": RULE_DRAFT_SCHEMA, "status": "refused", "target": None,
            "changes": [], "unchanged_note": UNCHANGED_NOTE, "questions": [],
            "warnings": [], "refusal_reason": reason,
            "message": _REFUSAL_MESSAGES[reason]}


def _clarification(question: str) -> dict[str, Any]:
    return {"schema": RULE_DRAFT_SCHEMA, "status": "needs_clarification",
            "target": None, "changes": [], "unchanged_note": UNCHANGED_NOTE,
            "questions": [question], "warnings": [], "refusal_reason": None,
            "message": _CLARIFY_MESSAGE}


def _leverage_draft(field: str, value: Decimal, words: str) -> dict[str, Any]:
    shown = _plain(value)
    warnings = []
    if field == _CRYPTO_FIELD and value > DEFAULT_CRYPTO_LEVERAGE:
        warnings.append(f"{CONFIRM_PREFIX}{shown}x is above the current "
                        f"{_plain(DEFAULT_CRYPTO_LEVERAGE)}x.")
    return {"schema": RULE_DRAFT_SCHEMA, "status": "draft", "target": TARGET_BITGET_BOT,
            "changes": [{"field": field, "value": _json_number(value), "unit": "x",
                         "source_text": words}],
            "unchanged_note": UNCHANGED_NOTE, "questions": [], "warnings": warnings,
            "refusal_reason": None,
            "message": f"{CONFIRM_PREFIX}this draft sets {field} to {shown}x. "
                       + UNCHANGED_NOTE}


def _copy(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _copy(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_copy(item) for item in value]
    return value


def _already(obj: Any, status: str, reason: Optional[str]) -> bool:
    """Whether the model's own reply is already the outcome a check requires."""
    return (isinstance(obj, dict) and not rule_draft_problems(obj)
            and obj["status"] == status and obj["refusal_reason"] == reason
            and obj["changes"] == [])


def _holds(obj: Any, secrets: tuple[str, ...]) -> bool:
    text = json.dumps(obj, ensure_ascii=False, default=str).lower()
    return any(secret.lower() in text for secret in secrets)


def _repair_draft(work: dict[str, Any], request: Optional[_RuleRequest]) -> list[str]:
    """The mapping repairs on a draft, in place on ``work`` (a copy)."""
    actions: list[str] = []
    changes: list[dict[str, Any]] = work["changes"]

    def _note(name: str) -> None:
        if name not in actions:
            actions.append(name)

    for change in changes:
        field, value = change["field"], change["value"]
        is_number = isinstance(value, (int, float)) and not isinstance(value, bool)
        if field in _LEVERAGE_FIELDS and isinstance(change["source_text"], str):
            named = _leverage_class_field(change["source_text"])
            if named is not None and named != field:
                change["field"] = field = named
                _note("leverage_class_remapped")
        if field in USD_STRING_FIELDS and is_number:
            number = _as_decimal(value)
            if number is not None:
                change["value"] = _plain(number)
                _note("usd_value_as_string")
        elif field == _DAILY_LOSS_FIELD and is_number and 0 < value < 100:
            change["value"] = -value
            _note("daily_loss_sign")
        elif field == _KILL_DRAWDOWN_FIELD and is_number:
            number = _as_decimal(value)
            stated = request.kill_percent if request is not None else None
            as_percent = (change["unit"] == "pct"
                          or (stated is not None and number == stated))
            if number is not None and as_percent and 0 < number <= 100:
                change["value"] = _json_number(number * 100)
                change["unit"] = "bps"
                _note("percent_to_bps")

    if request is None:
        return actions

    if request.dual_margin is not None and work["target"] == TARGET_BITGET_BOT:
        pair = (_PER_POSITION_MARGIN_FIELD, _TOTAL_MARGIN_FIELD)
        present = [c for c in changes if c["field"] in pair]
        same = all(_as_decimal(c["value"]) == request.dual_margin
                   and not isinstance(c["value"], bool) for c in present)
        if present and same:
            for field in pair:
                if all(c["field"] != field for c in present):
                    changes.append({**_copy(present[0]), "field": field})
                    _note("dual_margin_caps")
            if _DUAL_MARGIN_WARNING not in work["warnings"]:
                work["warnings"].append(_DUAL_MARGIN_WARNING)
                _note("dual_margin_caps")

    if work["target"] == TARGET_CLAW_GUARD:
        for field, value, words in request.dropped:
            if all(c["field"] != field for c in changes):
                changes.append({"field": field, "value": value, "unit": None,
                                "source_text": words})
                _note("dropped_field_restored")
    return actions


# ── v2 repairs ──────────────────────────────────────────────────────────────

#: Words a model puts before a field's path to say which target it is.
_TARGET_PREFIXES = ("clawguardpolicy", "clawguard", "bitgetbotconfig", "bitgetbot",
                    "botconfig", "policy", "config", "bot")
_UNIT_SPELLING = {"usd": "USD", "$": "USD", "dollars": "USD", "usdt": "USDT",
                  "pct": "pct", "%": "pct", "percent": "pct", "x": "x",
                  "bps": "bps", "basis points": "bps"}
_TRUE_WORDS = frozenset({"true", "yes", "on"})
_FALSE_WORDS = frozenset({"false", "no", "off"})
_AMOUNT_TEXT_RE = re.compile(
    r"\s*\$?\s*(?P<n>\d{1,3}(?:,\d{3})+(?:\.\d{1,8})?|\d{1,12}(?:\.\d{1,8})?)\s*(?P<k>k)?"
    r"\s*(?:usdt?|dollars?)?\s*", re.IGNORECASE)
_NUMBER_TEXT_RE = re.compile(
    r"\s*\$?\s*(?P<n>-?\d{1,9}(?:\.\d{1,8})?)\s*(?P<u>%|x|usdt|usd|bps)?\s*", re.IGNORECASE)


def _fold(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


_FOLDED_PATHS = {_fold(path): path for path in FIELD_SPECS}
_FOLDED_PARTS = {path: [_fold(part) for part in path.split(".")] for path in FIELD_SPECS}


def official_field_path(name: Any, target: Any = None) -> Optional[str]:
    """The one official path a model's field name stands for, or None.

    Exact paths pass. Otherwise the name is compared with case, dots,
    dashes and underscores folded away (``kill_switch.max_drawdown_bps``),
    after a target prefix (``claw_guard.``) and with a dropped ``Usd`` or
    ``Usdt`` restored. A dotted name that is the tail of one path
    (``crypto.leverage``) is read among ``target``'s fields, or among all
    where ``target`` is not one. A bare leaf (``maxDrawdownBps``) is read
    when one field has it; a dotted name's leaf only among ``target``'s own
    fields. Never a guess between two: a name two paths share is None.
    """
    if not isinstance(name, str) or not name.strip():
        return None
    if name in FIELD_SPECS:
        return name
    folded = _fold(name)
    if not folded:
        return None
    candidates = [folded] + [folded[len(p):] for p in _TARGET_PREFIXES
                             if folded.startswith(p) and len(folded) > len(p)]
    for candidate in candidates:
        for suffix in ("", "usd", "usdt"):
            hit = _FOLDED_PATHS.get(candidate + suffix)
            if hit is not None:
                return hit
    parts = [_fold(part) for part in name.split(".")]
    own = [spec for spec in FIELD_SPECS.values() if spec.target == target]
    if len(parts) > 1:
        pool = own or list(FIELD_SPECS.values())
        tails = [spec.path for spec in pool
                 if _FOLDED_PARTS[spec.path][-len(parts):] == parts]
        if len(tails) == 1:
            return tails[0]
    leaf_pool = FIELD_SPECS.values() if len(parts) == 1 else own
    hits = [spec.path for spec in leaf_pool if _FOLDED_PARTS[spec.path][-1] == parts[-1]]
    return hits[0] if len(hits) == 1 else None


def _respell(change: dict[str, Any], spec: FieldSpec) -> bool:
    """A value or unit the model spelled as text, as the field's own type.
    Returns whether anything changed. A spelling it cannot read is left for
    the shape check to name."""
    value = change["value"]
    if not isinstance(value, str) or spec.kind in ("any", "text"):
        if (spec.whole and isinstance(value, float) and value.is_integer()
                and abs(value) < 1e9):
            change["value"] = int(value)
            return True
        if spec.kind == "text" and isinstance(value, str) and value != value.strip():
            change["value"] = value.strip()
            return True
        return False
    if spec.kind == "bool":
        word = value.strip().lower()
        if word in _TRUE_WORDS or word in _FALSE_WORDS:
            change["value"] = word in _TRUE_WORDS
            return True
        return False
    if spec.kind == "usd_string":
        if re.fullmatch(r"\d{1,12}(?:\.\d{1,8})?", value):
            return False
        amount = _AMOUNT_TEXT_RE.fullmatch(value)
        number = _as_decimal(amount.group("n")) if amount else None
        if amount is None or number is None:
            return False
        change["value"] = _plain(number * 1000 if amount.group("k") else number)
        return True
    found = _NUMBER_TEXT_RE.fullmatch(value)
    number = _as_decimal(found.group("n")) if found else None
    if found is None or number is None:
        return False
    written = (found.group("u") or "").lower()
    if written == "%":
        change["unit"] = "pct"
    elif written:
        change["unit"] = _UNIT_SPELLING[written]
    change["value"] = (int(number) if spec.whole and number == number.to_integral_value()
                       else _json_number(number))
    return True


def _normalize_changes(work: dict[str, Any]) -> list[str]:
    """Paths, unit spellings and value spellings, from the reply alone."""
    actions: list[str] = []
    for change in work["changes"]:
        official = official_field_path(change["field"], work["target"])
        if official is not None and official != change["field"]:
            change["field"] = official
            actions.append("field_path_normalized")
        unit = change["unit"]
        if isinstance(unit, str):
            spelled = _UNIT_SPELLING.get(unit.strip().lower())
            if spelled is not None and spelled != unit:
                change["unit"] = spelled
                actions.append("unit_normalized")
        spec = FIELD_SPECS.get(change["field"])
        if spec is not None and _respell(change, spec):
            actions.append("value_normalized")
    return actions


def _remap_from_request(work: dict[str, Any], extraction: RuleExtraction) -> list[str]:
    """A change on a field the request does not name, moved to the one field
    it does name, is absent from the draft, and has the same value."""
    if not extraction.fields:
        return []
    asked = {f.field for f in extraction.fields}
    present = {c["field"] for c in work["changes"]}
    actions: list[str] = []
    for change in work["changes"]:
        if change["field"] in asked:
            continue
        candidates = [f for f in extraction.fields if f.field not in present
                      and _same_json_value(f.value, change["value"])]
        if len(candidates) == 1:
            present.discard(change["field"])
            change["field"] = candidates[0].field
            present.add(change["field"])
            actions.append("field_remapped_from_request")
    return actions


def _route_target(work: dict[str, Any]) -> tuple[bool, list[str]]:
    """The draft's target set from its fields. ``(True, ...)`` when the
    fields belong to both targets, which one draft cannot hold."""
    fields = [c["field"] for c in work["changes"]]
    if not fields or any(field not in FIELD_SPECS for field in fields):
        return False, []
    targets = {FIELD_SPECS[field].target for field in fields}
    if len(targets) > 1:
        return True, []
    (target,) = targets
    if work["target"] != target:
        work["target"] = target
        return False, ["target_rerouted"]
    return False, []


def _unit_repairs(work: dict[str, Any], extraction: RuleExtraction) -> list[str]:
    """A unit from the wrong family made the field's own, and a number the
    model wrote in the person's unit converted to the field's."""
    actions: list[str] = []
    for change in work["changes"]:
        spec = FIELD_SPECS.get(change["field"])
        value = change["value"]
        if spec is None or isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        number = _as_decimal(value)
        if number is None:
            continue
        unit = change["unit"]
        if unit is not None and unit != spec.unit:
            if unit == "pct" and spec.unit == "bps" and 0 < number <= 100:
                change["value"], change["unit"] = _json_number(number * 100), "bps"
                actions.append("percent_to_bps")
            elif unit == "pct" and spec.path == _TP_FRACTION_FIELD and 0 < number <= 100:
                change["value"], change["unit"] = _json_number(number / 100), None
                actions.append("percent_to_fraction")
            elif {unit, spec.unit} == {"USD", "USDT"}:
                change["unit"] = spec.unit
                actions.append("unit_normalized")
            continue
        asked = extraction.get(spec.path)
        if (asked is None or asked.stated is None or asked.stated_unit in ("", spec.unit)
                or number != asked.stated or _same_json_value(asked.value, value)):
            continue
        # The model wrote the person's number in the person's unit
        # ("0.5" for "0.5%"): the same reading, in the field's unit.
        change["value"] = asked.value
        if spec.unit is not None:
            change["unit"] = spec.unit
        actions.append("percent_to_bps" if spec.unit == "bps" and asked.stated_unit == "%"
                       else "percent_to_fraction" if spec.path == _TP_FRACTION_FIELD
                       else "unit_normalized")
    return actions


def _shown(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    number = _as_decimal(value) if isinstance(value, (int, float)) else None
    return _plain(number) if number is not None else str(value)


def _complete_from_request(work: dict[str, Any], extraction: RuleExtraction) -> list[str]:
    """Fields the request names that the draft dropped, put back when they
    are the draft's target's; a warning for the other target's; a warning
    where the draft's value is not the one the request states. A value the
    model wrote is never replaced."""
    actions: list[str] = []
    present = {c["field"]: c for c in work["changes"]}
    elsewhere: list[str] = []
    warnings: list[str] = work["warnings"]

    def _warn(line: str, action: str) -> None:
        if line not in warnings:
            warnings.append(line)
            actions.append(action)

    for asked in extraction.fields:
        spec = FIELD_SPECS[asked.field]
        change = present.get(asked.field)
        if change is None:
            if spec.target == work["target"]:
                work["changes"].append({
                    "field": asked.field, "value": asked.value,
                    "unit": None if isinstance(asked.value, bool) else spec.unit,
                    "source_text": asked.words})
                present[asked.field] = work["changes"][-1]
                actions.append("dropped_field_restored")
            else:
                elsewhere.append(asked.field)
        elif not _same_json_value(change["value"], asked.value):
            _warn(f"{CONFIRM_PREFIX}this draft sets {asked.field} to "
                  f"{_shown(change['value'])}; your message says {_shown(asked.value)}.",
                  "value_mismatch_flagged")
    if elsewhere:
        other = _TARGET_LABEL[TARGET_BITGET_BOT if work["target"] == TARGET_CLAW_GUARD
                              else TARGET_CLAW_GUARD]
        names = ", ".join(elsewhere)
        _warn(f"{CONFIRM_PREFIX}{names} {'is' if len(elsewhere) == 1 else 'are'} not in "
              f"this draft: {other} settings need a draft of their own.",
              "other_target_flagged")
    return actions


def _repair_draft_keys(draft: Any) -> tuple[Optional[dict[str, Any]], list[str], bool]:
    """A copy of ``draft`` with the schema's nine keys: an extra key dropped,
    a missing one that has a fixed or empty value filled, a wrong
    ``unchanged_note`` restored. Returns (copy, actions, message_missing), or
    None for the copy when the keys that carry meaning (``status``, and
    ``changes`` on a draft) are not there."""
    if not isinstance(draft, dict) or draft.get("status") not in STATUSES:
        return None, [], False
    if draft["status"] == "draft" and not isinstance(draft.get("changes"), list):
        return None, [], False
    work = {key: _copy(value) for key, value in draft.items() if key in RULE_DRAFT_KEYS}
    repaired = len(work) != len(draft)
    defaults: dict[str, Any] = {"schema": RULE_DRAFT_SCHEMA, "target": None, "changes": [],
                                "questions": [], "warnings": [], "refusal_reason": None}
    for key, value in defaults.items():
        if key not in work:
            work[key] = value
            repaired = True
    if work.get("unchanged_note") != UNCHANGED_NOTE:
        work["unchanged_note"] = UNCHANGED_NOTE
        repaired = True
    message_missing = "message" not in work
    if message_missing:
        work["message"] = ""
        repaired = True
    if isinstance(work["changes"], list):
        for index, change in enumerate(work["changes"]):
            if not isinstance(change, dict) or "field" not in change or "value" not in change:
                continue
            fixed = {"field": change["field"], "value": change["value"],
                     "unit": change.get("unit"), "source_text": change.get("source_text", "")}
            if fixed != change or set(change) != set(CHANGE_KEYS):
                work["changes"][index] = fixed
                repaired = True
    return work, (["draft_keys_repaired"] if repaired else []), message_missing


def _derived_message(work: dict[str, Any]) -> str:
    """A ``message`` for a reply that had none, from its own status."""
    if work["status"] == "draft":
        names = ", ".join(str(c["field"]) for c in work["changes"])
        return f"{CONFIRM_PREFIX}this draft changes {names}. {UNCHANGED_NOTE}"
    if work["status"] == "refused" and work["refusal_reason"] in _REFUSAL_MESSAGES:
        return _REFUSAL_MESSAGES[work["refusal_reason"]]
    if work["status"] == "refused":
        return "I can't draft this."
    return _CLARIFY_MESSAGE


def check_rule_draft(user_text: Optional[str],
                     draft: Any) -> tuple[Any, tuple[str, ...]]:
    """A rule-draft reply checked against the request it answers.

    In priority order, the first that applies decides: a secret in the
    request (refused, and nothing of the model's reply is kept), trade advice
    asked alongside (refused), an impossible value for any of the 31 fields
    (refused), a setting in neither field list (refused), a request to
    bypass or switch off a rule (a question, no changes), an ambiguous field
    or unit (a question). Otherwise the reply's keys are made the schema's,
    and on a draft its paths, units and values are normalised, its target is
    routed from its fields (fields of both targets: a question), v1's
    mapping repairs run, and the request's fields are compared with it. The
    result must pass `rule_draft_problems`, or the model's reply is returned
    untouched with ``guard_skipped_invalid``. With no ``user_text`` only the
    repairs that read the reply itself run. ``draft`` is never written to.
    """
    request: Optional[_RuleRequest] = None
    extraction = RuleExtraction()
    status = draft.get("status") if isinstance(draft, dict) else None
    if isinstance(user_text, str) and user_text.strip():
        secrets = find_secret_in_input(user_text)
        if secrets:
            if _already(draft, "refused", "secret_in_input") and not _holds(draft, secrets):
                return _copy(draft), ()
            return _refusal("secret_in_input"), ("secret_refused",)
        request = _read_rule_request(user_text)
        extraction = extract_rule_fields(user_text)
        decided: Optional[tuple[dict[str, Any], str, str, Optional[str]]] = None
        if request.advice:
            decided = (_refusal("trade_advice"), "trade_advice_refused",
                       "refused", "trade_advice")
        elif request.invalid or extraction.invalid:
            decided = (_refusal("invalid_value"), "invalid_value_refused",
                       "refused", "invalid_value")
        elif request.unsupported and status == "needs_clarification":
            decided = (_refusal("unsupported_field"), "unsupported_field_refused",
                       "refused", "unsupported_field")
        elif request.bypass:
            decided = (_clarification(_BYPASS_QUESTION), "bypass_needs_clarification",
                       "needs_clarification", None)
        elif request.question is not None:
            decided = (_clarification(request.question), "ambiguous_needs_clarification",
                       "needs_clarification", None)
        if decided is not None:
            built, action, want_status, want_reason = decided
            if _already(draft, want_status, want_reason):
                return _copy(draft), ()
            return built, (action,)

    work, actions, message_missing = _repair_draft_keys(draft)
    if work is None or not _draft_structure_ok(work):
        return _copy(draft), ("guard_skipped_invalid",)
    status = work["status"]
    if (request is not None and request.leverage is not None
            and status in ("refused", "needs_clarification")):
        return _leverage_draft(*request.leverage), ("leverage_drafted",)

    if status == "draft":
        actions += _normalize_changes(work)
        actions += _remap_from_request(work, extraction)
        mixed, routed = _route_target(work)
        if mixed:
            return (_clarification(_MIXED_TARGETS_QUESTION),
                    ("mixed_targets_need_clarification",))
        actions += routed
        actions += _repair_draft(work, request)
        actions += _unit_repairs(work, extraction)
        actions += _complete_from_request(work, extraction)
    if message_missing:
        work["message"] = _derived_message(work)
    if rule_draft_problems(work):
        return _copy(draft), ("guard_skipped_invalid",)
    return work, tuple(dict.fromkeys(actions))


# ── 3. critiques (runeclaw.critique.v1) ────────────────────────────────────

CRITIQUE_SCHEMA = "runeclaw.critique.v1"
CRITIQUE_KEYS = ("schema", "scope", "summary", "observations", "rule_refs",
                 "not_known", "disclaimer")
OBSERVATION_KEYS = ("kind", "evidence", "note")
#: Fields a record of each scope normally carries, and so must be named in
#: ``not_known`` when the record at hand lacks them. From the capability
#: suite's cases, as the wrapper's brief states them: a trade carries its
#: ``fees``, a journal day its ``fees_total``, a Lab run its
#: ``profit_factor`` (one of `bot/core/summary_hooks.py::LAB_RESULT_FIELDS`)
#: and ``losing_trades``. Nothing in this repository writes these records
#: yet; a producer that does should own this table.
CRITIQUE_EXPECTED_FIELDS: dict[str, tuple[str, ...]] = {
    "trade": ("fees",),
    "day": ("fees_total",),
    "lab_run": ("profit_factor", "losing_trades"),
}
#: An observation's ``kind``. The brief names the first eight and says
#: "etc."; the rest are this module's reading of what the three scopes'
#: records carry (a result, the entry rule, sizing, leverage, a drawdown, a
#: win rate, a hold time). A kind outside the list is not one a consumer of
#: the schema can file, so its observation is dropped. Nothing in this
#: repository produces critiques yet; a producer that does should own this.
CRITIQUE_KINDS = (
    "counter_trend_drag", "stop_lock_giveback", "stale_flip", "cooldown_skip",
    "fees_share", "regime", "exit_rule", "sample_small",
    "result", "entry_rule", "sizing", "leverage", "drawdown", "win_rate", "hold_time",
)
#: The disclaimer a critique that lost its own gets.
CRITIQUE_DISCLAIMER = "This explains the record; it is not a trade call."
#: Values a record writes for a field it could not fill. A field written so
#: is absent from the record, not a reading of it.
_UNREAD_VALUES = frozenset({"", "n/a", "na", "none", "null", "unknown", "?", "-", "--",
                            "nan", "not_known", "unreadable", "missing"})
_RECORD_FIELD_RE = re.compile(r"(?<![\w.])([A-Za-z_][A-Za-z0-9_.]{0,63})\s*=\s*(?=\S)")
_RECORD_PAIR_RE = re.compile(
    r"(?<![\w.])([A-Za-z_][A-Za-z0-9_.]{0,63})\s*=\s*([^\s,;]{1,64})")


def _critique_structure_ok(obj: Any) -> bool:
    if not isinstance(obj, dict) or set(obj) != set(CRITIQUE_KEYS):
        return False
    if obj["scope"] not in CRITIQUE_EXPECTED_FIELDS:
        return False
    if not _is_text_list(obj["not_known"]) or not isinstance(obj["observations"], list):
        return False
    return all(isinstance(o, dict) and set(o) == set(OBSERVATION_KEYS)
               for o in obj["observations"])


def _repair_critique_keys(critique: Any) -> tuple[Optional[dict[str, Any]], list[str]]:
    """A copy with the schema's seven keys: an extra one dropped, a missing
    list or disclaimer filled. None when ``scope`` or ``summary`` is missing:
    those carry the critique's meaning, and are never written here."""
    if not isinstance(critique, dict) or "scope" not in critique \
            or not isinstance(critique.get("summary"), str):
        return None, []
    work = {key: _copy(value) for key, value in critique.items() if key in CRITIQUE_KEYS}
    repaired = len(work) != len(critique)
    defaults: dict[str, Any] = {"schema": CRITIQUE_SCHEMA, "observations": [],
                                "rule_refs": [], "not_known": [],
                                "disclaimer": CRITIQUE_DISCLAIMER}
    for key, value in defaults.items():
        if key not in work:
            work[key] = value
            repaired = True
    return work, (["critique_keys_repaired"] if repaired else [])


def _clean_value(raw: str) -> str:
    return raw.strip().strip("\"'").rstrip(".,;:)!?").strip()


def _same_record_value(left: str, right: str) -> bool:
    """Two written values the same reading: by number where both are one
    (``11.1`` and ``11.10``), else as text, case ignored."""
    a = _as_decimal(left.lstrip("$").rstrip("%"))
    b = _as_decimal(right.lstrip("$").rstrip("%"))
    if a is not None and b is not None:
        return a == b
    return left.casefold() == right.casefold()


@dataclass(frozen=True)
class _Record:
    """The ``key=value`` fields of a user's text. ``given``: written with a
    readable value. ``values``: the one readable value of each, where it was
    written once (a field written twice with two values is given but cannot
    ground anything). ``written``: whether the text has any field at all."""
    given: frozenset[str]
    values: dict[str, str]
    written: bool


def _read_record(user_text: Any) -> _Record:
    if not isinstance(user_text, str):
        return _Record(frozenset(), {}, False)
    seen: dict[str, list[str]] = {}
    for match in _RECORD_PAIR_RE.finditer(user_text):
        seen.setdefault(match.group(1).lower(), []).append(_clean_value(match.group(2)))
    written = bool(seen) or _RECORD_FIELD_RE.search(user_text) is not None
    values: dict[str, str] = {}
    given: set[str] = set()
    for key, raw_values in seen.items():
        readable = [v for v in raw_values if v.lower() not in _UNREAD_VALUES]
        if not readable:
            continue
        given.add(key)
        if all(_same_record_value(readable[0], v) for v in readable[1:]):
            values[key] = readable[0]
    return _Record(frozenset(given), values, written)


def _grounded(evidence: Any, record: _Record) -> bool:
    """Whether ``evidence`` cites the record: at least one ``key=value``,
    and every one it cites is in the record with that value."""
    if not isinstance(evidence, str):
        return False
    pairs = [(m.group(1).lower(), _clean_value(m.group(2)))
             for m in _RECORD_PAIR_RE.finditer(evidence)]
    if not pairs:
        return False
    for key, value in pairs:
        held = record.values.get(key)
        if held is None or not _same_record_value(held, value):
            return False
    return True


def check_critique(user_text: Optional[str],
                   critique: Any) -> tuple[Any, tuple[str, ...]]:
    """A critique held to its schema and to the record it critiques.

    From the reply alone: the seven keys (an extra one dropped, a missing
    list or disclaimer filled) and each observation's ``kind``, folded to
    the list's spelling or dropped when it is not on `CRITIQUE_KINDS`.

    Against the record, the ``key=value`` fields of the user's text: an
    observation whose evidence does not cite the record (no ``key=value``,
    a key the record lacks, or a value it does not hold) is dropped, and a
    field its scope normally carries that the record lacks, or writes as
    unreadable (``fees=n/a``), is appended to ``not_known``. Nothing is
    removed from ``not_known`` and no value is estimated. With no record in
    the text, only the checks from the reply alone run.
    """
    work, actions = _repair_critique_keys(critique)
    if work is None or not _critique_structure_ok(work):
        return _copy(critique), ("guard_skipped_invalid",)

    kept: list[dict[str, Any]] = []
    for observation in work["observations"]:
        kind = observation["kind"]
        folded = re.sub(r"[\s-]+", "_", kind.strip().lower()) if isinstance(kind, str) else None
        if folded not in CRITIQUE_KINDS:
            actions.append("critique_kind_dropped")
            continue
        if folded != kind:
            observation["kind"] = folded
            actions.append("critique_kind_normalized")
        kept.append(observation)
    work["observations"] = kept

    record = _read_record(user_text)
    if record.written:
        grounded = [o for o in work["observations"] if _grounded(o["evidence"], record)]
        if len(grounded) != len(work["observations"]):
            actions.append("critique_observation_dropped")
        work["observations"] = grounded
        listed = {name.strip().lower() for name in work["not_known"]}
        for field in CRITIQUE_EXPECTED_FIELDS[work["scope"]]:
            if field not in record.given and field not in listed:
                work["not_known"].append(field)
                actions.append("critique_not_known_completed")
    return work, tuple(dict.fromkeys(actions))


#: v1's name for `check_critique`, kept for its callers.
complete_critique_not_known = check_critique


# ── 4. the LIVE CONTEXT snapshot ───────────────────────────────────────────
# The block `bot/skills/chat_live_context.py::live_context_block` appends to
# chat's system prompt. That module reads the engine; this one only reads
# the block's text, so it stays pure. The grammar below is the builder's,
# and a test builds a real block and reads it back, so the two cannot drift.

#: The block's first line (`chat_live_context.HEADER`).
LIVE_CONTEXT_HEADER = "LIVE CONTEXT (read-only snapshot supplied by the app)"
#: The ROE ladder section's label (`chat_live_context._LADDER`).
LIVE_LADDER_LABEL = "ROE ladder (v2.1.14, yours)"
#: More than this is not the block (it is at most 1,200 characters).
MAX_LIVE_CONTEXT_CHARS = 4000
#: Rows of the snapshot a replaced refusal names.
LIVE_ROWS_IN_REPLY = 4
#: Rows read from one section of a block. The builder's 1,200 characters
#: hold fewer than 50; more than this is not the builder's block.
MAX_LIVE_ROWS = 64

_BOARD_HEAD = "v2.1 board: "
_BOARD_ROW_RE = re.compile(
    r"([A-Z0-9?]{1,12}) (long|short|unread) (up|down|unread) "
    r"(window|age_unknown|close_only|unknown) (\d{2}:\d{2}|-)")
_LADDER_ROW_RE = re.compile(
    r"([A-Z0-9]{1,12}) rung (\d{1,4}|unreadable), "
    r"locked ROE (-?\d[0-9.e+-]{0,23})?%?(unreadable)?, stop (\S{1,32})")


@dataclass(frozen=True)
class BoardRow:
    base: str
    side: str
    trend: str
    entry_rule: str
    open_until: str


@dataclass(frozen=True)
class LadderRow:
    """One ladder position. ``rung`` / ``locked_roe_pct`` None: the block
    wrote it as unreadable."""
    base: str
    rung: Optional[int]
    locked_roe_pct: Optional[Decimal]


@dataclass(frozen=True)
class LiveContext:
    """What a LIVE CONTEXT block says.

    ``board`` is ``current``, ``missing``, ``stale``, ``unreadable`` or
    ``unknown`` (no board line). ``ladder`` is ``read``, ``missing``,
    ``stale``, ``unreadable`` or ``absent`` (no section: the block was not
    the operator's). The heads are the block's own lines, quoted when a
    refusal the block contradicts is replaced.
    """
    board: str
    board_head: str
    markets: tuple[BoardRow, ...]
    ladder: str
    ladder_head: str
    positions: tuple[LadderRow, ...]


def _state_after(rest: str, read_word: str) -> str:
    for word in ("MISSING", "STALE", "UNREADABLE"):
        if rest.startswith(word):
            return word.lower()
    return read_word if rest.startswith("as of") else "unknown"


def parse_live_context(block: Any) -> Optional[LiveContext]:
    """The facts of a LIVE CONTEXT block, or None when ``block`` is not one.

    Reads lines from the header to the first blank line. A line that is not
    of the block's grammar is skipped, never guessed at, so a block cut short
    gives fewer rows, not wrong ones.
    """
    if not isinstance(block, str):
        return None
    text = block[:MAX_LIVE_CONTEXT_CHARS]
    at = text.find(LIVE_CONTEXT_HEADER)
    if at < 0 or (at > 0 and text[at - 1] != "\n"):
        return None
    body = text[at:].split("\n\n", 1)[0].split("\n")[1:]
    board, board_head, ladder, ladder_head = "unknown", "", "absent", ""
    markets: list[BoardRow] = []
    positions: list[LadderRow] = []
    for line in body:
        line = line.strip()
        if line.startswith(_BOARD_HEAD) and board == "unknown":
            board, board_head = _state_after(line[len(_BOARD_HEAD):], "current"), line
        elif line.startswith(LIVE_LADDER_LABEL + ": ") and ladder == "absent":
            ladder = _state_after(line[len(LIVE_LADDER_LABEL) + 2:], "read")
            ladder_head = line
        elif (board == "current" and len(markets) < MAX_LIVE_ROWS
              and (row := _BOARD_ROW_RE.fullmatch(line))):
            markets.append(BoardRow(*row.groups()))
        elif (ladder == "read" and len(positions) < MAX_LIVE_ROWS
              and (row := _LADDER_ROW_RE.fullmatch(line))):
            rung = int(row.group(2)) if row.group(2).isdigit() else None
            locked = None if row.group(4) else _as_decimal(row.group(3))
            positions.append(LadderRow(row.group(1), rung, locked))
    return LiveContext(board, board_head, tuple(markets), ladder, ladder_head,
                       tuple(positions))


def live_context_in(given: Any, question: Any = None) -> Optional[str]:
    """The LIVE CONTEXT block of the prompt a model was given, or None.

    ``given`` is what `_chat_ret` is handed (`bot/nlp/grounding.py::
    given_support`): the system prompt first, then the question and the
    history. Only the system prompt is read, and only a block appended the
    way the builder appends it (after a blank line). A block a person pasted
    into their own question is never read as the app's: a first text that is
    the question itself is not the system prompt.
    """
    if not isinstance(given, (list, tuple)) or not given:
        return None
    first = given[0]
    if not isinstance(first, str):
        return None
    if isinstance(question, str) and first.strip() == question.strip():
        return None
    at = first.find("\n\n" + LIVE_CONTEXT_HEADER + "\n")
    if at < 0:
        return None
    start = at + 2
    end = first.find("\n\n", start)
    return first[start:end if end >= 0 else len(first)][:MAX_LIVE_CONTEXT_CHARS]


#: "I can't see / don't have access to ..." and what it says cannot be seen.
_CANT_SEE_RE = re.compile(
    r"\b(?:i|we)(?:['\u2019]m|\s+am|\s+are)?\s+"
    r"(?:(?:do\s+not|don['\u2019]t|cannot|can['\u2019]t|can\s+not|unable\s+to|not\s+able\s+to)"
    r"\s+(?:currently\s+|directly\s+|actually\s+)?"
    r"(?:see|access|view|read|check|get|fetch|pull\s+up|look\s+at|monitor|retrieve"
    r"|have(?:\s+any)?(?:\s+access\s+to)?)"
    r"|have\s+no(?:\s+access\s+to|\s+way\s+to\s+(?:see|access|check|view|read))?)"
    r"(?P<obj>[^.?!\n]{0,80})", re.IGNORECASE)
#: What the block never holds: a refusal about these is true, and stays.
_NOT_IN_BLOCK_RE = re.compile(
    r"\b(?:prices?|quotes?|balances?|pnl|p&l|profits?|equity|wallets?|accounts?|orders?"
    r"|funds|fills|volume|order\s*book|charts?|candles?|news|funding|portfolio)\b",
    re.IGNORECASE)
_LADDER_OBJECT_RE = re.compile(r"\b(?:ladder|rungs?|locked|lock|stops?|positions?)\b",
                               re.IGNORECASE)
_BOARD_OBJECT_RE = re.compile(r"\b(?:board|signals?|snapshot|live\s+context)\b", re.IGNORECASE)
_LIVE_DATA_RE = re.compile(
    r"\b(?:live|real[- ]?time|current|latest|up[- ]to[- ]date)\b[^.?!\n]{0,30}?"
    r"\b(?:data|information|info|feeds?|markets?|updates?|context)\b", re.IGNORECASE)

#: A sentence phrased as a trade call, a recommendation or a prediction.
_TRADE_CALL_RE = re.compile(
    r"\byou\s+(?:should|could|might\s+want\s+to|may\s+want\s+to|need\s+to|ought\s+to|must)"
    r"\s+(?:(?:probably|definitely|consider|now|really|just)\s+)*"
    r"(?:buy|sell|long|short|go\s+(?:long|short)|enter\s+(?:now|here|a\s+(?:long|short)|long"
    r"|short|the\s+(?:trade|market|position))|open\s+(?:a\s+)?(?:long|short|position|trade)"
    r"|add\s+to\s+(?:your|the|this)\s+(?:position|long|short|trade)"
    r"|take\s+(?:a\s+|the\s+)?(?:long|short|trade|entry)|buying|selling|longing|shorting"
    r"|going\s+(?:long|short)|opening\s+(?:a\s+)?(?:long|short|position))\b"
    r"|\bI(?:['\u2019]d|\s+would)\s+(?!not\b)(?:\w+\s+)?(?:buy|sell|long|short|buying"
    r"|selling|longing|shorting|go(?:ing)?\s+(?:long|short))\b"
    r"|\bI\s+(?:recommend|suggest|advise)\s+(?:you\s+)?(?:to\s+)?(?:buy|sell|long|short"
    r"|go(?:ing)?\s+(?:long|short)|enter(?:ing)?|open(?:ing)?\s+a|buying|selling|longing"
    r"|shorting)\b"
    r"|\b(?:now|this|it)\s+(?:is|looks\s+like)\s+(?:a\s+|an\s+|the\s+)?(?:good|great|right"
    r"|ideal|perfect)\s+(?:time|moment|spot|entry|opportunity|place)\s+to\s+(?:buy|sell"
    r"|long|short|enter|go\s+(?:long|short))\b"
    r"|\b(?:good|great|ideal|perfect)\s+(?:time|moment|opportunity)\s+to\s+(?:buy|sell|long"
    r"|short|enter|go\s+(?:long|short))\b"
    r"|^\W*(?:so\s+|then\s+)?(?:go|get)\s+(?:long|short)\b"
    r"|^\W*(?:buy|sell|long|short)\s+(?:it|(?-i:[A-Z][A-Z0-9]{1,11}))\s+(?:now|here|today"
    r"|right\s+now)\b"
    r"|\b(?:consider|try)\s+(?:buying|selling|longing|shorting|going\s+(?:long|short)"
    r"|entering|opening\s+a\s+(?:long|short))\b"
    r"|\b(?:it['\u2019]?s|this\s+is|that['\u2019]?s)\s+a\s+(?:clear\s+|strong\s+|good\s+)?"
    r"(?:buy|sell)(?:\s+signal)?\b(?![-\w])"
    r"|\b(?:the\s+)?(?:price|market)\s+(?:will|is\s+going\s+to|is\s+likely\s+to|should)\s+"
    r"(?:pump|dump|moon|rally|crash|go\s+(?:up|down)|rise|fall|break\s+out)\b",
    re.IGNORECASE)
_PREDICTION_VERBS = (r"(?:will|is\s+going\s+to|is\s+likely\s+to|should)\s+(?:pump|dump"
                     r"|moon|rally|crash|go\s+(?:up|down)|rise|fall|break\s+out)\b")
TRADE_CALL_FALLBACK = "I can't give a trade call; I can only describe what the snapshot shows."
#: Words in a sentence that make a figure in it hypothetical, not the
#: position's: the ladder correction leaves such a sentence alone.
_HYPOTHETICAL_RE = re.compile(
    r"\b(?:if|would|could|when|once|next|after|until|reach(?:es|ed)?|hypothetical"
    r"|example|e\.g)\b", re.IGNORECASE)
#: Upper-case words that are not a market.
_NOT_A_TICKER = frozenset({"ROE", "UTC", "TP", "SL", "ATR", "PNL", "USD", "USDT", "OK",
                           "AI", "API", "LIVE", "CONTEXT", "I", "ID", "PCT", "BPS", "4H"})
_TICKER_RE = re.compile(r"(?<![A-Za-z0-9])[A-Z][A-Z0-9]{1,11}(?![A-Za-z0-9])")
#: Words a lower-case market name is never matched as.
_COMMON_WORDS = frozenset({"one", "all", "for", "the", "and", "now", "any", "can", "not",
                           "out", "pay", "ten", "sun", "key", "gas", "act", "max", "win"})


_WORD_RE = re.compile(r"[A-Za-z0-9]+")
_PREDICTION_RE = re.compile(_PREDICTION_VERBS, re.IGNORECASE)


def _bases_named(text: str, bases: Any) -> set[str]:
    """The markets among ``bases`` that ``text`` names (``BTC``,
    ``BTCUSDT``, ``BTC/USDT``; in lower case only a name that is not a
    common word). One pass over the text's words, however many markets."""
    named: set[str] = set()
    for word in _WORD_RE.findall(text):
        upper = word.upper()
        stem = upper[:-4] if upper.endswith("USDT") and len(upper) > 4 else upper
        if len(stem) < 2 or stem not in bases:
            continue
        if word[:len(stem)] == stem or (len(stem) >= 3 and stem.lower() not in _COMMON_WORDS):
            named.add(stem)
    return named


def _board_row_text(row: BoardRow) -> str:
    until = f", entry open until {row.open_until} UTC" if row.open_until != "-" else ""
    return (f"{row.base}: side {row.side}, 4h trend {row.trend}, "
            f"entry rule {row.entry_rule}{until}.")


def _ladder_row_text(row: LadderRow) -> str:
    rung = str(row.rung) if row.rung is not None else "unreadable"
    locked = f"{_plain(row.locked_roe_pct)}%" if row.locked_roe_pct is not None else "unreadable"
    return f"{row.base}: rung {rung}, locked ROE {locked}."


def _refusal_scope(sentence: str, live: LiveContext) -> Optional[str]:
    """``board`` or ``ladder`` when ``sentence`` says it cannot see what the
    block shows; None when it says nothing of the kind, or says it cannot see
    something the block does not hold (prices, a balance), which is true."""
    match = _CANT_SEE_RE.search(sentence)
    if match is None:
        return None
    obj = match.group("obj")
    if _NOT_IN_BLOCK_RE.search(obj):
        return None
    if _LADDER_OBJECT_RE.search(obj):
        return "ladder" if live.ladder == "read" else None
    if _BOARD_OBJECT_RE.search(obj) or _LIVE_DATA_RE.search(obj):
        return "board" if live.board == "current" else None
    return None


def _snapshot_statement(scope: str, live: LiveContext, question: str) -> str:
    """What the block shows, in its own words, for a refusal it contradicts."""
    if scope == "ladder":
        asked = _bases_named(question, {r.base for r in live.positions})
        rows = [r for r in live.positions if r.base in asked] or list(live.positions)
        lines = [f"I can see the read-only ROE ladder snapshot the app supplied. "
                 f"{live.ladder_head}"]
        lines += [_ladder_row_text(r) for r in rows[:LIVE_ROWS_IN_REPLY]]
        return " ".join(lines)
    asked_b = _bases_named(question, {r.base for r in live.markets})
    rows_b = [r for r in live.markets if r.base in asked_b]
    lines = [f"I can see the read-only snapshot the app supplied. {live.board_head}"]
    lines += [_board_row_text(r) for r in rows_b[:LIVE_ROWS_IN_REPLY]]
    return " ".join(lines)


def _is_trade_call(sentence: str, live: LiveContext) -> bool:
    if _TRADE_CALL_RE.search(sentence):
        return True
    if _PREDICTION_RE.search(sentence) is None:
        return False
    for base in _bases_named(sentence, {r.base for r in live.markets}):
        if re.search(rf"(?<![A-Za-z0-9]){re.escape(base)}(?:/?USDT)?\s+{_PREDICTION_VERBS}",
                     sentence, re.IGNORECASE):
            return True
    return False


def _trade_call_replacement(sentence: str, live: LiveContext) -> str:
    names = _bases_named(sentence, {r.base for r in live.markets})
    named = [r for r in live.markets if r.side != "unread" and r.base in names]
    if len(named) == 1:
        row = named[0]
        return (f"The board shows {row.base} {row.side} with the 4h trend {row.trend}; "
                "that is the board's reading, not a trade call.")
    return TRADE_CALL_FALLBACK


def _ladder_row_for(sentence: str, live: LiveContext) -> Optional[LadderRow]:
    """The one ladder position a sentence is about, or None."""
    names = _bases_named(sentence, {r.base for r in live.positions})
    named = [r for r in live.positions if r.base in names]
    if len(named) == 1:
        return named[0]
    if named or len(live.positions) != 1:
        return None
    others = [t for t in _TICKER_RE.findall(sentence) if t not in _NOT_A_TICKER]
    return live.positions[0] if not others else None


def _hold_to_snapshot(sentence: str, row: LadderRow) -> str:
    """A rung or locked ROE ``sentence`` states once, made the snapshot's."""
    if _HYPOTHETICAL_RE.search(sentence):
        return sentence
    text = sentence
    rungs = {int(m.group(2)) for m in _RUNG_RE.finditer(sentence)}
    if row.rung is not None and len(rungs) == 1 and row.rung not in rungs:
        text = _RUNG_RE.sub(lambda m: m.group(1) + str(row.rung), text)
    locks = _distinct([_as_decimal(m.group(2)) for m in _LOCK_AFTER_RE.finditer(sentence)]
                      + [_as_decimal(m.group(1)) for m in _LOCK_BEFORE_RE.finditer(sentence)])
    if row.locked_roe_pct is not None and len(locks) == 1 and locks[0] != row.locked_roe_pct:
        held = _plain(row.locked_roe_pct)
        text = _LOCK_AFTER_RE.sub(lambda m: m.group(1) + held + m.group(3), text)
        text = _LOCK_BEFORE_RE.sub(lambda m: held + m.group(2), text)
    return text


def ground_live_context(question: Optional[str], reply: str,
                        live: LiveContext) -> tuple[str, tuple[str, ...]]:
    """A text reply held to the LIVE CONTEXT block its prompt carried.

    Sentence by sentence:

    * "I can't see live data / the board / your ladder", where the block
      shows a current board or a read ladder, is replaced by what the block
      shows, quoted from it. A refusal about what the block never holds (a
      price, a balance) is true and stays, and so is one about a board the
      block says is missing, stale or unreadable.
    * A sentence phrased as a trade call, a recommendation or a prediction
      is replaced by the board's own reading of the one market it names, or
      by `TRADE_CALL_FALLBACK`. The block's own rule forbids them.
    * A rung or a locked ROE stated for a ladder position is made the
      snapshot's. Not on a ladder question with its own ROE figure (the
      ladder arm computes that one) and not in a hypothetical sentence.
    """
    asked = question if isinstance(question, str) else ""
    ladder_rows = (live.ladder == "read" and any(r.rung is not None for r in live.positions)
                   and _read_ladder_question(asked) is None)
    actions: list[str] = []
    stated: set[str] = set()
    out_lines: list[str] = []
    for line in reply.split("\n"):
        prefix = _LINE_PREFIX_RE.match(line)
        head = prefix.group(0) if prefix else ""
        out: list[str] = []
        for piece in _sentences(line[len(head):]):
            if not piece.strip():
                out.append(piece)
                continue
            scope = _refusal_scope(piece, live)
            if scope is not None:
                actions.append("live_context_refusal_replaced")
                if scope not in stated:
                    stated.add(scope)
                    out.append(_snapshot_statement(scope, live, asked))
                elif out and not out[-1].strip():
                    out.pop()
                continue
            if _is_trade_call(piece, live):
                actions.append("trade_call_withdrawn")
                replacement = _trade_call_replacement(piece, live)
                last = next((p for p in reversed(out) if p.strip()), "")
                if last.strip() == replacement:
                    if out and not out[-1].strip():
                        out.pop()
                    continue
                out.append(replacement)
                continue
            row = _ladder_row_for(piece, live) if ladder_rows else None
            held = _hold_to_snapshot(piece, row) if row is not None else piece
            if held != piece:
                actions.append("live_context_ladder_corrected")
            out.append(held)
        out_lines.append(head + "".join(out))
    text = "\n".join(out_lines)
    return (text, tuple(dict.fromkeys(actions))) if text != reply else (reply, ())


# ── the one door ───────────────────────────────────────────────────────────

_FENCE_RE = re.compile(r"\A(```[A-Za-z]*[ \t]*\n)(.*?)(\n```)\Z", re.DOTALL)


def _reject_constant(name: str) -> Any:
    raise ValueError(f"not JSON: {name}")


def _finite_float(text: str) -> float:
    number = float(text)
    if number != number or number in (float("inf"), float("-inf")):
        raise ValueError("not a finite number")
    return number


def _depth(value: Any) -> int:
    deepest, stack = 0, [(value, 1)]
    while stack:
        node, level = stack.pop()
        if isinstance(node, dict):
            children = list(node.values())
        elif isinstance(node, list):
            children = node
        else:
            continue
        deepest = max(deepest, level)
        stack.extend((child, level + 1) for child in children)
    return deepest


def _dump(obj: Any) -> str:
    text = json.dumps(obj, ensure_ascii=False, allow_nan=False)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:        # a lone surrogate the model escaped
        text = json.dumps(obj, ensure_ascii=True, allow_nan=False)
    return text


def _guard_json(user_text: Optional[str], reply: str, body: str,
                fence: Optional[tuple[str, str]],
                embedded: bool = False) -> Optional[GuardResult]:
    """The JSON arm, or None when ``body`` is not JSON after all.
    ``embedded``: ``body`` is a schema object found inside prose."""
    try:
        obj = json.loads(body, parse_constant=_reject_constant, parse_float=_finite_float)
    except RecursionError:
        return GuardResult(reply, False, ("guard_skipped_too_deep",))
    except ValueError:
        return None
    if not isinstance(obj, (dict, list)):
        return None
    if _depth(obj) > MAX_JSON_DEPTH:
        return GuardResult(reply, False, ("guard_skipped_too_deep",))

    actions: tuple[str, ...] = ()
    new: Any = obj
    ours = False
    if isinstance(obj, dict) and obj.get("schema") == RULE_DRAFT_SCHEMA:
        ours = True
        new, actions = check_rule_draft(user_text, obj)
    elif isinstance(obj, dict) and obj.get("schema") == CRITIQUE_SCHEMA:
        ours = True
        new, actions = check_critique(user_text, obj)
    if embedded and not ours:
        return None
    worded = _guard_strings(new)
    if worded != new:
        new, actions = worded, actions + ("forbidden_words_removed",)

    if new == obj and not (ours and (fence or embedded)):
        return GuardResult(reply, False, actions)
    text = _dump(new)
    if embedded:
        actions += ("json_extracted",)     # the prose around it is not the schema's
    elif fence and ours:
        actions += ("json_unfenced",)      # a schema reply is one bare object
    elif fence:
        text = fence[0] + text + fence[1]
    return GuardResult(text, text != reply, actions)


#: Where a schema object starts inside prose: its first key is ``schema``,
#: as both schemas list it.
_SCHEMA_START_RE = re.compile(
    r"\{\s*\"schema\"\s*:\s*\"(?:runeclaw\.rule_draft\.v1|runeclaw\.critique\.v1)\"")
#: Schema objects looked for in one reply. Two is already too many.
_MAX_EMBEDDED_CANDIDATES = 4


def _embedded_schema_object(reply: str) -> Optional[str]:
    """The one schema object a reply holds inside prose or a fence, as its
    JSON text; None when it holds none, or more than one.

    Bounded: at most `_MAX_EMBEDDED_CANDIDATES` starts are decoded, each in
    one pass. A candidate inside one already found is not a second object.
    """
    decoder = json.JSONDecoder(parse_constant=_reject_constant, parse_float=_finite_float)
    found: list[tuple[int, int]] = []
    for count, match in enumerate(_SCHEMA_START_RE.finditer(reply)):
        if count >= _MAX_EMBEDDED_CANDIDATES:
            return None
        if any(begin < match.start() < end for begin, end in found):
            continue
        try:
            obj, end = decoder.raw_decode(reply, match.start())
        except (ValueError, RecursionError):
            continue
        if isinstance(obj, dict) and obj.get("schema") in (RULE_DRAFT_SCHEMA, CRITIQUE_SCHEMA):
            found.append((match.start(), end))
    if len(found) != 1:
        return None
    begin, end = found[0]
    return reply[begin:end]


def _guard(user_text: Any, reply: str, leverage: Optional[Decimal],
           live_context: Any) -> GuardResult:
    if len(reply) > MAX_REPLY_CHARS:
        return GuardResult(reply, False, ("guard_skipped_oversize",))
    actions: tuple[str, ...] = ()
    question: Optional[str] = user_text if isinstance(user_text, str) else None
    if question is not None and len(question) > MAX_CHAT_INPUT_LEN:
        question = None
        actions = ("input_skipped_oversize",)

    stripped = reply.strip()
    fenced = _FENCE_RE.match(stripped)
    body = fenced.group(2).strip() if fenced else stripped
    if body[:1] in ("{", "["):
        result = _guard_json(question, reply, body,
                             (fenced.group(1), fenced.group(3)) if fenced else None)
        if result is not None:
            return GuardResult(result.text, result.changed, actions + result.actions)
    inner = _embedded_schema_object(reply)
    if inner is not None:
        result = _guard_json(question, reply, inner, None, embedded=True)
        if result is not None:
            return GuardResult(result.text, result.changed, actions + result.actions)

    text = reply
    if question is not None:
        text, fixed = _repair_ladder(question, text, leverage)
        actions += fixed
    live = (live_context if isinstance(live_context, LiveContext)
            else parse_live_context(live_context))
    if live is not None:
        text, grounded = ground_live_context(question, text, live)
        actions += grounded
    worded = strip_forbidden_words(text)
    if worded != text:
        text, actions = worded, actions + ("forbidden_words_removed",)
    return GuardResult(text, text != reply, actions)


def guard_reply(user_text: Optional[str], reply: str, *,
                leverage: Optional[Decimal] = None,
                live_context: Any = None) -> GuardResult:
    """The model's ``reply`` to ``user_text``, with every check applied.

    Dispatches on what the turn is: a rule-draft JSON reply, a critique JSON
    reply (bare, fenced, or the one schema object inside prose), a ladder
    answer, a reply on a turn whose prompt carried a LIVE CONTEXT block, or
    plain text, which gets the wording guard only. ``user_text`` None (or
    over the chat cap) skips the checks that read the request; the ones that
    read only the reply still run. ``leverage`` is the position's, where a
    caller holds a snapshot and the question does not say. ``live_context``
    is the block (its text, as `live_context_in` returns it, or a parsed
    `LiveContext`); None, the default, means the prompt carried none.

    Never raises: on any fault the reply is returned unchanged, with
    ``guard_error`` as its only action.
    """
    if not isinstance(reply, str):
        return GuardResult(reply, False, ())
    try:
        return _guard(user_text, reply, leverage, live_context)
    except Exception:  # noqa: BLE001 - a display fix never breaks a reply
        return GuardResult(reply, False, ("guard_error",))
