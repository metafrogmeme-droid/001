"""A dead LLM endpoint is paused, not asked again on every message.

The week to 7 December 2026 the self-hosted endpoint answered Cloudflare 530
to every call (about 6,000 failures) and the operator's Anthropic key answered
a 400 `invalid_request_error` saying its usage limit was reached (about 1,500).
Nothing remembered either failure. Every chat message and every analysis asked
both again, waited for both to fail, logged both errors in full, and then told
the reader "Try again in a minute".

`bot/llm/endpoint_health.py` remembers, per endpoint (provider, host, key and
model). Failures in a row open its breaker: two network failures, one spent
allowance, rejected key or missing model, three that read as nothing known. An
open endpoint is skipped without a call. After the pause one call goes through
as a probe; a failed probe doubles the pause up to a cap, and an answer closes
the breaker and forgets the backoff. A timeout that the caller's own deadline
cut short, or an error that did not come from the endpoint, is not held
against it. What the registry publishes is counts: no error text, no key, no
host, and no request body.

Driven, not scanned: the breaker with a clock the test holds, the chat loop and
the analyzer's walk with stand-in providers that raise the SDKs' own errors,
and the two surfaces (/llmstatus, /metrics) that read the counts.
"""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace

import anthropic
import httpx
import openai
import pytest

import bot.core.analyzer as am
import bot.skills.telegram_handler as th_mod
from bot.compat import UTC
from bot.config import CONFIG
from bot.core.analyzer import Analyzer
from bot.core.cost import CostTracker
from bot.llm import endpoint_health as eh
from bot.llm import failure_cause as fc
from bot.llm import key_health
from bot.llm.provider import (
    BYOK,
    PROVIDER_CATALOG,
    LLMConfig,
    LLMProvider,
    fallback_chain,
)
from bot.skills.chat_runtime import fallback_door
from bot.skills.telegram_handler import TelegramHandler as H
from bot.utils.i18n import _STRINGS, t
from bot.utils.models import MarketSignal
from tests.fake_secrets import fake_anthropic_key, join_secret

TUNNEL = "https://tunnel-host-do-not-publish.example/v1"
#: Assembled at run time (tests/fake_secrets.py): the tree holds no
#: contiguous key-shaped literal.
OPERATOR_KEY = fake_anthropic_key()
SECOND_WORKSPACE_KEY = join_secret(OPERATOR_KEY, "-second-workspace")
#: Text from inside an error body. None of it may reach a log line, a
#: counter, /llmstatus's breaker block or /metrics.
BODY_MARKER = "BODYMARKER-Authorization: Bearer leaked"


def _run(coro):
    return asyncio.run(coro)


# ── the SDKs' own errors, built the way the SDKs build them ─────────────────

def _status_error(cls, status: int, body, url: str):
    request = httpx.Request("POST", url)
    if isinstance(body, dict):
        response = httpx.Response(status, request=request, json=body)
    else:
        response = httpx.Response(status, request=request, text=str(body))
    return cls(f"Error code: {status} - {body}", response=response, body=body)


def tunnel_down():
    """The live 530: the tunnel in front of the self-hosted model is not
    connected (Cloudflare error 1033)."""
    return _status_error(openai.InternalServerError, 530, {
        "type": ("https://developers.cloudflare.com/support/troubleshooting/"
                 "http-status-codes/cloudflare-1xxx-errors/error-1033/"),
        "title": "Error 1033: Cloudflare Tunnel error",
        "detail": BODY_MARKER,
    }, TUNNEL + "/chat/completions")


def usage_limit():
    """The live Anthropic failure: a 400 `invalid_request_error` whose message
    is the workspace's usage limit."""
    return _status_error(anthropic.BadRequestError, 400, {
        "type": "error",
        "error": {"type": "invalid_request_error",
                  "message": ("You have reached your specified API usage limits. "
                              "You will regain access on 2027-01-01 at 00:00 UTC. "
                              + BODY_MARKER)},
        "request_id": "req_011CVusagelimitXYZ",
    }, "https://api.anthropic.com/v1/messages")


def rejected_key():
    return _status_error(anthropic.AuthenticationError, 401, {
        "type": "error",
        "error": {"type": "authentication_error", "message": "invalid x-api-key"},
    }, "https://api.anthropic.com/v1/messages")


def missing_model():
    return _status_error(openai.NotFoundError, 404, {
        "error": {"message": "The model `runeclaw-v6` does not exist",
                  "code": "model_not_found"},
    }, TUNNEL + "/chat/completions")


def bad_request():
    """A 400 that is the request's own fault, not an account's state."""
    return _status_error(anthropic.BadRequestError, 400, {
        "type": "error",
        "error": {"type": "invalid_request_error",
                  "message": 'messages: roles must alternate between "user" and "assistant"'},
    }, "https://api.anthropic.com/v1/messages")


def connection_refused():
    return openai.APIConnectionError(request=httpx.Request("POST", TUNNEL))


# ── a registry with a clock the test holds ──────────────────────────────────

class _Clock:
    def __init__(self, at: float = 1_000.0):
        self.t = at

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def _registry():
    clock = _Clock()
    return eh.EndpointHealth(clock=clock), clock


def _tunnel_cfg(**kw) -> LLMConfig:
    return LLMConfig(**{"provider": LLMProvider.RUNECLAW, "api_key": "",
                        "model": "runeclaw-v6", "base_url": TUNNEL, **kw})


def _anthropic_cfg(**kw) -> LLMConfig:
    return LLMConfig(**{"provider": LLMProvider.ANTHROPIC, "api_key": OPERATOR_KEY,
                        "model": "claude-haiku-5-5", **kw})


def _fail(reg, cfg, err_factory, times: int = 1) -> None:
    for _ in range(times):
        gate = reg.gate_for(cfg)
        assert gate.allowed, "the premise: a closed endpoint is asked"
        gate.failed(err_factory())


# ── the breaker's policy ────────────────────────────────────────────────────

class TestWhenTheBreakerOpens:
    def test_two_network_failures_in_a_row_pause_the_tunnel(self):
        reg, _clock = _registry()
        cfg = _tunnel_cfg()
        _fail(reg, cfg, tunnel_down)
        assert reg.gate_for(cfg).allowed, "one 530 is not yet an outage"
        reg_gate = reg.gate_for(cfg)
        reg_gate.failed(tunnel_down())
        refused = reg.gate_for(cfg)
        assert not refused.allowed
        assert refused.retry_in == pytest.approx(30.0)
        assert refused.cause == fc.NETWORK

    @pytest.mark.parametrize("err, cause", [
        (usage_limit, fc.QUOTA), (rejected_key, fc.AUTH), (missing_model, fc.MODEL)])
    def test_a_spent_allowance_a_rejected_key_or_a_missing_model_pauses_at_once(
            self, err, cause):
        """Each of these fails every later call the same way until a person
        acts, so one is enough."""
        reg, _clock = _registry()
        cfg = _anthropic_cfg()
        _fail(reg, cfg, err)
        refused = reg.gate_for(cfg)
        assert not refused.allowed
        assert refused.cause == cause
        assert refused.retry_in == pytest.approx(600.0)

    def test_an_error_that_reads_as_nothing_known_takes_three(self):
        """The other arm: a 400 that is the request's own fault is not an
        account state, and two of them do not pause the endpoint."""
        reg, _clock = _registry()
        cfg = _anthropic_cfg()
        _fail(reg, cfg, bad_request, times=2)
        assert reg.gate_for(cfg).allowed
        reg2, _c = _registry()
        _fail(reg2, cfg, bad_request, times=3)
        refused = reg2.gate_for(cfg)
        assert not refused.allowed and refused.cause == fc.UNKNOWN
        assert refused.retry_in == pytest.approx(30.0)

    def test_an_answer_between_failures_starts_the_count_again(self):
        reg, _clock = _registry()
        cfg = _tunnel_cfg()
        _fail(reg, cfg, tunnel_down)
        reg.gate_for(cfg).answered()
        _fail(reg, cfg, tunnel_down)
        assert reg.gate_for(cfg).allowed, (
            "two 530s with an answer between them are not two in a row")


class TestThePauseAndTheProbe:
    def _pauses(self, err, probes: int) -> list[int]:
        """The pause after the breaker opens, then after each failed probe."""
        reg, clock = _registry()
        cfg = _tunnel_cfg()
        for _ in range(10):
            gate = reg.gate_for(cfg)
            if not gate.allowed:
                break
            gate.failed(err())
        else:
            raise AssertionError("ten failures in a row never paused the endpoint")
        out = []
        for _ in range(probes):
            refused = reg.gate_for(cfg)
            assert not refused.allowed
            out.append(round(refused.retry_in))
            clock.advance(refused.retry_in)
            probe = reg.gate_for(cfg)
            assert probe.allowed and probe.probe
            probe.failed(err())
        return out

    def test_each_failed_probe_doubles_the_pause_up_to_its_cap(self):
        assert self._pauses(tunnel_down, 7) == [30, 60, 120, 240, 480, 600, 600]

    def test_a_spent_allowance_waits_longer_and_caps_at_an_hour(self):
        assert self._pauses(usage_limit, 5) == [600, 1200, 2400, 3600, 3600]

    def test_one_probe_at_a_time_and_a_stuck_one_is_replaced(self):
        reg, clock = _registry()
        cfg = _tunnel_cfg()
        _fail(reg, cfg, tunnel_down, times=2)
        clock.advance(30.0)
        first = reg.gate_for(cfg)
        assert first.allowed and first.probe
        assert not reg.gate_for(cfg).allowed, "a second caller waits for the probe"
        clock.advance(eh.PROBE_STALE_S)
        second = reg.gate_for(cfg)
        assert second.allowed and second.probe, (
            "a probe that never reported does not hold the endpoint shut forever")

    def test_an_answered_probe_closes_the_breaker_and_forgets_the_backoff(self):
        reg, clock = _registry()
        cfg = _tunnel_cfg()
        _fail(reg, cfg, tunnel_down, times=2)
        clock.advance(30.0)
        reg.gate_for(cfg).failed(tunnel_down())          # pause 2: 60 s
        clock.advance(60.0)
        probe = reg.gate_for(cfg)
        probe.answered()
        after = reg.gate_for(cfg)
        assert after.allowed and not after.probe, "closed again"
        after.failed(tunnel_down())
        reg.gate_for(cfg).failed(tunnel_down())
        assert reg.gate_for(cfg).retry_in == pytest.approx(30.0), (
            "a new outage starts at the first pause, not where the last one ended")

    def test_a_late_failure_from_before_the_pause_does_not_extend_it(self):
        """Calls admitted while the endpoint was still in use can fail after
        it paused. They are counted; they are not a failed probe, so they
        neither restart the pause nor double it."""
        reg, clock = _registry()
        cfg = _tunnel_cfg()
        early = [reg.gate_for(cfg) for _ in range(4)]
        early[0].failed(tunnel_down())
        early[1].failed(tunnel_down())                 # paused: 30 s
        clock.advance(20.0)
        early[2].failed(tunnel_down())                 # late, while paused
        assert reg.gate_for(cfg).retry_in == pytest.approx(10.0)
        clock.advance(10.0)
        probe = reg.gate_for(cfg)
        assert probe.allowed and probe.probe
        early[3].failed(tunnel_down())                 # late, while probing
        probe.answered()
        row = reg.snapshot()[0]
        assert row["pauses"] == 1 and row["state"] == eh.CLOSED
        assert row["failed"] == {fc.NETWORK: 4}

    def test_the_first_report_of_a_call_is_the_one_that_counts(self):
        reg, _clock = _registry()
        cfg = _tunnel_cfg()
        gate = reg.gate_for(cfg)
        gate.answered()
        gate.failed(tunnel_down())
        gate.failed(tunnel_down())
        assert reg.gate_for(cfg).allowed
        row = reg.snapshot()[0]
        assert row["ok"] == 1 and row["failed"] == {}

    def test_a_late_or_repeated_answer_is_not_counted_again(self):
        """The other order: an answer reported after the failure does not
        wipe the failure out, and an answer reported twice is one answer."""
        reg, _clock = _registry()
        cfg = _tunnel_cfg()
        gate = reg.gate_for(cfg)
        gate.failed(tunnel_down())
        gate.answered()
        twice = reg.gate_for(cfg)
        twice.answered()
        twice.answered()
        row = reg.snapshot()[0]
        assert row["ok"] == 1 and row["failed"] == {fc.NETWORK: 1}
        assert row["calls"] == 2

        streak, _c = _registry()
        first = streak.gate_for(cfg)
        first.failed(tunnel_down())
        first.answered()
        _fail(streak, cfg, tunnel_down)
        assert not streak.gate_for(cfg).allowed, (
            "the late answer did not break the run of two failures")

    def test_an_answer_reported_on_a_refused_gate_does_not_reopen_the_endpoint(self):
        reg, _clock = _registry()
        cfg = _tunnel_cfg()
        _fail(reg, cfg, tunnel_down, times=2)
        refused = reg.gate_for(cfg)
        assert not refused.allowed
        refused.answered()
        again = reg.gate_for(cfg)
        assert not again.allowed and again.retry_in == pytest.approx(30.0)
        row = reg.snapshot()[0]
        assert row["state"] == eh.OPEN and row["ok"] == 0


class TestWhatIsNotHeldAgainstTheEndpoint:
    def test_a_call_the_callers_own_deadline_cut_short_is_not_judged(self):
        reg, _clock = _registry()
        cfg = _tunnel_cfg()
        for _ in range(5):
            reg.gate_for(cfg).release()
        assert reg.gate_for(cfg).allowed
        assert reg.snapshot()[0]["not_judged"] == 5

    def test_a_released_probe_lets_the_next_caller_probe_at_once(self):
        reg, clock = _registry()
        cfg = _tunnel_cfg()
        _fail(reg, cfg, tunnel_down, times=2)
        clock.advance(30.0)
        reg.gate_for(cfg).release()
        again = reg.gate_for(cfg)
        assert again.allowed and again.probe

    @pytest.mark.parametrize("err", [
        lambda: KeyError("choices"),
        lambda: RuntimeError("LLM declined to answer (stop_reason=refusal)"),
        lambda: RuntimeError("Error code: 530"),
    ])
    def test_an_error_raised_by_our_own_code_is_not_the_endpoints(self, err):
        reg, _clock = _registry()
        cfg = _tunnel_cfg()
        for _ in range(5):
            gate = reg.gate_for(cfg)
            assert gate.failed(err()) is None
        assert reg.gate_for(cfg).allowed

    @pytest.mark.parametrize("err", [
        lambda: asyncio.TimeoutError(),
        connection_refused,
        lambda: httpx.ConnectError("[Errno 111] Connection refused"),
    ])
    def test_a_timeout_or_a_refused_connection_is_the_endpoints(self, err):
        reg, _clock = _registry()
        cfg = _tunnel_cfg()
        assert reg.gate_for(cfg).failed(err()) == fc.NETWORK
        reg.gate_for(cfg).failed(err())
        assert not reg.gate_for(cfg).allowed


class TestWhichEndpointIsWhich:
    def test_a_different_key_host_or_model_is_a_different_endpoint(self):
        reg, _clock = _registry()
        cfg = _anthropic_cfg()
        _fail(reg, cfg, usage_limit)
        assert not reg.gate_for(cfg).allowed
        for other in (replace(cfg, api_key=SECOND_WORKSPACE_KEY),
                      replace(cfg, model="claude-sonnet-5"),
                      replace(cfg, base_url="https://gateway.example/anthropic")):
            assert reg.gate_for(other).allowed, other
        # Four endpoints, four labels: a second key or host on the same model
        # is numbered, never merged into the first one's row.
        assert [r["endpoint"] for r in reg.snapshot()] == [
            "anthropic/claude-haiku-5-5", "anthropic/claude-haiku-5-5#2",
            "anthropic/claude-haiku-5-5#3", "anthropic/claude-sonnet-5"]

    def test_the_catalogue_default_host_and_an_empty_one_are_the_same_host(self):
        """The chain builds Anthropic with the catalogue's base URL and the
        tier resolver with none; both reach the same API with the same key."""
        reg, _clock = _registry()
        _fail(reg, _anthropic_cfg(base_url=""), usage_limit)
        assert not reg.gate_for(_anthropic_cfg(
            base_url=PROVIDER_CATALOG[LLMProvider.ANTHROPIC]["base_url"])).allowed


class TestWhatIsPublished:
    def _exercised(self):
        reg, clock = _registry()
        tunnel, claude = _tunnel_cfg(api_key="rc-key-do-not-publish"), _anthropic_cfg()
        _fail(reg, tunnel, tunnel_down, times=2)
        _fail(reg, claude, usage_limit)
        reg.gate_for(tunnel)                       # skipped
        reg.gate_for(claude)                       # skipped
        reg.gate_for(claude)                       # skipped
        clock.advance(30.0)
        reg.gate_for(tunnel).release()             # a probe the deadline cut
        return reg

    def test_the_counters_are_counts(self):
        rows = {r["endpoint"]: r for r in self._exercised().snapshot()}
        assert set(rows) == {"runeclaw/runeclaw-v6", "anthropic/claude-haiku-5-5"}
        tunnel = rows["runeclaw/runeclaw-v6"]
        assert tunnel["provider"] == "runeclaw"
        assert tunnel["calls"] == 3 and tunnel["ok"] == 0
        assert tunnel["failed"] == {fc.NETWORK: 2}
        assert tunnel["not_judged"] == 1 and tunnel["skipped"] == 1
        assert tunnel["pauses"] == 1 and tunnel["state"] == eh.OPEN
        claude = rows["anthropic/claude-haiku-5-5"]
        assert claude["failed"] == {fc.QUOTA: 1} and claude["skipped"] == 2
        assert claude["cause"] == fc.QUOTA
        assert claude["retry_in_s"] == pytest.approx(570.0)

    def test_no_error_text_no_key_and_no_host_is_published(self):
        published = repr(self._exercised().snapshot())
        for secret in (BODY_MARKER, "regain access", "1033", "tunnel-host",
                       OPERATOR_KEY, OPERATOR_KEY[:12], key_health.fp(OPERATOR_KEY),
                       "rc-key-do-not-publish"):
            assert secret not in published, secret

    def test_an_endpoint_never_asked_is_absent_not_zero(self):
        reg, _clock = _registry()
        assert reg.snapshot() == []
        assert reg.provider_totals() == {}


class _Records(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.rows: list[logging.LogRecord] = []

    def emit(self, record):
        self.rows.append(record)


@pytest.fixture
def system_records():
    handler = _Records()
    log = logging.getLogger("runeclaw.system")
    log.addHandler(handler)
    try:
        yield handler.rows
    finally:
        log.removeHandler(handler)


def _breaker_rows(rows):
    return [r for r in rows if getattr(r, "action", "") == "llm_endpoint"]


class TestWhatIsLogged:
    def test_a_pause_is_one_line_of_counts_and_never_the_body(self, system_records):
        reg, clock = _registry()
        cfg = _tunnel_cfg(api_key="rc-key-do-not-publish")
        _fail(reg, cfg, tunnel_down, times=2)
        for _ in range(5):
            assert not reg.gate_for(cfg).allowed
        clock.advance(30.0)
        reg.gate_for(cfg).answered()
        rows = _breaker_rows(system_records)
        assert [r.result for r in rows] == ["PAUSED", "RESUMED"], (
            "one line when it pauses and one when it answers again; none per skip")
        paused, resumed = rows
        assert "runeclaw/runeclaw-v6" in paused.getMessage()
        assert paused.data["cause"] == fc.NETWORK
        assert paused.data["failures_in_a_row"] == 2
        assert paused.data["retry_in_s"] == 30
        assert resumed.data["skipped"] == 5
        for row in rows:
            text = row.getMessage() + repr(row.data)
            for secret in (BODY_MARKER, "1033", "tunnel-host", "rc-key-do-not-publish"):
                assert secret not in text, secret

    def test_a_failed_probe_logs_the_longer_pause(self, system_records):
        reg, clock = _registry()
        cfg = _tunnel_cfg()
        _fail(reg, cfg, tunnel_down, times=2)
        clock.advance(30.0)
        reg.gate_for(cfg).failed(tunnel_down())
        rows = _breaker_rows(system_records)
        assert [r.result for r in rows] == ["PAUSED", "PAUSED"]
        assert [r.data["retry_in_s"] for r in rows] == [30, 60]
        assert [r.data["pause"] for r in rows] == [1, 2]


# ── the cause reading ───────────────────────────────────────────────────────

class TestTheUsageLimitIsReadAsASpentAllowance:
    def test_the_live_400_reads_as_quota(self):
        assert fc.cause_of(str(usage_limit())) == fc.QUOTA
        assert fc.cause_of(eh.describe(usage_limit())) == fc.QUOTA

    def test_a_400_that_is_the_requests_own_fault_does_not(self):
        assert fc.cause_of(str(bad_request())) == fc.UNKNOWN

    def test_the_card_does_not_send_the_operator_to_rotate_a_working_key(self):
        action = fc.cause_action(str(usage_limit()))
        assert "rotate" not in action.lower()


# ── the chat ────────────────────────────────────────────────────────────────

class _Providers:
    """Every provider's endpoint at once: what each does, and who was asked."""

    def __init__(self, behaviour: dict):
        self.behaviour = behaviour
        self.asked: list[str] = []

    async def __call__(self, client, cfg, *a, **kw):
        self.asked.append(cfg.provider.value)
        out = self.behaviour[cfg.provider.value]()
        if isinstance(out, BaseException):
            raise out
        return out


class _Conversations:
    def get_recent_as_llm_messages(self, *a, **kw):
        return []

    def append(self, *a, **kw):
        pass


def _stub():
    return SimpleNamespace(
        engine=SimpleNamespace(cost=CostTracker(), analyzer=None),
        conversations=_Conversations(),
        _build_chat_system_prompt=lambda uid, user_name="", surface="telegram": "system prompt",
        _PUBLIC_CHAT_SYSTEM_PROMPT=H._PUBLIC_CHAT_SYSTEM_PROMPT,
        _is_admin=lambda update: False,
        _note_chat_llm_failure=lambda reason="": None,
    )


#: The chat tier as it runs live: Claude Haiku 5.5 on the operator's key.
CHAT_TIER = _anthropic_cfg(timeout_seconds=15.0)


def _clear_chain_keys(monkeypatch):
    for kind in ("chat", "analysis"):
        for _p, key_env, _m in fallback_chain(kind, is_admin=True):
            monkeypatch.delenv(key_env, raising=False)


@pytest.fixture
def clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr(eh.LLM_HEALTH, "_clock", c)
    return c


@pytest.fixture
def chat(monkeypatch, clock):
    """`_llm_chat` with the live chain's shape: the chat tier on the
    operator's Anthropic key, and the self-hosted endpoint behind the tunnel
    as the .env primary. No other key is set unless a test sets one."""
    BYOK.reset()
    tier = {"cfg": CHAT_TIER}
    monkeypatch.setattr(th_mod, "resolve_tier_config", lambda *a, **kw: tier["cfg"])
    _clear_chain_keys(monkeypatch)
    llm = replace(th_mod.CONFIG.llm, provider="runeclaw", api_key="",
                  model="runeclaw-v6", base_url=TUNNEL, chat_deadline_seconds=60.0)
    monkeypatch.setattr(th_mod, "CONFIG", replace(th_mod.CONFIG, llm=llm))
    monkeypatch.setattr(th_mod, "create_llm_client", lambda cfg: object())
    monkeypatch.setattr(th_mod, "resolve_profile_note", lambda note, uid: "")

    def _drive(behaviour: dict, lang: str = "", **kw):
        providers = _Providers(behaviour)
        monkeypatch.setattr(th_mod, "llm_complete", providers)
        monkeypatch.setattr(th_mod, "llm_complete_with_tools", providers)
        # A question the canned FAQ does not answer, so the chain is asked.
        out = _run(H._llm_chat(_stub(), "hello there, a question", user_id="u1",
                               reply_lang=lang, **kw))
        return out, providers.asked

    _drive.tier = tier
    yield _drive
    BYOK.reset()


def _paused_reply(minutes: int, lang: str = "en", surface: str = "telegram") -> str:
    return (t("chat_all_paused", lang).format(minutes=minutes) + " "
            + fallback_door(surface, lang))


class TestTheChatSkipsAPausedEndpoint:
    def test_the_paused_tier_is_not_asked_and_the_next_one_answers(self, chat, monkeypatch):
        monkeypatch.setenv("GEMINI_API_KEY", "gemini-test-key")
        live = {"anthropic": usage_limit, "gemini": lambda: "BTC is ranging.",
                "runeclaw": tunnel_down}
        first, asked_first = chat(live)
        assert first == "BTC is ranging."
        assert asked_first == ["anthropic", "gemini"], "the premise: the tier was asked"
        second, asked_second = chat(live)
        assert second == "BTC is ranging."
        assert asked_second == ["gemini"], (
            "the operator's key said its usage limit was reached; asking it "
            "again on the next message only adds a failure")

    def test_when_every_endpoint_is_paused_the_reader_is_told_so_and_what_works(
            self, chat):
        live = {"anthropic": usage_limit, "runeclaw": tunnel_down}
        failed = t("chat_unavailable", "en") + " " + fallback_door("telegram", "en")
        out, asked = chat(live)
        assert (out, asked) == (failed, ["anthropic", "runeclaw"])
        out, asked = chat(live)
        assert (out, asked) == (failed, ["runeclaw"])
        out, asked = chat(live)
        assert asked == [], "both are paused: nobody is asked"
        assert out == _paused_reply(1), (
            "the tunnel is asked again in 30 s, so the reader is told about "
            "a minute, and what still works")
        assert "stopped waiting" not in out, "a pause is not the deadline"

    def test_the_paused_reply_is_in_the_readers_language(self, chat):
        live = {"anthropic": usage_limit, "runeclaw": tunnel_down}
        chat(live)
        chat(live)
        out, _asked = chat(live, lang="zh")
        assert out == _paused_reply(1, "zh")
        assert any("一" <= ch <= "鿿" for ch in out)

    def test_the_minutes_are_the_soonest_retry(self, chat, clock):
        live = {"anthropic": usage_limit, "runeclaw": tunnel_down}
        chat(live)
        chat(live)
        clock.advance(30.0)
        chat(live)                                  # the tunnel's probe fails: 60 s
        out, asked = chat(live)
        assert asked == []
        assert out == _paused_reply(1)
        clock.advance(59.0)
        assert chat(live)[0] == _paused_reply(1)
        clock.advance(1.0)
        _out, asked = chat(live)
        assert asked == ["runeclaw"], "the pause is over: the tunnel is probed"

    def test_the_minutes_come_from_the_soonest_endpoint_wherever_it_sits(self, chat):
        """The other order: the tier, asked first, comes back in 30 s and the
        tunnel, asked last, in ten minutes. The reply names the 30 s."""
        live = {"anthropic": tunnel_down, "runeclaw": usage_limit}
        chat(live)
        chat(live)
        out, asked = chat(live)
        assert asked == []
        assert out == _paused_reply(1), "not the last one skipped: the soonest"

    def test_after_the_pause_the_endpoint_is_asked_and_its_answer_closes_the_breaker(
            self, chat, clock):
        chat({"anthropic": usage_limit, "runeclaw": tunnel_down})
        clock.advance(600.0)
        out, asked = chat({"anthropic": lambda: "Back.", "runeclaw": tunnel_down})
        assert (out, asked) == ("Back.", ["anthropic"])
        tier = next(r for r in eh.LLM_HEALTH.snapshot() if r["provider"] == "anthropic")
        assert (tier["state"], tier["ok"]) == (eh.CLOSED, 1), (
            "the answer closed the breaker; it was not merely let go")
        out, asked = chat({"anthropic": lambda: "Still here.", "runeclaw": tunnel_down})
        assert (out, asked) == ("Still here.", ["anthropic"])

    def test_a_timeout_the_chat_deadline_cut_short_does_not_pause_the_tier(
            self, chat, monkeypatch):
        """The chat clamps each attempt to what is left of its deadline. A
        timeout at that clamp is the chat giving up, not the endpoint failing."""
        monkeypatch.setattr(th_mod, "CONFIG", replace(th_mod.CONFIG, llm=replace(
            th_mod.CONFIG.llm, chat_deadline_seconds=10.0)))
        chat.tier["cfg"] = replace(CHAT_TIER, timeout_seconds=40.0)
        live = {"anthropic": lambda: asyncio.TimeoutError(),
                "runeclaw": lambda: "From the tunnel."}
        for _ in range(3):
            out, asked = chat(live)
            assert (out, asked) == ("From the tunnel.", ["anthropic", "runeclaw"])

    def test_a_timeout_at_the_endpoints_own_limit_does(self, chat):
        """The other arm: the attempt ran its full configured timeout."""
        chat.tier["cfg"] = replace(CHAT_TIER, timeout_seconds=15.0)
        live = {"anthropic": lambda: asyncio.TimeoutError(),
                "runeclaw": lambda: "From the tunnel."}
        chat(live)
        chat(live)
        _out, asked = chat(live)
        assert asked == ["runeclaw"]

    def test_a_members_own_key_is_never_put_through_the_shared_breaker(
            self, chat, monkeypatch):
        """A member's key is theirs: it is asked on every message they send,
        it never pauses an endpoint for anybody else, and nothing about it
        reaches the counters /metrics publishes."""
        own = LLMConfig(provider=LLMProvider.GEMINI, api_key="member-own-key-0001",
                        model="gemini-3.5-flash",
                        base_url=PROVIDER_CATALOG[LLMProvider.GEMINI]["base_url"])
        monkeypatch.setattr(th_mod, "CONFIG", replace(
            th_mod.CONFIG, analyzer=replace(th_mod.CONFIG.analyzer,
                                            per_user_llm_enabled=True)))
        monkeypatch.setattr(am.Analyzer, "_resolve_user_llm_config",
                            staticmethod(lambda uid: own))
        live = {"gemini": usage_limit, "anthropic": lambda: "Operator answer.",
                "runeclaw": tunnel_down}
        for _ in range(3):
            out, asked = chat(live)
            assert (out, asked) == ("Operator answer.", ["gemini", "anthropic"])
        assert {r["provider"] for r in eh.LLM_HEALTH.snapshot()} == {"anthropic"}


# ── the memory fold, which asks the same chat tier after a reply ────────────

def _pruned_store():
    from bot.nlp.conversation_store import ConversationStore
    store = ConversationStore(max_messages_per_user=2)
    store.append("u", "user", "I only trade small, 1% risk")
    store.append("u", "assistant", "Noted.")
    store.append("u", "user", "what about SOL?")
    store.append("u", "assistant", "SOL looks choppy.")
    return store


class TestTheMemoryFoldWaitsForAPausedTier:
    """`_summarize_if_due` folds pruned turns into a note after a reply, on
    the chat tier. While that tier is paused it asks nobody and gives the
    turns back; its answers and failures count like the reply's own."""

    @pytest.fixture
    def fold(self, monkeypatch, clock):
        BYOK.reset()
        monkeypatch.setattr(th_mod, "resolve_tier_config", lambda *a, **kw: CHAT_TIER)
        monkeypatch.setattr(th_mod, "create_llm_client", lambda cfg: object())
        calls: list[str] = []
        behaviour = {"next": lambda: "The user trades small."}

        async def _complete(client, cfg, system_prompt, user_prompt, **kw):
            calls.append(cfg.provider.value)
            out = behaviour["next"]()
            if isinstance(out, BaseException):
                raise out
            return out

        monkeypatch.setattr(th_mod, "llm_complete", _complete)

        def run(answer):
            behaviour["next"] = answer
            store = _pruned_store()
            stub = SimpleNamespace(conversations=store,
                                   _SUMMARY_SYSTEM_PROMPT=H._SUMMARY_SYSTEM_PROMPT)
            return _run(H._summarize_if_due(stub, "u")), store

        run.calls = calls
        yield run
        BYOK.reset()

    def test_a_paused_tier_is_not_asked_and_the_turns_wait(self, fold):
        eh.LLM_HEALTH.gate_for(CHAT_TIER).failed(usage_limit())
        wrote, store = fold(lambda: "never asked")
        assert wrote is False and fold.calls == []
        assert store.get_context("u").summary == ""
        assert len(store.take_pending_summary("u")) == 2, "nothing was lost"
        assert eh.LLM_HEALTH.snapshot()[0]["skipped"] == 1

    def test_an_open_tier_is_asked_and_its_answer_counts(self, fold):
        wrote, store = fold(lambda: "The user trades small.")
        assert wrote is True and fold.calls == ["anthropic"]
        assert store.get_context("u").summary == "The user trades small."
        row = eh.LLM_HEALTH.snapshot()[0]
        assert (row["calls"], row["ok"], row["not_judged"]) == (1, 1, 0)

    def test_after_the_pause_the_fold_probes_and_its_answer_closes_the_breaker(
            self, fold, clock):
        eh.LLM_HEALTH.gate_for(CHAT_TIER).failed(usage_limit())
        clock.advance(600.0)
        wrote, _store = fold(lambda: "The user trades small.")
        assert wrote is True and fold.calls == ["anthropic"]
        assert eh.LLM_HEALTH.snapshot()[0]["state"] == eh.CLOSED

    def test_the_folds_own_failure_pauses_the_tier_for_the_reply_too(self, fold):
        wrote, store = fold(usage_limit)
        assert wrote is False
        assert len(store.take_pending_summary("u")) == 2
        refused = eh.LLM_HEALTH.gate_for(CHAT_TIER)
        assert not refused.allowed and refused.cause == fc.QUOTA

    def test_an_error_that_is_not_the_endpoints_is_not_held_against_it(self, fold):
        wrote, _store = fold(lambda: KeyError("choices"))
        assert wrote is False and fold.calls == ["anthropic"]
        row = eh.LLM_HEALTH.snapshot()[0]
        assert row["not_judged"] == 1 and row["failed"] == {}
        assert eh.LLM_HEALTH.gate_for(CHAT_TIER).allowed

    def test_a_fold_the_budget_defers_does_not_hold_the_probe(self, fold, clock,
                                                              monkeypatch):
        """A fold admitted as the probe and then deferred before the call
        must hand the probe back, or every caller waits out the stale limit."""
        eh.LLM_HEALTH.gate_for(CHAT_TIER).failed(usage_limit())
        clock.advance(600.0)
        monkeypatch.setattr(th_mod, "user_chat_budget_bound", lambda *a, **kw: "cap")
        stub = SimpleNamespace(conversations=_pruned_store(),
                               _SUMMARY_SYSTEM_PROMPT=H._SUMMARY_SYSTEM_PROMPT,
                               engine=SimpleNamespace(cost=CostTracker()))
        assert _run(H._summarize_if_due(stub, "u")) is False
        assert fold.calls == []
        again = eh.LLM_HEALTH.gate_for(CHAT_TIER)
        assert again.allowed and again.probe


# ── the analyzer ────────────────────────────────────────────────────────────

class _OpenAIShaped:
    def __init__(self, behaviour):
        self.calls = 0

        async def create(**_kw):
            self.calls += 1
            out = behaviour()
            if isinstance(out, BaseException):
                raise out
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=out))],
                usage=None)

        self.chat = SimpleNamespace(completions=SimpleNamespace(create=create))


def _walker():
    """Enough of an Analyzer to run `_try_llm_fallback` (the suite's own
    fixture shape, tests/test_the_brain_offline_card_says_what_it_measured.py)."""
    a = Analyzer.__new__(Analyzer)
    a._llm_calls_today = 0
    a._cost = None
    a._llm_config = None
    a._llm_last_chain_walk = []
    a._parse_llm_response = lambda raw: (
        {"_parsed": True, "direction": "LONG", "confidence": 0.6}
        if raw.strip().startswith("{") else {"_parsed": False})
    a._estimate_tokens = lambda text: len(text) // 4
    return a


def _groq_step() -> LLMConfig:
    """The chain's Groq step, as the walk builds it."""
    for provider, _key_env, model in fallback_chain("analysis"):
        if provider is LLMProvider.GROQ:
            return LLMConfig(provider=provider, api_key="groq-test-key", model=model,
                             base_url=PROVIDER_CATALOG[provider]["base_url"])
    raise AssertionError("the premise: Groq is in the analysis chain")


class TestTheAnalysisWalk:
    def _walk(self, monkeypatch, behaviour):
        built = []

        def _client(cfg):
            built.append(cfg.provider.value)
            return _OpenAIShaped(behaviour)

        monkeypatch.setattr("bot.core.analyzer.create_llm_client", _client)
        a = _walker()
        out = _run(a._try_llm_fallback(
            "p", SimpleNamespace(symbol="BTC/USDT"), False, failed_provider="runeclaw"))
        rows = {s["provider"]: s for s in a._llm_last_chain_walk}
        return out, rows, built

    def test_a_provider_that_keeps_failing_is_paused_and_its_client_never_built(
            self, monkeypatch, clock):
        _clear_chain_keys(monkeypatch)
        monkeypatch.setenv("GROQ_API_KEY", "groq-test-key")
        for _ in range(2):
            _out, rows, built = self._walk(monkeypatch, tunnel_down)
            assert rows["groq"]["outcome"] == fc.FAILED and built == ["groq"]
        out, rows, built = self._walk(monkeypatch, tunnel_down)
        assert out is None
        assert built == [], "a paused provider is not contacted at all"
        assert rows["groq"]["outcome"] == fc.PAUSED
        assert fc.cause_of(rows["groq"]["error"]) == fc.NETWORK, (
            "the card still reads why it was paused")

    def test_an_answer_from_the_walk_keeps_the_provider_open(self, monkeypatch, clock):
        _clear_chain_keys(monkeypatch)
        monkeypatch.setenv("GROQ_API_KEY", "groq-test-key")
        self._walk(monkeypatch, tunnel_down)
        answer = '{"direction": "LONG", "confidence": 0.6, "reasoning": "x"}'
        out, rows, built = self._walk(monkeypatch, lambda: answer)
        assert out is not None and built == ["groq"]
        self._walk(monkeypatch, tunnel_down)
        assert eh.LLM_HEALTH.gate_for(_groq_step()).allowed, (
            "an answer between two failures: not two in a row")

    def test_an_unparseable_reply_is_an_answer_for_the_breaker(self, monkeypatch, clock):
        _clear_chain_keys(monkeypatch)
        monkeypatch.setenv("GROQ_API_KEY", "groq-test-key")
        for _ in range(4):
            _out, rows, built = self._walk(monkeypatch, lambda: "not json")
            assert rows["groq"]["outcome"] == fc.UNPARSEABLE and built == ["groq"]


@pytest.fixture
def the_llm_decides():
    prev = CONFIG.analyzer.llm_decides
    object.__setattr__(CONFIG.analyzer, "llm_decides", True)
    try:
        yield
    finally:
        object.__setattr__(CONFIG.analyzer, "llm_decides", prev)


def _signal() -> MarketSignal:
    return MarketSignal(symbol="BTC/USDT", price=100.0, change_pct_24h=1.0,
                        volume_usd_24h=1e8, timestamp=datetime.now(UTC))


def _to_the_primary(monkeypatch, behaviour, cfg: LLMConfig) -> tuple[Analyzer, _OpenAIShaped]:
    """A real analyzer routed straight to its primary endpoint."""
    _clear_chain_keys(monkeypatch)
    a = Analyzer()
    client = _OpenAIShaped(behaviour)
    a._llm = client
    a._scan_client = a._thesis_client = None
    a._admin_scan_client = a._admin_thesis_client = None
    a._cost = None
    monkeypatch.setattr(a, "_resolve_llm_config", lambda: cfg)
    monkeypatch.setattr(a, "_on_this_loop", lambda client, cfg: client)
    monkeypatch.setattr(a, "_maybe_user_client", lambda uid: (None, None))
    monkeypatch.setattr(a, "_maybe_tier_client", lambda tier, full: (None, None, None))
    monkeypatch.setattr(am.AdaptiveFrequency, "should_use_llm",
                        staticmethod(lambda sig, ind: True))
    monkeypatch.setattr(am.TieredPipeline, "effective_tier",
                        staticmethod(lambda ind, sig: 2))
    return a, client


class TestThePrimaryPath:
    def test_a_paused_primary_is_not_asked_and_the_card_still_says_why(
            self, the_llm_decides, monkeypatch, clock):
        a, client = _to_the_primary(monkeypatch, tunnel_down, _tunnel_cfg())
        for _ in range(3):
            _run(a._llm_thesis(_signal(), {}, why={}))
        assert client.calls == 2, "the third analysis does not call the tunnel"
        health = a.llm_health()
        assert health["degraded_streak"] == 3, "every analysis still fell to the rules"
        assert fc.cause_of(health["last_error"]) == fc.NETWORK
        primary = health["chain_walk"][0]
        assert primary["provider"] == "runeclaw"
        assert primary["outcome"] == fc.PAUSED
        sentence = fc.chain_coverage_sentence(health["chain_walk"], 3)
        assert "paused" in sentence and "failed" not in sentence.replace("failing", "")

    def test_the_primary_is_asked_again_once_the_pause_is_over(
            self, the_llm_decides, monkeypatch, clock):
        answer = '{"direction": "LONG", "confidence": 0.7, "reasoning": "x Against: y"}'
        replies = iter([tunnel_down, tunnel_down, lambda: answer])
        a, client = _to_the_primary(monkeypatch, lambda: next(replies)(), _tunnel_cfg())
        _run(a._llm_thesis(_signal(), {}, why={}))
        _run(a._llm_thesis(_signal(), {}, why={}))
        clock.advance(30.0)
        _run(a._llm_thesis(_signal(), {}, why={}))
        assert client.calls == 3
        assert a.llm_health()["degraded_streak"] == 0, "the probe answered"
        (row,) = eh.LLM_HEALTH.snapshot()
        assert (row["state"], row["ok"]) == (eh.CLOSED, 1), (
            "the answer closed the breaker; it was not merely let go")

    def test_the_primary_is_keyed_by_the_model_it_calls(
            self, the_llm_decides, monkeypatch, clock):
        """The analyzer calls its scan or thesis model on the configured
        endpoint. A model the endpoint lacks pauses that model, and the label
        says which one was called."""
        cfg = _tunnel_cfg(model="configured-but-not-called")
        a, _client = _to_the_primary(monkeypatch, missing_model, cfg)
        _run(a._llm_thesis(_signal(), {}, why={}))
        (row,) = eh.LLM_HEALTH.snapshot()
        assert row["endpoint"] == f"runeclaw/{a.SCAN_MODEL}"
        assert a.SCAN_MODEL != cfg.model, "the premise: the two differ"
        assert not eh.LLM_HEALTH.gate_for(cfg, model=a.SCAN_MODEL).allowed
        assert eh.LLM_HEALTH.gate_for(cfg, model=a.THESIS_MODEL).allowed, (
            "the thesis model was never called, so it is not paused")

    def test_a_members_own_key_is_never_put_through_the_shared_breaker(
            self, the_llm_decides, monkeypatch, clock):
        """The analyzer's per-user route, the same rule as the chat's: the
        member's key is asked every time they ask, and counted nowhere."""
        own = LLMConfig(provider=LLMProvider.GEMINI, api_key="member-own-key-0001",
                        model="gemini-3.5-flash",
                        base_url=PROVIDER_CATALOG[LLMProvider.GEMINI]["base_url"])
        a, operator = _to_the_primary(monkeypatch, tunnel_down, _tunnel_cfg())
        member = _OpenAIShaped(tunnel_down)
        monkeypatch.setattr(a, "_maybe_user_client", lambda uid: (member, own))
        for _ in range(3):
            _run(a._llm_thesis(_signal(), {}, user_id="u1", why={}))
        assert (member.calls, operator.calls) == (3, 0)
        assert eh.LLM_HEALTH.snapshot() == []

    def test_a_pause_is_not_a_fresh_rejection_of_the_key(
            self, the_llm_decides, monkeypatch, clock):
        """The rejected key was condemned on the call that was rejected. A
        pause makes no call, so it may not condemn a key the operator has
        since checked and found working."""
        key = "rc-key-0001"
        auth = lambda: _status_error(openai.AuthenticationError, 401, {  # noqa: E731
            "error": {"message": "invalid api key", "type": "invalid_request_error"}},
            TUNNEL + "/chat/completions")
        a, client = _to_the_primary(monkeypatch, auth, _tunnel_cfg(api_key=key))
        _run(a._llm_thesis(_signal(), {}, why={}))
        assert key_health.status_of(key) == key_health.INVALID, "the premise"
        key_health.mark_valid(key, source="test")
        _run(a._llm_thesis(_signal(), {}, why={}))
        assert client.calls == 1
        assert key_health.status_of(key) == key_health.VALID


@pytest.fixture(autouse=True)
def _forget_key_health():
    key_health.reset()
    yield
    key_health.reset()


# ── what the walk's card says about a paused provider ──────────────────────

def _walk(*rows):
    return [{"provider": p, "outcome": o, "error": ""} for p, o in rows]


class TestTheCoverageSentence:
    def test_nothing_asked_because_the_only_provider_is_paused(self):
        out = fc.chain_coverage_sentence(_walk(("runeclaw", fc.PAUSED)), 9)
        assert out.startswith("<b>No LLM provider was asked</b>")
        assert "1 is paused after failing recently" in out
        assert "no usable key" not in out, "a paused provider has a key"

    def test_paused_and_keyless_are_counted_apart(self):
        out = fc.chain_coverage_sentence(_walk(
            ("runeclaw", fc.PAUSED), ("gemini", fc.NO_KEY), ("groq", fc.NO_KEY)), 9)
        assert "1 is paused after failing recently and 2 have no usable key" in out

    def test_a_walk_that_asked_someone_names_the_paused_ones_too(self):
        out = fc.chain_coverage_sentence(_walk(
            ("runeclaw", fc.SKIPPED_PRIMARY), ("groq", fc.PAUSED),
            ("deepseek", fc.NO_KEY)), 4)
        assert "1 of 3 providers was tried, and it failed" in out
        assert "1 more is paused after failing recently and was not asked" in out
        assert "The other has no usable key" in out

    def test_a_walk_with_no_paused_step_reads_as_it_always_did(self):
        out = fc.chain_coverage_sentence(_walk(
            ("alibaba", fc.SKIPPED_PRIMARY), ("gemini", fc.NO_KEY)), 9)
        assert "paused" not in out
        assert "1 of 2 providers was tried" in out

    def test_the_summary_counts_paused_apart_from_asked_and_unclassified(self):
        s = fc.attempt_summary(_walk(("a", fc.PAUSED), ("b", fc.FAILED), ("c", fc.NO_KEY)))
        assert (s["paused"], s["asked"], s["not_contacted"], s["unclassified"]) == (1, 1, 1, 0)


# ── the surfaces that read the counts ───────────────────────────────────────

class TestMetrics:
    def test_metrics_publish_per_provider_counts_and_nothing_else(self, clock):
        from bot.web.dashboard_server import _render_prometheus

        assert "runeclaw_llm_" not in _render_prometheus(SimpleNamespace()), (
            "no endpoint asked yet: no series, not a row of zeros")
        tunnel = _tunnel_cfg(api_key="rc-key-do-not-publish")
        _fail(eh.LLM_HEALTH, tunnel, tunnel_down, times=2)
        eh.LLM_HEALTH.gate_for(tunnel)
        eh.LLM_HEALTH.gate_for(CHAT_TIER).answered()
        text = _render_prometheus(SimpleNamespace())
        lines = set(text.splitlines())
        assert 'runeclaw_llm_calls_total{provider="runeclaw",outcome="network"} 2' in lines
        assert 'runeclaw_llm_calls_total{provider="anthropic",outcome="ok"} 1' in lines
        assert 'runeclaw_llm_calls_skipped_total{provider="runeclaw"} 1' in lines
        assert 'runeclaw_llm_pauses_total{provider="runeclaw"} 1' in lines
        assert 'runeclaw_llm_endpoints_paused{provider="runeclaw"} 1' in lines
        assert 'runeclaw_llm_endpoints_paused{provider="anthropic"} 0' in lines
        for secret in ("tunnel-host", "rc-key", "runeclaw-v6", "claude-haiku",
                       OPERATOR_KEY, BODY_MARKER):
            assert secret not in text, secret


def _breaker_block(out: str) -> list[str]:
    """The endpoint lines of /llmstatus's "Endpoint breakers" block, alone.

    The card above that block, "How each tier is routed", prints the same
    `provider/model` label for the chat tier (anthropic/claude-haiku-5-5), so
    a search over the whole card finds that routing line first. The block
    runs from its heading to the next blank line.
    """
    lines = out.splitlines()
    start = next(i for i, ln in enumerate(lines)
                 if ln.startswith("Endpoint breakers"))
    block = []
    for ln in lines[start + 1:]:
        if not ln.strip():
            break
        block.append(ln)
    return block


async def _llmstatus() -> str:
    """What /llmstatus sends the operator, markup stripped (the suite's own
    handler pattern, tests/test_telegram_commands.py)."""
    from unittest.mock import AsyncMock, MagicMock

    from bot.core.engine import RuneClawEngine
    from bot.skills.telegram_handler import TelegramHandler

    handler = TelegramHandler(RuneClawEngine())
    handler.users.seed_admin(str(6307156912))
    update = MagicMock()
    update.effective_user.id = 6307156912
    update.effective_user.first_name = "Op"
    update.effective_chat.id = 6307156912
    update.message.reply_text = AsyncMock()
    update.message.text = "/llmstatus"
    update.callback_query = None
    ctx = MagicMock()
    ctx.args = []
    await handler._cmd_llmstatus(update, ctx)
    sent = "\n".join(call[0][0] if call[0] else call.kwargs.get("text", "")
                     for call in update.message.reply_text.call_args_list)
    return re.sub(r"<[^>]+>", "", sent)


class TestLlmStatus:
    @pytest.mark.asyncio
    async def test_the_operator_sees_each_endpoint_its_state_and_its_counts(self, clock):
        _fail(eh.LLM_HEALTH, _tunnel_cfg(api_key="rc-key-do-not-publish"), tunnel_down, times=2)
        _fail(eh.LLM_HEALTH, CHAT_TIER, usage_limit)
        eh.LLM_HEALTH.gate_for(CHAT_TIER)
        out = await _llmstatus()
        assert "Endpoint breakers" in out
        tunnel_line = next(ln for ln in _breaker_block(out) if "runeclaw/runeclaw-v6" in ln)
        assert "paused" in tunnel_line and "network" in tunnel_line
        assert "next try in 30s" in tunnel_line
        assert "failed 2" in tunnel_line and "skipped 0" in tunnel_line
        claude_line = next(ln for ln in _breaker_block(out)
                           if "anthropic/claude-haiku-5-5" in ln)
        assert "paused" in claude_line and "quota" in claude_line
        assert "next try in 10m" in claude_line and "skipped 1" in claude_line
        for secret in ("tunnel-host", "rc-key-do-not-publish", BODY_MARKER, "regain"):
            assert secret not in out, secret

    @pytest.mark.asyncio
    async def test_an_endpoint_answering_again_reads_as_in_use(self, clock):
        _fail(eh.LLM_HEALTH, _tunnel_cfg(), tunnel_down, times=2)
        clock.advance(30.0)
        eh.LLM_HEALTH.gate_for(_tunnel_cfg()).answered()
        out = await _llmstatus()
        tunnel_line = next(ln for ln in _breaker_block(out) if "runeclaw/runeclaw-v6" in ln)
        assert "in use" in tunnel_line and "paused" not in tunnel_line
        assert "pauses 1" in tunnel_line, "the pause it came back from is still counted"

    @pytest.mark.asyncio
    async def test_no_endpoint_asked_yet_prints_no_breaker_block(self):
        out = await _llmstatus()
        assert "Endpoint breakers" not in out

    @pytest.mark.asyncio
    async def test_the_operator_sees_which_fallback_steps_have_no_key(self, monkeypatch):
        """A fallback exists only where its key does. The card says which
        steps of each chain can be asked, naming the variable to set and never
        a key."""
        _clear_chain_keys(monkeypatch)
        monkeypatch.setenv("GROQ_API_KEY", "groq-key-do-not-publish")
        out = await _llmstatus()
        chat_line = next(ln for ln in out.splitlines() if ln.startswith("chat:"))
        assert "groq ✓" in chat_line and "gemini ✗" in chat_line
        assert "deepseek ✗" in chat_line
        analysis_line = next(ln for ln in out.splitlines() if ln.startswith("analysis:"))
        assert "groq ✓" in analysis_line and "alibaba ✗" in analysis_line
        unset = next(ln for ln in out.splitlines() if ln.startswith("unset:"))
        assert "GEMINI_API_KEY" in unset and "GROQ_API_KEY" not in unset
        assert "groq-key-do-not-publish" not in out


# ── the dictionary ──────────────────────────────────────────────────────────

def test_the_paused_reply_formats_in_every_language():
    entry = _STRINGS["chat_all_paused"]
    for lang, text in entry.items():
        assert text.count("{minutes}") == 1, lang
        assert "7" in text.format(minutes=7), lang
