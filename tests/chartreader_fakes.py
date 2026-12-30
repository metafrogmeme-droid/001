"""Fixtures for the ChartReader beta tests: pictures, and a scripted backend.

The pictures carry metadata on purpose (an EXIF description, a PNG text
chunk), each holding :data:`MARK`, so a test of the strip starts from a file
that has something to strip.

:class:`Backend` is the mock inference server. It speaks the contract in
``docs/chartreader-beta.md`` on a loopback port, answers from a script (one
step per request, the last step repeating) and records what it was sent.
"""
from __future__ import annotations

import io
import random
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, List

from aiohttp import web
from aiohttp.test_utils import TestServer
from PIL import Image
from PIL.PngImagePlugin import PngInfo

#: Planted in every fixture's metadata. A cleaned picture must not hold it.
MARK = "MARK-52.3702N-4.8952E-camera-owner"

#: A reply that meets the contract.
GOOD: Dict[str, Any] = {
    "pattern": "Ascending triangle",
    "confidence": 0.72,
    "reason": "Higher lows pressing into a flat resistance.",
    "model": "qwen3-vl-4b",
    "adapter": "chartreader-lora-v0",
    "latency_ms": 412,
}


def _picture(mode: str = "RGB", size=(64, 48)) -> Image.Image:
    img = Image.new(mode, size, (12, 34, 56) if mode == "RGB" else (12, 34, 56, 200))
    for x in range(size[0]):
        img.putpixel((x, (x * 7) % size[1]), (250, 200, 10) if mode == "RGB" else (250, 200, 10, 255))
    return img


def _exif(orientation: int = 1) -> Image.Exif:
    exif = Image.Exif()
    exif[0x010E] = MARK      # ImageDescription
    exif[0x0112] = orientation
    return exif


def jpeg(orientation: int = 1, size=(64, 48)) -> bytes:
    buf = io.BytesIO()
    _picture(size=size).save(buf, "JPEG", quality=90, exif=_exif(orientation))
    return buf.getvalue()


def png() -> bytes:
    info = PngInfo()
    info.add_text("Comment", MARK)
    buf = io.BytesIO()
    _picture("RGBA").save(buf, "PNG", pnginfo=info)
    return buf.getvalue()


def webp() -> bytes:
    buf = io.BytesIO()
    _picture().save(buf, "WEBP", quality=90, exif=_exif())
    return buf.getvalue()


def gif() -> bytes:
    buf = io.BytesIO()
    _picture().convert("P").save(buf, "GIF")
    return buf.getvalue()


def noise_png(side: int = 800) -> bytes:
    """A valid PNG that does not compress: about 1.9 MB at 800 px a side."""
    raw = random.Random(7).randbytes(side * side * 3)
    buf = io.BytesIO()
    Image.frombytes("RGB", (side, side), raw).save(buf, "PNG")
    return buf.getvalue()


class Backend:
    """The mock inference server. ``script`` steps are ``(status, body)`` or
    an ``async def step(request)`` that returns a response."""

    def __init__(self, *script: Any) -> None:
        self.script = list(script) or [(200, GOOD)]
        self.calls: List[Dict[str, Any]] = []
        self.app = web.Application(client_max_size=8 * 1024 * 1024)
        self.app.router.add_post("/v1/chartreader/predict", self._predict)
        self.app.router.add_route("*", "/{tail:.*}", self._elsewhere)
        self.elsewhere: List[str] = []

    async def _predict(self, request: web.Request) -> web.StreamResponse:
        fields: Dict[str, Any] = {}
        reader = await request.multipart()
        async for part in reader:
            fields[str(part.name)] = bytes(await part.read())  # type: ignore[union-attr]
        self.calls.append({"authorization": request.headers.get("Authorization"), "fields": fields})
        step = self.script[min(len(self.calls), len(self.script)) - 1]
        if callable(step):
            return await step(request)
        status, body = step
        if isinstance(body, (dict, list)):
            return web.json_response(body, status=status)
        return web.Response(status=status, body=body, content_type="application/json")

    async def _elsewhere(self, request: web.Request) -> web.Response:
        self.elsewhere.append(request.path)
        return web.json_response(GOOD)


@asynccontextmanager
async def serving(backend: Backend) -> AsyncIterator[str]:
    """The backend's base URL, on 127.0.0.1 and a free port, while it serves."""
    server = TestServer(backend.app, host="127.0.0.1")
    await server.start_server()
    try:
        yield str(server.make_url("")).rstrip("/")
    finally:
        await server.close()
