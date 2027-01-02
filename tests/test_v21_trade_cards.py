"""The cards of the admin v2.1 trading path: what the Telegram door shows.

Every card here is drawn from a result the real desk gave, against the
in-memory Bitget the desk suite uses. What is pinned:

* a card states the desk's verdict sentence as it was handed over;
* a ticket carries exactly two buttons, OK and Cancel, bound to that ticket;
* a blocked ask draws no button at all;
* a position without a stop is said in those words, never softened;
* nothing that came from outside is drawn as markup;
* no card prints a key, and none says "safe" or "scam";
* the website prints the same words as plain text, with no button, and a
  ticket there says its OK is in Telegram.
"""
from __future__ import annotations

import html
import re

import pytest

from bot.claw_guard.verdicts import ALLOW_TEXT, BLOCK_PREFIX, CONFIRM_PREFIX
from bot.core.v21 import recipe
from bot.core.v21_trade import book, cards, desk, flags, flow, kill
from tests.test_v21_trade_desk import (
    ALICE,
    ALICE_KEYS,
    BOB,
    BOB_KEYS,
    DEMO_ENV,
    LIVE_ENV,
    PAPER_ENV,
    STRANGER,
    Telegram,
    World,
    _battery,
)
from tests.v21_trade_fakes import KEYS

TELEGRAM_MESSAGE = 4096
TELEGRAM_CALLBACK_BYTES = 64
_TAG = re.compile(r"<[^>]+>")


@pytest.fixture()
def demo(tmp_path):
    return World(tmp_path, env=DEMO_ENV, demo=True)


@pytest.fixture()
def paper(tmp_path):
    return World(tmp_path, env=PAPER_ENV)


def visible(text: str) -> str:
    """What a reader sees: the markup applied, the entities read."""
    return html.unescape(_TAG.sub("", text))


def lines(text: str) -> list[str]:
    return visible(text).split("\n")


# --- off ---------------------------------------------------------------------------------------


async def test_off_draws_one_line_and_no_button(tmp_path):
    w = World(tmp_path, env={}, demo=True)
    for answer in (await desk.propose_entry(w.desk, ALICE, "BTC"), desk.status(w.desk, ALICE),
                   await desk.confirm(w.desk, ALICE, "aaaaaaaa")):
        assert cards.render(answer) == (cards.OFF_TEXT, [])
    assert "off" in cards.OFF_TEXT


# --- the ticket --------------------------------------------------------------------------------


async def test_a_ticket_states_the_verdict_and_carries_its_own_two_buttons(demo):
    drawn = await desk.propose_entry(demo.desk, ALICE, "BTC")
    text, buttons = cards.render(drawn)
    ticket = drawn["ticket"]

    said = lines(text)
    assert said[0] == "v2.1 trade · DEMO"
    assert said[1] == drawn["verdict"]
    assert said[1].startswith(CONFIRM_PREFIX)
    assert buttons == [("✅ OK, place it", f"v21t:ok:{ticket['id']}"),
                       ("Cancel", f"v21t:no:{ticket['id']}")]
    assert f"Entry: post-only limit near {ticket['entry']}, one attempt" in said
    assert f"Stop: {ticket['stop']} on mark price (3 ATR)" in said
    assert (f"Take-profit: half at {ticket['take_profit']} "
            f"({recipe.TP_ATR_MULT.normalize()} ATR)") in said
    assert any(line.startswith(f"Size: {ticket['size']} BTC") for line in said)
    assert "This ticket lasts 60 seconds and can be used once." in said


async def test_what_a_ticket_says_about_the_recipe_is_read_when_it_is_drawn(demo, monkeypatch):
    """The stop and take-profit multiples are the recipe's, not a number typed here."""
    from decimal import Decimal

    drawn = await desk.propose_entry(demo.desk, ALICE, "BTC")
    monkeypatch.setattr(recipe, "STOP_ATR_MULT", Decimal("7"))
    monkeypatch.setattr(recipe, "TP_ATR_MULT", Decimal("9"))
    said = visible(cards.render(drawn)[0])
    assert "(7 ATR)" in said and "(9 ATR)" in said


async def test_a_button_fits_telegrams_callback_limit_and_reads_back(demo):
    drawn = await desk.propose_entry(demo.desk, ALICE, "BTC")
    _, buttons = cards.render(drawn)
    for _label, data in buttons:
        assert len(data.encode()) <= TELEGRAM_CALLBACK_BYTES
        assert data.startswith(cards.CALLBACK_PREFIX)
    assert cards.parse_tap(buttons[0][1]) == (True, drawn["ticket"]["id"])
    assert cards.parse_tap(buttons[1][1]) == (False, drawn["ticket"]["id"])


@pytest.mark.parametrize("data", [
    None, 7, "", "v21t:", "v21t:ok", "v21t:ok:", "v21t:yes:abcdefgh", "confirm:abcdefgh",
    "xv21t:ok:abcdefgh", "v21t::abcdefgh",
])
def test_anything_that_is_not_one_of_this_paths_buttons_is_not_a_tap(data):
    assert cards.parse_tap(data) is None


@pytest.mark.parametrize("data", [
    "duel:ok:abcdefgh", "swap:no:abcdefgh", "V21T:ok:abcdefgh", "v21u:ok:abcdefgh",
])
def test_a_button_of_another_feature_with_a_prefix_as_long_is_not_a_tap(data):
    """What follows the first five characters is a well-formed tap. Only the
    prefix itself says whose button it is."""
    assert len(data.split(":")[0]) + 1 == len(cards.CALLBACK_PREFIX)
    assert cards.parse_tap(cards.CALLBACK_PREFIX + data.split(":", 1)[1]) is not None
    assert cards.parse_tap(data) is None


def test_a_ticket_id_with_a_colon_in_it_reads_back_whole():
    assert cards.parse_tap(cards.ok_data("a:b")) == (True, "a:b")


async def test_a_ticket_names_what_the_desk_noted_about_the_key(demo):
    demo.scope = {"withdraw": "unknown", "ip_allowlist": [], "account_uid": "u1",
                  "account_uid_error": None}
    drawn = await desk.propose_entry(demo.desk, ALICE, "BTC")
    assert sorted(drawn["ticket"]["notes"]) == ["no_ip_allowlist", "withdraw_scope_unread"]
    said = visible(cards.render(drawn)[0])
    assert "Note: this key's withdrawal permission could not be read." in said
    assert "Note: this key has no IP allowlist." in said


async def test_a_ticket_asked_for_on_the_website_says_where_it_came_from(demo):
    drawn = await desk.propose_entry(demo.desk, ALICE, "BTC")
    ordinary = visible(cards.render(drawn)[0])
    handed = visible(cards.render(drawn | {"origin": desk.ORIGIN_WEBSITE})[0])
    line = "Asked for on the website. If that was not you, tap Cancel."
    assert line in handed.split("\n") and line not in ordinary
    assert cards.render(drawn | {"origin": desk.ORIGIN_WEBSITE})[1] == cards.render(drawn)[1]


async def test_the_lifetime_a_ticket_states_is_the_confirm_steps_own(demo, monkeypatch):
    drawn = await desk.propose_entry(demo.desk, ALICE, "BTC")
    assert desk.TICKET_TTL_MS == 60_000
    monkeypatch.setattr(desk, "TICKET_TTL_MS", 45_000)
    assert "This ticket lasts 45 seconds and can be used once." in lines(cards.render(drawn)[0])


async def test_a_paper_ticket_says_paper_and_a_live_one_says_live(paper, tmp_path):
    drawn = await desk.propose_entry(paper.desk, ALICE, "BTC")
    assert lines(cards.render(drawn)[0])[0] == "v2.1 trade · PAPER"
    live = World(tmp_path / "live", env=LIVE_ENV, demo=False, live_door=lambda _env: None)
    (tmp_path / "live").mkdir()
    drawn = await desk.propose_entry(live.desk, ALICE, "BTC")
    assert drawn["state"] == desk.STATE_NEEDS_OK, drawn
    assert lines(cards.render(drawn)[0])[0] == "v2.1 trade · LIVE"


# --- blocked -----------------------------------------------------------------------------------


async def test_a_blocked_ask_is_the_verdict_sentence_and_no_button(demo):
    kill.engage(BOB, demo.clock.now_ms(), path=demo.kill_path)
    refused = await desk.propose_entry(demo.desk, ALICE, "BTC")
    text, buttons = cards.render(refused)
    assert buttons == []
    assert visible(text) == refused["verdict"]
    assert visible(text).startswith(BLOCK_PREFIX)


async def test_a_stranger_gets_the_refusal_and_nothing_about_the_path(demo):
    for answer in (await desk.propose_entry(demo.desk, STRANGER, "BTC"),
                   desk.status(demo.desk, STRANGER), desk.engage_kill(demo.desk, STRANGER)):
        text, buttons = cards.render(answer)
        assert (visible(text), buttons) == (BLOCK_PREFIX + desk.NOT_AN_ADMIN, [])
    assert not demo.kill_path.exists()


# --- outcomes ----------------------------------------------------------------------------------


async def test_an_opened_entry_shows_the_fill_its_stop_and_its_take_profit(demo):
    done = await demo.open()
    assert done["outcome"]["result"] == flow.RESULT_OPENED
    text, buttons = cards.render(done)
    record = done["record"]
    said = lines(text)
    assert buttons == []
    assert said[:2] == ["v2.1 trade · DEMO", ALLOW_TEXT]
    assert f"Opened LONG BTC: {record['filled']} at {record['avg_price']}." in said
    assert f"Stop resting at {record['stop_trigger']} for {record['size']}." in said
    assert f"Take-profit: {record['tp_qty']} at {record['tp_price']}." in said


async def test_an_entry_that_did_not_fill_says_nothing_is_open(demo):
    demo.fake.fill = "none"
    done = await demo.open()
    assert done["outcome"]["result"] == flow.RESULT_NOT_FILLED
    said = visible(cards.render(done)[0])
    assert "The entry did not fill and was cancelled. Nothing is open." in said
    assert "Opened" not in said


def _outcome(result: str, **record) -> dict:
    base = {"mode": flags.DEMO, "base": "BTC", "side": "long", "size": "0.0006",
            "filled": "0.0006", "avg_price": "97000", "stop_trigger": "94600",
            "tp_price": None, "tp_qty": None, "tp_skip": None}
    return {"state": desk.STATE_DONE, "verdict": ALLOW_TEXT, "kind": desk.KIND_ENTRY,
            "outcome": {"result": result, "reason": "VenueError 40786"},
            "record": base | record}


def test_a_fill_left_without_a_stop_is_said_in_those_words():
    said = visible(cards.render(_outcome(flow.RESULT_UNPROTECTED))[0])
    assert "BTC has NO stop." in said
    assert "Close it at Bitget now." in said
    assert "Opened" not in said


def test_a_fill_that_was_flattened_says_nothing_is_open():
    said = visible(cards.render(_outcome(flow.RESULT_FLATTENED))[0])
    assert "so the fill was closed at market. Nothing is open." in said
    assert "NO stop" not in said


def test_an_outcome_nobody_could_read_does_not_claim_either_way():
    said = visible(cards.render(_outcome(flow.RESULT_DOUBT))[0])
    assert "The entry's outcome could not be read (VenueError 40786)." in said
    assert "holds its margin until it is resolved" in said
    assert "Opened" not in said and "Nothing is open" not in said


def test_an_opened_entry_without_a_take_profit_says_why():
    said = visible(cards.render(_outcome(flow.RESULT_OPENED, tp_skip="below the minimum"))[0])
    assert "No take-profit (below the minimum). The position is open under its stop." in said


@pytest.mark.parametrize("result, words", [
    (flow.RESULT_REFUSED, "Bitget refused the entry (VenueError 40786). Nothing is open."),
    (flow.RESULT_FAILED, "The order could not be prepared (VenueError 40786). Nothing was sent."),
])
def test_an_entry_that_never_rested_says_so(result, words):
    assert words in visible(cards.render(_outcome(result))[0])


def test_a_result_this_build_does_not_name_is_drawn_as_unread_not_as_opened():
    said = visible(cards.render(_outcome("something_new"))[0])
    assert "The entry's outcome could not be read" in said and "Opened" not in said


async def test_a_close_is_a_ticket_and_then_an_outcome(demo):
    await demo.open()
    drawn = await desk.propose_close(demo.desk, ALICE, "BTC")
    text, buttons = cards.render(drawn)
    said = lines(text)
    assert said[1] == drawn["verdict"] == CONFIRM_PREFIX + "close your LONG BTC at market (demo)"
    assert [label for label, _ in buttons] == ["✅ OK, close it", "Cancel"]
    assert any(line.startswith("On record: 0.0006 BTC, entered at ") for line in said)

    done = await desk.confirm(demo.desk, ALICE, drawn["ticket"]["id"])
    said = lines(cards.render(done)[0])
    assert said[:2] == ["v2.1 trade · DEMO", ALLOW_TEXT]
    assert "Closed LONG BTC: 0.0006 at market." in said


def test_a_close_that_is_not_confirmed_says_the_position_may_still_be_open():
    result = {"state": desk.STATE_DONE, "verdict": ALLOW_TEXT, "kind": desk.KIND_CLOSE,
              "outcome": {"result": flow.RESULT_FAILED, "reason": "VenueError 50000"},
              "record": {"mode": flags.DEMO, "base": "BTC", "side": "long"}}
    said = visible(cards.render(result)[0])
    assert "The close is not confirmed (VenueError 50000)." in said
    assert "BTC may still be open." in said
    assert "Closed LONG" not in said


async def test_a_thrown_away_ticket_says_nothing_was_placed(demo):
    drawn = await desk.propose_entry(demo.desk, ALICE, "BTC")
    answer = desk.discard(demo.desk, ALICE, drawn["ticket"]["id"])
    assert cards.render(answer) == (cards.DISCARDED_TEXT, [])


# --- status and the kill switch ----------------------------------------------------------------


async def test_status_shows_the_mode_the_limits_the_day_and_the_callers_own_positions(demo):
    await demo.open()
    await demo.open(BOB, "ETH")
    said = lines(cards.render(desk.status(demo.desk, ALICE))[0])
    assert said[0] == "v2.1 admin trading"
    assert said[1] == "Mode: BITGET DEMO. Demo funds, your own Demo key."
    assert "Kill switch: off" in said and "Opening: allowed" in said
    assert any(line.startswith("Limits: ") and line.endswith("x isolated") for line in said)
    assert any(line.startswith("Used today (UTC): ") and line.endswith(" 1 orders")
               for line in said)
    positions = [line for line in said if line.startswith("• ")]
    assert len(positions) == 1 and positions[0].startswith("• LONG BTC 0.0006 at ")
    assert "ETH" not in " ".join(positions), "another admin's position is not on this card"


@pytest.mark.parametrize("stored, shown", [
    ("11.64000000", "11.64"), ("60", "60"), ("0E-8", "0"), ("1200.5000", "1200.5"),
    ("not a number", "not a number"), ("NaN", "NaN"), ("Infinity", "Infinity"),
    (None, "None"), ("<b>7</b>", "&lt;b&gt;7&lt;/b&gt;"),
])
def test_an_amount_loses_its_trailing_zeros_and_nothing_else(stored, shown):
    """What is not a finite number is drawn as it came, never as a number."""
    result = {"state": desk.STATE_DONE, "mode": flags.DEMO, "kill": False, "caps": None,
              "today": {"margin": stored, "orders": 1}, "positions": []}
    said = cards.render(result)[0].split("\n")
    assert f"Used today (UTC): {shown} USDT, 1 orders" in said


async def test_status_with_nothing_open_says_none(demo):
    said = lines(cards.render(desk.status(demo.desk, ALICE))[0])
    assert "Your positions: none" in said


async def test_status_says_when_the_switches_disagree(tmp_path):
    w = World(tmp_path, env=DEMO_ENV | LIVE_ENV, demo=True)
    answer = desk.status(w.desk, ALICE)
    said = lines(cards.render(answer)[0])
    assert said[1] == "Mode: BLOCKED. The switches disagree, so nothing runs."
    assert f"Why: {answer['mode_reason']}" in said


async def test_status_says_when_the_limits_or_the_book_cannot_be_read(tmp_path):
    w = World(tmp_path, env=DEMO_ENV | {flags.ENV_LEVERAGE: "eleven"}, demo=True)
    said = visible(cards.render(desk.status(w.desk, ALICE))[0])
    assert "Limits: not readable (" in said and flags.ENV_LEVERAGE in said
    w.book_path.write_text("{not json")
    said = visible(cards.render(desk.status(w.desk, ALICE))[0])
    assert f"Your book: {desk.BOOK_UNREADABLE}. No order is placed until it is." in said
    assert "Your positions" not in said, "an unreadable book is not an empty one"


@pytest.mark.parametrize("state, words", [
    (book.STATE_ENTRY_SENT, "• LONG BTC: entry sent, outcome not known yet"),
    (book.STATE_UNPROTECTED, "• LONG BTC 0.0006: NO stop"),
    (book.STATE_CLOSING, "• LONG BTC 0.0006: closing"),
])
def test_a_position_line_says_the_state_it_is_in(state, words):
    result = {"state": desk.STATE_DONE, "mode": flags.DEMO, "mode_reason": "", "kill": False,
              "opening_refusal": None, "caps": None, "caps_fault": "x",
              "today": {"margin": "0", "orders": 0}, "unmanaged": 0,
              "positions": [{"base": "BTC", "side": "long", "size": "0.0006", "state": state,
                             "avg_price": "97000", "stop_trigger": "94600",
                             "stop_resting": True}]}
    assert words in lines(cards.render(result)[0])


def test_an_open_position_whose_stop_is_not_confirmed_does_not_print_a_stop():
    result = {"state": desk.STATE_DONE, "mode": flags.DEMO, "mode_reason": "", "kill": False,
              "opening_refusal": None, "caps": None, "caps_fault": "x",
              "today": {"margin": "0", "orders": 0}, "unmanaged": 0,
              "positions": [{"base": "BTC", "side": "long", "size": "0.0006",
                             "state": book.STATE_OPEN, "avg_price": "97000",
                             "stop_trigger": "94600", "stop_resting": False}]}
    said = lines(cards.render(result)[0])
    assert "• LONG BTC 0.0006 at 97000, stop not confirmed" in said


async def test_the_kill_card_says_each_of_its_four_states(demo):
    first = cards.render(desk.engage_kill(demo.desk, ALICE))
    again = cards.render(desk.engage_kill(demo.desk, ALICE))
    off = cards.render(desk.release_kill(demo.desk, ALICE))
    off_again = cards.render(desk.release_kill(demo.desk, ALICE))
    assert [buttons for _, buttons in (first, again, off, off_again)] == [[], [], [], []]
    assert lines(first[0])[0] == "🛑 Kill switch engaged."
    assert lines(again[0])[0] == "🛑 The kill switch was already engaged."
    assert lines(off[0])[0] == "Kill switch released."
    assert lines(off_again[0])[0] == "The kill switch was not engaged."
    assert "Closing still works" in visible(first[0])


async def test_status_shows_an_engaged_kill_switch_and_why_opening_is_blocked(demo):
    desk.engage_kill(demo.desk, ALICE)
    said = lines(cards.render(desk.status(demo.desk, ALICE))[0])
    assert "Kill switch: ENGAGED" in said
    assert f"Opening: blocked, {kill.REASON_KILL}" in said


# --- what no card may do -----------------------------------------------------------------------


def test_what_came_from_outside_is_never_drawn_as_markup():
    hostile = "<b>x</b><a href='tg://user?id=1'>y</a>&"
    results = [
        {"state": desk.STATE_BLOCKED, "verdict": BLOCK_PREFIX + hostile, "reason": hostile},
        _outcome(flow.RESULT_REFUSED) | {"outcome": {"result": flow.RESULT_REFUSED,
                                                     "reason": hostile}},
        _outcome(flow.RESULT_OPENED, base=hostile, tp_skip=hostile, avg_price=hostile),
        {"state": desk.STATE_NEEDS_OK, "verdict": CONFIRM_PREFIX + hostile,
         "ticket": {"id": "aaaaaaaa", "kind": desk.KIND_ENTRY, "mode": flags.DEMO,
                    "base": hostile, "entry": hostile, "size": hostile, "notional": hostile,
                    "stop": hostile, "take_profit": hostile, "trend_multiplier": hostile,
                    "margin_left_today": hostile, "orders_left_today": hostile,
                    "notes": [hostile]}},
        {"state": desk.STATE_DONE, "mode": hostile, "mode_reason": hostile, "kill": False,
         "opening_refusal": hostile, "caps": None, "caps_fault": hostile,
         "book_fault": hostile},
    ]
    for result in results:
        text, _ = cards.render(result)
        assert hostile not in text
        assert "<a " not in text and "tg://" not in _TAG.sub("", text).replace(
            html.escape(hostile), "")
        assert html.escape(hostile) in text


async def test_no_card_carries_a_key_and_none_says_safe_or_scam(demo):
    results = [r for r in await _battery(demo) if isinstance(r, dict)]
    assert len(results) >= 12
    for result in results:
        text, buttons = cards.render(result)
        whole = text + repr(buttons)
        for secret in (*ALICE_KEYS.values(), *BOB_KEYS.values(), *KEYS.values()):
            assert secret not in whole
        lowered = visible(text).lower()
        assert not re.search(r"\bsafe\b|\bscam\b", lowered), lowered
        assert len(text) <= TELEGRAM_MESSAGE


async def test_the_only_check_wording_on_a_card_is_the_desks_own_sentence(demo):
    """A card adds facts under the verdict; it never writes a verdict of its own."""
    for result in [r for r in await _battery(demo) if isinstance(r, dict)]:
        said = lines(cards.render(result)[0])
        verdicts = [line for line in said if line.startswith(
            (BLOCK_PREFIX, CONFIRM_PREFIX, "Allowed:"))]
        if "verdict" in result:
            assert verdicts == [result["verdict"]], said
        else:
            assert verdicts == [], said


def test_the_usage_names_the_five_things_the_command_takes():
    """Each of them is driven through the real handler in the door's own suite."""
    assert re.findall(r"<code>([^<]+)</code>", cards.USAGE) == [
        "/v21trade", "/v21trade BTC", "/v21trade close BTC", "/v21trade kill",
        "/v21trade resume"]
    assert cards.COMMAND == "/v21trade"


# --- what the keeper says ----------------------------------------------------------------------

KEEPER_WORDS = (
    {"entry_given_back", "closed_flat", "closed_by_stop", "stop_resized", "stop_replaced"}
    | {f"entry_{r}" for r in (flow.RESULT_OPENED, flow.RESULT_NOT_FILLED, flow.RESULT_FLATTENED,
                              flow.RESULT_UNPROTECTED)}
    | {f"stop_{r}" for r in (flow.RESULT_FLATTENED, flow.RESULT_UNPROTECTED)}
    | {f"unprotected_{r}" for r in (flow.RESULT_OPENED, flow.RESULT_FLATTENED,
                                    flow.RESULT_UNPROTECTED)}
    | {f"closing_{r}" for r in (flow.RESULT_CLOSED, flow.RESULT_FAILED)}
    | {desk.WORD_BOOK_UNREADABLE, desk.WORD_KEYS_UNREADABLE, desk.WORD_NOT_ON_ALLOWLIST,
       desk.WORD_VENUE_SHUT}
)


@pytest.mark.parametrize("word", sorted(KEEPER_WORDS))
def test_every_word_a_keeper_pass_can_say_has_a_line(word):
    line = cards.keeper_line({"admin": ALICE, "word": word,
                              "record": {"base": "BTC", "size": "0.0003"}})
    assert line is not None and line.startswith("v2.1: ")
    assert "{" not in line and "}" not in line, "a placeholder was left unfilled"


@pytest.mark.parametrize("word", sorted(w for w in KEEPER_WORDS if w.endswith("_unprotected")))
def test_a_word_that_means_no_stop_says_no_stop(word):
    line = cards.keeper_line({"admin": ALICE, "word": word, "record": {"base": "BTC"}})
    assert "NO stop" in line and "Close it at Bitget now." in line


def test_the_words_about_a_stop_that_is_back_do_not_say_no_stop():
    for word in ("unprotected_opened", "stop_replaced", "stop_resized", "entry_opened"):
        line = cards.keeper_line({"admin": ALICE, "word": word, "record": {"base": "BTC"}})
        assert "NO stop" not in line


def test_a_venue_that_could_not_be_read_is_told_with_its_class_and_escaped():
    line = cards.keeper_line({"admin": ALICE, "word": "unread VenueError <b>40786</b>",
                              "record": {"base": "BTC"}})
    assert line == ("v2.1: Bitget could not be read for your BTC position "
                    "(VenueError &lt;b&gt;40786&lt;/b&gt;). It will be tried again.")


def test_a_record_the_keeper_could_not_work_on_is_told_as_that_and_not_as_bitgets_fault():
    line = cards.keeper_line({"admin": ALICE, "word": "unkept InvalidOperation",
                              "record": {"base": "BTC"}})
    assert line == ("v2.1: your BTC position could not be kept on this pass "
                    "(InvalidOperation). Its stop stays at Bitget. It will be tried again.")
    assert "Bitget could not be read" not in line


def test_a_pass_that_failed_for_the_whole_admin_reads_as_plain_english():
    line = cards.keeper_line({"admin": ALICE, "word": "unread ConnectionError"})
    assert line == ("v2.1: Bitget could not be read for your positions (ConnectionError). "
                    "It will be tried again.")


def test_a_shut_venue_says_the_positions_are_not_kept_and_where_the_stops_are():
    line = cards.keeper_line({"admin": ALICE, "word": desk.WORD_VENUE_SHUT})
    assert "not being kept" in line and "stops stay at Bitget" in line
    assert "live venue" in line


def test_a_word_this_build_does_not_name_is_not_told():
    assert cards.keeper_line({"admin": ALICE, "word": "something_new"}) is None
    assert cards.keeper_line({"admin": ALICE}) is None


def test_a_word_without_a_record_still_reads():
    line = cards.keeper_line({"admin": ALICE, "word": desk.WORD_KEYS_UNREADABLE})
    assert line is not None and "could not be read" in line


# --- what the website prints -------------------------------------------------------------------


def test_plain_takes_the_markup_off_and_reads_the_entities_back():
    card = "<b>v2.1 trade · DEMO</b>\n<code>/v21trade</code> a &amp; b &lt; c"
    assert cards.plain(card) == "v2.1 trade · DEMO\n/v21trade a & b < c"


def test_plain_never_takes_an_escaped_value_for_markup():
    """A value that arrived as markup was escaped by the card, and it comes out
    as its own characters. Reading the entities back first would strip it."""
    hostile = "<b>bold</b><code>x</code>"
    assert cards.plain("Why: " + html.escape(hostile)) == "Why: " + hostile


async def test_plain_is_what_a_reader_of_the_card_sees(demo):
    results = [r for r in await _battery(demo) if isinstance(r, dict)]
    assert len(results) >= 12
    for result in results:
        text, _ = cards.render(result)
        assert cards.plain(text) == visible(text)
        assert not re.search(r"</?(?:b|code)>", cards.plain(text))


async def test_the_website_prints_a_status_without_the_telegram_usage(demo):
    await demo.open()
    answer = desk.status(demo.desk, ALICE)
    said = cards.web_text(answer).split("\n")
    on_the_card = lines(cards.render(answer)[0])
    assert said == on_the_card[:len(said)], "the same lines, in the same order"
    assert on_the_card[len(said):] == ["", *visible(cards.USAGE).split("\n")]
    assert said[0] == "v2.1 admin trading" and any(line.startswith("• LONG BTC") for line in said)


async def test_a_ticket_on_the_website_says_its_ok_is_in_telegram(demo, monkeypatch):
    Telegram(demo)
    answer = await desk.propose_from_web(demo.desk, ALICE, "BTC")
    said = cards.web_text(answer).split("\n")
    assert said[0] == "v2.1 trade · DEMO" and said[1] == answer["verdict"]
    assert said[-2] == cards.OK_IS_IN_TELEGRAM_TEXT
    assert said[-1] == "It lasts 60 seconds and can be used once."
    assert "Telegram" in cards.OK_IS_IN_TELEGRAM_TEXT and "cannot" in cards.OK_IS_IN_TELEGRAM_TEXT
    assert "tap Cancel" not in " ".join(said) and "OK, place it" not in " ".join(said)
    monkeypatch.setattr(desk, "TICKET_TTL_MS", 45_000)
    assert cards.web_text(answer).split("\n")[-1] == "It lasts 45 seconds and can be used once."


async def test_a_close_ticket_on_the_website_says_the_same(demo):
    await demo.open()
    Telegram(demo)
    answer = await desk.propose_from_web(demo.desk, ALICE, "BTC", close=True)
    said = cards.web_text(answer).split("\n")
    assert said[1] == CONFIRM_PREFIX + "close your LONG BTC at market (demo)"
    assert said[-2] == cards.OK_IS_IN_TELEGRAM_TEXT


async def test_every_other_answer_reads_on_the_website_as_it_does_on_the_card(demo):
    for result in [r for r in await _battery(demo) if isinstance(r, dict)]:
        text = cards.web_text(result)
        if result.get("state") == desk.STATE_NEEDS_OK:
            continue
        on_the_card = visible(cards.render(result)[0])
        assert text == on_the_card or on_the_card.startswith(text + "\n\nHow to use it"), result
        assert not re.search(r"</?(?:b|code)>", text)
        for secret in (*ALICE_KEYS.values(), *BOB_KEYS.values(), *KEYS.values()):
            assert secret not in text
        assert not re.search(r"\bsafe\b|\bscam\b", text.lower())


def test_the_website_text_of_a_hostile_value_is_that_value_as_text():
    """The page prints text, never HTML, so the characters are harmless there.
    What matters is that the bot adds no markup of its own around them."""
    hostile = "<img src=x onerror=alert(1)>"
    text = cards.web_text({"state": desk.STATE_BLOCKED,
                           "verdict": BLOCK_PREFIX + hostile, "reason": hostile})
    assert text == BLOCK_PREFIX + hostile
