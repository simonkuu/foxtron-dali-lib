"""DALItouch panel configuration over the DALI bus (docs/dalitouch.md).

The panel does not use DALI memory banks. Its configuration moves in blocks of Foxtron's own
64-bit frames, which the converter sends and reports like any other frame:

- read: we send a request; the panel answers with a first frame, 5-byte data frames and a last
  frame that carries a 16-bit checksum;
- write: we send the same three kinds of frame and the panel confirms each block.

Both are wrapped in START/STOP QUIESCENT MODE so that buttons and sensors keep the bus quiet.
Only the fields below are decoded. Every other byte is kept: a write starts from the bytes read
from the panel and changes only the decoded fields, so values we do not understand survive.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from dali.address import DeviceBroadcast
from dali.command import Command
from dali.device.general import StartQuiescentMode, StopQuiescentMode
from dali.frame import ForwardFrame

from .bus import NoReply
from .wire import Echo

_LOGGER = logging.getLogger(__name__)

BITS = 64

# Message types (high nibble of byte 0; the low nibble is the panel address 0-15).
REQUEST = 1
DATA = 5
CONFIRM = 6
DATA_FIRST = 9
DATA_LAST = 13

READ_SELECT = 1  # top bits of byte 1 in a read; a write uses write_select()
REQUEST_TAIL = b"\x00\x00FJ"  # bytes 4-7 of a read request, as Foxtron's configuration tool sends them
READ_MAGIC = b"DTch"  # bytes 4-7 of a first frame the panel sends
WRITE_MAGIC = b"Fox!"  # bytes 4-7 of a first frame we send
READ_OK = 0xFF  # byte 5 of the panel's last frame
WRITE_MORE, WRITE_END = 0x80, 0x81  # byte 5 of our last frame: more blocks follow / final block
CONFIRM_OK = 0x01  # byte 5 of the panel's confirmation

CONVERTER_PAUSE = 0.5  # seconds before asking again after the converter refused a frame
MAX_SCREENS = 4
CONTROL_STRIDE = 16  # control blocks of one screen are 16 banks apart
MAX_CONTROLS = 8  # per screen, as Foxtron's tool reports for firmware 1.0.2.5
NAME_BYTES = 28  # control and screen names, UTF-8, zero padded
CONFIG_NAME_BYTES = 36
PASSWORD_BYTES = 20

FUNCTIONS = {
    0: "no function", 1: "push-button off", 2: "push-button on", 3: "push-button value",
    4: "push-button go to scene", 5: "toggle off/on (lighting based)", 6: "dimming slider (lighting based)",
    7: "store actual level to scene", 8: "store value to scene", 9: "blinds down (DALIrel4)",
    10: "blinds up (DALIrel4)", 11: "push-button off (lighting based)", 12: "push-button on (lighting based)",
    13: "push-button value (lighting based)", 14: "slider sending go to scene",
}


class TouchError(Exception):
    """The panel did not answer, or answered with something unexpected."""


def checksum(data: bytes) -> int:
    """16-bit checksum of a block: the data bytes plus this value add up to 0xFFFF."""
    return 0xFFFF - (sum(data) & 0xFFFF)


def dali_curve_to_percent(level: int) -> float:
    """DALI arc power level (0-254) -> percentage (0-100) on the IEC 62386-102 logarithmic curve.

    A DALItouch slider displays its percent on this curve (for example 48 % is DAPC 227)."""
    if level <= 0:
        return 0.0
    clamped = min(level, 254)
    return 10.0 ** ((clamped - 1) * 3.0 / 253.0 - 1.0)


def percent_to_dali_curve(percent: float) -> int:
    """Percentage (0-100) -> DALI arc power level (0-254) on the IEC 62386-102 logarithmic curve."""
    if percent <= 0:
        return 0
    clamped = max(0.1, min(percent, 100.0))
    return max(1, min(254, round(1 + (253.0 / 3.0) * (math.log10(clamped) + 1.0))))


def _diff_values(old: Any, new: Any, path: str = "") -> list[str]:
    if isinstance(old, dict) and isinstance(new, dict):
        out = []
        for k in dict.fromkeys([*old, *new]):
            if k not in ("date", "raw", "function_name", "program_version"):
                out += _diff_values(old.get(k), new.get(k), f"{path}.{k}" if path else k)
        return out
    if isinstance(old, list) and isinstance(new, list) and not all(isinstance(x, int) for x in old + new):
        out = []
        for i in range(max(len(old), len(new))):
            out += _diff_values(old[i] if i < len(old) else None, new[i] if i < len(new) else None, f"{path}[{i}]")
        return out
    return [] if old == new else [f"{path}: {old!r} -> {new!r}"]


def diff(old: TouchConfig, new: TouchConfig) -> list[str]:
    """Human-readable list of differences between two TouchConfig objects (ignoring date, raw
    bytes and read-only program_version)."""
    return _diff_values(old.to_dict(), new.to_dict())


@dataclass(frozen=True)
class Block:
    """A piece of the configuration: `length` bytes at `offset` in `bank`."""
    bank: int
    offset: int
    length: int

    @property
    def chunks(self) -> int:
        return -(-self.length // 5)


BASIC = Block(3, 3, 75)


def screen_block(screen: int) -> Block:
    return Block(4, 3 + 60 * screen, 42)


def control_block(screen: int, control: int) -> Block:
    return Block(5 + CONTROL_STRIDE * screen + control, 3, 36)


def write_select(block: Block) -> int:
    """Top bits of byte 1 in a write: 0 for the basic settings, 1 for screens, 2 for controls."""
    return 0 if block.bank == BASIC.bank else 1 if block.bank == 4 else 2


@dataclass(frozen=True)
class Frame:
    kind: int
    panel: int
    select: int  # top 2 bits of byte 1
    bank: int  # low 6 bits of byte 1
    offset: int
    tail: bytes  # bytes 3-7

    def encode(self) -> int:
        b = bytes([self.kind << 4 | self.panel, self.select << 6 | self.bank, self.offset]) + self.tail
        return int.from_bytes(b, "big")

    @classmethod
    def decode(cls, data: int) -> Frame:
        b = data.to_bytes(8, "big")
        return cls(b[0] >> 4, b[0] & 0x0F, b[1] >> 6, b[1] & 0x3F, b[2], b[3:])

    def command(self) -> Command:
        return Command(ForwardFrame(BITS, self.encode()))


def request_frame(panel: int, block: Block) -> Frame:
    return Frame(REQUEST, panel, READ_SELECT, block.bank, block.offset, bytes([block.length - 1]) + REQUEST_TAIL)


def write_frames(panel: int, block: Block, data: bytes, final: bool) -> list[Frame]:
    """First frame, data frames and last frame that write `data` (block.length bytes)."""
    if len(data) != block.length:
        raise ValueError(f"block of {block.length} bytes, got {len(data)}")
    sel = write_select(block)
    padded = data + bytes(block.chunks * 5 - len(data))
    frames = [Frame(DATA_FIRST, panel, sel, block.bank, block.offset, bytes([block.length - 1]) + WRITE_MAGIC)]
    frames += [Frame(DATA, panel, sel, block.bank, block.offset + 5 * i, padded[5 * i:5 * i + 5])
               for i in range(block.chunks)]
    crc = checksum(data)
    frames.append(Frame(DATA_LAST, panel, sel, block.bank, block.offset, bytes(
        [block.length - 1, block.chunks, WRITE_END if final else WRITE_MORE, crc >> 8, crc & 0xFF])))
    return frames


# --- configuration -----------------------------------------------------------------------------


def _text(b: bytes) -> str:
    return b.split(b"\0", 1)[0].decode("utf-8", "replace")


def _put_text(buf: bytearray, start: int, size: int, text: str, what: str) -> None:
    raw = text.encode("utf-8")
    if len(raw) > size - 1:  # keep a terminating zero
        raise ValueError(f"{what} {text!r} is {len(raw)} bytes in UTF-8, at most {size - 1} fit")
    buf[start:start + size] = raw + bytes(size - len(raw))


def address_text(b: int) -> str:
    """The panel's target byte (a 16-bit DALI frame's address byte) -> "A22", "G6", "BC"."""
    if b >= 0xFE:
        return "BC"
    return f"G{(b >> 1) & 0x0F}" if b & 0x80 else f"A{b >> 1}"


def address_byte(text: str) -> int:
    t = text.strip().upper()
    if t in ("BC", "BROADCAST"):
        return 0xFE
    n = int(t[1:])
    if t[0] == "A" and 0 <= n <= 63:
        return n << 1
    if t[0] == "G" and 0 <= n <= 15:
        return 0x80 | n << 1
    raise ValueError(f"target {text!r}: use A0-A63, G0-G15 or BC")


@dataclass
class Control:
    """One button or slider (36-byte block)."""
    name: str = ""
    function: int = 0
    target: str = "A0"
    fade: int | None = None  # fade time 0-15 sent with the command, None = the light's own
    scene: int = 0
    value: int = 0
    position: tuple[int, int] = (0, 0)  # row, column (0, 0 with size (0, 0) = automatic layout)
    size: tuple[int, int] = (0, 0)  # rows, columns
    icon: int = 255  # 255 = none
    raw: bytes = bytes(36)

    @classmethod
    def decode(cls, b: bytes) -> Control:
        return cls(_text(b[5:5 + NAME_BYTES]), b[0], address_text(b[1]), b[2] & 0x7F if b[2] & 0x80 else None,
                   b[3], b[4], (b[33] >> 4, b[33] & 0x0F), (b[34] >> 4, b[34] & 0x0F), b[35], bytes(b))

    def encode(self) -> bytes:
        b = bytearray(self.raw)
        b[0] = self.function
        b[1] = address_byte(self.target)
        b[2] = 0 if self.fade is None else 0x80 | self.fade
        b[3], b[4] = self.scene, self.value
        _put_text(b, 5, NAME_BYTES, self.name, "control name")
        b[33] = self.position[0] << 4 | self.position[1]
        b[34] = self.size[0] << 4 | self.size[1]
        b[35] = self.icon
        return bytes(b)


@dataclass
class Screen:
    """One screen (42-byte record in bank 4) and its controls."""
    name: str = ""
    columns: int = 1
    layout: int = 0x82  # layout flags as Foxtron's tool writes them
    icon: int = 0  # icon of the button that opens the screen
    controls: list[Control] = field(default_factory=list)
    raw: bytes = bytes(42)

    def encode(self) -> bytes:
        b = bytearray(self.raw)
        b[0], b[1] = self.columns, self.layout
        _put_text(b, 2, NAME_BYTES, self.name, "screen name")
        b[30] = self.icon
        return bytes(b)


@dataclass
class TouchConfig:
    program_version: str = ""
    name: str = ""
    version: str = "1.0"  # "major.minor", each 0-15
    date: str = ""  # "YYYY-MM-DD HH:MM", set on every write
    password: str = ""  # the panel's own settings menu
    theme: int = 0
    screens: list[Screen] = field(default_factory=list)
    raw: bytes = bytes(75)

    @classmethod
    def decode(cls, basic: bytes, screens: list[bytes], controls: list[list[bytes]]) -> TouchConfig:
        b = basic
        date = ""
        if any(b[48:53]):
            date = f"{2000 + b[48]:04}-{b[49]:02}-{b[50]:02} {b[51]:02}:{b[52]:02}"
        out = []
        for raw, ctrls in zip(screens, controls):
            out.append(Screen(_text(raw[2:2 + NAME_BYTES]), raw[0], raw[1], raw[30],
                              [Control.decode(c) for c in ctrls], bytes(raw)))
        return cls(".".join(str(x) for x in b[1:5]), _text(b[12:12 + CONFIG_NAME_BYTES]), f"{b[10] >> 4}.{b[10] & 15}",
                   date, _text(b[53:53 + PASSWORD_BYTES]), b[74], out, bytes(b))

    def encode_basic(self, now: datetime | None = None) -> bytes:
        if not 1 <= len(self.screens) <= MAX_SCREENS:
            raise ValueError(f"{len(self.screens)} screens, the panel takes 1-{MAX_SCREENS}")
        b = bytearray(self.raw)
        b[5] = len(self.screens)
        counts = [len(s.controls) for s in self.screens] + [0] * MAX_SCREENS
        for i, n in enumerate(counts[:MAX_SCREENS]):
            if n > MAX_CONTROLS:
                raise ValueError(f"screen {i + 1} has {n} controls, at most {MAX_CONTROLS}")
            b[6 + i] = n
        major, minor = (int(x) for x in self.version.split("."))
        if not (0 <= major <= 15 and 0 <= minor <= 15):
            raise ValueError(f"version {self.version!r}: major and minor are 0-15")
        b[10] = major << 4 | minor
        _put_text(b, 12, CONFIG_NAME_BYTES, self.name, "configuration name")
        if now is not None:
            b[48:53] = bytes([now.year - 2000, now.month, now.day, now.hour, now.minute])
        _put_text(b, 53, PASSWORD_BYTES, self.password, "password")
        b[74] = self.theme
        return bytes(b)

    def blocks(self, now: datetime | None = None) -> list[tuple[Block, bytes]]:
        """Every block of a write, in the order Foxtron's tool writes them."""
        out = [(BASIC, self.encode_basic(now))]
        out += [(screen_block(i), s.encode()) for i, s in enumerate(self.screens)]
        out += [(control_block(i, j), c.encode()) for i, s in enumerate(self.screens) for j, c in enumerate(s.controls)]
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            "format": 1, "program_version": self.program_version, "name": self.name, "version": self.version,
            "date": self.date, "password": self.password, "theme": self.theme,
            "screens": [{
                "name": s.name, "columns": s.columns, "layout": s.layout, "icon": s.icon,
                "controls": [{
                    "name": c.name, "function": c.function, "function_name": FUNCTIONS.get(c.function, "?"),
                    "target": c.target, "fade": c.fade, "scene": c.scene, "value": c.value,
                    "position": list(c.position), "size": list(c.size), "icon": c.icon, "raw": c.raw.hex(),
                } for c in s.controls],
                "raw": s.raw.hex(),
            } for s in self.screens],
            "raw": self.raw.hex(),
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> TouchConfig:
        def raw(x: dict, size: int) -> bytes:
            r = bytes.fromhex(x["raw"]) if x.get("raw") else bytes(size)
            if len(r) != size:
                raise ValueError(f"raw block of {len(r)} bytes, expected {size}")
            return r
        screens = []
        for s in d["screens"]:
            ctrls = [Control(c.get("name", ""), c.get("function", 0), c.get("target", "A0"), c.get("fade"),
                             c.get("scene", 0), c.get("value", 0), tuple(c.get("position", (0, 0))),
                             tuple(c.get("size", (0, 0))), c.get("icon", 255), raw(c, 36)) for c in s["controls"]]
            screens.append(Screen(s.get("name", ""), s.get("columns", 1), s.get("layout", 0x82), s.get("icon", 0),
                                  ctrls, raw(s, 42)))
        return cls(d.get("program_version", ""), d.get("name", ""), d.get("version", "1.0"), d.get("date", ""),
                   d.get("password", ""), d.get("theme", 0), screens, raw(d, 75))


# --- transfer ----------------------------------------------------------------------------------


class _Session:
    """Listens to the panel's frames on `bus` for one transfer, inside quiescent mode."""

    def __init__(self, bus: Any, panel: int, timeout: float, retries: int) -> None:
        if not 0 <= panel <= 15:
            raise ValueError("panel address is 0-15")
        self.bus, self.panel, self.timeout, self.retries = bus, panel, timeout, retries
        self._block: Block | None = None
        self._select = 0
        self._writing = False
        self._buf = bytearray()
        self._seen: set[int] = set()
        self._result: asyncio.Future | None = None
        self._unlisten: Callable[[], None] | None = None

    async def __aenter__(self) -> _Session:
        self._unlisten = self.bus.add_echo_listener(self._echo)
        await self.bus.send(StartQuiescentMode(DeviceBroadcast()))
        return self

    async def __aexit__(self, *exc: Any) -> None:
        try:
            with contextlib.suppress(Exception):
                await self.bus.send(StopQuiescentMode(DeviceBroadcast()))
        finally:
            if self._unlisten:
                self._unlisten()

    def _expect(self, block: Block, select: int, writing: bool) -> asyncio.Future:
        self._block, self._select, self._writing = block, select, writing
        self._buf = bytearray(block.chunks * 5)
        self._seen = set()
        self._result = asyncio.get_running_loop().create_future()
        return self._result

    def _echo(self, echo: Echo) -> None:
        if echo.bits != BITS or echo.ours or self._result is None or self._result.done():
            return
        f = Frame.decode(echo.data)
        blk = self._block
        if f.panel != self.panel or blk is None or f.bank != blk.bank or f.select != self._select:
            return
        if self._writing:  # on a bus without signed replies our own frames come back here too
            if f.kind == CONFIRM and f.offset == blk.offset:
                self._result.set_result(f.tail)
            return
        if f.kind == DATA:
            i, rem = divmod(f.offset - blk.offset, 5)
            if not rem and 0 <= i < blk.chunks:
                self._buf[5 * i:5 * i + 5] = f.tail
                self._seen.add(i)
        elif f.offset != blk.offset:
            return
        elif f.kind == DATA_FIRST:
            self._seen = set()
        elif f.kind == DATA_LAST:
            data = bytes(self._buf[:blk.length])
            crc = f.tail[3] << 8 | f.tail[4]
            if f.tail[2] != READ_OK or len(self._seen) != blk.chunks or checksum(data) != crc:
                self._result.set_exception(TouchError(
                    f"bank {blk.bank} offset {blk.offset}: {len(self._seen)}/{blk.chunks} data frames, "
                    f"status {f.tail[2]:02X}, checksum {'ok' if checksum(data) == crc else 'wrong'}"))
            else:
                self._result.set_result(data)

    async def read(self, block: Block) -> bytes:
        err = "no answer"
        for _ in range(self.retries):
            done = self._expect(block, READ_SELECT, writing=False)
            try:
                await self.bus.send(request_frame(self.panel, block).command())
                return await asyncio.wait_for(done, self.timeout)
            except NoReply as e:  # the converter refused the frame, e.g. a full buffer
                err = str(e)
                await asyncio.sleep(CONVERTER_PAUSE)
            except (TouchError, asyncio.TimeoutError) as e:
                err = str(e) if isinstance(e, TouchError) else "no answer"
            _LOGGER.info("panel %d bank %d offset %d: %s, asking again", self.panel, block.bank,
                         block.offset, err)
        raise TouchError(f"panel {self.panel} bank {block.bank} offset {block.offset}: {err}")

    async def write(self, block: Block, data: bytes, final: bool) -> None:
        frames = write_frames(self.panel, block, data, final)
        expected = frames[-1].tail
        err = "no confirmation"
        for _ in range(self.retries):
            done = self._expect(block, write_select(block), writing=True)

            def seq():
                for f in frames:
                    yield f.command()
            try:
                await self.bus.send(seq())  # one locked sequence, so other clients' frames stay out of a block
                tail = await asyncio.wait_for(done, self.timeout)
            except NoReply as e:  # the converter refused a frame; the panel restarts the block on a new first frame
                err = str(e)
                _LOGGER.info("panel %d bank %d offset %d: %s, writing again", self.panel, block.bank,
                             block.offset, err)
                await asyncio.sleep(CONVERTER_PAUSE)
                continue
            except asyncio.TimeoutError:
                err = "no confirmation"
                _LOGGER.info("panel %d bank %d offset %d: no confirmation, writing again", self.panel,
                             block.bank, block.offset)
                continue
            if tail[2] == CONFIRM_OK and tail[3:] == expected[3:]:
                return
            err = f"confirmation {tail.hex(' ')}"
            break
        raise TouchError(f"panel {self.panel} bank {block.bank} offset {block.offset}: {err}")


async def find_panels(bus: Any, panels: range | list[int] = range(16), *, timeout: float = 0.6,
                      first_timeout: float | None = None) -> list[int]:
    """Probe panel addresses `panels` (default 0-15) with a single BASIC block request inside one
    quiescent-mode session; returns the responding panel addresses."""
    found: list[int] = []
    # One quiescent wrapper around all probes so buttons stay quiet only once.
    unlisten = None
    loop = asyncio.get_running_loop()
    current_panel = -1
    got_first = False
    result: asyncio.Future | None = None
    buf = bytearray()
    seen: set[int] = set()

    def on_echo(echo: Echo) -> None:
        nonlocal got_first
        if echo.bits != BITS or echo.ours or result is None or result.done():
            return
        f = Frame.decode(echo.data)
        if f.panel != current_panel or f.bank != BASIC.bank or f.select != READ_SELECT:
            return
        if f.kind == DATA_FIRST and f.offset == BASIC.offset:
            got_first = True
            seen.clear()
        elif f.kind == DATA:
            i, rem = divmod(f.offset - BASIC.offset, 5)
            if not rem and 0 <= i < BASIC.chunks:
                buf[5 * i:5 * i + 5] = f.tail
                seen.add(i)
        elif f.kind == DATA_LAST and f.offset == BASIC.offset:
            data = bytes(buf[:BASIC.length])
            crc = f.tail[3] << 8 | f.tail[4]
            if f.tail[2] == READ_OK and len(seen) == BASIC.chunks and checksum(data) == crc:
                result.set_result(data)

    unlisten = bus.add_echo_listener(on_echo)
    try:
        await bus.send(StartQuiescentMode(DeviceBroadcast()))
        wait_first = first_timeout if first_timeout is not None else timeout
        for panel in panels:
            if not 0 <= panel <= 15:
                raise ValueError("panel address is 0-15")
            current_panel = panel
            got_first = False
            buf = bytearray(BASIC.chunks * 5)
            seen = set()
            result = loop.create_future()
            try:
                await bus.send(request_frame(panel, BASIC).command())
                try:
                    await asyncio.wait_for(asyncio.shield(result), wait_first)
                    found.append(panel)
                    continue
                except asyncio.TimeoutError:
                    if got_first:
                        await asyncio.wait_for(result, max(2.0, timeout))
                        found.append(panel)
            except (NoReply, asyncio.TimeoutError):
                continue
    finally:
        try:
            with contextlib.suppress(Exception):
                await bus.send(StopQuiescentMode(DeviceBroadcast()))
        finally:
            if unlisten:
                unlisten()
    return found


async def read_config(bus: Any, panel: int = 0, *, timeout: float = 2.0, retries: int = 3,
                      progress: Callable[[str], Any] | None = None) -> TouchConfig:
    """Read the whole configuration of the panel at `panel` (0-15). Read-only."""
    async with _Session(bus, panel, timeout, retries) as s:
        basic = await s.read(BASIC)
        n = basic[5]
        if not 1 <= n <= MAX_SCREENS:
            raise TouchError(f"panel reports {n} screens")
        counts = list(basic[6:6 + n])
        if max(counts) > CONTROL_STRIDE:
            raise TouchError(f"panel reports {counts} controls per screen")
        screens, controls = [], []
        for i in range(n):
            if progress:
                progress(f"screen {i + 1}/{n}")
            screens.append(await s.read(screen_block(i)))
            controls.append([await s.read(control_block(i, j)) for j in range(counts[i])])
    return TouchConfig.decode(basic, screens, controls)


async def write_config(bus: Any, config: TouchConfig, panel: int = 0, *, now: datetime | None = None,
                       timeout: float = 2.0, retries: int = 3, progress: Callable[[str], Any] | None = None) -> None:
    """Write `config` to the panel, all blocks, the way Foxtron's tool does. The configuration
    date becomes `now` (default: the current time)."""
    blocks = config.blocks(now or datetime.now())
    async with _Session(bus, panel, timeout, retries) as s:
        for n, (block, data) in enumerate(blocks, 1):
            if progress:
                progress(f"block {n}/{len(blocks)}")
            await s.write(block, data, final=n == len(blocks))
