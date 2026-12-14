"""``V21_90M_VIEW_ENABLED``: off unless the value is ``1`` or ``true``.

Off in code, off in ``.env.example``. ``yes``, ``on``, ``0``, an empty value,
a value that is not text and an environment that cannot be read are all off:
unknown is off, unreadable is off.

Admins preview the view while the flag is off. The admin check is the one the
bot already has (``bot.admin_preview.telegram_admin``: the stored role, or
``ADMIN_TELEGRAM_IDS``); the flag is not added to ``bot/admin_preview.py``,
because the ``/v21trade`` door imports that module and a reader there would
make the door import the view (``tests/test_v21_90m_places_nothing.py``).
"""
from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import pytest

from bot.core.v21_90m.flag import FLAG, flag_on

REPO = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize("value", ["1", "true", "TRUE", " True ", "true\n"])
def test_on_only_for_1_or_true(value):
    assert flag_on({FLAG: value}) is True


@pytest.mark.parametrize("value", ["", "0", "false", "yes", "on", "enabled", "2", "truthy", " "])
def test_anything_else_is_off(value):
    assert flag_on({FLAG: value}) is False


def test_absent_is_off():
    assert flag_on({}) is False
    assert flag_on({"V21_90M_VIEW": "1", "v21_90m_view_enabled": "1"}) is False


def test_a_value_that_is_not_text_is_off():
    assert flag_on({FLAG: 1}) is False         # type: ignore[dict-item]
    assert flag_on({FLAG: b"1"}) is False      # type: ignore[dict-item]
    assert flag_on({FLAG: None}) is False      # type: ignore[dict-item]


class Unreadable(Mapping):
    def __getitem__(self, key):
        raise OSError("environment unreadable")

    def __iter__(self):
        raise OSError("environment unreadable")

    def __len__(self):
        return 0

    def get(self, key, default=None):
        raise OSError("environment unreadable")


def test_an_environment_that_cannot_be_read_is_off():
    assert flag_on(Unreadable()) is False


def test_the_process_environment_is_read_when_none_is_given(monkeypatch):
    monkeypatch.delenv(FLAG, raising=False)
    assert flag_on() is False
    monkeypatch.setenv(FLAG, "true")
    assert flag_on() is True
    monkeypatch.setenv(FLAG, "yes")
    assert flag_on() is False


def test_the_example_env_names_it_off_and_commented():
    lines = (REPO / ".env.example").read_text(encoding="utf-8").splitlines()
    mentions = [line for line in lines if FLAG in line]
    assert mentions, ".env.example does not name the flag"
    for line in mentions:
        assert line.lstrip().startswith("#"), f"not commented: {line!r}"
    assert any(line.replace(" ", "") == f"#{FLAG}=false" for line in mentions)


def test_no_compose_or_deploy_file_turns_it_on():
    """A file that sets it at all must set it off; most should not name it."""
    names = ("docker-compose*.yml", "docker-compose*.yaml", "compose*.yml", "*.service",
             "launch_all.sh.template", "*.env.example")
    for pattern in names:
        for path in REPO.rglob(pattern):
            if any(part in (".git", "node_modules") for part in path.parts):
                continue
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                if FLAG in line and not line.lstrip().startswith("#"):
                    value = line.split(FLAG, 1)[1].lstrip(":= \"'").split()[0:1]
                    assert value and value[0].strip("\"'").lower() in ("0", "false", ""), (
                        f"{path.relative_to(REPO)} turns {FLAG} on: {line!r}")


def test_admin_preview_is_not_where_this_flag_lives():
    """The door's module is not edited and does not name the flag."""
    text = (REPO / "bot" / "admin_preview.py").read_text(encoding="utf-8")
    assert FLAG not in text and "v21_90m" not in text
