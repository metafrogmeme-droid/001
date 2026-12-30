"""The three fixed prompts of the "Why this trade" card, and their hashes.

ONE FILE, so a change of wording is one diff. Each prompt is stored beside
the SHA-256 of its text (``PROMPT_HASHES``). A prompt edited without its hash
re-recorded writes no card: ``verified_prompts`` refuses the set, and
``tests/test_why_this_trade.py`` fails. A stored card carries the hashes of
the prompts that wrote it.

WHERE THE IDEA COMES FROM. The three roles follow "TradingAgents: Multi-Agents
LLM Financial Trading Framework" (Xiao et al., arXiv:2412.20138; repository
TauricResearch/TradingAgents, Apache-2.0), where a bullish researcher, a
bearish researcher and a risk team read the same material and each argue a
side. Only the idea is taken. No code and no prompt text from that
repository is used here: every prompt below was written for this bot.

THE ONE DIFFERENCE THAT MATTERS. In the paper the agents' debate DECIDES the
trade. Here the strategy's rules decided it before any of these prompts ran,
and the three explain a decision they did not make and cannot change.
"""
from __future__ import annotations

import hashlib

#: The model the default provider is asked, by the id its endpoint knows it
#: under.
MODEL = "kimi-k3"
#: The OpenAI-compatible endpoint that model is served from.
BASE_URL = "https://hackathon.bitgetops.com/v1"
#: The model the Anthropic provider is asked when the operator names none
#: (``WHY_THIS_TRADE_ANTHROPIC_MODEL``). It is the model the supervised run
#: of 30 December 2026 used, and one that can switch thinking off.
ANTHROPIC_DEFAULT_MODEL = "claude-haiku-5-5"
#: Fixed: the same facts are meant to get the same sentence. Sent to every
#: model that takes a temperature (``client.sends_temperature``).
TEMPERATURE = 0
#: The most tokens one agent may answer with. One sentence needs about forty.
#: The day's ledger reserves this many output tokens per call before the
#: call is made.
MAX_OUTPUT_TOKENS = 400
#: The most words a sentence may hold: the validator's limit
#: (``card.one_sentence``). A reply over it shows no sentence.
LINE_WORDS = 18
#: The most words a prompt ASKS for. Lower than the limit on purpose: a
#: model that runs a word or two over what it was asked still fits.
ASK_WORDS = 14

#: The agents, in the order the card prints them.
AGENTS = ("bull", "bear", "risk")

_RULES = (
    "A rule-based trading strategy already produced the signal described in "
    "the message. You did not make that decision and nothing you write can "
    "change it: your sentence is shown beside the signal, after the fact, as "
    "an explanation. "
    "Use only the facts in the message. Do not add a figure, a price, a date, "
    "news or an event that is not there, and do not compute a new number. "
    "A fact that reads 'not on record' was not measured: do not guess it. "
    "Do not name the asset or any coin, token or ticker; write 'this market'. "
    "Do not predict a price and do not promise an outcome: write 'may' or "
    "'could', never 'will'. "
    "Never write the word 'safe' in any form. "
    "Give no advice and no instruction: never tell the reader to buy, sell, "
    "hold, enter, exit or size a position. "
    "Do not write 'I' or 'we'. "
    f"Reply in English with exactly one short, plain sentence of at most "
    f"{ASK_WORDS} words, ending with a full stop. Fewer words are better. "
    "Write that sentence and nothing else: no preamble, no label, no second "
    "sentence, no markup, no list, no quotation marks, no emoji. A longer "
    "reply is thrown away unread."
)

BULL_PROMPT = (
    "You are the Bull on a three-person desk that explains trading signals "
    "to retail readers. Say why this trade may work, using the strategy's "
    "own reasons and the reward-to-risk in the message. " + _RULES
)

BEAR_PROMPT = (
    "You are the Bear on a three-person desk that explains trading signals "
    "to retail readers. Say what could go wrong with this trade: what in the "
    "message argues against it, or what would prove the strategy's reasons "
    "wrong. " + _RULES
)

RISK_PROMPT = (
    "You are the Risk desk on a three-person desk that explains trading "
    "signals to retail readers. Describe the risk controls in the message: "
    "how far the stop is from the entry, how the position is sized, the "
    "margin mode, the distance to liquidation and the funding. Mention at "
    "most two of them, the most important first. " + _RULES
)

PROMPTS: dict[str, str] = {
    "bull": BULL_PROMPT,
    "bear": BEAR_PROMPT,
    "risk": RISK_PROMPT,
}

#: SHA-256 of each prompt's UTF-8 text. Re-record with
#: ``python3 -m bot.why_this_trade.prompts`` after a deliberate edit.
PROMPT_HASHES: dict[str, str] = {
    "bull": "af685853d9d8968d9c362bd5fdb7654a7e165a4dd0c92452ff757a532e8fc2b2",
    "bear": "e26a161e079ff4fb1b0eb4d4137f6a021865b0ee91150deb03295d3c2bbda838",
    "risk": "ed4ff813db6b6fa360993ce8b78425c40d7163cc6e34392f42dfdf9f6da19e10",
}


class PromptsChanged(RuntimeError):
    """A prompt's text no longer matches its recorded hash."""

    def __init__(self, agent: str) -> None:
        super().__init__(agent)
        self.agent = agent


def prompt_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def verified_prompts() -> dict[str, str]:
    """The three prompts, or :class:`PromptsChanged` when one was edited
    without its hash. The error names the agent, never the text."""
    for agent in AGENTS:
        if prompt_hash(PROMPTS[agent]) != PROMPT_HASHES.get(agent):
            raise PromptsChanged(agent)
    return dict(PROMPTS)


if __name__ == "__main__":  # pragma: no cover - the re-record helper
    for _agent in AGENTS:
        print(f'    "{_agent}": "{prompt_hash(PROMPTS[_agent])}",')
