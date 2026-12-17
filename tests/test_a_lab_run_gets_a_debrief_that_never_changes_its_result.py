"""A finished Lab run's debrief sits beside its result and never in it.

`LLM_SUMMARY_HOOKS`, off by default. Driven through the real router
(`/lab/run`, `/lab/status`, `/lab/meta`) with the backtest subprocess and the
model endpoint both stubbed: no network, no real run.

Off: the three routes answer with the keys they always had and no model is
asked. On: a run that ends ``done`` gets ``debrief`` next to ``result``, the
result is the one the run wrote, a run that sent ``"debrief": false`` gets
none, and whatever the model does the run stays ``done``.
"""

from __future__ import annotations

import copy
import json
import threading
import time
from dataclasses import replace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import bot.core.summary_hooks as sh
from bot.api import lab as lab_mod
from bot.api.lab import lab_router
from bot.llm import endpoint_health as eh
from bot.llm import key_health
from bot.llm.provider import BYOK, LLMConfig, LLMProvider
from tests.fake_secrets import fake_anthropic_key

SELF_HOSTED_MODEL = "pbdes2022/humanoid-traders:v16.9-14b"
TUNNEL = "https://tunnel-host-do-not-publish.example/v1"
RUNECLAW = LLMConfig(provider=LLMProvider.RUNECLAW, api_key="", model=SELF_HOSTED_MODEL,
                     base_url=TUNNEL, timeout_seconds=15.0)
THREE_LINES = "The run took 12 trades.\nHalf of them won.\nThe deepest dip was 4 percent."
RESULT = {"total_trades": 12, "win_rate": 0.5, "max_drawdown_pct": 4.25,
          "profit_factor": 1.8, "initial_balance": 10000.0, "final_balance": 10400.0,
          "equity_curve_points": [10000.0, 10100.0, 10400.0]}
RUN = {"dataset": "majors_1h_v2", "symbols": ["BTC/USDT:USDT"], "last_bars": 200}
FLAGS = ("LLM_CHAT_FALLBACK_HAIKU", "LLM_BUDGET_EXEMPT_SELF_HOSTED",
         "LLM_CHAT_LIVE_CONTEXT", "LLM_SUMMARY_HOOKS")


class _Proc:
    """The backtest subprocess: writes ``result`` where ``--output`` says."""

    def __init__(self, cmd, result, returncode):
        self.returncode = returncode
        if result is not None:
            out_file = cmd[cmd.index("--output") + 1]
            with open(out_file, "w") as fh:
                # A string is written as it is: a result file that is not JSON.
                fh.write(result if isinstance(result, str) else json.dumps(result))

    async def communicate(self):
        return b"backtest log", None

    def kill(self):
        pass


class _Model:
    """The self-hosted endpoint: what it does, and what it was handed."""

    def __init__(self):
        self.behaviour = lambda: THREE_LINES
        self.prompts: list[str] = []
        self.hold = threading.Event()
        self.hold.set()

    async def __call__(self, client, cfg, system_prompt, user_prompt, **kw):
        import asyncio
        self.prompts.append(user_prompt)
        while not self.hold.is_set():
            await asyncio.sleep(0.01)
        out = self.behaviour()
        if isinstance(out, BaseException):
            raise out
        return out


@pytest.fixture()
def lab(monkeypatch):
    BYOK.reset()
    key_health.reset()
    eh.LLM_HEALTH._reset()
    for flag in FLAGS:
        monkeypatch.delenv(flag, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", fake_anthropic_key())
    monkeypatch.setattr(lab_mod, "_jobs", {})
    monkeypatch.setattr(lab_mod, "_running_id", None)
    monkeypatch.setattr(lab_mod, "_last_submit", 0.0)
    monkeypatch.setattr(lab_mod, "_MIN_SUBMIT_GAP_SEC", 0.0)
    run = {"result": RESULT, "returncode": 0}

    async def _spawn(*cmd, **kw):
        return _Proc(list(cmd), run["result"], run["returncode"])

    monkeypatch.setattr(lab_mod.asyncio, "create_subprocess_exec", _spawn)
    model = _Model()
    monkeypatch.setattr(sh, "resolve_tier_config", lambda *a, **kw: RUNECLAW)
    monkeypatch.setattr(sh, "CONFIG", replace(sh.CONFIG, llm=replace(
        sh.CONFIG.llm, provider="runeclaw", api_key="", model=SELF_HOSTED_MODEL,
        base_url=TUNNEL)))
    monkeypatch.setattr(sh, "create_llm_client", lambda cfg: object())
    monkeypatch.setattr(sh, "llm_complete", model)
    app = FastAPI()
    app.include_router(lab_router)
    with TestClient(app) as client:
        client.model = model
        client.run = run
        yield client
    model.hold.set()
    BYOK.reset()
    key_health.reset()
    eh.LLM_HEALTH._reset()


def _finish(client, body=None, *, until=lambda st: st["status"] != "running"):
    r = client.post("/lab/run", json=RUN if body is None else body)
    assert r.status_code == 200, r.text
    job_id = r.json()["job_id"]
    return _poll(client, job_id, until), r.json()


def _poll(client, job_id, until):
    deadline = time.time() + 20
    st: dict = {}
    while time.time() < deadline:
        st = client.get(f"/lab/status/{job_id}").json()
        if until(st):
            return st
        time.sleep(0.02)
    raise AssertionError(f"the job never got there: {st}")


def _debriefed(st):
    return st["status"] != "running" and st.get("debrief", {}).get("state") not in (
        None, sh.PENDING)


# ── off ─────────────────────────────────────────────────────────────────────

class TestOffTheLabIsWhatItWas:
    def test_a_finished_run_has_no_debrief_and_no_model_is_asked(self, lab):
        st, started = _finish(lab)
        assert st["status"] == "done"
        assert set(st) == {"job_id", "status", "params", "elapsed_sec", "result"}
        assert st["result"] == RESULT
        assert set(started) == {"job_id", "status", "params"}
        # The run is over and the slot is free: nothing more is coming.
        time.sleep(0.2)
        assert "debrief" not in lab.get(f"/lab/status/{st['job_id']}").json()
        assert lab.model.prompts == []

    def test_meta_carries_no_notice(self, lab):
        assert set(lab.get("/lab/meta").json()) == {"datasets", "limits"}

    def test_the_opt_out_field_is_accepted_and_changes_nothing(self, lab):
        st, started = _finish(lab, {**RUN, "debrief": False})
        assert st["status"] == "done" and st["result"] == RESULT
        assert set(st) == {"job_id", "status", "params", "elapsed_sec", "result"}
        assert "debrief" not in started["params"]


# ── on ──────────────────────────────────────────────────────────────────────

class TestOnAFinishedRunIsDebriefed:
    @pytest.fixture(autouse=True)
    def _on(self, lab, monkeypatch):
        # After `lab`, which starts every switch off.
        monkeypatch.setenv("LLM_SUMMARY_HOOKS", "true")

    def test_the_debrief_is_stored_beside_the_result(self, lab):
        st, _ = _finish(lab, until=_debriefed)
        assert st["status"] == "done"
        assert st["debrief"] == {
            "state": sh.WRITTEN, "lines": THREE_LINES.split("\n"),
            "model": f"runeclaw/{SELF_HOSTED_MODEL}", "reason": "",
            "notice": sh.LAB_NOTICE}
        assert set(st) == {"job_id", "status", "params", "elapsed_sec", "result",
                           "debrief"}

    def test_the_result_is_the_one_the_run_wrote(self, lab):
        st, _ = _finish(lab, until=_debriefed)
        assert st["result"] == RESULT
        assert "debrief" not in st["result"]
        assert json.dumps(st["result"], sort_keys=True) == json.dumps(
            RESULT, sort_keys=True)

    def test_the_model_is_handed_the_runs_settings_and_four_figures(self, lab):
        st, _ = _finish(lab, until=_debriefed)
        assert lab.model.prompts == [sh.lab_facts(st["params"], RESULT)]
        facts = lab.model.prompts[0]
        assert "- total_trades: 12" in facts and "- dataset: majors_1h_v2" in facts
        assert "10400" not in facts

    def test_the_result_is_served_while_the_debrief_is_still_being_written(self, lab):
        lab.model.hold.clear()
        st, _ = _finish(lab, until=lambda s: s["status"] != "running" and "debrief" in s)
        assert st["status"] == "done" and st["result"] == RESULT
        assert st["debrief"] == {"state": sh.PENDING, "lines": [], "model": "",
                                 "reason": "", "notice": sh.LAB_NOTICE}
        # The one job slot is free while the model is still writing.
        assert lab_mod._running_id is None
        second = lab.post("/lab/run", json={**RUN, "debrief": False})
        assert second.status_code == 200, second.text
        lab.model.hold.set()
        done = _poll(lab, st["job_id"], _debriefed)
        assert done["debrief"]["state"] == sh.WRITTEN
        assert done["result"] == RESULT

    def test_a_run_that_opted_out_gets_none_and_nothing_is_sent(self, lab):
        st, started = _finish(lab, {**RUN, "debrief": False})
        assert st["status"] == "done" and st["result"] == RESULT
        time.sleep(0.2)
        again = lab.get(f"/lab/status/{st['job_id']}").json()
        assert "debrief" not in again
        assert lab.model.prompts == []
        assert "debrief" not in started["params"] and "debrief" not in again["params"]

    def test_debrief_true_is_the_installs_setting(self, lab):
        st, _ = _finish(lab, {**RUN, "debrief": True}, until=_debriefed)
        assert st["debrief"]["state"] == sh.WRITTEN

    @pytest.mark.parametrize("junk", ["false", "no", 0, "off"])
    def test_an_opt_out_that_is_not_a_boolean_is_refused_not_guessed(self, lab, junk):
        r = lab.post("/lab/run", json={**RUN, "debrief": junk})
        assert r.status_code == 422
        assert lab.model.prompts == []

    def test_a_model_that_is_down_leaves_the_run_done_with_its_result(self, lab):
        lab.model.behaviour = lambda: ConnectionError(f"refused by {TUNNEL}")
        st, _ = _finish(lab, until=_debriefed)
        assert st["status"] == "done" and st["result"] == RESULT
        assert st["debrief"]["state"] == sh.FAILED
        assert st["debrief"]["lines"] == []
        assert st["debrief"]["reason"] == "the model call failed (ConnectionError)"
        assert "tunnel-host" not in json.dumps(st)

    def test_a_hook_that_crashes_leaves_the_run_done_with_its_result(
            self, lab, monkeypatch):
        async def _boom(params, result):
            raise RuntimeError(f"secret path /srv/keys and {TUNNEL}")

        monkeypatch.setattr(sh, "lab_debrief", _boom)
        st, _ = _finish(lab, until=_debriefed)
        assert st["status"] == "done" and st["result"] == RESULT
        assert st["debrief"] == {"state": "failed", "lines": [], "model": "",
                                 "reason": "the debrief crashed (RuntimeError)"}
        assert "/srv/keys" not in json.dumps(st) and "tunnel-host" not in json.dumps(st)

    def test_a_run_that_failed_gets_no_debrief(self, lab):
        lab.run.update(result=None, returncode=1)
        st, _ = _finish(lab)
        assert st["status"] == "error"
        time.sleep(0.2)
        assert "debrief" not in lab.get(f"/lab/status/{st['job_id']}").json()
        assert lab.model.prompts == []

    def test_a_run_that_crashed_gets_no_debrief(self, lab):
        # The runner exited 0 and left a file that does not parse: the job
        # is an error, and an error has no result to explain.
        lab.run["result"] = "{not json"
        st, _ = _finish(lab)
        assert st["status"] == "error"
        assert st["error"] == "Lab job crashed: JSONDecodeError"
        time.sleep(0.2)
        assert "debrief" not in lab_mod._jobs[st["job_id"]]
        assert lab.model.prompts == []

    def test_a_result_with_none_of_the_figures_is_not_sent(self, lab):
        lab.run["result"] = {"final_balance": 10400.0}
        st, _ = _finish(lab, until=_debriefed)
        assert st["debrief"]["state"] == sh.SKIPPED
        assert st["debrief"]["reason"] == sh.NO_FIGURES
        assert st["result"] == {"final_balance": 10400.0}
        assert lab.model.prompts == []

    def test_a_paid_chat_tier_writes_no_lab_debrief(self, lab, monkeypatch):
        paid = LLMConfig(provider=LLMProvider.ANTHROPIC, api_key="k",
                         model="claude-haiku-5-5", base_url="")
        monkeypatch.setattr(sh, "resolve_tier_config", lambda *a, **kw: paid)
        st, _ = _finish(lab, until=_debriefed)
        assert st["debrief"]["state"] == sh.SKIPPED
        assert st["debrief"]["reason"] == sh.NOT_SELF_HOSTED
        assert lab.model.prompts == []

    def test_meta_carries_the_notice_and_the_way_out(self, lab):
        meta = lab.get("/lab/meta").json()
        assert set(meta) == {"datasets", "limits", "debrief"}
        assert meta["debrief"] == {"notice": sh.LAB_NOTICE,
                                   "opt_out": {"debrief": False}}

    def test_the_stored_result_object_is_not_written_to(self, lab):
        st, _ = _finish(lab, until=_debriefed)
        stored = lab_mod._jobs[st["job_id"]]
        assert stored["result"] == copy.deepcopy(RESULT)
        assert "debrief_opt_out" not in stored
