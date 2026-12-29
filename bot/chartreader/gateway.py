"""The website's door to the ChartReader beta, on the bot's gateway.

    POST /gateway/chartreader/predict
    {"telegram_id": "<telegram id>" | "web:<n>", "image_b64": "<base64>",
     "timeframe": "4h", "symbol": "BTC/USDT"}        (the last two optional)

The website server calls it for a signed-in member, behind the gateway's
shared secret (``bot/web/user_gateway.py`` mounts it and owns that check). The
picture travels this way because the inference backend is on a private
network that the bot's machine can reach and the public web host cannot.

    404 {"error": "not_found"}     the flag is off, or the caller is outside the allowlist
    400 {"error": "bad_request"}   no identity, no picture, or not JSON
    200 {"state": ..., "lines": [...]}   the reading, whatever its state; the
                                   lines are the ones Telegram prints, label first

The handler reads the request and nothing else. It never reads
``request.app``, which is where the gateway keeps the engine and the Telegram
handler.
"""
from __future__ import annotations

import base64
import binascii
import json
import re
from typing import Optional

from aiohttp import web

from bot.chartreader import image, reader, settings

#: Base64 of 5 MB is 6,990,508 characters; the rest is room for the JSON around it.
BODY_MAX = 7_200_000

_IDENTITY = re.compile(r"[0-9]{1,20}|web:[0-9]{1,19}", re.ASCII)


def _not_found() -> web.Response:
    return web.json_response({"error": "not_found"}, status=404)


def _bad_request() -> web.Response:
    return web.json_response({"error": "bad_request"}, status=400)


async def _bounded_body(request: web.Request) -> Optional[bytes]:
    """The body, or None once it passes :data:`BODY_MAX`.

    Read from the stream and counted here. ``request.read()`` would stop at
    aiohttp's default of 1 MiB, which a phone screenshot is over.
    """
    chunks = []
    size = 0
    async for chunk in request.content.iter_chunked(64 * 1024):
        size += len(chunk)
        if size > BODY_MAX:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def _hint(body: dict, key: str) -> str:
    value = body.get(key)
    return value if isinstance(value, str) else ""


async def handle_predict(request: web.Request) -> web.Response:
    if not settings.flag_on():
        return _not_found()
    raw = await _bounded_body(request)
    if raw is None:
        return web.json_response(reader.refused_image(image.TOO_LARGE).as_dict())
    try:
        body = json.loads(raw)
    except ValueError:
        return _bad_request()
    if not isinstance(body, dict):
        return _bad_request()
    who = body.get("telegram_id")
    if not isinstance(who, str) or not _IDENTITY.fullmatch(who):
        return _bad_request()
    if not settings.in_beta(who):
        return _not_found()
    encoded = body.get("image_b64")
    if not isinstance(encoded, str) or not encoded:
        return _bad_request()
    try:
        picture = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        return _bad_request()
    reading = await reader.read_chart(who, picture, timeframe=_hint(body, "timeframe"),
                                      symbol=_hint(body, "symbol"))
    if reading.state in (reader.OFF, reader.NOT_IN_BETA):
        return _not_found()
    return web.json_response(reading.as_dict())
