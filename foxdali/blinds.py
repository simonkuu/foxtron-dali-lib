"""Time-based position for blind motors on DALI relays (DT7), which report nothing back.

The motor runs while its relay got UP or DOWN and stops on OFF (or at its end switch, which the
bus never hears about). Position is worked out from the run time: 100 = fully open (up),
0 = closed (down). It drifts over many partial moves and is exact again after a full run, because
running longer than the travel time pins it to the end.
"""
from __future__ import annotations

from dataclasses import dataclass

UP, DOWN = 1, -1


@dataclass
class Travel:
    up_time: float  # seconds from fully closed to fully open
    down_time: float  # seconds from fully open to fully closed
    position: float = 50.0
    direction: int = 0  # UP, DOWN or 0 (stopped)
    since: float = 0.0  # monotonic time the current run started

    def at(self, now: float) -> float:
        if not self.direction:
            return self.position
        span = self.up_time if self.direction == UP else self.down_time
        moved = (now - self.since) / span * 100 * self.direction
        return max(0.0, min(100.0, self.position + moved))

    def start(self, direction: int, now: float) -> None:
        self.position = self.at(now)
        self.direction, self.since = direction, now

    def stop(self, now: float) -> None:
        self.position = self.at(now)
        self.direction = 0

    def run_time(self, target: float, now: float) -> tuple[int, float]:
        """(direction, seconds) to get from here to `target`; direction 0 if already there."""
        here = self.at(now)
        if abs(target - here) < 0.5:
            return 0, 0.0
        direction = UP if target > here else DOWN
        span = self.up_time if direction == UP else self.down_time
        return direction, abs(target - here) / 100 * span
