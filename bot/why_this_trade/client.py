"""The one outbound call of the "Why this trade" card, to one of two providers.

* ``KimiClient``: an OpenAI-compatible chat completion to ``prompts.MODEL``
  at ``prompts.BASE_URL``, temperature ``prompts.TEMPERATURE``. Keys from
  ``KIMI_K3_API_KEYS``. The default.
* ``AnthropicClient``: the Anthropic Messages API through the ``anthropic``
  SDK. Keys from ``WHY_THIS_TRADE_ANTHROPIC_API_KEY``, the card's own
  variable, so it never spends the key the analysis runs on. Thinking is
  switched off, so the output limit is the sentence's and not the model's
  reasoning. A temperature is sent only to a model that takes one
  (``sends_temperature``).

The operator's setting picks one (``service.settings_from_env``). Nothing
here tries the other when a call fails.

A KEY IS NEVER LOGGED OR ECHOED. Nothing here logs. ``repr`` of a client
says how many keys it holds. A failed call raises :class:`ClientError`
carrying the failing exception's CLASS and its HTTP status code when it has
one, and nothing else: a provider error can quote the request it refused,
headers included, so its text and its chain are dropped here.

ONE CALL IS ONE REQUEST. The SDK's own retries are off (``max_retries=0``)
and a failed call is not tried again with the next key, because a signal may
cost three calls and no more.

AN ANSWER WITH NO TEXT IS STILL AN ANSWER. The request ran and was billed,
so its token counts are kept and the caller decides what an empty reply
means. A reply the output limit stopped is marked ``cut_off``.

The SDK client is built for the call and closed after it, so it is always
used on the event loop that made it.
"""
from __future__ import annotations

import asyncio
import os
import re
import threading
from typing import Any, Callable, Mapping, NamedTuple, Optional, Sequence

from bot.llm.usage import usage_pair
from bot.why_this_trade.prompts import BASE_URL, MAX_OUTPUT_TOKENS, MODEL, TEMPERATURE

#: The environment variable the Kimi keys are read from, comma-separated.
KEYS_ENV = "KIMI_K3_API_KEYS"
#: The Anthropic provider's own key variable (one key, or several
#: comma-separated). Not ``ANTHROPIC_API_KEY``: that one is the analysis's.
ANTHROPIC_KEYS_ENV = "WHY_THIS_TRADE_ANTHROPIC_API_KEY"

#: The finish reasons that mean "the output limit stopped this reply":
#: ``length`` on an OpenAI-compatible endpoint, ``max_tokens`` on Anthropic's.
#: Both are read from both, because a compatible endpoint may pass the
#: other provider's word through.
CUT_OFF_REASONS = frozenset({"length", "max_tokens"})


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
    exception's class name, or a short word of this module's own.
    ``status`` is its HTTP status code, or None when it had none.

    Only a real integer in the HTTP range is kept as a status: anything else
    an SDK error holds on that attribute is somebody's text, and text is
    what this module does not pass on."""

    def __init__(self, kind: str, status: object = None) -> None:
        self.kind = str(kind)
        self.status: Optional[int] = (
            status if type(status) is int and 100 <= status <= 599 else None)
        super().__init__(self.kind if self.status is None
                         else f"{self.kind}:{self.status}")


def keys_from_env(env: Optional[Mapping[str, str]] = None,
                  name: str = KEYS_ENV) -> tuple[str, ...]:
    """The keys in the variable ``name``, in order, blanks and repeats
    dropped. An empty tuple when there is none."""
    source = os.environ if env is None else env
    seen: list[str] = []
    for part in str(source.get(name, "") or "").split(","):
        key = part.strip()
        if key and key not in seen:
            seen.append(key)
    return tuple(seen)


_CLAUDE_VERSION_RE = re.compile(r"^claude-(?:opus|sonnet|haiku)-(\d+)(?:-(\d{1,2}))?(?:-|$)")


def sends_temperature(model: str) -> bool:
    """Whether ``model`` is a Claude model that accepts ``temperature``.

    Claude 4.6 and earlier take one. Opus 4.7 and later, and every model
    numbered 5, answer 400 to a temperature other than their default. A name
    this cannot read is sent none: the request still runs, at the model's
    default, where a refused parameter would be no card at all.
    """
    match = _CLAUDE_VERSION_RE.match(str(model or ""))
    if match is None:
        return False
    # "claude-opus-5" has no second number: it is 5.0, the first of its line.
    minor = int(match.group(2)) if match.group(2) else 0
    return (int(match.group(1)), minor) <= (4, 6)


def _default_sdk(**kwargs: Any) -> Any:
    from openai import AsyncOpenAI

    return AsyncOpenAI(**kwargs)


def _default_anthropic_sdk(**kwargs: Any) -> Any:
    from anthropic import AsyncAnthropic

    return AsyncAnthropic(**kwargs)


async def _close(sdk: Any) -> None:
    """Close the SDK client. An answer already read is kept if this fails."""
    close = getattr(sdk, "close", None)
    if close is None:
        return
    try:
        await close()
    except Exception:  # noqa: BLE001 -- closing is housekeeping
        pass


class _RotatingClient:
    """The part both providers share: the keys take turns, one request per
    call, and a failure leaves here as its class and status."""

    def __init__(self, keys: Sequence[str],
                 sdk_factory: Callable[..., Any]) -> None:
        self._keys = tuple(k for k in keys if k)
        if not self._keys:
            raise ClientError("no_key")
        self._sdk_factory = sdk_factory
        self._turn = 0
        self._lock = threading.Lock()

    def _next_key(self) -> str:
        with self._lock:
            key = self._keys[self._turn % len(self._keys)]
            self._turn += 1
        return key

    async def _ask(self, sdk: Any, system: str, user: str) -> tuple[Any, object, object]:
        """``(response, text, finish reason)`` from one request."""
        raise NotImplementedError

    def _sdk_for(self, key: str, timeout: float) -> Any:
        raise NotImplementedError

    async def complete(self, system: str, user: str, *, timeout: float) -> Completion:
        """One request with the next key. Raises :class:`ClientError`."""
        key = self._next_key()
        try:
            sdk = self._sdk_for(key, timeout)
            try:
                response, text, finish = await self._ask(sdk, system, user)
            finally:
                await _close(sdk)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 -- the class and status, never the text
            raise ClientError(type(exc).__name__,
                              getattr(exc, "status_code", None)) from None
        pair = usage_pair(response)
        return Completion(text if isinstance(text, str) and text.strip() else "",
                          None if pair is None else pair[0],
                          None if pair is None else pair[1],
                          finish in CUT_OFF_REASONS)


class KimiClient(_RotatingClient):
    """``complete(system, user, timeout=...)`` against the Kimi endpoint."""

    def __init__(self, keys: Sequence[str],
                 sdk_factory: Optional[Callable[..., Any]] = None) -> None:
        super().__init__(keys, sdk_factory or _default_sdk)

    def __repr__(self) -> str:
        return f"KimiClient(keys={len(self._keys)})"

    def _sdk_for(self, key: str, timeout: float) -> Any:
        return self._sdk_factory(api_key=key, base_url=BASE_URL,
                                 max_retries=0, timeout=timeout)

    async def _ask(self, sdk: Any, system: str, user: str) -> tuple[Any, object, object]:
        response = await sdk.chat.completions.create(
            model=MODEL,
            temperature=TEMPERATURE,
            max_tokens=MAX_OUTPUT_TOKENS,
            messages=[{"role": "system", "content": system},
                      {"role": "user", "content": user}],
        )
        choice = response.choices[0]
        return response, choice.message.content, getattr(choice, "finish_reason", None)


class AnthropicClient(_RotatingClient):
    """``complete(system, user, timeout=...)`` against the Anthropic Messages
    API, for the model the operator named."""

    def __init__(self, keys: Sequence[str], model: str,
                 sdk_factory: Optional[Callable[..., Any]] = None) -> None:
        super().__init__(keys, sdk_factory or _default_anthropic_sdk)
        self._model = str(model)

    def __repr__(self) -> str:
        return f"AnthropicClient(keys={len(self._keys)}, model={self._model!r})"

    def _sdk_for(self, key: str, timeout: float) -> Any:
        return self._sdk_factory(api_key=key, max_retries=0, timeout=timeout)

    async def _ask(self, sdk: Any, system: str, user: str) -> tuple[Any, object, object]:
        request: dict[str, Any] = {
            "model": self._model,
            "max_tokens": MAX_OUTPUT_TOKENS,
            "system": system,
            "messages": [{"role": "user", "content": user}],
            # Off, not "low": a model that reasons first can spend the whole
            # output limit before it writes a word (30 December 2026: seven
            # empty replies in twelve). A model that cannot switch thinking
            # off answers 400, which is no card, and says so in the log.
            "thinking": {"type": "disabled"},
        }
        if sends_temperature(self._model):
            request["temperature"] = TEMPERATURE
        response = await sdk.messages.create(**request)
        finish = getattr(response, "stop_reason", None)
        if finish == "refusal":
            # What a refusal says is not an explanation of the signal.
            return response, "", finish
        text = "".join(
            block.text for block in (getattr(response, "content", None) or ())
            if getattr(block, "type", None) == "text"
            and isinstance(getattr(block, "text", None), str))
        return response, text, finish
