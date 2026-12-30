"""ChartReader beta reads a picture and answers. It cannot trade, and it holds
no door to a signal, an order, an alert or the bot's state.

Five rules, each a scan over syntax trees (an AST has no comments) or a fresh
interpreter, and each with a planted violation the scan must catch, so a scan
that silently finds nothing cannot pass for one that works:

* what its modules import: the standard library, aiohttp, Pillow, the
  Telegram library (the chat module only) and the package itself. Nothing
  else from ``bot``;
* what a fresh interpreter has loaded after importing all of them: of
  ``bot``, exactly the modules pinned in :data:`LOADS`, and never ccxt, web3
  or eth_account;
* what they call: no method that places, changes or cancels an order, moves
  money or signs, and nothing that writes a file;
* what the two handlers touch: the Telegram mixin uses ``self`` only for the
  four names in :data:`SELF_ALLOWED`, and the gateway route never reads
  ``request.app`` (where the engine and the Telegram handler live);
* which environment variables they name: the feature's own six.

``tests/test_chartreader_telegram.py`` and ``tests/test_chartreader_gateway.py``
drive the handlers on stand-ins that raise on any other attribute.
"""
from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

MODULES = (
    "bot.chartreader",
    "bot.chartreader.settings",
    "bot.chartreader.limits",
    "bot.chartreader.image",
    "bot.chartreader.client",
    "bot.chartreader.reader",
    "bot.chartreader.gateway",
    "bot.skills.chartreader_commands",
)

#: Third-party roots a module may import, and which modules may.
THIRD_PARTY = {
    "aiohttp": {"bot.chartreader.client", "bot.chartreader.gateway"},
    "PIL": {"bot.chartreader.image"},
    "telegram": {"bot.skills.chartreader_commands"},
}

#: Every ``bot`` module a fresh interpreter holds after importing MODULES.
#: Pinned both ways: a new one fails, and one that stops loading comes off.
LOADS = frozenset(MODULES) | {"bot", "bot.skills"}

NEVER = ("ccxt", "web3", "eth_account")

#: Calls that would place, change or cancel an order, move money, or sign.
ORDER_CALLS = frozenset({
    "create_order", "create_orders", "create_market_order", "create_limit_order",
    "create_stop_order", "create_trigger_order", "create_reduce_only_order",
    "create_post_only_order", "edit_order", "cancel_order", "cancel_orders",
    "cancel_all_orders", "place_order", "place_orders", "submit_order",
    "open_position", "close_position", "close_all_positions",
    "set_leverage", "set_margin_mode", "set_position_mode",
    "withdraw", "transfer", "sign", "sign_transaction", "send_transaction",
    "send_raw_transaction", "execute_trade", "confirm_trade",
})

#: Calls that would leave something on disk.
WRITE_CALLS = frozenset({
    "open", "write_text", "write_bytes", "atomic_write_json", "atomic_write", "dump", "mkdir", "makedirs",
    "NamedTemporaryFile", "mkstemp", "mkdtemp", "TemporaryDirectory",
})

#: All the mixin may ask of the handler it is mixed into.
SELF_ALLOWED = frozenset({"_send", "_is_admin_id", "_chartreader_claims", "_chartreader_handlers",
                          "_handle_chart_image"})

ALLOWED_ENV = frozenset({
    "CHARTREADER_BETA", "CHARTREADER_BETA_USERS", "CHARTREADER_URL", "CHARTREADER_TOKEN",
    "CHARTREADER_DAILY_LIMIT", "CHARTREADER_MIN_GAP_SECONDS",
})
ENV_SHAPE = re.compile(r"^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+$")


def _path(module: str) -> Path:
    base = REPO.joinpath(*module.split("."))
    return base / "__init__.py" if base.is_dir() else base.with_suffix(".py")


def _tree(module: str) -> ast.AST:
    return ast.parse(_path(module).read_text(encoding="utf-8"))


def _docstrings(tree: ast.AST) -> set:
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                out.add(id(body[0].value))
    return out


# --- the scans, each over a tree so a planted one can be handed in -------------


def bad_imports(module: str, tree: ast.AST) -> list:
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                out.append(f"relative import in {module}")
                continue
            names = [node.module or ""]
        else:
            continue
        for name in names:
            root = name.split(".")[0]
            if root in sys.stdlib_module_names:
                continue
            if root in THIRD_PARTY:
                if module not in THIRD_PARTY[root]:
                    out.append(f"{module} imports {name}")
            elif name != "bot.chartreader" and not name.startswith("bot.chartreader."):
                out.append(f"{module} imports {name}")
    return out


def calls(tree: ast.AST, names: frozenset) -> list:
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            # Pillow's reader of an in-memory picture, the one ``open`` that is not a file.
            if name == "open" and isinstance(func, ast.Attribute) and getattr(func.value, "id", "") == "Image":
                continue
            if name in names:
                out.append(name)
    return out


def self_reaches(tree: ast.AST) -> list:
    return sorted({node.attr for node in ast.walk(tree)
                   if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                   and node.value.id == "self" and node.attr not in SELF_ALLOWED})


def app_reads(tree: ast.AST) -> list:
    return [node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
            and node.attr in ("app", "config_dict")]


def env_names(tree: ast.AST) -> set:
    skip = _docstrings(tree)
    return {node.value for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
            and id(node) not in skip and ENV_SHAPE.match(node.value)}


# --- the rules ----------------------------------------------------------------


@pytest.mark.parametrize("module", MODULES)
def test_a_module_imports_only_the_library_its_own_package_and_its_named_helpers(module):
    assert bad_imports(module, _tree(module)) == []


def test_the_import_scan_catches_a_planted_order_path_import():
    planted = ast.parse("from bot.core.engine import RuneClawEngine\nimport bot.core.live_executor\n"
                        "from bot.patterns import alerts\nimport ccxt\nfrom . import x\nimport aiohttp\n")
    assert bad_imports("bot.chartreader.reader", planted) == [
        "bot.chartreader.reader imports bot.core.engine",
        "bot.chartreader.reader imports bot.core.live_executor",
        "bot.chartreader.reader imports bot.patterns",
        "bot.chartreader.reader imports ccxt",
        "relative import in bot.chartreader.reader",
        "bot.chartreader.reader imports aiohttp",
    ]


def _loaded(extra: str = "") -> list:
    code = (extra + "import importlib, json, sys\n"
            f"[importlib.import_module(m) for m in {list(MODULES)!r}]\n"
            f"never = {list(NEVER)!r}\n"
            "print(json.dumps(sorted(m for m in sys.modules if m == 'bot' or m.startswith('bot.')\n"
            "                        or m.split('.')[0] in never)))\n")
    done = subprocess.run([sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_a_fresh_interpreter_loads_exactly_the_pinned_modules_and_no_order_path():
    assert set(_loaded()) == LOADS


def test_the_fresh_interpreter_reading_sees_a_planted_load():
    assert "bot.utils.day_stamp" in _loaded("import bot.utils.day_stamp\n")


@pytest.mark.parametrize("module", MODULES)
def test_a_module_places_nothing_and_writes_nothing(module):
    tree = _tree(module)
    assert calls(tree, ORDER_CALLS) == []
    assert calls(tree, WRITE_CALLS) == []


def test_the_call_scan_catches_a_planted_order_and_a_planted_write():
    planted = ast.parse("async def f(self, ex, p):\n"
                        "    await ex.create_order('BTC/USDT', 'market', 'buy', 1)\n"
                        "    self.engine.confirm_trade(1)\n"
                        "    p.write_bytes(b'x')\n"
                        "    Image.open(buf)\n"
                        "    open('x', 'wb')\n")
    assert sorted(calls(planted, ORDER_CALLS)) == ["confirm_trade", "create_order"]
    assert sorted(calls(planted, WRITE_CALLS)) == ["open", "write_bytes"]


def test_the_telegram_mixin_asks_the_handler_for_four_things_and_nothing_else():
    assert self_reaches(_tree("bot.skills.chartreader_commands")) == []


def test_the_self_scan_catches_a_planted_reach_for_the_engine():
    planted = ast.parse("class X:\n    async def f(self, update):\n"
                        "        await self._send(update, 'x')\n"
                        "        self.engine.pending_ideas.clear()\n"
                        "        self.users.register('1')\n")
    assert self_reaches(planted) == ["engine", "users"]


def test_the_gateway_route_never_reads_the_app_that_holds_the_engine():
    assert app_reads(_tree("bot.chartreader.gateway")) == []


def test_the_app_scan_catches_a_planted_read():
    planted = ast.parse("async def handle(request):\n    engine = request.app['engine']\n")
    assert app_reads(planted) == ["app"]


def test_the_only_environment_variables_named_are_the_features_own():
    named: set = set()
    for module in MODULES:
        named |= env_names(_tree(module))
    assert named == ALLOWED_ENV


def test_the_env_scan_catches_a_planted_live_flag():
    planted = ast.parse('"""LIVE_ADMIN_ONLY in a docstring is prose."""\nimport os\n'
                        "x = os.environ.get('AUTO_CONFIRM_LIVE_ENABLED')\n")
    assert env_names(planted) == {"AUTO_CONFIRM_LIVE_ENABLED"}
