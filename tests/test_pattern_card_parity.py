"""The web card and the Telegram card say the same things, from one fixture.

Both renderers draw ``bot/patterns/view.py::card_view``'s model and decide
nothing of their own: ``bot/formatters/pattern_card.py`` paints it into a PNG
and ``app/public/js/pattern-cards.js`` lays it out as HTML. A second copy of a
word or a figure on one surface is a second answer, so this renders the SAME
card models with both and compares the strings each one shows:

* the Telegram side is read through ``tests/png_text.py`` (every
  ``ImageDraw.text`` call, so every string on the PNG);
* the web side is the card's HTML, rendered by Node from the same JSON, read
  as the text of every ``data-pc-text`` element (SVG text included). Text
  outside such an element fails the test, so the web card cannot show a
  string this comparison does not see.

What the comparison forgives, and why each is not a difference of content:

* case: the Telegram card upper-cases where the design's CSS says
  ``text-transform: uppercase``, and the web card keeps the model's case and
  lets the stylesheet do it;
* the pattern name's line break: each renderer fits the name to its own box
  (``fit_name`` in Python, the design's ``fitName`` in the browser), so the
  two Telegram lines are compared as the one name they split;
* a caption the PNG had to cut with an ellipsis, which the browser cuts with
  ``text-overflow`` instead.

The web fixtures (``tests/fixtures/patterns/web_feed.json`` and
``web_scoreboard.json``) are the bridge's own answers for the fixture store;
the first test asserts they still are, so the Node tests cannot drift from
the bridge.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List

import pytest

from bot.formatters import pattern_card
from bot.patterns import view
from tests.fixtures.patterns import build_fixtures
from tests.png_text import strings

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures" / "patterns"
WEB_JS = ROOT / "app" / "public" / "js" / "pattern-cards.js"

pytestmark = pytest.mark.skipif(not pattern_card.card_theme.pillow_available(), reason="Pillow is not installed")


def _web_feed() -> Dict[str, Any]:
    return json.loads((FIXTURES / "web_feed.json").read_text(encoding="utf-8"))


def _measured(card_id: str) -> Dict[str, Any]:
    """The same signal with the gate passed and 30 paper trades on record."""
    doc = build_fixtures.signals_doc()
    sig = next(s for s in doc["signals"] if s["id"] == card_id)
    t0 = build_fixtures.GENERATED_AT - 40 * build_fixtures.H4
    trades = [{"signal_id": f"t-{i}", "pattern": sig["pattern"], "direction": sig["direction"],
               "symbol": sig["symbol"], "opened_ts": t0 + i * 3600000, "closed_ts": t0 + i * 3600000 + 60000,
               "outcome": "tp1" if i < 17 else "stop", "net_r": 1.1 if i < 17 else -1.05}
              for i in range(30)]
    return view.card_view(sig, gate_status="passed", trades=trades, results_state="ok")


def _cards() -> List[Dict[str, Any]]:
    cards = list(_web_feed()["cards"])
    cards.append(_measured("pat-20261213T1200Z-btc-flag"))
    cards.append(_measured("pat-20261213T0800Z-eth-hs"))
    return cards


class _Texts(HTMLParser):
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source",
            "track", "wbr"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: List[str] = []
        self.stray: List[str] = []
        self._stack: List[Any] = []      # per open element: index into out, or None

    def handle_starttag(self, tag, attrs):
        if tag in self.VOID:
            return
        if any(k == "data-pc-text" for k, _ in attrs):
            self.out.append("")
            self._stack.append(len(self.out) - 1)
        else:
            self._stack.append(None)

    def handle_startendtag(self, tag, attrs):
        return

    def handle_endtag(self, tag):
        if tag in self.VOID or not self._stack:
            return
        self._stack.pop()

    def handle_data(self, data):
        open_ = [i for i in self._stack if i is not None]
        if not open_:
            if data.strip():
                self.stray.append(data.strip())
            return
        for i in open_:
            self.out[i] += data


def _web_strings(cards: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not available: the web card cannot be rendered here (CANNOT CHECK, not a pass)")
    js = (
        "const PC = require(process.argv[1]);"
        "let raw = ''; process.stdin.on('data', (c) => { raw += c; });"
        "process.stdin.on('end', () => {"
        "  const out = {};"
        "  for (const c of JSON.parse(raw)) {"
        "    out[c.id + '|' + c.hit.state] = { A: PC.cardHtml(c, 'A'), B: PC.cardHtml(c, 'B') };"
        "  }"
        "  process.stdout.write(JSON.stringify(out));"
        "});"
    )
    res = subprocess.run([node, "-e", js, str(WEB_JS)], input=json.dumps(cards), capture_output=True,
                         text=True, timeout=60, encoding="utf-8")
    assert res.returncode == 0, res.stderr
    html = json.loads(res.stdout)
    out: Dict[str, Dict[str, Any]] = {}
    for key, layouts in html.items():
        out[key] = {}
        for layout, markup in layouts.items():
            p = _Texts()
            p.feed(markup)
            p.close()
            out[key][layout] = {"strings": p.out, "stray": p.stray}
    return out


def _norm(s: str) -> str:
    return " ".join(s.split()).casefold()


def _telegram(card: Dict[str, Any], layout: str) -> List[str]:
    drawn = strings(pattern_card.render_pattern_card, card, layout)
    lines, _ = pattern_card.fit_name(card["name"].upper(), layout, card["dir_word"])
    if len(lines) > 1:
        i = drawn.index(lines[0])
        assert drawn[i + 1:i + len(lines)] == lines[1:], (drawn, lines)
        drawn[i:i + len(lines)] = [" ".join(lines)]
    return drawn


def test_the_web_fixtures_are_the_bridges_own_answers():
    feed, board = build_fixtures.bridge_answers()
    assert json.loads(build_fixtures.dump(feed)) == _web_feed(), (
        "tests/fixtures/patterns/web_feed.json is not what the bridge answers: "
        "run python3 tests/fixtures/patterns/build_fixtures.py")
    on_disk = json.loads((FIXTURES / "web_scoreboard.json").read_text(encoding="utf-8"))
    assert json.loads(build_fixtures.dump(board)) == on_disk
    assert feed["state"] == "ok" and len(feed["cards"]) == 3
    # The fixture covers both directions, volume confirmed and not, and a two-line name.
    assert {c["direction"] for c in feed["cards"]} == {"long", "short"}
    assert {c["volume"]["confirmed"] for c in feed["cards"]} == {True, False}


@pytest.mark.parametrize("layout", ["A", "B"])
def test_web_and_telegram_cards_show_the_same_strings(layout):
    cards = _cards()
    web = _web_strings(cards)
    assert len(web) == len(cards) == 5
    for card in cards:
        key = card["id"] + "|" + card["hit"]["state"]
        got = web[key][layout]
        assert got["stray"] == [], f"{key} {layout}: text outside a data-pc-text element: {got['stray']}"
        tg = [_norm(s) for s in _telegram(card, layout)]
        wb = [_norm(s) for s in got["strings"]]
        tg = [s for s in tg if s and s != "·"]
        wb = [s for s in wb if s and s != "·"]
        # A caption the PNG had to cut is the web caption's prefix.
        for i, s in enumerate(tg):
            if s.endswith("…"):
                match = [w for w in wb if w.startswith(s[:-1])]
                assert match, f"{key} {layout}: cut caption {s!r} matches nothing on the web"
                tg[i] = match[0]
        assert Counter(tg) == Counter(wb), (
            f"{key} layout {layout}:\n  only on Telegram: {sorted((Counter(tg) - Counter(wb)).elements())}"
            f"\n  only on the web:  {sorted((Counter(wb) - Counter(tg)).elements())}")


def test_the_comparison_can_fail():
    """A web card that drops one word, or says one of its own, is caught."""
    card = _cards()[0]
    web = _web_strings([card])[card["id"] + "|" + card["hit"]["state"]]["A"]["strings"]
    tg = Counter(_norm(s) for s in _telegram(card, "A") if s.strip() and s.strip() != "·")
    wb = Counter(_norm(s) for s in web if s.strip() and s.strip() != "·")
    assert tg == wb
    dropped = wb.copy()
    dropped[_norm(card["footer_right"])] -= 1
    assert +dropped != tg
    added = wb.copy()
    added[_norm("Take this trade")] += 1
    assert added != tg


def test_a_planted_stray_string_is_seen():
    p = _Texts()
    p.feed('<div class="pc"><span data-pc-text>RUNECLAW</span><span>Copy this trade</span></div>')
    assert p.out == ["RUNECLAW"]
    assert p.stray == ["Copy this trade"]


def test_the_web_draws_with_the_same_font_files_and_their_licences():
    web = ROOT / "app" / "public" / "fonts" / "patterns"
    bot = Path(pattern_card.FONT_DIR)
    css = (ROOT / "app" / "public" / "css" / "pattern-card.css").read_text(encoding="utf-8")
    served = sorted(p.name for p in web.glob("*.ttf"))
    assert served == ["ChakraPetch-Medium.ttf", "ChakraPetch-Regular.ttf", "ChakraPetch-SemiBold.ttf",
                      "JetBrainsMono-VariableFont_wght.ttf", "Orbitron-VariableFont_wght.ttf"]
    for name in served:
        assert (web / name).read_bytes() == (bot / name).read_bytes(), name
        assert f"/fonts/patterns/{name}" in css, f"{name} is shipped but no @font-face loads it"
    for lic in ("OFL-Orbitron.txt", "OFL-ChakraPetch.txt", "OFL-JetBrainsMono.txt"):
        assert (web / lic).read_bytes() == (bot / lic).read_bytes(), lic
    # Nothing on the card is fetched from another host.
    assert "http://" not in css and "https://" not in css
