"""A fake Foxtron converter for tests: one TCP port per bus (or a pseudo-terminal standing in
for a serial converter), a few lights, scripted events.

Behaviour copied from the real DALI2net (bus captures, 2026-11-05):
- one client per port; a new connection displaces the old one;
- type-1 commands are echoed as type 3/4, type-11 commands as type 13/14 (signed if the
  command was), with the light's answer for queries;
- `06 04` is answered with `07 04 00 00`, the other converter items (serial number, firmware,
  bus power, hardware) with `info` below; end-of-sequence (type 10) gets no reply;
- `special(code)` sends a type-5 message (bus power change), as the converter does by itself;
- an idle client is not dropped.
"""
from __future__ import annotations

import asyncio
import contextlib
import os

from dali.address import GearBroadcastUnaddressed
from dali.command import Command
from dali.device import general as dev
from dali.frame import ForwardFrame
from dali.gear import colour, general as gear

from . import dalitouch, wire


class FakeBus:
    """`lights`: short address -> level. `gear`: optional per-light settings (device_type,
    groups, scenes, banks: {bank: bytes}) for the scan. `devices`: control-device short address -> instance types.
    `banks`: control-device short address -> {bank: bytes} (READ MEMORY LOCATION).
    `filters`: (device, instance) -> event filter; `schemes`: (device, instance) -> event scheme."""

    def __init__(self, lights: dict[int, int] | None = None, gear: dict[int, dict] | None = None,
                 devices: dict[int, list[int]] | None = None,
                 banks: dict[int, dict[int, bytes]] | None = None,
                 filters: dict[tuple[int, int], int] | None = None,
                 schemes: dict[tuple[int, int], int] | None = None,
                 disabled_instances: set[tuple[int, int]] | None = None,
                 touch: list[FakeTouchPanel] | None = None,
                 new_gear: list[dict] | None = None, new_devices: list[list[int]] | None = None) -> None:
        self.levels: dict[int, int] = dict(lights or {})
        self.touch = list(touch or [])
        self.gear = {a: dict(gear.get(a, {})) if gear else {} for a in self.levels}
        for info in self.gear.values():
            info["banks"] = {b: bytearray(v) for b, v in info.get("banks", {}).items()}
        self.devices = dict(devices or {})
        self.banks = {a: {b: bytearray(v) for b, v in bs.items()} for a, bs in (banks or {}).items()}
        # Units without a short address, for commissioning: gear settings dicts (as `gear`), and
        # control devices as their instance types. `randoms`: the random addresses RANDOMISE
        # hands out, in order (then 0x100000, 0x200000, ...).
        self.new_units = [_Unit(GEAR_KIND, dict(g)) for g in (new_gear or [])] + \
            [_Unit(DEVICE_KIND, list(t)) for t in (new_devices or [])]
        self.randoms: list[int] = []
        self._next_random = 0x100000
        self._search = {GEAR_KIND: 0, DEVICE_KIND: 0}
        self.write_glitches = 0  # the next n chunks lose their writes, as after an event
        # (bank, offset) that no unit answers: bank 0 location 1 is reserved (IEC 62386-102/103).
        self.reserved: set[tuple[int, int]] = {(0, 1)}
        # (kind, address, bank) whose lock byte cannot be written and which take writes anyway,
        # as bank 3 of a DALIrel4.
        self.lockless: set[tuple[str, int, int]] = set()
        # DALIrel4 pairs, first relay's address -> second's. Blinds mode (0x81) on the first
        # silences the second; standard mode brings it back without a short address.
        self.relay_pairs: dict[int, int] = {}
        self.relay_keeps_address = False  # a firmware that brings the second relay back at its address
        self._silent: dict[int, tuple[_Unit, int]] = {}
        self._write_enabled: tuple[str, int] | None = None
        self._last: tuple[int, int] | None = None
        self._repeat = False
        self.quiescent = False
        self.filters = dict(filters or {})
        self.schemes = dict(schemes or {})
        self.disabled_instances: set[tuple[int, int]] = set(disabled_instances or ())
        self.device_dtr = [0, 0, 0]
        self.gear_dtr = [0, 0, 0]
        self._device_type = 0  # from ENABLE DEVICE TYPE, for the next command only
        self._temp_colour: dict[int, int] = {}  # DT8 temporary colour: QueryColourValue selector -> value
        self.received: list[wire.WireFrame] = []
        self.received_at: list[float] = []  # loop time of each received frame
        self.silent = False  # True: accept frames but never reply
        self.drop_sends = 0  # the next n sent frames get no reply, like a converter with a full buffer
        self.echo_delay = 0.0  # seconds before each echo, like a slow link
        # Answers to converter queries (type 6), item -> 16-bit value; a missing item gets none.
        self.info = {wire.ITEM_SERIAL: 4242, wire.ITEM_FIRMWARE: 0x0405,
                     wire.ITEM_BUS_POWER: wire.POWER_OK, wire.ITEM_HARDWARE: 0x0102}
        self._writer: asyncio.StreamWriter | None = None
        self._all: set[asyncio.StreamWriter] = set()
        self._has_client = asyncio.Event()
        self._server: asyncio.Server | None = None
        self._pty: tuple[int, int] | None = None
        self.port = 0

    async def start(self, port: int = 0) -> int:
        self._server = await asyncio.start_server(self._client, "127.0.0.1", port)
        self.port = self._server.sockets[0].getsockname()[1]
        return self.port

    def start_pty(self) -> str:
        """Serve on a pseudo-terminal instead of TCP, as a serial converter (DALIusb, DALI232)
        would; returns the path to open with SerialBus. stop() closes it."""
        master, slave = os.openpty()  # the slave stays open here too, so the master never hangs up
        os.set_blocking(master, False)
        loop = asyncio.get_running_loop()
        writer = _PtyWriter(master)
        decoder = wire.StreamDecoder()

        def readable() -> None:
            try:
                data = os.read(master, 4096)
            except OSError:  # nothing to read yet
                return
            for frame in decoder.feed(data):
                self.received.append(frame)
                self.received_at.append(loop.time())
                self._answer(frame, writer)

        loop.add_reader(master, readable)
        self._pty = (master, slave)
        self._writer = writer
        self._has_client.set()
        return os.ttyname(slave)

    async def stop(self) -> None:
        """Converter offline: refuse new connections and close every client."""
        # Not wait_closed(): a connection accepted while closing would keep it waiting.
        if self._server:
            self._server.close()
            self._server = None
        if self._pty:
            asyncio.get_running_loop().remove_reader(self._pty[0])
            for fd in self._pty:
                os.close(fd)
            self._pty = None
        for w in list(self._all):
            w.close()
        self._writer = None

    def drop(self) -> None:
        if self._writer:
            self._writer.close()
            self._writer = None
        self._has_client.clear()

    async def wait_client(self, timeout: float = 2) -> None:
        await asyncio.wait_for(self._has_client.wait(), timeout)

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._server is None:  # accepted just before stop()
            writer.close()
            return
        self.drop()
        self._writer = writer
        self._all.add(writer)
        self._has_client.set()
        decoder = wire.StreamDecoder()
        with contextlib.suppress(OSError):
            while data := await reader.read(4096):
                for frame in decoder.feed(data):
                    self.received.append(frame)
                    self.received_at.append(asyncio.get_running_loop().time())
                    self._answer(frame, writer)
        self._all.discard(writer)
        writer.close()
        if self._writer is writer:
            self._writer = None
            self._has_client.clear()

    def _answer(self, frame: wire.WireFrame, writer: asyncio.StreamWriter) -> None:
        p = frame.payload
        if p[:2] == wire.BUFFER_QUERY_PAYLOAD:
            writer.write(wire.encode(bytes([wire.BUFFER_COUNT, 4, 0, 0])))
            return
        if p[0] == wire.CONFIG_QUERY and len(p) >= 2:
            if (value := self.info.get(p[1])) is not None:
                writer.write(wire.encode(bytes([wire.CONFIG_VALUE, p[1], value >> 8, value & 0xFF])))
            return
        if p[0] not in (wire.SEND, wire.SEND_SIGNED) or self.silent:
            return
        if self.drop_sends:
            self.drop_sends -= 1
            return
        bits = p[2]
        data = int.from_bytes(p[3:3 + bits // 8], "big")
        answer = self._apply(bits, data)
        echo = wire.Echo(bits, data, answer, ours=p[0] == wire.SEND_SIGNED)
        reply = wire.encode(echo.to_payload(), frame.sign)
        if self.echo_delay:
            asyncio.get_running_loop().call_later(self.echo_delay, writer.write, reply)
        else:
            writer.write(reply)
        if bits == dalitouch.BITS:
            for panel in self.touch:
                for out in panel.handle(data):
                    writer.write(wire.encode(wire.Echo(bits, out, None, ours=False).to_payload()))

    def _apply(self, bits: int, data: int) -> int | None:
        # The second copy of a send-twice command; only RANDOMISE is not idempotent.
        self._repeat, self._last = (bits, data) == self._last, (bits, data)
        if bits == 24:
            return self._apply_device(data)
        if bits != 16:
            return None
        device_type, self._device_type = self._device_type, 0
        cmd = Command.from_frame(ForwardFrame(16, data), devicetype=device_type)
        for n, kind in enumerate((gear.DTR0, gear.DTR1, gear.DTR2)):
            if isinstance(cmd, kind):
                self.gear_dtr[n] = cmd.param
                return None
        if isinstance(cmd, gear.EnableDeviceType):
            self._device_type = cmd.param
            return None
        if device_type == 8:
            return self._colour(cmd)
        if isinstance(cmd, gear.WriteMemoryLocation):
            return self._write(GEAR_KIND, cmd.param)
        if not isinstance(cmd, gear.EnableWriteMemory):
            self._write_enabled = None
        special = self._search_command(GEAR_KIND, cmd)
        if special is not False:
            return special
        dest = getattr(cmd, "destination", None)
        targets = [a for a in self.levels if dest is not None and _addresses(dest, a)]
        if isinstance(cmd, gear.EnableWriteMemory) and targets:
            self._write_enabled = (GEAR_KIND, targets[0])
            return None
        if isinstance(cmd, gear.SetShortAddress) and targets:
            self._move(GEAR_KIND, targets[0], self.gear_dtr[0])
            return None
        if isinstance(cmd, (gear.AddToGroup, gear.RemoveFromGroup)):
            for a in targets:
                groups = set(self.gear[a].get("groups", []))
                groups.add(cmd.param) if isinstance(cmd, gear.AddToGroup) else groups.discard(cmd.param)
                self.gear[a]["groups"] = sorted(groups)
            return None
        if isinstance(cmd, gear.SetScene):
            for a in targets:
                self.gear[a].setdefault("scenes", {})[cmd.param] = self.gear_dtr[0]
                if self._temp_colour:
                    self.gear[a].setdefault("scene_colours", {})[cmd.param] = dict(self._temp_colour)
            self._temp_colour = {}
            return None
        if isinstance(cmd, gear.RemoveFromScene):
            for a in targets:
                self.gear[a].setdefault("scenes", {}).pop(cmd.param, None)
            return None
        if isinstance(cmd, gear.SetOperatingMode):
            for a in targets:
                self.gear[a]["mode"] = self.gear_dtr[0]
                self._pair(a, self.gear_dtr[0])
            return None
        if isinstance(cmd, gear.DAPC):
            for a in targets:
                self.levels[a] = cmd.power
        elif isinstance(cmd, gear.Off):
            for a in targets:
                self.levels[a] = 0
            if isinstance(dest, GearBroadcastUnaddressed):
                for u in self.new_units:
                    if u.kind == GEAR_KIND and u.short is None:
                        u.level = 0
        elif isinstance(cmd, gear.RecallMaxLevel):
            for a in targets:
                self.levels[a] = 254
        elif targets:
            return self._query_gear(cmd, targets[0])
        return None

    def _query_gear(self, cmd: Command, a: int) -> int | None:
        info = self.gear[a]
        if isinstance(cmd, gear.ReadMemoryLocation):
            bank_no, offset = self.gear_dtr[1], self.gear_dtr[0]
            bank = info.get("banks", {}).get(self.gear_dtr[1], b"")
            if offset >= len(bank):
                return None
            self.gear_dtr[0] = offset + 1 & 0xFF
            return None if (bank_no, offset) in self.reserved else bank[offset]
        answers = {
            gear.QueryActualLevel: lambda: self.levels[a],
            gear.QueryControlGearPresent: lambda: 0xFF,
            gear.QueryDeviceType: lambda: info.get("device_type", 6),
            gear.QueryGroupsZeroToSeven: lambda: sum(1 << g for g in info.get("groups", []) if g < 8),
            gear.QueryGroupsEightToFifteen: lambda: sum(1 << (g - 8) for g in info.get("groups", []) if g >= 8),
            gear.QueryMinLevel: lambda: 1,
            gear.QueryMaxLevel: lambda: 254,
            gear.QueryPhysicalMinimum: lambda: 1,
            gear.QueryFadeTimeFadeRate: lambda: 0x07,
            gear.QuerySceneLevel: lambda: info.get("scenes", {}).get(cmd.param, 255),
            gear.QueryOperatingMode: lambda: info.get("mode", 0),
            gear.QueryPowerOnLevel: lambda: 254,
            gear.QuerySystemFailureLevel: lambda: 254,
        }
        for kind, answer in answers.items():
            if type(cmd) is kind:
                return answer()
        return None

    def _apply_device(self, data: int) -> int | None:
        cmd = Command.from_frame(ForwardFrame(24, data))
        for n, kind in enumerate((dev.DTR0, dev.DTR1, dev.DTR2)):
            if isinstance(cmd, kind):
                self.device_dtr[n] = cmd.param
                return None
        if isinstance(cmd, dev.WriteMemoryLocation):
            return self._write(DEVICE_KIND, cmd.param)
        if not isinstance(cmd, dev.EnableWriteMemory):
            self._write_enabled = None
        if isinstance(cmd, (dev.StartQuiescentMode, dev.StopQuiescentMode)):
            self.quiescent = isinstance(cmd, dev.StartQuiescentMode)
            return None
        special = self._search_command(DEVICE_KIND, cmd)
        if special is not False:
            return special
        short = getattr(getattr(cmd, "destination", None), "address", None)
        if short not in self.devices:
            return None
        if isinstance(cmd, dev.EnableWriteMemory):
            self._write_enabled = (DEVICE_KIND, short)
            return None
        if isinstance(cmd, dev.SetShortAddress):
            self._move(DEVICE_KIND, short, self.device_dtr[0])
            return None
        instance = getattr(getattr(cmd, "instance", None), "value", None)
        if isinstance(cmd, dev.ReadMemoryLocation):
            bank_no, offset = self.device_dtr[1], self.device_dtr[0]
            bank = self.banks.get(short, {}).get(self.device_dtr[1], b"")
            if offset >= len(bank):
                return None
            self.device_dtr[0] = offset + 1 & 0xFF
            return None if (bank_no, offset) in self.reserved else bank[offset]
        if isinstance(cmd, dev.QueryEventFilterZeroToSeven):
            return self.filters.get((short, instance))
        if isinstance(cmd, dev.SetEventFilter):
            self.filters[(short, instance)] = self.device_dtr[0]
            return None
        if isinstance(cmd, dev.QueryEventScheme):
            return self.schemes.get((short, instance))
        if isinstance(cmd, dev.SetEventScheme):
            self.schemes[(short, instance)] = self.device_dtr[0]
            return None
        if isinstance(cmd, dev.QueryNumberOfInstances):
            return len(self.devices[short])
        if isinstance(cmd, dev.QueryInstanceType):
            types = self.devices[short]
            n = cmd.instance.value
            return types[n] if n < len(types) else None
        if isinstance(cmd, dev.QueryInstanceEnabled):
            n = cmd.instance.value
            if n >= len(self.devices[short]) or (short, n) in self.disabled_instances:
                return None
            return 0xFF
        if isinstance(cmd, dev.EnableInstance):
            self.disabled_instances.discard((short, cmd.instance.value))
            return None
        if isinstance(cmd, dev.DisableInstance):
            self.disabled_instances.add((short, cmd.instance.value))
            return None
        if isinstance(cmd, dev.QueryDeviceStatus):
            return 0x28
        return None

    def _colour(self, cmd: Command) -> int | None:
        """The DT8 (IEC 62386-209) commands the library uses: colour queries and temporary
        colour. Gear settings: "colour" (QueryColourValue selector -> value), "colour_features"."""
        dest = getattr(cmd, "destination", None)
        targets = [a for a in self.levels if dest is not None and _addresses(dest, a)]
        info = self.gear[targets[0]] if targets else {}
        d = self.gear_dtr
        if isinstance(cmd, colour.QueryColourValue):
            return info.get("colour", {}).get(d[0]) if targets else None
        if isinstance(cmd, colour.QueryColourTypeFeatures):
            return info.get("colour_features") if targets else None
        if isinstance(cmd, colour.SetTemporaryRGBDimLevel):
            self._temp_colour.update({9: d[0], 10: d[1], 11: d[2]})
        elif isinstance(cmd, colour.SetTemporaryWAFDimLevel):
            self._temp_colour.update({12: d[0], 13: d[1], 14: d[2]})
        elif isinstance(cmd, colour.SetTemporaryColourTemperature):
            self._temp_colour[2] = d[1] << 8 | d[0]
        return None

    # --- commissioning, short addresses, memory writes ---------------------------------------

    def _search_command(self, kind: str, cmd: Command):
        """Handles the addressing commands of IEC 62386-102/-103; False if `cmd` is not one."""
        m = gear if kind == GEAR_KIND else dev
        units = [u for u in self.new_units if u.kind == kind]
        hml = (gear.SetSearchAddrH, gear.SetSearchAddrM, gear.SetSearchAddrL) if kind == GEAR_KIND \
            else (dev.SearchAddrH, dev.SearchAddrM, dev.SearchAddrL)
        for i, c in enumerate(hml):
            if isinstance(cmd, c):
                shift = 16 - 8 * i
                self._search[kind] = self._search[kind] & ~(0xFF << shift) | cmd.param << shift
                return None
        if isinstance(cmd, m.Initialise):
            unaddressed = cmd.address is None and not cmd.broadcast if kind == GEAR_KIND else cmd.param == 0x7F
            for u in units:
                if unaddressed and u.short is None:
                    u.initialised, u.withdrawn = True, False
            return None
        if isinstance(cmd, m.Terminate):
            for u in units:
                u.initialised = False
            return None
        live = [u for u in units if u.initialised and not u.withdrawn]
        if isinstance(cmd, m.Randomise):
            if self._repeat:
                return None
            for u in units:
                if u.initialised:
                    u.random = self.randoms.pop(0) if self.randoms else self._take_random()
            return None
        if isinstance(cmd, m.Compare):
            return 0xFF if any(u.random <= self._search[kind] for u in live) else None
        selected = [u for u in live if u.random == self._search[kind]]
        if isinstance(cmd, m.Withdraw):
            for u in selected:
                u.withdrawn = True
            return None
        if isinstance(cmd, m.ProgramShortAddress):
            address = (cmd.address if kind == GEAR_KIND else cmd.param)
            for u in selected:
                self._program(u, None if address in ("MASK", 0xFF) else address)
            return None
        if isinstance(cmd, m.VerifyShortAddress):
            address = cmd.address if kind == GEAR_KIND else cmd.param
            return 0xFF if any(u.short == address for u in units if u.initialised) else None
        return False

    def _take_random(self) -> int:
        r = self._next_random
        self._next_random += 0x100000
        return r

    def _program(self, u: _Unit, address: int | None) -> None:
        if u.short is not None:  # programmed again in the same search: the old address goes
            self._detach(u.kind, u.short)
        u.short = address
        if address is not None:
            self._attach(u, address)

    def _pair(self, first: int, mode: int) -> None:
        second = self.relay_pairs.get(first)
        if second is None:
            return
        if mode == 0x81 and second in self.levels:
            u = self._detach(GEAR_KIND, second)
            self.new_units.remove(u)
            self._silent[first] = (u, second)
        elif mode == 0 and first in self._silent:
            u, old = self._silent.pop(first)
            u.level = 254  # comes back on (DALIrel4 4.9)
            if self.relay_keeps_address:
                u.short = old
                self._attach(u, old)
            else:
                u.short = None
                self.new_units.append(u)

    def _attach(self, u: _Unit, address: int) -> None:
        if u.kind == GEAR_KIND:
            u.settings.setdefault("banks", {})
            self.levels[address], self.gear[address] = u.level, u.settings
        else:
            self.devices[address] = u.settings
            if u.banks is not None:
                self.banks[address] = u.banks

    def _detach(self, kind: str, address: int) -> _Unit:
        """Takes the unit at `address` off the bus maps; returns its tracking entry."""
        u = next((u for u in self.new_units if u.kind == kind and u.short == address), None)
        if kind == GEAR_KIND:
            level, info = self.levels.pop(address), self.gear.pop(address)
            u = u or _Unit(kind, info, short=address)
            u.level = level
        else:
            types, banks = self.devices.pop(address), self.banks.pop(address, None)
            u = u or _Unit(kind, types, short=address)
            u.banks = banks
        if u not in self.new_units:
            self.new_units.append(u)
        return u

    def _move(self, kind: str, old: int, value: int) -> None:
        """SET SHORT ADDRESS: DTR0 = new address (gear: address << 1 | 1) or 0xFF to delete."""
        new = None if value == 0xFF else (value >> 1 if kind == GEAR_KIND else value)
        u = self._detach(kind, old)
        u.short = new
        if new is not None:
            self._attach(u, new)

    def _write(self, kind: str, value: int) -> int | None:
        """WRITE MEMORY LOCATION: into bank DTR1 at DTR0 of the unit that had ENABLE WRITE
        MEMORY; banks from 1 up only while their lock byte (location 2) is 0x55, or always (but
        never the lock byte) for a bank in `lockless`."""
        if self._write_enabled is None or self._write_enabled[0] != kind:
            return None
        if self.write_glitches:  # an event came in between: the rest of the chunk is lost too
            self.write_glitches -= 1
            self._write_enabled = None
            return None
        a = self._write_enabled[1]
        dtr = self.gear_dtr if kind == GEAR_KIND else self.device_dtr
        bank_no, offset = dtr[1], dtr[0]
        bank = self.gear[a]["banks"].get(bank_no) if kind == GEAR_KIND else self.banks.get(a, {}).get(bank_no)
        dtr[0] = offset + 1 & 0xFF
        if bank is None or bank_no == 0 or offset >= len(bank):
            return None
        if (kind, a, bank_no) in self.lockless:
            if offset == 2:
                return None
        elif offset != 2 and bank[2] != 0x55:
            return None
        bank[offset] = value
        return value

    def special(self, code: int) -> None:
        """A type-5 message; codes 0-3 also change the bus power the fake reports."""
        if code <= wire.POWER_BAD_SUPPLY:
            self.info[wire.ITEM_BUS_POWER] = code
        if self._writer:
            self._writer.write(wire.encode(bytes([wire.SPECIAL, code])))

    def inject(self, bits: int, data: int, answer: int | None = None) -> None:
        """Bus traffic from someone else (a button, a sensor): sent as type 3/4. Like any frame,
        it ends a pending ENABLE WRITE MEMORY."""
        self._write_enabled = None
        if self._writer:
            self._writer.write(wire.encode(wire.Echo(bits, data, answer, ours=False).to_payload()))


class FakeTouchPanel:
    """A DALItouch panel: answers read requests from `memory` (bank -> bytes) and stores the
    blocks written to it, confirming each, as the real panel does (bus captures, 2026-12-02).
    `drop`: indices of outgoing frames to leave out (counted from 0 over the panel's life), to
    test retries. `writes`: (bank, offset, length, final) of each stored block."""

    def __init__(self, address: int = 0, memory: dict[int, bytes] | None = None) -> None:
        self.address = address
        self.memory = {b: bytearray(v.ljust(256, b"\0")) for b, v in (memory or {}).items()}
        self.drop: set[int] = set()
        self.writes: list[tuple[int, int, int, bool]] = []
        self._sent = 0
        self._incoming: tuple[dalitouch.Frame, bytearray] | None = None

    def block(self, b: dalitouch.Block) -> bytes:
        return bytes(self.memory.get(b.bank, bytes(256))[b.offset:b.offset + b.length])

    def _out(self, frames: list[dalitouch.Frame]) -> list[int]:
        out = []
        for f in frames:
            if self._sent not in self.drop:
                out.append(f.encode())
            self._sent += 1
        return out

    def handle(self, data: int) -> list[int]:
        f = dalitouch.Frame.decode(data)
        if f.panel != self.address:
            return []
        dt = dalitouch
        if f.kind == dt.REQUEST:
            b = dt.Block(f.bank, f.offset, f.tail[0] + 1)
            body = self.block(b) + bytes(b.chunks * 5 - b.length)
            crc = dt.checksum(self.block(b))
            mk = lambda kind, off, tail: dt.Frame(kind, f.panel, f.select, f.bank, off, tail)  # noqa: E731
            return self._out([mk(dt.DATA_FIRST, f.offset, bytes([f.tail[0]]) + dt.READ_MAGIC)]
                             + [mk(dt.DATA, f.offset + 5 * i, body[5 * i:5 * i + 5]) for i in range(b.chunks)]
                             + [mk(dt.DATA_LAST, f.offset, bytes([f.tail[0], b.chunks, dt.READ_OK, crc >> 8, crc & 0xFF]))])
        if f.kind == dt.DATA_FIRST:
            self._incoming = (f, bytearray())
        elif f.kind == dt.DATA and self._incoming:
            self._incoming[1].extend(f.tail)
        elif f.kind == dt.DATA_LAST and self._incoming:
            first, buf = self._incoming
            self._incoming = None
            n = f.tail[0] + 1
            body = bytes(buf[:n])
            if dt.checksum(body) != (f.tail[3] << 8 | f.tail[4]) or (first.bank, first.offset) != (f.bank, f.offset):
                return []
            self.memory.setdefault(f.bank, bytearray(256))[f.offset:f.offset + n] = body
            self.writes.append((f.bank, f.offset, n, f.tail[2] == dt.WRITE_END))
            return self._out([dt.Frame(dt.CONFIRM, f.panel, f.select, f.bank, f.offset,
                                       f.tail[:2] + bytes([dt.CONFIRM_OK]) + f.tail[3:])])
        return []


class _PtyWriter:
    """The converter's side of a pseudo-terminal, written like a stream."""

    def __init__(self, fd: int) -> None:
        self.fd = fd

    def write(self, data: bytes) -> None:
        with contextlib.suppress(OSError):
            os.write(self.fd, data)

    def close(self) -> None:
        pass


def _addresses(dest, short: int) -> bool:
    from dali.address import GearBroadcast, GearShort
    if isinstance(dest, GearBroadcast):
        return True
    return isinstance(dest, GearShort) and dest.address == short


GEAR_KIND, DEVICE_KIND = "gear", "device"


class _Unit:
    """A unit taking part in commissioning: its short address (None = unaddressed), random
    address and search state. `settings`: gear settings dict or device instance types."""

    def __init__(self, kind: str, settings, short: int | None = None) -> None:
        self.kind, self.settings, self.short = kind, settings, short
        self.level = 0  # gear: actual level
        self.banks = None  # device: memory banks
        self.random = 0xFFFFFF
        self.initialised = self.withdrawn = False
