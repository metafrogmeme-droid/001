"""The opt-in switches of the self-hosted chat tier, and of who the day's
dollar bounds hold. Every one defaults off.

Read from the environment when asked, not at import, so one reading serves
the bot, the API bridge and a test that sets the variable. A switch left
unset, or set to anything but ``1`` / ``true`` / ``yes`` / ``on``, is off,
and off is the behaviour the code had before the switch existed.
"""

from __future__ import annotations

import os
from typing import Mapping, Optional

#: Chat falls back to Claude Haiku 5.5 first when its primary is not Anthropic.
CHAT_FALLBACK_HAIKU = "LLM_CHAT_FALLBACK_HAIKU"
#: A call to this install's own model server is never refused on dollars.
BUDGET_EXEMPT_SELF_HOSTED = "LLM_BUDGET_EXEMPT_SELF_HOSTED"
#: An admin's chat is never refused on dollars, on any provider (the owner's
#: decision of 18 Dec 2026).
BUDGET_EXEMPT_ADMIN_CHAT = "LLM_BUDGET_EXEMPT_ADMIN_CHAT"
#: Chat is handed a read-only snapshot of the v2.1 board.
CHAT_LIVE_CONTEXT = "LLM_CHAT_LIVE_CONTEXT"
#: A finished Lab run and the day's trade journal get a short debrief.
SUMMARY_HOOKS = "LLM_SUMMARY_HOOKS"
#: A chat reply passes the deterministic checks of `bot/nlp/llm_guardrails.py`
#: (ladder arithmetic, rule-draft and critique shape, banned wording).
GUARDRAIL_WRAPPER = "LLM_GUARDRAIL_WRAPPER"

_ON = frozenset({"1", "true", "yes", "on"})


def flag_on(name: str, env: Optional[Mapping[str, str]] = None) -> bool:
    """Whether the switch ``name`` is on in ``env`` (the process environment
    when none is given)."""
    source = os.environ if env is None else env
    return str(source.get(name, "") or "").strip().lower() in _ON
