"""The 90m view's words, as the bot says them, for the website to say the same.

``tests/fixtures/v21_90m/web_words.json`` is made here from the website
contract's reading (``web_snapshot.json``): for every pair, every string the
card shows (the state chip, the entry, the exits, the gate and its tone, the
footer), and the shadow record in each of its four states. The website's
model (``app/public/js/v21-90m-view.js``) must print the same strings for the
same answer (``app/test/v21_90m_view.test.js``), so one row cannot read two
ways on Telegram and on the website.

Regenerate with ``python3 tests/test_v21_90m_web_words.py`` after a wording
change, and run the Node suite.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if __name__ == "__main__":
    sys.path.insert(0, str(REPO))

from bot.core.v21_90m import cards  # noqa: E402 - the path line above comes first when run by hand
from bot.core.v21_90m.signal import STATE_FRESH  # noqa: E402
from bot.core.v21_90m.stats import STATUS_STALE, STATUS_UNREADABLE  # noqa: E402
from bot.formatters import v21_strategy_card as card  # noqa: E402

SNAPSHOT = REPO / "tests" / "fixtures" / "v21_90m" / "web_snapshot.json"
WORDS = REPO / "tests" / "fixtures" / "v21_90m" / "web_words.json"
VIEW = REPO / "app" / "public" / "js" / "v21-90m-view.js"

NOTE = ("Made by tests/test_v21_90m_web_words.py from web_snapshot.json: every string the bot's "
        "90m card shows for each pair at `at_ms`, and the shadow record in each state. The "
        "website's model must print the same. Do not edit by hand.")


def snapshot() -> dict:
    return json.loads(SNAPSHOT.read_text(encoding="utf-8"))["snapshot"]


def card_words(snap: dict, symbol: str, at_ms: int) -> dict:
    row = next(r for r in snap["rows"] if r["symbol"] == symbol)
    data = card.card_data(snap, symbol, at_ms)
    if data is None:
        return {"symbol": symbol, "pair": cards.pair_text(row), "read": False,
                "unread": cards.unread_reason(row)}
    return {
        "symbol": symbol,
        "pair": data["pair"],
        "read": True,
        "side_word": cards.SIDE_WORD[data["side"]],
        "state": data["state"],
        "state_chip": data["state_chip"],
        "state_tone": card.STATE_TONE.get(data["state"], "muted"),
        "entry": card.entry_value(data),
        "stop": card.stop_value(data),
        "tp": card.tp_value(data),
        "size": data["multiplier"],
        "trend": data["trend"],
        "gate": data["gate"],
        "gate_tone": card.gate_tone(data),
        "levels": card.level_chips(data),
        "footer_left": card.footer_left(data),
    }


def records(snap: dict) -> dict:
    read = snap["record"]
    as_of = read["as_of_ms"]
    blank = {"reason": None, "sleeve": None, "differences": [], "windows": [], "shown": []}
    return {
        "read": cards.record_view(read),
        "pending": cards.record_view({**blank, "status": "pending", "as_of_ms": None}),
        "unreadable": cards.record_view({**blank, "status": STATUS_UNREADABLE, "reason": "record_shape",
                                         "as_of_ms": None}),
        "stale": cards.record_view({**blank, "status": STATUS_STALE, "as_of_ms": as_of}),
        "one_window_shown": cards.record_view({**read, "shown": read["shown"][:1]}),
    }


def words() -> dict:
    snap = snapshot()
    now = snap["now_ms"]
    fresh = next(r["symbol"] for r in snap["rows"] if r.get("signal_state") == STATE_FRESH)
    late = snap["fresh_until_ms"] + 1
    return {
        "_note": NOTE,
        "at_ms": now,
        "constants": {
            "SHADOW_FOOTER": cards.SHADOW_FOOTER,
            "NOT_A_TRADE": cards.NOT_A_TRADE,
            "BADGE": cards.BADGE,
            "SIGNAL_NAME": cards.SIGNAL_NAME,
            "SUB_LINE": card.SUB_LINE,
            "KICKER": card.KICKER,
            "NO_CHART": card.NO_CHART,
        },
        "cards": [card_words(snap, r["symbol"], now) for r in snap["rows"]],
        "late": {"at_ms": late, "card": card_words(snap, fresh, late)},
        "records": records(snap),
    }


def words_text() -> str:
    return json.dumps(words(), indent=1, ensure_ascii=False) + "\n"


def test_the_words_fixture_is_what_the_bot_says():
    assert WORDS.read_text(encoding="utf-8") == words_text(), (
        "the bot's 90m words changed; regenerate tests/fixtures/v21_90m/web_words.json with "
        "python3 tests/test_v21_90m_web_words.py and run the Node suite")


def test_the_words_cover_every_state_a_card_can_be_in():
    data = json.loads(WORDS.read_text(encoding="utf-8"))
    read = [c for c in data["cards"] if c["read"]]
    assert {c["state"] for c in read} == {"fresh", "stale", "held_by_chop_gate", "waits_next_bar"}
    assert {c["gate_tone"] for c in read} == {"teal", "amber"}
    assert [c for c in data["cards"] if not c["read"]], "a pair that was not read"
    assert data["late"]["card"]["state"] == "stale", "a fresh flip on a reading that is no longer current"
    assert data["records"]["read"]["shown"] and not data["records"]["pending"]["shown"]
    assert not data["records"]["one_window_shown"]["shown"]


def js_constant(source: str, name: str) -> str:
    found = re.findall(rf"^\s*const {name} = '((?:[^'\\]|\\.)*)';", source, flags=re.MULTILINE)
    assert len(found) == 1, f"{name} is declared {len(found)} times in {VIEW.name}"
    # The page writes its constants in plain UTF-8; only a quote is escaped.
    return found[0].replace("\\'", "'")


def test_the_websites_constants_are_the_bots():
    source = VIEW.read_text(encoding="utf-8")
    for name, value in words()["constants"].items():
        assert js_constant(source, name) == value, name


if __name__ == "__main__":
    WORDS.write_text(words_text(), encoding="utf-8")
    print(f"wrote {WORDS.relative_to(REPO)}")
