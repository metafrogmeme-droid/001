"""Pro and Elite time, paid in Telegram Stars. Off unless the operator sets it up.

The one payment path on the main bot (docs/plans/REVENUE_REVIEW_2026-10.md,
R-3). What is sold is compute: the tiers of ``tier_gate.plan_ladder``, for a
fixed number of days, never calls, live access or limits (``NEVER_GATED``).

    STARS_PAYMENTS_ENABLED=false   # master switch, off by default
    STARS_PRO_PRICE=750            # whole Stars for one period of Pro
    STARS_ELITE_PRICE=2000         # the same for Elite
    STARS_PERIOD_DAYS=30           # length of one period

The prices are placeholders (``PLACEHOLDER_STARS``) until the operator sets
the real ones. An unset or empty price is the placeholder; a price set to
anything but a whole number above zero sells nothing, and is never read as
the placeholder, because a typo is not a request for it. ``price_source``
says which of the three a price is, for the operator's own view.

A tier is offered only while it adds something on THIS deployment
(`benefits`): selling a period that changes nothing is the defect the revenue
review found in every upgrade prompt. Digital goods in a Telegram bot are paid
in Stars (currency ``XTR``) with an empty provider token.

``price_list`` is what the website's /pricing page renders: the same prices,
the same benefits and the same on-sale answer /upgrade issues invoices from.
"""

from __future__ import annotations

import os
from typing import Optional

from bot.utils.logger import system_log

CURRENCY = "XTR"
SOLD = ("pro", "elite")
_PAYLOAD_TAG = "rc1"
_DEFAULT_DAYS = 30

#: Config placeholders, in whole Stars for one period, until the operator
#: sets the real prices with STARS_PRO_PRICE and STARS_ELITE_PRICE.
PLACEHOLDER_STARS: dict[str, int] = {"pro": 750, "elite": 2000}

#: Never sold, whatever the tier (docs/TIER_MODEL.md §6, ``NEVER_GATED``).
#: The /upgrade card and the website's price list both print this list.
NEVER_SOLD = ("the kill switch", "your own positions and risk",
              "why a trade was refused", "live trading")

#: Why a tier is not on sale, in the order they are asked.
NOT_ON_SALE_PAYMENTS_OFF = "payments_off"
NOT_ON_SALE_PRICE_UNREADABLE = "price_unreadable"
NOT_ON_SALE_ADDS_NOTHING = "adds_nothing"


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


#: (name, value) pairs already warned about. The price list is read on every
#: /pricing request, so a bad value is logged once, not once per visitor.
_WARNED: set[tuple[str, str]] = set()


def _warn_once(name: str, raw: str, why: str) -> None:
    if (name, raw) in _WARNED:
        return
    _WARNED.add((name, raw))
    system_log.warning("stars: %s=%r %s; that tier is not sold", name, raw, why)


def _positive_int(name: str) -> Optional[int]:
    raw = _env(name)
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        _warn_once(name, raw, "is not a whole number")
        return None
    if value <= 0:
        _warn_once(name, raw, "is not above zero")
        return None
    return value


def period_days() -> int:
    return _positive_int("STARS_PERIOD_DAYS") or _DEFAULT_DAYS


def _read_price(tier: str) -> tuple[Optional[str], Optional[int]]:
    """``(source, stars)`` for ``tier``, the environment read once."""
    if tier not in SOLD:
        return None, None
    name = f"STARS_{tier.upper()}_PRICE"
    if not _env(name):
        return "placeholder", PLACEHOLDER_STARS[tier]
    value = _positive_int(name)
    return ("set", value) if value is not None else ("unreadable", None)


def price_source(tier: str) -> Optional[str]:
    """Where the price of ``tier`` comes from: ``"set"`` (a whole number above
    zero), ``"placeholder"`` (unset or empty) or ``"unreadable"`` (anything
    else, which sells nothing). None for a tier that is never sold."""
    return _read_price(tier)[0]


def price(tier: str) -> Optional[int]:
    """Stars for one period of ``tier``, or None when it is not for sale.

    The operator's price when one is set, the placeholder while none is, and
    None for a price that is not a whole number above zero.
    """
    return _read_price(tier)[1]


def never_sold_text() -> str:
    """``NEVER_SOLD`` as one phrase: "a, b, c, and d"."""
    head, last = NEVER_SOLD[:-1], NEVER_SOLD[-1]
    return f"{', '.join(head)}, and {last}"


def payments_on() -> bool:
    """Whether /upgrade sells anything: the switch is on and a price is set."""
    on = _env("STARS_PAYMENTS_ENABLED").lower() in ("1", "true", "yes", "on")
    return on and any(price(t) is not None for t in SOLD)


def benefits(ladder: dict, tier: str) -> list[str]:
    """What ``tier`` adds over Basic on this deployment, read from the ladder.

    Each line comes from the enforcer the ladder read: the chat cap, the
    operator-funded /analyze model, and the commands on the ladder, which
    count only while tiers are enforced (otherwise every member already has
    them). An empty list means the tier buys nothing here.
    """
    rows = {str(r.get("tier")): r for r in ladder.get("tiers", [])}
    basic, row = rows.get("basic"), rows.get(tier)
    if basic is None or row is None:
        return []
    out: list[str] = []
    if basic.get("chat_per_day") is not None and row.get("chat_per_day") is None:
        out.append(f"no daily cap on AI questions (Basic: {int(basic['chat_per_day'])} a day)")
    if row.get("premium_analyze") is True and basic.get("premium_analyze") is not True:
        out.append("the operator-funded model on /analyze")
    if ladder.get("enforced"):
        order = [str(r.get("tier")) for r in ladder.get("tiers", [])]
        upto = order[: order.index(tier) + 1] if tier in order else []
        cmds = [c for t in upto if t != "basic"
                for u in rows[t].get("unlocks", []) for c in u.get("commands", [])]
        if cmds:
            out.append(" ".join("/" + c for c in sorted(set(cmds))))
    return out


def offers(ladder: dict) -> list[dict]:
    """The tiers on sale right now: priced, and adding something."""
    if not payments_on():
        return []
    out = []
    for tier in SOLD:
        stars = price(tier)
        adds = benefits(ladder, tier)
        if stars is not None and adds:
            out.append({"tier": tier, "stars": stars, "days": period_days(),
                        "benefits": adds})
    return out


def price_list(ladder: dict) -> dict:
    """The price list the website's /pricing page renders.

    For each tier sold: its price in Stars for one period (None when the
    price set is unreadable, never a zero), where that price comes from, what
    it adds here (``benefits``), and whether /upgrade would issue an invoice
    for it now, which is ``offers`` asked once, not a second reading. A tier
    not on sale says why. Nothing about stakes is copied out of the ladder:
    this list sells Stars periods and nothing else.
    """
    live = {o["tier"]: o for o in offers(ladder)}
    on = payments_on()
    tiers = []
    for tier in SOLD:
        stars = price(tier)
        adds = benefits(ladder, tier)
        why: Optional[str]
        if tier in live:
            why = None
        elif not on:
            why = NOT_ON_SALE_PAYMENTS_OFF
        elif stars is None:
            why = NOT_ON_SALE_PRICE_UNREADABLE
        else:
            why = NOT_ON_SALE_ADDS_NOTHING
        tiers.append({
            "tier": tier,
            "name": tier.capitalize(),
            "stars": stars,
            "price_source": price_source(tier),
            "benefits": adds,
            "on_sale": tier in live,
            "not_on_sale": why,
        })
    return {
        "currency": CURRENCY,
        "period_days": period_days(),
        "payments_on": on,
        "tiers": tiers,
        "never_sold": list(NEVER_SOLD),
    }


def payload(uid: str, tier: str, days: int, stars: int) -> str:
    """The invoice payload Telegram hands back at checkout (at most 128 bytes)."""
    return f"{_PAYLOAD_TAG}:{tier}:{int(days)}:{int(stars)}:{uid}"


def parse_payload(raw: str) -> Optional[dict]:
    parts = str(raw or "").split(":")
    if len(parts) != 5 or parts[0] != _PAYLOAD_TAG:
        return None
    _, tier, days, stars, uid = parts
    try:
        return {"tier": tier, "days": int(days), "stars": int(stars), "uid": uid}
    except ValueError:
        return None


def check_checkout(raw_payload: str, from_uid: str, currency: str, total: int,
                   ladder: dict, held: Optional[str], until: Optional[float],
                   now: float) -> Optional[str]:
    """Why this checkout must be refused, or None to accept it.

    Asked at Telegram's pre-checkout step, the last moment a refusal costs
    the buyer nothing. The invoice must be one this bot would issue now: same
    buyer, same tier, period and price as today's offer, in Stars, and a tier
    that would change what the buyer holds.
    """
    p = parse_payload(raw_payload)
    if p is None:
        return "This invoice is not one this bot issued."
    if p["uid"] != str(from_uid):
        return "This invoice was issued to someone else. Send /upgrade for your own."
    if currency != CURRENCY:
        return "Only Telegram Stars are accepted."
    live = {o["tier"]: o for o in offers(ladder)}
    offer = live.get(p["tier"])
    if offer is None:
        return "That plan is not on sale any more. Send /upgrade to see what is."
    if (p["days"], p["stars"]) != (offer["days"], offer["stars"]) or int(total) != offer["stars"]:
        return "The price changed since this invoice was issued. Send /upgrade for a new one."
    from bot.utils.user_store import paid_tier_buys_nothing
    if paid_tier_buys_nothing(held, until, p["tier"], now):
        return "You already have this plan or a higher one, so this would buy nothing."
    return None
