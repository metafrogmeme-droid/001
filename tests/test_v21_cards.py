"""Telegram text drawn from the v2.1 snapshot: the board, one market, a flip.

The rows are real ones: the shaped market of ``test_v21_signal_rules`` read by
``read_row``, so a card is checked against what the signal code produces and
not against a row written by hand to suit it. Rows are edited only to reach a
state that market does not contain (a trend nobody could read, a flip that
could not be dated).

What is held:

* a row that was not read shows its reason and never a side or a price;
* a reading that is no longer current says so and offers no entry;
* the numbers a card prints about the recipe are the recipe's, read when the
  card is drawn;
* every card says it places nothing, and names only doors that answer;
* the flip alert's title, which reaches a public feed, names markets and
  never a side.
"""
from __future__ import annotations

import html
import re
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from bot.core.v21 import cards, recipe
from bot.core.v21.snapshot import FRESH_FOR_MS, build_snapshot, unread_row
from bot.formatters.price_text import fmt_price
from tests.test_v21_signal_rules import CRASH, T_CRASH, UPTREND, plain
from tests.test_v21_snapshot_and_flips import row_at

MIN = recipe.MINUTE_MS
NOW = T_CRASH + 15_000
#: A market that kept climbing through the candle on which BTC crashed.
CALM = [*UPTREND, round(UPTREND[-1] + 0.02, 2)]

#: Words a signal card has no business using. The first two are the owner's
#: rule; the rest would make a card an order ticket or a check verdict.
FORBIDDEN_WORDS = (
    "safe", "scam", "qty", "quantity", "leverage", "notional", "margin", "size", "sized",
    "balance", "equity", "pnl", "blocked by", "allowed:", "needs your ok",
)


def visible(text: str) -> str:
    """What Telegram shows and counts: the text with its tags parsed away."""
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def uses_word(lowered: str, word: str) -> bool:
    """Whether ``lowered`` (lower-case, visible text) says ``word`` as a word:
    "unsafe" does not say "safe"."""
    return re.search(rf"(?<![a-z]){re.escape(word)}(?![a-z])", lowered) is not None


def clock(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).strftime("%H:%M UTC")


def line_of(text: str, name: str) -> str:
    """The one line of a card that names ``name`` in bold."""
    hits = [line for line in text.split("\n") if f"<b>{name}</b>" in line]
    assert len(hits) == 1, (name, hits)
    return hits[0]


def field(text: str, label: str) -> str:
    """The one line of a card that starts with ``- label:``."""
    hits = [line for line in text.split("\n") if line.startswith(f"- {label}:")]
    assert len(hits) == 1, (label, hits)
    return hits[0]


@pytest.fixture
def small_universe(monkeypatch):
    monkeypatch.setattr(recipe, "CRYPTO_SYMBOLS", ("BTCUSDT", "ETHUSDT", "SOLUSDT"))
    monkeypatch.setattr(recipe, "NON_CRYPTO_SYMBOLS", ("XAUUSDT", "NVDAUSDT"))


@pytest.fixture
def snapshot(small_universe) -> dict:
    """BTC flipped short on the newest 15m close, against a rising 4h trend.
    ETH is long with the trend. SOL and NVDA were not read. XAU is long."""
    rows = [
        row_at("BTCUSDT", CRASH, NOW),
        row_at("ETHUSDT", CALM, NOW),
        unread_row("SOLUSDT", "read_failed", "TimeoutError"),
        row_at("XAUUSDT", CALM, NOW),
        unread_row("NVDAUSDT", "stale_data"),
    ]
    rows[0]["acted_side"] = "short"
    rows[1]["acted_side"] = "long"
    rows[3]["acted_side"] = "long"
    return build_snapshot(rows, NOW)


def row_of(snapshot: dict, symbol: str) -> dict:
    return next(r for r in snapshot["rows"] if r["symbol"] == symbol)


def test_the_fixture_holds_the_states_the_cards_are_asked_about(snapshot):
    btc, eth, xau = (row_of(snapshot, s) for s in ("BTCUSDT", "ETHUSDT", "XAUUSDT"))
    assert (btc["side"], btc["trend"], btc["trend_multiplier"]) == ("short", "long", "0.5")
    assert btc["entry_open_until_ms"] == T_CRASH + 30 * MIN
    assert (eth["side"], eth["trend"], eth["trend_multiplier"]) == ("long", "long", "1.0")
    assert eth["flip_age_floor"] is True
    assert (xau["tier"], xau["entry_rule"]) == ("non_crypto", "non_crypto_close_only")
    assert snapshot["as_of_ms"] == T_CRASH
    assert snapshot["counts"] == {"symbols": 5, "read": 3, "unread": 2}


# --- the board ------------------------------------------------------------------


def test_the_board_lists_every_symbol_once_in_the_recipes_order(snapshot):
    text = cards.render_board(snapshot, NOW)
    order = [text.index(f"<b>{base}</b>") for base in ("BTC", "ETH", "SOL", "XAU", "NVDA")]
    assert order == sorted(order)
    for base in ("BTC", "ETH", "SOL", "XAU", "NVDA"):
        assert text.count(f"<b>{base}</b>") == 1
    assert text.index("<b>Crypto</b>") < order[0] < text.index("<b>Non-crypto</b>") < order[3]
    assert f"15m close {clock(T_CRASH)}" in text.split("\n")[0]


def test_a_read_row_shows_its_side_its_close_its_trend_and_its_multiplier(snapshot):
    text = cards.render_board(snapshot, NOW)
    btc = line_of(text, "BTC")
    assert "SHORT" in btc and "LONG" not in btc
    assert f"<code>{fmt_price(row_of(snapshot, 'BTCUSDT')['close'])}</code>" in btc
    assert "trend up" in btc and "×0.5" in btc
    eth = line_of(text, "ETH")
    assert "LONG" in eth and "SHORT" not in eth
    assert "trend up" in eth and "×1.0" in eth


def test_a_non_crypto_row_shows_no_multiplier_and_is_headed_close_only(snapshot):
    text = cards.render_board(snapshot, NOW)
    xau = line_of(text, "XAU")
    assert "LONG" in xau and "trend up" in xau
    assert "×" not in xau and "entry" not in xau
    head = next(line for line in text.split("\n") if line.startswith("<b>Non-crypto</b>"))
    assert head == "<b>Non-crypto</b> · closed 120m bars, close-only"


@pytest.mark.parametrize("reason, detail, said", [
    ("stale_data", None, "its newest closed candle is missing"),
    ("insufficient_history", None, "not enough history for the signal"),
    ("no_signal", None, "the UT Bot has no side on these bars"),
    ("not_read", None, "it was not in this reading"),
    ("read_failed", "NetworkError", "the candles could not be read (NetworkError)"),
    ("read_failed", None, "the candles could not be read"),
    ("a_reason_added_later", None, "no reason on record"),
])
def test_a_row_that_was_not_read_says_why_and_shows_no_side_or_price(
        small_universe, reason, detail, said):
    rows = [unread_row("BTCUSDT", reason, detail), row_at("ETHUSDT", CALM, NOW)]
    snapshot = build_snapshot(rows, NOW)
    for text in (cards.render_board(snapshot, NOW),
                 cards.render_symbol_card(snapshot, "BTCUSDT", NOW)):
        if "<b>Crypto</b>" in text:
            said_line = line_of(text, "BTC")
        else:
            said_line = "\n".join(text.split("\n")[2:4])
        assert said in said_line
        for claim in ("LONG", "SHORT", "\U0001f7e2", "\U0001f534", "$", "×", "entry"):
            assert claim not in said_line, (claim, said_line)
        assert "⚪" in said_line, "a muted mark, not a side's colour"


def test_what_went_wrong_is_escaped_before_it_is_shown(small_universe):
    snapshot = build_snapshot([unread_row("BTCUSDT", "read_failed", "<b>Boom</b>&")], NOW)
    text = cards.render_symbol_card(snapshot, "BTCUSDT", NOW)
    assert "&lt;b&gt;Boom&lt;/b&gt;&amp;" in text and "<b>Boom</b>" not in text


def test_a_row_without_a_side_it_knows_is_drawn_as_not_read(snapshot):
    """A read row whose side is neither long nor short is not a side."""
    row_of(snapshot, "ETHUSDT")["side"] = "flat"

    assert line_of(cards.render_board(snapshot, NOW), "ETH") == (
        "⚪ <b>ETH</b> not read: no reason on record")
    card = cards.render_symbol_card(snapshot, "ETHUSDT", NOW)
    assert "⚪ Not read: no reason on record." in card.split("\n")
    assert "- Side:" not in card and "LONG" not in card and "SHORT" not in card
    assert "$" not in card, "no price is shown for a market with no side"


def test_the_board_counts_what_was_read_and_names_what_was_not(snapshot):
    text = cards.render_board(snapshot, NOW)
    assert "Read 3 of 5. Not read: SOL, NVDA." in text.split("\n")
    for row in snapshot["rows"]:
        if row["state"] != "read":
            row.update(row_at(row["symbol"], CALM, NOW))
            row.pop("reason", None)
            row.pop("detail", None)
    assert "Read 5 of 5." in cards.render_board(snapshot, NOW).split("\n")


def test_a_flip_is_offered_as_an_entry_up_to_its_deadline_and_not_after(snapshot):
    deadline = T_CRASH + 30 * MIN
    fresh_until = snapshot["fresh_until_ms"]
    assert fresh_until < deadline, "the reading goes stale before the window closes"
    hint = f"entry until {clock(deadline)}"
    assert hint in line_of(cards.render_board(snapshot, NOW), "BTC")
    assert hint in line_of(cards.render_board(snapshot, fresh_until), "BTC")
    # ETH has been long for hours: no entry is offered on it.
    assert "entry" not in line_of(cards.render_board(snapshot, NOW), "ETH")

    # The same row on a reading that is still current, past the deadline.
    snapshot["fresh_until_ms"] = deadline + 5 * MIN
    assert hint in line_of(cards.render_board(snapshot, deadline), "BTC")
    assert "entry" not in line_of(cards.render_board(snapshot, deadline + 1), "BTC")


def test_a_reading_that_is_no_longer_current_says_so_and_offers_no_entry(snapshot):
    fresh_until = snapshot["fresh_until_ms"]
    assert fresh_until == T_CRASH + FRESH_FOR_MS
    banner = "⚠️ <b>Not current.</b>"
    for render in (lambda t: cards.render_board(snapshot, t),
                   lambda t: cards.render_symbol_card(snapshot, "BTCUSDT", t)):
        assert banner not in render(fresh_until)
        late = render(fresh_until + 1)
        assert late.split("\n")[1].startswith(banner)
        assert "2 Dec" in late.split("\n")[1] and clock(T_CRASH) in late.split("\n")[1]
        assert "entry until" not in late and "open until" not in late
    assert field(cards.render_symbol_card(snapshot, "BTCUSDT", fresh_until + 1), "Entry") == (
        "- Entry: not offered on a reading that is not current.")


def test_a_snapshot_with_no_deadline_on_it_is_not_taken_for_current(snapshot):
    """Absent is not fresh."""
    for value in (None, "soon", True):
        snapshot["fresh_until_ms"] = value
        assert "<b>Not current.</b>" in cards.render_board(snapshot, NOW)


def test_a_change_live_has_not_acted_on_is_said_to_wait_for_the_next_bar(snapshot):
    btc = row_of(snapshot, "BTCUSDT")
    btc["acted_side"] = "long"
    line = line_of(cards.render_board(snapshot, NOW), "BTC")
    assert line.endswith("waits for the next bar") and "entry" not in line
    card = cards.render_symbol_card(snapshot, "BTCUSDT", NOW)
    assert field(card, "Acted side") == (
        "- Acted side: \U0001f7e2 LONG. Live acts on one flip per 4h bar: this change waits "
        "for the next bar.")

    # Acted on, or not recorded at all: nothing is said to wait.
    for acted in ("short", None):
        btc["acted_side"] = acted
        assert "waits" not in cards.render_board(snapshot, NOW)
        assert "Acted side" not in cards.render_symbol_card(snapshot, "BTCUSDT", NOW)


def long_price_snapshot() -> dict:
    """Every symbol of the real recipe read, with the longest lines a row gives."""
    template = row_at("BTCUSDT", CRASH, NOW)
    rows = []
    for symbol in recipe.universe():
        row = dict(template, symbol=symbol, base=recipe.base_asset(symbol),
                   tier=recipe.rule_for(symbol).tier, close="123456.789012",
                   acted_side="short")
        if row["tier"] != recipe.TIER_CRYPTO:
            row.update(entry_rule="non_crypto_close_only", entry_open_until_ms=None,
                       flip_first_close_ms=None)
        rows.append(row)
    return build_snapshot(rows, NOW)


def test_the_board_of_the_whole_recipe_fits_one_telegram_message():
    snapshot = long_price_snapshot()
    text = cards.render_board(snapshot, NOW)
    assert text.count("entry until") == len(recipe.CRYPTO_SYMBOLS)
    assert len(visible(text)) < 4096, len(visible(text))
    stale = cards.render_board(snapshot, NOW + 10 * 60 * MIN)
    assert len(visible(stale)) < 4096


# --- one market -------------------------------------------------------------------


def test_one_market_card_prints_the_row(snapshot):
    btc = row_of(snapshot, "BTCUSDT")
    card = cards.render_symbol_card(snapshot, "BTCUSDT", NOW)
    assert card.split("\n")[0] == "\U0001f4e1 <b>v2.1 · BTC</b> · crypto"
    assert field(card, "Side") == "- Side: \U0001f534 SHORT · the bar before: long"
    assert field(card, "Read") == (
        f"- Read: 15m close {clock(T_CRASH)}, on 4h bars, the bar still forming included")
    assert field(card, "Signal close") == f"- Signal close: <code>{fmt_price(btc['close'])}</code>"
    assert field(card, "ATR(14)") == (
        f"- ATR(14): <code>{fmt_price(btc['atr'])}</code> "
        f"(<code>{float(btc['atr_pct']):.2f}%</code> of the close)")
    assert field(card, "UT trail") == f"- UT trail: <code>{fmt_price(btc['ut_trail'])}</code>"
    assert field(card, "4h trend") == (
        "- 4h trend: up · multiplier <code>0.5</code> (against the trend)")
    assert field(card, "Stop ref") == (
        f"- Stop ref: <code>{fmt_price(btc['stop_ref'])}</code> (3 ATR, on the mark price)")
    assert field(card, "Take-profit ref") == (
        f"- Take-profit ref: <code>{fmt_price(btc['take_profit_ref'])}</code> "
        f"({plain(recipe.TP_ATR_MULT)} ATR, 50% of the position, post-only)")
    # The level beside the words is that many ATR from the signal's close.
    reach = abs(Decimal(btc["take_profit_ref"]) - Decimal(btc["close"]))
    assert abs(reach - recipe.TP_ATR_MULT * Decimal(btc["atr"])) < Decimal("1e-8")
    assert field(card, "Entry") == (
        f"- Entry: open until {clock(T_CRASH + 30 * MIN)} "
        "(30 minutes from the first 15m close of this side).")
    assert cards.REFERENCE_LEVELS in card.split("\n")


def test_the_numbers_a_card_prints_about_the_recipe_are_read_when_it_is_drawn(
        small_universe, monkeypatch):
    """A card that wrote "5 ATR" itself would go on saying it after the recipe
    changed. These are changed after import and before the snapshot is made."""
    monkeypatch.setattr(recipe, "STOP_ATR_MULT", Decimal("2.0"))
    was = plain(recipe.TP_ATR_MULT)
    monkeypatch.setattr(recipe, "TP_ATR_MULT", Decimal("7.0"))
    monkeypatch.setattr(recipe, "TP_FRACTION", Decimal("0.25"))
    monkeypatch.setattr(recipe, "STALE_FLIP_MAX_AGE_MINUTES", 45)
    monkeypatch.setattr(recipe, "ATR_PERIOD", 14)
    snapshot = build_snapshot([row_at("BTCUSDT", CRASH, NOW)], NOW)
    card = cards.render_symbol_card(snapshot, "BTCUSDT", NOW)
    assert "(2 ATR, on the mark price)" in field(card, "Stop ref")
    assert "(7 ATR, 25% of the position, post-only)" in field(card, "Take-profit ref")
    assert "45 minutes from the first 15m close" in field(card, "Entry")
    assert f"open until {clock(T_CRASH + 45 * MIN)}" in field(card, "Entry")
    for stale in ("(3 ATR", f"({was} ATR", "50%", "30 minutes"):
        assert stale not in card, stale
    recipe_text = cards.render_recipe()
    assert "2 ATR" in recipe_text and "45 minutes" in recipe_text
    # The recipe card states the same multiple the symbol card draws.
    assert "25% of the position, 7 ATR" in recipe_text
    for stale in ("3 ATR", f"{was} ATR", "50%", "30 minutes"):
        assert stale not in recipe_text, stale


def test_the_trend_line_says_with_against_or_unread(snapshot):
    eth = cards.render_symbol_card(snapshot, "ETHUSDT", NOW)
    assert field(eth, "4h trend") == (
        "- 4h trend: up · multiplier <code>1.0</code> (with the trend)")
    row = row_of(snapshot, "ETHUSDT")
    row.update(trend="short", trend_multiplier="0.5")
    assert field(cards.render_symbol_card(snapshot, "ETHUSDT", NOW), "4h trend") == (
        "- 4h trend: down · multiplier <code>0.5</code> (against the trend)")
    row.update(trend=None)
    unread = cards.render_symbol_card(snapshot, "ETHUSDT", NOW)
    assert field(unread, "4h trend") == (
        "- 4h trend: unread · multiplier <code>0.5</code> "
        "(no readable trend, counted as against it)")
    assert "trend unread" in line_of(cards.render_board(snapshot, NOW), "ETH")


def test_the_entry_line_says_each_state_in_its_own_words(snapshot):
    eth_first = row_of(snapshot, "ETHUSDT")["flip_first_close_ms"]
    eth = cards.render_symbol_card(snapshot, "ETHUSDT", NOW)
    at = datetime.fromtimestamp(eth_first / 1000, UTC)
    assert field(eth, "Entry") == (
        "- Entry: closed. A flip older than 30 minutes is close-only. This side has shown "
        f"since {at.day} {at.strftime('%b %H:%M UTC')} or earlier.")

    btc = row_of(snapshot, "BTCUSDT")
    snapshot["fresh_until_ms"] = NOW + 10 * 60 * MIN
    past = cards.render_symbol_card(snapshot, "BTCUSDT", T_CRASH + 30 * MIN + 1)
    crash = datetime.fromtimestamp(T_CRASH / 1000, UTC)
    assert field(past, "Entry") == (
        "- Entry: closed. A flip older than 30 minutes is close-only. This side has shown "
        f"since {crash.day} {crash.strftime('%b %H:%M UTC')}.")

    btc.update(entry_rule="age_unknown", entry_open_until_ms=None, flip_first_close_ms=None)
    assert field(cards.render_symbol_card(snapshot, "BTCUSDT", NOW), "Entry") == (
        "- Entry: the flip could not be dated. Live does not hold an open back for that.")

    btc.update(entry_rule="a_rule_added_later")
    assert field(cards.render_symbol_card(snapshot, "BTCUSDT", NOW), "Entry") == (
        "- Entry: not on record.")


def test_a_non_crypto_card_offers_no_entry_and_no_levels(snapshot):
    card = cards.render_symbol_card(snapshot, "XAUUSDT", NOW)
    assert card.split("\n")[0] == "\U0001f4e1 <b>v2.1 · XAU</b> · non-crypto"
    assert field(card, "Read") == f"- Read: 15m close {clock(T_CRASH)}, on closed 120m bars"
    assert field(card, "4h trend") == "- 4h trend: up"
    assert field(card, "Entry") == (
        "- Entry: none. Non-crypto is close-only, so no multiplier, stop or take-profit "
        "applies.")
    for absent in ("Stop ref", "Take-profit ref", "multiplier <code>", cards.REFERENCE_LEVELS):
        assert absent not in card, absent


def test_a_level_that_is_not_a_price_prints_a_dash_not_a_zero(snapshot):
    row_of(snapshot, "BTCUSDT").update(stop_ref=None, take_profit_ref=None)
    card = cards.render_symbol_card(snapshot, "BTCUSDT", NOW)
    assert field(card, "Stop ref").startswith("- Stop ref: <code>—</code>")
    assert field(card, "Take-profit ref").startswith("- Take-profit ref: <code>—</code>")
    assert "$" not in field(card, "Stop ref") + field(card, "Take-profit ref")


def test_a_percent_that_is_not_a_number_prints_a_dash(snapshot):
    row = row_of(snapshot, "BTCUSDT")
    for bad in ("", "n/a", None, "NaN"):
        row["atr_pct"] = bad
        line = field(cards.render_symbol_card(snapshot, "BTCUSDT", NOW), "ATR(14)")
        assert "(<code>—</code> of the close)" in line, (bad, line)


# --- what /v21 answers ------------------------------------------------------------


@pytest.mark.parametrize("typed", ["btc", "BTC", "BTCUSDT", "btc/usdt", "BTC/USDT:USDT",
                                   "$btc", " btc ", "BTC-USDT"])
def test_a_market_is_found_however_it_is_typed(snapshot, typed):
    assert cards.resolve_symbol(typed) == "BTCUSDT"
    assert cards.v21_reply(snapshot, [typed], NOW) == cards.render_symbol_card(
        snapshot, "BTCUSDT", NOW)


@pytest.mark.parametrize("typed", ["doge", "USDT", "", "BT", "BTCUSD", "/", "<b>x</b>"])
def test_a_market_the_recipe_does_not_read_is_not_found(small_universe, typed):
    assert cards.resolve_symbol(typed) is None


def test_no_argument_is_the_board_and_recipe_is_the_rules(snapshot):
    assert cards.v21_reply(snapshot, [], NOW) == cards.render_board(snapshot, NOW)
    assert cards.v21_reply(snapshot, ["", " "], NOW) == cards.render_board(snapshot, NOW)
    for word in ("recipe", "RECIPE", "rules"):
        assert cards.v21_reply(snapshot, [word], NOW) == cards.render_recipe()
    # The rules need no reading.
    assert cards.v21_reply(None, ["recipe"], NOW) == cards.render_recipe()


def test_the_recipe_text_is_every_line_of_the_recipe_and_its_markets(small_universe):
    text = cards.render_recipe()
    facts = recipe.describe_recipe()
    for line in facts["lines"]:
        assert f"• {html.escape(line)}" in text.split("\n")
    assert "Crypto (3): BTC, ETH, SOL" in text.split("\n")
    assert "Non-crypto (2): XAU, NVDA" in text.split("\n")


def test_with_no_reading_yet_the_reply_says_so_and_draws_no_board(small_universe):
    for arguments in ([], ["btc"]):
        text = cards.v21_reply(None, arguments, NOW)
        assert text.startswith("⏳ <b>No v2.1 reading yet.</b>")
        for claim in ("LONG", "SHORT", "$", "Read "):
            assert claim not in text


def test_where_no_feed_runs_the_reply_does_not_promise_a_reading(small_universe):
    """ "None yet" says one is on its way. Where nothing reads, none is."""
    for arguments in ([], ["btc"]):
        text = cards.v21_reply(None, arguments, NOW, running=False)
        assert text.startswith("⚪ <b>The v2.1 feed is not running here.</b>")
        assert "none is on its way" in text
        for claim in ("LONG", "SHORT", "$", "Read ", "Try again", "yet"):
            assert claim not in text


def test_a_feed_that_is_not_running_still_shows_what_needs_no_reading(snapshot):
    assert cards.v21_reply(None, ["recipe"], NOW, running=False) == cards.render_recipe()
    assert cards.v21_reply(None, ["doge"], NOW, running=False).startswith("v2.1 does not read")
    assert cards.v21_reply(snapshot, [], NOW, running=False) == cards.render_board(snapshot, NOW)


def test_a_market_the_recipe_does_not_read_is_said_to_be_that(snapshot):
    text = cards.v21_reply(snapshot, ["<b>doge</b>"], NOW)
    assert text.split("\n")[0] == "v2.1 does not read <code>&lt;b&gt;doge&lt;/b&gt;</code>."
    assert text.split("\n")[1] == "It reads: BTC, ETH, SOL, XAU, NVDA."
    # Asked before any reading, the answer is the same: the list needs none.
    assert cards.v21_reply(None, ["doge"], NOW).split("\n")[1] == (
        "It reads: BTC, ETH, SOL, XAU, NVDA.")
    long_word = "x" * 500
    assert len(cards.v21_reply(snapshot, [long_word], NOW)) < 200


def test_two_words_get_the_usage_line(snapshot):
    assert cards.v21_reply(snapshot, ["btc", "eth"], NOW) == (
        "Use <code>/v21</code>, <code>/v21 BTC</code>, <code>/v21 recipe</code> or "
        "<code>/v21 help</code>.")


# --- the flip alert ---------------------------------------------------------------


def flip_of(snapshot: dict, symbol: str, from_side: str, as_of_ms: int | None = None) -> dict:
    row = row_of(snapshot, symbol)
    return {
        "symbol": symbol, "base": row["base"], "tier": row["tier"],
        "from_side": from_side, "side": row["side"], "bar_ts": row["bar_ts"],
        "as_of_ms": snapshot["as_of_ms"] if as_of_ms is None else as_of_ms,
        "row": dict(row),
    }


def test_no_flip_is_no_alert(snapshot):
    assert cards.flip_alert([], NOW) is None


def test_a_non_crypto_flip_is_not_announced(snapshot):
    """Non-crypto never opens. Its side is on the board."""
    assert cards.flip_alert([flip_of(snapshot, "XAUUSDT", "short")], NOW) is None
    both = cards.flip_alert(
        [flip_of(snapshot, "XAUUSDT", "short"), flip_of(snapshot, "BTCUSDT", "long")], NOW)
    assert both["title"] == "v2.1 flip: BTC"
    assert "XAU" not in both["body"]


def test_one_flip_is_drawn_with_its_levels_and_its_window(snapshot):
    btc = row_of(snapshot, "BTCUSDT")
    alert = cards.flip_alert([flip_of(snapshot, "BTCUSDT", "long")], NOW)
    assert set(alert) == {"title", "body", "key"}
    lines = alert["body"].split("\n")
    assert lines[0] == f"\U0001f514 <b>v2.1 FLIP</b> · 15m close {clock(T_CRASH)}"
    assert lines[2] == (
        f"\U0001f534 SHORT <b>BTC</b> from long · <code>{fmt_price(btc['close'])}</code>")
    assert lines[3] == "   4h trend up · multiplier 0.5"
    assert lines[4] == (
        f"   Stop ref <code>{fmt_price(btc['stop_ref'])}</code> · "
        f"take-profit ref <code>{fmt_price(btc['take_profit_ref'])}</code>")
    assert lines[5] == f"   Entry until {clock(T_CRASH + 30 * MIN)}"
    assert cards.REFERENCE_LEVELS in lines
    assert lines[-1] == cards.PLACES_NOTHING


def test_the_window_on_an_alert_is_read_against_the_clock_it_is_drawn_at(snapshot):
    """A change live acted on one bar late is read now while its side first
    showed long before: recent news, and close-only."""
    deadline = T_CRASH + 30 * MIN
    held_back = flip_of(snapshot, "BTCUSDT", "long", as_of_ms=deadline)
    at_deadline = cards.flip_alert([held_back], deadline)["body"].split("\n")
    assert f"   Entry until {clock(deadline)}" in at_deadline
    after = cards.flip_alert([held_back], deadline + 1)["body"].split("\n")
    assert "   Close-only (this side first showed more than 30 minutes ago)" in after
    assert not [line for line in after if "ntry until" in line]

    held_back["row"].update(entry_rule="age_unknown", entry_open_until_ms=None)
    assert "   Flip not dated, live does not hold an open back for that" in (
        cards.flip_alert([held_back], deadline + 1)["body"].split("\n"))
    held_back["row"].update(entry_rule="a_rule_added_later")
    assert "   Close-only" in cards.flip_alert([held_back], deadline + 1)["body"].split("\n")


def test_the_title_names_markets_and_never_a_side(snapshot):
    """The title is what the public feed is handed."""
    flips = [flip_of(snapshot, "BTCUSDT", "long"), flip_of(snapshot, "ETHUSDT", "short")]
    alert = cards.flip_alert(flips, NOW)
    assert alert["title"] == "v2.1 flip: BTC, ETH"
    many = [dict(flips[0], base=f"M{i}", symbol=f"M{i}USDT") for i in range(5)]
    assert cards.flip_alert(many, NOW)["title"] == "v2.1 flips: 5 markets"
    four = cards.flip_alert(many[:4], NOW)["title"]
    assert four == "v2.1 flip: M0, M1, M2, M3"
    for title in (alert["title"], four, cards.flip_alert(many, NOW)["title"]):
        for word in ("long", "short", "LONG", "SHORT", "$", "\U0001f7e2", "\U0001f534"):
            assert word not in title, (word, title)


def test_each_batch_of_flips_has_its_own_key(snapshot):
    one = cards.flip_alert([flip_of(snapshot, "BTCUSDT", "long")], NOW)
    two = cards.flip_alert([flip_of(snapshot, "BTCUSDT", "long"),
                            flip_of(snapshot, "ETHUSDT", "short")], NOW)
    later = cards.flip_alert([flip_of(snapshot, "BTCUSDT", "long", T_CRASH + 15 * MIN)],
                             NOW + 15 * MIN)
    assert one["key"] == f"v21_flip_{T_CRASH}_BTC"
    assert len({one["key"], two["key"], later["key"]}) == 3


def test_many_flips_at_once_are_one_line_each_and_fit_one_message(snapshot):
    template = flip_of(snapshot, "BTCUSDT", "long")
    template["row"]["close"] = "123456.789012"
    flips = [dict(template, base=recipe.base_asset(s), symbol=s) for s in (
        "SOLUSDT", "ETHUSDT", "AVAXUSDT", "BNBUSDT", "NEARUSDT", "BTCUSDT", "SUIUSDT",
        "ENAUSDT", "HYPEUSDT", "ZECUSDT", "ONDOUSDT", "ARBUSDT", "ADAUSDT", "APTUSDT",
        "WIFUSDT", "UNIUSDT", "LINKUSDT", "DOTUSDT")]
    assert len(flips) == 18

    detailed = cards.flip_alert(flips[:cards.DETAILED_FLIPS], NOW)["body"]
    assert detailed.count("Stop ref") == cards.DETAILED_FLIPS

    body = cards.flip_alert(flips, NOW)["body"]
    assert "Stop ref" not in body, "past the limit a flip is one line"
    for flip in flips:
        line = line_of(body, flip["base"])
        assert "from long" in line and "×0.5" in line
        assert f"entry until {clock(T_CRASH + 30 * MIN)}" in line
    assert len(visible(body)) < 4096, len(visible(body))
    one_more = cards.flip_alert(flips[:cards.DETAILED_FLIPS + 1], NOW)["body"]
    assert "Stop ref" not in one_more


def test_a_flip_announced_after_its_window_is_named_and_not_drawn(snapshot):
    """Its levels and its window stopped being news; that it happened is not
    hidden."""
    limit = 30 * MIN
    on_time = flip_of(snapshot, "BTCUSDT", "long")
    assert "Announced late" not in cards.flip_alert([on_time], T_CRASH + limit)["body"]

    alert = cards.flip_alert([on_time], T_CRASH + limit + 1)
    lines = alert["body"].split("\n")
    assert f"Announced late, read more than 30 minutes ago: BTC to short at {clock(T_CRASH)}." in lines
    assert "Stop ref" not in alert["body"] and cards.REFERENCE_LEVELS not in lines
    assert alert["title"] == "v2.1 flip: BTC"

    # A late one beside a timely one: the timely one is drawn, the late one named.
    newer = flip_of(snapshot, "ETHUSDT", "short", T_CRASH + 60 * MIN)
    mixed = cards.flip_alert([on_time, newer], T_CRASH + 60 * MIN + 15_000)["body"]
    assert mixed.split("\n")[0].endswith(f"15m close {clock(T_CRASH + 60 * MIN)}")
    assert "<b>ETH</b> from short" in mixed
    assert f"BTC to short at {clock(T_CRASH)}" in mixed
    assert "<b>BTC</b>" not in mixed


def test_a_timely_flip_from_an_earlier_close_says_which(snapshot):
    older = flip_of(snapshot, "BTCUSDT", "long")
    newer = flip_of(snapshot, "ETHUSDT", "short", T_CRASH + 15 * MIN)
    body = cards.flip_alert([older, newer], T_CRASH + 15 * MIN + 15_000)["body"]
    assert line_of(body, "BTC").endswith(f"· at {clock(T_CRASH)}")
    assert " at " not in line_of(body, "ETH")


def test_a_flip_with_a_side_nobody_knows_is_not_announced(snapshot):
    flip = flip_of(snapshot, "BTCUSDT", "long")
    assert cards.flip_alert([dict(flip, side="flat")], NOW) is None
    assert cards.flip_alert([dict(flip, from_side=None)], NOW) is None


# --- what every card says and does not say -----------------------------------------


def every_card(snapshot: dict) -> dict[str, str]:
    flips = [flip_of(snapshot, "BTCUSDT", "long"), flip_of(snapshot, "ETHUSDT", "short")]
    return {
        "board": cards.render_board(snapshot, NOW),
        "stale board": cards.render_board(snapshot, NOW + 60 * MIN),
        "btc": cards.render_symbol_card(snapshot, "BTCUSDT", NOW),
        "eth": cards.render_symbol_card(snapshot, "ETHUSDT", NOW),
        "xau": cards.render_symbol_card(snapshot, "XAUUSDT", NOW),
        "sol unread": cards.render_symbol_card(snapshot, "SOLUSDT", NOW),
        "recipe": cards.render_recipe(),
        "no reading": cards.v21_reply(None, [], NOW),
        "unknown": cards.v21_reply(snapshot, ["doge"], NOW),
        "usage": cards.v21_reply(snapshot, ["a", "b"], NOW),
        "flip": cards.flip_alert(flips, NOW)["body"],
        "late flip": cards.flip_alert(flips, NOW + 2 * 60 * MIN)["body"],
    }


def test_every_card_that_shows_a_market_says_it_places_nothing(snapshot):
    for name, text in every_card(snapshot).items():
        if name in ("no reading", "unknown", "usage"):
            continue
        assert text.split("\n")[-1] == cards.PLACES_NOTHING, name
        assert "no order is placed" in cards.PLACES_NOTHING


def test_no_card_uses_a_word_it_has_no_business_using(snapshot):
    for name, text in every_card(snapshot).items():
        words = visible(text).lower()
        for word in FORBIDDEN_WORDS:
            assert not uses_word(words, word), (name, word)


def test_every_command_a_card_names_is_one_v21_answers(snapshot):
    """A card that names a door claims it works."""
    named = set()
    for text in every_card(snapshot).values():
        named.update(re.findall(r"<code>(/[^<]+)</code>", text))
    assert named == {"/v21", "/v21 BTC", "/v21 recipe", "/v21 help"}
    assert re.findall(r"<code>(/[^<]+)</code>", cards.DOORS) == [
        "/v21", "/v21 BTC", "/v21 recipe", "/v21 help"]
    for door in named:
        arguments = door.split()[1:]
        answer = cards.v21_reply(snapshot, arguments, NOW)
        assert not answer.startswith("Use <code>") and "does not read" not in answer, door


def test_every_card_fits_one_telegram_message(snapshot):
    for name, text in every_card(snapshot).items():
        assert len(visible(text)) < 4096, name
        # Tags are balanced: an unclosed one makes Telegram refuse the message.
        for tag in ("b", "i", "code"):
            assert text.count(f"<{tag}>") == text.count(f"</{tag}>"), (name, tag)
