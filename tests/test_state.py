import asyncio
import json

from dali.address import GearGroup, GearShort
from dali.gear import general as gear

from foxdali import Bus
from foxdali.fake import FakeBus
from foxdali.monitor import AbsoluteInput, BusCommand, DeviceEvent
from foxdali.scan import BusScan, Gear
from foxdali.state import BusState, fade_seconds
from foxdali.wire import Echo

from conftest import FIXTURES


def light(a, groups=(), scenes=None, fade=0, level=0):
    return Gear(a, [6], list(groups), level, 1, 254, 1, fade, 7, scenes or {})


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 10))


async def setup(gear_list, levels):
    fake = FakeBus(levels)
    await fake.start()
    bus = Bus("127.0.0.1", fake.port, "b0", backoff=(0.05, 0.1))
    bus.start()
    await bus.wait_connected(2)
    await fake.wait_client()
    state = BusState(bus, BusScan("b0", gear_list), sweep_period=3600)
    return fake, bus, state


def test_levels_follow_other_senders_and_groups():
    async def t():
        fake, bus, state = await setup([light(1, [2]), light(2, [2]), light(3)], {1: 0, 2: 0, 3: 0})
        changed = []
        state.add_level_listener(changed.append)
        fake.inject(16, 0x8464)          # G2 DAPC 100 (a wall button)
        fake.inject(16, 0x0300)          # A1 Off
        await asyncio.sleep(0.05)
        assert state.levels == {1: 0, 2: 100, 3: 0}
        assert changed == [1, 2, 1]
        fake.inject(16, 0x07A0, answer=42)  # FOXsoft's query of A3, answered 42
        await asyncio.sleep(0.05)
        assert state.levels[3] == 42
        await bus.stop()
    run(t())


def test_fade_times_follow_the_bus():
    async def t():
        fake, bus, state = await setup([light(1, [2]), light(2, [2]), light(3)], {1: 0, 2: 0, 3: 0})
        assert state.fades == {1: 0, 2: 0, 3: 0}
        fake.inject(16, 0xA305)          # DTR0 5
        fake.inject(16, 0x032E)          # A1 SET FADE TIME (a DALI4sw fade byte does this)
        fake.inject(16, 0x032E)          # config commands come twice
        await asyncio.sleep(0.05)
        assert state.fades == {1: 5, 2: 0, 3: 0}
        fake.inject(16, 0xA301)          # DTR0 1
        fake.inject(16, 0x852E)          # G2 SET FADE TIME
        fake.inject(16, 0x07A5, answer=0x47)  # someone's QUERY FADE TIME/FADE RATE of A3
        await asyncio.sleep(0.05)
        assert state.fades == {1: 1, 2: 1, 3: 4}
        await bus.stop()
    run(t())


def test_step_command_triggers_a_reread_after_the_fade():
    async def t():
        fake, bus, state = await setup([light(1, fade=1)], {1: 0})
        fake.levels[1] = 77              # the light changed without us seeing a level
        fake.inject(16, 0x0303)          # A1 StepUp
        await asyncio.sleep(0.05)
        assert state.levels[1] == 0
        await asyncio.sleep(fade_seconds(1) + 0.5)
        assert state.levels[1] == 77
        await bus.stop()
    run(t())


def test_scene_level_from_scan():
    async def t():
        fake, bus, state = await setup([light(11, scenes={3: 200})], {11: 0})
        fake.levels[11] = 200
        fake.inject(16, 0x1713)          # A11 GoToScene 3
        await asyncio.sleep(0.05)
        assert state.levels[11] == 200
        await bus.stop()
    run(t())


def test_events_reach_listeners_and_queries_do_not():
    async def t():
        fake, bus, state = await setup([light(27)], {27: 0})
        state.monitor.set_instance_type(10, 2, 1)
        state.monitor.set_instance_type(28, 4, 0)
        got = []
        state.add_event_listener(got.append)
        fake.inject(24, 0x148802)        # cA10 IN2 short press
        fake.inject(24, 0x3890E1)        # cA28 temperature 225
        fake.inject(16, 0x37A0, 0)       # a query: not emitted
        fake.inject(16, 0x36C8)          # A27 DAPC 200: emitted as bus command
        await asyncio.sleep(0.05)
        kinds = [type(e) for e in got]
        assert kinds == [DeviceEvent, AbsoluteInput, BusCommand]
        assert got[1].value == 225
        await bus.stop()
    run(t())


def test_reconnect_rereads_every_light():
    async def t():
        fake, bus, state = await setup([light(1), light(2)], {1: 0, 2: 0})
        fake.levels.update({1: 10, 2: 20})
        fake.drop()
        await asyncio.sleep(1.2)
        assert state.levels == {1: 10, 2: 20}
        await bus.stop()
    run(t())


def test_capture_replay_keeps_levels_in_range():
    """Every frame of the capture applied to a state built from the scan."""
    async def t():
        scan = BusScan.from_json((FIXTURES / "scan-sample-b0.json").read_text())
        bus = Bus("127.0.0.1", 1, "b0")  # never started
        state = BusState(bus, scan)
        for line in open(FIXTURES / "capture-sample.jsonl"):
            r = json.loads(line)
            if r["bus"] == "b0" and r["type"] in (3, 4):
                echo = Echo.from_payload(bytes.fromhex(r["payload"]))
                ev = state.monitor.decode(echo)
                if isinstance(ev, BusCommand) and echo.bits == 16 and type(ev.command).__name__ not in (
                        "Up", "Down", "StepUp", "StepDown", "OnAndStepUp", "StepDownAndOff", "GoToScene", "DAPC"):
                    state._apply(ev)
        assert all(v is None or 0 <= v <= 254 for v in state.levels.values())
        # Group 0 on and off again, A1 on and off by the motion sensor, A10 to its minimum.
        assert (state.levels[0], state.levels[1], state.levels[10]) == (0, 0, 5)
    run(t())
