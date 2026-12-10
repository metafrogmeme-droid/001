"""The website's link-preview card says four things, and nothing it may not.

This season every public page names `/img/og-runeclaw-owl-xmas.jpg`
(`social_card.CARD`, the owner-approved Christmas owl) as its og:image and
twitter:image; that file and the old path are pinned by SHA-256 and the words
on it (`social_card.CARD_TEXT`) are checked below. The drawn evergreen card,
`/img/og-runeclaw-mascot-v2.png`, is held as before
(`app/test/every_page_shares_the_owl_card.test.js` holds the
pages to it). The card it replaced printed "RISK SAFE" and "PAPER SAFE" in
the one picture every share of the site shows. A PNG is a surface no text
scan can read, so this reads the strings `scripts/social_card.py` draws, at
`ImageDraw.text` (`tests/png_text.py`), and then checks that the committed
PNG is the picture that renderer draws. Without that second half, a card
painted by hand would sit beside a clean renderer, and this would read the
renderer and pass. The same goes for the old banner's path,
`og_image_1200x630.jpg`, which now holds this card as a JPEG on both sites.

What the card may not say, from the owner's brief: never "safe", and nothing
about the token or a price. No digit at all, so no figure of any kind (a
price, a return, a supply) can be on it.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

from PIL import Image, ImageChops

from tests.png_text import drawn, strings

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))

import social_card  # noqa: E402

FORBIDDEN = re.compile(
    r"safe|\btoken|rclaw|\$|\bprice|presale|\bsale\b|airdrop|\bbuy\b|"
    r"guarantee|profit|\d",
    re.IGNORECASE,
)


def test_the_card_draws_exactly_its_four_messages():
    assert strings(social_card.render) == [
        "RUNECLAW",
        "AI trading agent",
        "Every trading call is hashed",
        "before the market moves.",
        "humanoid-traders.com",
    ]


def test_no_string_on_the_card_is_forbidden():
    rows = drawn(social_card.render)
    assert rows, "the renderer drew no text, so this would read nothing"
    hits = [text for text, _ in rows if FORBIDDEN.search(text)]
    assert hits == []


def test_the_forbidden_pattern_catches_what_it_names():
    # The other arm: a pattern that matched nothing could not fail the test above.
    for bad in ("RISK SAFE", "Safety first", "Buy $RCLAW", "token launch",
                "Price 1,000", "presale live", "+12% profit", "guaranteed"):
        assert FORBIDDEN.search(bad), bad
    for good in ("RUNECLAW", "AI trading agent", "humanoid-traders.com"):
        assert not FORBIDDEN.search(good), good


def _pixels_off(fresh: Image.Image, other: Image.Image) -> int:
    """Pixels where `other` is more than 48 levels away from `fresh`.

    The bound of 200 used below allows a sub-pixel difference in a glyph's
    edge and the JPEG's loss (measured at 16 levels at most, so none over 48).
    It does not allow a word added or changed: one 32px word, "safe", put on
    the card and saved as the same JPEG moves 548 pixels past 48.
    """
    diff = ImageChops.difference(fresh, other.convert("RGB")).convert("L")
    return sum(diff.histogram()[49:])


def test_the_committed_card_is_what_the_renderer_draws():
    committed = Image.open(social_card.OUT)
    assert committed.format == "PNG"
    assert committed.size == social_card.SIZE == (1200, 630)
    off = _pixels_off(social_card.render(), committed)
    assert off <= 200, f"{off} pixels differ: regenerate with python3 scripts/social_card.py"


def _sha256(path: Path) -> str:
    import hashlib
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_the_served_card_is_the_approved_picture():
    assert social_card.CARD == REPO / "app" / "public" / social_card.CARD_PATH.lstrip("/")
    card = Image.open(social_card.CARD)
    assert card.format == "JPEG" and card.size == social_card.SIZE == (1200, 630)
    assert _sha256(social_card.CARD) == social_card.CARD_SHA256


def test_the_words_on_the_served_card_are_allowed():
    assert social_card.CARD_TEXT, "no words recorded, so this would check nothing"
    hits = [text for text in social_card.CARD_TEXT if FORBIDDEN.search(text)]
    assert hits == []


def test_the_old_path_holds_the_served_card_on_both_sites():
    assert len(social_card.LEGACY) == 2
    for path in social_card.LEGACY:
        assert path.name == "og_image_1200x630.jpg"
        old = Image.open(path)
        assert old.format == "JPEG" and old.size == social_card.SIZE, path
        assert _sha256(path) == social_card.CARD_SHA256, f"{path} is not the approved card"


def test_the_served_path_is_the_file_the_renderer_writes():
    assert social_card.OUT == REPO / "app" / "public" / social_card.PATH.lstrip("/")
    assert social_card.OUT.is_file()
