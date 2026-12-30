"""Foxtron DALI4sw: what each push-button input does by itself (docs/dali4sw-banks.md).

Each input's local configuration is memory bank 4 + instance number: an event table at offsets
12-23 (first command slot per event, 0xFF = unused) and up to 32 commands of 4 bytes from
offset 32. `read_input()` reads only what the event table reaches, in short sequences, so other
clients of a gateway get the bus between them; a full read of one input is 50-80 frames.
Reading is queries plus the device DTRs, which nothing else keeps a value in.

Event reporting is separate: an input reports an event to the bus (and so to Home Assistant)
only if its event filter (IEC 62386-301) allows it, whatever it does locally, and Home Assistant
can tell which input it came from only with the device/instance event scheme. Foxtron's advice
(2026-11-28): report only what is used; push buttons short press and long press (not double
press, which delays the short press), switches pressed and released.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from dali.address import DeviceShort, GearBroadcast, GearGroup, GearShort, InstanceNumber
from dali.command import Command
from dali.device import general as dev
from dali.frame import ForwardFrame
from dali.gear import general as gear

from . import banks, support
from .scan import _read_unit

FIRST_BANK = 4
EVENT_TABLE = 12
COMMANDS = 32
MAX_COMMANDS = 32
LAST_LOCATION = 0xA5  # offset 0 of a DALI4sw input bank: 0xA5, or more on newer firmware
LAST_LOCATION_MAX = 0xBF  # newer firmware only adds fields (0xA7 with 5.12); more is another device
CHUNK = 8  # bytes per read sequence
# "Lighting based" slots 1-8: addresses whose commands the input follows (toggle state, LED).
LIGHTING_BASED = (10, 11, 160, 161, 162, 163, 164, 165)
LED_CONTROL = 166  # bit 0: the input's LED follows the Lighting based addresses (newer firmware)
BANK_SIZE = 168

# Bank order of the events; names as the HA event entity uses them.
EVENTS = ("after_start", "button_pressed", "button_released", "short_press", "long_press_start",
          "long_press_repeat", "long_press_stop", "double_press", "button_stuck", "button_free",
          "timer_reached", "counter_comparing")

# IEC 62386-301 event filter bits.
FILTER_BITS = {"button_released": 1, "button_pressed": 2, "short_press": 4, "double_press": 8,
               "long_press_start": 16, "long_press_repeat": 32, "long_press_stop": 64,
               "button_stuck": 128}
# Short press and long press start/repeat/stop. Not double press: with it reported, the input
# waits for the double-press time before it reports a short press.
REPORT_PRESSES = 4 | 16 | 32 | 64
REPORT_SWITCH = 1 | 2  # released and pressed: a switch (latching contact) instead of a button
SCHEME_DEVICE_INSTANCE = 2  # IEC 62386-103 event scheme: events carry short address and instance


def reported_events(event_filter: int) -> list[str]:
    return [name for name, bit in FILTER_BITS.items() if event_filter & bit]


def presses_for(config: InputConfig | None) -> int:
    """The events an input should report to a controller: pressed and released for a switch (it
    acts locally on those only), short press and long press otherwise."""
    if config is not None:
        used = set(config.events)
        if used & {"button_pressed", "button_released"} and not used & {
                "short_press", "long_press_start", "long_press_repeat", "long_press_stop", "double_press"}:
            return REPORT_SWITCH
    return REPORT_PRESSES


def fade_seconds(code: int) -> float:
    """DALI fade time code 0-15 -> seconds (0 = no fade)."""
    return 0.0 if code == 0 else 0.5 * 2 ** (code / 2)


def fade_rate(code: int) -> float:
    """DALI fade rate code 1-15 -> steps per second (used by UP and DOWN)."""
    return 506 / 2 ** (code / 2)


def target_name(byte: int) -> str | None:
    """Address byte of a 16-bit frame -> 'A12', 'G3', 'broadcast'; None for special commands."""
    if byte >= 0xFE:
        return "broadcast"
    if byte < 0x80:
        return f"A{byte >> 1}"
    if byte < 0xA0:
        return f"G{(byte - 0x80) >> 1}"
    return None


def target_address(target: str):
    """'A12' / 'G3' / 'broadcast' -> python-dali gear address."""
    t = target.strip().upper()
    if t in ("BC", "BROADCAST"):
        return GearBroadcast()
    if t[:1] == "A" and t[1:].isdigit() and 0 <= int(t[1:]) <= 63:
        return GearShort(int(t[1:]))
    if t[:1] == "G" and t[1:].isdigit() and 0 <= int(t[1:]) <= 15:
        return GearGroup(int(t[1:]))
    raise ValueError(f"target {target!r}: use A0-A63, G0-G15 or broadcast")


def target_byte(target: str) -> int:
    """'A12' / 'G3' / 'broadcast' -> even address byte as stored in Lighting based slots."""
    addr = target_address(target)
    if isinstance(addr, GearBroadcast):
        return 0xFE
    if isinstance(addr, GearGroup):
        return 0x80 | (addr.group << 1)
    return addr.address << 1


class Dali4swError(Exception):
    """A DALI4sw configuration write was refused or did not read back."""


def gear_local_command(cmd: Command, *, fade: int | None = None, twice: bool = False) -> LocalCommand:
    """16-bit python-dali gear command -> LocalCommand (fade=None keeps the light's own fade)."""
    f = cmd.frame.as_integer
    b0 = 2 if twice else 1
    b1 = (0x10 | (fade & 0x0F)) if fade is not None else 0
    return LocalCommand(bytes([b0, b1, (f >> 8) & 0xFF, f & 0xFF]))


def next_sequence_command(seq: int) -> LocalCommand:
    return LocalCommand(bytes([6, 0, 0, seq & 0x0F]))


PRESETS = ("none", "toggle", "dim", "dim_up", "dim_down", "on", "off", "scene")


@dataclass(frozen=True)
class Preset:
    """A simplified button configuration that fits the HA wizard (or None for custom)."""
    name: str
    target: str | None = None
    scene: int | None = None


def build_preset(instance: int, preset: str, target: str | None = None, scene: int | None = None) -> InputConfig:
    """Build an InputConfig for one of `PRESETS`. Uses fade byte 0 (keeps the light's own fade)."""
    if preset not in PRESETS:
        raise ValueError(f"unknown preset {preset!r}; expected one of {', '.join(PRESETS)}")
    if preset == "none":
        return InputConfig(instance)
    if not target:
        raise ValueError(f"preset {preset!r} needs a target (A0-A63, G0-G15 or broadcast)")
    addr = target_address(target)
    norm_target = target_name(target_byte(target))
    assert norm_target is not None
    gc = gear_local_command
    if preset == "off":
        return InputConfig(instance, {"short_press": [[gc(gear.Off(addr))]]})
    if preset == "on":
        return InputConfig(instance, {"short_press": [[gc(gear.RecallMaxLevel(addr))]]})
    if preset == "scene":
        if scene is None or not 0 <= scene <= 15:
            raise ValueError("scene must be 0-15")
        return InputConfig(instance, {"short_press": [[gc(gear.GoToScene(addr, scene))]]})
    if preset == "toggle":
        return InputConfig(
            instance,
            {"short_press": [
                [gc(gear.DAPC(addr, 0)), next_sequence_command(1)],
                [gc(gear.DAPC(addr, 254)), next_sequence_command(0)],
            ]},
            lighting_based=[norm_target],
        )
    if preset == "dim":
        return InputConfig(
            instance,
            {
                "short_press": [
                    [gc(gear.DAPC(addr, 0)), next_sequence_command(1)],
                    [gc(gear.DAPC(addr, 254)), next_sequence_command(0)],
                ],
                "long_press_start": [
                    [gc(gear.Down(addr))],
                    [gc(gear.OnAndStepUp(addr)), gc(gear.Up(addr))],
                ],
                "long_press_repeat": [
                    [gc(gear.Down(addr))],
                    [gc(gear.Up(addr))],
                ],
                "long_press_stop": [
                    [gc(gear.StepDown(addr)), next_sequence_command(1)],
                    [gc(gear.StepUp(addr)), next_sequence_command(0)],
                ],
            },
            lighting_based=[norm_target],
        )
    if preset == "dim_up":
        return InputConfig(instance, {
            "short_press": [[gc(gear.DAPC(addr, 254))]],
            "long_press_start": [[gc(gear.OnAndStepUp(addr)), gc(gear.Up(addr))]],
            "long_press_repeat": [[gc(gear.Up(addr))]],
            "long_press_stop": [[gc(gear.StepUp(addr))]],
        })
    # dim_down
    return InputConfig(instance, {
        "short_press": [[gc(gear.DAPC(addr, 0))]],
        "long_press_start": [[gc(gear.Down(addr))]],
        "long_press_repeat": [[gc(gear.Down(addr))]],
        "long_press_stop": [[gc(gear.StepDown(addr))]],
    })


def _strip_cmd(c: LocalCommand) -> bytes:
    """Normalised 4 bytes for preset comparison: drops end flags and gear fade byte."""
    b = bytearray(c.raw)
    b[0] &= 0x3F
    if c.is_gear:
        b[1] = 0
    return bytes(b)


def _norm_events(events: dict[str, list[list[LocalCommand]]]) -> dict[str, list[list[bytes]]]:
    return {e: [[_strip_cmd(c) for c in seq] for seq in seqs] for e, seqs in events.items()}


def detect_preset(config: InputConfig) -> Preset | None:
    """Return the matching Preset if `config` can be expressed as one, else None ('custom').

    Recognises presets written by Foxtron's tool even when they carry a fade byte, and both
    Off/RecallMax and DAPC 0/254 toggle sequences. Extra events, custom levels, or extra
    Lighting based addresses return None so a user does not overwrite them by accident."""
    if not config.events:
        return Preset("none")
    targets = config.targets
    if len(targets) != 1:
        return None
    target = targets[0]
    lb = config.lighting_based
    if lb and lb != [target]:
        return None
    norm = _norm_events(config.events)
    for name in ("off", "on", "dim", "dim_up", "dim_down", "toggle"):
        ref = build_preset(config.instance, name, target)
        if norm == _norm_events(ref.events):
            return Preset(name, target)
    # Toggle variants: DAPC 254/0 reversed, or RecallMaxLevel/Off in either order.
    if list(norm) == ["short_press"] and len(norm["short_press"]) == 2:
        addr = target_address(target)
        gc = gear_local_command
        pairs = [
            (gc(gear.DAPC(addr, 254)), gc(gear.DAPC(addr, 0))),
            (gc(gear.RecallMaxLevel(addr)), gc(gear.Off(addr))),
            (gc(gear.Off(addr)), gc(gear.RecallMaxLevel(addr))),
        ]
        for first, second in pairs:
            alt = [[_strip_cmd(first), _strip_cmd(next_sequence_command(1))],
                   [_strip_cmd(second), _strip_cmd(next_sequence_command(0))]]
            if norm["short_press"] == alt:
                return Preset("toggle", target)
    # Scene preset: single short_press GoToScene 0-15.
    if list(norm) == ["short_press"] and len(norm["short_press"]) == 1 and len(norm["short_press"][0]) == 1:
        for s in range(16):
            ref = build_preset(config.instance, "scene", target, s)
            if norm == _norm_events(ref.events):
                return Preset("scene", target, s)
    return None


@dataclass(frozen=True)
class LocalCommand:
    raw: bytes  # the 4 bytes as stored, end flags included

    @property
    def kind(self) -> int:
        return self.raw[0] & 0x3F

    @property
    def ends_event(self) -> bool:
        return bool(self.raw[0] & 0x80)

    @property
    def ends_sequence(self) -> bool:
        return bool(self.raw[0] & 0x40)

    @property
    def is_gear(self) -> bool:
        return self.kind in (1, 2)

    @property
    def fade(self) -> int | None:
        """Fade code the input writes into the target before the command (persistent): the fade
        rate for UP and DOWN, the fade time for anything else."""
        return self.raw[1] & 0x0F if self.is_gear and self.raw[1] & 0x10 else None

    @property
    def target(self) -> str | None:
        return target_name(self.raw[2]) if self.is_gear else None

    def describe(self) -> str:
        k, b = self.kind, self.raw
        if k == 0:
            return "no operation"
        if k in (1, 2):
            cmd = Command.from_frame(ForwardFrame(16, b[2] << 8 | b[3]))
            text = type(cmd).__name__
            for attr in ("power", "param"):
                if (value := getattr(cmd, attr, None)) is not None:
                    text += f" {value}"
            if self.target:
                text += f" → {self.target}"
            if k == 2:
                text += " (twice)"
            if self.fade is not None:
                if type(cmd).__name__ in ("Up", "Down"):
                    text += f", after setting fade rate {self.fade} ({fade_rate(self.fade):.0f} steps/s)"
                else:
                    text += f", after setting fade time {self.fade} ({fade_seconds(self.fade):.1f} s)"
            return text
        if k in (3, 4):
            cmd = Command.from_frame(ForwardFrame(24, b[1] << 16 | b[2] << 8 | b[3]))
            return f"{cmd}{' (twice)' if k == 4 else ''}"
        if k == 5:
            return f"set timer {(b[2] << 8 | b[3]) / 10:g} s"
        if k == 6:
            return f"next sequence {b[3]}"
        if k == 7:
            return f"LED of IN{b[3] & 0x0F} {'on' if b[2] else 'off'}"
        return f"unknown {b.hex()}"


@dataclass
class InputConfig:
    instance: int
    events: dict[str, list[list[LocalCommand]]] = field(default_factory=dict)
    lighting_based: list[str] = field(default_factory=list)  # 'G1', 'A13', 'broadcast'
    led_follows: bool | None = None  # None: the firmware has no such setting

    def commands(self) -> list[LocalCommand]:
        return [c for seqs in self.events.values() for seq in seqs for c in seq]

    @property
    def targets(self) -> list[str]:
        return sorted({c.target for c in self.commands() if c.target}, key=_target_key)

    @property
    def acts_locally(self) -> bool:
        """True if any event sends a DALI frame by itself."""
        return any(c.kind in (1, 2, 3, 4) for c in self.commands())

    @property
    def sets_fade(self) -> bool:
        return any(c.fade is not None for c in self.commands())

    def describe(self) -> dict[str, list[str]]:
        """Event -> one line per sequence ('Off → G6; next sequence 1')."""
        return {event: ["; ".join(c.describe() for c in seq) for seq in seqs]
                for event, seqs in self.events.items()}

    def to_dict(self) -> dict:
        return {"instance": self.instance,
                "events": {e: [[c.raw.hex() for c in seq] for seq in seqs] for e, seqs in self.events.items()},
                "lighting_based": self.lighting_based, "led_follows": self.led_follows}

    @classmethod
    def from_dict(cls, d: dict) -> InputConfig:
        return cls(d["instance"], {e: [[LocalCommand(bytes.fromhex(c)) for c in seq] for seq in seqs]
                                   for e, seqs in d["events"].items()},
                   d.get("lighting_based", []), d.get("led_follows"))


def _target_key(t: str) -> tuple:
    return (t[0], int(t[1:])) if t[1:].isdigit() else ("~", 0)


def decode(bank: bytes, instance: int) -> InputConfig:
    """An input bank (at least the bytes the event table reaches) -> InputConfig."""
    if len(bank) < COMMANDS:
        raise ValueError("bank too short")
    out = InputConfig(instance)
    out.lighting_based = [name for o in LIGHTING_BASED
                          if o < len(bank) and bank[o] != 0xFF and (name := target_name(bank[o]))]
    if len(bank) > LED_CONTROL:
        out.led_follows = bool(bank[LED_CONTROL] & 1)
    end = min(len(bank), COMMANDS + 4 * MAX_COMMANDS)
    for n, event in enumerate(EVENTS):
        first = bank[EVENT_TABLE + n]
        if first == 0xFF:
            continue
        seqs: list[list[LocalCommand]] = [[]]
        pos = COMMANDS + 4 * first
        while True:
            if pos + 4 > end:
                raise ValueError(f"{event}: command list runs past the bank")
            c = LocalCommand(bytes(bank[pos:pos + 4]))
            seqs[-1].append(c)
            pos += 4
            if c.ends_event:
                break
            if c.ends_sequence:
                seqs.append([])
        out.events[event] = seqs
    return out


def encode(config: InputConfig, base: bytes | None = None) -> bytes:
    """Encode `config` into a DALI4sw input bank, keeping undecoded header bytes from `base`.

    The sequence pointer (offset 7) is reset to 0xFF so toggles start at sequence 0. Live
    timer/counter offsets (3-6) and undecoded offsets (28-31) are kept from `base`."""
    size = max(len(base) if base else 0, LAST_LOCATION + 1)
    if config.led_follows is not None:
        size = max(size, LED_CONTROL + 1)
    out = bytearray(base[:size]) if base else bytearray([LAST_LOCATION, 0, 0xFF] + [0] * 4 + [0xFF] * (size - 7))
    if len(out) < size:
        out.extend(b"\xff" * (size - len(out)))
    if not base:
        out[28:32] = bytes(4)
    out[7] = 0xFF  # sequence pointer: start at sequence 0
    if len(config.lighting_based) > len(LIGHTING_BASED):
        raise ValueError(f"at most {len(LIGHTING_BASED)} lighting_based targets fit")
    for idx, off in enumerate(LIGHTING_BASED):
        if off < len(out):
            out[off] = target_byte(config.lighting_based[idx]) if idx < len(config.lighting_based) else 0xFF
    if config.led_follows is not None and len(out) > LED_CONTROL:
        out[LED_CONTROL] = (out[LED_CONTROL] & ~1) | (1 if config.led_follows else 0)
    end = COMMANDS + 4 * MAX_COMMANDS
    out[COMMANDS:end] = b"\xff" * (4 * MAX_COMMANDS)
    slot = 0
    for n, event in enumerate(EVENTS):
        seqs = config.events.get(event)
        if not seqs:
            out[EVENT_TABLE + n] = 0xFF
            continue
        out[EVENT_TABLE + n] = slot
        for si, seq in enumerate(seqs):
            if not seq:
                raise ValueError(f"{event}: empty command sequence")
            for ci, cmd in enumerate(seq):
                if slot >= MAX_COMMANDS:
                    raise ValueError(f"at most {MAX_COMMANDS} commands fit in a DALI4sw bank")
                b = bytearray(cmd.raw)
                b[0] &= 0x3F
                if ci == len(seq) - 1:
                    b[0] |= 0xC0 if si == len(seqs) - 1 else 0x40
                out[COMMANDS + 4 * slot:COMMANDS + 4 * slot + 4] = b
                slot += 1
    return bytes(out)


async def check(bus, address: int) -> tuple[str | None, str | None]:
    """Unit name and firmware; raises Dali4swError unless DALI4sw bank writes are verified (D30)."""
    unit = await bus.send(_read_unit(address, device=True))
    fw = await banks.firmware(bus, banks.DEVICE, address)
    if not support.can_write(support.DALI4SW_BANK, unit, fw):
        raise Dali4swError(f"cA{address}: {unit or 'unknown unit'} firmware {fw or '?'} "
                           "is not verified for push-button settings")
    return unit, fw


async def write_input(bus, address: int, config: InputConfig, *, checked: bool = False) -> InputConfig:
    """Write `config` to memory bank `4 + config.instance`, read back and verify (D30).

    Only bytes that differ from the current bank in writable regions are sent; live timer/counter
    bytes (offsets 3-6) and undecoded bytes (28-31) are never touched."""
    if not checked:
        await check(bus, address)
    bank = FIRST_BANK + config.instance
    raw = await banks.read_bank(bus, banks.DEVICE, address, bank)
    if not raw or raw[0] is None or not LAST_LOCATION <= raw[0] <= LAST_LOCATION_MAX:
        raise Dali4swError(f"cA{address} IN{config.instance}: bank {bank} is not a DALI4sw input bank")
    current = bytes(0xFF if b is None else b for b in raw)
    target_bytes = encode(config, base=current)
    ranges = [(7, 8), (10, 24), (32, COMMANDS + 4 * MAX_COMMANDS), (160, min(len(current), 166))]
    if config.led_follows is not None and len(current) > LED_CONTROL:
        ranges.append((LED_CONTROL, LED_CONTROL + 1))
    slices = banks.diff_slices(current, target_bytes, ranges)
    await banks.write_slices(bus, banks.DEVICE, address, bank, slices)
    expected = decode(target_bytes, config.instance)
    back = await read_input(bus, address, config.instance)
    if back is None or back.events != expected.events or back.lighting_based != expected.lighting_based:
        raise Dali4swError(f"cA{address} IN{config.instance}: bank {bank} did not read back as written")
    return back


def _read(address: int, bank: int, offset: int, count: int):
    """Sequence: `count` bytes of a memory bank from `offset`; None where nothing answered."""
    yield dev.DTR1(bank)
    yield dev.DTR0(offset)
    out = []
    for _ in range(count):
        r = yield dev.ReadMemoryLocation(DeviceShort(address))  # DTR0 counts up after each read
        out.append(None if r.raw_value is None else r.raw_value.as_integer)
    return out


async def read_input(bus, address: int, instance: int) -> InputConfig | None:
    """Read and decode one input; None if the device has no DALI4sw bank for it."""
    bank = FIRST_BANK + instance
    data = bytearray(b"\xff" * BANK_SIZE)

    async def fetch(offset: int, count: int) -> None:
        for start in range(offset, offset + count, CHUNK):
            n = min(CHUNK, offset + count - start)
            values = await bus.send(_read(address, bank, start, n))
            if None in values:
                raise _NoBank
            data[start:start + n] = bytes(values)

    try:
        await fetch(0, COMMANDS)
        last = data[0]
        if not LAST_LOCATION <= last <= LAST_LOCATION_MAX:
            return None
        starts = {b for b in data[EVENT_TABLE:EVENT_TABLE + len(EVENTS)] if b != 0xFF}
        if any(s >= MAX_COMMANDS for s in starts):
            return None
        # Read slot by slot (two per sequence) until every event's list has ended; skip the
        # leftover slots between lists.
        read: set[int] = set()
        open_list, slot = False, min(starts, default=MAX_COMMANDS)
        while slot < MAX_COMMANDS and (open_list or starts):
            if slot not in read:
                n = 2 if slot + 1 < MAX_COMMANDS else 1
                await fetch(COMMANDS + 4 * slot, 4 * n)
                read.update(range(slot, slot + n))
            if slot in starts:
                starts.discard(slot)
                open_list = True
            if open_list and data[COMMANDS + 4 * slot] & 0x80:
                open_list = False
            slot = slot + 1 if open_list or not starts else min(starts)
    except _NoBank:
        return None
    # Lighting based slots 3-8 and, on newer firmware, the LED setting; left unset if they do
    # not answer.
    tail = COMMANDS + 4 * MAX_COMMANDS
    try:
        await fetch(tail, min(last, BANK_SIZE - 1) - tail + 1)
    except _NoBank:
        pass
    try:
        return decode(bytes(data[:min(last, BANK_SIZE - 1) + 1]), instance)
    except ValueError:
        return None


class _NoBank(Exception):
    pass


async def query_event_scheme(bus, address: int, instance: int) -> int | None:
    r = await bus.send(dev.QueryEventScheme(DeviceShort(address), InstanceNumber(instance)))
    return None if r.raw_value is None else r.raw_value.as_integer


async def query_event_filter(bus, address: int, instance: int) -> int | None:
    r = await bus.send(dev.QueryEventFilterZeroToSeven(DeviceShort(address), InstanceNumber(instance)))
    return None if r.raw_value is None else r.raw_value.as_integer


def set_event_filter(address: int, instance: int, value: int, scheme: int | None = None):
    """Sequence: write an instance's event filter (and, if given, first its event scheme), then
    read the filter back (returns the new value)."""
    if scheme is not None:
        yield dev.DTR0(scheme)
        yield dev.SetEventScheme(DeviceShort(address), InstanceNumber(instance))
    yield dev.DTR0(value & 0xFF)
    yield dev.DTR1(value >> 8 & 0xFF)
    yield dev.DTR2(value >> 16 & 0xFF)
    yield dev.SetEventFilter(DeviceShort(address), InstanceNumber(instance))
    r = yield dev.QueryEventFilterZeroToSeven(DeviceShort(address), InstanceNumber(instance))
    return None if r.raw_value is None else r.raw_value.as_integer
