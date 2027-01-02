"""The desk: the one gate both doors of the admin v2.1 path go through.

The real desk, the real order flow and the real client against an in-memory
Bitget. What is pinned here:

* off by default: with the switch unset every ask answers "off" and nothing
  is read, written or sent;
* allowlisted admins only, asked here as well as at the door;
* a ticket is one admin's, lives sixty seconds, and is good once;
* the whole gate runs again at the OK, on fresh readings;
* a key is the caller's own, must not be able to withdraw, and must not open
  the operator's account; the key never appears in a result;
* per-order and daily caps, and leverage of at most ten;
* paper sends nothing signed, and the live venue is shut unless the guard's
  door says otherwise;
* one admin never sees or moves another's book;
* the keeper protects and books, and signs for nobody off the allowlist.
"""
from __future__ import annotations

import json
import threading
from decimal import Decimal

import pytest

from bot.claw_guard.verdicts import ALLOW_TEXT, BLOCK_PREFIX, CONFIRM_PREFIX
from bot.core.exchange_credentials import (
    LINK_OTHER_ACCOUNT,
    LINK_SAME_ACCOUNT,
    LINK_SAME_KEY,
    LINK_UNREAD,
    NO_OPERATOR_KEYS,
    LinkReading,
)
from bot.core.v21 import recipe, snapshot
from bot.core.v21_trade import book, desk, flags, flow, kill, venue
from bot.utils.json_store import StoreUnreadable
from bot.web import mainnet_guard as guard
from tests.v21_trade_fakes import KEYS, FakeBitget, KeyRouter

NOW = 1_796_515_200_000  # 2026-12-06 00:00:00 UTC
ALICE, BOB, STRANGER = "1001", "1002", "9009"
ALICE_KEYS = {"api_key": "alice-key-AAAA1111", "api_secret": "alice-secret-BBBB2222",
              "passphrase": "alice-phrase-CCCC3333"}
BOB_KEYS = {"api_key": "bob-key-DDDD4444", "api_secret": "bob-secret-EEEE5555",
            "passphrase": "bob-phrase-FFFF6666"}
PAPER_ENV = {flags.FLAG_ENABLED: "1"}
DEMO_ENV = {flags.FLAG_ENABLED: "1", flags.FLAG_DEMO: "1"}
LIVE_ENV = {flags.FLAG_ENABLED: "1", flags.FLAG_LIVE: "1"}
ATRS = {"BTCUSDT": "800", "ETHUSDT": "40", "SUIUSDT": "0.05"}


class FakeClock:
    def __init__(self) -> None:
        self.ms = NOW
        self.slept: list[float] = []

    def now_ms(self) -> int:
        return self.ms

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.ms += int(seconds * 1000)


def row(symbol: str = "BTCUSDT", side: str = "long", **over) -> dict:
    """A read row whose flip is a fresh entry at ``NOW``."""
    out = {
        "symbol": symbol, "base": recipe.base_asset(symbol),
        "tier": recipe.rule_for(symbol).tier, "state": snapshot.STATE_READ, "side": side,
        "prev_side": "short" if side == "long" else "long",
        "bar_ts": NOW - recipe.FOUR_HOUR_MS, "close": "97000", "atr": ATRS.get(symbol, "1"),
        "atr_pct": "0.8", "ut_trail": "96000", "trend": "up", "trend_multiplier": "1.0",
        "stop_ref": "94600",
        "take_profit_ref": str(Decimal("97000") + recipe.TP_ATR_MULT * Decimal("800")),
        "flip_first_close_ms": NOW - 10 * recipe.MINUTE_MS, "flip_age_floor": False,
        "entry_rule": snapshot.ENTRY_RULE_WINDOW,
        "entry_open_until_ms": NOW + 20 * recipe.MINUTE_MS, "acted_side": None,
    }
    out.update(over)
    return out


def reading(*rows: dict, now_ms: int = NOW) -> dict:
    return snapshot.build_snapshot(rows or (row(), row("ETHUSDT")), now_ms)


class World:
    """One desk and everything it reads, each piece a test can change."""

    def __init__(self, tmp_path, *, env: dict, demo: bool = False, accounts=None,
                 live_door=None) -> None:
        self.clock = FakeClock()
        self.fakes = accounts or [FakeBitget(demo=demo, keys=ALICE_KEYS),
                                  FakeBitget(demo=demo, keys=BOB_KEYS)]
        self.fake = self.fakes[0]
        self.env = dict(env)
        self.admins = {ALICE, BOB}
        self.stored: dict[str, dict | None] = {ALICE: dict(ALICE_KEYS), BOB: dict(BOB_KEYS)}
        self.snapshot: dict | None = reading()
        self.sandbox: bool | None = demo
        self.scope: dict = {"withdraw": "off", "ip_allowlist": ["203.0.113.7"],
                            "account_uid": "u1", "account_uid_error": None}
        self.link: object = LinkReading(LINK_OTHER_ACCOUNT)
        self.per_user_live = False
        self.read: list[str] = []
        self.book_path = tmp_path / "book.json"
        self.kill_path = tmp_path / "v21.KILL"
        self._tickets = iter(f"aaaaaa{a}{b}" for a in "abcdefgh" for b in "abcdefgh234567")

        def snap():
            self.read.append("snapshot")
            return self.snapshot

        def keys(admin_id):
            self.read.append(f"keys:{admin_id}")
            got = self.stored.get(admin_id)
            if isinstance(got, Exception):
                raise got
            return got

        async def probe(api_key, api_secret, passphrase, sandbox):
            self.read.append(f"probe:{sandbox}")
            if isinstance(self.scope, Exception):
                raise self.scope
            return self.scope

        async def link(fields):
            self.read.append("link")
            if isinstance(self.link, Exception):
                raise self.link
            return self.link

        def per_user_live():
            if isinstance(self.per_user_live, Exception):
                raise self.per_user_live
            return self.per_user_live

        deps = desk.Deps(
            snapshot=snap, is_admin=lambda i: i in self.admins, keys=keys, env=self.env,
            now_ms=self.clock.now_ms, sleep=self.clock.sleep, sandbox=lambda: self.sandbox,
            probe=probe, link=link, per_user_live=per_user_live,
            transport=KeyRouter(*self.fakes), book_path=self.book_path,
            kill_path=self.kill_path, new_ticket_id=lambda: next(self._tickets))
        if live_door is not None:
            deps.live_door = live_door
        self.desk = desk.Desk(deps)

    # --- what a test asks ---------------------------------------------------------------

    async def open(self, who: str = ALICE, market: str = "BTC") -> dict:
        drawn = await desk.propose_entry(self.desk, who, market)
        assert drawn["state"] == desk.STATE_NEEDS_OK, drawn
        return await desk.confirm(self.desk, who, drawn["ticket"]["id"])

    def records(self, who: str = ALICE) -> dict:
        return book.records(who, path=self.book_path)

    def usage(self, who: str = ALICE, mode: str = flags.DEMO):
        return book.day_usage(self.records(who), mode, book.utc_day(self.clock.now_ms()))

    def signed(self) -> list[dict]:
        return [r for fake in self.fakes for r in fake.requests
                if r["path"] not in venue.PUBLIC_PATHS]

    def placed(self, fake: FakeBitget | None = None) -> list[dict]:
        return [r["payload"] for r in (fake or self.fake).sent(venue.PATH_PLACE_ORDER)]


@pytest.fixture()
def paper(tmp_path):
    return World(tmp_path, env=PAPER_ENV)


@pytest.fixture()
def demo(tmp_path):
    return World(tmp_path, env=DEMO_ENV, demo=True)


def _blocked(result: dict, fragment: str) -> None:
    assert result["state"] == desk.STATE_BLOCKED, result
    assert result["verdict"] == BLOCK_PREFIX + result["reason"]
    assert fragment in result["reason"], result["reason"]


# --- off by default -------------------------------------------------------------------------


async def test_with_the_switch_unset_every_ask_answers_off_and_touches_nothing(tmp_path):
    w = World(tmp_path, env={}, demo=True)
    # The Demo and live switches alone turn nothing on.
    for env in ({}, {flags.FLAG_DEMO: "1"}, {flags.FLAG_LIVE: "1"},
                {flags.FLAG_ENABLED: "0"}, {flags.FLAG_ENABLED: "yes"}):
        w.env.clear()
        w.env.update(env)
        answers = [
            await desk.propose_entry(w.desk, ALICE, "BTC"),
            await desk.propose_close(w.desk, ALICE, "BTC"),
            await desk.confirm(w.desk, ALICE, "aaaaaaaa"),
            desk.status(w.desk, ALICE),
            desk.engage_kill(w.desk, ALICE),
            desk.release_kill(w.desk, ALICE),
            desk.discard(w.desk, ALICE, "aaaaaaaa"),
        ]
        assert [a["state"] for a in answers] == [desk.STATE_OFF] * 7, env
        assert await desk.keep(w.desk) == []
    assert w.read == [] and all(fake.requests == [] for fake in w.fakes)
    assert not w.book_path.exists() and not w.kill_path.exists()
    assert w.desk.tickets == {} and w.desk.sessions == {}


def test_the_switch_is_off_in_a_bare_environment(monkeypatch):
    for name in (flags.FLAG_ENABLED, flags.FLAG_DEMO, flags.FLAG_LIVE):
        monkeypatch.delenv(name, raising=False)
    assert flags.resolve_mode(None, sandbox=False).venue == flags.OFF


# --- who may ask ------------------------------------------------------------------------------


@pytest.mark.parametrize("caller", [STRANGER, "web:12", "", None, "12a", "-1001", " ",
                                    "١٠٠١", 1001.5, True])
async def test_a_caller_off_the_allowlist_is_blocked_before_anything_is_read(demo, caller):
    answers = [
        await desk.propose_entry(demo.desk, caller, "BTC"),
        await desk.propose_close(demo.desk, caller, "BTC"),
        await desk.confirm(demo.desk, caller, "aaaaaaaa"),
        desk.status(demo.desk, caller),
        desk.engage_kill(demo.desk, caller),
        desk.release_kill(demo.desk, caller),
        desk.discard(demo.desk, caller, "aaaaaaaa"),
    ]
    for answer in answers:
        _blocked(answer, desk.NOT_AN_ADMIN)
    assert demo.read == [] and demo.signed() == []
    assert not demo.kill_path.exists() and not demo.book_path.exists()


async def test_an_allowlisted_admin_is_let_through_where_a_stranger_is_not(demo):
    assert (await desk.propose_entry(demo.desk, ALICE, "BTC"))["state"] == desk.STATE_NEEDS_OK
    assert (await desk.propose_entry(demo.desk, 1001, "ETH"))["state"] == desk.STATE_NEEDS_OK


@pytest.mark.parametrize("answer", [1, "yes", None, [ALICE]])
async def test_only_a_real_true_from_the_allowlist_admits(demo, answer):
    demo.desk.deps.is_admin = lambda _i: answer
    _blocked(await desk.propose_entry(demo.desk, ALICE, "BTC"), desk.NOT_AN_ADMIN)


async def test_an_allowlist_that_cannot_be_read_admits_nobody(demo):
    def broken(_i):
        raise OSError("users.json")
    demo.desk.deps.is_admin = broken
    _blocked(await desk.propose_entry(demo.desk, ALICE, "BTC"), desk.NOT_AN_ADMIN)


def test_the_admin_rule_is_the_env_list_or_a_stored_role_and_nothing_else(monkeypatch):
    """Re-pointed 8 December 2026. This pinned "the list alone; a stored admin
    role does not open this path", while both doors of the path admit by the
    bot's one rule (store role OR list) and the server's list is empty, so an
    admin the door let in was refused here. Now the desk asks that one rule,
    and the arms this test never had are pinned: with both sources empty
    nobody is admitted, and only the role ``admin`` counts."""
    import dataclasses

    import bot.config as config

    listed = dataclasses.replace(config.CONFIG.telegram, admin_ids=f"{ALICE}, {BOB}")
    monkeypatch.setattr(config, "CONFIG", dataclasses.replace(config.CONFIG, telegram=listed))
    assert desk.on_admin_allowlist(ALICE) is True
    assert desk.on_admin_allowlist(BOB) is True
    assert desk.on_admin_allowlist(STRANGER) is False
    assert desk.on_admin_allowlist("") is False
    # The handler's rule admits a stored admin role, and so does this path now.
    from bot.admin_preview import telegram_admin
    stored = {STRANGER: {"role": "admin"}}
    assert telegram_admin(STRANGER, store=stored) is True
    assert desk.on_admin_allowlist(STRANGER, store=stored) is True
    for role in ("trader", "paper", "viewer", "Admin", None):
        assert desk.on_admin_allowlist(STRANGER, store={STRANGER: {"role": role}}) is False, role
    # Every source empty: nobody, a formerly listed id included.
    empty = dataclasses.replace(config.CONFIG.telegram, admin_ids="")
    monkeypatch.setattr(config, "CONFIG", dataclasses.replace(config.CONFIG, telegram=empty))
    for uid in (ALICE, BOB, STRANGER):
        assert desk.on_admin_allowlist(uid, store={}) is False, uid
        assert desk.on_admin_allowlist(uid) is False, uid
    assert desk.Deps(snapshot=lambda: None).is_admin is desk.on_admin_allowlist


def test_a_stored_admin_role_on_disk_opens_this_path_and_an_unreadable_file_opens_it_for_nobody(
        monkeypatch):
    """Re-pointed 8 December 2026. This pinned that an admin role in
    ``data/users.json``, which the handler's rule honours, did not open this
    path. It does now, the same rule at the door and here. The stricter arm it
    gains: a file that is there and cannot be read admits nobody, a listed id
    included, where the preview rule (``telegram_admin``) still asks the list."""
    import dataclasses

    import bot.config as config
    from bot.admin_preview import telegram_admin
    from bot.utils.paths import state_path

    listed = dataclasses.replace(config.CONFIG.telegram, admin_ids=ALICE)
    monkeypatch.setattr(config, "CONFIG", dataclasses.replace(config.CONFIG, telegram=listed))
    users = state_path("data/users.json")
    users.parent.mkdir(parents=True, exist_ok=True)
    users.write_text(json.dumps({STRANGER: {"role": "admin"}, BOB: {"role": "trader"}}),
                     encoding="utf-8")
    assert telegram_admin(STRANGER) is True, "the fixture: the handler's rule admits this id"
    assert desk.on_admin_allowlist(STRANGER) is True
    assert desk.on_admin_allowlist(ALICE) is True
    assert desk.on_admin_allowlist(BOB) is False
    for unreadable in ("{not json", json.dumps([STRANGER, ALICE]), "\udcff"):
        users.write_text(unreadable, encoding="utf-8", errors="surrogateescape")
        assert telegram_admin(ALICE) is True, "the preview rule still asks the list"
        assert desk.on_admin_allowlist(STRANGER) is False, unreadable
        assert desk.on_admin_allowlist(ALICE) is False, unreadable


@pytest.mark.parametrize("caller", ["web:12", "12a", "-1001", "١٠٠١", "1001.5", "１００１"])
async def test_an_id_that_is_not_a_plain_number_is_nobody_even_where_the_list_names_it(
        demo, caller):
    """A book and a key are kept under a numeric Telegram id. A list entry of
    any other shape names no such id, so it admits nobody."""
    demo.admins.add(caller)
    assert demo.desk.deps.is_admin(caller) is True, "the fixture: the list itself says yes"
    _blocked(desk.engage_kill(demo.desk, caller), desk.NOT_AN_ADMIN)
    _blocked(desk.release_kill(demo.desk, caller), desk.NOT_AN_ADMIN)
    _blocked(desk.status(demo.desk, caller), desk.NOT_AN_ADMIN)
    _blocked(await desk.propose_entry(demo.desk, caller, "BTC"), desk.NOT_AN_ADMIN)
    _blocked(await desk.propose_close(demo.desk, caller, "BTC"), desk.NOT_AN_ADMIN)
    _blocked(await desk.confirm(demo.desk, caller, "aaaaaaaa"), desk.NOT_AN_ADMIN)
    assert demo.read == [] and demo.signed() == []
    assert not demo.kill_path.exists() and not demo.book_path.exists()


# --- modes ------------------------------------------------------------------------------------


@pytest.mark.parametrize("env, sandbox, fragment", [
    (DEMO_ENV, False, "not on Bitget Demo"),
    (DEMO_ENV, None, "could not be read"),
    (LIVE_ENV, True, "is on Bitget Demo"),
    (LIVE_ENV, None, "could not be read"),
    (DEMO_ENV | LIVE_ENV, True, "both set"),
    (DEMO_ENV | LIVE_ENV, False, "both set"),
])
async def test_switches_that_disagree_block_and_never_fall_to_the_nearest_mode(
        tmp_path, env, sandbox, fragment):
    w = World(tmp_path, env=env, demo=bool(sandbox))
    w.sandbox = sandbox
    _blocked(await desk.propose_entry(w.desk, ALICE, "BTC"), fragment)
    _blocked(await desk.propose_close(w.desk, ALICE, "BTC"), fragment)
    assert await desk.keep(w.desk) == []
    shown = desk.status(w.desk, ALICE)
    assert shown["mode"] == flags.BLOCKED and fragment in shown["mode_reason"]
    assert w.signed() == [] and all(fake.requests == [] for fake in w.fakes)


# --- paper ------------------------------------------------------------------------------------


async def test_a_ticket_s_take_profit_reads_the_recipe_when_it_is_drawn(paper, monkeypatch):
    monkeypatch.setattr(recipe, "TP_ATR_MULT", Decimal("7.5"))
    drawn = await desk.propose_entry(paper.desk, ALICE, "btc")
    assert Decimal(drawn["ticket"]["take_profit"]) == (
        Decimal("97000.0") + Decimal("7.5") * Decimal(ATRS["BTCUSDT"]))
    assert drawn["ticket"]["stop"] == "94600.0", "the stop did not follow it"


async def test_paper_draws_a_ticket_and_its_ok_sends_nothing_signed(paper):
    drawn = await desk.propose_entry(paper.desk, ALICE, "btc")
    assert drawn["state"] == desk.STATE_NEEDS_OK
    assert drawn["verdict"] == (CONFIRM_PREFIX
                                + "open LONG BTC with 12 USDT margin at 5x isolated (paper)")
    ticket = drawn["ticket"]
    assert (ticket["mode"], ticket["symbol"], ticket["side"]) == ("paper", "BTCUSDT", "long")
    assert (ticket["margin"], ticket["leverage"]) == ("12", 5)
    assert ticket["expires_ms"] == NOW + 60_000
    # 12 USDT at 5x is 60 USDT of BTC at 97000: 0.0006 contracts, stop 3 ATR below.
    assert (ticket["entry"], ticket["size"]) == ("97000.0", "0.0006")
    assert ticket["stop"] == "94600.0"
    assert Decimal(ticket["take_profit"]) == (
        Decimal("97000.0") + recipe.TP_ATR_MULT * Decimal(ATRS["BTCUSDT"]))
    assert paper.records() == {}, "a ticket is not an order"

    done = await desk.confirm(paper.desk, ALICE, ticket["id"])
    assert (done["state"], done["verdict"]) == (desk.STATE_DONE, ALLOW_TEXT)
    assert done["outcome"]["result"] == flow.RESULT_OPENED
    held = paper.records()[ticket["id"]]
    assert (held["state"], held["mode"], held["size"]) == (book.STATE_OPEN, "paper", "0.0006")
    assert held["stop_resting"] is True and held["tp_oid"]
    # Paper reads the market keyless and signs nothing; no key is even looked up.
    assert paper.signed() == [] and all(fake.writes() == [] for fake in paper.fakes)
    assert not any(r.startswith(("keys", "probe", "link")) for r in paper.read)
    assert {r["path"] for r in paper.fake.requests} <= set(venue.PUBLIC_PATHS)


async def test_paper_needs_no_key_at_all(paper):
    paper.stored[ALICE] = None
    assert (await paper.open())["outcome"]["result"] == flow.RESULT_OPENED


async def test_the_margin_follows_the_trend_multiplier(paper):
    paper.snapshot = reading(row(trend="down", trend_multiplier="0.5"))
    drawn = await desk.propose_entry(paper.desk, ALICE, "BTC")
    assert drawn["ticket"]["margin"] == "6" and drawn["ticket"]["size"] == "0.0003"
    assert drawn["ticket"]["trend_multiplier"] == "0.5"


async def test_a_short_signal_draws_a_short_ticket(paper):
    paper.snapshot = reading(row(side="short"))
    drawn = await desk.propose_entry(paper.desk, ALICE, "BTC")
    assert drawn["ticket"]["side"] == "short"
    # A short rests on the ask, with its stop above and its target below.
    assert drawn["ticket"]["entry"] == "97000.1"
    assert Decimal(drawn["ticket"]["stop"]) > Decimal(drawn["ticket"]["entry"])
    assert Decimal(drawn["ticket"]["take_profit"]) < Decimal(drawn["ticket"]["entry"])


# --- the ticket: one admin's, sixty seconds, once ---------------------------------------------


async def test_an_ok_is_good_once(demo):
    drawn = await desk.propose_entry(demo.desk, ALICE, "BTC")
    first = await desk.confirm(demo.desk, ALICE, drawn["ticket"]["id"])
    assert first["outcome"]["result"] == flow.RESULT_OPENED
    again = await desk.confirm(demo.desk, ALICE, drawn["ticket"]["id"])
    _blocked(again, "already used")
    entries = [p for p in demo.placed() if p["clientOid"].split("-")[2] == "en"]
    assert len(entries) == 1
    assert demo.usage() == (Decimal(first["record"]["margin"]), 1)


@pytest.mark.parametrize("waited_ms, opens", [(59_999, True), (60_000, False), (600_000, False)])
async def test_an_ok_is_good_for_sixty_seconds(demo, waited_ms, opens):
    drawn = await desk.propose_entry(demo.desk, ALICE, "BTC")
    demo.clock.ms += waited_ms
    done = await desk.confirm(demo.desk, ALICE, drawn["ticket"]["id"])
    if opens:
        assert done["outcome"]["result"] == flow.RESULT_OPENED
    else:
        _blocked(done, "expired")
        assert demo.placed() == [] and demo.records() == {}


async def test_another_admin_cannot_confirm_a_ticket_and_does_not_burn_it(demo):
    drawn = await desk.propose_entry(demo.desk, ALICE, "BTC")
    _blocked(await desk.confirm(demo.desk, BOB, drawn["ticket"]["id"]), "not yours")
    assert demo.signed() == [] or all(
        r["path"] != venue.PATH_PLACE_ORDER for r in demo.signed())
    assert demo.records(BOB) == {}
    done = await desk.confirm(demo.desk, ALICE, drawn["ticket"]["id"])
    assert done["outcome"]["result"] == flow.RESULT_OPENED
    assert demo.placed(demo.fakes[1]) == [], "nothing of Alice's went to Bob's account"


async def test_a_made_up_ticket_is_blocked(demo):
    for ticket_id in ("zzzzzzzz", "", None, "../../etc", 7):
        _blocked(await desk.confirm(demo.desk, ALICE, ticket_id), "not yours")
    assert demo.placed() == []


async def test_a_discarded_ticket_cannot_be_confirmed(demo):
    drawn = await desk.propose_entry(demo.desk, ALICE, "BTC")
    assert desk.discard(demo.desk, BOB, drawn["ticket"]["id"])["discarded"] is False
    _blocked(desk.discard(demo.desk, STRANGER, drawn["ticket"]["id"]), desk.NOT_AN_ADMIN)
    assert desk.discard(demo.desk, ALICE, drawn["ticket"]["id"])["discarded"] is True
    _blocked(await desk.confirm(demo.desk, ALICE, drawn["ticket"]["id"]), "not yours")
    assert demo.placed() == []


async def test_old_tickets_and_their_approvals_are_dropped(demo):
    first = await desk.propose_entry(demo.desk, ALICE, "BTC")
    demo.clock.ms += 121_000
    demo.snapshot = reading(now_ms=demo.clock.ms)
    second = await desk.propose_entry(demo.desk, ALICE, "ETH")
    assert list(demo.desk.tickets[ALICE]) == [second["ticket"]["id"]]
    assert len(demo.desk.sessions[ALICE]["pending"]) == 1
    _blocked(await desk.confirm(demo.desk, ALICE, first["ticket"]["id"]), "not yours")


# --- the gate runs again at the OK ------------------------------------------------------------


def _kill(w: World) -> None:
    kill.engage(BOB, w.clock.now_ms(), path=w.kill_path)


def _flip(w: World) -> None:
    w.snapshot = reading(row(side="short"))


def _next_bar(w: World) -> None:
    w.snapshot = reading(row(bar_ts=NOW))


def _stale(w: World) -> None:
    w.clock.ms += 21 * recipe.MINUTE_MS  # past fresh_until_ms; the ticket itself is then old too


def _window_shut(w: World) -> None:
    w.snapshot = reading(row(entry_open_until_ms=NOW + 10_000))
    w.clock.ms += 30_000


def _unread(w: World) -> None:
    w.snapshot = reading(snapshot.unread_row("BTCUSDT", snapshot.REASON_STALE_DATA))


def _cap_cut(w: World) -> None:
    w.env[flags.ENV_ORDER_MARGIN] = "5"


def _leverage_changed(w: World) -> None:
    w.env[flags.ENV_LEVERAGE] = "3"


def _key_can_withdraw(w: World) -> None:
    w.scope = dict(w.scope, withdraw="on")


def _key_gone(w: World) -> None:
    w.stored[ALICE] = None


def _same_account(w: World) -> None:
    w.link = LinkReading(LINK_SAME_ACCOUNT)


def _off_allowlist(w: World) -> None:
    w.admins.discard(ALICE)


def _switched_off(w: World) -> None:
    w.env.pop(flags.FLAG_ENABLED)


def _to_paper(w: World) -> None:
    w.env.pop(flags.FLAG_DEMO)


def _half_trend(w: World) -> None:
    w.snapshot = reading(row(trend="down", trend_multiplier="0.5"))


@pytest.mark.parametrize("change, fragment", [
    (_kill, kill.REASON_KILL),
    (_flip, "changed since this ticket was drawn"),
    (_next_bar, "changed since this ticket was drawn"),
    (_half_trend, "changed since this ticket was drawn"),
    (_cap_cut, "changed since this ticket was drawn"),
    (_leverage_changed, "changed since this ticket was drawn"),
    (_window_shut, "close-only"),
    (_unread, "could not be read"),
    (_key_can_withdraw, "can withdraw"),
    (_key_gone, "no readable Bitget key"),
    (_same_account, "operator's own"),
    (_to_paper, "the mode changed"),
], ids=lambda value: getattr(value, "__name__", None))
async def test_what_changed_between_the_ticket_and_the_ok_stops_the_order(demo, change, fragment):
    drawn = await desk.propose_entry(demo.desk, ALICE, "BTC")
    change(demo)
    _blocked(await desk.confirm(demo.desk, ALICE, drawn["ticket"]["id"]), fragment)
    assert demo.placed() == [] and demo.fake.sent(venue.PATH_PLACE_STRATEGY) == []
    assert demo.fake.sent(venue.PATH_SET_LEVERAGE) == []
    assert demo.records() == {} or demo.usage() == (Decimal(0), 0)
    # The refused OK spent the ticket: asking again does not run it.
    assert drawn["ticket"]["id"] not in demo.desk.tickets.get(ALICE, {})


async def test_switched_off_between_the_ticket_and_the_ok_places_nothing(demo):
    drawn = await desk.propose_entry(demo.desk, ALICE, "BTC")
    _switched_off(demo)
    assert (await desk.confirm(demo.desk, ALICE, drawn["ticket"]["id"]))["state"] == desk.STATE_OFF
    assert demo.placed() == [] and demo.records() == {}


async def test_taken_off_the_allowlist_between_the_ticket_and_the_ok_places_nothing(demo):
    drawn = await desk.propose_entry(demo.desk, ALICE, "BTC")
    _off_allowlist(demo)
    sent = len(demo.signed())
    _blocked(await desk.confirm(demo.desk, ALICE, drawn["ticket"]["id"]), desk.NOT_AN_ADMIN)
    assert demo.placed() == [] and demo.records() == {} and len(demo.signed()) == sent


async def test_the_allowlist_is_asked_again_where_the_ok_is_spent(demo):
    """Once at the door of the confirm, and once more where the approval is
    granted. An id that leaves the list between the two gets no grant."""
    drawn = await desk.propose_entry(demo.desk, ALICE, "BTC")
    asked: list[str] = []

    def listed_at_the_door_only(admin_id):
        asked.append(admin_id)
        return len(asked) == 1

    demo.desk.deps.is_admin = listed_at_the_door_only
    _blocked(await desk.confirm(demo.desk, ALICE, drawn["ticket"]["id"]), "not yours to confirm")
    assert asked == [ALICE, ALICE]
    assert demo.placed() == [] and demo.records() == {}
    assert drawn["ticket"]["id"] not in demo.desk.tickets.get(ALICE, {}), "the ticket is spent"


async def test_an_unchanged_world_passes_the_second_gate(demo):
    # The other arm of the table above: the same ticket, nothing changed, opens.
    done = await demo.open()
    assert done["outcome"]["result"] == flow.RESULT_OPENED


async def test_the_order_is_priced_at_the_ok_not_from_the_ticket(demo):
    drawn = await desk.propose_entry(demo.desk, ALICE, "BTC")
    demo.fake.books["BTCUSDT"] = ("96000.0", "96000.1")
    done = await desk.confirm(demo.desk, ALICE, drawn["ticket"]["id"])
    assert drawn["ticket"]["entry"] == "97000.0"
    assert done["record"]["avg_price"] == "96000.0"


# --- demo: the admin's own key ----------------------------------------------------------------


async def test_demo_places_the_entry_its_stop_and_its_take_profit_with_the_admins_own_key(demo):
    done = await demo.open()
    assert done["outcome"]["result"] == flow.RESULT_OPENED
    orders = demo.placed()
    kinds = [p["clientOid"].split("-")[2] for p in orders]
    assert kinds == ["en", "tp"]
    entry, target = orders
    assert (entry["side"], entry["posSide"], entry["orderType"]) == ("buy", "long", "limit")
    assert entry["timeInForce"] == "post_only" and entry["marginMode"] == "isolated"
    assert (target["side"], target["posSide"]) == ("sell", "long")
    assert target["timeInForce"] == "post_only" and target["qty"] == "0.0003"
    stops = [r["payload"] for r in demo.fake.sent(venue.PATH_PLACE_STRATEGY)]
    assert len(stops) == 1 and stops[0]["qty"] == entry["qty"] == "0.0006"
    assert stops[0]["slTriggerBy"] == "mark" and stops[0]["marginMode"] == "isolated"
    leverage = [r["payload"] for r in demo.fake.sent(venue.PATH_SET_LEVERAGE)]
    assert leverage and all(p["leverage"] == "5" and p["marginMode"] == "isolated"
                            for p in leverage)
    # Every signed request went to Alice's account with Alice's key and the Demo header
    # (the fake fails the test on any other key, a bad signature or a missing header).
    assert demo.signed() and demo.fakes[1].requests == []
    assert all(r["headers"]["access-key"] == ALICE_KEYS["api_key"] for r in demo.signed())
    assert demo.usage() == (Decimal(done["record"]["margin"]), 1)


async def test_the_stop_is_placed_before_the_take_profit(demo):
    await demo.open()
    writes = [r["path"] for r in demo.fake.writes()
              if r["path"] in (venue.PATH_PLACE_ORDER, venue.PATH_PLACE_STRATEGY)]
    assert writes == [venue.PATH_PLACE_ORDER, venue.PATH_PLACE_STRATEGY, venue.PATH_PLACE_ORDER]


async def test_an_entry_that_does_not_fill_gives_its_room_back(demo):
    demo.fake.fill = "none"
    done = await demo.open()
    assert (done["state"], done["outcome"]["result"]) == (desk.STATE_DONE, flow.RESULT_NOT_FILLED)
    assert demo.usage() == (Decimal(0), 0)
    assert demo.fake.sent(venue.PATH_CANCEL_ORDER), "what rested was taken off the venue"
    assert demo.fake.sent(venue.PATH_PLACE_STRATEGY) == []
    demo.fake.fill = "full"
    assert (await demo.open())["outcome"]["result"] == flow.RESULT_OPENED


async def test_an_account_that_is_not_ready_blocks_and_places_nothing(demo):
    demo.fake.hold_mode = "one_way_mode"
    _blocked(await demo.open(), "not in hedge mode")
    assert demo.placed() == [] and demo.usage() == (Decimal(0), 0)


# --- the key rules ----------------------------------------------------------------------------


def _world(tmp_path, mode: str) -> World:
    if mode == flags.LIVE:
        return World(tmp_path, env=LIVE_ENV, demo=False, live_door=lambda _env: None)
    return World(tmp_path, env=DEMO_ENV, demo=True)


@pytest.mark.parametrize("mode", [flags.DEMO, flags.LIVE])
async def test_a_key_that_reads_as_withdrawals_off_on_another_account_may_trade(tmp_path, mode):
    w = _world(tmp_path, mode)
    drawn = await desk.propose_entry(w.desk, ALICE, "BTC")
    assert drawn["state"] == desk.STATE_NEEDS_OK and drawn["ticket"]["notes"] == []
    assert f"probe:{mode == flags.DEMO}" in w.read, "the key is asked in the venue it will trade"
    done = await desk.confirm(w.desk, ALICE, drawn["ticket"]["id"])
    assert done["outcome"]["result"] == flow.RESULT_OPENED
    assert done["record"]["mode"] == mode and w.usage(mode=mode)[1] == 1


@pytest.mark.parametrize("mode", [flags.DEMO, flags.LIVE])
async def test_a_key_that_can_withdraw_is_refused(tmp_path, mode):
    w = _world(tmp_path, mode)
    w.scope = dict(w.scope, withdraw="on")
    _blocked(await desk.propose_entry(w.desk, ALICE, "BTC"), "can withdraw")
    assert w.signed() == []


@pytest.mark.parametrize("scope", [
    {"withdraw": "unknown", "ip_allowlist": None}, {}, None, "off", RuntimeError("probe"),
    {"withdraw": "OFF"}, {"withdraw": None}, {"withdraw": False},
])
async def test_a_withdrawal_scope_nobody_could_read_blocks_live_and_is_named_on_demo(
        tmp_path, scope):
    live = _world(tmp_path / "live", flags.LIVE)
    live.scope = scope
    _blocked(await desk.propose_entry(live.desk, ALICE, "BTC"), "could not be read")
    assert live.signed() == []
    demo_world = _world(tmp_path / "demo", flags.DEMO)
    demo_world.scope = scope
    drawn = await desk.propose_entry(demo_world.desk, ALICE, "BTC")
    assert drawn["state"] == desk.STATE_NEEDS_OK
    assert "withdraw_scope_unread" in drawn["ticket"]["notes"]


async def test_a_key_with_no_ip_allowlist_is_named(demo):
    demo.scope = dict(demo.scope, ip_allowlist=[])
    assert (await desk.propose_entry(demo.desk, ALICE, "BTC"))["ticket"]["notes"] == [
        "no_ip_allowlist"]
    demo.scope = dict(demo.scope, ip_allowlist=None)
    assert (await desk.propose_entry(demo.desk, ALICE, "ETH"))["ticket"]["notes"] == []


@pytest.mark.parametrize("stored, fragment", [
    (None, "no readable Bitget key"),
    ({}, "no readable Bitget key"),
    ({"api_key": "k", "api_secret": "", "passphrase": "p"}, "no readable Bitget key"),
    ({"api_key": "k", "api_secret": "s"}, "no readable Bitget key"),
    ("a string", "no readable Bitget key"),
    (ValueError("decrypt failed for alice-secret-BBBB2222"), "could not be read (ValueError)"),
])
async def test_without_a_readable_key_of_their_own_nothing_is_drawn(demo, stored, fragment):
    demo.stored[ALICE] = stored
    refused = await desk.propose_entry(demo.desk, ALICE, "BTC")
    _blocked(refused, fragment)
    assert "alice-secret" not in json.dumps(refused)
    assert demo.signed() == []
    # Bob's stored key is no fallback for Alice.
    assert "keys:1002" not in demo.read


@pytest.mark.parametrize("link, fragment", [
    (LinkReading(LINK_SAME_KEY), "operator's own Bitget account"),
    (LinkReading(LINK_SAME_ACCOUNT), "operator's own Bitget account"),
    (LinkReading(LINK_UNREAD, their_cause="PermissionDenied"), "(PermissionDenied)"),
    (LinkReading(LINK_UNREAD, our_cause="RateLimitExceeded"), "(RateLimitExceeded)"),
    (LinkReading(LINK_UNREAD, their_cause="PermissionDenied", our_cause=NO_OPERATOR_KEYS),
     "could not be checked"),
    (LinkReading(LINK_UNREAD), "(unread)"),
    (LinkReading("a verdict this code does not know"), "operator's own Bitget account"),
    (RuntimeError("link"), "(RuntimeError)"),
    (None, "operator's own Bitget account"),
])
async def test_a_key_that_is_or_may_be_the_operators_account_is_refused(demo, link, fragment):
    demo.link = link
    _blocked(await desk.propose_entry(demo.desk, ALICE, "BTC"), fragment)
    assert demo.signed() == []


async def test_with_no_operator_keys_on_the_bot_there_is_no_operator_account_to_collide_with(demo):
    demo.link = LinkReading(LINK_UNREAD, our_cause=NO_OPERATOR_KEYS)
    assert (await demo.open())["outcome"]["result"] == flow.RESULT_OPENED


@pytest.mark.parametrize("answer", [True, None, 1, RuntimeError("config")])
async def test_per_user_live_trading_on_the_bot_blocks_this_path(demo, answer):
    demo.per_user_live = answer
    _blocked(await desk.propose_entry(demo.desk, ALICE, "BTC"), "per-user live trading")
    assert demo.signed() == []


# --- live: shut unless the guard's door opens ---------------------------------------------------


def _run_as_the_server(monkeypatch) -> None:
    """Make this process what the running server is, for the mainnet guard's door.

    Called from a test's body and not a fixture: pytest writes
    ``PYTEST_CURRENT_TEST`` again when the call phase begins, after every
    fixture has run.
    """
    for name in guard.ADMIN_BITGET_AUTOMATION_MARKERS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(guard.SERVER_MARKER, "1")


async def test_the_live_venue_is_shut_by_default_and_nothing_is_signed(tmp_path):
    """No door is handed in, so the desk asks the mainnet guard's. This is a
    test run, and the guard's door is shut in one."""
    w = World(tmp_path, env=LIVE_ENV, demo=False)
    why = w.desk.deps.live_door(LIVE_ENV)
    assert why is not None and why.startswith(guard.ADMIN_BITGET_AUTOMATION_REASON)
    _blocked(await desk.propose_entry(w.desk, ALICE, "BTC"), why)
    assert await desk.keep(w.desk) == []
    assert w.signed() == [] and w.records() == {}
    assert not any(r.startswith(("keys", "probe", "link")) for r in w.read)
    assert desk.status(w.desk, ALICE)["mode"] == flags.LIVE


async def test_the_desks_own_door_is_the_mainnet_guards_and_opens_only_for_the_server(
        tmp_path, monkeypatch):
    """The wiring, both arms, with no door handed in. The switches are read
    from the desk's own environment mapping. What the process is, is asked
    of the process."""
    _run_as_the_server(monkeypatch)
    for name in (flags.FLAG_ENABLED, flags.FLAG_LIVE, flags.FLAG_DEMO):
        monkeypatch.delenv(name, raising=False)
    w = World(tmp_path, env=LIVE_ENV, demo=False)
    assert w.desk.deps.live_door is desk._live_door
    assert desk.status(w.desk, ALICE)["opening_refusal"] is None
    done = await w.open()
    assert done["outcome"]["result"] == flow.RESULT_OPENED
    assert done["record"]["mode"] == flags.LIVE
    assert w.signed() and all("paptrading" not in r["headers"] for r in w.signed())
    before = len(w.signed())

    monkeypatch.setenv("CI", "true")
    why = f"{guard.ADMIN_BITGET_AUTOMATION_REASON} (CI is set)"
    _blocked(await desk.propose_entry(w.desk, ALICE, "ETH"), why)
    assert desk.status(w.desk, ALICE)["opening_refusal"] == why
    assert await desk.keep(w.desk) == [{"admin": ALICE, "word": desk.WORD_VENUE_SHUT}]
    monkeypatch.delenv("CI")
    monkeypatch.setenv(guard.SERVER_MARKER, "0")
    _blocked(await desk.propose_entry(w.desk, ALICE, "ETH"), guard.ADMIN_BITGET_NOT_THE_SERVER)
    assert len(w.signed()) == before, "nothing was signed while the guard's door was shut"

    monkeypatch.setenv(guard.SERVER_MARKER, "1")
    assert (await desk.propose_entry(w.desk, ALICE, "ETH"))["state"] == desk.STATE_NEEDS_OK


def test_the_desk_the_bot_builds_hands_the_guards_door_the_process_environment(monkeypatch):
    """`desk_for` is the desk both doors use. It keeps the default door and no
    mapping of its own, so the guard reads the process the bot runs in."""

    class Holder:
        pass

    held = desk.desk_for(Holder())
    assert held.deps.live_door is desk._live_door and held.deps.env is None

    _run_as_the_server(monkeypatch)
    for name in (flags.FLAG_ENABLED, flags.FLAG_LIVE, flags.FLAG_DEMO):
        monkeypatch.delenv(name, raising=False)
    assert desk._venue_refusal(held, flags.LIVE) == f"{flags.FLAG_ENABLED} is not set"
    for name, value in LIVE_ENV.items():
        monkeypatch.setenv(name, value)
    assert desk._venue_refusal(held, flags.LIVE) is None
    monkeypatch.setenv("CLAUDECODE", "1")
    assert desk._venue_refusal(held, flags.LIVE) == (
        f"{guard.ADMIN_BITGET_AUTOMATION_REASON} (CLAUDECODE is set)")


async def test_a_door_that_shuts_between_the_ticket_and_the_ok_stops_the_order(tmp_path):
    door: list[str | None] = [None]
    w = World(tmp_path, env=LIVE_ENV, demo=False, live_door=lambda _env: door[0])
    drawn = await desk.propose_entry(w.desk, ALICE, "BTC")
    assert drawn["state"] == desk.STATE_NEEDS_OK
    door[0] = "shut again"
    _blocked(await desk.confirm(w.desk, ALICE, drawn["ticket"]["id"]), "shut again")
    assert w.placed() == []


async def test_status_says_so_while_the_live_venue_is_shut(tmp_path):
    """A status that says "LIVE" and "opening allowed" while every ticket is
    refused is two answers. The door's reason is the status's reason."""
    shut = World(tmp_path, env=LIVE_ENV, demo=False)
    answer = desk.status(shut.desk, ALICE)
    why = shut.desk.deps.live_door(LIVE_ENV)
    assert why is not None and why.startswith(guard.ADMIN_BITGET_AUTOMATION_REASON)
    assert answer["mode"] == flags.LIVE and answer["opening_refusal"] == why
    (tmp_path / "open").mkdir()
    opened = World(tmp_path / "open", env=LIVE_ENV, demo=False, live_door=lambda _env: None)
    assert desk.status(opened.desk, ALICE)["opening_refusal"] is None
    # The door is the live venue's. Demo and paper have none to shut.
    (tmp_path / "demo").mkdir()
    demo = World(tmp_path / "demo", env=DEMO_ENV, demo=True, live_door=lambda _env: "shut")
    assert desk.status(demo.desk, ALICE)["opening_refusal"] is None
    assert (await desk.propose_entry(demo.desk, ALICE, "BTC"))["state"] == desk.STATE_NEEDS_OK


async def test_a_door_that_shuts_at_the_last_moment_stops_the_order(tmp_path):
    """The door is asked again the instant before the order, like the kill switch."""
    asked: list[int] = []

    def door(_env):
        asked.append(1)
        return None if len(asked) <= 2 else "shut at the last moment"

    w = World(tmp_path, env=LIVE_ENV, demo=False, live_door=door)
    drawn = await desk.propose_entry(w.desk, ALICE, "BTC")
    assert drawn["state"] == desk.STATE_NEEDS_OK and len(asked) == 1
    _blocked(await desk.confirm(w.desk, ALICE, drawn["ticket"]["id"]), "shut at the last moment")
    assert len(asked) >= 3, "once for the ticket, once at the OK, once before the order"
    assert w.placed() == []


async def test_with_the_door_shut_nothing_signs_on_the_live_venue_not_even_a_close(tmp_path):
    """Shut means the server does not sign there at all. The stop already at
    Bitget is what protects the position meanwhile."""
    door: list[str | None] = [None]
    w = World(tmp_path, env=LIVE_ENV, demo=False, live_door=lambda _env: door[0])
    await w.open()
    close = await desk.propose_close(w.desk, ALICE, "BTC")
    assert close["state"] == desk.STATE_NEEDS_OK
    before = len(w.signed())

    door[0] = "shut again"
    _blocked(await desk.confirm(w.desk, ALICE, close["ticket"]["id"]), "shut again")
    _blocked(await desk.propose_close(w.desk, ALICE, "BTC"), "shut again")
    # The keeper signs nothing either, and says so to whoever holds a position there.
    assert await desk.keep(w.desk) == [{"admin": ALICE, "word": desk.WORD_VENUE_SHUT}]
    assert len(w.signed()) == before, "not one request was signed while it was shut"
    assert w.fake.position("BTCUSDT", "long") > 0 and len(w.fake.stops) == 1

    door[0] = None
    again = await desk.propose_close(w.desk, ALICE, "BTC")
    done = await desk.confirm(w.desk, ALICE, again["ticket"]["id"])
    assert done["outcome"]["result"] == flow.RESULT_CLOSED, "and it closes once the door is open"


async def test_a_shut_venue_is_told_only_to_those_who_hold_a_position_there(tmp_path):
    door: list[str | None] = [None]
    w = World(tmp_path, env=LIVE_ENV, demo=False, live_door=lambda _env: door[0])
    await w.open(ALICE)
    opened = await w.open(BOB, "ETH")
    close = await desk.propose_close(w.desk, BOB, "ETH")
    await desk.confirm(w.desk, BOB, close["ticket"]["id"])
    assert w.records(BOB)[opened["record"]["ticket"]]["state"] == book.STATE_CLOSED
    door[0] = "shut"
    assert await desk.keep(w.desk) == [{"admin": ALICE, "word": desk.WORD_VENUE_SHUT}], (
        "BOB holds nothing now, and is not told")
    w.book_path.write_text("{ not json")
    assert await desk.keep(w.desk) == [{"admin": "", "word": desk.WORD_BOOK_UNREADABLE}]


async def test_a_shut_venue_is_not_told_to_an_admin_whose_open_records_are_in_another_mode(
        tmp_path):
    """The keeper walks every admin with anything open on the book. One whose
    open records are paper holds nothing on the live venue."""
    door: list[str | None] = [None]
    w = World(tmp_path, env=PAPER_ENV, live_door=lambda _env: door[0])
    await w.open(BOB, "ETH")
    w.env.update(LIVE_ENV)
    await w.open(ALICE)
    assert [r["mode"] for r in w.records(BOB).values()] == [flags.PAPER]
    assert [r["mode"] for r in w.records(ALICE).values()] == [flags.LIVE]
    assert book.admins_with_live_records(path=w.book_path) == [ALICE, BOB], "both are walked"
    door[0] = "shut"
    assert await desk.keep(w.desk) == [{"admin": ALICE, "word": desk.WORD_VENUE_SHUT}]


async def test_live_requests_carry_no_demo_header(tmp_path):
    w = _world(tmp_path, flags.LIVE)
    await w.open()
    assert w.signed() and all("paptrading" not in r["headers"] for r in w.signed())


# --- caps -------------------------------------------------------------------------------------


async def test_the_daily_margin_cap_is_a_hard_stop(tmp_path):
    w = World(tmp_path, env=DEMO_ENV | {flags.ENV_MAX_DAILY_MARGIN: "20"}, demo=True)
    assert (await w.open(market="BTC"))["outcome"]["result"] == flow.RESULT_OPENED
    used = w.usage()[0]
    assert Decimal("11") < used <= Decimal("12")
    refused = await desk.propose_entry(w.desk, ALICE, "ETH")
    _blocked(refused, f"today's margin cap of 20 USDT has {Decimal('20') - used} USDT left")
    # The day is UTC: tomorrow has its own room.
    w.clock.ms += 24 * 3_600_000
    w.snapshot = reading(row("ETHUSDT"), now_ms=w.clock.ms)
    w.snapshot["rows"][1]["entry_open_until_ms"] = w.clock.ms + 60_000
    assert (await desk.propose_entry(w.desk, ALICE, "ETH"))["state"] == desk.STATE_NEEDS_OK


async def test_the_daily_order_count_is_a_hard_stop(tmp_path):
    w = World(tmp_path, env=DEMO_ENV | {flags.ENV_MAX_DAILY_ORDERS: "1"}, demo=True)
    drawn = await desk.propose_entry(w.desk, ALICE, "BTC")
    assert drawn["ticket"]["orders_left_today"] == 0
    await desk.confirm(w.desk, ALICE, drawn["ticket"]["id"])
    _blocked(await desk.propose_entry(w.desk, ALICE, "ETH"), "today's 1 orders are used")


async def test_two_tickets_drawn_under_one_cap_cannot_both_be_confirmed(tmp_path):
    w = World(tmp_path, env=DEMO_ENV | {flags.ENV_MAX_DAILY_ORDERS: "1"}, demo=True)
    btc = await desk.propose_entry(w.desk, ALICE, "BTC")
    eth = await desk.propose_entry(w.desk, ALICE, "ETH")
    assert btc["state"] == eth["state"] == desk.STATE_NEEDS_OK
    assert (await desk.confirm(w.desk, ALICE, btc["ticket"]["id"]))["state"] == desk.STATE_DONE
    _blocked(await desk.confirm(w.desk, ALICE, eth["ticket"]["id"]), "today's 1 orders are used")
    assert len([p for p in w.placed() if "-en-" in p["clientOid"]]) == 1


@pytest.mark.parametrize("name, value", [
    (flags.ENV_LEVERAGE, "11"), (flags.ENV_LEVERAGE, "125"), (flags.ENV_LEVERAGE, "0"),
    (flags.ENV_LEVERAGE, "ten"), (flags.ENV_ORDER_MARGIN, "-1"),
    (flags.ENV_ORDER_MARGIN, "101"), (flags.ENV_MAX_DAILY_MARGIN, "501"),
    (flags.ENV_MAX_DAILY_ORDERS, "25"), (flags.ENV_MAX_ORDER_MARGIN, "nan"),
])
async def test_a_cap_that_is_unreadable_or_above_its_ceiling_blocks_and_names_the_variable(
        tmp_path, name, value):
    w = World(tmp_path, env=DEMO_ENV | {name: value}, demo=True)
    _blocked(await desk.propose_entry(w.desk, ALICE, "BTC"), name)
    shown = desk.status(w.desk, ALICE)
    assert shown["caps"] is None and name in shown["caps_fault"]
    assert w.signed() == []


async def test_leverage_at_the_ceiling_of_ten_is_allowed_and_set_isolated(tmp_path):
    w = World(tmp_path, env=DEMO_ENV | {flags.ENV_LEVERAGE: "10"}, demo=True)
    done = await w.open()
    assert done["record"]["leverage"] == 10
    assert {r["payload"]["leverage"] for r in w.fake.sent(venue.PATH_SET_LEVERAGE)} == {"10"}
    assert flags.HARD_MAX_LEVERAGE == 10


async def test_the_bots_own_leverage_ceiling_stops_the_draw_the_ok_and_shows_on_the_status(
        demo, monkeypatch):
    """`MAX_LEVERAGE` is the leverage this bot sets no new position above. A
    ticket drawn under it is refused at its OK once the ceiling is under the
    ticket's leverage, and the status says why in the same words."""
    drawn = await desk.propose_entry(demo.desk, ALICE, "BTC")
    assert drawn["state"] == desk.STATE_NEEDS_OK and drawn["ticket"]["leverage"] == 5

    monkeypatch.setattr(flags, "bot_leverage_ceiling", lambda: 4)
    why = f"{flags.ENV_LEVERAGE} is 5x, above the bot's MAX_LEVERAGE of 4x"
    refused = await desk.confirm(demo.desk, ALICE, drawn["ticket"]["id"])
    _blocked(refused, why)
    assert refused["reason"] == why
    _blocked(await desk.propose_entry(demo.desk, ALICE, "BTC"), why)
    shown = desk.status(demo.desk, ALICE)
    assert shown["caps"] is None and shown["caps_fault"] == why
    assert demo.placed() == [] and demo.fake.sent(venue.PATH_PLACE_STRATEGY) == []
    assert demo.fake.sent(venue.PATH_SET_LEVERAGE) == []
    assert demo.records() == {} or demo.usage() == (Decimal(0), 0)

    monkeypatch.setattr(flags, "bot_leverage_ceiling", lambda: 5)
    done = await demo.open()
    assert done["state"] == desk.STATE_DONE and done["record"]["leverage"] == 5
    assert {r["payload"]["leverage"] for r in demo.fake.sent(venue.PATH_SET_LEVERAGE)} == {"5"}


async def test_leverage_above_the_instruments_own_maximum_is_blocked(demo):
    demo.snapshot = reading(row("ZECUSDT", close="58", atr="2"))
    _blocked(await desk.propose_entry(demo.desk, ALICE, "ZEC"), "above what the venue allows")


async def test_an_order_under_the_venues_minimum_is_blocked_not_bumped(tmp_path):
    w = World(tmp_path, env=DEMO_ENV | {flags.ENV_ORDER_MARGIN: "0.5"}, demo=True)
    _blocked(await desk.propose_entry(w.desk, ALICE, "BTC"), "under the venue's minimum")
    assert w.signed() == [] or all(r["method"] == "GET" for r in w.signed())


# --- one position per market, one order at a time ---------------------------------------------


async def test_one_position_per_market(demo):
    await demo.open(market="BTC")
    _blocked(await desk.propose_entry(demo.desk, ALICE, "BTC"), "already hold BTC")
    assert (await desk.propose_entry(demo.desk, ALICE, "ETH"))["state"] == desk.STATE_NEEDS_OK


async def test_two_tickets_for_one_market_open_one_position(demo):
    first = await desk.propose_entry(demo.desk, ALICE, "BTC")
    second = await desk.propose_entry(demo.desk, ALICE, "BTC")
    assert (await desk.confirm(demo.desk, ALICE, first["ticket"]["id"]))["state"] == desk.STATE_DONE
    _blocked(await desk.confirm(demo.desk, ALICE, second["ticket"]["id"]), "already hold BTC")
    assert len([p for p in demo.placed() if "-en-" in p["clientOid"]]) == 1


async def test_a_second_ok_while_one_is_in_flight_is_refused_and_keeps_its_ticket(demo):
    drawn = await desk.propose_entry(demo.desk, ALICE, "BTC")
    lock = demo.desk.busy.setdefault(ALICE, threading.Lock())
    assert lock.acquire(blocking=False)
    _blocked(await desk.confirm(demo.desk, ALICE, drawn["ticket"]["id"]), "still being placed")
    assert demo.placed() == []
    lock.release()
    done = await desk.confirm(demo.desk, ALICE, drawn["ticket"]["id"])
    assert done["outcome"]["result"] == flow.RESULT_OPENED
    assert not lock.locked(), "the lock is given back after an order"


async def test_the_lock_is_given_back_after_a_refusal_too(demo):
    _blocked(await desk.confirm(demo.desk, ALICE, "zzzzzzzz"), "not yours")
    assert not demo.desk.busy[ALICE].locked()


# --- whose book -------------------------------------------------------------------------------


async def test_one_admin_never_sees_or_moves_anothers_book(demo):
    alice = await demo.open(ALICE, "BTC")
    assert alice["outcome"]["result"] == flow.RESULT_OPENED
    assert [p["base"] for p in desk.status(demo.desk, ALICE)["positions"]] == ["BTC"]
    assert desk.status(demo.desk, BOB)["positions"] == []
    assert desk.status(demo.desk, BOB)["today"] == {"margin": "0", "orders": 0}
    _blocked(await desk.propose_close(demo.desk, BOB, "BTC"), "you hold no BTC")
    # Bob's own BTC goes to Bob's own account, signed with Bob's own key.
    bob = await demo.open(BOB, "BTC")
    assert bob["outcome"]["result"] == flow.RESULT_OPENED
    bob_fake = demo.fakes[1]
    assert len(demo.placed(bob_fake)) == 2 and len(demo.placed(demo.fake)) == 2
    assert all(r["headers"]["access-key"] == BOB_KEYS["api_key"]
               for r in bob_fake.requests if r["path"] not in venue.PUBLIC_PATHS)
    assert demo.usage(ALICE)[1] == 1 and demo.usage(BOB)[1] == 1
    # Closing is each one's own too.
    drawn = await desk.propose_close(demo.desk, BOB, "BTC")
    done = await desk.confirm(demo.desk, BOB, drawn["ticket"]["id"])
    assert done["outcome"]["result"] == flow.RESULT_CLOSED
    assert bob_fake.position("BTCUSDT", "long") == 0
    assert demo.fake.position("BTCUSDT", "long") == Decimal("0.0006")
    assert next(iter(demo.records(ALICE).values()))["state"] == book.STATE_OPEN


def _move_to_demo(w: World) -> None:
    """The same deployment, restarted on Bitget Demo with the Demo switch on."""
    w.sandbox = True
    for fake in w.fakes:
        fake.demo = True
    w.env.update(DEMO_ENV)


async def test_a_record_of_another_mode_is_not_shown_as_a_position_or_closed(tmp_path):
    w = World(tmp_path, env=PAPER_ENV)
    await w.open(market="BTC")
    _move_to_demo(w)
    shown = desk.status(w.desk, ALICE)
    assert shown["positions"] == [] and shown["unmanaged"] == 1
    _blocked(await desk.propose_close(w.desk, ALICE, "BTC"), "you hold no BTC")
    # And a paper position does not use up the Demo day.
    assert shown["today"] == {"margin": "0", "orders": 0}


# --- closing, and the kill switch -------------------------------------------------------------


async def test_a_close_needs_its_own_ok(demo):
    await demo.open()
    drawn = await desk.propose_close(demo.desk, ALICE, "BTC")
    assert drawn["verdict"] == CONFIRM_PREFIX + "close your LONG BTC at market (demo)"
    assert demo.fake.position("BTCUSDT", "long") == Decimal("0.0006"), "a ticket closes nothing"
    done = await desk.confirm(demo.desk, ALICE, drawn["ticket"]["id"])
    assert (done["verdict"], done["outcome"]["result"]) == (ALLOW_TEXT, flow.RESULT_CLOSED)
    assert demo.fake.position("BTCUSDT", "long") == 0 and demo.fake.stops == {}
    assert done["record"]["state"] == book.STATE_CLOSED
    _blocked(await desk.propose_close(demo.desk, ALICE, "BTC"), "you hold no BTC")


async def test_a_close_ticket_for_a_position_already_closed_is_blocked(demo):
    await demo.open()
    first = await desk.propose_close(demo.desk, ALICE, "BTC")
    second = await desk.propose_close(demo.desk, ALICE, "BTC")
    await desk.confirm(demo.desk, ALICE, first["ticket"]["id"])
    closes = len(demo.placed())
    _blocked(await desk.confirm(demo.desk, ALICE, second["ticket"]["id"]), "no longer open")
    assert len(demo.placed()) == closes


async def test_the_kill_switch_stops_opening_and_leaves_closing(demo):
    await demo.open()
    assert desk.engage_kill(demo.desk, BOB) == {"state": desk.STATE_DONE, "kill": True,
                                                "changed": True}
    assert desk.engage_kill(demo.desk, ALICE)["changed"] is False
    assert json.loads(demo.kill_path.read_text())["by"] == BOB
    _blocked(await desk.propose_entry(demo.desk, ALICE, "ETH"), kill.REASON_KILL)
    assert desk.status(demo.desk, ALICE)["opening_refusal"] == kill.REASON_KILL
    drawn = await desk.propose_close(demo.desk, ALICE, "BTC")
    done = await desk.confirm(demo.desk, ALICE, drawn["ticket"]["id"])
    assert done["outcome"]["result"] == flow.RESULT_CLOSED
    assert desk.release_kill(demo.desk, ALICE) == {"state": desk.STATE_DONE, "kill": False,
                                                   "changed": True}
    assert (await desk.propose_entry(demo.desk, ALICE, "ETH"))["state"] == desk.STATE_NEEDS_OK


async def test_a_kill_thrown_while_the_entry_rests_takes_it_off_the_venue(demo):
    demo.fake.fill = "none"
    drawn = await desk.propose_entry(demo.desk, ALICE, "BTC")
    real_sleep = demo.clock.sleep

    def sleep_and_kill(seconds: float) -> None:
        real_sleep(seconds)
        kill.engage(BOB, demo.clock.now_ms(), path=demo.kill_path)

    demo.desk.deps.sleep = sleep_and_kill
    done = await desk.confirm(demo.desk, ALICE, drawn["ticket"]["id"])
    assert done["outcome"]["result"] == flow.RESULT_NOT_FILLED
    assert len(demo.fake.sent(venue.PATH_CANCEL_ORDER)) >= 1
    assert demo.clock.ms - NOW < flow.ENTRY_WAIT_S * 1000, "it did not wait the whole window"
    assert [o["status"] for o in demo.fake.orders.values()] == ["cancelled"]


async def test_the_bot_wide_halt_stops_opening_too(demo):
    from bot.core import live_executor
    live_executor.set_halt_check(lambda: True)
    _blocked(await desk.propose_entry(demo.desk, ALICE, "BTC"), kill.REASON_HALT)
    live_executor.set_halt_check(lambda: False)
    assert (await desk.propose_entry(demo.desk, ALICE, "BTC"))["state"] == desk.STATE_NEEDS_OK


async def test_the_kill_switch_works_while_the_switches_disagree(tmp_path):
    w = World(tmp_path, env=DEMO_ENV | LIVE_ENV, demo=True)
    assert desk.engage_kill(w.desk, ALICE)["kill"] is True and w.kill_path.exists()
    assert desk.release_kill(w.desk, ALICE)["kill"] is False


# --- what cannot be read ----------------------------------------------------------------------


@pytest.mark.parametrize("make, fragment", [
    (lambda: None, "no v2.1 reading yet"),
    (lambda: "a string", "no v2.1 reading yet"),
    (lambda: reading(now_ms=NOW - 3_600_000), "not current"),
    (lambda: dict(reading(), fresh_until_ms=None), "not current"),
    (lambda: dict(reading(), rows="none"), "could not be read"),
    (lambda: reading(row("ETHUSDT")), "the BTC signal could not be read"),
    (lambda: reading(snapshot.unread_row("BTCUSDT", snapshot.REASON_READ_FAILED, "Timeout")),
     "the BTC signal could not be read"),
    (lambda: reading(row(side=None)), "has no side"),
    (lambda: reading(row(side="flat")), "has no side"),
    (lambda: reading(row(acted_side="short")), "acts on the next bar"),
    (lambda: reading(row(entry_open_until_ms=NOW - 1)), "close-only"),
    (lambda: reading(row(entry_open_until_ms=None)), "could not be read"),
    (lambda: reading(row(entry_rule="a rule this code does not know")), "could not be read"),
    (lambda: reading(row(atr="0")), "could not be read"),
    (lambda: reading(row(atr="NaN")), "could not be read"),
    (lambda: reading(row(atr=None)), "could not be read"),
    (lambda: reading(row(trend_multiplier="0")), "could not be read"),
    (lambda: reading(row(trend_multiplier="1.5")), "could not be read"),
    (lambda: reading(row(trend_multiplier=None)), "could not be read"),
    (lambda: reading(row(bar_ts=None)), "could not be read"),
    (lambda: reading(row(bar_ts=True)), "could not be read"),
])
async def test_a_reading_that_cannot_vouch_for_an_entry_draws_no_ticket(demo, make, fragment):
    demo.snapshot = make()
    _blocked(await desk.propose_entry(demo.desk, ALICE, "BTC"), fragment)
    assert demo.signed() == [] and demo.desk.tickets.get(ALICE, {}) == {}


async def test_a_snapshot_reader_that_raises_draws_no_ticket(demo):
    def broken():
        raise RuntimeError("feed")
    demo.desk.deps.snapshot = broken
    _blocked(await desk.propose_entry(demo.desk, ALICE, "BTC"), "no v2.1 reading yet")


async def test_a_flip_whose_age_is_unknown_is_an_entry_and_says_so(demo):
    demo.snapshot = reading(row(entry_rule=snapshot.ENTRY_RULE_AGE_UNKNOWN,
                                entry_open_until_ms=None, flip_first_close_ms=None))
    drawn = await desk.propose_entry(demo.desk, ALICE, "BTC")
    assert drawn["state"] == desk.STATE_NEEDS_OK
    assert "flip_age_unknown" in drawn["ticket"]["notes"]


@pytest.mark.parametrize("market, fragment", [
    ("DOGE", desk.NOT_A_MARKET), ("", desk.NOT_A_MARKET), ("BTC; rm -rf", desk.NOT_A_MARKET),
    (None, desk.NOT_A_MARKET), ("<b>BTC</b>", desk.NOT_A_MARKET),
])
async def test_a_market_v21_does_not_trade_draws_no_ticket(demo, market, fragment):
    refused = await desk.propose_entry(demo.desk, ALICE, market)
    _blocked(refused, fragment)
    assert str(market) not in refused["reason"] or not market
    _blocked(await desk.propose_close(demo.desk, ALICE, market), fragment)


async def test_a_non_crypto_market_is_close_only(demo):
    symbol = recipe.NON_CRYPTO_SYMBOLS[0]
    refused = await desk.propose_entry(demo.desk, ALICE, symbol)
    _blocked(refused, "close-only outside the crypto pairs")


@pytest.mark.parametrize("content", ["{not json", "[]", '{"v": 99, "admins": {}}',
                                     '{"admins": {"1001": {"records": []}}}'])
async def test_a_book_nobody_can_read_blocks_every_order(demo, content):
    demo.book_path.write_text(content)
    _blocked(await desk.propose_entry(demo.desk, ALICE, "BTC"), "book could not be read")
    _blocked(await desk.propose_close(demo.desk, ALICE, "BTC"), "book could not be read")
    shown = desk.status(demo.desk, ALICE)
    assert shown["book_fault"] and "positions" not in shown and "today" not in shown
    assert [e["word"] for e in await desk.keep(demo.desk)] == [desk.WORD_BOOK_UNREADABLE]
    assert demo.signed() == []


async def test_a_book_that_breaks_between_the_ticket_and_the_ok_stops_the_order(demo):
    drawn = await desk.propose_entry(demo.desk, ALICE, "BTC")
    demo.book_path.write_text("{not json")
    _blocked(await desk.confirm(demo.desk, ALICE, drawn["ticket"]["id"]), "book could not be")
    assert demo.placed() == []


@pytest.mark.parametrize("failure", [
    OSError("No space left on device: /srv/bot/data/book.json"),
    StoreUnreadable("/srv/bot/data/book.json", "bad json"),
    flags.CapsUnreadable("a cap changed under /srv/bot/.env"),
], ids=lambda exc: type(exc).__name__)
async def test_a_book_that_cannot_be_written_at_the_ok_places_nothing(demo, monkeypatch, failure):
    """The gate read the book a moment ago. The write is what puts the order
    on the day's ledger, and with no record there is no order."""
    drawn = await desk.propose_entry(demo.desk, ALICE, "BTC")
    signed = len(demo.signed())

    def reserve(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr(book, "reserve", reserve)
    refused = await desk.confirm(demo.desk, ALICE, drawn["ticket"]["id"])
    _blocked(refused, f"this path's book could not be written ({type(failure).__name__})")
    assert "/srv/bot" not in json.dumps(refused), "the failure's class, never its message"
    assert len(demo.signed()) == signed and demo.records() == {}


async def test_what_the_book_refuses_at_the_write_is_the_answer_whatever_the_gate_read(
        demo, monkeypatch):
    """The gate reads the book and the record is written a moment later. What
    lands in between is caught by the write, which checks again under its own
    lock, and its refusal is the answer."""
    drawn = await desk.propose_entry(demo.desk, ALICE, "BTC")
    signed = len(demo.signed())
    real = book.reserve

    def another_order_lands_first(admin, record, caps, *, path=None):
        assert real(admin, dict(record, ticket="zzzzzzzz"), caps, path=path) is None
        return real(admin, record, caps, path=path)

    monkeypatch.setattr(book, "reserve", another_order_lands_first)
    refused = await desk.confirm(demo.desk, ALICE, drawn["ticket"]["id"])
    _blocked(refused, "you already hold this market through this path")
    assert len(demo.signed()) == signed and list(demo.records()) == ["zzzzzzzz"]


@pytest.mark.parametrize("path", [venue.PATH_INSTRUMENTS, venue.PATH_TICKERS])
async def test_market_data_that_cannot_be_read_draws_no_ticket(demo, path):
    demo.fake.fail[path] = [(500, "50000")] * 20
    _blocked(await desk.propose_entry(demo.desk, ALICE, "BTC"), "market data could not be read")
    assert demo.desk.tickets.get(ALICE, {}) == {}


async def test_an_entry_whose_outcome_is_unknown_stays_on_the_book_and_holds_its_margin(demo):
    drawn = await desk.propose_entry(demo.desk, ALICE, "BTC")
    demo.fake.fill = "none"
    demo.fake.fail[venue.PATH_ORDER_INFO] = [(500, "50000")] * 400
    demo.fake.fail[venue.PATH_CANCEL_ORDER] = [(500, "50000")] * 400
    done = await desk.confirm(demo.desk, ALICE, drawn["ticket"]["id"])
    assert (done["state"], done["outcome"]["result"]) == (desk.STATE_DONE, flow.RESULT_DOUBT)
    assert done["record"]["state"] == book.STATE_ENTRY_SENT
    assert demo.usage() == (Decimal("12.0"), 1), "an unknown outcome is not a free slot"
    _blocked(await desk.propose_entry(demo.desk, ALICE, "BTC"), "already hold BTC")


async def test_a_book_write_that_fails_after_the_entry_was_sent_is_doubt_not_nothing_sent(
        demo, monkeypatch):
    """The entry is on the venue and has filled. "Not filled" would say there
    is no position; "doubt" keeps the record on the book with its margin held,
    and the keeper finds the fill and puts its stop on."""
    real = book.amend

    def fails_where_the_fill_is_booked(admin, ticket, changes, *, path=None):
        if "filled" in changes:
            raise OSError("No space left on device: /srv/bot/data/book.json")
        return real(admin, ticket, changes, path=path)

    monkeypatch.setattr(book, "amend", fails_where_the_fill_is_booked)
    done = await demo.open()
    assert done["state"] == desk.STATE_DONE
    assert done["outcome"] == {"result": flow.RESULT_DOUBT, "reason": "OSError"}
    assert "/srv/bot" not in json.dumps(done), "the failure's class, never its message"
    held = demo.records()[done["record"]["ticket"]]
    assert held["state"] == book.STATE_ENTRY_SENT and held["entry_oid"]
    assert demo.usage() == (Decimal("12"), 1), "the margin stays held"
    assert demo.fake.position("BTCUSDT", "long") == Decimal("0.0006") and demo.fake.stops == {}

    monkeypatch.setattr(book, "amend", real)
    assert [e["word"] for e in await desk.keep(demo.desk)] == ["entry_opened"]
    assert [stop["qty"] for stop in demo.fake.stops.values()] == ["0.0006"]


# --- the keeper -------------------------------------------------------------------------------


async def test_the_keeper_follows_a_take_profit_and_a_stop_out(demo):
    done = await demo.open()
    assert await desk.keep(demo.desk) == [], "nothing changed, nothing to say"
    held = demo.records()[done["record"]["ticket"]]
    demo.fake.fill_order(held["tp_oid"])
    events = await desk.keep(demo.desk)
    assert [(e["admin"], e["word"]) for e in events] == [(ALICE, "stop_resized")]
    assert [s["qty"] for s in demo.fake.stops.values()] == ["0.0003"]
    stop_oid = demo.records()[held["ticket"]]["stop_oid"]
    demo.fake.trigger_stop(stop_oid)
    events = await desk.keep(demo.desk)
    assert [(e["word"], e["record"]["state"]) for e in events] == [
        ("closed_by_stop", book.STATE_CLOSED)]
    assert await desk.keep(demo.desk) == []


async def test_the_keeper_runs_while_the_kill_switch_is_engaged(demo):
    done = await demo.open()
    desk.engage_kill(demo.desk, ALICE)
    demo.fake.fill_order(demo.records()[done["record"]["ticket"]]["tp_oid"])
    assert [e["word"] for e in await desk.keep(demo.desk)] == ["stop_resized"]


async def test_the_keeper_opens_nothing(demo):
    await demo.open()
    before = len([p for p in demo.placed() if "-en-" in p["clientOid"]])
    for _ in range(3):
        await desk.keep(demo.desk)
    assert len([p for p in demo.placed() if "-en-" in p["clientOid"]]) == before


async def test_the_keeper_does_not_sign_for_an_id_taken_off_the_allowlist(demo):
    done = await demo.open()
    demo.fake.fill_order(demo.records()[done["record"]["ticket"]]["tp_oid"])
    demo.admins.discard(ALICE)
    sent = len(demo.signed())
    events = await desk.keep(demo.desk)
    assert events == [{"admin": ALICE, "word": desk.WORD_NOT_ON_ALLOWLIST}]
    assert len(demo.signed()) == sent, "not one more signed request with that key"
    assert len(demo.fake.stops) == 1, "the stop it placed is still at the venue"
    demo.admins.add(ALICE)
    assert [e["word"] for e in await desk.keep(demo.desk)] == ["stop_resized"]


async def test_the_keeper_has_nothing_to_say_about_an_id_with_nothing_open(demo):
    done = await demo.open()
    drawn = await desk.propose_close(demo.desk, ALICE, "BTC")
    await desk.confirm(demo.desk, ALICE, drawn["ticket"]["id"])
    assert demo.records()[done["record"]["ticket"]]["state"] == book.STATE_CLOSED
    demo.admins.discard(ALICE)
    assert await desk.keep(demo.desk) == []


async def test_the_keeper_says_when_a_key_is_gone(demo):
    await demo.open()
    demo.stored[ALICE] = None
    sent = len(demo.signed())
    assert await desk.keep(demo.desk) == [{"admin": ALICE, "word": desk.WORD_KEYS_UNREADABLE}]
    assert len(demo.signed()) == sent


async def test_the_keeper_leaves_an_admin_whose_order_is_in_flight(demo):
    done = await demo.open()
    demo.fake.fill_order(demo.records()[done["record"]["ticket"]]["tp_oid"])
    lock = demo.desk.busy[ALICE]
    assert lock.acquire(blocking=False)
    sent = len(demo.signed())
    assert await desk.keep(demo.desk) == [] and len(demo.signed()) == sent
    lock.release()
    assert [e["word"] for e in await desk.keep(demo.desk)] == ["stop_resized"]
    assert not lock.locked()


async def test_the_keeper_resolves_an_entry_nobody_recorded(demo):
    drawn = await desk.propose_entry(demo.desk, ALICE, "BTC")
    demo.fake.fill = "none"
    demo.fake.fail[venue.PATH_ORDER_INFO] = [(500, "50000")] * 400
    demo.fake.fail[venue.PATH_CANCEL_ORDER] = [(500, "50000")] * 400
    done = await desk.confirm(demo.desk, ALICE, drawn["ticket"]["id"])
    assert done["outcome"]["result"] == flow.RESULT_DOUBT
    demo.fake.fail.clear()
    oid = demo.records()[drawn["ticket"]["id"]]["entry_oid"]
    demo.fake.fill_order(oid)
    events = await desk.keep(demo.desk)
    assert [e["word"] for e in events] == ["entry_opened"]
    held = demo.records()[drawn["ticket"]["id"]]
    assert held["state"] == book.STATE_OPEN and held["stop_resting"] is True
    assert [s["qty"] for s in demo.fake.stops.values()] == ["0.0006"]


async def test_one_record_the_keeper_cannot_work_on_does_not_stop_the_admins_others(demo):
    btc = await demo.open(ALICE, "BTC")
    eth = await demo.open(ALICE, "ETH")
    book.amend(ALICE, btc["record"]["ticket"], {"filled": "not a number"}, path=demo.book_path)
    eth_stop = demo.records()[eth["record"]["ticket"]]["stop_oid"]
    del demo.fake.stops[eth_stop]                # the ETH stop is gone at the venue

    events = {e["record"]["base"]: e["word"] for e in await desk.keep(demo.desk)}

    assert events == {"BTC": "unkept InvalidOperation", "ETH": "stop_replaced"}
    assert demo.records()[eth["record"]["ticket"]]["stop_resting"] is True
    assert len(demo.fake.stops) == 2, "the BTC stop was left alone and the ETH one is back"


async def test_the_keeper_does_nothing_on_paper(paper):
    await paper.open()
    assert await desk.keep(paper.desk) == []
    assert paper.signed() == []


async def test_the_keeper_reads_nothing_of_an_admins_on_paper(paper):
    """Paper signs nothing, so there is nothing of an admin's at the venue to
    keep, and no key to look up for it."""
    await paper.open()
    paper.read.clear()
    assert await desk.keep(paper.desk) == []
    assert paper.read == []
    paper.stored[ALICE] = None
    assert await desk.keep(paper.desk) == [], "a key that is gone is not paper's business"


async def test_off_or_blocked_the_keeper_does_not_even_read_the_book(demo):
    await demo.open()
    demo.book_path.write_text("{not json")
    assert [e["word"] for e in await desk.keep(demo.desk)] == [desk.WORD_BOOK_UNREADABLE], (
        "the fixture: on, this book is a word")
    demo.env.pop(flags.FLAG_ENABLED)
    assert await desk.keep(demo.desk) == [], "off: nothing runs"
    demo.env.update(DEMO_ENV | LIVE_ENV)
    assert await desk.keep(demo.desk) == [], "switches that disagree: nothing runs"


async def test_the_keeper_leaves_records_of_another_mode(tmp_path):
    w = World(tmp_path, env=PAPER_ENV)
    await w.open()
    _move_to_demo(w)
    assert await desk.keep(w.desk) == [] and w.signed() == []
    # A paper position does not stop a Demo one on the same market either.
    assert (await w.open())["record"]["mode"] == flags.DEMO


async def test_a_venue_that_cannot_be_read_is_a_word_and_the_record_stays(demo):
    done = await demo.open()
    demo.fake.fail[venue.PATH_ORDER_INFO] = [(500, "50000")] * 50
    events = await desk.keep(demo.desk)
    assert len(events) == 1 and events[0]["word"].startswith("unread VenueError")
    assert demo.records()[done["record"]["ticket"]]["state"] == book.STATE_OPEN


# --- a ticket asked for on the website -------------------------------------------------------


class Telegram:
    """What the desk hands to the admin's Telegram chat, and whether it arrived."""

    def __init__(self, world: World, arrives=True) -> None:
        self.got: list[tuple[str, dict]] = []
        self.arrives = arrives
        world.desk.deps.tell = self

    async def __call__(self, admin: str, answer: dict):
        self.got.append((admin, answer))
        if isinstance(self.arrives, Exception):
            raise self.arrives
        return self.arrives


async def test_a_ticket_asked_for_on_the_website_goes_to_telegram_for_its_ok(demo):
    telegram = Telegram(demo)
    answer = await desk.propose_from_web(demo.desk, ALICE, "BTC")

    assert answer["state"] == desk.STATE_NEEDS_OK and answer["ok_in"] == desk.OK_IN_TELEGRAM
    assert answer["verdict"].startswith(CONFIRM_PREFIX + "open LONG BTC with ")
    assert "id" not in answer["ticket"], "the website is never handed something it could confirm"
    ((admin, handed),) = telegram.got
    assert admin == ALICE and handed["origin"] == desk.ORIGIN_WEBSITE
    assert handed["verdict"] == answer["verdict"]
    assert {k: v for k, v in handed["ticket"].items() if k != "id"} == answer["ticket"]
    assert demo.placed() == [] and demo.records() == {}, "a ticket places nothing"
    # The OK is the admin's own, in Telegram, on the ticket that was delivered there.
    done = await desk.confirm(demo.desk, ALICE, handed["ticket"]["id"])
    assert (done["verdict"], done["outcome"]["result"]) == (ALLOW_TEXT, flow.RESULT_OPENED)


async def test_a_close_asked_for_on_the_website_is_a_ticket_in_telegram_too(demo):
    await demo.open()
    telegram = Telegram(demo)
    answer = await desk.propose_from_web(demo.desk, ALICE, "BTC", close=True)
    assert answer["verdict"] == CONFIRM_PREFIX + "close your LONG BTC at market (demo)"
    assert answer["ticket"]["kind"] == desk.KIND_CLOSE and "id" not in answer["ticket"]
    assert demo.fake.position("BTCUSDT", "long") > 0, "nothing was closed by asking"
    ((_, handed),) = telegram.got
    done = await desk.confirm(demo.desk, ALICE, handed["ticket"]["id"])
    assert done["outcome"]["result"] == flow.RESULT_CLOSED


@pytest.mark.parametrize("arrives", [False, None, 1, "yes", ConnectionError("telegram is down")])
async def test_a_ticket_that_did_not_reach_telegram_is_thrown_away(demo, arrives):
    telegram = Telegram(demo, arrives=arrives)
    answer = await desk.propose_from_web(demo.desk, ALICE, "BTC")
    _blocked(answer, desk.TICKET_NOT_DELIVERED)
    ((_, handed),) = telegram.got
    assert demo.desk.tickets[ALICE] == {}
    assert demo.desk.sessions[ALICE]["pending"] == {}
    _blocked(await desk.confirm(demo.desk, ALICE, handed["ticket"]["id"]), "not yours")
    assert demo.placed() == []


async def test_with_no_telegram_chat_to_hand_it_to_no_ticket_is_kept(demo):
    assert demo.desk.deps.tell is None
    _blocked(await desk.propose_from_web(demo.desk, ALICE, "BTC"), desk.TICKET_NOT_DELIVERED)
    assert demo.desk.tickets[ALICE] == {}


async def test_what_the_gate_refuses_is_refused_on_the_website_and_nothing_is_sent(demo, tmp_path):
    telegram = Telegram(demo)
    _blocked(await desk.propose_from_web(demo.desk, STRANGER, "BTC"), desk.NOT_AN_ADMIN)
    _blocked(await desk.propose_from_web(demo.desk, ALICE, "DOGE"), desk.NOT_A_MARKET)
    _blocked(await desk.propose_from_web(demo.desk, ALICE, "ETH", close=True), "you hold no ETH")
    kill.engage(BOB, demo.clock.now_ms(), path=demo.kill_path)
    _blocked(await desk.propose_from_web(demo.desk, ALICE, "BTC"), kill.REASON_KILL)
    off = World(tmp_path / "off", env={}, demo=True)
    quiet = Telegram(off)
    assert await desk.propose_from_web(off.desk, ALICE, "BTC") == {
        "state": desk.STATE_OFF, "reason": f"{flags.FLAG_ENABLED} is not set"}
    assert telegram.got == [] and quiet.got == [] and off.read == []


# --- what a result may carry ------------------------------------------------------------------


async def _battery(w: World) -> list:
    out = [desk.status(w.desk, ALICE), desk.status(w.desk, STRANGER)]
    drawn = await desk.propose_entry(w.desk, ALICE, "BTC")
    out += [drawn, await desk.confirm(w.desk, ALICE, drawn["ticket"]["id"])]
    out += [await desk.confirm(w.desk, ALICE, drawn["ticket"]["id"])]
    out += [await desk.propose_entry(w.desk, ALICE, "BTC"), desk.status(w.desk, ALICE)]
    w.stored[BOB] = RuntimeError(f"cannot decrypt {BOB_KEYS['api_secret']}")
    out += [await desk.propose_entry(w.desk, BOB, "ETH")]
    w.scope = RuntimeError(f"401 for {ALICE_KEYS['api_key']}")
    w.link = RuntimeError(f"bad {ALICE_KEYS['passphrase']}")
    out += [await desk.propose_entry(w.desk, ALICE, "ETH")]
    w.fake.fail[venue.PATH_ORDER_INFO] = [(500, "50000")] * 50
    out += [await desk.keep(w.desk)]
    w.fake.fail.clear()
    close = await desk.propose_close(w.desk, ALICE, "BTC")
    out += [close, await desk.confirm(w.desk, ALICE, close["ticket"]["id"])]
    out += [desk.engage_kill(w.desk, ALICE), await desk.propose_entry(w.desk, ALICE, "ETH"),
            desk.release_kill(w.desk, ALICE), desk.discard(w.desk, ALICE, "zzzzzzzz")]
    return out


async def test_no_result_ticket_or_session_ever_carries_a_key(demo):
    results = await _battery(demo)
    text = json.dumps(results) + repr(demo.desk.tickets) + repr(demo.desk.sessions)
    for secret in (*ALICE_KEYS.values(), *BOB_KEYS.values(), *KEYS.values()):
        assert secret not in text
    assert "planted text" not in text, "the venue's own message never reaches a result"
    assert "cannot decrypt" not in text and "401 for" not in text


async def test_every_verdict_is_one_of_the_three_sentences_and_none_says_safe_or_scam(demo):
    results = await _battery(demo)
    verdicts = [r["verdict"] for r in results if isinstance(r, dict) and "verdict" in r]
    assert len(verdicts) >= 8
    for verdict in verdicts:
        assert (verdict == ALLOW_TEXT or verdict.startswith(BLOCK_PREFIX)
                or verdict.startswith(CONFIRM_PREFIX)), verdict
    kinds = {v.split(":")[0] for v in verdicts}
    assert kinds == {"Allowed", "Blocked by your rule", "Needs your OK"}
    lowered = json.dumps(results).lower()
    assert "safe" not in lowered and "scam" not in lowered


async def test_every_result_is_plain_json(demo):
    for result in await _battery(demo):
        assert json.loads(json.dumps(result)) == result


def test_a_drawn_tickets_key_is_not_in_its_repr():
    drawn = desk._Drawn(ticket=None, fields=dict(ALICE_KEYS))  # type: ignore[arg-type]
    assert "alice" not in repr(drawn)


def test_the_ticket_hash_binds_every_field_an_ok_is_given_for():
    base = dict(id="aaaaaaaa", kind=desk.KIND_ENTRY, admin_id=ALICE, mode=flags.DEMO,
                symbol="BTCUSDT", side="long", bar_ts=1, margin=Decimal("12"), leverage=5,
                record="", created_ms=NOW, shown={})
    hashes = {desk.Ticket(**base).bound()}
    for name, other in [("id", "aaaaaaab"), ("kind", desk.KIND_CLOSE), ("admin_id", BOB),
                        ("mode", flags.LIVE), ("symbol", "ETHUSDT"), ("side", "short"),
                        ("bar_ts", 2), ("margin", Decimal("13")), ("leverage", 6),
                        ("record", "x")]:
        hashes.add(desk.Ticket(**(base | {name: other})).bound())
    assert len(hashes) == 11
    assert desk.Ticket(**(base | {"shown": {"entry": "1"}})).bound() == desk.Ticket(**base).bound()
