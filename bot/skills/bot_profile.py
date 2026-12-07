"""The bot's About text, set in code: setMyDescription and setMyShortDescription.

Telegram shows the description in an empty chat, above the Start button ("What
can this bot do?"), and the short description on the bot's profile page and in
a shared link. Both were whatever someone last typed into BotFather, which
nothing in this repository could read, test or translate. Here they are two
dictionary keys (`bot_about_description`, `bot_about_short`) in every language
the bot speaks, registered at startup beside the "/" menu.

Telegram's limits are 512 characters for the description and 120 for the short
one, and both are plain text: no HTML is parsed there. The suite holds every
language to both.

Registration is best-effort per call, like the menu's. It reads what Telegram
already holds and writes only what differs, so a restart does not rewrite
fourteen profiles each time, and one refused language leaves the others set.
"""
from __future__ import annotations

from typing import Any

from bot.utils.i18n import DEFAULT_LANG, SUPPORTED_LANGS, t
from bot.utils.logger import system_log

#: Telegram's bounds (Bot API: setMyDescription, setMyShortDescription).
DESCRIPTION_LIMIT = 512
SHORT_DESCRIPTION_LIMIT = 120


def about_texts(lang: str) -> tuple[str, str]:
    """(description, short description) in ``lang``.

    The language count is read from SUPPORTED_LANGS rather than written into
    fourteen translations, so adding a language cannot leave the About text
    naming the old number.
    """
    languages = len(SUPPORTED_LANGS)
    return (t("bot_about_description", lang, languages=languages),
            t("bot_about_short", lang, languages=languages))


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


async def register_bot_profile(bot: Any) -> None:
    """Set the description and short description for every language.

    English is the default (no ``language_code``), which every client whose
    language has no profile of its own reads. Another language is registered
    only where its text differs from English: a language without a
    translation is left on the English default rather than given a copy.
    """
    english = about_texts(DEFAULT_LANG)
    for code in SUPPORTED_LANGS:
        description, short = about_texts(code)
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
