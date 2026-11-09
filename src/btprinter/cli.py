"""Command line interface: btprinter {scan,status,monitor,feed,text,md,image,calibrate}."""

import argparse
import asyncio
import logging
import sys
import time
from pathlib import Path

from PIL import Image

from . import calibrate, gray
from .dither import DEFAULT_GAMMA, DEFAULT_METHOD, DEFAULT_SHARPEN, METHODS, comparison_sheet, dither_image
from .markdown import markdown_blocks
from .printer import Config, Printer, PrinterError, scan
from .protocol import DEFAULT_ENERGY, DEFAULT_GRAY_ENERGY, DEFAULT_SPEED
from .render import DEFAULT_FONT_SIZE, Block, render_image, text_blocks, threshold


def add_job_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--energy", type=int, help=f"heat energy (default {DEFAULT_ENERGY}, gray {DEFAULT_GRAY_ENERGY})"
    )
    parser.add_argument("--speed", type=int, default=DEFAULT_SPEED)
    parser.add_argument("--feed", type=int, default=80, help="lines to feed after printing")
    parser.add_argument("--preview", metavar="PNG", help="save the rendered output to a PNG, do not print")


log = logging.getLogger("btprinter.cli")


def add_print_options(parser: argparse.ArgumentParser) -> None:
    add_job_options(parser)
    parser.add_argument("--size", type=int, default=DEFAULT_FONT_SIZE, help="base font size in dots")
    parser.add_argument("--align", choices=["left", "center", "right"], default="left")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="btprinter")
    parser.add_argument("--address", help="BLE address (default: first X5h-* printer)")
    verbosity = parser.add_mutually_exclusive_group()
    verbosity.add_argument("-v", "--verbose", action="store_true", help="also log printer replies")
    verbosity.add_argument("-q", "--quiet", action="store_true", help="log errors only")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("scan", help="list printers")
    sub.add_parser("status", help="show status and firmware")

    monitor = sub.add_parser("monitor", help="poll the status and show each change (Ctrl-C stops)")
    monitor.add_argument("--interval", type=float, default=1.0, help="seconds between queries")

    feed = sub.add_parser("feed", help="feed paper")
    feed.add_argument("lines", type=int, nargs="?", default=64)

    text = sub.add_parser("text", help="print plain text ('-' reads stdin)")
    text.add_argument("text")
    add_print_options(text)
    text.add_argument("--font", help="path to a TrueType font (default: bundled DejaVu)")
    text.add_argument("--bold", action="store_true", help="use the bold font")
    text.add_argument("--mono", action="store_true", help="use the monospace font")

    md = sub.add_parser("md", help="print Markdown ('-' reads stdin)")
    source = md.add_mutually_exclusive_group(required=True)
    source.add_argument("text", nargs="?")
    source.add_argument("--file", type=Path, help="read Markdown from a file")
    add_print_options(md)

    image = sub.add_parser("image", help="print a photo or picture (dithered)")
    image.add_argument("file", type=Path)
    add_job_options(image)
    image.add_argument("--gamma", type=float, default=DEFAULT_GAMMA, help="above 1 prints lighter")
    image.add_argument("--sharpen", type=float, default=DEFAULT_SHARPEN, help="unsharp mask in percent, 0 is off")
    image.add_argument("--no-rotate", dest="rotate", action="store_false", help="do not turn landscape images")
    image.add_argument(
        "--dither",
        choices=[*METHODS, "all"],
        default=DEFAULT_METHOD,
        help="dither method. 'all' (only with --preview) shows all methods in one grid",
    )
    image.add_argument(
        "--mode",
        choices=["1bit", *gray.MODES],
        default="1bit",
        help="1bit: black and white dots (--dither). gray: 13 gray levels with a light "
        "dither. gray-flat: 13 gray levels, no dither",
    )
    cal = sub.add_parser("calibrate", help="print test strips at several energies")
    cal.add_argument("--mode", choices=["1bit", "gray"], default="1bit")
    cal.add_argument("--levels", help="energies, comma separated (default depends on --mode)")
    cal.add_argument("--speed", type=int, default=DEFAULT_SPEED, help="1-bit speed")
    return parser


def status_line(status) -> str:
    battery = (
        f"{status.battery_voltage:.1f} V ({status.battery_percent}%, {status.battery_label})"
        if status.battery_voltage is not None
        else "?"
    )
    paper = "missing or lid open" if status.paper_out else "ok"
    return f"paper {paper}, battery {battery}, raw {status.raw.hex(' ')}"


async def monitor(args: argparse.Namespace) -> None:
    """Poll A3 and print a line when the reply changes. Connect again after a drop."""
    last = None
    while True:
        try:
            async with Printer(args.address) as printer:
                while True:
                    line = status_line(await printer.status())
                    if line != last:
                        print(f"{time.strftime('%H:%M:%S')} {line}", flush=True)
                        last = line
                    await asyncio.sleep(args.interval)
        except PrinterError as e:
            print(f"{time.strftime('%H:%M:%S')} {e}, connecting again", flush=True)
            last = None
            await asyncio.sleep(1)


async def run_calibrate(args: argparse.Namespace) -> None:
    default = calibrate.DEFAULT_GRAY_LEVELS if args.mode == "gray" else calibrate.DEFAULT_LEVELS
    levels = [int(v) for v in args.levels.split(",")] if args.levels else list(default)
    async with Printer(args.address, Config(speed=args.speed)) as printer:
        for i, energy in enumerate(levels):
            printer.config.feed_after = 80 if i == len(levels) - 1 else 0
            if args.mode == "gray":
                printer.config.gray_energy = energy
                await printer.print_gray_lines(calibrate.gray_ramp(f"gray energy {energy}"))
            else:
                printer.config.energy = energy
                await printer.print_lines(calibrate.energy_row(f"{energy}/{args.speed}"))


def read_input(args: argparse.Namespace) -> str:
    if getattr(args, "file", None):
        return args.file.read_text(encoding="utf-8")
    return sys.stdin.read() if args.text == "-" else args.text


def blocks_for(args: argparse.Namespace, text: str) -> list[Block]:
    if args.command == "md":
        return markdown_blocks(text, args.size, args.align)
    return text_blocks(text, args.font, args.size, args.align, args.bold, args.mono)


def save_preview(img: Image.Image, args: argparse.Namespace) -> None:
    """Save the image as it prints, but upright. With `--dither all`, a grid of all methods."""
    if args.mode != "1bit":
        levels = gray.gray_levels(img, args.rotate, args.gamma, args.sharpen, args.mode)
        out = gray.preview(levels, upright=gray.turned(img, args.rotate))
    elif args.dither == "all":
        out = comparison_sheet(img, args.rotate, args.gamma, args.sharpen)
    else:
        out = dither_image(img, args.rotate, args.gamma, args.sharpen, args.dither, upright=True)
    out.save(args.preview)
    log.info("saved preview to %s", args.preview)


async def run(args: argparse.Namespace) -> None:
    if args.command == "scan":
        for device in await scan():
            print(f"{device.address}  {device.name}")
        return
    if args.command == "monitor":
        await monitor(args)
        return
    if args.command == "calibrate":
        await run_calibrate(args)
        return

    text = None
    if args.command in ("text", "md"):
        text = read_input(args).rstrip("\n")
        if args.preview:
            threshold(render_image(blocks_for(args, text))).save(args.preview)
            log.info("saved preview to %s", args.preview)
            return

    if args.command == "image":
        img = Image.open(args.file)
        if args.preview:
            save_preview(img, args)
            return
        if args.dither == "all":
            sys.exit("error: --dither all needs --preview")

    config = Config()
    if args.command in ("text", "md", "image"):
        config = Config(energy=args.energy or DEFAULT_ENERGY, speed=args.speed, feed_after=args.feed)
    if args.command == "image" and args.mode != "1bit" and args.energy:
        config.gray_energy = args.energy
    if args.command in ("text", "md"):
        config.font_size = args.size
    if args.command == "text":
        config.font_path, config.bold, config.mono = args.font, args.bold, args.mono

    async with Printer(args.address, config) as printer:
        if args.command == "status":
            status = await printer.status()
            print(f"firmware:  {await printer.firmware()}")
            print(f"ok:        {status.ok}")
            print(f"paper:     {'missing or lid open' if status.paper_out else 'ok'}")
            if status.battery_voltage is not None:
                print(
                    f"battery:   {status.battery_voltage:.1f} V "
                    f"(about {status.battery_percent}%, {status.battery_label})"
                )
            print(f"flags:     {status.flags:#04x}")
            print(f"raw:       {status.raw.hex(' ')}")
        elif args.command == "feed":
            await printer.feed(args.lines)
        elif args.command == "text":
            await printer.print_text(text, align=args.align)
        elif args.command == "md":
            await printer.print_markdown(text, align=args.align)
        elif args.command == "image":
            await printer.print_image(img, args.rotate, args.gamma, args.sharpen, args.dither, args.mode)


def main() -> None:
    args = build_parser().parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    level = logging.DEBUG if args.verbose else logging.WARNING if args.quiet else logging.INFO
    logging.getLogger("btprinter").setLevel(level)
    try:
        asyncio.run(run(args))
    except PrinterError as e:
        sys.exit(f"error: {e}")
    except KeyboardInterrupt:
        pass
