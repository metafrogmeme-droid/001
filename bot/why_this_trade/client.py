"""The one outbound call of the "Why this trade" card.

An OpenAI-compatible chat completion to ``prompts.MODEL`` at
``prompts.BASE_URL``, temperature ``prompts.TEMPERATURE``. The keys come from
``KIMI_K3_API_KEYS`` (comma-separated) and are used in rotation, one per
call.

A KEY IS NEVER LOGGED OR ECHOED. Nothing here logs. ``repr`` of a client
says how many keys it holds. A failed call raises :class:`ClientError`
carrying the failing exception's CLASS and nothing else: a provider error can
quote the request it refused, headers included, so its text and its chain
are dropped here.

ONE CALL IS ONE REQUEST. The SDK's own retries are off (``max_retries=0``)
and a failed call is not tried again with the next key, because a signal may
cost three calls and no more.

The SDK client is built for the call and closed after it, so it is always
used on the event loop that made it.
"""
from __future__ import annotations

import asyncio
import os
import threading
from typing import Any, Callable, Mapping, NamedTuple, Optional, Sequence

from bot.llm.usage import usage_pair
from bot.why_this_trade.prompts import BASE_URL, MAX_OUTPUT_TOKENS, MODEL, TEMPERATURE

#: The environment variable the keys are read from, comma-separated.
KEYS_ENV = "KIMI_K3_API_KEYS"


class Completion(NamedTuple):
    """One answer. The token counts are the provider's own, or None when the
    response reported no usage: unmeasured, which is not zero.

    ``text`` is ``""`` when the model replied with no text: the call was made
    and billed, so it is an answer with its cost, not an error. ``cut_off``
    says the reply was stopped by the output limit (``MAX_OUTPUT_TOKENS``),
    so its text ends wherever the limit fell."""

    text: str
    tokens_in: Optional[int]
    tokens_out: Optional[int]
    cut_off: bool = False


class ClientError(RuntimeError):
    """A call that did not produce an answer. ``kind`` is the failing
    exception's class name, or a short word of this module's own."""

    def __init__(self, kind: str) -> None:
        self.kind = str(kind)
        super().__init__(self.kind)


def keys_from_env(env: Optional[Mapping[str, str]] = None) -> tuple[str, ...]:
    """The keys in ``KIMI_K3_API_KEYS``, in order, blanks and repeats
    dropped. An empty tuple when there is none."""
    source = os.environ if env is None else env
    seen: list[str] = []
    for part in str(source.get(KEYS_ENV, "") or "").split(","):
        key = part.strip()
        if key and key not in seen:
            seen.append(key)
    return tuple(seen)


def _default_sdk(**kwargs: Any) -> Any:
    from openai import AsyncOpenAI

    return AsyncOpenAI(**kwargs)


async def _close(sdk: Any) -> None:
    """Close the SDK client. An answer already read is kept if this fails."""
    close = getattr(sdk, "close", None)
    if close is None:
        return
    try:
        await close()
    except Exception:  # noqa: BLE001 -- closing is housekeeping
        pass


class KimiClient:
    """The keys in rotation, and the call."""

    def __init__(self, keys: Sequence[str], *,
                 sdk_factory: Optional[Callable[..., Any]] = None) -> None:
        self._keys = tuple(k for k in keys if k)
        if not self._keys:
            raise ClientError("no_key")
        self._sdk_factory = sdk_factory or _default_sdk
        self._turn = 0
        self._lock = threading.Lock()

    def __repr__(self) -> str:
        return f"KimiClient(keys={len(self._keys)})"

    def _next_key(self) -> str:
        with self._lock:
            key = self._keys[self._turn % len(self._keys)]
            self._turn += 1
        return key

    async def complete(self, system: str, user: str, *, timeout: float) -> Completion:
        """One request with the next key. Raises :class:`ClientError`."""
        key = self._next_key()
        try:
            sdk = self._sdk_factory(api_key=key, base_url=BASE_URL,
                                    max_retries=0, timeout=timeout)
            try:
                response = await sdk.chat.completions.create(
                    model=MODEL,
                    temperature=TEMPERATURE,
                    max_tokens=MAX_OUTPUT_TOKENS,
                    messages=[{"role": "system", "content": system},
                              {"role": "user", "content": user}],
                )
            finally:
                await _close(sdk)
            choice = response.choices[0]
            text = choice.message.content
            cut_off = getattr(choice, "finish_reason", None) == "length"
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 -- the class, never the text
            raise ClientError(type(exc).__name__) from None
        pair = usage_pair(response)
        return Completion(text if isinstance(text, str) and text.strip() else "",
                          None if pair is None else pair[0],
                          None if pair is None else pair[1], cut_off)
