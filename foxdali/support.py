"""Which Foxtron units and firmware versions the library writes Foxtron-specific memory to (D30).

Standard IEC 62386 commands (addresses, groups, scenes, operating mode, event filters) need no
entry. Memory layouts are Foxtron's own and have changed between firmware versions, so a bank
field is written only where its layout was checked live or confirmed by Foxtron; elsewhere it is
read-only. Firmware is "major.minor" from bank 0.
"""
from __future__ import annotations

RELAY_BANK3 = "relay_bank3"  # run time and safe delay (foxdali.relays)
RELAY_MODE = "relay_mode"  # operating mode 0 / 0x81 (manufacturer-specific) on a DALIrel4
DALI4SW_BANK = "dali4sw_bank"  # push-button local configuration (banks 4-7, foxdali.dali4sw)
MOTION_BANK = "motion_bank"  # occupancy motion control (bank 4 + instance, foxdali.motion)
DALITOUCH = "dalitouch"  # DALItouch 64-bit block configuration (foxdali.dalitouch)

# feature -> unit -> (lowest, highest) firmware, inclusive. Bank 3 of DALIrel1/2/4 was read and
# matched DALIconfig's relay dialog at firmware 1.4 to 4.10 (docs/devices.md, 2026-11-30); DALIrel4
# 2.0 differs (mode in offset 4). Writing uses the standard memory-bank commands on that layout
# (written and read back on a DALIrel4 at 4.10, 2026-12-03).
VERIFIED: dict[str, dict[str, tuple[tuple[int, int], tuple[int, int]]]] = {
    RELAY_BANK3: {"DALIrel4": ((4, 0), (4, 10)), "DALIrel2": ((1, 4), (4, 10)),
                  "DALIrel1": ((1, 4), (4, 10))},
    # Reading the mode was checked on 4.9 and 4.10. Writing it, with the pair's second relay going
    # silent in blinds mode and coming back unaddressed in standard mode (relays.set_mode), was
    # checked on DALIrel4 units at 4.10 and 4.9 (2026-12-03).
    RELAY_MODE: {"DALIrel4": ((4, 9), (4, 10))},
    # DALI4sw banks 4-7: checked live on 4.6, 4.7, 5.2 and DALI4swT 5.4; Foxtron confirmed
    # (2026-11-28) minor updates in 5.x only add fields (5.12 adds offset 167).
    DALI4SW_BANK: {"DALI4sw": ((4, 6), (5, 12)), "DALI4swT": ((5, 0), (5, 4))},
    # DALImiw / DALImiwe occupancy bank 4: read and write tested live on 1.2 (2026-11-25).
    MOTION_BANK: {"DALImiw": ((1, 2), (1, 2)), "DALImiwe": ((1, 2), (1, 2))},
    # DALItouch 64-bit block transfer: read and write verified live on 1.0.2.5 (2026-12-02).
    DALITOUCH: {"DALItouch": ((1, 0), (1, 0))},
}


def _version(text: str | None) -> tuple[int, int] | None:
    try:
        major, minor = (text or "").split(".")[:2]
        return int(major), int(minor)
    except ValueError:
        return None


def can_write(feature: str, unit: str | None, firmware: str | None) -> bool:
    span = VERIFIED.get(feature, {}).get(unit or "")
    v = _version(firmware)
    return bool(span and v and span[0] <= v <= span[1])
