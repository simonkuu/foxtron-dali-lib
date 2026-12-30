"""Forwarding: repeat control-gear commands seen on one bus on another (FOXsoft's forwrules).

A rule matches a 16-bit command to one address (short, group or broadcast) on a source bus
whose command number is in a range (-1 = direct arc power, 0-31 = the plain standard commands),
and sends the same command to a target address on a target bus. Configuration commands
(32-129, send-twice), queries and special commands are never forwarded.

Every command on the source bus counts, whoever sent it: wall buttons, FOXsoft, HA. Loops
(bidirectional pairs such as b0 G2 <-> b1 G2) are cut by remembering what we forwarded: the
echo of a forwarded frame on its target bus is not forwarded again.

Rules are plain data (`RuleSet.to_dict()` / YAML), with no HA dependency, so the same rules
could run in the gateway later (design decision D24).
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import asdict, dataclass, field
from typing import Any

from dali.command import Command
from dali.frame import ForwardFrame

from .bus import Bus, LinkDown, NoReply
from .wire import Echo

_LOGGER = logging.getLogger(__name__)

SCHEMA_VERSION = 1
DIRECT = -1  # direct arc power (DAPC)
MAX_COMMAND = 31  # plain standard commands; 32+ are config/queries
LOOP_WINDOW = 2.0  # seconds an outgoing forwarded frame is remembered


def parse_address(text: str) -> tuple[str, int]:
    """'A50' -> ('A', 50), 'G2' -> ('G', 2), 'broadcast' -> ('BC', 0)."""
    t = text.strip().upper()
    if t in ("BC", "BROADCAST"):
        return "BC", 0
    kind, num = t[:1], t[1:]
    if kind in ("A", "G") and num.isdigit() and int(num) < (64 if kind == "A" else 16):
        return kind, int(num)
    raise ValueError(f"Not a DALI gear address: {text!r}")


def format_address(kind: str, num: int) -> str:
    return "broadcast" if kind == "BC" else f"{kind}{num}"


def address_byte(kind: str, num: int, selector: int) -> int:
    if kind == "A":
        return num << 1 | selector
    if kind == "G":
        return 0x80 | num << 1 | selector
    return 0xFE | selector


def decode_address(byte: int) -> tuple[str, int] | None:
    """Address byte of a 16-bit forward frame -> (kind, number), None for special commands."""
    if not byte & 0x80:
        return "A", byte >> 1 & 0x3F
    if byte & 0xE0 == 0x80:
        return "G", byte >> 1 & 0x0F
    if byte >> 1 == 0x7F:
        return "BC", 0
    return None


@dataclass
class Rule:
    source_bus: str
    source: str  # "A50", "G2", "broadcast"
    target_bus: str
    target: str = ""  # default: same address as source
    commands: tuple[int, int] = (DIRECT, 10)  # inclusive range, -1 = direct arc power
    enabled: bool = True
    owner: str = "user"  # "foxsoft" for imported rules
    name: str = ""

    def __post_init__(self) -> None:
        self.commands = (int(self.commands[0]), int(self.commands[1]))
        self._src = parse_address(self.source)
        self._trg = parse_address(self.target or self.source)
        lo, hi = self.commands
        if not DIRECT <= lo <= hi <= MAX_COMMAND:
            raise ValueError(f"Command range {lo}..{hi} outside {DIRECT}..{MAX_COMMAND}")
        if self.source_bus == self.target_bus and self._src == self._trg:
            raise ValueError("A rule cannot forward an address to itself")

    def matches(self, bus: str, kind: str, num: int, command: int) -> bool:
        lo, hi = self.commands
        return self.enabled and bus == self.source_bus and (kind, num) == self._src and lo <= command <= hi

    def target_frame(self, selector: int, data: int) -> int:
        return address_byte(*self._trg, selector) << 8 | data

    def to_dict(self) -> dict[str, Any]:
        d = {k: v for k, v in asdict(self).items() if not k.startswith("_")}
        d["commands"] = list(self.commands)
        if not d["target"]:
            del d["target"]
        if not d["name"]:
            del d["name"]
        return d


@dataclass
class RuleSet:
    rules: list[Rule] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> RuleSet:
        if not data:
            return cls()
        version = data.get("version", SCHEMA_VERSION)
        if version != SCHEMA_VERSION:
            raise ValueError(f"Unsupported forwarding rules version {version}")
        return cls([Rule(**r) for r in data.get("rules") or []])

    def to_dict(self) -> dict[str, Any]:
        return {"version": SCHEMA_VERSION, "rules": [r.to_dict() for r in self.rules]}


class Forwarder:
    def __init__(self, buses: dict[str, Bus], rules: RuleSet | None = None) -> None:
        self.buses = buses
        self.rules = rules or RuleSet()
        self.enabled = True
        self.forwarded = 0
        self.failed = 0
        self.listeners: list = []  # called after each forwarded or failed frame
        self._recent: dict[tuple[str, int], list[float]] = {}
        self._queues: dict[str, asyncio.Queue] = {}
        self._tasks: list[asyncio.Task] = []
        self._unsubs: list = []

    def start(self) -> None:
        for name, bus in self.buses.items():
            self._unsubs.append(bus.add_echo_listener(lambda echo, name=name: self.handle(name, echo)))
            q: asyncio.Queue = asyncio.Queue()
            self._queues[name] = q
            self._tasks.append(asyncio.create_task(self._worker(name, q), name=f"foxdali forward {name}"))

    async def stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        for t in self._tasks:
            t.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await t
        self._tasks.clear()

    def handle(self, bus: str, echo: Echo) -> None:
        if echo.bits != 16 or echo.answer is not None:
            return
        if echo.ours and self._consume_recent(bus, echo.data):
            return
        if not self.enabled:
            return
        addr = decode_address(echo.data >> 8)
        if addr is None:
            return
        selector = echo.data >> 8 & 1
        data = echo.data & 0xFF
        command = data if selector else DIRECT
        if command > MAX_COMMAND:
            return
        for rule in self.rules.rules:
            if rule.matches(bus, *addr, command) and rule.target_bus in self._queues:
                frame = rule.target_frame(selector, data)
                self._recent.setdefault((rule.target_bus, frame), []).append(time.monotonic())
                self._queues[rule.target_bus].put_nowait(frame)

    def _consume_recent(self, bus: str, frame: int) -> bool:
        times = self._recent.get((bus, frame))
        now = time.monotonic()
        while times and now - times[0] > LOOP_WINDOW:
            times.pop(0)
        if not times:
            self._recent.pop((bus, frame), None)
            return False
        times.pop(0)
        return True

    async def _worker(self, name: str, q: asyncio.Queue) -> None:
        bus = self.buses[name]
        while True:
            frame = await q.get()
            cmd = Command.from_frame(ForwardFrame(16, frame))
            try:
                await bus.send(cmd)
                self.forwarded += 1
            except (LinkDown, NoReply) as err:
                self.failed += 1
                _LOGGER.warning("forwarding %s to %s failed: %s", cmd, name, err)
            for cb in list(self.listeners):
                cb()
