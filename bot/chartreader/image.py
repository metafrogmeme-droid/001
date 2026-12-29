"""The picture rules for the ChartReader beta: jpg, png or webp, at most
5 MB, and nothing leaves but the pixels.

``clean`` decides the type from the file's first bytes, not from a name or a
declared MIME type, decodes it with Pillow, turns a sideways photo upright,
and encodes the pixels again into a new file. The new file has no EXIF, no
text chunk, no XMP and no colour profile, because nothing but the pixel
buffer is carried over. The hash is of the cleaned bytes: the ones the
backend is sent.
"""
from __future__ import annotations

import hashlib
import io
from dataclasses import dataclass

from PIL import Image, ImageOps

MAX_BYTES = 5 * 1024 * 1024
#: Width times height. Checked from the header, before the pixels are decoded.
MAX_PIXELS = 40_000_000

#: Pillow format name -> MIME type. The only three accepted.
FORMATS = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}

EMPTY = "empty"
TOO_LARGE = "too_large"
UNSUPPORTED = "unsupported"
UNREADABLE = "unreadable"
TOO_MANY_PIXELS = "too_many_pixels"


class ImageRefused(Exception):
    """The picture was not accepted. ``code`` says why."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class CleanImage:
    data: bytes
    mime: str
    sha256: str


def _sniff(raw: bytes) -> str:
    if raw[:3] == b"\xff\xd8\xff":
        return "JPEG"
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "PNG"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "WEBP"
    return ""


def clean(raw: bytes) -> CleanImage:
    """The picture without its metadata, or :class:`ImageRefused`."""
    if not raw:
        raise ImageRefused(EMPTY)
    if len(raw) > MAX_BYTES:
        raise ImageRefused(TOO_LARGE)
    fmt = _sniff(raw)
    if not fmt:
        raise ImageRefused(UNSUPPORTED)
    try:
        with Image.open(io.BytesIO(raw), formats=[fmt]) as img:
            if img.width * img.height > MAX_PIXELS:
                raise ImageRefused(TOO_MANY_PIXELS)
            upright = ImageOps.exif_transpose(img)
            alpha = fmt != "JPEG" and (upright.mode in ("RGBA", "LA", "PA") or "transparency" in upright.info)
            pixels = upright.convert("RGBA" if alpha else "RGB")
        # A new image from the pixel buffer alone: no info, no EXIF, no profile.
        bare = Image.frombytes(pixels.mode, pixels.size, pixels.tobytes())
        out = io.BytesIO()
        bare.save(out, fmt, **({} if fmt == "PNG" else {"quality": 90}))
    except ImageRefused:
        raise
    except Exception as exc:  # noqa: BLE001 - whatever Pillow raises, the picture did not open
        raise ImageRefused(UNREADABLE) from exc
    data = out.getvalue()
    return CleanImage(data=data, mime=FORMATS[fmt], sha256=hashlib.sha256(data).hexdigest())
