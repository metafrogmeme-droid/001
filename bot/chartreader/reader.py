"""One ChartReader read, from picture to reply, and the reply's wording.

Both doors (Telegram and the website's gateway route) call :func:`read_chart`
and print the :class:`Reading` it returns, so there is one order of checks and
one set of sentences:

    the flag -> the allowlist -> a backend is configured -> the picture
    -> the user's limits -> the backend

A request is spent only when the backend is about to be asked, so a closed
flag, an unset backend and a refused picture cost the user nothing, and an
attempt that reached the worker counts even when the worker fails.

Every reply starts with :data:`LABEL`. The log line holds the outcome, the
hash of the picture that was sent, the pattern, the model's confidence and the
backend call's latency. It holds no user id, no caption and no picture.
"""
from __future__ import annotations

import asyncio
import html
import logging
import math
import re
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from bot.chartreader import client, image, limits, settings

#: The first line of every reply, on Telegram and on the page.
LABEL = "🧪 Experimental ChartReader beta, not trading advice"

READ = "read"
OFF = "off"
NOT_IN_BETA = "not_in_beta"
OFFLINE = "offline"
RATE_LIMITED = "rate_limited"
BAD_IMAGE = "bad_image"
BACKEND_ERROR = "backend_error"

PATTERN_MAX = 80
REASON_MAX = 240

_IMAGE_SENTENCES = {
    image.EMPTY: "That file is empty.",
    image.TOO_LARGE: "That picture is over the 5 MB limit.",
    image.UNSUPPORTED: "That file is not a JPG, PNG or WebP picture.",
    image.UNREADABLE: "That picture could not be opened.",
    image.TOO_MANY_PIXELS: "That picture has too many pixels to read.",
}
_BACKEND_SENTENCES = {
    client.TIMEOUT: "The beta backend did not answer in time. Nothing was read. Try again later.",
    client.UNREACHABLE: "The beta backend could not be reached. Nothing was read. Try again later.",
    client.HTTP_ERROR: "The beta backend answered with an error. Nothing was read. Try again later.",
    client.BAD_RESPONSE: "The beta backend sent an answer that could not be read. Nothing was read.",
}
_BACKEND_FALLBACK = "The beta backend failed. Nothing was read. Try again later."

_TIMEFRAME = re.compile(r"[0-9]{1,3}[mhdwM]", re.ASCII)
_SYMBOL = re.compile(r"[A-Z0-9]{1,15}(?:[/:_-][A-Z0-9]{1,15})?", re.ASCII)

#: One limiter for both doors, so a user has one allowance, not one per door.
LIMITER = limits.Limiter()

log = logging.getLogger("runeclaw.chartreader")

Predict = Callable[..., Awaitable[client.Prediction]]


@dataclass(frozen=True)
class Reading:
    """What one request is answered with. ``message`` is the sentence for
    every state but ``read``, which has the three fields instead."""

    state: str
    message: str = ""
    pattern: str = ""
    confidence_pct: Optional[int] = None
    reason: str = ""

    def lines(self) -> List[str]:
        if self.state != READ:
            return [LABEL, self.message]
        return [
            LABEL,
            f"Pattern: {self.pattern}",
            # The backend model's own score. No curve has mapped it to outcomes.
            f"Confidence: {self.confidence_pct}% (model score, uncalibrated)",
            f"Reason: {self.reason}",
        ]

    def text(self) -> str:
        return "\n".join(self.lines())

    def html(self) -> str:
        """For Telegram's HTML parse mode: the model's words are escaped."""
        return "\n".join(html.escape(line) for line in self.lines())

    def as_dict(self) -> Dict[str, Any]:
        """For the website: the state, and the same lines Telegram prints."""
        return {"state": self.state, "lines": self.lines()}


def _one_line(text: str, limit: int) -> str:
    flat = " ".join("".join(ch if ch.isprintable() else " " for ch in text).split())
    return flat if len(flat) <= limit else flat[:limit - 1].rstrip() + "…"


def timeframe_hint(raw: str) -> str:
    """``4h``, ``15m``, ``1d``, ``1w``, ``1M``; ``""`` for anything else."""
    value = str(raw or "").strip()
    if value[-1:] in ("H", "D", "W"):
        value = value[:-1] + value[-1].lower()
    return value if _TIMEFRAME.fullmatch(value) else ""


def symbol_hint(raw: str) -> str:
    """``BTC`` or ``BTC/USDT``, upper-cased; ``""`` for anything else."""
    value = str(raw or "").strip().upper()
    return value if _SYMBOL.fullmatch(value) else ""


def _wait(seconds: float) -> str:
    def count(n: int, unit: str) -> str:
        return f"{n} {unit}" if n == 1 else f"{n} {unit}s"

    if seconds < 90:
        return count(max(1, math.ceil(seconds)), "second")
    if seconds < 90 * 60:
        return "about " + count(math.ceil(seconds / 60), "minute")
    return "about " + count(math.ceil(seconds / 3600), "hour")


def refused_image(code: str) -> Reading:
    return Reading(BAD_IMAGE, _IMAGE_SENTENCES.get(code, _IMAGE_SENTENCES[image.UNREADABLE]))


def download_failed() -> Reading:
    return Reading(BAD_IMAGE, "That picture could not be downloaded from Telegram. Please send it again.")


def _rate_limited(refusal: limits.Refusal, daily: int, gap: float) -> Reading:
    if refusal.kind == limits.GAP:
        return Reading(RATE_LIMITED, f"One chart every {gap:g} seconds, please. "
                                     f"Try again in {_wait(refusal.retry_after_s)}.")
    return Reading(RATE_LIMITED, f"That is {daily} chart reads in 24 hours, the beta's limit. "
                                 f"Try again in {_wait(refusal.retry_after_s)}.")


def _closed(user: str) -> Optional[Reading]:
    """The three checks that need no picture, or None when all pass."""
    if not settings.flag_on():
        return Reading(OFF, "ChartReader beta is not on.")
    if not settings.in_beta(user):
        return Reading(NOT_IN_BETA, "ChartReader beta is not open to this account.")
    if not settings.backend_url():
        return Reading(OFFLINE, "Beta backend offline. Nothing was read.")
    return None


def precheck(user: str, declared_size: Optional[int] = None) -> Optional[Reading]:
    """What can be refused before a picture is downloaded, or None. Spends nothing."""
    early = _closed(user)
    if early is not None:
        return early
    if declared_size is not None and declared_size > image.MAX_BYTES:
        return refused_image(image.TOO_LARGE)
    daily, gap = settings.daily_limit(), settings.min_gap_seconds()
    refusal = LIMITER.refusal(user, daily, gap)
    return None if refusal is None else _rate_limited(refusal, daily, gap)


async def _ask(picture: image.CleanImage, timeframe: str, symbol: str,
               predict: Optional[Predict]) -> Tuple[Reading, str, Optional[client.Prediction]]:
    """The backend's answer as a reading, the outcome for the log, and the prediction."""
    ask = predict if predict is not None else client.predict
    try:
        got = await ask(picture, url=settings.backend_url(), token=settings.backend_token(),
                        timeframe=timeframe_hint(timeframe), symbol=symbol_hint(symbol))
    except client.BackendError as exc:
        return (Reading(BACKEND_ERROR, _BACKEND_SENTENCES.get(exc.kind, _BACKEND_FALLBACK)),
                f"{BACKEND_ERROR}/{exc.kind}", None)
    except Exception as exc:  # noqa: BLE001 - the person is told a sentence, the log the class
        return Reading(BACKEND_ERROR, _BACKEND_FALLBACK), f"{BACKEND_ERROR}/{type(exc).__name__}", None
    reading = Reading(READ, pattern=_one_line(got.pattern, PATTERN_MAX),
                      confidence_pct=min(100, max(0, round(got.model_confidence * 100))),
                      reason=_one_line(got.reason, REASON_MAX))
    return reading, READ, got


async def read_chart(user: str, raw: bytes, *, timeframe: str = "", symbol: str = "",
                     predict: Optional[Predict] = None) -> Reading:
    """Read one chart picture for ``user``. Never raises; always a :class:`Reading`."""
    sha: Optional[str] = None
    got: Optional[client.Prediction] = None
    latency_ms: Optional[int] = None
    reading = _closed(user)
    outcome = reading.state if reading is not None else ""
    if reading is None:
        try:
            picture = await asyncio.to_thread(image.clean, raw)
        except image.ImageRefused as exc:
            reading, outcome = refused_image(exc.code), f"{BAD_IMAGE}/{exc.code}"
        else:
            sha = picture.sha256
            daily, gap = settings.daily_limit(), settings.min_gap_seconds()
            refusal = LIMITER.take(user, daily, gap)
            if refusal is not None:
                reading, outcome = _rate_limited(refusal, daily, gap), f"{RATE_LIMITED}/{refusal.kind}"
            else:
                started = time.monotonic()
                reading, outcome, got = await _ask(picture, timeframe, symbol, predict)
                latency_ms = round((time.monotonic() - started) * 1000)
    log.info("chartreader outcome=%s hash=%s pattern=%r confidence=%s latency_ms=%s", outcome, sha,
             reading.pattern if got is not None else None,
             got.model_confidence if got is not None else None, latency_ms)
    return reading
