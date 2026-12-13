"""/chartpatterns on Telegram: the flag, the admin preview, the cards, the buttons.

What each test proves:

* flag off: a non-admin gets exactly "Pattern signals are not on yet" and the
  store is never read; an admin gets the cards under "Admin preview. Not
  public.";
* flag on: everyone gets cards, no banner;
* the default is the three newest open signals, a symbol filters, ``all``
  lists up to ten lines;
* an absent feed says "no signals yet", a stale one "feed stale" and draws
  no card, an invalid one names the rule; the scoreboard line follows;
* a photo that cannot be sent becomes the plain-text card;
* the only buttons are "Alerts: on/off" and "Open on the web";
* "/chartpatterns trade" (and every other trade word) is refused with the one
  sentence, flag on or off, admin or not;
* the alert choice is saved per chat, and the button does the same;
* the command is ``/chartpatterns``, registered once, and ``/patterns`` is
  still the operator's learning-store view it was before this slice.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from bot.patterns import alerts, view
from bot.patterns.flag import BANNER, NOT_ON

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "patterns"
REFUSAL = "Blocked by your rule: pattern signals are paper only."


def _doc():
    return json.loads((FIXTURES / "signals.valid.json").read_text())


GEN = _doc()["generated_at"]


class _Host:
    def __init__(self, admin: bool, photo_ok: bool = True) -> None:
        self.admin = admin
        self.photo_ok = photo_ok
        self.sent: list = []
        self.photos: list = []

    def _is_admin(self, update) -> bool:
        return self.admin

    def _lang(self, update) -> str:
        return "en"

    async def _guard(self, update, command, ctx=None) -> bool:
        self.guarded = command
        return True

    async def _send(self, update, text, reply_markup=None, edit=False) -> None:
        self.sent.append((text, reply_markup))

    async def _send_photo(self, update, png, caption, reply_markup=None) -> bool:
        self.photos.append((png, caption, reply_markup))
        return self.photo_ok


def _host(admin: bool, **kw):
    from bot.skills.pattern_commands import PatternCommands

    class Host(_Host, PatternCommands):
        pass

    return Host(admin, **kw)


def _update(chat_id: int = 4242):
    return SimpleNamespace(message=SimpleNamespace(text="/chartpatterns"), effective_chat=SimpleNamespace(id=chat_id),
                           effective_user=SimpleNamespace(id=chat_id), callback_query=None)


def _run(host, *args):
    ctx = SimpleNamespace(args=list(args))
    asyncio.run(host._cmd_chartpatterns(_update(), ctx))


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNECLAW_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("PATTERN_SIGNALS_ENABLED", raising=False)
    monkeypatch.setattr("bot.patterns.feed._now_ms", lambda: GEN + 60_000)
    d = tmp_path / "patterns"
    d.mkdir()
    (d / "signals.json").write_text(json.dumps(_doc()))
    return tmp_path


def _buttons(markup):
    if markup is None:
        return []
    return [b for row in markup.inline_keyboard for b in row]


def test_flag_off_a_non_admin_is_told_not_on_and_nothing_is_read(store, monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("the store was read")

    monkeypatch.setattr("bot.patterns.feed.read_store", boom)
    host = _host(False)
    _run(host)
    assert [t for t, _ in host.sent] == [NOT_ON]
    assert NOT_ON == "Pattern signals are not on yet"
    assert host.photos == []
    assert host.guarded == "scan"


@pytest.mark.parametrize("value", ["", "0", "false", "yes", "on", "enabled", "TRUE "])
def test_only_1_or_true_turns_it_on(store, monkeypatch, value):
    monkeypatch.setenv("PATTERN_SIGNALS_ENABLED", value)
    host = _host(False)
    _run(host)
    on = value.strip().lower() in ("1", "true")
    if on:
        assert host.photos
    else:
        assert [t for t, _ in host.sent] == [NOT_ON]


def test_flag_off_an_admin_sees_the_preview(store):
    host = _host(True)
    _run(host)
    assert len(host.photos) == 3
    for _png, caption, _m in host.photos:
        assert caption.startswith(BANNER)
    assert BANNER == "Admin preview. Not public."
    assert host.sent[-1][0].startswith(BANNER)


def test_flag_on_everyone_sees_the_cards_without_a_banner(store, monkeypatch):
    monkeypatch.setenv("PATTERN_SIGNALS_ENABLED", "1")
    host = _host(False)
    _run(host)
    assert len(host.photos) == 3
    assert all(not c.startswith(BANNER) for _p, c, _m in host.photos)
    assert all(p[:8] == b"\x89PNG\r\n\x1a\n" for p, _c, _m in host.photos)
    # Newest first, open only: the closed 1d double bottom is not shown.
    captions = [c for _p, c, _m in host.photos]
    assert "Bull Flag" in captions[0] and "Head &amp; Shoulders" in captions[1]
    assert not any("Double Bottom" in c for c in captions)
    assert host.sent[-1][0] == "Paper scoreboard: no results yet"


def test_a_symbol_filters_and_all_lists_lines(store, monkeypatch):
    monkeypatch.setenv("PATTERN_SIGNALS_ENABLED", "1")
    host = _host(False)
    _run(host, "ETH")
    assert len(host.photos) == 1 and "ETH/USDT" in host.photos[0][1]
    host = _host(False)
    _run(host, "all")
    assert host.photos == []
    text = host.sent[0][0]
    assert text.count("\n1. ") + text.startswith("1. ") >= 1
    assert "2. " in text and "3. " in text and "4. " not in text


def test_an_unknown_coin_says_none(store, monkeypatch):
    monkeypatch.setenv("PATTERN_SIGNALS_ENABLED", "1")
    host = _host(False)
    _run(host, "SOL")
    assert host.photos == []
    assert "No open pattern signals for SOL" in host.sent[0][0]


@pytest.mark.parametrize("state,needle", [
    ("absent", "no signals yet"),
    ("stale", "feed stale"),
    ("invalid", "refused by rule"),
])
def test_a_feed_that_is_not_ok_draws_no_card(store, monkeypatch, state, needle):
    monkeypatch.setenv("PATTERN_SIGNALS_ENABLED", "1")
    sig = store / "patterns" / "signals.json"
    if state == "absent":
        sig.unlink()
    elif state == "stale":
        monkeypatch.setattr("bot.patterns.feed._now_ms", lambda: GEN + 9 * 3600 * 1000 + 1)
    else:
        doc = _doc()
        doc["signals"][0]["leverage"] = 5
        sig.write_text(json.dumps(doc))
    host = _host(False)
    _run(host)
    assert host.photos == []
    text = host.sent[0][0]
    assert needle in text
    assert "Paper scoreboard: no results yet" in text
    assert "5" not in text.split("\n")[0] or state != "invalid"


def test_a_photo_that_cannot_be_sent_becomes_the_text_card(store, monkeypatch):
    monkeypatch.setenv("PATTERN_SIGNALS_ENABLED", "1")
    host = _host(False, photo_ok=False)
    _run(host)
    texts = [t for t, _ in host.sent]
    assert sum("PAPER SIGNAL — not a trade call" in t for t in texts) == 3
    assert any("Hit rate: pending paper replay" in t for t in texts)


def test_the_only_buttons_are_alerts_and_the_web(store, monkeypatch):
    monkeypatch.setenv("PATTERN_SIGNALS_ENABLED", "1")
    for args in ((), ("all",), ("alerts", "on"), ("alerts", "off")):
        host = _host(False)
        _run(host, *args)
        markups = [m for _p, _c, m in host.photos] + [m for _t, m in host.sent]
        buttons = [b for m in markups for b in _buttons(m)]
        assert buttons, args
        for b in buttons:
            assert b.text in ("Alerts: on", "Alerts: off", "Open on the web"), b.text
            if b.text == "Open on the web":
                assert b.url.endswith("/dashboard#patterns") and b.callback_data is None
            else:
                assert b.callback_data in ("patal:on", "patal:off")
            low = b.text.lower()
            for word in ("trade", "buy", "sell", "execute", "confirm", "copy", "follow", "order"):
                assert word not in low


@pytest.mark.parametrize("admin", [False, True])
@pytest.mark.parametrize("flag", ["", "1"])
@pytest.mark.parametrize("word", ["trade", "buy", "copy", "execute", "confirm", "TRADE"])
def test_trading_a_signal_is_refused_in_one_sentence(store, monkeypatch, admin, flag, word):
    monkeypatch.setenv("PATTERN_SIGNALS_ENABLED", flag)
    host = _host(admin)
    _run(host, word, "pat-20261213T1200Z-btc-flag")
    assert [t for t, _ in host.sent] == [REFUSAL]
    assert view.TRADE_REFUSAL == REFUSAL
    assert host.photos == []


def test_alerts_on_and_off_are_saved_for_this_chat(store, monkeypatch):
    monkeypatch.setenv("PATTERN_SIGNALS_ENABLED", "1")
    host = _host(False)
    _run(host, "alerts", "on")
    assert alerts.is_on("4242") is True
    assert "at most 5 a day" in host.sent[-1][0]
    _run(host, "alerts", "off")
    assert alerts.is_on("4242") is False
    _run(host, "alerts")
    assert "off in this chat" in host.sent[-1][0]


def test_alerts_saved_while_off_say_none_are_sent(store):
    host = _host(True)
    _run(host, "alerts", "on")
    assert host.sent[-1][0].startswith(BANNER)
    assert "None are sent while pattern signals are off" in host.sent[-1][0]


def test_the_button_sets_the_same_choice_and_respects_the_flag(store, monkeypatch):
    host = _host(False)
    asyncio.run(host._pattern_alerts_tap(_update(), "on"))
    assert [t for t, _ in host.sent] == [NOT_ON]
    assert alerts.is_on("4242") is False
    monkeypatch.setenv("PATTERN_SIGNALS_ENABLED", "1")
    asyncio.run(host._pattern_alerts_tap(_update(), "on"))
    assert alerts.is_on("4242") is True
    asyncio.run(host._pattern_alerts_tap(_update(), "off"))
    assert alerts.is_on("4242") is False


def test_help_says_paper_and_names_the_replay_finding(store, monkeypatch):
    monkeypatch.setenv("PATTERN_SIGNALS_ENABLED", "1")
    host = _host(False)
    _run(host, "help")
    text = host.sent[0][0]
    assert "paper" in text.lower()
    assert "#77" in text and "not a recommendation" in text


def test_free_text_asking_to_trade_a_signal_is_recognised():
    from bot.patterns.intent import asks_to_trade_a_pattern as asks
    for text in ("trade this pattern signal", "copy the bull flag signal",
                 "take the head & shoulders signal on ETH", "execute the pattern card",
                 "follow the ICT swing stack alert", "/chartpatterns trade BTC", "buy the pattern signal"):
        assert asks(text), text
    for text in ("buy SOL 71 sl 70 tp 76", "what is a bull flag", "show pattern signals",
                 "open the patterns tab", "trade BTC long", "", "patterns"):
        assert not asks(text), text


def test_the_alert_job_delivers_the_card_with_its_two_buttons(store, monkeypatch):
    monkeypatch.setenv("PATTERN_SIGNALS_ENABLED", "1")
    from bot.skills import pattern_commands

    alerts.set_alerts("77", True, now_ms=GEN)
    got = []

    async def deliver(chat_id, png, caption, markup):
        got.append((chat_id, png, caption, markup))
        return True

    async def one_pass():
        task = asyncio.create_task(pattern_commands.run_pattern_alerts(deliver))
        for _ in range(200):
            await asyncio.sleep(0.01)
            if got:
                break
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    monkeypatch.setattr("bot.patterns.alerts.feed._now_ms", lambda: GEN + 60_000)
    asyncio.run(one_pass())
    assert got and got[0][0] == "77"
    assert got[0][1][:8] == b"\x89PNG\r\n\x1a\n"
    assert "PAPER SIGNAL — not a trade call" in got[0][2]
    labels = [b.text for b in _buttons(got[0][3])]
    assert labels == ["Alerts: off", "Open on the web"]


def test_the_command_is_chartpatterns_and_patterns_is_left_as_it_was():
    import ast

    from bot.skills.pattern_commands import PatternCommands
    from bot.skills.scan_commands import ScanCommands
    src = (Path(__file__).resolve().parents[1] / "bot" / "skills" / "telegram_handler.py").read_text()
    tree = ast.parse(src)
    pairs = [(n.elts[0].value, n.elts[1].attr) for n in ast.walk(tree)
             if isinstance(n, ast.Tuple) and len(n.elts) == 2 and isinstance(n.elts[0], ast.Constant)
             and isinstance(n.elts[0].value, str) and isinstance(n.elts[1], ast.Attribute)
             and n.elts[1].attr.startswith("_cmd_")]
    assert pairs.count(("chartpatterns", "_cmd_chartpatterns")) == 1
    assert ("patterns", "_cmd_patterns") in pairs
    assert not hasattr(PatternCommands, "_cmd_patterns")
    assert "_cmd_patterns" in ScanCommands.__dict__
