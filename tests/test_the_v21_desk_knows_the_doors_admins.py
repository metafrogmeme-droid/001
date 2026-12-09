"""The v2.1 desk admits the admins its doors admit, and nobody when no source names anyone.

Both doors of the admin v2.1 path ask the bot's one admin rule: a user-store
role `admin` OR an entry in `ADMIN_TELEGRAM_IDS` (`TelegramHandler._is_admin_id`
for `/v21trade`, the gateway's `_is_admin_id` for the website). The desk asked
`ADMIN_TELEGRAM_IDS` alone (`telegram_admin(admin_id, store={})`, an empty
store), and that list is empty on the server. So an admin passed the door and
the desk then answered "this path is for allowlisted admins only".

The desk built by `desk_for(engine)` now asks the same rule over the engine's
own `UserStore`. It fails closed: with no stored admin and an empty list
nobody is admitted, a store that cannot be read admits nobody from the store,
only a real `True` admits, and an id that is not plain digits is nobody.
Driven through the real factory, the real `UserStore` and the real handler.
"""
from __future__ import annotations

import dataclasses
from types import SimpleNamespace

import pytest

import bot.config as config
from bot.core.v21_trade import desk, flags
from bot.utils.user_store import UserStore
from tests.test_free_text_obeys_the_role_gate import _handler

STORE_ADMIN, LISTED_ADMIN, TRADER, STRANGER = "3001", "3002", "3003", "3004"


@pytest.fixture
def path_on(monkeypatch):
    """The path on, in paper: the desk reaches its admin question."""
    monkeypatch.setenv(flags.FLAG_ENABLED, "1")
    for name in (flags.FLAG_DEMO, flags.FLAG_LIVE):
        monkeypatch.delenv(name, raising=False)


def _list(monkeypatch, admin_ids: str) -> None:
    """ADMIN_TELEGRAM_IDS as both the desk and the handler read it."""
    listed = dataclasses.replace(config.CONFIG.telegram, admin_ids=admin_ids)
    planted = dataclasses.replace(config.CONFIG, telegram=listed)
    monkeypatch.setattr(config, "CONFIG", planted)
    monkeypatch.setattr("bot.skills.telegram_handler.CONFIG", planted)


def _store(tmp_path) -> UserStore:
    s = UserStore(tmp_path / "users.json")
    for uid, role in ((STORE_ADMIN, "admin"), (TRADER, "trader")):
        s.register(uid, name=uid)
        s.authorize(uid, role=role, by="111")
    return s


def _engine(store) -> SimpleNamespace:
    return SimpleNamespace(_user_store=store)


def _admitted(held: desk.Desk, uid: str) -> bool:
    answer = desk.status(held, uid)
    if answer.get("reason") == desk.NOT_AN_ADMIN:
        return False
    assert answer["state"] == desk.STATE_DONE, answer
    return True


def test_a_stored_admin_is_admitted_with_an_empty_allowlist(monkeypatch, tmp_path, path_on):
    _list(monkeypatch, "")
    held = desk.desk_for(_engine(_store(tmp_path)))
    assert _admitted(held, STORE_ADMIN), "THE DEFECT: the door admits this admin and the desk refused"
    assert not _admitted(held, TRADER)
    assert not _admitted(held, STRANGER)


def test_a_listed_admin_is_still_admitted(monkeypatch, tmp_path, path_on):
    _list(monkeypatch, f"{LISTED_ADMIN}, 4004")
    held = desk.desk_for(_engine(_store(tmp_path)))
    assert _admitted(held, LISTED_ADMIN)
    assert _admitted(held, STORE_ADMIN)
    assert not _admitted(held, TRADER)


def test_with_every_source_empty_everyone_is_refused(monkeypatch, tmp_path, path_on):
    _list(monkeypatch, "")
    empty = UserStore(tmp_path / "empty.json")
    held = desk.desk_for(_engine(empty))
    for uid in (STORE_ADMIN, LISTED_ADMIN, TRADER, STRANGER, "111"):
        assert not _admitted(held, uid), uid


def test_a_store_that_cannot_be_read_admits_nobody(monkeypatch, path_on):
    class _Broken:
        def get(self, _uid):
            raise OSError("users.json")
    _list(monkeypatch, "")
    held = desk.desk_for(_engine(_Broken()))
    assert not _admitted(held, STORE_ADMIN)
    # A read that fails admits nobody, a listed id included: the desk cannot
    # say who is an admin while one of its two sources will not answer.
    _list(monkeypatch, LISTED_ADMIN)
    held = desk.desk_for(_engine(_Broken()))
    assert not _admitted(held, STORE_ADMIN)
    assert not _admitted(held, LISTED_ADMIN)


def test_a_real_store_whose_file_failed_to_load_admits_nobody(monkeypatch, tmp_path, path_on):
    path = tmp_path / "users.json"
    path.write_text("{not json", encoding="utf-8")
    s = UserStore(path)
    assert s.load_failed() is True, "the fixture: the store says its file failed to load"
    _list(monkeypatch, LISTED_ADMIN)
    held = desk.desk_for(_engine(s))
    assert not _admitted(held, LISTED_ADMIN)
    # The same id with a store that loaded: the list alone admits it.
    held_ok = desk.desk_for(_engine(UserStore(tmp_path / "fine.json")))
    assert _admitted(held_ok, LISTED_ADMIN)


@pytest.mark.parametrize("caller", ["web:12", "12a", "-3001", "3001.0", "３００１"])
def test_an_id_that_is_not_plain_digits_is_nobody_even_with_a_stored_admin_role(
        monkeypatch, tmp_path, path_on, caller):
    _list(monkeypatch, "")
    s = _store(tmp_path)
    s.register(caller, name="odd")
    s.authorize(caller, role="admin", by="111")
    held = desk.desk_for(_engine(s))
    assert not _admitted(held, caller)


def test_the_desk_and_the_telegram_door_agree_on_every_id(monkeypatch, tmp_path, path_on):
    """One rule: whoever `/v21trade`'s door admits, the desk admits, and the
    other way round, under each shape of the list."""
    h = _handler(tmp_path)
    for uid, role in ((STORE_ADMIN, "admin"), (TRADER, "trader")):
        h.users.register(uid, name=uid)
        h.users.authorize(uid, role=role, by="111")
    held = desk.desk_for(_engine(h.users))
    for admin_ids in ("", LISTED_ADMIN, f"{LISTED_ADMIN},{TRADER}"):
        _list(monkeypatch, admin_ids)
        for uid in (STORE_ADMIN, LISTED_ADMIN, TRADER, STRANGER, "111"):
            assert _admitted(held, uid) is h._is_admin_id(uid), (admin_ids, uid)


def test_the_default_rule_reads_the_role_and_the_list(monkeypatch, tmp_path):
    _list(monkeypatch, LISTED_ADMIN)
    s = _store(tmp_path)
    assert desk.on_admin_allowlist(STORE_ADMIN, store=s) is True
    assert desk.on_admin_allowlist(LISTED_ADMIN, store=s) is True
    assert desk.on_admin_allowlist(TRADER, store=s) is False
    assert desk.on_admin_allowlist("", store=s) is False
    assert desk.Deps(snapshot=lambda: None).is_admin is desk.on_admin_allowlist
