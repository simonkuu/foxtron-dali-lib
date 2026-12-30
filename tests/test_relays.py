import pytest
from helpers import bank0, bank2, locked, on_bus, run

from foxdali import commission, relays, support
from foxdali.fake import FakeBus
from foxdali.support import RELAY_BANK3, RELAY_MODE, can_write

BANK3 = locked(bytes([5, 0, 0, 1, 255, 255]))  # 6 bytes, docs/devices.md


def relay(firmware=(4, 9), unit=(b"DALIrel4", 7), position=None):
    bank3 = BANK3 if position is None else bytes([5, 0, 0xFF, position, 255, 255])
    return {"device_type": 7, "banks": {0: bank0(firmware), 2: bank2(*unit), 3: bank3}}


def pair_bus(**kw) -> FakeBus:
    """A DALIrel4 at 4.10 whose third and fourth relays are A4 and A5, as on the unit tested live."""
    fake = FakeBus({4: 0, 5: 0}, gear={4: relay((4, 10), position=2), 5: relay((4, 10), position=3)}, **kw)
    fake.relay_pairs[4] = 5
    fake.lockless |= {("gear", 4, 3), ("gear", 5, 3)}
    return fake


@pytest.fixture
def mode_verified(monkeypatch):
    monkeypatch.setitem(support.VERIFIED, RELAY_MODE, {"DALIrel4": ((4, 0), (4, 10))})


def test_mode_write_is_refused_until_verified():
    fake = FakeBus({29: 0}, gear={29: relay(firmware=(4, 8))})

    async def go():
        async with on_bus(fake) as bus:
            with pytest.raises(relays.RelayError, match="not verified"):
                await relays.set_mode(bus, 29, relays.BLINDS)
    run(go())
    assert "mode" not in fake.gear[29]


def test_mode_run_time_and_safe_delay(mode_verified):
    fake = FakeBus({29: 0}, gear={29: relay(position=None)})
    fake.gear[29]["banks"][3][3] = 0  # the pair's first relay

    async def go():
        async with on_bus(fake) as bus:
            before = await relays.read_relay(bus, 29)
            await relays.set_mode(bus, 29, relays.BLINDS)
            await relays.check(bus, 29)
            await relays.set_run_time(bus, 29, 45, checked=True)
            await relays.set_safe_delay(bus, 29, 500, checked=True)
            return before, await relays.read_relay(bus, 29)
    before, after = run(go())
    assert before == relays.RelaySettings(relays.STANDARD, 0, None, None)
    assert after == relays.RelaySettings(relays.BLINDS, 0, 45, 500)
    assert fake.gear[29]["banks"][3][2] == 0xFF  # locked again


def test_bank_fields_only_on_verified_firmware(mode_verified):
    fake = FakeBus({29: 0, 30: 0}, gear={29: relay(firmware=(2, 0)), 30: relay(unit=(b"DALIpwm15", 29))})

    async def go():
        async with on_bus(fake) as bus:
            with pytest.raises(relays.RelayError, match="DALIrel4 firmware 2.0 is not verified"):
                await relays.set_run_time(bus, 29, 45)
            with pytest.raises(relays.RelayError, match="DALIpwm15"):
                await relays.set_safe_delay(bus, 30, 500)
            with pytest.raises(relays.RelayError, match="DALIpwm15"):
                await relays.set_mode(bus, 30, relays.BLINDS)
    run(go())
    assert fake.gear[29]["banks"][3] == bytearray(BANK3) and "mode" not in fake.gear[30]


def test_support_table():
    assert can_write(RELAY_BANK3, "DALIrel4", "4.10")
    assert not can_write(RELAY_BANK3, "DALIrel4", "2.0")
    assert not can_write(RELAY_BANK3, "DALIrel4", None)
    assert not can_write(RELAY_BANK3, None, "4.9")
    assert not can_write("other", "DALIrel4", "4.9")


def test_blinds_silences_the_second_relay_and_standard_brings_it_back():
    fake = pair_bus()

    async def go():
        async with on_bus(fake) as bus:
            await relays.set_mode(bus, 4, relays.BLINDS, partner=5)
            await relays.set_run_time(bus, 4, 30)
            silent = await commission.present(bus, commission.GEAR, 5)
            await relays.set_run_time(bus, 4, None)
            fake.levels[4] = 254  # the blind went up last
            await relays.set_mode(bus, 4, relays.STANDARD, partner=5)
            return silent, await relays.read_relay(bus, 4), await relays.read_relay(bus, 5)
    silent, first, second = run(go())
    assert not silent
    assert first == relays.RelaySettings(relays.STANDARD, 2, None, None)
    assert second == relays.RelaySettings(relays.STANDARD, 3, None, None)
    assert not [u for u in fake.new_units if u.short is None]
    assert fake.levels[4] == fake.levels[5] == 0  # not both directions at once


def test_mode_only_on_the_pairs_first_relay():
    fake = pair_bus()

    async def go():
        async with on_bus(fake) as bus:
            with pytest.raises(relays.RelayError, match="second relay of its pair"):
                await relays.set_mode(bus, 5, relays.BLINDS)
    run(go())
    assert "mode" not in fake.gear[5]


def test_standard_refused_while_other_gear_is_unaddressed():
    fake = pair_bus(new_gear=[{"device_type": 6}])

    async def go():
        async with on_bus(fake) as bus:
            await relays.set_mode(bus, 4, relays.BLINDS, partner=5)
            with pytest.raises(relays.RelayError, match="without a short address"):
                await relays.set_mode(bus, 4, relays.STANDARD, partner=5)
            return await relays.operating_mode(bus, 4)
    assert run(go()) == relays.BLINDS


def test_standard_refused_when_the_partner_address_is_taken():
    fake = pair_bus()

    async def go():
        async with on_bus(fake) as bus:
            await relays.set_mode(bus, 4, relays.BLINDS, partner=5)
            fake.levels[5], fake.gear[5] = 0, {"device_type": 6, "banks": {}}  # someone else got A5
            with pytest.raises(relays.RelayError, match="A5 is taken"):
                await relays.set_mode(bus, 4, relays.STANDARD, partner=5)
    run(go())


def test_standard_accepts_a_second_relay_that_kept_its_address():
    fake = pair_bus()

    async def go():
        async with on_bus(fake) as bus:
            fake.relay_keeps_address = True
            await relays.set_mode(bus, 4, relays.BLINDS, partner=5)
            await relays.set_mode(bus, 4, relays.STANDARD, partner=5)
            return await relays.read_relay(bus, 5)
    assert run(go()).position == 3
    assert fake.levels[5] == 0
