"""The 90m view reads public candles and a stats file. It cannot trade, and it
does not touch live arming.

Regular users get the signal and the read-only view. Live trading stays with
the admin allow-list through the existing ``/v21open`` and ``/v21trade``
doors, which this view does not change. Five rules hold the line, each
scanned over syntax trees (an AST has no comments, so prose that names a
forbidden thing cannot trip a scan) and each with a planted violation that
the scan must catch, so a scan that silently finds nothing cannot pass for
one that works:

* what the view's modules import: the standard library, the package, and a
  short list of helpers named below, each with its reason;
* what they import transitively: never the engine, the executor, the
  credential store, the risk gate, the mainnet guard, the config that holds
  the live flags, the exchange library, or the v2.1 order doors. One helper
  is a named boundary: the shared closed-candle read
  (``bot.backtest.data_loader``) builds exchange clients in functions the
  view never calls, and asks ``bot.config`` whether to drop a forming candle.
  Its reach is measured at run time instead: one reading through a
  candles-only stub, in a fresh interpreter, loads exactly the modules
  pinned in :data:`A_READING_LOADS` and no other one on the list;
* what they call: no method that places, changes or cancels an order, moves
  money or signs;
* which environment variables they name: the view's own flag and the state
  directory, nothing else; never a live flag, a door's flag or a key;
* the other way round: the ``/v21open`` and ``/v21trade`` doors and the 4h
  package do not import the view.

A fresh interpreter checks the first two by importing the view and listing
``sys.modules``: the runtime truth, not a reading of source.

``tests/test_v21_90m_feed.py`` drives the last half: the exchange stub the
feed is handed refuses every method except the candle read.
"""
from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PACKAGE = REPO / "bot" / "core" / "v21_90m"
PACKAGE_NAME = "bot.core.v21_90m"

#: Every module the view adds, the package's own and the ones outside it: the
#: card kit and the card, and the Telegram reply. (The handler method that
#: decides who sees the view lives in ``scan_commands`` and is checked by
#: ``tests/test_v21_90m_telegram.py``.)
VIEW_MODULES = (
    "bot.core.v21_90m",
    "bot.formatters.rc_card_kit",
    "bot.formatters.v21_strategy_card",
    "bot.skills.v21_90m_reply",
)

#: The only modules outside the package and the standard library it may import.
ALLOWED_OUTSIDE = {
    "bot.core.v21": "the package the helpers below live in; its __init__ imports nothing",
    "bot.core.v21.bars": "the candle type, its parsing and the UTC bucket arithmetic",
    "bot.core.v21.indicators": "Wilder ATR, the UT Bot trail and the EMA, held to the live code",
    "bot.core.v21.recipe": "the 18 pairs, the 15m check and the two sides: one list, not two",
    "bot.core.v21.feed": "read_series, the keyless closed-candle read with its catch-up, and the "
                         "loop's timing (the 4h feed's own, so one read, not two)",
    "bot.utils.json_store": "read_json_store, the three-state read of the stats file",
    "bot.utils.paths": "state_path, where the stats file lives",
}

#: Helpers whose imports the static walk does not follow, each with why. Their
#: reach is measured by running a reading (:data:`A_READING_LOADS`).
BOUNDARY = {
    "bot.backtest.data_loader": "fetch_closed_ohlcv, the paged closed-candle read every feed "
                                "uses; its other functions build ccxt clients the view never "
                                "asks for, and the forming-candle check reads bot.config",
}

#: The order-path modules one reading loads, exactly: the forming-candle check
#: of the shared read asks ``CONFIG.analyzer`` (an analyzer setting, not a
#: live flag), and importing the config loads its secrets vault. Nothing in
#: either is called by the view. Pinned both ways: a new one fails, and one
#: that stops loading must come off this list.
A_READING_LOADS = frozenset({"bot.config", "bot.core.secrets_vault"})

#: Never reachable from the view, directly or through anything it imports.
ORDER_PATH = (
    "bot.core.engine",
    "bot.core.live_executor",
    "bot.core.exchange_credentials",
    "bot.core.secrets_vault",
    "bot.core.venues",
    "bot.core.v21_open",
    "bot.core.v21_receipts",
    "bot.core.v21_trade",
    "bot.risk",
    "bot.claw_guard",
    "bot.config",
    "bot.web.mainnet_guard",
    "bot.skills.v21_open_commands",
    "bot.skills.v21_trade_commands",
    "ccxt",
    "web3",
    "eth_account",
)

#: The doors and the 4h package: none of them may reach the view.
DOORS = (
    "bot.skills.v21_open_commands",
    "bot.skills.v21_trade_commands",
    "bot.core.v21_open",
    "bot.core.v21_receipts",
    "bot.core.v21_trade",
    "bot.core.v21",
)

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

#: The only environment variables the view names.
ALLOWED_ENV = frozenset({"V21_90M_VIEW_ENABLED", "RUNECLAW_STATE_DIR"})
#: An upper-case name with an underscore: the shape of an environment variable.
ENV_SHAPE = re.compile(r"^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+$")


# --- module plumbing --------------------------------------------------------


def module_path(name: str) -> Path | None:
    base = REPO / Path(*name.split("."))
    if base.with_suffix(".py").is_file():
        return base.with_suffix(".py")
    if (base / "__init__.py").is_file():
        return base / "__init__.py"
    return None


def module_name(path: Path) -> str:
    parts = path.relative_to(REPO).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def files_of(name: str) -> list[Path]:
    """A module's file, or every file of a package."""
    base = REPO / Path(*name.split("."))
    if base.is_dir():
        return sorted(p for p in base.rglob("*.py") if "__pycache__" not in p.parts)
    path = module_path(name)
    return [path] if path else []


def view_files() -> list[Path]:
    return [p for name in VIEW_MODULES for p in files_of(name)]


def _type_checking_lines(tree: ast.AST) -> set[int]:
    """Lines inside ``if TYPE_CHECKING:`` blocks, which never run."""
    out: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and ast.unparse(node.test) in ("TYPE_CHECKING", "typing.TYPE_CHECKING"):
            for inner in node.body:
                for sub in ast.walk(inner):
                    if hasattr(sub, "lineno"):
                        out.add(sub.lineno)
    return out


def imported_modules(source: str, module: str, *, is_package: bool = False) -> set[str]:
    """Absolute names of everything ``source`` imports, at any depth, relative ones resolved.

    ``from a import b`` names ``a`` and, when ``a.b`` is a module, ``a.b``.
    """
    package = module if is_package else module.rsplit(".", 1)[0]
    tree = ast.parse(source)
    skip = _type_checking_lines(tree)
    out: set[str] = set()
    for node in ast.walk(tree):
        if getattr(node, "lineno", None) in skip:
            continue
        if isinstance(node, ast.Import):
            out.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package.split(".")
                base = base[: len(base) - (node.level - 1)]
                stem = ".".join([*base, node.module] if node.module else base)
            else:
                stem = node.module or ""
            out.add(stem)
            for alias in node.names:
                if module_path(f"{stem}.{alias.name}") is not None:
                    out.add(f"{stem}.{alias.name}")
    return out


def _parents(name: str) -> list[str]:
    parts = name.split(".")
    return [".".join(parts[:i]) for i in range(1, len(parts))]


def closure(start: str, stop: frozenset[str] = frozenset()) -> set[str]:
    """Every repository module ``start`` imports, transitively, its packages included.

    Modules outside the repository (the standard library, third parties) are
    in the result by name and not followed; nor are the modules in ``stop``.
    """
    seen: set[str] = set()
    todo = [start, *_parents(start)]
    for path in files_of(start):
        todo.append(module_name(path))
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        path = module_path(name)
        if path is None or name in stop:
            continue
        found = imported_modules(path.read_text(encoding="utf-8"), name,
                                 is_package=path.name == "__init__.py")
        for dep in found:
            todo.extend([dep, *_parents(dep)])
    return seen


def reaches(names: set[str], forbidden: str) -> bool:
    return any(n == forbidden or n.startswith(forbidden + ".") for n in names)


def foreign_imports(source: str, module: str) -> set[str]:
    """Imports that are not the standard library, the package or an allowed helper."""
    bad = set()
    for name in imported_modules(source, module):
        if name.split(".")[0] in sys.stdlib_module_names:
            continue
        if name == PACKAGE_NAME or name.startswith(PACKAGE_NAME + "."):
            continue
        if name in ALLOWED_OUTSIDE:
            continue
        bad.add(name)
    return bad


def order_calls(source: str) -> set[str]:
    """Names in ``source`` that place an order, move money or sign."""
    found = set()
    for node in ast.walk(ast.parse(source)):
        name = None
        if isinstance(node, ast.Attribute):
            name = node.attr
        elif isinstance(node, ast.Name):
            name = node.id
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            name = node.name
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            name = node.value            # getattr(exchange, "create_order")
        if name is None:
            continue
        lowered = name.lower()
        if lowered in ORDER_CALLS or lowered.startswith(("private_", "privatemix", "privatepost")):
            found.add(name)
    return found


def env_names(source: str) -> set[str]:
    """Every string constant in ``source`` shaped like an environment variable."""
    return {
        node.value for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and ENV_SHAPE.match(node.value)
    }


def environ_readers(source: str) -> int:
    """How many times ``source`` reaches the process environment directly."""
    count = 0
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Attribute) and node.attr in ("environ", "getenv", "environb"):
            count += 1
        elif isinstance(node, ast.Name) and node.id in ("environ", "getenv"):
            count += 1
    return count


# --- the view ---------------------------------------------------------------


def test_the_view_exists_and_is_walked():
    names = {p.name for p in files_of(PACKAGE_NAME)}
    assert {"__init__.py", "recipe.py", "bars.py", "signal.py", "snapshot.py"} <= names
    assert all(files_of(name) for name in VIEW_MODULES)


def test_the_package_imports_only_the_standard_library_itself_and_named_helpers():
    for path in files_of(PACKAGE_NAME):
        bad = foreign_imports(path.read_text(encoding="utf-8"), module_name(path))
        assert not bad, f"{path.relative_to(REPO)} imports {sorted(bad)}"


def test_the_allowed_helpers_exist_and_are_not_the_order_path():
    for name in ALLOWED_OUTSIDE:
        assert module_path(name) is not None, name
        assert not any(reaches({name}, door) for door in ORDER_PATH), name
    # Allowing the 4h package by name lets in only what its __init__ runs: nothing.
    init = module_path("bot.core.v21")
    assert init is not None
    assert imported_modules(init.read_text(encoding="utf-8"), "bot.core.v21", is_package=True) == set()


def test_the_order_path_list_names_real_modules():
    """A typo in the list would be a rule that forbids nothing."""
    local = [name for name in ORDER_PATH if name.startswith("bot.")]
    assert all(files_of(name) for name in local), [n for n in local if not files_of(n)]


def test_nothing_the_view_imports_reaches_the_order_path():
    for name in VIEW_MODULES:
        reached = closure(name, stop=frozenset(BOUNDARY))
        hit = sorted(door for door in ORDER_PATH if reaches(reached, door))
        assert not hit, f"{name} reaches {hit}"


def test_the_signal_core_reaches_nothing_even_through_the_boundary():
    """Everything but the feed: no boundary, every import followed. (The
    package's own name stands for all its modules, the feed among them; its
    ``__init__`` imports nothing.)"""
    init = module_path(PACKAGE_NAME)
    assert init is not None
    assert imported_modules(init.read_text(encoding="utf-8"), PACKAGE_NAME, is_package=True) == set()
    for path in files_of(PACKAGE_NAME):
        name = module_name(path)
        if name in (PACKAGE_NAME, f"{PACKAGE_NAME}.feed"):
            continue
        hit = sorted(door for door in ORDER_PATH if reaches(closure(name), door))
        assert not hit, f"{name} reaches {hit}"


def test_the_boundary_is_only_reached_through_the_feed():
    for path in files_of(PACKAGE_NAME):
        name = module_name(path)
        if name in (PACKAGE_NAME, f"{PACKAGE_NAME}.feed"):
            continue
        reached = closure(name, stop=frozenset(BOUNDARY))
        assert not any(reaches(reached, b) for b in BOUNDARY), name


def test_a_reading_loads_only_the_pinned_modules_of_the_order_path(tmp_path):
    """The runtime truth for the boundary: drive one reading of all 18 pairs
    through a candles-only stub in a fresh interpreter, then list what loaded."""
    missing = str(tmp_path / "none.json")
    script = (
        "import asyncio, json, sys\n"
        "from pathlib import Path\n"
        "from tests.test_v21_90m_feed import CandleOnlyExchange, getter, NOW\n"
        "from bot.core.v21_90m import feed\n"
        "async def go():\n"
        "    return await feed.refresh_feed90(feed.Feed90State(), getter(CandleOnlyExchange(NOW)),\n"
        f"                                     now_ms=NOW, stats_path=Path({missing!r}))\n"
        "snap = asyncio.run(go())\n"
        "print(json.dumps({'read': snap['counts']['read'], 'modules': sorted(sys.modules)}))\n"
    )
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(REPO), "PYTHONDONTWRITEBYTECODE": "1",
           "HOME": str(tmp_path)}
    out = subprocess.run([sys.executable, "-c", script], cwd=REPO, env=env,
                         capture_output=True, text=True, timeout=300, check=True)
    result = json.loads(out.stdout.strip().splitlines()[-1])
    assert result["read"] == 18
    loaded = set(result["modules"])
    hit = {door for door in ORDER_PATH if reaches(loaded, door)}
    assert hit == A_READING_LOADS, sorted(hit)


def test_a_fresh_interpreter_loads_none_of_the_order_path():
    """The runtime truth: import every view module and list what loaded."""
    modules = sorted({module_name(p) for p in view_files()})
    script = (
        "import importlib, json, sys\n"
        f"for name in {modules!r}:\n"
        "    importlib.import_module(name)\n"
        "print(json.dumps(sorted(sys.modules)))\n"
    )
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(REPO), "PYTHONDONTWRITEBYTECODE": "1"}
    out = subprocess.run([sys.executable, "-c", script], cwd=REPO, env=env,
                         capture_output=True, text=True, timeout=120, check=True)
    loaded = set(json.loads(out.stdout))
    assert PACKAGE_NAME in loaded
    hit = sorted(door for door in ORDER_PATH if reaches(loaded, door))
    assert not hit, f"importing the view loaded {hit}"


def test_the_view_calls_nothing_that_places_an_order_moves_money_or_signs():
    for path in view_files():
        found = order_calls(path.read_text(encoding="utf-8"))
        assert not found, f"{path.relative_to(REPO)} names {sorted(found)}"


def test_the_view_names_no_environment_variable_but_its_own_flag_and_the_state_dir():
    for path in view_files():
        names = env_names(path.read_text(encoding="utf-8"))
        assert names <= ALLOWED_ENV, f"{path.relative_to(REPO)} names {sorted(names - ALLOWED_ENV)}"


def test_only_the_flag_and_the_stats_reader_touch_the_environment():
    readers = {
        path.relative_to(REPO).as_posix() for path in view_files()
        if environ_readers(path.read_text(encoding="utf-8"))
    }
    assert readers <= {"bot/core/v21_90m/flag.py", "bot/core/v21_90m/stats.py"}, readers


def test_the_doors_and_the_4h_package_do_not_reach_the_view():
    for door in DOORS:
        reached = closure(door)
        assert not reaches(reached, PACKAGE_NAME), f"{door} reaches the 90m view"
        for name in VIEW_MODULES:
            assert not reaches(reached, name), f"{door} reaches {name}"


# --- planted violations: each scan must catch what it exists to catch -------


def test_the_import_check_finds_a_planted_order_path_import():
    planted = (
        "from decimal import Decimal\n"
        "from . import recipe\n"
        "from bot.core.v21.bars import Candle\n"
        "from bot.core.live_executor import LiveExecutor\n"
        "from bot.core import exchange_credentials\n"
        "import ccxt.async_support as ccxt\n"
        "from ...engine import RuneClawEngine\n"
        "def later():\n"
        "    from bot.config import CONFIG\n"
        "    return CONFIG\n"
    )
    assert foreign_imports(planted, "bot.core.v21_90m.feed") == {
        "bot.core.live_executor", "bot.core", "bot.core.exchange_credentials",
        "ccxt.async_support", "bot.engine", "bot.config"}
    clean = "import asyncio\nfrom . import recipe\nfrom .signal import read_check\n"
    assert foreign_imports(clean, "bot.core.v21_90m.feed") == set()


def test_the_closure_follows_imports_through_a_helper(tmp_path, monkeypatch):
    """A helper that imports the executor carries the executor in with it."""
    pkg = tmp_path / "bot" / "core"
    (pkg / "v21_90m").mkdir(parents=True)
    for init in (tmp_path / "bot", pkg, pkg / "v21_90m"):
        (init / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "v21_90m" / "feed.py").write_text("from bot.core import helper\n", encoding="utf-8")
    (pkg / "helper.py").write_text("def go():\n    import bot.core.live_executor\n", encoding="utf-8")
    (pkg / "live_executor.py").write_text("", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "REPO", tmp_path)
    reached = closure("bot.core.v21_90m")
    assert reaches(reached, "bot.core.live_executor")
    (pkg / "helper.py").write_text("def go():\n    return 1\n", encoding="utf-8")
    assert not reaches(closure("bot.core.v21_90m"), "bot.core.live_executor")


def test_the_closure_skips_type_checking_imports_only():
    source = (
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    from bot.core.engine import RuneClawEngine\n"
        "from bot.core.v21 import recipe\n"
    )
    found = imported_modules(source, "bot.skills.x")
    assert "bot.core.engine" not in found
    assert "bot.core.v21" in found and "bot.core.v21.recipe" in found


def test_the_call_check_finds_a_planted_order_call():
    planted = (
        "async def go(exchange):\n"
        "    await exchange.create_order('BTC/USDT:USDT', 'limit', 'buy', 1, 2)\n"
        "    await exchange.privateMixPostV2MixOrderPlaceOrder({})\n"
        "    fn = getattr(exchange, 'cancel_order')\n"
        "    return fn\n"
    )
    assert order_calls(planted) == {
        "create_order", "privateMixPostV2MixOrderPlaceOrder", "cancel_order"}
    clean = "async def go(exchange):\n    return await exchange.fetch_ohlcv('BTC/USDT:USDT', '15m')\n"
    assert order_calls(clean) == set()


def test_the_env_check_finds_a_planted_live_flag():
    planted = (
        "import os\n"
        "LIVE = os.environ.get('LIVE_ADMIN_ONLY')\n"
        "TRADE = os.getenv('ADMIN_V21_TRADE_LIVE', '')\n"
        "OPEN = 'V21_OPEN_ENABLED'\n"
        "KEY = 'BITGET_API_KEY'\n"
        "OK = 'V21_90M_VIEW_ENABLED'\n"
        "LABEL = 'Shadow paper results'\n"
    )
    assert env_names(planted) - ALLOWED_ENV == {
        "LIVE_ADMIN_ONLY", "ADMIN_V21_TRADE_LIVE", "V21_OPEN_ENABLED", "BITGET_API_KEY"}
    assert environ_readers(planted) == 2
    assert environ_readers("FLAG = 'V21_90M_VIEW_ENABLED'\n") == 0
