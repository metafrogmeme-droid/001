"""Pattern signals cannot reach the order path, a live flag, a key or a venue.

The feature is paper only: a feed of chart patterns read from a file, drawn as
cards and listed in Telegram and on the website. Three independent holds, each
shown to catch what it looks for:

1. IMPORT CLOSURE. No module the new code can import, at any depth, lazy
   imports included, is a module that holds the order path, a v2.1 trade
   module, a module that imports a venue or signing library, a module that
   signs, or one of the two doors that arm live trading. The forbidden set is
   derived from the code, not typed in. The walk is the position watchdog's
   (`tests/test_the_position_watchdog_only_reads.py::closure`), so the guards
   cannot disagree about what "reachable" means. Every module outside the
   feature that the walk does reach is named below with a reason, both ways.
2. RUNTIME. Importing every new module in a fresh interpreter loads no
   ``bot.core`` module and no venue or signing library; importing the
   ``bot.patterns`` package alone loads no HTTP client either.
3. VOCABULARY. The ``bot.patterns`` package's code names no confirm door, no
   live switch, no key, secret or wallet, reads no such environment variable,
   imports no venue or HTTP client library, and names no host at all. The
   rules are the AudaceFi publisher's
   (`tests/test_audacefi_never_reaches_the_order_path.py::_violations`) plus
   the stricter ones this feature needs.
"""
from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from bot.patterns import feed
from tests.source_scan import code_only
from tests.test_audacefi_never_reaches_the_order_path import _HOST, _string_constants
from tests.test_audacefi_never_reaches_the_order_path import _violations as _audacefi_violations
from tests.test_the_position_watchdog_only_reads import ORDER_PATH, closure

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "bot" / "patterns"
FIXTURES = ROOT / "tests" / "fixtures" / "patterns"


def _package_files(root: Path = ROOT) -> list[Path]:
    return sorted((root / "bot" / "patterns").glob("*.py"))


def _package_modules() -> list[str]:
    return ["bot.patterns" + ("" if f.stem == "__init__" else f".{f.stem}") for f in _package_files()]


#: Every module this feature adds outside ``bot/patterns``.
FEATURE_OUTSIDE = ("bot.formatters.pattern_card", "bot.skills.pattern_commands", "bot.api.patterns")
STARTS = tuple(_package_modules()) + FEATURE_OUTSIDE

#: The modules outside the feature that the walk reaches, each with why it is
#: harmless. Two-way: a new module here fails, and a listed one the walk no
#: longer reaches fails, so the list cannot rot into a blanket allowance.
REACHED_OUTSIDE = {
    "bot": "the package root; its __init__ imports nothing that trades",
    "bot.api": "package of the bridge routers; its __init__ is empty of order code",
    "bot.formatters": "package of the card renderers",
    "bot.formatters.card_theme": "the RUNECLAW palette and font loader the Telegram card draws with",
    "bot.skills": "package of the Telegram commands",
    "bot.skills.command_guard": "the decorator that turns a handler's exception into a reply",
    "bot.utils": "package of the shared helpers",
    "bot.utils.paths": "state_path: where data/patterns/ lives (RUNECLAW_STATE_DIR)",
    "bot.utils.atomic_write": "writes the alert opt-in and dedupe file atomically",
    "bot.utils.logger": "system_log for the command's error line",
    "bot.utils.site_url": "the website link on the 'Open on the web' button",
    "bot.compat": "UTC for the logger, on Pythons without datetime.UTC",
    "bot.utils.secret_shapes": "the logger's scrubber table: it redacts secrets, it holds none",
}


# ── the forbidden set, derived from the code ─────────────────────────────────

#: A library that talks to a venue or holds or uses a signing key.
SIGNING_LIBS = ("ccxt", "web3", "eth_account", "eth_keys", "solders", "solana", "hyperliquid",
                "nacl", "coincurve", "bip_utils", "ecdsa")
#: A call that signs: a chain transaction, typed data, a message, or a venue
#: request (HMAC). Read in code with comments and docstrings blanked.
SIGNING_CALL = re.compile(r"sign_transaction|sign_typed_data|sign_message|signTransaction|"
                          r"from_key\(|hmac\.new\(|SigningKey")
#: The two doors that arm live trading, named because neither imports a venue.
ARMING_DOORS = ("bot.web.mainnet_guard", "bot.core.live_eligibility")


def _module_of(path: Path, root: Path) -> str:
    parts = path.relative_to(root).with_suffix("").parts
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _top_imports(src: str) -> set[str]:
    out: set[str] = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Import):
            out.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            out.add(node.module.split(".")[0])
    return out


def forbidden_modules(root: Path = ROOT) -> dict[str, str]:
    """``{module: why}`` for every bot module the new code must not reach."""
    out = {m: "order path" for m in ORDER_PATH}
    out.update({m: "arms live trading" for m in ARMING_DOORS})
    for path in sorted((root / "bot").rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        mod = _module_of(path, root)
        src = path.read_text(encoding="utf-8")
        if mod in out:
            continue
        if mod.startswith("bot.core.v21"):
            out[mod] = "v2.1 trade path"
            continue
        libs = sorted(_top_imports(src) & set(SIGNING_LIBS))
        if libs:
            out[mod] = f"imports {', '.join(libs)}"
            continue
        if SIGNING_CALL.search(code_only(src)):
            out[mod] = "signs"
    return out


FORBIDDEN = forbidden_modules()


def test_the_derived_forbidden_set_holds_what_it_claims():
    # A derivation that found nothing would pass every assertion below.
    for m in ORDER_PATH + ARMING_DOORS:
        assert (ROOT / (m.replace(".", "/") + ".py")).is_file(), f"{m} no longer exists"
    assert FORBIDDEN["bot.core.live_executor"] == "order path"
    assert any(m.startswith("bot.core.v21_trade.") for m in FORBIDDEN), "no v2.1 trade module found"
    assert any(why.startswith("imports ccxt") for why in FORBIDDEN.values())
    assert any(why == "signs" for why in FORBIDDEN.values())
    assert "bot.web.web3_signer" in FORBIDDEN


def test_the_derivation_sees_a_planted_venue_import_and_a_planted_signer(tmp_path):
    (tmp_path / "bot").mkdir()
    (tmp_path / "bot" / "__init__.py").write_text("")
    (tmp_path / "bot" / "quiet.py").write_text("X = 1\n")
    (tmp_path / "bot" / "venue.py").write_text("def f():\n    import ccxt\n    return ccxt\n")
    (tmp_path / "bot" / "signer.py").write_text("import hmac\nhmac.new(b'k', b'm', 'sha256')\n")
    (tmp_path / "bot" / "talker.py").write_text("# mentions hmac.new( in a comment only\nX = 2\n")
    got = forbidden_modules(tmp_path)
    assert got.get("bot.venue") == "imports ccxt"
    assert got.get("bot.signer") == "signs"
    assert "bot.quiet" not in got and "bot.talker" not in got


# ── 1. the import closure ────────────────────────────────────────────────────

def test_every_new_module_is_in_its_own_closure():
    for start in STARTS:
        assert start in closure(start), start
    reached = set().union(*(closure(s) for s in STARTS))
    assert set(_package_modules()) <= reached


@pytest.mark.parametrize("start", STARTS)
def test_no_forbidden_module_is_reachable(start):
    hit = {m: FORBIDDEN[m] for m in closure(start) if m in FORBIDDEN}
    assert hit == {}, hit


def test_every_module_reached_outside_the_feature_is_named_with_a_reason():
    reached = set().union(*(closure(s) for s in STARTS))
    outside = {m for m in reached if not m.startswith("bot.patterns") and m not in FEATURE_OUTSIDE}
    assert outside == set(REACHED_OUTSIDE), (
        f"reached but not listed: {sorted(outside - set(REACHED_OUTSIDE))}; "
        f"listed but no longer reached: {sorted(set(REACHED_OUTSIDE) - outside)}")


def _tree(tmp_path: Path, feed_src: str) -> Path:
    for pkg in ("bot", "bot/patterns", "bot/core"):
        (tmp_path / pkg).mkdir(parents=True, exist_ok=True)
        (tmp_path / pkg / "__init__.py").write_text("")
    (tmp_path / "bot" / "patterns" / "feed.py").write_text(feed_src)
    (tmp_path / "bot" / "core" / "live_executor.py").write_text("")
    return tmp_path


def test_the_walk_sees_a_planted_import_of_the_executor(tmp_path):
    root = _tree(tmp_path, "from bot.core import live_executor\n")
    assert "bot.core.live_executor" in closure("bot.patterns.feed", root=root)


def test_the_walk_sees_a_planted_lazy_import_of_the_executor(tmp_path):
    root = _tree(tmp_path, "def read():\n    import bot.core.live_executor as x\n    return x\n")
    assert "bot.core.live_executor" in closure("bot.patterns.feed", root=root)


def test_the_walk_does_not_invent_a_reach(tmp_path):
    root = _tree(tmp_path, "X = 1\n")
    assert "bot.core.live_executor" not in closure("bot.patterns.feed", root=root)


# ── 2. the interpreter agrees ────────────────────────────────────────────────

_PROBE = r"""
import importlib, json, sys
args = json.loads(sys.stdin.read())
for m in args["imports"]:
    importlib.import_module(m)
bad = set(args["forbidden"])
tops = set(args["libs"])
print(json.dumps(sorted(m for m in sys.modules
                        if m == "bot.core" or m.startswith("bot.core.") or m in bad
                        or m.split(".")[0] in tops)))
"""


def _loaded(imports: list[str], libs: tuple[str, ...]) -> list[str]:
    """Forbidden modules and libraries a fresh interpreter holds after ``imports``."""
    payload = json.dumps({"imports": imports, "forbidden": sorted(FORBIDDEN), "libs": list(libs)})
    out = subprocess.run([sys.executable, "-c", _PROBE], input=payload, cwd=ROOT,
                         capture_output=True, text=True, timeout=180)
    assert out.returncode == 0, out.stderr[-2000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


#: An HTTP client or a library that only a talker to the outside needs.
HTTP_LIBS = ("httpx", "requests", "aiohttp", "urllib3", "websockets", "websocket", "telegram",
             "fastapi", "starlette", "uvicorn")


def test_importing_every_new_module_loads_no_order_path_and_no_venue_library():
    assert _loaded(list(STARTS), SIGNING_LIBS) == []


def test_the_runtime_probe_sees_a_planted_import():
    # bot.core.venue_balance_read signs a venue read: it is in the derived set,
    # and it imports quickly, so it stands in for a stray import of the executor.
    assert FORBIDDEN.get("bot.core.venue_balance_read") == "signs"
    got = _loaded(list(STARTS) + ["bot.core.venue_balance_read"], SIGNING_LIBS)
    assert "bot.core.venue_balance_read" in got


def test_the_patterns_package_alone_loads_no_http_client():
    assert _loaded(_package_modules(), SIGNING_LIBS + HTTP_LIBS) == []


def test_the_http_probe_sees_a_planted_client():
    assert "httpx" in _loaded(_package_modules() + ["httpx"], SIGNING_LIBS + HTTP_LIBS)


# ── 3. the vocabulary ────────────────────────────────────────────────────────

#: Doors and switches the AudaceFi rules do not spell out, and key names that
#: are not "api_key" or "private_key".
MORE_NAMES = re.compile(
    r"confirm_order|place_order|create_order|execute_trade|execute_order|submit_order|"
    r"open_position|close_position|LIVE_ADMIN_ONLY|ADMIN_V21|WEB3_LIVE|mainnet_guard|"
    r"live_eligibility|eligibility|secret_?key|access_?key|signing_?key|passphrase|seed_?phrase",
    re.IGNORECASE)
#: Venue, signing and HTTP libraries beyond the AudaceFi list.
MORE_IMPORTS = ("eth_account", "eth_keys", "hyperliquid", "nacl", "coincurve", "bip_utils",
                "ecdsa", "http", "urllib3", "websocket", "telegram", "fastapi", "starlette")

#: The one literal the scan does not read, with the reason a reviewer can
#: check. ``feed._ORDER_WORDS`` is the validator's refusal list: a feed key
#: that contains any of its words (order, key, secret, wallet, ...) refuses the
#: whole file. It names those words in order to refuse them;
#: ``test_the_exempt_literal_is_a_refusal`` drives that.
EXEMPT = {("feed.py", "_ORDER_WORDS"): "the feed validator's refusal list"}


def _exempt_spans(name: str, src: str) -> list[tuple[int, int]]:
    """(start, end) offsets of each exempt literal in ``src``."""
    tree = ast.parse(src)
    lines = src.splitlines(keepends=True)
    starts = [0]
    for line in lines:
        starts.append(starts[-1] + len(line))
    spans = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and (name, node.targets[0].id) in EXEMPT):
            continue
        call = node.value
        assert isinstance(call, ast.Call) and ast.unparse(call.func) == "re.compile", (
            f"{name}:{node.targets[0].id} is exempt as a re.compile pattern and is no longer one")
        lit = call.args[0]
        assert isinstance(lit, ast.Constant) and isinstance(lit.value, str)
        a = starts[lit.lineno - 1] + len(lines[lit.lineno - 1].encode()[:lit.col_offset].decode())
        b = starts[lit.end_lineno - 1] + len(
            lines[lit.end_lineno - 1].encode()[:lit.end_col_offset].decode())
        spans.append((a, b))
    return spans


def _blank(src: str, spans: list[tuple[int, int]]) -> str:
    """``src`` with each span replaced by an empty literal, newlines and
    offsets kept, so the result still parses."""
    out = list(src)
    for a, b in spans:
        assert "\n" not in src[a:a + 2], src[a:b]
        for i in range(a, b):
            if out[i] != "\n":
                out[i] = " "
        out[a] = out[a + 1] = '"'
    return "".join(out)


def _violations(src: str) -> list[str]:
    out = list(_audacefi_violations(src))
    code = code_only(src)
    out += [f"name:{m.group(0)}" for m in MORE_NAMES.finditer(code)]
    for top in sorted(_top_imports(src) & set(MORE_IMPORTS)):
        out.append(f"import:{top}")
    tree = ast.parse(src)
    out += [f"host:{h}" for t in _string_constants(tree) for h in _HOST.findall(t)
            if h == "127.0.0.1"]
    return out


def _scanned(path: Path) -> str:
    src = path.read_text(encoding="utf-8")
    return _blank(src, _exempt_spans(path.name, src))


@pytest.mark.parametrize("path", _package_files(), ids=lambda p: p.name)
def test_the_package_breaks_none_of_the_rules(path):
    assert _violations(_scanned(path)) == []


def test_each_exemption_names_exactly_one_literal_that_still_exists():
    for (name, target) in EXEMPT:
        src = (PACKAGE / name).read_text(encoding="utf-8")
        spans = _exempt_spans(name, src)
        assert len(spans) == 1, (name, target, spans)
        a, b = spans[0]
        # The span is the literal itself: it starts and ends with a quote.
        assert src[a] in "rRbB'\"" and src[b - 1] in "'\"", src[a:b]


def test_the_exempt_literal_is_what_the_scan_would_otherwise_refuse():
    # Without the exemption the scan fails on exactly this literal: the
    # exemption is load-bearing, and it hides nothing else in the file.
    src = (PACKAGE / "feed.py").read_text(encoding="utf-8")
    assert sorted(_violations(src)) == ["name:secret", "name:wallet"]


@pytest.mark.parametrize("key", ["wallet", "api_secret", "apiKey", "order_qty", "leverage",
                                 "execute", "exchange_id"])
def test_the_exempt_literal_is_a_refusal(key):
    doc = json.loads((FIXTURES / "signals.valid.json").read_text(encoding="utf-8"))
    doc["signals"][0][key] = 1
    with pytest.raises(feed.FeedRefused) as err:
        feed.validate_signals(doc, now_ms=doc["generated_at"])
    assert err.value.code == "order_instruction"


def test_the_refusal_list_lets_the_contract_through():
    doc = json.loads((FIXTURES / "signals.valid.json").read_text(encoding="utf-8"))
    assert feed.validate_signals(doc, now_ms=doc["generated_at"]) is doc


@pytest.mark.parametrize("plant,rule", [
    ("from bot.core.engine import RuneClawEngine\nRuneClawEngine.confirm_trade\n", "name:confirm_trade"),
    ("def go(ex):\n    return ex.place_order('x')\n", "name:place_order"),
    ("def f(golive=False):\n    return golive\n", "name:golive"),
    ("import os\nos.getenv('LIVE_ADMIN_ONLY')\n", "env:LIVE_ADMIN_ONLY"),
    ("import os\nos.environ.get('ADMIN_V21_TRADE_LIVE')\n", "name:ADMIN_V21"),
    ("from bot.core import live_eligibility\n", "name:live_eligibility"),
    ("API_SECRET = 'x'\n", "name:SECRET"),
    ("WALLET = None\n", "name:WALLET"),
    ("def sign(seed_phrase):\n    return seed_phrase\n", "name:seed_phrase"),
    ("import os\nx = os.environ['PATTERN_SIGNALS_ENABLED']\n", "env:os.environ[...]"),
    ("import requests\n", "import:requests"),
    ("import httpx\n", "import:httpx"),
    ("from ccxt import bitget\n", "import:ccxt"),
    ("import eth_account\n", "import:eth_account"),
    ("import http.client\n", "import:http"),
    ("from telegram import Bot\n", "import:telegram"),
    ("URL = 'https://feed.example'\n", "host:https://"),
    ("HOST = '127.0.0.1'\n", "host:127.0.0.1"),
])
def test_each_rule_catches_a_planted_violation(plant, rule):
    assert rule in _violations(plant), _violations(plant)


def test_the_exemption_does_not_cover_a_planted_secret_elsewhere_in_feed():
    src = (PACKAGE / "feed.py").read_text(encoding="utf-8") + "\nAPI_SECRET = 'x'\n"
    assert "name:SECRET" in _violations(_blank(src, _exempt_spans("feed.py", src)))


def test_the_exemption_is_by_name_not_by_file(tmp_path):
    src = "import re\n_OTHER = re.compile(r'wallet')\n"
    assert "name:wallet" in _violations(_blank(src, _exempt_spans("feed.py", src)))


def test_a_comment_or_docstring_that_names_a_forbidden_thing_is_not_a_violation():
    src = '"""Never reads a wallet or calls confirm_trade."""\n# nor place_order\nX = 1\n'
    assert _violations(src) == []
