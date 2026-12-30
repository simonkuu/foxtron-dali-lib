"""Groups and scenes of control gear, written into the gear (IEC 62386-102 §9.12, §9.13), so
they work without Home Assistant. Every change is read back."""
from __future__ import annotations

from collections.abc import Iterable

from dali.address import GearShort
from dali.exceptions import DALISequenceError
from dali.gear import colour, general as gear
from dali.sequences import QueryGroups, SetGroups

MASK = 255  # scene level of a gear that is not in the scene
RGBWAF = (9, 10, 11, 12, 13, 14)  # QueryColourValue selectors of the actual RGBWAF dim levels
TC = 2  # QueryColourValue selector of the actual colour temperature (mirek, MSB; DTR0 then holds the LSB)


class GearConfigError(Exception):
    """A group or scene change did not read back."""


async def groups(bus, address: int) -> set[int]:
    try:
        return set(await bus.send(QueryGroups(GearShort(address))))
    except DALISequenceError as e:
        raise GearConfigError(f"A{address}: groups do not answer ({e})") from None


async def set_groups(bus, address: int, wanted: Iterable[int]) -> None:
    """Make the gear a member of exactly the groups in `wanted` (0-15)."""
    wanted = set(wanted)
    if any(not 0 <= g < 16 for g in wanted):
        raise ValueError("groups are 0-15")
    try:
        await bus.send(SetGroups(GearShort(address), wanted))
    except DALISequenceError as e:
        raise GearConfigError(f"A{address}: {e}") from None
    got = await groups(bus, address)
    if got != wanted:
        raise GearConfigError(f"A{address}: groups read back as {sorted(got)}, not {sorted(wanted)}")


async def scene_level(bus, address: int, scene: int) -> int | None:
    r = await bus.send(gear.QuerySceneLevel(GearShort(address), scene))
    return None if r.raw_value is None else r.raw_value.as_integer


def _colour_values(a: GearShort, selectors):
    out = []
    for sel in selectors:
        yield gear.DTR0(sel)
        r = yield colour.QueryColourValue(a)
        out.append(None if r.raw_value is None else r.raw_value.as_integer)
    return out


def _colour_temperature(a: GearShort):
    yield gear.DTR0(TC)
    r = yield colour.QueryColourValue(a)
    if r.raw_value is None:
        return None
    lsb = yield gear.QueryContentDTR0(a)
    return None if lsb.raw_value is None else r.raw_value.as_integer << 8 | lsb.raw_value.as_integer


async def colour_commands(bus, address: int, colour_features: int | None) -> list:
    """DT8 temporary-colour commands that set the gear's actual colour again (RGBWAF dim levels,
    or the colour temperature), for `store_scene(before=...)`; [] for gear without colour.
    `colour_features`: QUERY COLOUR TYPE FEATURES, as the scan keeps it."""
    if not colour_features:
        return []
    a = GearShort(address)
    channels = colour_features >> 5 & 0b111
    if channels >= 3:
        values = await bus.send(_colour_values(a, RGBWAF[:channels]))
        if None in values:
            raise GearConfigError(f"A{address}: colour does not answer")
        waf = (values[3:] + [MASK] * 3)[:3]
        cmds = [gear.DTR0(values[0]), gear.DTR1(values[1]), gear.DTR2(values[2]), colour.SetTemporaryRGBDimLevel(a)]
        if channels > 3:
            cmds += [gear.DTR0(waf[0]), gear.DTR1(waf[1]), gear.DTR2(waf[2]), colour.SetTemporaryWAFDimLevel(a)]
        return cmds
    if colour_features & 0b10:
        mirek = await bus.send(_colour_temperature(a))
        if mirek is None:
            raise GearConfigError(f"A{address}: colour temperature does not answer")
        return [gear.DTR0(mirek & 0xFF), gear.DTR1(mirek >> 8), colour.SetTemporaryColourTemperature(a)]
    return []


async def store_current(bus, address: int, scene: int, colour_features: int | None = None) -> int:
    """Store the gear's actual level (and colour, for DT8) as its level in `scene`; returns the
    level. The colour is sent as temporary colour right before SET SCENE, which stores it with
    the level (IEC 62386-209), rather than relying on what a unit stores without one."""
    r = await bus.send(gear.QueryActualLevel(GearShort(address)))
    level = None if r.raw_value is None else r.raw_value.as_integer
    if level is None or level > 254:
        raise GearConfigError(f"A{address}: no level to store (answer {level})")
    before = await colour_commands(bus, address, colour_features)
    await store_scene(bus, address, scene, level, before=before or None)
    return level


def _store(address: int, scene: int, level: int, before: Iterable | None):
    if before is not None:
        yield from before
    yield gear.DTR0(level)
    yield gear.SetScene(GearShort(address), scene)


async def store_scene(bus, address: int, scene: int, level: int, *, before: Iterable | None = None) -> None:
    """Store `level` (0-254) as the gear's level in `scene` (0-15). `before`: commands sent first
    in the same locked sequence, such as DT8 temporary colour commands (`colour_commands`), which
    SET SCENE stores with the level (IEC 62386-209)."""
    if not 0 <= scene < 16 or not 0 <= level <= 254:
        raise ValueError("scene is 0-15, level 0-254")
    await bus.send(_store(address, scene, level, before))
    got = await scene_level(bus, address, scene)
    if got != level:
        raise GearConfigError(f"A{address}: scene {scene} reads back as {got}, not {level}")


async def remove_from_scene(bus, address: int, scene: int) -> None:
    if not 0 <= scene < 16:
        raise ValueError("scene is 0-15")
    await bus.send(gear.RemoveFromScene(GearShort(address), scene))
    got = await scene_level(bus, address, scene)
    if got != MASK:
        raise GearConfigError(f"A{address}: still in scene {scene} (level {got})")
