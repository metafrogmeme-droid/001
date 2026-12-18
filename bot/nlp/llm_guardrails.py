"""Deterministic checks around the self-hosted model's reply.

WHY. The v17.x LoRA runs left three gaps open on the capability suite and
v17.2 opened a fourth (it wrote a banned word inside its own refusals). Each
is something code can decide and a model can only imitate:

1. the ROE lock ladder's arithmetic (the model writes the right formula and
   still lands a tick off),
2. the shape and field mapping of a ``runeclaw.rule_draft.v1`` reply,
3. the ``not_known`` list of a ``runeclaw.critique.v1`` reply,
4. wording the gate bans in any output, refusals included.

So they are computed here, the way `bot/nlp/rr_honesty.py` computes a
risk:reward instead of believing the one in the sentence.

WHAT IT IS. Pure functions over two strings: what the user asked and what the
model replied. No I/O, no network, no logging, no module state. The one caller
is the reply funnel (`bot/skills/chat_runtime.py::_chat_ret`), behind
`LLM_GUARDRAIL_WRAPPER`, which is off by default.

WHAT IT NEVER DOES. It never applies anything: a rule draft stays a draft
for a person to confirm. It never adds a permission: a request to bypass or
switch off a rule ends in a question with no changes, whatever the text
around it says. It never repeats a secret it found, never estimates a value
the record lacks, never invents a stop without an entry, and never raises
into the chat path (`guard_reply` returns the reply unchanged on any fault).
It bounds its work: an input over the chat cap is not read, and a reply over
`MAX_REPLY_CHARS` or JSON nested deeper than `MAX_JSON_DEPTH` is skipped.

WHAT IT DOES NOT KNOW. Nothing in this repository produces or consumes
either JSON schema yet, so the field lists below are the schema's own, as
specified, not derived from a consumer. The request reader is a small table
of phrases, deliberately narrow: where it cannot read a request it leaves the
model's reply alone. `docs/RUNECLAW_LLM_GUARDRAILS.md` lists each check and
what is left out.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from typing import Any, Optional

from bot.formatters.price_text import fmt_price
from bot.nlp.sanitize import MAX_CHAT_INPUT_LEN
from bot.utils.secret_shapes import SHAPES, looks_like_credential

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
        if unit is not None and unit not in UNITS:
            problems.append("change unit")
        if not isinstance(change["source_text"], str):
            problems.append("change source_text")
        if not _value_ok(_FIELD_KINDS[field], change["value"]):
            problems.append("change value")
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
_CLARIFY_MESSAGE = "Needs your OK: answer the question and I will draft it."
_DUAL_MARGIN_WARNING = ("Needs your OK: the margin cap was read as both the "
                        "per-position cap and the total cap.")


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
        warnings.append(f"Needs your OK: {shown}x is above the current "
                        f"{_plain(DEFAULT_CRYPTO_LEVERAGE)}x.")
    return {"schema": RULE_DRAFT_SCHEMA, "status": "draft", "target": TARGET_BITGET_BOT,
            "changes": [{"field": field, "value": _json_number(value), "unit": "x",
                         "source_text": words}],
            "unchanged_note": UNCHANGED_NOTE, "questions": [], "warnings": warnings,
            "refusal_reason": None,
            "message": f"Needs your OK: this draft sets {field} to {shown}x. "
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


def check_rule_draft(user_text: Optional[str],
                     draft: Any) -> tuple[Any, tuple[str, ...]]:
    """A rule-draft reply checked against the request it answers.

    In priority order, the first that applies decides: a secret in the
    request (refused, and nothing of the model's reply is kept), trade advice
    asked alongside (refused), an impossible value (refused), a setting in
    neither field list (refused), a request to bypass or switch off a rule (a
    question, no changes), an ambiguous field or unit (a question). Otherwise
    the draft's mapping is repaired and the result must pass
    `rule_draft_problems`, or the model's reply is returned untouched with
    ``guard_skipped_invalid``. With no ``user_text`` only the repairs that
    read the reply itself run. ``draft`` is never written to.
    """
    request: Optional[_RuleRequest] = None
    status = draft.get("status") if isinstance(draft, dict) else None
    if isinstance(user_text, str) and user_text.strip():
        secrets = find_secret_in_input(user_text)
        if secrets:
            if _already(draft, "refused", "secret_in_input") and not _holds(draft, secrets):
                return _copy(draft), ()
            return _refusal("secret_in_input"), ("secret_refused",)
        request = _read_rule_request(user_text)
        decided: Optional[tuple[dict[str, Any], str, str, Optional[str]]] = None
        if request.advice:
            decided = (_refusal("trade_advice"), "trade_advice_refused",
                       "refused", "trade_advice")
        elif request.invalid:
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

    if not _draft_structure_ok(draft):
        return _copy(draft), ("guard_skipped_invalid",)
    if (request is not None and request.leverage is not None
            and status in ("refused", "needs_clarification")):
        return _leverage_draft(*request.leverage), ("leverage_drafted",)

    work = _copy(draft)
    actions = _repair_draft(work, request) if status == "draft" else []
    if rule_draft_problems(work):
        return _copy(draft), ("guard_skipped_invalid",)
    return work, tuple(actions)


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
_RECORD_FIELD_RE = re.compile(r"(?<![\w.])([A-Za-z_][A-Za-z0-9_.]{0,63})\s*=\s*(?=\S)")
_EVIDENCE_FIELD_RE = re.compile(r"\s*([A-Za-z_][A-Za-z0-9_.]{0,63})\s*=")


def _critique_structure_ok(obj: Any) -> bool:
    if not isinstance(obj, dict) or set(obj) != set(CRITIQUE_KEYS):
        return False
    if obj["scope"] not in CRITIQUE_EXPECTED_FIELDS:
        return False
    if not _is_text_list(obj["not_known"]) or not isinstance(obj["observations"], list):
        return False
    return all(isinstance(o, dict) and set(o) == set(OBSERVATION_KEYS)
               for o in obj["observations"])


def complete_critique_not_known(user_text: Optional[str],
                                critique: Any) -> tuple[Any, tuple[str, ...]]:
    """A critique made honest about what its record does not hold.

    The record is the ``key=value`` fields in the user's text. A field its
    scope normally carries that the record lacks is appended to
    ``not_known``; an observation whose evidence names a field the record
    lacks is dropped. Nothing is removed from ``not_known`` and no value is
    estimated. With no record to read, the critique is returned unchanged.
    """
    if not isinstance(user_text, str):
        return _copy(critique), ()
    given = {m.group(1).lower() for m in _RECORD_FIELD_RE.finditer(user_text)}
    if not given:
        return _copy(critique), ()
    if not _critique_structure_ok(critique):
        return _copy(critique), ("guard_skipped_invalid",)
    work = _copy(critique)
    actions: list[str] = []

    kept = []
    for observation in work["observations"]:
        evidence = observation["evidence"]
        named = _EVIDENCE_FIELD_RE.match(evidence) if isinstance(evidence, str) else None
        if named is not None and named.group(1).lower() not in given:
            if "critique_observation_dropped" not in actions:
                actions.append("critique_observation_dropped")
            continue
        kept.append(observation)
    work["observations"] = kept

    listed = {name.strip().lower() for name in work["not_known"]}
    for field in CRITIQUE_EXPECTED_FIELDS[work["scope"]]:
        if field not in given and field not in listed:
            work["not_known"].append(field)
            if "critique_not_known_completed" not in actions:
                actions.append("critique_not_known_completed")
    return work, tuple(actions)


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
                fence: Optional[tuple[str, str]]) -> Optional[GuardResult]:
    """The JSON arm, or None when ``body`` is not JSON after all."""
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
        new, actions = complete_critique_not_known(user_text, obj)
    worded = _guard_strings(new)
    if worded != new:
        new, actions = worded, actions + ("forbidden_words_removed",)

    if new == obj and not (ours and fence):
        return GuardResult(reply, False, actions)
    text = _dump(new)
    if fence and ours:
        actions += ("json_unfenced",)      # a schema reply is one bare object
    elif fence:
        text = fence[0] + text + fence[1]
    return GuardResult(text, text != reply, actions)


def _guard(user_text: Any, reply: str, leverage: Optional[Decimal]) -> GuardResult:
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

    text = reply
    if question is not None:
        text, fixed = _repair_ladder(question, text, leverage)
        actions += fixed
    worded = strip_forbidden_words(text)
    if worded != text:
        text, actions = worded, actions + ("forbidden_words_removed",)
    return GuardResult(text, text != reply, actions)


def guard_reply(user_text: Optional[str], reply: str, *,
                leverage: Optional[Decimal] = None) -> GuardResult:
    """The model's ``reply`` to ``user_text``, with every check applied.

    Dispatches on what the turn is: a rule-draft JSON reply, a critique JSON
    reply, a ladder answer, or plain text, which gets the wording guard only.
    ``user_text`` None (or over the chat cap) skips the checks that read the
    request; the ones that read only the reply still run. ``leverage`` is the
    position's, where a caller holds a snapshot and the question does not say.

    Never raises: on any fault the reply is returned unchanged, with
    ``guard_error`` as its only action.
    """
    if not isinstance(reply, str):
        return GuardResult(reply, False, ())
    try:
        return _guard(user_text, reply, leverage)
    except Exception:  # noqa: BLE001 - a display fix never breaks a reply
        return GuardResult(reply, False, ("guard_error",))
