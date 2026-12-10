"""What Pro buys behind TIER_GATE_ENABLED, and what stays free at every tier.

The ladder (``tier_gate.FEATURE_MIN_TIER``) refuses nobody until the operator
switches it on, and it is off by default. With it on, Pro buys:

- the advanced tools (``/scalp /intraday /swing /deepscan /patterns /analyze
  /quant``) and Elite the research ones, as before;
- the FULL scorecard: ``/signals``'s per-pair table (``full_scorecard``).
  The totals line, its basis and span stay on everyone's card;
- arming a new custom alert (``custom_alerts``), in the website's one alert
  store, which both doors reach: Telegram ``/price_alert`` and the dashboard
  panel. The website asks the bot (``GET /gateway/tier/check``); listing and
  deleting alerts, and every alert already armed, stay free;
- higher limits: no daily cap on AI chat questions (``chat_quota``).

Free at every tier, whatever the ladder says: paper trading (``/paper``,
``/trade``), the basic alerts (``/alerts``, ``/watch`` and the proactive
pushes they switch on), the free signal pushes, and every NEVER_GATED safety
command. Driven against the real member store.
"""
from __future__ import annotations

import ast
import asyncio
import importlib
import json
import types
from pathlib import Path

import pytest

import bot.token.tier_gate as tg
from bot.utils.user_store import UserStore

ROOT = Path(__file__).resolve().parent.parent
GATE_ENV = ("TIER_GATE_ENABLED", "TOKEN_TIER_GATE_ENABLED", "RCLAW_MINT",
            "RCLAW_STAKING_PROGRAM", "RCLAW_TIER_FEATURES", "FREE_CHAT_QUOTA_ENABLED",
            "FREE_CHAT_DAILY_LIMIT")
ADVANCED_PRO = ("premium_scan", "deepscan", "patterns", "analyze_asset", "quant_analyze")
NEW_PRO = ("full_scorecard", "custom_alerts")
GATE_CALLS = {"check_user", "allows_user", "_token_gate_blocks", "_pane_gate_blocks"}


@pytest.fixture
def gate(monkeypatch):
    """The gate module, reloaded under a controlled environment."""
    def _load(**env):
        for k in GATE_ENV:
            monkeypatch.delenv(k, raising=False)
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        return importlib.reload(tg)
    yield _load
    for k in GATE_ENV:
        monkeypatch.delenv(k, raising=False)
    importlib.reload(tg)


@pytest.fixture
def store(tmp_path):
    st = UserStore(str(tmp_path / "users.json"))
    for uid, tier in (("101", "basic"), ("102", "pro"), ("103", "elite")):
        st.register(uid, name=f"m{uid}")
        assert st.set_tier(uid, tier)
        assert st.authorize(uid, "trader", by="999")
    return st


# ── the switch ─────────────────────────────────────────────────────────────

def test_the_ladder_is_off_by_default_and_refuses_nobody(gate, store):
    mod = gate()
    assert mod.tiers_enforced() is False
    for feature in (*ADVANCED_PRO, *NEW_PRO, "run_backtest"):
        assert mod.check_user(store, "101", feature) == (True, "ok"), feature


def test_the_switch_reads_true_and_nothing_looser(gate):
    assert gate(TIER_GATE_ENABLED="true").tiers_enforced() is True
    assert gate(TIER_GATE_ENABLED="false").tiers_enforced() is False


# ── what Pro buys ──────────────────────────────────────────────────────────

def test_pro_is_the_tier_of_the_advanced_tools_the_full_scorecard_and_custom_alerts(gate):
    mod = gate()
    for feature in (*ADVANCED_PRO, *NEW_PRO):
        assert mod.FEATURE_MIN_TIER[feature] == "pro", feature
    for feature in ("run_backtest", "walk_forward", "optimize", "learning"):
        assert mod.FEATURE_MIN_TIER[feature] == "elite", feature


def test_enforced_basic_is_refused_what_pro_buys_and_pro_and_elite_are_not(gate, store):
    mod = gate(TIER_GATE_ENABLED="true")
    for feature in (*ADVANCED_PRO, *NEW_PRO):
        assert mod.check_user(store, "101", feature) == (False, "insufficient"), feature
        assert mod.check_user(store, "102", feature) == (True, "ok"), feature
        assert mod.check_user(store, "103", feature) == (True, "ok"), feature
    # The other arm of the ladder: Pro does not buy Elite.
    assert mod.check_user(store, "102", "run_backtest") == (False, "insufficient")


def test_pro_has_no_daily_cap_on_chat_and_basic_does(gate):
    gate()
    from bot.web import chat_quota
    assert chat_quota.is_quota_exempt("basic") is False
    assert chat_quota.is_quota_exempt("pro") is True
    assert chat_quota.is_quota_exempt("elite") is True


def test_the_ladder_card_says_which_part_of_a_free_command_pro_buys(gate, store):
    mod = gate(TIER_GATE_ENABLED="true")
    ladder = mod.plan_ladder(store, "102")
    pro = next(t for t in ladder["tiers"] if t["tier"] == "pro")
    by = {u["feature"]: u for u in pro["unlocks"]}
    assert by["full_scorecard"]["commands"] == ["signals"]
    assert by["full_scorecard"]["part"] == "the per-pair table"
    assert by["custom_alerts"]["commands"] == ["price_alert"]
    assert by["custom_alerts"]["part"] == "arming a new alert"
    # A whole command carries no part: the card names it alone.
    assert "part" not in by["deepscan"] or by["deepscan"]["part"] is None

    from bot.formatters.tier_card import render_tier_card
    card = render_tier_card(mod.tier_reading(store, "102"), ladder)
    assert "/signals (the per-pair table)" in card
    assert "/price_alert (arming a new alert)" in card
    assert "/deepscan" in card and "/deepscan (" not in card

    from bot.token import stars
    pro_benefits = " ".join(stars.benefits(ladder, "pro"))
    assert "/signals (the per-pair table)" in pro_benefits
    assert "/price_alert (arming a new alert)" in pro_benefits


# ── free at every tier ─────────────────────────────────────────────────────

def test_the_safety_commands_answer_at_every_tier_with_the_ladder_on(gate, store):
    mod = gate(TIER_GATE_ENABLED="true")
    for feature in mod.NEVER_GATED:
        assert mod.check_user(store, "101", feature) == (True, "ok"), feature


def test_no_feature_on_the_ladder_sells_a_free_command(gate):
    mod = gate()
    assert {"paper", "trade", "alerts", "watch"} <= mod.ALWAYS_FREE_COMMANDS
    sold = {cmd for pairs in mod.FEATURE_COMMANDS.values() for cmd, _perm in pairs}
    assert not (sold & mod.ALWAYS_FREE_COMMANDS), sorted(sold & mod.ALWAYS_FREE_COMMANDS)
    assert not (sold & mod.NEVER_GATED)


def test_a_free_command_never_asks_the_gate():
    """The handlers of the free commands, and the modules that push signals
    and alerts, call no gate at all. Read from the AST, because a push has no
    command a test could type, and a gate added to one tomorrow must fail
    here rather than reach a Basic member as silence."""
    from tests.source_scan import handler_sources

    free = {f"_cmd_{c}" for c in tg.ALWAYS_FREE_COMMANDS}
    seen = set()
    for path in handler_sources():
        for node in ast.walk(ast.parse(Path(path).read_text(encoding="utf-8"))):
            if isinstance(node, ast.AsyncFunctionDef) and node.name in free:
                seen.add(node.name)
                calls = {getattr(c.func, "attr", getattr(c.func, "id", ""))
                         for c in ast.walk(node) if isinstance(c, ast.Call)}
                assert not (calls & GATE_CALLS), (node.name, sorted(calls & GATE_CALLS))
    assert seen == free, sorted(free - seen)

    for rel in ("bot/core/proactive_monitor.py", "bot/skills/alerts_monitor.py"):
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        calls = {getattr(c.func, "attr", getattr(c.func, "id", ""))
                 for c in ast.walk(tree) if isinstance(c, ast.Call)}
        assert not (calls & GATE_CALLS), (rel, sorted(calls & GATE_CALLS))
        assert "tier_gate" not in {a.name.split(".")[-1] for n in ast.walk(tree)
                                   if isinstance(n, (ast.Import, ast.ImportFrom))
                                   for a in n.names}, rel


def test_the_scan_shows_a_planted_gate():
    """The walk above can see a gate: a planted one is found."""
    tree = ast.parse("async def _cmd_watch(self, u, c):\n"
                     "    if await self._token_gate_blocks(u, 'w', 'x'):\n        return\n")
    calls = {getattr(c.func, "attr", getattr(c.func, "id", ""))
             for c in ast.walk(tree) if isinstance(c, ast.Call)}
    assert calls & GATE_CALLS


# ── /signals: the totals are free, the per-pair table is Pro ───────────────

def _summary():
    pair = {"calls": 3, "target": 1, "stop": 1, "other": 0, "open": 1, "unknown": 0,
            "r_sum": 1.0, "r_n": 2}
    return {"pairs": {"BTC/USDT": dict(pair), "ETH/USDT": dict(pair)},
            "total": {"calls": 6, "target": 2, "stop": 2, "other": 0, "open": 2,
                      "unknown": 0, "r_sum": 2.0, "r_n": 4},
            "oldest_ms": 1_700_000_000_000, "skipped": 0,
            "keep_resolved_s": 14 * 86400, "max_rows": 500}


def _grouping():
    return (lambda entries, key: {"Crypto": list(entries)}, lambda c: "C", lambda s: "Crypto")


def _signals(store, uid, monkeypatch, *, users=None):
    from bot.core import signal_outcomes
    from bot.formatters import signal_history_card
    from bot.skills.portfolio_commands import PortfolioCommands

    monkeypatch.setattr(signal_outcomes, "ledger_summary", _summary)
    real = signal_history_card.render
    monkeypatch.setattr(signal_history_card, "render",
                        lambda s, grouping=None, **kw: real(s, _grouping(), **kw))
    sent: list[str] = []

    async def send(update, text, *a, **k):
        sent.append(text)
    host = types.SimpleNamespace(users=users or store, _get_tg_id=lambda u: uid, _send=send)
    asyncio.run(PortfolioCommands._cmd_signals.__wrapped__(host, object(), object()))
    assert len(sent) == 1
    return sent[0]


def test_ladder_off_everyone_gets_the_per_pair_table(gate, store, monkeypatch):
    gate()
    out = _signals(store, "101", monkeypatch)
    assert "<pre>" in out and " BTC " in out
    assert "All: 6 call(s)" in out
    assert "per-pair breakdown" not in out.lower()


def test_ladder_on_basic_keeps_the_totals_and_is_told_the_table_is_pro(gate, store, monkeypatch):
    gate(TIER_GATE_ENABLED="true")
    out = _signals(store, "101", monkeypatch)
    assert "<pre>" not in out and " BTC " not in out, "the per-pair table is Pro"
    assert "All: 6 call(s) · 2 target / 2 stop" in out, "the totals stay free"
    assert "gross of" in out and "Span:" in out, "and so do the basis and the span"
    assert "The per-pair breakdown is a Pro feature." in out


def test_ladder_on_pro_gets_the_whole_card(gate, store, monkeypatch):
    gate(TIER_GATE_ENABLED="true")
    for uid in ("102", "103"):
        out = _signals(store, uid, monkeypatch)
        assert "<pre>" in out and " BTC " in out and " ETH " in out, uid
        assert "All: 6 call(s)" in out
        assert "Pro feature" not in out


def test_a_tier_that_cannot_be_read_is_said_and_the_totals_still_show(gate, store, monkeypatch):
    gate(TIER_GATE_ENABLED="true")

    class Broken:
        def __getattr__(self, name):
            return getattr(store, name)

        def get_tier(self, uid):
            raise OSError("disk")
    out = _signals(store, "102", monkeypatch, users=Broken())
    assert "<pre>" not in out
    assert "All: 6 call(s)" in out
    assert "Can't read your tier right now." in out


def test_a_gate_bug_never_takes_the_scorecard_away(gate, store, monkeypatch):
    """Fail-open, as `_token_gate_blocks` is: a raising gate shows the card."""
    mod = gate(TIER_GATE_ENABLED="true")

    def boom(*a, **k):
        raise RuntimeError("gate bug")
    monkeypatch.setattr(mod, "check_user", boom)
    out = _signals(store, "101", monkeypatch)
    assert "<pre>" in out and "All: 6 call(s)" in out


def test_the_card_without_its_table_keeps_every_other_line():
    from bot.formatters.signal_history_card import render
    whole = render(_summary(), _grouping())
    short = render(_summary(), _grouping(), per_pair=False, note="NOTE")
    assert "<pre>" in whole and "<pre>" not in short
    kept = [line for line in whole.splitlines()
            if line.startswith(("All:", "<i>Each call", "<i>Span:"))]
    assert len(kept) == 3
    for line in kept:
        assert line in short.splitlines(), line
    assert short.splitlines()[-1] == "NOTE"
    # An unreadable or empty ledger is the same card either way.
    assert render(None, per_pair=False, note="NOTE") == render(None)


# ── the website's door asks the bot ────────────────────────────────────────

class _Handler:
    """What the gateway's member guard reads off its host: the real member
    store and a per-caller rate limiter, which records what it was asked."""

    def __init__(self, users):
        self.users = users
        self.limited: list[str] = []
        self._limiter = self

    def allow(self, key):
        self.limited.append(key)
        return True

    @staticmethod
    def _allowlist_ids():
        return set()


def _check(store, query):
    from aiohttp import web
    from aiohttp.test_utils import make_mocked_request

    from bot.web import user_gateway
    app = web.Application()
    app["tg_handler"] = _Handler(store)
    app["engine"] = None
    req = make_mocked_request("GET", "/tier/check?" + query, app=app)
    resp = asyncio.run(user_gateway.handle_tier_check(req))
    return resp.status, json.loads(resp.body), app["tg_handler"]


def test_the_tier_check_route_answers_the_ladders_verdict(gate, store):
    gate(TIER_GATE_ENABLED="true")
    status, body, host = _check(store, "telegram_id=web:7&feature=custom_alerts")
    assert status == 200
    assert body == {"allowed": False, "reason": "insufficient", "tier": "pro", "tier_name": "Pro"}
    assert host.limited, "the member guard ran"
    assert store.set_tier("web:7", "pro")
    status, body, _ = _check(store, "telegram_id=web:7&feature=custom_alerts")
    assert (status, body["allowed"], body["reason"]) == (200, True, "ok")


def test_the_tier_check_route_allows_everyone_while_the_ladder_is_off(gate, store):
    gate()
    status, body, _ = _check(store, "telegram_id=web:8&feature=custom_alerts")
    assert (status, body["allowed"], body["reason"]) == (200, True, "ok")


def test_the_tier_check_route_refuses_a_feature_the_ladder_does_not_name(gate, store):
    gate(TIER_GATE_ENABLED="true")
    for q in ("telegram_id=web:7&feature=nonsense", "telegram_id=web:7&feature=",
              "telegram_id=web:7&feature=halt"):
        status, body, _ = _check(store, q)
        assert status == 400 and body["error"] == "unknown_feature", q
    status, _body, _ = _check(store, "feature=custom_alerts")
    assert status == 400, "no member"


def test_the_website_door_asks_for_the_feature_the_ladder_names():
    """`custom_alerts` is enforced in the website's alert store, the one place
    both alert doors write. The bot names that door so the two-way coverage
    check can find it; the door must ask for this feature by name."""
    from tests.source_scan import js_code_only
    assert tg.WEBSITE_GATED == {"custom_alerts": "app/lib/alerts.js"}
    for feature, rel in tg.WEBSITE_GATED.items():
        src = js_code_only((ROOT / rel).read_text(encoding="utf-8"))
        assert f"'{feature}'" in src, (feature, rel)
        assert "/tier/check" in src, rel
