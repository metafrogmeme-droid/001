"""The signal sources a member can choose, read from ``config/signal_sources.json``.

ONE FILE, TWO READERS. The website lists these sources on the Account panel
and refuses a preference for any other id (``app/lib/signal_registry.js``); the
bot asks :func:`source_for` which source a proactive alert belongs to, so the
watching chats whose member switched that source off on Telegram can be
skipped (``ProactiveMonitor._recipients_for``). Both loaders accept and refuse
the same documents (``tests/test_signal_sources_registry.py`` runs the
website's on them).

AN ALERT TYPE OUTSIDE THE REGISTRY HAS NO SOURCE, and then nothing about it
changes: it reaches every watching chat exactly as before. A registry that
cannot be read names no source either, for the same reason: a preference that
cannot be applied must not silence a channel. The file is committed, so it is
read once per process; a failed read is said once at WARNING, with the
exception class, and the registry stays empty until the next start.

A new source registers by adding an entry with its own alert type(s). There
is no per-alert ``source_id``: the type is the one reading, and a second field
could disagree with it.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from bot.utils.paths import repo_path

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
_ID = re.compile(r"^[a-z0-9_]{1,32}$")
_TYPE = re.compile(r"^[A-Z0-9_]{1,64}$")
_KEYS = frozenset({"id", "label", "paper", "alert_types"})
_LABEL_MAX = 60


class RegistryError(ValueError):
    """The registry document is not one this build can read."""


@dataclass(frozen=True)
class SignalSource:
    id: str
    label: str
    paper: bool
    alert_types: tuple[str, ...]


def registry_file() -> Path:
    return repo_path("config/signal_sources.json")


def parse(doc: Any) -> tuple[SignalSource, ...]:
    """The sources in ``doc``, in file order. Raises :class:`RegistryError`."""
    if not isinstance(doc, dict) or set(doc) != {"schema_version", "sources"}:
        raise RegistryError("the registry is an object of schema_version and sources")
    version = doc["schema_version"]
    if type(version) is not int or version != SCHEMA_VERSION:
        raise RegistryError("unknown schema_version")
    rows = doc["sources"]
    if not isinstance(rows, list) or not rows:
        raise RegistryError("sources is a non-empty list")
    out: list[SignalSource] = []
    seen_ids: set = set()
    seen_types: set = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != _KEYS:
            raise RegistryError("a source has exactly id, label, paper and alert_types")
        sid, label, paper, types = row["id"], row["label"], row["paper"], row["alert_types"]
        if not isinstance(sid, str) or not _ID.match(sid) or sid in seen_ids:
            raise RegistryError("a source id is 1-32 of a-z, 0-9 and _, and unique")
        if not isinstance(label, str) or not label.strip() or len(label) > _LABEL_MAX:
            raise RegistryError("a source label is non-blank text")
        if type(paper) is not bool:
            raise RegistryError("paper is true or false")
        if not isinstance(types, list) or not types:
            raise RegistryError("alert_types is a non-empty list")
        for t in types:
            if not isinstance(t, str) or not _TYPE.match(t) or t in seen_types:
                raise RegistryError("an alert type is upper-case and belongs to one source")
            seen_types.add(t)
        seen_ids.add(sid)
        out.append(SignalSource(sid, label, paper, tuple(types)))
    return tuple(out)


_cache: Optional[tuple[SignalSource, ...]] = None


def reset_cache() -> None:
    global _cache
    _cache = None


def load() -> tuple[SignalSource, ...]:
    """The shipped registry. Raises when it cannot be read or parsed."""
    global _cache
    if _cache is None:
        _cache = parse(json.loads(registry_file().read_text(encoding="utf-8")))
    return _cache


def source_for(alert_type: Optional[str]) -> Optional[str]:
    """The source id an alert type belongs to, or None (outside the registry,
    or the registry could not be read)."""
    if not isinstance(alert_type, str) or not alert_type:
        return None
    try:
        sources = load()
    except Exception as exc:  # noqa: BLE001 - the class is the reading
        global _cache
        _cache = ()
        logger.warning("Signal source registry unreadable (%s): signal alerts are "
                       "sent as if no member had chosen a source.", type(exc).__name__)
        return None
    for s in sources:
        if alert_type in s.alert_types:
            return s.id
    return None
