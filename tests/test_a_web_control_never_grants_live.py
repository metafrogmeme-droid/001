"""A website user cannot turn their own live trading on.

`POST /api/controls` lets a signed-in user queue `live_enabled = 1` in
`pending_controls`, and the table has no "requested by" column, so every row
is the user asking for themselves. `process_pending_controls` applied it with
`store.set_live_trading(tg, True)` and no admin check: the user's own
`can_trade_live` flag flipped on. Owner rule since 8 December 2026: ordinary
users paper trade, admins may trade live, and a grant is an admin's act
(`/grant_live` on Telegram).

So ENABLING is never applied from this path. The ack reports what the store
actually holds, says why (`live_rejected: "admin_only"`), and a warning is
logged. DISABLING still applies, because it only de-risks and the website's
Emergency stop (`/api/controls/stop`) relies on it. The other live-trading
controls (margin cap, leaving paper, venues) apply only for an admin's row
since 11 December (tests/test_the_control_pull_keeps_live_controls_an_admins.py).
Both arms are driven, on a fake store that records
every call and on the real `UserStore`.
"""
from __future__ import annotations

import logging

import bot.utils.control_pull as ctl
from bot.utils.user_store import UserStore
from tests.test_control_pull import ADMIN_ROW, _FakeStore, _row

TG = "999"


def _real_store(tmp_path, *, role="trader", live=None):
    s = UserStore(tmp_path / "users.json")
    s.register(TG, name="Web user")
    s.authorize(TG, role=role, by="111")
    if live is not None:
        s.set_live_trading(TG, live)     # an admin's /grant_live or /revoke_live
    return s


class TestEnablingIsNeverAppliedFromTheWeb:
    def test_a_queued_enable_leaves_the_flag_off_and_says_it_was_rejected(self):
        s = _FakeStore()
        changed: list[str] = []
        acks = ctl.process_pending_controls([_row(live=1)], s, on_change=changed.append)
        assert ("live", True) not in s.calls, "THE DEFECT: the web flipped its own live flag"
        assert s.live is False
        a = acks[0]
        assert a["ok"] is True, "acked, so the row is cleared rather than retried forever"
        assert a["live_enabled"] is False, "the ack is the stored value, never the request"
        assert a["live_rejected"] == "admin_only"

    def test_the_real_store_keeps_a_trader_on_paper(self, tmp_path):
        s = _real_store(tmp_path)
        assert s.can_trade_live(TG) is False
        acks = ctl.process_pending_controls([_row(tg=TG, live=1)], s)
        assert s.can_trade_live(TG) is False
        assert acks[0]["live_enabled"] is False and acks[0]["live_rejected"] == "admin_only"

    def test_the_refusal_is_logged_without_the_request_body(self, caplog):
        with caplog.at_level(logging.WARNING, logger=ctl.log.name):
            ctl.process_pending_controls([_row(live=1, margin=50)], _FakeStore())
        text = " ".join(r.getMessage() for r in caplog.records)
        assert "NOT applied" in text and "/grant_live" in text
        assert "50" not in text, "the warning names the refusal, not the row's other fields"

    def test_an_admins_grant_reads_back_and_the_web_request_is_still_rejected(self, tmp_path):
        # An admin granted live on Telegram; the website's own "on" changes
        # nothing either way, and the ack still says the request was not
        # what turned it on.
        s = _real_store(tmp_path, live=True)
        acks = ctl.process_pending_controls([_row(tg=TG, live=1)], s)
        assert s.can_trade_live(TG) is True
        assert acks[0]["live_enabled"] is True and acks[0]["live_rejected"] == "admin_only"


class TestDisablingStillApplies:
    def test_a_queued_disable_turns_a_granted_flag_off(self, tmp_path):
        s = _real_store(tmp_path, live=True)
        acks = ctl.process_pending_controls([_row(tg=TG, live=0)], s)
        assert s.can_trade_live(TG) is False
        assert acks[0]["live_enabled"] is False
        assert "live_rejected" not in acks[0]

    def test_the_emergency_stop_shape_still_de_risks(self, monkeypatch):
        # /api/controls/stop queues live_enabled = 0 with paused = 1.
        monkeypatch.setattr(ctl, "_paper_mode_available", lambda: True)
        s = _FakeStore()
        s.live = True
        acks = ctl.process_pending_controls([_row(live=0, paused=1)], s)
        assert ("live", False) in s.calls and s.live is False
        assert ("paused", True) in s.calls
        assert acks[0]["live_enabled"] is False and "live_rejected" not in acks[0]

    def test_the_other_controls_in_a_rejected_row_still_apply(self):
        # An admin's row: the cap beside a refused enable still applies.
        s = _FakeStore()
        acks = ctl.process_pending_controls([_row(live=1, margin=100)], s, **ADMIN_ROW)
        assert ("margin", 100.0) in s.calls and acks[0]["max_margin"] == 100.0
        assert acks[0]["live_rejected"] == "admin_only"
        # A member's row: both are an admin's (LIVE_ADMIN_ONLY), and neither applies.
        s = _FakeStore()
        acks = ctl.process_pending_controls([_row(live=1, margin=100)], s)
        assert s.calls == []
        assert acks[0]["live_rejected"] == "admin_only"
        assert acks[0]["margin_rejected"] == "admin_only"
