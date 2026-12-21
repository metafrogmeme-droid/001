"""Unit tests for Telegram /strategies and /strategy <ID> register cards."""

from __future__ import annotations

import asyncio
import hashlib
import json
from types import SimpleNamespace

from bot.strategies_register import (
    CANONICAL_WEB_URL,
    DEFAULT_REGISTER_PATH,
    find_strategy,
    list_valid_ids,
    load_register,
    render_strategies_summary,
    render_strategy_detail,
)

CANONICAL_REGISTER_SHA256 = "0a6eb9456405de6cd44b3a73a4db662533e9c9eecf4c0ed3eedaebd465bef683"


def test_register_hash_matches_canonical() -> None:
    # The digest is taken here, not by a helper in bot/: nothing in the bot
    # reads the register's hash, and a public function only a test calls is
    # what tests/test_no_new_unreachable_functions.py refuses.
    digest = hashlib.sha256(DEFAULT_REGISTER_PATH.read_bytes()).hexdigest()
    assert digest == CANONICAL_REGISTER_SHA256


def test_valid_ids_include_live_reference_and_top_10() -> None:
    ids = list_valid_ids()
    assert ids == [
        "RC-REF-01",
        "RC-S01",
        "RC-S02",
        "RC-S03",
        "RC-S04",
        "RC-S05",
        "RC-S06",
        "RC-S07",
        "RC-S08",
        "RC-S09",
        "RC-S10",
    ]


def test_strategies_summary_contains_all_cards_and_disclaimers() -> None:
    text = render_strategies_summary()
    assert len(text) <= 4096
    for cid in list_valid_ids():
        assert cid in text
    assert "LIVE REFERENCE" in text
    assert "PAPER" in text
    assert "BACKTEST-HOLDOUT" in text
    assert "N=1,218" in text
    assert "backtest ≠ live" in text
    assert "Not financial advice" in text
    assert CANONICAL_WEB_URL in text
    assert "mule.page" not in text.lower()
    assert "ai edge" not in text.lower()
    assert "safe" not in text.lower()
    assert "scam" not in text.lower()


def test_strategy_detail_case_insensitive_and_candidate_id_lookup() -> None:
    reg = load_register()
    assert find_strategy("rc-s01", reg) is not None
    assert find_strategy("RC-REF-01", reg) is not None
    assert find_strategy("c0_paper_3caps", reg) is not None
    assert find_strategy("v21_live", reg) is not None

    detail = render_strategy_detail("rc-s01", reg)
    assert "RC-S01" in detail
    assert "c0_paper_3caps" in detail
    assert "PAPER" in detail
    assert "9.2 bp/fill" in detail
    assert "backtest ≠ live" in detail
    assert "Not financial advice" in detail
    assert "mule.page" not in detail.lower()

    ref_detail = render_strategy_detail("RC-REF-01", reg)
    assert "LIVE REFERENCE" in ref_detail
    assert "v21_live" in ref_detail


def test_strategy_detail_unknown_id_lists_valid_ids() -> None:
    text = render_strategy_detail("RC-NOPE-99")
    assert "Unknown strategy ID" in text
    assert "RC-REF-01" in text
    assert "RC-S01" in text
    assert "RC-S10" in text
    assert "Not financial advice" in text


def test_summary_numbers_match_register_json_verbatim() -> None:
    raw = json.loads(DEFAULT_REGISTER_PATH.read_text(encoding="utf-8"))
    summary = render_strategies_summary(raw)
    s01 = raw["top_10"][0]
    assert f"{s01['ranking_metrics']['net_sharpe']:.2f}" in summary
    assert s01["ranking_metrics"]["date_start_utc"] in summary
    assert s01["ranking_metrics"]["date_end_utc"] in summary


def test_cmd_strategy_with_arg_renders_register_card() -> None:
    from bot.skills.engine_ops_commands import EngineOpsCommands

    sent: list[dict] = []

    class DummyBot:
        async def send_message(self, **kwargs):
            sent.append(kwargs)

    class DummyHandler(EngineOpsCommands):
        def _is_admin(self, update):
            return True

        async def _send_error(self, update, label, exc):
            raise exc

    update = SimpleNamespace(effective_chat=SimpleNamespace(id=123))
    ctx = SimpleNamespace(args=["RC-S01"], bot=DummyBot())
    asyncio.run(DummyHandler()._cmd_strategy(update, ctx))
    assert len(sent) == 1
    assert "RC-S01" in sent[0]["text"]
    assert "backtest ≠ live" in sent[0]["text"]
