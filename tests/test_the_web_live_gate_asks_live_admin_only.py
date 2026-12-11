"""The web live gate asks the owner's rule that live trading is an admin's.

`web_live_gate.evaluate` decided "may this web account trade live" from six
inputs: the operator's switch, the bot being live, per-user accounts, the
user's opt-in, their own readable keys and an enforce-mode envelope. None of
them is LIVE_ADMIN_ONLY (on by default). A member's confirm was already a
paper fill (`engine.confirm_is_practice` asks the rule first), but two
surfaces answered from the gate alone. Driven before this file existed, with
every other input satisfied, the rule in force and a member's web id:

* `/authority/status` answered `live_ready: true` and "all preconditions
  met", which the member's dashboard prints as a READY badge over a
  "Live-on-your-own-keys checklist" of six ticks;
* the operator's `/weblive` card said "READY for live web trading".

The seventh input, `live_open_to_account`, is read by ONE function both
sourcing sites ask, from the engine's one reading
(`RuneClawEngine.live_admin_only_refuses`, which the confirm and the control
pull also ask). With no reading to ask, the rule alone decides, and it fails
closed.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from bot.core.engine import RuneClawEngine
from bot.web import user_gateway as ug
from bot.web import web_live_admin as adm
from bot.web import web_live_gate as g
from tests.test_web_gateway import HDRS, SECRET, FakeEngine, FakeHandler, gateway_client

ALL = dict(feature_enabled=True, bot_is_live=True, routes_to_own_account=True,
           live_open_to_account=True, user_opted_in=True, has_own_keys=True,
           envelope_enforcing=True)

ADMIN_ONLY = "Blocked by your rule: live trading is admin-only"


def _engine(*, operator: bool):
    """The REAL reading, bound to a stand-in whose identity answer is fixed."""
    eng = SimpleNamespace(_is_operator_user=lambda uid: operator)
    eng.live_admin_only_refuses = RuneClawEngine.live_admin_only_refuses.__get__(eng)
    return eng


# ── the pure gate ─────────────────────────────────────────────────────────


def test_a_member_under_the_rule_is_refused_by_name():
    d = g.evaluate(**{**ALL, "live_open_to_account": False})
    assert d.allowed is False
    assert d.reason.startswith(ADMIN_ONLY)
    assert d.checklist["live_open_to_account"] is False
    assert all(v for k, v in d.checklist.items() if k != "live_open_to_account")


def test_all_seven_allow():
    d = g.evaluate(**ALL)
    assert d.allowed is True
    assert set(d.checklist) == set(ALL)


def test_the_rule_is_named_before_the_users_own_steps():
    """A rule the member cannot change is named before they are sent off to
    opt in, connect keys and bind an envelope."""
    d = g.evaluate(**{**ALL, "live_open_to_account": False, "user_opted_in": False,
                      "has_own_keys": False, "envelope_enforcing": False,
                      "routes_to_own_account": False})
    assert d.reason.startswith(ADMIN_ONLY)


def test_a_paper_bot_is_still_named_first():
    d = g.evaluate(**{**ALL, "live_open_to_account": False, "bot_is_live": False})
    assert "paper mode" in d.reason


def test_the_input_is_required():
    kw = dict(ALL)
    kw.pop("live_open_to_account")
    with pytest.raises(TypeError):
        g.evaluate(**kw)


# ── the one reading ───────────────────────────────────────────────────────


def _reading(answer):
    def fn(uid):
        if isinstance(answer, Exception):
            raise answer
        return answer
    return SimpleNamespace(live_admin_only_refuses=fn)


@pytest.mark.parametrize("engine, expected", [
    (_reading(False), True),                  # the rule admits this account
    (_reading(True), False),                  # a member under the rule
    (_reading(None), False),                  # an answer that is not a bool
    (_reading("no"), False),
    (_reading(0), False),
    (_reading(RuntimeError("store")), False),  # a reading that raises
    (MagicMock(), False),                     # a mock's attribute has not answered
], ids=["admits", "refuses", "none", "string", "zero", "raises", "mock"])
def test_only_a_reading_of_false_opens_it(engine, expected):
    assert g.live_open_to_account(engine, "web:5") is expected


def test_with_no_reading_the_rule_alone_decides_and_fails_closed():
    assert g.live_open_to_account(None, "web:5") is False
    assert g.live_open_to_account(SimpleNamespace(), "web:5") is False


def test_with_no_reading_and_the_rule_off_it_is_open(members_may_trade_live):
    assert g.live_open_to_account(None, "web:5") is True


def test_the_engines_reading_is_the_one_asked():
    assert g.live_open_to_account(_engine(operator=False), "web:5") is False
    assert g.live_open_to_account(_engine(operator=True), "web:5") is True


def test_the_rule_off_opens_it_for_a_member_through_the_engine(members_may_trade_live):
    assert g.live_open_to_account(_engine(operator=False), "web:5") is True


# ── both sourcing sites ask it ────────────────────────────────────────────


def _gateway_decision(monkeypatch, engine):
    import bot.core.exchange_credentials as xc
    monkeypatch.setenv("WEB_LIVE_TRADING_ENABLED", "1")
    monkeypatch.setattr(ug, "CONFIG", SimpleNamespace(
        is_live=lambda: True, per_user_live_enabled=True))
    monkeypatch.setattr(xc, "get_credential_store",
                        lambda: SimpleNamespace(credential_state=lambda tg: "readable"))
    monkeypatch.setattr(ug, "_web_envelope_enforcing", lambda app, tg: True)
    handler = SimpleNamespace(users=SimpleNamespace(web_live_enabled=lambda tg: True))
    return ug._web_live_decision({"engine": engine}, handler, "web:5")


def _admin_readiness(monkeypatch, engine):
    monkeypatch.setenv("WEB_LIVE_TRADING_ENABLED", "1")
    monkeypatch.setattr(adm, "CONFIG", SimpleNamespace(
        is_live=lambda: True, per_user_live_enabled=True))
    monkeypatch.setattr(adm, "_has_own_keys", lambda tg: True)
    monkeypatch.setattr(adm, "_envelope_enforcing", lambda tg: True)
    users = SimpleNamespace(web_live_enabled=lambda tg: True)
    return adm.user_readiness(users, "web:5", engine=engine)


def test_the_gateway_decision_refuses_a_member_and_admits_an_admin(monkeypatch):
    member = _gateway_decision(monkeypatch, _engine(operator=False))
    assert member.allowed is False and member.reason.startswith(ADMIN_ONLY)
    assert _gateway_decision(monkeypatch, _engine(operator=True)).allowed is True


def test_the_operators_card_refuses_a_member_and_admits_an_admin(monkeypatch):
    member = _admin_readiness(monkeypatch, _engine(operator=False))
    assert member["allowed"] is False and member["reason"].startswith(ADMIN_ONLY)
    assert member["checklist"]["live_open_to_account"] is False
    assert _admin_readiness(monkeypatch, _engine(operator=True))["allowed"] is True


def test_a_card_with_no_engine_fails_closed(monkeypatch):
    assert _admin_readiness(monkeypatch, None)["allowed"] is False


def test_both_sites_ask_the_one_reading(monkeypatch):
    """Planted: a reading that refuses an operator. A site with its own copy
    of the rule agrees with every honest fixture and diverges here."""
    monkeypatch.setattr(g, "live_open_to_account", lambda engine, tg_id: False)
    assert _gateway_decision(monkeypatch, _engine(operator=True)).allowed is False
    assert _admin_readiness(monkeypatch, _engine(operator=True))["allowed"] is False


def test_the_card_labels_the_row():
    card = adm.human_readable("web:5", {"allowed": False, "reason": "x",
                                        "checklist": {"live_open_to_account": False}})
    assert "LIVE_ADMIN_ONLY" in card


def test_every_gate_row_has_a_card_label():
    assert [k for k, _ in g._CHECKS] == list(adm._CHECK_LABELS)


# ── the surfaces a member and the operator read ───────────────────────────


@pytest.fixture
def every_other_input_met(monkeypatch):
    import bot.core.exchange_credentials as xc
    import bot.guardian.user_authority_store as uas
    monkeypatch.setattr(ug, "_GATEWAY_SECRET", SECRET)
    monkeypatch.setenv("WEB_LIVE_TRADING_ENABLED", "1")
    monkeypatch.setattr(ug, "CONFIG", SimpleNamespace(
        is_live=lambda: True, per_user_live_enabled=True,
        telegram=SimpleNamespace(admin_ids="")))
    monkeypatch.setattr(xc, "get_credential_store",
                        lambda: SimpleNamespace(credential_state=lambda tg: "readable"))
    monkeypatch.setattr(uas, "get_user_authority_store", lambda: SimpleNamespace(
        is_enforcing=lambda tg: True, get=lambda tg: None, mode=lambda tg: "enforce"))


class _Engine(FakeEngine):
    live_admin_only_refuses = RuneClawEngine.live_admin_only_refuses


async def _status(engine):
    handler = FakeHandler()
    handler.users.web_live_enabled = lambda tg: True
    async with gateway_client(engine, handler) as c:
        r = await c.get("/authority/status?telegram_id=web:5", headers=HDRS)
        assert r.status == 200
        return await r.json()


async def test_a_member_is_not_told_they_are_live_ready(every_other_input_met):
    d = await _status(_Engine())
    assert d["live_ready"] is False
    assert d["live_reason"].startswith(ADMIN_ONLY)
    assert d["live_checklist"]["live_open_to_account"] is False


async def test_an_admin_is_told_they_are_live_ready(every_other_input_met):
    d = await _status(_Engine(operator_ids=("web:5",)))
    assert d["live_ready"] is True
    assert d["live_checklist"]["live_open_to_account"] is True


async def test_with_the_rule_off_a_member_is_live_ready(every_other_input_met,
                                                        members_may_trade_live):
    d = await _status(_Engine())
    assert d["live_ready"] is True


async def test_the_weblive_card_hands_the_engine_its_reading(monkeypatch):
    """The `/weblive` command builds the card with the bot's engine. Without
    it, the card fails closed for an admin too, which is wrong in the other
    direction."""
    from bot.skills.access_commands import AccessCommands
    monkeypatch.setenv("WEB_LIVE_TRADING_ENABLED", "1")
    monkeypatch.setattr(adm, "CONFIG", SimpleNamespace(
        is_live=lambda: True, per_user_live_enabled=True))
    monkeypatch.setattr(adm, "_has_own_keys", lambda tg: True)
    monkeypatch.setattr(adm, "_envelope_enforcing", lambda tg: True)
    sent: list = []

    async def _send(update, text, **kw):
        sent.append(text)

    def host(operator):
        return SimpleNamespace(_is_admin=lambda u: True, _send=_send,
                               engine=_engine(operator=operator),
                               users=SimpleNamespace(web_live_enabled=lambda tg: True))

    ctx = SimpleNamespace(args=["web:5"])
    await AccessCommands._cmd_weblive(host(False), SimpleNamespace(), ctx)
    await AccessCommands._cmd_weblive(host(True), SimpleNamespace(), ctx)
    member, admin = sent
    assert "NOT ready" in member and "admin-only" in member
    assert "READY for live web trading" in admin and "NOT ready" not in admin


def test_the_members_dashboard_checklist_has_a_row_for_every_gate_row():
    """The Account view prints one tick per key of its own label table, not
    per key the bot sends, so a row missing there is a refusal the member
    never sees: six green ticks over no READY badge, and nothing to say why.
    A scan, because no Python test can run the panel; bounded by the panel's
    own function and its label table."""
    import re
    from pathlib import Path
    src = (Path(__file__).resolve().parents[1] / "app/public/js/dashboard.js").read_text()
    start = src.index("async function drawAuthority()")
    end = src.index("async function authPost(", start)
    panel = src[start:end]
    tables = re.findall(r"const labels = \{(.*?)\};", panel, re.S)
    assert len(tables) == 1, "expected the panel's one label table"
    keys = re.findall(r"(\w+):\s*'", tables[0])
    assert keys == [k for k, _ in g._CHECKS]
