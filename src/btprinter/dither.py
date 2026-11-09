"""Turn grayscale images into 1-bit images for the print head.

All functions work on float arrays: 0.0 is black, 1.0 is white (paper).
`prepare` scales and adjusts the image. A dither function returns a bool
array, True for a black dot. `to_image` makes a Pillow "1" image from it,
ready for `render.pack_image`.
"""

from collections.abc import Callable
from functools import cache, partial

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageOps

from .protocol import WIDTH
from .render import load_font

# Error diffusion kernels: (dx, dy, weight). The divisor is the sum of the
# weights, except for Atkinson, which spreads only 6/8 of the error.
KERNELS: dict[str, tuple[list[tuple[int, int, int]], int]] = {
    "floyd-steinberg": ([(1, 0, 7), (-1, 1, 3), (0, 1, 5), (1, 1, 1)], 16),
    "atkinson": ([(1, 0, 1), (2, 0, 1), (-1, 1, 1), (0, 1, 1), (1, 1, 1), (0, 2, 1)], 8),
    "jarvis": (
        [
            (1, 0, 7), (2, 0, 5),
            (-2, 1, 3), (-1, 1, 5), (0, 1, 7), (1, 1, 5), (2, 1, 3),
            (-2, 2, 1), (-1, 2, 3), (0, 2, 5), (1, 2, 3), (2, 2, 1),
        ],
        48,
    ),
    "stucki": (
        [
            (1, 0, 8), (2, 0, 4),
            (-2, 1, 2), (-1, 1, 4), (0, 1, 8), (1, 1, 4), (2, 1, 2),
            (-2, 2, 1), (-1, 2, 2), (0, 2, 4), (1, 2, 2), (2, 2, 1),
        ],
        42,
    ),
    "burkes": (
        [(1, 0, 8), (2, 0, 4), (-2, 1, 2), (-1, 1, 4), (0, 1, 8), (1, 1, 4), (2, 1, 2)],
        32,
    ),
    "sierra": (
        [
            (1, 0, 5), (2, 0, 3),
            (-2, 1, 2), (-1, 1, 4), (0, 1, 5), (1, 1, 4), (2, 1, 2),
            (-1, 2, 2), (0, 2, 3), (1, 2, 2),
        ],
        32,
    ),
    "sierra-lite": ([(1, 0, 2), (-1, 1, 1), (0, 1, 1)], 4),
}


def srgb_to_linear(v: np.ndarray) -> np.ndarray:
    return np.where(v <= 0.04045, v / 12.92, ((v + 0.055) / 1.055) ** 2.4)


def prepare(
    img: Image.Image,
    width: int = WIDTH,
    autocontrast: float = 1.0,
    sharpen: float = 0.0,
    gamma: float = 1.0,
    linear: bool = False,
) -> np.ndarray:
    """Scale `img` to `width` dots and return gray levels as floats in 0..1.

    autocontrast: percent of darkest and lightest pixels to clip. 0 turns it off.
    sharpen: unsharp mask strength in percent. Dithering hides fine detail,
        so a little sharpening (50 to 150) helps.
    gamma: above 1 makes midtones lighter. Thermal dots spread on the paper
        (dot gain), so prints come out darker than the screen preview.
    linear: convert sRGB to linear light before the dither. This keeps the
        average brightness right on a screen, but prints darker on paper.
    """
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        background = Image.new("RGBA", img.size, "white")
        img = Image.alpha_composite(background, img)
    img = img.convert("L")
    if img.width != width:
        height = max(1, round(img.height * width / img.width))
        img = img.resize((width, height), Image.Resampling.LANCZOS)
    if autocontrast:
        img = ImageOps.autocontrast(img, cutoff=autocontrast)
    if sharpen:
        img = img.filter(ImageFilter.UnsharpMask(radius=2, percent=int(sharpen), threshold=2))
    v = np.asarray(img, dtype=np.float64) / 255.0
    if gamma != 1.0:
        v = v ** (1.0 / gamma)
    if linear:
        v = srgb_to_linear(v)
    return v


def threshold(v: np.ndarray, level: float = 0.5) -> np.ndarray:
    return v < level


def bayer_matrix(n: int) -> np.ndarray:
    """Bayer index matrix of size 2**n, values in 0..1."""
    m = np.zeros((1, 1))
    for _ in range(n):
        m = np.block([[4 * m, 4 * m + 2], [4 * m + 3, 4 * m + 1]])
    return (m + 0.5) / m.size


def ordered(v: np.ndarray, matrix: np.ndarray) -> np.ndarray:
    """Compare each pixel to a tiled threshold matrix."""
    return v < _tiled(matrix, v.shape)


def bayer(v: np.ndarray, size: int = 8) -> np.ndarray:
    return ordered(v, bayer_matrix(int(np.log2(size))))


@cache
def blue_noise(size: int = 64, sigma: float = 1.5, seed: int = 1) -> np.ndarray:
    """Blue noise threshold matrix, made with Ulichney's void-and-cluster method.

    Values are in 0..1. The matrix tiles without seams. The result is cached,
    the first call for a size takes about one second.
    """
    rng = np.random.default_rng(seed)
    n = size * size
    # Gaussian filter in the frequency domain, wraps around the edges.
    f = np.fft.fftfreq(size)
    fx, fy = np.meshgrid(f, f)
    kernel = np.exp(-2 * (np.pi * sigma) ** 2 * (fx**2 + fy**2))

    def energy(pattern: np.ndarray) -> np.ndarray:
        return np.real(np.fft.ifft2(np.fft.fft2(pattern) * kernel))

    # Initial pattern: 10% random points, then move points from the tightest
    # cluster to the largest void until the pattern does not change.
    pattern = np.zeros((size, size))
    pattern.flat[rng.choice(n, n // 10, replace=False)] = 1
    while True:
        e = energy(pattern)
        cluster = np.argmax(np.where(pattern == 1, e, -np.inf))
        pattern.flat[cluster] = 0
        e = energy(pattern)
        void = np.argmin(np.where(pattern == 0, e, np.inf))
        if void == cluster:
            pattern.flat[cluster] = 1
            break
        pattern.flat[void] = 1
    initial = pattern.copy()
    ones = int(initial.sum())
    rank = np.zeros(n)

    # Phase 1: remove points from the tightest clusters, rank them down.
    pattern = initial.copy()
    for r in range(ones - 1, -1, -1):
        e = energy(pattern)
        i = np.argmax(np.where(pattern == 1, e, -np.inf))
        pattern.flat[i] = 0
        rank[i] = r
    # Phase 2 and 3: fill the largest voids, rank them up.
    pattern = initial.copy()
    for r in range(ones, n):
        e = energy(pattern)
        i = np.argmin(np.where(pattern == 0, e, np.inf))
        pattern.flat[i] = 1
        rank[i] = r
    return (rank.reshape(size, size) + 0.5) / n


@cache
def halftone_matrix(size: int = 8) -> np.ndarray:
    """Clustered-dot (AM halftone) threshold matrix, values in 0..1.

    Dots grow from the cell center, like a newspaper screen. At 50% gray the
    dots touch and make a checkerboard at 45 degrees. Clustered dots survive
    dot gain better than single scattered dots, but show less detail.
    """
    t = (np.arange(size) + 0.5) / size * 2 * np.pi
    u, v = np.meshgrid(t, t)
    spot = np.cos(u) + np.cos(v)  # lowest at the cell center: black grows first there
    # Ties break by distance to the center, so the dot grows round.
    order = np.lexsort((np.hypot(u - np.pi, v - np.pi).ravel(), spot.ravel()))
    rank = np.empty(size * size)
    rank[order] = np.arange(size * size)
    return ((rank + 0.5) / rank.size).reshape(size, size)


def halftone(v: np.ndarray, size: int = 8) -> np.ndarray:
    return ordered(v, halftone_matrix(size))


def blue_noise_dither(v: np.ndarray, size: int = 64) -> np.ndarray:
    return ordered(v, blue_noise(size))


def error_diffusion(
    v: np.ndarray,
    kernel: str = "floyd-steinberg",
    serpentine: bool = True,
    noise: float = 0.0,
    strength: float = 1.0,
) -> np.ndarray:
    """Error diffusion with one of the `KERNELS`.

    serpentine: go right to left on odd rows. This breaks up diagonal "worm"
        patterns.
    noise: add blue noise of this amplitude to the threshold (0.1 to 0.3).
        This breaks up the regular patterns in flat areas, like the threshold
        modulation of Zhou and Fang.
    strength: part of the error to spread. Below 1 gives more contrast and
        cleaner flat areas, but loses detail in the shadows and highlights.
    """
    taps, divisor = KERNELS[kernel]
    h, w = v.shape
    pad = 2
    buf = np.zeros((h + pad, w + 2 * pad))
    buf[:h, pad : pad + w] = v
    rows = buf.tolist()
    thresholds = (0.5 + noise * (_tiled(blue_noise(), v.shape) - 0.5)).tolist() if noise else None
    scale = strength / divisor
    out = np.zeros((h, w), dtype=bool)
    for y in range(h):
        reverse = serpentine and y % 2 == 1
        xs = range(w - 1, -1, -1) if reverse else range(w)
        row_taps = [(-dx if reverse else dx, dy, wt * scale) for dx, dy, wt in taps]
        row = rows[y]
        t_row = thresholds[y] if thresholds else None
        black = out[y]
        for x in xs:
            px = x + pad
            old = row[px]
            t = t_row[x] if t_row else 0.5
            if old < t:
                err = old
                black[x] = True
            else:
                err = old - 1.0
            if err:
                for dx, dy, wt in row_taps:
                    rows[y + dy][px + dx] += err * wt
    return out


def _tiled(matrix: np.ndarray, shape: tuple[int, int]) -> np.ndarray:
    h, w = shape
    mh, mw = matrix.shape
    return np.tile(matrix, (h // mh + 1, w // mw + 1))[:h, :w]


def pillow_floyd_steinberg(v: np.ndarray) -> np.ndarray:
    """Pillow's built-in Floyd-Steinberg (fast, no serpentine)."""
    img = Image.fromarray(np.clip(v * 255 + 0.5, 0, 255).astype(np.uint8), "L")
    return np.asarray(img.convert("1", dither=Image.Dither.FLOYDSTEINBERG)) == 0


def to_image(black: np.ndarray) -> Image.Image:
    """Bool array (True = black dot) to a Pillow "1" image."""
    return Image.fromarray(~black)


# Dither methods by name, for `dither_image` and `btprinter image --dither`.
METHODS: dict[str, Callable[[np.ndarray], np.ndarray]] = {
    "threshold": threshold,
    **{k: partial(error_diffusion, kernel=k) for k in KERNELS},
    "floyd-steinberg-noise": partial(error_diffusion, kernel="floyd-steinberg", noise=0.3),
    "pillow-floyd-steinberg": pillow_floyd_steinberg,
    "bayer": bayer,
    "blue-noise": blue_noise_dither,
    "halftone": halftone,
    "halftone6": partial(halftone, size=6),
}

# The chosen default ("stucki-sharp" in scripts/dither_compare.py).
DEFAULT_METHOD = "stucki"
DEFAULT_SHARPEN = 100.0
DEFAULT_GAMMA = 1.3


def dither_image(
    img: Image.Image,
    rotate: bool = True,
    gamma: float = DEFAULT_GAMMA,
    sharpen: float = DEFAULT_SHARPEN,
    method: str = DEFAULT_METHOD,
    upright: bool = False,
) -> Image.Image:
    """Make a 384-dot wide "1" image for `render.pack_image`.

    rotate: turn a landscape image 90 degrees clockwise, so that its long
        side runs along the paper and the print uses the full width.
    upright: turn a rotated result back, for a preview. The dots stay the
        same as in the print.
    """
    img = ImageOps.exif_transpose(img)
    turned = rotate and img.width > img.height
    if turned:
        img = img.transpose(Image.Transpose.ROTATE_270)
    out = to_image(METHODS[method](prepare(img, gamma=gamma, sharpen=sharpen)))
    return out.transpose(Image.Transpose.ROTATE_90) if turned and upright else out


def comparison_sheet(
    img: Image.Image,
    rotate: bool = True,
    gamma: float = DEFAULT_GAMMA,
    sharpen: float = DEFAULT_SHARPEN,
    gap: int = 12,
    label_size: int = 18,
) -> Image.Image:
    """One grayscale image with the original and every method in a grid, upright and at 1:1."""
    cells = {name: dither_image(img, rotate, gamma, sharpen, name, upright=True) for name in METHODS}
    w, h = next(iter(cells.values())).size
    gray = ImageOps.exif_transpose(img).convert("RGBA")
    gray = Image.alpha_composite(Image.new("RGBA", gray.size, "white"), gray).convert("L")
    cells = {"original": gray.resize((w, h), Image.Resampling.LANCZOS), **cells}

    # Choose the column count that makes the sheet closest to square.
    n = len(cells)
    cols = max(1, round((n * h / w) ** 0.5))
    rows = -(-n // cols)
    font = load_font(size=label_size, bold=True)
    label = label_size + 6
    sheet = Image.new("L", (cols * (w + gap) + gap, rows * (h + label + gap) + gap), 200)
    draw = ImageDraw.Draw(sheet)
    for i, (name, cell) in enumerate(cells.items()):
        x = gap + (i % cols) * (w + gap)
        y = gap + (i // cols) * (h + label + gap)
        draw.text((x, y), name, fill=0, font=font)
        sheet.paste(cell.convert("L"), (x, y + label))
    return sheet
