"""Turn text into printer lines.

Text is a list of blocks. Each block holds styled spans. The layout wraps the spans
on word boundaries, and all spans in a line share one baseline.
"""

import re
from dataclasses import dataclass, field, replace
from functools import lru_cache
from importlib.resources import files
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .protocol import BYTES_PER_LINE, WIDTH

DEFAULT_FONT_SIZE = 20
MARGIN = 4
QUOTE_BAR_STEP = 12
QUOTE_BAR_WIDTH = 3
RULE_HEIGHT = 12
RULE_THICKNESS = 2

# Bundled DejaVu fonts, so that output is the same on every machine.
# Key: (bold, italic, mono). Mono has no oblique files, so mono italic uses mono.
FONTS = {
    (False, False, False): "DejaVuSans.ttf",
    (True, False, False): "DejaVuSans-Bold.ttf",
    (False, True, False): "DejaVuSans-Oblique.ttf",
    (True, True, False): "DejaVuSans-BoldOblique.ttf",
    (False, False, True): "DejaVuSansMono.ttf",
    (True, False, True): "DejaVuSansMono-Bold.ttf",
    (False, True, True): "DejaVuSansMono.ttf",
    (True, True, True): "DejaVuSansMono-Bold.ttf",
}


def bundled_font(bold: bool = False, mono: bool = False, italic: bool = False) -> str:
    return str(files(__package__) / "fonts" / FONTS[(bold, italic, mono)])


def emoji_font() -> str:
    try:
        p = files(__package__) / "fonts" / "Symbola.ttf"
        if Path(str(p)).exists():
            return str(p)
    except Exception:
        pass
    for sys_path in (
        "/usr/share/fonts/truetype/ancient-scripts/Symbola_hint.ttf",
        "/usr/share/fonts/truetype/ancient-scripts/Symbola.ttf",
    ):
        if Path(sys_path).exists():
            return sys_path
    return bundled_font()


def resolve_font_path(path: str | None, bold: bool = False, mono: bool = False, italic: bool = False) -> str:
    if not path:
        return bundled_font(bold, mono, italic)
    p_lower = path.lower()
    if p_lower in ("symbola", "emoji"):
        return emoji_font()
    if p_lower in ("mono", "monospace"):
        return bundled_font(bold=bold, mono=True, italic=italic)
    if p_lower in ("dejavu", "sans"):
        return bundled_font(bold=bold, mono=mono, italic=italic)
    return path


@lru_cache(maxsize=64)
def load_font(
    path: str | None = None,
    size: int = DEFAULT_FONT_SIZE,
    bold: bool = False,
    mono: bool = False,
    italic: bool = False,
) -> ImageFont.FreeTypeFont:
    """Load the font at `path`, or the bundled DejaVu font for the given style."""
    actual_path = resolve_font_path(path, bold, mono, italic)
    return ImageFont.truetype(actual_path, size)


def is_emoji_char(c: str) -> bool:
    cp = ord(c)
    return (
        0x1F300 <= cp <= 0x1FAFF
        or 0x1F600 <= cp <= 0x1F64F
        or 0x1F680 <= cp <= 0x1F6FF
        or 0x2600 <= cp <= 0x27BF
        or 0x2B50 <= cp <= 0x2B55
        or 0x231A <= cp <= 0x23F3
        or cp in (0x200D, 0xFE0F, 0xFE0E)
    )


def split_emoji_spans(spans: list["Span"]) -> list["Span"]:
    efont = emoji_font()
    out = []
    for span in spans:
        if not span.text:
            out.append(span)
            continue
        if span.style.font_path == efont:
            out.append(span)
            continue
        if not any(is_emoji_char(c) for c in span.text):
            out.append(span)
            continue
        buf = []
        in_emoji = is_emoji_char(span.text[0])
        for c in span.text:
            curr_emoji = is_emoji_char(c)
            if curr_emoji == in_emoji:
                buf.append(c)
            else:
                text_part = "".join(buf)
                st = replace(span.style, font_path=efont) if in_emoji else span.style
                out.append(Span(text_part, st))
                buf = [c]
                in_emoji = curr_emoji
        if buf:
            text_part = "".join(buf)
            st = replace(span.style, font_path=efont) if in_emoji else span.style
            out.append(Span(text_part, st))
    return out


@dataclass(frozen=True)
class Style:
    size: int = DEFAULT_FONT_SIZE
    bold: bool = False
    italic: bool = False
    mono: bool = False
    strike: bool = False
    font_path: str | None = None  # overrides the bundled font (plain text only)

    @property
    def font(self) -> ImageFont.FreeTypeFont:
        return load_font(self.font_path, self.size, self.bold, self.mono, self.italic)


@dataclass(frozen=True)
class Span:
    text: str
    style: Style = Style()


@dataclass
class Block:
    spans: list[Span] = field(default_factory=list)
    align: str = "left"
    indent: int = 0  # dots from the left margin, for all lines
    prefix: list[Span] = field(default_factory=list)  # list marker, drawn left of the first line
    quote: int = 0  # number of quote bars
    preformatted: bool = False  # keep all spaces
    kind: str = "text"  # "text" or "rule"
    space_after: int = 0

    def __post_init__(self):
        if self.spans:
            self.spans = split_emoji_spans(self.spans)
        if self.prefix:
            self.prefix = split_emoji_spans(self.prefix)


@dataclass
class Run:
    text: str
    style: Style
    width: float


@dataclass
class Line:
    runs: list[Run]
    height: int
    ascent: int

    @property
    def width(self) -> float:
        return sum(run.width for run in self.runs)


_PIECES = re.compile(r"(\n| +)")


def _measure(text: str, style: Style) -> Run:
    return Run(text, style, style.font.getlength(text))


def _split_long(text: str, style: Style, width: float) -> list[Run]:
    """Split one word into parts that each fit in `width`."""
    parts = []
    while text:
        cut = len(text)
        while cut > 1 and style.font.getlength(text[:cut]) > width:
            cut -= 1
        parts.append(_measure(text[:cut], style))
        text = text[cut:]
    return parts


def _finish(runs: list[Run], fallback: Style, preformatted: bool) -> Line:
    if not preformatted:
        while runs and runs[-1].text.isspace():
            runs.pop()
    merged: list[Run] = []
    for run in runs:
        if merged and merged[-1].style == run.style:
            merged[-1] = _measure(merged[-1].text + run.text, run.style)
        else:
            merged.append(run)
    styles = [run.style for run in merged] or [fallback]
    ascent = max(s.font.getmetrics()[0] for s in styles)
    descent = max(s.font.getmetrics()[1] for s in styles)
    leading = round(0.1 * max(s.size for s in styles))
    return Line(merged, ascent + descent + leading, ascent)


def layout(block: Block, width: float) -> list[Line]:
    """Greedy word wrap across spans."""
    fallback = block.spans[0].style if block.spans else Style()
    lines: list[Line] = []
    current: list[Run] = []
    used = 0.0
    for span in block.spans:
        for piece in _PIECES.split(span.text):
            if not piece:
                continue
            if piece == "\n":
                lines.append(_finish(current, span.style, block.preformatted))
                current, used = [], 0.0
                continue
            if piece.isspace() and not current and not block.preformatted:
                continue
            run = _measure(piece, span.style)
            if used + run.width <= width:
                current.append(run)
                used += run.width
                continue
            if piece.isspace():
                lines.append(_finish(current, span.style, block.preformatted))
                current, used = [], 0.0
                continue
            if current:
                lines.append(_finish(current, span.style, block.preformatted))
                current, used = [], 0.0
            parts = _split_long(piece, span.style, width) if run.width > width else [run]
            for part in parts[:-1]:
                lines.append(_finish([part], span.style, block.preformatted))
            current, used = [parts[-1]], parts[-1].width
    if current or not lines:
        lines.append(_finish(current, fallback, block.preformatted))
    return lines


def _text_width(block: Block) -> float:
    return WIDTH - 2 * MARGIN - block.indent


def render_image(blocks: list[Block]) -> Image.Image:
    """Draw blocks on a white 384-dot wide grayscale image."""
    laid = [(b, layout(b, _text_width(b)) if b.kind == "text" else []) for b in blocks]
    height = sum(
        (RULE_HEIGHT if b.kind == "rule" else sum(line.height for line in lines)) + b.space_after
        for b, lines in laid
    )
    img = Image.new("L", (WIDTH, max(1, height)), 255)
    draw = ImageDraw.Draw(img)
    y = 0
    for block, lines in laid:
        top = y
        left = MARGIN + block.indent
        if block.kind == "rule":
            mid = y + RULE_HEIGHT // 2
            draw.rectangle((left, mid, WIDTH - MARGIN - 1, mid + RULE_THICKNESS - 1), fill=0)
            y += RULE_HEIGHT
        for i, line in enumerate(lines):
            free = _text_width(block) - line.width
            x = left + {"center": free / 2, "right": free}.get(block.align, 0)
            baseline = y + line.ascent
            if i == 0 and block.prefix:
                prefix_width = sum(_measure(s.text, s.style).width for s in block.prefix)
                px = x - prefix_width
                for span in block.prefix:
                    draw.text((px, baseline), span.text, fill=0, font=span.style.font, anchor="ls")
                    px += _measure(span.text, span.style).width
            for run in line.runs:
                draw.text((x, baseline), run.text, fill=0, font=run.style.font, anchor="ls")
                if run.style.strike:
                    sy = baseline - round(0.3 * run.style.size)
                    thick = max(1, run.style.size // 14)
                    draw.rectangle((x, sy, x + run.width - 1, sy + thick - 1), fill=0)
                x += run.width
            y += line.height
        for depth in range(block.quote):
            bx = MARGIN + depth * QUOTE_BAR_STEP
            draw.rectangle((bx, top, bx + QUOTE_BAR_WIDTH - 1, y - 1), fill=0)
        y += block.space_after
    return img


def pack_image(img: Image.Image) -> list[bytes]:
    """Pack a 384-dot wide 1-bit image. Leftmost dot is the low bit. 1 = black."""
    if img.width != WIDTH:
        raise ValueError(f"image must be {WIDTH} dots wide, got {img.width}")
    img = img.convert("1")
    lines = []
    for y in range(img.height):
        out = bytearray(BYTES_PER_LINE)
        for x in range(WIDTH):
            if img.getpixel((x, y)) == 0:
                out[x // 8] |= 1 << (x % 8)
        lines.append(bytes(out))
    return lines


def threshold(img: Image.Image) -> Image.Image:
    # Text needs a threshold, not dithering: anti-aliased edges become black or white.
    return img.point(lambda v: 0 if v < 128 else 255, mode="1")


def render_blocks(blocks: list[Block]) -> list[bytes]:
    return pack_image(threshold(render_image(blocks)))


def text_blocks(
    text: str,
    font_path: str | None = None,
    size: int = DEFAULT_FONT_SIZE,
    align: str = "left",
    bold: bool = False,
    mono: bool = False,
) -> list[Block]:
    """Plain text: one block per line of input, one style for all."""
    style = Style(size=size, bold=bold, mono=mono, font_path=font_path)
    return [Block([Span(par, style)], align=align) for par in text.splitlines() or [""]]


def render_text(
    text: str,
    font_path: str | None = None,
    size: int = DEFAULT_FONT_SIZE,
    align: str = "left",
    bold: bool = False,
    mono: bool = False,
) -> list[bytes]:
    return render_blocks(text_blocks(text, font_path, size, align, bold, mono))
