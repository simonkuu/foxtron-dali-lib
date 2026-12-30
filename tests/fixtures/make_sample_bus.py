"""Write the invented bus fixtures: scan-sample-b0.json, scan-sample-b1.json, capture-sample.jsonl.

An invented installation with two buses, not a real one. The capture has the same shape as a
converter capture through a gateway (one JSON object per wire frame: time, bus, raw frame,
message type, payload) and covers what the library decodes: level, group, scene, blind and
config commands, DT8 colour commands, queries with and without an answer, control-device
commands, push-button events, temperature values and occupancy events.
Run it from the repository root after changing it: python tests/fixtures/make_sample_bus.py
"""
from __future__ import annotations

import json
from pathlib import Path

from dali.address import DeviceShort, GearBroadcast, GearGroup, GearShort, InstanceNumber
from dali.device import general as device
from dali.device.occupancy import OccupancyEvent
from dali.device.pushbutton import DoublePress, LongPressRepeat, LongPressStart, LongPressStop, ShortPress
from dali.gear import colour, general as gear

from foxdali import wire
from foxdali.scan import BusScan, Device, Gear

HERE = Path(__file__).parent
BUTTON, OCCUPANCY, GENERIC = 1, 3, 0  # instance types; the temperature input reports type 0


def light(address, groups, level=0, *, dt=(6,), fade=1, colour_features=None, min_level=86):
    return Gear(address, list(dt), groups, level, min_level, 254, min_level, fade, 7, {}, colour_features)


def relay(address, level=0):
    return Gear(address, [7], [], level, None, None, None, None, None, {})


def buttons(address, temperature=False):
    types = {i: BUTTON for i in range(4)}
    if temperature:
        types[4] = GENERIC
    return Device(address, types)


SCANS = {
    "b0": BusScan("b0", gear=[
        light(0, [0, 15], 200), light(1, [0, 15]), light(2, [1], dt=(6, 8), colour_features=128),
        light(3, [1, 2]), relay(4), relay(5, 254), light(6, [0, 2], 120, fade=0),
        light(10, [3], fade=4, min_level=5),
    ], devices=[
        buttons(0), buttons(1), buttons(2, temperature=True), Device(3, {0: OCCUPANCY}),
    ], devices_scanned=True),
    "b1": BusScan("b1", gear=[
        light(0, [4]), light(1, [4]), light(2, [4], 254), light(3, [5]), relay(8),
        light(9, [5], dt=(6, 8), colour_features=128),
    ], devices=[
        buttons(0, temperature=True), buttons(1), Device(5, {0: OCCUPANCY}),
    ], devices_scanned=True),
}


def event_data(short: int, instance: int, info: int) -> int:
    """Device/instance-scheme event frame (IEC 62386-103): bit 15 set, bits 23 and 16 clear."""
    return short << 17 | 0x8000 | instance << 10 | info


class Capture:
    def __init__(self) -> None:
        self.rows: list[dict] = []
        self.t = 0.0

    def frame(self, bus: str, payload: bytes, gap: float) -> None:
        self.t = round(self.t + gap, 3)
        raw = wire.encode(payload)[1:-1].decode()  # without SOH and ETB, as the capture stores it
        self.rows.append({"t": self.t, "bus": bus, "raw": raw, "type": payload[0], "ok": True,
                          "payload": payload.hex().upper()})

    def echo(self, bus: str, bits: int, data: int, answer: int | None = None, gap: float = 0.08) -> None:
        self.frame(bus, wire.Echo(bits, data, answer, False).to_payload(), gap)

    def command(self, bus: str, cmd, answer: int | None = None, gap: float = 0.08) -> None:
        self.echo(bus, len(cmd.frame), cmd.frame.as_integer, answer, gap)

    def twice(self, bus: str, cmd) -> None:
        self.command(bus, cmd, gap=0.4)
        self.command(bus, cmd, gap=0.03)

    def button(self, bus: str, short: int, instance: int, event, gap: float = 1.5) -> None:
        self.echo(bus, 24, event_data(short, instance, event._event_info), gap=gap)

    def temperature(self, bus: str, short: int, tenths: int) -> None:
        self.echo(bus, 24, event_data(short, 4, tenths), gap=2.0)

    def occupancy(self, bus: str, short: int, **flags) -> None:
        ev = OccupancyEvent(short_address=short, instance_number=0, data=OccupancyEvent.EventData(**flags))
        self.command(bus, ev, gap=1.0)

    def buffer_count(self, bus: str, count: int) -> None:
        self.frame(bus, bytes([wire.BUFFER_COUNT, 0x04, 0x00, count]), 0.5)


def capture() -> list[dict]:
    c = Capture()
    c.buffer_count("b0", 0)
    c.buffer_count("b1", 0)
    # Queries from a controller polling levels: answered, and not answered (A7 is empty).
    for a, level in ((0, 200), (1, 0), (2, 0), (3, 0), (6, 120), (10, 0)):
        c.command("b0", gear.QueryActualLevel(GearShort(a)), level)
    c.command("b0", gear.QueryActualLevel(GearShort(7)))
    for a, level in ((0, 0), (1, 0), (2, 254), (3, 0), (9, 0)):
        c.command("b1", gear.QueryActualLevel(GearShort(a)), level)
    c.command("b1", gear.QueryControlGearPresent(GearShort(8)), 0xFF)
    # A wall button: short press on b0 cA0 IN0 switches group 0 on, a second press off.
    c.button("b0", 0, 0, ShortPress)
    c.command("b0", gear.RecallMaxLevel(GearGroup(0)))
    c.button("b0", 0, 0, ShortPress, gap=4.0)
    c.command("b0", gear.Off(GearGroup(0)))
    # Long press on b0 cA2 IN1 dims A3 up.
    c.button("b0", 2, 1, LongPressStart)
    c.command("b0", gear.OnAndStepUp(GearShort(3)))
    for _ in range(3):
        c.button("b0", 2, 1, LongPressRepeat, gap=0.3)
        c.command("b0", gear.StepUp(GearShort(3)))
    c.button("b0", 2, 1, LongPressStop, gap=0.3)
    # Double press on b0 cA1 IN3 recalls scene 3 on everything.
    c.button("b0", 1, 3, DoublePress)
    c.command("b0", gear.GoToScene(GearBroadcast(), 3))
    # Levels and the blind relay.
    c.command("b0", gear.DAPC(GearShort(0), 180), gap=2.0)
    c.command("b0", gear.DAPC(GearGroup(2), 128))
    c.command("b0", gear.StepDownAndOff(GearShort(6)))
    c.command("b0", gear.Up(GearShort(4)), gap=1.0)
    c.command("b0", gear.Off(GearShort(4)), gap=30.0)
    c.command("b0", gear.RecallMinLevel(GearShort(10)))
    # A configuration command, sent twice: DTR0 4, SET FADE TIME on A10.
    c.command("b0", gear.DTR0(4), gap=1.0)
    c.twice("b0", gear.SetFadeTime(GearShort(10)))
    c.command("b0", gear.QueryFadeTimeFadeRate(GearShort(10)), 4 << 4 | 7)
    # DT8 colour temperature on A2 (3000 K = 333 mirek), then Activate.
    c.command("b0", gear.DTR0(333 & 0xFF), gap=1.0)
    c.command("b0", gear.DTR1(333 >> 8))
    c.command("b0", gear.EnableDeviceType(8))
    c.command("b0", colour.SetTemporaryColourTemperature(GearShort(2)))
    c.command("b0", gear.EnableDeviceType(8))
    c.command("b0", colour.Activate(GearShort(2)))
    c.command("b0", gear.DAPC(GearShort(2), 220))
    # Occupancy on b0 cA3: movement, then vacant repeats.
    c.occupancy("b0", 3, movement=True, occupied=True)
    c.command("b0", gear.RecallMaxLevel(GearShort(1)))
    c.occupancy("b0", 3, movement=False, occupied=True, repeat=True)
    c.occupancy("b0", 3, movement=False, occupied=False, repeat=True)
    c.command("b0", gear.Off(GearShort(1)))
    # Temperatures in tenths of a degree: b0 cA2, b1 cA0.
    c.temperature("b0", 2, 214)
    c.temperature("b1", 0, 231)
    c.temperature("b0", 2, 216)
    c.temperature("b1", 0, 230)
    # b1: a button, groups, a relay, colour and occupancy.
    c.button("b1", 0, 1, ShortPress)
    c.command("b1", gear.RecallMaxLevel(GearGroup(4)))
    c.button("b1", 1, 2, ShortPress)
    c.command("b1", gear.DAPC(GearGroup(5), 100))
    c.command("b1", gear.RecallMaxLevel(GearShort(8)), gap=1.0)
    c.command("b1", gear.EnableDeviceType(8))
    c.command("b1", colour.Activate(GearShort(9)))
    c.occupancy("b1", 5, movement=True, occupied=True)
    c.occupancy("b1", 5, movement=False, occupied=False, repeat=True)
    c.command("b1", gear.Off(GearBroadcast()), gap=3.0)
    # Control-device commands: a controller reading the instances of b1 cA1 and an event filter.
    for instance, kind in enumerate([BUTTON] * 4):
        c.command("b1", device.QueryInstanceType(DeviceShort(1), InstanceNumber(instance)), kind)
    c.command("b1", device.QueryEventFilterZeroToSeven(DeviceShort(1), InstanceNumber(2)), 0x74)
    c.command("b1", device.QueryDeviceStatus(DeviceShort(1)), 0)
    c.buffer_count("b0", 0)
    return c.rows


def main() -> None:
    for bus, scan in SCANS.items():
        (HERE / f"scan-sample-{bus}.json").write_text(scan.to_json() + "\n")
    with open(HERE / "capture-sample.jsonl", "w") as f:
        for row in capture():
            f.write(json.dumps(row) + "\n")


if __name__ == "__main__":
    main()
