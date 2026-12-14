"""The paper scoreboard and the card's hit-rate tile, computed from results.json.

Every figure is computed from the forward paper trades the store holds and
carries its n. Zero rows is exactly "no results yet". A group with fewer than
30 filled trades shows its counts and "too few trades to judge", never a
percentage. Until the feed's gate says "passed" the board is labelled
"Paper results · not yet validated" and a card's tile says "Hit rate: pending
paper replay" with no percentage and no n.

The fixtures sit on both sides of the 30-trade boundary, and the hit counts
differ from the trade counts, so a board that printed n as hits (or the
reverse) fails here.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from bot.patterns import scoreboard as sb
from bot.patterns.feed import FORWARD_SINCE_MS

ROOT = Path(__file__).resolve().parents[1]
H4 = 4 * 3600 * 1000


def _trade(i: int, *, pattern="flag", direction="long", outcome="tp1", net_r=1.2) -> dict:
    return {"signal_id": f"s{i}", "pattern": pattern, "direction": direction, "symbol": "BTC/USDT",
            "opened_ts": FORWARD_SINCE_MS + i * H4, "closed_ts": FORWARD_SINCE_MS + (i + 1) * H4,
            "outcome": outcome, "net_r": net_r}


def _mixed(n: int, hits: int, *, pattern="flag", direction="long") -> list:
    """n filled trades of which `hits` reached TP1 or better (net +1.5R each);
    the rest stopped out at -1.0R."""
    return [_trade(i, pattern=pattern, direction=direction,
                   outcome=("tp1" if i < hits else "stop"), net_r=(1.5 if i < hits else -1.0))
            for i in range(n)]


# ── empty and tiny ─────────────────────────────────────────────────────────

def test_zero_rows_is_exactly_no_results_yet():
    board = sb.summarize((), gate_status="pending")
    assert board["state"] == "empty"
    assert sb.summary_line(board) == "Paper scoreboard: no results yet"
    assert sb.EMPTY_TEXT == "no results yet"
    assert board["overall"] is None


def test_one_trade_shows_its_count_and_no_percentage():
    board = sb.summarize([_trade(0)], gate_status="passed")
    o = board["overall"]
    assert (o["n"], o["hits"], o["judged"]) == (1, 1, False)
    assert o["hit_pct"] is None and o["mean_net_r"] is None
    line = sb.summary_line(board)
    assert "n=1" in line and "too few trades to judge" in line
    assert "%" not in line


# ── the 30-trade boundary, both sides ─────────────────────────────────────

def test_twenty_nine_trades_are_too_few_to_judge():
    board = sb.summarize(_mixed(29, 17), gate_status="passed")
    o = board["overall"]
    assert (o["n"], o["hits"], o["judged"]) == (29, 17, False)
    assert o["hit_pct"] is None and o["mean_net_r"] is None
    assert "too few trades to judge" in sb.summary_line(board)


def test_thirty_trades_are_judged_from_the_rows():
    board = sb.summarize(_mixed(30, 17), gate_status="passed")
    o = board["overall"]
    assert (o["n"], o["hits"], o["judged"]) == (30, 17, True)
    assert o["hit_pct"] == round(100 * 17 / 30)             # 57
    assert o["mean_net_r"] == round((17 * 1.5 - 13 * 1.0) / 30, 2)  # 0.42
    line = sb.summary_line(board)
    assert "57%" in line and "n=30" in line and "+0.42R" in line


def test_the_threshold_is_thirty():
    assert sb.MIN_TRADES == 30


# ── what counts ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("outcome,hit", [
    ("tp1", True), ("tp2", True), ("tp3", True), ("stop", False), ("time_stop", False)])
def test_tp1_or_better_is_a_hit(outcome, hit):
    board = sb.summarize([_trade(0, outcome=outcome)], gate_status="pending")
    assert board["overall"]["hits"] == (1 if hit else 0)
    assert board["overall"]["n"] == 1


def test_an_expired_signal_is_not_a_trade_and_not_a_loss():
    """An expired signal never filled. Counting it as a loss is the
    `losses = len(all) - wins` shape; it is reported beside the board."""
    rows = _mixed(30, 15) + [_trade(100 + i, outcome="expired", net_r=0.0) for i in range(5)]
    board = sb.summarize(rows, gate_status="passed")
    assert board["overall"]["n"] == 30
    assert board["overall"]["hit_pct"] == 50
    assert board["expired"] == 5
    assert "5 expired without a fill" in sb.summary_line(board)


def test_only_expired_rows_is_not_an_empty_board_and_not_a_measurement():
    board = sb.summarize([_trade(0, outcome="expired", net_r=0.0)], gate_status="passed")
    assert board["state"] == "ok"
    assert board["overall"]["n"] == 0
    assert board["overall"]["hit_pct"] is None


def test_groups_by_pattern_and_by_direction_each_carry_their_n():
    rows = (_mixed(30, 20, pattern="flag", direction="long")
            + [dict(t, signal_id="w" + t["signal_id"]) for t in _mixed(4, 1, pattern="wedge", direction="short")])
    board = sb.summarize(rows, gate_status="passed")
    flag, wedge = board["by_pattern"]["flag"], board["by_pattern"]["wedge"]
    assert (flag["n"], flag["hits"], flag["hit_pct"]) == (30, 20, 67)
    assert (wedge["n"], wedge["hits"], wedge["hit_pct"], wedge["judged"]) == (4, 1, None, False)
    assert board["by_direction"]["long"]["n"] == 30
    assert board["by_direction"]["short"]["n"] == 4
    assert board["overall"]["n"] == 34
    assert board["overall"]["hits"] == 21


def test_a_figure_is_never_printed_without_its_n():
    rows = _mixed(30, 17) + [dict(t, signal_id="x" + t["signal_id"]) for t in _mixed(3, 1, pattern="range")]
    for row in sb.board_rows(sb.summarize(rows, gate_status="passed")):
        text = " ".join(str(v) for v in row.values())
        if "%" in text or "R" in text.replace("TRADES", ""):
            assert re.search(r"n=\d+", text), row


# ── the label until the gate passes ────────────────────────────────────────

@pytest.mark.parametrize("status,label", [
    ("pending", "Paper results · not yet validated"),
    ("failed", "Paper results · not yet validated"),
    ("passed", None),
])
def test_the_board_is_labelled_until_the_gate_passes(status, label):
    board = sb.summarize(_mixed(30, 17), gate_status=status)
    assert board["label"] == label
    assert board["validated"] is (status == "passed")


# ── the card's tile ────────────────────────────────────────────────────────

def test_the_tile_is_pending_until_the_gate_passes_however_many_trades():
    tile = sb.hit_rate_tile("flag", _mixed(40, 30), gate_status="pending", results_state="ok")
    assert tile["state"] == "pending"
    assert tile["text"] == "Hit rate: pending paper replay"
    assert not re.search(r"\d", tile["text"])


def test_the_tile_is_measured_once_the_gate_passed_and_thirty_trades_exist():
    tile = sb.hit_rate_tile("flag", _mixed(30, 17), gate_status="passed", results_state="ok")
    assert tile["state"] == "measured"
    assert tile["text"] == "57% · n=30 paper trades"
    assert (tile["pct"], tile["n"]) == (57, 30)


def test_the_tile_counts_only_its_own_pattern():
    rows = _mixed(30, 17, pattern="flag") + [dict(t, signal_id="w" + t["signal_id"])
                                             for t in _mixed(30, 3, pattern="wedge")]
    assert sb.hit_rate_tile("wedge", rows, gate_status="passed", results_state="ok")["text"] \
        == "10% · n=30 paper trades"


def test_twenty_nine_trades_do_not_make_a_percentage_on_the_tile():
    tile = sb.hit_rate_tile("flag", _mixed(29, 17), gate_status="passed", results_state="ok")
    assert tile["state"] == "too_few"
    assert "%" not in tile["text"]
    assert tile["text"] == "Hit rate: too few trades to judge · n=29 paper trades"


def test_a_failed_gate_is_not_called_pending():
    tile = sb.hit_rate_tile("flag", _mixed(30, 17), gate_status="failed", results_state="ok")
    assert tile["state"] == "failed"
    assert "pending" not in tile["text"] and "%" not in tile["text"]


@pytest.mark.parametrize("state,text", [
    ("absent", "Hit rate: no results yet"),
    ("invalid", "Hit rate: paper results unavailable"),
])
def test_unread_results_are_said_not_zeroed(state, text):
    tile = sb.hit_rate_tile("flag", (), gate_status="passed", results_state=state)
    assert tile["text"] == text
    assert "0%" not in tile["text"]


def test_no_tile_ever_reads_zero_percent_for_nothing():
    for status in ("pending", "passed", "failed"):
        for state in ("ok", "absent", "invalid"):
            tile = sb.hit_rate_tile("flag", (), gate_status=status, results_state=state)
            assert "0%" not in tile["text"], (status, state)


# ── no number is written into the scoreboard's code ────────────────────────

ALLOWED_LITERALS = {0, 1, 2, 100}


def _numeric_literals(path: Path) -> list:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "MIN_TRADES" for t in node.targets):
            continue
        if isinstance(node, ast.Constant) and type(node.value) in (int, float) \
                and node.value not in ALLOWED_LITERALS:
            found.append((node.value, node.lineno))
    # The one allowed assignment: MIN_TRADES = 30, read once.
    return [f for f in found if not (f[0] == 30 and _is_min_trades_line(tree, f[1]))]


def _is_min_trades_line(tree: ast.AST, line: int) -> bool:
    return any(isinstance(n, ast.Assign) and n.lineno == line
               and any(isinstance(t, ast.Name) and t.id == "MIN_TRADES" for t in n.targets)
               for n in ast.walk(tree))


def test_the_scoreboard_code_holds_no_hard_coded_result():
    """A percentage, a mean or a count written into the code path would be an
    invented number. Only 0, 1, 2 (rounding), 100 (a percentage) and the
    threshold are allowed."""
    assert _numeric_literals(ROOT / "bot" / "patterns" / "scoreboard.py") == []


def test_the_literal_scan_catches_a_planted_result(tmp_path):
    planted = tmp_path / "scoreboard.py"
    planted.write_text("MIN_TRADES = 30\n\ndef hit_pct(rows):\n    return 57\n", encoding="utf-8")
    assert _numeric_literals(planted) == [(57, 4)]
