"""A configuration backup of one bus, as JSON (D31).

Per control gear: the scan's settings (levels, fade, groups, scenes, colour features, unit),
power-on and system-failure levels, and the raw memory banks 0 to the last one the unit has;
per control device: instance types, event schemes and filters, and the raw memory banks; per
DALItouch panel: its configuration. Raw banks keep what is not decoded yet, so a later restore
(for example onto a replacement unit) has everything. Reading is queries and DTRs only.

A bank is a hex string, two characters per location; "--" marks a location that gave no answer
(not implemented or reserved, such as bank 0 location 1 on every unit).

Every location is one query, about 0.1 s through a network gateway: a DALI4sw has about 740
locations (1-2 minutes), so a bus with ten of them takes half an hour.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime
from typing import Any

from dali.address import DeviceShort, GearShort, InstanceNumber
from dali.device import general as dev
from dali.gear import general as gear

from . import banks, dalitouch
from .scan import BusScan, scan_device, scan_gear

FORMAT = 1
LAST_BANK = 2  # bank 0 offset: the number of the unit's last memory bank


async def _query(bus, cmd) -> int | None:
    r = await bus.send(cmd)
    return None if r.raw_value is None else r.raw_value.as_integer


def bank_hex(data: list[int | None]) -> str:
    return "".join("--" if b is None else f"{b:02x}" for b in data)


async def _banks(bus, kind: str, address: int) -> dict[str, str]:
    """Every memory bank the unit has (bank 0 location 2 names the last one); a bank whose
    location 0 does not answer is left out."""
    out = {}
    bank0 = await banks.read_bank(bus, kind, address, 0)
    if not bank0:
        return out
    out["0"] = bank_hex(bank0)
    last = bank0[LAST_BANK] if len(bank0) > LAST_BANK and bank0[LAST_BANK] is not None else 0
    for b in range(1, min(last, 15) + 1):
        if data := await banks.read_bank(bus, kind, address, b):
            out[str(b)] = bank_hex(data)
    return out


async def snapshot(bus, scan: BusScan, *, touch_panels=(0,), memory: bool = True,
                   progress: Callable[[str], Any] | None = None) -> dict[str, Any]:
    """Back up the units in `scan` (read again now) and the DALItouch panels at `touch_panels`
    (a panel that does not answer is left out). `memory=False` leaves out the raw banks."""
    def step(text: str) -> None:
        if progress:
            progress(text)

    out: dict[str, Any] = {"format": FORMAT, "bus": scan.bus, "created": datetime.now().isoformat(timespec="seconds"),
                           "gear": [], "devices": [], "touch": {}}
    for g in scan.gear:
        step(f"A{g.address}")
        fresh = await scan_gear(bus, g.address)
        if fresh is None:
            continue
        entry = asdict(fresh)
        a = GearShort(g.address)
        entry["power_on_level"] = await _query(bus, gear.QueryPowerOnLevel(a))
        entry["system_failure_level"] = await _query(bus, gear.QuerySystemFailureLevel(a))
        if memory:
            entry["banks"] = await _banks(bus, banks.GEAR, g.address)
        out["gear"].append(entry)
    for d in scan.devices:
        step(f"cA{d.address}")
        fresh = await scan_device(bus, d.address)
        if fresh is None:
            continue
        entry = asdict(fresh)
        a = DeviceShort(d.address)
        entry["instances"] = {
            str(i): {"scheme": await _query(bus, dev.QueryEventScheme(a, InstanceNumber(i))),
                     "filter": await _query(bus, dev.QueryEventFilterZeroToSeven(a, InstanceNumber(i)))}
            for i in fresh.instance_types}
        if memory:
            entry["banks"] = await _banks(bus, banks.DEVICE, d.address)
        out["devices"].append(entry)
    for panel in touch_panels:
        step(f"DALItouch {panel}")
        try:
            config = await dalitouch.read_config(bus, panel, retries=2)
        except dalitouch.TouchError:
            continue
        out["touch"][str(panel)] = config.to_dict()
    return json.loads(dumps(out))  # JSON-native (string keys), the same as a file read back


def dumps(backup: dict[str, Any]) -> str:
    return json.dumps(backup, ensure_ascii=False, indent=1)
