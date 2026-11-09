"""Turn an image into 4-bit gray levels for the gray print mode.

The X5h prints levels 1 to 3 as white (docs/specs/device-print-tests-x5h.md, test 7),
so only 0 (white) and 4 to 15 (black) are used: 13 levels.
"""

import numpy as np
from PIL import Image, ImageOps

from .dither import DEFAULT_GAMMA, DEFAULT_SHARPEN, prepare
from .protocol import pack_gray_line

LEVELS = np.array([0, *range(4, 16)])  # usable levels, white to black
MODES = ("gray", "gray-flat")


def quantize(v: np.ndarray, dither: bool = True) -> np.ndarray:
    """Map gray values 0 (black) .. 1 (white) to the usable levels.

    dither: spread the rounding error between levels (Floyd-Steinberg). This gives
        smooth gradients. Without it, flat areas are cleaner but gradients show steps.
    """
    steps = len(LEVELS) - 1
    if not dither:
        return LEVELS[np.rint((1.0 - v) * steps).astype(int)]
    h, w = v.shape
    dark = (1.0 - v).tolist()
    out = np.zeros((h, w), dtype=int)
    for y in range(h):
        row, below = dark[y], dark[y + 1] if y + 1 < h else None
        for x in range(w):
            index = min(steps, max(0, round(row[x] * steps)))
            out[y, x] = LEVELS[index]
            err = row[x] - index / steps
            if x + 1 < w:
                row[x + 1] += err * 7 / 16
            if below is not None:
                if x > 0:
                    below[x - 1] += err * 3 / 16
                below[x] += err * 5 / 16
                if x + 1 < w:
                    below[x + 1] += err * 1 / 16
    return out


def turned(img: Image.Image, rotate: bool = True) -> bool:
    """True if `gray_levels` turns this image 90 degrees (landscape)."""
    img = ImageOps.exif_transpose(img)
    return rotate and img.width > img.height


def gray_levels(
    img: Image.Image,
    rotate: bool = True,
    gamma: float = DEFAULT_GAMMA,
    sharpen: float = DEFAULT_SHARPEN,
    mode: str = "gray",
) -> np.ndarray:
    """Levels 0..15, 384 wide. Same preparation and rotation as `dither.dither_image`."""
    if mode not in MODES:
        raise ValueError(f"unknown gray mode {mode!r}, use one of {MODES}")
    if turned(img, rotate):
        img = ImageOps.exif_transpose(img).transpose(Image.Transpose.ROTATE_270)
    else:
        img = ImageOps.exif_transpose(img)
    return quantize(prepare(img, gamma=gamma, sharpen=sharpen), dither=mode == "gray")


def pack(levels: np.ndarray) -> list[bytes]:
    return [pack_gray_line(row) for row in levels]


def preview(levels: np.ndarray, upright: bool = False) -> Image.Image:
    """Rough screen view: level 4 is light gray, 15 is black."""
    shade = np.where(levels == 0, 255, 255 - (levels - 3) * 21).clip(0, 255).astype(np.uint8)
    img = Image.fromarray(shade, "L")
    return img.transpose(Image.Transpose.ROTATE_90) if upright else img
