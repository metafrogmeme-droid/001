"""`/signals settings`: a linked member's per-source Telegram switches.

No new top-level command: ``/signals`` keeps its card and gains one line
naming ``/signals settings``. The settings card reads the member's switches
from the website (``website_sync.fetch_member_signal_prefs``) and flips one
Telegram switch per tap (``sigp:<source>:<0|1>``, gated like ``/signals``).
Email is never switched here: it needs the website session and the double
opt-in, and the card says where.

Driven with the real ``PortfolioCommands`` methods bound to a small host and
the website calls replaced; every refusal beside the success it guards.
"""
from __future__ import annotations

import asyncio
import types

import pytest

from bot.skills.portfolio_commands import PortfolioCommands
from bot.utils import website_sync as ws
from bot.utils.website_sync import SyncAnswer

TG = "424242"

LINKED = {
    "linked": True,
    "sources": [
        {"id": "v21", "label": "v2.1 flips", "paper": False, "telegram": True, "email": False},
        {"id": "engine", "label": "Engine signals", "paper": False, "telegram": False, "email": True},
    ],
    "email": {"state": "waiting"},
}


class Host:
    """The methods under test, bound for real; only the transport is a stand-in."""

    def __init__(self, tg=TG, prefs=None):
        self.sent: list = []
        self.tg = tg
        self.signal_prefs = prefs
        for name in ("_cmd_signals", "_signal_settings", "_signal_settings_tap"):
            fn = getattr(PortfolioCommands, name)
            fn = getattr(fn, "__wrapped__", fn)
            setattr(self, name, types.MethodType(fn, self))

    def _get_tg_id(self, update):
        return self.tg

    async def _send(self, update, text, reply_markup=None, edit=False):
        self.sent.append({"text": text, "markup": reply_markup, "edit": edit})


def _buttons(markup):
    if markup is None:
        return []
    return [b for row in markup.inline_keyboard for b in row]


def _callbacks(markup):
    return [b.callback_data for b in _buttons(markup) if b.callback_data]


@pytest.fixture
def website(monkeypatch):
    calls = {"get": [], "post": []}
    state = {"get": LINKED, "post": SyncAnswer(200, {"source": {"id": "engine", "telegram": True, "email": True}})}

    def fetch(tg):
        calls["get"].append(tg)
        r = state["get"]
        if isinstance(r, BaseException):
            raise r
        return r

    def post(tg, source, telegram):
        calls["post"].append((tg, source, telegram))
        return state["post"]

    monkeypatch.setattr(ws, "fetch_member_signal_prefs", fetch)
    monkeypatch.setattr(ws, "set_member_signal_pref", post)
    return types.SimpleNamespace(calls=calls, state=state)


def test_bare_signals_is_the_card_and_one_line_naming_settings(monkeypatch):
    from bot.core import signal_outcomes
    from bot.formatters import signal_history_card
    from bot.skills.signal_settings import FOOTER
    monkeypatch.setattr(signal_outcomes, "ledger_summary", lambda: None)
    h = Host()
    h.users = None
    asyncio.run(h._cmd_signals(object(), object()))
    assert len(h.sent) == 1
    card = signal_history_card.render(None, per_pair=True, note="")
    assert h.sent[0]["text"] == f"{card}\n\n{FOOTER}"
    assert "/signals settings" in FOOTER and FOOTER.count("\n") == 0


def test_settings_shows_each_source_and_offers_the_change(website):
    h = Host()
    asyncio.run(h._cmd_signals(object(), types.SimpleNamespace(args=["settings"])))
    assert website.calls["get"] == [TG]
    out = h.sent[-1]
    assert "v2.1 flips" in out["text"] and "Engine signals" in out["text"]
    assert out["text"].count("Telegram: on") == 1 and out["text"].count("Telegram: off") == 1
    assert "confirm" in out["text"].lower(), "the waiting opt-in is not said"
    # A tap offers the opposite of what is set, for that source only.
    assert sorted(_callbacks(out["markup"])) == ["sigp:engine:1", "sigp:v21:0"]
    # And the email switch is a link to the website, never a callback.
    urls = [b.url for b in _buttons(out["markup"]) if b.url]
    assert urls and all("/dashboard" in u for u in urls)


def test_an_unlinked_chat_is_told_to_link_and_offered_no_switch(website):
    website.state["get"] = {"linked": False}
    h = Host()
    asyncio.run(h._signal_settings(object()))
    out = h.sent[-1]
    assert "/link" in out["text"]
    assert _callbacks(out["markup"]) == []
    assert website.calls["post"] == []


def test_an_unreadable_website_is_said_and_nothing_changes(website):
    website.state["get"] = ws.SignalPrefsUnreadable("TimeoutError")
    h = Host()
    asyncio.run(h._signal_settings(object()))
    out = h.sent[-1]
    assert "could not be read" in out["text"]
    assert _callbacks(out["markup"]) == []
    assert "Telegram: on" not in out["text"], "an unreadable read painted the defaults"


def test_a_tap_flips_the_tappers_own_switch_and_redraws(website):
    from bot.core.signal_prefs import SignalPrefs
    prefs = SignalPrefs(lambda: {"engine": [TG], "v21": []})
    prefs.refresh()
    h = Host(prefs=prefs)
    asyncio.run(h._signal_settings_tap(object(), "sigp:engine:1"))
    assert website.calls["post"] == [(TG, "engine", True)]
    assert prefs.off_for("engine") == frozenset(), "the switch the website took does not hold here"
    assert h.sent[-1]["edit"] is True
    assert website.calls["get"] == [TG], "the card was not redrawn from the website"


@pytest.mark.parametrize("data", ["sigp:nope:0", "sigp:engine:2", "sigp:engine", "sigp:", "sigp:engine:1:x"])
def test_a_tap_that_is_not_a_switch_posts_nothing(website, data):
    h = Host()
    asyncio.run(h._signal_settings_tap(object(), data))
    assert website.calls["post"] == []


@pytest.mark.parametrize("answer,said", [
    (SyncAnswer(404, None), "/link"),
    (SyncAnswer(503, None), "could not be saved"),
    (SyncAnswer(None, fault="TimeoutError"), "could not be saved"),
])
def test_a_refused_or_lost_tap_says_so_and_changes_nothing_here(website, answer, said):
    from bot.core.signal_prefs import SignalPrefs
    prefs = SignalPrefs(lambda: {"engine": [TG], "v21": []})
    prefs.refresh()
    website.state["post"] = answer
    h = Host(prefs=prefs)
    asyncio.run(h._signal_settings_tap(object(), "sigp:engine:1"))
    assert said in h.sent[-1]["text"]
    assert prefs.off_for("engine") == frozenset({TG}), "a refused switch was applied"


def test_the_button_is_gated_like_the_command():
    from bot.nlp.button_actions import BUTTON_ACTIONS, CALLBACK_PERMISSION, required_permission
    assert "sigp:" in BUTTON_ACTIONS
    assert CALLBACK_PERMISSION["sigp:"] == "scan"
    assert required_permission("sigp:engine:0") == "scan"


def test_no_new_top_level_command():
    import inspect

    from bot.skills import telegram_handler
    src = inspect.getsource(telegram_handler)
    assert "signalsettings" not in src.lower() and "signal_settings\"" not in src
