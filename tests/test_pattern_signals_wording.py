"""Every word the pattern-signal feature shows a person keeps the wording rules.

The rules, from the brief:

* a rule or check line uses only "Allowed: within your limits",
  "Needs your OK: <reason>" or "Blocked by your rule: <reason>";
* asking to trade a pattern signal is answered "Blocked by your rule: pattern
  signals are paper only.";
* never the words "safe" or "scam", no AI label, no token name or mention,
  no price of any coin.

Two layers, so neither can hide behind the other:

1. SOURCE. Every string literal the feature adds: the Python constants
   (docstrings and regular-expression patterns are code, not copy), the
   website's literals (comments stripped), the command's catalog, menu and
   locale entries, the tab's i18n label and the README rows.
2. RENDERED. Everything the feature actually shows, driven: each Telegram
   reply and caption (flag off and on, admin and not, every argument), the
   strings drawn on each card image in both layouts, the web cards, feed
   states and scoreboard, and the bridge's payloads. Pair names and other
   values the feed carries are masked first; they are the data the design
   asks the card to show, not copy the feature wrote.

Each rule is shown to catch a planted violation.
"""
from __future__ import annotations

import ast
import json
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path
from typing import Iterable, List, Tuple

import pytest

from bot.formatters import pattern_card
from bot.patterns import view
from tests.test_pattern_card_parity import _cards, _telegram, _web_strings
from tests.test_pattern_signals_leave_live_arming_alone import _drive_everything, env  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
BOT = ROOT / "bot"
APP = ROOT / "app"
FIXTURES = ROOT / "tests" / "fixtures" / "patterns"

THREE = (re.compile(r"Allowed: within your limits"),
         re.compile(r"Needs your OK: \S.*"),
         re.compile(r"Blocked by your rule: \S.*"))
REFUSAL = "Blocked by your rule: pattern signals are paper only."

# ── the rules ────────────────────────────────────────────────────────────────

SAFE_SCAM = re.compile(r"safe|scam", re.IGNORECASE)
#: An AI label. "AI" as a word is matched by case, so the Italian "ai" is not it.
AI_LABEL = re.compile(r"\bAI\b|\bA\.I\.|artificial intelligence|machine[- ]learning|\bGPT\b|\bLLM\b",
                      re.IGNORECASE)
AI_WORD = re.compile(r"\bAI\b")
#: A ticker in capitals, or a coin's name in any case.
TICKER = re.compile(r"\b(?:BTC|XBT|ETH|SOL|XRP|DOGE|BNB|ADA|AVAX|USDT|USDC|DAI|PEPE|SHIB|TRX|TON|"
                    r"MATIC|POL|LTC|BCH|ARB|OP|SUI|APT|WIF|BONK|HYPE)\b")
COIN_NAME = re.compile(r"bitcoin|ethereum|ether\b|solana|dogecoin|tether|ripple|cardano|polkadot|"
                       r"litecoin|shiba|binance coin|\$[A-Z]{2,6}\b", re.IGNORECASE)
PRICE = re.compile(r"[$€£¥]\s?\d|\d[\d,.]*\s?(?:USD|USDT|USDC|EUR|dollars?)\b|\b(?:USD|USDT)\s?\d",
                   re.IGNORECASE)
#: The start of a verdict: "Allowed …:", "Blocked …:", "Needs …:", "Refused:" …
VERDICT = re.compile(r"\b(?:allowed|blocked|needs|refused|denied|rejected|forbidden|disallowed|"
                     r"permitted|not allowed|approved)\b[^:\n]{0,40}:", re.IGNORECASE)


def problems(text: str) -> List[str]:
    """Every wording rule ``text`` breaks, by name."""
    out: List[str] = []
    out += [f"word:{m.group(0)}" for m in SAFE_SCAM.finditer(text)]
    if AI_WORD.search(text) or re.search(r"AI[- ]?(?:generated|signal|powered)", text, re.IGNORECASE):
        out.append("ai-label")
    out += [f"ai-label:{m.group(0)}" for m in AI_LABEL.finditer(text) if m.group(0) != "AI"]
    out += [f"token:{m.group(0)}" for m in TICKER.finditer(text)]
    out += [f"token:{m.group(0)}" for m in COIN_NAME.finditer(text)]
    out += [f"price:{m.group(0)}" for m in PRICE.finditer(text)]
    for m in VERDICT.finditer(text):
        line = text[m.start():].split("\n", 1)[0].strip()
        line = re.sub(r"<[^>]+>", "", line)
        if not any(p.fullmatch(line) for p in THREE):
            out.append(f"check-line:{line[:60]}")
    return out


# ── 1. source ────────────────────────────────────────────────────────────────

FEATURE_PY = (sorted((BOT / "patterns").glob("*.py"))
              + [BOT / "formatters" / "pattern_card.py", BOT / "skills" / "pattern_commands.py",
                 BOT / "api" / "patterns.py"])

_RE_FUNCS = {"compile", "match", "search", "fullmatch", "sub", "subn", "split", "findall", "finditer"}


def python_strings(src: str) -> List[str]:
    """String constants in ``src`` that could reach a person: not docstrings,
    not regular-expression patterns."""
    tree = ast.parse(src)
    skip: set = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                skip.add(id(body[0].value))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "re" \
                and node.func.attr in _RE_FUNCS and node.args:
            skip.add(id(node.args[0]))
    return [n.value for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in skip]


_JS_WORD_BEFORE_REGEX = {"return", "typeof", "case", "in", "of", "delete", "void", "throw", "new",
                         "else", "do", "yield", "await"}


def js_strings(src: str) -> List[str]:
    """String and template literals in JavaScript ``src``.

    A small tokenizer over the raw source: comments are skipped, a regular
    expression literal is skipped whole (``/"/g`` holds a quote that is not a
    string), and a template's ``${…}`` parts are scanned as code, so the
    literals inside them are read too and the template keeps only its text.
    """
    out: List[str] = []
    _js_scan(src, 0, out, until_brace=False)
    return out


def _js_scan(code: str, i: int, out: List[str], *, until_brace: bool) -> int:
    n = len(code)
    depth = 0
    prev = ""          # the last significant token: a punctuator, a word, or "a" for a value
    while i < n:
        c = code[i]
        if code.startswith("//", i):
            j = code.find("\n", i)
            i = n if j < 0 else j
            continue
        if code.startswith("/*", i):
            j = code.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        if c in "'\"":
            j, buf = i + 1, []
            while j < n and code[j] != c and code[j] != "\n":
                if code[j] == "\\" and j + 1 < n:
                    buf.append(code[j:j + 2])
                    j += 2
                    continue
                buf.append(code[j])
                j += 1
            out.append("".join(buf))
            i, prev = j + 1, "a"
            continue
        if c == "`":
            j, buf = i + 1, []
            while j < n and code[j] != "`":
                if code[j] == "\\" and j + 1 < n:
                    buf.append(code[j:j + 2])
                    j += 2
                    continue
                if code.startswith("${", j):
                    buf.append(" ")
                    j = _js_scan(code, j + 2, out, until_brace=True)
                    continue
                buf.append(code[j])
                j += 1
            out.append("".join(buf))
            i, prev = j + 1, "a"
            continue
        if c == "/" and (prev == "" or prev in _JS_WORD_BEFORE_REGEX
                         or (len(prev) == 1 and prev in "(,=:[!&|?{};+-*%<>~^")):
            j, in_class = i + 1, False
            while j < n and code[j] != "\n":
                ch = code[j]
                if ch == "\\":
                    j += 2
                    continue
                if ch == "[":
                    in_class = True
                elif ch == "]":
                    in_class = False
                elif ch == "/" and not in_class:
                    break
                j += 1
            j += 1
            while j < n and code[j].isalpha():
                j += 1
            i, prev = j, "a"
            continue
        if until_brace:
            if c == "{":
                depth += 1
            elif c == "}":
                if depth == 0:
                    return i + 1
                depth -= 1
        if c.isalnum() or c in "_$":
            j = i
            while j < n and (code[j].isalnum() or code[j] in "_$"):
                j += 1
            word = code[i:j]
            prev = word if word in _JS_WORD_BEFORE_REGEX else "a"
            i = j
            continue
        if not c.isspace():
            prev = "a" if c in ")]}" else c
        i += 1
    return i


def js_function(src: str, name: str) -> str:
    """A function declaration's text, by its braces, refusing a name that is
    absent or declared twice. Braces inside string literals are skipped."""
    decl = f"function {name}("
    at = src.find(decl)
    assert at >= 0, f"function {name} not found"
    assert src.find(decl, at + 1) < 0, f"function {name} is declared twice"
    i = src.index("{", at)
    depth, quote = 0, None
    for j in range(i, len(src)):
        ch = src[j]
        if quote:
            if ch == "\\":
                continue
            if ch == quote and src[j - 1] != "\\":
                quote = None
            continue
        if ch in "'\"":
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[at:j + 1]
    raise AssertionError(f"function {name}: braces never balance")


def _marked(rel: str) -> str:
    src = (APP / rel).read_text(encoding="utf-8")
    a = src.find("// --- Pattern signals begin ---")
    b = src.find("// --- Pattern signals end ---")
    assert 0 <= a < b, rel
    return src[a:b]


def website_sources() -> List[Tuple[str, str]]:
    read = lambda rel: (APP / rel).read_text(encoding="utf-8")  # noqa: E731
    return [
        ("app/routes/chart_patterns.js", read("routes/chart_patterns.js")),
        ("app/lib/pattern_signals_flag.js", read("lib/pattern_signals_flag.js")),
        ("app/public/js/pattern-cards.js", read("public/js/pattern-cards.js")),
        ("dashboard.js renderPatterns", js_function(read("public/js/dashboard.js"), "renderPatterns")),
        ("admin_preview.js block", _marked("lib/admin_preview.js")),
        ("server.js block", _marked("server.js")),
    ]


def _entries(path: Path, key: str = "chartpatterns") -> List[str]:
    """The value(s) a Python source pairs with ``key``: a ``(key, text)`` tuple
    or a ``key: text`` dict entry."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Tuple) and len(node.elts) >= 2 \
                and isinstance(node.elts[0], ast.Constant) and node.elts[0].value == key:
            out += [e.value for e in node.elts[1:] if isinstance(e, ast.Constant) and isinstance(e.value, str)]
        if isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values):
                if isinstance(k, ast.Constant) and k.value == key and isinstance(v, ast.Constant) \
                        and isinstance(v.value, str):
                    out.append(v.value)
    return out


def registry_strings() -> List[Tuple[str, str]]:
    out: List[Tuple[str, str]] = []
    for rel in ("bot/skills/command_catalog.py", "bot/skills/command_menu.py"):
        vals = _entries(ROOT / rel)
        assert vals, f"{rel}: no chartpatterns entry"
        out += [(rel, v) for v in vals]
    locales = sorted((BOT / "skills" / "command_catalog_locales").glob("*.json"))
    assert len(locales) >= 12
    for p in locales:
        doc = json.loads(p.read_text(encoding="utf-8"))
        hits = [(f"{p.name}:{section}", doc[section]["chartpatterns"])
                for section in ("desc", "menu") if "chartpatterns" in doc.get(section, {})]
        assert hits, f"{p.name}: no chartpatterns entry"
        out += hits
    i18n = (APP / "public" / "js" / "i18n.js").read_text(encoding="utf-8")
    line = [ln for ln in i18n.splitlines() if "'nav.patterns'" in ln]
    assert len(line) == 1, line
    labels = re.findall(r"\b[a-z]{2}: '([^']*)'", line[0])
    assert len(labels) == 14, labels
    out += [("i18n nav.patterns", v) for v in labels]
    for readme in ("README.md", "README.zh-TW.md"):
        rows = [ln for ln in (ROOT / readme).read_text(encoding="utf-8").splitlines() if "/chartpatterns" in ln]
        assert rows, f"{readme}: no /chartpatterns row"
        out += [(readme, r) for r in rows]
    return out


def source_strings() -> List[Tuple[str, str]]:
    out: List[Tuple[str, str]] = []
    for p in FEATURE_PY:
        out += [(str(p.relative_to(ROOT)), s) for s in python_strings(p.read_text(encoding="utf-8"))]
    for name, src in website_sources():
        out += [(name, s) for s in js_strings(src)]
    return out + registry_strings()


def _report(rows: Iterable[Tuple[str, str]]) -> List[str]:
    return [f"{where}: {p}: {text[:80]!r}" for where, text in rows for p in problems(text)]


def test_every_string_the_feature_adds_keeps_the_wording_rules():
    rows = source_strings()
    # A walk that found nothing would pass: the copy itself is in the list.
    texts = [t for _, t in rows]
    assert view.TRADE_REFUSAL in texts or any(view.TRADE_REFUSAL in t for t in texts)
    assert "Pattern signals are not on yet" in texts and "Admin preview. Not public." in texts
    assert "Pattern signals · PAPER ONLY" in texts
    assert len(rows) > 200, len(rows)
    assert _report(rows) == []


# ── 2. rendered ──────────────────────────────────────────────────────────────

def _feed_values() -> List[str]:
    """Values the fixture feed carries that the card is designed to show."""
    doc = json.loads((FIXTURES / "signals.valid.json").read_text(encoding="utf-8"))
    out = set()
    for s in doc["signals"]:
        sym = s["symbol"]
        base = sym.split("/")[0]
        out.update({sym, sym.replace("/", ""), sym.replace("/", " / "), base})
    return sorted(out, key=len, reverse=True)


def mask(text: str) -> str:
    for v in _feed_values():
        text = re.sub(rf"(?<![A-Za-z0-9]){re.escape(v)}(?![A-Za-z0-9])", "<PAIR>", text)
    return text


class _Visible(HTMLParser):
    """Text a person can read: element text and the attributes a browser shows."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: List[str] = []

    def handle_starttag(self, tag, attrs):
        for k, v in attrs:
            if k in ("title", "aria-label", "alt", "placeholder") and v:
                self.out.append(v)

    def handle_data(self, data):
        if data.strip():
            self.out.append(data.strip())


def _web_pages() -> List[str]:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not available: the web tab cannot be rendered here (CANNOT CHECK, not a pass)")
    feed = json.loads((FIXTURES / "web_feed.json").read_text(encoding="utf-8"))
    board = json.loads((FIXTURES / "web_scoreboard.json").read_text(encoding="utf-8"))
    states = [
        {"state": "off", "message": "Pattern signals are not on yet", "admin_preview": False},
        {**feed, "admin_preview": True, "banner": "Admin preview. Not public."},
        {"state": "absent", "message": "no signals yet", "cards": []},
        {"state": "stale", "message": "feed stale", "cards": []},
        {"state": "invalid", "message": "feed unreadable (no_prices)", "cards": []},
        {"state": "ok", "cards": []},
        {"state": "unavailable", "error": "BridgeOffline"},
        {"state": "unavailable", "error": "BridgeRouteMissing", "bridge_status": 404},
        {"state": "unavailable", "error": "BridgeError", "bridge_status": 500},
        {"state": "unavailable", "error": "BadBridgeResponse"},
        {"nonsense": True},
    ]
    js = (
        "const PC = require(process.argv[1]);"
        "let raw = ''; process.stdin.on('data', (c) => { raw += c; });"
        "process.stdin.on('end', () => {"
        "  const a = JSON.parse(raw); const out = [];"
        "  for (const f of a.feeds) { out.push(PC.isUnavailable(f) ? PC.unavailableHtml(f, 'feed')"
        "    : PC.feedHtml(f, 'A')); out.push(PC.isUnavailable(f) ? '' : PC.feedHtml(f, 'B')); }"
        "  out.push(PC.scoreboardHtml(a.board));"
        "  out.push(PC.scoreboardHtml({state: 'absent', message: 'no results yet',"
        "    label: 'Paper results · not yet validated', rows: []}));"
        "  out.push(PC.unavailableHtml({state: 'unavailable', error: 'BridgeTimeout'}, 'scoreboard'));"
        "  process.stdout.write(JSON.stringify(out));"
        "});"
    )
    res = subprocess.run([node, "-e", js, str(APP / "public" / "js" / "pattern-cards.js")],
                         input=json.dumps({"feeds": states, "board": board}), capture_output=True,
                         text=True, timeout=60, encoding="utf-8")
    assert res.returncode == 0, res.stderr
    pages = json.loads(res.stdout)
    texts: List[str] = []
    for html in pages:
        p = _Visible()
        p.feed(html)
        p.close()
        texts += p.out
    return texts


def test_every_telegram_reply_and_caption_keeps_the_wording_rules(env):  # noqa: F811
    seen = _drive_everything(env)
    rows = [("reply", t) for t in seen["texts"]] + [("caption", c) for c in seen["captions"]]
    assert seen["photos"] > 0 and seen["captions"], "the drive never reached a card"
    assert REFUSAL in seen["texts"]
    assert _report((w, mask(t)) for w, t in rows) == []


def test_every_bridge_payload_keeps_the_wording_rules(env):  # noqa: F811
    seen = _drive_everything(env)
    strings: List[str] = []

    def walk(x):
        if isinstance(x, str):
            strings.append(x)
        elif isinstance(x, dict):
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)

    for payload in seen["payloads"]:
        walk(payload)
    assert len(strings) > 50
    assert _report(("bridge", mask(s)) for s in strings) == []


@pytest.mark.parametrize("layout", ["A", "B"])
def test_every_string_drawn_on_a_card_keeps_the_wording_rules(layout):
    rows = [(c["id"], s) for c in _cards() for s in _telegram(c, layout)]
    assert any("PAPER SIGNAL" in s for _, s in rows)
    assert _report((w, mask(s)) for w, s in rows) == []


def test_every_string_on_the_web_tab_keeps_the_wording_rules():
    texts = _web_pages()
    for key, layouts in _web_strings(_cards()).items():
        for got in layouts.values():
            texts += got["strings"]
    assert "Pattern signals are not on yet" in texts and "Admin preview. Not public." in texts
    assert _report(("web", mask(t)) for t in texts) == []


def test_the_trade_refusal_is_the_one_sentence():
    assert view.TRADE_REFUSAL == REFUSAL
    assert problems(REFUSAL) == []
    from bot.skills import telegram_handler as th

    assert th.PATTERN_TRADE_REFUSAL is view.TRADE_REFUSAL


def test_the_card_renderer_draws_no_price_text():
    # The levels are in R: a long's stop is −1.0R and its targets +R. A card
    # whose levels were prices would carry digits with a currency or a decimal
    # price; none of the drawn strings for any fixture card is one.
    for c in _cards():
        for layout in ("A", "B"):
            drawn = _telegram(c, layout)
            levels = [s for s in drawn if re.fullmatch(r"[+−-]?\d+(\.\d+)?R?", s)]
            assert levels, (c["id"], drawn)
            assert all(s.endswith("R") for s in levels if "." in s), levels
    assert pattern_card.render_pattern_card  # the renderer the strings came from


# ── each rule catches a planted violation ────────────────────────────────────

@pytest.mark.parametrize("plant,rule", [
    ("This setup is safe to follow", "word:safe"),
    ("Not a scam", "word:scam"),
    ("AI signal", "ai-label"),
    ("AI-generated card", "ai-label"),
    ("Powered by artificial intelligence", "ai-label:artificial intelligence"),
    ("Bull flag on BTC", "token:BTC"),
    ("Ethereum looks strong", "token:Ethereum"),
    ("Buy $PEPE now", "token:$PEPE"),
    ("Entry at $64,200", "price:$6"),
    ("Target 3,400 USDT", "price:3,400 USDT"),
    ("Allowed: go ahead", "check-line:Allowed: go ahead"),
    ("Refused: paper only", "check-line:Refused: paper only"),
    ("Blocked: paper only", "check-line:Blocked: paper only"),
    ("Needs approval: admin", "check-line:Needs approval: admin"),
    ("Allowed: within your limits, mostly", "check-line:Allowed: within your limits, mostly"),
])
def test_each_rule_catches_a_planted_violation(plant, rule):
    assert rule in problems(plant), problems(plant)


@pytest.mark.parametrize("ok", [
    "Allowed: within your limits",
    "Needs your OK: the feed is a paper test",
    "Blocked by your rule: pattern signals are paper only.",
    "Admin preview. Not public.\nBlocked by your rule: pattern signals are paper only.",
    "Pattern alerts off.",
    "Paper test · not financial advice",
    "Hit rate: pending paper replay",
])
def test_the_three_forms_and_plain_copy_pass(ok):
    assert problems(ok) == []


def test_the_source_walk_reads_copy_not_docstrings_or_patterns():
    src = ('"""A safe docstring about BTC."""\nimport re\n_P = re.compile(r"USDT$")\n'
           'MSG = "Entry at $100"\n')
    got = python_strings(src)
    assert got == ["Entry at $100"], got
    assert "price:$1" in problems(got[0])


def test_the_js_walk_reads_literals_not_comments():
    src = ("// a safe comment about BTC\n/* scam */ const a = 'Not on yet';\n"
           "const b = `Hit ${x ? 'BTC' : ''} rate`;\n")
    got = js_strings(src)
    assert "Not on yet" in got and "BTC" in got and "Hit   rate" in got, got
    assert not any("comment" in s or "scam" in s for s in got)


def test_the_js_walk_is_not_thrown_by_a_quote_in_a_regex_or_a_nested_template():
    src = ("const esc = (s) => s.replace(/\"/g, '&quot;').replace(/'/g, '&#39;');\n"
           "const r = a / b / c;\n"
           "const t = `<p>${list.map((x) => `<i>${x ? '}' : 'none'}</i>`).join('')}</p>`;\n"
           "const last = 'Refused: try BTC';\n")
    got = js_strings(src)
    assert got[-1] == "Refused: try BTC", got
    assert "}" in got and "none" in got and "&quot;" in got, got
    assert "check-line:Refused: try BTC" in problems(got[-1])


def test_the_js_walk_reads_every_literal_in_the_card_code():
    got = js_strings((APP / "public" / "js" / "pattern-cards.js").read_text(encoding="utf-8"))
    assert any("does not read" in s for s in got)
    assert "Pattern signals are not on yet" in got
    # A desynchronised walk swallows code into one long "literal".
    assert not [s for s in got if "function " in s], [s[:60] for s in got if "function " in s]


def test_masking_hides_feed_values_only():
    assert mask("DETECTED · BULL FLAG · BTC/USDT 4H") == "DETECTED · BULL FLAG · <PAIR> 4H"
    assert "token:SOL" in problems(mask("SOL breakout")), "a pair the feed did not carry is not masked"
