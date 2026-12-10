"""The price list the website's /pricing page renders is what /upgrade charges.

Three readings, each asked once:

* the price of a tier: ``STARS_PRO_PRICE`` / ``STARS_ELITE_PRICE`` when set
  to a whole number above zero, the placeholder (Pro 750, Elite 2,000 Stars)
  while unset, and nothing for sale when set to anything else. A typo is not
  a request for the placeholder;
* what a tier adds, read from the ladder (``stars.benefits``), here for the
  role a newcomer is admitted with, because the page speaks to people who
  have no account yet;
* whether it is on sale: ``stars.offers``, the list /upgrade issues
  invoices from.

The switch (``STARS_PAYMENTS_ENABLED``) stays off by default, placeholders or
not. The payload names no stake and no token: the page sells Stars periods.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parent.parent
if __name__ == "__main__":
    sys.path.insert(0, str(REPO))

import pytest  # noqa: E402 - the path line above comes first when run by hand

from bot.token import stars, tier_gate  # noqa: E402
from bot.utils import user_store as us  # noqa: E402
from bot.utils.user_store import SELF_ADMISSION_ROLE, UserStore  # noqa: E402

#: What the website's Node suite reads as "the price list the bot sent".
#: Regenerate with ``python3 tests/test_the_price_list_is_what_upgrade_charges.py``.
FIXTURE = REPO / "app" / "test" / "fixtures" / "pricing_lists.json"
STARS_ENV = ("STARS_PAYMENTS_ENABLED", "STARS_PRO_PRICE", "STARS_ELITE_PRICE",
             "STARS_PERIOD_DAYS", "STARS_TRIAL_DAYS")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in STARS_ENV:
        monkeypatch.delenv(name, raising=False)


def _ladder(enforced=True, basic_cap=5, stake=False):
    """A ladder where both tiers add something, unless told otherwise."""
    return {"enforced": enforced, "stars": False, "stake": stake,
            "stake_min": {"pro": 10_000, "elite": 100_000} if stake else None,
            "tiers": [
                {"tier": "basic", "name": "Basic", "chat_per_day": basic_cap,
                 "premium_analyze": False, "unlocks": []},
                {"tier": "pro", "name": "Pro", "chat_per_day": None, "premium_analyze": False,
                 "unlocks": [{"feature": "deepscan", "commands": ["deepscan"]}]},
                {"tier": "elite", "name": "Elite", "chat_per_day": None,
                 "premium_analyze": False,
                 "unlocks": [{"feature": "run_backtest", "commands": ["backtest"]}]},
            ]}


# ── the price of a tier ────────────────────────────────────────────────────

def test_an_unset_price_is_the_placeholder():
    assert stars.PLACEHOLDER_STARS == {"pro": 1000, "elite": 2000}
    assert stars.price("pro") == 1000 and stars.price_source("pro") == "placeholder"
    assert stars.price("elite") == 2000 and stars.price_source("elite") == "placeholder"


def test_an_empty_price_is_the_placeholder_too(monkeypatch):
    monkeypatch.setenv("STARS_PRO_PRICE", "   ")
    assert stars.price("pro") == 1000 and stars.price_source("pro") == "placeholder"


def test_a_set_price_replaces_the_placeholder(monkeypatch):
    monkeypatch.setenv("STARS_PRO_PRICE", "1200")
    monkeypatch.setenv("STARS_ELITE_PRICE", "3100")
    assert stars.price("pro") == 1200 and stars.price_source("pro") == "set"
    assert stars.price("elite") == 3100 and stars.price_source("elite") == "set"


@pytest.mark.parametrize("raw", ["seven hundred", "0", "-750", "750.0", "7e2"])
def test_an_unreadable_price_sells_nothing_and_is_never_the_placeholder(monkeypatch, raw):
    monkeypatch.setenv("STARS_PRO_PRICE", raw)
    assert stars.price("pro") is None
    assert stars.price_source("pro") == "unreadable"
    assert stars.price("elite") == 2000, "one bad price does not touch the other"


def test_a_bad_price_is_logged_once_per_value_not_on_every_read(monkeypatch, caplog):
    """The price list is read on every /pricing request, so a price that is not
    one is logged the first time it is read, not once per visitor. Another bad
    value is another mistake, and it is logged too."""
    monkeypatch.setattr(stars, "_WARNED", set())
    # The system channel does not propagate, so the capture is put on it.
    channel = logging.getLogger(stars.system_log.name)
    channel.addHandler(caplog.handler)
    try:
        def warned() -> list[str]:
            return [r.getMessage() for r in caplog.records
                    if r.name == channel.name and "STARS_PRO_PRICE" in r.getMessage()]

        monkeypatch.setenv("STARS_PRO_PRICE", "zero")
        for _ in range(3):
            assert stars.price("pro") is None
            stars.price_list(_ladder())
        assert len(warned()) == 1, warned()
        assert "'zero'" in warned()[0]
        monkeypatch.setenv("STARS_PRO_PRICE", "-5")
        assert stars.price("pro") is None
        assert len(warned()) == 2, "a new bad value is logged"
        monkeypatch.setenv("STARS_PRO_PRICE", "zero")
        assert stars.price("pro") is None
        assert len(warned()) == 2, "a value already logged is not logged again"
    finally:
        channel.removeHandler(caplog.handler)


def test_only_pro_and_elite_have_a_price():
    for tier in ("basic", "admin", "", "PRO"):
        assert stars.price(tier) is None
        assert stars.price_source(tier) is None


# ── the switch ─────────────────────────────────────────────────────────────

def test_the_switch_is_off_by_default_even_with_placeholder_prices():
    assert stars.payments_on() is False
    assert stars.offers(_ladder()) == []


def test_with_the_switch_on_the_placeholders_are_what_is_charged(monkeypatch):
    monkeypatch.setenv("STARS_PAYMENTS_ENABLED", "true")
    assert stars.payments_on() is True
    assert [(o["tier"], o["stars"]) for o in stars.offers(_ladder())] == [
        ("pro", 1000), ("elite", 2000)]


def test_with_both_prices_unreadable_the_switch_sells_nothing(monkeypatch):
    monkeypatch.setenv("STARS_PAYMENTS_ENABLED", "true")
    monkeypatch.setenv("STARS_PRO_PRICE", "zero")
    monkeypatch.setenv("STARS_ELITE_PRICE", "zero")
    assert stars.payments_on() is False
    assert stars.offers(_ladder()) == []


# ── the price list ─────────────────────────────────────────────────────────

PRICE_LIST_KEYS = {"currency", "period_days", "payments_on", "tiers", "never_sold",
                   "trial_days"}
TIER_KEYS = {"tier", "name", "stars", "price_source", "benefits", "on_sale", "not_on_sale"}


def _rows(doc):
    return {row["tier"]: row for row in doc["tiers"]}


def test_the_price_list_carries_exactly_what_the_page_renders(monkeypatch):
    monkeypatch.setenv("STARS_PAYMENTS_ENABLED", "true")
    monkeypatch.setenv("STARS_ELITE_PRICE", "2500")
    doc = stars.price_list(_ladder())
    assert set(doc) == PRICE_LIST_KEYS
    assert doc["currency"] == "XTR" and doc["period_days"] == 30 and doc["payments_on"] is True
    assert [row["tier"] for row in doc["tiers"]] == ["pro", "elite"]
    for row in doc["tiers"]:
        assert set(row) == TIER_KEYS
    pro, elite = _rows(doc)["pro"], _rows(doc)["elite"]
    assert (pro["name"], pro["stars"], pro["price_source"]) == ("Pro", 1000, "placeholder")
    assert (elite["name"], elite["stars"], elite["price_source"]) == ("Elite", 2500, "set")
    assert pro["on_sale"] is True and pro["not_on_sale"] is None
    assert pro["benefits"] == stars.benefits(_ladder(), "pro")


def test_the_price_list_says_why_a_tier_is_not_on_sale(monkeypatch):
    off = _rows(stars.price_list(_ladder()))
    assert off["pro"]["on_sale"] is False and off["pro"]["not_on_sale"] == "payments_off"
    assert off["pro"]["stars"] == 1000, "the price is shown while payments are off"

    monkeypatch.setenv("STARS_PAYMENTS_ENABLED", "true")
    monkeypatch.setenv("STARS_PRO_PRICE", "abc")
    rows = _rows(stars.price_list(_ladder()))
    assert rows["pro"]["on_sale"] is False and rows["pro"]["not_on_sale"] == "price_unreadable"
    assert rows["pro"]["stars"] is None, "an unreadable price is not shown as a number"
    assert rows["elite"]["on_sale"] is True

    flat = _ladder(enforced=False, basic_cap=None)
    rows = _rows(stars.price_list(flat))
    assert rows["elite"]["on_sale"] is False and rows["elite"]["not_on_sale"] == "adds_nothing"
    assert rows["elite"]["benefits"] == []


@pytest.mark.parametrize("env", [
    {},
    {"STARS_PAYMENTS_ENABLED": "true"},
    {"STARS_PAYMENTS_ENABLED": "true", "STARS_PRO_PRICE": "x"},
    {"STARS_PAYMENTS_ENABLED": "true", "STARS_ELITE_PRICE": "-1"},
    {"STARS_PAYMENTS_ENABLED": "yes", "STARS_PRO_PRICE": "99", "STARS_PERIOD_DAYS": "7"},
])
@pytest.mark.parametrize("ladder", [_ladder(), _ladder(enforced=False),
                                    _ladder(enforced=False, basic_cap=None)])
def test_on_sale_is_exactly_what_upgrade_would_invoice(monkeypatch, env, ladder):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    doc = stars.price_list(ladder)
    offered = {o["tier"]: o for o in stars.offers(ladder)}
    assert [r["tier"] for r in doc["tiers"] if r["on_sale"]] == list(offered)
    for row in doc["tiers"]:
        if row["on_sale"]:
            assert row["stars"] == offered[row["tier"]]["stars"]
            assert doc["period_days"] == offered[row["tier"]]["days"]


def test_the_price_list_names_no_stake_no_token_and_no_safety_claim(monkeypatch):
    monkeypatch.setenv("STARS_PAYMENTS_ENABLED", "true")
    text = json.dumps(stars.price_list(_ladder(stake=True))).lower()
    for word in ("stake", "token", "rclaw", "safe", "wallet"):
        assert word not in text, word
    # The ladder it was handed did carry a stake: the list left it out.
    assert _ladder(stake=True)["stake_min"] is not None


def test_the_never_sold_list_is_one_list():
    from bot.skills.upgrade_commands import upgrade_card
    doc = stars.price_list(_ladder())
    assert doc["never_sold"] == list(stars.NEVER_SOLD)
    assert stars.NEVER_SOLD == ("the kill switch", "your own positions and risk",
                                "why a trade was refused", "live trading")
    card = upgrade_card(_ladder(), [], paid=False)
    assert ("Never sold: the kill switch, your own positions and risk, why a trade "
            "was refused, and live trading.") in card


# ── the ladder the page reads ──────────────────────────────────────────────

def _commands(ladder, tier):
    row = next(r for r in ladder["tiers"] if r["tier"] == tier)
    return {c for u in row["unlocks"] for c in u["commands"]}


def test_a_role_ladder_lists_only_the_commands_that_role_may_run():
    paper = tier_gate.plan_ladder(role="paper")
    viewer = tier_gate.plan_ladder(role="viewer")
    admin = tier_gate.plan_ladder(role="admin")
    assert "analyze" in _commands(paper, "pro")
    assert "analyze" not in _commands(viewer, "pro")
    assert "patterns" not in _commands(paper, "pro"), "held by no role but the operator's"
    assert "patterns" in _commands(admin, "pro")
    assert "backtest" in _commands(paper, "elite")
    assert _commands(tier_gate.plan_ladder(role="pending"), "pro") == set()


def test_an_unknown_role_runs_nothing():
    assert _commands(tier_gate.plan_ladder(role="nobody"), "pro") == set()


def test_a_caller_and_a_role_together_are_refused(tmp_path):
    st = UserStore(str(tmp_path / "users.json"))
    with pytest.raises(TypeError):
        tier_gate.plan_ladder(st, "42", role="paper")


def test_the_role_ladder_matches_a_real_newcomer(tmp_path, monkeypatch):
    """The page speaks for a self-admitted newcomer: its ladder is the one
    the same newcomer's /upgrade reads."""
    monkeypatch.setattr(us, "_now_ts", lambda: 1_800_000_000.0)
    st = UserStore(str(tmp_path / "users.json"))
    st.register("42", name="Newcomer", auto_role=SELF_ADMISSION_ROLE)
    assert st.get("42")["role"] == SELF_ADMISSION_ROLE
    by_role = tier_gate.plan_ladder(role=SELF_ADMISSION_ROLE)
    by_caller = tier_gate.plan_ladder(st, "42")
    for tier in ("pro", "elite"):
        assert _commands(by_role, tier) == _commands(by_caller, tier)


# ── the gateway door ───────────────────────────────────────────────────────

def _call(handler, path="/public/pricing"):
    from aiohttp import web
    from aiohttp.test_utils import make_mocked_request
    app = web.Application()
    app["engine"] = None
    app["tg_handler"] = None
    req = make_mocked_request("GET", path, app=app)
    return asyncio.run(handler(req))


def test_the_gateway_serves_the_price_list_without_an_account(monkeypatch):
    from bot.web import user_gateway
    monkeypatch.setenv("STARS_PAYMENTS_ENABLED", "true")
    monkeypatch.setattr(tier_gate, "plan_ladder",
                        lambda users=None, uid=None, *, role=None: _ladder())
    resp = _call(user_gateway.handle_pricing_public)
    assert resp.status == 200
    doc = json.loads(resp.text)
    assert doc == stars.price_list(_ladder())


def test_the_gateway_reads_the_newcomers_ladder(monkeypatch):
    from bot.web import user_gateway
    seen = []

    def ladder(users=None, uid=None, *, role=None):
        seen.append((users, uid, role))
        return _ladder()

    monkeypatch.setattr(tier_gate, "plan_ladder", ladder)
    assert _call(user_gateway.handle_pricing_public).status == 200
    assert seen == [(None, None, SELF_ADMISSION_ROLE)]


def test_a_price_list_that_cannot_be_read_is_not_an_empty_one(monkeypatch):
    from bot.web import user_gateway

    def broken(users=None, uid=None, *, role=None):
        raise RuntimeError("ladder store at /secret/path is gone")

    monkeypatch.setattr(tier_gate, "plan_ladder", broken)
    resp = _call(user_gateway.handle_pricing_public)
    assert resp.status == 503
    doc = json.loads(resp.text)
    assert doc == {"error": "unreadable", "detail": "RuntimeError"}
    assert "secret" not in resp.text


def test_the_gateway_registers_the_route():
    from bot.web import user_gateway
    app = user_gateway.build_gateway(None, None)
    routes = {(r.method, r.resource.canonical) for r in app.router.routes()
              if r.resource is not None}
    assert ("GET", "/public/pricing") in routes
    handler = next(r.handler for r in app.router.routes()
                   if r.resource is not None and r.resource.canonical == "/public/pricing")
    assert handler is user_gateway.handle_pricing_public


def test_the_upgrade_invoice_charges_the_listed_price(tmp_path, monkeypatch):
    """Drive /upgrade with the placeholders: the Stars on each invoice are
    the Stars on the price list."""
    from bot.skills.upgrade_commands import UpgradeCommands
    monkeypatch.setenv("STARS_PAYMENTS_ENABLED", "true")
    monkeypatch.setattr(us, "_now_ts", lambda: 1_800_000_000.0)
    monkeypatch.setattr(tier_gate, "plan_ladder", lambda users=None, uid=None, **kw: _ladder())
    st = UserStore(str(tmp_path / "users.json"))
    st.register("42", name="Buyer")
    invoices = []

    class _Bot:
        async def send_message(self, chat_id, text, **kw):
            pass

        async def send_invoice(self, **kw):
            invoices.append(kw)

    class _Host:
        _cmd_upgrade = UpgradeCommands._cmd_upgrade
        _notify_operator_upgrade = UpgradeCommands._notify_operator_upgrade
        users = st

        async def _send(self, update, text, reply_markup=None, edit=False):
            pass

        def _get_tg_id(self, update):
            return "42"

        async def _guard(self, update, permission, ctx=None):
            return True

        @staticmethod
        def _operator_chat_ids():
            return []

    upd = SimpleNamespace(effective_user=SimpleNamespace(id=42, first_name="Buyer"),
                          effective_chat=SimpleNamespace(id=42))
    asyncio.run(_Host()._cmd_upgrade(upd, SimpleNamespace(bot=_Bot(), args=[])))
    listed = {r["tier"]: r["stars"] for r in stars.price_list(_ladder())["tiers"]}
    charged = {stars.parse_payload(i["payload"])["tier"]: i["prices"][0].amount
               for i in invoices}
    assert charged == listed == {"pro": 1000, "elite": 2000}


# ── the website reads what the bot makes ───────────────────────────────────

#: One price list per state the page draws, each made by ``price_list``.
FIXTURE_CASES = {
    "open": ({"STARS_PAYMENTS_ENABLED": "true", "STARS_ELITE_PRICE": "2500"}, {}),
    "payments_off": ({}, {}),
    "price_unreadable": ({"STARS_PAYMENTS_ENABLED": "true", "STARS_PRO_PRICE": "abc"}, {}),
    "adds_nothing": ({"STARS_PAYMENTS_ENABLED": "true"},
                     {"enforced": False, "basic_cap": None}),
}


@contextmanager
def _stars_env(values):
    saved = {name: os.environ.get(name) for name in STARS_ENV}
    try:
        for name in STARS_ENV:
            os.environ.pop(name, None)
        os.environ.update(values)
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def fixture_cases() -> dict:
    out = {}
    for name, (env, ladder_kw) in FIXTURE_CASES.items():
        with _stars_env(env):
            out[name] = stars.price_list(_ladder(**ladder_kw))
    return out


def test_the_website_fixture_is_what_the_bot_makes():
    """``app/test/fixtures/pricing_lists.json`` is read by the Node suite as
    the bot's answer. It is made here, so a changed key reaches the website's
    tests in the same commit."""
    assert json.loads(FIXTURE.read_text(encoding="utf-8")) == fixture_cases(), (
        "regenerate with: python3 tests/test_the_price_list_is_what_upgrade_charges.py")


def test_the_fixture_covers_every_reason_a_tier_is_not_on_sale():
    seen = {row["not_on_sale"] for doc in fixture_cases().values() for row in doc["tiers"]}
    assert seen == {None, stars.NOT_ON_SALE_PAYMENTS_OFF, stars.NOT_ON_SALE_PRICE_UNREADABLE,
                    stars.NOT_ON_SALE_ADDS_NOTHING}


if __name__ == "__main__":
    FIXTURE.write_text(json.dumps(fixture_cases(), indent=2, sort_keys=True) + "\n",
                       encoding="utf-8")
    print(f"wrote {FIXTURE.relative_to(REPO)}")
