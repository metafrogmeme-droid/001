"""No agent preset records leverage above 10x.

The owner's rule for the agent presets (7 Dec 2026): leverage never above 10x.
Every carded preset's backtest already runs at 5x or less (`--honest` sets 5,
the moving-average book 1). One preset recorded more: multi trend copied its
source page's 20x. No engine applies that figure, and the live bot does not
run the rule, so no measured number moves. The preset now records 10x, and
its card still says what the source page set, so a reader sees both.
"""
from __future__ import annotations

import pytest

from bot.core import momentum_trend
from bot.core import strategy_catalog as cat
from bot.skills.skill_registry import RunStrategySkill

#: The owner's rule, not a reading of the config: `MAX_LEVERAGE` is the live
#: ceiling and an operator may set it, while this cap is on what a preset says.
CAP = 10

#: Every preset key that states a leverage.
LEVERAGE_KEYS = ("leverage", "max_gross_leverage")


@pytest.mark.parametrize("key", sorted(RunStrategySkill.PRESETS))
def test_no_preset_records_leverage_above_the_cap(key):
    cfg = RunStrategySkill.PRESETS[key]
    for name in LEVERAGE_KEYS:
        value = cfg.get(name)
        if value is None:
            continue
        assert isinstance(value, int | float) and not isinstance(value, bool), (key, name)
        assert 0 < value <= CAP, (key, name, value)


def test_the_scan_reaches_every_preset_that_states_a_leverage():
    # A parametrised walk over an empty table passes; this one is not empty.
    stated = [k for k, cfg in RunStrategySkill.PRESETS.items()
              if any(cfg.get(n) is not None for n in LEVERAGE_KEYS)]
    assert "multi trend" in stated and len(stated) >= 3


def test_multi_trend_records_ten_and_its_card_names_the_source_s_twenty():
    cfg = RunStrategySkill.PRESETS["multi trend"]
    assert cfg["leverage"] == CAP
    assert momentum_trend.SOURCE_PAGE_LEVERAGE == 20
    how = {c["id"]: c for c in cat.catalog()}["multi-trend"]["how"]
    assert how.endswith("Its 10× leverage is recorded and not applied; "
                        "its source page set 20×.")
    assert "leverage 10× recorded and not applied (its source page set 20×)" in cfg["desc"]


def test_a_preset_at_its_source_s_leverage_says_nothing_more():
    # Both arms: the clause about the source appears only when the two differ.
    cfg = dict(RunStrategySkill.PRESETS["multi trend"],
               leverage=momentum_trend.SOURCE_PAGE_LEVERAGE)
    how = momentum_trend.how_line(cfg)
    assert how.endswith("Its 20× leverage is recorded and not applied.")
    assert "source page set" not in how
