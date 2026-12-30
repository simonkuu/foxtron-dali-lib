import asyncio

from foxdali import Bus
from foxdali.fake import FakeBus
from foxdali.scan import BusScan, scan_bus


def bank2(name: bytes, code: int, maker: bytes = b"Foxtron", pad: bytes = b"\0") -> bytes:
    """Foxtron's identification bank as a unit stores it (docs/devices.md, "Bank 2")."""
    return bytes([44, 0, 0xFF]) + maker.ljust(10, b"\0") + name.ljust(10, pad) + bytes([code]) + bytes(21)


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 30))


async def scanned(fake, **kw):
    await fake.start()
    bus = Bus("127.0.0.1", fake.port, "b1", backoff=(0.05, 0.1))
    bus.start()
    await bus.wait_connected(2)
    await fake.wait_client()
    try:
        return await scan_bus(bus, addresses=range(16), **kw), fake
    finally:
        await bus.stop()


def test_gear_scan_reads_settings_and_skips_devices_by_default():
    fake = FakeBus({3: 100, 11: 185}, gear={11: {"device_type": 8, "groups": [6, 11], "scenes": {0: 254, 15: 50}}},
                   devices={10: [1, 1, 1, 1, 2]})
    scan, fake = run(scanned(fake))
    assert [g.address for g in scan.gear] == [3, 11]
    strip = scan.gear[1]
    assert strip.device_types == [8] and strip.is_colour
    assert strip.groups == [6, 11] and strip.scenes == {0: 254, 15: 50} and strip.level == 185
    assert scan.devices == [] and not scan.devices_scanned
    # D19: no 24-bit frame was sent.
    assert all(f.payload[2] != 24 for f in fake.received if f.payload[0] == 11)


def test_device_scan_is_opt_in_and_feeds_the_monitor():
    fake = FakeBus({}, devices={10: [1, 1, 1, 1, 2], 32: [3]})
    scan, _ = run(scanned(fake, devices=True))
    assert {d.address: d.instance_types for d in scan.devices} == {10: {0: 1, 1: 1, 2: 1, 3: 1, 4: 2}}
    assert scan.instance_types()[(10, 4)] == 2


def test_json_round_trip():
    fake = FakeBus({11: 185}, gear={11: {"device_type": 8, "scenes": {0: 254}}}, devices={10: [1, 2]})
    scan, _ = run(scanned(fake, devices=True))
    assert BusScan.from_json(scan.to_json()) == scan


def test_unit_model_from_bank_2():
    fake = FakeBus({3: 0, 4: 0, 5: 0, 6: 0, 7: 0, 8: 0},
                   gear={3: {"banks": {2: bank2(b"DALIpwm15", 29)}},
                         4: {"banks": {2: bank2(b"DALInew", 99)}},  # a code newer than our table
                         5: {"banks": {2: bank2(b"Driver", 7, maker=b"Other")}},  # another maker
                         7: {"banks": {2: bank2(b"DALIpad", 98, pad=b"\xff")}},  # padded with 0xFF
                         8: {"banks": {2: bank2(b"\xffDALI", 97)}}},  # no name, junk
                   devices={10: [1, 1, 1, 1]}, banks={10: {2: bank2(b"DALI4sw", 5)}})
    scan, _ = run(scanned(fake, devices=True))
    assert {g.address: g.unit for g in scan.gear} == {3: "DALIpwm15", 4: "DALInew", 5: None, 6: None,
                                                      7: "DALIpad", 8: None}
    assert scan.devices[0].unit == "DALI4sw"
    assert BusScan.from_json(scan.to_json()) == scan


def test_scan_cached_before_units_loads():
    old = '{"bus": "b0", "devices_scanned": true, "gear": [{"address": 1, "device_types": [6], "groups": [], \
"level": 0, "min_level": 1, "max_level": 254, "physical_min": 1, "fade_time": 0, "fade_rate": 7, "scenes": {}, \
"colour_features": null}], "devices": [{"address": 2, "instance_types": {"0": 1}}]}'
    scan = BusScan.from_json(old)
    assert scan.gear[0].unit is None and scan.devices[0].unit is None and scan.devices[0].enabled_instances is None


def test_enabled_instances_scanned():
    fake = FakeBus({}, devices={10: [3, 4], 11: [3, 4]}, disabled_instances={(10, 1)})
    scan, _ = run(scanned(fake, devices=True))
    by_addr = {d.address: d.enabled_instances for d in scan.devices}
    assert by_addr == {10: [0], 11: [0, 1]}
    assert BusScan.from_json(scan.to_json()) == scan
