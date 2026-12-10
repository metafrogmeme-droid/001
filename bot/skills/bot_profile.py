"""The bot's About text, set in code: setMyDescription and setMyShortDescription.

Telegram shows the description in an empty chat, above the Start button ("What
can this bot do?"), and the short description on the bot's profile page and in
a shared link. Both were whatever someone last typed into BotFather, which
nothing in this repository could read, test or translate. Here they are two
dictionary keys (`bot_about_description`, `bot_about_short`) in every language
the bot speaks, registered at startup beside the "/" menu.

The plans sentence (`bot_about_offer`, `bot_about_short_offer`) names Pro and
Elite in Telegram Stars and ends on ``/upgrade trial``. It is in the text only
while that is true for someone who has just tapped Start (`stars_offer`):
/upgrade would sell both plans and /upgrade trial would grant the trial.
While payments are off, the default, /upgrade trial answers "No free trial is
on offer right now", and an About text that sent a newcomer there would name
a door that does not open. The prices, the period and the trial's length are
read from bot/token/stars.py, never written into the text as numbers.

Telegram's limits are 512 characters for the description and 120 for the short
one, and both are plain text: no HTML is parsed there. The suite holds every
language to both, with the plans sentence in and out.

Registration is best-effort per call, like the menu's. It reads what Telegram
already holds and writes only what differs, so a restart does not rewrite
fourteen profiles each time, and one refused language leaves the others set.
"""
from __future__ import annotations

from typing import Any, Optional

from bot.utils.i18n import DEFAULT_LANG, SUPPORTED_LANGS, t
from bot.utils.logger import system_log

#: Telegram's bounds (Bot API: setMyDescription, setMyShortDescription).
DESCRIPTION_LIMIT = 512
SHORT_DESCRIPTION_LIMIT = 120


def stars_offer() -> Optional[dict]:
    """What /upgrade sells a newcomer now, for the About text and the "/" menu.

    ``{"pro": stars, "elite": stars, "days": period, "trial_days": n}`` when
    Pro and Elite are both on sale and the free trial is offered, read from
    the price list the website's /pricing page renders
    (`stars.price_list` over the ladder of the role a newcomer is admitted
    with). None otherwise: payments off (the default), a price that does not
    read, a plan that adds nothing on this deployment, or no trial. A price
    list that cannot be read is None too, and says so in the log: the text
    then promises nothing rather than a price nobody read.
    """
    try:
        from bot.token import stars, tier_gate
        from bot.utils.user_store import SELF_ADMISSION_ROLE
        listing = stars.price_list(tier_gate.plan_ladder(role=SELF_ADMISSION_ROLE))
    except Exception as exc:  # noqa: BLE001 -- unread is no offer, never a guessed one
        system_log.warning("bot profile: price list unread: %s", type(exc).__name__)
        return None
    on_sale = {row["tier"]: row["stars"] for row in listing["tiers"] if row["on_sale"]}
    if set(on_sale) != {"pro", "elite"} or listing["trial_days"] is None:
        return None
    return {"pro": on_sale["pro"], "elite": on_sale["elite"],
            "days": listing["period_days"], "trial_days": listing["trial_days"]}


def _stars(n: int, lang: str) -> str:
    """A Stars figure: "1,000" in English; bare digits elsewhere, where a
    comma can read as a decimal point."""
    return f"{n:,}" if lang == DEFAULT_LANG else str(n)


def about_texts(lang: str, offer: Optional[dict] = None) -> tuple[str, str]:
    """(description, short description) in ``lang``.

    ``offer`` is `stars_offer()`: the plans sentence is in both texts when it
    is given, and left out when it is None.
    """
    long_offer = short_offer = ""
    if offer is not None:
        figures = {"pro": _stars(offer["pro"], lang), "elite": _stars(offer["elite"], lang),
                   "days": offer["days"], "trial_days": offer["trial_days"]}
        long_offer = t("bot_about_offer", lang, **figures)
        short_offer = t("bot_about_short_offer", lang, **figures)
    return (t("bot_about_description", lang, offer=long_offer),
            t("bot_about_short", lang, offer=short_offer))


async def _held(read: Any, attr: str, language_code: "str | None") -> "str | None":
    """What Telegram holds now, or None when it could not be read (then the
    write is attempted: an unread profile is not known to be current)."""
    try:
        held = await read(language_code=language_code)
    except Exception as exc:  # noqa: BLE001 -- best-effort, as the menu is
        system_log.debug("bot profile read (%s) failed: %s", language_code, type(exc).__name__)
        return None
    value = getattr(held, attr, None)
    return value if isinstance(value, str) else None


async def register_bot_profile(bot: Any, offer: Optional[dict] = None) -> None:
    """Set the description and short description for every language.

    English is the default (no ``language_code``), which every client whose
    language has no profile of its own reads. Another language is registered
    only where its text differs from English: a language without a
    translation is left on the English default rather than given a copy.
    ``offer`` is `stars_offer()`, read once by the caller for the menu too.
    """
    english = about_texts(DEFAULT_LANG, offer)
    for code in SUPPORTED_LANGS:
        description, short = about_texts(code, offer)
        if code != DEFAULT_LANG and (description, short) == english:
            continue
        language_code = None if code == DEFAULT_LANG else code
        for read, write, attr, kwarg, text in (
            (bot.get_my_description, bot.set_my_description,
             "description", "description", description),
            (bot.get_my_short_description, bot.set_my_short_description,
             "short_description", "short_description", short),
        ):
            if await _held(read, attr, language_code) == text:
                continue
            try:
                await write(**{kwarg: text}, language_code=language_code)
            except Exception as exc:  # noqa: BLE001 -- one refused language leaves the rest set
                system_log.warning("bot %s registration (%s) failed: %s",
                                   attr, code, type(exc).__name__)
