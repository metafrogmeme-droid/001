"""The signal source registry is one file, read the same way by both runtimes.

``config/signal_sources.json`` names each signal source a member can choose
(per source, Telegram and email apart) and the alert types it covers. The bot
reads it to decide which watching chats a signal alert skips
(``bot/core/signal_registry.py``); the website reads it to list the sources on
the Account panel and to refuse a preference for a source that does not exist
(``app/lib/signal_registry.js``). Two loaders of one file are two readings, so
the website's loader is RUN here on the same documents, not re-implemented:
both must accept the same registry and refuse the same malformed ones.
"""
from __future__ import annotations

import json
import logging
import shutil
import subprocess
from pathlib import Path

import pytest

from bot.core import signal_registry as ss

ROOT = Path(__file__).resolve().parent.parent
JS = ROOT / "app" / "lib" / "signal_registry.js"
FILE = ROOT / "config" / "signal_sources.json"


def _good() -> dict:
    return {"schema_version": 1, "sources": [
        {"id": "v21", "label": "v2.1 flips", "paper": False, "alert_types": ["V21_FLIP"]},
        {"id": "patterns", "label": "Chart patterns", "paper": True,
         "alert_types": ["PATTERN_A", "PATTERN_B"]},
    ]}


def _bad_docs() -> dict:
    """name -> a document each loader must refuse."""
    def edit(fn):
        d = _good()
        fn(d)
        return d

    return {
        "not_an_object": [],
        "wrong_schema": edit(lambda d: d.update(schema_version=2)),
        "no_sources": edit(lambda d: d.update(sources=[])),
        "duplicate_id": edit(lambda d: d["sources"][1].update(id="v21")),
        "type_under_two_sources": edit(lambda d: d["sources"][1].update(alert_types=["V21_FLIP"])),
        "type_twice_in_one_source": edit(lambda d: d["sources"][1].update(alert_types=["PATTERN_A", "PATTERN_A"])),
        "paper_as_a_string": edit(lambda d: d["sources"][0].update(paper="false")),
        "paper_missing": edit(lambda d: d["sources"][0].pop("paper")),
        "unknown_key": edit(lambda d: d["sources"][0].update(papre=True)),
        "empty_alert_types": edit(lambda d: d["sources"][0].update(alert_types=[])),
        "id_with_a_slash": edit(lambda d: d["sources"][0].update(id="v2/1")),
        "id_too_long": edit(lambda d: d["sources"][0].update(id="x" * 33)),
        "blank_label": edit(lambda d: d["sources"][0].update(label="  ")),
        "lowercase_type": edit(lambda d: d["sources"][0].update(alert_types=["v21_flip"])),
    }


def test_the_registry_ships_the_v21_flips_and_the_engine_signals():
    got = ss.load()
    assert [s.id for s in got] == ["v21", "engine"]
    by_id = {s.id: s for s in got}
    assert by_id["v21"].alert_types == ("V21_FLIP",)
    assert by_id["engine"].alert_types == ("TRADE_SIGNAL",)
    assert by_id["v21"].paper is False and by_id["engine"].paper is False
    assert all(s.label.strip() for s in got)


def test_each_registered_type_maps_to_its_source_and_nothing_else_does():
    assert ss.source_for("V21_FLIP") == "v21"
    assert ss.source_for("TRADE_SIGNAL") == "engine"
    # Outside the registry: no source, so the alert behaves exactly as today.
    for other in ("LLM_DEGRADED", "SL_PROXIMITY", "PATTERN_SIGNAL", "", None):
        assert ss.source_for(other) is None


def test_a_good_document_parses():
    # The accepting arm: a refusal-only test passes against a parser that
    # refuses everything.
    parsed = ss.parse(_good())
    assert [s.id for s in parsed] == ["v21", "patterns"]
    assert parsed[1].paper is True and parsed[1].alert_types == ("PATTERN_A", "PATTERN_B")


@pytest.mark.parametrize("name", sorted(_bad_docs()))
def test_each_malformed_registry_is_refused(name):
    with pytest.raises(ss.RegistryError):
        ss.parse(_bad_docs()[name])


def test_an_unreadable_registry_names_no_source_and_says_why(tmp_path, monkeypatch, caplog):
    broken = tmp_path / "signal_sources.json"
    broken.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(ss, "registry_file", lambda: broken)
    monkeypatch.setattr(ss, "_cache", None)
    try:
        with caplog.at_level(logging.WARNING, logger=ss.__name__):
            assert ss.source_for("V21_FLIP") is None
            assert ss.source_for("TRADE_SIGNAL") is None
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1, "one warning per failed read, not one per alert"
        assert "JSONDecodeError" in warnings[0].getMessage()
        assert "{not json" not in warnings[0].getMessage()
    finally:
        monkeypatch.undo()
        monkeypatch.setattr(ss, "_cache", None)
    # And the shipped file is read again once the path is back.
    assert ss.source_for("V21_FLIP") == "v21"


def _node(doc) -> dict:
    """Run the website's loader on ``doc``: {"ok": [...]} or {"error": name}."""
    js = (
        f"const s = require({json.dumps(str(JS))});"
        "let d='';process.stdin.on('data',c=>d+=c).on('end',()=>{"
        "try{process.stdout.write(JSON.stringify({ok:s.parse(JSON.parse(d))}));}"
        "catch(e){process.stdout.write(JSON.stringify({error:e.name}));}});"
    )
    res = subprocess.run(["node", "-e", js], input=json.dumps(doc),
                         capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, f"node failed: {res.stderr.strip()[:400]}"
    return json.loads(res.stdout)


def _as_dicts(sources) -> list:
    return [{"id": s.id, "label": s.label, "paper": s.paper,
             "alert_types": list(s.alert_types)} for s in sources]


def test_both_runtimes_read_the_shipped_registry_the_same_way():
    if not shutil.which("node"):
        pytest.skip("node not available")
    assert JS.exists(), f"the website's loader is gone from {JS}"
    shipped = json.loads(FILE.read_text(encoding="utf-8"))
    assert _node(shipped) == {"ok": _as_dicts(ss.load())}
    assert _node(_good()) == {"ok": _as_dicts(ss.parse(_good()))}


def test_both_runtimes_refuse_the_same_malformed_registries():
    if not shutil.which("node"):
        pytest.skip("node not available")
    for name, doc in _bad_docs().items():
        assert _node(doc) == {"error": "RegistryError"}, name
