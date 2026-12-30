"""One DALI bus behind a Foxtron converter (or a gateway such as daliproxy), over TCP or, with
`SerialBus`, a serial port (DALI232, DALIusb).

`Bus.send()` takes a python-dali Command or a python-dali sequence (a generator that yields
commands and receives their responses), like python-dali's own drivers.

- Commands go out as type-11 frames. The converter answers each with a type-13/14 reply, which
  tells our replies apart from bus traffic (types 3/4, delivered to listeners as `Echo`s).
  `signed=False` uses type-1 frames and matches the echo by content instead.
- One frame is in flight at a time, so the converter's buffer never fills from our side.
- A transaction with more than one frame (a sequence, a send-twice config command, a command
  that needs EnableDeviceType first) is sent as one locked sequence: every frame is flagged and
  an end-of-sequence follows, so a gateway keeps other clients out until it is done.
- While the link is down, `send()` raises `LinkDown` at once. Nothing is queued or replayed.
- After connecting, and with each keepalive, the converter is asked for its serial number,
  firmware and hardware versions and the bus power state (`info`, `power`); it also reports
  power changes by itself (type 5). Neither touches the DALI bus.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from dali.command import Command
from dali.frame import BackwardFrame
from dali.gear.general import EnableDeviceType
from dali.sequences import progress as seq_progress, sleep as seq_sleep

from . import wire

_LOGGER = logging.getLogger(__name__)


class LinkDown(ConnectionError):
    """The bus link is not connected; the command was not sent."""


class NoReply(TimeoutError):
    """The converter did not acknowledge a frame in time."""


@dataclass
class ConverterInfo:
    """What the converter says about itself (type-6 items); None until it has answered, and for
    good when it answers wire.NOT_AVAILABLE (a DALIusb has no serial number or hardware version)."""
    serial: int | None = None
    firmware: str | None = None  # "4.5"
    hardware: str | None = None


INFO_ITEMS = (wire.ITEM_SERIAL, wire.ITEM_FIRMWARE, wire.ITEM_HARDWARE, wire.ITEM_BUS_POWER)


def _single(cmd: Command):
    return (yield cmd)


class Bus:
    def __init__(self, host: str, port: int, name: str = "", *, signed: bool = True,
                 reply_timeout: float = 2.0, keepalive: float = 30.0,
                 backoff: tuple[float, float] = (1.0, 30.0)) -> None:
        self.host, self.port, self.name = host, port, name or f"{host}:{port}"
        self.signed = signed
        self.reply_timeout = reply_timeout
        self.keepalive = keepalive
        self.backoff = backoff
        self._writer: asyncio.StreamWriter | None = None
        self._connected = asyncio.Event()
        self._lock = asyncio.Lock()
        self._pending: asyncio.Future | None = None
        self._pending_frame: tuple[int, int] | None = None
        self._pending_copies = 0
        self._echo_listeners: list[Callable[[wire.Echo], Any]] = []
        self._state_listeners: list[Callable[[bool], Any]] = []
        self._power_listeners: list[Callable[[int | None], Any]] = []
        self.info = ConverterInfo()
        self._unavailable: set[int] = set()  # items the converter answered wire.NOT_AVAILABLE to
        self.power: int | None = None  # wire.POWER_*; None while unknown or disconnected
        self._task: asyncio.Task | None = None
        self._timeouts = 0

    # --- lifecycle ---------------------------------------------------------------------------

    @property
    def connected(self) -> bool:
        return self._connected.is_set()

    def add_echo_listener(self, cb: Callable[[wire.Echo], Any]) -> Callable[[], None]:
        self._echo_listeners.append(cb)
        return lambda: self._echo_listeners.remove(cb)

    def add_state_listener(self, cb: Callable[[bool], Any]) -> Callable[[], None]:
        self._state_listeners.append(cb)
        return lambda: self._state_listeners.remove(cb)

    def add_power_listener(self, cb: Callable[[int | None], Any]) -> Callable[[], None]:
        """`cb(power)` when the bus power state changes (wire.POWER_*, None when unknown)."""
        self._power_listeners.append(cb)
        return lambda: self._power_listeners.remove(cb)

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name=f"foxdali bus {self.name}")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def wait_connected(self, timeout: float | None = None) -> None:
        await asyncio.wait_for(self._connected.wait(), timeout)

    async def _open(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        return await asyncio.open_connection(self.host, self.port)

    def _read_errors(self) -> tuple[type[Exception], ...]:
        return (OSError,)

    async def _run(self) -> None:
        delay = self.backoff[0]
        while True:
            try:
                reader, writer = await self._open()
            except OSError as e:
                _LOGGER.debug("%s: connect failed: %s", self.name, e)
            else:
                delay = self.backoff[0]
                await self._serve(reader, writer)
            await asyncio.sleep(delay)
            delay = min(delay * 2, self.backoff[1])

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writer = writer
        self._timeouts = 0
        self._set_state(True)
        self._ask_info()
        ping = asyncio.create_task(self._keepalive())
        decoder = wire.StreamDecoder()
        try:
            while data := await reader.read(4096):
                for frame in decoder.feed(data):
                    self._handle(frame)
        except self._read_errors() as e:
            _LOGGER.debug("%s: read failed: %s", self.name, e)
        finally:
            ping.cancel()
            self._writer = None
            writer.close()
            if self._pending and not self._pending.done():
                self._pending.set_exception(LinkDown(f"{self.name}: link lost"))
            self._set_state(False)
            self._set_power(None)

    async def _keepalive(self) -> None:
        while self.keepalive:
            await asyncio.sleep(self.keepalive)
            self._write(wire.BUFFER_QUERY_PAYLOAD)
            self._ask_info()

    def _ask_info(self) -> None:
        """Ask for what is still unknown, and always for the bus power (a gateway or a reconnect
        can hide a type-5 change). The answers arrive in _handle."""
        for item in INFO_ITEMS:
            known = {wire.ITEM_SERIAL: self.info.serial, wire.ITEM_FIRMWARE: self.info.firmware,
                     wire.ITEM_HARDWARE: self.info.hardware}.get(item)
            if known is None and item not in self._unavailable:
                self._write(wire.config_query(item))

    def _set_state(self, up: bool) -> None:
        if up == self.connected:
            return
        (self._connected.set if up else self._connected.clear)()
        _LOGGER.info("%s: %s", self.name, "connected" if up else "disconnected")
        self._notify(self._state_listeners, up)

    def _notify(self, listeners: list[Callable[[Any], Any]], arg: Any) -> None:
        """Calls each listener with `arg`. One that raises is logged and the rest still run: the
        listeners are called from the read loop, which only expects OSError, so an exception
        from one of them would end the loop and leave the bus down until a restart."""
        for cb in list(listeners):
            try:
                cb(arg)
            except Exception:
                _LOGGER.exception("%s: listener %r failed on %r", self.name, cb, arg)

    def _set_power(self, power: int | None) -> None:
        if power == self.power:
            return
        if power is not None and power != wire.POWER_OK:
            _LOGGER.warning("%s: %s", self.name, wire.SPECIAL_NAMES[power])
        elif power == wire.POWER_OK and self.power is not None:
            _LOGGER.info("%s: %s", self.name, wire.SPECIAL_NAMES[power])
        self.power = power
        self._notify(self._power_listeners, power)

    def _drop(self) -> None:
        if self._writer:
            self._writer.close()

    # --- receiving ---------------------------------------------------------------------------

    def _handle(self, frame: wire.WireFrame) -> None:
        if not frame.checksum_ok:
            _LOGGER.warning("%s: bad checksum: %s", self.name, frame.payload.hex())
            return
        echo = wire.Echo.from_payload(frame.payload)
        if echo is None:
            self._handle_other(frame.payload)
            return
        if self._matches_pending(echo):
            self._pending_copies -= 1
            if self._pending_copies == 0:
                self._pending.set_result(echo.answer)
        self._notify(self._echo_listeners, echo)

    def _handle_other(self, p: bytes) -> None:
        if (value := wire.config_value(p)) is not None:
            item, v = value
            if v == wire.NOT_AVAILABLE and item in (wire.ITEM_SERIAL, wire.ITEM_HARDWARE):
                self._unavailable.add(item)
            elif item == wire.ITEM_SERIAL:
                self.info.serial = v
            elif item == wire.ITEM_FIRMWARE:
                self.info.firmware = wire.version(v)
            elif item == wire.ITEM_HARDWARE:
                self.info.hardware = wire.version(v)
            elif item == wire.ITEM_BUS_POWER and v in wire.SPECIAL_NAMES and v <= wire.POWER_BAD_SUPPLY:
                self._set_power(v)
        elif p[0] == wire.SPECIAL and len(p) >= 2:
            if p[1] <= wire.POWER_BAD_SUPPLY:
                self._set_power(p[1])
            else:
                _LOGGER.warning("%s: converter reports %s", self.name,
                                wire.SPECIAL_NAMES.get(p[1], f"special event {p[1]}"))
        else:
            _LOGGER.debug("%s: ignored frame type %s", self.name, p[0])

    def _matches_pending(self, echo: wire.Echo) -> bool:
        if self._pending is None or self._pending.done():
            return False
        if self.signed and not echo.ours:
            return False
        return (echo.bits, echo.data) == self._pending_frame

    # --- sending -----------------------------------------------------------------------------

    def _write(self, payload: bytes) -> None:
        if self._writer is None:
            raise LinkDown(f"{self.name}: not connected")
        self._writer.write(wire.encode(payload))

    async def _send_frame(self, cmd: Command, *, sequence: bool, copies: int = 1) -> int | None:
        """Send `cmd` and wait for its echo. With copies=2 (send-twice configuration commands)
        both copies are written at once: the converter buffers the second and sends it right
        after the first. Waiting for the first echo before sending the second puts a whole round
        trip between them, and over Wi-Fi that often passes the 100 ms within which IEC 62386
        accepts the second copy (seen 2026-11-22: 120-160 ms gaps, command ignored)."""
        f = cmd.frame
        bits, data = len(f), f.as_integer
        if self.signed:
            payload = wire.send_payload(bits, data, sequence=sequence)
        else:
            payload = bytes([wire.SEND, wire.PRIORITY_AUTO, bits]) + data.to_bytes(bits // 8, "big")
        self._pending = asyncio.get_running_loop().create_future()
        self._pending_frame = (bits, data)
        self._pending_copies = copies
        for _ in range(copies):
            self._write(payload)
        try:
            answer = await asyncio.wait_for(self._pending, self.reply_timeout)
        except asyncio.TimeoutError:
            self._timeouts += 1
            if self._timeouts >= 3:
                _LOGGER.warning("%s: 3 frames unanswered, reconnecting", self.name)
                self._drop()
            raise NoReply(f"{self.name}: no reply to {cmd}") from None
        finally:
            self._pending = None
            self._pending_frame = None
            self._pending_copies = 0
        self._timeouts = 0
        return answer

    async def send(self, msg, *, progress: Callable | None = None):
        """Send a Command (returns its response) or run a sequence (returns its result)."""
        if not self.connected:
            raise LinkDown(f"{self.name}: not connected")
        single = isinstance(msg, Command)
        seq = _single(msg) if single else msg
        locked = not single or msg.sendtwice or msg.devicetype != 0
        async with self._lock:
            response = None
            try:
                while True:
                    try:
                        cmd = seq.send(response)
                    except StopIteration as r:
                        return r.value
                    response = None
                    if isinstance(cmd, seq_sleep):
                        await asyncio.sleep(cmd.delay)
                        continue
                    if isinstance(cmd, seq_progress):
                        if progress:
                            progress(cmd)
                        continue
                    if cmd.devicetype != 0:
                        await self._send_frame(EnableDeviceType(cmd.devicetype), sequence=locked)
                    answer = await self._send_frame(cmd, sequence=locked, copies=2 if cmd.sendtwice else 1)
                    if cmd.response is not None:
                        response = cmd.response(None if answer is None else BackwardFrame(answer))
            finally:
                seq.close()
                if locked and self.signed and self._writer is not None:
                    self._write(wire.END_SEQUENCE_PAYLOAD)


class SerialBus(Bus):
    """One DALI bus on a serial converter (DALI232, DALIusb): 19200 baud, 8 data bits, even
    parity, 1 stop bit, no flow control, DTR on (the DALI232 is powered from DTR). Needs the
    `serial` extra (serialx, which Home Assistant ships). Built from Foxtron's protocol document;
    first run on a real DALIusb 2026-12-17 (queries, levels, on/off)."""

    BAUDRATE = 19200

    def __init__(self, device: str, name: str = "", **kw: Any) -> None:
        super().__init__(device, 0, name or device, **kw)

    async def _open(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        from serialx import Parity, PinState, SerialException, StopBits, open_serial_connection
        try:
            return await open_serial_connection(
                url=self.host, baudrate=self.BAUDRATE, byte_size=8, parity=Parity.EVEN,
                stopbits=StopBits.ONE, dtr_on_open=PinState.HIGH)
        except SerialException as e:
            raise OSError(str(e)) from e

    def _read_errors(self) -> tuple[type[Exception], ...]:
        from serialx import SerialException
        return (OSError, SerialException)
