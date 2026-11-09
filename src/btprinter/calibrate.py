"""Test strips to find a good energy: `btprinter calibrate`.

1-bit: one row per energy, with a label, a black bar, and a 1-dot checkerboard.
The best energy is the lowest one with a solid bar and a clean checkerboard.
Gray: one ramp of 16 levels per energy. More visible levels is better.
"""

import numpy as np
from PIL import Image, ImageDraw

from . import gray
from .protocol import WIDTH
from .render import load_font, pack_image

DEFAULT_LEVELS = (6000, 8000, 10000, 12000, 16000)
DEFAULT_GRAY_LEVELS = (3500, 4715, 6000, 8000)
ROW_HEIGHT = 32


def energy_row(label: str) -> list[bytes]:
    """Label on the left, black bar in the middle, 1-dot checkerboard on the right."""
    img = Image.new("1", (WIDTH, ROW_HEIGHT + 8), 1)
    draw = ImageDraw.Draw(img)
    draw.text((4, 6), label, fill=0, font=load_font(size=18))
    draw.rectangle((128, 0, 255, ROW_HEIGHT - 1), fill=0)
    for y in range(ROW_HEIGHT):
        for x in range(264, WIDTH):
            if (x + y) % 2 == 0:
                img.putpixel((x, y), 0)
    return pack_image(img)


def gray_ramp(label: str) -> list[bytes]:
    """16 bars from level 0 to 15, with the level under each bar and a label above."""
    bar = WIDTH // 16
    img = Image.new("L", (WIDTH, 24 + 40 + 20), 0)
    draw = ImageDraw.Draw(img)
    draw.text((4, 2), label, fill=15, font=load_font(size=18))
    for level in range(16):
        draw.rectangle((level * bar, 24, (level + 1) * bar - 1, 24 + 39), fill=level)
        draw.text((level * bar + 7, 24 + 42), f"{level:X}", fill=15, font=load_font(size=14))
    return gray.pack(np.asarray(img, dtype=int))
