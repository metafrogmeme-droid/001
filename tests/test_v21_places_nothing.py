"""The v2.1 package reads public candles and returns facts. It cannot trade.

This PR is signals and alerts only. Two shapes a test cannot reach by driving
behaviour are scanned here, over the package's own syntax tree (an AST has no
comments, so prose that names a forbidden call cannot trip it):

* what the package imports: the standard library, itself, and a short list of
  helpers named below with the reason for each. Not the engine, not the
  executor, not a credential store, not a signer, not the exchange library;
* what it calls: no method that places, changes or cancels an order, moves
  money or signs anything.

``tests/test_v21_feed.py`` drives the other half: the exchange stub the feed
is handed refuses every method except the candle read.
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PACKAGE = REPO / "bot" / "core" / "v21"
PACKAGE_NAME = "bot.core.v21"

#: The only modules outside the package and the standard library it may import.
ALLOWED_OUTSIDE = {
    "bot.backtest.data_loader": "fetch_closed_ohlcv, the paged closed-candle read",
    "bot.utils.market_symbols": "perp_symbol, the venue's name for a recipe symbol",
    "bot.utils.paths": "state_path, where the flip state file lives",
    "bot.utils.json_store": "the locked read-modify-write of that file",
    "bot.formatters.price_text": "fmt_price, the one price formatter",
}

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


def package_files() -> list[Path]:
    return sorted(p for p in PACKAGE.rglob("*.py") if "__pycache__" not in p.parts)


def imported_modules(source: str, module: str) -> set[str]:
    """Absolute names of everything ``source`` imports, relative ones resolved."""
    package = module.rsplit(".", 1)[0]
    out: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            out.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package.split(".")
                base = base[: len(base) - (node.level - 1)]
                stem = ".".join([*base, node.module] if node.module else base)
                if node.module is None:
                    out.update(f"{stem}.{alias.name}" for alias in node.names)
                else:
                    out.add(stem)
            else:
                out.add(node.module or "")
    return out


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


def module_name(path: Path) -> str:
    return ".".join(path.relative_to(REPO).with_suffix("").parts)


def test_the_package_exists_and_is_walked():
    names = {p.name for p in package_files()}
    assert {"__init__.py", "recipe.py", "bars.py", "indicators.py", "signal.py",
            "snapshot.py", "flips.py", "feed.py", "cards.py"} <= names


def test_the_package_imports_only_the_standard_library_itself_and_named_helpers():
    for path in package_files():
        bad = foreign_imports(path.read_text(encoding="utf-8"), module_name(path))
        assert not bad, f"{path.relative_to(REPO)} imports {sorted(bad)}"


def test_the_package_calls_nothing_that_places_an_order_moves_money_or_signs():
    for path in package_files():
        found = order_calls(path.read_text(encoding="utf-8"))
        assert not found, f"{path.relative_to(REPO)} names {sorted(found)}"


def test_the_allowed_helpers_exist_and_are_not_the_order_path():
    for name in ALLOWED_OUTSIDE:
        path = REPO / Path(*name.split(".")).with_suffix(".py")
        assert path.is_file(), name
        assert not any(part in name for part in (
            "engine", "executor", "credential", "signer", "wallet", "web3", "trade")), name


def test_the_import_check_finds_a_planted_order_path_import():
    """Driven, so a checker that silently finds nothing cannot pass for one
    that works."""
    planted = (
        "from decimal import Decimal\n"
        "from . import recipe\n"
        "from .bars import Candle\n"
        "from bot.backtest.data_loader import fetch_closed_ohlcv\n"
        "from bot.core.live_executor import LiveExecutor\n"
        "from bot.core import exchange_credentials\n"
        "import ccxt.async_support as ccxt\n"
        "from ..engine import RuneClawEngine\n"
    )
    assert foreign_imports(planted, "bot.core.v21.feed") == {
        "bot.core.live_executor", "bot.core", "ccxt.async_support", "bot.core.engine"}
    clean = "import asyncio\nfrom . import recipe\nfrom .signal import evaluate_symbol\n"
    assert foreign_imports(clean, "bot.core.v21.feed") == set()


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
