"""The website's door to the admin v2.1 path: three routes on the bot's gateway.

The real gateway app, the real Telegram handler (its user store, its
allowlist, its rate limiter) and the real desk over the in-memory Bitget.
What is pinned:

* behind the gateway's shared secret like every other route;
* off by default: with the switch unset every route answers "off" and
  nothing is read or sent;
* a linked Telegram id only, with the admin permission, and the desk's own
  allowlist after that; a ``web:`` id is refused and never provisioned;
* the website can read the caller's own status, ask for a ticket and throw
  the kill switch. It cannot confirm, close, cancel or release: an OK is a
  tap in the admin's own Telegram chat;
* a ticket asked for here lands in that chat, and the tap there places it;
* an answer is which kind it is and the card's words as plain text. No
  ticket id, no record and no order id leaves through this door.
"""
from __future__ import annotations

import ast
import contextlib
import json
import re
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.claw_guard.verdicts import ALLOW_TEXT, BLOCK_PREFIX, CONFIRM_PREFIX
from bot.core.v21_trade import cards, desk, kill
from bot.web import user_gateway as ug
from tests.test_telegram_commands import _make_handler
from tests.test_v21_trade_desk import (
    ALICE,
    ALICE_KEYS,
    BOB,
    BOB_KEYS,
    DEMO_ENV,
    STRANGER,
    Telegram,
    World,
)
from tests.test_v21_trade_telegram import TRADER, edits, tapped
from tests.v21_trade_fakes import KEYS

SECRET = "s" * 32
HDRS = {"X-Gateway-Secret": SECRET}
STATUS, TICKET, KILL = "/v21trade/status", "/v21trade/ticket", "/v21trade/kill"
REPO = Path(__file__).resolve().parent.parent


@pytest.fixture()
def world(tmp_path) -> World:
    return World(tmp_path, env=DEMO_ENV, demo=True)


@pytest.fixture()
def handler(world, monkeypatch):
    monkeypatch.setattr(ug, "_GATEWAY_SECRET", SECRET)
    held = _make_handler()
    for admin in (ALICE, BOB):
        held.users.seed_admin(admin)
    held.users.authorize(TRADER, role="trader", by=ALICE)
    held.engine._v21_trade_desk = world.desk
    return held


@contextlib.asynccontextmanager
async def gateway(handler):
    client = TestClient(TestServer(ug.build_gateway(handler.engine, handler)))
    await client.start_server()
    try:
        yield client
    finally:
        await client.close()


async def ask(client, path: str, who: str, **body):
    """One request as the website sends it: (status, json)."""
    if path == STATUS:
        reply = await client.get(path, params={"telegram_id": who}, headers=HDRS)
    else:
        reply = await client.post(path, json={"telegram_id": who, **body}, headers=HDRS)
    return reply.status, await reply.json()


# --- the shared secret, and off -------------------------------------------------------------


async def test_without_the_gateway_secret_no_route_answers(handler, world):
    async with gateway(handler) as client:
        for method, path in (("get", STATUS), ("post", TICKET), ("post", KILL)):
            for headers in ({}, {"X-Gateway-Secret": "wrong" * 8}):
                reply = await getattr(client, method)(
                    path, params={"telegram_id": ALICE}, headers=headers)
                assert reply.status == 403, (path, headers)
    assert world.read == [] and not world.kill_path.exists()


async def test_with_the_switch_unset_every_route_answers_off_and_reads_nothing(handler, world):
    world.env.clear()
    telegram = Telegram(world)
    async with gateway(handler) as client:
        assert await ask(client, STATUS, ALICE) == (200, {
            "state": desk.STATE_OFF, "text": cards.OFF_TEXT})
        assert (await ask(client, TICKET, ALICE, market="BTC"))[1]["state"] == desk.STATE_OFF
        assert (await ask(client, TICKET, ALICE, market="BTC", close=True))[1]["state"] == "off"
        assert (await ask(client, KILL, ALICE))[1]["state"] == desk.STATE_OFF
    assert world.read == [] and telegram.got == [] and world.signed() == []
    assert not world.kill_path.exists() and not world.book_path.exists()


# --- who may ask ----------------------------------------------------------------------------


@pytest.mark.parametrize("who", ["web:12", "", "12a", "-1001", "١٠٠١", " ", "web:١٢"])
async def test_only_a_linked_telegram_id_reaches_the_desk(handler, world, who):
    """A website account with no Telegram link has no identity on this path, and
    asking must not create one in the bot's user store."""
    async with gateway(handler) as client:
        for path, body in ((STATUS, {}), (TICKET, {"market": "BTC"}), (KILL, {})):
            status, answer = await ask(client, path, who, **body)
            assert (status, answer) == (403, {"error": "telegram_link_required"}), path
    assert world.read == [] and not world.kill_path.exists()
    assert handler.users.get(who.strip()) is None, "nobody was provisioned"


async def test_a_role_without_the_admin_permission_is_refused(handler, world):
    async with gateway(handler) as client:
        for path, body in ((STATUS, {}), (TICKET, {"market": "BTC"}), (KILL, {})):
            status, answer = await ask(client, path, TRADER, **body)
            assert (status, answer["error"]) == (403, "no_permission"), path
    assert world.read == [] and not world.kill_path.exists()


async def test_someone_the_bot_has_never_seen_is_refused(handler, world):
    async with gateway(handler) as client:
        for path, body in ((STATUS, {}), (TICKET, {"market": "BTC"}), (KILL, {})):
            status, answer = await ask(client, path, STRANGER, **body)
            assert status == 403 and answer["error"] in ("not_authorized", "not_allowlisted")
    assert world.read == [] and not world.kill_path.exists()


async def test_a_stored_admin_role_off_the_allowlist_is_refused_by_the_desk(handler, world):
    world.admins = {BOB}
    telegram = Telegram(world)
    async with gateway(handler) as client:
        for path, body in ((STATUS, {}), (TICKET, {"market": "BTC"}), (KILL, {})):
            status, answer = await ask(client, path, ALICE, **body)
            assert (status, answer) == (200, {"state": desk.STATE_BLOCKED,
                                              "text": BLOCK_PREFIX + desk.NOT_AN_ADMIN})
    assert telegram.got == [] and not world.kill_path.exists()


# --- what the website can do ----------------------------------------------------------------


async def test_status_is_the_callers_own(handler, world):
    await world.open(ALICE)
    async with gateway(handler) as client:
        status, alice = await ask(client, STATUS, ALICE)
        _, bob = await ask(client, STATUS, BOB)
    assert status == 200
    for who, answer in ((ALICE, alice), (BOB, bob)):
        assert answer == {"state": desk.STATE_DONE,
                          "text": cards.web_text(desk.status(world.desk, who))}, who
    said = alice["text"].split("\n")
    assert "Mode: BITGET DEMO. Demo funds, your own Demo key." in said
    assert any(line.startswith("• LONG BTC 0.0006 at ") for line in said)
    assert any(line.endswith(" 1 orders") for line in said)
    assert "Your positions: none" in bob["text"].split("\n") and "BTC" not in bob["text"]
    assert "/v21trade BTC" not in alice["text"], "the Telegram usage is not the website's"


async def test_a_ticket_asked_for_here_lands_in_telegram_and_the_tap_there_places_it(
        handler, world):
    telegram = Telegram(world)
    async with gateway(handler) as client:
        status, answer = await ask(client, TICKET, ALICE, market="btc")

    assert status == 200 and set(answer) == {"state", "text", "ok_in"}
    assert answer["state"] == desk.STATE_NEEDS_OK and answer["ok_in"] == desk.OK_IN_TELEGRAM
    said = answer["text"].split("\n")
    assert said[1].startswith(CONFIRM_PREFIX + "open LONG BTC with ")
    assert said[-2] == cards.OK_IS_IN_TELEGRAM_TEXT
    assert world.placed() == []
    ((admin, handed),) = telegram.got
    assert admin == ALICE
    assert handed["ticket"]["id"] not in json.dumps(answer), "nothing here can be confirmed"
    # The card the bot would draw for it, and the tap on its OK through the real dispatcher.
    text, buttons = cards.render(handed)
    assert "Asked for on the website." in text
    update, ctx = tapped(ALICE, buttons[0][1])
    await handler._handle_callback(update, ctx)
    assert ALLOW_TEXT in edits(update)[-1]
    assert len(world.records(ALICE)) == 1 and world.placed() != []


async def test_a_close_asked_for_here_is_a_ticket_and_closes_nothing(handler, world):
    await world.open(ALICE)
    telegram = Telegram(world)
    async with gateway(handler) as client:
        status, answer = await ask(client, TICKET, ALICE, market="BTC", close=True)
    assert status == 200 and answer["state"] == desk.STATE_NEEDS_OK
    assert answer["text"].split("\n")[1] == (
        CONFIRM_PREFIX + "close your LONG BTC at market (demo)")
    assert world.fake.position("BTCUSDT", "long") > 0 and len(telegram.got) == 1
    assert telegram.got[0][1]["ticket"]["kind"] == desk.KIND_CLOSE


@pytest.mark.parametrize("close", ["yes", 1, "true", None])
async def test_only_a_real_true_asks_for_a_close(handler, world, close):
    await world.open(ALICE)
    telegram = Telegram(world)
    async with gateway(handler) as client:
        _, answer = await ask(client, TICKET, ALICE, market="BTC", close=close)
    # Read as an entry: ALICE already holds BTC through this path, so it is blocked.
    assert answer["state"] == desk.STATE_BLOCKED and telegram.got == []


async def test_a_ticket_that_cannot_reach_telegram_is_refused_and_not_kept(handler, world):
    telegram = Telegram(world, arrives=False)
    async with gateway(handler) as client:
        status, answer = await ask(client, TICKET, ALICE, market="BTC")
    assert (status, answer) == (200, {"state": desk.STATE_BLOCKED,
                                      "text": BLOCK_PREFIX + desk.TICKET_NOT_DELIVERED})
    assert len(telegram.got) == 1 and world.desk.tickets[ALICE] == {}


@pytest.mark.parametrize("market", ["", None, 7, ["BTC"], "<b>BTC</b>", "BTC" * 40, "doge"])
async def test_a_market_that_is_not_one_is_blocked_and_never_echoed(handler, world, market):
    telegram = Telegram(world)
    async with gateway(handler) as client:
        status, answer = await ask(client, TICKET, ALICE, market=market)
    assert (status, answer) == (200, {"state": desk.STATE_BLOCKED,
                                      "text": BLOCK_PREFIX + desk.NOT_A_MARKET})
    assert telegram.got == []


async def test_a_long_market_text_is_cut_before_the_desk_reads_it(handler, world, monkeypatch):
    """A market is a few letters. What the website sends past that never
    reaches the desk, whatever the desk would have made of it."""
    handed: list[str] = []
    real = desk.propose_from_web

    async def recording(held, tg_id, text, **kwargs):
        handed.append(text)
        return await real(held, tg_id, text, **kwargs)

    monkeypatch.setattr(desk, "propose_from_web", recording)
    async with gateway(handler) as client:
        status, answer = await ask(client, TICKET, ALICE, market="BTC" + "x" * 5000)
        await ask(client, TICKET, ALICE, market="eth")
    assert (status, answer["state"]) == (200, desk.STATE_BLOCKED)
    assert handed == ["BTC" + "x" * 21, "eth"]


async def test_the_kill_route_throws_the_switch_and_there_is_no_way_back_from_here(
        handler, world):
    async with gateway(handler) as client:
        thrown = {"state": desk.STATE_DONE, "kill": True, "changed": True}
        assert await ask(client, KILL, ALICE) == (
            200, {"state": desk.STATE_DONE, "text": cards.web_text(thrown)})
        assert "Kill switch engaged." in cards.web_text(thrown)
        # Whatever the body says, this route only ever throws it.
        for body in ({"engage": False}, {"release": True}, {"kill": False}):
            assert (await ask(client, KILL, ALICE, **body))[1] == {
                "state": desk.STATE_DONE,
                "text": cards.web_text(thrown | {"changed": False})}
        _, answer = await ask(client, TICKET, ALICE, market="BTC")
        assert answer["text"] == BLOCK_PREFIX + kill.REASON_KILL
    assert kill.engaged(world.kill_path)
    assert json.loads(world.kill_path.read_text())["by"] == ALICE
    assert desk.release_kill(world.desk, ALICE)["kill"] is False, "Telegram releases it"


# --- what the website cannot do -------------------------------------------------------------


async def test_there_is_no_route_here_that_confirms_cancels_closes_or_releases(handler, world):
    telegram = Telegram(world)
    async with gateway(handler) as client:
        await ask(client, TICKET, ALICE, market="BTC")
        ((_, handed),) = telegram.got
        ticket = handed["ticket"]["id"]
        for name in ("confirm", "ok", "discard", "cancel", "close", "release", "resume",
                     "unkill"):
            for method in ("get", "post"):
                reply = await getattr(client, method)(
                    f"/v21trade/{name}", params={"telegram_id": ALICE},
                    json={"telegram_id": ALICE, "ticket": ticket, "ticket_id": ticket},
                    headers=HDRS)
                assert reply.status in (404, 405), (method, name)
    assert world.placed() == [] and ticket in world.desk.tickets[ALICE], "and it is still there"


def _door_functions() -> dict[str, ast.AST]:
    tree = ast.parse((REPO / "bot/web/user_gateway.py").read_text(encoding="utf-8"))
    return {node.name: node for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and "v21" in node.name.lower()}


def test_the_gateway_asks_the_desk_for_four_things_and_no_others():
    """Read from the handlers themselves, so a fifth cannot arrive unnoticed."""
    doors = _door_functions()
    assert set(doors) == {"_v21_trade_answer", "handle_v21trade_status",
                          "handle_v21trade_ticket", "handle_v21trade_kill"}
    asked = {call.func.attr for node in doors.values() for call in ast.walk(node)
             if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
             and isinstance(call.func.value, ast.Name) and call.func.value.id == "v21_desk"}
    assert asked == {"desk_for", "status", "propose_from_web", "engage_kill"}


def test_the_gateway_draws_its_answer_with_the_cards_and_hands_over_three_keys():
    """The door's one answer line is read from the function itself: the state,
    the card's words, and where the OK is. A record or a ticket id has no key
    to leave through."""
    answer = _door_functions()["_v21_trade_answer"]
    drawn = {call.func.attr for call in ast.walk(answer)
             if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
             and isinstance(call.func.value, ast.Name) and call.func.value.id == "v21_cards"}
    assert drawn == {"web_text"}
    keys = {node.value for node in ast.walk(answer)
            if isinstance(node, ast.Constant) and node.value in (
                "state", "text", "ok_in", "ticket", "verdict", "positions", "record", "id")}
    assert keys == {"state", "text", "ok_in"}


async def test_no_answer_carries_a_ticket_id_a_record_or_an_order_id(handler, world):
    done = await world.open(ALICE)
    telegram = Telegram(world)
    async with gateway(handler) as client:
        answers = [await ask(client, STATUS, ALICE),
                   await ask(client, TICKET, ALICE, market="ETH"),
                   await ask(client, TICKET, ALICE, market="BTC", close=True),
                   await ask(client, KILL, ALICE)]
    assert [status for status, _ in answers] == [200] * 4
    for _, answer in answers:
        assert set(answer) <= {"state", "text", "ok_in"} and isinstance(answer["text"], str)
    said = json.dumps(answers)
    record = world.records(ALICE)[done["record"]["ticket"]]
    ids = {done["record"]["ticket"], *(handed["ticket"]["id"] for _, handed in telegram.got)}
    ids |= {str(value) for key, value in record.items()
            if value and (key.endswith("_oid") or key.endswith("_id"))}
    assert len(ids) >= 4, "the fixture holds ids that could have leaked"
    for one in ids:
        assert one not in said, one


def test_the_three_routes_are_the_only_v21trade_routes_registered():
    src = (REPO / "bot/web/user_gateway.py").read_text(encoding="utf-8")
    routes = re.findall(r'add_(get|post)\("(/v21trade/[^"]*)",\s*(\w+)\)', src)
    assert sorted(routes) == sorted([("get", STATUS, "handle_v21trade_status"),
                                     ("post", TICKET, "handle_v21trade_ticket"),
                                     ("post", KILL, "handle_v21trade_kill")])


# --- what an answer may carry ---------------------------------------------------------------


async def test_no_answer_of_the_door_carries_a_key_or_says_safe_or_scam(handler, world):
    await world.open(ALICE)
    telegram = Telegram(world)
    world.stored[BOB] = RuntimeError(f"cannot decrypt {BOB_KEYS['api_secret']}")
    answers = []
    async with gateway(handler) as client:
        for who in (ALICE, BOB):
            answers.append(await ask(client, STATUS, who))
            answers.append(await ask(client, TICKET, who, market="ETH"))
            answers.append(await ask(client, TICKET, who, market="BTC", close=True))
        answers.append(await ask(client, KILL, ALICE))
    text = json.dumps(answers) + json.dumps([handed for _, handed in telegram.got])
    for secret in (*ALICE_KEYS.values(), *BOB_KEYS.values(), *KEYS.values()):
        assert secret not in text
    assert "cannot decrypt" not in text
    assert not re.search(r"\bsafe\b|\bscam\b", text.lower())
    assert {status for status, _ in answers} == {200}
