"""Live state of one bus: light levels from bus traffic, plus input events, for the HA integration.

- Levels follow every command seen on the bus (ours, FOXsoft's, wall buttons'), including the
  answers to anyone's QUERY ACTUAL LEVEL, so FOXsoft's own polling keeps us in sync for free.
- Commands whose result is not in the frame (step, up/down, scene without a stored level, DAPC
  MASK) trigger a targeted re-read once the fade should be over (design decision D18).
- A slow sweep re-reads each light at most every `sweep_period` seconds, spread evenly (D12).
- After a reconnect every light is re-read (D10).
- Each light's stored fade time follows DTR0 + SET FADE TIME from anyone (DALI4sw inputs write
  it too, docs/dali4sw-banks.md) and the answers to QUERY FADE TIME/FADE RATE (D25).
Only queries are sent; nothing is written to the devices.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import math
from collections.abc import Callable
from typing import Any

from dali.address import GearBroadcast, GearGroup, GearShort
from dali.gear import general as gear

from .bus import Bus, LinkDown, NoReply
from .monitor import AbsoluteInput, BusCommand, BusMonitor, DeviceEvent
from .scan import BusScan
from .wire import Echo

_LOGGER = logging.getLogger(__name__)

MASK = 255
REREAD_MARGIN = 0.3


def fade_seconds(fade_time: int | None) -> float:
    """IEC 62386-102 fade time code -> seconds (0 = no fade)."""
    if not fade_time:
        return 0.0
    return 0.5 * math.sqrt(2 ** fade_time)


class BusState:
    def __init__(self, bus: Bus, scan: BusScan, *, sweep_period: float = 300.0) -> None:
        self.bus = bus
        self.scan = scan
        self.gear = {g.address: g for g in scan.gear}
        self.monitor = BusMonitor(scan.bus, dict(scan.instance_types()))
        self.levels: dict[int, int | None] = {g.address: g.level for g in scan.gear}
        self.fades: dict[int, int | None] = {g.address: g.fade_time for g in scan.gear}
        self._dtr0: int | None = None
        self.sweep_period = sweep_period
        self._level_listeners: list[Callable[[int], Any]] = []
        self._event_listeners: list[Callable[[Any], Any]] = []
        self._rereads: dict[int, asyncio.TimerHandle] = {}
        self._tasks: list[asyncio.Task] = []
        self._unsubs = [bus.add_echo_listener(self.handle), bus.add_state_listener(self._link_changed)]

    # --- listeners ---------------------------------------------------------------------------

    def add_level_listener(self, cb: Callable[[int], Any]) -> Callable[[], None]:
        self._level_listeners.append(cb)
        return lambda: self._level_listeners.remove(cb)

    def add_event_listener(self, cb: Callable[[Any], Any]) -> Callable[[], None]:
        """Called with DeviceEvent, AbsoluteInput and non-query BusCommand (anyone's)."""
        self._event_listeners.append(cb)
        return lambda: self._event_listeners.remove(cb)

    def _set(self, address: int, level: int | None) -> None:
        if address not in self.levels or self.levels[address] == level:
            return
        self.levels[address] = level
        for cb in list(self._level_listeners):
            cb(address)

    # --- lifecycle ---------------------------------------------------------------------------

    def start(self) -> None:
        self._tasks.append(asyncio.create_task(self._sweep()))

    async def stop(self) -> None:
        # Off the bus first: a link that comes up later must not schedule re-reads on a stopped state.
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        for h in self._rereads.values():
            h.cancel()
        self._rereads.clear()
        for t in self._tasks:
            t.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await t

    def _link_changed(self, up: bool) -> None:
        if up:
            for a in self.levels:
                self.schedule_reread(a, 0.5)

    # --- decoding ----------------------------------------------------------------------------

    def handle(self, echo: Echo) -> None:
        ev = self.monitor.decode(echo)
        if isinstance(ev, BusCommand):
            if echo.bits == 16:
                self._apply(ev)
            if not ev.command.is_query:
                self._emit(ev)
        elif isinstance(ev, (DeviceEvent, AbsoluteInput)):
            self._emit(ev)

    def _emit(self, ev) -> None:
        for cb in list(self._event_listeners):
            cb(ev)

    def targets(self, dest) -> list[int]:
        if isinstance(dest, GearShort):
            return [dest.address] if dest.address in self.gear else []
        if isinstance(dest, GearGroup):
            return [a for a, g in self.gear.items() if dest.group in g.groups]
        if isinstance(dest, GearBroadcast):
            return list(self.gear)
        return []

    def _apply(self, ev: BusCommand) -> None:
        cmd = ev.command
        if isinstance(cmd, gear.DTR0):
            self._dtr0 = cmd.param
            return
        dest = getattr(cmd, "destination", None)
        if dest is None:
            return
        targets = self.targets(dest)
        if isinstance(cmd, gear.QueryActualLevel):
            if ev.answer is not None and ev.answer != MASK and len(targets) == 1:
                self._set(targets[0], ev.answer)
            return
        if isinstance(cmd, gear.QueryFadeTimeFadeRate):
            if ev.answer is not None and len(targets) == 1:
                self.fades[targets[0]] = ev.answer >> 4
            return
        if cmd.is_query:
            return
        if isinstance(cmd, gear.SetFadeTime):
            if self._dtr0 is not None:
                for a in targets:
                    self.fades[a] = min(self._dtr0, 15)
            return
        for a in targets:
            g = self.gear[a]
            if isinstance(cmd, gear.DAPC):
                if cmd.power == MASK:
                    self.schedule_reread(a)
                else:
                    self._set(a, cmd.power)
                    if self.fades.get(a):
                        self.schedule_reread(a)
            elif isinstance(cmd, gear.Off):
                self._set(a, 0)
            elif isinstance(cmd, gear.RecallMaxLevel):
                self._set(a, g.max_level)
            elif isinstance(cmd, gear.RecallMinLevel):
                self._set(a, g.min_level)
            elif isinstance(cmd, gear.GoToScene):
                level = g.scenes.get(cmd.param)
                if level is not None:
                    self._set(a, level)
                self.schedule_reread(a)
            elif type(cmd).__name__ in _LEVEL_CHANGING:
                self.schedule_reread(a)

    # --- re-reading --------------------------------------------------------------------------

    def schedule_reread(self, address: int, delay: float | None = None) -> None:
        """Re-read one light once its fade should be over (debounced per light)."""
        if delay is None:
            delay = fade_seconds(self.fades.get(address)) + REREAD_MARGIN
        old = self._rereads.pop(address, None)
        if old:
            old.cancel()
        loop = asyncio.get_running_loop()
        self._rereads[address] = loop.call_later(delay, lambda: loop.create_task(self.reread(address)))

    async def reread(self, address: int) -> None:
        self._rereads.pop(address, None)
        with contextlib.suppress(LinkDown, NoReply):
            r = await self.bus.send(gear.QueryActualLevel(GearShort(address)))
            if r.raw_value is not None and r.value != MASK:
                self._set(address, r.raw_value.as_integer)

    async def _sweep(self) -> None:
        while True:
            lights = list(self.levels) or [None]
            for a in lights:
                await asyncio.sleep(self.sweep_period / len(lights))
                if a is not None and self.bus.connected:
                    await self.reread(a)


# Commands that change the level without saying to what.
_LEVEL_CHANGING = {"Up", "Down", "StepUp", "StepDown", "OnAndStepUp", "StepDownAndOff",
                   "GoToLastActiveLevel"}
