"""ChartReader beta: the switches, the limits, the picture rules, the backend
client and the reply (``bot/chartreader``, ``docs/chartreader-beta.md``).

What each group proves:

* the flag is off unless ``CHARTREADER_BETA`` is ``1`` or ``true``; the
  allowlist admits everyone when unset, only its ids when set, and nobody when
  it is set to something unreadable;
* the limiter refuses a second request inside the gap and an eleventh inside
  a day, per user, and a look does not spend a request;
* a picture is jpg, png or webp, at most 5 MB, and leaves without its
  metadata (the fixtures carry some);
* the client speaks the contract to a mock backend on loopback: success, the
  bearer token, one retry and no more, a timeout, an HTTP error, a reply that
  breaks the contract;
* every reply starts with the "Experimental" line; the flag, the allowlist,
  an unset backend, the limits and a bad picture each stop before the backend
  is asked; the log line holds a hash, the pattern, the confidence and the
  latency and no user id; nothing is written to disk.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import socket

import pytest
from aiohttp import web
from PIL import Image

from bot.chartreader import client, image, limits, reader, settings
from tests import chartreader_fakes as fakes

USER = "4242"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def beta(monkeypatch):
    """The flag on, no allowlist, the default limits, a fresh limiter."""
    for name in (settings.USERS, settings.URL, settings.TOKEN, settings.DAILY_LIMIT, settings.MIN_GAP_SECONDS):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(settings.FLAG, "1")
    clock = Clock()
    monkeypatch.setattr(reader, "LIMITER", limits.Limiter(clock=clock))
    return clock


class Predict:
    """Stands in for ``client.predict``: records each call, answers ``GOOD``."""

    def __init__(self, error: Exception | None = None, **over) -> None:
        self.calls: list = []
        self.error = error
        self.payload = dict(fakes.GOOD, **over)

    async def __call__(self, img, **kw):
        self.calls.append((img, kw))
        if self.error is not None:
            raise self.error
        return client.parse(self.payload)


# --- the switches -----------------------------------------------------------


@pytest.mark.parametrize("value", ["1", "true", " TRUE ", "True"])
def test_the_flag_is_on_for_1_and_true(value):
    assert settings.flag_on({settings.FLAG: value}) is True


@pytest.mark.parametrize("value", ["", "0", "false", "yes", "on", "enabled", "2"])
def test_the_flag_is_off_for_anything_else(value):
    assert settings.flag_on({settings.FLAG: value}) is False


def test_the_flag_is_off_when_unset(monkeypatch):
    monkeypatch.delenv(settings.FLAG, raising=False)
    assert settings.flag_on() is False
    assert settings.flag_on({}) is False


def test_no_allowlist_admits_everyone_and_a_list_admits_only_its_ids():
    assert settings.in_beta("7", {}) is True
    assert settings.in_beta("7", {settings.USERS: "  "}) is True
    env = {settings.USERS: "7, 8;9\n10"}
    assert [settings.in_beta(u, env) for u in ("7", "8", "9", "10")] == [True] * 4
    assert settings.in_beta("77", env) is False
    assert settings.in_beta("web:7", env) is False


def test_an_allowlist_nobody_can_read_admits_nobody():
    # Set, and not one Telegram id in it: closed, never "no allowlist".
    env = {settings.USERS: "patrick, @someone"}
    assert settings.in_beta("7", env) is False
    assert settings.in_beta("patrick", env) is False


def test_the_limits_default_to_ten_a_day_and_one_per_thirty_seconds():
    assert settings.daily_limit({}) == 10
    assert settings.min_gap_seconds({}) == 30.0


def test_the_limits_are_configurable_and_garbage_keeps_the_default():
    env = {settings.DAILY_LIMIT: "3", settings.MIN_GAP_SECONDS: "5.5"}
    assert settings.daily_limit(env) == 3
    assert settings.min_gap_seconds(env) == 5.5
    for bad in ("", "0", "-4", "many", "nan", "inf"):
        env = {settings.DAILY_LIMIT: bad, settings.MIN_GAP_SECONDS: bad}
        assert settings.daily_limit(env) == 10, bad
        assert settings.min_gap_seconds(env) == 30.0, bad


def test_the_backend_url_is_unset_by_default_and_must_be_http():
    assert settings.backend_url({}) == ""
    assert settings.backend_url({settings.URL: " http://10.0.0.5:8765/ "}) == "http://10.0.0.5:8765"
    assert settings.backend_url({settings.URL: "https://worker.internal"}) == "https://worker.internal"
    for bad in ("worker.internal:8765", "ftp://worker", "file:///etc/passwd", "http://"):
        assert settings.backend_url({settings.URL: bad}) == "", bad


# --- the limiter ------------------------------------------------------------


def test_a_second_request_inside_the_gap_is_refused_and_the_next_one_after_it_is_not():
    clock = Clock()
    lim = limits.Limiter(clock=clock)
    assert lim.spend(USER, 10, 30.0) is None
    clock.now += 29.0
    refusal = lim.spend(USER, 10, 30.0)
    assert refusal is not None and refusal.kind == limits.GAP
    assert refusal.retry_after_s == pytest.approx(1.0)
    clock.now += 1.0
    assert lim.spend(USER, 10, 30.0) is None


def test_the_eleventh_request_in_a_day_is_refused_until_the_first_is_a_day_old():
    clock = Clock()
    lim = limits.Limiter(clock=clock)
    for _ in range(10):
        assert lim.spend(USER, 10, 30.0) is None
        clock.now += 60.0
    refusal = lim.spend(USER, 10, 30.0)
    assert refusal is not None and refusal.kind == limits.DAILY
    # The first request was 600 s ago, so it leaves the window in 86400 - 600.
    assert refusal.retry_after_s == pytest.approx(limits.DAY_SECONDS - 600.0)
    clock.now += limits.DAY_SECONDS - 600.0
    assert lim.spend(USER, 10, 30.0) is None


def test_one_users_requests_do_not_count_against_another():
    lim = limits.Limiter(clock=Clock())
    assert lim.spend("1", 1, 30.0) is None
    assert lim.spend("1", 1, 30.0) is not None
    assert lim.spend("2", 1, 30.0) is None


def test_a_look_does_not_spend_a_request():
    clock = Clock()
    lim = limits.Limiter(clock=clock)
    for _ in range(5):
        assert lim.refusal(USER, 1, 30.0) is None
    assert lim.spend(USER, 1, 30.0) is None
    assert lim.refusal(USER, 1, 30.0) is not None


# --- the picture ------------------------------------------------------------


@pytest.mark.parametrize("make, mime", [(fakes.jpeg, "image/jpeg"), (fakes.png, "image/png"),
                                        (fakes.webp, "image/webp")])
def test_jpg_png_and_webp_are_accepted_and_leave_without_their_metadata(make, mime):
    raw = make()
    before = Image.open(io.BytesIO(raw))
    carried = (before.getexif().get(0x010E), before.info.get("Comment"))
    assert fakes.MARK in carried, "the fixture carries no metadata, so the strip is not tested"

    clean = image.clean(raw)

    assert clean.mime == mime
    assert clean.sha256 == hashlib.sha256(clean.data).hexdigest()
    assert fakes.MARK.encode() not in clean.data
    after = Image.open(io.BytesIO(clean.data))
    assert after.size == before.size
    assert len(after.getexif()) == 0
    assert not {"exif", "Comment", "icc_profile", "xmp"} & set(after.info)


def test_a_sideways_photo_is_turned_upright_before_its_orientation_tag_goes():
    clean = image.clean(fakes.jpeg(orientation=6, size=(64, 48)))
    assert Image.open(io.BytesIO(clean.data)).size == (48, 64)


@pytest.mark.parametrize("raw, code", [
    (b"", "empty"),
    (fakes.gif(), "unsupported"),
    (b"%PDF-1.7 not a picture", "unsupported"),
    (b"BM" + b"\0" * 64, "unsupported"),
    (fakes.jpeg()[:40], "unreadable"),
    (b"\x89PNG\r\n\x1a\n" + b"\0" * 64, "unreadable"),
])
def test_anything_else_is_refused_with_its_reason(raw, code):
    with pytest.raises(image.ImageRefused) as refused:
        image.clean(raw)
    assert refused.value.code == code


def test_five_megabytes_is_the_limit_and_one_byte_more_is_over_it():
    at_limit = b"\xff\xd8\xff" + b"\0" * (image.MAX_BYTES - 3)
    with pytest.raises(image.ImageRefused) as refused:
        image.clean(at_limit)
    assert refused.value.code == "unreadable"      # the size passed; the bytes are not a picture
    with pytest.raises(image.ImageRefused) as refused:
        image.clean(at_limit + b"\0")
    assert refused.value.code == "too_large"
    assert image.MAX_BYTES == 5 * 1024 * 1024


def test_a_picture_with_too_many_pixels_is_refused_before_it_is_decoded(monkeypatch):
    monkeypatch.setattr(image, "MAX_PIXELS", 64 * 48 - 1)
    with pytest.raises(image.ImageRefused) as refused:
        image.clean(fakes.png())
    assert refused.value.code == "too_many_pixels"


# --- the client and the mock backend ---------------------------------------


async def test_a_prediction_comes_back_from_the_mock_backend():
    backend = fakes.Backend((200, fakes.GOOD))
    img = image.clean(fakes.jpeg())
    async with fakes.serving(backend) as url:
        got = await client.predict(img, url=url, timeframe="4h", symbol="BTC/USDT")
    assert (got.pattern, got.model_confidence, got.reason) == (
        "Ascending triangle", 0.72, "Higher lows pressing into a flat resistance.")
    assert (got.model, got.adapter, got.backend_latency_ms) == ("qwen3-vl-4b", "chartreader-lora-v0", 412)
    assert len(backend.calls) == 1
    call = backend.calls[0]
    assert call["fields"] == {"image": img.data, "timeframe": b"4h", "symbol": b"BTC/USDT"}
    assert call["authorization"] is None


async def test_the_optional_fields_are_left_out_and_the_token_is_a_bearer_header():
    backend = fakes.Backend((200, fakes.GOOD))
    img = image.clean(fakes.png())
    async with fakes.serving(backend) as url:
        await client.predict(img, url=url, token="t0p-s3cret")
    assert set(backend.calls[0]["fields"]) == {"image"}
    assert backend.calls[0]["authorization"] == "Bearer t0p-s3cret"


async def test_a_failed_attempt_is_retried_once_and_the_second_answer_is_used():
    backend = fakes.Backend((500, {"error": "boom"}), (200, fakes.GOOD))
    async with fakes.serving(backend) as url:
        got = await client.predict(image.clean(fakes.jpeg()), url=url)
    assert got.pattern == "Ascending triangle"
    assert len(backend.calls) == 2


async def test_two_failures_are_an_error_and_there_is_no_third_attempt():
    backend = fakes.Backend((503, {"error": "loading"}))
    async with fakes.serving(backend) as url:
        with pytest.raises(client.BackendError) as failed:
            await client.predict(image.clean(fakes.jpeg()), url=url)
    assert failed.value.kind == "http_error"
    assert len(backend.calls) == 2


async def test_a_backend_that_does_not_answer_in_time_is_a_timeout():
    async def slow(request):
        await asyncio.sleep(5)
        return web.json_response(fakes.GOOD)

    backend = fakes.Backend(slow)
    async with fakes.serving(backend) as url:
        with pytest.raises(client.BackendError) as failed:
            await client.predict(image.clean(fakes.jpeg()), url=url, timeout_s=0.2)
    assert failed.value.kind == "timeout"
    assert len(backend.calls) == 2
    assert client.TIMEOUT_S == 20.0 and client.RETRIES == 1


async def test_a_backend_nobody_is_listening_on_is_unreachable():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    with pytest.raises(client.BackendError) as failed:
        await client.predict(image.clean(fakes.jpeg()), url=f"http://127.0.0.1:{port}", timeout_s=2.0)
    assert failed.value.kind == "unreachable"


async def test_a_refusal_of_the_request_is_not_retried():
    backend = fakes.Backend((400, {"error": "bad image"}))
    async with fakes.serving(backend) as url:
        with pytest.raises(client.BackendError) as failed:
            await client.predict(image.clean(fakes.jpeg()), url=url)
    assert failed.value.kind == "http_error"
    assert len(backend.calls) == 1


async def test_a_redirect_is_not_followed():
    async def redirect(request):
        raise web.HTTPFound("/somewhere-else")

    backend = fakes.Backend(redirect)
    async with fakes.serving(backend) as url:
        with pytest.raises(client.BackendError) as failed:
            await client.predict(image.clean(fakes.jpeg()), url=url, token="t0p-s3cret")
    assert failed.value.kind == "http_error"
    assert backend.elsewhere == []


@pytest.mark.parametrize("body", [
    b"not json",
    b"[1, 2, 3]",
    b"{}",
    {k: v for k, v in fakes.GOOD.items() if k != "reason"},
    {k: v for k, v in fakes.GOOD.items() if k != "adapter"},
    dict(fakes.GOOD, confidence=1.2),
    dict(fakes.GOOD, confidence=-0.1),
    dict(fakes.GOOD, confidence="0.5"),
    dict(fakes.GOOD, confidence=True),
    dict(fakes.GOOD, confidence=float("nan")),
    dict(fakes.GOOD, confidence=None),
    dict(fakes.GOOD, pattern="   "),
    dict(fakes.GOOD, pattern=7),
    dict(fakes.GOOD, latency_ms=-1),
    dict(fakes.GOOD, latency_ms=2.5),
    b"{" + b" " * 70_000 + b"}",
])
async def test_a_200_that_breaks_the_contract_is_a_bad_response_and_is_not_retried(body):
    backend = fakes.Backend((200, body))
    async with fakes.serving(backend) as url:
        with pytest.raises(client.BackendError) as failed:
            await client.predict(image.clean(fakes.jpeg()), url=url)
    assert failed.value.kind == "bad_response"
    assert len(backend.calls) == 1


@pytest.mark.parametrize("confidence", [0, 0.0, 1, 1.0, 0.5])
def test_the_ends_of_the_confidence_range_are_inside_it(confidence):
    assert client.parse(dict(fakes.GOOD, confidence=confidence)).model_confidence == float(confidence)


# --- the reply --------------------------------------------------------------


async def test_a_read_is_the_label_the_pattern_the_confidence_and_one_line_of_reason(beta, monkeypatch):
    monkeypatch.setenv(settings.TOKEN, "t0p-s3cret")
    backend = fakes.Backend((200, fakes.GOOD))
    async with fakes.serving(backend) as url:
        monkeypatch.setenv(settings.URL, url)
        got = await reader.read_chart(USER, fakes.jpeg(), timeframe="4H", symbol="btc/usdt")
    assert got.state == reader.READ
    assert got.lines() == [
        "🧪 Experimental ChartReader beta, not trading advice",
        "Pattern: Ascending triangle",
        "Confidence: 72% (model score, uncalibrated)",
        "Reason: Higher lows pressing into a flat resistance.",
    ]
    assert got.for_web() == {"state": "read", "lines": got.lines()}
    call = backend.calls[0]
    assert call["fields"]["timeframe"] == b"4h" and call["fields"]["symbol"] == b"BTC/USDT"
    assert call["authorization"] == "Bearer t0p-s3cret"
    assert fakes.MARK.encode() not in call["fields"]["image"]


@pytest.mark.parametrize("confidence, shown", [(0.0, "0%"), (1.0, "100%"), (0.005, "0%"), (0.995, "100%"),
                                               (0.5, "50%")])
async def test_the_confidence_is_a_whole_percent_from_0_to_100(beta, monkeypatch, confidence, shown):
    monkeypatch.setenv(settings.URL, "http://127.0.0.1:9")
    got = await reader.read_chart(USER, fakes.jpeg(), predict=Predict(confidence=confidence))
    assert got.lines()[2] == f"Confidence: {shown} (model score, uncalibrated)"


async def test_the_models_words_are_one_line_each_and_escaped_for_telegram(beta, monkeypatch):
    monkeypatch.setenv(settings.URL, "http://127.0.0.1:9")
    predict = Predict(pattern="Bull <b>flag</b>\nBUY NOW", reason="Line one.\n\nLine  two & more. " + "x" * 600)
    got = await reader.read_chart(USER, fakes.jpeg(), predict=predict)
    lines = got.lines()
    assert len(lines) == 4
    assert lines[1] == "Pattern: Bull <b>flag</b> BUY NOW"
    assert lines[3].startswith("Reason: Line one. Line two & more. xxx") and lines[3].endswith("…")
    assert len(lines[3]) <= len("Reason: ") + reader.REASON_MAX
    html = got.html()
    assert html.startswith(reader.LABEL + "\n")
    assert "<b>" not in html and "&lt;b&gt;flag&lt;/b&gt;" in html and "two &amp; more" in html


def _every_reading():
    yield reader.Reading(reader.READ, pattern="Flag", confidence_pct=50, reason="Because.")
    for state in (reader.OFF, reader.NOT_IN_BETA, reader.OFFLINE, reader.RATE_LIMITED, reader.BAD_IMAGE,
                  reader.BACKEND_ERROR):
        yield reader.Reading(state, message="A sentence.")


def test_every_reply_starts_with_the_experimental_line():
    assert reader.LABEL == "🧪 Experimental ChartReader beta, not trading advice"
    for reading in _every_reading():
        assert reading.lines()[0] == reader.LABEL, reading.state
        assert "\n".join(reading.lines()).startswith(reader.LABEL + "\n"), reading.state
        assert reading.html().startswith(reader.LABEL + "\n"), reading.state
        assert reading.for_web()["lines"][0] == reader.LABEL, reading.state


async def test_flag_off_the_backend_is_never_asked(beta, monkeypatch):
    monkeypatch.setenv(settings.URL, "http://127.0.0.1:9")
    predict = Predict()
    monkeypatch.delenv(settings.FLAG)
    assert (await reader.read_chart(USER, fakes.jpeg(), predict=predict)).state == reader.OFF
    assert predict.calls == []
    monkeypatch.setenv(settings.FLAG, "1")
    assert (await reader.read_chart(USER, fakes.jpeg(), predict=predict)).state == reader.READ
    assert len(predict.calls) == 1


async def test_someone_outside_the_allowlist_is_not_in_the_beta(beta, monkeypatch):
    monkeypatch.setenv(settings.URL, "http://127.0.0.1:9")
    monkeypatch.setenv(settings.USERS, "1,2")
    predict = Predict()
    assert (await reader.read_chart(USER, fakes.jpeg(), predict=predict)).state == reader.NOT_IN_BETA
    assert predict.calls == []
    assert (await reader.read_chart("2", fakes.jpeg(), predict=predict)).state == reader.READ


async def test_no_backend_url_answers_beta_backend_offline_and_spends_no_request(beta):
    predict = Predict()
    for _ in range(3):
        got = await reader.read_chart(USER, fakes.jpeg(), predict=predict)
        assert got.state == reader.OFFLINE
        assert got.lines() == [reader.LABEL, "Beta backend offline. Nothing was read."]
    assert predict.calls == []
    assert reader.LIMITER.refusal(USER, 10, 30.0) is None


async def test_the_gap_and_the_daily_limit_are_friendly_refusals(beta, monkeypatch):
    monkeypatch.setenv(settings.URL, "http://127.0.0.1:9")
    monkeypatch.setenv(settings.DAILY_LIMIT, "2")
    predict = Predict()
    assert (await reader.read_chart(USER, fakes.jpeg(), predict=predict)).state == reader.READ

    beta.now += 10
    got = await reader.read_chart(USER, fakes.jpeg(), predict=predict)
    assert got.state == reader.RATE_LIMITED
    assert got.lines() == [reader.LABEL, "One chart every 30 seconds, please. Try again in 20 seconds."]

    beta.now += 20
    assert (await reader.read_chart(USER, fakes.jpeg(), predict=predict)).state == reader.READ
    beta.now += 3600
    got = await reader.read_chart(USER, fakes.jpeg(), predict=predict)
    assert got.state == reader.RATE_LIMITED
    assert got.lines() == [reader.LABEL,
                           "That is 2 chart reads in 24 hours, the beta's limit. Try again in about 23 hours."]
    assert len(predict.calls) == 2

    # Somebody else is not held by this user's count.
    assert (await reader.read_chart("5", fakes.jpeg(), predict=predict)).state == reader.READ


@pytest.mark.parametrize("raw, sentence", [
    (fakes.gif(), "That file is not a JPG, PNG or WebP picture."),
    (b"", "That file is empty."),
    (b"\xff\xd8\xff" + b"\0" * image.MAX_BYTES, "That picture is over the 5 MB limit."),
    (fakes.jpeg()[:40], "That picture could not be opened."),
])
async def test_a_refused_picture_says_why_and_spends_no_request(beta, monkeypatch, raw, sentence):
    monkeypatch.setenv(settings.URL, "http://127.0.0.1:9")
    predict = Predict()
    got = await reader.read_chart(USER, raw, predict=predict)
    assert got.state == reader.BAD_IMAGE
    assert got.lines() == [reader.LABEL, sentence]
    assert predict.calls == []
    # No request was spent, so a good picture straight after is read.
    assert (await reader.read_chart(USER, fakes.png(), predict=predict)).state == reader.READ


@pytest.mark.parametrize("kind, sentence", [
    ("timeout", "The beta backend did not answer in time. Nothing was read. Try again later."),
    ("unreachable", "The beta backend could not be reached. Nothing was read. Try again later."),
    ("http_error", "The beta backend answered with an error. Nothing was read. Try again later."),
    ("bad_response", "The beta backend sent an answer that could not be read. Nothing was read."),
])
async def test_a_backend_failure_is_a_clean_sentence_and_never_the_exceptions_text(beta, monkeypatch, kind, sentence):
    monkeypatch.setenv(settings.URL, "http://10.9.8.7:8765")
    predict = Predict(error=client.BackendError(kind, "ClientConnectorError http://10.9.8.7:8765 token=abc"))
    got = await reader.read_chart(USER, fakes.jpeg(), predict=predict)
    assert got.state == reader.BACKEND_ERROR
    assert got.lines() == [reader.LABEL, sentence]
    assert "10.9.8.7" not in "\n".join(got.lines()) and "token" not in "\n".join(got.lines())
    # The attempt reached the worker, so it counts.
    assert reader.LIMITER.refusal(USER, 10, 30.0) is not None


async def test_an_exception_nobody_expected_is_still_a_clean_sentence(beta, monkeypatch):
    monkeypatch.setenv(settings.URL, "http://10.9.8.7:8765")
    got = await reader.read_chart(USER, fakes.jpeg(), predict=Predict(error=RuntimeError("secret detail")))
    assert got.state == reader.BACKEND_ERROR
    assert "secret detail" not in "\n".join(got.lines())


async def test_the_log_line_is_a_hash_the_pattern_the_confidence_and_the_latency(beta, monkeypatch, caplog):
    monkeypatch.setenv(settings.URL, "http://127.0.0.1:9")
    predict = Predict()
    with caplog.at_level(logging.INFO, logger="runeclaw.chartreader"):
        await reader.read_chart("987654321", fakes.jpeg(), symbol="DOGE", timeframe="1d", predict=predict)
    records = [r for r in caplog.records if r.name == "runeclaw.chartreader"]
    assert len(records) == 1
    # The five values, read off the record itself: there is no sixth to hold a user id or a caption.
    assert records[0].msg == "chartreader outcome=%s hash=%s pattern=%r confidence=%s latency_ms=%s"
    outcome, sha, pattern, confidence, latency_ms = records[0].args
    assert (outcome, sha, pattern, confidence) == ("read", predict.calls[0][0].sha256, "Ascending triangle", 0.72)
    assert isinstance(latency_ms, int) and latency_ms >= 0


async def test_a_refusal_is_logged_without_a_pattern_and_without_the_user(beta, monkeypatch, caplog):
    monkeypatch.setenv(settings.URL, "http://127.0.0.1:9")
    with caplog.at_level(logging.INFO, logger="runeclaw.chartreader"):
        await reader.read_chart("987654321", fakes.gif(), predict=Predict())
    records = [r for r in caplog.records if r.name == "runeclaw.chartreader"]
    assert [r.args for r in records] == [("bad_image/unsupported", None, None, None, None)]


async def test_nothing_is_written_to_disk(beta, monkeypatch, tmp_path):
    monkeypatch.setenv(settings.URL, "http://127.0.0.1:9")
    monkeypatch.setenv("RUNECLAW_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.chdir(tmp_path)
    for raw in (fakes.jpeg(), fakes.png(), fakes.gif()):
        await reader.read_chart(USER, raw, predict=Predict())
    assert list(tmp_path.rglob("*")) == []


def test_a_look_before_the_download_refuses_what_the_read_would(beta, monkeypatch):
    assert reader.precheck(USER).state == reader.OFFLINE
    monkeypatch.setenv(settings.URL, "http://127.0.0.1:9")
    assert reader.precheck(USER) is None
    assert reader.precheck(USER, declared_size=image.MAX_BYTES) is None
    assert reader.precheck(USER, declared_size=image.MAX_BYTES + 1).state == reader.BAD_IMAGE
    monkeypatch.setenv(settings.USERS, "1")
    assert reader.precheck(USER).state == reader.NOT_IN_BETA
    monkeypatch.delenv(settings.USERS)
    assert reader.LIMITER.spend(USER, 10, 30.0) is None
    assert reader.precheck(USER).state == reader.RATE_LIMITED
    monkeypatch.delenv(settings.FLAG)
    assert reader.precheck(USER).state == reader.OFF


@pytest.mark.parametrize("timeframe, symbol, sent", [
    ("4h", "BTC", {"timeframe": "4h", "symbol": "BTC"}),
    ("15m", "eth/usdt", {"timeframe": "15m", "symbol": "ETH/USDT"}),
    ("1D", "", {"timeframe": "1d"}),
    ("1M", "", {"timeframe": "1M"}),
    ("soon", "BTC; rm -rf", {}),
    ("", "x" * 40, {}),
])
async def test_only_a_hint_shaped_like_a_timeframe_or_a_symbol_is_passed_on(beta, monkeypatch, timeframe, symbol,
                                                                            sent):
    monkeypatch.setenv(settings.URL, "http://127.0.0.1:9")
    predict = Predict()
    await reader.read_chart(USER, fakes.jpeg(), timeframe=timeframe, symbol=symbol, predict=predict)
    kw = predict.calls[0][1]
    assert {k: v for k, v in kw.items() if k in ("timeframe", "symbol") and v} == sent
