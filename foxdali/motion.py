"""Foxtron DALImiw / DALImiwe occupancy instance motion control (docs/sensor-banks.md).

An occupancy instance (IEC 62386-303, instance type 3) stores its local motion-control logic in
memory bank `4 + instance` (49 bytes, last location 0x30): luminaire group, presence/absence
levels and times, fade times, manual dead time, sensitivity, LED mode, scene responses, and
optional dark-only conditioning.

Live state lives at offsets 3-6 (read-only) and is never written. Writable settings occupy
offsets 7-42; writes check `foxdali.support.MOTION_BANK`, diff against the current bank, write
only changed slices in 4-byte chunks, and read back to verify (D30).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from . import banks, support
from .dali4sw import fade_seconds
from .scan import _read_unit

FIRST_BANK = 4
LAST_LOCATION = 0x30
BANK_SIZE = 49

# Offsets in the occupancy bank (4 + instance).
OFF_MODE = 7
OFF_PRESENCE_LEVEL = 8
OFF_ABSENCE_LEVEL = 9
OFF_FADE_ON = 10
OFF_PRESENCE_TIME = 11
OFF_FADE_TO_ABSENCE = 12
OFF_ABSENCE_TIME = 13
OFF_FADE_TO_OFF = 14
OFF_DEAD_TIME = 15
OFF_SENSITIVITY = 16
OFF_LED = 17
OFF_SCENES = 18  # 18..33: response to GO TO SCENE 0..15 on the luminaire group
OFF_GROUP = 34
OFF_LIGHT_SENSOR = 39
OFF_LIGHT_SENSOR_INSTANCE = 40
OFF_NIGHT_THRESHOLD = 41  # 41..42, big endian, lx

# Motion control modes (offset 7 bits 0-6; bit 7 is the master enable flag).
MODE_DISABLE = 0
MODE_ENABLE = 1
MODE_ENABLE_ONLY_OFF = 2
MODES = {MODE_DISABLE: "disable", MODE_ENABLE: "enable", MODE_ENABLE_ONLY_OFF: "enable_only_off"}

# LED modes (offset 17).
LED_AUTO = 0
LED_OFF = 1
LED_ON = 3
LED_MODES = {LED_AUTO: "auto", LED_OFF: "off", LED_ON: "on"}

# Special absence-time codes (offset 13).
ABSENCE_OFF = 0xFE  # skip absence phase ("absence-off")
ABSENCE_NEVER_OFF = 0xFF  # stay at absence level forever (> 120 other than 0xFE)
DEAD_TIME_INFINITE = 0xFF
NO_GROUP = 0xFF
NO_FADE = 0xFF
NO_SCENE_ACTION = 0xFF

# Scene response action codes (offsets 18..33).
SCENE_ACTIONS = {
    0: "disable",
    1: "enable",
    2: "enable_only_off",
    3: "simulate_movement",
    4: "end_of_presence",
    5: "end_of_absence",
    6: "end_of_dead_time",
    7: "start_of_presence",
    8: "presence_in_progress",
    9: "absence_in_progress",
}

# IEC 62386-303 occupancy event filter bits.
FILTER_OCCUPIED = 1
FILTER_VACANT = 2
FILTER_REPEAT = 4
FILTER_MOVEMENT = 8
FILTER_NO_MOVEMENT = 16
REPORT_OCCUPANCY = FILTER_OCCUPIED | FILTER_VACANT | FILTER_REPEAT  # 7
REPORT_MOVEMENT = FILTER_REPEAT | FILTER_MOVEMENT | FILTER_NO_MOVEMENT  # 28


class MotionError(Exception):
    """A motion-sensor write was refused or did not read back."""


def presence_seconds(code: int) -> int | None:
    """Presence/absence time code -> seconds (0 = 5 s, 1-120 = n * 30 s, >120 = None)."""
    if code == 0:
        return 5
    if 1 <= code <= 120:
        return code * 30
    return None


def presence_code(seconds: int) -> int:
    """Seconds (5..3600) -> nearest presence/absence time code (0 = 5 s, 1-120 = n * 30 s)."""
    if seconds <= 17:
        return 0
    return max(1, min(120, round(seconds / 30)))


def dead_time_seconds(code: int) -> int | None:
    """Foxtron time code (0-210) -> seconds; None for infinite (0xFF or >210)."""
    if 0 <= code <= 60:
        return code
    if 61 <= code <= 118:
        return (code - 58) * 30
    if 119 <= code <= 148:
        return (code - 88) * 60
    if 149 <= code <= 202:
        return (code - 142) * 600
    if 203 <= code <= 210:
        return (code - 192) * 3600
    return None


def dead_time_code(seconds: int | None) -> int:
    """Seconds (0..64800) -> nearest Foxtron time code; None -> 0xFF (infinite)."""
    if seconds is None:
        return DEAD_TIME_INFINITE
    if seconds < 0:
        raise ValueError("dead time cannot be negative")
    if seconds <= 60:
        return int(round(seconds))
    if seconds <= 1800:
        return max(61, min(118, round(seconds / 30) + 58))
    if seconds <= 3600:
        return max(119, min(148, round(seconds / 60) + 88))
    if seconds <= 36000:
        return max(149, min(202, round(seconds / 600) + 142))
    return max(203, min(210, round(seconds / 3600) + 192))


def format_duration(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 3600:
        return f"{seconds // 60} min" if seconds % 60 == 0 else f"{seconds / 60:.1f} min"
    return f"{seconds // 3600} h" if seconds % 3600 == 0 else f"{seconds / 3600:.1f} h"


def absence_label(code: int) -> str:
    if code == ABSENCE_OFF:
        return "absence-off"
    secs = presence_seconds(code)
    return "never-off" if secs is None else format_duration(secs)


def _fade_label(code: int) -> str:
    if code == NO_FADE:
        return "not set"
    return "<0.7 s" if code == 0 else f"{fade_seconds(code):.1f} s"


@dataclass
class MotionSettings:
    """Decoded DALI2+ occupancy motion-control settings (bank 4 + instance)."""
    instance: int = 0
    motion_control: bool = False
    mode: int = MODE_DISABLE
    presence_level: int = 254
    absence_level: int = 0
    fade_on: int = 1
    presence_time: int = 0  # code: 0 = 5 s, n = n * 30 s
    fade_to_absence: int = 1
    absence_time: int = 0  # code as presence_time, 0xFE = absence-off, >120 = never-off
    fade_to_off: int = 1
    dead_time: int = 60  # Foxtron time code, 0xFF = infinite
    sensitivity: int = 0  # % (0 on DALImiwe)
    led: int = LED_AUTO
    scene_responses: dict[int, int] = field(default_factory=dict)  # scene 0-15 -> action 0-9
    luminaire_group: int | None = None  # 0-15 or None
    illumination_condition: bool = False
    light_sensor: int = 0
    light_sensor_instance: int = 1
    night_threshold: int = 100
    timer: int | None = None  # live countdown in seconds (read-only)

    @property
    def effective_mode(self) -> str:
        """Simplified state: 'disabled', 'enabled', or 'only_off'."""
        if not self.motion_control or self.mode == MODE_DISABLE:
            return "disabled"
        return "only_off" if self.mode == MODE_ENABLE_ONLY_OFF else "enabled"

    @property
    def presence_time_seconds(self) -> int | None:
        return presence_seconds(self.presence_time)

    @property
    def absence_time_seconds(self) -> int | None:
        return presence_seconds(self.absence_time)

    @property
    def dead_time_sec(self) -> int | None:
        return dead_time_seconds(self.dead_time)

    def describe(self) -> dict[str, Any]:
        pt = presence_seconds(self.presence_time)
        dt = dead_time_seconds(self.dead_time)
        return {
            "motion_control": self.motion_control,
            "mode": MODES.get(self.mode, str(self.mode)),
            "luminaire_group": f"G{self.luminaire_group}" if self.luminaire_group is not None else None,
            "presence_level": self.presence_level,
            "absence_level": self.absence_level,
            "presence_time": format_duration(pt) if pt is not None else f"code {self.presence_time}",
            "absence_time": absence_label(self.absence_time),
            "dead_time": format_duration(dt) if dt is not None else "infinite",
            "fade_on": _fade_label(self.fade_on),
            "fade_to_absence": _fade_label(self.fade_to_absence),
            "fade_to_off": _fade_label(self.fade_to_off),
            "sensitivity": self.sensitivity,
            "led": LED_MODES.get(self.led, str(self.led)),
            "scene_responses": {s: SCENE_ACTIONS.get(a, str(a)) for s, a in sorted(self.scene_responses.items())},
            "illumination_condition": self.illumination_condition,
            "night_threshold": self.night_threshold,
            "timer": self.timer,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "instance": self.instance,
            "motion_control": self.motion_control,
            "mode": self.mode,
            "presence_level": self.presence_level,
            "absence_level": self.absence_level,
            "fade_on": self.fade_on,
            "presence_time": self.presence_time,
            "fade_to_absence": self.fade_to_absence,
            "absence_time": self.absence_time,
            "fade_to_off": self.fade_to_off,
            "dead_time": self.dead_time,
            "sensitivity": self.sensitivity,
            "led": self.led,
            "scene_responses": {str(k): v for k, v in self.scene_responses.items()},
            "luminaire_group": self.luminaire_group,
            "illumination_condition": self.illumination_condition,
            "light_sensor": self.light_sensor,
            "light_sensor_instance": self.light_sensor_instance,
            "night_threshold": self.night_threshold,
            "timer": self.timer,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> MotionSettings:
        return cls(
            instance=int(d.get("instance", 0)),
            motion_control=bool(d.get("motion_control", False)),
            mode=int(d.get("mode", MODE_DISABLE)),
            presence_level=int(d.get("presence_level", 254)),
            absence_level=int(d.get("absence_level", 0)),
            fade_on=int(d.get("fade_on", 1)),
            presence_time=int(d.get("presence_time", 0)),
            fade_to_absence=int(d.get("fade_to_absence", 1)),
            absence_time=int(d.get("absence_time", 0)),
            fade_to_off=int(d.get("fade_to_off", 1)),
            dead_time=int(d.get("dead_time", 60)),
            sensitivity=int(d.get("sensitivity", 0)),
            led=int(d.get("led", LED_AUTO)),
            scene_responses={int(k): int(v) for k, v in (d.get("scene_responses") or {}).items()},
            luminaire_group=d.get("luminaire_group"),
            illumination_condition=bool(d.get("illumination_condition", False)),
            light_sensor=int(d.get("light_sensor", 0)),
            light_sensor_instance=int(d.get("light_sensor_instance", 1)),
            night_threshold=int(d.get("night_threshold", 100)),
            timer=d.get("timer"),
        )


def decode(bank: bytes, instance: int = 0) -> MotionSettings:
    """Decode a 49-byte occupancy bank (bank 4 + instance) -> MotionSettings."""
    if len(bank) < BANK_SIZE:
        raise ValueError(f"occupancy bank too short ({len(bank)} bytes, expected {BANK_SIZE})")
    if bank[0] != LAST_LOCATION:
        raise ValueError(f"not a Foxtron occupancy bank (last location {bank[0]:#04x}, expected {LAST_LOCATION:#04x})")
    scenes = {s: bank[OFF_SCENES + s] for s in range(16) if bank[OFF_SCENES + s] in SCENE_ACTIONS}
    timer_raw = bank[5] << 8 | bank[6]
    group = bank[OFF_GROUP]
    return MotionSettings(
        instance=instance,
        motion_control=bool(bank[OFF_MODE] & 0x80),
        mode=bank[OFF_MODE] & 0x7F,
        presence_level=bank[OFF_PRESENCE_LEVEL],
        absence_level=bank[OFF_ABSENCE_LEVEL],
        fade_on=bank[OFF_FADE_ON],
        presence_time=bank[OFF_PRESENCE_TIME],
        fade_to_absence=bank[OFF_FADE_TO_ABSENCE],
        absence_time=bank[OFF_ABSENCE_TIME],
        fade_to_off=bank[OFF_FADE_TO_OFF],
        dead_time=bank[OFF_DEAD_TIME],
        sensitivity=bank[OFF_SENSITIVITY],
        led=bank[OFF_LED],
        scene_responses=scenes,
        luminaire_group=group if group < 16 else None,
        illumination_condition=bool(bank[OFF_LIGHT_SENSOR] & 0x80),
        light_sensor=bank[OFF_LIGHT_SENSOR] & 0x7F,
        light_sensor_instance=bank[OFF_LIGHT_SENSOR_INSTANCE],
        night_threshold=bank[OFF_NIGHT_THRESHOLD] << 8 | bank[OFF_NIGHT_THRESHOLD + 1],
        timer=None if timer_raw == 0xFFFF else timer_raw,
    )


def encode(settings: MotionSettings, base: bytes | None = None) -> bytes:
    """Encode `settings` into a 49-byte occupancy bank, preserving undecoded/slave bytes from `base`."""
    if settings.mode not in MODES:
        raise ValueError(f"mode must be one of {list(MODES)}")
    if not 0 <= settings.presence_level <= 254 or not 0 <= settings.absence_level <= 254:
        raise ValueError("presence and absence levels must be 0-254")
    if not 0 <= settings.sensitivity <= 100:
        raise ValueError("sensitivity must be 0-100")
    if settings.luminaire_group is not None and not 0 <= settings.luminaire_group <= 15:
        raise ValueError("luminaire_group must be 0-15 or None")
    if not 0 <= settings.night_threshold <= 0xFFFF:
        raise ValueError("night_threshold must be 0-65535")

    out = bytearray(base[:BANK_SIZE]) if base else bytearray([LAST_LOCATION, 0, 0xFF, 0, 0, 0xFF, 0xFF] + [0] * (BANK_SIZE - 7))
    if len(out) < BANK_SIZE:
        out.extend(bytes(BANK_SIZE - len(out)))
    if not base:
        out[OFF_SCENES:OFF_SCENES + 16] = b"\xff" * 16
        out[OFF_GROUP] = NO_GROUP

    out[OFF_MODE] = (0x80 if settings.motion_control else 0) | (settings.mode & 0x7F)
    out[OFF_PRESENCE_LEVEL] = settings.presence_level
    out[OFF_ABSENCE_LEVEL] = settings.absence_level
    out[OFF_FADE_ON] = settings.fade_on & 0xFF
    out[OFF_PRESENCE_TIME] = settings.presence_time & 0xFF
    out[OFF_FADE_TO_ABSENCE] = settings.fade_to_absence & 0xFF
    out[OFF_ABSENCE_TIME] = settings.absence_time & 0xFF
    out[OFF_FADE_TO_OFF] = settings.fade_to_off & 0xFF
    out[OFF_DEAD_TIME] = settings.dead_time & 0xFF
    out[OFF_SENSITIVITY] = settings.sensitivity & 0xFF
    out[OFF_LED] = settings.led & 0xFF
    for s in range(16):
        action = settings.scene_responses.get(s)
        out[OFF_SCENES + s] = NO_SCENE_ACTION if action is None else action & 0xFF
    out[OFF_GROUP] = NO_GROUP if settings.luminaire_group is None else settings.luminaire_group
    out[OFF_LIGHT_SENSOR] = (0x80 if settings.illumination_condition else 0) | (settings.light_sensor & 0x7F)
    out[OFF_LIGHT_SENSOR_INSTANCE] = settings.light_sensor_instance & 0xFF
    out[OFF_NIGHT_THRESHOLD] = (settings.night_threshold >> 8) & 0xFF
    out[OFF_NIGHT_THRESHOLD + 1] = settings.night_threshold & 0xFF
    return bytes(out)


async def check(bus, address: int) -> tuple[str | None, str | None]:
    """Unit name and firmware; raises MotionError unless motion-bank writes are verified (D30)."""
    unit = await bus.send(_read_unit(address, device=True))
    fw = await banks.firmware(bus, banks.DEVICE, address)
    if not support.can_write(support.MOTION_BANK, unit, fw):
        raise MotionError(f"cA{address}: {unit or 'unknown unit'} firmware {fw or '?'} "
                          "is not verified for motion-control settings")
    return unit, fw


async def read_motion(bus, address: int, instance: int = 0) -> MotionSettings | None:
    """Read and decode an occupancy instance's bank (`4 + instance`); None if not a Foxtron occupancy bank."""
    raw = await banks.read_bank(bus, banks.DEVICE, address, FIRST_BANK + instance)
    if len(raw) < BANK_SIZE or None in raw[:BANK_SIZE] or raw[0] != LAST_LOCATION:
        return None
    return decode(bytes(raw[:BANK_SIZE]), instance)


async def write_motion(bus, address: int, settings: MotionSettings, *, checked: bool = False) -> MotionSettings:
    """Write `settings` to bank `4 + settings.instance`, skipping read-only live offsets 3-6,
    and read back to verify (D30)."""
    if not checked:
        await check(bus, address)
    bank = FIRST_BANK + settings.instance
    raw = await banks.read_bank(bus, banks.DEVICE, address, bank)
    if len(raw) < BANK_SIZE or None in raw[:BANK_SIZE] or raw[0] != LAST_LOCATION:
        raise MotionError(f"cA{address} IN{settings.instance}: bank {bank} is not a Foxtron occupancy bank")
    current = bytes(raw[:BANK_SIZE])
    target = encode(settings, base=current)
    # Writable ranges: 7..34 (core settings, scenes, group) and 39..42 (illumination condition);
    # offsets 3-6 are live state and 35-38 are slave sensors (kept untouched).
    slices = banks.diff_slices(current, target, [(OFF_MODE, OFF_GROUP + 1), (OFF_LIGHT_SENSOR, OFF_NIGHT_THRESHOLD + 2)])
    await banks.write_slices(bus, banks.DEVICE, address, bank, slices)
    back = await read_motion(bus, address, settings.instance)
    expected = decode(target, settings.instance)
    if back is None:
        raise MotionError(f"cA{address} IN{settings.instance}: bank {bank} did not answer after write")
    # Compare all writable fields (ignore live `timer` at offsets 5-6).
    b_dict = {k: v for k, v in back.to_dict().items() if k != "timer"}
    e_dict = {k: v for k, v in expected.to_dict().items() if k != "timer"}
    if b_dict != e_dict:
        raise MotionError(f"cA{address} IN{settings.instance}: bank {bank} did not read back as written")
    return back
