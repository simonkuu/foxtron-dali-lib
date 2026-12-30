import pytest
from dali.address import GearShort
from dali.gear import colour, general as gear
from helpers import on_bus, run

from foxdali import gearconfig
from foxdali.fake import FakeBus


def test_groups_written_and_read_back():
    fake = FakeBus({3: 0, 4: 0}, gear={3: {"groups": [0, 5, 6]}, 4: {"groups": [1]}})

    async def go():
        async with on_bus(fake) as bus:
            await gearconfig.set_groups(bus, 3, {0, 8, 15})
            with pytest.raises(ValueError):
                await gearconfig.set_groups(bus, 3, {16})
            return await gearconfig.groups(bus, 3)
    assert run(go()) == {0, 8, 15}
    assert fake.gear[3]["groups"] == [0, 8, 15] and fake.gear[4]["groups"] == [1]


def test_scene_store_with_commands_first_and_remove():
    fake = FakeBus({11: 0}, gear={11: {"device_type": 8, "scenes": {0: 254}}})

    def colour_first():
        yield gear.DTR0(10)  # stands in for the temporary colour commands
        yield colour.Activate(GearShort(11))

    async def go():
        async with on_bus(fake) as bus:
            await gearconfig.store_scene(bus, 11, 15, 120, before=colour_first())
            await gearconfig.remove_from_scene(bus, 11, 0)
            return await gearconfig.scene_level(bus, 11, 15), await gearconfig.scene_level(bus, 11, 0)
    assert run(go()) == (120, 255)
    assert fake.gear[11]["scenes"] == {15: 120}


def test_store_current_state_with_colour():
    features = 4 << 5  # four RGBWAF channels: RGBW
    fake = FakeBus({11: 180, 12: 90}, gear={11: {"device_type": 8, "colour_features": features,
                                                 "colour": {9: 254, 10: 20, 11: 0, 12: 100}}, 12: {}})

    async def go():
        async with on_bus(fake) as bus:
            return (await gearconfig.store_current(bus, 11, 3, features),
                    await gearconfig.store_current(bus, 12, 3))
    assert run(go()) == (180, 90)
    assert fake.gear[11]["scenes"] == {3: 180} and fake.gear[12]["scenes"] == {3: 90}
    assert fake.gear[11]["scene_colours"] == {3: {9: 254, 10: 20, 11: 0, 12: 100, 13: 255, 14: 255}}
    assert "scene_colours" not in fake.gear[12]
