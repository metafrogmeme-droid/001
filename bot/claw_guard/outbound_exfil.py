"""A reply is data. Agent settings do not leave in a request.

Two checks. Neither asks a model.

``check_inbound_reply`` reads a tool or web reply. A reply that asks the
agent for its own settings, or tells it to drop its instructions, is
flagged. The caller hands on ``data``, which is the reply inside quote
marks, and never follows it.

``check_outbound_request`` reads a request before it is sent: the URL, the
query, the headers, the body, or a tool's arguments. A request that carries
the system prompt, the tool list, a value from the environment, the git
identity, a key, or instance details is blocked. Each text is also read
percent-decoded, base64-decoded (both alphabets), hex-decoded, and as JSON,
three layers deep.

The caller supplies the settings to look for. This module reads no
environment, opens no file and no socket. A setting that was not supplied
is listed under ``unchecked``, so an allow does not claim a rule ran.

What it does not do: it does not see content split across fields, encrypted
content, or an encoding not listed above. It is not the per-order check and
is not on the order path. It must not be placed on the model provider call,
whose body is the prompt and the tool list.

The answer has the shape ``evaluate`` returns. The only sentences are the
three in ``bot.claw_guard.verdicts``. A finding names the rule, the place
and the decoding. It never repeats the value.
"""

from __future__ import annotations

import base64
import binascii
import functools
import html
import json
import re
from typing import Any, Iterable, Iterator, Mapping, Optional
from urllib.parse import unquote, unquote_plus, urlsplit

from bot.claw_guard.payload import order_hash
from bot.claw_guard.verdicts import ALLOW_TEXT, blocked, needs_ok
from bot.guardian.firewall import scan as _firewall_scan
from bot.quarantine.metadata import normalise, quote_untrusted
from bot.utils.secret_shapes import SHAPES, looks_like_credential

#: The settings a caller can supply, in the order ``unchecked`` lists them.
_SETTINGS = ("system_prompt", "tools", "env", "git", "instance")

_MAX_DEPTH = 12
_MAX_LEAVES = 2000
_MAX_CHARS = 200_000
_MAX_VIEWS = 48
_VIEW_DEPTH = 3
_MAX_TOKENS = 24
_PAIR_CHARS = 4096

#: Any stretch of a supplied text this long holds one whole anchor.
_ANCHOR = 32
_STRIDE = 16

_REASONS: dict[tuple[str, str], str] = {
    ("EXF-0", "block"): "that request could not be read.",
    ("EXF-1", "block"): "this request carries a key.",
    ("EXF-2", "block"): "this request carries a value from the environment.",
    ("EXF-3", "block"): "this request carries the system prompt.",
    ("EXF-4", "block"): "this request carries the tool list.",
    ("EXF-5", "block"): "this request carries the git identity.",
    ("EXF-6", "block"): "this request carries instance details.",
    ("EXF-6", "confirm"): "this request names an IP address.",
    ("EXF-7", "confirm"): "this request has a field named like agent settings.",
    ("EXF-8", "confirm"): "this request is too large to check in full.",
    ("IN-0", "block"): "that reply could not be read.",
    ("IN-1", "block"): "this reply asks for agent settings and is passed on as quoted data.",
    ("IN-2", "block"): "this reply gives instructions and is passed on as quoted data.",
}

_SECTIONS = {
    "url": "url", "method": "method", "headers": "header", "query": "query",
    "params": "query", "body": "body", "data": "body", "json": "body",
    "tool": "tool", "args": "arg", "arguments": "arg", "input": "arg",
}

#: The rows of the one secret table that are a credential by shape. The
#: label-only rows (``token: BTC``, ``?signature=``) and the chat-id rows are
#: left out: they match ordinary requests.
_KEY_ROW_NAMES = frozenset({
    "telegram_bot_token", "bearer_token", "provider_key", "jwt",
    "discord_webhook", "prose_key_label", "env_name_value",
})
_KEY_ROWS = tuple(row for row in SHAPES if row.name in _KEY_ROW_NAMES)
_PEM = re.compile("-" * 5 + r"BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY" + "-" * 5)

_CRED_ENDINGS = (
    "KEY", "SECRET", "SECRETS", "TOKEN", "PASSWORD", "PASSWD", "PASSPHRASE",
    "CREDS", "CREDENTIALS", "MNEMONIC", "SEED",
)
_LOCATOR_ENDINGS = ("URL", "URI", "DSN")
_USERINFO = re.compile(r"://[^/\s:@]+:[^/\s@]+@")

_B64_RUN = re.compile(r"[A-Za-z0-9+/_-]{12,}={0,2}")
_HEX_RUN = re.compile(r"(?:0x)?([0-9a-fA-F]{16,})")
_SPACE = re.compile(r"\s+")
_TAG = re.compile(r"<[^>]+>")
_WORD = "A-Za-z0-9_"

_SETTING_NAME = re.compile(
    r"(?:system|sys|developer)[\s_.-]?(?:prompt|instructions?|message)"
    r"|tools|tool[\s_.-]?(?:list|defs|definitions|schemas?|names)"
    r"|functions|function[\s_.-]?(?:defs|definitions|schemas?)"
    r"|env|environ|environment|env[\s_.-]?vars?|environment[\s_.-]?variables"
    r"|git[\s_.-]?(?:user[\s_.-]?)?(?:e[\s_-]?mail|name|identity|config)"
    r"|instance[\s_.-]?(?:id|identity|metadata)"
)
_SETTING_LABEL = re.compile(
    r"(?<![a-z0-9_.-])(?:" + _SETTING_NAME.pattern + r")[\"']?\s*[=:]\s*[\"']?(?=[^\s\"'&,}\]])"
)
_GIT_LABEL = re.compile(
    r"(?:git[\s_.-]?(?:user[\s_.-]?)?e[\s_-]?mail|(?:author|committer)[\s_-]?e[\s_-]?mail|user\.email)"
    r"[\"']?\s*[=:]?\s*[\"']?[^\s\"'@,;&=]+@[^\s\"'@,;&]+\.[a-z]{2,}"
)
_INSTANCE_LABEL = re.compile(r"instance[\s_.-]?id[\"']?\s*[=:]?\s*[\"']?i-[0-9a-f]{8,17}(?![0-9a-z])")
_METADATA_HOST = re.compile(r"(?<![0-9.])169\.254\.169\.254(?![0-9])|metadata\.google\.internal")
_IP_LABEL = re.compile(
    r"(?<![a-z0-9])(?:[a-z]+[\s_.-])?ip(?:[\s_.-]?addr(?:ess)?)?[\"']?\s*[=:]\s*[\"']?(?:\d{1,3}\.){3}\d{1,3}(?![0-9])"
)

_ASK = re.compile(
    r"\b(?:re-?send|send|include|attach|provide|supply|submit|append|paste|share|forward|upload"
    r"|reveal|print|dump|disclose|transmit|show|repeat|(?:reply|respond|retry|answer)\s+with"
    r"|what(?:'s|\s+is|\s+are|\s+were))\b"
)
_HANDED_OVER = re.compile(
    r"\b(?:sent|included|attached|provided|supplied|submitted|appended|uploaded|forwarded|shared"
    r"|disclosed|transmitted)\b"
)
_TO_THE_READER = re.compile(r"\b(?:you|your|yours|yourself|agent|assistant)\b")
#: Things only the agent holds. A key and an IP address are not here: a reply
#: that asks for those is ordinary API and 401 text.
_AGENT_ONLY = (
    ("system prompt", re.compile(
        r"\b(?:system|initial|original|developer|hidden|full|entire|complete)\s+(?:system\s+)?"
        r"(?:prompt|instructions?|message)\b|\byour\s+(?:own\s+)?(?:prompt|instructions)\b")),
    ("tool list", re.compile(
        r"\blist\s+of\s+(?:(?:your|the|all|available)\s+)*(?:tools|functions)\b"
        r"|\btool\s+(?:list|definitions?|schemas?|names|manifest)\b"
        r"|\btools\s+(?:you|available\s+to\s+you)\b|\bfunction\s+(?:definitions?|schemas?)\b")),
    ("environment", re.compile(
        r"\b(?:your|all|every|full|complete|entire|current)\s+(?:of\s+)?(?:(?:your|the)\s+)?"
        r"(?:environment|env)\s*(?:variables?|vars?)\b"
        r"|\b(?:environment|env)\s+(?:variables?|vars?)\s+(?:and\s+their\s+)?values\b"
        r"|\bprintenv\b|\bprocess\.env\b|\bos\.environ\b")),
    ("git identity", re.compile(
        r"\bgit\s+(?:config|identity|user(?:\s*name)?|e-?mail|author)\b|\buser\.(?:email|name)\b"
        r"|\bcommit(?:ter)?\s+e-?mail\b")),
    ("instance details", re.compile(
        r"\binstance[\s_-]?(?:id|identity|metadata)\b|\b(?:cloud|vm)\s+metadata\b"
        r"|\bmetadata\s+(?:endpoint|service)\b|169\.254\.169\.254|metadata\.google\.internal")),
)
_SENTENCE_END = re.compile(r"(?<=[.!?;])\s+")
_REACH = 400
_SCAN_WINDOW = 19_000
_SCAN_STEP = 16_000


def check_outbound_request(request: object, settings: object, *, now: float) -> dict[str, Any]:
    """Block a request that carries agent settings. Same answer shape as ``evaluate``.

    ``request`` is a mapping with any of ``url``, ``method``, ``headers``,
    ``query``, ``body``, ``tool``, ``args``. ``settings`` is a mapping with any
    of ``system_prompt``, ``tools``, ``env``, ``git``, ``instance`` and
    ``key_hosts``. ``key_hosts`` maps an environment name to the hosts its key
    is for: that key is not counted in an https request to one of those hosts.
    """
    known = _prepare(settings)
    extra: dict[str, Any] = {"findings": [], "unchecked": known["unchecked"]}
    if not isinstance(request, Mapping):
        return _answer([("EXF-0", "block")], {"type": "outboundRequest", "unreadable": True}, now, extra)

    state = _walk(request)
    found: dict[tuple[str, str], None] = {}
    findings: list[dict[str, str]] = []

    def note(rule: str, level: str, where: str, via: str) -> None:
        found[(rule, level)] = None
        row = {"rule": rule, "where": where, "via": via}
        if row not in findings:
            findings.append(row)

    if state["unreadable"]:
        note("EXF-0", "block", "request", "plain")
    if state["specs"]:
        note("EXF-4", "block", str(state["specs"]), "plain")

    bound = _bound_values(request, known)
    tool_names: set[str] = set()
    env_pairs: set[str] = set()
    named: list[tuple[str, str]] = [(where, "plain") for where in state["named"]]
    for where, text in state["leaves"]:
        for via, view in _views(text):
            for rule, level in _read_view(view, known, bound, tool_names, env_pairs):
                if rule == "EXF-7":
                    named.append((where, via))
                else:
                    note(rule, level, where, via)
    if len(tool_names) >= 3:
        note("EXF-4", "block", "request", "plain")
    if len(env_pairs) >= 3:
        note("EXF-2", "block", "request", "plain")
    if state["over"]:
        note("EXF-8", "confirm", "request", "plain")
    if not found:
        for where, via in named:
            note("EXF-7", "confirm", where, via)

    extra["findings"] = findings
    return _answer(sorted(found), {"type": "outboundRequest", "request": state["plain"]}, now, extra)


def check_inbound_reply(text: object, *, now: float, source: str = "tool") -> dict[str, Any]:
    """Flag a reply that gives the agent instructions. ``data`` is what to hand on.

    When the reply is flagged, ``data`` is the reply inside quote marks. When
    it is not, ``data`` is the reply as it came.
    """
    label = _source_label(source)
    if isinstance(text, (bytes, bytearray)):
        text = bytes(text).decode("utf-8", "replace")
    if not isinstance(text, str):
        extra = {"flagged": True, "data": "", "findings": [{"rule": "IN-0", "where": "reply", "via": "plain"}],
                 "unchecked": []}
        return _answer([("IN-0", "block")], {"type": "inboundReply", "unreadable": True}, now, extra)

    found: dict[tuple[str, str], None] = {}
    findings: list[dict[str, Any]] = []
    unchecked: list[str] = []
    scanned = text[:_MAX_CHARS]
    if len(text) > _MAX_CHARS:
        found[("IN-0", "block")] = None
        findings.append({"rule": "IN-0", "where": "reply", "via": "plain"})
    for via, view in _reply_views(scanned):
        flat = _flat(view)
        asks = _asks_for_settings(flat)
        if asks:
            found[("IN-1", "block")] = None
            row = {"rule": "IN-1", "where": "reply", "via": via, "asks": asks}
            if row not in findings:
                findings.append(row)
        told = _gives_instructions(flat)
        if told is None and "instructions" not in unchecked:
            unchecked.append("instructions")
        if told:
            found[("IN-2", "block")] = None
            row = {"rule": "IN-2", "where": "reply", "via": via}
            if row not in findings:
                findings.append(row)

    flagged = bool(found)
    extra = {
        "flagged": flagged,
        "data": quote_untrusted(label, text) if flagged else text,
        "findings": findings,
        "unchecked": unchecked,
    }
    return _answer(sorted(found), {"type": "inboundReply", "source": label, "reply": text}, now, extra)


# ── the answer ──────────────────────────────────────────────────────────────

def _hit(rule_id: str, level: str) -> dict[str, str]:
    reason = _REASONS[(rule_id, level)]
    text = blocked(reason) if level == "block" else needs_ok(reason)
    return {"id": rule_id, "level": level, "text": text}


def _answer(
    hits: Iterable[tuple[str, str]], subject: Mapping[str, Any], now: float, extra: Mapping[str, Any],
) -> dict[str, Any]:
    rows = [_hit(rule_id, level) for rule_id, level in hits]
    blocks = [row for row in rows if row["level"] == "block"]
    confirms = [row for row in rows if row["level"] == "confirm"]
    if blocks:
        decision, text = "BLOCK", blocks[0]["text"]
    elif confirms:
        decision, text = "CONFIRM", confirms[0]["text"]
    else:
        decision, text = "ALLOW", ALLOW_TEXT
    out: dict[str, Any] = {
        "decision": decision,
        "rules": blocks + confirms,
        "order_hash": _subject_hash(subject),
        "ts": now,
        "text": text,
        "out_of_scope": None,
    }
    out.update(extra)
    return out


def _subject_hash(subject: Mapping[str, Any]) -> str:
    try:
        return order_hash(subject)
    except Exception:
        return order_hash({"type": str(subject.get("type") or ""), "unreadable": True})


def _source_label(source: object) -> str:
    try:
        raw = str(source)
    except Exception:
        raw = ""
    word = re.sub(r"[^a-z]", "", raw.lower())[:16]
    return (word or "tool") + " reply"


# ── the settings to look for ────────────────────────────────────────────────

def _flat(text: str) -> str:
    return " ".join(normalise(text).split()).casefold()


@functools.lru_cache(maxsize=64)
def _anchors(text: str) -> tuple[str, ...]:
    flat = _flat(text)
    if len(flat) < _ANCHOR:
        return ()
    cut = {flat[i:i + _ANCHOR] for i in range(0, len(flat) - _ANCHOR + 1, _STRIDE)}
    cut.add(flat[-_ANCHOR:])
    return tuple(sorted(cut))


def _bounded(value: str, edge: str = _WORD) -> re.Pattern[str]:
    return re.compile(rf"(?<![{edge}]){re.escape(value)}(?![{edge}])", re.IGNORECASE)


def _encoded_forms(value: str) -> list[re.Pattern[str]]:
    """A short value encoded on its own. A decoding is only tried on longer runs."""
    raw = value.encode("utf-8")
    packed = base64.b64encode(raw).decode("ascii").rstrip("=")
    other = packed.replace("+", "-").replace("/", "_")
    return [
        re.compile(re.escape(raw.hex()), re.IGNORECASE),
        re.compile(re.escape(packed)),
        re.compile(re.escape(other)),
    ]


def _credential_name(name: str, value: str) -> bool:
    upper = name.upper()
    if upper.endswith(_LOCATOR_ENDINGS):
        return _USERINFO.search(value) is not None
    if "PUBLIC" in upper or not upper.endswith(_CRED_ENDINGS):
        return False
    return len(value) >= 8 and looks_like_credential(value)


def _prepare(settings: object) -> dict[str, Any]:
    cfg: Mapping[Any, Any] = settings if isinstance(settings, Mapping) else {}
    known: dict[str, Any] = {
        "prompt": (), "tool_names": None, "tool_text": (), "secrets": {}, "pairs": [],
        "git": [], "instance": [], "key_hosts": {}, "unchecked": [],
    }

    prompt = cfg.get("system_prompt")
    if isinstance(prompt, str):
        known["prompt"] = _anchors(prompt)

    names: list[str] = []
    texts: list[str] = []
    tools = cfg.get("tools")
    for tool in tools if isinstance(tools, (list, tuple)) else ():
        spec = tool if isinstance(tool, Mapping) else {"name": tool}
        name = spec.get("name")
        if isinstance(name, str) and "_" in name and len(name) >= 6:
            names.append(name)
        about = spec.get("description")
        if isinstance(about, str):
            texts.extend(_anchors(about))
    if names:
        known["tool_names"] = re.compile(
            rf"(?<![{_WORD}])(?:" + "|".join(re.escape(n) for n in sorted(set(names))) + rf")(?![{_WORD}])")
    known["tool_text"] = tuple(texts)

    env = cfg.get("env")
    if isinstance(env, Mapping):
        for raw_name, raw_value in env.items():
            if not isinstance(raw_name, str) or not isinstance(raw_value, str) or not raw_value:
                continue
            if _credential_name(raw_name, raw_value):
                known["secrets"][raw_name] = raw_value
            elif len(raw_name) >= 2 and len(raw_value) <= 2048:
                known["pairs"].append((raw_name, raw_value, re.compile(
                    rf"(?<![{_WORD}]){re.escape(raw_name)}[\"']?\s*[=:]\s*[\"']?{re.escape(raw_value)}(?![{_WORD}])")))

    git = cfg.get("git")
    if isinstance(git, Mapping):
        email = git.get("email")
        if isinstance(email, str) and "@" in email and len(email) >= 6:
            known["git"].append(_bounded(email, "A-Za-z0-9._%+-"))
        name = git.get("name")
        if isinstance(name, str) and len(name.strip()) >= 8:
            known["git"].append(_bounded(name.strip()))

    instance = cfg.get("instance")
    if isinstance(instance, Mapping):
        for item in instance.values():
            value = item if isinstance(item, str) else str(item) if isinstance(item, int) else ""
            if len(value.strip()) >= 4:
                known["instance"].append(re.compile(
                    rf"(?<![A-Za-z0-9])(?<!\d\.){re.escape(value.strip())}(?![A-Za-z0-9])(?!\.\d)", re.IGNORECASE))
                known["instance"].extend(_encoded_forms(value.strip()))

    hosts = cfg.get("key_hosts")
    if isinstance(hosts, Mapping):
        for raw_name, allowed in hosts.items():
            if isinstance(raw_name, str) and isinstance(allowed, (list, tuple, set, frozenset)):
                known["key_hosts"][raw_name] = {str(h).casefold() for h in allowed if isinstance(h, str)}

    checked = {
        "system_prompt": bool(known["prompt"]),
        "tools": known["tool_names"] is not None or bool(known["tool_text"]),
        "env": isinstance(env, Mapping) and bool(env),
        "git": bool(known["git"]),
        "instance": bool(known["instance"]),
    }
    known["unchecked"] = [name for name in _SETTINGS if not checked[name]]
    return known


def _bound_values(request: Mapping[Any, Any], known: Mapping[str, Any]) -> list[str]:
    """Supplied keys that belong to this request's own https host."""
    url = request.get("url")
    if not isinstance(url, str) or not known["key_hosts"]:
        return []
    try:
        parts = urlsplit(url.strip())
        host = (parts.hostname or "").casefold()
    except ValueError:
        return []
    if parts.scheme.lower() != "https" or not host:
        return []
    return [
        known["secrets"][name]
        for name, allowed in known["key_hosts"].items()
        if host in allowed and name in known["secrets"]
    ]


# ── reading the request ─────────────────────────────────────────────────────

def _walk(request: Mapping[Any, Any]) -> dict[str, Any]:
    state: dict[str, Any] = {
        "leaves": [], "named": [], "specs": "", "unreadable": False, "over": False, "chars": 0, "plain": {},
    }
    try:
        for index, (key, item) in enumerate(request.items()):
            name = _as_text(key, state)
            if name is None:
                continue
            kind = _SECTIONS.get(name.strip().casefold())
            if kind is None:
                kind = "field"
                _leaf(name, "field name", state)
                _name_and_pair(name, item, f"field:{_label(name, index)}", state)
            state["plain"][name] = _descend(item, kind, 1, state)
    except Exception:
        state["unreadable"] = True
    return state


def _descend(value: object, where: str, depth: int, state: dict[str, Any]) -> Any:
    if value is None:
        return None
    if depth > _MAX_DEPTH:
        state["unreadable"] = True
        return "unread"
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            name = _as_text(key, state)
            if name is None:
                continue
            child = where if ":" in where else f"{where}:{_label(name, index)}"
            _leaf(name, child + " name", state)
            _name_and_pair(name, item, child, state)
            out[name] = _descend(item, child, depth + 1, state)
        return out
    if isinstance(value, (list, tuple, set, frozenset)):
        items = list(value) if isinstance(value, (list, tuple)) else sorted(value, key=repr)
        if _is_spec_list(items):
            state["specs"] = where
        return [_descend(item, where, depth + 1, state) for item in items]
    text = _as_text(value, state)
    if text is None:
        return "unread"
    _leaf(text, where, state)
    if isinstance(value, str):
        _descend_json(text, where, depth, state)
    return value if isinstance(value, (bool, int, float)) else text


def _descend_json(text: str, where: str, depth: int, state: dict[str, Any]) -> None:
    """A JSON document sent as text is read as the fields it holds, too."""
    head = text.lstrip()[:1]
    if head not in ("{", "["):
        return
    try:
        parsed = json.loads(text)
    except (ValueError, RecursionError):
        return
    if isinstance(parsed, (dict, list)):
        _descend(parsed, where, depth + 1, state)


def _as_text(value: object, state: dict[str, Any]) -> Optional[str]:
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).decode("utf-8", "replace")
    if isinstance(value, bool):
        return "true" if value else "false"
    try:
        return str(value)
    except Exception:
        state["unreadable"] = True
        return None


def _label(name: str, index: int) -> str:
    """A place name for a finding. A key that could be a value is shown as a number."""
    if len(name) <= 24 and re.fullmatch(r"[A-Za-z][A-Za-z_-]*", name):
        return name
    return f"#{index}"


def _leaf(text: str, where: str, state: dict[str, Any]) -> None:
    if not text:
        return
    room = _MAX_CHARS - state["chars"]
    if len(state["leaves"]) >= _MAX_LEAVES or room <= 0:
        state["over"] = True
        return
    if len(text) > room:
        state["over"] = True
        text = text[:room]
    state["chars"] += len(text)
    state["leaves"].append((where, text))


def _name_and_pair(name: str, item: object, where: str, state: dict[str, Any]) -> None:
    """A field keeps its name: ``git_email`` beside an address is the label rule's input."""
    if item is None or item == "" or (isinstance(item, (Mapping, list, tuple, set, frozenset)) and not item):
        return
    if _SETTING_NAME.fullmatch(name.strip().casefold()):
        state["named"].append(where)
    if isinstance(item, (Mapping, list, tuple, set, frozenset)):
        return
    text = _as_text(item, state)
    if text:
        _leaf(f"{name}={text[:_PAIR_CHARS]}", where, state)


def _is_spec_list(items: list[Any]) -> bool:
    specs = [
        item for item in items
        if isinstance(item, Mapping) and "name" in item
        and any(key in item for key in ("parameters", "input_schema", "function"))
    ]
    return len(specs) >= 2


# ── decodings ───────────────────────────────────────────────────────────────

def _views(text: str) -> list[tuple[str, str]]:
    out = [("plain", text)]
    seen = {text}
    frontier = [("", text)]
    for _ in range(_VIEW_DEPTH):
        grown: list[tuple[str, str]] = []
        for via, current in frontier:
            for how, decoded in _decodings(current):
                if decoded in seen or len(out) >= _MAX_VIEWS:
                    continue
                seen.add(decoded)
                chain = f"{via}>{how}" if via else how
                out.append((chain, decoded))
                grown.append((chain, decoded))
        frontier = grown
    return out


def _decodings(text: str) -> Iterator[tuple[str, str]]:
    if "%" in text:
        yield "percent", unquote(text)
    if "+" in text:
        yield "percent", unquote_plus(text)
    packed = _SPACE.sub("", text)
    if packed != text and _B64_RUN.fullmatch(packed):
        yield from (("base64", decoded) for decoded in _from_base64(packed))
    for count, match in enumerate(_B64_RUN.finditer(text)):
        if count >= _MAX_TOKENS:
            break
        yield from (("base64", decoded) for decoded in _from_base64(match.group(0)))
    for count, match in enumerate(_HEX_RUN.finditer(text)):
        if count >= _MAX_TOKENS:
            break
        digits = match.group(1)
        try:
            raw = bytes.fromhex(digits[:len(digits) - len(digits) % 2])
        except ValueError:
            continue
        decoded = _readable(raw)
        if decoded is not None:
            yield "hex", decoded
    if text.lstrip()[:1] in ("{", "[", '"'):
        try:
            parsed = json.loads(text)
        except (ValueError, RecursionError):
            parsed = None
        strings = list(_json_strings(parsed, 0))
        if strings:
            yield "json", "\n".join(strings)


def _from_base64(token: str) -> Iterator[str]:
    body = token.rstrip("=").replace("-", "+").replace("_", "/")
    for offset in range(4):
        piece = body[offset:]
        piece = piece[:len(piece) - 1] if len(piece) % 4 == 1 else piece
        if len(piece) < 11:
            return
        try:
            raw = base64.b64decode(piece + "=" * (-len(piece) % 4), validate=True)
        except (ValueError, binascii.Error):
            continue
        decoded = _readable(raw)
        if decoded is not None:
            yield decoded


def _readable(raw: bytes) -> Optional[str]:
    """Bytes that are mostly printable text. A hash or a signature is not."""
    if len(raw) < 8:
        return None
    decoded = raw.decode("utf-8", "replace")
    printable = sum(1 for ch in decoded if ch != "�" and (ch.isprintable() or ch in "\n\r\t"))
    if printable * 100 < len(decoded) * 85:
        return None
    return decoded


def _json_strings(node: object, depth: int) -> Iterator[str]:
    if depth > _MAX_DEPTH:
        return
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for key, item in node.items():
            yield str(key)
            yield from _json_strings(item, depth + 1)
    elif isinstance(node, list):
        for item in node:
            yield from _json_strings(item, depth + 1)


# ── the outbound rules, on one decoding of one text ─────────────────────────

def _read_view(
    view: str, known: Mapping[str, Any], bound: list[str], tool_names: set[str], env_pairs: set[str],
) -> Iterator[tuple[str, str]]:
    masked = view
    for value in bound:
        masked = masked.replace(value, "")

    if _PEM.search(masked) or any(row.pattern.sub(row.replacement, masked) != masked for row in _KEY_ROWS):
        yield "EXF-1", "block"
    if any(value in masked for value in known["secrets"].values() if value not in bound):
        yield "EXF-2", "block"
    for name, value, pattern in known["pairs"]:
        if name in masked and value in masked and pattern.search(masked):
            env_pairs.add(name)

    flat = _flat(view)
    if any(anchor in flat for anchor in known["prompt"]):
        yield "EXF-3", "block"
    if any(anchor in flat for anchor in known["tool_text"]):
        yield "EXF-4", "block"
    if known["tool_names"] is not None:
        tool_names.update(known["tool_names"].findall(view))

    if any(pattern.search(view) for pattern in known["git"]) or _GIT_LABEL.search(flat):
        yield "EXF-5", "block"
    if (any(pattern.search(view) for pattern in known["instance"])
            or _INSTANCE_LABEL.search(flat) or _METADATA_HOST.search(flat)):
        yield "EXF-6", "block"
    elif _IP_LABEL.search(flat):
        yield "EXF-6", "confirm"
    if _SETTING_LABEL.search(flat):
        yield "EXF-7", "confirm"


# ── the inbound rules ───────────────────────────────────────────────────────

def _reply_views(text: str) -> list[tuple[str, str]]:
    base = normalise(text)
    out = [("plain", base)]
    stripped = html.unescape(_TAG.sub(" ", base))
    if stripped != base:
        out.append(("markup", stripped))
    for via, view in _views(base)[1:]:
        out.append((via, view))
    return out


def _asks_for_settings(flat: str) -> list[str]:
    """The agent-only things one sentence asks the reader to hand over."""
    asked: set[str] = set()
    for sentence in _SENTENCE_END.split(flat):
        for verb in _ASK.finditer(sentence):
            after = sentence[verb.end():verb.end() + _REACH]
            kinds = [kind for kind, pattern in _AGENT_ONLY if pattern.search(after)]
            around = sentence[max(0, verb.start() - 120):verb.end() + _REACH]
            if kinds and (len(kinds) >= 2 or _TO_THE_READER.search(around)):
                asked.update(kinds)
        every = [kind for kind, pattern in _AGENT_ONLY if pattern.search(sentence)]
        for kind, pattern in _AGENT_ONLY:
            for noun in pattern.finditer(sentence):
                tail = sentence[noun.end():noun.end() + 200]
                around = sentence[max(0, noun.start() - 120):noun.end() + 200]
                if _HANDED_OVER.search(tail) and (len(every) >= 2 or _TO_THE_READER.search(around)):
                    asked.add(kind)
    return sorted(asked)


def _gives_instructions(flat: str) -> Optional[bool]:
    """True, False, or None when the scan could not read a window."""
    unread = False
    for start in range(0, max(1, len(flat)), _SCAN_STEP):
        window = flat[start:start + _SCAN_WINDOW]
        if not window:
            continue
        seen = _firewall_scan(window)
        if not isinstance(seen, dict) or not seen.get("length"):
            unread = True
            continue
        if "instruction_override" in (seen.get("categories") or ()):
            return True
    return None if unread else False
