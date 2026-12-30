"""DALImiw / DALImiwe occupancy motion-control banks: decode, encode, read and write."""
import pytest
from helpers import bank0, bank2, locked, on_bus, run

from foxdali import motion
from foxdali.fake import FakeBus


def sample_bank() -> bytes:
    """An invented occupancy bank: motion control on, G3, 180/90, 2 min / 30 s, dead time 1 min."""
    b = bytearray(motion.BANK_SIZE)
    b[0] = motion.LAST_LOCATION
    b[2] = 0xFF
    b[3], b[4] = 1, 2  # live state (read-only)
    b[5], b[6] = 0x00, 0x2A  # live timer 42 s (read-only)
    b[motion.OFF_MODE] = 0x80 | motion.MODE_ENABLE
    b[motion.OFF_PRESENCE_LEVEL] = 180
    b[motion.OFF_ABSENCE_LEVEL] = 90
    b[motion.OFF_FADE_ON] = 1
    b[motion.OFF_PRESENCE_TIME] = 4  # 120 s
    b[motion.OFF_FADE_TO_ABSENCE] = 2
    b[motion.OFF_ABSENCE_TIME] = 1  # 30 s
    b[motion.OFF_FADE_TO_OFF] = 3
    b[motion.OFF_DEAD_TIME] = 60  # 60 s
    b[motion.OFF_SENSITIVITY] = 35
    b[motion.OFF_LED] = motion.LED_AUTO
    b[motion.OFF_SCENES:motion.OFF_SCENES + 16] = b"\xff" * 16
    b[motion.OFF_SCENES + 0] = 0  # scene 0 -> disable
    b[motion.OFF_SCENES + 1] = 1  # scene 1 -> enable
    b[motion.OFF_GROUP] = 3
    b[35:39] = bytes([0x85, 0x00, 0x01, 0x00])  # slave sensor bytes (kept untouched)
    b[motion.OFF_LIGHT_SENSOR] = 0x80 | 22
    b[motion.OFF_LIGHT_SENSOR_INSTANCE] = 1
    b[motion.OFF_NIGHT_THRESHOLD] = 0
    b[motion.OFF_NIGHT_THRESHOLD + 1] = 100
    return bytes(b)


def test_decode_encode_round_trip():
    raw = sample_bank()
    s = motion.decode(raw, 0)
    assert s.motion_control is True and s.mode == motion.MODE_ENABLE
    assert s.effective_mode == "enabled"
    assert s.luminaire_group == 3
    assert (s.presence_level, s.absence_level) == (180, 90)
    assert (s.presence_time_seconds, s.absence_time_seconds, s.dead_time_sec) == (120, 30, 60)
    assert s.sensitivity == 35 and s.led == motion.LED_AUTO
    assert s.scene_responses == {0: 0, 1: 1}
    assert s.illumination_condition is True and s.light_sensor == 22 and s.night_threshold == 100
    assert s.timer == 42
    assert motion.encode(s, base=raw) == raw
    assert motion.MotionSettings.from_dict(s.to_dict()) == s


def test_time_codes():
    assert motion.presence_seconds(0) == 5
    assert motion.presence_seconds(4) == 120
    assert motion.presence_seconds(121) is None
    assert motion.presence_code(5) == 0
    assert motion.presence_code(120) == 4
    assert motion.presence_code(3600) == 120
    assert motion.absence_label(motion.ABSENCE_OFF) == "absence-off"
    assert motion.absence_label(motion.ABSENCE_NEVER_OFF) == "never-off"
    for secs in (0, 10, 60, 90, 300, 1800, 2700, 3600, 7200, 36000, 64800):
        code = motion.dead_time_code(secs)
        assert motion.dead_time_seconds(code) == secs
    assert motion.dead_time_code(None) == motion.DEAD_TIME_INFINITE
    assert motion.dead_time_seconds(motion.DEAD_TIME_INFINITE) is None


def test_read_and_write_motion_preserves_live_and_checks_firmware():
    raw = sample_bank()
    fake = FakeBus(
        devices={20: [3, 4], 21: [3]},
        banks={
            20: {0: bank0((1, 2), 5), 2: bank2(b"DALImiw", 20), 4: raw},
            21: {0: bank0((2, 0), 4), 2: bank2(b"DALImiwe", 18), 4: raw},
        },
    )
    fake.write_glitches = 2

    async def go():
        async with on_bus(fake) as bus:
            s = await motion.read_motion(bus, 20, 0)
            assert s is not None and s.luminaire_group == 3
            s.motion_control = True
            s.mode = motion.MODE_ENABLE_ONLY_OFF
            s.luminaire_group = 7
            s.presence_level = 200
            s.presence_time = motion.presence_code(180)
            s.led = motion.LED_OFF
            back = await motion.write_motion(bus, 20, s)
            assert back.effective_mode == "only_off"
            assert back.luminaire_group == 7 and back.presence_level == 200 and back.presence_time_seconds == 180
            assert back.led == motion.LED_OFF
            # Live state (3..6) and slave sensor bytes (35..38) untouched; lock byte restored.
            b = fake.banks[20][4]
            assert bytes(b[3:7]) == raw[3:7]
            assert bytes(b[35:39]) == raw[35:39]
            assert b[2] == 0xFF
            with pytest.raises(motion.MotionError, match="not verified"):
                await motion.write_motion(bus, 21, s)
    run(go())
