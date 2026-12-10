"""The website's link-preview card: the RUNECLAW owl, the wordmark, one line.

SEASONAL CARD (10 Dec 2026): every page now names `CARD`
(`/img/og-runeclaw-owl-xmas.jpg`), the Christmas-hat owl the owner
approved. It is a painted picture, not one this module draws, so it is held
by its SHA-256 (`CARD_SHA256`) and its words are recorded in `CARD_TEXT`,
read off the picture by a person when it was approved; the tests check those
words against the same forbidden list and fail if a single byte of the file
changes. The old path (`LEGACY`) holds the same bytes. The drawn card below
(`OUT`) stays on disk as the evergreen card: to go back after the season,
point the pages at `PATH` again.

Every public page names one `og:image` and one `twitter:image`. They used to
name `og_image_1200x630.jpg`, a diagram banner whose status chips read
"RISK SAFE" and "PAPER SAFE": a claim about safety in the one picture every
share of the site shows. This draws the card that replaces it, at a NEW
path (`app/public/img/og-runeclaw-mascot-v2.png`). X caches a link preview by
image URL, so a new file at an old URL would keep showing the old card.

The OLD path keeps answering, with the same picture: `og_image_1200x630.jpg`
(in `app/public/` and in `website/`, which `api_bridge.py` serves) is written
here too, as a JPEG of this card. A preview somebody else built from the old
URL, re-fetched later, then shows the owl and not the banner. No page names
that path any more; it is only for links already out there.

Run it to regenerate:

    python3 scripts/social_card.py

What the card may say is held by `tests/test_the_social_card_says_nothing_it_may_not.py`,
which reads every string this module draws (`tests/png_text.py`) and checks
that the committed PNG is what `render()` draws. Edit the text here, not in an
image editor: an image painted by hand is one no test can read.

Inputs are files already in the repository: the owl is
`app/public/mascot/runeclaw_owl_round.webp` (the still the home page shows
when the 3D cannot run), the wordmark is set in the site's Cinzel, and the
lines in Inter, the face the bot's own cards use.
"""

from __future__ import annotations

import shutil
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = Path(__file__).resolve().parent.parent
OWL = ROOT / "app" / "public" / "mascot" / "runeclaw_owl_round.webp"
CINZEL = ROOT / "app" / "public" / "fonts" / "cinzel-700.woff2"
INTER = ROOT / "bot" / "formatters" / "fonts"
OUT = ROOT / "app" / "public" / "img" / "og-runeclaw-mascot-v2.png"
#: The old banner's path, on both sites: the same card, as a JPEG.
LEGACY = (
    ROOT / "app" / "public" / "og_image_1200x630.jpg",
    ROOT / "website" / "og_image_1200x630.jpg",
)

#: The drawn (evergreen) card's served path. No page names it this season.
PATH = "/img/og-runeclaw-mascot-v2.png"

#: The card every page names this season, and its served path.
CARD = ROOT / "app" / "public" / "img" / "og-runeclaw-owl-xmas.jpg"
CARD_PATH = "/img/og-runeclaw-owl-xmas.jpg"
#: The owner-approved file (10 Dec 2026), byte for byte.
CARD_SHA256 = "75d57bebea4f55913af7b30c0e0c1e786502507fd0853f318da0354040475cb4"
#: Every word on that picture, as read when it was approved.
CARD_TEXT = ("RUNECLAW", "AI Trading by Humanoid Traders")
SIZE = (1200, 630)

# The site's own palette (app/public/styles.css :root).
BG = (8, 10, 16)
ACCENT = (63, 182, 255)
ACCENT_BRIGHT = (143, 217, 255)
TEXT = (243, 245, 248)
TEXT_2 = (183, 192, 208)
TEXT_3 = (150, 160, 179)
LINE = (42, 49, 66)

WORDMARK = "RUNECLAW"
KICKER = "AI trading agent"
LINES = ("Every trading call is hashed", "before the market moves.")
SITE = "humanoid-traders.com"


def _inter(weight: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(INTER / f"Inter-{weight}.otf"), size)


def _glow(size: tuple[int, int], centre: tuple[int, int], radius: int,
          colour: tuple[int, int, int], alpha: int) -> Image.Image:
    """A soft disc of light, blurred so it has no edge."""
    layer = Image.new("RGBA", size, colour + (0,))
    d = ImageDraw.Draw(layer)
    x, y = centre
    d.ellipse((x - radius, y - radius, x + radius, y + radius), fill=colour + (alpha,))
    return layer.filter(ImageFilter.GaussianBlur(radius // 2))


def render() -> Image.Image:
    """The card, as an RGB image of exactly SIZE."""
    w, h = SIZE
    card = Image.new("RGBA", SIZE, BG + (255,))

    # Light behind the owl, and a fainter wash behind the words.
    owl_centre = (318, h // 2)
    card = Image.alpha_composite(card, _glow(SIZE, owl_centre, 300, ACCENT, 96))
    card = Image.alpha_composite(card, _glow(SIZE, (860, h // 2), 360, ACCENT, 18))

    owl = Image.open(OWL).convert("RGBA")
    side = 470
    owl = owl.resize((side, side), Image.Resampling.LANCZOS)
    card.alpha_composite(owl, (owl_centre[0] - side // 2, owl_centre[1] - side // 2))

    draw = ImageDraw.Draw(card)
    # A one-pixel frame inset from the edge, the site's line colour.
    draw.rounded_rectangle((24, 24, w - 25, h - 25), radius=28, outline=LINE, width=2)

    # The words' column: from just right of the owl to a margin inside the frame.
    left, right = 600, w - 80
    size = 96
    wordmark = ImageFont.truetype(str(CINZEL), size)
    while draw.textlength(WORDMARK, font=wordmark) > right - left:
        size -= 2
        wordmark = ImageFont.truetype(str(CINZEL), size)
    kicker = _inter("SemiBold", 40)
    body = _inter("Regular", 32)
    site = _inter("Medium", 26)

    # wordmark, rule, kicker, two lines: one block, centred on the card.
    block = size + 34 + 4 + 30 + 64 + 44 * len(LINES)
    y = (h - block) // 2 - 16
    draw.text((left, y), WORDMARK, font=wordmark, fill=TEXT)
    y += size + 34
    draw.rectangle((left + 4, y, left + 124, y + 4), fill=ACCENT)
    y += 34
    draw.text((left, y), KICKER, font=kicker, fill=ACCENT_BRIGHT)
    y += 64
    for line in LINES:
        draw.text((left, y), line, font=body, fill=TEXT_2)
        y += 44
    draw.text((left, h - 92), SITE, font=site, fill=TEXT_3)

    return card.convert("RGB")


def main() -> None:
    card = render()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    card.save(OUT, format="PNG", optimize=True)
    print(f"wrote {OUT.relative_to(ROOT)} {SIZE[0]}x{SIZE[1]}")
    # This season the old path holds the approved card (CARD), byte for byte,
    # not the drawn one: copy it rather than draw over it.
    for path in LEGACY:
        shutil.copyfile(CARD, path)
        print(f"copied {CARD.relative_to(ROOT)} -> {path.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
