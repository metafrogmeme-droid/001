"""The Telegram commands that steer live trading are an admin's.

The owner's rule (8 Dec 2026): ordinary users paper trade; admins may trade
live. LIVE_ADMIN_ONLY carries it. On the website, a member's live-trading
controls are refused by the route and again by the bot's control pull. On
Telegram, most of the controls are admin commands already, and the census
below pins that. Two were open to any trader:

* ``/venues bitget`` (any argument, ``none`` included) chose which venues a
  member's confirms route to. That is the Telegram twin of POST
  /api/controls/venues, which a member is refused.
* ``/paper off`` turned a member's practice switch off and answered
  "your confirmed trades will execute LIVE". That is the twin of leaving
  paper on the website (``paused: false``). On a live engine the command
  already answered with the paper reason; on a paper engine it wrote the
  switch and made the claim.

Both now ask `live_admin_only.refuses` of the engine's reading
(`RuneClawEngine.live_admin_only_refuses`), the one fail-closed answer the
control pull and the web live gate also ask. Reading the selection, ``/paper``
status and ``/paper on`` stay open: they steer nothing live.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from bot.core.engine import RuneClawEngine
from bot.skills import trading_commands as tc
from tests.test_control_pull import _FakeStore, _row

UID = "4242"
REFUSAL = "Blocked by your rule: live trading is admin-only"


def _engine(*, operator: bool):
    """The REAL reading, bound to a stand-in whose identity answer is fixed."""
    eng = SimpleNamespace(_is_operator_user=lambda uid: operator)
    eng.live_admin_only_refuses = RuneClawEngine.live_admin_only_refuses.__get__(eng)
    return eng


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


# ── /venues ───────────────────────────────────────────────────────────────


class _Selection:
    def __init__(self):
        self.writes: list = []

    def set_selection(self, uid, wanted, *, connected, open_positions):
        self.writes.append((uid, list(wanted)))
        return True, ""

    def raw_selection(self, uid):
        return []


@pytest.fixture
def venues(monkeypatch):
    sel = _Selection()
    monkeypatch.setattr("bot.core.exchange_credentials.get_credential_store",
                        lambda: SimpleNamespace(list_venues=lambda uid: ["bitget", "bybit"]))
    monkeypatch.setattr("bot.core.venue_selection.get_venue_selection_store", lambda: sel)
    monkeypatch.setattr("bot.core.venue_selection.routing_decision",
                        lambda *a, **k: {"venues": [], "dropped": [], "mode": "off"})
    monkeypatch.setattr("bot.formatters.venue_card.venue_card", lambda **k: "THE CARD")
    return sel


def _venues(engine, args):
    sent: list = []

    async def _send(update, text, **kw):
        sent.append(text)

    host = SimpleNamespace(engine=engine, _send=_send, _get_tg_id=lambda u: UID)
    fn = tc.TradingCommands._cmd_venues
    _run(getattr(fn, "__wrapped__", fn)(host, SimpleNamespace(), SimpleNamespace(args=args)))
    return sent


@pytest.mark.parametrize("args", [["bitget"], ["bitget", "bybit"], ["none"]],
                         ids=["one", "two", "none"])
def test_a_member_cannot_choose_venues(venues, args):
    sent = _venues(_engine(operator=False), args)
    assert venues.writes == [], "a member's routing was written"
    assert len(sent) == 1 and REFUSAL in sent[0]


def test_a_member_can_still_read_their_venues(venues):
    sent = _venues(_engine(operator=False), [])
    assert venues.writes == []
    assert sent and "THE CARD" in sent[-1]
    assert not any(REFUSAL in s for s in sent)


def test_an_admin_chooses_venues(venues):
    sent = _venues(_engine(operator=True), ["bitget"])
    assert venues.writes == [(UID, ["bitget"])]
    assert not any(REFUSAL in s for s in sent)


def test_with_the_rule_off_a_member_chooses_venues(venues, members_may_trade_live):
    _venues(_engine(operator=False), ["bybit"])
    assert venues.writes == [(UID, ["bybit"])]


def test_a_host_without_the_engines_reading_refuses_under_the_rule(venues):
    sent = _venues(SimpleNamespace(), ["bitget"])
    assert venues.writes == [] and REFUSAL in sent[0]


# ── /paper ────────────────────────────────────────────────────────────────


class _Users:
    """A vouched member (not self-admitted), with their switch recorded."""

    def __init__(self, sim_opt_in=True):
        self.record = {"role": "trader", "authorized": True,
                       "admitted_by": "admin:1", "sim_opt_in": sim_opt_in}
        self.writes: list = []

    def get(self, uid):
        return self.record

    def sim_opt_in(self, uid):
        return bool(self.record["sim_opt_in"])

    def set_sim_opt_in(self, uid, value):
        self.writes.append(value)
        self.record["sim_opt_in"] = bool(value)
        return True


@pytest.fixture
def paper_bot(monkeypatch):
    """A PAPER engine with the practice switch available: the state in which
    `/paper off` used to write the switch and promise LIVE."""
    from bot.config import CONFIG
    monkeypatch.setitem(CONFIG.__dict__, "paper_sim_opt_in_enabled", True)
    monkeypatch.setattr(type(CONFIG), "is_live", lambda self: False)


def _paper(engine, users, action):
    sent: list = []

    async def _send(update, text, **kw):
        sent.append(text)

    async def _guard(update, command, ctx=None):
        return True

    host = SimpleNamespace(engine=engine, users=users, _send=_send, _guard=_guard,
                           _get_tg_id=lambda u: UID)
    _run(tc.TradingCommands._cmd_paper(host, SimpleNamespace(),
                                       SimpleNamespace(args=[action] if action else [])))
    assert len(sent) == 1, sent
    return sent[0]


@pytest.mark.parametrize("action", ["off", "disable", "stop", "live"])
def test_a_member_cannot_leave_paper(paper_bot, action):
    users = _Users(sim_opt_in=True)
    out = _paper(_engine(operator=False), users, action)
    assert users.writes == [], "a member's practice switch was turned off"
    assert REFUSAL in out
    assert "execute <b>LIVE</b>" not in out


def test_a_member_can_still_turn_paper_on_and_read_it(paper_bot):
    users = _Users(sim_opt_in=False)
    out = _paper(_engine(operator=False), users, "on")
    assert users.writes == [True] and "SIMULATED" in out
    status = _paper(_engine(operator=False), users, "")
    assert "PAPER practice mode" in status and REFUSAL not in status


def test_an_admin_leaves_paper(paper_bot):
    users = _Users(sim_opt_in=True)
    out = _paper(_engine(operator=True), users, "off")
    assert users.writes == [False]
    assert REFUSAL not in out


def test_with_the_rule_off_a_member_leaves_paper(paper_bot, members_may_trade_live):
    users = _Users(sim_opt_in=True)
    _paper(_engine(operator=False), users, "off")
    assert users.writes == [False]


# ── one reading behind every door ─────────────────────────────────────────


def test_every_door_asks_the_one_reading(monkeypatch, venues, paper_bot):
    """Planted: a shared answer that refuses an operator. A door with its own
    copy of the rule agrees with every honest fixture and diverges here."""
    from bot.utils import control_pull, live_admin_only
    from bot.web import web_live_gate
    monkeypatch.setattr(live_admin_only, "refuses", lambda reading, uid: True)
    admin = _engine(operator=True)

    assert REFUSAL in _venues(admin, ["bitget"])[0]
    assert venues.writes == []
    users = _Users(sim_opt_in=True)
    assert REFUSAL in _paper(admin, users, "off") and users.writes == []
    assert web_live_gate.live_open_to_account(admin, UID) is False
    store = _FakeStore()
    ack = control_pull.process_pending_controls(
        [_row(tg=UID, margin=50)], store,
        live_control_refused=admin.live_admin_only_refuses)
    assert ack[0].get("margin_rejected") == "admin_only" and store.calls == []


# ── the census: every other live-trading command is an admin's ────────────

#: Commands whose only effect is on live orders, on whether an account trades
#: live, or on another account's live permission. Each must be admin-gated,
#: by `@guard` on a permission no other role holds or by an in-body
#: `_is_admin` check. /stake and /unstake are driven in
#: tests/test_stake_is_admin_only.py; the rest are pinned here by the one
#: derivation of "admin-gated" the income-map test already owns.
ADMIN_LIVE_COMMANDS = ("golive", "autoconfirm", "grant_live", "revoke_live", "setcap",
                       "weblive", "leverage", "drawdownlimit", "liveclose",
                       "stake", "unstake")

#: Open to a member on purpose. /venues and /paper refuse their live half in
#: the body (driven above); /pause, /resume and /halt de-risk, and a member's
#: reaches only their own risk engine.
MEMBER_COMMANDS = ("venues", "paper", "pause", "resume")


def test_every_live_trading_command_is_admin_gated():
    from tests.test_the_income_map_says_who_may_run_a_command import _command_guards
    guards = _command_guards()
    missing = [c for c in ADMIN_LIVE_COMMANDS if c not in guards]
    assert missing == [], f"no handler found for {missing}"
    open_ = {c: guards[c][1] for c in ADMIN_LIVE_COMMANDS if guards[c][0] is not True}
    assert open_ == {}, f"live-trading commands a member can run: {open_}"
    # The other arm: the census can tell a member's command from an admin's.
    assert [c for c in MEMBER_COMMANDS if guards[c][0] is True] == []


def test_a_config_without_the_rule_is_in_force(monkeypatch):
    """The rule's default is ON: a config that does not carry the field (a
    stand-in, an older build) is not a measurement that members may trade
    live. The real CONFIG always carries it, so only a planted one reaches
    the default."""
    import bot.config
    from bot.utils import live_admin_only
    monkeypatch.setattr(bot.config, "CONFIG", SimpleNamespace())
    assert live_admin_only.rule_in_force() is True
    assert live_admin_only.refuses(None, UID) is True
    monkeypatch.setattr(bot.config, "CONFIG", SimpleNamespace(live_admin_only=False))
    assert live_admin_only.refuses(None, UID) is False
