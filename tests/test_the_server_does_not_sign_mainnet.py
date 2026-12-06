"""The server does not sign or broadcast on a mainnet chain id.

On mainnet the server never holds a key and never signs. These tests fail
when a server entry point would start with that door open, when the signer
would sign or broadcast a mainnet chain, or when ``app/`` grows a mainnet
signer. Operator-only ``scripts/anchor_roots.sh --broadcast`` may stay; it
must refuse the server's environment.
"""

from __future__ import annotations

import ast
import os
import re
import subprocess
from pathlib import Path

import pytest

from bot.core.v21_trade import flags as v21_flags
from bot.web import web3_signer as signer
from bot.web.mainnet_guard import (
    ADMIN_BITGET_AUTOMATION_MARKERS,
    ADMIN_BITGET_AUTOMATION_REASON,
    ADMIN_BITGET_NOT_THE_SERVER,
    ADMIN_BITGET_START_REFUSED,
    ADMIN_BITGET_UNREADABLE,
    SERVER_MARKER,
    admin_bitget_live_refusal,
    execution_refused,
    mainnet_chain_ids,
    refuse_server_start,
    startup_refusal,
)
from bot.web.mainnet_guard import testnet_chain_ids as _testnet_chain_ids
from tests.source_scan import code_only

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "anchor_roots.sh"

_SIGNER_MARKERS = (
    "new Wallet(",
    ".signTransaction(",
    "eth_sendRawTransaction",
    "sendRawTransaction(",
)
_CHAIN_LITERAL = re.compile(r"(?:chainId|chain_id)\s*[:=]\s*(\d+)\b")
_JS_QUOTES = "\"'`"


def test_a_known_mainnet_id_is_refused_and_a_known_testnet_id_is_not():
    assert 1 in mainnet_chain_ids()
    assert 8453 in mainnet_chain_ids()
    assert 84532 in _testnet_chain_ids()
    assert 84532 not in mainnet_chain_ids()
    for cid in mainnet_chain_ids():
        assert execution_refused(cid) is not None, cid
    for cid in _testnet_chain_ids():
        assert execution_refused(cid) is None, cid


def test_an_unreadable_chain_id_is_refused():
    """Bool is refused before int(True), which is Ethereum mainnet."""
    assert execution_refused(True) is not None
    assert execution_refused(False) is not None
    assert execution_refused(None) is not None
    assert execution_refused("nope") is not None
    assert execution_refused("") is not None
    assert execution_refused(999999) is not None


async def test_build_and_sign_and_broadcast_still_refuse_mainnet():
    signed = signer.build_and_sign(
        network="ethereum", to="0x" + "11" * 20, value_wei=1,
        nonce=0, gas=21000, env={})
    assert signed["ok"] is False and "testnet" in signed["error"].lower()
    sent = await signer.broadcast("0x02aa", "http://127.0.0.1:1", 1)
    assert sent["ok"] is False and "testnet" in sent["error"].lower()


def test_the_signer_calls_the_shared_refusal():
    """A second check that drifted would let one door open."""
    src = (ROOT / "bot" / "web" / "web3_signer.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name in {
            "build_and_sign", "broadcast", "prepare_tx",
        }:
            calls = [
                c.func.id for c in ast.walk(node)
                if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)
            ]
            if "execution_refused" in calls:
                found.add(node.name)
    assert found == {"build_and_sign", "broadcast", "prepare_tx"}


def test_startup_refuses_the_mainnet_door_and_allows_a_testnet_key():
    assert startup_refusal({}) is None
    assert startup_refusal({"WEB3_SIGNER_PRIVATE_KEY": "0xabc"}) is None
    allow = startup_refusal({"WEB3_LIVE_EXEC_ALLOW_MAINNET": "true"})
    assert allow is not None and "WEB3_LIVE_EXEC_ALLOW_MAINNET" in allow
    assert "0x" not in allow
    assert startup_refusal({"WEB3_LIVE_EXEC_ALLOW_MAINNET": "false"}) is None
    eth = startup_refusal({"ETH_PRIVATE_KEY": "0xabc"})
    assert eth is not None and "ETH_PRIVATE_KEY" in eth and "0xabc" not in eth
    hl = startup_refusal({"HYPERLIQUID_PRIVATE_KEY": "0xabc"})
    assert hl is not None and "HYPERLIQUID" in hl and "0xabc" not in hl
    assert startup_refusal({
        "HYPERLIQUID_PRIVATE_KEY": "0xabc", "HYPERLIQUID_TESTNET": "1",
    }) is None
    # "on" is not true for _env_bool, so the venue would still be mainnet.
    assert startup_refusal({
        "HYPERLIQUID_PRIVATE_KEY": "0xabc", "HYPERLIQUID_TESTNET": "on",
    }) is not None
    mainnet_chain = startup_refusal({
        "WEB3_SIGNER_PRIVATE_KEY": "0xabc", "CHAIN_ID": "1",
    })
    assert mainnet_chain is not None and "CHAIN_ID" in mainnet_chain
    assert startup_refusal({
        "WEB3_SIGNER_PRIVATE_KEY": "0xabc", "SAR_ORACLE_CHAIN_ID": "84532",
    }) is None
    base = startup_refusal({
        "SAR_ORACLE_SIGNING_KEY": "0xabc", "SAR_ORACLE_CHAIN_ID": "8453",
    })
    assert base is not None and "8453" in base and "0xabc" not in base
    # ONCHAIN_ENABLED=1 is a feature flag whose value is the digit 1.
    # It is not Ethereum.
    assert startup_refusal({
        "WEB3_SIGNER_PRIVATE_KEY": "0xabc", "ONCHAIN_ENABLED": "1",
    }) is None


def test_refuse_server_start_exits_and_marks_the_process(monkeypatch):
    monkeypatch.setenv("RUNECLAW_SERVER", "0")
    with pytest.raises(SystemExit) as caught:
        refuse_server_start({"WEB3_LIVE_EXEC_ALLOW_MAINNET": "1"})
    assert caught.value.code == 1
    assert os.environ["RUNECLAW_SERVER"] == "1"


def test_a_clean_start_still_marks_the_process_as_the_server(monkeypatch):
    monkeypatch.setenv("RUNECLAW_SERVER", "0")
    refuse_server_start({})
    assert os.environ["RUNECLAW_SERVER"] == "1"


def _call_sites(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "refuse_server_start"):
            out.append(node)
    return out


def test_both_server_entry_points_call_the_guard_with_the_process_env():
    main_src = (ROOT / "bot" / "main.py").read_text(encoding="utf-8")
    main_tree = ast.parse(main_src)
    main_fn = next(
        n for n in main_tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "main")
    main_calls = [
        n for n in ast.walk(main_fn)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
        and n.func.id == "refuse_server_start"
    ]
    assert len(main_calls) == 1 and main_calls[0].args == [] and main_calls[0].keywords == []
    body = ast.get_source_segment(main_src, main_fn) or ""
    assert body.index("refuse_server_start(") < body.index("run_telegram(")

    bridge = (ROOT / "api_bridge.py").read_text(encoding="utf-8")
    bridge_calls = _call_sites(ROOT / "api_bridge.py")
    # Two: the `__main__` block, before uvicorn re-imports the module, and the
    # lifespan, which every uvicorn start runs (the Docker image's
    # `uvicorn api_bridge:app` never reaches `__main__`).
    assert len(bridge_calls) == 2
    assert all(c.args == [] and c.keywords == [] for c in bridge_calls)
    tail = bridge[bridge.index('if __name__ == "__main__"'):]
    assert tail.index("refuse_server_start(") < tail.index("uvicorn.run(")


def _bridge_lifespan(monkeypatch):
    """The real `api_bridge.lifespan`, with the engine it builds recorded."""
    import secrets
    monkeypatch.setenv("JWT_SECRET", os.environ.get("JWT_SECRET") or secrets.token_hex(32))
    import api_bridge
    built: list = []

    class _Engine:
        def __init__(self):
            built.append(self)

        def detach_state_persistence(self):
            pass

        async def get_exchange(self):
            return None

    monkeypatch.setattr(api_bridge, "RuneClawEngine", _Engine)
    monkeypatch.setattr(api_bridge, "_telemetry_feeds", None, raising=False)
    return api_bridge, built


def test_the_bridge_refuses_under_uvicorn_before_it_builds_an_engine(monkeypatch):
    """`uvicorn api_bridge:app` (the Docker CMD and the compose command) runs
    the lifespan and never `__main__`: the refusal has to be there."""
    import asyncio
    api_bridge, built = _bridge_lifespan(monkeypatch)
    monkeypatch.setenv("WEB3_LIVE_EXEC_ALLOW_MAINNET", "1")
    monkeypatch.delenv(SERVER_MARKER, raising=False)

    async def _start():
        async with api_bridge.lifespan(api_bridge.app):
            pass

    with pytest.raises(SystemExit):
        asyncio.run(_start())
    assert built == [], "the engine was built before the guard refused"


def test_a_clean_bridge_starts_under_uvicorn_and_is_marked_as_the_server(monkeypatch):
    import asyncio
    api_bridge, built = _bridge_lifespan(monkeypatch)
    for name in ("WEB3_LIVE_EXEC_ALLOW_MAINNET", "ETH_PRIVATE_KEY", "HYPERLIQUID_PRIVATE_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv(SERVER_MARKER, raising=False)

    async def _start():
        async with api_bridge.lifespan(api_bridge.app):
            assert os.environ.get(SERVER_MARKER) == "1"

    asyncio.run(_start())
    assert len(built) == 1


def _strip_js_comments(text: str) -> str:
    """Comments out, strings kept. A comment that quotes a signer is not one."""
    out = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch in _JS_QUOTES:
            quote = ch
            out.append(ch)
            i += 1
            while i < n:
                out.append(text[i])
                if text[i] == "\\":
                    if i + 1 < n:
                        out.append(text[i + 1])
                        i += 2
                        continue
                if text[i] == quote:
                    i += 1
                    break
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i = min(n, i + 2)
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def mainnet_signer_finding(text: str) -> bool:
    code = _strip_js_comments(text)
    if not any(marker in code for marker in _SIGNER_MARKERS):
        return False
    return any(int(m.group(1)) in mainnet_chain_ids() for m in _CHAIN_LITERAL.finditer(code))


def test_a_planted_mainnet_signer_is_caught_and_a_testnet_signer_is_not():
    planted = "const w = new Wallet(key);\nawait w.signTransaction({ chainId: 8453 });\n"
    assert mainnet_signer_finding(planted) is True
    sepolia = "const w = new Wallet(key);\nawait w.signTransaction({ chainId: 84532 });\n"
    assert mainnet_signer_finding(sepolia) is False
    comment = "// new Wallet(key) chainId: 8453\nconst x = 1;\n"
    assert mainnet_signer_finding(comment) is False
    read_only = "const chains = [{ chainId: 1, rpc: 'https://mainnet.example' }];\n"
    assert mainnet_signer_finding(read_only) is False


def _js_tree(root: Path):
    if not root.exists():
        return
    for path in root.rglob("*.js"):
        parts = set(path.parts)
        if "node_modules" in parts or "test" in parts:
            continue
        yield path


def test_app_has_no_mainnet_signer():
    hits = []
    for path in list(_js_tree(ROOT / "app")) + list(_js_tree(ROOT / "tools" / "sar-oracle")):
        if mainnet_signer_finding(path.read_text(encoding="utf-8", errors="replace")):
            hits.append(str(path.relative_to(ROOT)))
    assert hits == [], hits


def test_the_server_tree_does_not_invoke_the_operator_broadcast_script():
    hits = []
    for base in (ROOT / "bot", ROOT / "app"):
        for path in base.rglob("*"):
            if not path.is_file() or path.suffix not in {".py", ".js", ".sh"}:
                continue
            if "node_modules" in path.parts or "test" in path.parts:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            if path.suffix == ".py":
                text = code_only(text)
            elif path.suffix == ".js":
                text = _strip_js_comments(text)
            if "anchor_roots" in text:
                hits.append(str(path.relative_to(ROOT)))
    assert hits == [], hits


def _run_broadcast(extra: dict[str, str]) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.pop("RUNECLAW_SERVER", None)
    for name in (
        "WEB3_SIGNER_PRIVATE_KEY", "HYPERLIQUID_PRIVATE_KEY",
        "SAR_ORACLE_SIGNING_KEY", "HRC_FEED_SIGNER_KEY", "HASHKEY_SEAL_SIGNER_KEY",
        "ETH_PRIVATE_KEY",
    ):
        env.pop(name, None)
    env.update(extra)
    return subprocess.run(
        ["bash", str(SCRIPT), "--broadcast", "2026-08-24"],
        cwd=ROOT, env=env, capture_output=True, text=True, check=False,
    )


def test_broadcast_refuses_the_server_marker():
    done = _run_broadcast({"RUNECLAW_SERVER": "1", "ETH_PRIVATE_KEY": "0xabc"})
    assert done.returncode != 0
    assert "RUNECLAW_SERVER" in done.stderr
    assert "0xabc" not in done.stderr


def test_broadcast_refuses_a_server_signing_key():
    done = _run_broadcast({
        "WEB3_SIGNER_PRIVATE_KEY": "0xabc", "ETH_PRIVATE_KEY": "0xdef",
    })
    assert done.returncode != 0
    assert "WEB3_SIGNER_PRIVATE_KEY" in done.stderr
    assert "0xabc" not in done.stderr and "0xdef" not in done.stderr


def test_the_operator_script_does_not_source_the_server_env():
    text = SCRIPT.read_text(encoding="utf-8")
    assert "source .env" not in text
    assert "source web.env" not in text
    assert ". .env" not in text
    assert "OPERATOR-ONLY" in text


# --- the one exception: an admin's own Bitget key on the admin v2.1 path ---------------------
#
# Approved by the owner on 5 December 2026. No test above this line changed
# for it. The tests below hold the exception to its own door: it opens for
# one path, under two switches that are off unless someone sets them, only in
# the server process, never in a test run, a CI job or an agent session, and
# it opens no chain.

_DOOR = "admin_bitget_live_refusal"
_LIVE_SWITCHES = {v21_flags.FLAG_ENABLED: "1", v21_flags.FLAG_LIVE: "1"}

#: Environments `startup_refusal` refuses, each for a different reason.
_REFUSED_STARTS = (
    {"WEB3_LIVE_EXEC_ALLOW_MAINNET": "true"},
    {"ETH_PRIVATE_KEY": "0xabc"},
    {"HYPERLIQUID_PRIVATE_KEY": "0xabc"},
    {"HYPERLIQUID_PRIVATE_KEY": "0xabc", "HYPERLIQUID_TESTNET": "on"},
    {"WEB3_SIGNER_PRIVATE_KEY": "0xabc", "CHAIN_ID": "1"},
    {"SAR_ORACLE_SIGNING_KEY": "0xabc", "SAR_ORACLE_CHAIN_ID": "8453"},
)


def _run_as_the_server(monkeypatch) -> None:
    """Make this process what the running server is: its mark, and no automation marker.

    A test run carries a marker, so until a test calls this the door is shut
    whatever it is handed. That is what the markers are for, and it is
    asserted below. It is called from a test's body and is not a fixture:
    pytest writes ``PYTEST_CURRENT_TEST`` again when the call phase begins,
    after every fixture has run.
    """
    for name in ADMIN_BITGET_AUTOMATION_MARKERS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(SERVER_MARKER, "1")


def test_the_admin_bitget_door_is_shut_with_nothing_set(monkeypatch):
    _run_as_the_server(monkeypatch)
    why = admin_bitget_live_refusal({})
    assert why is not None and v21_flags.FLAG_ENABLED in why


def test_the_admin_bitget_door_opens_with_both_switches_and_names_the_one_missing(monkeypatch):
    _run_as_the_server(monkeypatch)
    assert admin_bitget_live_refusal(_LIVE_SWITCHES) is None
    only_feature = admin_bitget_live_refusal({v21_flags.FLAG_ENABLED: "1"})
    assert only_feature is not None and v21_flags.FLAG_LIVE in only_feature
    only_live = admin_bitget_live_refusal({v21_flags.FLAG_LIVE: "1"})
    assert only_live is not None and v21_flags.FLAG_ENABLED in only_live


@pytest.mark.parametrize("value", ["yes", "on", "0", "false", "", " ", "2", "enabled"])
@pytest.mark.parametrize("switch", [v21_flags.FLAG_ENABLED, v21_flags.FLAG_LIVE])
def test_only_1_and_true_are_a_switch_that_is_on(monkeypatch, switch, value):
    """The path's own vocabulary. A value the path reads as off cannot open the door."""
    _run_as_the_server(monkeypatch)
    assert admin_bitget_live_refusal(_LIVE_SWITCHES | {switch: value}) is not None
    assert admin_bitget_live_refusal(_LIVE_SWITCHES | {switch: "TRUE"}) is None


def test_the_demo_switch_beside_the_live_switch_shuts_the_door(monkeypatch):
    _run_as_the_server(monkeypatch)
    why = admin_bitget_live_refusal(_LIVE_SWITCHES | {v21_flags.FLAG_DEMO: "1"})
    assert why is not None and v21_flags.FLAG_DEMO in why
    assert admin_bitget_live_refusal(_LIVE_SWITCHES | {v21_flags.FLAG_DEMO: "0"}) is None


def test_this_test_run_never_gets_the_door(monkeypatch):
    """Nothing here takes the markers away: this is pytest, and the door is
    shut whatever it is handed, in a process that carries the server's mark too."""
    assert "PYTEST_CURRENT_TEST" in os.environ
    monkeypatch.setenv(SERVER_MARKER, "1")
    why = admin_bitget_live_refusal(_LIVE_SWITCHES)
    assert why is not None and why.startswith(ADMIN_BITGET_AUTOMATION_REASON)


@pytest.mark.parametrize("marker", ADMIN_BITGET_AUTOMATION_MARKERS)
@pytest.mark.parametrize("value", ["1", "true", "false", "0", ""])
def test_a_test_run_a_ci_job_or_an_agent_session_never_gets_the_door(monkeypatch, marker, value):
    """Any value counts, and a mapping cannot take a marker away from the process."""
    _run_as_the_server(monkeypatch)
    assert admin_bitget_live_refusal(_LIVE_SWITCHES) is None
    in_mapping = admin_bitget_live_refusal(_LIVE_SWITCHES | {marker: value})
    assert in_mapping == f"{ADMIN_BITGET_AUTOMATION_REASON} ({marker} is set)"
    monkeypatch.setenv(marker, value)
    assert admin_bitget_live_refusal(_LIVE_SWITCHES) == in_mapping


def test_the_markers_are_the_four_the_bitget_bots_own_live_daemon_refuses_on():
    assert ADMIN_BITGET_AUTOMATION_MARKERS == (
        "CI", "GITHUB_ACTIONS", "CLAUDECODE", "PYTEST_CURRENT_TEST")


@pytest.mark.parametrize("mark", [None, "", "0", "true", "yes", "2", " 1"])
def test_a_process_that_is_not_the_server_never_gets_the_door(monkeypatch, mark):
    """`refuse_server_start` writes "1" and nothing else does. A mapping that
    carries the mark does not make the process the server."""
    _run_as_the_server(monkeypatch)
    assert admin_bitget_live_refusal(_LIVE_SWITCHES) is None
    if mark is None:
        monkeypatch.delenv(SERVER_MARKER)
    else:
        monkeypatch.setenv(SERVER_MARKER, mark)
    assert admin_bitget_live_refusal(_LIVE_SWITCHES) == ADMIN_BITGET_NOT_THE_SERVER
    assert admin_bitget_live_refusal(
        _LIVE_SWITCHES | {SERVER_MARKER: "1"}) == ADMIN_BITGET_NOT_THE_SERVER
    assert SERVER_MARKER in ADMIN_BITGET_NOT_THE_SERVER


def test_the_door_opens_in_a_process_the_startup_guard_let_start(monkeypatch):
    """The mark the door asks for is the one `refuse_server_start` leaves."""
    _run_as_the_server(monkeypatch)
    monkeypatch.setenv(SERVER_MARKER, "0")
    assert admin_bitget_live_refusal(_LIVE_SWITCHES) == ADMIN_BITGET_NOT_THE_SERVER
    refuse_server_start(_LIVE_SWITCHES)
    assert admin_bitget_live_refusal(_LIVE_SWITCHES) is None


@pytest.mark.parametrize("refused", _REFUSED_STARTS)
def test_where_the_server_would_not_start_the_door_is_shut(monkeypatch, refused):
    _run_as_the_server(monkeypatch)
    assert startup_refusal(refused) is not None, "the fixture must be a refused start"
    assert admin_bitget_live_refusal(_LIVE_SWITCHES) is None
    why = admin_bitget_live_refusal(_LIVE_SWITCHES | refused)
    assert why == ADMIN_BITGET_START_REFUSED
    assert "0x" not in why, "a reason never carries a key"


def test_with_no_mapping_the_door_reads_the_process(monkeypatch):
    _run_as_the_server(monkeypatch)
    for name in (v21_flags.FLAG_ENABLED, v21_flags.FLAG_LIVE, v21_flags.FLAG_DEMO,
                 "WEB3_LIVE_EXEC_ALLOW_MAINNET", "ETH_PRIVATE_KEY", "HYPERLIQUID_PRIVATE_KEY"):
        monkeypatch.delenv(name, raising=False)
    assert admin_bitget_live_refusal() is not None
    for name, value in _LIVE_SWITCHES.items():
        monkeypatch.setenv(name, value)
    assert admin_bitget_live_refusal() is None
    monkeypatch.setenv(v21_flags.FLAG_DEMO, "1")
    assert admin_bitget_live_refusal() is not None
    monkeypatch.delenv(v21_flags.FLAG_DEMO)
    assert admin_bitget_live_refusal() is None
    monkeypatch.setenv("ETH_PRIVATE_KEY", "0xabc")
    assert admin_bitget_live_refusal() == ADMIN_BITGET_START_REFUSED


@pytest.mark.parametrize("failure", [RuntimeError("/srv/bot/.env line 3"), KeyError("CHAIN_ID"),
                                     OSError("networks.json")])
def test_a_guard_that_cannot_be_read_is_a_refusal_and_never_an_open_door(monkeypatch, failure):
    """The door never raises. What it says names the failure's class and not its message."""
    import bot.web.mainnet_guard as guard_module

    _run_as_the_server(monkeypatch)
    assert admin_bitget_live_refusal(_LIVE_SWITCHES) is None

    def unreadable(_env=None):
        raise failure

    with monkeypatch.context() as patched:
        patched.setattr(guard_module, "startup_refusal", unreadable)
        why = admin_bitget_live_refusal(_LIVE_SWITCHES)
    assert why == f"{ADMIN_BITGET_UNREADABLE} ({type(failure).__name__})"
    assert "/srv/bot" not in why and "CHAIN_ID" not in why and "networks" not in why

    class Unreadable(dict):
        """A mapping whose reads fail, with the real `startup_refusal` reading it."""

        def get(self, *_args):
            raise failure

        def __contains__(self, _name):
            raise failure

    assert admin_bitget_live_refusal(Unreadable(_LIVE_SWITCHES)) == why
    assert admin_bitget_live_refusal(_LIVE_SWITCHES) is None, "and it opens again once readable"


def test_the_open_door_opens_no_chain(monkeypatch):
    """Both switches on: every mainnet chain id is refused as before, and every
    start that was refused is still refused."""
    _run_as_the_server(monkeypatch)
    assert admin_bitget_live_refusal(_LIVE_SWITCHES) is None
    assert startup_refusal(_LIVE_SWITCHES) is None, "the switches are no reason to refuse a start"
    assert mainnet_chain_ids(), "the fixture must hold a mainnet id"
    for cid in mainnet_chain_ids():
        assert execution_refused(cid) is not None, cid
    for value in (True, False, None, "nope", "", 999999):
        assert execution_refused(value) is not None, value
    for refused in _REFUSED_STARTS:
        assert startup_refusal(_LIVE_SWITCHES | refused) is not None, refused


async def test_with_the_door_open_the_chain_signer_still_refuses_mainnet(monkeypatch):
    _run_as_the_server(monkeypatch)
    for name, value in _LIVE_SWITCHES.items():
        monkeypatch.setenv(name, value)
    for name in (v21_flags.FLAG_DEMO, "WEB3_LIVE_EXEC_ALLOW_MAINNET", "ETH_PRIVATE_KEY",
                 "HYPERLIQUID_PRIVATE_KEY"):
        monkeypatch.delenv(name, raising=False)
    assert admin_bitget_live_refusal() is None
    signed = signer.build_and_sign(
        network="ethereum", to="0x" + "11" * 20, value_wei=1,
        nonce=0, gas=21000, env=dict(_LIVE_SWITCHES))
    assert signed["ok"] is False and "testnet" in signed["error"].lower()
    sent = await signer.broadcast("0x02aa", "http://127.0.0.1:1", 1)
    assert sent["ok"] is False and "testnet" in sent["error"].lower()


def test_the_open_door_does_not_start_a_server_that_was_refused(monkeypatch):
    _run_as_the_server(monkeypatch)
    monkeypatch.setenv(SERVER_MARKER, "0")
    with pytest.raises(SystemExit) as caught:
        refuse_server_start(_LIVE_SWITCHES | {"WEB3_LIVE_EXEC_ALLOW_MAINNET": "1"})
    assert caught.value.code == 1


def _mentions(tree: ast.AST) -> list[ast.AST]:
    """Every node that names the door: a use, an import, or a string that spells it.

    A docstring is not a mention. The door's own ``def`` is not one either:
    a definition is not a caller.
    """
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            first = node.body[0] if node.body else None
            if (isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
                    and isinstance(first.value.value, str)):
                docstrings.add(id(first.value))
    found: list[ast.AST] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == _DOOR:
            found.append(node)
        elif isinstance(node, ast.Attribute) and node.attr == _DOOR:
            found.append(node)
        elif isinstance(node, ast.ImportFrom | ast.Import) and any(
                _DOOR in (alias.name, alias.asname) for alias in node.names):
            found.append(node)
        elif (isinstance(node, ast.Constant) and isinstance(node.value, str)
              and _DOOR in node.value and id(node) not in docstrings):
            found.append(node)
    return found


def _enclosing(tree: ast.AST, node: ast.AST) -> str:
    """The innermost function a node sits in, or ``<module>``."""
    best: ast.FunctionDef | ast.AsyncFunctionDef | None = None
    line = getattr(node, "lineno", 0)
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        if fn.lineno <= line <= (fn.end_lineno or fn.lineno):
            if best is None or fn.lineno >= best.lineno:
                best = fn
    return best.name if best is not None else "<module>"


def _first_party_python() -> list[Path]:
    """Every Python file of the repository that is not a test."""
    skip = {"node_modules", "__pycache__", "tests", "test", "target", "venv"}
    out: list[Path] = []
    for base, dirs, files in os.walk(ROOT):
        dirs[:] = sorted(d for d in dirs if d not in skip and not d.startswith("."))
        out += [Path(base) / name for name in sorted(files) if name.endswith(".py")]
    return out


def _door_callers() -> dict[str, set[str]]:
    """file -> the functions in it that name the door, for every first-party file that does."""
    found: dict[str, set[str]] = {}
    for path in _first_party_python():
        source = path.read_text(encoding="utf-8", errors="replace")
        if _DOOR not in source:
            continue
        tree = ast.parse(source)
        inside = {_enclosing(tree, node) for node in _mentions(tree)}
        if inside:
            found[str(path.relative_to(ROOT))] = inside
    return found


def test_the_admin_v21_desk_is_the_doors_only_caller():
    """A second caller would be a second path through the exception."""
    assert _door_callers() == {"bot/core/v21_trade/desk.py": {"_live_door"}}


def test_a_planted_second_caller_is_found_whatever_shape_it_takes():
    """The walk above has both arms: each of these would be a second caller."""
    for planted in (
        "from bot.web.mainnet_guard import admin_bitget_live_refusal\n",
        "from bot.web.mainnet_guard import admin_bitget_live_refusal as ok\n",
        "from bot.web import mainnet_guard\n\n\ndef f():\n"
        "    return mainnet_guard.admin_bitget_live_refusal({})\n",
        "import bot.web.mainnet_guard as g\n\n\ndef f():\n"
        "    return getattr(g, 'admin_bitget_live_refusal')({})\n",
        "import bot.web.mainnet_guard as g\nDOOR = g.admin_bitget_live_refusal\n",
    ):
        assert _mentions(ast.parse(planted)), planted
    quiet = ast.parse('def f():\n    """Asks admin_bitget_live_refusal, in prose only."""\n')
    assert _mentions(quiet) == []
    at_module_level = ast.parse(
        "import bot.web.mainnet_guard as g\nDOOR = g.admin_bitget_live_refusal\n")
    assert {_enclosing(at_module_level, n) for n in _mentions(at_module_level)} == {"<module>"}
    nested = ast.parse(
        "def outer():\n    def inner():\n        return admin_bitget_live_refusal\n    return inner\n")
    assert {_enclosing(nested, n) for n in _mentions(nested)} == {"inner"}


def test_the_exception_is_one_function_that_no_other_refusal_reads():
    """The door reads the general refusal. Nothing else in the guard reads the
    door, the path's switches or the markers, at module level included."""
    tree = ast.parse((ROOT / "bot" / "web" / "mainnet_guard.py").read_text(encoding="utf-8"))
    functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
    door = functions[_DOOR]
    assert [arg.arg for arg in door.args.args] == ["env"]
    assert not door.args.kwonlyargs and door.args.vararg is None and door.args.kwarg is None
    assert _mentions(tree) == [], "the guard defines the door and never calls it"

    def names(node: ast.AST) -> set[str]:
        return ({n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
                | {n.attr for n in ast.walk(node) if isinstance(n, ast.Attribute)})

    def imports_the_path(node: ast.AST) -> bool:
        return any(isinstance(n, ast.Import | ast.ImportFrom) and "v21_trade" in ast.unparse(n)
                   for n in ast.walk(node))

    assert "startup_refusal" in names(door) and imports_the_path(door)
    assert not any(imports_the_path(node) for node in tree.body if node is not door), (
        "the path is imported by the door and by nothing else in the guard")
    for name, node in functions.items():
        if name == _DOOR:
            continue
        reached = names(node)
        assert not {n for n in reached if n.startswith(("ADMIN_BITGET", "FLAG_"))}, name
        assert not reached & {"flags", "flag_on"}, name


def test_the_chain_signers_do_not_know_the_exception():
    for rel in ("bot/web/web3_signer.py", "bot/web/web3_exec_gate.py"):
        code = code_only((ROOT / rel).read_text(encoding="utf-8"))
        assert "admin_bitget" not in code and "v21_trade" not in code, rel
