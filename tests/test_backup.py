import json
from datetime import datetime

from helpers import bank0, bank2, locked, on_bus, run

from foxdali import backup
from foxdali.dalitouch import Control, Screen, TouchConfig
from foxdali.fake import FakeBus, FakeTouchPanel
from foxdali.scan import scan_bus


def panel_memory(cfg: TouchConfig) -> dict[int, bytes]:
    mem: dict[int, bytearray] = {}
    for block, data in cfg.blocks(datetime(2026, 1, 2, 3, 4)):
        mem.setdefault(block.bank, bytearray(256))[block.offset:block.offset + block.length] = data
    return {b: bytes(v) for b, v in mem.items()}


def test_snapshot_of_an_invented_bus():
    cfg = TouchConfig(program_version="1.0.2.5", name="Hall", version="1.0", password="0000", theme=1,
                      screens=[Screen("Main", 3, 0x82, 15,
                                      [Control("Ceiling", 6, "G2", 1, 0, 254, (0, 0), (1, 3), 255)])])
    relay_bank3 = locked(bytes([5, 0, 0, 1, 40, 30]))
    fake = FakeBus({7: 0, 9: 200},
                   gear={7: {"device_type": 7, "groups": [3], "banks": {0: bank0((4, 9)), 2: bank2(b"DALIrel4", 7),
                                                                         3: relay_bank3}},
                         9: {"scenes": {2: 100}}},
                   devices={12: [1, 1]}, banks={12: {0: bank0((4, 7), last_bank=2), 2: bank2(b"DALI4sw", 5)}},
                   touch=[FakeTouchPanel(0, panel_memory(cfg))])
    fake.schemes[(12, 0)] = 2
    fake.filters[(12, 1)] = 0x1F
    steps = []

    async def go():
        async with on_bus(fake) as bus:
            scan = await scan_bus(bus, devices=True, addresses=range(16))
            return await backup.snapshot(bus, scan, progress=steps.append)
    snap = run(go())
    assert json.loads(backup.dumps(snap)) == snap
    assert snap["format"] == backup.FORMAT and snap["bus"] == "b1"
    relay, light = snap["gear"]
    assert relay["address"] == 7 and relay["unit"] == "DALIrel4" and relay["groups"] == [3]
    assert sorted(relay["banks"]) == ["0", "2", "3"] and relay["banks"]["3"] == relay_bank3.hex()
    assert relay["banks"]["0"][:6] == "14--03"  # bank 0 location 1 is reserved: no answer
    assert light["scenes"] == {"2": 100}
    assert light["power_on_level"] == 254
    sw = snap["devices"][0]
    assert sorted(sw["banks"]) == ["0", "2"]
    assert sw["unit"] == "DALI4sw" and sw["instances"]["0"]["scheme"] == 2 and sw["instances"]["1"]["filter"] == 0x1F
    assert snap["touch"]["0"]["name"] == "Hall"
    assert steps[:3] == ["A7", "A9", "cA12"]
