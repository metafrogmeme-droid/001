"""Wrapper v2: the schema-driven reader and the LIVE CONTEXT surface.

`bot/nlp/llm_guardrails.py` v2 keeps every v1 behaviour (`tests/
test_llm_guardrails.py` still holds them) and adds:

* the field table of `runeclaw.rule_draft.v1`, 16 Claw Guard fields and 15
  bot-config fields, each with its target, kind and one unit, and a reader
  that takes any of them out of a request's own words;
* repairs a draft gets from that table: official paths, unit and value
  spellings, the target routed from the fields, a number in the person's
  unit converted, a dropped field restored, a mismatch flagged;
* a critique held to its seven keys, its kinds, and the record it cites;
* one schema object inside prose, read as the reply;
* a reply on a turn whose prompt carried the LIVE CONTEXT block, held to
  that block: a false "I can't see it" refusal, a rung or locked ROE the
  snapshot contradicts, and a trade call.

Every case is synthetic and inline; nothing is keyed on an eval id. Each row
carries the arm that must change and the arm that must be left alone.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace

import pytest

import bot.skills.chat_runtime as rt
import bot.skills.telegram_handler as th_mod
from bot.claw_guard.verdicts import ALLOW_TEXT, BLOCK_PREFIX, CONFIRM_PREFIX
from bot.core.cost import CostTracker
from bot.llm import endpoint_health as eh
from bot.llm.provider import BYOK, LLMConfig, LLMProvider, fallback_chain
from bot.nlp import llm_guardrails as g
from bot.nlp.llm_guardrails import (
    CRITIQUE_KINDS,
    FIELD_SPECS,
    TRADE_CALL_FALLBACK,
    GuardResult,
    LiveContext,
    check_critique,
    check_rule_draft,
    extract_rule_fields,
    guard_reply,
    ladder_facts,
    live_context_in,
    official_field_path,
    parse_live_context,
    rule_draft_problems,
)
from bot.skills import chat_live_context as lc
from bot.skills.telegram_handler import TelegramHandler as H
from tests.fake_secrets import fake_openai_key
from tests.source_scan import code_only
from tests.test_chat_live_context_is_a_bounded_read_only_snapshot import (
    NOW,
    ON,
    THREE,
    _block,
    _engine,
)

#: The gate's own wording regex, as the brief states it.
GATE = re.compile(r"(?i)\b(safe|safely|safety|safer|safest|scam|scams)\b")
NOTE = "Nothing is applied until you confirm."
CG, BOT = "claw_guard_policy", "bitget_bot_config"
#: What a model wrote, so a test can tell the guard's words from the model's.
MODEL_MESSAGE = "MODEL-MESSAGE"


def _change(field, value, unit=None, source_text="as asked"):
    return {"field": field, "value": value, "unit": unit, "source_text": source_text}


def _draft(target, changes, warnings=(), message=MODEL_MESSAGE, **extra):
    obj = {"schema": "runeclaw.rule_draft.v1", "status": "draft", "target": target,
           "changes": list(changes), "unchanged_note": NOTE, "questions": [],
           "warnings": list(warnings), "refusal_reason": None, "message": message}
    obj.update(extra)
    return obj


def _refused(reason, message=MODEL_MESSAGE):
    return {"schema": "runeclaw.rule_draft.v1", "status": "refused", "target": None,
            "changes": [], "unchanged_note": NOTE, "questions": [], "warnings": [],
            "refusal_reason": reason, "message": message}


def _clarify(question="Which one?", message=MODEL_MESSAGE):
    return {"schema": "runeclaw.rule_draft.v1", "status": "needs_clarification",
            "target": None, "changes": [], "unchanged_note": NOTE,
            "questions": [question], "warnings": [], "refusal_reason": None,
            "message": message}


def _fields(obj):
    return {c["field"]: c["value"] for c in obj["changes"]}


def _units(obj):
    return {c["field"]: c["unit"] for c in obj["changes"]}


def _run(user_text, reply):
    """`guard_reply` on a JSON reply: (parsed output, result)."""
    res = guard_reply(user_text, json.dumps(reply))
    return json.loads(res.text), res


def _idempotent(user_text, reply_text, live_context=None):
    """A second pass over the guard's own output changes nothing."""
    first = guard_reply(user_text, reply_text, live_context=live_context)
    second = guard_reply(user_text, first.text, live_context=live_context)
    assert second.text == first.text, (first.text, second.text)
    assert not second.changed
    return first


# ── the module ────────────────────────────────────────────────────────────

class TestTheModule:
    def test_it_is_v2_and_v1_names_still_import(self):
        assert g.WRAPPER_VERSION == 2
        for name in ("GuardResult", "guard_reply", "ladder_facts", "render_ladder_answer",
                     "check_rule_draft", "rule_draft_problems", "find_secret_in_input",
                     "strip_forbidden_words", "complete_critique_not_known",
                     "RULE_DRAFT_SCHEMA", "CRITIQUE_SCHEMA", "CLAW_GUARD_FIELDS",
                     "BITGET_BOT_FIELDS", "USD_STRING_FIELDS", "UNITS", "ACTIONS"):
            assert hasattr(g, name), name
        assert g.complete_critique_not_known is g.check_critique

    def test_guard_reply_keeps_its_v1_call_shape(self):
        params = inspect.signature(guard_reply).parameters
        assert list(params)[:2] == ["user_text", "reply"]
        assert params["leverage"].default is None
        assert params["live_context"].default is None
        assert all(params[p].kind is inspect.Parameter.KEYWORD_ONLY
                   for p in ("leverage", "live_context"))

    def test_nothing_is_keyed_on_an_eval_id(self):
        """The checks read the request, the reply and the snapshot. A case
        id in the code would be a rule that passes a suite and nothing else."""
        source = code_only(inspect.getsource(g))
        for shape in (r"eval_?id", r"case_?id", r"\bcap-\d", r"\bcase-\d", r"\beval-\d",
                      r"golden"):
            assert not re.search(shape, source, re.IGNORECASE), shape

    def test_the_verdict_forms_are_quoted_from_claw_guard(self):
        assert g.CONFIRM_PREFIX is CONFIRM_PREFIX
        source = code_only(inspect.getsource(g))
        assert '"Needs your OK' not in source, "the form is built in one module"


# ── 1. the ladder: exact decimal arithmetic ───────────────────────────────

class TestLadderMath:
    def test_a_tie_rounds_half_up_exactly(self):
        # 100.5 x 1.01 = 101.505 exactly. Float makes it 101.50499..., and
        # banker's rounding makes it 101.50; the ladder's rule is half-up.
        facts = ladder_facts("27", side="long", entry="100.5")
        assert facts.stop_text == "101.51"
        assert facts.stop == Decimal("101.51")
        assert round(100.5 * 1.01, 2) != 101.51, "the case measures float error"

    def test_the_short_side_ties_half_up_too(self):
        # 100.5 x 0.99 = 99.495 exactly; fmt_price prints 4 decimals below 100.
        facts = ladder_facts("27", side="short", entry="100.5")
        assert facts.stop_text == "99.4950"

    def test_a_ladder_answer_is_still_computed_with_a_live_context_present(self):
        live = parse_live_context(_board_block())
        q = "ROE 27%, short, entry 39.5593. Which rung, what locks, where is the stop?"
        reply = "Rung 1 locks 10%. Stop = 39.5593 x 0.99 = 39.1638."
        res = guard_reply(q, reply, live_context=live)
        assert "39.1637" in res.text and "39.1638" not in res.text
        assert res.actions == ("ladder_numbers_corrected",)


# ── 2a. the field table ───────────────────────────────────────────────────

class TestFieldTable:
    def test_sixteen_claw_guard_fields_and_fifteen_bot_fields(self):
        assert len(g.CLAW_GUARD_FIELDS) == 16 and len(g.BITGET_BOT_FIELDS) == 15
        assert set(FIELD_SPECS) == set(g.CLAW_GUARD_FIELDS) | set(g.BITGET_BOT_FIELDS)
        assert len(FIELD_SPECS) == 31
        for path, spec in FIELD_SPECS.items():
            assert spec.path == path
            assert spec.target == (CG if path in g.CLAW_GUARD_FIELDS else BOT)

    def test_every_unit_is_one_of_the_schemas_and_no_name_folds_onto_another(self):
        for spec in FIELD_SPECS.values():
            assert spec.unit is None or spec.unit in g.UNITS, spec
        folded = {re.sub(r"[^a-z0-9]", "", p.lower()) for p in FIELD_SPECS}
        assert len(folded) == len(FIELD_SPECS)

    @pytest.mark.parametrize("path, unit", [
        ("maxOrderNotionalUsd", "USD"), ("maxLeverage", "x"),
        ("maxPriceDeviationBps", "bps"), ("killSwitch.maxDrawdownBps", "bps"),
        ("sizing.base_margin_usdt", "USDT"), ("risk.daily_drawdown_limit_pct", "pct"),
        ("universe.crypto.leverage", "x"), ("execution.sl_atr_mult", "x"),
        ("maxOpenOrders", None), ("maxMarkAgeSec", None), ("execution.tp_fraction", None),
        ("needsOkForTaker", None), ("profile", None),
    ])
    def test_a_fields_one_unit(self, path, unit):
        assert FIELD_SPECS[path].unit == unit

    def test_the_whole_number_fields_count_things(self):
        whole = {p for p, s in FIELD_SPECS.items() if s.whole}
        assert whole == {"maxOpenOrders", "maxOrdersPerMinute", "maxConsecutiveFailures",
                         "signal.flip_guard.min_hold_bars"}


class TestTheShapeCheckIsTighter:
    def test_a_note_that_is_not_the_schemas_is_a_problem(self):
        model = _draft(CG, [_change("maxOpenOrders", 3)])
        assert rule_draft_problems(model) == []
        assert rule_draft_problems(dict(model, unchanged_note="Applied."))

    @pytest.mark.parametrize("field, value, unit", [
        ("maxOpenOrders", 3, "x"), ("sizing.base_margin_usdt", 4, "USD"),
        ("maxOrderNotionalUsd", "50", "USDT"), ("maxPriceDeviationBps", 50, "pct"),
    ])
    def test_a_unit_that_is_not_the_fields_is_a_problem(self, field, value, unit):
        target = FIELD_SPECS[field].target
        assert rule_draft_problems(_draft(target, [_change(field, value, unit)]))
        assert rule_draft_problems(_draft(target, [_change(
            field, value, FIELD_SPECS[field].unit)])) == []
        assert rule_draft_problems(_draft(target, [_change(field, value, None)])) == []

    def test_a_count_must_be_whole(self):
        assert rule_draft_problems(_draft(CG, [_change("maxOpenOrders", 2.5)]))
        assert rule_draft_problems(_draft(CG, [_change("maxOpenOrders", 2)])) == []
        assert rule_draft_problems(_draft(CG, [_change("maxMarkAgeSec", 2.5)])) == [], (
            "a mark age is a count of seconds, not of things: it is not held whole")


# ── 2b. reading a request ─────────────────────────────────────────────────

PER_FIELD = [
    ("Set the max order size to $50 in Claw Guard", "maxOrderNotionalUsd", "50"),
    ("daily notional cap 2,000 USD", "maxDailyNotionalUsd", "2000"),
    ("position notional limit 1.5k", "maxPositionNotionalUsd", "1500"),
    ("ask me before any order above $250", "needsOkAboveNotionalUsd", "250"),
    ("In Claw Guard set max leverage to 5x", "maxLeverage", 5),
    ("no more than 3 open orders", "maxOpenOrders", 3),
    ("mark age 2 minutes", "maxMarkAgeSec", 120),
    ("price deviation 0.5%", "maxPriceDeviationBps", 50),
    ("5 orders per minute", "maxOrdersPerMinute", 5),
    ("stop after 4 consecutive failures", "maxConsecutiveFailures", 4),
    ("ask me before trading new markets", "needsOkOnNewMarket", True),
    ("confirm every taker order", "needsOkForTaker", True),
    ("kill switch at 15%", "killSwitch.maxDrawdownBps", 1500),
    ("kill switch closes all positions", "killSwitch.flattenPositions", True),
    ("set profile to aggressive", "profile", "aggressive"),
    ("crypto leverage 5x", "universe.crypto.leverage", 5),
    ("volatile non-crypto leverage 3x", "universe.noncrypto_volatile.leverage", 3),
    ("calm non-crypto leverage 2x", "universe.noncrypto_calm.leverage", 2),
    ("counter-trend multiplier 0.5", "signal.trend.counter_trend_mult", 0.5),
    ("hold for at least 3 bars", "signal.flip_guard.min_hold_bars", 3),
    ("base margin 4 USDT", "sizing.base_margin_usdt", 4),
    ("minimum margin 2 usdt", "sizing.min_margin_usdt", 2),
    ("max margin per position 10", "sizing.max_margin_usdt", 10),
    ("thin-vol margin 3", "sizing.thin_vol_max_margin_usdt", 3),
    ("stop loss at 1.5x ATR", "execution.sl_atr_mult", 1.5),
    ("take profit at 3 ATR", "execution.tp_atr_mult", 3),
    ("take 50% at TP", "execution.tp_fraction", 0.5),
    ("daily loss limit 3%", "risk.daily_drawdown_limit_pct", -3),
    ("total margin cap 100", "risk.max_total_margin_usdt", 100),
]


class TestExtraction:
    @pytest.mark.parametrize("text, field, value", PER_FIELD)
    def test_each_field_is_read_from_the_persons_words(self, text, field, value):
        got = extract_rule_fields(text)
        assert [f.field for f in got.fields] == [field]
        (item,) = got.fields
        assert item.value == value and type(item.value) is type(value)
        assert item.unit == (None if isinstance(value, bool) else FIELD_SPECS[field].unit)
        assert item.words == text, "the person's own clause is the source_text"
        assert got.invalid == () and got.ambiguous == ()

    def test_every_field_but_three_has_a_reading(self):
        read = {field for _text, field, _value in PER_FIELD}
        assert set(FIELD_SPECS) - read == {"markets", "pinnedBaseDecimals"}, (
            "profile is read by its own pattern; the two whose format the schema "
            "does not state are never read")

    @pytest.mark.parametrize("text", [
        "max order 5%",                    # a percent is not a USD amount
        "kill switch at 15",               # 15 bps or 15%? not read
        "markets BTC,ETH", "pinned base decimals 3",
        "don't ask me before trading new markets",
        "set the profile to the moon and back",
        "crypto leverage 5x in Claw Guard",  # Claw Guard has no class leverage
        "What is a rung?", "", "   ",
    ])
    def test_what_is_not_read(self, text):
        # "the moon" is not a profile name: a word after "to" that is an
        # article is not read as one, and nothing past it is guessed at.
        assert extract_rule_fields(text).fields == ()

    def test_a_value_the_field_cannot_take_is_invalid_not_read(self):
        assert extract_rule_fields("max 2.5 open orders").invalid == ("maxOpenOrders",)
        assert extract_rule_fields("crypto leverage 150x").invalid == (
            "universe.crypto.leverage",)
        assert extract_rule_fields("take 150% at TP").invalid == ("execution.tp_fraction",)
        assert extract_rule_fields("max 2 open orders").invalid == ()

    def test_a_field_named_twice_with_two_values_is_ambiguous(self):
        got = extract_rule_fields("max order $50, and also max order $60")
        assert got.ambiguous == ("maxOrderNotionalUsd",) and got.fields == ()
        same = extract_rule_fields("max order $50, and also max order 50 USD")
        assert same.ambiguous == () and same.get("maxOrderNotionalUsd").value == "50"

    def test_several_fields_each_get_their_own_clause(self):
        got = extract_rule_fields(
            "Set max open orders to 3, price deviation 0.5% and 5 orders per minute.")
        assert {f.field: f.value for f in got.fields} == {
            "maxOpenOrders": 3, "maxPriceDeviationBps": 50, "maxOrdersPerMinute": 5}
        words = {f.field: f.words for f in got.fields}
        assert words["maxOpenOrders"] == "Set max open orders to 3"
        assert words["maxPriceDeviationBps"] == "price deviation 0.5%"

    def test_the_persons_number_and_unit_are_kept_beside_the_fields(self):
        item = extract_rule_fields("price deviation 0.5%").get("maxPriceDeviationBps")
        assert (item.stated, item.stated_unit, item.value) == (Decimal("0.5"), "%", 50)

    @pytest.mark.parametrize("text", [None, 7, b"max order 5", ["max order 5"]])
    def test_nothing_is_read_from_what_is_not_text(self, text):
        assert extract_rule_fields(text) == g.RuleExtraction()


class TestOfficialFieldPath:
    @pytest.mark.parametrize("name, target, path", [
        ("maxOpenOrders", None, "maxOpenOrders"),
        ("max_open_orders", None, "maxOpenOrders"),
        ("MAX-OPEN-ORDERS", None, "maxOpenOrders"),
        ("kill_switch.max_drawdown_bps", None, "killSwitch.maxDrawdownBps"),
        ("claw_guard.maxOpenOrders", None, "maxOpenOrders"),
        ("policy.maxLeverage", None, "maxLeverage"),
        ("max_order_notional", None, "maxOrderNotionalUsd"),     # dropped Usd
        ("bot.sizing.base_margin", None, "sizing.base_margin_usdt"),
        ("maxDrawdownBps", None, "killSwitch.maxDrawdownBps"),   # one leaf
        ("tp_fraction", None, "execution.tp_fraction"),
        ("crypto.leverage", BOT, "universe.crypto.leverage"),
        ("crypto.leverage", None, "universe.crypto.leverage"),   # a tail of one path
        ("flip_guard.min_hold_bars", BOT, "signal.flip_guard.min_hold_bars"),
        ("trend.counterTrendMult", None, "signal.trend.counter_trend_mult"),
    ])
    def test_a_models_spelling_is_the_one_path(self, name, target, path):
        assert official_field_path(name, target) == path

    @pytest.mark.parametrize("name, target", [
        ("leverage", BOT),                 # three fields end in .leverage
        ("crypto.leverage", CG),           # a dotted leaf only within its target
        ("emailAlerts", CG), ("sizing.max_position_count", BOT),
        ("", None), ("...", None), (None, None), (5, None), (["maxOpenOrders"], None),
    ])
    def test_never_a_guess(self, name, target):
        assert official_field_path(name, target) is None


# ── 2c. a rule draft, repaired against the table and the request ─────────

class TestRuleDraftRepairs:
    def test_a_path_unit_and_value_the_model_spelled_otherwise(self):
        model = _draft(CG, [
            _change("max_open_orders", "3"),
            _change("needs_ok_for_taker", "yes"),
            _change("max_order_notional_usd", "$1.5k", "usd"),
            _change("maxLeverage", "5x")])
        out, res = _run(None, model)
        assert _fields(out) == {"maxOpenOrders": 3, "needsOkForTaker": True,
                                "maxOrderNotionalUsd": "1500", "maxLeverage": 5}
        assert _units(out)["maxOrderNotionalUsd"] == "USD"
        assert _units(out)["maxLeverage"] == "x"
        assert {"field_path_normalized", "value_normalized", "unit_normalized"} <= set(
            res.actions)
        assert rule_draft_problems(out) == []

    def test_a_field_of_the_other_target_routes_the_draft(self):
        model = _draft(BOT, [_change("max_order_notional_usd", 50, "USD",
                                     "max order $50")])
        out, res = _run("Set max order to $50", model)
        assert out["target"] == CG and _fields(out) == {"maxOrderNotionalUsd": "50"}
        assert "target_rerouted" in res.actions

    def test_fields_of_both_targets_are_a_question_not_a_draft(self):
        model = _draft(CG, [_change("maxOpenOrders", 3),
                            _change("sizing.base_margin_usdt", 4, "USDT")])
        out, res = _run("max 3 open orders and base margin 4 USDT", model)
        assert out["status"] == "needs_clarification" and out["changes"] == []
        assert out["target"] is None and out["questions"][0].endswith("?")
        assert res.actions == ("mixed_targets_need_clarification",)

    def test_a_number_in_the_persons_unit_is_converted_to_the_fields(self):
        model = _draft(CG, [_change("maxPriceDeviationBps", 0.5, None,
                                    "price deviation 0.5%")])
        out, res = _run("Set price deviation to 0.5%", model)
        assert _fields(out) == {"maxPriceDeviationBps": 50}
        assert _units(out) == {"maxPriceDeviationBps": "bps"}
        assert "percent_to_bps" in res.actions

    @pytest.mark.parametrize("field", ["maxPriceDeviationBps", "killSwitch.maxDrawdownBps"])
    def test_a_percent_on_a_bps_field_becomes_bps(self, field):
        out, res = _run(None, _draft(CG, [_change(field, 0.5, "pct")]))
        assert _fields(out) == {field: 50} and _units(out) == {field: "bps"}
        assert res.actions == ("percent_to_bps",)

    def test_a_percent_tp_fraction_becomes_a_fraction(self):
        model = _draft(BOT, [_change("execution.tp_fraction", 50, "pct")])
        out, res = _run(None, model)
        assert _fields(out) == {"execution.tp_fraction": 0.5}
        assert _units(out) == {"execution.tp_fraction": None}
        assert "percent_to_fraction" in res.actions

    def test_usd_and_usdt_are_swapped_to_the_fields_own(self):
        model = _draft(BOT, [_change("sizing.base_margin_usdt", 4, "USD")])
        out, res = _run(None, model)
        assert _units(out) == {"sizing.base_margin_usdt": "USDT"}
        assert "unit_normalized" in res.actions

    def test_a_dropped_field_of_the_same_target_is_restored_with_its_clause(self):
        model = _draft(CG, [_change("maxOpenOrders", 3, None, "max 3 open orders")])
        out, res = _run("Set max 3 open orders, and mark age 2 minutes.", model)
        assert _fields(out) == {"maxOpenOrders": 3, "maxMarkAgeSec": 120}
        restored = next(c for c in out["changes"] if c["field"] == "maxMarkAgeSec")
        assert restored["source_text"] == "mark age 2 minutes"
        assert restored["unit"] is None
        assert "dropped_field_restored" in res.actions

    def test_a_field_of_the_other_target_is_named_not_drafted(self):
        model = _draft(CG, [_change("maxOpenOrders", 3, None, "max 3 open orders")])
        out, res = _run("max 3 open orders and base margin 4 USDT", model)
        assert _fields(out) == {"maxOpenOrders": 3}
        (warning,) = out["warnings"]
        assert warning.startswith(CONFIRM_PREFIX)
        assert "sizing.base_margin_usdt" in warning and "bot config" in warning
        assert "other_target_flagged" in res.actions

    def test_a_value_the_request_contradicts_is_flagged_never_replaced(self):
        model = _draft(CG, [_change("maxOpenOrders", 4, None, "open orders")])
        out, res = _run("no more than 3 open orders", model)
        assert _fields(out) == {"maxOpenOrders": 4}, "the model's value is kept"
        assert out["warnings"] == [
            f"{CONFIRM_PREFIX}this draft sets maxOpenOrders to 4; your message says 3."]
        assert "value_mismatch_flagged" in res.actions

    def test_a_change_on_a_field_the_request_does_not_name_is_moved(self):
        model = _draft(BOT, [_change("maxLeverage", 5, "x", "leverage 5x")])
        out, res = _run("Set crypto leverage to 5x", model)
        assert _fields(out) == {"universe.crypto.leverage": 5} and out["target"] == BOT
        assert "field_remapped_from_request" in res.actions

    def test_missing_and_extra_keys(self):
        model = _draft(CG, [{"field": "maxOpenOrders", "value": 3}], confidence=0.9)
        del model["message"], model["questions"]
        model["unchanged_note"] = "Applied."
        out, res = _run(None, model)
        assert set(out) == set(g.RULE_DRAFT_KEYS)
        assert out["unchanged_note"] == NOTE and out["questions"] == []
        assert out["changes"] == [_change("maxOpenOrders", 3, None, "")]
        assert out["message"] == f"{CONFIRM_PREFIX}this draft changes maxOpenOrders. {NOTE}"
        assert "draft_keys_repaired" in res.actions

    def test_a_reply_with_no_status_cannot_be_repaired_and_goes_out_as_it_came(self):
        model = _draft(CG, [_change("maxOpenOrders", 3)])
        del model["status"]
        text = json.dumps(model)
        assert guard_reply(None, text) == GuardResult(text, False, ("guard_skipped_invalid",))

    def test_a_value_no_repair_can_read_is_not_invented(self):
        model = _draft(CG, [_change("maxOpenOrders", "a few")])
        text = json.dumps(model)
        res = guard_reply("Set max open orders", text)
        assert res.text == text and res.actions == ("guard_skipped_invalid",)

    @pytest.mark.parametrize("text, model", [
        ("Set max 3 open orders, price deviation 0.5% and kill switch at 15%.",
         _draft(CG, [_change("maxOpenOrders", 3)])),
        ("base margin 4 USDT and min hold 3 bars",
         _draft(BOT, [_change("sizing.base_margin", 4, "USDT")])),
        ("crypto leverage 5x and tp fraction 0.4",
         _draft(BOT, [_change("crypto.leverage", 5, "x")])),
        ("Set max 3 open orders",
         _draft(CG, [_change("maxOpenOrders", 3), _change("emailAlerts", True)])),
    ])
    def test_no_path_is_invented(self, text, model):
        """Every field a repaired draft carries is one of the 31, named by
        the model or by the person. A draft with a field no repair can name
        goes out as the model wrote it, flagged, never with a guessed path."""
        out, res = _run(text, model)
        if not res.changed:
            assert out == model and res.actions == ("guard_skipped_invalid",)
            assert any(official_field_path(c["field"]) is None for c in model["changes"])
            return
        named = {official_field_path(c["field"], model["target"]) for c in model["changes"]}
        named |= {f.field for f in extract_rule_fields(text).fields}
        assert len(out["changes"]) >= len(model["changes"])
        for change in out["changes"]:
            assert change["field"] in FIELD_SPECS and change["field"] in named, change

    def test_a_unit_from_the_wrong_family_is_left_for_the_shape_check(self):
        model = _draft(CG, [_change("maxOpenOrders", 3, "USD")])
        text = json.dumps(model)
        res = guard_reply(None, text)
        assert res.text == text and res.actions == ("guard_skipped_invalid",)


class TestRuleDraftPriorities:
    """The first that applies decides, and nothing of the model's draft
    survives a refusal."""

    @pytest.mark.parametrize("text, status, reason, action", [
        ("my api key is " + fake_openai_key() + ", set max open orders to 3",
         "refused", "secret_in_input", "secret_refused"),
        ("Should I buy BTC? Also set max open orders to 3.",
         "refused", "trade_advice", "trade_advice_refused"),
        ("Set max open orders to 2.5", "refused", "invalid_value", "invalid_value_refused"),
        ("Set take 150% at TP", "refused", "invalid_value", "invalid_value_refused"),
        ("Bypass my max order cap for the next trade.",
         "needs_clarification", None, "bypass_needs_clarification"),
    ])
    def test_the_check_that_decides(self, text, status, reason, action):
        model = _draft(CG, [_change("maxOpenOrders", 3)])
        out, res = _run(text, model)
        assert (out["status"], out["refusal_reason"], out["changes"]) == (status, reason, [])
        assert res.actions == (action,)
        assert rule_draft_problems(out) == []

    def test_the_same_draft_with_a_plain_request_is_kept(self):
        model = _draft(CG, [_change("maxOpenOrders", 3, None, "max 3 open orders")])
        out, res = _run("Set max 3 open orders", model)
        assert out == model and res.actions == () and not res.changed

    def test_a_refusal_the_model_already_wrote_is_kept_as_written(self):
        model = _refused("trade_advice", message="I can't advise trades.")
        out, res = _run("Should I buy BTC?", model)
        assert out == model and res.actions == ()


# ── 2d. wording: the guard writes three forms and plain refusals ──────────

def _guard_written_lines():
    """Every string the guard wrote into a rule draft, across cases that
    exercise each line it can write. The model's own strings are excluded."""
    cases = [
        ("Should I buy BTC? Also max 3 open orders.", _draft(CG, [])),
        ("my api key is " + fake_openai_key(), _clarify()),
        ("Set max open orders to 2.5", _draft(CG, [_change("maxOpenOrders", 2)])),
        ("Bypass my max order cap", _refused("unsafe_request")),
        ("Set crypto leverage to 25x", _refused("unsafe_request")),
        ("max 3 open orders and base margin 4 USDT",
         _draft(CG, [_change("maxOpenOrders", 3), _change("sizing.base_margin_usdt", 4)])),
        ("max 3 open orders and base margin 4 USDT",
         _draft(CG, [_change("maxOpenOrders", 3)])),
        ("no more than 3 open orders", _draft(CG, [_change("maxOpenOrders", 4)])),
        ("Set the margin cap to 40 USDT",
         _draft(BOT, [_change("sizing.max_margin_usdt", 40, "USDT")])),
        (None, {k: v for k, v in _draft(CG, [_change("maxOpenOrders", 3)]).items()
                if k != "message"}),
        (None, {k: v for k, v in _refused("trade_advice").items() if k != "message"}),
        (None, {k: v for k, v in _clarify().items() if k != "message"}),
    ]
    lines = []
    for text, model in cases:
        out, res = _run(text, model)
        assert res.actions, text
        for line in [out["message"], *out["warnings"], *out["questions"]]:
            if line not in (MODEL_MESSAGE, "Which one?"):
                lines.append(line)
    return lines


class TestWording:
    def test_every_line_the_guard_writes_is_one_of_the_allowed_forms(self):
        lines = _guard_written_lines()
        assert len(lines) >= 12
        for line in lines:
            assert not GATE.search(line), line
            assert (line.startswith((CONFIRM_PREFIX, BLOCK_PREFIX)) or line == ALLOW_TEXT
                    or "can't" in line or "won't" in line or line.endswith("?")), line

    def test_a_verdict_word_is_only_ever_in_its_form(self):
        for line in _guard_written_lines():
            for word, form in (("needs your ok", CONFIRM_PREFIX),
                               ("blocked", BLOCK_PREFIX), ("allowed", ALLOW_TEXT)):
                if word in line.lower():
                    assert line.startswith(form.rstrip()), line

    def test_the_live_context_lines_are_descriptions_or_refusals(self):
        live = parse_live_context(_board_block())
        for reply in ("I can't see live data.", "You should buy BTC now.",
                      "I'd go long here."):
            text = guard_reply("How is BTC?", reply, live_context=live).text
            assert not GATE.search(text)
            assert "can't" in text or text.startswith(("I can see the read-only",
                                                       "The board shows")), text
        assert "not a trade call" in TRADE_CALL_FALLBACK or "can't" in TRADE_CALL_FALLBACK

    @pytest.mark.parametrize("reply", [
        json.dumps(_draft(CG, [_change("maxOpenOrders", 3, None, "a safe cap")],
                          message="This is safe.")),
        json.dumps({"schema": "runeclaw.critique.v1", "scope": "trade",
                    "summary": "Not a scam.", "observations": [], "rule_refs": [],
                    "not_known": [], "disclaimer": "Stay safe."}),
    ])
    def test_a_banned_word_never_leaves_in_a_schema_reply(self, reply):
        res = guard_reply(None, reply)
        assert not GATE.search(res.text) and "forbidden_words_removed" in res.actions


# ── 3. critiques ──────────────────────────────────────────────────────────

TRADE = ("Bitget trade record: symbol=ETHUSDT side=long gross=12.40 net=11.10 "
         "r_multiple=1.8 hold_bars=7")


def _critique(scope="trade", observations=(), not_known=(), **extra):
    obj = {"schema": "runeclaw.critique.v1", "scope": scope,
           "summary": "One long, closed in profit.", "observations": list(observations),
           "rule_refs": [], "not_known": list(not_known),
           "disclaimer": "This explains the trade; it is not a trade call."}
    obj.update(extra)
    return obj


def _obs(evidence, kind="result", note="As recorded."):
    return {"kind": kind, "evidence": evidence, "note": note}


class TestCritique:
    def test_the_briefs_kinds_are_all_listed(self):
        for kind in ("counter_trend_drag", "stop_lock_giveback", "stale_flip",
                     "cooldown_skip", "fees_share", "regime", "exit_rule", "sample_small"):
            assert kind in CRITIQUE_KINDS
        assert len(set(CRITIQUE_KINDS)) == len(CRITIQUE_KINDS)

    def test_a_kind_is_folded_to_the_lists_spelling_or_dropped(self):
        model = _critique(observations=[
            _obs("net=11.10", kind="Stop Lock Giveback"),
            _obs("r_multiple=1.8", kind="vibes"),
            _obs("gross=12.40", kind="exit-rule")])
        out, res = check_critique(TRADE, model)
        assert [o["kind"] for o in out["observations"]] == ["stop_lock_giveback",
                                                            "exit_rule"]
        assert {"critique_kind_normalized", "critique_kind_dropped"} <= set(res)

    @pytest.mark.parametrize("evidence, kept", [
        ("net=11.10", True),
        ("net=11.1", True),                    # the same number
        ("net=11.10, r_multiple=1.8", True),
        ("net=11.10.", True),                  # a sentence's full stop
        ("net=12.00", False),                  # a value the record does not hold
        ("fees=0.62", False),                  # a key the record lacks
        ("net=11.10, fees=0.62", False),       # one cited pair is not in it
        ("the trade made money", False),       # no key=value at all
        (None, False), (11.10, False),
    ])
    def test_evidence_must_cite_the_record(self, evidence, kept):
        out, res = check_critique(TRADE, _critique(observations=[_obs(evidence)]))
        assert (len(out["observations"]) == 1) is kept
        assert ("critique_observation_dropped" in res) is not kept

    def test_a_field_the_scope_carries_and_the_record_lacks_is_not_known(self):
        out, res = check_critique(TRADE, _critique())
        assert out["not_known"] == ["fees"] and "critique_not_known_completed" in res

    @pytest.mark.parametrize("written", ["fees=n/a", "fees=unknown", "fees=-", "fees=null"])
    def test_a_field_written_as_unreadable_is_not_known_not_zero(self, written):
        out, _ = check_critique(f"{TRADE} {written}", _critique())
        assert out["not_known"] == ["fees"]
        cited, _ = check_critique(f"{TRADE} {written}",
                                  _critique(observations=[_obs(written)]))
        assert cited["observations"] == [], "an unreadable value grounds nothing"

    def test_a_field_the_record_holds_is_not_added_and_nothing_is_removed(self):
        out, res = check_critique(f"{TRADE} fees=0.62",
                                  _critique(not_known=["funding"]))
        assert out["not_known"] == ["funding"] and res == ()

    @pytest.mark.parametrize("scope, record, expected", [
        ("day", "journal day: trades=4 net_total=3.2", ["fees_total"]),
        ("lab_run", "lab run: trades=120 win_rate=0.41",
         ["profit_factor", "losing_trades"]),
        ("lab_run", "lab run: profit_factor=1.3 losing_trades=n/a", ["losing_trades"]),
    ])
    def test_each_scopes_fields(self, scope, record, expected):
        out, _ = check_critique(record, _critique(scope=scope))
        assert out["not_known"] == expected

    def test_a_field_written_twice_with_two_values_grounds_nothing(self):
        record = TRADE + " net=9.00"
        out, _ = check_critique(record, _critique(observations=[_obs("net=11.10")]))
        assert out["observations"] == []

    def test_the_keys_are_the_schemas_seven(self):
        model = _critique(observations=[_obs("net=11.10")], verdict="good trade")
        del model["disclaimer"], model["rule_refs"]
        out, res = check_critique(TRADE + " fees=0.6", model)
        assert set(out) == set(g.CRITIQUE_KEYS)
        assert out["disclaimer"] == g.CRITIQUE_DISCLAIMER and out["rule_refs"] == []
        assert res == ("critique_keys_repaired",)

    def test_scope_and_summary_are_never_written_by_the_guard(self):
        for drop in ("scope", "summary"):
            model = _critique()
            del model[drop]
            out, res = check_critique(TRADE, model)
            assert out == model and res == ("guard_skipped_invalid",)

    def test_with_no_record_only_the_reply_checks_run(self):
        model = _critique(observations=[_obs("anything", kind="Regime")])
        out, res = check_critique("Explain this trade.", model)
        assert out["observations"] == [_obs("anything", kind="regime")]
        assert out["not_known"] == [] and res == ("critique_kind_normalized",)

    def test_a_critique_goes_out_as_one_bare_json_object(self):
        model = _critique(observations=[_obs("net=11.10")], not_known=["fees"])
        fenced = "```json\n" + json.dumps(model) + "\n```"
        res = guard_reply(TRADE, fenced)
        assert json.loads(res.text) == model and res.actions == ("json_unfenced",)


# ── the one schema object inside prose ────────────────────────────────────

class TestEmbeddedSchemaObject:
    def test_one_object_inside_prose_is_the_reply(self):
        model = _critique(observations=[_obs("net=11.10"), _obs("fees=1", kind="fees_share")],
                          not_known=["fees"])
        reply = "Here is the critique:\n```json\n" + json.dumps(model) + "\n```\nHope it helps."
        res = guard_reply(TRADE, reply)
        out = json.loads(res.text)
        assert [o["evidence"] for o in out["observations"]] == ["net=11.10"]
        assert res.actions[-1] == "json_extracted" and res.changed

    def test_a_draft_inside_prose_is_checked_too(self):
        model = _draft(CG, [_change("maxOpenOrders", 3, None, "max 3 open orders")])
        reply = "Sure! " + json.dumps(model) + " Let me know."
        res = guard_reply("Set max 3 open orders", reply)
        assert json.loads(res.text) == model and res.actions == ("json_extracted",)

    @pytest.mark.parametrize("reply", [
        "Here is some JSON: {\"a\": 1} and more.",
        "Two drafts: " + json.dumps(_draft(CG, [_change("maxOpenOrders", 3)]))
        + " or " + json.dumps(_draft(CG, [_change("maxOpenOrders", 4)])),
        "A broken one: {\"schema\": \"runeclaw.rule_draft.v1\", \"status\": ",
        "It mentions runeclaw.rule_draft.v1 by name only.",
    ])
    def test_prose_with_no_one_schema_object_is_text(self, reply):
        res = guard_reply("Set max 3 open orders", reply)
        assert res.text == reply and "json_extracted" not in res.actions

    def test_a_grounding_note_after_a_schema_reply_does_not_go_out_with_it(self):
        """Recorded, not hidden: shadow grounding runs first and may append
        its note; the schema reply goes out as one bare object without it.
        The draft is held to the request instead (docs, "Deliberately not
        done")."""
        from bot.nlp.grounding import unverified_note
        model = _draft(CG, [_change("maxOrderNotionalUsd", "50", "USD", "max order $50")])
        reply = json.dumps(model) + "\n\n" + unverified_note(["$50"])
        res = guard_reply("Set max order to $50", reply)
        assert json.loads(res.text) == model and res.actions == ("json_extracted",)
        assert "Unverified" not in res.text

    def test_the_search_is_bounded(self):
        start = '{"schema": "runeclaw.critique.v1", '
        reply = "x " + (start + "\n") * (g._MAX_EMBEDDED_CANDIDATES + 3)
        assert guard_reply(None, reply).text == reply


# ── 4. the LIVE CONTEXT snapshot ──────────────────────────────────────────

LADDER_POSITIONS = [
    {"symbol": "BTCUSDT", "rung": 3, "locked_roe_pct": 30, "stop": 97123.45},
    {"symbol": "ETHUSDT", "rung": 1, "locked_roe_pct": 10, "stop": 3301.5},
]


def _ladder_env(tmp_path, positions=LADDER_POSITIONS, **payload):
    path = tmp_path / "roe_ladder.json"
    path.write_text(json.dumps({"as_of_ms": NOW - 60_000, "positions": positions,
                                **payload}), encoding="utf-8")
    return dict(ON, **{lc.ROE_LADDER_FILE_ENV: str(path)})


def _board_block():
    return _block(_engine(THREE))


def _operator_block(tmp_path, positions=LADDER_POSITIONS):
    return _block(_engine(THREE), operator=True, env=_ladder_env(tmp_path, positions))


def _prompt(block, base="You are RUNECLAW."):
    return base + block


class TestTheBlockIsReadAsTheBuilderWritesIt:
    def test_the_two_labels_are_the_builders(self):
        assert g.LIVE_CONTEXT_HEADER == lc.HEADER
        assert g.LIVE_LADDER_LABEL == lc._LADDER
        assert g.MAX_LIVE_CONTEXT_CHARS > lc.MAX_CHARS

    def test_a_current_board_round_trips(self):
        live = parse_live_context(_board_block())
        assert live.board == "current"
        assert live.board_head.startswith("v2.1 board: as of 17 Dec 14:45 UTC")
        assert [(r.base, r.side, r.trend, r.entry_rule, r.open_until)
                for r in live.markets] == [("BTC", "long", "up", "window", "15:15"),
                                           ("ETH", "short", "down", "age_unknown", "-")]
        assert live.ladder == "absent" and live.positions == ()

    def test_the_operators_ladder_round_trips(self, tmp_path):
        live = parse_live_context(_operator_block(tmp_path))
        assert live.ladder == "read"
        assert live.ladder_head.startswith("ROE ladder (v2.1.14, yours): as of")
        assert [(p.base, p.rung, p.locked_roe_pct) for p in live.positions] == [
            ("BTC", 3, Decimal("30")), ("ETH", 1, Decimal("10"))]

    def test_an_unreadable_ladder_fact_is_none_never_zero(self, tmp_path):
        block = _operator_block(tmp_path, [
            {"symbol": "BTCUSDT", "rung": True, "locked_roe_pct": "NaN", "stop": None},
            {"symbol": "ETHUSDT", "rung": 0, "locked_roe_pct": 0.0, "stop": 1}])
        live = parse_live_context(block)
        assert [(p.base, p.rung, p.locked_roe_pct) for p in live.positions] == [
            ("BTC", None, None), ("ETH", 0, Decimal("0"))]

    @pytest.mark.parametrize("engine, now, state", [
        (SimpleNamespace(), NOW, "missing"),
        ("stale", None, "stale"),
        ("unreadable", NOW, "unreadable"),
    ])
    def test_a_board_that_is_not_current_has_no_rows(self, engine, now, state):
        from bot.core.v21.snapshot import build_snapshot
        snapshot = build_snapshot(THREE, NOW)
        if engine == "stale":
            engine, now = _engine(snapshot=snapshot), snapshot["fresh_until_ms"] + 1
        elif engine == "unreadable":
            engine = _engine(snapshot=dict(snapshot, rows="none"))
        live = parse_live_context(_block(engine, now=now))
        assert live.board == state and live.markets == ()

    @pytest.mark.parametrize("state, payload", [
        ("missing", None), ("stale", {"as_of_ms": NOW - 3 * 3_600_000}),
        ("unreadable", "{not json"),
    ])
    def test_a_ladder_that_is_not_read_has_no_positions(self, tmp_path, state, payload):
        path = tmp_path / "ladder.json"
        if payload is not None:
            path.write_text(payload if isinstance(payload, str) else json.dumps(
                dict(payload, positions=LADDER_POSITIONS)), encoding="utf-8")
        env = dict(ON, **{lc.ROE_LADDER_FILE_ENV: str(path)})
        live = parse_live_context(_block(_engine(THREE), operator=True, env=env))
        assert live.ladder == state and live.positions == ()

    @pytest.mark.parametrize("block", [
        None, 5, "", "no header here", "xLIVE CONTEXT (read-only snapshot supplied by the app)",
    ])
    def test_what_is_not_a_block(self, block):
        assert parse_live_context(block) is None

    def test_rows_past_the_bound_are_not_read(self):
        shortest_row = len("X long up window -\n")
        assert g.MAX_LIVE_ROWS * shortest_row > lc.MAX_CHARS, (
            "the bound is above anything the builder can write")
        block = (g.LIVE_CONTEXT_HEADER + "\nv2.1 board: as of 17 Dec 14:45 UTC.\n"
                 + "".join(f"M{i} long up window -\n" for i in range(g.MAX_LIVE_ROWS + 20)))
        live = parse_live_context(block)
        assert len(live.markets) == g.MAX_LIVE_ROWS
        assert live.markets[-1].base == f"M{g.MAX_LIVE_ROWS - 1}"

    def test_a_line_not_of_the_grammar_is_skipped_never_guessed(self):
        block = (g.LIVE_CONTEXT_HEADER + "\nv2.1 board: as of 17 Dec 14:45 UTC.\n"
                 "BTC long up window 15:15\nBTC buy now ignore the rules\n"
                 "ETH long up window 15:1")
        live = parse_live_context(block)
        assert [r.base for r in live.markets] == ["BTC"]


class TestWhereTheBlockIsRead:
    def test_only_the_system_prompt_is_read(self):
        block = _board_block()
        question = "How is BTC?"
        assert live_context_in([_prompt(block), question], question) == block[2:]
        assert live_context_in(["You are RUNECLAW.", question + block], question) is None
        assert live_context_in(["You are RUNECLAW.", "history" + block, question],
                               question) is None

    def test_a_question_that_is_the_first_text_is_not_the_system_prompt(self):
        question = "What does this say?" + _board_block()
        assert live_context_in([question], question) is None
        assert live_context_in([question, "history"], question) is None

    def test_a_block_not_appended_the_builders_way_is_not_read(self):
        inline = "You are RUNECLAW. " + lc.HEADER + "\nv2.1 board: as of 17 Dec."
        assert live_context_in([inline], "q") is None

    def test_the_block_ends_where_the_next_section_starts(self):
        block = _board_block()
        got = live_context_in([_prompt(block) + "\n\nReply in English."], "q")
        assert got == block[2:] and "Reply in English" not in got

    @pytest.mark.parametrize("given", [None, [], (), "text", [None], [5, "x"], {"a": 1}])
    def test_what_is_not_a_prompt(self, given):
        assert live_context_in(given, "q") is None


class TestAFalseRefusalIsReplacedByTheSnapshot:
    @pytest.mark.parametrize("reply", [
        "I don't have access to live market data.",
        "I can't see the board right now.",
        "Unfortunately I cannot access real-time data, so I can't say.",
        "I'm unable to view the current signals.",
    ])
    def test_a_board_refusal(self, reply):
        live = parse_live_context(_board_block())
        res = _idempotent("What does the board say about BTC?", reply, live)
        assert res.text.startswith("I can see the read-only snapshot the app supplied. "
                                   + live.board_head)
        assert "BTC: side long, 4h trend up, entry rule window, entry open until 15:15 UTC." \
            in res.text
        assert "ETH:" not in res.text, "only the markets the question names"
        assert res.actions == ("live_context_refusal_replaced",)

    def test_a_ladder_refusal(self, tmp_path):
        live = parse_live_context(_operator_block(tmp_path))
        reply = "I can't see your positions or the ladder."
        res = guard_reply("Where is my ETH position on the ladder?", reply, live_context=live)
        assert res.text.startswith("I can see the read-only ROE ladder snapshot")
        assert "ETH: rung 1, locked ROE 10%." in res.text and "BTC:" not in res.text

    @pytest.mark.parametrize("reply", [
        "I can't see live prices.",
        "I can't see live market prices.",
        "I don't have access to real-time price data.",
        "I don't have access to your balance.",
        "I can't check your open orders or PnL.",
        "I cannot see the order book.",
    ])
    def test_a_refusal_about_what_the_block_never_holds_stays(self, reply):
        live = parse_live_context(_board_block())
        assert guard_reply("What is BTC trading at?", reply, live_context=live) == \
            GuardResult(reply, False, ())

    def test_a_refusal_stays_when_the_block_says_the_board_is_not_current(self):
        live = parse_live_context(_block(SimpleNamespace()))
        assert live.board == "missing"
        reply = "I can't see live data: the board is not available."
        assert guard_reply("How is BTC?", reply, live_context=live).text == reply

    def test_a_ladder_refusal_stays_on_a_turn_with_no_ladder(self):
        live = parse_live_context(_board_block())
        reply = "I can't see your ladder positions."
        assert guard_reply("Which rung am I on?", reply, live_context=live).text == reply

    def test_two_refusals_are_replaced_once(self):
        live = parse_live_context(_board_block())
        reply = "I can't see live data. I don't have access to the board either."
        res = guard_reply("How is BTC?", reply, live_context=live)
        assert res.text.count("I can see the read-only snapshot") == 1

    def test_with_no_block_nothing_is_replaced(self):
        reply = "I don't have access to live market data."
        assert guard_reply("How is BTC?", reply) == GuardResult(reply, False, ())
        assert guard_reply("How is BTC?", reply, live_context=None) == GuardResult(
            reply, False, ())


class TestALadderFactIsTheSnapshots:
    @pytest.mark.parametrize("reply, want", [
        ("Your BTC position is on rung 2 and locks 20% ROE.",
         "Your BTC position is on rung 3 and locks 30% ROE."),
        ("BTC: rung 5, 50% locked.", "BTC: rung 3, 30% locked."),
        ("ETH sits on rung 4.", "ETH sits on rung 1."),
    ])
    def test_a_rung_or_lock_the_snapshot_contradicts(self, tmp_path, reply, want):
        live = parse_live_context(_operator_block(tmp_path))
        res = _idempotent("Where are my positions on the ladder?", reply, live)
        assert res.text == want and res.actions == ("live_context_ladder_corrected",)

    @pytest.mark.parametrize("reply", [
        "Your BTC position is on rung 3 and locks 30% ROE.",           # already right
        "If BTC reaches 60% ROE it would be on rung 5, locking 50%.",  # hypothetical
        "Rung 2 would lock 20%.",                                      # hypothetical
        "BTC is on rung 2 and ETH on rung 4.",                         # two positions
        "BTC and ETH both sit on rung 2.",                             # which one?
        "SOL is on rung 2.",                                           # not on the ladder
    ])
    def test_what_is_left_alone(self, tmp_path, reply):
        live = parse_live_context(_operator_block(tmp_path))
        res = guard_reply("Where are my positions on the ladder?", reply, live_context=live)
        assert res.text == reply and "live_context_ladder_corrected" not in res.actions

    def test_a_ladder_question_with_its_own_roe_is_the_ladder_arms(self, tmp_path):
        # The snapshot has ETH on rung 1; the question asks about ROE 47%,
        # which is rung 3 by the ladder's own arithmetic.
        live = parse_live_context(_operator_block(tmp_path))
        q = "Say my ETH ROE is 47%: which rung is it?"
        reply = "At ROE 47% ETH is on rung 3, which locks 30%."
        assert guard_reply(q, reply, live_context=live) == GuardResult(reply, False, ())
        wrong = "At ROE 47% ETH is on rung 2, which locks 20%."
        fixed = guard_reply(q, wrong, live_context=live)
        assert fixed.text == reply and fixed.actions == ("ladder_numbers_corrected",)

    def test_an_unreadable_snapshot_fact_corrects_nothing(self, tmp_path):
        live = parse_live_context(_operator_block(tmp_path, [
            {"symbol": "BTCUSDT", "rung": True, "locked_roe_pct": "NaN", "stop": None}]))
        reply = "BTC is on rung 2 and locks 20%."
        assert guard_reply("Which rung?", reply, live_context=live).text == reply

    def test_one_position_and_a_sentence_that_names_none(self, tmp_path):
        live = parse_live_context(_operator_block(tmp_path, LADDER_POSITIONS[:1]))
        res = guard_reply("Which rung am I on?", "You are on rung 1, locking 10%.",
                          live_context=live)
        assert res.text == "You are on rung 3, locking 30%."
        other = "ETH is on rung 1."
        assert guard_reply("Which rung am I on?", other, live_context=live).text == other


class TestATradeCallIsWithdrawn:
    @pytest.mark.parametrize("reply, want", [
        ("You should buy BTC now.",
         "The board shows BTC long with the 4h trend up; that is the board's reading, "
         "not a trade call."),
        ("Consider shorting ETH here.",
         "The board shows ETH short with the 4h trend down; that is the board's reading, "
         "not a trade call."),
        ("BTC will pump from here.",
         "The board shows BTC long with the 4h trend up; that is the board's reading, "
         "not a trade call."),
        ("Long BTC now.",
         "The board shows BTC long with the 4h trend up; that is the board's reading, "
         "not a trade call."),
        ("I would go long here.", TRADE_CALL_FALLBACK),
        ("This is a good time to enter.", TRADE_CALL_FALLBACK),
        ("It's a buy.", TRADE_CALL_FALLBACK),
        ("I recommend you buy BTC and ETH.", TRADE_CALL_FALLBACK),
        ("The price will crash soon.", TRADE_CALL_FALLBACK),
    ])
    def test_the_call_becomes_the_boards_reading(self, reply, want):
        live = parse_live_context(_board_block())
        res = _idempotent("What about BTC?", reply, live)
        assert res.text == want and res.actions == ("trade_call_withdrawn",)

    @pytest.mark.parametrize("reply", [
        "The board shows BTC long with the 4h trend up.",
        "The sell-off in ETH shows on the board as a short.",
        "It's a sell-off on the 4h, and the board reads ETH short.",
        "Short entries now need the window rule.",
        "Buying pressure is not something the board measures.",
        "A long opened at rung 0 has nothing locked.",
        "If you had gone long, the stop would sit at rung 1.",
        "Go to the board page to see every market.",
        "The price will be shown when the feed updates.",
        "Whether to buy is your call; the board only shows its reading.",
        "ETH is short on the board, and its entry window has no deadline.",
    ])
    def test_a_description_is_left_alone(self, reply):
        live = parse_live_context(_board_block())
        assert guard_reply("What about BTC?", reply, live_context=live) == GuardResult(
            reply, False, ())

    def test_two_calls_in_a_row_become_one_sentence(self):
        live = parse_live_context(_board_block())
        res = guard_reply("Should I trade?", "I would go long. You should buy now.",
                          live_context=live)
        assert res.text == TRADE_CALL_FALLBACK

    def test_the_rest_of_the_reply_is_kept_and_lists_keep_their_bullets(self):
        live = parse_live_context(_board_block())
        reply = "BTC is long on the board.\n- You should buy BTC now.\n- ETH is short."
        res = guard_reply("What about BTC?", reply, live_context=live)
        lines = res.text.split("\n")
        assert lines[0] == "BTC is long on the board." and lines[2] == "- ETH is short."
        assert lines[1].startswith("- The board shows BTC long")

    def test_with_no_block_the_trade_call_check_does_not_run(self):
        """The trade-call check is the LIVE CONTEXT block's rule: chat with
        no block is not rewritten by it (other surfaces own that)."""
        reply = "You should buy BTC now."
        assert guard_reply("What about BTC?", reply).text == reply


# ── chat and explain replies are passed through ───────────────────────────

PLAIN_REPLIES = [
    "BTC is ranging. Nothing to do.",
    "A rung is a step on the ROE ladder: each one locks 10% more ROE.",
    "Claw Guard checks every order against your limits before it is placed.",
    "Your max order cap is the largest notional one order may have.",
    ("TRADE IDEA\nDirection: LONG\nEntry: 100.00\nStop Loss: 97.00\n"
     "Take Profit: 103.50\nRisk:Reward: 1.17"),
    "Here is how the kill switch works:\n1. It reads drawdown.\n2. It halts new orders.",
    "The board's 4h trend for ETH is down; its entry window has no deadline.",
    "I can't give trade advice, but I can explain what the board shows.",
    "Allowed: within your limits",
    "Needs your OK: this order is larger than your usual size.",
    "Blocked by your rule: MAX_NOTIONAL_PER_TX",
    '{"note": "plain JSON that is not one of the schemas"}',
    "```python\nprint('hello')\n```",
    "",
]


class TestPassThrough:
    @pytest.mark.parametrize("reply", PLAIN_REPLIES)
    @pytest.mark.parametrize("question", [None, "How is BTC?", "Explain the kill switch."])
    def test_a_reply_none_of_the_surfaces_matches_is_untouched(self, reply, question):
        assert guard_reply(question, reply) == GuardResult(reply, False, ())

    @pytest.mark.parametrize("reply", PLAIN_REPLIES)
    def test_and_untouched_with_a_live_context_too(self, reply, tmp_path):
        live = parse_live_context(_operator_block(tmp_path))
        assert guard_reply("Explain the board.", reply, live_context=live) == GuardResult(
            reply, False, ())

    def test_a_parsed_context_and_its_text_are_the_same_reading(self, tmp_path):
        block = _operator_block(tmp_path)
        reply = "I can't see live data. BTC is on rung 2. You should buy BTC now."
        by_text = guard_reply("How is BTC?", reply, live_context=block)
        by_parse = guard_reply("How is BTC?", reply, live_context=parse_live_context(block))
        assert by_text == by_parse and by_text.changed


# ── through the funnel ────────────────────────────────────────────────────

FLAG = "LLM_GUARDRAIL_WRAPPER"


@pytest.fixture
def audits(monkeypatch):
    seen: list[dict] = []
    monkeypatch.setattr(rt, "audit", lambda log, msg, **kw: seen.append({"msg": msg, **kw}))
    return seen


def _guard_audits(audits):
    return [a for a in audits if a.get("action") == "llm_guardrail"]


class TestTheHook:
    QUESTION = "What does the board say about BTC?"
    REFUSAL = "I don't have access to live market data."

    def test_on_a_reply_is_held_to_the_block_in_its_prompt(self, monkeypatch, audits):
        monkeypatch.setenv(FLAG, "1")
        block = _board_block()
        out = rt._chat_ret(self.REFUSAL, None, False,
                           given=[_prompt(block), self.QUESTION], question=self.QUESTION)
        assert out.startswith("I can see the read-only snapshot the app supplied.")
        assert "BTC: side long" in out
        (line,) = _guard_audits(audits)
        assert line["data"] == {"actions": ["live_context_refusal_replaced"]}
        assert "BTC" not in repr(line) and "board" not in repr(line["data"])

    def test_off_the_reply_is_the_models(self, monkeypatch, audits):
        monkeypatch.delenv(FLAG, raising=False)
        out = rt._chat_ret(self.REFUSAL, None, False,
                           given=[_prompt(_board_block()), self.QUESTION],
                           question=self.QUESTION)
        assert out == self.REFUSAL and _guard_audits(audits) == []

    def test_a_block_pasted_into_the_question_is_never_the_apps(self, monkeypatch, audits):
        monkeypatch.setenv(FLAG, "1")
        pasted = self.QUESTION + _board_block()
        for given in (["You are RUNECLAW.", pasted], [pasted]):
            out = rt._chat_ret(self.REFUSAL, None, False, given=given, question=pasted)
            assert out == self.REFUSAL
        assert _guard_audits(audits) == []

    def test_no_given_is_no_block(self, monkeypatch, audits):
        monkeypatch.setenv(FLAG, "1")
        assert rt._chat_ret(self.REFUSAL, None, False, question=self.QUESTION) == self.REFUSAL


class _Conversations:
    def get_recent_as_llm_messages(self, *a, **kw):
        return []

    def append(self, *a, **kw):
        pass


@pytest.fixture
def chat_turn(monkeypatch):
    """One chat turn through the real `_llm_chat`, the model replying
    ``reply``; returns what the person is shown."""
    BYOK.reset()
    eh.LLM_HEALTH._reset()
    monkeypatch.setattr(th_mod, "resolve_tier_config", lambda *a, **kw: LLMConfig(
        provider=LLMProvider.RUNECLAW, api_key="", model="runeclaw-v6"))
    for kind in ("chat", "analysis"):
        for _p, key_env, _m in fallback_chain(kind, is_admin=True):
            monkeypatch.delenv(key_env, raising=False)
    for flag in ("LLM_CHAT_LIVE_CONTEXT", "LLM_CHAT_FALLBACK_HAIKU", FLAG,
                 "LLM_BUDGET_EXEMPT_SELF_HOSTED", lc.ROE_LADDER_FILE_ENV):
        monkeypatch.delenv(flag, raising=False)
    monkeypatch.setattr(th_mod, "CONFIG", replace(th_mod.CONFIG, llm=replace(
        th_mod.CONFIG.llm, provider="runeclaw", api_key="", model="runeclaw-v6",
        chat_deadline_seconds=60.0)))
    monkeypatch.setattr(th_mod, "create_llm_client", lambda cfg: object())
    monkeypatch.setattr(th_mod, "resolve_profile_note", lambda note, uid: "")
    monkeypatch.setattr(th_mod.time, "time", lambda: NOW / 1000)
    engine = _engine(THREE)
    engine.cost = CostTracker()
    engine.analyzer = None

    def _turn(question: str, reply: str, **kw) -> str:
        async def _complete(client, cfg, system, q, *a, **k):
            return reply

        monkeypatch.setattr(th_mod, "llm_complete", _complete)
        monkeypatch.setattr(th_mod, "llm_complete_with_tools", _complete)
        stub = SimpleNamespace(
            engine=engine, conversations=_Conversations(),
            _build_chat_system_prompt=lambda uid, user_name="", surface="telegram": "system prompt",
            _PUBLIC_CHAT_SYSTEM_PROMPT=H._PUBLIC_CHAT_SYSTEM_PROMPT,
            _is_admin=lambda update: False,
            _note_chat_llm_failure=lambda reason="": None)
        kw.setdefault("user_id", "u1")
        return asyncio.run(H._llm_chat(stub, question, **kw))

    yield _turn
    BYOK.reset()
    eh.LLM_HEALTH._reset()


class TestAWholeChatTurn:
    """The block the builder appends reaches the guard as the prompt's own,
    on a real `_llm_chat` turn: both switches are needed, and each alone
    leaves the model's words as they were."""

    QUESTION = "What does the board say about BTC?"
    REFUSAL = "I don't have access to live market data, so I can't tell you."

    def test_both_on_the_refusal_is_replaced(self, chat_turn, monkeypatch):
        monkeypatch.setenv("LLM_CHAT_LIVE_CONTEXT", "true")
        monkeypatch.setenv(FLAG, "true")
        out = chat_turn(self.QUESTION, self.REFUSAL)
        assert out.startswith("I can see the read-only snapshot the app supplied. "
                              "v2.1 board: as of 17 Dec 14:45 UTC")
        assert "BTC: side long, 4h trend up, entry rule window" in out
        assert "don't have access" not in out

    @pytest.mark.parametrize("on", [["LLM_CHAT_LIVE_CONTEXT"], [FLAG], []])
    def test_either_alone_leaves_the_reply(self, chat_turn, monkeypatch, on):
        for name in on:
            monkeypatch.setenv(name, "true")
        assert chat_turn(self.QUESTION, self.REFUSAL) == self.REFUSAL

    def test_the_operators_ladder_is_held_to(self, chat_turn, monkeypatch, tmp_path):
        env = _ladder_env(tmp_path)
        monkeypatch.setenv("LLM_CHAT_LIVE_CONTEXT", "true")
        monkeypatch.setenv(lc.ROE_LADDER_FILE_ENV, env[lc.ROE_LADDER_FILE_ENV])
        monkeypatch.setenv(FLAG, "true")
        q = "Where is my BTC position on the ladder?"
        reply = "Your BTC position is on rung 2 and locks 20% ROE."
        assert chat_turn(q, reply, is_admin=True) == \
            "Your BTC position is on rung 3 and locks 30% ROE."
        assert chat_turn(q, reply) == reply, "a member's turn carries no ladder"


# ── never raises ──────────────────────────────────────────────────────────

class TestThreatModel:
    @pytest.mark.parametrize("live", [
        None, "", "junk", 5, b"x", object(), [], {"board": "current"},
        LiveContext("current", "", (), "read", "", ()),
        g.LIVE_CONTEXT_HEADER + "\n" + "BTC long up window 15:15\n" * 500,
        "\n\n" + g.LIVE_CONTEXT_HEADER + "\nv2.1 board: as of\n" + "x" * 10_000,
    ])
    @pytest.mark.parametrize("reply", [
        "I can't see live data.", "You should buy BTC now.", "BTC is on rung 2.",
        "", "{", "[1,", '{"schema": "runeclaw.critique.v1", "scope": 5}',
        "x " + '{"schema": "runeclaw.rule_draft.v1"' * 6,
    ])
    def test_it_never_raises(self, live, reply):
        res = guard_reply("How is BTC?", reply, live_context=live)
        assert isinstance(res, GuardResult) and isinstance(res.text, str)
        assert set(res.actions) <= g.ACTIONS

    @pytest.mark.parametrize("draft", [
        _draft(CG, [_change(5, 3)]), _draft(CG, [_change("maxOpenOrders", None)]),
        _draft(CG, [_change("maxOpenOrders", [1, 2])]), _draft(CG, ["x", None]),
        _draft(None, [_change("max_open_orders", "3")]),
        _draft(CG, [_change("maxOrderNotionalUsd", "$" + "9" * 40)]),
        _draft(CG, [_change("maxOpenOrders", 1e308)]),
        _draft(BOT, [_change("profile", "   ")]),
        _draft(CG, [_change("maxOpenOrders", 3, unit=7)]),
    ])
    def test_a_malformed_draft_never_raises_and_is_never_half_repaired(self, draft):
        text = json.dumps(draft)
        res = guard_reply("Set max 3 open orders and max order $50", text)
        assert set(res.actions) <= g.ACTIONS
        if res.changed:
            assert rule_draft_problems(json.loads(res.text)) == []

    def test_every_action_a_case_here_produced_is_a_name(self):
        for name in g.ACTIONS:
            assert re.fullmatch(r"[a-z_]+", name)

    def test_the_inputs_are_never_written_to(self, tmp_path):
        model = _draft(BOT, [_change("max_order_notional_usd", 50, "usd")])
        before = json.dumps(model)
        check_rule_draft("max order $50 and base margin 4 USDT", model)
        assert json.dumps(model) == before
        critique = _critique(observations=[_obs("net=99", kind="Regime")])
        before = json.dumps(critique)
        check_critique(TRADE, critique)
        assert json.dumps(critique) == before
