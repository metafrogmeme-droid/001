"""Every order this path opens exposure with is preceded by the kill switch.

The flow tests drive the switch: thrown between the OK and the order nothing
is sent, thrown while an entry rests the entry comes off the venue. Those
tests cover the one entry there is. What they cannot cover is the next one: a
second function that builds an entry and sends it without asking. That is
what the two ``guard_lint`` rules here are for, and why this file drives the
rules against changed copies of the package instead of reading their regexes.

Only opening is gated. A stop, a take-profit and a close reduce or protect a
position, and they must keep working while the switch is on: a kill switch
that stops a stop from being placed is worse than no switch. So the functions
that send those orders are named here, and none of them asks.
"""
from __future__ import annotations

import ast
import importlib.util
import shutil
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
PACKAGE = "bot/core/v21_trade"

ENTRY_RULE = "v21-entry-kill"
SOURCE_RULE = "v21-entry-kill-source"

#: Every function in the package that sends an order to the venue, and what it sends.
#: Two-way: a new sender fails until it is listed, and a listed one that is gone fails.
SENDERS = {
    "flow.py": {
        "open_position": "the entry (opens exposure: asks the switch first)",
        "_place_stop": "the stop (protects)",
        "_place_take_profit": "the take-profit (reduces)",
        "_flatten": "a market close when no stop could be placed (reduces)",
        "close_position": "a market close (reduces)",
    },
}
OPENING = {"open_position"}


def _guard_lint(repo: Path):
    """``scripts/guard_lint.py``, looking at ``repo``."""
    spec = importlib.util.spec_from_file_location("_guard_lint_v21", REPO / "scripts/guard_lint.py")
    module = importlib.util.module_from_spec(spec)
    # Registered before exec: @dataclass resolves the defining class through sys.modules.
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)
    module.REPO = repo
    return module


def _check(repo: Path, name: str) -> tuple[list[str], int]:
    lint = _guard_lint(repo)
    rule = next((r for r in lint.RULES if r.name == name), None)
    assert rule is not None, f"the {name} rule is gone from scripts/guard_lint.py"
    violations, sites, discovered = lint.check_rule(rule)
    assert discovered >= rule.min_sites, f"{name} looks at nothing any more"
    return violations, sites


@pytest.fixture
def copy(tmp_path) -> Path:
    """A copy of the package the rules can be run against after a change."""
    shutil.copytree(REPO / PACKAGE, tmp_path / PACKAGE,
                    ignore=shutil.ignore_patterns("__pycache__"))
    return tmp_path


def _change(repo: Path, name: str, old: str, new: str) -> None:
    path = repo / PACKAGE / name
    text = path.read_text(encoding="utf-8")
    assert text.count(old) == 1, f"the anchor matches {text.count(old)} times in {name}"
    path.write_text(text.replace(old, new), encoding="utf-8")


# --- the rules pass on this tree, and each one bites --------------------------------------


@pytest.mark.parametrize("name", [ENTRY_RULE, SOURCE_RULE])
def test_the_rule_passes_on_this_tree_and_looks_at_something(name):
    violations, sites = _check(REPO, name)
    assert violations == []
    assert sites >= 1


def test_an_unchanged_copy_passes_so_a_failure_below_is_the_change(copy):
    assert _check(copy, ENTRY_RULE)[0] == []
    assert _check(copy, SOURCE_RULE)[0] == []


def test_taking_the_last_moment_question_out_fails_the_entry_rule(copy):
    _change(copy, "flow.py",
            "    why = refusal()\n"
            "    if why is not None:\n"
            "        return _give_back(admin_id, record, RESULT_BLOCKED, why, clock, path)\n",
            "")
    violations, _ = _check(copy, ENTRY_RULE)
    assert len(violations) == 1
    assert "open_position" in violations[0]


def test_a_second_entry_that_does_not_ask_fails_the_entry_rule(copy):
    path = copy / PACKAGE / "flow.py"
    path.write_text(path.read_text(encoding="utf-8") + (
        "\n\ndef reopen(venue, record, spec, price, size):\n"
        "    entry = build_entry_order(spec=spec, side=record['side'], price=price, size=size,\n"
        "                              client_oid=_oid(record, KIND_ENTRY, 1))\n"
        "    venue.place(entry)\n"), encoding="utf-8")
    violations, _ = _check(copy, ENTRY_RULE)
    assert len(violations) == 1
    assert "reopen" in violations[0]


def test_a_second_entry_that_asks_passes_the_entry_rule(copy):
    """The other arm: the rule is about asking, not about there being one entry."""
    path = copy / PACKAGE / "flow.py"
    path.write_text(path.read_text(encoding="utf-8") + (
        "\n\ndef reopen(venue, record, spec, price, size, refusal):\n"
        "    entry = build_entry_order(spec=spec, side=record['side'], price=price, size=size,\n"
        "                              client_oid=_oid(record, KIND_ENTRY, 1))\n"
        "    if refusal() is None:\n"
        "        venue.place(entry)\n"), encoding="utf-8")
    assert _check(copy, ENTRY_RULE)[0] == []


def test_a_comment_that_quotes_the_question_does_not_satisfy_the_entry_rule(copy):
    _change(copy, "flow.py",
            "    why = refusal()\n"
            "    if why is not None:\n"
            "        return _give_back(admin_id, record, RESULT_BLOCKED, why, clock, path)\n",
            "    # why = refusal()\n")
    assert len(_check(copy, ENTRY_RULE)[0]) == 1


@pytest.mark.parametrize("handed", [
    "refusal=lambda: None,",
    "refusal=lambda: _venue_refusal(desk, ticket.mode),",
    "refusal=lambda: kill.engaged(desk.deps.kill_path) or None,",
])
def test_handing_the_flow_another_question_fails_the_source_rule(copy, handed):
    _change(copy, "desk.py", "refusal=lambda: _opening_refusal(desk, ticket.mode),", handed)
    violations, _ = _check(copy, SOURCE_RULE)
    assert violations != []
    assert all("desk.py" in line for line in violations)


def test_a_second_caller_of_the_entry_that_hands_in_nothing_fails_the_source_rule(copy):
    path = copy / PACKAGE / "keeper.py"
    path.write_text(path.read_text(encoding="utf-8") + (
        "\n\ndef retry(venue, admin, record, clock):\n"
        "    return flow.open_position(venue, admin, record, refusal=lambda: None, clock=clock)\n"),
        encoding="utf-8")
    violations, _ = _check(copy, SOURCE_RULE)
    assert len(violations) == 1
    assert "retry" in violations[0]


# --- what the rules cannot see: who sends, and where the question sits ---------------------


def _functions(name: str) -> dict[str, ast.FunctionDef]:
    tree = ast.parse((REPO / PACKAGE / name).read_text(encoding="utf-8"))
    return {node.name: node for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}


def _calls(node: ast.AST, attr: str) -> list[ast.Call]:
    return [call for call in ast.walk(node)
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
            and call.func.attr == attr]


def _senders() -> dict[str, set[str]]:
    """Per file of the package, the outermost functions that call ``.place(...)``."""
    found: dict[str, set[str]] = {}
    for path in sorted((REPO / PACKAGE).glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = {node.name for node in tree.body
                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                 and _calls(node, "place")}
        for cls in (node for node in tree.body if isinstance(node, ast.ClassDef)):
            names |= {f"{cls.name}.{node.name}" for node in cls.body
                      if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                      and _calls(node, "place")}
        if names:
            found[path.name] = names
    return found


def test_the_functions_that_send_an_order_are_exactly_the_ones_named_here():
    assert _senders() == {name: set(senders) for name, senders in SENDERS.items()}


def test_nothing_outside_the_package_sends_an_order_through_its_venue():
    """The doors ask the desk. None of them holds a venue or calls the flow."""
    for rel in ("bot/skills/v21_trade_commands.py", "bot/skills/alerts_monitor.py",
                "bot/web/user_gateway.py"):
        tree = ast.parse((REPO / rel).read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith(
                    "bot.core.v21_trade"):
                imported |= {(node.module, alias.name) for alias in node.names}
            if isinstance(node, ast.Import):
                imported |= {(alias.name, "") for alias in node.names
                             if alias.name.startswith("bot.core.v21_trade")}
        reached = {name for module, name in imported} | {
            module.rsplit(".", 1)[-1] for module, _ in imported}
        assert not reached & {"flow", "venue", "paper", "orders", "book"}, (rel, sorted(reached))


def test_the_question_is_asked_after_the_last_venue_read_and_before_the_entry_is_sent():
    """Function-granular rules pass with the question anywhere. This pins where it is.

    Between asking and sending there is one statement, the book write. A
    venue read there is a network round trip in which the switch can be
    thrown unseen.
    """
    body = _functions("flow.py")["open_position"]
    asked = [call for call in ast.walk(body)
             if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
             and call.func.id == "refusal"]
    sent = _calls(body, "place")
    assert len(asked) == 1 and len(sent) == 1
    ask_line, send_line = asked[0].lineno, sent[0].lineno
    assert ask_line < send_line
    venue_calls = [call for call in ast.walk(body)
                   if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                   and isinstance(call.func.value, ast.Name) and call.func.value.id == "venue"]
    between = [call.func.attr for call in venue_calls if ask_line < call.lineno < send_line]
    assert between == []
    before = [call.func.attr for call in venue_calls if call.lineno < ask_line]
    assert {"spec", "ticker"} <= set(before)
    # preflight reads the account too, and it runs before the question as well.
    preflight = [call for call in ast.walk(body)
                 if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                 and call.func.id == "preflight"]
    assert len(preflight) == 1 and preflight[0].lineno < ask_line


def test_a_resting_entry_keeps_being_asked_about():
    """The wait loop asks on every poll, which is how a kill takes a resting entry off."""
    waits = _functions("flow.py")["_await_final"]
    loop = next(node for node in ast.walk(waits) if isinstance(node, ast.While))
    asked = [call for call in ast.walk(loop)
             if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
             and call.func.id == "refusal"]
    assert len(asked) == 1


@pytest.mark.parametrize("name", sorted(set(SENDERS["flow.py"]) - OPENING))
def test_what_protects_or_reduces_a_position_never_asks_the_switch(name):
    """Gating these is the plausible fix that would leave a position without its stop."""
    body = _functions("flow.py")[name]
    mentioned = [node for node in ast.walk(body)
                 if (isinstance(node, ast.Name) and node.id == "refusal")
                 or (isinstance(node, ast.Attribute) and node.attr == "opening_refusal")
                 or (isinstance(node, ast.arg) and node.arg == "refusal")]
    assert mentioned == []


def test_the_keepers_pass_never_opens():
    """reconcile places stops and closes. It builds no entry and takes no question."""
    flow = _functions("flow.py")
    for name in ("reconcile", "_resolve_entry", "_keep_open"):
        built = [call for call in ast.walk(flow[name])
                 if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                 and call.func.id in ("build_entry_order", "open_position")]
        assert built == [], name
