"""The switches and caps of the admin v2.1 trading path.

Everything is read from the environment each time it is asked, so a process
that booted with a flag unset stays off until the environment says otherwise.
Only ``1`` and ``true`` turn a switch on; ``yes`` and ``on`` stay off.

One consistent combination per mode:

==========  ======  ======  ===============  =========
feature     demo    live    process on Demo  mode
==========  ======  ======  ===============  =========
off         any     any     any              off
on          off     off     any              paper
on          on      off     yes              demo
on          off     on      no               live
anything else                                blocked
==========  ======  ======  ===============  =========

"Blocked" takes no ticket at all. It is not the nearest mode: a person who
set the Demo flag must not be trading paper without being told, and the
other way round.

Caps are margin in USDT. A cap that does not parse, is not positive or is
above its ceiling is a refusal that names the variable. It is never replaced
by the default: a typo must not trade at a size nobody chose.

The leverage has two ceilings: this path's own (10x) and the bot's
``MAX_LEVERAGE``, the leverage the bot sets no new position above. The lower
one binds, and above it is a refusal too, never a quiet lowering.
"""
from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

FLAG_ENABLED = "ADMIN_V21_TRADE_ENABLED"
FLAG_DEMO = "ADMIN_V21_TRADE_DEMO"
FLAG_LIVE = "ADMIN_V21_TRADE_LIVE"

ENV_ORDER_MARGIN = "ADMIN_V21_TRADE_ORDER_MARGIN_USDT"
ENV_MAX_ORDER_MARGIN = "ADMIN_V21_TRADE_MAX_ORDER_MARGIN_USDT"
ENV_MAX_DAILY_MARGIN = "ADMIN_V21_TRADE_MAX_DAILY_MARGIN_USDT"
ENV_MAX_DAILY_ORDERS = "ADMIN_V21_TRADE_MAX_DAILY_ORDERS"
ENV_LEVERAGE = "ADMIN_V21_TRADE_LEVERAGE"
#: The bot's own ceiling. Read through the bot's configuration, not from a mapping.
BOT_CEILING = "MAX_LEVERAGE"

OFF = "off"
PAPER = "paper"
DEMO = "demo"
LIVE = "live"
BLOCKED = "blocked"

#: The modes that take a ticket, and the two of them that sign a request.
TICKET_MODES = (PAPER, DEMO, LIVE)
SIGNING_MODES = (DEMO, LIVE)

#: Ceilings no environment value can pass.
HARD_MAX_LEVERAGE = 10
HARD_MAX_ORDER_MARGIN = Decimal("100")
HARD_MAX_DAILY_MARGIN = Decimal("500")
HARD_MAX_DAILY_ORDERS = 24

_DEFAULT_ORDER_MARGIN = Decimal("12")
_DEFAULT_MAX_ORDER_MARGIN = Decimal("18")
_DEFAULT_MAX_DAILY_MARGIN = Decimal("60")
_DEFAULT_MAX_DAILY_ORDERS = 6
_DEFAULT_LEVERAGE = 5

_ON = frozenset({"1", "true"})


@dataclass(frozen=True)
class Mode:
    """Where an order of this path would go, and why when it goes nowhere."""

    venue: str
    reason: str = ""


@dataclass(frozen=True)
class Caps:
    """Margin caps in USDT, an order count, and the leverage every ticket uses."""

    order_margin: Decimal
    max_order_margin: Decimal
    max_daily_margin: Decimal
    max_daily_orders: int
    leverage: int


class CapsUnreadable(ValueError):
    """A cap variable holds something that is not a usable cap."""


def _env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def bot_leverage_ceiling() -> int:
    """``MAX_LEVERAGE``: the leverage this bot sets no new position above.

    The one reading every placement of the bot asks
    (``bot.core.leverage.leverage_ceiling``), asked through
    ``configured_leverage_ceiling`` because this package never names the
    exchange configuration. It is the process's configuration, frozen when the
    process started, so an environment mapping handed to :func:`read_caps`
    cannot change it.
    """
    from bot.core.leverage import configured_leverage_ceiling

    return configured_leverage_ceiling()


def flag_on(name: str, env: Mapping[str, str] | None = None) -> bool:
    """Whether the switch ``name`` is on. Anything but ``1`` or ``true`` is off."""
    return str(_env(env).get(name) or "").strip().lower() in _ON


def resolve_mode(env: Mapping[str, str] | None = None, *, sandbox: bool | None) -> Mode:
    """The mode the three switches and the process's Bitget environment add up to.

    ``sandbox`` is whether this process's Bitget client runs on Bitget Demo
    (``exchange_credentials.venue_sandbox``), or ``None`` when that could not
    be read. Stored keys were checked against that environment, so it decides
    which venue a key can open.
    """
    if not flag_on(FLAG_ENABLED, env):
        return Mode(OFF, f"{FLAG_ENABLED} is not set")
    demo, live = flag_on(FLAG_DEMO, env), flag_on(FLAG_LIVE, env)
    if demo and live:
        return Mode(BLOCKED, f"{FLAG_DEMO} and {FLAG_LIVE} are both set")
    if not demo and not live:
        return Mode(PAPER)
    if sandbox is None:
        return Mode(BLOCKED, "whether this process is on Bitget Demo could not be read")
    if demo:
        if sandbox:
            return Mode(DEMO)
        return Mode(BLOCKED, f"{FLAG_DEMO} is set and this process is not on Bitget Demo")
    if sandbox:
        return Mode(BLOCKED, f"{FLAG_LIVE} is set and this process is on Bitget Demo")
    return Mode(LIVE)


def _decimal(env: Mapping[str, str], name: str, default: Decimal, ceiling: Decimal) -> Decimal:
    raw = str(env.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = Decimal(raw)
    except InvalidOperation:
        raise CapsUnreadable(f"{name} is not a number") from None
    if not value.is_finite() or value <= 0:
        raise CapsUnreadable(f"{name} must be a positive number")
    if value > ceiling:
        raise CapsUnreadable(f"{name} is above its ceiling of {ceiling}")
    return value


def _integer(env: Mapping[str, str], name: str, default: int, ceiling: int) -> int:
    raw = str(env.get(name) or "").strip()
    if not raw:
        return default
    if not raw.isascii() or not raw.isdigit():
        raise CapsUnreadable(f"{name} must be a whole number of at least 1")
    value = int(raw)
    if value < 1:
        raise CapsUnreadable(f"{name} must be a whole number of at least 1")
    if value > ceiling:
        raise CapsUnreadable(f"{name} is above its ceiling of {ceiling}")
    return value


def read_caps(env: Mapping[str, str] | None = None) -> Caps:
    """The caps in force, or :class:`CapsUnreadable` naming the variable at fault."""
    src = _env(env)
    max_order = _decimal(src, ENV_MAX_ORDER_MARGIN, _DEFAULT_MAX_ORDER_MARGIN,
                         HARD_MAX_ORDER_MARGIN)
    order = _decimal(src, ENV_ORDER_MARGIN, _DEFAULT_ORDER_MARGIN, HARD_MAX_ORDER_MARGIN)
    daily = _decimal(src, ENV_MAX_DAILY_MARGIN, _DEFAULT_MAX_DAILY_MARGIN,
                     HARD_MAX_DAILY_MARGIN)
    if order > max_order:
        raise CapsUnreadable(f"{ENV_ORDER_MARGIN} is above {ENV_MAX_ORDER_MARGIN}")
    if max_order > daily:
        raise CapsUnreadable(f"{ENV_MAX_ORDER_MARGIN} is above {ENV_MAX_DAILY_MARGIN}")
    daily_orders = _integer(src, ENV_MAX_DAILY_ORDERS, _DEFAULT_MAX_DAILY_ORDERS,
                            HARD_MAX_DAILY_ORDERS)
    leverage = _integer(src, ENV_LEVERAGE, _DEFAULT_LEVERAGE, HARD_MAX_LEVERAGE)
    try:
        ceiling = int(bot_leverage_ceiling())
    except Exception as exc:
        raise CapsUnreadable(
            f"the bot's {BOT_CEILING} could not be read ({type(exc).__name__})") from None
    if leverage > ceiling:
        raise CapsUnreadable(
            f"{ENV_LEVERAGE} is {leverage}x, above the bot's {BOT_CEILING} of {ceiling}x")
    return Caps(order_margin=order, max_order_margin=max_order, max_daily_margin=daily,
                max_daily_orders=daily_orders, leverage=leverage)
