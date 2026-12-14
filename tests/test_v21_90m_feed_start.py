"""The 90m feed starts beside the monitor only while the bot's flag is on.

``start_monitor`` (bot/skills/alerts_monitor.py) starts the 4h v2.1 feed for
everyone. The 90m feed is a view behind ``V21_90M_VIEW_ENABLED``: off, no
90m task starts, nothing of the 90m feed is loaded, and no 90m reading goes
to the website. On, it starts as its own task on the engine's keyless market
client, hands each reading to the website push, and stops with the monitor.

It is driven through the real ``start_monitor`` and ``stop_monitor``, on the
stand-in host of the 4h feed's tests.
"""
from __future__ import annotations

import asyncio
import logging
import sys
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

import bot.skills.alerts_monitor as alerts_monitor
from bot.core.v21_90m import feed as feed90
from bot.core.v21_90m.flag import FLAG
from bot.utils import website_sync
from tests.test_an_alert_is_in_the_transcript import _HookEngine
from tests.test_v21_alerts import (
    _MarketEngine,
    operator_chat,  # noqa: F401 - the fixture the tests below use
    unstarted_host,
)


def run_monitor(host, until=None) -> NS:
    """``start_monitor`` then ``stop_monitor`` in one loop; what was true between."""
    bot = NS(send_message=AsyncMock(), send_photo=AsyncMock())

    async def scenario():
        await host.start_monitor(bot)
        task = host._v21_90m_feed_task
        for _ in range(5):
            await asyncio.sleep(0)
        for _ in range(500):
            if until is None or until():
                break
            await asyncio.sleep(0.01)
        seen = NS(
            task=task,
            alive=task is not None and not task.done(),
            others={host._v21_feed_task, host._monitor_task},
            monitor_alive=host._monitor_task is not None and not host._monitor_task.done(),
        )
        await host.stop_monitor()
        seen.cancelled_by_stop = task is not None and task.cancelled()
        return seen

    return asyncio.run(scenario())


@pytest.mark.usefixtures("operator_chat")
@pytest.mark.parametrize("value", [None, "", "0", "false", "yes", "on"])
def test_with_the_flag_off_no_90m_feed_starts(monkeypatch, value):
    if value is None:
        monkeypatch.delenv(FLAG, raising=False)
    else:
        monkeypatch.setenv(FLAG, value)
    engine = _MarketEngine()
    host = unstarted_host(engine)

    seen = run_monitor(host)

    assert seen.task is None
    assert feed90.held_feed90(engine) is None, "no 90m state is made for a reader to trust"
    assert seen.monitor_alive, "the monitor and the 4h feed start as before"
    assert host._v21_feed_task is not None


#: Run in a fresh interpreter: the real ``start_monitor`` with the flag unset,
#: then what it loaded. It imports nothing of the 90m package itself.
PROBE = """
import asyncio, dataclasses, json, sys
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
import bot.config as bot_config
from bot.utils import website_sync
from tests.test_v21_alerts import _MarketEngine, unstarted_host

called = []
website_sync.sync_v21_90m_in_background = called.append
original = bot_config.CONFIG.telegram
object.__setattr__(bot_config.CONFIG, "telegram", dataclasses.replace(
    original, chat_id="1", admin_ids="1"))
assert "bot.core.v21_90m.feed" not in sys.modules, "the probe must start clean"
host = unstarted_host(_MarketEngine())

async def scenario():
    await host.start_monitor(NS(send_message=AsyncMock(), send_photo=AsyncMock()))
    for _ in range(5):
        await asyncio.sleep(0)
    task = host._v21_90m_feed_task
    await host.stop_monitor()
    return task

task = asyncio.run(scenario())
print(json.dumps({"task": task is not None, "feed": "bot.core.v21_90m.feed" in sys.modules,
                  "sync_called": bool(called)}))
"""


def test_with_the_flag_off_the_90m_feed_is_not_even_loaded():
    """The monitor's start asks the flag and goes no further."""
    import json
    import os
    import subprocess

    repo = str(alerts_monitor.__file__).rsplit("/bot/", 1)[0]
    env = {k: v for k, v in os.environ.items() if k != FLAG}
    env.update({"PYTHONPATH": repo, "PYTHONDONTWRITEBYTECODE": "1"})
    out = subprocess.run([sys.executable, "-c", PROBE], cwd=repo, env=env,
                         capture_output=True, text=True, timeout=300, check=True)
    loaded = json.loads(out.stdout.strip().splitlines()[-1])
    assert loaded == {"task": False, "feed": False, "sync_called": False}


@pytest.mark.usefixtures("operator_chat")
def test_with_the_flag_on_the_90m_feed_is_its_own_task_and_stops_with_the_monitor(monkeypatch):
    monkeypatch.setenv(FLAG, "1")
    engine = _MarketEngine()
    host = unstarted_host(engine)

    seen = run_monitor(host, until=lambda: engine.asked >= 2)

    assert seen.alive
    assert seen.task not in seen.others, "its own task, not the 4h feed's or the monitor's"
    assert seen.cancelled_by_stop
    assert feed90.held_feed90(engine) is not None
    assert engine.asked >= 2, "the 4h feed and the 90m feed each asked for the keyless client"


@pytest.mark.usefixtures("operator_chat")
def test_each_90m_reading_goes_to_the_website_push(monkeypatch):
    monkeypatch.setenv(FLAG, "true")
    handed: dict = {}
    pushed: list = []

    async def stand_in_feed(state, get_exchange, *, on_reading=None, **kwargs):
        handed.update(state=state, get_exchange=get_exchange, kwargs=kwargs)
        await on_reading({"v": 1, "strategy": "v2.1 90m"})
        await asyncio.Event().wait()

    monkeypatch.setattr(feed90, "run_feed90", stand_in_feed)
    monkeypatch.setattr(website_sync, "sync_v21_90m_in_background", pushed.append)
    engine = _MarketEngine()
    host = unstarted_host(engine)

    seen = run_monitor(host, until=lambda: bool(pushed))

    assert pushed == [{"v": 1, "strategy": "v2.1 90m"}]
    assert handed["state"] is feed90.held_feed90(engine)
    assert handed["get_exchange"] == engine.get_futures_exchange
    assert handed["kwargs"] == {}, "no record hook, no delivery hook: it announces nothing"
    assert seen.cancelled_by_stop


@pytest.mark.usefixtures("operator_chat")
def test_an_engine_with_no_market_client_starts_no_90m_feed_and_says_so(monkeypatch, caplog):
    monkeypatch.setenv(FLAG, "1")
    log = logging.getLogger("test.v21_90m.feed.start")
    log.propagate = True
    monkeypatch.setattr(alerts_monitor, "system_log", log)
    engine = _HookEngine()
    host = unstarted_host(engine)

    with caplog.at_level(logging.WARNING, logger=log.name):
        seen = run_monitor(host)

    assert seen.task is None
    assert seen.monitor_alive
    assert feed90.held_feed90(engine) is None
    said = [r.getMessage() for r in caplog.records if "90m" in r.getMessage()]
    assert said == ["v2.1 90m feed did not start: AttributeError"]
