"""``/v21 help`` and ``/v21 signals``: the manual and the signals legend.

Both texts are the owner's copy of 30 Dec 2026, held as constants in
``bot/core/v21/manual.py`` and pinned here by SHA-256, so an edit to either is
a decision somebody makes with the pin in front of them.

What is held:

* each text is the copy, fits one Telegram message and ends on "Not financial
  advice.";
* ``help`` / ``manual`` and ``signals`` / ``legend`` answer in any case, with a
  reading, with none yet, and where no feed runs;
* a market is never shadowed by one of those four words;
* every command the manual names is one that answers;
* the numbers the manual repeats from the recipe are the recipe's;
* the manual says "leverage" and "margin", which a signal card may not, and
  still uses none of the words no v2.1 text may use.
"""
from __future__ import annotations

import hashlib
import html
import re

import pytest

from bot.core.v21 import cards, manual, recipe
from bot.core.v21.snapshot import build_snapshot
from bot.core.v21_90m import cards as cards_90m
from bot.core.v21_90m import recipe as recipe_90m
from tests.test_v21_cards import CALM, FORBIDDEN_WORDS, NOW, flip_of, uses_word, visible
from tests.test_v21_signal_rules import CRASH
from tests.test_v21_snapshot_and_flips import row_at

#: SHA-256 of each text as it is sent, UTF-8.
PINNED = {
    "help": "e11f3d9f46882cb9b41c60ffec74c3f484359ccbfae1932ddea7f90f4e27f55f",
    "signals": "16e426392b844d45fee0938895dffc62db4220fa93e3174f0746f40137a035f2",
}
TEXTS = {"help": lambda: manual.HELP_TEXT, "signals": lambda: manual.SIGNALS_TEXT}

HELP_WORDS = ("help", "HELP", "Help", " help ", "manual", "MANUAL")
SIGNALS_WORDS = ("signals", "SIGNALS", "Signals", " signals ", "legend", "LEGEND")

#: What no v2.1 text may say, the manual included. The signal cards' longer
#: list (``FORBIDDEN_WORDS``) also bars the words of an order ticket; the
#: manual describes how live trades, so it says "leverage" and "margin".
MANUAL_FORBIDDEN_WORDS = (
    "safe", "scam", "blocked by", "allowed:", "needs your ok", "pnl", "balance",
)

TELEGRAM_LIMIT = 4096


def utf16_units(text: str) -> int:
    """The length Telegram counts: UTF-16 code units."""
    return len(text.encode("utf-16-le")) // 2


@pytest.fixture
def snapshot(monkeypatch) -> dict:
    """A reading with a side on every row, so a board could be drawn from it."""
    monkeypatch.setattr(recipe, "CRYPTO_SYMBOLS", ("BTCUSDT", "ETHUSDT"))
    monkeypatch.setattr(recipe, "NON_CRYPTO_SYMBOLS", ("XAUUSDT",))
    rows = [row_at("BTCUSDT", CRASH, NOW), row_at("ETHUSDT", CALM, NOW),
            row_at("XAUUSDT", CALM, NOW)]
    return build_snapshot(rows, NOW)


# --- the two texts ----------------------------------------------------------------


@pytest.mark.parametrize("name", ["help", "signals"])
def test_each_text_is_the_owners_copy(name):
    text = TEXTS[name]()
    assert hashlib.sha256(text.encode("utf-8")).hexdigest() == PINNED[name], (
        f"the {name} text changed: it is the owner's copy, so change the pin only with "
        "the owner's new copy")


def test_the_two_texts_are_two_texts():
    assert manual.HELP_TEXT != manual.SIGNALS_TEXT
    assert manual.HELP_TEXT.split("\n")[0] == "\U0001f4d6 RUNECLAW Bot v2.1 \u2014 manual"
    assert manual.SIGNALS_TEXT.split("\n")[0] == "\U0001f50e Reading the board"


def test_the_measure_is_utf16_code_units():
    """Telegram's limit counts an emoji outside the BMP as two."""
    assert utf16_units("abc") == 3
    assert utf16_units("\U0001f4d6") == 2
    assert utf16_units("\u00d7") == 1


@pytest.mark.parametrize("name", ["help", "signals"])
def test_each_text_fits_one_telegram_message(name):
    text = TEXTS[name]()
    assert 1000 < utf16_units(visible(text)) < TELEGRAM_LIMIT, utf16_units(visible(text))
    # As sent, entities included: still one message.
    assert utf16_units(text) < TELEGRAM_LIMIT, utf16_units(text)


@pytest.mark.parametrize("name", ["help", "signals"])
def test_each_text_ends_on_not_financial_advice(name):
    text = TEXTS[name]()
    assert text.endswith("\nNot financial advice.")
    assert text.split("\n")[-1] == "Not financial advice."
    assert text.count("Not financial advice.") == 1


@pytest.mark.parametrize("name", ["help", "signals"])
def test_each_text_is_telegram_html_with_nothing_left_raw(name):
    """``&``, ``<`` and ``>`` are escaped; the copy carries no tag of its own.
    A raw one would make Telegram refuse the message."""
    text = TEXTS[name]()
    assert html.escape(html.unescape(text), quote=False) == text
    assert "<" not in text and ">" not in text
    assert not any(line != line.rstrip() for line in text.split("\n")), "trailing blanks"


def test_the_copy_is_escaped_on_its_way_to_telegram():
    assert manual.telegram_html("a < b & c > d") == "a &lt; b &amp; c &gt; d"
    assert manual.telegram_html("BTC's \"board\"") == "BTC's \"board\""


# --- what /v21 answers --------------------------------------------------------------


@pytest.mark.parametrize("word", HELP_WORDS)
def test_help_and_manual_answer_the_manual_with_and_without_a_reading(snapshot, word):
    assert cards.v21_reply(snapshot, [word], NOW) == manual.HELP_TEXT
    assert cards.v21_reply(None, [word], NOW) == manual.HELP_TEXT
    assert cards.v21_reply(None, [word], NOW, running=False) == manual.HELP_TEXT


@pytest.mark.parametrize("word", SIGNALS_WORDS)
def test_signals_and_legend_answer_the_legend_with_and_without_a_reading(snapshot, word):
    assert cards.v21_reply(snapshot, [word], NOW) == manual.SIGNALS_TEXT
    assert cards.v21_reply(None, [word], NOW) == manual.SIGNALS_TEXT
    assert cards.v21_reply(None, [word], NOW, running=False) == manual.SIGNALS_TEXT


def test_the_reading_still_answers_everything_else(snapshot):
    """The other arm: with the new words in, the board is still the board and
    a market is still a market."""
    board = cards.v21_reply(snapshot, [], NOW)
    assert board == cards.render_board(snapshot, NOW) and board != manual.HELP_TEXT
    assert cards.v21_reply(snapshot, ["btc"], NOW) == cards.render_symbol_card(
        snapshot, "BTCUSDT", NOW)
    assert cards.v21_reply(snapshot, ["recipe"], NOW) == cards.render_recipe()
    assert cards.v21_reply(None, [], NOW).startswith("\u23f3 <b>No v2.1 reading yet.</b>")
    # A second word is still the usage line, not the manual.
    for arguments in (["help", "btc"], ["signals", "legend"], ["btc", "help"]):
        assert cards.v21_reply(snapshot, arguments, NOW).startswith("Use <code>/v21</code>")


def test_the_board_is_not_asked_for_by_a_manual_word():
    """``asks_for_board`` decides the Open buttons and the 90m banner."""
    for word in (*HELP_WORDS, *SIGNALS_WORDS):
        assert cards.asks_for_board([word]) is False


def test_no_market_is_shadowed_by_a_manual_word():
    """The four words are answered before a market is looked up."""
    for word in ("help", "manual", "signals", "legend"):
        assert cards.resolve_symbol(word) is None, word


# --- the doors the manual names -------------------------------------------------------


def named_doors() -> list[str]:
    """The commands of the manual's "What you can call" list, in order."""
    doors: list[str] = []
    for line in visible(manual.HELP_TEXT).split("\n"):
        if not line.startswith("\u2022 /v21"):
            continue
        head, dash, rest = line[2:].partition(" \u2014 ")
        assert dash, line
        doors.append(head)
        doors.extend(re.findall(r"/v21(?: [0-9A-Za-z]+)+", rest))
    return doors


def test_every_command_the_manual_names_is_one_that_answers(snapshot):
    """A card that names a door claims it works."""
    doors = named_doors()
    assert doors == ["/v21", "/v21 BTC", "/v21 recipe", "/v21 90m", "/v21 90m BTC",
                     "/v21 90m recipe", "/v21 help", "/v21 signals"]
    for door in doors:
        words = door.split()[1:]
        if words[:1] == ["90m"]:
            # The command hands the words after ``90m`` to the 90m view
            # (driven through the handler in tests/test_v21_90m_telegram.py).
            assert cards_90m.parse_ask(words[1:])[0] != cards_90m.ASK_USAGE, door
            continue
        answer = cards.v21_reply(snapshot, words, NOW)
        assert not answer.startswith("Use <code>") and "does not read" not in answer, door


# --- the numbers the manual repeats ---------------------------------------------------


def coins_after(text: str, lead: str) -> list[str]:
    """The upper-case names in the sentence that starts with ``lead``."""
    start = text.index(lead) + len(lead)
    return re.findall(r"\b[A-Z]{2,5}\b", text[start:text.index(".", start)])


def test_the_coins_the_manual_names_are_the_recipes_markets():
    text = visible(manual.HELP_TEXT)
    live = coins_after(text, "Coins. 11 live:")
    probation = coins_after(text, "Probation (paper only):")
    assert len(live) == 11 and len(probation) == 7
    assert not set(live) & set(probation)
    assert sorted(live + probation) == sorted(recipe.base_asset(s) for s in recipe.CRYPTO_SYMBOLS)
    assert f"The {len(recipe.NON_CRYPTO_SYMBOLS)} non-crypto markets are close-only." in text
    assert "in these 7 coins" in text


def test_the_figures_the_manual_repeats_are_the_recipes():
    """One reading per quantity: where the manual states a number a recipe
    also holds, a changed recipe fails here."""
    text = visible(manual.HELP_TEXT)
    legend = visible(manual.SIGNALS_TEXT)
    facts = recipe.describe_recipe()
    labels_90m = recipe_90m.describe_recipe()["labels"]
    minutes = facts["stale_flip_max_age_minutes"]
    assert minutes == recipe_90m.STALE_FLIP_MAX_AGE_MINUTES
    assert f"A flip older than {minutes} minutes cannot open a trade." in text
    assert f"the {minutes}-minute window after a flip" in legend
    assert f"every {facts['check_minutes']} minutes" in text
    assert f"a {recipe_90m.BAR_MINUTES}-minute trend signal" in text

    # The take-profit: the manual's text is pinned by hash, so this is what
    # holds the one multiple of each recipe to the figure the manual states.
    live_tp = format(recipe.TP_ATR_MULT.normalize(), "f")
    assert live_tp == facts["labels"]["tp_atr"] == labels_90m["tp_atr"]
    assert recipe.TP_ATR_MULT == recipe_90m.TP_ATR_MULT
    percent = facts["labels"]["tp_percent"]
    assert percent == labels_90m["tp_percent"] == "50"
    assert f"a limit take-profit for {percent}% of the position at {live_tp}\u00d7 ATR" in text
    assert f"TP: post-only limit for {percent}% at {live_tp}\u00d7 ATR" in legend

    stop = facts["labels"]["stop_atr"]
    assert stop == labels_90m["stop_atr"]
    assert f"initial stop at {stop}\u00d7 ATR" in text
    assert f"Initial SL: {stop}\u00d7 ATR" in legend
    trend = facts["trend"]
    assert f"EMA{trend['ema_fast']} compared with EMA{trend['ema_slow']}" in legend
    assert f"\u00d7{trend['with_trend']} / \u00d7{trend['against_trend']}" in legend


def test_the_words_the_legend_explains_are_the_words_the_board_prints(snapshot):
    legend = visible(manual.SIGNALS_TEXT)
    board = visible(cards.render_board(snapshot, NOW))
    for said in ("SHORT", "LONG", "trend up", "\u00d70.5", "\u00d71.0", "entry until "):
        assert said in board and said in legend, said
    card = visible(cards.render_symbol_card(snapshot, "BTCUSDT", NOW))
    assert "- Stop ref:" in card and "- Take-profit ref:" in card
    assert "Stop ref and Take-profit ref" in legend
    alert = visible(cards.flip_alert([flip_of(snapshot, "BTCUSDT", "long")], NOW)["body"])
    assert "v2.1 FLIP" in alert and "SHORT BTC from long" in alert
    assert "FLIP \u2014" in legend and "SHORT \u2026 from long" in legend
    btc = next(r for r in snapshot["rows"] if r["symbol"] == "BTCUSDT")
    btc["acted_side"] = "long"
    assert "waits for the next bar" in visible(cards.render_board(snapshot, NOW))
    assert "waits for the next bar" in legend
    btc["side"] = "flat"
    assert "\u26aa BTC not read" in visible(cards.render_board(snapshot, NOW))
    assert "\u26aa not read" in legend
    assert cards_90m.state_chip({}, cards_90m.STATE_HELD, {}) == "HELD \u00b7 chop gate"
    assert "HELD \u00b7 chop gate" in legend


# --- the words ------------------------------------------------------------------------


def test_the_manual_uses_none_of_the_words_no_v21_text_may_use():
    for name in ("help", "signals"):
        words = visible(TEXTS[name]()).lower()
        for word in MANUAL_FORBIDDEN_WORDS:
            assert not uses_word(words, word), (name, word)


def test_the_manuals_list_only_drops_what_describing_live_needs():
    """The manual's list is the cards' list without the order-ticket words,
    and the manual does use some of those: that is why it has its own."""
    assert set(MANUAL_FORBIDDEN_WORDS) < set(FORBIDDEN_WORDS)
    dropped = set(FORBIDDEN_WORDS) - set(MANUAL_FORBIDDEN_WORDS)
    assert dropped == {"qty", "quantity", "leverage", "notional", "margin", "size", "sized",
                       "equity"}
    words = visible(manual.HELP_TEXT).lower()
    assert uses_word(words, "leverage") and uses_word(words, "margin")
    assert uses_word(visible(manual.SIGNALS_TEXT).lower(), "margin")


def test_the_word_check_finds_a_word_that_is_there():
    """Both arms: the check that passes above fails on a planted word."""
    for word in MANUAL_FORBIDDEN_WORDS:
        planted = f"{visible(manual.HELP_TEXT)}\nthis is {word} here".lower()
        assert uses_word(planted, word), word
    assert not uses_word("unsafe margins rebalanced", "safe")
    assert not uses_word("unsafe margins rebalanced", "balance")
