"""Foxtron relays (DALIrel1, DALIrel2, DALIrel4, DALIrelJ): mode, blind run time, safe delay.

Layout in docs/devices.md. The mode is the operating mode (IEC 62386-102; 0x81 is in the manufacturer
range): 0 standard, 0x81 blinds; only a DALIrel4 can change it. Run time and safe delay are bank 3 offsets 4 and 5
(255 = not set). DALIrel4 firmware 2.0 kept the mode in bank 3 offset 4 instead, so the bank
fields are written only on firmware listed in `foxdali.support` (D30, `check`).

Blinds mode is per relay pair (positions 0+1 and 2+3) and set on the pair's first relay: the
second relay then stops answering. Back in standard mode the second relay returns without a short
address, so `set_mode` commissions it to the address it had (checked live, 2026-12-03). It also
returns switched on while the first relay keeps its level (DALIrel4 4.9: both at 254), which on a
wired blind powers the motor both ways, so `set_mode` switches both off around the change.
"""
from __future__ import annotations

from dataclasses import dataclass

from dali.address import GearBroadcastUnaddressed, GearShort
from dali.gear import general as gear

from . import banks, commission, support
from .scan import _read_unit

STANDARD, BLINDS = 0x00, 0x81
BANK = 3
POSITION, RUN_TIME, SAFE_DELAY = 3, 4, 5
NOT_SET = 255


class RelayError(Exception):
    """A relay setting did not read back."""


@dataclass
class RelaySettings:
    mode: int | None  # STANDARD or BLINDS
    position: int | None  # which relay of the unit, from 0
    run_time: int | None  # seconds; None if not set
    safe_delay: int | None  # milliseconds; None if not set


async def operating_mode(bus, address: int) -> int | None:
    r = await bus.send(gear.QueryOperatingMode(GearShort(address)))
    return None if r.raw_value is None else r.raw_value.as_integer


async def read_relay(bus, address: int) -> RelaySettings:
    raw = await banks.read_bank(bus, banks.GEAR, address, BANK, POSITION, 3)
    raw += [None] * (3 - len(raw))
    pos, run, delay = raw
    return RelaySettings(
        mode=await operating_mode(bus, address), position=pos,
        run_time=None if run in (None, NOT_SET) else run,
        safe_delay=None if delay in (None, NOT_SET) else delay * 10)


def _set_mode(address: int, mode: int):
    yield gear.DTR0(mode)
    yield gear.SetOperatingMode(GearShort(address))


def partner_position(position: int) -> int:
    """The other relay of the pair: positions 0+1 and 2+3."""
    return position ^ 1


async def set_mode(bus, address: int, mode: int, *, partner: int | None = None,
                   checked: bool = False) -> None:
    """Standard or blinds, on the first relay of a pair (position 0 or 2); only a DALIrel4 can
    change it (a DALIrelJ is always blinds). `partner`: the short address of the pair's second
    relay. To blinds, it goes silent. To standard, it comes back unaddressed and is commissioned
    to `partner`; refused beforehand if `partner` is taken or the bus has other unaddressed gear,
    which the search would pick up as well. Without `partner` the second relay is left unaddressed."""
    if mode not in (STANDARD, BLINDS):
        raise ValueError("mode is relays.STANDARD or relays.BLINDS")
    if not checked:
        await check(bus, address, support.RELAY_MODE)
    now = await read_relay(bus, address)
    if now.position not in (0, 2):
        raise RelayError(f"A{address} is the second relay of its pair (position {now.position}); "
                         "set the mode on the first one")
    if now.mode == mode:
        return
    if mode == STANDARD and partner is not None:
        if await commission.present(bus, commission.GEAR, partner):
            raise RelayError(f"A{partner} is taken, so the pair's second relay cannot get it back")
        if await commission.unaddressed(bus, commission.GEAR):
            raise RelayError("the bus has gear without a short address; give it one first "
                             "(New devices), so it is not mistaken for the returning relay")
    if mode == STANDARD:
        await bus.send(gear.Off(GearShort(address)))  # blinds mode: stop
    await bus.send(_set_mode(address, mode))
    if mode == STANDARD:
        await _pair_off(bus, address, partner)
    got = await operating_mode(bus, address)
    if got != mode:
        raise RelayError(f"A{address}: operating mode reads back as {got}, not {mode:#04x}")
    if mode == STANDARD and partner is not None:
        if await commission.present(bus, commission.GEAR, partner):
            return  # back with its address: firmware other than the one tested may keep it
        found = await commission.commission(bus, commission.GEAR, addresses=[partner])
        if not any(f.address == partner and f.verified for f in found):
            raise RelayError(f"A{address}: the pair's second relay did not come back as A{partner}; "
                             "look for it with New devices")


async def _pair_off(bus, address: int, partner: int | None) -> None:
    """Both relays of a pair off, sent before anything else after the change to standard. The
    broadcast reaches only the returning second relay: set_mode refused the change if the bus had
    other unaddressed gear."""
    await bus.send(gear.Off(GearShort(address)))
    if partner is not None:
        await bus.send(gear.Off(GearShort(partner)))  # firmware that keeps the address
        await bus.send(gear.Off(GearBroadcastUnaddressed()))


async def check(bus, address: int, feature: str = support.RELAY_BANK3) -> tuple[str | None, str | None]:
    """Unit name and firmware; raises RelayError unless `feature` may be written there (D30)."""
    unit = await bus.send(_read_unit(address, device=False))
    fw = await banks.firmware(bus, banks.GEAR, address)
    if not support.can_write(feature, unit, fw):
        raise RelayError(f"A{address}: {unit or 'unknown unit'} firmware {fw or '?'} "
                         "is not verified for relay settings")
    return unit, fw


async def set_run_time(bus, address: int, seconds: int | None, *, checked: bool = False) -> None:
    """Longest blind travel in seconds (1-254); None clears it. `checked`: the caller has run
    check() already."""
    if seconds is not None and not 1 <= seconds <= 254:
        raise ValueError("run time is 1-254 s")
    if not checked:
        await check(bus, address)
    await banks.write_bank(bus, banks.GEAR, address, BANK, RUN_TIME, bytes([NOT_SET if seconds is None else seconds]))


async def set_safe_delay(bus, address: int, ms: int | None, *, checked: bool = False) -> None:
    """Pause before reversing, 200-2540 ms in steps of 10; None clears it."""
    if ms is not None and not 200 <= ms <= 2540:
        raise ValueError("safe delay is 200-2540 ms")
    if not checked:
        await check(bus, address)
    await banks.write_bank(bus, banks.GEAR, address, BANK, SAFE_DELAY,
                           bytes([NOT_SET if ms is None else round(ms / 10)]))
