from collections import Counter

from dali.device.occupancy import OccupancyEvent
from dali.device.pushbutton import DoublePress, LongPressRepeat, LongPressStart, LongPressStop, ShortPress
from dali.gear import general as gear

from foxdali import AbsoluteInput, BusCommand, BusMonitor, DeviceEvent, UnknownFrame
from foxdali.scan import BusScan
from foxdali.wire import Echo

from conftest import FIXTURES

TEMPERATURE = {"b0": [2], "b1": [0]}
BUTTONS = {"b0": [0, 1, 2], "b1": [0, 1]}
OCCUPANCY = {"b0": [3], "b1": [5]}


def monitors_from_scan():
    """Instance types as the scan found them (temperature input = type 0)."""
    out = {}
    for bus in ("b0", "b1"):
        scan = BusScan.from_json((FIXTURES / f"scan-sample-{bus}.json").read_text())
        out[bus] = BusMonitor(bus, dict(scan.instance_types()))
    return out


def test_capture_decodes_with_the_scan(capture):
    mons = monitors_from_scan()
    events = [mons[r["bus"]].decode(Echo.from_payload(bytes.fromhex(r["payload"])))
              for r in capture if r["type"] in (3, 4)]
    assert not [e for e in events if isinstance(e, UnknownFrame)]
    temps = {(e.bus, e.short_address) for e in events if isinstance(e, AbsoluteInput)}
    assert temps == {("b0", 2), ("b1", 0)}


def monitors():
    out = {}
    for bus in ("b0", "b1"):
        m = BusMonitor(bus)
        for ca in TEMPERATURE[bus]:
            m.set_instance_type(ca, 4, 2)
        for ca in BUTTONS[bus]:
            for inst in range(4):
                m.set_instance_type(ca, inst, 1)
        for ca in OCCUPANCY[bus]:
            m.set_instance_type(ca, 0, 3)
        out[bus] = m
    return out


def decode_all(capture):
    mons = monitors()
    for row in capture:
        if row["type"] in (3, 4):
            yield mons[row["bus"]].decode(Echo.from_payload(bytes.fromhex(row["payload"])))


def test_capture_decodes_without_unknowns(capture):
    events = list(decode_all(capture))
    assert not [e for e in events if isinstance(e, UnknownFrame)]


def test_button_presses(capture):
    presses = [(type(e.event), e.bus, e.short_address, e.instance_number) for e in decode_all(capture)
               if isinstance(e, DeviceEvent) and not isinstance(e.event, OccupancyEvent)]
    # b0 cA0 IN0 pressed twice, a long press on b0 cA2 IN1, a double press on b0 cA1 IN3,
    # b1 cA0 IN1 and b1 cA1 IN2 once each.
    assert Counter(presses) == Counter({
        (ShortPress, "b0", 0, 0): 2, (LongPressStart, "b0", 2, 1): 1, (LongPressRepeat, "b0", 2, 1): 3,
        (LongPressStop, "b0", 2, 1): 1, (DoublePress, "b0", 1, 3): 1,
        (ShortPress, "b1", 0, 1): 1, (ShortPress, "b1", 1, 2): 1})


def test_temperature_in_tenths_of_degrees(capture):
    last = {}
    for e in decode_all(capture):
        if isinstance(e, AbsoluteInput):
            last[(e.bus, e.short_address)] = e.value
    # The last values: b0 cA2 21.6 °C, b1 cA0 23.0 °C.
    assert last == {("b0", 2): 216, ("b1", 0): 230}


def test_occupancy(capture):
    occ = [e.event for e in decode_all(capture)
           if isinstance(e, DeviceEvent) and isinstance(e.event, OccupancyEvent)]
    assert any(o.movement and o.occupied for o in occ)
    assert any(o.repeat and not o.occupied for o in occ)


def test_dt8_command_decodes_after_enable_device_type():
    m = BusMonitor("b1")
    m.decode(Echo(16, 0xC108, None, False))  # EnableDeviceType(8)
    ev = m.decode(Echo(16, 0x17E2, None, False))  # A11 Activate
    assert type(ev.command).__name__ == "Activate"
    ev = m.decode(Echo(16, 0x17E2, None, False))  # without EnableDeviceType: not DT8
    assert type(ev.command).__name__ != "Activate"


def test_level_command():
    ev = BusMonitor("b0").decode(Echo(16, 0x36C8, None, False))
    assert isinstance(ev, BusCommand) and isinstance(ev.command, gear.DAPC)
    assert ev.command.destination.address == 27 and ev.command.power == 200


def test_light_sensor_value():
    m = BusMonitor("b1", {(34, 1): 4})
    ev = m.decode(Echo(24, 34 << 17 | 0x8000 | 1 << 10 | 523, None, False))  # device/instance scheme
    assert isinstance(ev, AbsoluteInput)
    assert (ev.short_address, ev.instance_number, ev.value) == (34, 1, 523)
