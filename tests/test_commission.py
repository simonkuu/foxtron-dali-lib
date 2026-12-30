import pytest
from helpers import on_bus, run

from foxdali import commission
from foxdali.commission import DEVICE, GEAR, AddressError
from foxdali.fake import FakeBus


def test_new_gear_get_the_free_addresses_lowest_random_first():
    fake = FakeBus({0: 254, 2: 0}, gear={0: {"groups": [1]}, 2: {}},
                   new_gear=[{"device_type": 6}, {"device_type": 8}, {"device_type": 7}])
    fake.randoms = [0x800000, 0x000123, 0xFFFFFE]

    async def go():
        async with on_bus(fake) as bus:
            return await commission.commission(bus, GEAR)
    found = run(go())
    assert [(f.random, f.address, f.verified) for f in found] == \
        [(0x000123, 1, True), (0x800000, 3, True), (0xFFFFFE, 4, True)]
    assert fake.gear[1]["device_type"] == 8 and fake.gear[3]["device_type"] == 6
    assert fake.gear[0]["groups"] == [1]  # configured gear untouched
    assert all(not u.initialised for u in fake.new_units)  # TERMINATE at the end


def test_addresses_given_and_running_out():
    fake = FakeBus({}, new_gear=[{}, {}, {}])

    async def go():
        async with on_bus(fake) as bus:
            return await commission.commission(bus, GEAR, addresses=[40, 41])
    found = run(go())
    assert [f.address for f in found] == [40, 41, None]
    assert sorted(fake.gear) == [40, 41]
    assert sum(u.short is None for u in fake.new_units) == 1


def test_nothing_new_finds_nothing():
    fake = FakeBus({5: 0})

    async def go():
        async with on_bus(fake) as bus:
            return await commission.commission(bus, GEAR)
    assert run(go()) == []


def test_equal_random_addresses_share_a_short_address():
    """The documented limit: COMPARE cannot tell two units with one random address apart."""
    fake = FakeBus({}, new_gear=[{}, {}])
    fake.randoms = [0x123456, 0x123456]

    async def go():
        async with on_bus(fake) as bus:
            return await commission.commission(bus, GEAR)
    found = run(go())
    assert [f.address for f in found] == [0]
    assert [u.short for u in fake.new_units] == [0, 0]


def test_control_devices_in_quiescent_mode():
    fake = FakeBus({}, devices={0: [1]}, new_devices=[[1, 1, 1, 1], [3]])
    seen = []

    async def go():
        async with on_bus(fake) as bus:
            return await commission.commission(bus, DEVICE, progress=lambda f: seen.append(fake.quiescent))
    found = run(go())
    assert [f.address for f in found] == [1, 2] and all(f.verified for f in found)
    assert seen == [True, True] and not fake.quiescent
    assert {a: t for a, t in fake.devices.items()} == {0: [1], 1: [1, 1, 1, 1], 2: [3]}


def test_move_checks_both_ends():
    fake = FakeBus({3: 120, 7: 0}, gear={3: {"groups": [2], "scenes": {1: 50}}})

    async def go():
        async with on_bus(fake) as bus:
            with pytest.raises(AddressError, match="already in use"):
                await commission.move_address(bus, GEAR, 3, 7)
            with pytest.raises(AddressError, match="nothing answers"):
                await commission.move_address(bus, GEAR, 9, 10)
            await commission.move_address(bus, GEAR, 3, 12)
    run(go())
    assert sorted(fake.gear) == [7, 12]
    assert fake.gear[12] == {"groups": [2], "scenes": {1: 50}, "banks": {}} and fake.levels[12] == 120


def test_move_device():
    fake = FakeBus({}, devices={4: [1, 1]}, banks={4: {2: b"\x2c"}})

    async def go():
        async with on_bus(fake) as bus:
            await commission.move_address(bus, DEVICE, 4, 20)
    run(go())
    assert fake.devices == {20: [1, 1]} and 20 in fake.banks


def test_clear_then_commission_brings_the_unit_back():
    """The live test planned on a spare relay: clear, commission, move back."""
    fake = FakeBus({0: 0, 29: 0}, gear={29: {"device_type": 7, "groups": [], "scenes": {}}})

    async def go():
        async with on_bus(fake) as bus:
            await commission.clear_address(bus, GEAR, 29)
            assert 29 not in fake.gear
            found = await commission.commission(bus, GEAR)
            assert [f.address for f in found] == [1]
            await commission.move_address(bus, GEAR, 1, 29)
    run(go())
    assert sorted(fake.gear) == [0, 29] and fake.gear[29]["device_type"] == 7
