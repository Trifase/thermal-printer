"""MXW01 BLE thermal printer driver (header 0x22 0x21, 384 dots width)."""

import asyncio
import io
import json
import logging
import socket
import struct
import sys
from dataclasses import dataclass
from typing import Literal

from bleak import BleakClient, BleakScanner
from PIL import Image

from . import dither, markdown, render
from .dither import dither_image
from .markdown import markdown_blocks
from .render import BYTES_PER_LINE, DEFAULT_FONT_SIZE, WIDTH, render_blocks, render_text

log = logging.getLogger(__name__)

CHAR_CONTROL = "0000ae01-0000-1000-8000-00805f9b34fb"
CHAR_NOTIFY = "0000ae02-0000-1000-8000-00805f9b34fb"
CHAR_DATA = "0000ae03-0000-1000-8000-00805f9b34fb"

# ESP32 TCP <-> BLE Bridge binary framing: [type:1][len:2 LE][payload]
BRIDGE_CMD_CONNECT = 0x01
BRIDGE_CMD_DISCONNECT = 0x02
BRIDGE_CMD_WRITE_CONTROL = 0x03
BRIDGE_CMD_WRITE_DATA = 0x04
BRIDGE_CMD_GET_INFO = 0x05
BRIDGE_CMD_PING = 0x06

BRIDGE_EVT_NOTIFY = 0x80
BRIDGE_EVT_CONNECT_RESULT = 0x81
BRIDGE_EVT_DISCONNECTED = 0x82
BRIDGE_EVT_INFO = 0x85
BRIDGE_EVT_PONG = 0x86

MIN_DATA_BYTES = 90 * BYTES_PER_LINE  # 4320 bytes minimum buffer

CRC_TABLE = [
    0x00, 0x07, 0x0E, 0x09, 0x1C, 0x1B, 0x12, 0x15, 0x38, 0x3F, 0x36, 0x31,
    0x24, 0x23, 0x2A, 0x2D, 0x70, 0x77, 0x7E, 0x79, 0x6C, 0x6B, 0x62, 0x65,
    0x48, 0x4F, 0x46, 0x41, 0x54, 0x53, 0x5A, 0x5D, 0xE0, 0xE7, 0xEE, 0xE9,
    0xFC, 0xFB, 0xF2, 0xF5, 0xD8, 0xDF, 0xD6, 0xD1, 0xC4, 0xC3, 0xCA, 0xCD,
    0x90, 0x97, 0x9E, 0x99, 0x8C, 0x8B, 0x82, 0x85, 0xA8, 0xAF, 0xA6, 0xA1,
    0xB4, 0xB3, 0xBA, 0xBD, 0xC7, 0xC0, 0xC9, 0xCE, 0xDB, 0xDC, 0xD5, 0xD2,
    0xFF, 0xF8, 0xF1, 0xF6, 0xE3, 0xE4, 0xED, 0xEA, 0xB7, 0xB0, 0xB9, 0xBE,
    0xAB, 0xAC, 0xA5, 0xA2, 0x8F, 0x88, 0x81, 0x86, 0x93, 0x94, 0x9D, 0x9A,
    0x27, 0x20, 0x29, 0x2E, 0x3B, 0x3C, 0x35, 0x32, 0x1F, 0x18, 0x11, 0x16,
    0x03, 0x04, 0x0D, 0x0A, 0x57, 0x50, 0x59, 0x5E, 0x4B, 0x4C, 0x45, 0x42,
    0x6F, 0x68, 0x61, 0x66, 0x73, 0x74, 0x7D, 0x7A, 0x89, 0x8E, 0x87, 0x80,
    0x95, 0x92, 0x9B, 0x9C, 0xB1, 0xB6, 0xBF, 0xB8, 0xAD, 0xAA, 0xA3, 0xA4,
    0xF9, 0xFE, 0xF7, 0xF0, 0xE5, 0xE2, 0xEB, 0xEC, 0xC1, 0xC6, 0xCF, 0xC8,
    0xDD, 0xDA, 0xD3, 0xD4, 0x69, 0x6E, 0x67, 0x60, 0x75, 0x72, 0x7B, 0x7C,
    0x51, 0x56, 0x5F, 0x58, 0x4D, 0x4A, 0x43, 0x44, 0x19, 0x1E, 0x17, 0x10,
    0x05, 0x02, 0x0B, 0x0C, 0x21, 0x26, 0x2F, 0x28, 0x3D, 0x3A, 0x33, 0x34,
    0x4E, 0x49, 0x40, 0x47, 0x52, 0x55, 0x5C, 0x5B, 0x76, 0x71, 0x78, 0x7F,
    0x6A, 0x6D, 0x64, 0x63, 0x3E, 0x39, 0x30, 0x37, 0x22, 0x25, 0x2C, 0x2B,
    0x06, 0x01, 0x08, 0x0F, 0x1A, 0x1D, 0x14, 0x13, 0xAE, 0xA9, 0xA0, 0xA7,
    0xB2, 0xB5, 0xBC, 0xBB, 0x96, 0x91, 0x98, 0x9F, 0x8A, 0x8D, 0x84, 0x83,
    0xDE, 0xD9, 0xD0, 0xD7, 0xC2, 0xC5, 0xCC, 0xCB, 0xE6, 0xE1, 0xE8, 0xEF,
    0xFA, 0xFD, 0xF4, 0xF3
]


def crc8(data: bytes) -> int:
    val = 0
    for b in data:
        val = CRC_TABLE[(val ^ b) & 0xFF]
    return val & 0xFF


def make_command(cmd: int, payload: bytes) -> bytes:
    length = len(payload)
    header = bytes([0x22, 0x21, cmd, 0x00, length & 0xFF, (length >> 8) & 0xFF])
    body = header + payload
    crc = crc8(payload)
    return body + bytes([crc, 0xFF])


@dataclass
class PrinterStatus:
    printing: bool = False
    battery_low: bool = False
    overheat: bool = False
    battery_level: int = 100
    temperature: int = 20

    @classmethod
    def from_payload(cls, payload: bytes) -> "PrinterStatus":
        st = payload[6] if len(payload) >= 7 else 0
        bat = payload[3] if len(payload) >= 4 else 100
        temp = payload[4] if len(payload) >= 5 else 20
        return cls(
            printing=bool(st & 0x01),
            battery_low=bool(st & 0x10) or (bat < 15),
            overheat=bool(st & 0x20) or (temp > 65),
            battery_level=bat,
            temperature=temp,
        )


class MXW01Printer:
    """Client for MXW01 Bluetooth thermal printers (direct BLE or ESP32 TCP bridge)."""

    def __init__(
        self,
        address: str = "48:0F:57:52:D1:A8",
        intensity: int = 0x5D,
        bridge_host: str | None = None,
        bridge_port: int = 9100,
    ):
        self.address = address
        self.intensity = intensity
        self.bridge_host = bridge_host
        self.bridge_port = bridge_port

        self._client: BleakClient | None = None
        self._lock = asyncio.Lock()
        self._events: dict[int, asyncio.Event] = {}
        self._payloads: dict[int, bytes] = {}

        # ESP32 TCP bridge state
        self._tcp_reader: asyncio.StreamReader | None = None
        self._tcp_writer: asyncio.StreamWriter | None = None
        self._tcp_reader_task: asyncio.Task | None = None
        self._bridge_ble_connected: bool = False
        self._connect_future: asyncio.Future | None = None
        self._info_future: asyncio.Future | None = None

    @property
    def uses_bridge(self) -> bool:
        return bool(self.bridge_host)

    @property
    def is_connected(self) -> bool:
        if self.uses_bridge:
            return bool(
                self._tcp_writer
                and not self._tcp_writer.is_closing()
                and self._bridge_ble_connected
            )
        return bool(self._client and self._client.is_connected)

    def _on_disconnect(self, client: BleakClient) -> None:
        log.warning("MXW01 disconnected callback triggered")
        if self._client is client:
            self._client = None

    # ---------------- ESP32 TCP Bridge Transport ----------------
    async def _ensure_tcp(self, timeout: float = 10.0) -> None:
        if self._tcp_writer and not self._tcp_writer.is_closing() and self._tcp_reader_task and not self._tcp_reader_task.done():
            return
        await self._close_tcp()
        log.info("Opening TCP link to ESP32 bridge %s:%d...", self.bridge_host, self.bridge_port)
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self.bridge_host, self.bridge_port),
            timeout=timeout,
        )
        sock = writer.get_extra_info("socket")
        if sock is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            except OSError:
                pass
        self._tcp_reader = reader
        self._tcp_writer = writer
        self._tcp_reader_task = asyncio.create_task(self._tcp_read_loop())

    async def _close_tcp(self) -> None:
        self._bridge_ble_connected = False
        if self._tcp_reader_task:
            self._tcp_reader_task.cancel()
            try:
                await self._tcp_reader_task
            except (asyncio.CancelledError, Exception):
                pass
            self._tcp_reader_task = None
        if self._tcp_writer:
            try:
                self._tcp_writer.close()
                await self._tcp_writer.wait_closed()
            except Exception:
                pass
            self._tcp_writer = None
        self._tcp_reader = None
        if self._connect_future and not self._connect_future.done():
            self._connect_future.set_exception(ConnectionError("TCP bridge closed"))
        if self._info_future and not self._info_future.done():
            self._info_future.set_exception(ConnectionError("TCP bridge closed"))

    async def _send_bridge_frame(self, frame_type: int, payload: bytes = b"") -> None:
        if not self._tcp_writer or self._tcp_writer.is_closing():
            raise ConnectionError("ESP32 TCP bridge is not connected")
        header = struct.pack("<BH", frame_type, len(payload))
        self._tcp_writer.write(header + payload)
        await self._tcp_writer.drain()

    async def _tcp_read_loop(self) -> None:
        assert self._tcp_reader is not None
        try:
            while True:
                hdr = await self._tcp_reader.readexactly(3)
                frame_type, length = struct.unpack("<BH", hdr)
                payload = await self._tcp_reader.readexactly(length) if length else b""

                if frame_type == BRIDGE_EVT_NOTIFY:
                    self._on_notify(None, bytearray(payload))
                elif frame_type == BRIDGE_EVT_CONNECT_RESULT:
                    ok = len(payload) >= 1 and payload[0] == 1
                    err = payload[1:].decode("utf-8", errors="replace") if len(payload) > 1 else ""
                    self._bridge_ble_connected = ok
                    if self._connect_future and not self._connect_future.done():
                        if ok:
                            self._connect_future.set_result(True)
                        else:
                            self._connect_future.set_exception(
                                RuntimeError(err or "ESP32 bridge failed to connect to MXW01")
                            )
                elif frame_type == BRIDGE_EVT_DISCONNECTED:
                    log.warning("ESP32 bridge reported MXW01 BLE disconnected")
                    self._bridge_ble_connected = False
                elif frame_type == BRIDGE_EVT_INFO:
                    if self._info_future and not self._info_future.done():
                        try:
                            self._info_future.set_result(json.loads(payload.decode("utf-8")))
                        except Exception as e:
                            self._info_future.set_exception(e)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("ESP32 TCP bridge read loop ended: %s", e)
            self._bridge_ble_connected = False
            if self._connect_future and not self._connect_future.done():
                self._connect_future.set_exception(ConnectionError(f"TCP bridge error: {e}"))
            if self._info_future and not self._info_future.done():
                self._info_future.set_exception(ConnectionError(f"TCP bridge error: {e}"))

    async def get_bridge_info(self, timeout: float = 4.0) -> dict | None:
        """Query live bridge status (BLE RSSI, Wi-Fi RSSI, MTU, uptime)."""
        if not self.uses_bridge:
            return None
        await self._ensure_tcp(timeout=timeout)
        loop = asyncio.get_running_loop()
        self._info_future = loop.create_future()
        await self._send_bridge_frame(BRIDGE_CMD_GET_INFO)
        return await asyncio.wait_for(self._info_future, timeout=timeout)

    # ---------------- Local BlueZ Helpers ----------------
    async def _find_device(self, timeout: float):
        """Find the printer and keep discovery on until connect() returns.

        BlueZ removes an unpaired device from its cache when discovery stops, so
        connecting after a normal scan can fail with "device not found".
        """
        found = asyncio.Event()
        picked: dict = {}

        def on_detect(device, adv) -> None:
            if device.address.upper() == self.address.upper() and "device" not in picked:
                picked["device"] = device
                found.set()

        scanner = BleakScanner(detection_callback=on_detect)
        await scanner.start()
        try:
            await asyncio.wait_for(found.wait(), timeout)
        except TimeoutError:
            await scanner.stop()
            raise RuntimeError(
                f"Printer {self.address} not found. Power it on and close the vendor app."
            ) from None
        return scanner, picked["device"]

    async def _prefer_le(self, device) -> bool:
        """Try to force BlueZ to connect over LE on Linux."""
        if sys.platform != "linux":
            return True
        path = device.details.get("path") if device.details else None
        if not path:
            return True
        try:
            from dbus_fast import BusType, Variant
            from dbus_fast.aio import MessageBus
        except ImportError as e:
            log.debug("Cannot select the LE bearer: dbus-fast is missing (%s)", e)
            return False

        try:
            bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
        except Exception as e:
            log.debug("Cannot select the LE bearer: system D-Bus unavailable (%s)", e)
            return False

        try:
            introspection = await bus.introspect("org.bluez", path)
            obj = bus.get_proxy_object("org.bluez", path, introspection)
            props = obj.get_interface("org.freedesktop.DBus.Properties")
            await props.call_set(
                "org.bluez.Device1", "PreferredBearer", Variant("s", "le")
            )
        except Exception as e:
            log.debug("BlueZ PreferredBearer is unavailable (%s)", e)
            return False
        finally:
            bus.disconnect()

        log.info("MXW01 preferred bearer: le")
        return True

    # ---------------- Unified Connect / Disconnect / Write ----------------
    async def connect(self, timeout: float = 20.0) -> None:
        if self.uses_bridge:
            if self.is_connected:
                return
            log.info("Connecting to MXW01 via ESP32 bridge %s:%d...", self.bridge_host, self.bridge_port)
            for attempt in range(1, 4):
                try:
                    await self._ensure_tcp(timeout=min(timeout, 10.0))
                    loop = asyncio.get_running_loop()
                    self._connect_future = loop.create_future()
                    await self._send_bridge_frame(BRIDGE_CMD_CONNECT)
                    await asyncio.wait_for(self._connect_future, timeout=timeout)
                    log.info("Connected to MXW01 via ESP32 bridge (attempt %d)", attempt)
                    return
                except Exception as e:
                    log.warning("Bridge connect attempt %d failed: %s", attempt, e)
                    await self._close_tcp()
                    if attempt == 3:
                        raise
                    await asyncio.sleep(1.5)
            return

        if self._client and self._client.is_connected:
            return
        log.info("Connecting to MXW01 at %s...", self.address)
        prefer_ok = True
        for attempt in range(1, 4):
            scanner = None
            client = None
            try:
                scanner, device = await self._find_device(timeout)
                prefer_ok = await self._prefer_le(device)
                client = BleakClient(device, timeout=timeout, disconnected_callback=self._on_disconnect)
                await client.connect()
                await scanner.stop()
                scanner = None
                await client.start_notify(CHAR_NOTIFY, self._on_notify)
                self._client = client
                log.info("Connected to MXW01 (attempt %d)", attempt)
                return
            except Exception as e:
                if scanner is not None:
                    await scanner.stop()
                if client is not None and client.is_connected:
                    await client.disconnect()
                log.warning("Connection attempt %d failed: %s", attempt, e)
                if attempt == 3:
                    if sys.platform == "linux" and not prefer_ok:
                        raise RuntimeError(
                            "Could not connect. If `sudo btmon` shows 'Page Timeout', "
                            "enable BlueZ experimental mode: set `Experimental = true` "
                            "under [General] in /etc/bluetooth/main.conf and run "
                            "`sudo systemctl restart bluetooth`."
                        ) from e
                    raise
                await asyncio.sleep(1.5)

    async def disconnect(self) -> None:
        if self.uses_bridge:
            try:
                if self._tcp_writer and not self._tcp_writer.is_closing():
                    await self._send_bridge_frame(BRIDGE_CMD_DISCONNECT)
            except Exception:
                pass
            await self._close_tcp()
            log.info("Disconnected from MXW01 (via ESP32 bridge)")
            return

        if self._client and self._client.is_connected:
            await self._client.disconnect()
            log.info("Disconnected from MXW01")
        self._client = None

    async def _write_control(self, data: bytes) -> None:
        if self.uses_bridge:
            await self._send_bridge_frame(BRIDGE_CMD_WRITE_CONTROL, data)
        else:
            await self._client.write_gatt_char(CHAR_CONTROL, data, response=False)

    async def _write_data(self, data: bytes) -> None:
        if self.uses_bridge:
            await self._send_bridge_frame(BRIDGE_CMD_WRITE_DATA, data)
        else:
            await self._client.write_gatt_char(CHAR_DATA, data, response=False)

    def _on_notify(self, _, data: bytearray) -> None:
        if len(data) >= 6 and data[0] == 0x22 and data[1] == 0x21:
            cmd = data[2]
            payload_len = data[4] | (data[5] << 8)
            payload = bytes(data[6 : 6 + payload_len])
            self._payloads[cmd] = payload
            if cmd in self._events:
                self._events[cmd].set()

    async def _wait_for_cmd(self, cmd: int, timeout: float = 5.0) -> bytes:
        event = self._events.setdefault(cmd, asyncio.Event())
        event.clear()
        try:
            await asyncio.wait_for(event.wait(), timeout=timeout)
            return self._payloads.get(cmd, b"")
        except TimeoutError:
            log.warning("Timeout waiting for reply cmd 0x%02x", cmd)
            return b""

    async def get_status(self) -> PrinterStatus:
        async with self._lock:
            await self.connect()
            cmd = make_command(0xA1, bytes([0x00]))
            await self._write_control(cmd)
            payload = await self._wait_for_cmd(0xA1, timeout=3.0)
            if not payload:
                raise RuntimeError("No status reply (0xA1) from MXW01")
            return PrinterStatus.from_payload(payload)

    async def print_lines(self, lines: list[bytes], feed_lines: int = 40) -> None:
        """Stream raw 48-byte raster lines to the printer."""
        async with self._lock:
            await self.connect()

            # 1. Intensity
            cmd_intensity = make_command(0xA2, bytes([self.intensity]))
            await self._write_control(cmd_intensity)
            await asyncio.sleep(0.05)

            # 2. Append feed blank lines
            all_lines = list(lines)
            if feed_lines > 0:
                blank = bytes(BYTES_PER_LINE)
                all_lines.extend(blank for _ in range(feed_lines))

            buf = b"".join(all_lines)
            if len(buf) < MIN_DATA_BYTES:
                buf += bytes(MIN_DATA_BYTES - len(buf))
            # The A9 line count must cover the padding too, otherwise a short
            # job tells the printer fewer lines than the data that follows.
            total_lines = len(buf) // BYTES_PER_LINE

            # 3. Print Request
            req_payload = bytes([total_lines & 0xFF, (total_lines >> 8) & 0xFF, 0x30, 0x00])
            cmd_req = make_command(0xA9, req_payload)
            await self._write_control(cmd_req)
            ack = await self._wait_for_cmd(0xA9, timeout=3.0)
            if not ack:
                raise RuntimeError("printer did not acknowledge the print request")
            if ack[0] != 0:
                raise RuntimeError(f"print request rejected ({ack.hex()})")

            # 4. Stream data chunks. BlueZ can expose a 23-byte MTU, so use the
            # characteristic's maximum and never exceed the protocol's 48 bytes.
            if self.uses_bridge:
                chunk_size = BYTES_PER_LINE
            else:
                char = self._client.services.get_characteristic(CHAR_DATA)
                max_write = char.max_write_without_response_size if char else 20
                chunk_size = max(20, min(48, max_write))

            for i in range(0, len(buf), chunk_size):
                chunk = buf[i : i + chunk_size]
                await self._write_data(chunk)
                await asyncio.sleep(0.015 * len(chunk) / BYTES_PER_LINE)

            # 5. Flush
            cmd_flush = make_command(0xAD, bytes([0x00]))
            await self._write_control(cmd_flush)

            # 6. Wait for Print Complete
            await self._wait_for_cmd(0xAA, timeout=20.0)

    async def print_text(
        self,
        text: str,
        size: int = DEFAULT_FONT_SIZE,
        align: str = "left",
        bold: bool = False,
        mono: bool = False,
        font_path: str | None = None,
        feed_lines: int = 40,
    ) -> None:
        lines = render_text(text, font_path=font_path, size=size, align=align, bold=bold, mono=mono)
        await self.print_lines(lines, feed_lines=feed_lines)

    async def print_markdown(
        self,
        md_text: str,
        size: int = DEFAULT_FONT_SIZE,
        align: str = "left",
        feed_lines: int = 40,
    ) -> None:
        blocks = markdown_blocks(md_text, size=size, align=align)
        lines = render_blocks(blocks)
        await self.print_lines(lines, feed_lines=feed_lines)

    async def print_image(
        self,
        image_input: Image.Image | bytes | str,
        dither_method: str = "stucki",
        feed_lines: int = 40,
    ) -> None:
        if isinstance(image_input, (bytes, bytearray)):
            img = Image.open(io.BytesIO(image_input))
        elif isinstance(image_input, str):
            img = Image.open(image_input)
        else:
            img = image_input

        # Rotate landscape if wider than tall
        if img.width > img.height:
            img = img.rotate(90, expand=True)

        dithered = dither_image(img, method=dither_method)
        lines = render.pack_image(dithered)
        await self.print_lines(lines, feed_lines=feed_lines)
