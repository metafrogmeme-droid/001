"""ChartReader beta behind the website: ``POST /gateway/chartreader/predict``
(``bot/chartreader/gateway.py``), mounted by the real ``build_gateway``.

* the route sits behind the gateway's shared secret like every other one;
* flag off: 404, before the body is read;
* flag on: the reply is the same reading Telegram prints, as JSON;
* a caller outside the allowlist gets the same 404 as a closed flag;
* the identity is a Telegram id or ``web:<n>``, and anything else is a 400;
* a picture over aiohttp's default 1 MiB body limit is still read, and a body
  over this route's own limit is refused without being read to the end;
* the handler never reaches for the engine or the Telegram handler: both are
  stand-ins that raise.
"""
from __future__ import annotations

import base64

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.chartreader import client, gateway, limits, reader, settings
from tests import chartreader_fakes as fakes

SECRET = "g" * 40
PATH = "/chartreader/predict"


class _Untouchable:
    def __getattr__(self, name: str):
        raise AssertionError(f"the ChartReader route reached for {name}")


@pytest.fixture
def beta(monkeypatch):
    for name in (settings.USERS, settings.TOKEN, settings.DAILY_LIMIT, settings.MIN_GAP_SECONDS):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(settings.FLAG, "1")
    monkeypatch.setenv(settings.URL, "http://127.0.0.1:9")
    monkeypatch.setenv("WEB_GATEWAY_SECRET", SECRET)
    monkeypatch.setattr(reader, "LIMITER", limits.Limiter())
    calls: list = []

    async def predict(img, **kw):
        calls.append((img, kw))
        return client.parse(fakes.GOOD)

    monkeypatch.setattr(client, "predict", predict)
    return calls


async def _post(body, *, secret: str | None = SECRET, raw: bytes | None = None):
    from bot.web.user_gateway import build_gateway

    app = build_gateway(_Untouchable(), _Untouchable())
    async with TestClient(TestServer(app)) as http:
        headers = {"X-Gateway-Secret": secret} if secret else {}
        if raw is not None:
            resp = await http.post(PATH, data=raw, headers=dict(headers, **{"Content-Type": "application/json"}))
        else:
            resp = await http.post(PATH, json=body, headers=headers)
        return resp.status, await resp.json()


def _body(raw: bytes, who: str = "4242", **extra):
    return dict({"telegram_id": who, "image_b64": base64.b64encode(raw).decode("ascii")}, **extra)


async def test_the_route_is_behind_the_gateway_secret(beta):
    status, _ = await _post(_body(fakes.jpeg()), secret=None)
    assert status == 403
    status, _ = await _post(_body(fakes.jpeg()), secret="x" * 40)
    assert status == 403
    assert beta == []


async def test_flag_off_is_404_and_nothing_is_read(beta, monkeypatch):
    monkeypatch.delenv(settings.FLAG)
    status, body = await _post(_body(fakes.jpeg()))
    assert (status, body) == (404, {"error": "not_found"})
    assert beta == []
    # Off is decided before the body is looked at: a body that would be a 400
    # while on is the same 404, so the answer does not say a route is there.
    assert await _post(None, raw=b"{not json") == (404, {"error": "not_found"})
    assert await _post({"telegram_id": "4242"}) == (404, {"error": "not_found"})
    monkeypatch.setenv(settings.FLAG, "1")
    assert (await _post(None, raw=b"{not json"))[0] == 400


async def test_flag_on_the_reply_is_the_reading(beta):
    status, body = await _post(_body(fakes.jpeg(), timeframe="4h", symbol="eth"))
    assert status == 200
    assert body == {"state": "read", "lines": [
        reader.LABEL,
        "Pattern: Ascending triangle",
        "Confidence: 72% (model score, uncalibrated)",
        "Reason: Higher lows pressing into a flat resistance.",
    ]}
    img, kw = beta[0]
    assert fakes.MARK.encode() not in img.data
    assert kw["timeframe"] == "4h" and kw["symbol"] == "ETH"


async def test_a_web_only_account_is_a_user_of_its_own(beta):
    assert (await _post(_body(fakes.jpeg(), who="web:7")))[0] == 200
    status, body = await _post(_body(fakes.jpeg(), who="web:7"))
    assert status == 200 and body["state"] == "rate_limited" and body["lines"][0] == reader.LABEL
    assert (await _post(_body(fakes.jpeg(), who="web:8")))[1]["state"] == "read"


async def test_a_caller_outside_the_allowlist_gets_the_closed_flags_404(beta, monkeypatch):
    monkeypatch.setenv(settings.USERS, "7")
    assert await _post(_body(fakes.jpeg(), who="4242")) == (404, {"error": "not_found"})
    assert await _post(_body(fakes.jpeg(), who="web:7")) == (404, {"error": "not_found"})
    assert (await _post(_body(fakes.jpeg(), who="7")))[0] == 200
    # The allowlist is asked before the picture: an outsider who sends none is
    # told 404 like any other outsider, and a listed user is told what is wrong.
    assert await _post({"telegram_id": "4242"}) == (404, {"error": "not_found"})
    assert (await _post({"telegram_id": "7"}))[0] == 400


@pytest.mark.parametrize("who", ["", "abc", "7; drop", "web:", "web:x", "-7", " 7"])
async def test_an_identity_that_is_not_one_is_a_400(beta, who):
    status, body = await _post(_body(fakes.jpeg(), who=who))
    assert (status, body) == (400, {"error": "bad_request"})
    assert beta == []


@pytest.mark.parametrize("body", [
    {"telegram_id": "4242"},
    {"telegram_id": "4242", "image_b64": ""},
    {"telegram_id": "4242", "image_b64": "not base64!"},
    {"telegram_id": "4242", "image_b64": 7},
    [1, 2, 3],
])
async def test_a_body_without_a_picture_is_a_400(beta, body):
    assert await _post(body) == (400, {"error": "bad_request"})
    assert beta == []


async def test_a_body_that_is_not_json_is_a_400(beta):
    assert await _post(None, raw=b"{not json") == (400, {"error": "bad_request"})


async def test_a_picture_over_one_mebibyte_is_still_read(beta):
    raw = fakes.noise_png()
    assert len(raw) > 1024 * 1024, "the fixture is under aiohttp's default body limit, so the limit is not tested"
    status, body = await _post(_body(raw))
    assert status == 200 and body["state"] == "read"


async def test_a_body_over_this_routes_limit_is_refused_as_too_large(beta):
    status, body = await _post(None, raw=b'{"telegram_id": "4242", "image_b64": "' + b"A" * gateway.BODY_MAX + b'"}')
    assert status == 200
    assert body == {"state": "bad_image", "lines": [reader.LABEL, "That picture is over the 5 MB limit."]}
    assert beta == []


async def test_a_refused_picture_and_an_unset_backend_are_answers_not_errors(beta, monkeypatch):
    status, body = await _post(_body(fakes.gif()))
    assert status == 200 and body["state"] == "bad_image"
    monkeypatch.delenv(settings.URL)
    status, body = await _post(_body(fakes.jpeg()))
    assert status == 200 and body["state"] == "offline"
    assert body["lines"] == [reader.LABEL, "Beta backend offline. Nothing was read."]
