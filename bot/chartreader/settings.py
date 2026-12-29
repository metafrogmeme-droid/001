"""The ChartReader beta's six environment variables, read on every call.

``CHARTREADER_BETA``             on only for ``1`` or ``true`` (any case)
``CHARTREADER_BETA_USERS``       optional allowlist of Telegram user ids
``CHARTREADER_URL``              the inference backend; unset means offline
``CHARTREADER_TOKEN``            optional bearer token for the backend
``CHARTREADER_DAILY_LIMIT``      requests per user per 24 hours, default 10
``CHARTREADER_MIN_GAP_SECONDS``  seconds between two requests, default 30

A value nobody can read never opens anything: an unreadable flag is off, an
allowlist that is set and holds no Telegram id admits nobody, a limit that is
not a positive number is the default, and a URL that is not http or https is
no URL.
"""
from __future__ import annotations

import math
import os
import re
from typing import FrozenSet, Mapping, Optional
from urllib.parse import urlsplit

FLAG = "CHARTREADER_BETA"
USERS = "CHARTREADER_BETA_USERS"
URL = "CHARTREADER_URL"
TOKEN = "CHARTREADER_TOKEN"
DAILY_LIMIT = "CHARTREADER_DAILY_LIMIT"
MIN_GAP_SECONDS = "CHARTREADER_MIN_GAP_SECONDS"

DEFAULT_DAILY_LIMIT = 10
DEFAULT_MIN_GAP_SECONDS = 30.0

_TELEGRAM_ID = re.compile(r"[0-9]{1,20}", re.ASCII)
_SEPARATORS = re.compile(r"[\s,;]+")

Env = Optional[Mapping[str, str]]


def _read(name: str, env: Env) -> str:
    """The variable, stripped; ``""`` when it is unset or cannot be read."""
    try:
        raw = (env if env is not None else os.environ).get(name)
    except Exception:  # noqa: BLE001 - an environment nobody could read is unset
        return ""
    return "" if raw is None else str(raw).strip()


def flag_on(env: Env = None) -> bool:
    """True only for ``1`` or ``true``. ``yes``, ``on`` and an unset variable are off."""
    return _read(FLAG, env).lower() in ("1", "true")


def allowlist(env: Env = None) -> Optional[FrozenSet[str]]:
    """The Telegram ids in the beta, or None when there is no allowlist.

    None and an empty set are different answers: None admits everyone, and an
    empty set (the variable is set and no entry is a Telegram id) admits
    nobody.
    """
    raw = _read(USERS, env)
    if not raw:
        return None
    return frozenset(part for part in _SEPARATORS.split(raw) if _TELEGRAM_ID.fullmatch(part))


def in_beta(user: str, env: Env = None) -> bool:
    """Whether this user may use the beta while the flag is on."""
    listed = allowlist(env)
    return True if listed is None else str(user) in listed


def daily_limit(env: Env = None) -> int:
    raw = _read(DAILY_LIMIT, env)
    return int(raw) if raw.isascii() and raw.isdigit() and int(raw) > 0 else DEFAULT_DAILY_LIMIT


def min_gap_seconds(env: Env = None) -> float:
    try:
        value = float(_read(MIN_GAP_SECONDS, env))
    except ValueError:
        return DEFAULT_MIN_GAP_SECONDS
    return value if math.isfinite(value) and value > 0 else DEFAULT_MIN_GAP_SECONDS


def backend_url(env: Env = None) -> str:
    """The backend's base URL without a trailing slash, or ``""``."""
    raw = _read(URL, env).rstrip("/")
    try:
        parts = urlsplit(raw)
    except ValueError:
        return ""
    return raw if parts.scheme in ("http", "https") and parts.hostname else ""


def backend_token(env: Env = None) -> str:
    return _read(TOKEN, env)
