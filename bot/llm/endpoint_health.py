"""Which LLM endpoints are failing, so a dead one is paused, not asked again.

The week to 7 December 2026 the self-hosted endpoint behind its Cloudflare
tunnel answered 530 to every call (about 6,000 failures) and the operator's
Anthropic key answered a 400 `invalid_request_error` saying its usage limit
was reached (about 1,500). Nothing remembered either failure. Every chat
message and every analysis asked both again, waited for both to fail, wrote
both errors to the log, and then told the reader to try again in a minute.

This registry remembers, per endpoint. An endpoint is a provider, a host, a
key and a model: two keys on one provider are two allowances, and one key on
two hosts is two routes, so neither may pause the other.

THE BREAKER, PER ENDPOINT. Failures in a row open it, how many depending on
what the failure reads as (`failure_cause.cause_of`, the reading every LLM
card already uses): two network failures, because one dropped connection is
weather; one spent allowance, rejected key or missing model, because each of
those fails every later call the same way until a person acts; three that
read as nothing known. An open endpoint is skipped without a call. When its
pause is over, ONE call goes through as a probe. A probe that fails doubles
the pause, up to a cap; any answer closes the breaker and forgets the
backoff, so the next outage starts at the first pause again.

WHAT IS HELD AGAINST AN ENDPOINT. Only an error that came from it: an
exception raised by an LLM SDK or an HTTP client, a timeout, a refused
connection. An exception raised by this codebase (a `KeyError` reading a
reply, a refusal re-raised as `RuntimeError`) is released, not judged. So is
a call the caller itself cut short: a chat whose deadline clamped an attempt
below the endpoint's own timeout gave up; the endpoint did not fail.

WHAT IS PUBLISHED. Counts, a state, a cause word and the time to the next
try, under a `provider/model` label. Never error text, never a key or a
fingerprint of one, never a host, never a request body. The last error's text
is kept, cut to 200 characters, for the one reader that already shows the
operator an error: the analyzer's degraded card, which reads why a paused
primary was paused. It is never logged here and never in `snapshot()`.

A member's own key (BYOK) is never put through this registry. It is theirs:
pausing it would pause it for nobody else, and counting it would publish
something about their key to the operator's /metrics.
"""

from __future__ import annotations

import hashlib
import logging
import math
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

from bot.llm import failure_cause as _fc

CLOSED = "closed"    # asked as usual
OPEN = "open"        # paused: skipped without a call until its retry time
PROBING = "probing"  # one call is out to see whether it answers again

#: cause -> (judged failures in a row that pause it, first pause s, longest pause s)
POLICY: dict[str, tuple[int, float, float]] = {
    _fc.NETWORK: (2, 30.0, 600.0),
    _fc.QUOTA: (1, 600.0, 3600.0),
    _fc.AUTH: (1, 600.0, 3600.0),
    _fc.MODEL: (1, 600.0, 3600.0),
    _fc.UNKNOWN: (3, 30.0, 600.0),
    _fc.UNRECORDED: (3, 30.0, 600.0),
}

#: A probe that has not reported after this long no longer holds the endpoint
#: shut: the next caller probes in its place. Longer than any chat deadline
#: and any analysis timeout, so a probe still running is never replaced.
PROBE_STALE_S = 120.0

#: Packages whose exceptions come from the far side of the wire. Matched on
#: the top-level module of the exception's class, which is where each SDK
#: defines its errors (`openai._exceptions`, `anthropic._exceptions`, ...).
_ENDPOINT_PACKAGES = frozenset({
    "openai", "anthropic", "httpx", "httpcore", "aiohttp", "google", "groq",
    "mistralai",
})

#: How long a kept error may be. The same cut the analyzer's walk applies.
_ERROR_CUT = 200


def describe(exc: BaseException) -> str:
    """`ClassName: message`. The class carries what an empty message drops:
    `str(asyncio.TimeoutError())` is "", which reads as no error at all."""
    return f"{type(exc).__name__}: {exc}"


def is_endpoint_error(exc: BaseException) -> bool:
    """True when the endpoint, not this codebase, raised ``exc``."""
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    module = getattr(type(exc), "__module__", "") or ""
    return module.split(".", 1)[0] in _ENDPOINT_PACKAGES


def _provider_value(cfg) -> str:
    provider = getattr(cfg, "provider", "")
    return str(getattr(provider, "value", provider) or "")


def _host(cfg) -> str:
    """The base URL as a key, an empty one meaning the catalogue's: the chain
    builds a provider with the catalogue URL and the tier resolver with none,
    and both reach the same API with the same key."""
    url = str(getattr(cfg, "base_url", "") or "").strip()
    if not url:
        try:
            from bot.llm.provider import PROVIDER_CATALOG
            url = str(PROVIDER_CATALOG.get(cfg.provider, {}).get("base_url") or "")
        except Exception:
            url = ""
    return url.rstrip("/").lower()


def endpoint_key(cfg, model: Optional[str] = None) -> tuple[str, str, str, str]:
    """(provider, host, key digest, model). The digest never leaves this
    module: it tells two keys apart and is published nowhere."""
    api_key = str(getattr(cfg, "api_key", "") or "")
    digest = hashlib.sha256(api_key.encode()).hexdigest()[:16] if api_key else ""
    return (_provider_value(cfg), _host(cfg), digest,
            str(model if model is not None else getattr(cfg, "model", "") or ""))


@dataclass
class _Endpoint:
    label: str
    provider: str
    state: str = CLOSED
    streak: int = 0              # judged failures in a row
    step: int = 0                # pauses since the last answer: the backoff
    open_until: float = 0.0
    probe_since: float = 0.0
    cause: Optional[str] = None  # what the last judged failure read as
    last_error: str = ""         # its text, cut; never logged or published
    calls: int = 0
    ok: int = 0
    failed: dict[str, int] = field(default_factory=dict)
    not_judged: int = 0
    skipped: int = 0
    pauses: int = 0              # every pause since start
    skipped_this_pause: int = 0  # for the line logged when it answers again


class EndpointPaused(Exception):
    """Raised by a caller that found its endpoint paused. Its text is fixed
    and carries no figure: the reason is on `.last_error`, for the one card
    that shows the operator an error."""

    def __init__(self, gate: "Gate"):
        super().__init__("endpoint paused after recent failures")
        self.gate = gate
        self.last_error = gate.last_error


class Gate:
    """One admission. Report it once: `answered()`, `failed(exc)` or `release()`.
    The first report counts; later ones, and any report on a refused gate,
    do nothing."""

    __slots__ = ("_registry", "_key", "allowed", "label", "retry_in", "probe",
                 "cause", "last_error", "_done")

    def __init__(self, registry: "EndpointHealth", key, *, allowed: bool,
                 label: str, retry_in: float = 0.0, probe: bool = False,
                 cause: Optional[str] = None, last_error: str = ""):
        self._registry = registry
        self._key = key
        self.allowed = allowed
        self.label = label
        self.retry_in = retry_in
        self.probe = probe
        self.cause = cause
        self.last_error = last_error
        self._done = not allowed

    def answered(self) -> None:
        """The endpoint answered (whatever the answer was worth)."""
        if self._done:
            return
        self._done = True
        self._registry._answered(self)

    def failed(self, exc: BaseException) -> Optional[str]:
        """The call raised ``exc``. Returns the cause it was judged as, or
        None when the error was not the endpoint's and the call was released."""
        if self._done:
            return None
        self._done = True
        if not is_endpoint_error(exc):
            self._registry._released(self)
            return None
        return self._registry._failed(self, exc)

    def release(self) -> None:
        """The call ended without a verdict on the endpoint."""
        if self._done:
            return
        self._done = True
        self._registry._released(self)


class EndpointHealth:
    """The process's endpoint breakers. Thread-safe; logs on transitions only."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._endpoints: dict[tuple, _Endpoint] = {}

    # ── admission ───────────────────────────────────────────────────────────

    def gate_for(self, cfg, model: Optional[str] = None) -> Gate:
        """May ``cfg`` be asked now? ``model`` is the model actually called
        when the caller overrides the config's."""
        key = endpoint_key(cfg, model)
        now = self._clock()
        with self._lock:
            ep = self._endpoints.get(key)
            if ep is None:
                ep = self._endpoints[key] = _Endpoint(
                    label=self._label_for(key), provider=key[0])
            probe = False
            if ep.state == OPEN and now >= ep.open_until:
                ep.state, ep.probe_since, probe = PROBING, now, True
            elif ep.state == PROBING and now - ep.probe_since >= PROBE_STALE_S:
                ep.probe_since, probe = now, True
            elif ep.state != CLOSED:
                ep.skipped += 1
                ep.skipped_this_pause += 1
                return Gate(self, key, allowed=False, label=ep.label,
                            retry_in=self._retry_in(ep, now), cause=ep.cause,
                            last_error=ep.last_error)
            ep.calls += 1
            return Gate(self, key, allowed=True, label=ep.label, probe=probe,
                        cause=ep.cause, last_error=ep.last_error)

    def _label_for(self, key) -> str:
        provider, _host, _digest, model = key
        base = f"{provider}/{model}" if model else provider
        taken = {ep.label for ep in self._endpoints.values()}
        label, n = base, 1
        while label in taken:
            n += 1
            label = f"{base}#{n}"
        return label

    @staticmethod
    def _retry_in(ep: _Endpoint, now: float) -> float:
        if ep.state == OPEN:
            return max(0.0, ep.open_until - now)
        if ep.state == PROBING:
            return max(0.0, PROBE_STALE_S - (now - ep.probe_since))
        return 0.0

    # ── reports ─────────────────────────────────────────────────────────────

    def _answered(self, gate: Gate) -> None:
        resumed = None
        with self._lock:
            ep = self._endpoints.get(gate._key)
            if ep is None:
                return
            ep.ok += 1
            if ep.state != CLOSED:
                resumed = {"endpoint": ep.label, "provider": ep.provider,
                           "skipped": ep.skipped_this_pause, "pauses": ep.pauses}
            ep.state = CLOSED
            ep.streak = ep.step = ep.skipped_this_pause = 0
            ep.open_until = ep.probe_since = 0.0
        if resumed is not None:
            _log(f"LLM endpoint {resumed['endpoint']} answered again after "
                 f"{resumed['skipped']} skipped call"
                 f"{'s' if resumed['skipped'] != 1 else ''}",
                 "RESUMED", resumed, logging.INFO)

    def _failed(self, gate: Gate, exc: BaseException) -> str:
        text = describe(exc)
        cause = _fc.cause_of(text)
        threshold, first, longest = POLICY.get(cause, POLICY[_fc.UNKNOWN])
        paused = None
        with self._lock:
            ep = self._endpoints.get(gate._key)
            if ep is None:
                return cause
            now = self._clock()
            ep.failed[cause] = ep.failed.get(cause, 0) + 1
            ep.cause = cause
            ep.last_error = text[:_ERROR_CUT]
            ep.streak += 1
            # A failed probe pauses again at once, longer. A failure while
            # closed pauses at the threshold. A late failure from a call
            # admitted before the pause began is counted and changes nothing.
            if ((gate.probe and ep.state == PROBING)
                    or (ep.state == CLOSED and ep.streak >= threshold)):
                ep.step += 1
                pause = min(longest, first * 2 ** (ep.step - 1))
                ep.state, ep.open_until = OPEN, now + pause
                ep.pauses += 1
                ep.skipped_this_pause = 0
                paused = {"endpoint": ep.label, "provider": ep.provider,
                          "cause": cause, "failures_in_a_row": ep.streak,
                          "retry_in_s": int(math.ceil(pause)),
                          "pause": ep.step}
        if paused is not None:
            _log(f"LLM endpoint {paused['endpoint']} paused for "
                 f"{paused['retry_in_s']}s after {paused['failures_in_a_row']} "
                 f"failure{'s' if paused['failures_in_a_row'] != 1 else ''} "
                 f"in a row ({cause})",
                 "PAUSED", paused, logging.WARNING)
        return cause

    def _released(self, gate: Gate) -> None:
        with self._lock:
            ep = self._endpoints.get(gate._key)
            if ep is None:
                return
            ep.not_judged += 1
            if gate.probe and ep.state == PROBING:
                # No verdict: the next caller probes at once instead of
                # waiting out a probe that has already ended.
                ep.state, ep.open_until = OPEN, self._clock()

    # ── readings ────────────────────────────────────────────────────────────

    def snapshot(self) -> list[dict]:
        """Every endpoint asked since start, by label. An endpoint never
        asked is absent, not a row of zeros."""
        now = self._clock()
        with self._lock:
            rows = [{
                "endpoint": ep.label,
                "provider": ep.provider,
                "state": ep.state,
                "cause": ep.cause,
                "failures_in_a_row": ep.streak,
                "retry_in_s": round(self._retry_in(ep, now), 1),
                "calls": ep.calls,
                "ok": ep.ok,
                "failed": dict(ep.failed),
                "not_judged": ep.not_judged,
                "skipped": ep.skipped,
                "pauses": ep.pauses,
            } for ep in self._endpoints.values()]
        return sorted(rows, key=lambda r: r["endpoint"])

    def provider_totals(self) -> dict[str, dict]:
        """The snapshot summed per provider, for /metrics: no model, host or
        key. ``outcomes`` holds `ok` and each judged cause that occurred."""
        out: dict[str, dict] = {}
        for row in self.snapshot():
            tot = out.setdefault(row["provider"], {
                "outcomes": {"ok": 0}, "not_judged": 0, "skipped": 0,
                "pauses": 0, "paused": 0})
            tot["outcomes"]["ok"] += row["ok"]
            for cause, n in row["failed"].items():
                tot["outcomes"][cause] = tot["outcomes"].get(cause, 0) + n
            tot["not_judged"] += row["not_judged"]
            tot["skipped"] += row["skipped"]
            tot["pauses"] += row["pauses"]
            tot["paused"] += int(row["state"] != CLOSED)
        return out

    def _reset(self) -> None:
        """Test hook: forget every endpoint."""
        with self._lock:
            self._endpoints.clear()


def _log(message: str, result: str, data: dict, level: int) -> None:
    """One audit line, labels and counts only. Never raises."""
    try:
        from bot.utils.logger import audit, system_log
        audit(system_log, message, action="llm_endpoint", result=result,
              data=data, level=level)
    except Exception:
        pass


def _wait_text(seconds: float) -> str:
    if seconds <= 0:
        return "next try now"
    if seconds < 60:
        return f"next try in {int(math.ceil(seconds))}s"
    return f"next try in {int(math.ceil(seconds / 60.0))}m"


#: How each state reads on the operator's card.
STATE_TEXT = {CLOSED: "in use", OPEN: "paused", PROBING: "probing"}


def status_lines(rows: Optional[list[dict]] = None) -> list[str]:
    """One line per endpoint for /llmstatus: its state, why, when it is
    tried next, and its counts. Labels, words and counts only."""
    lines = []
    for row in (LLM_HEALTH.snapshot() if rows is None else rows):
        parts = [STATE_TEXT.get(row["state"], row["state"])]
        if row["state"] != CLOSED:
            if row["cause"]:
                parts.append(str(row["cause"]))
            parts.append(_wait_text(float(row["retry_in_s"])))
        elif row["failures_in_a_row"]:
            parts.append(f"{row['failures_in_a_row']} failed in a row"
                         + (f" ({row['cause']})" if row["cause"] else ""))
        failed = sum(row["failed"].values())
        parts += [f"calls {row['calls']}", f"ok {row['ok']}", f"failed {failed}",
                  f"not judged {row['not_judged']}", f"skipped {row['skipped']}",
                  f"pauses {row['pauses']}"]
        lines.append(f"{row['endpoint']} — " + " · ".join(parts))
    return lines


#: The process's registry. Chat, the analyzer's primary path and its
#: fallback walk all ask this one, so an endpoint that failed for one of them
#: is paused for the others.
LLM_HEALTH = EndpointHealth()
