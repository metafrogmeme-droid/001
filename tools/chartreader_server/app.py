#!/usr/bin/env python3
"""Reference server for the ChartReader beta contract (docs/chartreader-beta.md).

A stub to build the real worker from, and to try the beta end to end on one
machine. It ships no model and no weights: ``create_app`` wraps whatever
``predict`` it is handed, and run on its own it answers every picture with a
fixed reply that says it is a stub.

    python3 tools/chartreader_server/app.py                 # 127.0.0.1:8765
    CHARTREADER_URL=http://127.0.0.1:8765                   # then, for the bot

It listens on 127.0.0.1 unless ``--host`` says otherwise. The real worker is a
private machine and is not exposed publicly. If ``CHARTREADER_TOKEN`` is set
in this process's environment, a request must carry it as a bearer token.

    POST /v1/chartreader/predict      multipart: image, optional timeframe, symbol
    200  {"pattern", "confidence", "reason", "model", "adapter", "latency_ms"}
    400  {"error": "image_required"}          401  {"error": "unauthorized"}
    413  {"error": "image_too_large"}         500  {"error": "predict_failed"}

Built on aiohttp, which the bot already depends on, so it adds no package.
"""
from __future__ import annotations

import argparse
import hmac
import inspect
import math
import os
import time
from typing import Any, Awaitable, Callable, Mapping, Union

from aiohttp import web

PATH = "/v1/chartreader/predict"
MAX_BYTES = 5 * 1024 * 1024
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765

#: ``predict(image, timeframe, symbol)`` returns pattern, confidence (0..1),
#: reason, model and adapter. It may be a plain function or a coroutine.
Predict = Callable[[bytes, str, str], Union[Mapping[str, Any], Awaitable[Mapping[str, Any]]]]


def stub_predict(image: bytes, timeframe: str, symbol: str) -> Mapping[str, Any]:
    """The reply of a server with no model: it names itself and reads nothing."""
    return {"pattern": "none (reference stub)", "confidence": 0.0,
            "reason": "No model is loaded. This is the reference stub's fixed reply.",
            "model": "none", "adapter": "none"}


def _reply(result: Mapping[str, Any], latency_ms: int) -> dict:
    """``predict``'s result as the contract's reply, or ValueError."""
    out: dict = {}
    for key in ("pattern", "reason", "model", "adapter"):
        value = result.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(key)
        out[key] = value
    score = result.get("confidence")
    if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score) \
            or not 0.0 <= score <= 1.0:
        raise ValueError("confidence")
    out["confidence"] = float(score)
    out["latency_ms"] = latency_ms
    return out


def create_app(predict: Predict = stub_predict, token: str = "") -> web.Application:
    async def handle(request: web.Request) -> web.Response:
        if token:
            sent = request.headers.get("Authorization", "")
            if not hmac.compare_digest(sent.encode(), f"Bearer {token}".encode()):
                return web.json_response({"error": "unauthorized"}, status=401)
        image, fields = b"", {"timeframe": "", "symbol": ""}
        try:
            reader = await request.multipart()
            async for part in reader:
                if part.name == "image":  # type: ignore[union-attr]
                    image = bytes(await part.read())  # type: ignore[union-attr]
                    if len(image) > MAX_BYTES:
                        return web.json_response({"error": "image_too_large"}, status=413)
                elif part.name in fields:  # type: ignore[union-attr]
                    fields[part.name] = (await part.text())[:32]  # type: ignore[union-attr,index]
        except (ValueError, AssertionError, web.HTTPException):
            image = b""
        if not image:
            return web.json_response({"error": "image_required"}, status=400)
        started = time.monotonic()
        try:
            result = predict(image, fields["timeframe"], fields["symbol"])
            if inspect.isawaitable(result):
                result = await result
            reply = _reply(result, round((time.monotonic() - started) * 1000))
        except Exception:  # noqa: BLE001 - the caller gets a code, never the model's traceback
            return web.json_response({"error": "predict_failed"}, status=500)
        return web.json_response(reply)

    # The multipart body is read part by part above, so this bound is only a
    # backstop for a request that is not multipart at all.
    app = web.Application(client_max_size=MAX_BYTES + 64 * 1024)
    app.router.add_post(PATH, handle)
    return app


def main(argv: Union[list, None] = None) -> None:
    parser = argparse.ArgumentParser(description="ChartReader beta reference server (no model).")
    parser.add_argument("--host", default=DEFAULT_HOST, help="default 127.0.0.1: this machine only")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args(argv)
    web.run_app(create_app(token=os.environ.get("CHARTREADER_TOKEN", "")), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
