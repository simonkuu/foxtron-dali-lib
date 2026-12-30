"""Memory banks of control gear (IEC 62386-102 §9.10) and control devices (IEC 62386-103 §9.7).

Reading sets DTR1 = bank and DTR0 = offset, then repeats READ MEMORY LOCATION; the unit counts
DTR0 up after each read. DTR is a scratch register, so a read changes no settings.

Writing: banks from 1 up are locked unless their lock byte (location 2) is 0x55, so `write_bank`
unlocks the bank, writes and puts the lock byte back, as DALIconfig's memory bank tool does.
ENABLE WRITE MEMORY ends with any other frame on the bus, event messages from input devices
included, and a gateway lock cannot hold those back; the unit then ignores the rest silently.
So bytes go out in chunks of `CHUNK`, each enabled again, and whatever does not read back right
is written again, up to `ROUNDS` times (found by DALImac2 on a DALI4sw, 2026-11-06).
"""
from __future__ import annotations

from dali.address import DeviceShort, GearShort
from dali.device import general as dev
from dali.gear import general as gear

from .bus import NoReply

GEAR, DEVICE = "gear", "device"
LOCK = 2  # location of the lock byte in banks 1 and up
UNLOCKED = 0x55
CHUNK = 4  # bytes per ENABLE WRITE MEMORY
ROUNDS = 5
READ_CHUNK = 8  # bytes per read sequence, so other gateway clients get the bus in between


class BankWriteError(Exception):
    """Some bytes did not read back as written."""


def _cmds(kind: str, address: int):
    if kind == GEAR:
        return gear, GearShort(address)
    if kind == DEVICE:
        return dev, DeviceShort(address)
    raise ValueError(f"kind must be {GEAR!r} or {DEVICE!r}")


def read(kind: str, address: int, bank: int, offset: int, count: int):
    """Sequence: `count` bytes from `offset`; None where nothing answered."""
    m, a = _cmds(kind, address)
    yield m.DTR1(bank)
    yield m.DTR0(offset)
    out = []
    for _ in range(count):
        r = yield m.ReadMemoryLocation(a)
        out.append(None if r.raw_value is None else r.raw_value.as_integer)
    return out


async def read_bank(bus, kind: str, address: int, bank: int, offset: int = 0,
                    count: int | None = None) -> list[int | None]:
    """`count` bytes from `offset`, in short sequences; with `count` None, up to the bank's last
    accessible location (location 0). An empty list if the bank does not answer. A sequence that
    the converter does not acknowledge is read again once."""
    async def chunk(start: int, n: int) -> list[int | None]:
        for attempt in range(2):
            try:
                return await bus.send(read(kind, address, bank, start, n))
            except NoReply:
                if attempt:
                    raise
        return []

    if count is None:
        last = (await chunk(0, 1))[0]
        if last is None:
            return []
        count = last + 1 - offset
    out: list[int | None] = []
    for start in range(offset, offset + count, READ_CHUNK):
        out += await chunk(start, min(READ_CHUNK, offset + count - start))
    return out


def _write_run(kind: str, address: int, bank: int, offset: int, data: bytes):
    m, a = _cmds(kind, address)
    yield m.DTR1(bank)
    yield m.DTR0(offset)
    yield m.EnableWriteMemory(a)
    for b in data:
        yield m.WriteMemoryLocation(b)  # the answering form: DALI-1 units lack the no-reply one


async def _write_checked(bus, kind: str, address: int, bank: int, offset: int, data: bytes) -> list[int]:
    """Writes and re-writes until the bytes read back; returns the indices still wrong."""
    pending = list(range(len(data)))
    for _ in range(ROUNDS):
        if not pending:
            break
        runs: list[list[int]] = []
        for i in pending:
            if runs and runs[-1][-1] == i - 1 and len(runs[-1]) < CHUNK:
                runs[-1].append(i)
            else:
                runs.append([i])
        for run in runs:
            await bus.send(_write_run(kind, address, bank, offset + run[0], bytes(data[i] for i in run)))
        back = await read_bank(bus, kind, address, bank, offset, len(data))
        pending = [i for i in range(len(data)) if i >= len(back) or back[i] != data[i]]
    return pending


async def write_bank(bus, kind: str, address: int, bank: int, offset: int, data: bytes, *,
                     unlock: bool = True) -> None:
    """Write `data` at `offset` and check it; raises BankWriteError if it does not read back.

    Some units keep the lock byte at 0xFF, refuse to change it and take writes anyway (a DALIrel4
    at firmware 4.10, bank 3, 2026-12-03), so when unlocking does not take, the write is tried as
    it is."""
    await write_slices(bus, kind, address, bank, [(offset, data)], unlock=unlock)


async def write_slices(bus, kind: str, address: int, bank: int, slices: list[tuple[int, bytes]], *,
                       unlock: bool = True) -> None:
    """Write several `(offset, data)` slices to one bank with a single unlock/lock cycle.

    Each slice is written in chunks of `CHUNK` and read back; raises BankWriteError if any byte
    does not take. Useful for banks with read-only live fields in the middle (DALI4sw timers/counters,
    DALImiw motion state)."""
    if bank == 0:
        raise ValueError("bank 0 is read-only")
    slices = [(off, data) for off, data in slices if data]
    if not slices:
        return
    relock, unlocked = None, True
    if unlock:
        lock = (await read_bank(bus, kind, address, bank, LOCK, 1) or [None])[0]
        if lock is None:
            raise BankWriteError(f"bank {bank} does not answer")
        if lock != UNLOCKED:
            if await _write_checked(bus, kind, address, bank, LOCK, bytes([UNLOCKED])):
                unlocked = False
            else:
                relock = lock
    bad: list[int] = []
    try:
        for offset, data in slices:
            failed = await _write_checked(bus, kind, address, bank, offset, data)
            bad += [offset + i for i in failed]
    finally:
        if relock is not None and await _write_checked(bus, kind, address, bank, LOCK, bytes([relock])):
            raise BankWriteError(f"bank {bank}: lock byte left at 0x55 (should be {relock:#04x})")
    if bad and not unlocked:
        raise BankWriteError(f"bank {bank} could not be unlocked")
    if bad:
        raise BankWriteError(f"bank {bank}: offsets {bad} did not take")


def diff_slices(old: bytes, new: bytes, ranges: list[tuple[int, int]]) -> list[tuple[int, bytes]]:
    """Minimal contiguous `(offset, data)` slices where `new` differs from `old`, restricted to
    `ranges` (each `(start, end)` half-open)."""
    slices: list[tuple[int, bytes]] = []
    for start, end in ranges:
        run_start: int | None = None
        for i in range(start, min(end, len(new))):
            if i >= len(old) or old[i] != new[i]:
                if run_start is None:
                    run_start = i
            elif run_start is not None:
                slices.append((run_start, new[run_start:i]))
                run_start = None
        if run_start is not None:
            slices.append((run_start, new[run_start:min(end, len(new))]))
    return slices


async def identification(bus, kind: str, address: int) -> str | None:
    """The 8-byte identification number from bank 0 (offsets 11-18; IEC 62386-102/103) as hex;
    the relays of one DALIrel4 share it. None if it does not answer."""
    v = await read_bank(bus, kind, address, 0, 11, 8)
    return None if len(v) < 8 or None in v else bytes(v).hex()


async def firmware(bus, kind: str, address: int) -> str | None:
    """Firmware version from bank 0 (offsets 9 and 10), like "4.9"; None if it does not answer."""
    v = await read_bank(bus, kind, address, 0, 9, 2)
    return None if len(v) < 2 or None in v else f"{v[0]}.{v[1]}"
