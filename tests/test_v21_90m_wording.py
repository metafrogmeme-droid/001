"""Every word the 90m view adds, on Telegram, on its card and on the website.

The scope is one list (``PY_FILES``, ``PY_FUNCTIONS``, ``JS_FILES``,
``CSS_FILES``, the dashboard's panel block): every module, function and
template this view added. In each, every string a person could be shown is
collected (docstrings and comments are not shown and are left out) and held
to the brief's wording rules:

* no "safe", no "scam", no AI label;
* a check is worded only as "Allowed: within your limits", "Needs your OK:
  <reason>" or "Blocked by your rule: <reason>";
* no token is named and no price is quoted: a pair's name comes from the
  reading, never from the copy;
* no stat-looking figure: profit factor, return, drawdown, hit rate and trade
  counts come only from the stats file, so none is written down here, and no
  figure from the measured fixture appears anywhere outside ``tests/fixtures``;
* every reply and every card carries "Shadow paper results · not financial
  advice".

The website's own model is also scanned in Node (``app/test/v21_90m_view.test.js``).
"""
from __future__ import annotations

import ast
import json
import re
from pathlib import Path

from bot.core.v21 import recipe as v21_recipe
from bot.core.v21_90m import cards
from bot.core.v21_90m.stats import read_record
from tests.source_scan import js_code_only

REPO = Path(__file__).resolve().parent.parent

PY_FILES = sorted(str(p.relative_to(REPO)) for p in (REPO / "bot" / "core" / "v21_90m").glob("*.py")) + [
    "bot/formatters/rc_card_kit.py",
    "bot/formatters/v21_strategy_card.py",
    "bot/skills/v21_90m_reply.py",
]
#: The view's code inside files it shares with the rest of the bot.
PY_FUNCTIONS = {
    "bot/skills/scan_commands.py": ("_v21_ninety_reply",),
    "bot/utils/website_sync.py": ("sync_v21_90m", "sync_v21_90m_in_background"),
}
JS_FILES = [
    "app/lib/v21_90m_board.js",
    "app/lib/v21_90m_flag.js",
    "app/routes/v21_90m.js",
    "app/public/js/v21-90m-view.js",
]
CSS_FILES = ["app/public/v21-90m.css"]
DASHBOARD = "app/public/js/dashboard.js"
PANEL_START = "// ── the v2.1 90m panel: start"
PANEL_END = "// ── the v2.1 90m panel: end"
PANEL_SECTION = re.compile(r'^.*<section class="panel" id="p-live90m".*\n.*\n', re.MULTILINE)

#: Numbers with a fraction in the 90m package outside recipe.py, each with its reason.
PACKAGE_FRACTIONS = {
    ("bot/core/v21_90m/feed.py", 1.0):
        "the feed loop's shortest sleep, in seconds, so a clock behind the close cannot spin it",
}
#: Strings that name a forbidden word in order to refuse it, each with its reason.
REFUSAL_VOCABULARY = {
    ("bot/core/v21_90m/stats.py", "FORBIDDEN_TEXT"):
        "the stats validator refuses free text that says these words; naming them is the refusal",
}

FORBIDDEN = re.compile(r"\b(safe|safely|safety|scam|scams)\b|\bAI\b[\s-]*(generated|signal|powered)?|AI-",
                       re.IGNORECASE)
CHECK_SHAPED = re.compile(r"allowed\s*:|needs your ok|blocked by|\b(approved|rejected|denied)\b",
                          re.IGNORECASE)
CHECK_FORMS = (
    re.compile(r"Allowed: within your limits"),
    re.compile(r"Needs your OK: \S"),
    re.compile(r"Blocked by your rule: \S"),
)
PRICE = re.compile(r"\$\s?\d|\d\s?(USD|USDT)\b")
STAT_TEXT = re.compile(
    r"\bPF\s*[:=]?\s*\d|profit.?factor\s*[:=]?\s*-?\d|\bn\s*[:=]\s*\d{2,}|[+-]\d+(\.\d+)?\s*%"
    r"|(hit|win)\s*rate\s*[:=]?\s*\d|drawdown\s*[:=]?\s*-?\d|\b\d+(\.\d+)?\s*%\s*(return|drawdown|DD|hit|win)",
    re.IGNORECASE)
FIXTURE_FILES = ("tests/fixtures/v21_90m/stats.measured.fixture.json",
                 "tests/fixtures/v21_90m/web_snapshot.json")


def token_names() -> list[str]:
    """The pairs' bases, read from the recipe (one list of the pairs)."""
    return sorted({v21_recipe.base_asset(s) for s in v21_recipe.CRYPTO_SYMBOLS})


def _docstring_nodes(tree: ast.AST) -> set[int]:
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                    and isinstance(body[0].value.value, str):
                out.add(id(body[0].value))
    return out


def _refusal_nodes(path: str, tree: ast.AST) -> set[int]:
    out = set()
    for (where, name), _reason in REFUSAL_VOCABULARY.items():
        if where != path:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                targets = node.targets
            else:
                targets = [node.target] if isinstance(node, ast.AnnAssign) else []
            if any(isinstance(t, ast.Name) and t.id == name for t in targets):
                out.update(id(n) for n in ast.walk(node))
    return out


def _py_nodes(path: str, tree: ast.AST) -> list[ast.AST]:
    """The scanned nodes of one file: all of it, or only the view's functions in it."""
    names = PY_FUNCTIONS.get(path)
    if names is None:
        return [tree]
    found = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names]
    assert sorted(n.name for n in found) == sorted(names), f"{path}: {names} not all found"
    return found


def py_strings() -> list[tuple[str, str]]:
    out = []
    for path in PY_FILES + list(PY_FUNCTIONS):
        tree = ast.parse((REPO / path).read_text(encoding="utf-8"))
        skip = _docstring_nodes(tree) | _refusal_nodes(path, tree)
        for root in _py_nodes(path, tree):
            for node in ast.walk(root):
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
                    out.append((path, node.value))
    return out


def _colour_nodes(tree: ast.AST) -> set[int]:
    """The channels of an RGB(A) colour: a tuple of three or four ints, each 0-255."""
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Tuple) and len(node.elts) in (3, 4) and all(
                isinstance(e, ast.Constant) and type(e.value) is int and 0 <= e.value <= 255 for e in node.elts):
            out.update(id(e) for e in node.elts)
    return out


def py_numbers() -> list[tuple[str, float]]:
    """Every number literal in scope but a colour's channels."""
    out = []
    for path in PY_FILES + list(PY_FUNCTIONS):
        tree = ast.parse((REPO / path).read_text(encoding="utf-8"))
        colours = _colour_nodes(tree)
        for root in _py_nodes(path, tree):
            for node in ast.walk(root):
                if isinstance(node, ast.Constant) and type(node.value) in (int, float) and id(node) not in colours:
                    out.append((path, node.value))
    return out


_JS_STRING = re.compile(r"'(?:[^'\\\n]|\\.)*'|\"(?:[^\"\\\n]|\\.)*\"|`(?:[^`\\]|\\.)*`", re.DOTALL)


def dashboard_panel() -> str:
    src = (REPO / DASHBOARD).read_text(encoding="utf-8")
    start, end = src.find(PANEL_START), src.find(PANEL_END)
    assert 0 < start < end, "the 90m panel block is marked in dashboard.js"
    section = PANEL_SECTION.search(src)
    assert section, "the 90m panel's markup is in dashboard.js"
    return src[start:end] + "\n" + section.group(0)


def js_sources() -> list[tuple[str, str]]:
    out = [(p, js_code_only((REPO / p).read_text(encoding="utf-8"))) for p in JS_FILES]
    out.append((DASHBOARD + " (90m panel)", js_code_only(dashboard_panel())))
    return out


def js_strings() -> list[tuple[str, str]]:
    return [(p, m.group(0)[1:-1]) for p, src in js_sources() for m in _JS_STRING.finditer(src)]


def css_strings() -> list[tuple[str, str]]:
    """The quoted strings of the styles: a face, a url, a `content:`. The rest is
    geometry and colour, which no one reads as a claim."""
    out = []
    for p in CSS_FILES:
        src = re.sub(r"/\*.*?\*/", " ", (REPO / p).read_text(encoding="utf-8"), flags=re.DOTALL)
        out.extend((p, m.group(0)[1:-1]) for m in re.finditer(r"'[^'\n]*'|\"[^\"\n]*\"", src))
    return out


def every_string() -> list[tuple[str, str]]:
    return py_strings() + js_strings() + css_strings()


def fixture_figures() -> set[str]:
    """Every figure the measured fixtures hold, as text, and as the number it is."""
    figures: set[str] = set()
    for f in FIXTURE_FILES:
        data = json.loads((REPO / f).read_text(encoding="utf-8"))
        record = data.get("snapshot", {}).get("record") if "snapshot" in data else data
        for w in record.get("windows", []):
            for k in ("profit_factor", "net_return_pct", "max_drawdown_pct", "closed_trades"):
                v = w.get(k)
                if v is not None:
                    figures.add(str(v))
    return figures


# --- the scope is what it says it is ---------------------------------------------


def _shown_strings(path: str) -> int:
    """How many strings in a file are not docstrings: what the scan must find there."""
    tree = ast.parse((REPO / path).read_text(encoding="utf-8"))
    docs = _docstring_nodes(tree)
    return sum(1 for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)
               and id(n) not in docs)


def test_the_scope_reads_every_file_and_finds_strings_in_each():
    names = {p for p, _ in every_string()}
    for path in PY_FILES + list(PY_FUNCTIONS) + JS_FILES + CSS_FILES:
        assert (REPO / path).is_file(), path
        if path in PY_FILES and _shown_strings(path) == 0:
            continue  # only docstrings: nothing in it is shown
        assert path in names, f"{path} yields no string: the scan is not reading it"
    assert DASHBOARD + " (90m panel)" in names
    assert len(PY_FILES) >= 12


def test_every_refusal_exemption_still_exists():
    for (path, name), reason in REFUSAL_VOCABULARY.items():
        tree = ast.parse((REPO / path).read_text(encoding="utf-8"))
        assert _refusal_nodes(path, tree), f"{path}::{name} is listed ({reason}) but is gone"


# --- the rules -------------------------------------------------------------------


def test_no_string_says_safe_scam_or_an_ai_label():
    hits = [(p, s) for p, s in every_string() if FORBIDDEN.search(s)]
    assert hits == [], hits


def test_a_check_is_worded_only_in_the_three_allowed_ways():
    hits = [(p, s) for p, s in every_string()
            if CHECK_SHAPED.search(s) and not any(f.search(s) for f in CHECK_FORMS)]
    assert hits == [], hits


def test_no_string_names_a_token_or_quotes_a_price():
    names = re.compile(r"\b(" + "|".join(map(re.escape, token_names())) + r")\b")
    assert names.search("BTC/USDT") and not names.search("UT BOT")
    hits = [(p, s) for p, s in every_string() if names.search(s) or PRICE.search(s)]
    assert hits == [], hits


def test_no_stat_looking_figure_is_written_down():
    hits = [(p, s) for p, s in every_string() if STAT_TEXT.search(s)]
    assert hits == [], hits


def test_no_figure_from_the_measured_fixture_appears_outside_the_fixtures():
    figures = fixture_figures()
    assert len(figures) >= 6, "the fixtures hold the measured figures"
    text_hits = [(p, f) for p, s in every_string() for f in figures
                 if re.search(rf"(?<![\d.]){re.escape(f)}(?![\d])", s)]
    assert text_hits == [], text_hits
    numbers = {float(f) for f in figures}
    number_hits = [(p, n) for p, n in py_numbers() if float(n) in numbers and n not in (0, 1)]
    assert number_hits == [], number_hits


def test_the_90m_package_writes_no_fraction_outside_its_recipe():
    """Every number of the strategy is in recipe.py, once; anything else with a
    fraction in the package would be a second reading of one, or a stat."""
    found = [(p, n) for p, n in py_numbers()
             if p.startswith("bot/core/v21_90m/") and not p.endswith("/recipe.py") and isinstance(n, float)]
    assert [f for f in found if f not in PACKAGE_FRACTIONS] == [], found
    assert sorted(set(found)) == sorted(PACKAGE_FRACTIONS), "a listed fraction is gone: take it off the list"


def test_the_scan_catches_what_it_forbids():
    for planted in ("Safe entry", "AI signal", "AI-generated", "not a scam", "PF 1.02", "+3.56%",
                    "n = 768", "win rate 55", "$64,000"):
        assert FORBIDDEN.search(planted) or STAT_TEXT.search(planted) or PRICE.search(planted), planted
    for planted in ("Allowed", "Approved by the gate", "Blocked by the bot"):
        assert CHECK_SHAPED.search(planted) and not any(f.search(planted) for f in CHECK_FORMS) or planted == "Allowed"
    for fine in ("Shadow paper results · not financial advice", "−1.0R · 3 ATR", "+1.67R · 50%",
                 "Chop gate passed · slope 0.2087 ≥ 0.15", "Allowed: within your limits",
                 "Needs your OK: the size", "Blocked by your rule: the pair"):
        assert not FORBIDDEN.search(fine) and not STAT_TEXT.search(fine) and not PRICE.search(fine), fine


# --- the footer ------------------------------------------------------------------


def _snapshot() -> tuple[dict, int]:
    data = json.loads((REPO / "tests/fixtures/v21_90m/web_snapshot.json").read_text(encoding="utf-8"))
    return data["snapshot"], data["snapshot"]["now_ms"]


def test_every_telegram_reply_of_the_view_carries_the_shadow_footer(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNECLAW_STATE_DIR", str(tmp_path))
    snap, now = _snapshot()
    fresh = next(r["symbol"] for r in snap["rows"] if r.get("signal_state") == "fresh")
    replies = {
        "board": cards.render_board(snap, now),
        "board preview": cards.render_board(snap, now, preview=True),
        "symbol": cards.render_symbol_text(snap, fresh, now),
        "caption": cards.card_caption(snap, fresh, now),
        "stats": cards.render_stats(read_record(now)),
        "recipe": cards.render_recipe(snap["recipe"]),
        "no reading": cards.no_reading_text(),
    }
    for name, text in replies.items():
        assert cards.SHADOW_FOOTER in text, name
    assert cards.PREVIEW_BANNER in replies["board preview"]
    assert cards.PREVIEW_BANNER not in replies["board"]
