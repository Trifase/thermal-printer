"""BLE connection to an X5h-class printer."""

import asyncio
import logging
import time
from dataclasses import dataclass
from pathlib import Path

from bleak import BleakClient, BleakScanner
from bleak.backends.device import BLEDevice
from PIL import Image

from . import gray, protocol
from .protocol import DEFAULT_ENERGY, DEFAULT_GRAY_ENERGY, DEFAULT_SPEED, GRAY_SPEED, Frame, Status
from .dither import DEFAULT_GAMMA, DEFAULT_METHOD, DEFAULT_SHARPEN, dither_image
from .markdown import markdown_blocks
from .render import DEFAULT_FONT_SIZE, pack_image, render_blocks, render_text

log = logging.getLogger(__name__)

NAME_PREFIXES = ("X5h-", "MXW")
ADV_SERVICE = "0000af30-0000-1000-8000-00805f9b34fb"
WRITE_CHAR = "0000ae01-0000-1000-8000-00805f9b34fb"
NOTIFY_CHAR = "0000ae02-0000-1000-8000-00805f9b34fb"

CHUNK_SIZE = 180  # upper limit per write. macOS gives MTU 185, so 182 bytes fit
CHUNK_DELAY = 0.02
CONNECT_TIMEOUT = 30.0
REPLY_TIMEOUT = 5.0
DONE_TIMEOUT = 60.0
SEGMENT_BYTES = 6000  # about 100 raw (A2) lines
SEGMENT_LINES = 100  # also limit lines, because BF lines are short
SEGMENTS_IN_FLIGHT = 2
SEGMENT_TIMEOUT = 15.0  # one segment prints in a few seconds
RESYNC_BYTES = 4000
DOTS_PER_MM = 8  # 203 dpi
# Gray data is 4x larger. Small blocks, more of them, and faster writes keep the
# printer fed without overflowing its buffer (device-print-tests-x5h.md, test 8).
GRAY_SEGMENTS_IN_FLIGHT = 6
GRAY_CHUNK_DELAY = 0.02  # LZO halves the data, so the normal delay is fast enough


class PrinterError(Exception):
    pass


@dataclass
class Config:
    energy: int = DEFAULT_ENERGY
    speed: int = DEFAULT_SPEED
    feed_after: int = 80
    font_path: str | None = None  # None: bundled DejaVu Sans / Sans Mono
    font_size: int = DEFAULT_FONT_SIZE
    bold: bool = False
    mono: bool = False
    rle: bool = True  # send lines run-length coded (BF) where that is shorter
    gray_energy: int = DEFAULT_GRAY_ENERGY
    gray_speed: int = GRAY_SPEED


def _matches(device: BLEDevice, adv) -> bool:
    name = adv.local_name or device.name or ""
    return name.startswith(NAME_PREFIXES) or ADV_SERVICE in adv.service_uuids


async def scan(timeout: float = 10.0) -> list[BLEDevice]:
    found = await BleakScanner.discover(timeout=timeout, return_adv=True)
    return [device for device, adv in found.values() if _matches(device, adv)]


async def find(address: str | None = None, timeout: float = 15.0) -> BLEDevice:
    log.info("scanning for %s", address or f"{NAME_PREFIXES}* printer")
    if address:
        device = await BleakScanner.find_device_by_address(address, timeout=timeout)
    else:
        device = await BleakScanner.find_device_by_filter(_matches, timeout=timeout)
    if device is None:
        raise PrinterError(f"printer not found ({address or str(NAME_PREFIXES) + '*'})")
    log.info("found %s (%s)", device.name, device.address)
    return device


class Printer:
    """Async printer client. Use as `async with Printer() as p: await p.print_text("hi")`."""

    def __init__(self, address: str | None = None, config: Config | None = None):
        self.address = address
        self.config = config or Config()
        self._client: BleakClient | None = None
        self._rx = bytearray()
        self._resume = asyncio.Event()
        self._resume.set()
        self._waiters: dict[int, list[asyncio.Future[Frame]]] = {}
        self._closing = False
        self._lost = False
        self.chunk_size = CHUNK_SIZE  # set from the write characteristic on connect

    async def __aenter__(self) -> "Printer":
        await self.connect()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.disconnect()

    async def connect(self) -> None:
        if self.address:
            target = self.address
        else:
            target = await find()
        log.info("connecting to %s", target)
        self._closing = self._lost = False
        self._client = BleakClient(target, timeout=CONNECT_TIMEOUT, disconnected_callback=self._on_disconnect)
        await self._client.connect()
        await self._client.start_notify(NOTIFY_CHAR, self._on_notify)
        self.chunk_size = await self._write_size()
        log.info("connected (%d bytes per write)", self.chunk_size)

    async def _write_size(self) -> int:
        """Largest write without response, at most CHUNK_SIZE.

        BlueZ reports MTU 23 for every link, so use the characteristic value. It can
        start at the default of 20 and grow a moment after the connect.
        """
        char = self._client.services.get_characteristic(WRITE_CHAR)
        if char is None:
            return 20
        for _ in range(4):
            if char.max_write_without_response_size > 20:
                break
            await asyncio.sleep(0.5)
        return max(20, min(CHUNK_SIZE, char.max_write_without_response_size))

    async def disconnect(self) -> None:
        self._closing = True
        if self._client and self._client.is_connected:
            await self._client.disconnect()
            log.info("disconnected")
        self._client = None

    def _on_disconnect(self, _client=None) -> None:
        """The link dropped. Fail all waiting replies at once, so no one waits for a timeout."""
        if self._closing:
            return
        self._lost = True
        log.warning("connection lost (the printer drops the link when the lid opens)")
        for waiters in self._waiters.values():
            for future in waiters:
                if not future.done():
                    future.set_exception(PrinterError("connection lost"))
            waiters.clear()

    def _on_notify(self, _, data: bytearray) -> None:
        self._rx.extend(data)
        for frame in protocol.parse_frames(self._rx):
            log.debug("rx cmd=%02x payload=%s", frame.cmd, frame.payload.hex(" "))
            if frame.cmd == protocol.CMD_FLOW:
                if frame.payload[:1] == bytes([protocol.FLOW_PAUSE]):
                    self._resume.clear()
                else:
                    self._resume.set()
                continue
            waiters = self._waiters.get(frame.cmd)
            while waiters:
                future = waiters.pop(0)
                if not future.done():
                    future.set_result(frame)
                    break

    async def send(self, data: bytes, chunk_delay: float | None = None) -> None:
        if not self._client or not self._client.is_connected:
            raise PrinterError("connection lost" if self._lost else "not connected")
        chunk_delay = CHUNK_DELAY if chunk_delay is None else chunk_delay
        size = self.chunk_size
        for i in range(0, len(data), size):
            await self._resume.wait()
            await self._client.write_gatt_char(WRITE_CHAR, data[i : i + size], response=False)
            await asyncio.sleep(chunk_delay)

    async def _query(self, request: bytes, cmd: int, timeout: float) -> Frame:
        future = asyncio.get_running_loop().create_future()
        self._waiters.setdefault(cmd, []).append(future)
        try:
            await self.send(request)
            return await asyncio.wait_for(future, timeout)
        except TimeoutError:
            raise PrinterError(f"no reply to command {cmd:#04x}") from None
        finally:
            if future in self._waiters.get(cmd, []):
                self._waiters[cmd].remove(future)

    async def status(self, timeout: float | None = None) -> Status:
        frame = await self._query(protocol.get_state(), protocol.CMD_STATE, timeout or REPLY_TIMEOUT)
        return Status.from_payload(frame.payload)

    async def firmware(self) -> str:
        frame = await self._query(protocol.get_info(), protocol.CMD_INFO, REPLY_TIMEOUT)
        return protocol.parse_firmware(frame.payload)

    async def resync(self) -> Status:
        """Recover a printer that waits for the rest of a broken frame.

        If one BLE packet is lost, the printer reads all later data as part of the
        broken frame and stops answering. Zero bytes fill up that frame, and the
        printer then answers A3 again (measured: 4000 bytes after a lost CF block).
        """
        for _ in range(3):
            log.warning("printer does not answer, sending %d zero bytes to resync", RESYNC_BYTES)
            await self.send(bytes(RESYNC_BYTES))
            try:
                return await self.status()
            except PrinterError:
                continue
        raise PrinterError("printer does not answer, even after a resync. Restart the printer")

    async def wait_done(self, timeout: float = DONE_TIMEOUT) -> Status:
        """The printer answers A3 only after it prints all data before it."""
        return await self.status(timeout)

    async def feed(self, lines: int) -> None:
        log.info("feeding %d lines", lines)
        await self.send(protocol.set_speed(protocol.FEED_SPEED) + protocol.feed(lines))
        await self.wait_done()

    async def print_lines(self, lines: list[bytes], check: bool = True) -> None:
        """Print packed 48-byte lines (see render.pack_image)."""
        cfg = self.config
        frames = protocol.print_job_frames(lines, cfg.energy, cfg.speed, cfg.feed_after, cfg.rle)
        await self._print_job(frames, "1-bit", cfg.energy, cfg.speed, check)

    async def print_gray_lines(self, lines: list[bytes], check: bool = True) -> None:
        """Print packed 192-byte gray lines (see gray.pack)."""
        cfg = self.config
        frames = protocol.gray_job_frames(lines, cfg.gray_energy, cfg.gray_speed, cfg.feed_after)
        await self._print_job(
            frames, "gray", cfg.gray_energy, cfg.gray_speed, check,
            segment_lines=protocol.GRAY_BLOCK_LINES,
            in_flight=GRAY_SEGMENTS_IN_FLIGHT,
            chunk_delay=GRAY_CHUNK_DELAY,
        )

    async def _print_job(
        self,
        frames: list[bytes],
        kind: str,
        energy: int,
        speed: int,
        check: bool,
        **pacing,
    ) -> None:
        if check:
            try:
                status = await self.status()
            except PrinterError:
                status = await self.resync()
            if not status.ok:
                raise PrinterError(f"printer not ready, status flags {status.flags:#04x}")
            log.info("printer ready")
            if status.low_power or status.battery_label in ("low", "critical"):
                log.warning(
                    "battery is %s (%s V, about %s%%)",
                    "low" if status.low_power else status.battery_label,
                    status.battery_voltage,
                    status.battery_percent,
                )
        count = sum(protocol.frame_lines(f) for f in frames)
        log.info(
            "printing %d %s lines (%.0f mm), energy %d, speed %d",
            count, kind, count / DOTS_PER_MM, energy, speed,
        )
        start = time.monotonic()
        await self.send_paced(frames, **pacing)
        await self.wait_done()
        log.info("done in %.1f s", time.monotonic() - start)

    async def send_paced(
        self,
        frames: list[bytes],
        segment_lines: int | None = None,
        in_flight: int | None = None,
        chunk_delay: float | None = None,
    ) -> None:
        """Send frames without overflowing the printer buffer.

        The X5h sends no pause message when its buffer is full. It drops data instead.
        So send segments that each end with an A3 query, and keep at most
        `in_flight` segments unanswered. The printer answers A3 only after it
        prints the data before it. Gray data needs smaller segments and more of them
        (see print_gray_lines).
        """
        segment_lines = segment_lines or SEGMENT_LINES
        in_flight = in_flight or SEGMENTS_IN_FLIGHT
        total = sum(protocol.frame_lines(f) for f in frames)
        pending: list[tuple[asyncio.Future[Frame], int]] = []
        try:
            await self._send_segments(frames, segment_lines, in_flight, chunk_delay, total, pending)
        finally:
            # After an abort, drop the replies that no one waits for any more.
            for future, _ in pending:
                if not future.done():
                    future.cancel()
                elif not future.cancelled():
                    future.exception()  # mark a failed reply as read
                if future in self._waiters.get(protocol.CMD_STATE, []):
                    self._waiters[protocol.CMD_STATE].remove(future)

    async def _send_segments(self, frames, segment_lines, in_flight, chunk_delay, total, pending) -> None:
        segment = bytearray()
        sent_lines = in_segment = 0
        for i, frame in enumerate(frames):
            segment += frame
            lines = protocol.frame_lines(frame)
            sent_lines += lines
            in_segment += lines
            full = len(segment) >= SEGMENT_BYTES or in_segment >= segment_lines
            if not full and i < len(frames) - 1:
                continue
            in_segment = 0
            if len(pending) >= in_flight:
                await self._wait_segment(*pending[0], total)
                pending.pop(0)
            future = asyncio.get_running_loop().create_future()
            self._waiters.setdefault(protocol.CMD_STATE, []).append(future)
            pending.append((future, sent_lines))
            await self.send(bytes(segment) + protocol.get_state(), chunk_delay)
            segment.clear()
        while pending:
            await self._wait_segment(*pending[0], total)
            pending.pop(0)

    async def _wait_segment(self, future: "asyncio.Future[Frame]", printed: int, total: int) -> None:
        try:
            frame = await self._wait_reply(future, SEGMENT_TIMEOUT)
        except PrinterError:
            if self._lost:
                raise PrinterError(
                    f"connection lost after about {printed} of {total} lines; job aborted. "
                    "Check the lid and the paper"
                ) from None
            await self.resync()
            raise PrinterError(
                f"printer stopped after about {printed} of {total} lines (lost data); job aborted"
            ) from None
        status = Status.from_payload(frame.payload)
        if not status.ok:
            problem = "paper out or lid open" if status.paper_out else f"status flags {status.flags:#04x}"
            raise PrinterError(f"{problem} after about {printed} of {total} lines; job aborted")
        if total:
            log.info("printed %d/%d lines (%d%%)", printed, total, 100 * printed // total)

    async def _wait_reply(self, future: "asyncio.Future[Frame]", timeout: float = DONE_TIMEOUT) -> Frame:
        try:
            return await asyncio.wait_for(future, timeout)
        except TimeoutError:
            raise PrinterError("printer stopped answering during the print") from None

    async def print_text(
        self,
        text: str,
        size: int | None = None,
        align: str = "left",
        bold: bool | None = None,
        mono: bool | None = None,
    ) -> None:
        """Print text. `size`, `bold` and `mono` override the config for this call."""
        cfg = self.config
        log.info("rendering text")
        lines = render_text(
            text,
            cfg.font_path,
            size or cfg.font_size,
            align,
            cfg.bold if bold is None else bold,
            cfg.mono if mono is None else mono,
        )
        await self.print_lines(lines)

    async def print_markdown(self, text: str, size: int | None = None, align: str = "left") -> None:
        """Print Markdown with the bundled fonts. `align` is the start value."""
        log.info("rendering markdown")
        await self.print_lines(render_blocks(markdown_blocks(text, size or self.config.font_size, align)))

    async def print_image(
        self,
        image: Image.Image | str | Path,
        rotate: bool = True,
        gamma: float = DEFAULT_GAMMA,
        sharpen: float = DEFAULT_SHARPEN,
        method: str = DEFAULT_METHOD,
        mode: str = "1bit",
    ) -> None:
        """Print a photo or picture.

        mode: "1bit" dithers to black and white with `method` (a name from
            `dither.METHODS`). "gray" prints 13 gray levels with a light dither,
            "gray-flat" the same levels without dither. Gray uses `config.gray_energy`.
        """
        img = image if isinstance(image, Image.Image) else Image.open(image)
        if mode == "1bit":
            log.info("dithering image %dx%d with %s", img.width, img.height, method)
            await self.print_lines(pack_image(dither_image(img, rotate, gamma, sharpen, method)))
            return
        log.info("converting image %dx%d to %s", img.width, img.height, mode)
        await self.print_gray_lines(gray.pack(gray.gray_levels(img, rotate, gamma, sharpen, mode)))
