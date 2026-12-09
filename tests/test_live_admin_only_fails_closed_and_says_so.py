"""LIVE_ADMIN_ONLY fails closed, and every Telegram boot says what is in force.

`LIVE_ADMIN_ONLY` keeps live trading to admins (owner rule since 8 December
2026: ordinary users paper trade, admins may trade live). Its reader,
`config._env_bool("LIVE_ADMIN_ONLY", True)`, already read a missing key, an
empty value and a word it does not know as true. Nothing said so: a missing
key was silent, an empty one logged "(safe default)" at import, before
logging is set up, and no boot line named the value in force.

Now `main.run_telegram` logs one line with the effective value: INFO when the
key is an explicit true/false word, WARNING when it is missing, empty or not
a word the reader knows, saying it is treated as true. The explicit
false/0/no reading is unchanged. Driven through the real reader, the real
line builder and the real `runeclaw.system` logger.
"""
from __future__ import annotations

import ast
import inspect
import logging
import re
from types import SimpleNamespace

import pytest

from bot import config

KEY = "LIVE_ADMIN_ONLY"
NOT_A_WORD = ["ture", "off", '"false"', "disable", "nope", "2"]
MISSING_OR_UNREAD = [None, "", "   "] + NOT_A_WORD
#: The word the owner's wording rule forbids ("safety", another word, is not it).
SAFE = re.compile(r"\bsafe\b", re.IGNORECASE)


def _set(monkeypatch, raw):
    if raw is None:
        monkeypatch.delenv(KEY, raising=False)
    else:
        monkeypatch.setenv(KEY, raw)


class TestTheReader:
    @pytest.mark.parametrize("raw", MISSING_OR_UNREAD)
    def test_missing_empty_or_unknown_is_true(self, monkeypatch, raw):
        _set(monkeypatch, raw)
        assert config._env_bool(KEY, True) is True

    @pytest.mark.parametrize("raw", ["false", "0", "no", "FALSE", " No "])
    def test_an_explicit_false_is_still_false(self, monkeypatch, raw):
        _set(monkeypatch, raw)
        assert config._env_bool(KEY, True) is False

    @pytest.mark.parametrize("raw", ["true", "1", "yes", "TRUE"])
    def test_an_explicit_true_is_true(self, monkeypatch, raw):
        _set(monkeypatch, raw)
        assert config._env_bool(KEY, True) is True

    def test_the_empty_value_warning_says_true_and_never_safe(self, monkeypatch, caplog):
        _set(monkeypatch, "")
        with caplog.at_level(logging.WARNING, logger="bot.config"):
            assert config._env_bool(KEY, True) is True
        (rec,) = [r for r in caplog.records if KEY in r.getMessage()]
        assert "treating it as true" in rec.getMessage()
        assert not SAFE.search(rec.getMessage())


class TestTheStartupLine:
    @pytest.mark.parametrize("raw", MISSING_OR_UNREAD)
    def test_missing_or_unread_is_a_warning_that_says_true(self, raw):
        env = {} if raw is None else {KEY: raw}
        level, line = config.live_admin_only_startup(
            SimpleNamespace(live_admin_only=True), env)
        assert level == logging.WARNING, (raw, line)
        assert "LIVE_ADMIN_ONLY" in line and "treated as true" in line
        assert "effective value: true" in line
        assert not SAFE.search(line)

    def test_the_warning_names_which_of_the_three_it_was(self):
        def line(env):
            return config.live_admin_only_startup(SimpleNamespace(live_admin_only=True), env)[1]
        assert "is not set" in line({})
        assert "is set to an empty string" in line({KEY: ""})
        assert "is not a true/false word" in line({KEY: "ture"})

    def test_the_warning_never_echoes_the_value(self):
        _level, line = config.live_admin_only_startup(
            SimpleNamespace(live_admin_only=True), {KEY: "SOMETHING-ODD-1234"})
        assert "SOMETHING-ODD-1234" not in line

    @pytest.mark.parametrize("raw, effective", [("true", True), ("1", True),
                                                ("false", False), ("no", False)])
    def test_an_explicit_word_is_info_with_its_effective_value(self, raw, effective):
        level, line = config.live_admin_only_startup(
            SimpleNamespace(live_admin_only=effective), {KEY: raw})
        assert level == logging.INFO
        assert f"effective value: {'true' if effective else 'false'}" in line
        assert "treated as true" not in line

    def test_the_effective_value_is_the_one_the_engine_reads(self):
        # The engine asks `getattr(CONFIG, "live_admin_only", True)`: a config
        # without the field is on, and the line says so.
        level, line = config.live_admin_only_startup(SimpleNamespace(), {KEY: "false"})
        assert "effective value: true" in line
        _level, line = config.live_admin_only_startup(None, {KEY: "true"})
        assert f"effective value: {'true' if config.CONFIG.live_admin_only else 'false'}" in line


class TestTheBootSaysIt:
    def _records(self, monkeypatch, raw):
        from bot import main as boot
        _set(monkeypatch, raw)
        held: list[logging.LogRecord] = []

        class _Keep(logging.Handler):
            def emit(self, record):
                held.append(record)

        keep = _Keep(level=logging.DEBUG)
        log = logging.getLogger("runeclaw.system")
        old_level = log.level
        log.addHandler(keep)
        log.setLevel(logging.DEBUG)
        try:
            boot._log_live_admin_only()
        finally:
            log.removeHandler(keep)
            log.setLevel(old_level)
        return [r for r in held if KEY in r.getMessage()]

    def test_a_missing_key_is_one_warning_on_the_system_log(self, monkeypatch):
        (rec,) = self._records(monkeypatch, None)
        assert rec.levelno == logging.WARNING
        assert "treated as true" in rec.getMessage()
        assert getattr(rec, "result", None) == "LIVE_ADMIN_ONLY"

    def test_an_explicit_key_is_one_info_line(self, monkeypatch):
        (rec,) = self._records(monkeypatch, "true")
        assert rec.levelno == logging.INFO
        assert "effective value:" in rec.getMessage()

    def test_run_telegram_calls_it(self):
        """A scan, stated as one: `run_telegram` starts a polling bot and
        cannot run in a test. The claim is that it calls the line once."""
        from bot import main as boot
        tree = ast.parse(inspect.getsource(boot.run_telegram))
        calls = [n for n in ast.walk(tree)
                 if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                 and n.func.id == "_log_live_admin_only"]
        assert len(calls) == 1
