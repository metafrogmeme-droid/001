"""/stake and /unstake are admin-only: ordinary users paper trade.

Owner rule since 8 December 2026: ordinary users paper trade, admins may
trade live. `/stake`, `/stake fixed` and `/unstake` move real funds on the
caller's linked Bitget Earn account, and there is no paper or simulated Earn
path in the code, so a "paper stake" would be a new feature. The permission
`stake` is therefore held by admin (`{"*"}`) alone. Before this, `trader`
held it, so any vouched-for trader could move real money into Earn.

Every door that asks `permission_denial(tg, "stake")` is driven here through
the real `_guard`, the real `UserStore` and the real callback dispatcher: the
two commands, the Earn confirm buttons (`yld:` and `yldf:`) and the free-text
"stake my ..." request. A trader and a self-admitted paper user are refused
by role at each, and no account is resolved for them. Both arms are
asserted: an admin still gets the plan card, and an admin's own tap still
moves money on the admin's own linked account.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from tests.test_a_linked_trader_stakes_their_own_account import (
    CALLER_KEY,
    OP_CLIENT,
    _arm,
    _linked,
    _plant_build,
    _Store,
    _tap,
)
from tests.test_free_text_obeys_the_role_gate import (
    OPERATOR,
    STRANGER,
    TRADER,
    _handler,
    _update,
)

#: An admin who is not the operator, with keys of their own. The operator
#: (OPERATOR) is an admin too, but the operator's book is a different
#: account; a second admin is what shows the plan is over the presser's own.
SECOND_ADMIN = "7777"

#: The two roles the owner's rule keeps on paper.
NOT_ADMIN = [TRADER, STRANGER]

ROLE_REFUSAL = "needs a higher role"


@pytest.fixture
def bot(tmp_path):
    h = _handler(tmp_path)
    h.users.register(SECOND_ADMIN, name="Second admin")
    h.users.authorize(SECOND_ADMIN, role="admin", by=OPERATOR)
    for mod in ("bot.skills.telegram_handler", "bot.core.engine"):
        mc = patch(f"{mod}.CONFIG").start()
        mc.telegram.chat_id = OPERATOR
        mc.telegram.admin_ids = ""
        mc.telegram.live_trader_ids = ""
        mc.paper_auto_accept = False
        mc.per_user_live_enabled = False
        mc.is_live.return_value = False
    h._yield_client = lambda: OP_CLIENT
    h._engine_free_usdt = lambda: 1000.0
    h.markups = []

    async def _send(update, text, reply_markup=None, edit=False, **kw):
        h.sent.append(text)
        h.markups.append(reply_markup)
    h._send = _send
    h.engine.live_executor = SimpleNamespace(name="operator executor")
    caller_exec = SimpleNamespace(fetch_balance=AsyncMock(
        return_value={"free": 250.0, "used": 0.0, "total": 250.0, "holdings": []}))
    h.engine.balance_view_executor = lambda uid: caller_exec
    yield h
    patch.stopall()


def _ctx(*args):
    return SimpleNamespace(args=list(args))


def _plant_store(monkeypatch, store):
    monkeypatch.setattr("bot.core.exchange_credentials.get_credential_store", lambda: store)
    return store


def _buttons(bot):
    return [b.callback_data for m in bot.markups if m is not None
            for row in m.inline_keyboard for b in row]


# ── the commands ────────────────────────────────────────────────────────────

class TestTheCommands:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("uid", NOT_ADMIN)
    @pytest.mark.parametrize("args", [(), ("fixed",)])
    async def test_stake_refuses_a_non_admin_by_role_before_any_account_is_read(
            self, monkeypatch, bot, uid, args):
        store = _plant_store(monkeypatch, _linked())
        built = _plant_build(monkeypatch, fixed=True)
        await bot._cmd_stake(_update(uid, "/stake"), _ctx(*args))
        assert ROLE_REFUSAL in bot.sent[-1], bot.sent
        assert "/stake" in bot.sent[-1]
        assert store.asked == [], "no account is resolved for a refused role"
        assert built == [], "no plan is built for a refused role"
        assert _buttons(bot) == [], "a refusal carries no button"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("uid", NOT_ADMIN)
    async def test_unstake_refuses_a_non_admin_by_role_before_any_holding_is_read(
            self, monkeypatch, bot, uid):
        store = _plant_store(monkeypatch, _linked())
        asked = []
        monkeypatch.setattr("bot.core.yield_radar.fetch_savings_assets",
                            lambda client: asked.append(client) or [])
        await bot._cmd_unstake(_update(uid, "/unstake"), _ctx())
        assert ROLE_REFUSAL in bot.sent[-1] and "/stake" in bot.sent[-1], bot.sent
        assert store.asked == [] and asked == []

    @pytest.mark.asyncio
    async def test_the_operator_still_gets_the_plan_card_over_the_operators_book(
            self, monkeypatch, bot):
        _plant_store(monkeypatch, _Store("absent"))
        built = _plant_build(monkeypatch)
        await bot._cmd_stake(_update(OPERATOR, "/stake"), _ctx())
        assert ROLE_REFUSAL not in "\n".join(bot.sent)
        assert "Stake plan" in bot.sent[-1] and "the operator's Bitget" in bot.sent[-1]
        assert built == [("operator-api-key", 1000.0)]
        assert "yld:s:USDT:op" in _buttons(bot)

    @pytest.mark.asyncio
    async def test_a_linked_admin_gets_the_plan_card_over_their_own_book(
            self, monkeypatch, bot):
        _plant_store(monkeypatch, _linked())
        built = _plant_build(monkeypatch)
        await bot._cmd_stake(_update(SECOND_ADMIN, "/stake"), _ctx())
        assert "Stake plan" in bot.sent[-1] and "your linked Bitget" in bot.sent[-1]
        assert built == [(CALLER_KEY, 250.0)]
        assert f"yld:s:USDT:{SECOND_ADMIN}" in _buttons(bot)

    @pytest.mark.asyncio
    async def test_an_admin_still_gets_the_holdings_card(self, monkeypatch, bot):
        _plant_store(monkeypatch, _linked())
        monkeypatch.setattr("bot.core.yield_radar.fetch_savings_assets",
                            lambda client: [{"product_id": "7001", "coin": "USDT",
                                             "amount": 98.0, "apy": 8.5}])
        await bot._cmd_unstake(_update(SECOND_ADMIN, "/unstake"), _ctx())
        assert ROLE_REFUSAL not in "\n".join(bot.sent)
        assert f"yld:r:7001:{SECOND_ADMIN}" in _buttons(bot)


# ── the Earn confirm buttons ────────────────────────────────────────────────

def _presses(uid):
    return [f"yld:s:USDT:{uid}", f"yld:r:7001:{uid}",
            f"yldf:1:USDT:fix90:90:{uid}", f"yldf:2:USDT:fix90:90:{uid}"]


class TestTheButtons:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("uid", NOT_ADMIN)
    @pytest.mark.parametrize("which", range(4))
    async def test_a_non_admins_press_is_refused_by_role_and_moves_nothing(
            self, monkeypatch, bot, uid, which):
        store = _linked()
        _records, moved = _arm(monkeypatch, bot, store)
        built = _plant_build(monkeypatch, fixed=True)
        await bot._handle_callback(_tap(uid, _presses(uid)[which]), None)
        assert moved == [], moved
        assert built == []
        assert ROLE_REFUSAL in bot.sent[-1], bot.sent
        assert store.asked == [], "no account is resolved for a refused role"

    @pytest.mark.asyncio
    async def test_an_admins_own_press_still_moves_money_on_their_own_keys(
            self, monkeypatch, bot):
        _records, moved = _arm(monkeypatch, bot, _linked())
        await bot._handle_callback(_tap(SECOND_ADMIN, f"yld:s:USDT:{SECOND_ADMIN}"), None)
        assert moved == [("stake", CALLER_KEY, "USDT", 250.0)], moved
        await bot._handle_callback(_tap(SECOND_ADMIN, f"yld:r:7001:{SECOND_ADMIN}"), None)
        assert moved[-1] == ("redeem", CALLER_KEY, "7001")
        await bot._handle_callback(
            _tap(SECOND_ADMIN, f"yldf:2:USDT:fix90:90:{SECOND_ADMIN}"), None)
        assert moved[-1] == ("fixed", CALLER_KEY, "USDT", "fix90", 90, 250.0)


# ── free text ───────────────────────────────────────────────────────────────

class TestFreeText:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("uid", NOT_ADMIN)
    @pytest.mark.parametrize("text", ["stake my usdc", "unstake my usdc"])
    async def test_a_non_admins_stake_request_gets_the_notice_and_no_plan_card(
            self, bot, uid, text):
        bot._cmd_stake = AsyncMock()
        bot._cmd_unstake = AsyncMock()
        bot._cmd_open_positions = AsyncMock()
        await bot._handle_message(_update(uid, text), None)
        bot._cmd_stake.assert_not_awaited()
        bot._cmd_unstake.assert_not_awaited()
        bot._cmd_open_positions.assert_not_awaited()
        assert "Nothing has been staked or redeemed" in bot.sent[-1]

    @pytest.mark.asyncio
    async def test_an_admins_stake_request_is_followed_by_the_plan_card(self, bot):
        bot._cmd_stake = AsyncMock()
        bot._cmd_unstake = AsyncMock()
        await bot._handle_message(_update(SECOND_ADMIN, "stake my usdc"), None)
        assert bot._cmd_stake.await_count == 1
        bot._cmd_unstake.assert_not_awaited()


# ── the table, and the words every surface reads ───────────────────────────

class TestTheRule:
    def test_only_admin_holds_stake(self):
        from bot.utils.user_store import (
            ROLE_PERMISSIONS,
            VOUCHED_ONLY_PERMISSIONS,
            is_admin_only_permission,
            is_sensitive_permission,
        )
        holders = sorted(r for r, perms in ROLE_PERMISSIONS.items() if "stake" in perms)
        assert holders == [], f"{holders} hold `stake`; only admin's wildcard may"
        assert ROLE_PERMISSIONS["admin"] == {"*"}
        assert is_admin_only_permission("stake")
        assert "stake" not in VOUCHED_ONLY_PERMISSIONS, (
            "a permission no role but admin holds is not trader-minus-paper")
        assert is_sensitive_permission("stake"), "real money still expires after 24h idle"

    def test_the_catalogue_shows_stake_and_unstake_to_admins_only(self):
        from bot.skills.command_catalog import all_entries, help_sections
        entries = all_entries()
        for name in ("stake", "unstake"):
            _title, audience, desc = entries[name]
            assert audience == "admin", (name, audience)
        user_cmds = {n for _t, rows in help_sections(is_admin=False) for n, _d in rows}
        assert not {"stake", "unstake"} & user_cmds

    def test_the_prompt_and_the_notice_stop_saying_the_trader_role_is_enough(self):
        from bot.skills.chat_runtime import _CHAT_CANNOT_ACT_RULE, act_intent_notice
        assert "trader role" not in _CHAT_CANNOT_ACT_RULE
        assert "admin" in _CHAT_CANNOT_ACT_RULE.split("/stake and /unstake", 1)[1][:400]
        for surface in ("telegram", "web"):
            for verb in ("stake", "unstake"):
                n = act_intent_notice("stake", None, surface, verb=verb)
                assert "trader role" not in n, (surface, verb)
                assert "Blocked by your rule:" in n, (surface, verb)
                assert "admin" in n, (surface, verb)
                assert "safe" not in n.lower() and "scam" not in n.lower()
