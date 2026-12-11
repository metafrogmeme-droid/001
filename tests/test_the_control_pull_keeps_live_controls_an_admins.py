"""The bot applies a website live-trading control only for an admin.

Owner rule since 8 December 2026: ordinary users paper trade, admins may
trade live. The website queues each signed-in user's own control changes in
`pending_controls`, and `process_pending_controls` applied them. Since #823 it
never applies a request to turn live ON, for anyone. But a member's live
margin cap, their request to leave paper, and the venues their live orders
route to were still applied with no question of whose row it was. The website
now refuses those for a member (`app/routes/controls.js`); this is the
server-side half, which does not trust the website to have asked.

The reading is `RuneClawEngine.live_admin_only_refuses`: LIVE_ADMIN_ONLY in
force and the caller not an operator (`_is_operator_user`). It is the same
reading that turns a member's live confirm into a paper fill, and
`confirm_is_practice` now asks it, so "may this person steer live trading"
and "does this person's confirm trade live" cannot disagree. A refused
control is not applied, the ack carries `<control>_rejected: "admin_only"`
beside what the store actually holds, and a warning names the account and
nothing else. Turning live off and pausing to paper still apply for anyone:
they only de-risk.

Fail closed throughout: no reading handed in means nobody can be read as an
admin, a reading that raises refuses, and only a real `False` admits.
"""
from __future__ import annotations

import ast
import dataclasses
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

import bot.utils.control_pull as ctl
from bot.config import CONFIG, RUNTIME, RuntimeState
from tests.test_control_pull import _FakeStore, _row

MEMBER = "424242"
OPERATOR = "6307156912"

member = lambda tg: True       # noqa: E731 — LIVE_ADMIN_ONLY refuses this row
admin = lambda tg: False       # noqa: E731 — it does not


class _Venues:
    """The venue-selection store, recording what it was handed."""

    def __init__(self, current=("bitget",)):
        self.current = list(current)
        self.set_calls = []

    def set_selection(self, uid, wanted, **_kw):
        self.set_calls.append((uid, list(wanted)))
        self.current = list(wanted)
        return True, ""

    def raw_selection(self, uid):
        return list(self.current)


@pytest.fixture
def venues(monkeypatch):
    v = _Venues()
    monkeypatch.setattr("bot.core.venue_selection.get_venue_selection_store", lambda: v)
    return v


@pytest.fixture
def paper_available(monkeypatch):
    monkeypatch.setattr(ctl, "_paper_mode_available", lambda: True)


def _venue_row(raw, **kw):
    r = _row(**kw)
    r["venues"] = raw
    return r


# ── a member: every live-trading control is refused ─────────────────────────

class TestAMembersLiveControlsAreRefused:
    @pytest.mark.parametrize("margin", [250, 5, 0])
    def test_the_live_margin_cap_is_not_changed(self, margin):
        s = _FakeStore()
        s.margin = 40.0
        ack = ctl.process_pending_controls([_row(margin=margin)], s,
                                           live_control_refused=member)[0]
        assert not [c for c in s.calls if c[0] == "margin"], "a member's cap was written"
        assert ack["max_margin"] == 40.0, "the ack must carry what the store holds"
        assert ack["margin_rejected"] == "admin_only"
        assert ack["ok"] is True

    def test_leaving_paper_is_not_applied(self, paper_available):
        s = _FakeStore()
        s.paused = True
        ack = ctl.process_pending_controls([_row(paused=0)], s,
                                           live_control_refused=member)[0]
        assert ("paused", False) not in s.calls
        assert ack["paused"] is True
        assert ack["paused_rejected"] == "admin_only"

    @pytest.mark.parametrize("raw", ["bybit", ""])
    def test_live_venue_routing_is_not_changed(self, venues, raw):
        s = _FakeStore()
        ack = ctl.process_pending_controls([_venue_row(raw)], s,
                                           live_control_refused=member)[0]
        assert venues.set_calls == [], "a member's live venue routing was written"
        assert ack["venues"] == "bitget", "the ack must carry the stored selection"
        assert ack["venues_rejected"] == "admin_only"

    def test_a_warning_names_the_account_and_what_was_refused(self, caplog, venues):
        s = _FakeStore()
        with caplog.at_level(logging.WARNING, logger=ctl.log.name):
            ctl.process_pending_controls([_venue_row("bybit", tg=MEMBER, margin=50)], s,
                                         live_control_refused=member)
        lines = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        hit = [line for line in lines if "admin" in line and MEMBER in line]
        assert hit, lines
        assert "margin" in hit[0] and "venues" in hit[0]

    def test_de_risking_still_applies_beside_a_refused_control(self, paper_available):
        # The emergency stop's row (live off, pause) with a margin change in it.
        s = _FakeStore()
        s.live = True
        ack = ctl.process_pending_controls([_row(live=0, paused=1, margin=100)], s,
                                           live_control_refused=member)[0]
        assert ("live", False) in s.calls
        assert ("paused", True) in s.calls
        assert not [c for c in s.calls if c[0] == "margin"]
        assert ack["live_enabled"] is False and ack["paused"] is True
        assert ack["margin_rejected"] == "admin_only"
        assert "paused_rejected" not in ack


# ── an admin: the same rows apply ───────────────────────────────────────────

class TestAnAdminsLiveControlsApply:
    def test_margin_unpause_and_venues_apply(self, venues, paper_available):
        s = _FakeStore()
        s.paused = True
        ack = ctl.process_pending_controls(
            [_venue_row("bybit", margin=250, paused=0)], s, live_control_refused=admin)[0]
        assert ("margin", 250.0) in s.calls
        assert ("paused", False) in s.calls
        assert venues.set_calls == [("999", ["bybit"])]
        assert ack["max_margin"] == 250.0 and ack["paused"] is False
        assert ack["venues"] == "bybit"
        for key in ("margin_rejected", "paused_rejected", "venues_rejected"):
            assert key not in ack

    def test_an_admin_still_cannot_turn_live_on_from_the_web(self):
        # #823: a grant is /grant_live on Telegram, for an admin too.
        s = _FakeStore()
        ack = ctl.process_pending_controls([_row(live=1)], s, live_control_refused=admin)[0]
        assert ("live", True) not in s.calls
        assert ack["live_rejected"] == "admin_only"


# ── fail closed ─────────────────────────────────────────────────────────────

class TestTheReadingFailsClosed:
    def test_no_reading_handed_in_refuses_everyone_while_the_rule_is_on(self):
        assert getattr(CONFIG, "live_admin_only", True) is True
        s = _FakeStore()
        ack = ctl.process_pending_controls([_row(margin=250)], s)[0]
        assert not [c for c in s.calls if c[0] == "margin"]
        assert ack["margin_rejected"] == "admin_only"

    def test_no_reading_with_the_rule_off_applies(self, members_may_trade_live):
        s = _FakeStore()
        ack = ctl.process_pending_controls([_row(margin=250)], s)[0]
        assert ("margin", 250.0) in s.calls
        assert "margin_rejected" not in ack

    def test_a_reading_that_raises_refuses(self):
        def boom(tg):
            raise RuntimeError("store down")
        s = _FakeStore()
        ack = ctl.process_pending_controls([_row(margin=250)], s, live_control_refused=boom)[0]
        assert not [c for c in s.calls if c[0] == "margin"]
        assert ack["margin_rejected"] == "admin_only"

    @pytest.mark.parametrize("answer", [None, 0, "", "no"])
    def test_only_a_real_false_admits(self, answer):
        s = _FakeStore()
        ack = ctl.process_pending_controls([_row(margin=250)], s,
                                           live_control_refused=lambda tg: answer)[0]
        assert not [c for c in s.calls if c[0] == "margin"], f"{answer!r} admitted"
        assert ack["margin_rejected"] == "admin_only"

    def test_the_pull_hands_its_reading_to_the_apply(self, monkeypatch):
        seen = {}
        monkeypatch.setattr(ctl, "SYNC_SECRET", "s" * 40)
        monkeypatch.setattr(ctl, "_request", lambda path, body=None: (
            {"pending": [_row(margin=5)]} if body is None else {}))

        def spy(rows, store, **kw):
            seen.update(kw)
            return []
        monkeypatch.setattr(ctl, "process_pending_controls", spy)
        ctl.pull_and_apply_controls(store=_FakeStore(), live_control_refused=member)
        assert seen.get("live_control_refused") is member


# ── the reading itself, and the one door that hands it over ─────────────────

@pytest.fixture
def live_engine(monkeypatch, tmp_path):
    """A live deployment with OPERATOR as its operator chat."""
    monkeypatch.setattr(RuntimeState, "_live_suspended_path",
                        classmethod(lambda cls: tmp_path / "live_suspended.json"))
    for name, value in (("live_trading_enabled", True), ("simulation_mode", False),
                        ("telegram", dataclasses.replace(CONFIG.telegram, chat_id=OPERATOR,
                                                         admin_ids=""))):
        monkeypatch.setitem(CONFIG.__dict__, name, value)
    monkeypatch.setattr(RUNTIME, "live_mode", False)
    from bot.core.engine import RuneClawEngine
    eng = RuneClawEngine.__new__(RuneClawEngine)
    eng._user_store = None
    assert CONFIG.is_live() is True
    return eng


class TestTheEnginesReading:
    def test_a_member_is_refused_and_the_operator_is_not(self, live_engine):
        assert live_engine.live_admin_only_refuses(MEMBER) is True
        assert live_engine.live_admin_only_refuses(OPERATOR) is False

    def test_a_stored_admin_is_not_refused(self, live_engine):
        live_engine._user_store = SimpleNamespace(
            get=lambda uid: {"role": "admin"} if uid == MEMBER else None)
        assert live_engine.live_admin_only_refuses(MEMBER) is False

    def test_the_rule_off_refuses_nobody(self, live_engine, members_may_trade_live):
        assert live_engine.live_admin_only_refuses(MEMBER) is False

    def test_an_identity_that_cannot_be_read_is_refused(self, live_engine, monkeypatch):
        def boom(uid):
            raise RuntimeError("unreadable")
        monkeypatch.setattr(live_engine, "_is_operator_user", boom)
        assert live_engine.live_admin_only_refuses(OPERATOR) is True

    @pytest.mark.parametrize("who", [MEMBER, OPERATOR, "web:7", "555"])
    def test_on_a_live_engine_a_refused_control_is_a_paper_confirm(self, live_engine, who):
        # One reading: whoever may not steer live trading confirms on paper,
        # and whoever confirms live may steer it.
        assert live_engine.live_admin_only_refuses(who) is live_engine.confirm_is_practice(who)

    def test_the_engine_hands_the_pull_this_reading(self):
        from bot.core import engine as eng_mod
        tree = ast.parse(Path(eng_mod.__file__).read_text(encoding="utf-8"))
        calls = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            names = [a for a in node.args if isinstance(a, ast.Name)]
            if any(n.id == "pull_and_apply_controls" for n in names):
                calls.append(node)
        assert len(calls) == 1, f"pull_and_apply_controls is handed to {len(calls)} calls"
        kw = {k.arg: k.value for k in calls[0].keywords}
        handed = kw.get("live_control_refused")
        assert isinstance(handed, ast.Attribute) and handed.attr == "live_admin_only_refuses" \
            and isinstance(handed.value, ast.Name) and handed.value.id == "self", \
            "the engine does not hand the pull its LIVE_ADMIN_ONLY reading"
