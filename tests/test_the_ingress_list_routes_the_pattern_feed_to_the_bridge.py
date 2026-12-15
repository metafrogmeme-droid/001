"""`docs/DEPLOY_COMMANDS.md` documents the tunnel's bridge rule, and every
path the bridge's pattern router serves is one that rule routes.

The tunnel sends the bridge's paths to `:8000` with one rule per hostname,
`gw.humanoid-traders.com` and `api.humanoid-traders.com`, whose path regex was
`^/(insight|patterns|lab|health)`. `/chartpatterns/feed` did not match it, so
the tunnel's catch-all (`http_status:404`, an empty body) answered, and the
Patterns tab could not load while the bridge served the feed fine. The fix
extends the regex to `^/(insight|patterns|lab|health|chartpatterns)`.

This side reads the pattern router's paths from `bot/api/patterns.py` by AST.
`app/test/the_tunnel_routes_every_bridge_path_the_site_asks.test.js` holds
the other side: every bridge path the website's code asks for.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any, Dict, List

import yaml

REPO = Path(__file__).resolve().parents[1]
DOC = REPO / "docs" / "DEPLOY_COMMANDS.md"
ROUTER = REPO / "bot" / "api" / "patterns.py"
BRIDGE = "http://localhost:8000"
HOSTS = ["api.humanoid-traders.com", "gw.humanoid-traders.com"]
HEADER = "# cloudflared ingress: the bridge rules"
BEFORE = "^/(insight|patterns|lab|health)"


def ingress_rules(text: str) -> List[Dict[str, Any]]:
    """The rules in the doc's one bridge-rules yaml block, in order."""
    blocks = [b for b in re.findall(r"```yaml\n(.*?)```", text, re.S) if b.startswith(HEADER)]
    assert len(blocks) == 1, f"one yaml block starting {HEADER!r}, found {len(blocks)}"
    rules = yaml.safe_load(blocks[0])["ingress"]
    assert isinstance(rules, list) and rules
    return rules


def bridge_regex(text: str) -> str:
    """The one path regex every rule to the bridge carries."""
    paths = {r.get("path") for r in ingress_rules(text) if r.get("service") == BRIDGE}
    assert len(paths) == 1 and None not in paths, paths
    return paths.pop()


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


def _doc() -> str:
    return DOC.read_text(encoding="utf-8")


def test_the_router_registers_the_paths_this_test_is_about():
    assert sorted(router_paths()) == ["/chartpatterns/feed", "/chartpatterns/scoreboard"]


def test_the_bridge_rule_is_on_both_hostnames_and_the_catch_all_is_the_tunnels_404_last():
    rules = ingress_rules(_doc())
    assert sorted(r.get("hostname") for r in rules if r.get("service") == BRIDGE) == HOSTS
    assert rules[-1] == {"service": "http_status:404"}
    assert all("hostname" in r for r in rules[:-1]), "only the catch-all matches every host"


def test_every_pattern_route_is_matched_by_the_documented_bridge_rule():
    regex = re.compile(bridge_regex(_doc()))
    assert [p for p in router_paths() if not regex.match(p)] == []
    for older in ("/insight", "/patterns/BTCUSDT", "/lab/meta", "/health"):
        assert regex.match(older), older
    for not_bridge in ("/gateway/health", "/blackswan", "/api/chartpatterns/feed"):
        assert not regex.match(not_bridge), not_bridge


def test_the_regex_before_the_fix_misses_every_pattern_route():
    """The plant: the outage's own rule, and the fix is that one name."""
    assert bridge_regex(_doc()) == BEFORE[:-1] + "|chartpatterns)"
    before = re.compile(BEFORE)
    assert [p for p in router_paths() if before.match(p)] == []
    assert f"`{BEFORE}`" in _doc(), "the doc names the rule it replaces"
