"""ChartReader beta on Telegram (``bot/skills/chartreader_commands.py``).

What each test proves:

* flag off: no handler is registered, by the mixin and by the real
  ``build_app``; the callback itself does nothing if it is called anyway;
* flag on: one handler, registered ahead of the operator's vision chat, and
  it claims a photo or an image document from someone in the beta, in a
  private chat or under a ``/chartreader`` caption. It leaves an admin's
  captioned question, a group's pictures and everything else where they were;
* the reply is the label, the pattern, the confidence and one line of reason,
  for a photo and for an image document;
* a file declared over 5 MB, an unset backend and the rate limit each answer
  before anything is downloaded; a download that fails says so and spends no
  request;
* the host's engine, registry and user store are never touched: the stand-in
  raises on any attribute the mixin was not given.
"""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest
from telegram import Chat, Document, Message, PhotoSize, Update, User
from telegram.ext import MessageHandler

from bot.chartreader import client, image, limits, reader, settings
from bot.skills import chartreader_commands as cmds
from tests import chartreader_fakes as fakes

USER = 4242
ADMIN = 1


class _Host(cmds.ChartReaderCommands):
    """Only what the mixin is given. Anything else it reaches for is a failure."""

    def __init__(self) -> None:
        self.sent: list = []

    async def _send(self, update, text, reply_markup=None, edit=False) -> None:
        self.sent.append(text)

    def _is_admin_id(self, tg_id: str) -> bool:
        return tg_id == str(ADMIN)

    def __getattr__(self, name: str):
        raise AssertionError(f"the ChartReader handler reached for self.{name}")


class _Predict:
    def __init__(self) -> None:
        self.calls: list = []

    async def __call__(self, img, **kw):
        self.calls.append((img, kw))
        return client.parse(fakes.GOOD)


class _TgFile:
    """A PhotoSize or a Document, as far as the handler reads one."""

    def __init__(self, raw: bytes, declared=..., mime=None, fail: bool = False) -> None:
        self.raw = raw
        self.file_size = len(raw) if declared is ... else declared
        self.mime_type = mime
        self.fail = fail
        self.downloads = 0

    async def get_file(self):
        self.downloads += 1
        if self.fail:
            raise RuntimeError("telegram said no: https://api.telegram.org/bot123:SECRET/getFile")

        async def download_as_bytearray():
            return bytearray(self.raw)

        return NS(download_as_bytearray=download_as_bytearray)


def _update(tg_file: _TgFile, *, document: bool = False, caption=None, user: int = USER, chat_type: str = "private"):
    message = NS(photo=[] if document else [NS(file_size=1), tg_file], document=tg_file if document else None,
                 caption=caption, from_user=NS(id=user), chat=NS(id=user, type=chat_type))
    return NS(message=message, effective_user=message.from_user, effective_chat=message.chat, callback_query=None)


@pytest.fixture
def beta(monkeypatch):
    for name in (settings.USERS, settings.TOKEN, settings.DAILY_LIMIT, settings.MIN_GAP_SECONDS):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(settings.FLAG, "1")
    monkeypatch.setenv(settings.URL, "http://127.0.0.1:9")
    monkeypatch.setattr(reader, "LIMITER", limits.Limiter())
    predict = _Predict()
    monkeypatch.setattr(client, "predict", predict)
    return predict


# --- registration -----------------------------------------------------------


def test_flag_off_nothing_is_registered(monkeypatch):
    monkeypatch.delenv(settings.FLAG, raising=False)
    assert _Host()._chartreader_handlers() == []


def test_flag_on_one_handler_is_registered(beta):
    host = _Host()
    handlers = host._chartreader_handlers()
    assert len(handlers) == 1 and isinstance(handlers[0], MessageHandler)
    assert handlers[0].callback == host._handle_chart_image


def _built_app():
    """The real ``build_app`` with the network-facing builder faked, as
    ``tests/test_a_slash_command_is_in_the_transcript.py`` drives it."""
    from bot.skills import telegram_handler as th

    class _App:
        def __init__(self) -> None:
            self.handlers: list = []
            self.bot_data: dict = {}

        def add_handler(self, handler) -> None:
            self.handlers.append(handler)

        def add_error_handler(self, fn) -> None:
            pass

    class _Builder:
        def __init__(self) -> None:
            self.app = _App()

        def __getattr__(self, name):
            return lambda *a, **k: self

        def build(self):
            return self.app

    handler = th.TelegramHandler.__new__(th.TelegramHandler)
    handler.engine = NS()
    handler._known_commands = []
    with patch.object(th, "Application", NS(builder=lambda: _Builder())):
        return handler, handler.build_app()


def _callbacks(app):
    return [getattr(h.callback, "__name__", "") for h in app.handlers if isinstance(h, MessageHandler)]


def test_the_real_app_registers_nothing_while_the_flag_is_off(monkeypatch):
    monkeypatch.delenv(settings.FLAG, raising=False)
    _handler, app = _built_app()
    names = _callbacks(app)
    assert "_handle_chart_image" not in names
    assert "_handle_photo" in names


def test_the_real_app_registers_it_ahead_of_the_vision_chat_while_the_flag_is_on(beta):
    _handler, app = _built_app()
    names = _callbacks(app)
    assert names.count("_handle_chart_image") == 1
    assert names.index("_handle_chart_image") < names.index("_handle_photo")


# --- what the handler claims (real telegram objects through the real filter) --


def _real_update(*, user: int = USER, chat_type: str = "private", caption=None, photo: bool = False, mime=None,
                 text=None) -> Update:
    kw: dict = {}
    if photo:
        kw["photo"] = (PhotoSize("f1", "u1", 90, 60, file_size=900),)
    if mime:
        kw["document"] = Document("f2", "u2", mime_type=mime, file_size=900)
    message = Message(message_id=1, date=datetime.now(timezone.utc), chat=Chat(-5 if chat_type != "private" else user,
                                                                                chat_type),
                      from_user=User(user, "Somebody", False), caption=caption, text=text, **kw)
    return Update(update_id=1, message=message)


def _claimed(host, update: Update) -> bool:
    (handler,) = host._chartreader_handlers()
    return bool(handler.check_update(update))


def test_a_photo_and_an_image_document_are_claimed_and_other_messages_are_not(beta):
    host = _Host()
    assert _claimed(host, _real_update(photo=True))
    assert _claimed(host, _real_update(mime="image/png"))
    assert _claimed(host, _real_update(mime="image/gif"))        # claimed, then refused with a sentence
    assert not _claimed(host, _real_update(mime="application/pdf"))
    assert not _claimed(host, _real_update(text="hello"))


def test_the_allowlist_decides_who_is_claimed(beta, monkeypatch):
    monkeypatch.setenv(settings.USERS, "7,8")
    host = _Host()
    assert not _claimed(host, _real_update(photo=True, user=USER))
    assert _claimed(host, _real_update(photo=True, user=7))


def test_an_admins_captioned_question_stays_with_the_vision_chat(beta):
    host = _Host()
    assert _claimed(host, _real_update(photo=True, user=ADMIN))
    assert not _claimed(host, _real_update(photo=True, user=ADMIN, caption="what are my positions here?"))
    assert _claimed(host, _real_update(photo=True, user=ADMIN, caption="/chartreader BTC/USDT 4h"))
    # Someone who is not an admin has no vision chat to keep: any caption is a chart.
    assert _claimed(host, _real_update(photo=True, caption="what is this?"))


def test_a_group_picture_is_claimed_only_under_the_command_caption(beta):
    host = _Host()
    assert not _claimed(host, _real_update(photo=True, chat_type="supergroup"))
    assert not _claimed(host, _real_update(photo=True, chat_type="group", caption="nice chart"))
    assert _claimed(host, _real_update(photo=True, chat_type="supergroup", caption="/chartreader"))
    assert _claimed(host, _real_update(photo=True, chat_type="supergroup", caption="/chartreader@RuneClawBot ETH"))
    assert not _claimed(host, _real_update(photo=True, chat_type="supergroup", caption="/chartreaders"))


def test_flag_off_nothing_is_claimed_and_the_callback_does_nothing(beta, monkeypatch):
    host = _Host()
    (handler,) = host._chartreader_handlers()        # registered while the flag was on
    monkeypatch.delenv(settings.FLAG)
    assert not handler.check_update(_real_update(photo=True))


async def test_flag_off_the_callback_downloads_nothing_and_says_nothing(beta, monkeypatch):
    monkeypatch.delenv(settings.FLAG)
    host, tg_file = _Host(), _TgFile(fakes.jpeg())
    await host._handle_chart_image(_update(tg_file), None)
    assert host.sent == [] and tg_file.downloads == 0 and beta.calls == []


# --- the reply ----------------------------------------------------------------


@pytest.mark.parametrize("document", [False, True])
async def test_a_chart_gets_the_label_the_pattern_the_confidence_and_the_reason(beta, document):
    host, tg_file = _Host(), _TgFile(fakes.png(), mime="image/png")
    await host._handle_chart_image(_update(tg_file, document=document), None)
    assert host.sent == [
        "🧪 Experimental ChartReader beta, not trading advice\n"
        "Pattern: Ascending triangle\n"
        "Confidence: 72% (model score, uncalibrated)\n"
        "Reason: Higher lows pressing into a flat resistance."
    ]
    assert tg_file.downloads == 1 and len(beta.calls) == 1
    sent_image = beta.calls[0][0]
    assert sent_image.mime == "image/png" and fakes.MARK.encode() not in sent_image.data


async def test_the_command_caption_carries_the_symbol_and_the_timeframe(beta):
    host = _Host()
    await host._handle_chart_image(_update(_TgFile(fakes.jpeg()), caption="/chartreader btc/usdt 4H"), None)
    assert beta.calls[0][1]["symbol"] == "BTC/USDT" and beta.calls[0][1]["timeframe"] == "4h"


async def test_any_other_caption_carries_no_hint(beta):
    host = _Host()
    await host._handle_chart_image(_update(_TgFile(fakes.jpeg()), caption="BTC 4h what is this"), None)
    assert not beta.calls[0][1].get("symbol") and not beta.calls[0][1].get("timeframe")


async def test_a_file_declared_over_the_limit_is_refused_before_it_is_downloaded(beta):
    host, tg_file = _Host(), _TgFile(fakes.jpeg(), declared=image.MAX_BYTES + 1)
    await host._handle_chart_image(_update(tg_file, document=True), None)
    assert host.sent == [reader.LABEL + "\nThat picture is over the 5 MB limit."]
    assert tg_file.downloads == 0 and beta.calls == []


async def test_a_gif_document_is_refused_with_its_reason(beta):
    host, tg_file = _Host(), _TgFile(fakes.gif(), mime="image/gif")
    await host._handle_chart_image(_update(tg_file, document=True), None)
    assert host.sent == [reader.LABEL + "\nThat file is not a JPG, PNG or WebP picture."]
    assert beta.calls == []


async def test_no_backend_url_answers_offline_and_downloads_nothing(beta, monkeypatch):
    monkeypatch.delenv(settings.URL)
    host, tg_file = _Host(), _TgFile(fakes.jpeg())
    await host._handle_chart_image(_update(tg_file), None)
    assert host.sent == [reader.LABEL + "\nBeta backend offline. Nothing was read."]
    assert tg_file.downloads == 0


async def test_the_second_chart_inside_the_gap_gets_the_friendly_refusal(beta):
    host, first, second = _Host(), _TgFile(fakes.jpeg()), _TgFile(fakes.jpeg())
    await host._handle_chart_image(_update(first), None)
    await host._handle_chart_image(_update(second), None)
    assert host.sent[1].startswith(reader.LABEL + "\nOne chart every 30 seconds, please. Try again in ")
    assert second.downloads == 0 and len(beta.calls) == 1


async def test_a_download_that_fails_says_so_names_no_detail_and_spends_no_request(beta):
    host, tg_file = _Host(), _TgFile(fakes.jpeg(), fail=True)
    await host._handle_chart_image(_update(tg_file), None)
    assert host.sent == [reader.LABEL + "\nThat picture could not be downloaded from Telegram. Please send it again."]
    assert "SECRET" not in host.sent[0]
    await host._handle_chart_image(_update(_TgFile(fakes.jpeg())), None)
    assert len(beta.calls) == 1 and host.sent[1].startswith(reader.LABEL + "\nPattern: ")


async def test_the_models_words_reach_telegram_escaped(beta, monkeypatch):
    async def predict(img, **kw):
        return client.parse(dict(fakes.GOOD, pattern="<a href='x'>tap</a>", reason="1 < 2 & 3"))

    monkeypatch.setattr(client, "predict", predict)
    host = _Host()
    await host._handle_chart_image(_update(_TgFile(fakes.jpeg())), None)
    assert "<a" not in host.sent[0]
    assert "Pattern: &lt;a href=&#x27;x&#x27;&gt;tap&lt;/a&gt;" in host.sent[0]
    assert "Reason: 1 &lt; 2 &amp; 3" in host.sent[0]
