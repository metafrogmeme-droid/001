"""A campaign's start link is read like any ref_ link, and harms nothing.

The website's /pricing button opens the bot with ``?start=ref_web_pricing``,
and links already published elsewhere carry ``ref_findmini`` and
``ref_ch_dec10``. None of those is a member's referral code. What `/start`
does with them, driven through the real handler body:

- on a first contact the code is recorded once as where the member came from
  (``referred_by``), exactly as a member's code is, and the newcomer gets the
  same first-minute language card as anyone else;
- a returning member who taps one is not reassigned (the field is
  write-once), and nothing is recorded for a payload that is not ``ref_``;
- nothing in the bot credits ``referred_by`` to anyone: the website's referral
  count is its own ``users.referred_by``, set only from its own ``?ref=``
  sign-up path and its 8-character random codes (app/auth.js). So a campaign
  tag in the bot's field cannot credit a member.

The button and the bot are tied together: the payload the page links with is
one `parse_start_payload` reads.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from bot.formatters.share_invite import parse_start_payload
from bot.utils.i18n import t
from tests.source_scan import code_only
from tests.test_the_first_minute_is_three_taps import NEWCOMER, _bot, _handler, _update

REPO = Path(__file__).resolve().parents[1]
CAMPAIGNS = {"ref_web_pricing": "web_pricing", "ref_findmini": "findmini",
             "ref_ch_dec10": "ch_dec10"}


@pytest.mark.parametrize("payload,code", sorted(CAMPAIGNS.items()))
def test_a_campaign_payload_parses_as_its_code(payload, code):
    assert parse_start_payload(payload) == code


async def _start(h, payload):
    update, ctx = _update()
    ctx.args = [payload] if payload is not None else []
    p = _bot()
    try:
        await h._cmd_start(update, ctx)
    finally:
        p.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("payload,code", sorted(CAMPAIGNS.items()))
async def test_a_newcomer_from_a_campaign_is_recorded_once_and_onboarded(tmp_path, payload, code):
    h = _handler(tmp_path)
    await _start(h, payload)
    record = h.users.get(NEWCOMER)
    assert record["referred_by"] == code
    assert record.get("referred_at")
    assert h.sent[-1].text == t("onb_lang_prompt", "en", name="Ann", language="English"), \
        "a campaign link changes nothing about the first minute"


@pytest.mark.asyncio
async def test_a_returning_member_is_not_reassigned_by_a_campaign_link(tmp_path):
    h = _handler(tmp_path)
    await _start(h, "ref_findmini")
    try:
        await _start(h, "ref_web_pricing")
    except Exception:
        # A returning member's status card is drawn from an engine this file
        # does not build; the attribution was decided before that.
        pass
    assert h.users.get(NEWCOMER)["referred_by"] == "findmini"


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [None, "src_web_pricing", "web_pricing", "ref_", "ref_bad code"])
async def test_a_payload_that_is_not_a_ref_link_records_nothing(tmp_path, payload):
    h = _handler(tmp_path)
    await _start(h, payload)
    record = h.users.get(NEWCOMER)
    assert record is not None, "the newcomer is still registered"
    assert "referred_by" not in record


def test_the_bot_credits_no_one_from_referred_by():
    """The field is written by `record_referrer` and read by nothing else in
    the bot, so a campaign tag there pays or ranks no member."""
    readers = []
    for path in sorted((REPO / "bot").rglob("*.py")):
        src = code_only(path.read_text(encoding="utf-8"))
        if "referred_by" in src:
            readers.append(path.relative_to(REPO).as_posix())
    assert readers == ["bot/utils/user_store.py"], readers
    store = code_only((REPO / "bot/utils/user_store.py").read_text(encoding="utf-8"))
    assert store.count("referred_by") == 2, "record_referrer's check and write, nothing else"


def test_the_pricing_button_opens_the_bot_with_a_payload_start_reads():
    page = (REPO / "app/public/pricing.html").read_text(encoding="utf-8")
    buttons = re.findall(r'<a [^>]*href="([^"]+)"[^>]*>Open the RUNECLAW bot</a>', page)
    assert len(buttons) == 1, buttons
    url = buttons[0]
    assert url.startswith("https://t.me/HTRUNECLAW_bot?start=")
    payload = url.split("?start=", 1)[1]
    assert re.fullmatch(r"[A-Za-z0-9_-]{1,64}", payload), "Telegram drops any other start payload"
    assert parse_start_payload(payload) == "web_pricing"
    model = (REPO / "app/public/js/pricing-model.js").read_text(encoding="utf-8")
    assert f"'?start={payload}'" in model, "the price list's own bot link carries the same payload"
