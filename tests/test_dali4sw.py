"""DALI4sw input banks: decoding, reading from the bus, event filters."""
import asyncio

import pytest

from foxdali import Bus, dali4sw, wire
from foxdali.dali4sw import InputConfig, LocalCommand, decode, presses_for, read_input, reported_events
from foxdali.fake import FakeBus

END, SEQ = 0xC0, 0x40
SHORT_PRESS, LONG_PRESS_START, LONG_PRESS_STOP = 4, 5, 7


def bank(events: dict[int, int], commands: list[list[int]], leftovers: list[list[int]] = ()) -> bytes:
    table = [255] * 12
    for event, first in events.items():
        table[event - 1] = first
    data = [0xA5, 0, 255] + [0] * 7 + [255, 255] + table + [255] * 4 + [0] * 4  # 10-11: no Lighting based
    for c in [*commands, *leftovers]:
        data += c
    return bytes(data + [255] * (166 - len(data)))


# "Toggle G6" as DALIconfig's preset 5 lays it out: two sequences, each picks the other next.
TOGGLE = bank({SHORT_PRESS: 0}, [
    [1, 0, 0x8D, 0x05],        # G6 RECALL MAX LEVEL
    [6 | SEQ, 0, 0, 1],        # next sequence 1, end of sequence 0
    [1, 0, 0x8D, 0x00],        # G6 OFF
    [6 | END, 0, 0, 0],        # next sequence 0, end of event
], leftovers=[[1 | END, 0, 2 * 40, 254]])  # an older configuration


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 10))


def test_decode_sequences():
    cfg = decode(TOGGLE, 0)
    assert list(cfg.events) == ["short_press"]
    assert cfg.describe() == {"short_press": ["RecallMaxLevel → G6; next sequence 1", "Off → G6; next sequence 0"]}
    assert cfg.targets == ["G6"] and cfg.acts_locally and not cfg.sets_fade


def test_decode_fade_and_frames():
    cfg = decode(bank({SHORT_PRESS: 0, LONG_PRESS_START: 1, LONG_PRESS_STOP: 3}, [
        [1 | END, 0x11, 2 * 4, 254],  # A4 DAPC 254, after setting fade time 1
        [5, 0, 0, 30],                # set timer 3 s
        [2 | END, 0x17, 0xFF, 0x01],  # broadcast UP, twice, after setting fade rate 7
        [7 | END, 0, 1, 2],           # LED of IN2 on
    ]), 1)
    assert cfg.describe() == {
        "short_press": ["DAPC 254 → A4, after setting fade time 1 (0.7 s)"],
        "long_press_start": ["set timer 3 s; Up → broadcast (twice), after setting fade rate 7 (45 steps/s)"],
        "long_press_stop": ["LED of IN2 on"],
    }
    assert cfg.targets == ["A4", "broadcast"] and cfg.sets_fade


def test_decode_unused_and_broken():
    assert decode(bank({}, [], leftovers=[[1 | END, 0, 10, 254]]), 2).events == {}
    with pytest.raises(ValueError):
        decode(bank({SHORT_PRESS: 0}, [[1, 0, 10, 254]])[:36], 0)  # list runs past the data


def test_round_trip():
    cfg = decode(TOGGLE, 3)
    again = InputConfig.from_dict(cfg.to_dict())
    assert again == cfg and again.instance == 3


def test_reported_events():
    assert reported_events(dali4sw.REPORT_PRESSES) == ["short_press", "long_press_start",
                                                      "long_press_repeat", "long_press_stop"]
    assert reported_events(0) == []


def test_unknown_command_kind():
    assert LocalCommand(bytes([0x3F, 1, 2, 3])).describe() == "unknown 3f010203"


async def connected(fake: FakeBus) -> Bus:
    await fake.start()
    bus = Bus("127.0.0.1", fake.port, "b0", backoff=(0.05, 0.1))
    bus.start()
    await bus.wait_connected(2)
    return bus


def reads(fake: FakeBus) -> int:
    return sum(1 for f in fake.received if f.payload[0] in (wire.SEND, wire.SEND_SIGNED)
               and f.payload[2] == 24 and f.payload[5] == 0x3C)


def test_read_input_reads_only_what_the_table_reaches():
    async def t():
        fake = FakeBus(devices={10: [1, 1, 1, 1]}, banks={10: {4: TOGGLE}})
        bus = await connected(fake)
        cfg = await read_input(bus, 10, 0)
        assert cfg == decode(TOGGLE, 0)
        assert reads(fake) == 32 + 16 + 6  # header, slots 0-3, Lighting based 3-8; not the leftover
        await bus.stop()
        await fake.stop()
    run(t())


def test_read_input_skips_gaps_between_lists():
    data = bank({SHORT_PRESS: 0, LONG_PRESS_STOP: 6}, [
        [1 | END, 0, 20, 254], [1 | END, 0, 21, 1], [0, 0, 0, 0], [0, 0, 0, 0], [0, 0, 0, 0], [0, 0, 0, 0],
        [1 | END, 0, 22, 0]])
    async def t():
        fake = FakeBus(devices={10: [1, 1, 1, 1]}, banks={10: {5: data}})
        bus = await connected(fake)
        cfg = await read_input(bus, 10, 1)
        assert cfg.describe() == {"short_press": ["DAPC 254 → A10"], "long_press_stop": ["DAPC 0 → A11"]}
        assert reads(fake) == 32 + 8 + 8 + 6  # slots 0-1, then 6-7, then Lighting based 3-8
        await bus.stop()
        await fake.stop()
    run(t())


def test_read_input_without_a_bank():
    async def t():
        other = bank({}, [])
        fake = FakeBus(devices={10: [1], 11: [1]}, banks={11: {4: b"\x10" + other[1:]}})
        bus = await connected(fake)
        assert await read_input(bus, 10, 0) is None   # no bank 4 at all
        assert await read_input(bus, 11, 0) is None   # a bank 4 that is not a DALI4sw input
        await bus.stop()
        await fake.stop()
    run(t())


def test_event_filter():
    async def t():
        fake = FakeBus(devices={10: [1, 1, 1, 1]}, filters={(10, 2): 0})
        bus = await connected(fake)
        assert await dali4sw.query_event_filter(bus, 10, 2) == 0
        assert await bus.send(dali4sw.set_event_filter(10, 2, dali4sw.REPORT_PRESSES)) == dali4sw.REPORT_PRESSES
        assert fake.filters[(10, 2)] == dali4sw.REPORT_PRESSES
        assert await dali4sw.query_event_filter(bus, 10, 3) is None
        await bus.stop()
        await fake.stop()
    run(t())


def test_lighting_based_and_led():
    data = bytearray(TOGGLE)
    data[10:12] = bytes([0x82, 0x9E])  # G1, G15 (as on a hallway toggle)
    data[160] = 2 * 13  # A13
    cfg = decode(bytes(data), 0)
    assert cfg.lighting_based == ["G1", "G15", "A13"] and cfg.led_follows is None
    newer = bytes([0xA7]) + bytes(data[1:]) + bytes([1, 0])  # firmware with offsets 166-167
    assert decode(newer, 0).led_follows is True
    assert InputConfig.from_dict(decode(newer, 0).to_dict()) == decode(newer, 0)
    old = decode(TOGGLE, 0).to_dict()
    del old["lighting_based"], old["led_follows"]  # stored before 2026-11-28
    assert InputConfig.from_dict(old).lighting_based == []


def test_read_input_newer_firmware():
    data = bytes([0xA7]) + TOGGLE[1:10] + bytes([0x82]) + TOGGLE[11:] + bytes([1, 0])
    async def t():
        fake = FakeBus(devices={10: [1, 1, 1, 1]}, banks={10: {4: data}})
        bus = await connected(fake)
        cfg = await read_input(bus, 10, 0)
        assert cfg.lighting_based == ["G1"] and cfg.led_follows is True
        assert reads(fake) == 32 + 16 + 8
        await bus.stop()
        await fake.stop()
    run(t())


def test_presses_for():
    switch = decode(bank({2: 0, 3: 1}, [[1 | END, 0, 0x8D, 0x05], [1 | END, 0, 0x8D, 0x00]]), 0)
    assert list(switch.events) == ["button_pressed", "button_released"]
    assert presses_for(switch) == dali4sw.REPORT_SWITCH
    assert reported_events(dali4sw.REPORT_SWITCH) == ["button_released", "button_pressed"]
    assert presses_for(decode(TOGGLE, 0)) == dali4sw.REPORT_PRESSES
    assert presses_for(decode(bank({}, []), 0)) == dali4sw.REPORT_PRESSES  # does nothing by itself
    assert presses_for(None) == dali4sw.REPORT_PRESSES  # not a DALI4sw


def test_event_scheme():
    async def t():
        fake = FakeBus(devices={10: [1, 1, 1, 1]}, filters={(10, 0): 0}, schemes={(10, 0): 0})
        bus = await connected(fake)
        assert await dali4sw.query_event_scheme(bus, 10, 0) == 0
        new = await bus.send(dali4sw.set_event_filter(10, 0, dali4sw.REPORT_PRESSES,
                                                      scheme=dali4sw.SCHEME_DEVICE_INSTANCE))
        assert new == dali4sw.REPORT_PRESSES
        assert await dali4sw.query_event_scheme(bus, 10, 0) == dali4sw.SCHEME_DEVICE_INSTANCE
        await bus.stop()
        await fake.stop()
    run(t())


def test_presets_encode_decode_and_detect():
    for preset, target, scene in [
        ("none", None, None),
        ("off", "A5", None),
        ("on", "G2", None),
        ("toggle", "G1", None),
        ("dim", "A13", None),
        ("dim_up", "G3", None),
        ("dim_down", "G6", None),
        ("scene", "broadcast", 7),
    ]:
        cfg = dali4sw.build_preset(2, preset, target, scene)
        raw = dali4sw.encode(cfg)
        back = decode(raw, 2)
        assert back.lighting_based == cfg.lighting_based
        assert back.describe() == cfg.describe()
        assert not back.sets_fade  # presets keep the light's own fade (fade byte 0)
        assert dali4sw.detect_preset(back) == dali4sw.Preset(preset, target, scene)


def test_detect_preset_recognises_daliconfig_fade_and_flags_custom():
    # DALIconfig's TOGGLE (RecallMax/Off without lighting_based) counts as toggle.
    assert dali4sw.detect_preset(decode(TOGGLE, 0)) == dali4sw.Preset("toggle", "G6")
    # DALIconfig's dim_down with fade time 1 / fade rate 7 still counts as dim_down.
    dim_down_fade = bank({SHORT_PRESS: 0, LONG_PRESS_START: 1, 6: 2, LONG_PRESS_STOP: 3}, [
        [1 | END, 0x11, 0x8C, 0x00],
        [1 | END, 0x17, 0x8D, 0x02],
        [1 | END, 0x00, 0x8D, 0x02],
        [1 | END, 0x00, 0x8D, 0x04],
    ])
    assert dali4sw.detect_preset(decode(dim_down_fade, 0)) == dali4sw.Preset("dim_down", "G6")
    # Custom DAPC level (144) is NOT a preset -> None ('custom').
    custom_level = bank({SHORT_PRESS: 0}, [[1 | END, 0x00, 0x8C, 144]])
    assert dali4sw.detect_preset(decode(custom_level, 0)) is None
    # Extra lighting_based group (hallway toggle watching G1 and G15) is custom so we don't drop G15.
    cfg = dali4sw.build_preset(0, "dim", "G1")
    cfg.lighting_based = ["G1", "G15"]
    assert dali4sw.detect_preset(decode(dali4sw.encode(cfg), 0)) is None


def test_write_input_preserves_live_counters_and_checks_firmware():
    from helpers import bank0, bank2

    initial = bytearray(TOGGLE)
    initial[3:7] = bytes([0x12, 0x34, 0x01, 0x55])  # live timer + press counter
    initial[28:32] = bytes([0x0A, 0x0B, 0x0C, 0x0D])  # undecoded bytes
    fake = FakeBus(
        devices={10: [1, 1, 1, 1], 11: [1, 1, 1, 1]},
        banks={
            10: {0: bank0((4, 7), 7), 2: bank2(b"DALI4sw", 5), 4: bytes(initial)},
            11: {0: bank0((3, 0), 7), 2: bank2(b"DALI4sw", 5), 4: bytes(initial)},
        },
    )
    fake.write_glitches = 2  # verify chunk retries

    async def t():
        bus = await connected(fake)
        try:
            wanted = dali4sw.build_preset(0, "dim", "G2")
            back = await dali4sw.write_input(bus, 10, wanted)
            assert dali4sw.detect_preset(back) == dali4sw.Preset("dim", "G2")
            assert bytes(fake.banks[10][4][3:7]) == bytes([0x12, 0x34, 0x01, 0x55])
            assert bytes(fake.banks[10][4][28:32]) == bytes([0x0A, 0x0B, 0x0C, 0x0D])
            assert fake.banks[10][4][2] == 0xFF  # re-locked
            with pytest.raises(dali4sw.Dali4swError, match="not verified"):
                await dali4sw.write_input(bus, 11, wanted)
        finally:
            await bus.stop()
            await fake.stop()
    run(t())

