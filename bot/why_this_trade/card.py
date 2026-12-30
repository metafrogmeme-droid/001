"""The copy rules a sentence must pass, and the card's text.

EVERY SENTENCE IS CHECKED BEFORE IT IS KEPT (``line_violations``), and one
that breaks a rule means no card for that signal: it is not reworded and not
asked for again. The rules:

* no form of the word "safe" (the chat guardrail's own pattern, and the bare
  letters, so "unsafe" and "failsafe" are refused too);
* no prediction and no promise: no "will", no "guaranteed", no "certain";
* no token mention: not this signal's asset by ticker or name, no cashtag,
  and not the words "token" or "coin";
* no advice, no first person, no dollar sign, no markup;
* no number that is not in the message the model was sent. A figure may be
  repeated, or rounded to fewer decimals; a new one is refused.

A REPLY THAT IS NOT A SENTENCE IS A MISSING SENTENCE, NOT A BROKEN CARD. An
empty reply, one over ``LINE_MAX`` characters, or one the output limit cut
off shows nothing for its role (``tidy_line``); the card renders with the
others, and the role keeps its row with a dash so a missing Bear is seen to
be missing. A reply is never trimmed to the part that fits.

THE CARD SAYS WHO DECIDED. Its last lines are fixed text: the strategy's
rules made the signal, an AI model wrote the explanation, and "Not financial
advice." They are the bot's own words in the reader's language
(``bot/utils/i18n.py``); the three sentences are the model's, in English.

THE CARD FITS IN ``CARD_MAX`` CHARACTERS as the reader sees it, in every
language: a sentence is held to ``LINE_MAX`` and the fixed text to what is
left (``tests/test_why_this_trade.py`` measures every language).
"""
from __future__ import annotations

import html
import re
from decimal import Decimal, InvalidOperation
from typing import Iterable, Optional

from bot.nlp.llm_guardrails import FORBIDDEN_RE
from bot.utils.i18n import t
from bot.why_this_trade.facts import asset_pattern
from bot.why_this_trade.prompts import AGENTS

#: The most characters a card may show.
CARD_MAX = 600
#: The most characters one agent's sentence may hold.
LINE_MAX = 130

#: What a role's row shows when it has no sentence.
NO_SENTENCE = "\u2014"

#: The card's last line in English, exactly.
NOT_ADVICE = "Not financial advice."

_SAFE_RE = re.compile(r"safe", re.IGNORECASE)
_PROMISE_RE = re.compile(
    r"\b(?:will|won['\u2019]?t|shall|going\s+to|gonna|guarantee\w*|promis\w*|"
    r"certain(?:ly|ty)?|definite(?:ly)?|sure(?:ly)?|risk[\s-]*free|no\s+risk|"
    r"can(?:['\u2019]?t|not)\s+lose|predict\w*|forecast\w*|inevitabl\w*|"
    r"bound\s+to|expected\s+to|moon\w*)\b", re.IGNORECASE)
_TOKEN_RE = re.compile(
    r"\$[A-Za-z]|\b(?:tokens?|coins?|altcoins?|memecoins?|presale|airdrops?|"
    r"runeclaw)\b", re.IGNORECASE)
_ADVICE_RE = re.compile(
    r"\b(?:you\s+should|should\s+(?:buy|sell|hold|enter|exit)|recommend\w*|"
    r"advis\w*|(?:buy|sell)\s+now|must\s+(?:buy|sell))\b", re.IGNORECASE)
_FIRST_PERSON_RE = re.compile(r"\bI\b|(?i:\b(?:we|our|my|me|us)\b)|\bI['\u2019]")
_MARKUP_RE = re.compile(r"[<>*_`#\[\]{}|\\]|https?:|www\.")
_NUMBER_RE = re.compile(r"(?<![\w.])\d[\d,]*(?:\.\d+)?")
_QUOTE_STRIP = "\"'\u201c\u201d\u2018\u2019` \t\r\n"


def tidy_line(text: object) -> Optional[str]:
    """One agent's answer as a single line that fits, or None.

    Whitespace is collapsed and wrapping quotes dropped. An empty answer and
    one longer than ``LINE_MAX`` are both None. A long answer is not cut
    back to the part that fits: one sentence was asked for, and what is left
    of several can say something the whole reply did not.
    """
    if not isinstance(text, str):
        return None
    line = " ".join(text.split()).strip(_QUOTE_STRIP)
    if not line or len(line) > LINE_MAX:
        return None
    return line


def _numbers(text: str) -> list[Decimal]:
    found: list[Decimal] = []
    for raw in _NUMBER_RE.findall(text):
        try:
            found.append(Decimal(raw.replace(",", "")))
        except InvalidOperation:
            continue
    return found


def _restates(number: Decimal, facts: Iterable[Decimal]) -> bool:
    """Whether ``number`` is one of ``facts``, or one of them rounded to the
    decimals ``number`` is written with."""
    exponent = number.as_tuple().exponent
    half = Decimal(1).scaleb(exponent if isinstance(exponent, int) else 0) / 2
    return any(abs(fact - number) <= half for fact in facts)


def line_violations(line: str, *, message: str, asset_words: list[str]) -> list[str]:
    """The names of the copy rules ``line`` breaks; empty when it breaks none.

    ``message`` is the facts message the model was sent: a number in the
    line must restate one in it. ``asset_words`` are the words that name the
    signal's asset.
    """
    broken: list[str] = []
    if FORBIDDEN_RE.search(line) or _SAFE_RE.search(line):
        broken.append("safe")
    if _PROMISE_RE.search(line):
        broken.append("promise")
    pattern = asset_pattern(asset_words)
    if _TOKEN_RE.search(line) or (pattern is not None and pattern.search(line)):
        broken.append("token")
    if _ADVICE_RE.search(line):
        broken.append("advice")
    if _FIRST_PERSON_RE.search(line):
        broken.append("first_person")
    if "$" in line or _MARKUP_RE.search(line):
        broken.append("markup")
    known = _numbers(message)
    if any(not _restates(n, known) for n in _numbers(line)):
        broken.append("number")
    return broken


def _esc(text: object) -> str:
    """Text for Telegram's HTML mode, which reads ``<``, ``>`` and ``&``."""
    return html.escape(str(text), quote=False)


def render_card(lines: dict, *, pair: str, side: str, lang: str = "en") -> str:
    """The card as Telegram HTML. ``lines`` holds a checked sentence for
    each agent that wrote one; an agent without one keeps its row and shows
    ``NO_SENTENCE``. The rest is the bot's own fixed text in ``lang``."""
    labels = {"bull": t("why_bull", lang), "bear": t("why_bear", lang),
              "risk": t("why_risk", lang)}
    out = [f"\U0001f4a1 <b>{_esc(t('why_title', lang))}</b> \u00b7 "
           f"{_esc(pair)} {_esc(side)}"]
    for agent in AGENTS:
        line = lines.get(agent)
        out.append(f"<b>{_esc(labels[agent])}:</b> "
                   f"{_esc(line) if line else NO_SENTENCE}")
    out.append(f"<i>{_esc(t('why_attrib', lang))}</i>")
    out.append(_esc(t("why_nfa", lang)))
    return "\n".join(out)

