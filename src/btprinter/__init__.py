"""Print to X5h-class Bluetooth thermal printers."""

import asyncio
from pathlib import Path

from PIL import Image

from .dither import DEFAULT_GAMMA, DEFAULT_METHOD, DEFAULT_SHARPEN
from .printer import Config, Printer, PrinterError, scan
from .protocol import Status

__all__ = ["Config", "Printer", "PrinterError", "Status", "print_image", "print_markdown", "print_text", "scan"]


def print_text(
    text: str,
    address: str | None = None,
    config: Config | None = None,
    size: int | None = None,
    align: str = "left",
    bold: bool | None = None,
    mono: bool | None = None,
) -> None:
    """Sync helper: connect, print one text, disconnect."""

    async def run() -> None:
        async with Printer(address, config) as printer:
            await printer.print_text(text, size, align, bold, mono)

    asyncio.run(run())


def print_markdown(
    text: str,
    address: str | None = None,
    config: Config | None = None,
    size: int | None = None,
    align: str = "left",
) -> None:
    """Sync helper: connect, print Markdown, disconnect."""

    async def run() -> None:
        async with Printer(address, config) as printer:
            await printer.print_markdown(text, size, align)

    asyncio.run(run())


def print_image(
    image: Image.Image | str | Path,
    address: str | None = None,
    config: Config | None = None,
    rotate: bool = True,
    gamma: float = DEFAULT_GAMMA,
    sharpen: float = DEFAULT_SHARPEN,
    method: str = DEFAULT_METHOD,
) -> None:
    """Sync helper: connect, print one image, disconnect."""

    async def run() -> None:
        async with Printer(address, config) as printer:
            await printer.print_image(image, rotate, gamma, sharpen, method)

    asyncio.run(run())
