"""The settings of the "Why this trade" card, and its one door.

``WhyThisTrade.card_for(key, facts)`` answers the card kept for a signal,
writing it first when the signal has none, or None. It never raises, and it
is never awaited by the code that sends a signal: the caller
(``bot/skills/why_card.py``) schedules it after the signal has gone out.

WHAT IT TAKES TO WRITE A CARD, each read from the environment when asked:

* ``WHY_THIS_TRADE`` on. Off by default, and off nothing here runs.
* a provider: ``WHY_THIS_TRADE_PROVIDER`` is ``kimi`` (the default, also
  when unset) or ``anthropic``. Any other value writes no card. The choice
  is the operator's and it is the only one: a provider that fails is never
  replaced by the other.
* a key for that provider, in its own variable: ``KIMI_K3_API_KEYS``, or
  ``WHY_THIS_TRADE_ANTHROPIC_API_KEY``. Neither borrows the other's.
* a price for the model, in USDT per million tokens
  (``WHY_THIS_TRADE_PRICE_IN_PER_1M_USDT`` / ``..._OUT_...``). There is no
  default: nobody here has read the endpoint's price, and a day's cap in
  USDT cannot be held against a spend nobody can price. Unset means no card,
  said once in the log.
* room under the day's cap (``WHY_THIS_TRADE_DAILY_CAP_USDT``, 2 by
  default), for the most the three calls can cost.
* three answers inside ``WHY_THIS_TRADE_TIMEOUT_SEC`` (8 by default), each
  passing the copy rules. A reply that is not exactly one finished sentence
  of at most 18 words (empty, too long, two sentences, cut off by the output
  limit) is a missing sentence: the card is written with the others, and
  with none at all there is no card.

A value that is set and does not parse turns the card off and is named in
the log: a cap typed wrong is not the default cap.

WHAT A SIGNAL IS BOOKED AT. The most its three calls can cost is reserved
before the first one. Afterwards each call is settled by itself: one that
reported its tokens, to those tokens (an empty reply and a refused sentence
included); one the provider refused before running it (``REFUSED_STATUSES``),
to nothing; one whose cost nobody can read (no usage reported, a timeout, a
server error), left at the most it could have cost. The day's figure is
only ever lowered.

A FAILED CALL IS LOGGED ONCE PER SIGNAL: the provider, the model, and for
each call that failed its exception class and HTTP status. Never a key, a
header or the provider's message.

ONE ATTEMPT PER SIGNAL. The store is claimed before the first call, so a
second request reads the first one's result. Requests that arrive while the
first is still running wait for it.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Mapping, Optional

from bot.compat import UTC
from bot.llm.flags import flag_on
from bot.utils.json_store import UNREADABLE
from bot.why_this_trade import ledger as _ledger
from bot.why_this_trade.card import line_violations, one_sentence
from bot.why_this_trade.client import (
    ANTHROPIC_KEYS_ENV,
    KEYS_ENV,
    AnthropicClient,
    ClientError,
    Completion,
    KimiClient,
    keys_from_env,
)
from bot.why_this_trade.facts import facts_hash, facts_message
from bot.why_this_trade.prompts import (
    AGENTS,
    ANTHROPIC_DEFAULT_MODEL,
    MAX_OUTPUT_TOKENS,
    MODEL,
    PROMPT_HASHES,
    PromptsChanged,
    verified_prompts,
)

logger = logging.getLogger(__name__)

FLAG = "WHY_THIS_TRADE"
CAP_ENV = "WHY_THIS_TRADE_DAILY_CAP_USDT"
TIMEOUT_ENV = "WHY_THIS_TRADE_TIMEOUT_SEC"
PRICE_IN_ENV = "WHY_THIS_TRADE_PRICE_IN_PER_1M_USDT"
PRICE_OUT_ENV = "WHY_THIS_TRADE_PRICE_OUT_PER_1M_USDT"
PROVIDER_ENV = "WHY_THIS_TRADE_PROVIDER"
ANTHROPIC_MODEL_ENV = "WHY_THIS_TRADE_ANTHROPIC_MODEL"

KIMI = "kimi"
ANTHROPIC = "anthropic"
#: The providers a card may be written with. Kimi is the default.
PROVIDERS = (KIMI, ANTHROPIC)
#: What a model id may look like. It is stored with the card and written to
#: the log, so it is held to an id's characters.
_MODEL_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@-]{0,79}")

#: HTTP statuses that say the provider refused the request before running
#: it, so no tokens were used: a bad request, a bad or forbidden key, an
#: unknown model, a rate limit. A call that ends in one is booked at
#: nothing. Every other failure says nothing about what ran, and stays
#: booked at the most the call could have cost.
REFUSED_STATUSES = frozenset({400, 401, 403, 404, 422, 429})

DEFAULT_CAP_USDT = 2.0
DEFAULT_TIMEOUT_SEC = 8.0
MAX_TIMEOUT_SEC = 60.0
#: Tokens a request carries beyond its two texts (roles, separators), added
#: to every call's reservation.
REQUEST_OVERHEAD_TOKENS = 64

# ── why the settings write no card ──────────────────────────────────────────
NO_PRICE = ("no price is set for the model, so the day's cap cannot be held "
            f"({PRICE_IN_ENV}, {PRICE_OUT_ENV})")
BAD_VALUE = "is set and is not a usable number"


def _number(env: Mapping[str, str], name: str, *, default: Optional[float],
            low: float, high: float, zero_ok: bool) -> tuple[Optional[float], bool]:
    """``(value, parsed)``. Unset is the default; set and unusable is
    ``(None, False)``, never the default."""
    raw = str(env.get(name, "") or "").strip()
    if not raw:
        return default, True
    try:
        value = float(raw)
    except ValueError:
        return None, False
    if value != value or value > high or value < low or (value == 0 and not zero_ok):
        return None, False
    return value, True


@dataclass(frozen=True)
class Settings:
    """One reading of the environment. The keys are kept out of ``repr``.

    ``keys`` are the chosen provider's own and ``keys_env`` is the variable
    they were read from. ``provider`` and ``model`` are empty when their
    setting was not understood (the variable is then in ``unparsed``)."""

    enabled: bool
    keys: tuple[str, ...] = field(repr=False)
    cap_usdt: Optional[float]
    timeout_sec: Optional[float]
    price_in: Optional[float]
    price_out: Optional[float]
    unparsed: tuple[str, ...] = ()
    provider: str = KIMI
    model: str = MODEL
    keys_env: str = KEYS_ENV

    def not_ready(self) -> str:
        """Why no card can be written with these settings; empty when one
        can. Names a variable, never a value."""
        if self.unparsed:
            return f"{self.unparsed[0]} {BAD_VALUE}"
        if not self.keys:
            return f"no key in {self.keys_env}"
        if self.price_in is None or self.price_out is None:
            return NO_PRICE
        return ""


def settings_from_env(env: Optional[Mapping[str, str]] = None) -> Settings:
    source = os.environ if env is None else env
    unparsed: list[str] = []

    def read(name: str, **kw: Any) -> Optional[float]:
        value, parsed = _number(source, name, **kw)
        if not parsed:
            unparsed.append(name)
        return value

    # The provider is read by itself and never inferred from which key is
    # set: with both keys present the default is still Kimi.
    provider = str(source.get(PROVIDER_ENV, "") or "").strip().lower() or KIMI
    keys: tuple[str, ...] = ()
    keys_env, model = KEYS_ENV, ""
    if provider == KIMI:
        keys, model = keys_from_env(source, KEYS_ENV), MODEL
    elif provider == ANTHROPIC:
        keys_env = ANTHROPIC_KEYS_ENV
        keys = keys_from_env(source, ANTHROPIC_KEYS_ENV)
        model = (str(source.get(ANTHROPIC_MODEL_ENV, "") or "").strip()
                 or ANTHROPIC_DEFAULT_MODEL)
        if not _MODEL_ID_RE.fullmatch(model):
            unparsed.append(ANTHROPIC_MODEL_ENV)
            model = ""
    else:
        # A provider typed wrong is not the default provider.
        unparsed.append(PROVIDER_ENV)
        provider = ""

    return Settings(
        enabled=flag_on(FLAG, source),
        keys=keys,
        provider=provider,
        model=model,
        keys_env=keys_env,
        cap_usdt=read(CAP_ENV, default=DEFAULT_CAP_USDT, low=0.0,
                      high=1_000_000.0, zero_ok=False),
        timeout_sec=read(TIMEOUT_ENV, default=DEFAULT_TIMEOUT_SEC, low=0.0,
                         high=MAX_TIMEOUT_SEC, zero_ok=False),
        price_in=read(PRICE_IN_ENV, default=None, low=0.0, high=1_000_000.0,
                      zero_ok=True),
        price_out=read(PRICE_OUT_ENV, default=None, low=0.0, high=1_000_000.0,
                       zero_ok=True),
        unparsed=tuple(unparsed),
    )


def call_cost(tokens_in: float, tokens_out: float, settings: Settings) -> float:
    """USDT for one call's tokens at the configured prices."""
    assert settings.price_in is not None and settings.price_out is not None
    return (tokens_in / 1_000_000.0 * settings.price_in
            + tokens_out / 1_000_000.0 * settings.price_out)


def worst_case_cost(system: str, message: str, settings: Settings) -> float:
    """The most one call can cost. A token is at least one byte of text, so
    the two texts' byte length bounds the prompt's tokens from above."""
    prompt_tokens = (len(system.encode("utf-8")) + len(message.encode("utf-8"))
                     + REQUEST_OVERHEAD_TOKENS)
    return call_cost(prompt_tokens, MAX_OUTPUT_TOKENS, settings)


def client_for_settings(settings: Settings) -> Any:
    """The client of the provider the settings name, and of no other."""
    if settings.provider == ANTHROPIC:
        return AnthropicClient(settings.keys, settings.model)
    if settings.provider == KIMI:
        return KimiClient(settings.keys)
    raise ClientError("no_provider")


class WhyThisTrade:
    """The card for a signal, or None."""

    def __init__(self, *, spend: Optional[_ledger.SpendLedger] = None,
                 cards: Optional[_ledger.CardStore] = None,
                 client_factory: Optional[Callable[[Settings], Any]] = None,
                 env: Optional[Mapping[str, str]] = None,
                 now: Optional[Callable[[], datetime]] = None) -> None:
        self._spend = spend
        self._cards = cards
        self._client_factory = client_factory or client_for_settings
        self._env = env
        self._now = now or (lambda: datetime.now(UTC))
        self._client: Any = None
        self._client_made_for: tuple = ()
        self._inflight: dict[str, asyncio.Future] = {}
        self._said: set[str] = set()

    # ── the stores, built on first use ──────────────────────────────────────

    def _spend_ledger(self) -> _ledger.SpendLedger:
        if self._spend is None:
            self._spend = _ledger.SpendLedger(_ledger.spend_path())
        return self._spend

    def _card_store(self) -> _ledger.CardStore:
        if self._cards is None:
            self._cards = _ledger.CardStore(_ledger.cards_path())
        return self._cards

    def _client_for(self, settings: Settings) -> Any:
        """One client per provider, model and set of keys, so the rotation
        carries from one signal to the next. A new one is built only when
        the operator's settings change, never because a call failed."""
        made_for = (settings.provider, settings.model, settings.keys)
        if self._client is None or self._client_made_for != made_for:
            self._client = self._client_factory(settings)
            self._client_made_for = made_for
        return self._client

    def _say_once(self, reason: str) -> None:
        if reason not in self._said:
            self._said.add(reason)
            logger.warning("why-this-trade writes no card: %s", reason)

    # ── the door ────────────────────────────────────────────────────────────

    def enabled(self) -> bool:
        return flag_on(FLAG, self._env)

    def spend_today(self) -> dict:
        """Today's card spend against its cap, for the operator's /costs
        card. Reads the ledger and the settings; writes nothing and calls
        nothing. ``spent_usdt`` and ``signals`` are None unless ``state`` is
        ``read``, and ``cap_usdt`` is None when the variable is set and
        unusable."""
        settings = settings_from_env(self._env)
        day = self._now().date().isoformat()
        state, spent, signals = self._spend_ledger().booked(day)
        return {
            "enabled": settings.enabled,
            "not_ready": settings.not_ready(),
            "cap_usdt": settings.cap_usdt,
            "provider": settings.provider,
            "model": settings.model,
            "day": day,
            "state": state,
            "spent_usdt": spent,
            "signals": signals,
        }

    async def card_for(self, key: str, facts: dict, *,
                       may_write: bool = True) -> Optional[dict]:
        """The ``ready`` card kept for ``key``, written first when the
        signal has none and ``may_write`` allows it. None otherwise. Never
        raises."""
        try:
            if not self.enabled() or not key or not isinstance(facts, dict):
                return None
            running = self._inflight.get(key)
            if running is not None:
                return await asyncio.shield(running)
            future: asyncio.Future = asyncio.get_running_loop().create_future()
            self._inflight[key] = future
            card: Optional[dict] = None
            try:
                card = await self._produce(key, facts, may_write)
            finally:
                self._inflight.pop(key, None)
                if not future.done():
                    future.set_result(card)
            return card
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 -- no card; the signal is untouched
            logger.warning("why-this-trade failed (%s); the signal has no card",
                           type(exc).__name__)
            return None

    async def _produce(self, key: str, facts: dict, may_write: bool) -> Optional[dict]:
        cards = self._card_store()
        state, entry = cards.card_on_file(key)
        if state == UNREADABLE:
            self._say_once("the card store will not read")
            return None
        if entry is not None:
            return entry if entry.get("status") == _ledger.READY else None
        if not may_write:
            return None

        settings = settings_from_env(self._env)
        reason = settings.not_ready()
        if reason:
            self._say_once(reason)
            return None
        assert settings.cap_usdt is not None and settings.timeout_sec is not None
        try:
            prompts = verified_prompts()
        except PromptsChanged as exc:
            self._say_once(f"the {exc.agent} prompt does not match its recorded hash")
            return None
        message = facts_message(facts)
        worst = {a: worst_case_cost(prompts[a], message, settings) for a in AGENTS}
        reserved = sum(worst.values())
        now = self._now()
        day = now.date().isoformat()

        outcome, found = cards.claim(key, now.isoformat())
        if outcome == _ledger.EXISTS:
            return found if found and found.get("status") == _ledger.READY else None
        if outcome != _ledger.CLAIMED:
            return None
        booked = self._spend_ledger().reserve(reserved, settings.cap_usdt, day)
        if booked != _ledger.RESERVED:
            # No call was made: the signal may be asked about again.
            cards.release(key)
            if booked == _ledger.CAP_REACHED:
                self._say_once(f"the day's cap is reached ({day})")
            return None

        client = self._client_for(settings)
        timeout = settings.timeout_sec
        tasks = {agent: asyncio.ensure_future(
            client.complete(prompts[agent], message, timeout=timeout))
            for agent in AGENTS}
        try:
            _, late = await asyncio.wait(tasks.values(), timeout=timeout)
            for task in late:
                task.cancel()
            if late:
                # Let the cancelled calls unwind, for a bounded moment.
                await asyncio.wait(late, timeout=1.0)
        except asyncio.CancelledError:
            for task in tasks.values():
                task.cancel()
            raise

        # Each call is read by itself: its answer, why it has none, and what
        # it is booked at.
        answers: dict[str, Completion] = {}
        failed: dict[str, str] = {}
        costs: dict[str, float] = {}
        error = ""
        timed_out = False
        for agent in AGENTS:
            task = tasks[agent]
            costs[agent] = worst[agent]
            if task in late or task.cancelled():
                # Cut off: what the call cost is unknown, so it stays booked
                # at the most it could have cost.
                timed_out = True
                failed[agent] = f"no answer inside {timeout:g}s"
                continue
            raised = task.exception()
            if raised is not None:
                kind = (raised.kind if isinstance(raised, ClientError)
                        else type(raised).__name__)
                status = raised.status if isinstance(raised, ClientError) else None
                if status is None:
                    failed[agent] = f"{kind}, no HTTP status"
                    error = error or f"error:{kind}"
                else:
                    failed[agent] = f"{kind}, HTTP {status}"
                    error = error or f"error:{kind}:{status}"
                    if status in REFUSED_STATUSES:
                        costs[agent] = 0.0
                continue
            answer = task.result()
            if not isinstance(answer, Completion):
                failed[agent] = "an answer of the wrong shape"
                error = error or "error:answer_shape"
                continue
            answers[agent] = answer
            if answer.tokens_in is not None and answer.tokens_out is not None:
                costs[agent] = call_cost(answer.tokens_in, answer.tokens_out, settings)
        # ``settle`` only ever lowers the day's figure: a sum at or above
        # the reservation leaves it where it was.
        self._spend_ledger().settle(reserved, sum(costs.values()), day)

        if failed:
            logger.warning(
                "why-this-trade: no card, %s (%s) did not answer every call: %s",
                settings.provider, settings.model,
                "; ".join(f"{agent}: {why}" for agent, why in failed.items()))
            cards.finish(key, self._failed(now, "timeout" if timed_out else error))
            return None

        lines: dict[str, str] = {}
        omitted: dict[str, str] = {}
        for agent in AGENTS:
            answer = answers[agent]
            # Not one usable sentence: the role shows none and the card goes on.
            if not answer.text.strip():
                omitted[agent] = "empty"
                continue
            if answer.cut_off:
                # Stopped by the output limit: whatever it ends with, it is
                # not the sentence the model was writing.
                omitted[agent] = "cut_off"
                continue
            line, why = one_sentence(answer.text)
            if line is None:
                omitted[agent] = why
                continue
            broken = line_violations(line, message=message,
                                     asset_words=list(facts.get("asset_words") or ()))
            if broken:
                cards.finish(key, self._failed(
                    now, f"copy:{agent}:{'+'.join(broken)}"))
                return None
            lines[agent] = line
        if not lines:
            cards.finish(key, self._failed(now, "copy:no_sentence"))
            return None

        card = {
            "status": _ledger.READY,
            "created_at": now.isoformat(),
            "provider": settings.provider,
            "model": settings.model,
            "prompt_hashes": dict(PROMPT_HASHES),
            "facts_sha256": facts_hash(facts),
            "pair": str(facts.get("pair") or ""),
            "side": str(facts.get("side") or ""),
            "lines": lines,
            "omitted": omitted,
        }
        if not cards.finish(key, card):
            # Not kept, so not shown: a card nobody can read back for the
            # web view is not the signal's card.
            return None
        return card

    @staticmethod
    def _failed(now: datetime, reason: str) -> dict:
        return {"status": _ledger.FAILED, "created_at": now.isoformat(),
                "reason": reason}


#: The bot process's own service. Built here, used only by the Telegram
#: sender and the /costs card; it opens no file until one of them asks.
SERVICE = WhyThisTrade()
