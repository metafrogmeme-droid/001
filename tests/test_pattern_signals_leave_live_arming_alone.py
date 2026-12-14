"""Pattern signals leave live arming exactly as it was.

The feature changes no live flag, no LIVE_ADMIN_ONLY, no ADMIN_V21_TRADE_*,
no eligibility record, no mainnet guard and no deploy script, and its code
reads none of them. Two holds, each shown to catch what it looks for:

1. DRIVEN. Every door into the feature runs under a recording ``os.environ``:
   the flag, /chartpatterns (flag off and on, admin and not, each argument,
   the trade refusal, the alert choice and its button), the alert pass and
   the two bridge routes. Every variable bot code asks for is one of a short
   named list, the feature's own flag among them, and bot code writes no
   variable at all. A planted read of LIVE_ADMIN_ONLY, compiled as if it sat
   in ``bot/patterns``, is recorded and refused.
2. READ. The feature's Python, comments and docstrings stripped, names no
   live switch, arming door or signing key.

The website's side of the same claim is ``app/test/pattern_signals.test.js``
("the website code names no live switch …").
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.source_scan import code_only

ROOT = Path(__file__).resolve().parents[1]
BOT = ROOT / "bot"
FIXTURES = ROOT / "tests" / "fixtures" / "patterns"

#: Every environment variable bot code may ask for while the feature runs,
#: with the reason. Nothing else; in particular no live switch.
ALLOWED_ENV = {
    "PATTERN_SIGNALS_ENABLED": "the feature's own flag (bot/patterns/flag.py), off unless 1 or true",
    "RUNECLAW_STATE_DIR": "where data/patterns/ lives (bot/utils/paths.py::state_path)",
    "WEBSITE_URL": "the 'Open on the web' link (bot/utils/site_url.py)",
    "PUBLIC_ORIGIN": "the same link's second spelling (bot/utils/site_url.py)",
    "APP_BASE_URL": "the same link's third spelling (bot/utils/site_url.py)",
}

#: The live switches and arming doors, by name. A read of any of these is the
#: failure this file exists for; they are set here so a read would see a value.
LIVE_SWITCHES = ("LIVE_ADMIN_ONLY", "ADMIN_V21_TRADE_ENABLED", "ADMIN_V21_TRADE_LIVE",
                 "AUTO_CONFIRM_LIVE_ENABLED", "WEB3_LIVE_EXEC_ALLOW_MAINNET", "ETH_PRIVATE_KEY",
                 "HYPERLIQUID_PRIVATE_KEY", "HYPERLIQUID_TESTNET")


class RecordingEnviron(dict):
    """``os.environ`` that remembers who asked for what.

    Each read and write is recorded with the first calling file outside the
    ``os`` module, so a read by asyncio or pytest is not charged to the bot.
    Iterating, copying or listing it is recorded as a read of ``*``.
    """

    def __init__(self, base):
        super().__init__(base)
        self.asked: list[tuple[str, str]] = []
        self.written: list[tuple[str, str]] = []

    @staticmethod
    def _caller() -> str:
        f = sys._getframe(2)
        while f is not None and (f.f_code.co_filename.endswith(("os.py", "<frozen os>"))
                                 or f.f_code.co_filename == __file__):
            f = f.f_back
        return f.f_code.co_filename if f is not None else "?"

    def _read(self, key):
        self.asked.append((str(key), self._caller()))

    def _write(self, key):
        self.written.append((str(key), self._caller()))

    def __getitem__(self, key):
        self._read(key)
        return super().__getitem__(key)

    def get(self, key, default=None):
        self._read(key)
        return super().get(key, default)

    def __contains__(self, key):
        self._read(key)
        return super().__contains__(key)

    def __iter__(self):
        self._read("*")
        return super().__iter__()

    def keys(self):
        self._read("*")
        return super().keys()

    def items(self):
        self._read("*")
        return super().items()

    def values(self):
        self._read("*")
        return super().values()

    def copy(self):
        self._read("*")
        return dict(super().items())

    def __setitem__(self, key, value):
        self._write(key)
        super().__setitem__(key, value)

    def __delitem__(self, key):
        self._write(key)
        super().__delitem__(key)

    def pop(self, key, *default):
        self._write(key)
        return super().pop(key, *default)

    def setdefault(self, key, default=None):
        self._write(key)
        return super().setdefault(key, default)

    def update(self, *a, **k):
        self._write("*")
        super().update(*a, **k)

    def clear(self):
        self._write("*")
        super().clear()

    def quietly(self, key, value):
        """Set or unset a variable for the test, unrecorded."""
        if value is None:
            super().pop(key, None)
        else:
            super().__setitem__(key, value)

    def by_bot(self, rows):
        return sorted({k for k, f in rows if Path(f).resolve().is_relative_to(BOT)})


def _doc():
    return json.loads((FIXTURES / "signals.valid.json").read_text(encoding="utf-8"))


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A store holding the fixture feed and results, and a recording environ
    in which every live switch is set, so a read of one would find a value."""
    d = tmp_path / "patterns"
    d.mkdir()
    (d / "signals.json").write_text(json.dumps(_doc()))
    (d / "results.json").write_text((FIXTURES / "results.valid.json").read_text(encoding="utf-8"))
    rec = RecordingEnviron(os.environ)
    rec.quietly("RUNECLAW_STATE_DIR", str(tmp_path))
    rec.quietly("PATTERN_SIGNALS_ENABLED", None)
    for name in LIVE_SWITCHES:
        rec.quietly(name, "1")
    gen = _doc()["generated_at"]
    monkeypatch.setattr("bot.patterns.feed._now_ms", lambda: gen + 60_000)
    monkeypatch.setattr(os, "environ", rec)
    return rec


class _Host:
    def __init__(self, admin: bool) -> None:
        self.admin = admin
        self.sent: list = []
        self.photos: list = []

    def _is_admin(self, update) -> bool:
        return self.admin

    def _lang(self, update) -> str:
        return "en"

    async def _guard(self, update, command, ctx=None) -> bool:
        return True

    async def _send(self, update, text, reply_markup=None, edit=False) -> None:
        self.sent.append(text)

    async def _send_photo(self, update, png, caption, reply_markup=None) -> bool:
        self.photos.append(caption)
        return True


def _host(admin: bool):
    from bot.skills.pattern_commands import PatternCommands

    class Host(_Host, PatternCommands):
        pass

    return Host(admin)


def _update(text: str = "/chartpatterns"):
    return SimpleNamespace(message=SimpleNamespace(text=text), effective_chat=SimpleNamespace(id=4242),
                           effective_user=SimpleNamespace(id=4242), callback_query=None)


def _drive_everything(rec: RecordingEnviron) -> dict:
    """Every door into the feature, flag off then on. Returns what it saw, so
    the test can tell a drive that reached the cards from one that did not."""
    from bot.api import patterns as bridge
    from bot.patterns import alerts, flag, intent
    from bot.skills.pattern_commands import run_pattern_alerts  # noqa: F401  (import is a door too)

    seen = {"photos": 0, "texts": [], "captions": [], "alerts": 0, "bridge": [], "payloads": []}
    symbol = _doc()["signals"][0]["symbol"].split("/")[0]
    for value in (None, "1"):
        rec.quietly("PATTERN_SIGNALS_ENABLED", value)
        flag.flag_on()
        for admin in (False, True):
            host = _host(admin)
            for args in ([], ["all"], [symbol], ["trade"], ["alerts"], ["alerts", "on"], ["help"]):
                asyncio.run(host._cmd_chartpatterns(_update(), SimpleNamespace(args=list(args))))
            asyncio.run(host._pattern_alerts_tap(_update(), "off"))
            seen["photos"] += len(host.photos)
            seen["captions"] += host.photos
            seen["texts"] += host.sent
        intent.asks_to_trade_a_pattern("copy the bull flag signal")
        alerts.set_alerts("4242", True, now_ms=_doc()["generated_at"])

        async def send(chat_id, card):
            from bot.skills.pattern_commands import caption_html

            seen["alerts"] += 1
            seen["captions"].append(caption_html(card))
            return True

        asyncio.run(alerts.alert_pass(send, now_ms=_doc()["generated_at"] + 60_000))
        for route in (bridge.patterns_feed, bridge.patterns_scoreboard):
            resp = asyncio.run(route())
            payload = json.loads(resp.body) if hasattr(resp, "body") else resp
            seen["bridge"].append(payload["state"])
            seen["payloads"].append(payload)
    return seen


# ── 1. driven ────────────────────────────────────────────────────────────────

def test_driving_every_door_reads_only_the_named_variables_and_writes_none(env):
    seen = _drive_everything(env)
    # The drive reached the cards, the alerts and the bridge: a drive that
    # stopped at "not on yet" would read almost nothing and prove nothing.
    assert seen["photos"] > 0 and seen["alerts"] > 0
    assert "ok" in seen["bridge"]
    assert "Blocked by your rule: pattern signals are paper only." in seen["texts"]

    asked = env.by_bot(env.asked)
    assert set(asked) <= set(ALLOWED_ENV), sorted(set(asked) - set(ALLOWED_ENV))
    assert not set(asked) & set(LIVE_SWITCHES)
    assert "*" not in asked, "bot code listed the whole environment"
    # The recorder works: the feature's own flag and store were asked for.
    assert {"PATTERN_SIGNALS_ENABLED", "RUNECLAW_STATE_DIR"} <= set(asked)
    assert env.by_bot(env.written) == []


def test_the_live_switches_hold_the_values_they_had(env):
    before = {k: dict.get(env, k) for k in LIVE_SWITCHES}
    _drive_everything(env)
    assert {k: dict.get(env, k) for k in LIVE_SWITCHES} == before


def _planted(rec: RecordingEnviron, src: str) -> None:
    """Run ``src`` as if it were a line of ``bot/patterns``."""
    exec(compile(src, str(BOT / "patterns" / "planted.py"), "exec"), {"os": os})


def test_a_planted_read_of_a_live_switch_is_recorded(env):
    _planted(env, "os.getenv('LIVE_ADMIN_ONLY')\nos.environ.get('ADMIN_V21_TRADE_LIVE')\n"
                  "'AUTO_CONFIRM_LIVE_ENABLED' in os.environ\n")
    asked = env.by_bot(env.asked)
    assert {"LIVE_ADMIN_ONLY", "ADMIN_V21_TRADE_LIVE", "AUTO_CONFIRM_LIVE_ENABLED"} <= set(asked)
    assert not set(asked) <= set(ALLOWED_ENV)


def test_a_planted_write_and_a_planted_listing_are_recorded(env):
    _planted(env, "os.environ['LIVE_ADMIN_ONLY'] = '0'\nlist(os.environ)\n")
    assert env.by_bot(env.written) == ["LIVE_ADMIN_ONLY"]
    assert "*" in env.by_bot(env.asked)


def test_a_read_from_outside_bot_is_not_charged_to_the_feature(env):
    exec(compile("os.getenv('LIVE_ADMIN_ONLY')\n", str(ROOT / "scripts" / "elsewhere.py"), "exec"),
         {"os": os})
    assert env.by_bot(env.asked) == []


# ── 2. read ──────────────────────────────────────────────────────────────────

def _feature_files() -> list[Path]:
    return (sorted((BOT / "patterns").glob("*.py"))
            + [BOT / "formatters" / "pattern_card.py", BOT / "skills" / "pattern_commands.py",
               BOT / "api" / "patterns.py"])


LIVE_NAMES = re.compile(
    r"LIVE_ADMIN_ONLY|ADMIN_V21|AUTO_CONFIRM|WEB3_LIVE|LIVE_EXEC|ALLOW_MAINNET|mainnet_guard|"
    r"admin_bitget_live_refusal|live_eligibility|eligibility|PRIVATE_KEY|HYPERLIQUID|live_executor|"
    r"confirm_trade|v21_trade|anchor_roots|deploy\.sh|verify_deploy", re.IGNORECASE)
#: `bot.config.RUNTIME` (live mode, the auto-confirm threshold), by its own
#: spelling: case-sensitive and whole-word, so `RuntimeError` is not it.
RUNTIME = re.compile(r"\bRUNTIME\b")


def _live_names(src: str) -> list[str]:
    code = code_only(src)
    return [m.group(0) for m in LIVE_NAMES.finditer(code)] + [m.group(0) for m in RUNTIME.finditer(code)]


@pytest.mark.parametrize("path", _feature_files(), ids=lambda p: str(p.relative_to(ROOT)))
def test_the_feature_code_names_no_live_switch(path):
    assert path.is_file(), path
    assert _live_names(path.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize("plant,hit", [
    ("import os\nos.getenv('LIVE_ADMIN_ONLY')\n", "LIVE_ADMIN_ONLY"),
    ("FLAGS = ('ADMIN_V21_TRADE_ENABLED',)\n", "ADMIN_V21"),
    ("from bot.web.mainnet_guard import admin_bitget_live_refusal\n", "mainnet_guard"),
    ("from bot.core import live_eligibility\n", "live_eligibility"),
    ("from bot.config import RUNTIME\n", "RUNTIME"),
    ("import subprocess\nsubprocess.run(['scripts/anchor_roots.sh'])\n", "anchor_roots"),
])
def test_the_name_scan_catches_a_planted_violation(plant, hit):
    assert hit in _live_names(plant)


def test_the_name_scan_reads_code_not_prose():
    assert _live_names('"""Never reads LIVE_ADMIN_ONLY."""\n# nor RUNTIME\nraise RuntimeError("x")\n') == []
