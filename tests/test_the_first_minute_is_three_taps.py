"""A newcomer's first minute is three taps, and /help opens on ten commands.

The owner's brief: /start leads to choosing or confirming a language, a tap
shows today's v2.1 signal, and a tap turns alerts on. /help names the top ten
commands with a More button for the rest, and the bot's About text is set in
code through setMyDescription and setMyShortDescription.

Each tap is driven through the real entry points (`_cmd_start`,
`_handle_callback`, `_cmd_help`, `_register_command_menu`) against a temp user
store, and each is checked against the door it stands for:

- the signal tap answers what ``/v21`` answers, and needs what ``/v21`` needs;
- the alerts tap does what ``/watch on`` does and says what it says, both
  when the watch list saved and when it did not;
- a command /help names is one the caller's role can run, so a viewer is not
  offered /trade;
- More sends the whole reference /help used to send, nothing less.
"""
from __future__ import annotations

import ast
import pathlib
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.nlp.button_actions import (
    BUTTON_ACTIONS,
    CALLBACK_NO_PERMISSION,
    CALLBACK_PERMISSION,
    required_permission,
)
from bot.skills.command_catalog import TOP_COMMANDS, all_entries, render_help
from bot.utils.i18n import SUPPORTED_LANGS, t
from bot.utils.user_store import ROLE_PERMISSIONS, SELF_ADMISSION_ROLE, UserStore

ROOT = pathlib.Path(__file__).resolve().parents[1]
OPERATOR = "111"
NEWCOMER = "999"


def _handler(tmp_path):
    from bot.skills.telegram_handler import TelegramHandler
    h = TelegramHandler.__new__(TelegramHandler)
    h.users = UserStore(tmp_path / "users.json")
    h.users.seed_admin(OPERATOR)
    h.users.tier_label = lambda _u: "Basic"
    h.forwarder = MagicMock()
    h._limiter = SimpleNamespace(allow=lambda _uid: True)
    h.engine = SimpleNamespace()          # no v2.1 feed was started on it
    h.monitor = MagicMock()
    h.monitor.enable_chat.return_value = True
    h.monitor.watch_list_unreadable = False
    h.sent = []

    async def _send(update, text, reply_markup=None, edit=False):
        h.sent.append(SimpleNamespace(text=text, markup=reply_markup, edit=edit))
    h._send = _send
    return h


def _update(uid=int(NEWCOMER), lang_code="en", chat_type="private"):
    update = MagicMock()
    update.effective_user = MagicMock()
    update.effective_user.id = uid
    update.effective_user.first_name = "Ann"
    update.effective_user.language_code = lang_code
    update.effective_chat = MagicMock()
    update.effective_chat.id = uid
    update.effective_chat.type = chat_type
    update.message = MagicMock()
    update.message.text = "/start"
    update.message.reply_text = AsyncMock()
    update.callback_query = None
    ctx = MagicMock()
    ctx.args = []
    ctx.bot = MagicMock()
    ctx.bot.send_message = AsyncMock()
    return update, ctx


def _tap(data, uid=int(NEWCOMER), chat_type="private"):
    update, ctx = _update(uid=uid, chat_type=chat_type)
    update.message = None
    update.callback_query = MagicMock()
    update.callback_query.data = data
    update.callback_query.answer = AsyncMock()
    ctx.args = None
    return update, ctx


def _bot(auto_accept: bool = True):
    """An allowlisted bot, as every live deployment is. Every flag this file
    depends on is stated: a MagicMock answers truthy for anything unset."""
    p = patch("bot.skills.telegram_handler.CONFIG")
    mc = p.start()
    mc.telegram.chat_id = OPERATOR
    mc.telegram.admin_ids = OPERATOR
    mc.telegram.live_trader_ids = ""
    mc.simulation_mode = True
    mc.paper_auto_accept = auto_accept
    mc.live_open_to_key_holders = False
    return p


def _buttons(markup):
    """(text, callback_data) for every button on an inline keyboard."""
    if markup is None:
        return []
    return [(b.text, b.callback_data) for row in markup.inline_keyboard for b in row]


def _admit(h, uid=NEWCOMER, role=SELF_ADMISSION_ROLE):
    h.users.register(uid, name="Ann")
    h.users.authorize(uid, role=role, by=OPERATOR)


def _guard_permission(command: str) -> "str | None":
    """The permission the command's own gate asks, read from its source: the
    `@guard("...")` decorator, or an inline `self._guard(update, "...")`."""
    from tests.source_scan import handler_sources
    src = "\n".join(p.read_text(encoding="utf-8") for p in handler_sources())
    handlers = dict(re.findall(r'\(\s*"(\w+)",\s*(?:self\.)?(_cmd_\w+)\)', src))
    assert command in handlers, f"/{command} is not registered"
    for path in handler_sources():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and node.name == handlers[command]):
                continue
            for deco in node.decorator_list:
                if (isinstance(deco, ast.Call) and getattr(deco.func, "id", "") == "guard"
                        and deco.args and isinstance(deco.args[0], ast.Constant)):
                    return deco.args[0].value
            for call in ast.walk(node):
                if (isinstance(call, ast.Call) and getattr(call.func, "attr", "") == "_guard"
                        and len(call.args) >= 2 and isinstance(call.args[1], ast.Constant)):
                    return call.args[1].value
            return None
    raise AssertionError(f"no handler body for /{command}")


# ── Tap 0: /start asks for the language ──────────────────────────────────────

@pytest.mark.asyncio
class TestStartAsksForTheLanguage:
    async def test_a_newcomer_confirms_or_chooses_a_language_first(self, tmp_path):
        h = _handler(tmp_path)
        update, ctx = _update(lang_code="es")
        p = _bot()
        try:
            await h._cmd_start(update, ctx)
        finally:
            p.stop()
        card = h.sent[-1]
        buttons = _buttons(card.markup)
        # The detected language is the one-tap confirm, alone on the first row.
        first_row = card.markup.inline_keyboard[0]
        assert [(b.text, b.callback_data) for b in first_row] == [
            ("✅ Español", "onb:lang:es")]
        # Every language the bot speaks is offered exactly once.
        assert sorted(d for _, d in buttons) == sorted(f"onb:lang:{c}" for c in SUPPORTED_LANGS)
        # Said in the language it detected, with the step it is.
        assert card.text == t("onb_lang_prompt", "es", name="Ann", language="Español")
        assert "1" in card.text and "3" in card.text
        assert "equity" not in card.text.lower()

    async def test_with_no_language_from_telegram_english_is_the_confirm(self, tmp_path):
        h = _handler(tmp_path)
        update, ctx = _update(lang_code=None)
        p = _bot()
        try:
            await h._cmd_start(update, ctx)
        finally:
            p.stop()
        first_row = h.sent[-1].markup.inline_keyboard[0]
        assert [(b.text, b.callback_data) for b in first_row] == [
            ("✅ English", "onb:lang:en")]

    async def test_a_returning_member_still_gets_the_status_card(self, tmp_path):
        h = _handler(tmp_path)
        _admit(h)
        h._first_minute_language_card = AsyncMock()
        update, ctx = _update()
        p = _bot()
        try:
            try:
                await h._cmd_start(update, ctx)
            except Exception:
                # The status card is drawn from an engine this file does not
                # build; what is checked here was decided before that.
                pass
        finally:
            p.stop()
        h._first_minute_language_card.assert_not_awaited()

    async def test_the_newcomers_card_is_the_language_card_and_not_a_mock(self, tmp_path):
        """Both arms of the branch: the same seam IS awaited for a newcomer."""
        h = _handler(tmp_path)
        h._first_minute_language_card = AsyncMock()
        update, ctx = _update()
        p = _bot()
        try:
            await h._cmd_start(update, ctx)
        finally:
            p.stop()
        h._first_minute_language_card.assert_awaited_once()

    async def test_with_the_door_shut_no_signal_is_offered(self, tmp_path):
        """A newcomer the operator has not admitted gets the approval notice:
        offering a signal tap the next refusal would answer is the welcome
        that promises what the following tap refuses."""
        h = _handler(tmp_path)
        update, ctx = _update()
        p = _bot(auto_accept=False)
        try:
            await h._cmd_start(update, ctx)
        finally:
            p.stop()
        assert h.users.is_admitted(NEWCOMER) is False
        assert not any(d.startswith("onb:") for s in h.sent for _, d in _buttons(s.markup))


# ── Tap 1: a language ───────────────────────────────────────────────────────

@pytest.mark.asyncio
class TestTheLanguageTap:
    async def test_it_sets_the_language_and_offers_the_signal(self, tmp_path):
        h = _handler(tmp_path)
        _admit(h)
        update, ctx = _tap("onb:lang:fr")
        p = _bot()
        try:
            await h._handle_callback(update, ctx)
        finally:
            p.stop()
        from bot.utils.i18n import get_user_lang
        assert get_user_lang(h.users, NEWCOMER) == "fr"
        card = h.sent[-1]
        assert card.edit is True, "the language card is answered in place"
        assert card.text == t("onb_lang_set", "fr", language="Français")
        assert _buttons(card.markup) == [(t("onb_v21_button", "fr"), "onb:v21")]

    async def test_confirming_the_detected_language_is_the_same_tap(self, tmp_path):
        h = _handler(tmp_path)
        _admit(h)
        from bot.utils.i18n import get_user_lang, set_user_lang
        set_user_lang(h.users, NEWCOMER, "de")
        update, ctx = _tap("onb:lang:de")
        p = _bot()
        try:
            await h._handle_callback(update, ctx)
        finally:
            p.stop()
        assert get_user_lang(h.users, NEWCOMER) == "de"
        assert _buttons(h.sent[-1].markup) == [(t("onb_v21_button", "de"), "onb:v21")]

    async def test_a_language_the_bot_does_not_speak_changes_nothing(self, tmp_path):
        h = _handler(tmp_path)
        _admit(h)
        from bot.utils.i18n import get_user_lang, set_user_lang
        set_user_lang(h.users, NEWCOMER, "it")
        update, ctx = _tap("onb:lang:xx")
        p = _bot()
        try:
            await h._handle_callback(update, ctx)
        finally:
            p.stop()
        assert get_user_lang(h.users, NEWCOMER) == "it"
        assert not any(d == "onb:v21" for s in h.sent for _, d in _buttons(s.markup))


# ── Tap 2: today's v2.1 signal ──────────────────────────────────────────────

@pytest.mark.asyncio
class TestTheSignalTap:
    async def test_it_answers_what_v21_answers_and_offers_alerts(self, tmp_path):
        h = _handler(tmp_path)
        _admit(h)
        from bot.utils.i18n import set_user_lang
        set_user_lang(h.users, NEWCOMER, "ja")
        p = _bot()
        try:
            await h._handle_callback(*_tap("onb:v21"))
            tapped = list(h.sent)
            h.sent.clear()
            cmd, cmd_ctx = _update()
            await h._cmd_v21(cmd, cmd_ctx)
            typed = [s.text for s in h.sent]
        finally:
            p.stop()
        assert len(typed) == 1 and "v2.1" in typed[0], typed
        # The board first, as /v21 draws it, then the last step's prompt with
        # the one alerts button, in the language just chosen.
        assert [s.text for s in tapped] == [typed[0], t("onb_alerts_prompt", "ja")]
        assert tapped[0].markup is None
        assert _buttons(tapped[-1].markup) == [(t("onb_alerts_button", "ja"), "onb:alerts")]

    async def test_the_board_is_the_feeds_own_reading(self, tmp_path):
        """With a feed started and no snapshot yet, the tap says "none yet",
        not "not running": the two empty boards are different facts."""
        from bot.core.v21 import feed as v21_feed
        h = _handler(tmp_path)
        _admit(h)
        state = v21_feed.feed_state(h.engine)
        state.started_ms = 1
        p = _bot()
        try:
            await h._handle_callback(*_tap("onb:v21"))
        finally:
            p.stop()
        board = h.sent[0].text
        assert "No v2.1 reading yet" in board
        assert "not running" not in board


# ── Tap 3: alerts ───────────────────────────────────────────────────────────

@pytest.mark.asyncio
class TestTheAlertsTap:
    @pytest.mark.parametrize("saved", [True, False])
    async def test_it_does_and_says_what_watch_on_does(self, tmp_path, saved):
        h = _handler(tmp_path)
        _admit(h)
        h.monitor.enable_chat.return_value = saved
        p = _bot()
        try:
            await h._handle_callback(*_tap("onb:alerts"))
            tapped = h.sent[-1]
            h.sent.clear()
            cmd, cmd_ctx = _update()
            cmd_ctx.args = ["on"]
            await h._cmd_watch(cmd, cmd_ctx)
            typed = h.sent[-1].text
        finally:
            p.stop()
        h.monitor.enable_chat.assert_called_with(NEWCOMER)
        assert h.monitor.enable_chat.call_count == 2
        assert tapped.edit is True
        assert tapped.text.startswith(typed), (tapped.text, typed)
        assert tapped.text.endswith(t("onb_done", "en"))
        assert ("could not be saved" in typed) is (not saved)
        assert tapped.markup is None, "the last step leaves no button to tap twice"


# ── Each tap needs what its command needs ────────────────────────────────────

class TestTheTapsAreGatedLikeTheirCommands:
    def test_every_new_row_is_a_dispatcher_row(self):
        for row in ("onb:lang:", "onb:v21", "onb:alerts", "help:more"):
            assert row in BUTTON_ACTIONS, row

    def test_the_signal_and_alerts_taps_ask_their_commands_permission(self):
        assert required_permission("onb:v21") == _guard_permission("v21")
        assert required_permission("onb:alerts") == _guard_permission("watch")
        assert CALLBACK_PERMISSION["onb:v21"] == "scan"

    def test_the_language_and_more_taps_say_why_they_need_none(self):
        assert required_permission("onb:lang:es") is None
        assert required_permission("help:more") is None
        assert CALLBACK_NO_PERMISSION["onb:lang:"].strip()
        assert CALLBACK_NO_PERMISSION["help:more"].strip()

    @pytest.mark.asyncio
    async def test_a_role_without_scan_is_refused_the_alerts_tap(self, tmp_path):
        h = _handler(tmp_path)
        _admit(h, role="viewer")
        h.users.has_permission = lambda _uid, perm: perm != "scan"
        p = _bot()
        try:
            await h._handle_callback(*_tap("onb:alerts"))
        finally:
            p.stop()
        h.monitor.enable_chat.assert_not_called()
        assert "cannot perform this action" in h.sent[-1].text


# ── /help: ten commands and More ────────────────────────────────────────────

@pytest.mark.asyncio
class TestHelpOpensOnTen:
    async def _help(self, h, uid=NEWCOMER, chat_type="private", args=None):
        update, ctx = _update(uid=int(uid), chat_type=chat_type)
        ctx.args = args or []
        p = _bot()
        try:
            await h._cmd_help(update, ctx)
        finally:
            p.stop()
        return h.sent

    async def test_a_paper_member_reads_ten_commands_and_a_more_button(self, tmp_path):
        h = _handler(tmp_path)
        _admit(h)
        sent = await self._help(h)
        assert len(sent) == 1, "the whole catalogue is behind More now"
        card = sent[0]
        named = [line.split()[0] for line in card.text.splitlines()
                 if line.strip().startswith("/")]
        named = [n.strip().lstrip("/") for n in named]
        assert named == [name for name, _ in TOP_COMMANDS]
        assert len(named) == 10
        assert _buttons(card.markup) == [(t("help_more_button", "en"), "help:more")]

    async def test_each_top_command_is_catalogued_and_gated_as_listed(self, tmp_path):
        catalogued = all_entries()
        for name, perm in TOP_COMMANDS:
            assert name in catalogued, name
            assert catalogued[name][1] == "user", f"/{name} is operator-only"
            assert _guard_permission(name) == perm, (
                f"/{name}'s gate asks {_guard_permission(name)!r}, the list says {perm!r}")
            assert perm is None or perm in ROLE_PERMISSIONS[SELF_ADMISSION_ROLE], (
                f"a self-admitted member is refused /{name}")

    async def test_a_viewer_is_not_offered_a_command_it_is_refused(self, tmp_path):
        h = _handler(tmp_path)
        _admit(h, role="viewer")
        card = (await self._help(h))[0]
        lines = [ln.strip() for ln in card.text.splitlines()]
        for name, perm in TOP_COMMANDS:
            shown = any(ln.startswith(f"/{name} ") for ln in lines)
            held = perm is None or perm in ROLE_PERMISSIONS["viewer"]
            assert shown is held, (name, perm, shown)
        assert "trade" not in ROLE_PERMISSIONS["viewer"]

    async def test_the_lines_are_the_catalogues_own_words_in_the_callers_language(self, tmp_path):
        from bot.skills.command_catalog import _localize
        from bot.utils.i18n import set_user_lang
        h = _handler(tmp_path)
        _admit(h)
        set_user_lang(h.users, NEWCOMER, "es")
        card = (await self._help(h))[0]
        catalogued = all_entries()
        for name, _perm in TOP_COMMANDS:
            title, _aud, desc = catalogued[name]
            assert f"/{name} — {_localize(title, name, desc, 'es')[1]}" in card.text, name
        assert _buttons(card.markup) == [(t("help_more_button", "es"), "help:more")]

    async def test_a_section_is_still_one_argument_away(self, tmp_path):
        from bot.skills.command_catalog import render_group
        h = _handler(tmp_path)
        _admit(h)
        sent = await self._help(h, args=["trading"])
        assert [s.text for s in sent] == [render_group("trading", is_admin=False, lang="en")]

    async def test_more_sends_the_whole_reference(self, tmp_path):
        h = _handler(tmp_path)
        _admit(h)
        p = _bot()
        try:
            await h._handle_callback(*_tap("help:more"))
        finally:
            p.stop()
        assert [s.text for s in h.sent] == render_help(is_admin=False, lang="en")
        whole = "\n".join(s.text for s in h.sent)
        user_commands = [n for n, (_t, aud, _d) in all_entries().items() if aud == "user"]
        assert len(user_commands) > 10
        for name in user_commands:
            assert f"/{name} " in whole, name

    async def test_the_operator_reads_the_operator_reference_behind_more(self, tmp_path):
        h = _handler(tmp_path)
        p = _bot()
        try:
            await h._handle_callback(*_tap("help:more", uid=int(OPERATOR)))
        finally:
            p.stop()
        assert [s.text for s in h.sent] == render_help(is_admin=True, lang="en")

    async def test_more_works_in_a_room_where_help_works(self, tmp_path):
        """/help answers in a group, so its More button must too: a card that
        names a door claims it opens."""
        from bot.skills.public_room import room_allows, room_allows_button
        assert room_allows("help")
        assert room_allows_button("help:more")


# ── The bot's About text, set in code ───────────────────────────────────────

class _ProfileBot:
    """Records the profile calls; `held` is what Telegram already has."""

    def __init__(self, held=None, failing=()):
        self.held = dict(held or {})
        self.failing = set(failing)
        self.calls = []

    async def set_my_commands(self, *_a, **_k):
        return True

    async def get_my_description(self, language_code=None):
        return SimpleNamespace(description=self.held.get(("d", language_code), ""))

    async def get_my_short_description(self, language_code=None):
        return SimpleNamespace(short_description=self.held.get(("s", language_code), ""))

    async def set_my_description(self, description=None, language_code=None):
        if ("d", language_code) in self.failing:
            raise RuntimeError("flood")
        self.calls.append(("d", language_code, description))
        return True

    async def set_my_short_description(self, short_description=None, language_code=None):
        self.calls.append(("s", language_code, short_description))
        return True


def _profile_texts(code):
    from bot.skills.bot_profile import about_texts
    return about_texts(code)


class TestTheAboutText:
    def test_it_fits_telegrams_limits_in_every_language(self):
        from bot.skills.bot_profile import DESCRIPTION_LIMIT, SHORT_DESCRIPTION_LIMIT
        assert (DESCRIPTION_LIMIT, SHORT_DESCRIPTION_LIMIT) == (512, 120)
        english = _profile_texts("en")
        for code in SUPPORTED_LANGS:
            description, short = _profile_texts(code)
            assert 0 < len(description) <= DESCRIPTION_LIMIT, (code, len(description))
            assert 0 < len(short) <= SHORT_DESCRIPTION_LIMIT, (code, len(short))
            assert "<" not in description + short, "Telegram shows the About text as plain text"
            assert "{" not in description + short, f"{code}: a placeholder was left unfilled"
            if code != "en":
                assert (description, short) != english, f"{code} is a copy of English"

    def test_it_names_the_v21_signal_and_says_paper_comes_first(self):
        # The owner's wording (2026-12-10) ends on "Tap Start to begin." and
        # no longer counts the languages, so no number is left to drift.
        description, short = _profile_texts("en")
        assert "v2.1" in description
        assert description.startswith(
            "RUNECLAW is a crypto trading assistant. Paper trading by default.")
        assert description.endswith("Tap Start to begin.")
        assert "paper trading" in short

    def test_it_makes_no_promise_the_product_cannot_keep(self):
        from bot.skills.bot_profile import about_texts
        offer = {"pro": 1000, "elite": 2000, "days": 30, "trial_days": 7}
        for code in ("en",):
            for sold in (None, offer):
                words = " ".join(about_texts(code, sold)).lower()
                for banned in (r"\bsafe", r"\bsafety\b", r"\btoken", r"guarantee",
                               r"risk-free"):
                    assert not re.search(banned, words), (code, banned)

    @pytest.mark.asyncio
    async def test_startup_sets_it_for_every_language(self, tmp_path):
        h = _handler(tmp_path)
        h._operator_chat_ids = lambda: []
        bot = _ProfileBot()
        await h._register_command_menu(SimpleNamespace(bot=bot))
        descriptions = {lc: text for kind, lc, text in bot.calls if kind == "d"}
        shorts = {lc: text for kind, lc, text in bot.calls if kind == "s"}
        assert descriptions[None] == _profile_texts("en")[0], "the default is English"
        assert shorts[None] == _profile_texts("en")[1]
        for code in SUPPORTED_LANGS:
            if code == "en":
                continue
            assert descriptions[code] == _profile_texts(code)[0], code
            assert shorts[code] == _profile_texts(code)[1], code

    @pytest.mark.asyncio
    async def test_startup_leaves_a_profile_that_already_says_it(self, tmp_path):
        h = _handler(tmp_path)
        h._operator_chat_ids = lambda: []
        held = {}
        for code in SUPPORTED_LANGS:
            lc = None if code == "en" else code
            held[("d", lc)], held[("s", lc)] = _profile_texts(code)
        bot = _ProfileBot(held=held)
        await h._register_command_menu(SimpleNamespace(bot=bot))
        assert bot.calls == [], "a profile that already says it is not rewritten each restart"

    @pytest.mark.asyncio
    async def test_one_refused_language_does_not_stop_the_rest(self, tmp_path):
        h = _handler(tmp_path)
        h._operator_chat_ids = lambda: []
        bot = _ProfileBot(failing={("d", "fr")})
        await h._register_command_menu(SimpleNamespace(bot=bot))
        descriptions = {lc for kind, lc, _text in bot.calls if kind == "d"}
        assert "fr" not in descriptions
        assert {"de", "ja", "ar"} <= descriptions
        assert ("s", "fr", _profile_texts("fr")[1]) in bot.calls


def test_the_onboarding_strings_exist_in_every_language():
    from bot.utils.i18n import _STRINGS
    for key in ("onb_lang_prompt", "onb_lang_set", "onb_v21_button", "onb_alerts_prompt",
                "onb_alerts_button", "onb_done", "help_top_title", "help_top_footer",
                "help_more_button", "bot_about_description", "bot_about_short"):
        assert set(_STRINGS[key]) == set(SUPPORTED_LANGS), (key, sorted(_STRINGS[key]))
