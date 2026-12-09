"""A renamed preset keeps the selections and spellings made under its old name.

9 December 2026. The owner's public wording rule says the site never calls
anything safe, and the marketplace agent at /agents/safe-scalper said it in
its title, its URL and its card. The preset is "scalper" now, labelled
"Scalper", and its public slug follows from the key (`strategy_catalog._slug`).

A person may have pinned the old preset before the rename. The store holds the
key they chose, and the confirm path looks that key up in
``RunStrategySkill.PRESETS``: an old key read as it was is an unknown preset,
and an armed selection that cannot be evaluated refuses every confirm (fail
closed). So the store reads an old key under its new name
(``user_strategy_store.RENAMED_KEYS``), and the one resolver every surface
uses (``strategy_gate.resolve_key``) reads the same map, so "/mystrategy safe
scalper" and a web request for "safe-scalper" reach the same preset.

Every assertion here has both arms: the old spelling reaches the new preset,
and a spelling that names nothing still names nothing.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from bot.core import strategy_catalog as sc
from bot.core import strategy_gate
from bot.core import user_strategy_store as store
from bot.skills.skill_registry import RunStrategySkill
from bot.utils.models import Direction

PRESETS = RunStrategySkill.PRESETS
ALIASES = RunStrategySkill.ALIASES
UID = "5150"


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNECLAW_STATE_DIR", str(tmp_path))
    return tmp_path


def _write_store(state_dir, data: dict) -> None:
    (state_dir / "user_strategy.json").write_text(json.dumps(data), encoding="utf-8")


def test_the_map_names_old_keys_that_are_gone_and_new_keys_that_exist():
    assert store.RENAMED_KEYS == {"safe scalper": "scalper"}
    for old, new in store.RENAMED_KEYS.items():
        assert old not in PRESETS, f"{old!r} is renamed but still a preset key"
        assert new in PRESETS, f"{old!r} is renamed to {new!r}, which is no preset"


def test_the_preset_is_scalper_and_nothing_in_the_catalogue_says_safe():
    cfg = PRESETS["scalper"]
    assert cfg["label"] == "Scalper"
    assert ALIASES["scalp"] == "scalper"
    agent = sc.get_agent("scalper")
    assert agent is not None and agent["id"] == "scalper" and agent["name"] == "Scalper"
    for a in sc.catalog():
        for field in ("id", "name", "tagline", "run"):
            assert "safe" not in str(a.get(field, "")).lower(), (a["id"], field, a.get(field))
    # The old slug is not a catalogue agent: the website answers it with a
    # 301 to the new page, and nothing serves two pages for one preset.
    assert sc.get_agent("safe-scalper") is None


@pytest.mark.parametrize("raw", ["safe scalper", "safe-scalper", "SAFE-SCALPER", "  Safe Scalper "])
def test_an_old_spelling_resolves_to_the_new_key(raw):
    assert strategy_gate.resolve_key(raw, PRESETS, ALIASES) == "scalper"


@pytest.mark.parametrize("raw", ["scalper", "scalp", "Scalper"])
def test_the_new_spellings_resolve_too(raw):
    assert strategy_gate.resolve_key(raw, PRESETS, ALIASES) == "scalper"


@pytest.mark.parametrize("raw", ["safe", "safe-sniper", "scalpers", ""])
def test_a_spelling_that_names_nothing_still_names_nothing(raw):
    assert strategy_gate.resolve_key(raw, PRESETS, ALIASES) is None


def test_a_selection_stored_under_the_old_key_reads_under_the_new_one(state):
    _write_store(state, {UID: "safe scalper", "77": "dip sniper"})
    assert store.get_entry(UID) == "scalper"
    assert store.get(UID) == "scalper"
    # A key that was never renamed reads as it was stored.
    assert store.get_entry("77") == "dip sniper"
    assert store.get_entry("nobody") is None


def test_the_old_selection_gates_a_confirm_exactly_as_the_new_one(state):
    """The engine's confirm reads `get_entry` and looks the key up in PRESETS.
    Under the old key that lookup found nothing; under the read key it finds
    the preset, which refuses what breaks its rule and passes what does not."""
    _write_store(state, {UID: "safe scalper"})
    key = store.get_entry(UID)
    preset = PRESETS.get(key)
    assert preset is not None
    below = strategy_gate.check_confirm(key, preset, "ETHUSDT", 0.5, Direction.LONG)
    above = strategy_gate.check_confirm(key, preset, "ETHUSDT", 0.9, Direction.LONG)
    assert below["ok"] is False, below
    assert above["ok"] is True, above
    # Read raw, the stored key names no preset: the confirm would fail closed.
    assert PRESETS.get("safe scalper") is None
    raw = strategy_gate.check_confirm("safe scalper", None, "ETHUSDT", 0.9, Direction.LONG)
    assert raw["ok"] is False, raw


def _mystrategy(args):
    from bot.skills.trading_commands import TradingCommands
    replies = []

    async def _reply(update, text, **k):
        replies.append(text)

    host = SimpleNamespace(_get_tg_id=lambda u: UID, _reply=_reply)
    asyncio.run(TradingCommands._cmd_mystrategy.__wrapped__(
        host, SimpleNamespace(), SimpleNamespace(args=args)))
    return "\n".join(replies)


def test_mystrategy_arms_the_new_key_under_the_old_name(state):
    text = _mystrategy(["safe", "scalper"])
    assert "is now YOUR strategy" in text and "Scalper" in text
    assert store.get(UID) == "scalper"


def test_mystrategy_still_refuses_a_name_that_is_no_preset(state):
    text = _mystrategy(["safe"])
    assert "Unknown strategy" in text
    assert store.get(UID) is None


def test_the_web_door_arms_the_new_key_under_the_old_slug(state, monkeypatch):
    from bot.web import user_gateway as ug
    # The caller check is the gateway's own (shared secret + identity); this
    # drives the handler behind it, as the unrun-preset test does.
    monkeypatch.setattr(ug, "_guard_user", lambda *a, **k: None)

    def _req(body):
        async def _json():
            return body
        return SimpleNamespace(app={"tg_handler": SimpleNamespace(), "engine": None},
                               query={}, json=_json)

    def _body(resp):
        return json.loads(resp.body.decode("utf-8"))

    resp = asyncio.run(ug.handle_user_strategy_set(_req({"telegram_id": UID, "strategy": "safe-scalper"})))
    assert resp.status == 200, _body(resp)
    assert store.get(UID) == "scalper"
    assert _body(resp)["selected_slug"] == "scalper"
    resp = asyncio.run(ug.handle_user_strategy_set(_req({"telegram_id": UID, "strategy": "safe-sniper"})))
    assert resp.status == 404, _body(resp)
    assert store.get(UID) == "scalper"
