"""The "Why this trade" card explains a signal and can do nothing else.

While ``WHY_THIS_TRADE`` is on, three fixed prompts each write one sentence
about a signal a strategy already made, and the bot sends them as a card
after the signal. Everything here is driven with a fake model client: no
test makes a network call, and none could (``tests/conftest.py`` refuses an
outbound connection).

What is held, each with both arms:

* DISPLAY ONLY. The signal, its public row and the order the engine opens
  from it are the same bytes with the feature on and off; the package imports
  nothing from the order path; the task that writes a card holds no reference
  to the signal or the engine.
* THE SIGNAL NEVER WAITS. The sender returns while the model has not
  answered, and a model that fails, hangs or is over budget costs the card
  and nothing else.
* THE BUDGET. Off by default. Three calls per signal at most, counted across
  retries, concurrent readers and a restart. A day's cap in USDT, reserved
  before the calls and held when a file will not read or the model has no
  price.
* THE COPY. No form of "safe", no promise, no token mention, no number the
  model was not given; the card ends "Not financial advice." and says the
  strategy's rules made the signal. It fits in 600 characters in every
  language.
* THE KEYS never reach a log, a ``repr`` or an exception.
"""
from __future__ import annotations

import ast
import asyncio
import html
import json
import logging
import pathlib
import re
import time
from datetime import datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import pytest

from bot.compat import UTC
from bot.config import CONFIG
from bot.core.exchange_flow import ExchangeFlowProvider
from bot.skills import why_card
from bot.utils.i18n import SUPPORTED_LANGS, t
from bot.utils.models import Direction, TradeIdea
from bot.utils.website_sync import build_signal_payload
from bot.why_this_trade import card as card_mod
from bot.why_this_trade import facts as facts_mod
from bot.why_this_trade import ledger, prompts, service
from bot.why_this_trade.client import (
    ANTHROPIC_KEYS_ENV,
    KEYS_ENV,
    AnthropicClient,
    ClientError,
    Completion,
    KimiClient,
    keys_from_env,
    sends_temperature,
)
from bot.why_this_trade.service import WhyThisTrade, settings_from_env
from tests.fake_secrets import join_secret
from tests.source_scan import code_only

ROOT = pathlib.Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
# Assembled in memory: a contiguous provider-shaped literal in the tree is
# what secret scanning flags, fixture or not (tests/fake_secrets.py).
KEY_A = join_secret("sk-", "test-", "A" * 24)
KEY_B = join_secret("sk-", "test-", "B" * 24)
KEY_C = join_secret("sk-", "ant-", "test-", "C" * 24)

GOOD = {
    "bull": ("The strategy reads a reclaimed average on rising volume, and "
             "the reward is 1.6 times the risk."),
    "bear": ("Daily resistance sits overhead, so the move could stall before "
             "the target and reach the stop instead."),
    "risk": ("The stop is 3% from entry, liquidation is roughly 9.95% away "
             "at 10x, and funding is 0.01%."),
}
#: One sentence, every figure on record, and 21 words: three over the limit.
#: (The supervised run of 30 December 2026 had one like it accepted.)
TOO_MANY_WORDS = ("The stop is 3% from entry, inside the roughly 9.95% liquidation "
                  "distance at 10x isolated margin; this side pays 0.01% funding.")


def _idea(**over) -> TradeIdea:
    fields = dict(
        id="TI-WHY00001", asset="BTC/USDT", direction=Direction.LONG,
        entry_price=65000, stop_loss=63050, take_profit=68120,
        confidence=0.74, confluence_score=0.62,
        reasoning=("[rules|TREND_UP|swing|C=0.62] BTC reclaimed the 4h VWAP "
                   "on rising volume while Bitcoin funding stayed neutral. "
                   "Against: daily resistance overhead."),
        signals_used=["ema_cross", "vwap_reclaim"], htf_trend="bullish",
        source="engine", timeframe="4h", timestamp=NOW, order_type="market")
    fields.update(over)
    return TradeIdea(**fields)


def _facts(idea=None, **kw) -> dict:
    kw.setdefault("atr", 812.5)
    kw.setdefault("funding_rate", 0.0001)
    kw.setdefault("leverage", 10)
    kw.setdefault("margin_mode", "isolated")
    got = facts_mod.signal_facts(idea or _idea(), **kw)
    assert got is not None
    return got


class FakeLLM:
    """The model client's one method, answering from a table. Records every
    call it is handed; makes none of its own."""

    def __init__(self, answers=None, *, usage=(900, 40), gate=None, fail=None,
                 delay=0.0, cut_off=(), status=None):
        # ``fail``: True, a set of agents, or {agent: HTTP status or None}.
        # ``delay`` and ``usage`` may be one value or {agent: value}.
        self.status = status
        self.answers = dict(GOOD if answers is None else answers)
        self.usage, self.gate, self.fail, self.delay = usage, gate, fail, delay
        self.cut_off = set(cut_off)
        self.calls: list[tuple[str, str]] = []

    def agent_of(self, system: str) -> str:
        return next(a for a, text in prompts.PROMPTS.items() if text == system)

    async def complete(self, system, user, *, timeout):
        agent = self.agent_of(system)
        self.calls.append((agent, user))
        if self.gate is not None:
            await self.gate.wait()
        delay = self.delay.get(agent, 0.0) if isinstance(self.delay, dict) else self.delay
        if delay:
            await asyncio.sleep(delay)
        if self.fail is not None and (self.fail is True or agent in self.fail):
            raise ClientError("APIStatusError", self.fail[agent]
                              if isinstance(self.fail, dict) else self.status)
        usage = self.usage.get(agent) if isinstance(self.usage, dict) else self.usage
        tokens = usage or (None, None)
        return Completion(self.answers[agent], tokens[0], tokens[1],
                          cut_off=agent in self.cut_off)


ENV_ON = {
    service.FLAG: "1", KEYS_ENV: f"{KEY_A},{KEY_B}",
    service.PRICE_IN_ENV: "1", service.PRICE_OUT_ENV: "4",
}


def _service(tmp_path, llm=None, *, env=None, now=None):
    llm = llm or FakeLLM()
    svc = WhyThisTrade(
        spend=ledger.SpendLedger(tmp_path / "spend.json"),
        cards=ledger.CardStore(tmp_path / "cards.json"),
        client_factory=lambda settings: llm,
        env=dict(ENV_ON if env is None else env),
        now=now or (lambda: NOW))
    return svc, llm


def _spent(tmp_path) -> float:
    return json.loads((tmp_path / "spend.json").read_text())["spent_usdt"]


def _entry(tmp_path, key="TI-WHY00001") -> dict:
    return json.loads((tmp_path / "cards.json").read_text())["cards"][key]


def _run(coro):
    return asyncio.run(coro)


# ── the prompts ─────────────────────────────────────────────────────────────

class TestThePromptsAreFixedAndHashed:
    def test_there_are_three_agents_and_each_hash_is_its_text_s(self):
        assert prompts.AGENTS == ("bull", "bear", "risk")
        assert set(prompts.PROMPTS) == set(prompts.PROMPT_HASHES) == set(prompts.AGENTS)
        for agent in prompts.AGENTS:
            assert (prompts.prompt_hash(prompts.PROMPTS[agent])
                    == prompts.PROMPT_HASHES[agent]), (
                f"the {agent} prompt was edited: re-record its hash with "
                "python3 -m bot.why_this_trade.prompts")
        assert prompts.verified_prompts() == prompts.PROMPTS

    def test_the_model_and_its_endpoint_are_the_ones_agreed(self):
        assert prompts.MODEL == "kimi-k3"
        assert prompts.BASE_URL == "https://hackathon.bitgetops.com/v1"
        assert prompts.TEMPERATURE == 0

    def test_every_prompt_says_who_decided_and_what_not_to_write(self):
        for agent in prompts.AGENTS:
            text = prompts.PROMPTS[agent]
            assert "already produced the signal" in text
            assert "nothing you write can change it" in text
            assert "never 'will'" in text and "'safe'" in text
            assert "coin, token or ticker" in text

    def test_every_prompt_asks_for_fewer_words_than_the_validator_allows(self):
        # The ask is tighter than the limit a reply is held to, so a model
        # that runs a word or two over what it was asked still fits.
        assert prompts.ASK_WORDS == 14 and prompts.LINE_WORDS == 18
        for agent in prompts.AGENTS:
            text = prompts.PROMPTS[agent]
            assert f"at most {prompts.ASK_WORDS} words" in text
            assert "exactly one" in text and "full stop" in text
            assert "nothing else" in text and "second sentence" in text
            assert f"{prompts.LINE_WORDS} words" not in text

    def test_an_edited_prompt_writes_no_card_and_asks_no_model(self, tmp_path, monkeypatch):
        svc, llm = _service(tmp_path)
        monkeypatch.setitem(prompts.PROMPTS, "bear", prompts.PROMPTS["bear"] + " Be bold.")
        with pytest.raises(prompts.PromptsChanged):
            prompts.verified_prompts()
        assert _run(svc.card_for("TI-WHY00001", _facts())) is None
        assert llm.calls == []


# ── what a prompt is told ───────────────────────────────────────────────────

class TestTheFactsAreCopiedOutOfTheSignal:
    def test_they_are_plain_values_and_the_signal_is_untouched(self):
        idea = _idea()
        before = idea.model_dump_json()
        got = _facts(idea)
        assert idea.model_dump_json() == before

        def plain(value):
            if isinstance(value, (list, tuple)):
                return all(plain(v) for v in value)
            return value is None or isinstance(value, (str, int, float, bool))

        assert all(plain(v) for v in got.values()), got
        got["side"] = "SHORT"
        got["signals_used"].append("planted")
        assert idea.direction is Direction.LONG and idea.signals_used == [
            "ema_cross", "vwap_reclaim"]

    def test_a_code_style_label_reaches_the_model_as_words(self):
        # A sentence that repeated `momentum_confluence` would be refused as
        # markup and cost the card, so the model is never shown the underscore.
        got = _facts()
        assert got["signal_type"] == "momentum confluence"
        assert got["signals_used"] == ["ema cross", "vwap reclaim"]
        message = facts_mod.facts_message(got)
        assert "- strategy: swing / momentum confluence" in message
        assert "- inputs the strategy used: ema cross, vwap reclaim" in message
        assert _facts(_idea(signals_used=["_", "rsi__div"]))["signals_used"] == ["rsi div"]

    def test_the_model_is_told_distances_and_never_the_pair_or_a_level(self):
        message = facts_mod.facts_message(_facts())
        assert "- side: LONG" in message
        assert "entry to stop: 3% of the entry price" in message
        assert "entry to target: 4.8% of the entry price" in message
        assert "reward to risk: 1.6" in message
        for told in ("BTC", "Bitcoin", "bitcoin", "USDT", "65000", "63050", "68120"):
            assert told not in message, told
        assert "this market reclaimed the 4h VWAP" in message
        assert "[rules|" not in message, "the provenance tag is not a reason"

    def test_a_figure_nobody_measured_is_said_and_a_zero_is_a_figure(self):
        absent = facts_mod.facts_message(_facts(
            atr=None, funding_rate=None, leverage=None, margin_mode=None))
        for line in ("- ATR: not on record", "- funding: not on record",
                     "- leverage: not on record", "- margin mode: not on record",
                     "- distance to liquidation: not on record"):
            assert line in absent, line
        flat = facts_mod.facts_message(_facts(funding_rate=0.0))
        assert "- funding: 0% per interval; neither side pays" in flat
        assert "- funding: not on record" not in flat

    @pytest.mark.parametrize("direction, levels, rate, words", [
        (Direction.LONG, (63050, 68120), 0.0001, "this side pays it"),
        (Direction.LONG, (63050, 68120), -0.0001, "this side receives it"),
        (Direction.SHORT, (66950, 61880), 0.0001, "this side receives it"),
        (Direction.SHORT, (66950, 61880), -0.0001, "this side pays it"),
    ])
    def test_funding_says_which_side_pays(self, direction, levels, rate, words):
        idea = _idea(direction=direction, stop_loss=levels[0], take_profit=levels[1])
        assert words in facts_mod.facts_message(_facts(idea, funding_rate=rate))

    def test_liquidation_is_estimated_for_isolated_margin_only(self):
        isolated = _facts()
        assert isolated["liquidation_distance_pct"] == 9.95
        assert isolated["stop_before_liquidation"] is True
        crossed = _facts(margin_mode="crossed")
        assert crossed["liquidation_distance_pct"] is None
        assert crossed["stop_before_liquidation"] is None
        # A stop beyond the estimate is said, not rounded into comfort.
        wide = _facts(_idea(stop_loss=58000), leverage=10)
        assert wide["stop_before_liquidation"] is False
        assert "the stop is not nearer than that" in facts_mod.facts_message(wide)

    def test_no_size_is_claimed_at_signal_time(self):
        message = facts_mod.facts_message(_facts())
        assert ("- size: set by the bot's risk gate when a trade is confirmed, "
                "per account; at signal time it is not on record") in message

    @pytest.mark.parametrize("over", [
        {"source": "manual", "confidence": 1.0},
        {"entry_typed": True},
        {"confidence_inherited_from": "TI-OLDER"},
    ])
    def test_a_ticket_no_strategy_made_has_nothing_to_explain(self, over):
        assert facts_mod.signal_facts(_idea(**over)) is None
        assert facts_mod.signal_facts(_idea()) is not None

    def test_a_re_offer_is_kept_under_the_call_it_repeats(self):
        assert facts_mod.signal_key(_idea()) == "TI-WHY00001"
        again = _idea(id="TI-WHY00002", repeat_of="TI-WHY00001")
        assert facts_mod.signal_key(again) == "TI-WHY00001"
        assert facts_mod.is_reoffer(again) and not facts_mod.is_reoffer(_idea())

    def test_the_same_facts_are_the_same_message(self):
        assert facts_mod.facts_hash(_facts()) == facts_mod.facts_hash(_facts())
        assert facts_mod.facts_hash(_facts()) != facts_mod.facts_hash(
            _facts(funding_rate=0.0002))


class TestTheCachedFundingRateHasThreeAnswers:
    def test_absent_is_none_zero_is_zero_and_stale_is_none(self):
        flow = ExchangeFlowProvider()
        assert flow.funding_on_record("BTC/USDT") is None
        assert flow.funding_rate_provider("BTC/USDT") == 0.0, (
            "the older reader's zero is why the card has its own")
        flow.seed_funding_rate("BTC/USDT", 0.0)
        assert flow.funding_on_record("BTC/USDT") == 0.0
        flow.seed_funding_rate("ETH/USDT", 0.0003)
        assert flow.funding_on_record("ETH/USDT:USDT") == 0.0003
        flow._cache["ETH/USDT:USDT"]["updated_at"] = time.time() - 7200
        assert flow.funding_on_record("ETH/USDT") is None
        assert flow.funding_on_record("ETH/USDT", max_age_s=10_000) == 0.0003


# ── the copy rules ──────────────────────────────────────────────────────────

class TestEverySentenceIsHeldToTheCopyRules:
    MESSAGE = facts_mod.facts_message(_facts())
    WORDS = ["BTC", "bitcoin"]

    def _broken(self, line):
        return card_mod.line_violations(line, message=self.MESSAGE,
                                        asset_words=self.WORDS)

    @pytest.mark.parametrize("agent", prompts.AGENTS)
    def test_a_plain_sentence_about_the_facts_breaks_none(self, agent):
        assert self._broken(GOOD[agent]) == []
        assert len(GOOD[agent]) <= card_mod.LINE_MAX

    @pytest.mark.parametrize("line, rule", [
        ("This is a safe entry with a tight stop.", "safe"),
        ("The stop makes the position safer than most.", "safe"),
        ("An unsafe gap sits above the entry.", "safe"),
        ("Price will reach the target this week.", "promise"),
        ("The setup is guaranteed to pay.", "promise"),
        ("This is a sure thing on the daily chart.", "promise"),
        ("The move is certain once volume returns.", "promise"),
        ("BTC reclaimed its average on rising volume.", "token"),
        ("Bitcoin funding stayed neutral through the move.", "token"),
        ("Momentum favours $ETH over the majors.", "token"),
        ("This token trades above its weekly average.", "token"),
        ("The coin holds above its weekly average.", "token"),
        ("You should enter before the close.", "advice"),
        ("The desk would recommend a smaller position.", "advice"),
        ("I think the trend continues from here.", "first_person"),
        ("We see rising volume behind the move.", "first_person"),
        ("The stop is <b>3%</b> from entry.", "markup"),
        ("The stop costs $40 if it is hit.", "markup"),
        ("The target sits at 68120 above the entry.", "number"),
        ("The stop is 7% from the entry.", "number"),
        ("Liquidation is about 25% away at 4x.", "number"),
    ])
    def test_a_sentence_that_breaks_a_rule_is_named(self, line, rule):
        assert rule in self._broken(line), self._broken(line)

    @pytest.mark.parametrize("line", [
        "The reward is 1.6 times the risk.",
        "Liquidation is roughly 10% away at 10x.",      # 9.95 rounded
        "The stop sits about 2 ATR from the entry.",     # 2.4 rounded
        "The 4h trend and rising volume agree.",
        "Funding of 0.01% is paid by this side.",
    ])
    def test_a_figure_from_the_message_may_be_repeated_or_rounded(self, line):
        assert self._broken(line) == []

    def test_a_ticker_that_is_also_a_word_is_only_matched_as_a_ticker(self):
        words = facts_mod.asset_words("OP/USDT")
        assert words[0] == "OP" and "optimism" in words
        ok = card_mod.line_violations(
            "The desk has no op on record for the level.",
            message=self.MESSAGE, asset_words=words)
        assert "token" not in ok
        for named in ("OP broke its range.", "Optimism broke its range.",
                      "OP/USDT broke its range."):
            assert "token" in card_mod.line_violations(
                named, message=self.MESSAGE, asset_words=words), named

    def test_an_answer_over_the_limit_is_no_sentence_and_is_never_trimmed(self):
        # One sentence was asked for. A reply over the limit is not cut back
        # to the part that fits: what is left can say something the whole
        # reply did not.
        long = "The trend agrees. " + "x" * 200 + "."
        assert card_mod.one_sentence(long) == (None, "length")
        assert card_mod.one_sentence("y" * (card_mod.LINE_MAX + 1)) == (None, "length")
        fits = "y" * (card_mod.LINE_MAX - 1) + "."
        assert card_mod.one_sentence(fits) == (fits, "")
        assert card_mod.one_sentence('  "The trend\nagrees."  ') == ("The trend agrees.", "")
        for nothing in ("   ", "", None, 7, '""'):
            assert card_mod.one_sentence(nothing) == (None, "empty")

    def test_a_sentence_is_at_most_18_words(self):
        words = ["word"] * 17
        at_limit = " ".join(words + ["last."])
        assert len(at_limit.split()) == 18 == prompts.LINE_WORDS
        assert card_mod.one_sentence(at_limit) == (at_limit, "")
        over = " ".join(words + ["more", "last."])
        assert card_mod.one_sentence(over) == (None, "words")
        assert len(TOO_MANY_WORDS.split()) == 21 and len(TOO_MANY_WORDS) <= card_mod.LINE_MAX
        assert card_mod.one_sentence(TOO_MANY_WORDS) == (None, "words")

    @pytest.mark.parametrize("reply", [
        "Resistance sits overhead. The move could stall.",
        "Resistance sits overhead! The move could stall.",
        "Does resistance hold? The move could stall.",
        "The stop is close. so the loss is small.",
        "The trend agrees.\nThe volume agrees.",
    ])
    def test_two_sentences_are_not_one(self, reply):
        assert card_mod.one_sentence(reply) == (None, "sentences")

    @pytest.mark.parametrize("reply", [
        "The stop sits 1.99% from ent",          # the supervised run's fragment
        "The strategy reads a reclaimed average and the",
        "The stop is 3% from entry,",
        "The stop is 1.99",
    ])
    def test_a_reply_that_does_not_end_is_not_a_sentence(self, reply):
        # A reply the output limit stopped is refused on its finish reason
        # (the service does that). This is the second guard, for a provider
        # that reports no finish reason: a sentence ends with its full stop.
        assert card_mod.one_sentence(reply) == (None, "unfinished")

    @pytest.mark.parametrize("reply", [
        "The stop is 1.99% from entry, at 10x.",
        "The reward is 1.6 times the risk.",
        "Funding is 0.01% on this side; the stop is 3% away.",
        "Could resistance overhead stall the move before the target?",
    ])
    def test_a_decimal_point_does_not_end_a_sentence(self, reply):
        assert card_mod.one_sentence(reply) == (reply, "")

    def test_the_fixture_sentences_are_ones_the_validator_keeps(self):
        for agent in prompts.AGENTS:
            assert card_mod.one_sentence(GOOD[agent]) == (GOOD[agent], ""), agent


# ── the card ────────────────────────────────────────────────────────────────

def _shown_length(card_html: str) -> int:
    """How many characters the reader sees: the text with its tags removed
    and its entities read."""
    return len(html.unescape(re.sub(r"</?[a-z]+>", "", card_html)))


class TestTheCard:
    def test_it_ends_not_financial_advice_and_says_who_decided(self):
        text = card_mod.render_card(GOOD, pair="BTC/USDT", side="LONG")
        assert text.endswith("\nNot financial advice.")
        assert card_mod.NOT_ADVICE == t("why_nfa", "en") == "Not financial advice."
        assert ("<i>The strategy's rules made this signal. An AI model "
                "only explains it.</i>") in text
        lines = text.split("\n")
        assert lines[0] == "\U0001f4a1 <b>Why this trade</b> \u00b7 BTC/USDT LONG"
        assert lines[1] == f"<b>Bull:</b> {GOOD['bull']}"
        assert lines[2] == f"<b>Bear:</b> {GOOD['bear']}"
        assert lines[3] == f"<b>Risk desk:</b> {GOOD['risk']}"
        assert len(lines) == 6

    @pytest.mark.parametrize("missing", [("bear",), ("bull", "risk")])
    def test_a_role_with_no_sentence_keeps_its_row_and_shows_a_dash(self, missing):
        # The row stays so that a missing Bear is seen to be missing: a card
        # that silently dropped it would read as "nothing could go wrong".
        kept = {a: line for a, line in GOOD.items() if a not in missing}
        lines = card_mod.render_card(kept, pair="BTC/USDT", side="LONG").split("\n")
        labels = {"bull": "Bull", "bear": "Bear", "risk": "Risk desk"}
        for row, agent in zip(lines[1:4], prompts.AGENTS):
            want = "\u2014" if agent in missing else GOOD[agent]
            assert row == f"<b>{labels[agent]}:</b> {want}"
        assert len(lines) == 6 and lines[-1] == "Not financial advice."
        assert "The strategy's rules made this signal." in lines[4]

    @pytest.mark.parametrize("lang", list(SUPPORTED_LANGS))
    def test_it_fits_in_600_characters_in_every_language(self, lang):
        full = {agent: "x" * card_mod.LINE_MAX for agent in prompts.AGENTS}
        text = card_mod.render_card(full, pair="1000PEPE/USDT", side="SHORT", lang=lang)
        assert _shown_length(text) <= card_mod.CARD_MAX == 600
        # The fixed text is the reader's language; the last line is its
        # "Not financial advice."
        assert text.endswith("\n" + t("why_nfa", lang))
        assert t("why_attrib", lang) in card_mod.html.unescape(text)

    @pytest.mark.parametrize("lang", list(SUPPORTED_LANGS))
    def test_the_fixed_text_keeps_the_copy_rules_too(self, lang):
        fixed = " ".join(t(key, lang) for key in (
            "why_title", "why_bull", "why_bear", "why_risk", "why_attrib", "why_nfa"))
        assert "safe" not in fixed.lower()
        assert "$" not in fixed

    def test_a_sentence_is_escaped_not_trusted(self):
        text = card_mod.render_card(dict(GOOD, bull="a < b & c"),
                                    pair="BTC/USDT", side="LONG")
        assert "<b>Bull:</b> a &lt; b &amp; c" in text


# ── the client ──────────────────────────────────────────────────────────────

class _SDK:
    """What the OpenAI SDK client is asked, recorded."""

    made: list[dict] = []
    asked: list[dict] = []

    def __init__(self, **kwargs):
        type(self).made.append(kwargs)
        self.chat = NS(completions=NS(create=self._create))
        self.closed = False

    async def _create(self, **kwargs):
        type(self).asked.append(kwargs)
        return NS(choices=[NS(message=NS(content="One sentence."))],
                  usage=NS(prompt_tokens=321, completion_tokens=12))

    async def close(self):
        self.closed = True


class _FailingSDK(_SDK):
    async def _create(self, **kwargs):
        raise RuntimeError(f"401 for Authorization: Bearer {KEY_A}")


@pytest.fixture
def sdk():
    _SDK.made, _SDK.asked = [], []
    return _SDK


class TestTheClient:
    def test_it_asks_the_agreed_model_once_at_temperature_zero(self, sdk):
        client = KimiClient([KEY_A], sdk_factory=sdk)
        got = _run(client.complete("SYSTEM", "USER", timeout=5.0))
        assert got == Completion("One sentence.", 321, 12)
        assert sdk.made == [{"api_key": KEY_A, "max_retries": 0, "timeout": 5.0,
                             "base_url": "https://hackathon.bitgetops.com/v1"}]
        assert sdk.asked == [{
            "model": "kimi-k3", "temperature": 0,
            "max_tokens": prompts.MAX_OUTPUT_TOKENS,
            "messages": [{"role": "system", "content": "SYSTEM"},
                         {"role": "user", "content": "USER"}]}]

    def test_the_keys_take_turns(self, sdk):
        client = KimiClient([KEY_A, KEY_B], sdk_factory=sdk)
        for _ in range(5):
            _run(client.complete("S", "U", timeout=1.0))
        assert [m["api_key"] for m in sdk.made] == [KEY_A, KEY_B, KEY_A, KEY_B, KEY_A]

    def test_the_keys_are_read_from_the_environment_in_order(self):
        assert keys_from_env({KEYS_ENV: f" {KEY_A} ,,{KEY_B},{KEY_A} "}) == (KEY_A, KEY_B)
        assert keys_from_env({}) == () and keys_from_env({KEYS_ENV: " , "}) == ()

    def test_a_failure_names_a_class_and_carries_no_key(self):
        client = KimiClient([KEY_A], sdk_factory=_FailingSDK)
        with pytest.raises(ClientError) as caught:
            _run(client.complete("S", "U", timeout=1.0))
        err = caught.value
        assert err.kind == "RuntimeError" and str(err) == "RuntimeError"
        assert err.__cause__ is None and err.__suppress_context__
        assert KEY_A not in repr(err) + str(err.args)

    def test_no_key_is_an_error_and_a_key_is_not_in_the_repr(self):
        with pytest.raises(ClientError):
            KimiClient([])
        client = KimiClient([KEY_A, KEY_B])
        assert repr(client) == "KimiClient(keys=2)"
        assert KEY_A not in repr(settings_from_env(ENV_ON))

    @pytest.mark.parametrize("content", ["  ", "", None])
    def test_an_empty_answer_is_an_answer_with_no_text_and_its_cost(self, content):
        # Not an error: the call was made and billed, so its tokens are kept
        # and the service decides what a reply with no text means.
        class _Empty(_SDK):
            async def _create(self, **kwargs):
                return NS(choices=[NS(message=NS(content=content), finish_reason="stop")],
                          usage=NS(prompt_tokens=300, completion_tokens=400))

        got = _run(KimiClient([KEY_A], sdk_factory=_Empty).complete("S", "U", timeout=1.0))
        assert got == Completion("", 300, 400, cut_off=False)

    @pytest.mark.parametrize("reason, cut", [("length", True), ("max_tokens", True),
                                             ("stop", False), (None, False)])
    def test_a_reply_stopped_by_the_token_limit_is_marked_cut_off(self, reason, cut):
        class _Limited(_SDK):
            async def _create(self, **kwargs):
                return NS(choices=[NS(message=NS(content="The trend agrees and the"),
                                      finish_reason=reason)],
                          usage=NS(prompt_tokens=300, completion_tokens=400))

        got = _run(KimiClient([KEY_A], sdk_factory=_Limited).complete("S", "U", timeout=1.0))
        assert got.cut_off is cut and got.text == "The trend agrees and the"

    def test_an_answer_with_no_usage_is_unmeasured_not_free(self):
        class _NoUsage(_SDK):
            async def _create(self, **kwargs):
                return NS(choices=[NS(message=NS(content="One sentence."))])

        got = _run(KimiClient([KEY_A], sdk_factory=_NoUsage).complete("S", "U", timeout=1.0))
        assert got == Completion("One sentence.", None, None)

    def test_a_failing_run_logs_no_key(self, tmp_path, caplog):
        real = KimiClient([KEY_A, KEY_B], sdk_factory=_FailingSDK)
        svc = WhyThisTrade(spend=ledger.SpendLedger(tmp_path / "spend.json"),
                           cards=ledger.CardStore(tmp_path / "cards.json"),
                           client_factory=lambda settings: real, env=dict(ENV_ON),
                           now=lambda: NOW)
        with caplog.at_level(logging.DEBUG):
            assert _run(svc.card_for("TI-WHY00001", _facts())) is None
        assert _entry(tmp_path) == {"status": "failed", "reason": "error:RuntimeError",
                                    "created_at": NOW.isoformat()}
        logged = caplog.text + json.dumps(_entry(tmp_path))
        assert KEY_A not in logged and KEY_B not in logged
        assert "Bearer" not in logged


class _Refused(Exception):
    """A provider error as both SDKs raise one: a class, a status code, and
    a message that can quote the request it refused."""

    def __init__(self, status_code):
        super().__init__(f"refused: Authorization: Bearer {KEY_A} x-api-key: {KEY_C}")
        self.status_code = status_code


def _refusing(base, status_code):
    class _Refusing(base):
        async def _create(self, **kwargs):
            type(self).asked.append(kwargs)
            raise _Refused(status_code)
    return _Refusing


class TestAFailureCarriesItsHttpStatusAndNothingElse:
    @pytest.mark.parametrize("raw, want", [
        (403, 403), (401, 401), (429, 429), (500, 500), (599, 599), (100, 100),
        ("403", None), (None, None), (True, None), (99, None), (600, None),
        (403.0, None), (f"403 for {KEY_A}", None),
    ])
    def test_the_status_is_an_integer_http_status_or_it_is_not_kept(self, sdk, raw, want):
        client = KimiClient([KEY_A], sdk_factory=_refusing(sdk, raw))
        with pytest.raises(ClientError) as caught:
            _run(client.complete("S", "U", timeout=1.0))
        assert caught.value.kind == "_Refused"
        assert caught.value.status == want
        # The class and the number: never the message, never its chain.
        assert KEY_A not in str(caught.value) and KEY_A not in repr(caught.value)
        assert caught.value.__cause__ is None and caught.value.__suppress_context__

    def test_a_failure_with_no_status_has_none(self):
        with pytest.raises(ClientError) as caught:
            _run(KimiClient([KEY_A], sdk_factory=_FailingSDK).complete("S", "U", timeout=1.0))
        assert (caught.value.kind, caught.value.status) == ("RuntimeError", None)


class _ClaudeSDK:
    """What the Anthropic SDK client is asked, recorded."""

    made: list[dict] = []
    asked: list[dict] = []
    reply = None

    def __init__(self, **kwargs):
        type(self).made.append(kwargs)
        self.messages = NS(create=self._create)

    async def _create(self, **kwargs):
        type(self).asked.append(kwargs)
        return type(self).reply or NS(
            content=[NS(type="thinking", thinking="private reasoning"),
                     NS(type="text", text="One sentence.")],
            stop_reason="end_turn", usage=NS(input_tokens=321, output_tokens=12))

    async def close(self):
        pass


@pytest.fixture
def claude():
    _ClaudeSDK.made, _ClaudeSDK.asked, _ClaudeSDK.reply = [], [], None
    return _ClaudeSDK


class TestTheAnthropicClient:
    def test_it_asks_the_messages_api_once_with_thinking_off(self, claude):
        client = AnthropicClient([KEY_C], "claude-haiku-5-5", sdk_factory=claude)
        got = _run(client.complete("SYSTEM", "USER", timeout=5.0))
        assert got == Completion("One sentence.", 321, 12, cut_off=False)
        # Its own key, no retries, and no base URL: the SDK's own endpoint.
        assert claude.made == [{"api_key": KEY_C, "max_retries": 0, "timeout": 5.0}]
        # Thinking is off, so the 400 tokens are the sentence's and not the
        # model's reasoning. No temperature: this model refuses one.
        assert claude.asked == [{
            "model": "claude-haiku-5-5", "max_tokens": prompts.MAX_OUTPUT_TOKENS,
            "system": "SYSTEM", "messages": [{"role": "user", "content": "USER"}],
            "thinking": {"type": "disabled"}}]

    @pytest.mark.parametrize("model, sent", [
        ("claude-haiku-5-5", False), ("claude-sonnet-5", False),
        ("claude-opus-5", False), ("claude-opus-4-8", False),
        ("claude-opus-4-7", False), ("claude-fable-5-2", False),
        ("claude-haiku-4-5", True), ("claude-haiku-4-5-20251001", True),
        ("claude-sonnet-4-6", True), ("claude-opus-4-6", True),
        ("claude-opus-4-5", True),
        # A name this table cannot read is sent none: a model that refuses a
        # temperature answers 400, one that accepts it runs at its default.
        ("claude-3-5-haiku-20241022", False), ("some-other-model", False),
        ("", False),
    ])
    def test_temperature_zero_is_sent_only_to_a_model_that_takes_one(
            self, claude, model, sent):
        assert sends_temperature(model) is sent
        if model:
            _run(AnthropicClient([KEY_C], model, sdk_factory=claude)
                 .complete("S", "U", timeout=1.0))
            assert ("temperature" in claude.asked[-1]) is sent
            if sent:
                assert claude.asked[-1]["temperature"] == 0 == prompts.TEMPERATURE
            assert claude.asked[-1]["thinking"] == {"type": "disabled"}

    def test_the_text_is_the_text_blocks_and_never_the_reasoning(self, claude):
        claude.reply = NS(
            content=[NS(type="thinking", thinking="private reasoning"),
                     NS(type="redacted_thinking", text="not for the reader "),
                     NS(type="text", text="The trend "), NS(type="text", text="agrees.")],
            stop_reason="end_turn", usage=NS(input_tokens=5, output_tokens=6))
        got = _run(AnthropicClient([KEY_C], "claude-haiku-5-5", sdk_factory=claude)
                   .complete("S", "U", timeout=1.0))
        assert got == Completion("The trend agrees.", 5, 6, cut_off=False)

    @pytest.mark.parametrize("stop, cut", [("max_tokens", True), ("length", True),
                                           ("end_turn", False), ("stop_sequence", False),
                                           (None, False)])
    def test_a_reply_stopped_by_the_token_limit_is_marked_cut_off(self, claude, stop, cut):
        claude.reply = NS(content=[NS(type="text", text="The stop sits 1.99% from ent")],
                          stop_reason=stop, usage=NS(input_tokens=300, output_tokens=400))
        got = _run(AnthropicClient([KEY_C], "claude-haiku-5-5", sdk_factory=claude)
                   .complete("S", "U", timeout=1.0))
        assert got.cut_off is cut and got.text == "The stop sits 1.99% from ent"
        assert (got.tokens_in, got.tokens_out) == (300, 400)

    @pytest.mark.parametrize("content, stop", [
        ([], "end_turn"),
        ([NS(type="thinking", thinking="all of the budget")], "max_tokens"),
        ([NS(type="text", text="   ")], "end_turn"),
        # A refusal's text is not an explanation of the signal.
        ([NS(type="text", text="I cannot help with")], "refusal"),
        (None, "end_turn"),
    ])
    def test_a_reply_with_no_text_keeps_its_token_counts(self, claude, content, stop):
        claude.reply = NS(content=content, stop_reason=stop,
                          usage=NS(input_tokens=300, output_tokens=400))
        got = _run(AnthropicClient([KEY_C], "claude-haiku-5-5", sdk_factory=claude)
                   .complete("S", "U", timeout=1.0))
        assert (got.text, got.tokens_in, got.tokens_out) == ("", 300, 400)

    def test_an_answer_with_no_usage_is_unmeasured_not_free(self, claude):
        claude.reply = NS(content=[NS(type="text", text="One sentence.")],
                          stop_reason="end_turn")
        got = _run(AnthropicClient([KEY_C], "claude-haiku-5-5", sdk_factory=claude)
                   .complete("S", "U", timeout=1.0))
        assert got == Completion("One sentence.", None, None, cut_off=False)

    def test_the_keys_take_turns_and_are_never_shown(self, claude):
        client = AnthropicClient([KEY_C, KEY_A], "claude-haiku-5-5", sdk_factory=claude)
        for _ in range(3):
            _run(client.complete("S", "U", timeout=1.0))
        assert [m["api_key"] for m in claude.made] == [KEY_C, KEY_A, KEY_C]
        assert repr(client) == "AnthropicClient(keys=2, model='claude-haiku-5-5')"
        with pytest.raises(ClientError):
            AnthropicClient([], "claude-haiku-5-5")

    def test_a_failure_is_its_class_and_status(self, claude):
        client = AnthropicClient([KEY_C], "claude-haiku-5-5",
                                 sdk_factory=_refusing(claude, 403))
        with pytest.raises(ClientError) as caught:
            _run(client.complete("S", "U", timeout=1.0))
        assert (caught.value.kind, caught.value.status) == ("_Refused", 403)
        assert KEY_C not in str(caught.value)
        assert len(claude.asked) == 1, "one request: no retry and no second key"

    def test_the_real_sdk_takes_the_request_this_client_builds(self):
        # The pinned SDK's own signature, so a renamed parameter is caught
        # here and not on the first real call.
        import inspect

        from anthropic.resources.messages import AsyncMessages
        params = inspect.signature(AsyncMessages.create).parameters
        for name in ("model", "max_tokens", "system", "messages", "thinking",
                     "temperature"):
            assert name in params, name


ENV_CLAUDE = {
    service.FLAG: "1", service.PROVIDER_ENV: "anthropic", ANTHROPIC_KEYS_ENV: KEY_C,
    service.PRICE_IN_ENV: "1", service.PRICE_OUT_ENV: "4",
}


class TestTheProviderIsASettingAndIsNeverSwitchedForYou:
    @pytest.mark.parametrize("value", [None, "", "kimi", " Kimi ", "KIMI"])
    def test_kimi_is_the_default(self, value):
        env = dict(ENV_ON, **{ANTHROPIC_KEYS_ENV: KEY_C})
        if value is not None:
            env[service.PROVIDER_ENV] = value
        got = settings_from_env(env)
        assert (got.provider, got.model, got.keys) == ("kimi", "kimi-k3", (KEY_A, KEY_B))
        assert got.not_ready() == ""

    def test_anthropic_reads_its_own_key_and_its_own_model(self):
        got = settings_from_env(dict(ENV_CLAUDE, **{KEYS_ENV: KEY_A}))
        assert (got.provider, got.model, got.keys) == (
            "anthropic", "claude-haiku-5-5", (KEY_C,))
        assert prompts.ANTHROPIC_DEFAULT_MODEL == "claude-haiku-5-5"
        assert got.not_ready() == ""
        named = settings_from_env(dict(ENV_CLAUDE, **{
            service.ANTHROPIC_MODEL_ENV: " claude-haiku-4-5 ",
            ANTHROPIC_KEYS_ENV: f"{KEY_C}, {KEY_A}"}))
        assert (named.model, named.keys) == ("claude-haiku-4-5", (KEY_C, KEY_A))
        assert KEY_C not in repr(got)
        # The model variable is the Anthropic provider's: Kimi's model is fixed.
        kimi = settings_from_env(dict(ENV_ON, **{
            service.ANTHROPIC_MODEL_ENV: "claude-haiku-4-5"}))
        assert kimi.model == "kimi-k3"

    @pytest.mark.parametrize("env, variable", [
        (dict(ENV_ON, **{service.PROVIDER_ENV: "openai"}), service.PROVIDER_ENV),
        (dict(ENV_ON, **{service.PROVIDER_ENV: "kimi,anthropic"}), service.PROVIDER_ENV),
        (dict(ENV_CLAUDE, **{service.ANTHROPIC_MODEL_ENV: "claude haiku; rm"}),
         service.ANTHROPIC_MODEL_ENV),
        (dict(ENV_CLAUDE, **{service.ANTHROPIC_MODEL_ENV: "x" * 81}),
         service.ANTHROPIC_MODEL_ENV),
    ])
    def test_a_setting_that_is_not_understood_writes_no_card(self, tmp_path, env, variable):
        # Not "the default provider": a provider typed wrong is not Kimi.
        env = dict(env, **{ANTHROPIC_KEYS_ENV: KEY_C})
        assert settings_from_env(env).not_ready() == f"{variable} {service.BAD_VALUE}"
        svc, llm = _service(tmp_path, env=env)
        assert _run(svc.card_for("TI-WHY00001", _facts())) is None
        assert llm.calls == [] and not (tmp_path / "spend.json").exists()

    def test_a_provider_with_no_key_of_its_own_does_not_borrow_the_other_s(self, tmp_path):
        claude_no_key = {k: v for k, v in ENV_CLAUDE.items() if k != ANTHROPIC_KEYS_ENV}
        claude_no_key[KEYS_ENV] = f"{KEY_A},{KEY_B}"
        got = settings_from_env(claude_no_key)
        assert got.keys == () and got.not_ready() == f"no key in {ANTHROPIC_KEYS_ENV}"
        kimi_no_key = {k: v for k, v in ENV_ON.items() if k != KEYS_ENV}
        kimi_no_key[ANTHROPIC_KEYS_ENV] = KEY_C
        got = settings_from_env(kimi_no_key)
        assert got.keys == () and got.not_ready() == f"no key in {KEYS_ENV}"
        for env in (claude_no_key, kimi_no_key):
            svc, llm = _service(tmp_path, env=env)
            assert _run(svc.card_for("TI-WHY00001", _facts())) is None
            assert llm.calls == []

    def _built(self, monkeypatch):
        built: list[tuple] = []

        class Recorder(FakeLLM):
            def __init__(self, name, *args):
                super().__init__(fail=True, status=403)
                built.append((name, *args))

        monkeypatch.setattr(service, "KimiClient",
                            lambda keys: Recorder("kimi", tuple(keys)))
        monkeypatch.setattr(service, "AnthropicClient",
                            lambda keys, model: Recorder("anthropic", tuple(keys), model))
        return built

    @pytest.mark.parametrize("provider, want", [
        ("kimi", ("kimi", (KEY_A, KEY_B))),
        ("anthropic", ("anthropic", (KEY_C,), "claude-haiku-5-5")),
    ])
    def test_a_failing_provider_is_not_replaced_by_the_other(
            self, tmp_path, monkeypatch, provider, want):
        # Both providers have a key and the chosen one refuses every call.
        # The other is never built, and the signal has no card.
        built = self._built(monkeypatch)
        env = dict(ENV_ON, **{service.PROVIDER_ENV: provider, ANTHROPIC_KEYS_ENV: KEY_C})
        svc = WhyThisTrade(spend=ledger.SpendLedger(tmp_path / "spend.json"),
                           cards=ledger.CardStore(tmp_path / "cards.json"),
                           env=env, now=lambda: NOW)
        assert _run(svc.card_for("TI-WHY00001", _facts())) is None
        assert _run(svc.card_for("TI-WHY00002", _facts())) is None
        assert built == [want], "one client, of the chosen provider, kept between signals"
        assert _entry(tmp_path)["reason"] == "error:APIStatusError:403"

    @pytest.mark.parametrize("env, provider, model", [
        (ENV_ON, "kimi", "kimi-k3"),
        (ENV_CLAUDE, "anthropic", "claude-haiku-5-5"),
        (dict(ENV_CLAUDE, **{service.ANTHROPIC_MODEL_ENV: "claude-haiku-4-5"}),
         "anthropic", "claude-haiku-4-5"),
    ])
    def test_the_card_says_which_provider_and_model_wrote_it(
            self, tmp_path, env, provider, model):
        svc, _ = _service(tmp_path, env=env)
        card = _run(svc.card_for("TI-WHY00001", _facts()))
        assert (card["provider"], card["model"]) == (provider, model)

    def test_a_changed_setting_builds_the_other_client_for_the_next_signal(self, tmp_path):
        # The operator's own change is not a failover: nothing failed.
        env = dict(ENV_ON, **{ANTHROPIC_KEYS_ENV: KEY_C})
        seen: list[tuple] = []
        llm = FakeLLM()
        svc = WhyThisTrade(
            spend=ledger.SpendLedger(tmp_path / "spend.json"),
            cards=ledger.CardStore(tmp_path / "cards.json"),
            client_factory=lambda s: seen.append((s.provider, s.model)) or llm,
            env=env, now=lambda: NOW)
        assert _run(svc.card_for("TI-WHY00001", _facts()))["provider"] == "kimi"
        env[service.PROVIDER_ENV] = "anthropic"
        assert _run(svc.card_for("TI-WHY00002", _facts()))["provider"] == "anthropic"
        assert _run(svc.card_for("TI-WHY00003", _facts()))["provider"] == "anthropic"
        assert seen == [("kimi", "kimi-k3"), ("anthropic", "claude-haiku-5-5")]

    def test_the_default_factory_builds_the_client_the_setting_names(self):
        kimi = service.client_for_settings(settings_from_env(ENV_ON))
        assert isinstance(kimi, KimiClient)
        claude = service.client_for_settings(settings_from_env(ENV_CLAUDE))
        assert isinstance(claude, AnthropicClient)
        assert repr(claude) == "AnthropicClient(keys=1, model='claude-haiku-5-5')"


# ── the service: flag, cache, cap, timeout ──────────────────────────────────

class TestOffByDefault:
    def test_with_no_flag_nothing_runs_and_nothing_is_written(self, tmp_path):
        env = {k: v for k, v in ENV_ON.items() if k != service.FLAG}
        svc, llm = _service(tmp_path, env=env)
        assert svc.enabled() is False
        assert settings_from_env({}).enabled is False
        assert _run(svc.card_for("TI-WHY00001", _facts())) is None
        assert llm.calls == [] and list(tmp_path.iterdir()) == []

    @pytest.mark.parametrize("value, on", [
        ("1", True), ("true", True), ("on", True), ("yes", True),
        ("0", False), ("false", False), ("", False), ("off", False)])
    def test_the_flag_reads_like_every_other_switch(self, tmp_path, value, on):
        svc, _ = _service(tmp_path, env=dict(ENV_ON, **{service.FLAG: value}))
        assert svc.enabled() is on

    def test_the_process_default_is_off(self, monkeypatch):
        monkeypatch.delenv(service.FLAG, raising=False)
        assert service.SERVICE.enabled() is False


class TestASignalCostsThreeCallsAtMost:
    def test_a_card_is_three_calls_one_per_agent_and_is_kept(self, tmp_path):
        svc, llm = _service(tmp_path)
        facts = _facts()
        card = _run(svc.card_for("TI-WHY00001", facts))
        assert sorted(a for a, _ in llm.calls) == ["bear", "bull", "risk"]
        assert {user for _, user in llm.calls} == {facts_mod.facts_message(facts)}
        assert card == _entry(tmp_path) == {
            "status": "ready", "created_at": NOW.isoformat(),
            "provider": "kimi", "model": "kimi-k3",
            "prompt_hashes": prompts.PROMPT_HASHES,
            "facts_sha256": facts_mod.facts_hash(facts),
            "pair": "BTC/USDT", "side": "LONG", "lines": GOOD, "omitted": {}}

    def test_a_second_request_reads_the_first_one_s_card(self, tmp_path):
        svc, llm = _service(tmp_path)
        first = _run(svc.card_for("TI-WHY00001", _facts()))
        assert _run(svc.card_for("TI-WHY00001", _facts())) == first
        assert len(llm.calls) == 3
        # ...and so does a process started afterwards over the same file.
        later, llm2 = _service(tmp_path)
        assert _run(later.card_for("TI-WHY00001", _facts())) == first
        assert llm2.calls == []
        # Another signal is another three.
        assert _run(svc.card_for("TI-OTHER", _facts())) is not None
        assert len(llm.calls) == 6

    def test_readers_that_arrive_together_share_one_attempt(self, tmp_path):
        async def drive():
            gate = asyncio.Event()
            svc, llm = _service(tmp_path, FakeLLM(gate=gate))
            asks = [asyncio.ensure_future(svc.card_for("TI-WHY00001", _facts()))
                    for _ in range(5)]
            await asyncio.sleep(0.05)
            assert len(llm.calls) == 3 and not any(a.done() for a in asks)
            gate.set()
            return await asyncio.gather(*asks), llm

        cards, llm = _run(drive())
        assert len(llm.calls) == 3
        assert all(c is not None and c == cards[0] for c in cards)

    def test_a_failed_attempt_is_not_tried_again(self, tmp_path):
        svc, llm = _service(tmp_path, FakeLLM(fail={"bear"}))
        assert _run(svc.card_for("TI-WHY00001", _facts())) is None
        assert len(llm.calls) == 3
        assert _entry(tmp_path)["reason"] == "error:APIStatusError"
        llm.fail = None
        assert _run(svc.card_for("TI-WHY00001", _facts())) is None
        later, llm2 = _service(tmp_path)
        assert _run(later.card_for("TI-WHY00001", _facts())) is None
        assert len(llm.calls) == 3 and llm2.calls == []

    def test_an_attempt_cut_off_by_a_restart_is_not_tried_again(self, tmp_path):
        ledger.CardStore(tmp_path / "cards.json").claim("TI-WHY00001", NOW.isoformat())
        assert _entry(tmp_path)["status"] == "pending"
        svc, llm = _service(tmp_path)
        assert _run(svc.card_for("TI-WHY00001", _facts())) is None
        assert llm.calls == []

    def test_a_reader_that_may_not_write_gets_a_kept_card_or_nothing(self, tmp_path):
        svc, llm = _service(tmp_path)
        assert _run(svc.card_for("TI-WHY00001", _facts(), may_write=False)) is None
        assert llm.calls == [] and not (tmp_path / "cards.json").exists()
        kept = _run(svc.card_for("TI-WHY00001", _facts()))
        assert _run(svc.card_for("TI-WHY00001", _facts(), may_write=False)) == kept
        assert len(llm.calls) == 3


class TestAnAnswerThatBreaksTheCopyRulesIsNotACard:
    @pytest.mark.parametrize("agent, line, reason", [
        ("bull", "Price will reach the target this week.", "copy:bull:promise"),
        ("bear", "BTC could lose its average again.", "copy:bear:token"),
        ("risk", "This is a safe distance from liquidation.", "copy:risk:safe"),
        ("risk", "The stop is 12% from the entry.", "copy:risk:number"),
    ])
    def test_one_bad_sentence_costs_the_whole_card(self, tmp_path, agent, line, reason):
        svc, llm = _service(tmp_path, FakeLLM(dict(GOOD, **{agent: line})))
        assert _run(svc.card_for("TI-WHY00001", _facts())) is None
        assert _entry(tmp_path) == {"status": "failed", "reason": reason,
                                    "created_at": NOW.isoformat()}
        assert len(llm.calls) == 3
        assert _run(svc.card_for("TI-WHY00001", _facts())) is None
        assert len(llm.calls) == 3, "and it is not asked for again"


    def test_an_answer_that_is_not_a_completion_is_not_a_card(self, tmp_path):
        # (a reply of the wrong TYPE is an error; one with no usable text is
        # a missing sentence: `TestAnOverLongOrEmptyReplyIsNoSentence` below.)
        class Odd(FakeLLM):
            async def complete(self, system, user, *, timeout):
                await super().complete(system, user, timeout=timeout)
                return {"text": GOOD[self.agent_of(system)]}

        svc, llm = _service(tmp_path, Odd())
        assert _run(svc.card_for("TI-WHY00001", _facts())) is None
        assert _entry(tmp_path)["reason"] == "error:answer_shape"
        assert len(llm.calls) == 3


class TestAnOverLongOrEmptyReplyIsNoSentence:
    """The 18-word ask and the 400-token limit stay. A reply that is empty,
    over the line limit or stopped by the token limit shows no sentence for
    its role, and the card still renders with the others."""

    @pytest.mark.parametrize("agent, reply, cut_off, why", [
        ("bear", "", False, "empty"),
        ("bull", "   \n ", False, "empty"),
        ("risk", "y" * (card_mod.LINE_MAX + 1), False, "length"),
        ("bear", "The trend agrees. " + "x" * 200 + ".", False, "length"),
        ("bull", "The strategy reads a reclaimed average and the", True, "cut_off"),
        # Stopped by the limit: refused on the finish reason even when the
        # text happens to end like a sentence.
        ("bear", "Resistance sits overhead.", True, "cut_off"),
        ("risk", TOO_MANY_WORDS, False, "words"),
        ("bear", "Resistance sits overhead. The move could stall.", False, "sentences"),
        ("risk", "The stop sits 1.99% from ent", False, "unfinished"),
    ])
    def test_the_card_renders_without_that_sentence(
            self, tmp_path, agent, reply, cut_off, why):
        llm = FakeLLM(dict(GOOD, **{agent: reply}),
                      cut_off=(agent,) if cut_off else ())
        svc, _ = _service(tmp_path, llm)
        card = _run(svc.card_for("TI-WHY00001", _facts()))
        kept = {a: line for a, line in GOOD.items() if a != agent}
        assert card is not None and card["lines"] == kept
        assert card["omitted"] == {agent: why}
        assert _entry(tmp_path) == card and card["status"] == "ready"
        text = card_mod.render_card(card["lines"], pair=card["pair"], side=card["side"])
        rows = text.split("\n")
        assert rows[1 + prompts.AGENTS.index(agent)].endswith(":</b> \u2014")
        if reply.strip():
            assert reply.strip()[:20] not in text
        assert text.endswith("\nNot financial advice.")
        assert "An AI model only explains it." in text
        # The call was made and measured, and the signal is not asked again.
        assert _spent(tmp_path) == pytest.approx(0.00318)
        assert _run(svc.card_for("TI-WHY00001", _facts())) == card
        assert len(llm.calls) == 3

    def test_a_full_card_omits_nothing(self, tmp_path):
        svc, _ = _service(tmp_path)
        card = _run(svc.card_for("TI-WHY00001", _facts()))
        assert card["lines"] == GOOD and card["omitted"] == {}

    def test_with_no_sentence_at_all_there_is_no_card(self, tmp_path):
        # Nothing to show: a card that was only its heading and "an AI model
        # explains it" would explain nothing.
        llm = FakeLLM({"bull": "", "bear": "y" * 200, "risk": "The stop is"},
                      cut_off=("risk",))
        svc, _ = _service(tmp_path, llm)
        assert _run(svc.card_for("TI-WHY00001", _facts())) is None
        assert _entry(tmp_path) == {"status": "failed", "reason": "copy:no_sentence",
                                    "created_at": NOW.isoformat()}
        assert len(llm.calls) == 3
        assert _run(svc.card_for("TI-WHY00001", _facts())) is None
        assert len(llm.calls) == 3

    def test_a_missing_sentence_does_not_excuse_a_broken_one(self, tmp_path):
        llm = FakeLLM(dict(GOOD, bull="", bear="This is a safe trade."))
        svc, _ = _service(tmp_path, llm)
        assert _run(svc.card_for("TI-WHY00001", _facts())) is None
        assert _entry(tmp_path)["reason"] == "copy:bear:safe"

    def test_the_sender_sends_the_card_with_the_dash(self, tmp_path):
        async def drive():
            svc, _ = _service(tmp_path, FakeLLM(dict(GOOD, bear="y" * 200)))
            task, sent = _offer(svc)
            await task
            return sent

        (text,) = _run(drive())
        assert "<b>Bear:</b> \u2014" in text and f"<b>Bull:</b> {GOOD['bull']}" in text
        assert _shown_length(text) <= card_mod.CARD_MAX


class TestTheTimeout:
    def test_a_slow_model_costs_the_card_and_the_reservation_stays(self, tmp_path):
        svc, llm = _service(tmp_path, FakeLLM(delay=5.0),
                            env=dict(ENV_ON, **{service.TIMEOUT_ENV: "0.05"}))
        started = time.monotonic()
        assert _run(svc.card_for("TI-WHY00001", _facts())) is None
        assert time.monotonic() - started < 2.0
        assert _entry(tmp_path)["reason"] == "timeout"
        message = facts_mod.facts_message(_facts())
        reserved = sum(service.worst_case_cost(prompts.PROMPTS[a], message,
                                               settings_from_env(ENV_ON))
                       for a in prompts.AGENTS)
        assert _spent(tmp_path) == pytest.approx(reserved)

    def test_a_model_inside_the_timeout_writes_the_card(self, tmp_path):
        svc, _ = _service(tmp_path, FakeLLM(delay=0.01),
                          env=dict(ENV_ON, **{service.TIMEOUT_ENV: "2"}))
        assert _run(svc.card_for("TI-WHY00001", _facts())) is not None

    def test_the_default_is_eight_seconds_and_two_usdt(self):
        got = settings_from_env({})
        assert got.timeout_sec == 8.0 and got.cap_usdt == 2.0


class TestTheDailyCap:
    def _reserved(self, env=ENV_ON) -> float:
        message = facts_mod.facts_message(_facts())
        return sum(service.worst_case_cost(prompts.PROMPTS[a], message,
                                           settings_from_env(env))
                   for a in prompts.AGENTS)

    def test_the_booking_is_lowered_to_what_the_provider_measured(self, tmp_path):
        svc, _ = _service(tmp_path, FakeLLM(usage=(900, 40)))
        assert _run(svc.card_for("TI-WHY00001", _facts())) is not None
        measured = 3 * (900 / 1e6 * 1 + 40 / 1e6 * 4)
        assert _spent(tmp_path) == pytest.approx(measured)
        assert measured < self._reserved()

    def test_an_unmeasured_call_stays_booked_at_the_most_it_can_cost(self, tmp_path):
        svc, _ = _service(tmp_path, FakeLLM(usage=None))
        assert _run(svc.card_for("TI-WHY00001", _facts())) is not None
        assert _spent(tmp_path) == pytest.approx(self._reserved())

    def test_a_reservation_that_fits_exactly_is_allowed_and_one_past_is_not(self, tmp_path):
        need = self._reserved()
        fits = tmp_path / "fits"
        fits.mkdir()
        svc, llm = _service(fits, env=dict(ENV_ON, **{service.CAP_ENV: repr(need)}))
        assert _run(svc.card_for("TI-WHY00001", _facts())) is not None
        assert len(llm.calls) == 3

        over = tmp_path / "over"
        over.mkdir()
        svc, llm = _service(over, env=dict(
            ENV_ON, **{service.CAP_ENV: repr(need - 1e-6)}))
        assert _run(svc.card_for("TI-WHY00001", _facts())) is None
        assert llm.calls == []

    def test_at_the_cap_no_call_is_made_and_tomorrow_is_a_new_day(self, tmp_path):
        clock = {"now": NOW}
        need = self._reserved()
        # Room for one signal's reservation, not two.
        svc, llm = _service(tmp_path, FakeLLM(usage=None),
                            env=dict(ENV_ON, **{service.CAP_ENV: repr(need * 1.5)}),
                            now=lambda: clock["now"])
        assert _run(svc.card_for("TI-ONE", _facts())) is not None
        assert _run(svc.card_for("TI-TWO", _facts())) is None
        assert len(llm.calls) == 3
        assert "TI-TWO" not in json.loads((tmp_path / "cards.json").read_text())["cards"], (
            "no call was made, so the signal may be asked about again")
        clock["now"] = NOW + timedelta(days=1)
        assert _run(svc.card_for("TI-TWO", _facts())) is not None
        assert len(llm.calls) == 6
        assert json.loads((tmp_path / "spend.json").read_text())["day"] == "2026-12-30"

    def test_a_restart_does_not_hand_the_budget_back(self, tmp_path):
        need = self._reserved()
        env = dict(ENV_ON, **{service.CAP_ENV: repr(need * 1.5)})
        svc, _ = _service(tmp_path, FakeLLM(usage=None), env=env)
        assert _run(svc.card_for("TI-ONE", _facts())) is not None
        later, llm = _service(tmp_path, FakeLLM(usage=None), env=env)
        assert _run(later.card_for("TI-TWO", _facts())) is None
        assert llm.calls == []

    @pytest.mark.parametrize("drop, said", [
        (service.PRICE_IN_ENV, service.PRICE_IN_ENV),
        (service.PRICE_OUT_ENV, service.PRICE_OUT_ENV),
        (KEYS_ENV, KEYS_ENV),
    ])
    def test_without_a_price_or_a_key_there_is_no_card(self, tmp_path, caplog, drop, said):
        env = {k: v for k, v in ENV_ON.items() if k != drop}
        svc, llm = _service(tmp_path, env=env)
        with caplog.at_level(logging.WARNING):
            assert _run(svc.card_for("TI-WHY00001", _facts())) is None
            assert _run(svc.card_for("TI-OTHER", _facts())) is None
        assert llm.calls == [] and list(tmp_path.iterdir()) == []
        told = [r.getMessage() for r in caplog.records if "no card" in r.getMessage()]
        assert len(told) == 1 and said in told[0], "said once, naming the variable"

    @pytest.mark.parametrize("name, value", [
        (service.CAP_ENV, "2,5"), (service.CAP_ENV, "0"), (service.CAP_ENV, "-1"),
        (service.CAP_ENV, "nan"), (service.TIMEOUT_ENV, "soon"),
        (service.TIMEOUT_ENV, "600"), (service.PRICE_IN_ENV, "cheap"),
        (service.PRICE_OUT_ENV, "-0.1"),
    ])
    def test_a_value_that_does_not_parse_is_not_the_default(self, tmp_path, name, value):
        env = dict(ENV_ON, **{name: value})
        got = settings_from_env(env)
        assert got.unparsed == (name,) and name in got.not_ready()
        assert value not in got.not_ready() or value in name
        svc, llm = _service(tmp_path, env=env)
        assert _run(svc.card_for("TI-WHY00001", _facts())) is None
        assert llm.calls == []

    def test_a_price_of_zero_is_a_price_the_operator_stated(self, tmp_path):
        env = dict(ENV_ON, **{service.PRICE_IN_ENV: "0", service.PRICE_OUT_ENV: "0"})
        assert settings_from_env(env).not_ready() == ""
        svc, _ = _service(tmp_path, env=env)
        assert _run(svc.card_for("TI-WHY00001", _facts())) is not None
        assert _spent(tmp_path) == 0.0


class TestAFileThatWillNotReadIsNotAnEmptyOne:
    @pytest.mark.parametrize("name, body", [
        ("spend.json", "{not json"),
        ("spend.json", json.dumps({"day": "2026-12-29"})),       # no figure
        ("spend.json", json.dumps({"day": "2026-12-29", "spent_usdt": 0.1})),
        ("spend.json", json.dumps({"day": "2026-12-29", "spent_usdt": 0.1,
                                   "signals": True})),
        ("spend.json", json.dumps(["2026-12-29", 0.1])),
        ("cards.json", "{not json"),
        ("cards.json", json.dumps({"cards": []})),
    ])
    def test_no_card_no_call_and_the_file_is_left_as_it_was(self, tmp_path, name, body):
        (tmp_path / name).write_text(body)
        svc, llm = _service(tmp_path)
        assert _run(svc.card_for("TI-WHY00001", _facts())) is None
        assert llm.calls == []
        assert (tmp_path / name).read_text() == body
        if name == "spend.json":
            assert "TI-WHY00001" not in json.loads(
                (tmp_path / "cards.json").read_text())["cards"]

    @pytest.mark.parametrize("name", ["cards.json", "spend.json"])
    def test_a_file_that_cannot_be_written_means_no_call(
            self, tmp_path, monkeypatch, name):
        # The claim and the reservation are both written BEFORE a call. If
        # either write does not land there is nothing to stop the next ask
        # from calling again, so no call is made at all.
        real = ledger.update_json_store

        def full_disk(path, change, **kw):
            if str(path).endswith(name):
                raise OSError("no space left on device")
            return real(path, change, **kw)

        monkeypatch.setattr(ledger, "update_json_store", full_disk)
        svc, llm = _service(tmp_path)
        assert _run(svc.card_for("TI-WHY00001", _facts())) is None
        assert llm.calls == []
        monkeypatch.setattr(ledger, "update_json_store", real)
        # Nothing was spent and the signal was not used up.
        assert _run(svc.card_for("TI-WHY00001", _facts())) is not None
        assert len(llm.calls) == 3

    def test_a_card_that_could_not_be_kept_is_not_shown_and_not_asked_again(
            self, tmp_path, monkeypatch):
        real = ledger.update_json_store
        writes: list[str] = []

        def second_write_fails(path, change, **kw):
            if str(path).endswith("cards.json"):
                writes.append("cards")
                if len(writes) > 1:
                    raise OSError("no space left on device")
            return real(path, change, **kw)

        monkeypatch.setattr(ledger, "update_json_store", second_write_fails)
        svc, llm = _service(tmp_path)
        assert _run(svc.card_for("TI-WHY00001", _facts())) is None
        assert len(llm.calls) == 3 and _entry(tmp_path)["status"] == ledger.PENDING
        monkeypatch.setattr(ledger, "update_json_store", real)
        assert _run(svc.card_for("TI-WHY00001", _facts())) is None
        assert len(llm.calls) == 3, "the three calls this signal gets were made"

    def test_the_same_request_writes_a_card_once_the_files_read(self, tmp_path):
        (tmp_path / "spend.json").write_text("{not json")
        svc, llm = _service(tmp_path)
        assert _run(svc.card_for("TI-WHY00001", _facts())) is None
        (tmp_path / "spend.json").unlink()
        assert _run(svc.card_for("TI-WHY00001", _facts())) is not None
        assert len(llm.calls) == 3

    def test_the_bot_keeps_both_files_where_the_harness_cleans_them(self):
        # The service the bot runs is built with no paths: it keeps the day's
        # spend and the cards in the bot's own state directory, and the
        # harness lists both, so a card one test wrote is gone before the next.
        from bot.utils.paths import REPO_ROOT
        from tests import conftest

        llm = FakeLLM()
        svc = WhyThisTrade(client_factory=lambda settings: llm, env=dict(ENV_ON),
                           now=lambda: NOW)
        assert _run(svc.card_for("TI-WHY00001", _facts())) is not None
        for name, path in (("data/why_this_trade_spend.json", ledger.spend_path()),
                           ("data/why_this_trade_cards.json", ledger.cards_path())):
            assert name in conftest._STATE_FILES
            assert path == REPO_ROOT / conftest._runtime_state_path(name)
            assert path.is_file(), name
        conftest._clean_runtime_state()
        again = WhyThisTrade(client_factory=lambda settings: llm, env=dict(ENV_ON),
                             now=lambda: NOW)
        assert _run(again.card_for("TI-WHY00001", _facts())) is not None
        assert len(llm.calls) == 6, "nothing was left to answer from"


class TestTheLedgerIsSettledToWhatWasMeasured:
    """The day's figure is what the calls are known to have cost. Each call
    is settled by itself: a measured one to its tokens, one the provider
    refused to nothing, and one whose cost nobody can read stays at the most
    it could have cost."""

    MEASURED = 900 / 1e6 * 1 + 40 / 1e6 * 4

    def _worst(self, agent, env=ENV_ON) -> float:
        return service.worst_case_cost(prompts.PROMPTS[agent],
                                       facts_mod.facts_message(_facts()),
                                       settings_from_env(env))

    def test_empty_replies_are_booked_at_the_tokens_they_used(self, tmp_path):
        # The supervised run: a model that spent its whole output limit and
        # wrote nothing. No card, and the day's figure is what was measured.
        llm = FakeLLM({a: "" for a in prompts.AGENTS}, usage=(900, 400))
        svc, _ = _service(tmp_path, llm)
        assert _run(svc.card_for("TI-WHY00001", _facts())) is None
        assert _entry(tmp_path)["reason"] == "copy:no_sentence"
        used = 3 * (900 / 1e6 * 1 + 400 / 1e6 * 4)
        assert _spent(tmp_path) == pytest.approx(used)
        assert used < sum(self._worst(a) for a in prompts.AGENTS)

    def test_a_sentence_that_breaks_a_rule_is_still_booked_at_its_tokens(self, tmp_path):
        svc, _ = _service(tmp_path, FakeLLM(dict(GOOD, bear="This is a safe trade.")))
        assert _run(svc.card_for("TI-WHY00001", _facts())) is None
        assert _spent(tmp_path) == pytest.approx(3 * self.MEASURED)

    def test_a_failed_call_keeps_its_own_reservation_and_the_others_settle(self, tmp_path):
        # A 500 says nothing about what was run, so that call stays at the
        # most it could cost. The two that answered are settled.
        svc, llm = _service(tmp_path, FakeLLM(fail={"bear": 500}))
        assert _run(svc.card_for("TI-WHY00001", _facts())) is None
        assert len(llm.calls) == 3
        assert _entry(tmp_path)["reason"] == "error:APIStatusError:500"
        assert _spent(tmp_path) == pytest.approx(self._worst("bear") + 2 * self.MEASURED)
        assert self._worst("bear") > self.MEASURED

    @pytest.mark.parametrize("status", [400, 401, 403, 404, 422, 429])
    def test_a_call_the_provider_refused_is_booked_at_nothing(self, tmp_path, status):
        # Refused before it ran: no tokens were used. (30 December 2026:
        # every Kimi key answered 403. Booked at the reservation, a day of
        # refused signals would have read as a day's cap spent.)
        fail = {a: status for a in prompts.AGENTS}
        svc, _ = _service(tmp_path, FakeLLM(fail=fail))
        assert _run(svc.card_for("TI-WHY00001", _facts())) is None
        assert _entry(tmp_path)["reason"] == f"error:APIStatusError:{status}"
        booked = json.loads((tmp_path / "spend.json").read_text())
        assert booked["spent_usdt"] == pytest.approx(0.0, abs=1e-9)
        assert booked["signals"] == 1, "the attempt is still counted"

    @pytest.mark.parametrize("status", [None, 408, 409, 500, 502, 503, 529])
    def test_a_failure_that_does_not_say_stays_at_the_reservation(self, tmp_path, status):
        fail = {a: status for a in prompts.AGENTS}
        svc, _ = _service(tmp_path, FakeLLM(fail=fail))
        assert _run(svc.card_for("TI-WHY00001", _facts())) is None
        assert _spent(tmp_path) == pytest.approx(
            sum(self._worst(a) for a in prompts.AGENTS))

    def test_a_slow_call_keeps_its_reservation_and_the_finished_ones_settle(self, tmp_path):
        svc, llm = _service(tmp_path, FakeLLM(delay={"risk": 5.0}),
                            env=dict(ENV_ON, **{service.TIMEOUT_ENV: "0.3"}))
        started = time.monotonic()
        assert _run(svc.card_for("TI-WHY00001", _facts())) is None
        assert time.monotonic() - started < 2.0
        assert _entry(tmp_path)["reason"] == "timeout"
        assert _spent(tmp_path) == pytest.approx(self._worst("risk") + 2 * self.MEASURED)

    def test_one_unmeasured_call_stays_at_its_own_reservation(self, tmp_path):
        usage = {"bull": (900, 40), "bear": None, "risk": (900, 40)}
        svc, _ = _service(tmp_path, FakeLLM(usage=usage))
        assert _run(svc.card_for("TI-WHY00001", _facts())) is not None
        assert _spent(tmp_path) == pytest.approx(self._worst("bear") + 2 * self.MEASURED)

    def test_a_measured_cost_never_raises_the_days_figure(self, tmp_path):
        # A provider that reports more than the reservation bounded: the
        # reservation stands, and nothing is added after the fact.
        svc, _ = _service(tmp_path, FakeLLM(usage=(10_000_000, 400)))
        assert _run(svc.card_for("TI-WHY00001", _facts())) is not None
        assert _spent(tmp_path) == pytest.approx(
            sum(self._worst(a) for a in prompts.AGENTS))


class TestAFailureIsLoggedWithItsHttpStatusAndNoSecret:
    def _failing(self, tmp_path, client, env=ENV_ON):
        return WhyThisTrade(spend=ledger.SpendLedger(tmp_path / "spend.json"),
                            cards=ledger.CardStore(tmp_path / "cards.json"),
                            client_factory=lambda settings: client, env=dict(env),
                            now=lambda: NOW)

    def test_a_refused_call_logs_the_provider_the_class_and_the_status(
            self, tmp_path, caplog, sdk):
        client = KimiClient([KEY_A, KEY_B], sdk_factory=_refusing(sdk, 403))
        with caplog.at_level(logging.WARNING, logger="bot.why_this_trade.service"):
            assert _run(self._failing(tmp_path, client).card_for("TI-WHY00001", _facts())) is None
        (line,) = [r.getMessage() for r in caplog.records
                   if r.name == "bot.why_this_trade.service"]
        assert "kimi" in line and "kimi-k3" in line and "TI-WHY00001" not in line
        for agent in prompts.AGENTS:
            assert f"{agent}: _Refused, HTTP 403" in line
        everything = caplog.text + json.dumps(_entry(tmp_path))
        for secret in (KEY_A, KEY_B, KEY_C, "Bearer", "x-api-key", "refused:"):
            assert secret not in everything, secret
        assert _entry(tmp_path)["reason"] == "error:_Refused:403"

    def test_the_anthropic_provider_logs_the_same_way(self, tmp_path, caplog, claude):
        client = AnthropicClient([KEY_C], "claude-haiku-5-5",
                                 sdk_factory=_refusing(claude, 401))
        with caplog.at_level(logging.WARNING, logger="bot.why_this_trade.service"):
            svc = self._failing(tmp_path, client, ENV_CLAUDE)
            assert _run(svc.card_for("TI-WHY00001", _facts())) is None
        (line,) = [r.getMessage() for r in caplog.records
                   if r.name == "bot.why_this_trade.service"]
        assert "anthropic" in line and "claude-haiku-5-5" in line
        assert "bull: _Refused, HTTP 401" in line
        assert KEY_C not in caplog.text and "x-api-key" not in caplog.text

    def test_a_failure_with_no_status_says_so_and_a_timeout_is_named(
            self, tmp_path, caplog):
        llm = FakeLLM(fail={"bull": None}, delay={"risk": 5.0})
        svc, _ = _service(tmp_path, llm, env=dict(ENV_ON, **{service.TIMEOUT_ENV: "0.3"}))
        with caplog.at_level(logging.WARNING, logger="bot.why_this_trade.service"):
            assert _run(svc.card_for("TI-WHY00001", _facts())) is None
        (line,) = [r.getMessage() for r in caplog.records
                   if r.name == "bot.why_this_trade.service"]
        assert "bull: APIStatusError, no HTTP status" in line
        assert "risk: no answer inside 0.3s" in line
        assert "bear:" not in line, "a call that answered is not a failure"

    def test_a_card_that_was_written_logs_no_failure(self, tmp_path, caplog):
        svc, _ = _service(tmp_path)
        with caplog.at_level(logging.WARNING, logger="bot.why_this_trade.service"):
            assert _run(svc.card_for("TI-WHY00001", _facts())) is not None
        assert [r for r in caplog.records if r.name == "bot.why_this_trade.service"] == []


# ── the Telegram sender: after the signal, never in its way ─────────────────

def _engine(idea=None, *, atr=812.5, funding=0.0001):
    """What the engine holds for a signal it has just shown: the ATR it kept
    for the idea and the funding rate its analysis cached for the market.
    These are the figures `_facts()` passes by hand, so a card the service
    tests accept is one the sender's facts accept too (the first test below
    holds the two together)."""
    idea = idea or _idea()
    flow = ExchangeFlowProvider()
    flow.seed_funding_rate(idea.asset, funding)
    return NS(_pending_atr={idea.id: atr}, exchange_flow=flow)


def _offer(svc, idea=None, **kw):
    """`offer_why_card` with a sender that records what it was handed."""
    sent: list[str] = []
    idea = idea or _idea()

    async def send(text):
        sent.append(text)

    kw.setdefault("host", NS(engine=_engine(idea)))
    lang = kw.pop("lang_fn", "en")
    task = why_card.offer_why_card(idea, send=send, lang=lang, service=svc, **kw)
    return task, sent


class TestTheSenderNeverMakesTheSignalWait:
    def test_the_sender_reads_the_facts_the_other_tests_are_written_against(self):
        # Every test below sends GOOD through the copy rules against facts the
        # sender read off an engine. If the two fixtures drifted apart, a card
        # would be refused for its numbers and "sends nothing" would pass for
        # the wrong reason.
        assert why_card.facts_for(_idea(), _engine()) == _facts()

    def test_with_nothing_on_file_a_sentence_quoting_a_funding_rate_is_refused(
            self, tmp_path):
        # No engine: no ATR and no funding rate on record. GOOD's risk line
        # quotes a funding rate, which is now a number the model was not given.
        async def drive():
            svc, llm = _service(tmp_path)
            task, sent = _offer(svc, host=None)
            await task
            return sent, len(llm.calls)

        assert _run(drive()) == ([], 3)
        assert _entry(tmp_path)["reason"] == "copy:risk:number"

    def test_it_returns_before_the_model_answers_and_the_card_follows(self, tmp_path):
        async def drive():
            gate = asyncio.Event()
            svc, llm = _service(tmp_path, FakeLLM(gate=gate))
            started = time.monotonic()
            task, sent = _offer(svc)
            assert time.monotonic() - started < 0.5
            assert task is not None and not task.done() and sent == []
            await asyncio.sleep(0.05)
            assert sent == [] and len(llm.calls) == 3
            gate.set()
            await task
            return sent

        sent = _run(drive())
        assert sent == [card_mod.render_card(GOOD, pair="BTC/USDT", side="LONG")]

    def test_with_the_flag_off_there_is_no_task_at_all(self, tmp_path):
        async def drive():
            env = {k: v for k, v in ENV_ON.items() if k != service.FLAG}
            svc, llm = _service(tmp_path, env=env)
            task, sent = _offer(svc)
            await asyncio.sleep(0.02)
            return task, sent, llm.calls

        assert _run(drive()) == (None, [], [])

    @pytest.mark.parametrize("llm_kw, env_over", [
        ({"fail": True}, {}),
        ({"delay": 5.0}, {service.TIMEOUT_ENV: "0.05"}),
        ({}, {service.CAP_ENV: "0.000001"}),
        ({"answers": dict(GOOD, bull="This is a safe trade.")}, {}),
    ], ids=["error", "timeout", "cap", "copy"])
    def test_an_error_a_timeout_the_cap_or_bad_copy_sends_nothing(
            self, tmp_path, llm_kw, env_over):
        async def drive():
            svc, _ = _service(tmp_path, FakeLLM(**llm_kw), env=dict(ENV_ON, **env_over))
            task, sent = _offer(svc)
            await task
            return task, sent

        task, sent = _run(drive())
        assert sent == [] and task.exception() is None

    def test_a_sender_that_fails_is_swallowed(self, tmp_path):
        async def drive():
            svc, _ = _service(tmp_path)
            asked: list[str] = []

            async def send(text):
                asked.append(text)
                raise RuntimeError("telegram said no")

            task = why_card.offer_why_card(_idea(), send=send, lang="en",
                                           host=NS(engine=_engine()), service=svc)
            await task
            return task, asked

        task, asked = _run(drive())
        assert len(asked) == 1, "the card got as far as the sender"
        assert task.exception() is None

    def test_a_host_without_an_engine_or_a_language_that_raises_costs_only_the_card(
            self, tmp_path):
        async def drive():
            svc, llm = _service(tmp_path)

            def no_language():
                raise RuntimeError("the user store is down")

            # A stand-in with no `engine` at all: the facts are read without one.
            bare, _ = _offer(svc, host=NS())
            await bare
            broken, sent = _offer(svc, _idea(id="TI-WHY00009"),
                                  lang_fn=no_language)
            return bare, broken, sent, len(llm.calls)

        bare, broken, sent, calls = _run(drive())
        assert bare is not None and bare.exception() is None
        assert broken is None and sent == [] and calls == 3

    def test_with_the_flag_off_the_host_and_the_language_are_not_read(self, tmp_path):
        # Recorded, not raised: the offer swallows every exception, so a
        # reader that raised would be invisible here.
        read: list[str] = []

        class Host:
            @property
            def engine(self):
                read.append("engine")
                return _engine()

        def language():
            read.append("lang")
            return "en"

        async def drive(env):
            svc, _ = _service(tmp_path, env=env)
            task, sent = _offer(svc, host=Host(), lang_fn=language)
            if task is not None:
                await task
            return task is not None, len(sent)

        off = {k: v for k, v in ENV_ON.items() if k != service.FLAG}
        assert _run(drive(off)) == (False, 0) and read == []
        assert _run(drive(dict(ENV_ON))) == (True, 1)
        assert read == ["engine", "lang"]

    def test_a_typed_ticket_gets_no_card_and_a_re_offer_writes_none(self, tmp_path):
        async def drive():
            svc, llm = _service(tmp_path)
            manual, _ = _offer(svc, _idea(source="manual", confidence=1.0))
            again, sent = _offer(svc, _idea(id="TI-WHY00002", repeat_of="TI-WHY00001"))
            await again
            assert manual is None and sent == [] and llm.calls == []
            first, sent_first = _offer(svc)
            await first
            again, sent = _offer(svc, _idea(id="TI-WHY00002", repeat_of="TI-WHY00001"))
            await again
            return sent_first, sent, llm.calls

        sent_first, sent, calls = _run(drive())
        assert sent == sent_first and len(sent) == 1 and len(calls) == 3

    def test_the_card_is_in_the_reader_s_language_around_english_sentences(self, tmp_path):
        async def drive():
            svc, _ = _service(tmp_path)
            sent: list[str] = []

            async def send(text):
                sent.append(text)

            await why_card.offer_why_card(_idea(), send=send, lang=lambda: "de",
                                          host=NS(engine=_engine()), service=svc)
            return sent

        (text,) = _run(drive())
        assert "<b>Warum dieser Trade</b>" in text and GOOD["bear"] in text
        assert text.endswith("Keine Finanzberatung.")

    def test_the_engine_is_read_for_the_atr_and_the_funding_it_holds(self, tmp_path):
        idea = _idea()
        flow = ExchangeFlowProvider()
        flow.seed_funding_rate("BTC/USDT", -0.0002)
        engine = NS(_pending_atr={idea.id: 650.0}, exchange_flow=flow)
        got = why_card.facts_for(idea, engine)
        assert got["atr_pct"] == 1.0 and got["stop_distance_atr"] == 3.0
        assert got["funding_rate_pct"] == -0.02 and got["funding_side"] == "receives"
        assert got["margin_mode"] == str(CONFIG.exchange.margin_mode).lower()
        bare = why_card.facts_for(idea, None)
        assert bare["atr_pct"] is None and bare["funding_rate_pct"] is None


# ── display only ────────────────────────────────────────────────────────────

class TestTheCardCanChangeNothing:
    PACKAGE = sorted((ROOT / "bot/why_this_trade").glob("*.py")) + [
        ROOT / "bot/skills/why_card.py"]

    #: Every project module the feature imports, by file. Two-way: a new
    #: import fails here until it is listed, and so does a listed one that is
    #: gone. None of them is on the order path.
    IMPORTS = {
        "__init__.py": set(),
        "prompts.py": set(),
        "client.py": {"bot.llm.usage", "bot.why_this_trade.prompts"},
        "ledger.py": {"bot.utils.atomic_write", "bot.utils.json_store",
                      "bot.utils.paths"},
        "facts.py": {"bot.core.news", "bot.core.signal_levels", "bot.core.trade_costs",
                     "bot.formatters.thesis_text", "bot.guardian.digital_twin",
                     "bot.risk.quality_ladder"},
        "card.py": {"bot.nlp.llm_guardrails", "bot.utils.i18n",
                    "bot.why_this_trade.facts", "bot.why_this_trade.prompts"},
        "service.py": {"bot.compat", "bot.llm.flags", "bot.utils.json_store",
                       "bot.why_this_trade",
                       "bot.why_this_trade.card", "bot.why_this_trade.client",
                       "bot.why_this_trade.facts", "bot.why_this_trade.prompts"},
        "why_card.py": {"bot.config", "bot.core.leverage", "bot.why_this_trade.card",
                        "bot.why_this_trade.facts", "bot.why_this_trade.service"},
    }
    #: The order path, the risk gate and the analysis budget.
    ORDER_PATH = ("bot.core.engine", "bot.core.live_executor", "bot.core.cost",
                  "bot.core.order_", "bot.core.v21_trade", "bot.risk.risk_engine",
                  "bot.risk.portfolio", "bot.compliance", "bot.web")

    @staticmethod
    def _project_imports(path) -> set:
        found = set()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("bot"):
                found.add(node.module)
            elif isinstance(node, ast.Import):
                found |= {a.name for a in node.names if a.name.startswith("bot")}
        return found

    def test_it_imports_nothing_from_the_order_path(self):
        assert {p.name for p in self.PACKAGE} == set(self.IMPORTS)
        for path in self.PACKAGE:
            got = self._project_imports(path)
            assert got == self.IMPORTS[path.name], path.name
            assert not [m for m in got if m.startswith(self.ORDER_PATH)], path.name

    def test_the_writing_task_holds_no_signal_and_no_engine(self, tmp_path):
        async def drive():
            gate = asyncio.Event()
            svc, _ = _service(tmp_path, FakeLLM(gate=gate))
            idea, engine = _idea(), NS(_pending_atr={}, exchange_flow=None)

            async def send(text):
                return None

            task = why_card.offer_why_card(idea, send=send, lang="en",
                                           host=NS(engine=engine), service=svc)
            await asyncio.sleep(0.02)
            held = list(task.get_coro().cr_frame.f_locals.values())
            gate.set()
            await task
            return held, idea, engine

        held, idea, engine = _run(drive())
        assert held, "the frame was read while the task was running"
        assert not any(v is idea or v is engine for v in held)
        assert not any(isinstance(v, TradeIdea) for v in held)

    def test_its_spend_is_not_booked_against_the_analysis_budget(self):
        for path in self.PACKAGE:
            source = code_only(path.read_text(encoding="utf-8"))
            assert "CostTracker" not in source and "record_llm" not in source, path.name

    def test_the_sender_has_no_door_on_it(self):
        text = card_mod.render_card(GOOD, pair="BTC/USDT", side="LONG")
        assert "confirm:" not in text and "callback" not in text
        source = code_only((ROOT / "bot/skills/why_card.py").read_text(encoding="utf-8"))
        for word in ("InlineKeyboard", "reply_markup", "confirm_trade", "_pending_ideas"):
            assert word not in source, word


def _confirm(engine, idea):
    with patch.object(type(CONFIG), "is_live", return_value=True), \
         patch("bot.core.engine.get_exchange_position_count",
               new=AsyncMock(return_value=0)), \
         patch("bot.core.engine.invalidate_position_count_cache"):
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(engine.confirm_trade(idea.id, user_id="123456"))
        finally:
            loop.close()


def _one_signal_through_the_bot(tmp_path, monkeypatch, *, flag_on: bool) -> dict:
    """One signal, shown and then confirmed on the real engine, with the card
    on or off. Returns the bytes of everything the signal became."""
    from tests import conftest
    from tests.test_a_live_decision_is_recorded_as_live import _confirming_engine

    monkeypatch.setattr("bot.utils.website_sync.sync_in_background",
                        lambda *a, **k: None)
    # Each arm starts from an empty book. The practice book is a file under
    # data/, and the second arm would otherwise find the first arm's position,
    # skip its own order as a duplicate, and hand back the FIRST arm's order
    # to be compared with itself.
    conftest._clean_runtime_state()
    root = tmp_path / ("on" if flag_on else "off")
    root.mkdir()
    engine, _ = _confirming_engine(root)
    engine._pending_ideas.clear()
    engine._pending_atr.clear()
    idea = _idea()
    engine._pending_ideas[idea.id] = idea
    engine._pending_atr[idea.id] = 500.0
    engine.exchange_flow.seed_funding_rate(idea.asset, 0.0001)

    env = dict(ENV_ON) if flag_on else {k: v for k, v in ENV_ON.items()
                                         if k != service.FLAG}
    svc, llm = _service(root, env=env)
    before = idea.model_dump_json()

    async def show():
        sent: list[str] = []

        async def send(text):
            sent.append(text)

        task = why_card.offer_why_card(idea, send=send, lang="en",
                                       host=NS(engine=engine), service=svc)
        if task is not None:
            await task
        return sent

    cards = asyncio.run(show())
    shown = idea.model_dump_json()
    row = json.dumps(build_signal_payload(
        idea.id, idea, score=idea.confidence, regime="TREND_UP", status="NEW",
        created_at=idea.timestamp.isoformat()), sort_keys=True)
    atr = repr(engine._pending_atr.get(idea.id))
    assert engine.user_portfolios.get("123456").open_positions == []
    reply = _confirm(engine, idea)
    (position,) = engine.user_portfolios.get("123456").open_positions
    return {
        "cards": cards, "calls": len(llm.calls),
        "idea_before": before, "idea_shown": shown,
        "idea_after_confirm": idea.model_dump_json(),
        "public_row": row, "atr": atr, "reply": reply,
        # `opened_at` is the wall clock of the fill. It differs between any
        # two confirms, with or without a card, so it is the one field left
        # out; every other field of the order is compared byte for byte.
        "order": position.model_dump_json(exclude={"opened_at"}),
    }


class TestTheSignalAndTheOrderAreTheSameBytesOnAndOff:
    def test_a_card_was_written_in_one_arm_and_nothing_else_differs(
            self, tmp_path, monkeypatch):
        off = _one_signal_through_the_bot(tmp_path, monkeypatch, flag_on=False)
        on = _one_signal_through_the_bot(tmp_path, monkeypatch, flag_on=True)

        # Both arms did what they are named for.
        assert off["cards"] == [] and off["calls"] == 0
        assert on["calls"] == 3 and len(on["cards"]) == 1
        assert on["cards"][0].endswith("Not financial advice.")

        # The signal: untouched by being explained, and the same in both arms.
        assert on["idea_before"] == on["idea_shown"]
        for field in ("idea_before", "idea_shown", "idea_after_confirm",
                      "public_row", "atr"):
            assert on[field].encode() == off[field].encode(), field

        # The order the engine opened from it, and what it told the person.
        assert '"trade_id":"TI-WHY00001"' in on["order"]
        assert '"quantity":' in on["order"] and '"stop_loss":63050.0' in on["order"]
        assert on["order"].encode() == off["order"].encode()
        assert "TI-WHY00001" in on["reply"] and "Skipped" not in on["reply"]
        assert on["reply"].encode() == off["reply"].encode()


# ── the four places a signal is shown ───────────────────────────────────────

def _function(path: str, name: str) -> ast.AST:
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    (node,) = [n for n in ast.walk(tree)
               if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
               and n.name == name]
    return node


def _offers(node: ast.AST) -> list[ast.Call]:
    return [n for n in ast.walk(node) if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Name) and n.func.id == "offer_why_card"]


class TestEverySurfaceOffersTheCardAfterItsSignal:
    @pytest.mark.parametrize("path, name", [
        ("bot/skills/alerts_monitor.py", "_dispatch_with_forward"),
        ("bot/skills/telegram_handler.py", "_send_idea_with_door"),
        ("bot/skills/scan_commands.py", "_cmd_analyze"),
        ("bot/skills/trading_commands.py", "_cmd_latest_signal"),
    ])
    def test_it_is_called_once_and_never_awaited(self, path, name):
        node = _function(path, name)
        (call,) = _offers(node)
        awaited = [n for n in ast.walk(node) if isinstance(n, ast.Await)
                   and n.value is call]
        assert awaited == [], "awaiting it would make the signal wait for a model"
        # After the signal's own send in the same function.
        sends = [n.lineno for n in ast.walk(node) if isinstance(n, ast.Await)
                 and n.lineno < call.lineno]
        assert sends, "the card is offered after something was sent"

    @pytest.mark.parametrize("path, name", [
        ("bot/skills/alerts_monitor.py", "_dispatch_with_forward"),
        ("bot/skills/telegram_handler.py", "_send_idea_with_door"),
        ("bot/skills/scan_commands.py", "_cmd_analyze"),
        ("bot/skills/trading_commands.py", "_cmd_latest_signal"),
    ])
    def test_the_call_site_reads_nothing_that_could_raise_into_the_signal(
            self, path, name):
        # `self.engine` or `self._lang(update)` written as an argument is
        # evaluated in the code that sent the signal, outside the offer's own
        # guard. The host is handed over whole and the language as a function.
        (call,) = _offers(_function(path, name))
        given = {k.arg: k.value for k in call.keywords}
        assert isinstance(given["host"], ast.Name) and given["host"].id == "self"
        for arg in ("lang", "send"):
            value = given[arg]
            deferred = isinstance(value, ast.Lambda) or (
                isinstance(value, ast.Call)
                and ast.unparse(value.func) == "functools.partial")
            assert deferred, f"{arg} is read at the call site: {ast.unparse(value)}"

    def test_a_list_of_signals_sent_before_writes_no_card(self):
        (call,) = _offers(_function("bot/skills/trading_commands.py",
                                    "_cmd_latest_signal"))
        (kw,) = [k for k in call.keywords if k.arg == "may_write"]
        assert isinstance(kw.value, ast.Constant) and kw.value.value is False
        for path, name in (("bot/skills/alerts_monitor.py", "_dispatch_with_forward"),
                           ("bot/skills/telegram_handler.py", "_send_idea_with_door"),
                           ("bot/skills/scan_commands.py", "_cmd_analyze")):
            (other,) = _offers(_function(path, name))
            assert "may_write" not in {k.arg for k in other.keywords}

    def test_the_idea_door_sends_its_card_and_then_offers(self, tmp_path, monkeypatch):
        from bot.skills.telegram_handler import TelegramHandler as H

        order: list[str] = []
        svc, _ = _service(tmp_path)
        monkeypatch.setattr(why_card, "SERVICE", svc)

        async def drive():
            host = H.__new__(H)
            host.engine = _engine()
            host._lang = lambda update: "en"

            async def _send(update, text, reply_markup=None, edit=False):
                order.append("card" if "Why this trade" in text else "signal")

            async def _send_photo(update, png, cap, reply_markup=None):
                order.append("photo")
                return True

            host._send, host._send_photo = _send, _send_photo
            update = NS(effective_user=NS(id=7))
            await host._send_idea_with_door(update, "<b>idea</b>", _idea())
            returned = list(order)
            await asyncio.gather(*why_card._TASKS)
            return returned

        returned = _run(drive())
        assert "card" not in returned and returned[-1] == "signal"
        assert order == returned + ["card"]


class TestTheProactiveSignalGoesOutFirst:
    ALICE = "111"

    def _dispatch(self, tmp_path, monkeypatch, *, flag_on, gate=None):
        from bot.core.proactive_monitor import Alert
        from tests.test_an_alert_is_in_the_transcript import _started, _store, _Users

        env = dict(ENV_ON) if flag_on else {k: v for k, v in ENV_ON.items()
                                             if k != service.FLAG}
        svc, llm = _service(tmp_path, FakeLLM(gate=gate), env=env)
        monkeypatch.setattr(why_card, "SERVICE", svc)
        store = _store()
        world = _started(store, _Users([self.ALICE]), self.ALICE)
        try:
            idea = _idea()
            held = _engine(idea)
            world.host.engine._pending_atr = held._pending_atr
            world.host.engine.exchange_flow = held.exchange_flow
            world.monitor._enabled_chats = {self.ALICE}
            alert = Alert(alert_type="TRADE_SIGNAL", severity="INFO",
                          title="Signal: BTC/USDT", body="NEW SIGNAL", idea=idea)

            async def drive():
                await world.monitor._dispatch(alert, AsyncMock())
                at_return = [dict(m) for m in world.sent]
                if gate is not None:
                    await asyncio.sleep(0.05)
                    still = len(world.sent)
                    gate.set()
                else:
                    still = len(world.sent)
                await asyncio.gather(*why_card._TASKS)
                return at_return, still

            at_return, still = asyncio.run(drive())
            return NS(at_return=at_return, still=still, sent=list(world.sent),
                      llm=llm, alerts=store.recent_alerts(self.ALICE),
                      idea=idea.model_dump_json())
        finally:
            world.restore()

    @staticmethod
    def _signal_sends(sent):
        """What went out for the SIGNAL: the image, its caption and its door."""
        return [(m.get("chat_id"), m.get("caption"), m.get("parse_mode"),
                 json.dumps(m["reply_markup"].to_dict(), sort_keys=True)
                 if m.get("reply_markup") is not None else None)
                for m in sent if "caption" in m]

    def test_the_dispatch_returns_while_the_model_is_still_silent(
            self, tmp_path, monkeypatch):
        got = self._dispatch(tmp_path, monkeypatch, flag_on=True, gate=asyncio.Event())
        assert len(self._signal_sends(got.at_return)) == 1, "the signal had gone"
        assert not [m for m in got.at_return if "text" in m], "and no card yet"
        assert got.still == len(got.at_return)
        (card,) = [m for m in got.sent if "text" in m]
        assert card["chat_id"] == int(self.ALICE) and card["parse_mode"] == "HTML"
        assert card["text"] == card_mod.render_card(GOOD, pair="BTC/USDT", side="LONG")
        assert card.get("reply_markup") is None, "a card carries no door"
        assert len(got.llm.calls) == 3
        assert [a["kind"] for a in got.alerts] == ["WHY_THIS_TRADE"], (
            "the card is in the chat's transcript once it has landed")

    def test_off_the_signal_is_the_same_message_and_there_is_no_card(
            self, tmp_path, monkeypatch):
        on_dir, off_dir = tmp_path / "on", tmp_path / "off"
        on_dir.mkdir()
        off_dir.mkdir()
        on = self._dispatch(on_dir, monkeypatch, flag_on=True)
        off = self._dispatch(off_dir, monkeypatch, flag_on=False)
        assert self._signal_sends(on.sent) == self._signal_sends(off.sent)
        assert len(self._signal_sends(off.sent)) == 1
        assert [m for m in off.sent if "text" in m] == [] and off.llm.calls == []
        assert len([m for m in on.sent if "text" in m]) == 1
        assert on.idea == off.idea and off.alerts == []


# ── /costs: the card's spend on its own line ────────────────────────────────

OPERATOR, VIEWER = "7400001", "7400002"


def _costs_card(svc, monkeypatch, who=OPERATOR) -> str:
    """The real /costs card, for a ledger with one priced call on it."""
    from bot.core.cost import CostTracker
    from bot.skills import skill_registry

    monkeypatch.setattr(why_card, "SERVICE", svc)
    cost = CostTracker()
    cost.record_llm("gpt-4o-mini", 50_000, 20_000, category="scan")
    engine = NS(cost=cost, _is_operator_user=lambda uid: uid == OPERATOR)
    return asyncio.run(skill_registry.CostBreakdownSkill().execute(engine, user_id=who))


def _why_section(card: str) -> list[str]:
    """The card's own section of /costs: its heading to the next blank line."""
    lines = card.split("\n")
    (start,) = [i for i, line in enumerate(lines) if "Why this trade" in line]
    end = next((i for i in range(start + 1, len(lines)) if not lines[i].strip()),
               len(lines))
    return lines[start:end]


def _without_why_section(card: str) -> list[str]:
    section = _why_section(card)
    return [line for line in card.split("\n") if line not in section]


class TestTheCostsCardShowsTheCardsSpendOnItsOwnLine:
    def test_the_operator_sees_what_was_booked_against_the_cap(
            self, tmp_path, monkeypatch):
        svc, _ = _service(tmp_path)
        assert _run(svc.card_for("TI-WHY00001", _facts())) is not None
        section = "\n".join(_why_section(_costs_card(svc, monkeypatch)))
        # 3 calls of 900 tokens in and 40 out, at 1 and 4 USDT per million.
        assert _spent(tmp_path) == pytest.approx(0.00318)
        assert "<code>0.0032 USDT</code> of <code>2.00 USDT</code>" in section
        assert "1 signal" in section and "Switch: on" in section
        assert "own ledger" in section and "not counted" in section.lower()

    def test_the_dollar_figures_are_the_same_with_and_without_a_card_spend(
            self, tmp_path, monkeypatch):
        (tmp_path / "spent").mkdir()
        (tmp_path / "none").mkdir()
        spent, _ = _service(tmp_path / "spent")
        assert _run(spent.card_for("TI-WHY00001", _facts())) is not None
        none, _ = _service(tmp_path / "none")
        with_spend = _costs_card(spent, monkeypatch)
        without = _costs_card(none, monkeypatch)
        assert _without_why_section(with_spend) == _without_why_section(without)
        assert "Operating total" in "\n".join(_without_why_section(with_spend))
        # USDT is the card ledger's unit and appears nowhere else on /costs.
        assert not [line for line in _without_why_section(with_spend) if "USDT" in line]

    @pytest.mark.parametrize("body, words", [
        (None, "nothing has been booked"),
        (json.dumps({"day": "2026-12-28", "spent_usdt": 1.5, "signals": 9}),
         "<code>0.0000 USDT</code> of <code>2.00 USDT</code>"),
        ("{not json", "could not be read"),
        (json.dumps({"day": "2026-12-29", "spent_usdt": "a lot", "signals": 1}),
         "could not be read"),
    ], ids=["no-file", "another-day", "not-json", "not-this-ledger"])
    def test_absent_another_day_and_unreadable_are_three_sentences_and_nothing_is_written(
            self, tmp_path, monkeypatch, body, words):
        path = tmp_path / "spend.json"
        if body is not None:
            path.write_text(body)
        svc, llm = _service(tmp_path)
        section = "\n".join(_why_section(_costs_card(svc, monkeypatch)))
        assert words in section
        # Read only: no file is made, and yesterday's figures are not reset
        # by being looked at.
        assert path.exists() is (body is not None)
        assert body is None or path.read_text() == body
        assert not (tmp_path / "cards.json").exists() and llm.calls == []
        if "could not be read" in words:
            assert "unknown" in section and "0.0000" not in section
        if body is None:
            assert "0.0000" not in section, "no ledger is not a measured zero"

    @pytest.mark.parametrize("env, words", [
        ({k: v for k, v in ENV_ON.items() if k != service.FLAG}, "Switch: off"),
        ({k: v for k, v in ENV_ON.items() if k != service.PRICE_OUT_ENV},
         service.PRICE_OUT_ENV),
        ({k: v for k, v in ENV_ON.items() if k != KEYS_ENV}, KEYS_ENV),
        (dict(ENV_ON, **{service.CAP_ENV: "plenty"}), service.CAP_ENV),
    ], ids=["off", "no-price", "no-key", "bad-cap"])
    def test_the_switch_and_what_it_is_missing_are_named_and_no_key_is_shown(
            self, tmp_path, monkeypatch, env, words):
        svc, _ = _service(tmp_path, env=env)
        card = _costs_card(svc, monkeypatch)
        section = "\n".join(_why_section(card))
        assert words in section
        assert KEY_A not in card and KEY_B not in card
        if service.FLAG in env:
            assert "no card is written" in section
        if words == service.CAP_ENV:
            assert "2.00 USDT" not in section, "an unusable cap is not the default"

    def test_anyone_else_is_shown_no_figure_and_no_section(self, tmp_path, monkeypatch):
        svc, _ = _service(tmp_path)
        assert _run(svc.card_for("TI-WHY00001", _facts())) is not None
        card = _costs_card(svc, monkeypatch, who=VIEWER)
        assert "USDT" not in card and "Why this trade" not in card

    def test_a_reader_that_fails_costs_its_own_line_and_not_the_card(
            self, tmp_path, monkeypatch):
        svc, _ = _service(tmp_path)

        def broken():
            raise RuntimeError(f"disk said no about {KEY_A}")

        monkeypatch.setattr(svc, "spend_today", broken)
        card = _costs_card(svc, monkeypatch)
        section = "\n".join(_why_section(card))
        assert "could not be read (RuntimeError)" in section and "unknown" in section
        assert KEY_A not in card and "Operating total" in card

    @pytest.mark.parametrize("env, shown", [
        (ENV_ON, "Provider: kimi (<code>kimi-k3</code>)"),
        (ENV_CLAUDE, "Provider: anthropic (<code>claude-haiku-5-5</code>)"),
    ])
    def test_the_section_names_the_provider_the_prices_are_for(
            self, tmp_path, monkeypatch, env, shown):
        # One pair of prices, two providers: the operator sees which one the
        # prices have to be.
        svc, _ = _service(tmp_path, env=env)
        section = "\n".join(_why_section(_costs_card(svc, monkeypatch)))
        assert shown in section
        for key in (KEY_A, KEY_B, KEY_C):
            assert key not in section
