"""RUNECLAW signal-card kit: Marketing's locked look, for any card drawn in Pillow.

Marketing locked the signal card as HTML, CSS and SVG (``lib/base.css``,
``lib/card.js``, ``template-A.html`` portrait 1080x1350 and
``template-B.html`` square 1080x1080). This module is that look for Pillow:
the tokens, the brand fonts, the ground and frame, and the shapes a card is
built from. The v2.1 90m card (``v21_strategy_card.py``) is its first user;
the chart-pattern card is meant to be its second, so the API is small and
named after the template's own classes:

=====================  ========================================================
``new_canvas``         an RGBA canvas and a :class:`KitDraw` at logical size
``ground``             the gradient ground, the glows and the faded grid
``frame``              the inset hairline frame and its four cyan corners
``owl``                the round owl mark with its ring
``brand``              owl + RUNECLAW + the sub-line, returns the block's right
``badge``              a pill (``tone``: cyan, or amber for a paper badge)
``chip``               a label/value chip (``PAIR BTC/USDT``)
``direction_box``      the LONG/SHORT box with its arrow
``level_tile``         ``.lv``: a dot, a label and a value on the panel
``tag``                ``.vol``: a one-line tinted tag with its round mark
``panel``              ``.hit``/``.phead``: a tinted box to draw inside
``footer``             the rule and the two footer strings
``Plot``               a chart box: candles, a step line, level lines, zones
                       and the level chips at its right edge
``fit``                the largest font size at which a string fits a width
=====================  ========================================================

Layout is in logical pixels at :data:`S` times (540 logical = 1080 device),
through ``card_theme.Draw``. Every string goes through ``ImageDraw.text`` in
one call, so ``tests/png_text.py`` reads the card as the strings it drew.
That costs the template's letter-spacing: Pillow has no tracking, and
spacing a label glyph by glyph would split it into many calls the reader
could not put back together. Labels are drawn untracked; that is the one
difference from the HTML a reviewer will see.

Fonts (``fonts/``, SIL Open Font License 1.1, the licences beside them):
Orbitron and JetBrains Mono as variable fonts set to the weight asked for,
Chakra Petch in three static weights. A font that cannot be opened falls
back to ``card_theme.font`` (Inter), so a card still draws.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Sequence

from bot.formatters import card_theme
from bot.formatters.card_theme import S, export, pillow_available

# --- tokens (lib/base.css :root) ----------------------------------------------------
BG = (3, 7, 12)
PANEL = (8, 20, 31)
LINE = (56, 214, 232, 56)          # rgba(56,214,232,.22)
LINE_STRONG = (56, 214, 232, 128)  # rgba(56,214,232,.5)
CYAN = (63, 224, 242)
CYAN_SOFT = (143, 238, 251)
TEAL = (45, 212, 191)
TEAL_TEXT = (127, 240, 223)        # .vol's text
TEXT = (233, 246, 251)
BRIGHT = (242, 251, 255)           # .bname
MUTED = (138, 166, 182)
DIM = (95, 124, 140)
LONG = (53, 224, 168)
SHORT = (255, 107, 129)
STOP = (255, 93, 115)
AMBER = (245, 196, 81)
LONG_SOFT = (167, 243, 216)        # .dir .s on a long card
SHORT_SOFT = (255, 192, 202)       # .dir .s on a short card

SIDE_COLOUR = {"long": LONG, "short": SHORT}
SIDE_SOFT = {"long": LONG_SOFT, "short": SHORT_SOFT}

_HERE = os.path.dirname(os.path.abspath(__file__))
_FONT_DIR = os.path.join(_HERE, "fonts")
_OWL = os.path.join(_HERE, "assets", "runeclaw_owl_round.webp")

#: The brand font files, by (family, weight); a variable font is keyed by weight None.
BRAND_FONT_FILES = {
    ("orbitron", None): "Orbitron-VariableFont_wght.ttf",
    ("mono", None): "JetBrainsMono-VariableFont_wght.ttf",
    ("chakra", 400): "ChakraPetch-Regular.ttf",
    ("chakra", 500): "ChakraPetch-Medium.ttf",
    ("chakra", 600): "ChakraPetch-SemiBold.ttf",
}
FAMILIES = ("orbitron", "chakra", "mono")
_INTER_WEIGHT = {400: "regular", 500: "medium", 600: "semibold", 700: "bold"}
_FONT_CACHE: dict = {}


def _chakra_weight(weight: int) -> int:
    """The nearest static Chakra Petch weight (the CSS maps 600-700 to SemiBold)."""
    if weight >= 600:
        return 600
    return 500 if weight >= 500 else 400


def brand_font(family: str, size: float, weight: int = 400) -> Any:
    """A brand font at ``size`` logical pixels and ``weight``.

    ``family`` is ``orbitron``, ``chakra`` or ``mono``; any other is refused.
    Each (family, size, weight) is its own font object, because setting a
    variable font's weight changes the object.
    """
    if family not in FAMILIES:
        raise ValueError(f"no brand font family {family!r}")
    key = (family, size, weight)
    hit = _FONT_CACHE.get(key)
    if hit is not None:
        return hit
    from PIL import ImageFont
    px = max(1, int(round(size * S)))
    variable = family != "chakra"
    name = BRAND_FONT_FILES[(family, None)] if variable else BRAND_FONT_FILES[(family, _chakra_weight(weight))]
    try:
        font = ImageFont.truetype(os.path.join(_FONT_DIR, name), px)
        if variable:
            font.set_variation_by_axes([weight])
    except (OSError, ValueError):
        font = card_theme.font(int(round(size)), weight=_INTER_WEIGHT.get(_chakra_weight(weight), "regular"))
    _FONT_CACHE[key] = font
    return font


def rgba(colour: Sequence[int], alpha: float) -> tuple:
    """``colour`` at ``alpha`` (0-1) as an RGBA tuple."""
    return (int(colour[0]), int(colour[1]), int(colour[2]), int(round(255 * alpha)))


class KitDraw(card_theme.Draw):
    """``card_theme.Draw`` whose shapes blend: an RGBA fill is laid over what is there."""

    def __init__(self, image):
        from PIL import ImageDraw
        self.image = image
        self.d = ImageDraw.Draw(image, "RGBA")

    def width_of(self, text: str, font) -> float:
        return self.textlength(text, font=font)


def new_canvas(W: int, H: int):
    """An RGB canvas ``W`` x ``H`` logical pixels and its :class:`KitDraw`.

    RGB, not RGBA: Pillow blends an RGBA fill only into an RGB image. Drawn
    into an RGBA image, a fill replaces the pixel, alpha and all.
    """
    from PIL import Image
    img = Image.new("RGB", (W * S, H * S), BG)
    return img, KitDraw(img)


def _lay(img, layer, at: tuple = (0, 0)) -> None:
    """Lay an RGBA ``layer`` over the card at ``at`` (device px), through its own alpha."""
    img.paste(layer, at, layer)


def finish(img) -> bytes:
    """The card as PNG bytes."""
    return export(img.convert("RGB"))


def fit(d: KitDraw, text: str, family: str, weight: int, largest: float, smallest: float,
        width: float):
    """The largest font from ``largest`` down to ``smallest`` (half-pixel steps) at which
    ``text`` fits ``width``; the smallest when none does."""
    size = largest
    while size > smallest:
        font = brand_font(family, size, weight)
        if d.width_of(text, font) <= width:
            return font
        size -= 0.5
    return brand_font(family, smallest, weight)


def clip(d: KitDraw, text: str, font, width: float) -> str:
    """``text`` cut with an ellipsis to fit ``width``."""
    if d.width_of(text, font) <= width:
        return text
    while text and d.width_of(text + "…", font) > width:
        text = text[:-1]
    return text.rstrip() + "…"


# --- the ground --------------------------------------------------------------------


def _glow(size: tuple, centre: tuple, radii: tuple, colour: Sequence[int], alpha: float):
    """A soft elliptical glow layer (``radial-gradient(ellipse ...)``), drawn small and scaled up."""
    from PIL import Image, ImageDraw, ImageFilter
    small = (max(1, size[0] // 8), max(1, size[1] // 8))
    mask = Image.new("L", small, 0)
    cx, cy = centre[0] / 8, centre[1] / 8
    rx, ry = radii[0] / 8, radii[1] / 8
    ImageDraw.Draw(mask).ellipse([cx - rx * 0.55, cy - ry * 0.55, cx + rx * 0.55, cy + ry * 0.55],
                                 fill=int(255 * alpha))
    mask = mask.filter(ImageFilter.GaussianBlur(max(rx, ry) * 0.35)).resize(size, Image.Resampling.BILINEAR)
    layer = Image.new("RGBA", size, tuple(colour) + (0,))
    layer.putalpha(mask)
    return layer


def ground(img, side: str | None = None) -> None:
    """The template's ``.bg`` and ``.grid``: a dark vertical gradient, a cyan glow at the
    top right, a teal glow at the bottom left (rose at the bottom right on a short card),
    and a faint grid faded towards the edges."""
    from PIL import Image, ImageChops, ImageDraw, ImageFilter
    w, h = img.size
    top, mid, bottom = (5, 12, 20), BG, (2, 5, 8)
    d = ImageDraw.Draw(img)
    for y in range(h):
        t = y / max(1, h - 1)
        if t < 0.6:
            a, b, f = top, mid, t / 0.6
        else:
            a, b, f = mid, bottom, (t - 0.6) / 0.4
        d.line([(0, y), (w, y)], fill=tuple(int(a[i] + (b[i] - a[i]) * f) for i in range(3)))
    _lay(img, _glow((w, h), (w * 0.85, -h * 0.05), (900 * S / 2, 600 * S / 2), (40, 200, 230), 0.20))
    if side == "short":
        _lay(img, _glow((w, h), (w * 1.05, h * 1.05), (700 * S / 2, 500 * S / 2), SHORT, 0.11))
    else:
        _lay(img, _glow((w, h), (-w * 0.10, h * 1.05), (700 * S / 2, 500 * S / 2), TEAL, 0.12))
    grid = Image.new("RGBA", (w, h), CYAN + (0,))
    lines = Image.new("L", (w, h), 0)
    gd = ImageDraw.Draw(lines)
    step = 27 * S
    for x in range(0, w, step):
        gd.line([(x, 0), (x, h)], fill=int(255 * 0.045 * 0.55), width=1)
    for y in range(0, h, step):
        gd.line([(0, y), (w, y)], fill=int(255 * 0.045 * 0.55), width=1)
    fade = Image.new("L", (max(1, w // 8), max(1, h // 8)), 0)
    fw, fh = fade.size
    ImageDraw.Draw(fade).ellipse([fw * 0.1, fh * 0.05, fw * 0.9, fh * 0.75], fill=255)
    fade = fade.filter(ImageFilter.GaussianBlur(fw * 0.12)).resize((w, h), Image.Resampling.BILINEAR)
    grid.putalpha(ImageChops.multiply(lines, fade))
    _lay(img, grid)


def frame(d: KitDraw, W: int, H: int, inset: float = 10, radius: float = 14, corner: float = 16) -> None:
    """``.frame``: a hairline frame inset from the edge, with a cyan bracket at each corner."""
    x0, y0, x1, y1 = inset, inset, W - inset, H - inset
    d.rounded_rectangle([x0, y0, x1, y1], radius=int(radius), outline=LINE, width=1)
    colour = rgba(CYAN, 0.8)
    for cx, cy, sx, sy in ((x0, y0, 1, 1), (x1, y0, -1, 1), (x0, y1, 1, -1), (x1, y1, -1, -1)):
        box = [min(cx, cx + sx * radius * 2), min(cy, cy + sy * radius * 2),
               max(cx, cx + sx * radius * 2), max(cy, cy + sy * radius * 2)]
        start = {(1, 1): 180, (-1, 1): 270, (1, -1): 90, (-1, -1): 0}[(sx, sy)]
        d.d.arc([v * S for v in box], start=start, end=start + 90, fill=colour, width=2 * S)
        d.line([(cx + sx * radius, cy), (cx + sx * corner * 1.6, cy)], fill=colour, width=2)
        d.line([(cx, cy + sy * radius), (cx, cy + sy * corner * 1.6)], fill=colour, width=2)


# --- the header --------------------------------------------------------------------


def owl(img, d: KitDraw, x: float, y: float, size: float) -> None:
    """The round owl at (x, y), ``size`` across, with its cyan ring. The ring is drawn
    alone when the picture cannot be opened."""
    from PIL import Image, ImageDraw
    ring = 3
    d.ellipse([x - ring, y - ring, x + size + ring, y + size + ring], outline=rgba(CYAN, 0.55), width=1)
    d.ellipse([x - ring - 2, y - ring - 2, x + size + ring + 2, y + size + ring + 2],
              outline=rgba(CYAN, 0.14), width=2)
    try:
        src = Image.open(_OWL).convert("RGBA")
    except (OSError, ValueError):
        return
    px = int(round(size * S))
    pic = src.resize((px, px), Image.Resampling.LANCZOS)
    mask = Image.new("L", (px, px), 0)
    ImageDraw.Draw(mask).ellipse([0, 0, px - 1, px - 1], fill=255)
    from PIL import ImageChops
    pic.putalpha(ImageChops.multiply(pic.getchannel("A"), mask))
    _lay(img, pic, (int(round(x * S)), int(round(y * S))))


def brand(img, d: KitDraw, x: float, y: float, owl_size: float, name_size: float, sub: str,
          sub_size: float) -> float:
    """Owl, ``RUNECLAW`` and the sub-line; returns the right edge of the block."""
    owl(img, d, x, y, owl_size)
    tx = x + owl_size + 9
    name_font = brand_font("orbitron", name_size, 700)
    sub_font = brand_font("chakra", sub_size, 400)
    block = name_size + 3 + sub_size
    top = y + (owl_size - block) / 2
    d.text((tx, top), "RUNECLAW", fill=BRIGHT, font=name_font)
    d.text((tx, top + name_size + 3), sub, fill=CYAN, font=sub_font)
    return tx + max(d.width_of("RUNECLAW", name_font), d.width_of(sub, sub_font))


def badge(d: KitDraw, right: float, cy: float, text: str, size: float, *, tone: str = "cyan",
          pad_x: float = 9, pad_y: float = 4) -> float:
    """``.badge``: a pill whose right edge is ``right``, centred on ``cy``; returns its left."""
    font = brand_font("chakra", size, 600)
    w = d.width_of(text, font) + pad_x * 2
    h = size + pad_y * 2 + 2
    if tone == "amber":
        edge, ground_, ink = rgba(AMBER, 0.55), rgba(AMBER, 0.08), AMBER
    else:
        edge, ground_, ink = LINE_STRONG, rgba(CYAN, 0.07), CYAN_SOFT
    x0 = right - w
    d.rounded_rectangle([x0, cy - h / 2, right, cy + h / 2], radius=int(h / 2), fill=ground_, outline=edge)
    d.text((x0 + pad_x, cy), text, fill=ink, font=font, anchor="lm")
    return x0


def chip(d: KitDraw, x: float, y: float, label: str, value: str, size: float, *,
         h: float | None = None) -> float:
    """``.chip``: a muted label and a value in one box; returns its width."""
    lf = brand_font("chakra", size * 0.75, 500)
    vf = brand_font("chakra", size, 600)
    h = h or size + 9
    w = 8 + d.width_of(label, lf) + 4 + d.width_of(value, vf) + 8
    d.rounded_rectangle([x, y, x + w, y + h], radius=5, fill=rgba(CYAN, 0.06), outline=LINE_STRONG)
    d.text((x + 8, y + h / 2), label, fill=MUTED, font=lf, anchor="lm")
    d.text((x + 8 + d.width_of(label, lf) + 4, y + h / 2), value, fill=TEXT, font=vf, anchor="lm")
    return w


def direction_box(img, d: KitDraw, box: Sequence[float], side: str, word: str, word_size: float, *,
                  caption: str | None = None, caption_size: float = 8.5, radius: float = 9) -> None:
    """``.dir``: a box tinted in the side's colour, an arrow, and the side's word."""
    x0, y0, x1, y1 = box
    colour = SIDE_COLOUR.get(side, MUTED)
    _tint(img, box, colour, 0.22, 0.06, radius)
    d.rounded_rectangle([x0, y0, x1, y1], radius=int(radius), outline=rgba(colour, 0.72), width=1)
    font = brand_font("orbitron", word_size, 700)
    aw, ah = word_size * 0.4, word_size * 0.62
    text_w = d.width_of(word, font)
    left = x0 + ((x1 - x0) - (aw * 2 + 7 + text_w)) / 2
    cy = (y0 + y1) / 2
    if caption:
        cap_font = brand_font("chakra", caption_size, 400)
        text_w = max(text_w, d.width_of(caption, cap_font))
        left = x0 + ((x1 - x0) - (aw * 2 + 7 + text_w)) / 2
        d.text((left + aw * 2 + 7, cy - word_size * 0.55), caption, fill=SIDE_SOFT.get(side, MUTED),
               font=cap_font, anchor="lm")
        word_cy = cy + caption_size * 0.55
    else:
        word_cy = cy
    if side == "long":
        d.polygon([(left, word_cy + ah / 2), (left + aw * 2, word_cy + ah / 2), (left + aw, word_cy - ah / 2)],
                  fill=colour)
    elif side == "short":
        d.polygon([(left, word_cy - ah / 2), (left + aw * 2, word_cy - ah / 2), (left + aw, word_cy + ah / 2)],
                  fill=colour)
    d.text((left + aw * 2 + 7, word_cy), word, fill=colour, font=font, anchor="lm")


def _tint(img, box: Sequence[float], colour: Sequence[int], start: float, end: float, radius: float) -> None:
    """A rounded box filled with ``colour`` fading from ``start`` to ``end`` opacity, left to right."""
    from PIL import Image, ImageDraw
    x0, y0, x1, y1 = (int(round(v * S)) for v in box)
    w, h = max(1, x1 - x0), max(1, y1 - y0)
    ramp = Image.linear_gradient("L").rotate(90, expand=True).resize((w, h))
    alpha = ramp.point(lambda v: int(255 * (end + (start - end) * v / 255)))
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, w - 1, h - 1], radius=int(radius * S), fill=255)
    from PIL import ImageChops
    layer = Image.new("RGBA", (w, h), tuple(colour) + (0,))
    layer.putalpha(ImageChops.multiply(alpha, mask))
    _lay(img, layer, (x0, y0))


def panel(img, d: KitDraw, box: Sequence[float], *, colour: Sequence[int] = CYAN,
          edge: tuple | None = None, start: float = 0.12, radius: float = 8) -> None:
    """``.hit`` / ``.phead``: a box on the panel colour with a tint fading out to the right."""
    x0, y0, x1, y1 = box
    d.rounded_rectangle([x0, y0, x1, y1], radius=int(radius), fill=rgba(PANEL, 0.9))
    _tint(img, box, colour, start, 0.0, radius)
    d.rounded_rectangle([x0, y0, x1, y1], radius=int(radius), outline=edge or rgba(colour, 0.45), width=1)


def level_tile(img, d: KitDraw, box: Sequence[float], dot: Sequence[int], label: str, value: str,
               value_colour: Sequence[int], *, label_size: float = 12, value_size: float = 14,
               stacked: bool = False, tint: Sequence[int] | None = None, radius: float = 8) -> None:
    """``.lv``: a coloured dot and label, and a value; ``stacked`` puts the value under
    the label (the template's TP tiles), otherwise it sits at the right."""
    x0, y0, x1, y1 = box
    d.rounded_rectangle([x0, y0, x1, y1], radius=int(radius), fill=PANEL + (255,))
    if tint is not None:
        _tint(img, box, tint, 0.12, 0.0, radius)
        d.rounded_rectangle([x0, y0, x1, y1], radius=int(radius), outline=rgba(tint, 0.5), width=1)
    else:
        d.rounded_rectangle([x0, y0, x1, y1], radius=int(radius), outline=LINE, width=1)
    lf = brand_font("chakra", label_size, 600)
    pad = 11
    if stacked:
        ly = y0 + (y1 - y0) * 0.32
        vy = y0 + (y1 - y0) * 0.7
    else:
        ly = vy = (y0 + y1) / 2
    d.rounded_rectangle([x0 + pad, ly - 3, x0 + pad + 6, ly + 3], radius=1, fill=tuple(dot))
    d.text((x0 + pad + 12, ly), label, fill=TEXT, font=lf, anchor="lm")
    room = (x1 - x0) - pad * 2 if stacked else (x1 - x0) - pad * 2 - 12 - d.width_of(label, lf) - 8
    vf = fit(d, value, "mono", 600, value_size, value_size * 0.6, room)
    if stacked:
        d.text((x0 + pad, vy), value, fill=tuple(value_colour), font=vf, anchor="lm")
    else:
        d.text((x1 - pad, vy), value, fill=tuple(value_colour), font=vf, anchor="rm")


def tag(img, d: KitDraw, box: Sequence[float], text: str, tone: str, size: float, *,
        radius: float = 8) -> None:
    """``.vol``: a tinted one-line tag with a round mark. ``tone`` is ``teal`` (a rule
    passed), ``amber`` (a rule holds) or ``muted`` (nothing read)."""
    x0, y0, x1, y1 = box
    edge, fill, ink, mark = {
        "teal": (rgba(TEAL, 0.55), rgba(TEAL, 0.09), TEAL_TEXT, TEAL),
        "amber": (rgba(AMBER, 0.55), rgba(AMBER, 0.08), AMBER, AMBER),
        "cyan": (rgba(CYAN, 0.55), rgba(CYAN, 0.10), CYAN_SOFT, CYAN),
    }.get(tone, (LINE, rgba(MUTED, 0.06), MUTED, DIM))
    d.rounded_rectangle([x0, y0, x1, y1], radius=int(radius), fill=fill, outline=edge)
    cy = (y0 + y1) / 2
    r = min(7.0, (y1 - y0) / 2 - 4)
    d.ellipse([x0 + 9, cy - r, x0 + 9 + r * 2, cy + r], fill=tuple(mark))
    room = (x1 - x0) - (9 + r * 2 + 8) - 9
    font = fit(d, text, "chakra", 600, size, size * 0.6, room)
    d.text((x0 + 9 + r * 2 + 8, cy), text, fill=tuple(ink), font=font, anchor="lm")


def footer(d: KitDraw, x0: float, x1: float, y: float, left: str, right: str, size: float) -> None:
    """``.foot``: a hairline, the left string and the right string (the disclaimer)."""
    d.line([(x0, y), (x1, y)], fill=LINE, width=1)
    room = (x1 - x0) / 2 - 6
    lf = fit(d, left, "chakra", 400, size, size * 0.7, room)
    rf = fit(d, right, "chakra", 500, size, size * 0.7, room)
    cy = y + 7 + size / 2
    d.text((x0, cy), left, fill=MUTED, font=lf, anchor="lm")
    d.text((x1, cy), right, fill=MUTED, font=rf, anchor="rm")


# --- the chart ---------------------------------------------------------------------


@dataclass
class Plot:
    """A chart box (``.chart``) and the scale of its plot area.

    ``low``/``high`` are the values at the bottom and top of the plot. Values
    are whatever unit the caller draws in (the 90m card draws R).
    """

    box: tuple
    low: float
    high: float
    count: int
    pad_left: float = 12
    pad_right: float = 62
    pad_top: float = 30
    pad_bottom: float = 14
    chips: list = field(default_factory=list)

    @property
    def left(self) -> float:
        return self.box[0] + self.pad_left

    @property
    def right(self) -> float:
        return self.box[2] - self.pad_right

    @property
    def top(self) -> float:
        return self.box[1] + self.pad_top

    @property
    def bottom(self) -> float:
        return self.box[3] - self.pad_bottom

    def y(self, value: float) -> float:
        span = (self.high - self.low) or 1.0
        return self.bottom - (value - self.low) / span * (self.bottom - self.top)

    def x(self, index: float) -> float:
        step = (self.right - self.left) / max(1, self.count)
        return self.left + (index + 0.5) * step

    @property
    def body(self) -> float:
        return max(1.5, (self.right - self.left) / max(1, self.count) * 0.62)


def chart_box(img, d: KitDraw, box: Sequence[float], radius: float = 11) -> None:
    """The chart's own ground: a dark vertical gradient, a fine grid and a hairline."""
    from PIL import Image, ImageDraw
    x0, y0, x1, y1 = (int(round(v * S)) for v in box)
    w, h = x1 - x0, y1 - y0
    layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    ld = ImageDraw.Draw(layer)
    for yy in range(h):
        t = yy / max(1, h - 1)
        shade = (int(10 - 5 * t), int(26 - 14 * t), int(40 - 20 * t), int(255 * (0.9 + 0.05 * t)))
        ld.line([(0, yy), (w, yy)], fill=shade)
    step = 23 * S
    for xx in range(0, w, step):
        ld.line([(xx, 0), (xx, h)], fill=rgba(CYAN, 0.07), width=1)
    for yy in range(0, h, step):
        ld.line([(0, yy), (w, yy)], fill=rgba(CYAN, 0.07), width=1)
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, w - 1, h - 1], radius=int(radius * S), fill=255)
    from PIL import ImageChops
    layer.putalpha(ImageChops.multiply(layer.getchannel("A"), mask))
    _lay(img, layer, (x0, y0))
    d.rounded_rectangle(list(box), radius=int(radius), outline=LINE, width=1)


def candles(d: KitDraw, plot: Plot, bars: Sequence[Sequence[float]], closed: Sequence[bool]) -> None:
    """OHLC bars as candles: long colour up, short colour down; a bar still forming is faint."""
    for i, (o, h, lo, c) in enumerate(bars):
        colour = LONG if c >= o else SHORT
        alpha = 1.0 if closed[i] else 0.45
        cx = plot.x(i)
        d.line([(cx, plot.y(h)), (cx, plot.y(lo))], fill=rgba(colour, alpha), width=1)
        top, bot = plot.y(max(o, c)), plot.y(min(o, c))
        if bot - top < 1:
            bot = top + 1
        d.rectangle([cx - plot.body / 2, top, cx + plot.body / 2, bot], fill=rgba(colour, alpha))


def step_line(d: KitDraw, plot: Plot, values: Sequence[float], colour: Sequence[int], alpha: float = 0.8) -> None:
    """A stepped line, one level per bar (a trailing stop)."""
    half = (plot.right - plot.left) / max(1, plot.count) / 2
    points = []
    for i, v in enumerate(values):
        points += [(plot.x(i) - half, plot.y(v)), (plot.x(i) + half, plot.y(v))]
    for a, b in zip(points, points[1:]):
        d.line([a, b], fill=rgba(colour, alpha), width=1)


def level_line(d: KitDraw, plot: Plot, value: float, colour: Sequence[int], *, start: float | None = None,
               dashed: bool = True, width: int = 1, alpha: float = 0.9) -> None:
    """A horizontal level from ``start`` (an x) to the plot's right edge."""
    y = plot.y(value)
    x = plot.left if start is None else start
    if not dashed:
        d.line([(x, y), (plot.right, y)], fill=rgba(colour, alpha), width=width)
        return
    while x < plot.right:
        d.line([(x, y), (min(x + 5, plot.right), y)], fill=rgba(colour, alpha), width=width)
        x += 9


def zone(d: KitDraw, plot: Plot, start: float, a: float, b: float, colour: Sequence[int], alpha: float) -> None:
    """A tinted band between two values, from ``start`` (an x) to the right edge."""
    y0, y1 = sorted((plot.y(a), plot.y(b)))
    d.rectangle([start, y0, plot.right, y1], fill=rgba(colour, alpha))


def level_chips(d: KitDraw, plot: Plot, chips: Sequence[tuple], size: float) -> None:
    """Chips at the plot's right edge, one per level: ``(value, text, colour)``.

    Chips that would overlap are pushed apart, and a leader line joins a
    moved chip to its level.
    """
    font = brand_font("mono", size, 600)
    h = size + 7
    placed = sorted(((plot.y(v), text, colour) for v, text, colour in chips), key=lambda item: item[0])
    centres = []
    for y, _, _ in placed:
        c = max(y, plot.top + h / 2)
        if centres and c - centres[-1] < h + 2:
            c = centres[-1] + h + 2
        centres.append(c)
    overflow = centres[-1] + h / 2 - plot.bottom if centres else 0
    if overflow > 0:
        centres = [c - overflow for c in centres]
    x = plot.right + 6
    for (y, text, colour), c in zip(placed, centres):
        w = d.width_of(text, font) + 10
        if abs(c - y) > 1:
            d.line([(plot.right, y), (x, c)], fill=rgba(colour, 0.6), width=1)
        d.rounded_rectangle([x, c - h / 2, x + w, c + h / 2], radius=4, fill=rgba(colour, 0.16),
                            outline=rgba(colour, 0.7))
        d.text((x + w / 2, c), text, fill=tuple(colour), font=font, anchor="mm")


__all__ = [
    "S", "BG", "PANEL", "LINE", "LINE_STRONG", "CYAN", "CYAN_SOFT", "TEAL", "TEAL_TEXT", "TEXT",
    "BRIGHT", "MUTED", "DIM", "LONG", "SHORT", "STOP", "AMBER", "SIDE_COLOUR", "BRAND_FONT_FILES",
    "brand_font", "rgba", "KitDraw", "new_canvas", "finish", "fit", "clip", "ground", "frame", "owl",
    "brand", "badge", "chip", "direction_box", "panel", "level_tile", "tag", "footer", "Plot",
    "chart_box", "candles", "step_line", "level_line", "zone", "level_chips", "pillow_available",
]
