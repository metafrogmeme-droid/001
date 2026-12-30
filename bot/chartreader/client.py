"""The HTTP contract with the ChartReader inference backend, and its client.

    POST {CHARTREADER_URL}/v1/chartreader/predict
    multipart/form-data: "image" (the file), optional "timeframe", "symbol"
    optional header: Authorization: Bearer {CHARTREADER_TOKEN}

    200 {"pattern": str, "confidence": float 0..1, "reason": str,
         "model": str, "adapter": str, "latency_ms": int}

One attempt has 20 seconds. A timeout, a connection that fails or a 5xx is
tried once more; a 4xx, a redirect and a 200 that breaks the contract are not,
because asking again would get the same answer. A redirect is never followed,
so the token goes nowhere but the configured host. The environment's proxy
variables are not used: the backend is a private machine.

Every failure is a :class:`BackendError` with a ``kind``. Its message is for
the log's reader and never for the person who sent the picture.
"""
from __future__ import annotations

import asyncio
import json
import math
from dataclasses import dataclass
from typing import Any, Optional

import aiohttp

from bot.chartreader.image import CleanImage

PATH = "/v1/chartreader/predict"
TIMEOUT_S = 20.0
RETRIES = 1
#: The reply is six short fields. Anything longer is not this contract.
RESPONSE_MAX = 64 * 1024

TIMEOUT = "timeout"
UNREACHABLE = "unreachable"
HTTP_ERROR = "http_error"
BAD_RESPONSE = "bad_response"

_EXTENSION = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}


class BackendError(Exception):
    def __init__(self, kind: str, detail: str = "", status: Optional[int] = None) -> None:
        super().__init__(f"{kind}: {detail}" if detail else kind)
        self.kind = kind
        self.status = status


@dataclass(frozen=True)
class Prediction:
    pattern: str
    #: The backend model's own score, 0..1. Not a measured hit rate.
    model_confidence: float
    reason: str
    model: str
    adapter: str
    backend_latency_ms: int


def _text(payload: dict, key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise BackendError(BAD_RESPONSE, f"{key} is not a non-empty string")
    return value.strip()


def parse(payload: Any) -> Prediction:
    """The contract's reply, checked field by field."""
    if not isinstance(payload, dict):
        raise BackendError(BAD_RESPONSE, "the reply is not a JSON object")
    score = payload.get("confidence")
    if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score) \
            or not 0.0 <= score <= 1.0:
        raise BackendError(BAD_RESPONSE, "confidence is not a number from 0 to 1")
    latency = payload.get("latency_ms")
    if isinstance(latency, bool) or not isinstance(latency, int) or latency < 0:
        raise BackendError(BAD_RESPONSE, "latency_ms is not a non-negative integer")
    return Prediction(pattern=_text(payload, "pattern"), model_confidence=float(score),
                      reason=_text(payload, "reason"), model=_text(payload, "model"),
                      adapter=_text(payload, "adapter"), backend_latency_ms=latency)


def _form(image: CleanImage, timeframe: str, symbol: str) -> aiohttp.FormData:
    form = aiohttp.FormData()
    form.add_field("image", image.data, filename=f"chart.{_EXTENSION[image.mime]}", content_type=image.mime)
    if timeframe:
        form.add_field("timeframe", timeframe)
    if symbol:
        form.add_field("symbol", symbol)
    return form


async def _attempt(session: aiohttp.ClientSession, url: str, headers: dict, form: aiohttp.FormData) -> Prediction:
    async with session.post(url, data=form, headers=headers, allow_redirects=False) as resp:
        if resp.status != 200:
            raise BackendError(HTTP_ERROR, f"status {resp.status}", status=resp.status)
        body = await resp.content.read(RESPONSE_MAX + 1)
    if len(body) > RESPONSE_MAX:
        raise BackendError(BAD_RESPONSE, "the reply is too long")
    try:
        payload = json.loads(body)
    except ValueError as exc:
        raise BackendError(BAD_RESPONSE, "the reply is not JSON") from exc
    return parse(payload)


def _retryable(error: BackendError) -> bool:
    if error.kind in (TIMEOUT, UNREACHABLE):
        return True
    return error.kind == HTTP_ERROR and error.status is not None and error.status >= 500


async def predict(image: CleanImage, *, url: str, token: str = "", timeframe: str = "", symbol: str = "",
                  timeout_s: float = TIMEOUT_S, retries: int = RETRIES) -> Prediction:
    """Ask the backend at ``url`` to read ``image``. Raises :class:`BackendError`."""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    last = BackendError(UNREACHABLE)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout_s), trust_env=False) as session:
        for _ in range(retries + 1):
            try:
                return await _attempt(session, url.rstrip("/") + PATH, headers, _form(image, timeframe, symbol))
            except BackendError as exc:
                last = exc
            except asyncio.TimeoutError:
                last = BackendError(TIMEOUT)
            except aiohttp.ClientError as exc:
                last = BackendError(UNREACHABLE, type(exc).__name__)
            if not _retryable(last):
                break
    raise last
