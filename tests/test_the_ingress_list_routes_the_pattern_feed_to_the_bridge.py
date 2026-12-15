"""`docs/DEPLOY_COMMANDS.md` lists the tunnel's ingress rules, and every path
the bridge's pattern router serves reaches the bridge through them.

The tunnel had no rule for `/chartpatterns`, so `/chartpatterns/feed` fell
through to the catch-all, the gateway on `:8080`, and the Patterns tab read a
plain-text 404. The deploy doc named the bridge's paths in a sentence, and that
sentence never had `/chartpatterns` in it.

The paths are read from `bot/api/patterns.py` by AST, not typed here, so a new
route on that router needs a rule before this passes. Rules match in order,
first match wins, as cloudflared's do. The catch-all is last.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import List, Optional, Tuple

REPO = Path(__file__).resolve().parents[1]
DOC = REPO / "docs" / "DEPLOY_COMMANDS.md"
ROUTER = REPO / "bot" / "api" / "patterns.py"
BRIDGE = "http://localhost:8000"
GATEWAY = "http://localhost:8080"
CATCH_ALL = "(catch-all)"
HEADER = "# tunnel ingress, first match wins"

Rule = Tuple[str, str]


def ingress_rules(text: str) -> List[Rule]:
    """The rules in the doc's ingress block, in order."""
    blocks = re.findall(r"```text\n(.*?)```", text, re.S)
    mine = [b for b in blocks if b.lstrip().startswith(HEADER)]
    assert len(mine) == 1, f"one ingress block starting {HEADER!r}, found {len(mine)}"
    rules = []
    for line in mine[0].splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = re.fullmatch(r"(\S+)\s+->\s+(\S+)", line)
        assert m, f"not a rule: {line!r}"
        rules.append((m.group(1), m.group(2)))
    return rules


def first_match(rules: List[Rule], path: str) -> Optional[str]:
    for pattern, service in rules:
        if pattern == CATCH_ALL or re.match(pattern, path):
            return service
    return None


def router_paths() -> List[str]:
    """Every path a decorator on the pattern router registers."""
    tree = ast.parse(ROUTER.read_text(encoding="utf-8"))
    out = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            if (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)
                    and isinstance(dec.func.value, ast.Name) and dec.func.value.id == "patterns_router"
                    and dec.args and isinstance(dec.args[0], ast.Constant)):
                out.append(dec.args[0].value)
    return out


def test_the_router_registers_the_paths_this_test_is_about():
    assert sorted(router_paths()) == ["/chartpatterns/feed", "/chartpatterns/scoreboard"]


def test_the_catch_all_is_last_and_is_the_gateway():
    rules = ingress_rules(DOC.read_text(encoding="utf-8"))
    assert [p for p, _ in rules].count(CATCH_ALL) == 1
    assert rules[-1] == (CATCH_ALL, GATEWAY)


def test_every_pattern_route_reaches_the_bridge_through_the_listed_rules():
    rules = ingress_rules(DOC.read_text(encoding="utf-8"))
    for path in router_paths():
        assert first_match(rules, path) == BRIDGE, path
    assert ("^/chartpatterns", BRIDGE) in rules


def test_the_list_without_the_rule_sends_the_feed_to_the_gateway():
    """The plant: the outage's own shape is caught, and for its reason."""
    rules = ingress_rules(DOC.read_text(encoding="utf-8"))
    without = [r for r in rules if r[0] != "^/chartpatterns"]
    assert len(without) == len(rules) - 1
    assert first_match(without, "/chartpatterns/feed") == GATEWAY
    # And a rule placed below the catch-all is never reached.
    below = without + [("^/chartpatterns", BRIDGE)]
    assert first_match(below, "/chartpatterns/feed") == GATEWAY


def test_the_older_bridge_paths_the_doc_named_still_reach_the_bridge():
    rules = ingress_rules(DOC.read_text(encoding="utf-8"))
    for path in ("/insight/x", "/patterns/x", "/lab/meta", "/health"):
        assert first_match(rules, path) == BRIDGE, path
    assert first_match(rules, "/gateway/health") == GATEWAY
