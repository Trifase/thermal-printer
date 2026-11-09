"""Frame format and command builders for X5h-class printers.

See docs/specs/README.md for the protocol description.
"""

from dataclasses import dataclass

WIDTH = 384
BYTES_PER_LINE = WIDTH // 8

HEADER = b"\x51\x78"
FOOTER = 0xFF
DIR_TO_PRINTER = 0x00
DIR_FROM_PRINTER = 0x01

CMD_RETRACT = 0xA0
CMD_FEED = 0xA1
CMD_LINE = 0xA2
CMD_LINE_RLE = 0xBF
LINE_CMDS = (CMD_LINE, CMD_LINE_RLE)
CMD_GRAY_BLOCK = 0xCF
CMD_STATE = 0xA3
CMD_QUALITY = 0xA4
CMD_LATTICE = 0xA6
CMD_INFO = 0xA8
CMD_UPDATE = 0xA9
CMD_FLOW = 0xAE
CMD_ENERGY = 0xAF
CMD_DEVICE_ID = 0xBB
CMD_SPEED = 0xBD
CMD_APPLY_ENERGY = 0xBE

LATTICE_START = bytes.fromhex("aa551738445f5f5f44382c")
LATTICE_END = bytes.fromhex("aa55170000000000000017")

FLOW_PAUSE = 0x10
FLOW_RESUME = 0x00

DEFAULT_ENERGY = 10000  # 8000-12000 tested good at speed 10 and 32
DEFAULT_SPEED = 32
FEED_SPEED = 8

# Status flags in byte 0 of the A3 reply (from kitty-printer). Only 0x01 is confirmed
# on the X5h: no paper, or lid open. See docs/specs/device-probe-x5h.md.
STATUS_PAPER_OUT = 0x01
STATUS_COVER_OPEN = 0x02
STATUS_OVERHEAT = 0x04
STATUS_LOW_POWER = 0x08
STATUS_PAUSED = 0x10
STATUS_BUSY = 0x80

# Single lithium cell, (volts, percent) points of a simple discharge curve.
BATTERY_CURVE = (
    (3.0, 0),
    (3.3, 5),
    (3.5, 10),
    (3.6, 20),
    (3.7, 40),
    (3.8, 60),
    (3.9, 70),
    (4.0, 80),
    (4.1, 90),
    (4.2, 100),
)
BATTERY_FULL_PERCENT = 90
BATTERY_GOOD_PERCENT = 40
BATTERY_LOW_PERCENT = 15


def _make_crc_table() -> list[int]:
    table = []
    for i in range(256):
        crc = i
        for _ in range(8):
            crc = ((crc << 1) ^ 0x07) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
        table.append(crc)
    return table


_CRC_TABLE = _make_crc_table()


def crc8(data: bytes) -> int:
    """CRC-8, polynomial 0x07, initial value 0."""
    crc = 0
    for b in data:
        crc = _CRC_TABLE[crc ^ b]
    return crc


def frame(cmd: int, payload: bytes, direction: int = DIR_TO_PRINTER) -> bytes:
    return (
        HEADER
        + bytes([cmd, direction])
        + len(payload).to_bytes(2, "little")
        + payload
        + bytes([crc8(payload), FOOTER])
    )


def _u16(value: int) -> bytes:
    if not 0 <= value <= 0xFFFF:
        raise ValueError(f"value {value} out of range 0..65535")
    return value.to_bytes(2, "little")


def get_state() -> bytes:
    return frame(CMD_STATE, b"\x00")


def get_info() -> bytes:
    return frame(CMD_INFO, b"\x00")


def feed(lines: int) -> bytes:
    return frame(CMD_FEED, _u16(lines))


def retract(lines: int) -> bytes:
    return frame(CMD_RETRACT, _u16(lines))


def set_speed(speed: int) -> bytes:
    if not 0 <= speed <= 0xFF:
        raise ValueError(f"speed {speed} out of range 0..255")
    return frame(CMD_SPEED, bytes([speed]))


def set_energy(energy: int) -> bytes:
    return frame(CMD_ENERGY, _u16(energy))


def set_mode(mode: int = 0x00) -> bytes:
    """BE: print mode. The vendor app sends 00 for images and 01 for text."""
    return frame(CMD_APPLY_ENERGY, bytes([mode]))


def apply_energy() -> bytes:
    return frame(CMD_APPLY_ENERGY, b"\x01")


def set_quality(value: int = 0x32) -> bytes:
    return frame(CMD_QUALITY, bytes([value]))


def update_device() -> bytes:
    return frame(CMD_UPDATE, b"\x00")


def lattice_start() -> bytes:
    return frame(CMD_LATTICE, LATTICE_START)


def lattice_end() -> bytes:
    return frame(CMD_LATTICE, LATTICE_END)


def line(data: bytes) -> bytes:
    if len(data) != BYTES_PER_LINE:
        raise ValueError(f"line must be {BYTES_PER_LINE} bytes, got {len(data)}")
    return frame(CMD_LINE, data)


def rle(data: bytes) -> bytes:
    """Run-length code one line, as the vendor app does for command BF.

    Each byte is `black << 7 | run`, with a run of 1 to 127 dots, from left to right.
    """
    out = bytearray()
    current, run = data[0] & 1, 0
    for x in range(len(data) * 8):
        dot = (data[x // 8] >> (x % 8)) & 1
        if dot != current or run == 127:
            out.append(current << 7 | run)
            current, run = dot, 0
        run += 1
    out.append(current << 7 | run)
    return bytes(out)


def line_auto(data: bytes) -> bytes:
    """BF if the run-length coded line is not longer than the raw line, else A2."""
    if len(data) != BYTES_PER_LINE:
        raise ValueError(f"line must be {BYTES_PER_LINE} bytes, got {len(data)}")
    coded = rle(data)
    return frame(CMD_LINE_RLE, coded) if len(coded) <= BYTES_PER_LINE else frame(CMD_LINE, data)


def print_job(
    lines: list[bytes],
    energy: int = DEFAULT_ENERGY,
    speed: int = DEFAULT_SPEED,
    feed_after: int = 80,
    compress: bool = True,
) -> bytes:
    """All frames for one print job, in the order confirmed on the X5h."""
    return b"".join(print_job_frames(lines, energy, speed, feed_after, compress))


def print_job_frames(
    lines: list[bytes],
    energy: int = DEFAULT_ENERGY,
    speed: int = DEFAULT_SPEED,
    feed_after: int = 80,
    compress: bool = True,
    mode: int = 0x00,
) -> list[bytes]:
    """Frames in the order of the vendor app: A4 33, AF, BE 00, BD, lines.

    With the older Cat-Printer order (A4, BD, AF, BE 01, A9, lattice), the X5h
    applied the energy one job late. See docs/specs/device-print-tests-x5h.md.
    `compress` sends lines as BF (run-length) where that is shorter, else A2.
    """
    encode = line_auto if compress else line
    frames = [
        set_quality(0x33),
        set_energy(energy),
        set_mode(mode),
        set_speed(speed),
        encode(bytes(BYTES_PER_LINE)),  # the first line must be blank
        *(encode(data) for data in lines),
    ]
    if feed_after:
        frames += [set_speed(FEED_SPEED), feed(feed_after)]
    return frames


@dataclass(frozen=True)
class Frame:
    cmd: int
    direction: int
    payload: bytes


def parse_frames(buffer: bytearray) -> list[Frame]:
    """Take all complete frames out of the buffer. Bytes before a header are dropped."""
    frames = []
    while True:
        start = buffer.find(HEADER)
        if start < 0:
            del buffer[: max(0, len(buffer) - 1)]
            return frames
        del buffer[:start]
        if len(buffer) < 6:
            return frames
        length = int.from_bytes(buffer[4:6], "little")
        end = 6 + length + 2
        if len(buffer) < end:
            return frames
        payload = bytes(buffer[6 : 6 + length])
        valid = buffer[end - 2] == crc8(payload) and buffer[end - 1] == FOOTER
        if valid:
            frames.append(Frame(buffer[2], buffer[3], payload))
            del buffer[:end]
        else:
            del buffer[:2]


@dataclass(frozen=True)
class Status:
    flags: int
    raw: bytes

    @property
    def paper_out(self) -> bool:
        return bool(self.flags & STATUS_PAPER_OUT)

    @property
    def cover_open(self) -> bool:
        return bool(self.flags & STATUS_COVER_OPEN)

    @property
    def overheat(self) -> bool:
        return bool(self.flags & STATUS_OVERHEAT)

    @property
    def low_power(self) -> bool:
        return bool(self.flags & STATUS_LOW_POWER)

    @property
    def paper_sensor(self) -> int | None:
        """Raw paper sensor value (byte 1). About 12-14 with paper, 26-27 without."""
        return self.raw[1] if len(self.raw) > 1 else None

    @property
    def battery_voltage(self) -> float | None:
        """Battery voltage in volts (byte 2 is in 0.1 V units). Rises while charging."""
        return self.raw[2] / 10 if len(self.raw) > 2 else None

    @property
    def battery_percent(self) -> int | None:
        """Estimated charge, 0..100, from the voltage with a simple lithium curve.

        This is only an estimate. It reads high while charging, because the
        voltage jumps up when USB power is connected.
        """
        volts = self.battery_voltage
        if volts is None:
            return None
        points = BATTERY_CURVE
        if volts <= points[0][0]:
            return 0
        if volts >= points[-1][0]:
            return 100
        for (v0, p0), (v1, p1) in zip(points, points[1:]):
            if volts <= v1:
                return round(p0 + (p1 - p0) * (volts - v0) / (v1 - v0))
        return 100

    @property
    def battery_label(self) -> str | None:
        """Short label: "full", "good", "low" or "critical" (None without voltage).

        Based on the estimated percentage, so it reads high while charging.
        """
        percent = self.battery_percent
        if percent is None:
            return None
        if percent >= BATTERY_FULL_PERCENT:
            return "full"
        if percent >= BATTERY_GOOD_PERCENT:
            return "good"
        if percent >= BATTERY_LOW_PERCENT:
            return "low"
        return "critical"

    @property
    def ok(self) -> bool:
        errors = STATUS_PAPER_OUT | STATUS_COVER_OPEN | STATUS_OVERHEAT | STATUS_LOW_POWER
        return not self.flags & errors

    @classmethod
    def from_payload(cls, payload: bytes) -> "Status":
        return cls(flags=payload[0] if payload else 0, raw=payload)


def parse_firmware(payload: bytes) -> str:
    """A8 reply: 3 unknown bytes, then a NUL-terminated version string."""
    return payload[3:].split(b"\x00", 1)[0].decode("ascii", errors="replace")


# 4-bit gray mode (measured on the X5h, docs/specs/device-print-tests-x5h.md tests 7 and 8).
GRAY_BYTES_PER_LINE = WIDTH // 2
DEFAULT_GRAY_ENERGY = 4715  # vendor app value for X5h gray images
GRAY_SPEED = 40
GRAY_BLOCK_LINES = 10


def pack_gray_line(levels) -> bytes:
    """Pack 384 levels (0 white .. 15 black). The left dot is in the low nibble."""
    if len(levels) != WIDTH:
        raise ValueError(f"line must have {WIDTH} dots, got {len(levels)}")
    return bytes(int(levels[x]) | int(levels[x + 1]) << 4 for x in range(0, WIDTH, 2))


def gray_block(raw: bytes) -> bytes:
    """CF frame: raw length, LZO1X length (both uint16 LE), LZO1X data."""
    from lzallright import LZOCompressor

    packed = LZOCompressor().compress(raw)
    payload = len(raw).to_bytes(2, "little") + len(packed).to_bytes(2, "little") + packed
    return frame(CMD_GRAY_BLOCK, payload)


def gray_job_frames(
    lines: list[bytes],
    energy: int = DEFAULT_GRAY_ENERGY,
    speed: int = GRAY_SPEED,
    feed_after: int = 80,
    block_lines: int = GRAY_BLOCK_LINES,
) -> list[bytes]:
    """Gray job in the order of the vendor app: A4 33, AF, BE 00 01, BD, CF blocks."""
    lines = [bytes(GRAY_BYTES_PER_LINE)] * 16 + lines  # the app puts 16 blank lines first
    frames = [set_quality(0x33), set_energy(energy), frame(CMD_APPLY_ENERGY, b"\x00\x01"), set_speed(speed)]
    for i in range(0, len(lines), block_lines):
        frames += [gray_block(b"".join(lines[i : i + block_lines])), set_speed(speed)]
    if feed_after:
        frames += [set_speed(FEED_SPEED), feed(feed_after)]
    return frames


def frame_lines(data: bytes) -> int:
    """Number of print lines in one frame: 1 for A2 and BF, the block size for CF."""
    if data[2] in LINE_CMDS:
        return 1
    if data[2] == CMD_GRAY_BLOCK:
        return int.from_bytes(data[6:8], "little") // GRAY_BYTES_PER_LINE
    return 0
