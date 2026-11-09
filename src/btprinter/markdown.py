"""Turn Markdown into blocks for render.render_blocks().

Supported: paragraphs, headings, **bold**, *italic*, ~~strike~~, `code`, lists,
code blocks, block quotes, horizontal rules, and <!-- align: left|center|right -->
comments. Links print their text. Images, tables, and HTML are not printed.
"""

import re
from dataclasses import replace

import mistune

from .render import DEFAULT_FONT_SIZE, QUOTE_BAR_STEP, Block, Span, Style

HEADING_SCALE = {1: 1.45, 2: 1.25, 3: 1.12}
CODE_SCALE = 0.9
ALIGN_COMMENT = re.compile(r"<!--\s*align:\s*(left|center|right)\s*-->", re.IGNORECASE)

_parse = mistune.create_markdown(renderer=None, plugins=["strikethrough"])


class _Builder:
    def __init__(self, size: int, align: str):
        self.size = size
        self.align = align
        self.blocks: list[Block] = []

    def add(self, spans: list[Span], indent: int, quote: int, space_after: int, **kw) -> None:
        kw.setdefault("align", self.align)
        self.blocks.append(Block(spans, indent=indent, quote=quote, space_after=space_after, **kw))

    def walk(self, tokens: list[dict], indent: int = 0, quote: int = 0, tight: bool = False) -> None:
        for token in tokens:
            self.block(token, indent, quote, tight)

    def block(self, token: dict, indent: int, quote: int, tight: bool) -> None:
        kind = token["type"]
        base = Style(size=self.size)
        gap = round(self.size * (0.15 if tight else 0.5))
        if kind in ("paragraph", "block_text"):
            self.add(self.inline(token["children"], base), indent, quote, gap)
        elif kind == "heading":
            size = round(self.size * HEADING_SCALE.get(token["attrs"]["level"], 1.0))
            style = Style(size=size, bold=True)
            self.add(self.inline(token["children"], style), indent, quote, round(size * 0.3))
        elif kind == "list":
            self.list_block(token, indent, quote)
        elif kind == "block_code":
            style = Style(size=round(self.size * CODE_SCALE), mono=True)
            text = token["raw"].rstrip("\n")
            self.add([Span(text, style)], indent, quote, gap, preformatted=True, align="left")
        elif kind == "block_quote":
            self.walk(token["children"], indent + QUOTE_BAR_STEP, quote + 1, tight)
        elif kind == "thematic_break":
            self.add([], indent, quote, gap, kind="rule")
        elif kind == "block_html":
            match = ALIGN_COMMENT.fullmatch(token["raw"].strip())
            if match:
                self.align = match.group(1).lower()
        elif kind == "blank_line":
            pass
        elif "children" in token:
            self.walk(token["children"], indent, quote, tight)
        elif token.get("raw", "").strip():
            self.add([Span(token["raw"], base)], indent, quote, gap)

    def list_block(self, token: dict, indent: int, quote: int) -> None:
        attrs = token.get("attrs", {})
        start = attrs.get("start", 1) or 1
        hang = 2 * self.size
        for i, item in enumerate(token["children"]):
            marker = f"{start + i}. " if attrs.get("ordered") else "• "
            first = len(self.blocks)
            self.walk(item.get("children", []), indent + hang, quote, tight=token.get("tight", True))
            if len(self.blocks) == first:
                self.add([], indent + hang, quote, 0)
            self.blocks[first].prefix = [Span(marker, Style(size=self.size))]
        nested = attrs.get("depth", 0) > 0
        if self.blocks and not nested:
            self.blocks[-1].space_after = max(self.blocks[-1].space_after, round(self.size * 0.5))

    def inline(self, tokens: list[dict], style: Style) -> list[Span]:
        spans: list[Span] = []
        for token in tokens:
            kind = token["type"]
            if kind == "text":
                spans.append(Span(token["raw"], style))
            elif kind == "strong":
                spans += self.inline(token["children"], replace(style, bold=True))
            elif kind == "emphasis":
                spans += self.inline(token["children"], replace(style, italic=True))
            elif kind == "strikethrough":
                spans += self.inline(token["children"], replace(style, strike=True))
            elif kind == "codespan":
                spans.append(Span(token["raw"], replace(style, mono=True)))
            elif kind == "softbreak":
                spans.append(Span(" ", style))
            elif kind == "linebreak":
                spans.append(Span("\n", style))
            elif kind in ("inline_html", "image"):
                pass
            elif "children" in token:
                spans += self.inline(token["children"], style)
            elif "raw" in token:
                spans.append(Span(token["raw"], style))
        return spans


def markdown_blocks(text: str, size: int = DEFAULT_FONT_SIZE, align: str = "left") -> list[Block]:
    builder = _Builder(size, align)
    builder.walk(_parse(text))
    if builder.blocks:
        builder.blocks[-1].space_after = 0
    return builder.blocks
