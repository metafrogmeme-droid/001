"""A scan gate is softened by default only where the ledger says it costs.

A shadow-book row is a trade a gate BLOCKED (`bot/core/shadow_book.py`:
"a gate whose blocked trades NET POSITIVE R is eating edge; one whose
blocked trades net negative is saving money"). So the sign reads the
opposite way to a strategy's P&L: a NEGATIVE mean R under a gate's name is
the gate doing its job, and softening that gate admits those losing trades.

`tests/fixtures/scan_replay/synthetic_rows_and_bars.json` carries the
19 Dec 2026 ledger's per-gate figures as the owner reported them. This test
holds `ScanSetupConfig`'s shipped defaults to their sign: a gate whose
blocked trades lost money stays hard, with its threshold where the house
has it. Changing a default means changing the figures on record first, in
the same commit, with where they came from.
"""
from __future__ import annotations

import json

import pytest

from bot.config import CONFIG, ScanSetupConfig
from bot.core.order_flow import OrderFlowConfig
from bot.risk import scan_gate_scope as scope
from tests import scan_replay_fixture as fx

REPORTED = json.loads(fx.PATH.read_text(encoding="utf-8"))[
    "baseline_19dec2026"]["gate_mean_r_of_blocked_trades"]

#: The gates `scan_gate_scope` can soften, and the default that softens each.
SOFTENABLE = {
    scope.TAKER_3BAR: "gate_mode_taker_3bar",
    scope.BID_DOMINANCE: "gate_mode_bid_dominance",
    scope.MTF_ALIGNMENT: "gate_mode_mtf_alignment",
}


def test_the_reported_figures_cover_every_gate_a_card_badges():
    assert set(REPORTED) == set(scope.CARD_GATES)
    assert set(SOFTENABLE) == set(scope._MODE_FIELD)


@pytest.mark.parametrize("gate", sorted(SOFTENABLE))
def test_a_gate_that_was_saving_money_is_not_softened_by_default(gate):
    mean_r = REPORTED[gate]["mean_r"]
    default_mode = ScanSetupConfig.__dataclass_fields__[SOFTENABLE[gate]].default
    assert getattr(CONFIG.scan, SOFTENABLE[gate]) in ("hard", "soft")
    if mean_r < 0:
        assert default_mode == "hard", (
            f"{gate}: the trades it blocked averaged {mean_r:+.3f}R, so it was "
            f"saving money; softening it by default admits them")


def test_the_two_gates_the_reweighting_named_were_both_saving_money():
    """TAKER_3BAR and BID_DOMINANCE: the two the change set out to soften."""
    assert REPORTED["TAKER_3BAR"]["mean_r"] < 0 and REPORTED["BID_DOMINANCE"]["mean_r"] < 0
    assert CONFIG.scan.gate_mode_taker_3bar == "hard"
    assert CONFIG.scan.gate_mode_bid_dominance == "hard"


def test_the_scan_bid_ratio_defaults_to_the_houses():
    """A lower ratio is a softer gate; the default is the house's own."""
    assert REPORTED["BID_DOMINANCE"]["mean_r"] < 0
    assert CONFIG.scan.gate_bid_dominance_ratio == OrderFlowConfig().dominance_required_ratio


def test_no_boost_ships_switched_on():
    """The ledger prices trades a gate BLOCKED. It holds no row for a trade a
    gate passed, so it cannot say a pass deserves a higher score."""
    assert CONFIG.scan.gate_boost_liquidity == 0.0
    assert CONFIG.scan.gate_boost_mtf_alignment == 0.0
