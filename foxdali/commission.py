"""Short addresses: give unaddressed units one (commissioning), move a unit to another address.

Commissioning is the standard random-address search (IEC 62386-102 §9.14 for control gear,
-103 §9.14 for control devices): INITIALISE the units without a short address, RANDOMISE, then
find the lowest random address with COMPARE in a binary search, PROGRAM SHORT ADDRESS, VERIFY,
WITHDRAW, repeat. Only unaddressed units take part, so a configured installation is not touched
(D29). Each found unit is one locked sequence (about 25 COMPAREs), so other gateway clients and
Home Assistant's own commands get the bus between units; the units stay initialised for 15
minutes, and other traffic does not end that.

Several units answering COMPARE at once send the same YES, so two units that drew the same 24-bit
random address get the same short address, and queries cannot tell them apart afterwards (they
answer alike). With 64 new units the chance is about 1 in 8000 per run. Identify shows it: two
lights blink. Clearing that address and commissioning again separates them.

Control devices are put in quiescent mode while they are searched, so they send no events in
between. Their search uses 24-bit frames, which some firmware misreads (D19), so it is a separate
call.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from types import SimpleNamespace

from dali.address import DeviceBroadcast, DeviceShort, GearShort
from dali.device import general as dev
from dali.gear import general as gear
from dali.sequences import sleep as seq_sleep

from .bus import NoReply

GEAR, DEVICE = "gear", "device"
TOP = 0xFFFFFF


class AddressError(Exception):
    """A short address change was refused or did not verify."""


@dataclass
class Found:
    random: int  # the unit's 24-bit random address
    address: int | None  # short address given; None if none was free
    verified: bool = False


def _search(kind: str) -> SimpleNamespace:
    if kind == GEAR:
        return SimpleNamespace(
            initialise=lambda: gear.Initialise(broadcast=False),  # units without a short address
            randomise=gear.Randomise, compare=gear.Compare, withdraw=gear.Withdraw,
            terminate=gear.Terminate, hml=(gear.SetSearchAddrH, gear.SetSearchAddrM, gear.SetSearchAddrL),
            program=gear.ProgramShortAddress, verify=gear.VerifyShortAddress)
    if kind == DEVICE:
        return SimpleNamespace(
            initialise=lambda: dev.Initialise(0x7F),  # 0x7F: devices without a short address
            randomise=dev.Randomise, compare=dev.Compare, withdraw=dev.Withdraw,
            terminate=dev.Terminate, hml=(dev.SearchAddrH, dev.SearchAddrM, dev.SearchAddrL),
            program=dev.ProgramShortAddress, verify=dev.VerifyShortAddress)
    raise ValueError(f"kind must be {GEAR!r} or {DEVICE!r}")


def _name(kind: str, address: int) -> str:
    return f"A{address}" if kind == GEAR else f"cA{address}"


async def present(bus, kind: str, address: int) -> bool:
    """True if a unit answers at the short address. A frame the converter does not acknowledge
    is sent again: taking a busy address for a free one would give two units one address."""
    cmd = gear.QueryControlGearPresent(GearShort(address)) if kind == GEAR else \
        dev.QueryNumberOfInstances(DeviceShort(address))
    for attempt in range(3):
        try:
            r = await bus.send(cmd)
            return r.raw_value is not None
        except NoReply:
            if attempt == 2:
                raise
    return False


async def free_addresses(bus, kind: str) -> list[int]:
    return [a for a in range(64) if not await present(bus, kind, a)]


def _start(kind: str):
    s = _search(kind)
    yield s.terminate()  # leave any search somebody else left open
    yield s.initialise()
    yield s.randomise()
    yield seq_sleep(0.1)  # a new random address takes up to 100 ms


def _any_unaddressed(kind: str):
    s = _search(kind)
    yield from _start(kind)
    for cmd in s.hml:
        yield cmd(0xFF)
    r = yield s.compare()
    yield s.terminate()
    return r.raw_value is not None


async def unaddressed(bus, kind: str) -> bool:
    """True if any unit of `kind` on the bus has no short address (one COMPARE at the top of
    the random range; nothing is programmed)."""
    return await bus.send(_any_unaddressed(kind))


def _find_lowest(kind: str):
    """Sequence: the lowest random address among the units still in the search, or None."""
    s = _search(kind)
    sent: list[int | None] = [None, None, None]

    def compare(value: int):
        for i, cmd in enumerate(s.hml):
            byte = value >> (16 - 8 * i) & 0xFF
            if sent[i] != byte:
                yield cmd(byte)
                sent[i] = byte
        r = yield s.compare()
        return r.raw_value is not None  # any answer, a collision included, means yes

    if not (yield from compare(TOP)):
        return None
    low, high = 0, TOP
    while low < high:
        mid = (low + high) // 2
        if (yield from compare(mid)):
            high = mid
        else:
            low = mid + 1
    yield from compare(low)  # leave the search address on the unit found
    return low


def _program(kind: str, address: int | None):
    """Sequence: give the selected unit `address` (if any), verify it, withdraw it."""
    s = _search(kind)
    ok = False
    if address is not None:
        yield s.program(address)
        r = yield s.verify(address)
        ok = r.raw_value is not None
    yield s.withdraw()
    return ok


async def commission(bus, kind: str, *, addresses: list[int] | None = None,
                     progress: Callable[[Found], None] | None = None) -> list[Found]:
    """Give every unaddressed unit of `kind` the next free address (lowest first, or from
    `addresses`). Returns what was found; a unit found when no address was left has address
    None and stays unaddressed."""
    free = list(addresses) if addresses is not None else await free_addresses(bus, kind)
    s = _search(kind)
    found: list[Found] = []
    if kind == DEVICE:
        await bus.send(dev.StartQuiescentMode(DeviceBroadcast()))
    try:
        await bus.send(_start(kind))
        while True:
            random = await bus.send(_find_lowest(kind))
            if random is None:
                break
            address = free.pop(0) if free else None
            f = Found(random, address)
            f.verified = await bus.send(_program(kind, address))
            found.append(f)
            if progress:
                progress(f)
    finally:
        try:
            await bus.send(s.terminate())
            if kind == DEVICE:
                await bus.send(dev.StopQuiescentMode(DeviceBroadcast()))
        except Exception:  # best effort; the units leave the search by themselves after 15 min
            pass
    return found


def _set_short(kind: str, old: int, value: int):
    if kind == GEAR:
        yield gear.DTR0(value)
        yield gear.SetShortAddress(GearShort(old))
    else:
        yield dev.DTR0(value)
        yield dev.SetShortAddress(DeviceShort(old))


async def move_address(bus, kind: str, old: int, new: int) -> None:
    """Move one unit from `old` to `new` (both 0-63). Refused if nothing answers at `old` or
    `new` is taken; verified afterwards."""
    if old == new or not (0 <= old < 64 and 0 <= new < 64):
        raise AddressError("pick two different addresses in 0-63")
    if not await present(bus, kind, old):
        raise AddressError(f"nothing answers at {_name(kind, old)}")
    if await present(bus, kind, new):
        raise AddressError(f"{_name(kind, new)} is already in use")
    await bus.send(_set_short(kind, old, new << 1 | 1 if kind == GEAR else new))
    if not await present(bus, kind, new) or await present(bus, kind, old):
        raise AddressError(f"move {_name(kind, old)} -> {_name(kind, new)} did not verify; scan the bus")


async def clear_address(bus, kind: str, address: int) -> None:
    """Delete one unit's short address, so it takes part in the next commissioning."""
    if not await present(bus, kind, address):
        raise AddressError(f"nothing answers at {_name(kind, address)}")
    await bus.send(_set_short(kind, address, 0xFF))
    if await present(bus, kind, address):
        raise AddressError(f"{_name(kind, address)} still answers")
