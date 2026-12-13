"""The chart-pattern signal card as a PNG, for Telegram.

Draws the card model from :func:`bot.patterns.view.card_view` in the
approved RUNECLAW signal-card design (12 Dec 2026): layout ``"A"`` portrait
1080x1350, the Telegram default, and layout ``"B"`` square 1080x1080. The
website draws the same model as HTML (``app/public/js/pattern-cards.js``).

PAPER ONLY. The card has no prices: levels are R multiples from the entry
(``E``), targets always ``+xR``, the stop always ``−1.0R``. It is a picture;
nothing on it is a button.

How it is drawn. Like ``card_theme``: the layout is written in the design's
own pixels and drawn ``S`` times larger through :class:`card_theme.Draw`,
then scaled down to 1080 wide. Every string crosses
``PIL.ImageDraw.ImageDraw.text`` once, whole, with its fill, so
``tests/png_text.py`` reads the card as the strings it says. Letter-spacing
(the design tracks its capitals) is a property of the font object handed to
that call (:class:`TrackedFont`), so a tracked string is still one call.

Fonts: Orbitron, Chakra Petch and JetBrains Mono (SIL OFL 1.1), vendored
unmodified in ``fonts/`` with their licences; Inter for the check mark.
"""
from __future__ import annotations

import io
import math
import os
from typing import Any, Dict, List, Optional, Sequence, Tuple

from bot.formatters import card_theme
from bot.formatters.card_theme import S

_HERE = os.path.dirname(os.path.abspath(__file__))
FONT_DIR = os.path.join(_HERE, "fonts")
_ROOT = os.path.dirname(os.path.dirname(_HERE))
#: The website's own owl, the same bytes the design bundle ships.
OWL_PATH = os.path.join(_ROOT, "app", "public", "mascot", "runeclaw_owl_round.webp")

SIZES = {"A": (1080, 1350), "B": (1080, 1080)}

# ── Palette (design lib/base.css :root) ─────────────────────────────────────
GROUND = (3, 7, 12)
PANEL = (8, 20, 31)
CYAN = (63, 224, 242)
CYAN_SOFT = (143, 238, 251)
TEAL = (45, 212, 191)
TEXT = (233, 246, 251)
MUTED = (138, 166, 182)
DIM = (95, 124, 140)
LONG = (53, 224, 168)
SHORT = (255, 107, 129)
STOP = (255, 93, 115)
AMBER = (245, 196, 81)
LINE_RGB = (56, 214, 232)
BRAND_WHITE = (242, 251, 255)
VOL_TEXT = (127, 240, 223)
LABEL_TEXT = (191, 233, 242)
ZONE_TEXT = (255, 154, 168)


def _a(rgb: Sequence[int], alpha: float) -> Tuple[int, int, int, int]:
    return (int(rgb[0]), int(rgb[1]), int(rgb[2]), int(round(alpha * 255)))


LINE = _a(LINE_RGB, .22)
LINE_STRONG = _a(LINE_RGB, .5)

# ── Fonts ──────────────────────────────────────────────────────────────────
_FILES = {
    "orbitron": ("Orbitron-VariableFont_wght.ttf", 700),
    "chakra": ("ChakraPetch-Regular.ttf", None),
    "chakra-medium": ("ChakraPetch-Medium.ttf", None),
    "chakra-semibold": ("ChakraPetch-SemiBold.ttf", None),
    "mono": ("JetBrainsMono-VariableFont_wght.ttf", 600),
    "mono-bold": ("JetBrainsMono-VariableFont_wght.ttf", 700),
    "inter": ("Inter-SemiBold.otf", None),
}
_DEJAVU = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


def font_path(family: str) -> str:
    """The vendored file a family is drawn from."""
    return os.path.join(FONT_DIR, _FILES[family][0])


def _tracked_font_class():
    from PIL import ImageFont

    class TrackedFont(ImageFont.FreeTypeFont):
        """A FreeType font that adds ``tracking`` pixels after every glyph,
        as CSS ``letter-spacing`` does, inside ``getmask2``, so Pillow's own
        ``ImageDraw.text`` draws a tracked string in one call."""

        tracking: float = 0.0

        def getlength(self, text, *args, **kwargs):  # type: ignore[override]
            return super().getlength(text, *args, **kwargs) + self.tracking * len(text)

        def getbbox(self, text, *args, **kwargs):  # type: ignore[override]
            x0, y0, x1, y1 = super().getbbox(text, *args, **kwargs)
            return x0, y0, x1 + self.tracking * max(0, len(text) - 1), y1

        def getmask2(self, text, mode="", direction=None, features=None, language=None,  # type: ignore[override]
                     stroke_width=0, anchor=None, ink=0, start=None, *args, **kwargs):
            if not self.tracking or len(text) <= 1:
                return super().getmask2(text, mode, direction, features, language, stroke_width,
                                        anchor, ink, start, *args, **kwargs)
            from PIL import Image
            pen = (start or (0.0, 0.0))[0]
            parts = []
            for ch in text:
                frac = pen - math.floor(pen)
                m, off = super().getmask2(ch, mode, direction, features, language, stroke_width,
                                          anchor, ink, (frac, 0.0), *args, **kwargs)
                parts.append((m, int(math.floor(pen)) + off[0], off[1]))
                pen += super().getlength(ch) + self.tracking
            x0 = min(p[1] for p in parts)
            y0 = min(p[2] for p in parts)
            x1 = max(p[1] + p[0].size[0] for p in parts)
            y1 = max(p[2] + p[0].size[1] for p in parts)
            mmode = parts[0][0].mode
            canvas = Image.new(mmode, (max(1, x1 - x0), max(1, y1 - y0)), 0)
            for m, px, py in parts:
                if m.size[0] and m.size[1]:
                    piece = Image.new(mmode, m.size)
                    piece.im = m
                    canvas.paste(piece, (px - x0, py - y0), piece if mmode == "L" else None)
            return canvas.im, (x0, y0)

    return TrackedFont


_TRACKED: Any = None
_FONTS: Dict[Tuple[str, float, float], Any] = {}


def face(family: str, size: float, tracking_em: float = 0.0, *, scale: int = S):
    """``family`` at ``size`` design pixels, ``tracking_em`` letter-spacing,
    loaded at ``scale`` device pixels per design pixel."""
    global _TRACKED
    key = (family, round(size * scale, 2), round(tracking_em, 3))
    hit = _FONTS.get(key)
    if hit is not None:
        return hit
    if _TRACKED is None:
        _TRACKED = _tracked_font_class()
    px = max(1, int(round(size * scale)))
    name, weight = _FILES[family]
    try:
        f = _TRACKED(os.path.join(FONT_DIR, name), px)
        if weight is not None:
            f.set_variation_by_axes([weight])
    except (OSError, ValueError):
        try:
            f = _TRACKED(_DEJAVU, px)
        except OSError:
            from PIL import ImageFont
            f = ImageFont.load_default()
    if hasattr(f, "tracking"):
        f.tracking = tracking_em * size * scale
    _FONTS[key] = f
    return f


def text_width(text: str, family: str, size: float, tracking_em: float = 0.0) -> float:
    """Width in design pixels, trailing letter-spacing included (as CSS)."""
    f = face(family, size, tracking_em)
    return float(f.getlength(text)) / S


# ── Name fitting (the design's fitName) ─────────────────────────────────────
_NAME_BOX = {
    # max size, min single-line size, max two-line size, box height
    "A": (76, 54, 48, 104),
    "B": (40, 30, 36, 92),
}


def _name_box_width(layout: str, dir_word: str = "SHORT") -> float:
    if layout == "B":
        return 1080 - 48 * 2 - 548 - 22 - 20 * 2 - 2
    return 960 - 24 - _dir_box_a_width(dir_word)


def fit_name(name: str, layout: str, dir_word: str = "SHORT") -> Tuple[List[str], int]:
    """The lines and the size the pattern name is drawn in: one line from the
    largest size down, else two lines split where the longer half is
    shortest, as the design's ``fitName`` does."""
    max_size, min_single, max_two, box_h = _NAME_BOX[layout]
    width = _name_box_width(layout, dir_word)
    for s in range(max_size, min_single - 1, -2):
        if text_width(name, "orbitron", s, .02) <= width:
            return [name], s
    words = name.split(" ")
    if len(words) < 2:
        return [name], min_single
    best: Optional[Tuple[str, str]] = None
    best_m = 0
    for i in range(1, len(words)):
        a, b = " ".join(words[:i]), " ".join(words[i:])
        m = max(len(a), len(b))
        if best is None or m < best_m:
            best, best_m = (a, b), m
    assert best is not None
    for s in range(max_two, 19, -1):
        if (max(text_width(best[0], "orbitron", s, .02), text_width(best[1], "orbitron", s, .02)) <= width
                and 2 * s * 1.04 <= box_h):
            return [best[0], best[1]], s
    return [best[0], best[1]], 20


# ── Drawing helpers ─────────────────────────────────────────────────────────

class _Draw(card_theme.Draw):
    """card_theme's scaled Draw, blending RGBA fills onto the RGB card."""

    def __init__(self, image):
        from PIL import ImageDraw
        self.image = image
        self.d = ImageDraw.Draw(image, "RGBA")

    def text_at(self, x: float, baseline: float, text: str, fill, f) -> None:
        """``text`` with its left edge at ``x`` and its baseline at ``baseline``."""
        self.d.text((x * S, baseline * S), text, fill=fill, font=f, anchor="ls")

    def text_right(self, right: float, baseline: float, text: str, fill, f) -> float:
        w = float(f.getlength(text)) / S
        self.text_at(right - w, baseline, text, fill, f)
        return w

    def text_center(self, cx: float, baseline: float, text: str, fill, f) -> float:
        w = float(f.getlength(text)) / S
        self.text_at(cx - w / 2, baseline, text, fill, f)
        return w


def _box(xy: Sequence[float]) -> Tuple[int, int, int, int]:
    return tuple(int(round(v * S)) for v in xy)  # type: ignore[return-value]


def _mask_rounded(size: Tuple[int, int], radius: float):
    from PIL import Image, ImageDraw
    m = Image.new("L", size, 0)
    ImageDraw.Draw(m).rounded_rectangle([0, 0, size[0] - 1, size[1] - 1], radius=int(radius * S), fill=255)
    return m


def _gradient(size: Tuple[int, int], c0, c1, angle: str = "180"):
    """An RGBA image going from ``c0`` to ``c1`` (each RGBA) at a CSS angle:
    ``180`` top to bottom, ``90`` left to right, ``135`` top-left to
    bottom-right."""
    from PIL import Image
    w, h = max(1, size[0]), max(1, size[1])
    if angle == "90":
        t = Image.linear_gradient("L").rotate(90).transpose(Image.Transpose.FLIP_LEFT_RIGHT).resize((w, h))
    elif angle == "135":
        seed = Image.new("L", (2, 2))
        seed.putdata([0, 128, 128, 255])
        t = seed.resize((w, h), Image.Resampling.BILINEAR)
    else:
        t = Image.linear_gradient("L").resize((w, h))
    # Interpolate in premultiplied space, as CSS does: a faint bright stop
    # mixed with a dense dark one must not pass through a bright mid-tone.
    a0, a1 = float(c0[3]) / 255.0, float(c1[3]) / 255.0

    def alpha_at(v: int) -> float:
        k = v / 255.0
        return (1 - k) * a0 + k * a1

    def channel(i: int):
        def f(v: int) -> int:
            k = v / 255.0
            al = alpha_at(v)
            if al <= 0:
                return 0
            return int(round(((1 - k) * a0 * c0[i] + k * a1 * c1[i]) / al))
        return [f(v) for v in range(256)]

    bands = [t.point(channel(i)) for i in range(3)]
    bands.append(t.point([int(round(alpha_at(v) * 255)) for v in range(256)]))
    return Image.merge("RGBA", bands)


def _over(img, layer, xy: Tuple[int, int], mask=None) -> None:
    """Composite an RGBA ``layer`` over the RGB ``img`` at device ``xy``."""
    from PIL import Image, ImageChops
    x, y = xy
    w, h = layer.size
    region = img.crop((x, y, x + w, y + h)).convert("RGBA")
    if mask is not None:
        alpha = ImageChops.multiply(layer.getchannel("A"), mask)
        layer = layer.copy()
        layer.putalpha(alpha)
    region = Image.alpha_composite(region, layer)
    img.paste(region.convert("RGB"), (x, y))


def _panel(img, box, radius: float, fill=None, *, grad=None, outline=None, width: float = 1.0) -> None:
    """A rounded panel: a flat RGBA ``fill`` or a ``grad`` (c0, c1, angle),
    and an ``outline``."""
    from PIL import Image
    x0, y0, x1, y1 = _box(box)
    size = (x1 - x0, y1 - y0)
    if grad is not None:
        layer = _gradient(size, grad[0], grad[1], grad[2])
    else:
        layer = Image.new("RGBA", size, tuple(fill) if fill else (0, 0, 0, 0))
    _over(img, layer, (x0, y0), _mask_rounded(size, radius))
    if outline is not None:
        d = _Draw(img)
        d.d.rounded_rectangle([x0, y0, x1 - 1, y1 - 1], radius=int(radius * S), outline=tuple(outline),
                              width=max(1, int(round(width * S))))


def _glow(img, box, radius: float, color, alpha: float, blur: float) -> None:
    """A soft box-shadow around ``box``: CSS ``0 0 <2*blur>px``."""
    from PIL import Image, ImageDraw, ImageFilter
    pad = int(blur * 3 * S)
    x0, y0, x1, y1 = _box(box)
    w, h = x1 - x0 + 2 * pad, y1 - y0 + 2 * pad
    m = Image.new("L", (w, h), 0)
    ImageDraw.Draw(m).rounded_rectangle([pad, pad, w - pad, h - pad], radius=int(radius * S), fill=255)
    m = m.filter(ImageFilter.GaussianBlur(blur * S))
    m = m.point(lambda v: int(v * alpha))
    layer = Image.new("RGBA", (w, h), tuple(color[:3]) + (255,))
    layer.putalpha(m)
    _over(img, layer, (x0 - pad, y0 - pad))


def _background(img, W: int, H: int, short: bool) -> None:
    from PIL import Image
    w, h = W * S, H * S
    base = Image.new("RGBA", (w, h))
    top, mid, bot = (5, 12, 20, 255), (3, 7, 12, 255), (2, 5, 8, 255)
    cut = int(h * .6)
    base.paste(_gradient((w, cut), top, mid), (0, 0))
    base.paste(_gradient((w, h - cut), mid, bot), (0, cut))

    def glow(cx: float, cy: float, rx: float, ry: float, rgb, alpha: float) -> None:
        rad = Image.radial_gradient("L")  # 0 at the centre, 128 at radius 128

        def ramp(v: int) -> int:
            d = v / 128.0
            return int(max(0.0, 1.0 - d / .65) * alpha * 255)

        m = rad.point(ramp).resize((int(2 * rx * S), int(2 * ry * S)), Image.Resampling.BILINEAR)
        layer = Image.new("RGBA", m.size, tuple(rgb) + (255,))
        layer.putalpha(m)
        canvas = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        canvas.paste(layer, (int((cx - rx) * S), int((cy - ry) * S)))
        base.alpha_composite(canvas)

    glow(W * .85, -H * .05, 900, 600, (40, 200, 230), .18 if short else .20)
    if short:
        glow(W * 1.05, H * 1.05, 700, 500, SHORT, .11)
    else:
        glow(-W * .10, H * 1.05, 700, 500, TEAL, .12)
    # The faint grid, masked to an ellipse around the upper middle.
    from PIL import ImageDraw
    grid = Image.new("L", (w, h), 0)
    gd = ImageDraw.Draw(grid)
    step = 54 * S
    for gx in range(0, w, step):
        gd.rectangle([gx, 0, gx + S - 1, h], fill=255)
    for gy in range(0, h, step):
        gd.rectangle([0, gy, w, gy + S - 1], fill=255)
    rad = Image.radial_gradient("L")

    def gmask(v: int) -> int:
        d = v / 181.0  # farthest-corner ellipse, as CSS's default
        if d <= .30:
            k = 1.0
        elif d >= .85:
            k = 0.0
        else:
            k = 1.0 - (d - .30) / .55
        return int(k * .045 * .55 * 255 * 1.6)

    fade = rad.point(gmask).resize((w, h), Image.Resampling.BILINEAR)
    from PIL import ImageChops
    gl = Image.new("RGBA", (w, h), CYAN + (255,))
    gl.putalpha(ImageChops.multiply(grid, fade))
    base.alpha_composite(gl)
    img.paste(base.convert("RGB"), (0, 0))


def _frame(img, W: int, H: int) -> None:
    d = _Draw(img)
    d.d.rounded_rectangle([20 * S, 20 * S, (W - 20) * S - 1, (H - 20) * S - 1], radius=28 * S,
                          outline=LINE, width=S)
    col = _a(CYAN, .8)
    r = 28 * S
    leg = 32 * S
    wd = 2 * S
    x0, y0, x1, y1 = 19 * S, 19 * S, (W - 19) * S, (H - 19) * S
    for (cx, cy, start) in ((x0, y0, 180), (x1 - 2 * r, y0, 270), (x0, y1 - 2 * r, 90), (x1 - 2 * r, y1 - 2 * r, 0)):
        d.d.arc([cx, cy, cx + 2 * r, cy + 2 * r], start, start + 90, fill=col, width=wd)
    # Short straight legs beyond each arc, to the design's 32px.
    ext = leg - r
    if ext > 0:
        d.d.line([(x0 + r, y0 + wd // 2), (x0 + r + ext, y0 + wd // 2)], fill=col, width=wd)
        d.d.line([(x0 + wd // 2, y0 + r), (x0 + wd // 2, y0 + r + ext)], fill=col, width=wd)
        d.d.line([(x1 - r - ext, y0 + wd // 2), (x1 - r, y0 + wd // 2)], fill=col, width=wd)
        d.d.line([(x1 - wd // 2, y0 + r), (x1 - wd // 2, y0 + r + ext)], fill=col, width=wd)
        d.d.line([(x0 + r, y1 - wd // 2), (x0 + r + ext, y1 - wd // 2)], fill=col, width=wd)
        d.d.line([(x0 + wd // 2, y1 - r - ext), (x0 + wd // 2, y1 - r)], fill=col, width=wd)
        d.d.line([(x1 - r - ext, y1 - wd // 2), (x1 - r, y1 - wd // 2)], fill=col, width=wd)
        d.d.line([(x1 - wd // 2, y1 - r - ext), (x1 - wd // 2, y1 - r)], fill=col, width=wd)


_OWL_CACHE: Dict[int, Any] = {}


def _owl(img, x: float, y: float, size: float, ring_inset: float) -> None:
    from PIL import Image, ImageDraw, ImageFilter
    cx, cy = x + size / 2, y + size / 2
    rr = size / 2 + ring_inset
    _glow(img, (cx - rr, cy - rr, cx + rr, cy + rr), rr, CYAN, .35, 14)
    px = int(round(size * S))
    if px not in _OWL_CACHE:
        loaded = None
        try:
            with Image.open(OWL_PATH) as src:
                loaded = src.convert("RGBA").resize((px, px), Image.Resampling.LANCZOS)
        except (OSError, ValueError):
            loaded = None   # no owl file: the ring is drawn without it
        _OWL_CACHE[px] = loaded
    owl = _OWL_CACHE[px]
    if owl is not None:
        halo = owl.getchannel("A").filter(ImageFilter.GaussianBlur(7 * S)).point(lambda v: int(v * .35))
        hl = Image.new("RGBA", owl.size, CYAN + (255,))
        hl.putalpha(halo)
        _over(img, hl, (int(x * S), int(y * S)))
        _over(img, owl, (int(x * S), int(y * S)))
    d = ImageDraw.Draw(img, "RGBA")
    d.ellipse([(cx - rr) * S, (cy - rr) * S, (cx + rr) * S, (cy + rr) * S], outline=_a(CYAN, .55),
              width=max(1, int(round(1.5 * S))))


def _ascent(f) -> float:
    try:
        return float(f.getmetrics()[0]) / S
    except Exception:
        return float(getattr(f, "size", 12)) / S


def _baseline_for_center(f, cy: float, text: str = "H") -> float:
    """The baseline that centres capitals of ``f`` on ``cy``."""
    try:
        _x0, top, _x1, bottom = f.getbbox(text, anchor="ls")
        return cy - float(top + bottom) / 2 / S
    except Exception:
        return cy + _ascent(f) / 3


def _badge(img, d: _Draw, right: float, cy: float, text: str, size: float, pad_x: float,
           pad_y: float, *, paper: bool) -> float:
    """A pill badge right-aligned at ``right``, centred on ``cy``; its width."""
    f = face("chakra-semibold", size, .16)
    label = text.upper()
    w = float(f.getlength(label)) / S + 2 * pad_x
    h = size * 1.25 + 2 * pad_y
    box = (right - w, cy - h / 2, right, cy + h / 2)
    if paper:
        _panel(img, box, h / 2, _a(AMBER, .08), outline=_a(AMBER, .55))
        color = AMBER
    else:
        _panel(img, box, h / 2, _a(CYAN, .07), outline=LINE_STRONG)
        color = CYAN_SOFT
    d.text_at(right - w + pad_x, _baseline_for_center(f, cy), label, color, f)
    return w


def _fit_badge_size(text: str, size: float, room: float, pad_x: float) -> float:
    s = size
    while s > 11 and text_width(text.upper(), "chakra-semibold", s, .16) + 2 * pad_x > room:
        s -= .5
    return s


def _arrow(img, x: float, cy: float, aw: float, ah: float, up: bool, color) -> None:
    d = _rgba_draw(img)
    if up:
        pts = [(x, cy + ah / 2), (x + 2 * aw, cy + ah / 2), (x + aw, cy - ah / 2)]
    else:
        pts = [(x, cy - ah / 2), (x + 2 * aw, cy - ah / 2), (x + aw, cy + ah / 2)]
    d.polygon([(px * S, py * S) for px, py in pts], fill=tuple(color))


def _rgba_draw(img):
    """An ``ImageDraw`` that blends RGBA fills onto the RGB card."""
    from PIL import ImageDraw
    return ImageDraw.Draw(img, "RGBA")


def _gradient_text(img, x: float, baseline: float, text: str, f) -> None:
    """Text filled with the design's white to pale-cyan gradient. Drawn once
    through ``ImageDraw.text`` (white) on a layer, then tinted."""
    from PIL import Image, ImageDraw
    w = int(f.getlength(text)) + 8 * S
    asc, desc = f.getmetrics()
    h = asc + desc + 4 * S
    layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    ImageDraw.Draw(layer).text((4 * S, asc + 2 * S), text, fill=(255, 255, 255), font=f, anchor="ls")
    shade = _gradient((w, h), (255, 255, 255, 255), (159, 240, 251, 255), "135")
    shade.putalpha(layer.getchannel("A"))
    _over(img, shade, (int(round(x * S)) - 4 * S, int(round(baseline * S)) - asc - 2 * S))


def _two_tone(img, x: float, baseline: float, text: str, split: int, f, head_rgb, rest_rgb) -> None:
    """``text`` drawn once in ``rest_rgb``; its first ``split`` characters
    are then recoloured ``head_rgb``."""
    from PIL import Image, ImageDraw
    w = int(f.getlength(text)) + 8 * S
    asc, desc = f.getmetrics()
    h = asc + desc + 4 * S
    layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    ImageDraw.Draw(layer).text((4 * S, asc + 2 * S), text, fill=tuple(rest_rgb), font=f, anchor="ls")
    if split:
        cut = 4 * S + int(round(f.getlength(text[:split])))
        head = Image.new("RGBA", (cut, h), tuple(head_rgb) + (255,))
        head.putalpha(layer.getchannel("A").crop((0, 0, cut, h)))
        layer.paste(head, (0, 0))
    _over(img, layer, (int(round(x * S)) - 4 * S, int(round(baseline * S)) - asc - 2 * S))


# ── The chart ───────────────────────────────────────────────────────────────

_CHART_OPTS = {
    "A": dict(padL=22, labW=146, frac=.7, volH=58, topPad=46, lblFont=15, chipFont=18, wickW=2,
              callFont=15, callLs=1.6, callArrow=True),
    "B": dict(padL=16, labW=124, frac=.72, volH=56, topPad=8, lblFont=13, chipFont=15.5, wickW=1.6,
              callFont=12, callLs=.8, callArrow=False),
}
_TONES = {"cyan": CYAN, "amber": AMBER, "muted": CYAN_SOFT}


def _dashed(d, x0: float, x1: float, y: float, color, width: float, dash: Tuple[float, float]) -> None:
    on, off = dash
    x = x0
    while x < x1:
        e = min(x1, x + on)
        d.line([(x * S, y * S), (e * S, y * S)], fill=color, width=max(1, int(round(width * S))))
        x = e + off


def clear_of(x: float, w: float, baseline: float, size: float, box: Tuple[float, float, float, float],
             lo: float, hi: float) -> float:
    """The centre for a label ``w`` wide, centred on ``x`` at ``baseline``,
    that does not overlap ``box`` (x0, y0, x1, y1).

    Unchanged when it does not overlap; otherwise moved left or right,
    whichever is the shorter move, and kept inside [lo, hi]. The web card
    (``clearOf`` in app/public/js/pattern-cards.js) asks the same question.
    """
    top, bottom = baseline - size * 0.8, baseline + 2
    x0, y0, x1, y1 = box
    if bottom < y0 or top > y1 or x + w / 2 < x0 or x - w / 2 > x1:
        return x
    left = x0 - 6 - w / 2
    right = x1 + 6 + w / 2
    nx = left if x - left <= right - x else right
    return min(max(nx, lo + w / 2), hi - w / 2)


def _dashed_seg(d, a, b, color, width: float, dash: Tuple[float, float]) -> None:
    (xa, ya), (xb, yb) = a, b
    length = math.hypot(xb - xa, yb - ya)
    if length <= 0:
        return
    ux, uy = (xb - xa) / length, (yb - ya) / length
    on, off = dash
    t = 0.0
    while t < length:
        e = min(length, t + on)
        d.line([((xa + ux * t) * S, (ya + uy * t) * S), ((xa + ux * e) * S, (ya + uy * e) * S)],
               fill=color, width=max(1, int(round(width * S))))
        t = e + off


def _chart(card: Dict[str, Any], layout: str, W: float, H: float):
    """The chart panel's picture at ``W`` x ``H`` design pixels (RGB)."""
    from PIL import Image
    o = _CHART_OPTS[layout]
    ch = card["chart"]
    long_ = card["direction"] == "long"
    bars = ch["bars"]
    xb = ch["breakout_index"]
    img = _gradient((int(W * S), int(H * S)), _a((10, 26, 40), .9), _a((5, 12, 20), .95)).convert("RGBA")
    flat = Image.new("RGBA", img.size, PANEL + (255,))
    flat.alpha_composite(img)
    img = flat.convert("RGB")
    d = _rgba_draw(img)
    padL, plotR = o["padL"], W - o["labW"]
    barW = (o["frac"] * (plotR - padL)) / (xb + .5)

    def cx(x: float) -> float:
        return float(padL + (x + .5) * barW)

    xbC = cx(xb)
    bodyW = max(4.0, barW * .58)
    E, Sv, tps = ch["entry"], ch["stop"], ch["targets"]
    vals = [E, Sv] + list(tps)
    for b in bars:
        vals += [b["h"], b["l"]]
    for ln in ch["lines"]:
        vals += [ln["a"][1], ln["b"][1]]
    hi, lo = max(vals), min(vals)
    if hi - lo <= 0:
        hi, lo = hi + 1, lo - 1
    pad = 26
    plotTop = o["topPad"] + pad
    plotBot = H - o["volH"] - 20 - pad
    sc = (plotBot - plotTop) / (hi - lo)

    def Y(v: float) -> float:
        return float(plotTop + (hi - v) * sc)

    # grid
    g = 46
    gx = 0.0
    while gx <= W:
        d.line([(gx * S, 0), (gx * S, H * S)], fill=_a(CYAN, .07), width=1)
        gx += g
    gy = 0.0
    while gy <= H:
        d.line([(0, gy * S), (W * S, gy * S)], fill=_a(CYAN, .07), width=1)
        gy += g
    # profit and loss zones
    zt, zb = sorted((Y(E), Y(tps[2])))
    zone = _gradient((max(1, int((plotR - xbC) * S)), max(1, int((zb - zt) * S))),
                     _a(LONG, .22 if long_ else .05), _a(LONG, .05 if long_ else .22))
    _over(img, zone, (int(xbC * S), int(zt * S)))
    lt, lb = sorted((Y(E), Y(Sv)))
    lzone = _gradient((max(1, int((plotR - xbC) * S)), max(1, int((lb - lt) * S))),
                      _a(STOP, .04 if long_ else .2), _a(STOP, .2 if long_ else .04))
    _over(img, lzone, (int(xbC * S), int(lt * S)))
    d = _rgba_draw(img)
    t = _Draw(img)
    # level lines
    for tp in tps:
        _dashed(d, xbC - 14, plotR, Y(tp), _a(LONG, .85), 2, (8, 7))
    _dashed(d, cx(max(0, xb - 2)), plotR, Y(Sv), _a(STOP, .9), 2, (8, 7))
    d.line([(cx(max(0, xb - 8)) * S, Y(E) * S), (plotR * S, Y(E) * S)], fill=CYAN + (255,),
           width=int(round(2.5 * S)))
    # candles
    for i, b in enumerate(bars):
        up = b["c"] >= b["o"]
        col = (LONG if up else STOP) + (255,)
        x = cx(i)
        d.line([(x * S, Y(b["h"]) * S), (x * S, Y(b["l"]) * S)], fill=col,
               width=max(1, int(round(o["wickW"] * S))))
        top, bot = Y(max(b["o"], b["c"])), Y(min(b["o"], b["c"]))
        d.rectangle([(x - bodyW / 2) * S, top * S, (x + bodyW / 2) * S, (top + max(2.0, bot - top)) * S], fill=col)
    # pattern lines
    for ln in ch["lines"]:
        a = (cx(ln["a"][0]), Y(ln["a"][1]))
        b = (cx(ln["b"][0]), Y(ln["b"][1]))
        rgb = _TONES.get(ln["tone"], CYAN)
        if ln["style"] == "dash":
            _dashed_seg(d, a, b, _a(rgb, .6), 2.4, (5, 6))
        else:
            d.line([(a[0] * S, a[1] * S), (b[0] * S, b[1] * S)], fill=rgb + (255,), width=int(round(2.4 * S)))
    # the volume caption's place, worked out before the pivot labels so that
    # a label under a low is not drawn across it
    base = H - 16
    vt = card["volume"]["chart_text"]
    vf = face("chakra", o["lblFont"] - 1, 1.3 / (o["lblFont"] - 1))
    vtw = float(vf.getlength(vt)) / S
    tall = 0.0
    for i, b in enumerate(bars):
        if xbC - barW - vtw - 6 < cx(i) < xbC - barW + 2:
            tall = max(tall, b["v"] * o["volH"])
    cap_base = base - max(22.0, tall + 8)
    cap = (xbC - barW - vtw, cap_base - (o["lblFont"] - 1) * 0.8, xbC - barW, cap_base + 2)
    # pivot labels
    lf = face("chakra-semibold", o["lblFont"], 1.4 / o["lblFont"])
    for p in ch["pivots"]:
        dy = 22 if p["below"] else -12
        yl = Y(p["y"]) + dy + 5
        lx_ = clear_of(cx(p["x"]), float(lf.getlength(p["label"])) / S, yl, o["lblFont"], cap, padL, plotR)
        t.text_center(lx_, yl, p["label"], LABEL_TEXT, lf)
    # breakout marker and callout
    ey = Y(E)
    d.ellipse([(xbC - 13) * S, (ey - 13) * S, (xbC + 13) * S, (ey + 13) * S], outline=_a(CYAN, .75), width=2 * S)
    d.ellipse([(xbC - 5) * S, (ey - 5) * S, (xbC + 5) * S, (ey + 5) * S], fill=CYAN + (255,))
    call = card["callout"]["word"]
    if o["callArrow"] and card["callout"]["arrow"]:
        call += " " + card["callout"]["arrow"]
    cf = face("chakra-semibold", o["callFont"], o["callLs"] / o["callFont"])
    t.text_at(xbC + 18, ey - 12 if long_ else ey + 26, call, CYAN_SOFT, cf)
    # level chips, with the design's collision avoidance
    items: List[Dict[str, Any]] = [
        {"y": Y(tp), "text": f"TP{i + 1} {card['levels']['targets'][i]}", "k": "tp"} for i, tp in enumerate(tps)]
    items += [{"y": Y(E), "text": "ENTRY " + card["levels"]["entry"], "k": "e"},
              {"y": Y(Sv), "text": "STOP " + card["levels"]["stop"], "k": "st"}]
    items.sort(key=lambda it: it["y"])
    gap = 33
    for i, it in enumerate(items):
        it["cy"] = it["y"]
        if i and it["cy"] < items[i - 1]["cy"] + gap:
            it["cy"] = items[i - 1]["cy"] + gap
    max_y = H - o["volH"] - 40
    for i in range(len(items) - 1, -1, -1):
        lim = max_y if i == len(items) - 1 else items[i + 1]["cy"] - gap
        if items[i]["cy"] > lim:
            items[i]["cy"] = lim
    cols = {"tp": ((11, 42, 34), LONG, LONG), "e": ((7, 36, 44), CYAN, CYAN_SOFT),
            "st": ((42, 14, 22), STOP, (255, 125, 143))}
    lx = plotR + 6
    lw = W - lx - 6
    chip_f = face("mono", o["chipFont"])
    for it in items:
        bg, stroke, fg = cols[it["k"]]
        if abs(it["cy"] - it["y"]) > 1:
            d.line([(plotR * S, it["y"] * S), (lx * S, it["cy"] * S)], fill=_a(stroke, .6), width=S)
        d.rounded_rectangle([lx * S, (it["cy"] - 15) * S, (lx + lw) * S, (it["cy"] + 15) * S], radius=7 * S,
                            fill=bg + (255,), outline=_a(stroke, .7), width=S)
        t.text_center(lx + lw / 2, it["cy"] + 6.5 * o["chipFont"] / 18, it["text"], fg, chip_f)
    # volume strip
    d.line([(padL * S, base * S), (plotR * S, base * S)], fill=_a(CYAN, .18), width=S)
    confirmed = card["volume"]["confirmed"]
    for i, b in enumerate(bars):
        hl = i == xb and confirmed
        h = max(3.0, b["v"] * o["volH"])
        fill = _a(TEAL, 1) if hl else _a(DIM, .5)
        x = cx(i)
        d.rectangle([(x - bodyW / 2) * S, (base - h) * S, (x + bodyW / 2) * S, base * S], fill=fill)
    t.text_right(xbC - barW, cap_base, vt, VOL_TEXT if confirmed else AMBER, vf)
    return img


def _paste_chart(img, card, layout: str, box: Tuple[float, float, float, float], radius: float,
                 svg_top: float) -> None:
    x0, y0, x1, y1 = box
    chart = _chart(card, layout, x1 - x0 - 2, y1 - svg_top - 1)
    panel = _gradient((int((x1 - x0) * S), int((y1 - y0) * S)), _a((10, 26, 40), .9), _a((5, 12, 20), .95))
    m = _mask_rounded(panel.size, radius)
    _over(img, panel, (int(x0 * S), int(y0 * S)), m)
    # The chart is clipped by the panel's own rounded corners.
    top = int(round((svg_top - y0) * S))
    clip = m.crop((S, top, S + chart.size[0], top + chart.size[1]))
    img.paste(chart, (int(x0 * S) + S, int(svg_top * S)), clip)
    _rgba_draw(img).rounded_rectangle(_box(box), radius=int(radius * S), outline=LINE, width=S)


# ── Shared pieces ───────────────────────────────────────────────────────────

def _dir_box_a_width(dir_word: str) -> float:
    return 30 * 2 + 36 + 14 + max(text_width("DIRECTION", "chakra", 17, .2),
                                  text_width(dir_word, "orbitron", 44, .1))


def _dir_style(long_: bool):
    if long_:
        return dict(border=_a(LONG, .7), grad=(_a(LONG, .22), _a(LONG, .06), "135"), glow=(LONG, .18),
                    text=LONG, sub=(167, 243, 216))
    return dict(border=_a(SHORT, .75), grad=(_a(SHORT, .22), _a(SHORT, .06), "135"), glow=(SHORT, .16),
                text=SHORT, sub=(255, 192, 202))


def _level_box(img, d: _Draw, box, kind: str, label: str, value: str, *, label_size: float,
               value_size: float, stacked: bool, square: float = 12) -> None:
    if kind == "entry":
        _panel(img, box, 16 if stacked or label_size > 23 else 14,
               grad=(_a(CYAN, .14), PANEL + (255,), "90"), outline=_a(CYAN, .55))
        dot, vcol = CYAN, CYAN_SOFT
    elif kind == "stop":
        _panel(img, box, 16 if label_size > 23 else 14,
               grad=(_a(STOP, .10), PANEL + (255,), "90"), outline=_a(STOP, .5))
        dot, vcol = STOP, STOP
    else:
        _panel(img, box, 16 if label_size > 23 else 14, PANEL + (255,), outline=LINE)
        dot, vcol = LONG, LONG
    x0, y0, x1, y1 = box
    lf = face("chakra-semibold", label_size, .08)
    vf = face("mono", value_size)
    pad = 22 if label_size > 23 else 18
    gap = 12 if label_size > 23 else 11
    if stacked:
        lb = y0 + 14 + label_size * 1.0
        cy_l = lb - label_size * .36
        _rgba_draw(img).rounded_rectangle(_box((x0 + pad, cy_l - square / 2, x0 + pad + square,
                                                    cy_l + square / 2)), radius=3 * S, fill=dot + (255,))
        d.text_at(x0 + pad + square + gap, lb, label, TEXT, lf)
        d.text_at(x0 + pad, lb + 4 + value_size * 1.05, value, vcol, vf)
        return
    cy = (y0 + y1) / 2
    _rgba_draw(img).rounded_rectangle(_box((x0 + pad, cy - square / 2, x0 + pad + square, cy + square / 2)),
                                          radius=3 * S, fill=dot + (255,))
    d.text_at(x0 + pad + square + gap, _baseline_for_center(lf, cy), label, TEXT, lf)
    d.text_right(x1 - pad, _baseline_for_center(vf, cy, "0"), value, vcol, vf)


def _check_circle(img, d: _Draw, cx: float, cy: float, dia: float, confirmed: bool, glyph: str,
                  size: float) -> None:
    color = TEAL if confirmed else AMBER
    _rgba_draw(img).ellipse(_box((cx - dia / 2, cy - dia / 2, cx + dia / 2, cy + dia / 2)), fill=color + (255,))
    f = face("inter", size)
    d.text_center(cx, _baseline_for_center(f, cy, "H"), glyph, (3, 32, 28) if confirmed else (42, 29, 0), f)


def _footer(img, d: _Draw, card, x0: float, x1: float, top: float, size: float, pad_top: float) -> None:
    _rgba_draw(img).line([(x0 * S, top * S), (x1 * S, top * S)], fill=LINE, width=S)
    left = card["footer_left"].upper()
    right = card["footer_right"].upper()
    s = size
    while s > 11:
        wl = text_width(left, "chakra", s, .12)
        wr = text_width(right, "chakra", s, .12)
        if wl + wr + 24 <= x1 - x0:
            break
        s -= .5
    f = face("chakra", s, .12)
    base = top + pad_top + s * .95
    # "RUNECLAW" leads the left side in the brand's cyan, as the design's <b>;
    # the line is still one string in one call.
    brand = card["brand"].upper()
    split = len(brand) if left.startswith(brand) else 0
    _two_tone(img, x0, base, left, split, f, CYAN_SOFT, MUTED)
    d.text_right(x1, base, right, MUTED, f)


def _brand(img, d: _Draw, x: float, cy_top: float, card, name_size: float, sub_size: float,
           sub_gap: float) -> None:
    nf = face("orbitron", name_size, .14)
    sf = face("chakra", sub_size, .22)
    nb = cy_top + name_size * .86
    d.text_at(x, nb, card["brand"].upper(), BRAND_WHITE, nf)
    d.text_at(x, nb + sub_gap + sub_size * 1.12, card["brand_sub"].upper(), CYAN, sf)


# ── Layout A: portrait 1080 x 1350 ──────────────────────────────────────────

def _layout_a(img, card) -> None:
    d = _Draw(img)
    long_ = card["direction"] == "long"
    L, R = 60.0, 1020.0
    # header
    _owl(img, L, 50, 104, 6)
    _brand(img, d, L + 104 + 18, 66, card, 38, 19, 8)
    room = R - (L + 104 + 18 + text_width(card["brand"].upper(), "orbitron", 38, .14)) - 24
    bs = _fit_badge_size(card["badge"], 18, room, 18)
    _badge(img, d, R, 102, card["badge"], bs, 18, 8, paper=True)
    # title row
    kf = face("chakra", 20, .24)
    d.text_at(L, 182 + 20, card["kicker"].upper(), MUTED, kf)
    lines, size = fit_name(card["name"].upper(), "A", card["dir_word"])
    nf = face("orbitron", size, .02)
    box_top, box_h = 210.0, 104.0
    lh = size * 1.04
    first = box_top + (box_h - lh * len(lines)) / 2
    for i, line in enumerate(lines):
        _gradient_text(img, L, first + lh * i + size * .86, line, nf)
    # chips
    chip_top, chip_h = 326.0, 46.0
    x = L
    for key, val in (("PAIR", card["pair"]), ("TF", card["timeframe"])):
        kf2 = face("chakra-medium", 18, .18)
        vf2 = face("chakra-semibold", 24, .08)
        w = 16 + kf2.getlength(key) / S + 8 + vf2.getlength(val) / S + 16
        _panel(img, (x, chip_top, x + w, chip_top + chip_h), 10, _a(CYAN, .06), outline=LINE_STRONG)
        cy = chip_top + chip_h / 2
        d.text_at(x + 16, _baseline_for_center(vf2, cy), key, MUTED, kf2)
        d.text_at(x + 16 + kf2.getlength(key) / S + 8, _baseline_for_center(vf2, cy), val, TEXT, vf2)
        x += w + 12
    # direction box (bottom-aligned with the chips)
    st = _dir_style(long_)
    dw = _dir_box_a_width(card["dir_word"])
    dbox = (R - dw, 372 - 108, R, 372)
    _glow(img, dbox, 18, st["glow"][0], st["glow"][1], 17)
    _panel(img, dbox, 18, grad=st["grad"], outline=st["border"], width=1.5)
    tf_ = face("orbitron", 44, .1)
    sf_ = face("chakra", 17, .2)
    text_w = max(sf_.getlength("DIRECTION") / S, tf_.getlength(card["dir_word"]) / S)
    tx = R - 30 - text_w
    word_base = dbox[1] + 16 + 22 + 44 * .86 + 6
    _arrow(img, tx - 14 - 36, word_base - 44 * .36, 18, 28, long_, st["text"])
    d.text_center(tx + text_w / 2, dbox[1] + 16 + 17, card["dir_label"].upper(), st["sub"], sf_)
    d.text_at(tx + (text_w - tf_.getlength(card["dir_word"]) / S) / 2, word_base, card["dir_word"], st["text"], tf_)
    # chart
    cbox = (L, 396.0, R, 914.0)
    _paste_chart(img, card, "A", cbox, 22, 397.0)
    capf = face("chakra", 17, .2)
    d.text_at(L + 22, 396 + 16 + 17, card["caption"], MUTED, capf)
    # levels
    lv = card["levels"]
    half = (R - L - 14) / 2
    _level_box(img, d, (L, 934, L + half, 1000), "entry", "ENTRY", lv["entry"], label_size=24,
               value_size=28, stacked=False)
    _level_box(img, d, (L + half + 14, 934, R, 1000), "stop", "STOP", lv["stop"], label_size=24,
               value_size=28, stacked=False)
    third = (R - L - 28) / 3
    for i, val in enumerate(lv["targets"]):
        x0 = L + i * (third + 14)
        _level_box(img, d, (x0, 1015, x0 + third, 1116), "tp", f"TP{i + 1}", val, label_size=24,
                   value_size=28, stacked=True)
    # volume tag and hit-rate tile
    vol = card["volume"]
    vf3 = face("chakra-semibold", 25, .04)
    vw = 22 + 30 + 12 + vf3.getlength(vol["text"]) / S + 22
    vbox = (L, 1133, L + vw, 1230)
    if vol["confirmed"]:
        _panel(img, vbox, 16, _a(TEAL, .09), outline=_a(TEAL, .55))
    else:
        _panel(img, vbox, 16, _a(AMBER, .08), outline=_a(AMBER, .55))
    vcy = (vbox[1] + vbox[3]) / 2
    _check_circle(img, d, L + 22 + 15, vcy, 30, vol["confirmed"], vol["icon"], 20)
    d.text_at(L + 22 + 30 + 12, _baseline_for_center(vf3, vcy), vol["text"],
              VOL_TEXT if vol["confirmed"] else AMBER, vf3)
    hbox = (vbox[2] + 14, 1133, R, 1230)
    _panel(img, hbox, 16, grad=(_a(CYAN, .12), _a(PANEL, .9), "90"), outline=_a(CYAN, .45))
    hit = card["hit"]
    hk = face("chakra", 17, .2)
    d.text_at(hbox[0] + 22, 1133 + 10 + 17, hit["kicker"].upper(), CYAN, hk)
    vbase = 1133 + 10 + 20 + 2 + 24
    if hit["pct_text"]:
        pf = face("mono-bold", 24)
        rf = face("mono", 24)
        xx = hbox[0] + 22
        d.text_at(xx, vbase, hit["pct_text"], CYAN_SOFT, pf)
        xx += pf.getlength(hit["pct_text"]) / S
        d.text_at(xx, vbase, " · ", TEXT, rf)
        xx += rf.getlength(" · ") / S
        d.text_at(xx, vbase, hit["rest_text"], TEXT, rf)
    else:
        rf = face("mono", 21)
        d.text_at(hbox[0] + 22, vbase, hit["rest_text"], TEXT, rf)
    subf = face("chakra", 14, .1)
    d.text_at(hbox[0] + 22, vbase + 3 + 17, hit["sub"].upper(), MUTED, subf)
    # footer
    _footer(img, d, card, L, R, 1271, 19, 14)


# ── Layout B: square 1080 x 1080 ────────────────────────────────────────────

def _layout_b(img, card) -> None:
    d = _Draw(img)
    long_ = card["direction"] == "long"
    L, R = 48.0, 1032.0
    # header
    _owl(img, L, 44, 84, 5)
    _brand(img, d, L + 84 + 18, 54, card, 34, 18, 5)
    brand_right = L + 84 + 18 + max(text_width(card["brand"].upper(), "orbitron", 34, .14),
                                    text_width(card["brand_sub"].upper(), "chakra", 18, .22))
    tf_text = "TF " + card["timeframe"]
    tfw = text_width(tf_text, "chakra-semibold", 17, .16) + 32
    room = R - brand_right - 24 - tfw - 10
    bs = _fit_badge_size(card["badge"], 17, room, 16)
    pw = _badge(img, d, R, 86, card["badge"], bs, 16, 8, paper=True)
    _badge(img, d, R - pw - 10, 86, tf_text, 17, 16, 8, paper=False)
    _rgba_draw(img).line([(L * S, 146 * S), (R * S, 146 * S)], fill=LINE, width=S)
    # left: chart and hit tile
    left_r = L + 548
    cbox = (L, 167.0, left_r, 795.0)
    _paste_chart(img, card, "B", cbox, 20, 198.0)
    capf = face("chakra", 15, .16)
    cap = card["caption"]
    while capf.getlength(cap) / S > 548 - 36 and len(cap) > 4:
        cap = cap[:-2] + "…"
    d.text_at(L + 18, 167 + 12 + 15, cap, MUTED, capf)
    hbox = (L, 809.0, left_r, 990.0)
    _panel(img, hbox, 18, grad=(_a(CYAN, .14), _a(PANEL, .9), "135"), outline=_a(CYAN, .45))
    hit = card["hit"]
    hk = face("chakra", 17, .2)
    if hit["pct_text"]:
        top = (hbox[1] + hbox[3]) / 2 - 50
        d.text_at(L + 20, top + 17, hit["kicker"].upper(), CYAN, hk)
        pf = face("orbitron", 46)
        nfnt = face("mono", 20)
        d.text_at(L + 20, top + 17 + 4 + 46, hit["pct_text"], CYAN_SOFT, pf)
        d.text_at(L + 20 + pf.getlength(hit["pct_text"]) / S + 16, top + 17 + 4 + 46, hit["rest_text"], TEXT, nfnt)
        d.text_at(L + 20, top + 17 + 4 + 46 + 6 + 17, hit["sub"], MUTED, face("chakra", 15, .06))
    else:
        top = (hbox[1] + hbox[3]) / 2 - 40
        d.text_at(L + 20, top + 17, hit["kicker"].upper(), CYAN, hk)
        rf = face("mono", 20)
        d.text_at(L + 20, top + 17 + 8 + 24, hit["rest_text"], TEXT, rf)
        d.text_at(L + 20, top + 17 + 8 + 24 + 10 + 15, hit["sub"], MUTED, face("chakra", 15, .06))
    # right panel
    px0, px1 = left_r + 22, R
    st = _dir_style(long_)
    head = (px0, 167.0, px1, 369.0)
    _panel(img, head, 18, grad=(_a(LONG if long_ else SHORT, .13 if long_ else .14), _a(PANEL, .9), "135"),
           outline=_a(LONG, .45) if long_ else _a(SHORT, .45))
    kf = face("chakra", 16, .24)
    d.text_at(px0 + 20, 167 + 14 + 16, card["kicker"].upper(), MUTED, kf)
    d.text_right(px1 - 20, 167 + 14 + 16, card["timeframe"], CYAN_SOFT, kf)
    lines, size = fit_name(card["name"].upper(), "B", card["dir_word"])
    nf = face("orbitron", size, .02)
    box_top, box_h = 167 + 14 + 19 + 4, 92.0
    lh = size * 1.04
    first = box_top + (box_h - lh * len(lines)) / 2
    for i, line in enumerate(lines):
        _gradient_text(img, px0 + 20, first + lh * i + size * .86, line, nf)
    prow_cy = box_top + box_h + 8 + 24
    pf2 = face("mono", 21)
    d.text_at(px0 + 20, _baseline_for_center(pf2, prow_cy), card["pair"], TEXT, pf2)
    tf_ = face("orbitron", 26, .1)
    dw = 16 + 22 + 10 + tf_.getlength(card["dir_word"]) / S + 16
    dbox = (px1 - 20 - dw, prow_cy - 24, px1 - 20, prow_cy + 24)
    _glow(img, dbox, 12, st["glow"][0], st["glow"][1], 17)
    _panel(img, dbox, 12, grad=st["grad"], outline=st["border"], width=1.5)
    _arrow(img, dbox[0] + 16, prow_cy, 11, 17, long_, st["text"])
    d.text_at(dbox[0] + 16 + 22 + 10, _baseline_for_center(tf_, prow_cy), card["dir_word"], st["text"], tf_)
    # levels
    lv = card["levels"]
    y = head[3] + 11
    unit = 87.0
    _level_box(img, d, (px0, y, px1, y + unit), "entry", "ENTRY", lv["entry"], label_size=22, value_size=25,
               stacked=False, square=11)
    y += unit + 11
    _level_box(img, d, (px0, y, px1, y + unit), "stop", "STOP", lv["stop"], label_size=22, value_size=25,
               stacked=False, square=11)
    y += unit + 11
    secf = face("chakra", 15, .22)
    d.text_at(px0 + 2, y + 2 + 15, card["targets_head"].upper(), DIM, secf)
    y += 16 + 11 - 4 + 2
    for i, val in enumerate(lv["targets"]):
        _level_box(img, d, (px0, y, px1, y + unit), "tp", f"TP{i + 1}", val, label_size=22, value_size=25,
                   stacked=False, square=11)
        y += unit + 11
    vol = card["volume"]
    vbox = (px0, y, px1, 990.0)
    if vol["confirmed"]:
        _panel(img, vbox, 14, _a(TEAL, .09), outline=_a(TEAL, .55))
    else:
        _panel(img, vbox, 14, _a(AMBER, .08), outline=_a(AMBER, .55))
    vcy = (vbox[1] + vbox[3]) / 2
    _check_circle(img, d, px0 + 18 + 14, vcy, 28, vol["confirmed"], vol["icon"], 18)
    vf = face("chakra-semibold", 22, .04)
    d.text_at(px0 + 18 + 28 + 11, _baseline_for_center(vf, vcy), vol["text"],
              VOL_TEXT if vol["confirmed"] else AMBER, vf)
    if vol["tag"]:
        tgf = face("chakra-medium", 16, .12)
        d.text_right(px1 - 18, _baseline_for_center(tgf, vcy), vol["tag"].upper(), MUTED, tgf)
    # footer
    _footer(img, d, card, L, R, 1006, 18, 13)


def render_pattern_card(card: Dict[str, Any], layout: str = "A") -> bytes:
    """The card as a PNG, 1080 px wide. ``b""`` when Pillow is missing."""
    if layout not in SIZES:
        raise ValueError(f"unknown layout {layout!r}")
    if not card_theme.pillow_available():
        return b""
    from PIL import Image
    W, H = SIZES[layout]
    img = Image.new("RGB", (W * S, H * S), GROUND)
    _background(img, W, H, card["direction"] == "short")
    _frame(img, W, H)
    if layout == "A":
        _layout_a(img, card)
    else:
        _layout_b(img, card)
    out = img.resize((W, H), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


__all__ = ["render_pattern_card", "fit_name", "font_path", "face", "text_width", "OWL_PATH", "SIZES"]
