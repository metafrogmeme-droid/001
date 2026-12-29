"""The reference server (``tools/chartreader_server/app.py``) and the bot's
client agree on the contract, each read from its own file.

* the client's request is one the server accepts, and the server's reply is
  one the client accepts, with a pluggable ``predict`` in between;
* the server on its own has no model: its fixed reply says so;
* a token, when the server has one, is required;
* a ``predict`` that fails or breaks the contract is a 500 with a code;
* the default host is this machine only.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from aiohttp.test_utils import TestServer

from bot.chartreader import client, image
from tests import chartreader_fakes as fakes

REPO = Path(__file__).resolve().parent.parent


def _server():
    spec = importlib.util.spec_from_file_location("chartreader_reference_server",
                                                  REPO / "tools" / "chartreader_server" / "app.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SERVER = _server()


async def _ask(app, **kw):
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    try:
        return await client.predict(image.clean(fakes.jpeg()), url=str(server.make_url("")).rstrip("/"), **kw)
    finally:
        await server.close()


async def test_the_client_and_the_reference_server_speak_the_same_contract():
    seen: list = []

    async def predict(picture: bytes, timeframe: str, symbol: str):
        seen.append((picture[:3], timeframe, symbol))
        return {"pattern": "Double bottom", "confidence": 0.61, "reason": "Two lows at one level.",
                "model": "qwen3-vl-4b", "adapter": "lora-test"}

    got = await _ask(SERVER.create_app(predict), timeframe="4h", symbol="BTC/USDT")
    assert seen == [(b"\xff\xd8\xff", "4h", "BTC/USDT")]
    assert (got.pattern, got.model_confidence, got.reason, got.model, got.adapter) == (
        "Double bottom", 0.61, "Two lows at one level.", "qwen3-vl-4b", "lora-test")
    assert isinstance(got.backend_latency_ms, int)
    assert SERVER.PATH == client.PATH and SERVER.MAX_BYTES == image.MAX_BYTES


async def test_on_its_own_the_server_has_no_model_and_says_so():
    got = await _ask(SERVER.create_app())
    assert got.pattern == "none (reference stub)" and got.model == "none" and got.adapter == "none"
    assert got.model_confidence == 0.0 and "No model is loaded" in got.reason


async def test_a_server_with_a_token_refuses_a_request_without_it():
    app_args = dict(token="t0p-s3cret")
    assert (await _ask(SERVER.create_app(**app_args), token="t0p-s3cret")).model == "none"
    for wrong in ("", "t0p-s3cre", "other"):
        with pytest.raises(client.BackendError) as failed:
            await _ask(SERVER.create_app(**app_args), token=wrong)
        assert (failed.value.kind, failed.value.status) == ("http_error", 401)


@pytest.mark.parametrize("result", [
    RuntimeError("CUDA out of memory"),
    {"pattern": "Flag", "confidence": 1.4, "reason": "r", "model": "m", "adapter": "a"},
    {"pattern": "", "confidence": 0.4, "reason": "r", "model": "m", "adapter": "a"},
    {"pattern": "Flag", "confidence": 0.4, "reason": "r", "model": "m"},
])
async def test_a_predict_that_fails_or_breaks_the_contract_is_a_500(result):
    def predict(picture: bytes, timeframe: str, symbol: str):
        if isinstance(result, Exception):
            raise result
        return result

    with pytest.raises(client.BackendError) as failed:
        await _ask(SERVER.create_app(predict))
    assert (failed.value.kind, failed.value.status) == ("http_error", 500)


def test_the_default_host_is_this_machine_only(monkeypatch):
    ran: dict = {}
    monkeypatch.setattr(SERVER.web, "run_app", lambda app, **kw: ran.update(kw))
    monkeypatch.delenv("CHARTREADER_TOKEN", raising=False)
    SERVER.main([])
    assert ran == {"host": "127.0.0.1", "port": 8765}
