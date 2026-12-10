"""The website's Stripe subscription, as the bot's member store records it.

The website sells Pro at €15 a month with Stripe (app/routes/billing.js,
behind its own STRIPE_BILLING_ENABLED, off by default). Its webhook verifies
each Stripe event and sends the bot what the event says through the gateway
(``POST /gateway/billing/stripe/sync``); the bot records it in
``UserStore.apply_stripe_sync``. Before opening a Checkout the website asks
the bot whether a subscription would buy anything
(``GET /gateway/billing/stripe/eligible``).

What this holds, on the real member store:

- **Idempotent.** Stripe delivers at least once; one event id applies once.
- **Ordered by Stripe's clock, not by arrival.** An older event that arrives
  after a newer one is recorded and not applied.
- **One share of the tier.** The subscription is kept on its own key. Its end
  ends its own Pro, never an operator's grant, a Stars period or the trial.
- **tier_until follows the subscription.** Active and renewing is Pro with no
  end; set to cancel is Pro until the period end; deleted, unpaid or a failed
  invoice ends it at once.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from bot.utils import user_store as us
from bot.utils.user_store import UserStore

DAY = 86_400
T0 = 1_800_000_000.0


@pytest.fixture
def store(tmp_path, monkeypatch):
    clock = {"now": T0}
    monkeypatch.setattr(us, "_now_ts", lambda: clock["now"])
    st = UserStore(str(tmp_path / "users.json"))
    st.register("42", name="Subscriber")
    st.register("web:7", name="")
    st.clock = clock
    return st


def _sync(store, member="42", *, event="evt_1", created=T0, sub="sub_1", status="active",
          until=T0 + 30 * DAY, renews=True, customer="cus_1"):
    return store.apply_stripe_sync(member, event_id=event, created=created, subscription=sub,
                                   customer=customer, status=status, until=until, renews=renews)


# ── a subscription holds Pro ───────────────────────────────────────────────

def test_an_active_subscription_holds_pro_with_no_end(store):
    assert _sync(store) == {"ok": True, "reason": "applied", "tier": "pro"}
    assert store.get_tier("42") == "pro"
    assert store.tier_until("42") is None, "a renewing subscription has no end to plan around"
    assert store.all_tiers()["42"] == "pro", "the website's plan mirror reads the held tier"


def test_a_website_member_holds_it_too(store):
    _sync(store, "web:7")
    assert store.get_tier("web:7") == "pro"


def test_a_subscription_set_to_cancel_holds_pro_until_its_period_end(store):
    _sync(store, renews=False)
    assert store.tier_until("42") == T0 + 30 * DAY
    store.clock["now"] = T0 + 30 * DAY
    assert store.get_tier("42") == "basic", "no renewal is coming, so there is no grace"


def test_a_renewing_subscription_keeps_pro_through_the_collection_window(store):
    _sync(store)
    store.clock["now"] = T0 + 30 * DAY + 3600
    assert store.get_tier("42") == "pro"
    store.clock["now"] = T0 + 30 * DAY + us.STRIPE_RENEWAL_GRACE_S
    assert store.get_tier("42") == "basic", "a renewal nobody reported is not a renewal"


def test_the_renewal_event_moves_the_period_on(store):
    _sync(store)
    _sync(store, event="evt_2", created=T0 + 30 * DAY, until=T0 + 60 * DAY)
    store.clock["now"] = T0 + 45 * DAY
    assert store.get_tier("42") == "pro"


@pytest.mark.parametrize("status", ["canceled", "past_due", "unpaid", "incomplete_expired",
                                    "paused", "payment_failed"])
def test_any_status_that_is_not_active_ends_pro_at_once(store, status):
    _sync(store)
    got = _sync(store, event="evt_2", created=T0 + 5, status=status, until=None)
    assert got == {"ok": True, "reason": "applied", "tier": "basic"}
    assert store.get_tier("42") == "basic" and store.tier_until("42") is None


def test_a_failed_renewal_closes_the_grace_window(store):
    _sync(store)
    store.clock["now"] = T0 + 30 * DAY + 3600
    _sync(store, event="evt_2", created=store.clock["now"], status="payment_failed", until=None)
    assert store.get_tier("42") == "basic"


def test_a_recovered_payment_restores_pro(store):
    _sync(store)
    _sync(store, event="evt_2", created=T0 + 30 * DAY, status="past_due", until=None)
    _sync(store, event="evt_3", created=T0 + 31 * DAY, until=T0 + 61 * DAY)
    store.clock["now"] = T0 + 31 * DAY
    assert store.get_tier("42") == "pro"


# ── idempotent and ordered ─────────────────────────────────────────────────

def test_one_event_applies_once_however_often_it_is_delivered(store):
    _sync(store)
    _sync(store, event="evt_2", created=T0 + 10, status="canceled", until=None)
    again = _sync(store, event="evt_1")
    assert again == {"ok": True, "reason": "duplicate", "tier": "basic"}
    assert store.get_tier("42") == "basic", "a redelivered activation must not undo a cancel"


def test_an_older_event_that_arrives_late_does_not_undo_a_newer_one(store):
    _sync(store, event="evt_new", created=T0 + 100, status="canceled", until=None)
    late = _sync(store, event="evt_old", created=T0)
    assert late["reason"] == "stale" and late["tier"] == "basic"
    assert "evt_old" in store.get("42")["stripe_events"], "a stale event is still recorded"


def test_the_event_ids_kept_are_bounded(store):
    for i in range(us.STRIPE_EVENTS_KEPT + 5):
        _sync(store, event=f"evt_{i}", created=T0 + i)
    kept = store.get("42")["stripe_events"]
    assert len(kept) == us.STRIPE_EVENTS_KEPT and kept[-1] == f"evt_{us.STRIPE_EVENTS_KEPT + 4}"


def test_the_record_survives_a_restart(store, tmp_path):
    _sync(store)
    reread = UserStore(str(tmp_path / "users.json"))
    assert reread.get_tier("42") == "pro"
    assert _sync(reread)["reason"] == "duplicate"


# ── one share of the tier ──────────────────────────────────────────────────

def test_an_ended_subscription_leaves_an_operator_grant_alone(store):
    store.set_tier("42", "elite")
    _sync(store)
    _sync(store, event="evt_2", created=T0 + 1, status="canceled", until=None)
    assert store.get_tier("42") == "elite" and store.tier_until("42") is None


def test_an_ended_subscription_leaves_a_stars_period_alone(store):
    store.grant_paid_tier("42", "pro", 30, "stars-1")
    _sync(store, event="evt_1", created=T0 + 1)
    _sync(store, event="evt_2", created=T0 + 2, status="canceled", until=None)
    assert store.get_tier("42") == "pro"
    assert store.tier_until("42") == T0 + 30 * DAY


def test_a_subscription_never_writes_the_stored_grant(store):
    before = {k: store.get("42").get(k) for k in ("tier", "tier_until")}
    _sync(store)
    assert {k: store.get("42").get(k) for k in ("tier", "tier_until")} == before


def test_while_subscribed_stars_pro_buys_nothing_and_elite_still_sells(store, monkeypatch):
    from bot.token import stars
    _sync(store)
    assert store.grant_paid_tier("42", "pro", 30, "stars-1") is None
    ladder = {"enforced": False, "tiers": [
        {"tier": "basic", "chat_per_day": 5, "premium_analyze": False, "unlocks": []},
        {"tier": "pro", "chat_per_day": None, "premium_analyze": False, "unlocks": []},
        {"tier": "elite", "chat_per_day": None, "premium_analyze": False, "unlocks": []}]}
    monkeypatch.setenv("STARS_PAYMENTS_ENABLED", "true")
    for name in ("STARS_PRO_PRICE", "STARS_PERIOD_DAYS"):
        monkeypatch.delenv(name, raising=False)
    why = stars.check_checkout(stars.payload("42", "pro", 30, 1000), "42", "XTR", 1000,
                               ladder, store.get_tier("42"), store.tier_until("42"), T0)
    assert why is not None and "buy nothing" in why
    assert store.grant_paid_tier("42", "elite", 30, "stars-2")["tier"] == "elite"


def test_while_subscribed_the_trial_adds_nothing(store):
    _sync(store)
    assert store.claim_trial("42", 7)["reason"] == "has_plan"


# ── which member ───────────────────────────────────────────────────────────

def test_an_event_without_a_member_is_matched_by_its_subscription(store):
    _sync(store)
    got = _sync(store, None, event="evt_2", created=T0 + 1, status="canceled", until=None)
    assert got["reason"] == "applied" and store.get_tier("42") == "basic"


def test_an_unknown_member_or_subscription_is_refused(store):
    assert _sync(store, "999") == {"ok": False, "reason": "no_member"}
    assert _sync(store, None, sub="sub_nobody") == {"ok": False, "reason": "no_member"}


def test_a_second_subscription_while_one_holds_pro_is_not_applied(store):
    _sync(store)
    got = _sync(store, event="evt_2", created=T0 + 1, sub="sub_2", until=T0 + 31 * DAY)
    assert got["ok"] is False and got["reason"] == "other_subscription"
    assert store.get("42")["stripe"]["subscription"] == "sub_1"


def test_a_new_subscription_after_the_old_one_ended_replaces_it(store):
    _sync(store)
    _sync(store, event="evt_2", created=T0 + 1, status="canceled", until=None)
    got = _sync(store, event="evt_3", created=T0 + 2, sub="sub_2")
    assert got["reason"] == "applied" and store.get("42")["stripe"]["subscription"] == "sub_2"


@pytest.mark.parametrize("kw", [{"event": ""}, {"sub": ""}, {"status": ""},
                                {"created": "yesterday"}, {"until": None}])
def test_a_malformed_event_changes_nothing(store, kw):
    assert _sync(store, **kw) == {"ok": False, "reason": "bad_event"}
    assert "stripe" not in store.get("42") and "stripe_events" not in store.get("42")


# ── whether a Checkout may open ────────────────────────────────────────────

def test_a_basic_member_may_subscribe(store):
    assert store.stripe_checkout_refusal("42") is None


def test_a_second_subscription_is_refused(store):
    _sync(store)
    assert store.stripe_checkout_refusal("42") == "subscribed"


@pytest.mark.parametrize("held", ["pro", "elite", "admin"])
def test_an_open_ended_plan_at_pro_or_higher_is_refused(store, held):
    store.set_tier("42", held)
    assert store.stripe_checkout_refusal("42") == "has_plan"


def test_a_trial_or_a_stars_pro_period_does_not_refuse(store):
    store.claim_trial("42", 7)
    assert store.stripe_checkout_refusal("42") is None
    store.register("43")
    store.grant_paid_tier("43", "pro", 30, "c1")
    assert store.stripe_checkout_refusal("43") is None


def test_a_running_elite_period_is_refused(store):
    store.grant_paid_tier("42", "elite", 30, "c1")
    assert store.stripe_checkout_refusal("42") == "has_plan"


def test_no_record_no_checkout(store):
    assert store.stripe_checkout_refusal("nobody") == "no_member"


# ── the gateway's two routes ───────────────────────────────────────────────

class _Handler:
    """The two things the gateway's member guard reads off its host: the
    member store (the real one) and the per-caller rate limiter, which the
    route must still pass through. It records what it was asked."""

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


def _call(handler, method, path, users, body=None, seen=None):
    from unittest.mock import AsyncMock

    from aiohttp import web
    from aiohttp.test_utils import make_mocked_request
    app = web.Application()
    host = _Handler(users)
    app["tg_handler"] = host
    app["engine"] = None
    req = make_mocked_request(method, path, app=app)
    if body is not None:
        req.json = AsyncMock(return_value=body)
    out = asyncio.run(handler(req))
    if seen is not None:
        seen["limited"] = list(host.limited)
    return out


def _wire(**kw):
    body = {"member": "42", "event_id": "evt_1", "created": T0, "subscription": "sub_1",
            "customer": "cus_1", "status": "active", "until": T0 + 30 * DAY, "renews": True}
    body.update(kw)
    return body


def test_the_sync_route_records_the_event(store):
    from bot.web import user_gateway
    r = _call(user_gateway.handle_stripe_sync, "POST", "/billing/stripe/sync", store, _wire())
    assert r.status == 200 and json.loads(r.text) == {"ok": True, "reason": "applied",
                                                      "tier": "pro"}
    again = _call(user_gateway.handle_stripe_sync, "POST", "/billing/stripe/sync", store, _wire())
    assert again.status == 200 and json.loads(again.text)["reason"] == "duplicate"


@pytest.mark.parametrize("body, status", [
    (_wire(member="999"), 404),
    (_wire(member="not an id"), 400),
    (_wire(member=None), 400),
    (_wire(event_id=""), 400),
    (["not", "an", "object"], 400),
])
def test_the_sync_route_refuses_what_it_cannot_apply(store, body, status):
    from bot.web import user_gateway
    before = set(store.all_tiers())
    r = _call(user_gateway.handle_stripe_sync, "POST", "/billing/stripe/sync", store, body)
    assert r.status == status
    assert store.get_tier("42") == "basic"
    assert set(store.all_tiers()) == before, "no member is created by an event"


def test_the_sync_route_asks_the_member_guard_every_member_route_asks(store):
    """The member a Stripe event names is authorised the way every member
    route here is (`_guard_user`): admitted, authorised, within its rate. A
    member the bot no longer authorises is refused, and nothing is written."""
    from bot.web import user_gateway
    store._users["42"]["authorized"] = False
    r = _call(user_gateway.handle_stripe_sync, "POST", "/billing/stripe/sync", store, _wire())
    assert r.status == 403
    assert store.get_tier("42") == "basic"
    assert "stripe" not in store.get("42")
    # The other arm: authorised again, the same event lands, through the guard.
    store._users["42"]["authorized"] = True
    app_handler = {}
    r = _call(user_gateway.handle_stripe_sync, "POST", "/billing/stripe/sync", store, _wire(),
              seen=app_handler)
    assert r.status == 200 and store.get_tier("42") == "pro"
    assert app_handler["limited"] == ["web:42"], "the per-member rate limit was asked"


def test_a_second_subscription_is_a_conflict_the_website_can_report(store):
    from bot.web import user_gateway
    _call(user_gateway.handle_stripe_sync, "POST", "/billing/stripe/sync", store, _wire())
    r = _call(user_gateway.handle_stripe_sync, "POST", "/billing/stripe/sync", store,
              _wire(event_id="evt_2", created=T0 + 1, subscription="sub_2"))
    assert r.status == 409 and json.loads(r.text)["reason"] == "other_subscription"


def test_the_eligibility_route_answers_from_the_store(store):
    from bot.web import user_gateway
    r = _call(user_gateway.handle_stripe_eligible, "GET",
              "/billing/stripe/eligible?member=42", store)
    assert r.status == 200 and json.loads(r.text) == {"eligible": True, "reason": None}
    store.set_tier("42", "elite")
    r = _call(user_gateway.handle_stripe_eligible, "GET",
              "/billing/stripe/eligible?member=42", store)
    assert json.loads(r.text) == {"eligible": False, "reason": "has_plan"}


def test_the_eligibility_route_refuses_a_malformed_member(store):
    from bot.web import user_gateway
    r = _call(user_gateway.handle_stripe_eligible, "GET",
              "/billing/stripe/eligible?member=web:abc", store)
    assert r.status == 400


def test_the_gateway_registers_both_routes():
    from bot.web import user_gateway
    app = user_gateway.build_gateway(None, None)
    routes = {(r.method, r.resource.canonical): r.handler for r in app.router.routes()
              if r.resource is not None}
    assert routes[("POST", "/billing/stripe/sync")] is user_gateway.handle_stripe_sync
    assert routes[("GET", "/billing/stripe/eligible")] is user_gateway.handle_stripe_eligible
