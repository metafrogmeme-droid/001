"""The switches of the admin v2.1 trading path.

Off unless set, and one consistent combination per mode. A combination that
does not say one thing resolves to "blocked", never to the nearest mode: an
admin who believes they are on Demo must not be on paper, and the other way
round. A cap that cannot be read is a refusal, never a default.
"""
from __future__ import annotations

import pathlib
from decimal import Decimal

import pytest

from bot.core.v21_trade import flags

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _mode(env, sandbox=False):
    return flags.resolve_mode(env, sandbox=sandbox)


def test_everything_is_off_with_nothing_set():
    mode = _mode({})
    assert mode.venue == flags.OFF
    assert mode.reason


@pytest.mark.parametrize("value", ["", "0", "false", "no", "yes", "on", "enabled", " "])
def test_only_1_and_true_turn_the_feature_on(value):
    assert _mode({flags.FLAG_ENABLED: value}).venue == flags.OFF


@pytest.mark.parametrize("value", ["1", "true", "TRUE", " true "])
def test_the_feature_flag_alone_is_paper(value):
    for sandbox in (True, False, None):
        assert _mode({flags.FLAG_ENABLED: value}, sandbox=sandbox).venue == flags.PAPER


def test_the_demo_and_live_flags_do_nothing_without_the_feature_flag():
    for env in ({flags.FLAG_DEMO: "1"}, {flags.FLAG_LIVE: "1"},
                {flags.FLAG_DEMO: "1", flags.FLAG_LIVE: "1"}):
        assert _mode(env, sandbox=True).venue == flags.OFF
        assert _mode(env, sandbox=False).venue == flags.OFF


def test_demo_needs_the_demo_flag_and_a_demo_process():
    env = {flags.FLAG_ENABLED: "1", flags.FLAG_DEMO: "1"}
    assert _mode(env, sandbox=True).venue == flags.DEMO
    refused = _mode(env, sandbox=False)
    assert refused.venue == flags.BLOCKED and "Demo" in refused.reason
    unread = _mode(env, sandbox=None)
    assert unread.venue == flags.BLOCKED and "could not be read" in unread.reason


def test_live_needs_the_live_flag_and_a_process_that_is_not_on_demo():
    env = {flags.FLAG_ENABLED: "1", flags.FLAG_LIVE: "1"}
    assert _mode(env, sandbox=False).venue == flags.LIVE
    refused = _mode(env, sandbox=True)
    assert refused.venue == flags.BLOCKED and "Demo" in refused.reason
    assert _mode(env, sandbox=None).venue == flags.BLOCKED


def test_both_venue_flags_together_are_blocked_not_guessed():
    env = {flags.FLAG_ENABLED: "1", flags.FLAG_DEMO: "1", flags.FLAG_LIVE: "1"}
    for sandbox in (True, False, None):
        mode = _mode(env, sandbox=sandbox)
        assert mode.venue == flags.BLOCKED
        assert flags.FLAG_DEMO in mode.reason and flags.FLAG_LIVE in mode.reason


def test_only_demo_and_live_sign_and_only_three_modes_take_tickets():
    assert flags.SIGNING_MODES == (flags.DEMO, flags.LIVE)
    assert flags.TICKET_MODES == (flags.PAPER, flags.DEMO, flags.LIVE)


def test_default_caps_are_inside_the_ceilings():
    caps = flags.read_caps({})
    assert caps.order_margin == Decimal("12")
    assert caps.max_order_margin == Decimal("18")
    assert caps.max_daily_margin == Decimal("60")
    assert caps.max_daily_orders == 6
    assert caps.leverage == 5
    assert caps.leverage <= flags.HARD_MAX_LEVERAGE == 10
    assert caps.max_order_margin <= flags.HARD_MAX_ORDER_MARGIN
    assert caps.max_daily_margin <= flags.HARD_MAX_DAILY_MARGIN
    assert caps.max_daily_orders <= flags.HARD_MAX_DAILY_ORDERS


def test_a_cap_can_be_lowered_and_raised_up_to_its_ceiling():
    caps = flags.read_caps({
        flags.ENV_ORDER_MARGIN: "5", flags.ENV_MAX_ORDER_MARGIN: "100",
        flags.ENV_MAX_DAILY_MARGIN: "500", flags.ENV_MAX_DAILY_ORDERS: "24",
        flags.ENV_LEVERAGE: "10"})
    assert (caps.order_margin, caps.max_order_margin, caps.max_daily_margin,
            caps.max_daily_orders, caps.leverage) == (
        Decimal("5"), Decimal("100"), Decimal("500"), 24, 10)


#: Every cap at its hard ceiling at once, so that one step over any of them can
#: only be refused by that cap's own ceiling and never by a neighbouring rule.
AT_CEILING = {
    flags.ENV_ORDER_MARGIN: "100", flags.ENV_MAX_ORDER_MARGIN: "100",
    flags.ENV_MAX_DAILY_MARGIN: "500", flags.ENV_MAX_DAILY_ORDERS: "24",
    flags.ENV_LEVERAGE: "10"}


def test_every_cap_can_sit_at_its_ceiling_at_once():
    caps = flags.read_caps(AT_CEILING)
    assert (caps.order_margin, caps.max_order_margin, caps.max_daily_margin,
            caps.max_daily_orders, caps.leverage) == (
        Decimal("100"), Decimal("100"), Decimal("500"), 24, 10)


@pytest.mark.parametrize("name,over,ceiling", [
    (flags.ENV_ORDER_MARGIN, "100.01", "100"),
    (flags.ENV_MAX_ORDER_MARGIN, "100.01", "100"),
    (flags.ENV_MAX_DAILY_MARGIN, "500.01", "500"),
    (flags.ENV_MAX_DAILY_ORDERS, "25", "24"),
    (flags.ENV_LEVERAGE, "11", "10"),
])
def test_one_step_over_a_ceiling_is_refused_by_that_ceiling(name, over, ceiling):
    """Set alone, a per-order cap of 100.01 is also above the default daily cap
    of 60, and that rule's refusal names the same variable. So a refusal there
    says nothing about the ceiling of 100. Here no other rule can refuse."""
    with pytest.raises(flags.CapsUnreadable) as caught:
        flags.read_caps(AT_CEILING | {name: over})
    assert str(caught.value) == f"{name} is above its ceiling of {ceiling}"


@pytest.mark.parametrize("name,value", [
    (flags.ENV_LEVERAGE, "11"), (flags.ENV_LEVERAGE, "0"), (flags.ENV_LEVERAGE, "5.5"),
    (flags.ENV_LEVERAGE, "ten"), (flags.ENV_LEVERAGE, "-3"),
    (flags.ENV_MAX_ORDER_MARGIN, "100.01"), (flags.ENV_MAX_ORDER_MARGIN, "0"),
    (flags.ENV_MAX_ORDER_MARGIN, "NaN"), (flags.ENV_MAX_ORDER_MARGIN, "Infinity"),
    (flags.ENV_MAX_DAILY_MARGIN, "501"), (flags.ENV_MAX_DAILY_MARGIN, "abc"),
    (flags.ENV_MAX_DAILY_ORDERS, "25"), (flags.ENV_MAX_DAILY_ORDERS, "0"),
    (flags.ENV_MAX_DAILY_ORDERS, "1.5"),
    (flags.ENV_ORDER_MARGIN, "-1"), (flags.ENV_ORDER_MARGIN, "1e3"),
])
def test_a_cap_that_cannot_be_read_or_is_over_its_ceiling_is_refused(name, value):
    with pytest.raises(flags.CapsUnreadable) as caught:
        flags.read_caps({name: value})
    assert name in str(caught.value)


def test_an_order_larger_than_its_own_cap_is_a_configuration_refusal():
    with pytest.raises(flags.CapsUnreadable) as caught:
        flags.read_caps({flags.ENV_ORDER_MARGIN: "20"})
    assert flags.ENV_ORDER_MARGIN in str(caught.value)
    with pytest.raises(flags.CapsUnreadable):
        flags.read_caps({flags.ENV_MAX_ORDER_MARGIN: "80", flags.ENV_MAX_DAILY_MARGIN: "70"})


def test_an_empty_cap_variable_reads_as_unset():
    assert flags.read_caps({flags.ENV_LEVERAGE: "  "}).leverage == 5


# --- the bot's own ceiling ------------------------------------------------------------------


def test_the_bots_own_ceiling_also_bounds_the_paths_leverage(monkeypatch):
    """`MAX_LEVERAGE` is the leverage this bot sets no new position above, and
    this path sets one. Above it is a refusal that names both. It is never a
    quiet lowering: a ticket shows its leverage, and nobody chose a lower one."""
    monkeypatch.setattr(flags, "bot_leverage_ceiling", lambda: 3)
    assert flags.read_caps({flags.ENV_LEVERAGE: "3"}).leverage == 3
    assert flags.read_caps({flags.ENV_LEVERAGE: "2"}).leverage == 2
    for env, asked in (({flags.ENV_LEVERAGE: "4"}, 4), ({}, 5), ({flags.ENV_LEVERAGE: "10"}, 10)):
        with pytest.raises(flags.CapsUnreadable) as caught:
            flags.read_caps(env)
        assert str(caught.value) == (
            f"{flags.ENV_LEVERAGE} is {asked}x, above the bot's MAX_LEVERAGE of 3x")


def test_a_mapping_cannot_lift_the_bots_ceiling(monkeypatch):
    """The ceiling is the process's configuration, frozen when the process
    started. A mapping that names MAX_LEVERAGE is not it."""
    monkeypatch.setattr(flags, "bot_leverage_ceiling", lambda: 3)
    with pytest.raises(flags.CapsUnreadable) as caught:
        flags.read_caps({"MAX_LEVERAGE": "125", flags.ENV_LEVERAGE: "5"})
    assert "MAX_LEVERAGE of 3x" in str(caught.value)


def test_a_higher_bot_ceiling_does_not_lift_the_paths_own(monkeypatch):
    monkeypatch.setattr(flags, "bot_leverage_ceiling", lambda: 125)
    assert flags.read_caps({flags.ENV_LEVERAGE: "10"}).leverage == 10
    with pytest.raises(flags.CapsUnreadable) as caught:
        flags.read_caps({flags.ENV_LEVERAGE: "11"})
    assert str(caught.value) == f"{flags.ENV_LEVERAGE} is above its ceiling of 10"


def test_the_ceiling_is_the_one_every_placement_of_the_bot_reads():
    """Driven on the real config, the way `tests/test_max_leverage_is_the_ceiling.py`
    drives it. A stand-in for the reading passes with the reading unwired."""
    from bot.config import CONFIG
    from bot.core.leverage import leverage_ceiling

    was = CONFIG.exchange.max_leverage
    assert flags.bot_leverage_ceiling() == leverage_ceiling(CONFIG.exchange) == int(was)
    object.__setattr__(CONFIG.exchange, "max_leverage", 4)  # a frozen dataclass
    try:
        assert flags.bot_leverage_ceiling() == 4
        assert flags.read_caps({flags.ENV_LEVERAGE: "4"}).leverage == 4
        with pytest.raises(flags.CapsUnreadable) as caught:
            flags.read_caps({})
        assert str(caught.value) == (
            f"{flags.ENV_LEVERAGE} is 5x, above the bot's MAX_LEVERAGE of 4x")
    finally:
        object.__setattr__(CONFIG.exchange, "max_leverage", was)
    assert flags.read_caps({}).leverage == 5


@pytest.mark.parametrize("answer", [RuntimeError("the config at /srv/bot is gone"), None, "ten"])
def test_a_ceiling_that_cannot_be_read_is_a_refusal_that_names_the_class(monkeypatch, answer):
    """Unreadable is never "no ceiling". The sentence names the failure's
    class and never its message."""
    def broken():
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(flags, "bot_leverage_ceiling", broken)
    with pytest.raises(flags.CapsUnreadable) as caught:
        flags.read_caps({})
    kind = type(answer).__name__ if isinstance(answer, Exception) else (
        "TypeError" if answer is None else "ValueError")
    assert str(caught.value) == f"the bot's MAX_LEVERAGE could not be read ({kind})"


def test_no_workflow_sets_a_switch_of_this_path():
    """CI must never turn the feature, Demo or live on."""
    names = (flags.FLAG_ENABLED, flags.FLAG_DEMO, flags.FLAG_LIVE)
    workflows = sorted((ROOT / ".github" / "workflows").glob("*.y*ml"))
    assert workflows
    for path in workflows:
        text = path.read_text(encoding="utf-8")
        for name in names:
            assert name not in text, f"{path.name} names {name}"


def test_the_switches_are_not_in_the_env_template():
    """Off by default means absent: the template must not carry a value."""
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    for name in (flags.FLAG_ENABLED, flags.FLAG_DEMO, flags.FLAG_LIVE):
        assert name not in text
