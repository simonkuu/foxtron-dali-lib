"""Decode bus traffic (converter echoes) into typed events.

- 16-bit frames: control-gear commands from anyone on the bus (wall buttons, sensors, FOXsoft,
  us), decoded with python-dali. EnableDeviceType is tracked so DT8 colour commands decode.
- 24-bit frames with bit 16 set: control-device commands and queries.
- 24-bit frames with bit 16 clear: input events (IEC 62386-103). Device/instance-scheme events
  need the instance type of (short address, instance), from a per-bus map (filled by the scan).
  Plain-value instances are decoded here as `AbsoluteInput`, since python-dali has no decoder
  for them: Part 302 absolute inputs (type 2) and generic instances (type 0). The DALI4sw
  temperature probe reports type 0 (scan 2026-11-05). Part 304 light sensors (type 4) carry a
  plain 10-bit value too and are decoded the same way (lux on Foxtron's DALImiw, 2026-11-25).
"""
from __future__ import annotations

from dataclasses import dataclass, field

from dali.command import Command
from dali.device import occupancy, pushbutton  # noqa: F401 (registers event classes)
from dali.device.general import AmbiguousInstanceType, UnknownEvent
from dali.device.helpers import DeviceInstanceTypeMapper
from dali.frame import ForwardFrame
from dali.gear.general import EnableDeviceType

from .wire import Echo

VALUE_INSTANCE_TYPES = (0, 2, 4)  # generic, absolute input, light sensor


@dataclass(frozen=True)
class BusCommand:
    """A command or query seen on the bus, with its answer if it had one."""
    bus: str
    command: Command
    answer: int | None
    ours: bool


@dataclass(frozen=True)
class DeviceEvent:
    """An input event python-dali decodes (button press, occupancy, …)."""
    bus: str
    event: Command

    @property
    def short_address(self) -> int | None:
        a = self.event.short_address
        return None if a is None else a.address

    @property
    def instance_number(self) -> int | None:
        return self.event.instance_number


@dataclass(frozen=True)
class AbsoluteInput:
    """A 10-bit value from a plain-value instance (temperature probe, light sensor)."""
    bus: str
    short_address: int
    instance_number: int
    value: int


@dataclass(frozen=True)
class UnknownFrame:
    bus: str
    echo: Echo


@dataclass
class BusMonitor:
    bus: str
    instance_types: dict[tuple[int, int], int] = field(default_factory=dict)
    _last_devicetype: int = 0

    def __post_init__(self) -> None:
        # Share one dict with python-dali's mapper (it ignores an empty initial dict).
        self._mapper = DeviceInstanceTypeMapper()
        self._mapper.mapping.update(self.instance_types)
        self.instance_types = self._mapper.mapping

    def set_instance_type(self, short_address: int, instance: int, instance_type: int) -> None:
        self.instance_types[(short_address, instance)] = instance_type

    def decode(self, echo: Echo):
        f = ForwardFrame(echo.bits, echo.data)
        if echo.bits == 16:
            cmd = Command.from_frame(f, devicetype=self._last_devicetype)
            self._last_devicetype = cmd.param if isinstance(cmd, EnableDeviceType) else 0
            return BusCommand(self.bus, cmd, echo.answer, echo.ours)
        if echo.bits != 24:
            return UnknownFrame(self.bus, echo)
        if echo.data & 0x10000:
            return BusCommand(self.bus, Command.from_frame(f), echo.answer, echo.ours)
        return self._event(echo, f)

    def _event(self, echo: Echo, f: ForwardFrame):
        # Device/instance scheme: bit 23 = 0, bit 15 = 1.
        if not echo.data & 0x800000 and echo.data & 0x8000:
            short = (echo.data >> 17) & 0x3F
            instance = (echo.data >> 10) & 0x1F
            if self.instance_types.get((short, instance)) in VALUE_INSTANCE_TYPES:
                return AbsoluteInput(self.bus, short, instance, echo.data & 0x3FF)
        event = Command.from_frame(f, dev_inst_map=self._mapper)
        if isinstance(event, (AmbiguousInstanceType, UnknownEvent)) or type(event) is Command:
            return UnknownFrame(self.bus, echo)
        return DeviceEvent(self.bus, event)
