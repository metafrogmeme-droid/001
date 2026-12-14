"""Does a free-text message ask to trade a pattern signal?

One reading, asked by the Telegram free-text path before the manual-trade
grammar or the intent router sees the text: "copy the bull flag signal",
"take this pattern signal", "execute the head & shoulders card". The answer
to any of them is :data:`bot.patterns.view.TRADE_REFUSAL`, because a pattern
signal is paper only.

Narrow on purpose. A trade verb alone ("buy BTC 71 sl 70 tp 76") is the
manual-trade grammar's, and a pattern name alone ("what is a bull flag?") is
a question; it takes a trade verb AND a pattern AND the word signal, card or
alert (or ``/chartpatterns``) to be an ask to trade one.
"""
from __future__ import annotations

import re

_VERB = re.compile(r"\b(?:trade|take|buy|sell|copy|follow|execute|place|enter|confirm|mirror)\b", re.IGNORECASE)
_PATTERN = re.compile(
    r"\b(?:patterns?|bull flag|bear flag|head\s*(?:&|and)\s*shoulders|inverse head|double (?:top|bottom)|"
    r"triple (?:top|bottom)|(?:ascending|descending|symmetrical) triangle|(?:bull|bear) pennant|"
    r"(?:falling|rising) wedge|cup\s*(?:&|and)\s*handle|ict swing stack)\b",
    re.IGNORECASE)
_THING = re.compile(r"\b(?:signals?|cards?|alerts?)\b", re.IGNORECASE)


def asks_to_trade_a_pattern(text: str) -> bool:
    if not isinstance(text, str) or not text.strip():
        return False
    if "/chartpatterns" in text.lower() and _VERB.search(text):
        return True
    return bool(_VERB.search(text) and _PATTERN.search(text) and _THING.search(text))


__all__ = ["asks_to_trade_a_pattern"]
