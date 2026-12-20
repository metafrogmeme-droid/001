"""The website's public lists name every field a scan card and a hit carry.

A reader who is not the operator is sent a setup card and a deep-scan hit as
the fields `app/lib/scan_public.js` lists, one by one. The lists are written
in JavaScript and the rows are built here, so a field added to a builder and
not to its list would reach nobody, and nothing would say so: the card would
draw, short one line.

This builds a card and a hit with the bot's own builders and holds every key
against the list. A key is either listed, or named below as kept back with
its reason. Both directions are measured: a listed name no builder writes is
a name nobody can check, so the known ones (written by another producer, or
added by the website itself) are named here too.
"""
from __future__ import annotations

import re
from pathlib import Path

from bot.skills.scan_skill import _build_scan_payload, _deepscan_block
from tests.source_scan import js_code_only

LISTS = Path(__file__).resolve().parents[1] / "app" / "lib" / "scan_public.js"

# What a card carries that the public list leaves out, and why.
CARD_KEPT_BACK = {
    # A placeholder amount ("$5 per $100") that no page reads. An amount on a
    # public card is the rule this list exists for.
    "margin",
    # The M6 tag (the first target past the bars its structure target reads,
    # `ScanLevels.tp1_past_extreme`). Telegram prints it and the Deep Scan
    # ledger measures it apart; no page draws it yet, so it is not sent.
    "tp1_past_extreme",
}


def _js_list(name: str) -> list[str]:
    src = js_code_only(LISTS.read_text(encoding="utf-8"))
    found = re.findall(r"const %s = Object\.freeze\(\[(.*?)\]\);" % re.escape(name), src, re.S)
    assert len(found) == 1, f"{name}: expected one definition, found {len(found)}"
    return re.findall(r"'([A-Za-z0-9_]+)'", found[0])


def _card() -> dict:
    row = {"sym": "ETH/USDT", "price": 2000.0, "dir": "LONG", "score": 0.7, "rsi": 55.0,
           "atr": 40.0, "vol_ratio": 1.4, "patterns": [],
           "sma20": 1950.0, "sma50": 1900.0}
    (card,) = _build_scan_payload([row], None)["entry_cards"]
    return card


def _hits() -> tuple[dict, dict]:
    levelled = {"symbol": "X/USDT", "price": 1.0, "chg": 0.4, "rsi": 55.0, "vol_spike": True,
                "direction": "LONG", "consensus": 0.9, "raw_score": 4, "score_norm": 1.0,
                "vol_ratio": 1.4, "tf": "90m+4h", "tf_conflict": True,
                "chart_patterns": [{"name": "Bull Flag", "signal": "bullish", "confidence": 0.7}],
                "candle_patterns": {"hammer": "bullish"},
                "entry": 0.99, "stop_loss": 0.97, "tp1": 1.03, "tp2": 1.05, "rr": 2.0,
                "entry_offset_atr": 0.15, "sl_pct": 2.0, "sl_basis": "cap_pct",
                "tp_basis": "r_multiple"}
    mixed = {"symbol": "Y/USDT", "price": 2.0, "direction": None, "consensus": 0.05,
             "raw_score": 2, "score_norm": 0.2, "vol_ratio": 0.8, "tf": "4h",
             "no_levels": "mixed"}
    a, b = _deepscan_block([levelled, mixed])
    return a, b


def test_every_field_of_a_card_is_listed_or_named_as_kept_back():
    card, listed = _card(), set(_js_list("SCAN_CARD_FIELDS"))
    unlisted = set(card) - listed - CARD_KEPT_BACK
    assert unlisted == set(), f"a card field the website would drop unsaid: {sorted(unlisted)}"
    # The fixture can show the difference: the kept-back field is on the card.
    assert CARD_KEPT_BACK <= set(card)
    assert listed.isdisjoint(CARD_KEPT_BACK)


def test_every_listed_card_field_is_one_this_builder_writes():
    card, listed = _card(), set(_js_list("SCAN_CARD_FIELDS"))
    assert listed - set(card) == set(), sorted(listed - set(card))


def test_every_field_of_a_hit_is_listed():
    levelled, mixed = _hits()
    listed = set(_js_list("DEEPSCAN_HIT_FIELDS"))
    assert (set(levelled) | set(mixed)) - listed == set()
    # Between them the two hits write every listed name: the levels on one,
    # the reason there are none on the other.
    assert listed - (set(levelled) | set(mixed)) == set()
    assert "entry" in levelled and "no_levels" in mixed and "entry" not in mixed


def test_a_pattern_row_is_its_three_listed_fields():
    levelled, _ = _hits()
    (pattern,) = levelled["chart_patterns"]
    assert set(pattern) == set(_js_list("PATTERN_FIELDS"))


def test_the_six_gates_and_five_states_are_the_ones_the_gate_writes():
    from bot.risk import scan_gate_scope as scope

    assert _js_list("SCAN_CARD_GATES") == list(scope.CARD_GATES)
    assert set(_js_list("SCAN_GATE_STATES")) == {
        scope.PASS, scope.SOFT, scope.FAIL, scope.UNREAD, scope.OFF}
    card = _card()
    assert [b["gate"] for b in card["gates"]] == list(scope.CARD_GATES)
    for badge in card["gates"]:
        assert set(badge) == {"gate", "state", "note"}
        assert badge["state"] in _js_list("SCAN_GATE_STATES")


def test_a_badge_note_fits_the_bound_the_website_keeps():
    src = js_code_only(LISTS.read_text(encoding="utf-8"))
    (bound,) = re.findall(r"const GATE_NOTE_MAX = (\d+);", src)
    for badge in _card()["gates"]:
        assert len(badge["note"]) <= int(bound), badge
