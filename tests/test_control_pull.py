"""
Bot-side pull of website-queued live-control changes (Stage 3a of web wallet).

Users set live on/off, a per-trade margin cap, and pause-to-paper on the website;
the bot pulls and applies them via the UserStore. These cover process_pending_controls:
each control maps to the right UserStore mutator, NULL means unchanged, the applied
state + allowlist flag are reported back, and enabling live still depends on the
operator allowlist (surfaced separately).
"""

import pytest

import bot.utils.control_pull as ctl


@pytest.fixture
def paper_enabled(monkeypatch):
    """PAPER_SIM_OPT_IN_ENABLED on, which is NOT the default.

    Every pause test needs this now. The pause control sets `sim_opt_in`, and
    `engine.confirm_trade` honours that flag only when this env feature is
    enabled — so with the real default (False) the correct behaviour is to
    refuse the pause, not to store it. See TestPauseRequiresPaperMode.
    """
    monkeypatch.setattr(ctl, "_paper_mode_available", lambda: True)


class _FakeStore:
    def __init__(self, allowlisted=False):
        self.live = False
        self.paused = False
        self.margin = None
        self.calls = []
        self._allowlisted = allowlisted

    def set_live_trading(self, tg, enabled):
        self.calls.append(("live", enabled)); self.live = enabled; return True

    def set_sim_opt_in(self, tg, enabled):
        self.calls.append(("paused", enabled)); self.paused = enabled; return True

    def set_max_margin(self, tg, usd):
        self.calls.append(("margin", usd)); self.margin = usd; return True

    # getters used to build the applied-state ack
    def live_trading_revoked(self, *_a, **_k):
        """Nobody here is under an explicit operator ban.

        Separate from `can_trade_live` because `register()` writes
        `can_trade_live: False` on every account as the paper-only
        DEFAULT — a default and a decision are different facts, and the
        live gate asks for both.
        """
        return False

    def can_trade_live(self, tg):
        return self.live

    def sim_opt_in(self, tg):
        return self.paused

    def max_margin(self, tg):
        return self.margin


# Since 11 Dec 2026 the live-trading controls (margin cap, leaving paper,
# venues) apply only for a row the engine's LIVE_ADMIN_ONLY reading admits
# (tests/test_the_control_pull_keeps_live_controls_an_admins.py). A test about
# what those controls DO hands in an admin's reading; with none, nobody can be
# read as an admin and the rule (on by default) refuses them.
ADMIN_ROW = {"live_control_refused": lambda tg: False}


def _row(uid=1, tg="999", live=None, margin=None, paused=None):
    return {"user_id": uid, "telegram_id": tg, "live_enabled": live,
            "max_margin": margin, "paused": paused}


class TestProcessControls:
    def test_enable_live_is_never_applied_from_the_web(self):
        # Until 8 Dec 2026 this applied the user's own request. Ordinary users
        # paper trade now; a grant is an admin's /grant_live on Telegram.
        s = _FakeStore()
        changed = []
        acks = ctl.process_pending_controls([_row(live=1)], s, on_change=changed.append)
        assert ("live", True) not in s.calls and s.live is False
        assert acks[0]["live_enabled"] is False and acks[0]["ok"] is True
        assert acks[0]["live_rejected"] == "admin_only"
        assert changed == ["999"]

    def test_disable_live(self):
        s = _FakeStore(); s.live = True
        acks = ctl.process_pending_controls([_row(live=0)], s)
        assert ("live", False) in s.calls
        assert acks[0]["live_enabled"] is False

    def test_an_admins_margin_cap_is_set_and_cleared_and_a_members_is_not(self):
        s = _FakeStore()
        ctl.process_pending_controls([_row(margin=250)], s, **ADMIN_ROW)
        assert ("margin", 250.0) in s.calls and s.margin == 250.0
        # 0 clears the cap (-> None)
        ctl.process_pending_controls([_row(margin=0)], s, **ADMIN_ROW)
        assert ("margin", None) in s.calls
        # A member's row (no admin reading): neither is written.
        s = _FakeStore()
        for m in (250, 0):
            ack = ctl.process_pending_controls([_row(margin=m)], s)[0]
            assert ack["margin_rejected"] == "admin_only"
        assert s.calls == []

    def test_pause(self, paper_enabled):
        s = _FakeStore()
        acks = ctl.process_pending_controls([_row(paused=1)], s)
        assert ("paused", True) in s.calls
        assert acks[0]["paused"] is True
        assert acks[0]["paused_effective"] is True

    def test_null_fields_left_unchanged(self):
        s = _FakeStore()
        ctl.process_pending_controls([_row()], s)  # all None
        assert s.calls == []  # nothing mutated

    def test_allowlist_reported_separately(self):
        # The stored flag and the operator's allowlist are two readings. The
        # flag was granted by an admin (never by this path since 8 Dec 2026),
        # the web's own "on" is rejected, and the allowlist is reported on its
        # own whichever way it answers.
        s = _FakeStore()
        s.live = True
        acks = ctl.process_pending_controls([_row(live=1)], s,
                                            allowlist_check=lambda tg: False)
        assert acks[0]["live_enabled"] is True and acks[0]["live_rejected"] == "admin_only"
        assert acks[0]["allowlisted"] is False
        acks2 = ctl.process_pending_controls([_row(live=1)], s,
                                             allowlist_check=lambda tg: True)
        assert acks2[0]["allowlisted"] is True
        assert ("live", True) not in s.calls

    def test_missing_telegram_id_skipped(self):
        s = _FakeStore()
        assert ctl.process_pending_controls([_row(tg="", live=1)], s) == []
        assert s.calls == []

    def test_combined_change(self, paper_enabled):
        # An enable in a combined row is rejected and the rest applies ...
        s = _FakeStore()
        acks = ctl.process_pending_controls([_row(live=1, margin=100, paused=1)], s,
                                            **ADMIN_ROW)
        kinds = [c[0] for c in s.calls]
        assert set(kinds) == {"margin", "paused"}
        a = acks[0]
        assert a["live_enabled"] is False and a["live_rejected"] == "admin_only"
        assert a["paused"] and a["max_margin"] == 100.0
        # ... and a disable in a combined row applies with the rest.
        s = _FakeStore()
        s.live = True
        acks = ctl.process_pending_controls([_row(live=0, margin=100, paused=1)], s,
                                            **ADMIN_ROW)
        assert {c[0] for c in s.calls} == {"live", "margin", "paused"}
        assert acks[0]["live_enabled"] is False and "live_rejected" not in acks[0]
        # A member's combined row: the pause applies, the cap does not.
        s = _FakeStore()
        acks = ctl.process_pending_controls([_row(live=1, margin=100, paused=1)], s)
        assert {c[0] for c in s.calls} == {"paused"}
        assert acks[0]["margin_rejected"] == "admin_only" and acks[0]["max_margin"] is None


class TestPauseRequiresPaperMode:
    """The website's pause switch was acked as applied while doing nothing.

    THE DEFECT

    `paused` sets `sim_opt_in`. `engine.confirm_trade` consults that flag only
    inside `if CONFIG.paper_sim_opt_in_enabled and ...` — and that env flag
    defaults to False. So on a default deployment the pull stored the flag,
    acked `paused: True`, and the website rendered the user as paused while
    every confirmed trade went to the exchange. The user believes their trades
    are simulated; they are real.

    Telegram never had it: `/paper` refuses and names the missing flag. The web
    path is the one that never asked, which is this audit's recurring shape —
    the same decision enforced on one client and not another.
    """

    def test_a_pause_is_refused_when_the_engine_would_ignore_it(self, monkeypatch):
        monkeypatch.setattr(ctl, "_paper_mode_available", lambda: False)
        s = _FakeStore()
        acks = ctl.process_pending_controls([_row(paused=1)], s)
        assert s.calls == [], "stored an opt-in the engine will ignore"
        a = acks[0]
        assert a["paused"] is False
        assert a["paused_effective"] is False
        assert a["paper_mode_available"] is False
        assert a["paused_rejected"] == "paper_mode_disabled"

    def test_unpausing_always_applies(self, monkeypatch):
        """Only the direction that CLAIMS protection needs the feature.

        Refusing to clear a stale opt-in would strand a user in a paper mode
        they explicitly asked to leave, on a bot that no longer honours it —
        the same asymmetry the kill switch uses for reducing actions.
        """
        monkeypatch.setattr(ctl, "_paper_mode_available", lambda: False)
        s = _FakeStore(); s.paused = True
        acks = ctl.process_pending_controls([_row(paused=0)], s, **ADMIN_ROW)
        assert ("paused", False) in s.calls and s.paused is False
        assert acks[0]["paused"] is False
        # Leaving paper is a live-trading control: a member's row is refused,
        # and under LIVE_ADMIN_ONLY their confirms are paper either way.
        s = _FakeStore()
        s.paused = True
        acks = ctl.process_pending_controls([_row(paused=0)], s)
        assert s.calls == [] and acks[0]["paused"] is True
        assert acks[0]["paused_rejected"] == "admin_only"

    def test_a_stale_stored_optin_is_reported_as_not_effective(self, monkeypatch):
        """Operator enables the feature, user pauses, operator disables it.

        The stored flag still reads True, so `paused` alone keeps saying
        "paused" forever. `paused_effective` is the field that answers the only
        question the user is actually asking.
        """
        monkeypatch.setattr(ctl, "_paper_mode_available", lambda: False)
        s = _FakeStore(); s.paused = True
        acks = ctl.process_pending_controls([_row(live=0)], s)   # unrelated change
        assert acks[0]["paused"] is True
        assert acks[0]["paused_effective"] is False

    def test_other_controls_still_apply_when_the_pause_is_refused(self, monkeypatch):
        """A refused pause must not silently drop the margin cap beside it."""
        monkeypatch.setattr(ctl, "_paper_mode_available", lambda: False)
        # The live control beside it is a DISABLE: since 8 Dec 2026 an enable
        # is never applied from the web, so it cannot be the control that
        # "still applies". The margin cap is the one this test is about.
        s = _FakeStore()
        s.live = True
        acks = ctl.process_pending_controls([_row(live=0, margin=100, paused=1)], s,
                                            **ADMIN_ROW)
        assert set(c[0] for c in s.calls) == {"live", "margin"}
        assert acks[0]["live_enabled"] is False and acks[0]["max_margin"] == 100.0
        assert acks[0]["ok"] is True
        # Both refused at once (an enable and a pause): the cap still applies.
        s = _FakeStore()
        acks = ctl.process_pending_controls([_row(live=1, margin=100, paused=1)], s,
                                            **ADMIN_ROW)
        assert set(c[0] for c in s.calls) == {"margin"}
        assert acks[0]["live_rejected"] == "admin_only"
        assert acks[0]["paused_rejected"] == "paper_mode_disabled"
        assert acks[0]["max_margin"] == 100.0 and acks[0]["ok"] is True
        # A member's row: the disable applies, the cap is an admin's.
        s = _FakeStore()
        s.live = True
        acks = ctl.process_pending_controls([_row(live=0, margin=100, paused=1)], s)
        assert set(c[0] for c in s.calls) == {"live"}
        assert acks[0]["margin_rejected"] == "admin_only" and acks[0]["ok"] is True

    def test_availability_fails_closed_when_config_is_unreadable(self, monkeypatch):
        """Unknown must never read as "protected"."""
        import builtins
        real_import = builtins.__import__

        def boom(name, *a, **k):
            if name == "bot.config":
                raise ImportError("config unavailable")
            return real_import(name, *a, **k)
        monkeypatch.setattr(builtins, "__import__", boom)
        assert ctl._paper_mode_available() is False

    def test_the_engine_really_does_gate_on_that_flag(self):
        """The premise, asserted rather than assumed.

        If `confirm_trade` ever honours `sim_opt_in` unconditionally, this whole
        precondition becomes wrong and should be deleted — not left refusing
        pauses that would now work.
        """
        import ast
        import pathlib as _pl
        src = (_pl.Path(__file__).resolve().parent.parent
               / "bot" / "core" / "engine.py").read_text()
        lines = src.splitlines(keepends=True)
        # By function-that-contains, not by name: the gate lives in
        # `_confirm_trade_inner`, and pinning the outer `confirm_trade` made
        # this pass vacuously the moment the body moved one call deeper.
        sites = [(n.name, "".join(lines[n.lineno - 1:n.end_lineno]))
                 for n in ast.walk(ast.parse(src))
                 if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                 and "sim_opt_in(" in "".join(lines[n.lineno - 1:n.end_lineno])]
        assert sites, "engine.py no longer consults sim_opt_in anywhere"
        for name, body in sites:
            i = body.index("sim_opt_in(")
            assert "paper_sim_opt_in_enabled" in body[max(0, i - 400):i], (
                f"engine.{name} consults sim_opt_in without the "
                "CONFIG.paper_sim_opt_in_enabled precondition — the web pause "
                "control's refusal is now wrong and must be removed")


class TestPullGate:
    def test_no_store_is_noop(self):
        assert ctl.pull_and_apply_controls(store=None) == 0


class TestFlattenIsolationGuard:
    """The emergency-stop flatten must close the requesting user's OWN positions
    only — never the shared operator account for a non-operator (mirrors #199)."""

    def _stub(self, monkeypatch, resolved_ex, operator_ex, is_operator, per_user=True):
        import types
        import bot.core.engine as eng_mod

        class _Cfg:
            per_user_live_enabled = per_user
        monkeypatch.setattr(eng_mod, "CONFIG", _Cfg)
        monkeypatch.setattr(eng_mod, "audit", lambda *a, **k: None)

        acked = {}
        monkeypatch.setattr("bot.utils.control_pull.fetch_flatten_pending",
                            lambda: [{"user_id": 1, "telegram_id": "222"}])
        monkeypatch.setattr("bot.utils.control_pull.ack_flatten",
                            lambda acks: acked.update({"acks": acks}))

        stub = types.SimpleNamespace()
        stub.live_executor = operator_ex
        stub._executor_for = lambda tg: resolved_ex
        stub._is_operator_user = lambda tg: is_operator
        stub._last_flatten_pull = 0.0
        # time.monotonic starts >20 past 0.0 so the throttle passes.
        return stub, acked

    @pytest.mark.asyncio
    async def test_non_operator_fallback_does_not_flatten_operator(self, monkeypatch):
        import bot.core.engine as eng_mod

        class _Op:
            def __init__(self): self.called = False
            async def close_all_positions(self, reason=""): self.called = True; return ["x"]
        op = _Op()
        # resolved == operator executor, caller is NOT operator -> must NOT close.
        stub, acked = self._stub(monkeypatch, resolved_ex=op, operator_ex=op, is_operator=False)
        await eng_mod.RuneClawEngine._maybe_flatten_web_requests(stub)
        assert op.called is False
        assert acked["acks"][0] == {"user_id": 1, "ok": True, "closed": 0}

    @pytest.mark.asyncio
    async def test_own_executor_is_flattened(self, monkeypatch):
        import bot.core.engine as eng_mod

        class _UserEx:
            def __init__(self): self.called = False
            async def close_all_positions(self, reason=""): self.called = True; return ["a", "b"]

        class _Op:
            async def close_all_positions(self, reason=""): return []
        user_ex, op = _UserEx(), _Op()
        # resolved is the user's OWN executor (distinct from operator) -> close it.
        stub, acked = self._stub(monkeypatch, resolved_ex=user_ex, operator_ex=op, is_operator=False)
        await eng_mod.RuneClawEngine._maybe_flatten_web_requests(stub)
        assert user_ex.called is True
        assert acked["acks"][0]["ok"] is True and acked["acks"][0]["closed"] == 2

    @pytest.mark.asyncio
    async def test_operator_can_flatten_operator(self, monkeypatch):
        import bot.core.engine as eng_mod

        class _Op:
            def __init__(self): self.called = False
            async def close_all_positions(self, reason=""): self.called = True; return ["x"]
        op = _Op()
        # caller IS the operator -> flattening the operator account is allowed.
        stub, acked = self._stub(monkeypatch, resolved_ex=op, operator_ex=op, is_operator=True)
        await eng_mod.RuneClawEngine._maybe_flatten_web_requests(stub)
        assert op.called is True
