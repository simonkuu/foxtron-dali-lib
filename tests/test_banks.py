import pytest
from helpers import bank0, locked, on_bus, run

from foxdali import banks
from foxdali.banks import DEVICE, GEAR, BankWriteError
from foxdali.fake import FakeBus

BANK3 = locked(bytes([20, 0, 0, 1, 30, 50]) + bytes(15))


def test_read_whole_bank_and_firmware():
    fake = FakeBus({}, devices={8: [1]}, banks={8: {0: bank0((4, 7)), 3: BANK3}})

    async def go():
        async with on_bus(fake) as bus:
            return (await banks.read_bank(bus, DEVICE, 8, 3), await banks.read_bank(bus, DEVICE, 8, 9),
                    await banks.firmware(bus, DEVICE, 8))
    data, missing, fw = run(go())
    assert bytes(data) == BANK3 and missing == [] and fw == "4.7"


def test_write_unlocks_writes_and_locks_again():
    fake = FakeBus({5: 0}, gear={5: {"banks": {3: BANK3}}})

    async def go():
        async with on_bus(fake) as bus:
            await banks.write_bank(bus, GEAR, 5, 3, 3, bytes([0, 45, 60, 7, 8, 9]))
    run(go())
    b = fake.gear[5]["banks"][3]
    assert b[2] == 0xFF and bytes(b[3:9]) == bytes([0, 45, 60, 7, 8, 9])


def test_lost_writes_are_written_again():
    """An event between ENABLE WRITE MEMORY and the writes makes the unit ignore them."""
    fake = FakeBus({}, devices={8: [1]}, banks={8: {4: locked(bytes(40))}})
    fake.write_glitches = 3  # the unlock once, then two data chunks

    async def go():
        async with on_bus(fake) as bus:
            await banks.write_bank(bus, DEVICE, 8, 4, 10, bytes(range(1, 13)))
    run(go())
    b = fake.banks[8][4]
    assert bytes(b[10:22]) == bytes(range(1, 13)) and b[2] == 0xFF


def test_gives_up_and_says_so():
    fake = FakeBus({5: 0}, gear={5: {"banks": {3: BANK3}}})
    fake.write_glitches = 1000

    async def go():
        async with on_bus(fake) as bus:
            await banks.write_bank(bus, GEAR, 5, 3, 4, bytes([9]))
    with pytest.raises(BankWriteError, match="could not be unlocked"):
        run(go())


def test_writes_a_bank_whose_lock_byte_cannot_be_changed():
    """A DALIrel4's bank 3: the lock byte stays 0xFF and the bank takes writes anyway."""
    fake = FakeBus({5: 0}, gear={5: {"banks": {3: BANK3}}})
    fake.lockless.add(("gear", 5, 3))

    async def go():
        async with on_bus(fake) as bus:
            await banks.write_bank(bus, GEAR, 5, 3, 4, bytes([9, 7]))
    run(go())
    b = fake.gear[5]["banks"][3]
    assert b[4:6] == bytes([9, 7]) and b[2] == 0xFF


def test_refuses_bank_0_and_missing_banks():
    fake = FakeBus({5: 0}, gear={5: {"banks": {0: bank0()}}})

    async def go():
        async with on_bus(fake) as bus:
            with pytest.raises(ValueError):
                await banks.write_bank(bus, GEAR, 5, 0, 3, b"\0")
            with pytest.raises(BankWriteError, match="does not answer"):
                await banks.write_bank(bus, GEAR, 5, 3, 4, b"\0")
    run(go())


def test_write_slices_and_diff_slices():
    old = bytes([0, 1, 2, 3, 4, 5, 6, 7, 8, 9])
    new = bytes([0, 1, 99, 99, 4, 5, 6, 88, 8, 77])
    assert banks.diff_slices(old, new, [(1, 5), (7, 10)]) == [(2, bytes([99, 99])), (7, bytes([88])), (9, bytes([77]))]
    fake = FakeBus({}, devices={8: [1]}, banks={8: {4: locked(bytes(30))}})

    async def go():
        async with on_bus(fake) as bus:
            await banks.write_slices(bus, DEVICE, 8, 4, [(7, b"\xAA"), (12, b"\x01\x02\x03")])
    run(go())
    b = fake.banks[8][4]
    assert b[2] == 0xFF and b[7] == 0xAA and bytes(b[12:15]) == b"\x01\x02\x03" and b[3:7] == bytes(4)
