"""Pro is 1,000 Stars for 30 days, and every member may try it free once.

Track #1 of the Pro subscription. Two things on the Telegram Stars path, both
behind ``STARS_PAYMENTS_ENABLED`` (off by default):

- The placeholder price of one period of Pro is 1,000 Stars and the period is
  30 days, so an operator who turns payments on without setting a price sells
  Pro at 1,000 Stars for 30 days. Elite is unchanged.
- A one-time free trial of Pro, ``STARS_TRIAL_DAYS`` long (7 by default),
  recorded in the member store. It is claimed with ``/upgrade trial``, and a
  member who has claimed it can never claim it again: not by asking twice,
  not after it lapses, and not after an operator moves their tier.

Driven through the real ``UserStore`` and the real ``/upgrade`` handler body;
Telegram is a recorder of what it was handed. The trial is never offered while
payments are off, and never to a member it would give nothing.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from bot.token import stars
from bot.utils import user_store as us
from bot.utils.user_store import UserStore

DAY = 86_400
STARS_ENV = ("STARS_PAYMENTS_ENABLED", "STARS_PRO_PRICE", "STARS_ELITE_PRICE",
             "STARS_PERIOD_DAYS", "STARS_TRIAL_DAYS")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in STARS_ENV:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def store(tmp_path, monkeypatch):
    clock = {"now": 1_800_000_000.0}
    monkeypatch.setattr(us, "_now_ts", lambda: clock["now"])
    st = UserStore(str(tmp_path / "users.json"))
    st.register("42", name="Trier")
    st.clock = clock
    return st


@pytest.fixture
def selling(monkeypatch):
    monkeypatch.setenv("STARS_PAYMENTS_ENABLED", "true")


def _ladder(enforced=False, basic_cap=5):
    return {"enforced": enforced, "tiers": [
        {"tier": "basic", "chat_per_day": basic_cap, "premium_analyze": False, "unlocks": []},
        {"tier": "pro", "chat_per_day": None, "premium_analyze": False,
         "unlocks": [{"feature": "deepscan", "commands": ["deepscan"]}]},
        {"tier": "elite", "chat_per_day": None, "premium_analyze": False,
         "unlocks": [{"feature": "run_backtest", "commands": ["backtest"]}]},
    ]}


# ── the price: 1,000 Stars for 30 days ─────────────────────────────────────

def test_pro_is_1000_stars_for_30_days_by_default():
    assert stars.price("pro") == 1000
    assert stars.price_source("pro") == "placeholder"
    assert stars.period_days() == 30


def test_elite_keeps_its_own_price():
    assert stars.price("elite") == 2000


def test_the_operator_still_sets_the_real_price_and_period(monkeypatch):
    monkeypatch.setenv("STARS_PRO_PRICE", "1200")
    monkeypatch.setenv("STARS_PERIOD_DAYS", "31")
    assert (stars.price("pro"), stars.price_source("pro"), stars.period_days()) == (1200, "set", 31)


def test_the_offer_charges_1000_stars_for_30_days(selling):
    pro = {o["tier"]: o for o in stars.offers(_ladder())}["pro"]
    assert (pro["stars"], pro["days"]) == (1000, 30)


def test_an_invoice_for_the_default_price_passes_the_checkout(selling):
    raw = stars.payload("42", "pro", 30, 1000)
    assert stars.check_checkout(raw, "42", "XTR", 1000, _ladder(), "basic", None, 1e9) is None
    # The old placeholder is a price this bot no longer issues.
    old = stars.payload("42", "pro", 30, 750)
    assert "price changed" in stars.check_checkout(old, "42", "XTR", 750, _ladder(),
                                                   "basic", None, 1e9)


# ── the trial's length ──────────────────────────────────────────────────────

def test_the_trial_is_7_days_unless_set(monkeypatch):
    assert stars.trial_days() == 7
    monkeypatch.setenv("STARS_TRIAL_DAYS", "14")
    assert stars.trial_days() == 14


def test_a_trial_of_zero_days_is_no_trial(monkeypatch):
    monkeypatch.setenv("STARS_TRIAL_DAYS", "0")
    assert stars.trial_days() is None


@pytest.mark.parametrize("raw", ["seven", "-3", "2.5"])
def test_an_unreadable_trial_length_is_no_trial_not_the_default(monkeypatch, raw):
    """A typo is not a request for the default: it offers no trial."""
    monkeypatch.setenv("STARS_TRIAL_DAYS", raw)
    assert stars.trial_days() is None


# ── when the trial is offered ──────────────────────────────────────────────

def test_no_trial_is_offered_while_payments_are_off():
    assert stars.payments_on() is False
    assert stars.trial_offer(_ladder()) is None


def test_with_payments_on_the_trial_is_7_days_of_pro(selling):
    assert stars.trial_offer(_ladder()) == {"tier": "pro", "days": 7}


def test_no_trial_where_pro_adds_nothing(selling):
    """A trial of a plan that changes nothing is the defect the revenue review
    found in every upgrade prompt, given away instead of sold."""
    assert stars.trial_offer(_ladder(enforced=False, basic_cap=None)) is None


def test_no_trial_when_its_length_cannot_be_read(selling, monkeypatch):
    monkeypatch.setenv("STARS_TRIAL_DAYS", "a week")
    assert stars.trial_offer(_ladder()) is None


def test_the_price_list_says_how_long_the_trial_is(selling):
    assert stars.price_list(_ladder())["trial_days"] == 7


def test_the_price_list_names_no_trial_while_payments_are_off():
    assert stars.price_list(_ladder())["trial_days"] is None


# ── the trial in the member store ──────────────────────────────────────────

def test_a_first_claim_grants_pro_for_the_trial_and_it_lapses(store):
    got = store.claim_trial("42", 7)
    assert got == {"ok": True, "reason": "granted", "tier": "pro",
                   "until": store.clock["now"] + 7 * DAY}
    assert store.get_tier("42") == "pro"
    assert store.tier_until("42") == store.clock["now"] + 7 * DAY
    store.clock["now"] += 7 * DAY
    assert store.get_tier("42") == "basic", "an ended trial is not a grant"


def test_a_second_claim_is_refused_and_changes_nothing(store):
    first = store.claim_trial("42", 7)
    again = store.claim_trial("42", 7)
    assert again["ok"] is False and again["reason"] == "claimed"
    assert again["claimed_at"] == store.clock["now"]
    assert store.tier_until("42") == first["until"], "a repeat must not extend the trial"


def test_the_trial_cannot_be_claimed_again_after_it_lapses(store):
    store.claim_trial("42", 7)
    store.clock["now"] += 30 * DAY
    assert store.get_tier("42") == "basic"
    assert store.claim_trial("42", 7)["reason"] == "claimed"
    assert store.get_tier("42") == "basic"


def test_an_operator_tier_change_does_not_reset_the_trial(store):
    store.claim_trial("42", 7)
    store.set_tier("42", "basic")
    assert store.claim_trial("42", 7)["reason"] == "claimed"


def test_the_claim_survives_a_restart(store, tmp_path):
    store.claim_trial("42", 7)
    reread = UserStore(str(tmp_path / "users.json"))
    assert reread.claim_trial("42", 7)["reason"] == "claimed"


@pytest.mark.parametrize("held", ["pro", "elite", "admin"])
def test_a_member_who_already_holds_pro_or_higher_is_refused_and_keeps_the_trial(store, held):
    store.set_tier("42", held)
    got = store.claim_trial("42", 7)
    assert got["ok"] is False and got["reason"] == "has_plan"
    assert "trial_claimed_at" not in store.get("42"), "a refusal does not use the trial up"
    store.set_tier("42", "basic")
    assert store.claim_trial("42", 7)["ok"] is True


def test_a_member_in_a_running_paid_period_is_refused(store):
    store.grant_paid_tier("42", "pro", 30, "c1")
    assert store.claim_trial("42", 7)["reason"] == "has_plan"


def test_a_member_who_has_paid_before_is_refused(store):
    """The trial is for trying Pro: a member who has bought a period has."""
    store.grant_paid_tier("42", "pro", 30, "c1")
    store.clock["now"] += 31 * DAY
    assert store.get_tier("42") == "basic"
    assert store.claim_trial("42", 7)["reason"] == "has_paid"


def test_an_unknown_member_has_no_trial(store):
    assert store.claim_trial("nobody", 7) == {"ok": False, "reason": "no_member"}


@pytest.mark.parametrize("days", [0, -7])
def test_a_trial_of_no_days_is_refused(store, days):
    assert store.claim_trial("42", days) == {"ok": False, "reason": "no_trial"}
    assert "trial_claimed_at" not in store.get("42")


def test_a_period_bought_during_the_trial_extends_from_its_end(store):
    trial_end = store.claim_trial("42", 7)["until"]
    store.clock["now"] += 2 * DAY
    assert store.grant_paid_tier("42", "pro", 30, "c1")["until"] == trial_end + 30 * DAY


def test_elite_bought_during_the_trial_starts_now(store):
    store.claim_trial("42", 7)
    got = store.grant_paid_tier("42", "elite", 30, "c1")
    assert got["tier"] == "elite" and got["until"] == store.clock["now"] + 30 * DAY


# ── the door: /upgrade trial ───────────────────────────────────────────────

class _Bot:
    def __init__(self):
        self.sent, self.invoices = [], []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text))

    async def send_invoice(self, **kw):
        self.invoices.append(kw)


class _Handler:
    """The real mixin methods, bound to a recorder host."""
    from bot.skills.upgrade_commands import UpgradeCommands as _U
    _cmd_upgrade = _U._cmd_upgrade
    _claim_trial = _U._claim_trial
    _notify_operator_upgrade = _U._notify_operator_upgrade

    def __init__(self, users):
        self.users, self.replies = users, []

    async def _send(self, update, text, reply_markup=None, edit=False):
        self.replies.append(text)

    def _get_tg_id(self, update):
        return str(update.effective_user.id)

    async def _guard(self, update, permission, ctx=None):
        self.guarded = permission
        return True

    @staticmethod
    def _operator_chat_ids():
        return ["1"]


def _upgrade(h, *args):
    bot = _Bot()
    upd = SimpleNamespace(effective_user=SimpleNamespace(id=42, first_name="Trier"),
                          effective_chat=SimpleNamespace(id=42))
    asyncio.run(h._cmd_upgrade(upd, SimpleNamespace(bot=bot, args=list(args))))
    return bot


@pytest.fixture
def ladder(monkeypatch):
    from bot.token import tier_gate
    monkeypatch.setattr(tier_gate, "plan_ladder", lambda users, uid: _ladder())


def test_upgrade_trial_grants_the_trial_once(store, selling, ladder):
    h = _Handler(store)
    bot = _upgrade(h, "trial")
    assert h.guarded == "tier"
    assert store.get_tier("42") == "pro"
    assert "Pro</b> trial is active until" in h.replies[-1]
    assert bot.invoices == [], "a free trial issues no invoice"
    _upgrade(h, "trial")
    assert "already used your free trial" in h.replies[-1]
    assert store.tier_until("42") == store.clock["now"] + 7 * DAY


def test_upgrade_trial_while_payments_are_off_grants_nothing(store, ladder):
    h = _Handler(store)
    _upgrade(h, "trial")
    assert store.get_tier("42") == "basic"
    assert "No free trial is on offer" in h.replies[-1]
    assert "trial_claimed_at" not in store.get("42")


def test_upgrade_trial_to_a_member_on_pro_says_why(store, selling, ladder):
    store.set_tier("42", "pro")
    h = _Handler(store)
    _upgrade(h, "trial")
    assert "already hold Pro" in h.replies[-1]


def test_the_card_names_the_trial_only_while_it_is_offered(store, selling, ladder, monkeypatch):
    h = _Handler(store)
    _upgrade(h)
    assert "/upgrade trial" in h.replies[-1] and "7 days of Pro free" in h.replies[-1]
    monkeypatch.setenv("STARS_TRIAL_DAYS", "0")
    _upgrade(h)
    assert "/upgrade trial" not in h.replies[-1]


def test_the_card_does_not_offer_a_trial_already_claimed(store, selling, ladder):
    store.claim_trial("42", 7)
    store.clock["now"] += 8 * DAY
    h = _Handler(store)
    _upgrade(h)
    assert "/upgrade trial" not in h.replies[-1]


@pytest.mark.parametrize("on", [True, False])
def test_the_bot_never_sends_a_member_to_card_checkout(store, ladder, monkeypatch, on):
    """Digital goods in a Telegram bot are paid in Stars. The website's card
    subscription is the website's: no reply from /upgrade names it or links
    to it, with payments on or off."""
    if on:
        monkeypatch.setenv("STARS_PAYMENTS_ENABLED", "true")
    h = _Handler(store)
    bot = _upgrade(h)
    _upgrade(h, "trial")
    said = " ".join(h.replies + [t for _c, t in bot.sent]
                    + [str(i) for i in bot.invoices]).lower()
    for word in ("stripe", "€", "eur", "/pricing", "humanoid-traders.com", "checkout.stripe"):
        assert word not in said, word
