"""The bridge's two read-only pattern routes, ``bot/api/patterns.py``.

What each test proves:

* ``GET /chartpatterns/feed`` serves the card models of the open signals, newest
  first, with the filter lists, and no coin price anywhere in the body;
* an absent, stale or invalid feed is a state with a sentence and no cards,
  never an empty list that reads as "nothing happened";
* ``GET /chartpatterns/scoreboard`` is computed from results.json: "no results
  yet" when there is none, counts and "too few trades to judge" under 30,
  a percentage and a mean with n beside them at 30, "Paper results · not
  yet validated" until the gate passes, and no dollar figure;
* nothing in the router writes: a POST is 405 and the store is unchanged;
* an error names the exception class, never its message.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from bot.api import patterns as bridge  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "patterns"


def _doc(name="signals.valid.json"):
    return json.loads((FIXTURES / name).read_text())


GEN = _doc()["generated_at"]


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNECLAW_STATE_DIR", str(tmp_path))
    monkeypatch.setattr("bot.patterns.feed._now_ms", lambda: GEN + 60_000)
    (tmp_path / "patterns").mkdir()
    app = FastAPI()
    app.include_router(bridge.patterns_router)
    c = TestClient(app)
    c.store = tmp_path / "patterns"
    return c


def _write(client, name, doc):
    (client.store / name).write_text(json.dumps(doc))


def test_the_feed_serves_open_cards_newest_first_without_prices(client):
    _write(client, "signals.json", _doc())
    r = client.get("/chartpatterns/feed")
    assert r.status_code == 200
    body = r.json()
    assert body["state"] == "ok"
    ids = [c["id"] for c in body["cards"]]
    assert ids == ["pat-20261213T1200Z-btc-flag", "pat-20261213T0800Z-eth-hs", "pat-20261213T0400Z-btc-ict"]
    assert body["filters"]["symbols"] == ["BTC/USDT", "ETH/USDT"]
    assert {p["key"] for p in body["filters"]["patterns"]} == {"flag", "head_shoulders", "ict_swing_stack"}
    assert body["filters"]["directions"] == ["long", "short"]
    assert body["cards"][0]["badge"] == "PAPER SIGNAL — not a trade call"
    assert body["cards"][0]["footer_right"] == "Paper test · not financial advice"
    assert body["cards"][0]["hit"]["text"] == "Hit rate: pending paper replay"
    blob = r.text
    for sig in _doc()["signals"]:
        for p in [sig["entry"], sig["stop"], *sig["targets"]]:
            assert str(p) not in blob
            assert str(int(p)) not in blob
    assert "$" not in blob


@pytest.mark.parametrize("state,needle", [
    ("absent", "no signals yet"),
    ("stale", "feed stale"),
    ("invalid", "feed unreadable ("),
])
def test_a_feed_that_is_not_ok_has_a_state_and_no_cards(client, monkeypatch, state, needle):
    if state == "stale":
        _write(client, "signals.json", _doc())
        monkeypatch.setattr("bot.patterns.feed._now_ms", lambda: GEN + 9 * 3600 * 1000 + 1)
    elif state == "invalid":
        doc = _doc()
        doc["signals"][0]["api_key"] = "x"
        _write(client, "signals.json", doc)
    body = client.get("/chartpatterns/feed").json()
    assert body["state"] == state
    assert needle in body["message"]
    assert body["cards"] == []
    assert "x" != body.get("reason")


def test_the_scoreboard_with_no_results_says_so(client):
    _write(client, "signals.json", _doc())
    body = client.get("/chartpatterns/scoreboard").json()
    assert body["state"] == "absent"
    assert body["message"] == "no results yet"
    assert body["rows"] == []


def test_the_scoreboard_under_thirty_shows_counts_not_a_rate(client):
    _write(client, "signals.json", _doc())
    _write(client, "results.json", _doc("results.valid.json"))
    body = client.get("/chartpatterns/scoreboard").json()
    assert body["state"] == "ok"
    assert body["label"] == "Paper results · not yet validated"
    overall = body["rows"][0]
    assert overall["group"] == "All patterns"
    assert overall["n"] == "n=2"
    assert overall["hit_rate"] == "too few trades to judge"
    assert overall["mean"] == ""
    assert body["expired"] == 1
    assert "%" not in json.dumps(body["rows"])
    assert "$" not in json.dumps(body)


def _trades(hits, misses, pattern="flag", direction="long"):
    t0 = 1797120000000
    return [{"signal_id": f"s{i}", "pattern": pattern, "direction": direction, "symbol": "BTC/USDT",
             "opened_ts": t0 + i * 60000, "closed_ts": t0 + i * 60000 + 30000,
             "outcome": "tp2" if i < hits else "stop", "net_r": 2.0 if i < hits else -1.0}
            for i in range(hits + misses)]


def test_the_scoreboard_at_thirty_prints_rate_mean_and_n_and_the_gate_label(client):
    doc = _doc()
    _write(client, "signals.json", doc)
    _write(client, "results.json", {"schema_version": 1, "trades": _trades(18, 12)})
    body = client.get("/chartpatterns/scoreboard").json()
    row = body["rows"][0]
    assert (row["n"], row["hit_rate"], row["mean"]) == ("n=30", "60%", "+0.80R")
    assert body["label"] == "Paper results · not yet validated"
    doc["gate"] = {"status": "passed", "report_ref": "lab/reports/chart_ict/gate.md",
                   "checked_at": doc["generated_at"] - 1000}
    _write(client, "signals.json", doc)
    body = client.get("/chartpatterns/scoreboard").json()
    assert body["label"] is None and body["validated"] is True
    card = client.get("/chartpatterns/feed").json()["cards"][0]
    assert card["hit"]["text"] == "60% · n=30 paper trades"


def test_nothing_writes(client):
    _write(client, "signals.json", _doc())
    before = {p.name: p.read_bytes() for p in client.store.iterdir()}
    for path in ("/chartpatterns/feed", "/chartpatterns/scoreboard"):
        assert client.post(path).status_code == 405
        assert client.put(path).status_code == 405
        assert client.delete(path).status_code == 405
        client.get(path)
    after = {p.name: p.read_bytes() for p in client.store.iterdir()}
    assert before == after
    routes = [r for r in bridge.patterns_router.routes]
    assert all(set(r.methods) <= {"GET", "HEAD"} for r in routes)


def test_an_error_names_the_class_only(client, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("secret path /home/x")

    monkeypatch.setattr("bot.api.patterns.read_store", boom)
    r = client.get("/chartpatterns/feed")
    assert r.status_code == 503
    assert r.json() == {"state": "unavailable", "error": "RuntimeError", "cards": []}
    assert "secret" not in r.text
