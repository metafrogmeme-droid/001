"""The "/" menu and the About text reach Telegram, and say only what is true.

`build_app` handed `_register_command_menu` to PTB as the application's
`post_init`, and `bot/main.py` started the application with `initialize()`,
`start()` and `updater.start_polling()`. PTB runs `post_init` only from
`run_polling()`/`run_webhook()`; its own `Application.initialize()` says it
"does *not* call post_init". So neither the curated menu nor the About text was
ever registered on the live bot: Telegram kept whatever BotFather last held.
`boot_health.start_telegram` now runs the hook after polling starts.

The premise is driven on the real PTB `Application` (its network calls patched
out), so a PTB that starts calling `post_init` from `initialize()` turns the
premise red rather than leaving a double registration nobody sees.

What gets registered:

- the everyone-menu is the eleven commands a self-admitted member may run, and
  the operator's menu still lists every command it listed before;
- the About text names Pro, Elite, Stars and ``/upgrade trial`` only while
  /upgrade would sell both plans and /upgrade trial would grant the trial.
  With payments off (the default), /upgrade trial answers "No free trial is on
  offer right now", so neither the About text nor the /upgrade menu line names
  it. With them on, at the default prices, the English text is the owner's
  wording to the byte.
"""
from __future__ import annotations

import asyncio
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from telegram import User
from telegram.ext import ApplicationBuilder, ExtBot, Updater

from bot.core.boot_health import start_telegram, stop_telegram
from bot.skills import command_menu
from bot.skills.bot_profile import (
    DESCRIPTION_LIMIT,
    SHORT_DESCRIPTION_LIMIT,
    about_texts,
    stars_offer,
)
from bot.skills.command_catalog import all_entries
from bot.utils.i18n import SUPPORTED_LANGS
from bot.utils.user_store import ROLE_PERMISSIONS, SELF_ADMISSION_ROLE
from tests.fake_secrets import FAKE_TELEGRAM_BOT_ID, fake_telegram_bot_token
from tests.source_scan import code_only
from tests.test_the_first_minute_is_three_taps import _guard_permission

REPO = Path(__file__).resolve().parents[1]

#: The owner's wording, as Telegram should hold it while Pro, Elite and the
#: trial are on sale at the default prices (454 and 103 characters).
OWNER_DESCRIPTION = (
    "RUNECLAW is a crypto trading assistant. Paper trading by default.\n\n"
    "• Today's v2.1 signals for crypto, stock and commodity markets, with the rules "
    "behind them\n"
    "• Market scans and one-coin deep dives\n"
    "• A paper book to practise with virtual money\n"
    "• Alerts in this chat when markets move\n\n"
    "Pro (1,000 Stars) and Elite (2,000 Stars) unlock more commands, paid in Telegram "
    "Stars per 30 days. New here? Try Pro free for 7 days: /upgrade trial\n\n"
    "Tap Start to begin."
)
OWNER_SHORT = ("Crypto signals with reasons, paper trading and alerts. "
               "Pro & Elite in Telegram Stars, 7-day free trial.")
OWNER_MENU = [
    ("start", "Register and see where things stand"),
    ("help", "All commands and how to talk to the bot"),
    ("scan", "Scan the market for the best setups"),
    ("analyze", "Deep-dive one coin, e.g. /analyze SOL"),
    ("signals", "Latest signals and why they fired"),
    ("portfolio", "Your paper equity, positions and win rate"),
    ("performance", "Your PnL and trade stats"),
    ("watch", "Alert me when a symbol sets up"),
    ("risk", "Risk status and circuit breaker"),
    ("upgrade", "See Pro and Elite, pay in Telegram Stars, start the 7-day trial"),
    ("lang", "Set your language"),
]
STARS_ENV = ("STARS_PAYMENTS_ENABLED", "STARS_PRO_PRICE", "STARS_ELITE_PRICE",
             "STARS_PERIOD_DAYS", "STARS_TRIAL_DAYS", "FREE_CHAT_QUOTA_ENABLED")
PLANS_WORDS = re.compile(r"Stars|/upgrade|trial", re.I)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in STARS_ENV:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def on_sale(monkeypatch):
    """Payments on, and the daily AI-question cap on so Pro and Elite add
    something here (`stars.benefits`): both are then sold to a newcomer."""
    monkeypatch.setenv("STARS_PAYMENTS_ENABLED", "true")
    monkeypatch.setenv("FREE_CHAT_QUOTA_ENABLED", "true")


# ── the cause: post_init never ran ─────────────────────────────────────────

def _real_app(hook):
    return ApplicationBuilder().token(fake_telegram_bot_token()).post_init(hook).build()


@pytest.fixture
def offline():
    """The real PTB objects with the two calls that would reach Telegram
    replaced (`getMe`, and the long poll); everything else, `initialize()`,
    `start()`, `stop()` and `shutdown()` included, is PTB's own."""
    async def get_me(self, *_a, **_k):
        self._bot_user = User(id=int(FAKE_TELEGRAM_BOT_ID), first_name="Test", is_bot=True,
                              username="test_bot")
        return self._bot_user

    with patch.object(ExtBot, "get_me", get_me), \
            patch.object(Updater, "start_polling", AsyncMock()) as polling:
        yield polling


@pytest.mark.asyncio
async def test_the_premise_ptb_initialize_does_not_run_post_init(offline):
    ran = []

    async def hook(app):
        ran.append(app)

    app = _real_app(hook)
    await app.initialize()
    await app.start()
    assert ran == [], "PTB now runs post_init from initialize(): start_telegram would run it twice"
    await stop_telegram(app)


@pytest.mark.asyncio
async def test_start_telegram_runs_post_init_once_after_polling_starts(offline):
    order = []

    async def hook(app):
        order.append(("post_init", app.running, offline.await_count))

    app = _real_app(hook)
    said = await start_telegram(app)
    assert said == "post_init: ran"
    assert order == [("post_init", True, 1)], "once, with the app started and polling begun"
    offline.assert_awaited_once_with(drop_pending_updates=True)
    await stop_telegram(app)


@pytest.mark.asyncio
async def test_a_failing_post_init_is_named_by_class_and_the_bot_keeps_polling(offline):
    async def hook(_app):
        raise RuntimeError("token 123:ABC in a message")

    app = _real_app(hook)
    said = await start_telegram(app)
    assert said == "post_init: failed (RuntimeError)"
    assert "ABC" not in said, "the class is named, never the message"
    assert app.running and offline.await_count == 1
    await stop_telegram(app)


@pytest.mark.asyncio
async def test_a_post_init_that_hangs_does_not_hold_the_boot(offline):
    async def hook(_app):
        await asyncio.sleep(60)

    app = _real_app(hook)
    said = await start_telegram(app, post_init_timeout=0.05)
    assert said == "post_init: did not finish within 0.05s"
    assert app.running
    await stop_telegram(app)


@pytest.mark.asyncio
async def test_an_app_with_no_post_init_says_so(offline):
    app = ApplicationBuilder().token(fake_telegram_bot_token()).build()
    assert await start_telegram(app) == "post_init: none set"
    await stop_telegram(app)


@pytest.mark.asyncio
async def test_an_app_that_cannot_poll_is_refused_before_anything_starts(offline):
    ran = []

    async def hook(app):
        ran.append(app)

    app = ApplicationBuilder().token(fake_telegram_bot_token()).updater(None).post_init(hook).build()
    assert app.updater is None
    with pytest.raises(RuntimeError, match="no updater"):
        await start_telegram(app)
    assert not app.running and ran == [] and offline.await_count == 0


def test_build_app_hands_the_menu_registration_to_post_init():
    from bot.skills import telegram_handler as th
    h = th.TelegramHandler.__new__(th.TelegramHandler)
    h.engine = SimpleNamespace()
    h._known_commands = []
    config = SimpleNamespace(telegram=SimpleNamespace(bot_token=fake_telegram_bot_token()))
    with patch.object(th, "CONFIG", config):
        app = h.build_app()
    assert app.post_init is not None
    assert app.post_init.__func__ is th.TelegramHandler._register_command_menu


def test_main_starts_telegram_through_the_helper_that_runs_post_init():
    src = code_only((REPO / "bot" / "main.py").read_text(encoding="utf-8"))
    assert src.count("await start_telegram(app)") == 1
    assert not re.search(r"await\s+app\.initialize\(\)", src), \
        "main.py initialises the app by hand again, and post_init is skipped"


# ── the "/" menu ───────────────────────────────────────────────────────────

def test_the_everyone_menu_is_the_owners_eleven_while_the_plans_are_on_sale(on_sale):
    assert command_menu.default_commands(stars_offer()) == OWNER_MENU


def test_the_upgrade_line_names_no_stars_or_trial_while_nothing_is_on_sale(monkeypatch):
    monkeypatch.setenv("STARS_PAYMENTS_ENABLED", "false")
    menu = command_menu.default_commands(stars_offer())
    assert [n for n, _ in menu] == [n for n, _ in OWNER_MENU]
    upgrade = dict(menu)["upgrade"]
    assert not PLANS_WORDS.search(upgrade), upgrade
    assert {n: d for n, d in menu if n != "upgrade"} == \
        {n: d for n, d in OWNER_MENU if n != "upgrade"}


def test_the_trial_length_on_the_upgrade_line_is_the_one_upgrade_grants(on_sale, monkeypatch):
    monkeypatch.setenv("STARS_TRIAL_DAYS", "14")
    assert dict(command_menu.default_commands(stars_offer()))["upgrade"].endswith(
        "start the 14-day trial")


def test_every_everyone_command_is_one_a_newcomer_may_run():
    catalogued = all_entries()
    for name, _ in command_menu.default_commands():
        assert catalogued[name][1] == "user", f"/{name} is operator-only"
        perm = _guard_permission(name)
        assert perm is None or perm in ROLE_PERMISSIONS[SELF_ADMISSION_ROLE], (
            f"a self-admitted member is refused /{name} ({perm})")


def test_the_operator_menu_keeps_every_command_it_listed():
    admin = command_menu.admin_commands()
    assert admin == (command_menu.default_commands()
                     + command_menu.OPERATOR_MEMBER_MENU + command_menu.ADMIN_EXTRA_MENU)
    everyone = {n for n, _ in command_menu.default_commands()}
    assert not everyone & {n for n, _ in command_menu.ADMIN_EXTRA_MENU}, \
        "an operator control reached the everyone-menu"
    assert not everyone & {n for n, _ in command_menu.OPERATOR_MEMBER_MENU}


# ── the About text ─────────────────────────────────────────────────────────

def test_the_about_text_is_the_owners_wording_while_the_plans_are_on_sale(on_sale):
    offer = stars_offer()
    assert offer == {"pro": 1000, "elite": 2000, "days": 30, "trial_days": 7}
    assert about_texts("en", offer) == (OWNER_DESCRIPTION, OWNER_SHORT)
    assert (len(OWNER_DESCRIPTION), len(OWNER_SHORT)) == (454, 103)


@pytest.mark.parametrize("payments", ["false", "true"])
def test_no_language_names_the_plans_while_upgrade_trial_would_refuse(monkeypatch, payments):
    # "true" alone: payments on, but with no daily AI-question cap Pro adds
    # nothing on this deployment, so /upgrade sells nothing and the trial is
    # not offered either.
    monkeypatch.setenv("STARS_PAYMENTS_ENABLED", payments)
    monkeypatch.setenv("FREE_CHAT_QUOTA_ENABLED", "false")
    assert stars_offer() is None
    for code in SUPPORTED_LANGS:
        description, short = about_texts(code, stars_offer())
        assert not PLANS_WORDS.search(description + short), code
    assert about_texts("en", None) == (
        OWNER_DESCRIPTION.replace(
            "Pro (1,000 Stars) and Elite (2,000 Stars) unlock more commands, paid in Telegram "
            "Stars per 30 days. New here? Try Pro free for 7 days: /upgrade trial\n\n", ""),
        "Crypto signals with reasons, paper trading and alerts.")


def test_the_figures_are_the_ones_upgrade_charges(on_sale, monkeypatch):
    monkeypatch.setenv("STARS_PRO_PRICE", "1500")
    monkeypatch.setenv("STARS_ELITE_PRICE", "3250")
    monkeypatch.setenv("STARS_PERIOD_DAYS", "31")
    monkeypatch.setenv("STARS_TRIAL_DAYS", "3")
    description, short = about_texts("en", stars_offer())
    assert "Pro (1,500 Stars) and Elite (3,250 Stars)" in description
    assert "per 31 days" in description and "free for 3 days: /upgrade trial" in description
    assert short.endswith("3-day free trial.")
    fr, _ = about_texts("fr", stars_offer())
    assert "1500 Stars" in fr and "3250 Stars" in fr, "no comma where it reads as a decimal"


def test_an_unreadable_price_list_promises_nothing(on_sale, monkeypatch):
    from bot.token import stars

    def broken(_ladder):
        raise OSError("disk")
    monkeypatch.setattr(stars, "price_list", broken)
    assert stars_offer() is None


@pytest.mark.parametrize("offer", [
    None,
    {"pro": 1000, "elite": 2000, "days": 30, "trial_days": 7},
    {"pro": 100_000, "elite": 250_000, "days": 365, "trial_days": 30},
])
def test_every_language_fits_telegrams_limits_with_and_without_the_plans(offer):
    for code in SUPPORTED_LANGS:
        description, short = about_texts(code, offer)
        assert 0 < len(description) <= DESCRIPTION_LIMIT, (code, len(description))
        assert 0 < len(short) <= SHORT_DESCRIPTION_LIMIT, (code, len(short))
        assert "{" not in description + short, f"{code}: a placeholder was left unfilled"
        if offer is not None:
            assert "/upgrade trial" in description, f"{code}: the plans name their door"
            assert str(offer["trial_days"]) in short, code


# ── both, registered together ──────────────────────────────────────────────

class _Bot:
    def __init__(self):
        self.menus: list = []
        self.profile: dict = {}

    async def set_my_commands(self, commands, scope=None, language_code=None):
        self.menus.append((type(scope).__name__, getattr(scope, "chat_id", None),
                           language_code, [(c.command, c.description) for c in commands]))

    async def get_my_description(self, language_code=None):
        return SimpleNamespace(description="")

    async def get_my_short_description(self, language_code=None):
        return SimpleNamespace(short_description="")

    async def set_my_description(self, description=None, language_code=None):
        self.profile[("d", language_code)] = description

    async def set_my_short_description(self, short_description=None, language_code=None):
        self.profile[("s", language_code)] = short_description


async def _register(operator_ids=("111",)):
    from bot.skills.telegram_handler import TelegramHandler
    h = TelegramHandler.__new__(TelegramHandler)
    h._operator_chat_ids = lambda: list(operator_ids)
    bot = _Bot()
    await h._register_command_menu(SimpleNamespace(bot=bot))
    return bot


def _menu(bot, scope, chat_id=None, lang=None):
    hits = [m for s, c, lc, m in bot.menus if s == scope and c == chat_id and lc == lang]
    assert len(hits) == 1, (scope, chat_id, lang, len(hits))
    return hits[0]


@pytest.mark.asyncio
async def test_startup_registers_the_owners_menu_and_about_text_while_on_sale(on_sale):
    bot = await _register()
    assert _menu(bot, "BotCommandScopeDefault") == OWNER_MENU
    operator = _menu(bot, "BotCommandScopeChat", 111)
    assert operator[:len(OWNER_MENU)] == OWNER_MENU
    assert operator == command_menu.admin_commands(stars_offer())
    assert bot.profile[("d", None)] == OWNER_DESCRIPTION
    assert bot.profile[("s", None)] == OWNER_SHORT
    fr = dict(_menu(bot, "BotCommandScopeDefault", lang="fr"))
    assert list(fr) == [n for n, _ in OWNER_MENU] and fr["upgrade"] != dict(OWNER_MENU)["upgrade"]


@pytest.mark.asyncio
async def test_startup_names_no_plans_anywhere_while_nothing_is_on_sale(monkeypatch):
    monkeypatch.setenv("STARS_PAYMENTS_ENABLED", "false")
    bot = await _register()
    assert [n for n, _ in _menu(bot, "BotCommandScopeDefault")] == [n for n, _ in OWNER_MENU]
    assert not PLANS_WORDS.search(dict(_menu(bot, "BotCommandScopeDefault"))["upgrade"])
    assert not any(PLANS_WORDS.search(text) for text in bot.profile.values())
    assert set(bot.profile) == {(k, None if c == "en" else c)
                                for c in SUPPORTED_LANGS for k in ("d", "s")}
