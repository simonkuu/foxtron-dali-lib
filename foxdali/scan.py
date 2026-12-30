"""Read-only bus scan: which control gear and control devices exist, and how they are set up.

Only queries are sent. Control gear (lights) uses 16-bit frames. Control devices (buttons,
sensors) use 24-bit frames, which some firmware misreads (seen as ghost turn-ons on DALIpwm15 dimmers),
so that part is opt-in (design decision D19). Each unit's memory bank 2 tells a Foxtron unit's
model (design decision D27).

The result is plain data (`BusScan.to_json()`), cached by the caller and fed to `BusMonitor`
(instance types) and the HA integration (entities).
"""
from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, field

from dali.address import DeviceShort, GearShort, InstanceNumber
from dali.device import general as dev
from dali.exceptions import DALISequenceError
from dali.gear import colour, general as gear
from dali.sequences import QueryDeviceTypes, QueryGroups

from .bus import Bus, NoReply

_LOGGER = logging.getLogger(__name__)

DT8 = 8

# Foxtron's identification bank (docs/devices.md, "Bank 2"): manufacturer at offsets 3-12,
# unit name at 13-22, unit code at 23. Codes from DALIconfig's table; 0 ("DALI device"), 204 and
# 255 (unknown) are left out, so the name field decides.
UNIT_BANK = 2
UNIT_NAMES = {
    1: "DALImiw30", 2: "DALIpir20", 3: "DALIpir", 4: "DALIlux", 5: "DALI4sw", 6: "DALIdim",
    7: "DALIrel4", 8: "DALI4in", 9: "DALI4swT", 10: "DALIvin", 11: "DALIrsw", 12: "DALIcus",
    13: "DALIcuse", 14: "DALIpir1", 15: "DALIpir2", 16: "DALIpir3", 17: "DALItime", 18: "DALImiwe",
    19: "DALI4out", 20: "DALImiw", 21: "DALItouch", 22: "DALIrel1", 23: "DALIrel2", 24: "DALIrelJ",
    25: "DALI10V2", 26: "DALI10V4", 27: "DALIrep", 28: "DALIpwm", 29: "DALIpwm15", 30: "DALI4io",
    31: "DALI8btnA", 32: "DALI8btnB",
}


@dataclass
class Gear:
    address: int
    device_types: list[int]
    groups: list[int]
    level: int | None
    min_level: int | None
    max_level: int | None
    physical_min: int | None
    fade_time: int | None
    fade_rate: int | None
    scenes: dict[int, int]  # scene -> level; scenes set to MASK (not in scene) are left out
    colour_features: int | None = None  # DT8 QueryColourTypeFeatures raw value
    unit: str | None = None  # Foxtron unit name from bank 2 ("DALIpwm15"); None for other makers

    @property
    def is_colour(self) -> bool:
        return DT8 in self.device_types


@dataclass
class Device:
    address: int
    instance_types: dict[int, int]  # instance number -> instance type (1 button, 2 absolute input, 3 occupancy, …)
    unit: str | None = None  # Foxtron unit name from bank 2 ("DALI4sw"); None for other makers
    enabled_instances: list[int] | None = None  # enabled instance numbers (QueryInstanceEnabled); None = old cache


@dataclass
class BusScan:
    bus: str
    gear: list[Gear] = field(default_factory=list)
    devices: list[Device] = field(default_factory=list)
    devices_scanned: bool = False

    def instance_types(self) -> dict[tuple[int, int], int]:
        return {(d.address, i): t for d in self.devices for i, t in d.instance_types.items()}

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=1)

    @classmethod
    def from_json(cls, text: str) -> BusScan:
        raw = json.loads(text)
        scan = cls(raw["bus"], devices_scanned=raw["devices_scanned"])
        for g in raw["gear"]:
            g["scenes"] = {int(k): v for k, v in g["scenes"].items()}
            scan.gear.append(Gear(**g))
        for d in raw["devices"]:
            scan.devices.append(Device(d["address"], {int(k): v for k, v in d["instance_types"].items()},
                                       d.get("unit"), d.get("enabled_instances")))
        return scan


def _value(response) -> int | None:
    raw = response.raw_value
    return None if raw is None or raw.error else raw.as_integer


async def _query(bus: Bus, cmd) -> int | None:
    try:
        return _value(await bus.send(cmd))
    except NoReply:
        return None


def _read_unit(address: int, *, device: bool):
    """Sequence: the Foxtron unit name from bank 2, or None. DALIconfig trusts the unit code only
    if offset 3 is "F"; we also want the whole manufacturer field, so another maker's bank 2 (or
    none at all) costs one read."""
    cmds, target = (dev, DeviceShort(address)) if device else (gear, GearShort(address))

    def read(offset: int, count: int):
        yield cmds.DTR1(UNIT_BANK)
        yield cmds.DTR0(offset)
        out = []
        for _ in range(count):
            value = _value((yield cmds.ReadMemoryLocation(target)))  # DTR0 counts up after each read
            if value is None:
                return None
            out.append(value)
        return bytes(out)

    first = yield from read(3, 1)
    if first != b"F":
        return None
    maker = yield from read(4, 6)
    if maker is None or (first + maker).lower() != b"foxtron":
        return None
    code = yield from read(23, 1)
    if code is not None and code[0] in UNIT_NAMES:
        return UNIT_NAMES[code[0]]
    name = yield from read(13, 10)  # a code newer than our table: the name field says it
    name = (name or b"").split(b"\0")[0].split(b"\xff")[0]  # zero-padded; 0xFF = never written
    return name.decode() if name and name.isascii() and name.decode().isprintable() else None


async def scan_gear(bus: Bus, address: int) -> Gear | None:
    a = GearShort(address)
    present = await bus.send(gear.QueryControlGearPresent(a))
    if not present.value:
        return None
    try:
        device_types = await bus.send(QueryDeviceTypes(a))
    except DALISequenceError:
        device_types = []
    try:
        groups = sorted(await bus.send(QueryGroups(a)))
    except DALISequenceError:
        groups = []
    fade = await bus.send(gear.QueryFadeTimeFadeRate(a))
    scenes = {}
    for s in range(16):
        level = await _query(bus, gear.QuerySceneLevel(a, s))
        if level is not None and level != 255:
            scenes[s] = level
    result = Gear(
        address=address,
        device_types=device_types,
        groups=groups,
        level=await _query(bus, gear.QueryActualLevel(a)),
        min_level=await _query(bus, gear.QueryMinLevel(a)),
        max_level=await _query(bus, gear.QueryMaxLevel(a)),
        physical_min=await _query(bus, gear.QueryPhysicalMinimum(a)),
        fade_time=fade.fade_time if fade.raw_value is not None else None,
        fade_rate=fade.fade_rate if fade.raw_value is not None else None,
        scenes=scenes,
    )
    if result.is_colour:
        result.colour_features = await _query(bus, colour.QueryColourTypeFeatures(a))
    result.unit = await bus.send(_read_unit(address, device=False))
    return result


async def scan_device(bus: Bus, address: int) -> Device | None:
    a = DeviceShort(address)
    count = await _query(bus, dev.QueryNumberOfInstances(a))
    if count is None:
        return None
    types = {}
    enabled = []
    for i in range(count):
        inst = InstanceNumber(i)
        t = await _query(bus, dev.QueryInstanceType(a, inst))
        if t is not None:
            types[i] = t
            if await _query(bus, dev.QueryInstanceEnabled(a, inst)) == 0xFF:
                enabled.append(i)
    return Device(address, types, await bus.send(_read_unit(address, device=True)), enabled)


async def scan_bus(bus: Bus, *, devices: bool = False, addresses=range(64), progress=None) -> BusScan:
    """Scan one bus. `devices=True` adds the 24-bit control-device part (opt-in, D19)."""
    result = BusScan(bus.name, devices_scanned=devices)
    for address in addresses:
        g = await scan_gear(bus, address)
        if g:
            result.gear.append(g)
        if progress:
            progress("gear", address)
    if devices:
        for address in addresses:
            d = await scan_device(bus, address)
            if d:
                result.devices.append(d)
            if progress:
                progress("device", address)
    return result
