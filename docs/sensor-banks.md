# Sensor memory banks (DALImiw, DALImiwe, DALIpir3)

Foxtron's DALI-2 sensors keep their own logic in memory bank 4 + instance, like the DALI4sw: an
occupancy instance (IEC 62386-303, instance type 3) can switch its luminaire group by itself
("DALI2+ motion control"), and a light instance (type 4) can regulate a group to a lux level
("DALI2+ ambient light control"). `foxdali.motion` decodes, encodes, reads and writes occupancy
banks (`decode`, `encode`, `read_motion`, `write_motion`, checked against
`foxdali.support.MOTION_BANK`), skipping read-only live offsets 3–6 and slave offsets 35–38.
Light-instance banks are documented below for when constant-light regulation is added.

Sources: DALIconfig's occupancy and light instance dialogs and its help text, read against
DALIconfig's own screens and live reads of DALImiw and DALImiwe units, with write tests
(2026-11-25). DALIconfig reads fixed offsets for every unit with such an instance, so the layout
applies to the DALIpir3 too; Foxtron's example 1 ("Konfigurace zápisu do Memory Bank": DALIpir3
bank 5, offsets 7-8 = desired level 1) agrees with the light table. Not checked on a DALIpir3.

Write like any bank: unlock (0x55 to offset 2), ENABLE WRITE MEMORY and WRITE MEMORY LOCATION in
short chunks (any bus frame cancels the write enable), read back, restore the lock byte. The
firmware uses a new value at once. Never write the live-state offsets (occupancy 3-6).

## Occupancy instance (49 bytes)

| Offset | Meaning |
|---|---|
| 0 | last accessible location, 0x30 |
| 2 | lock byte (0xFF; write 0x55 to unlock) |
| 3, 4 | motion state: input, state (read-only) |
| 5, 6 | motion state timer, high byte first, 0xFFFF = idle (read-only) |
| 7 | bit 7 motion control on; bits 0-6 mode: 0 disable, 1 enable, 2 enable (only OFF) |
| 8 | presence level (arc power level) |
| 9 | absence level |
| 10 | fade time on (standard fade time code; 0xFF = not set) |
| 11 | presence time: 0 = 5 s, n = n × 30 s (DALIconfig offers up to 60 min) |
| 12 | fade time to absence |
| 13 | absence time, as presence time; 0xFE = "absence-off", other values above 120 = never off |
| 14 | fade time to off |
| 15 | dead time after a manual off, Foxtron time code (below) |
| 16 | sensitivity, % (0 on the DALImiwe, which has no setting) |
| 17 | LED: 0 auto, 1 always off, 3 always on |
| 18-33 | response to GO TO SCENE 0-15 on the luminaire group: action code (below), 0xFF = none |
| 34 | luminaire group 0-15, 0xFF = none |
| 35-38 | extra (slave) motion sensors: 35 bit 7 flag, bits 0-6 the first sensor's short address; 36 its instance; 37 count; 38 state |
| 39 | bit 7: only when dark ("conditioned by illumination"); bits 0-6 the light sensor's short address |
| 40 | the light sensor's instance |
| 41, 42 | night threshold, lx, high byte first |

Scene action codes: 0 disable, 1 enable, 2 enable only OFF, 3 simulate movement, 4 end of
presence (start of absence), 5 end of absence (start of off), 6 end of dead time, 7 start of
presence, 8 presence in progress, 9 absence in progress.

Foxtron time code: 0-60 seconds; 61-118 = (v − 58) × 30 s (to 30 min); 119-148 = (v − 88) min
(to 60 min); 149-202 = (v − 142) × 10 min (to 10 h); 203-210 = (v − 192) h (to 18 h); 0xFF
infinite.

## Light instance (54 bytes)

Constant-light regulation of a main group and up to two side groups. The lux value is not in the
bank: it is the instance's input value (events or QUERY INPUT VALUE), measured only while the
instance is enabled.

| Offset | Meaning |
|---|---|
| 0 | last accessible location, 0x35 (DALIconfig shows desired level 2 only above 0x30) |
| 2 | lock byte |
| 5 | ambient light control on (non-zero) |
| 6 | input resolution, bits (10-16) |
| 7, 8 | desired level 1, lx, high byte first |
| 9 | control speed, 0 slow to 7 fast |
| 10 | switch-on level: 0 minimum, 1 maximum, 2 calculated, 3 flying |
| 11 | bit 7 dimming off allowed, bit 6 dimming on allowed |
| 12 | bits 0-6: dimming-off delay, minutes (1-120) |
| 13 | dimming-off threshold, % = 100 + v × 1.5625 (100-300 %) |
| 14-29 | response to GO TO SCENE 0-15 on the main group: action code (below), 0xFF = none |
| 30 | main luminaire group (Gmain) 0-15, 0xFF = none |
| 31, 32 | maximum illuminance by Gmain, lx |
| 33 | light device minimum level |
| 34 | side group 1 (Gside1), 0xFF = not used |
| 35, 36 | daylight ratio Gside1, % = v × 100 / 256 |
| 37, 38, 39 | illumination ratio Gmain/Gside1, Gside1/Gmain, Gside1/Gside2, % = v × 100 / 256 |
| 40 | side group 2 (Gside2), 0xFF = not used |
| 41, 42 | daylight ratio Gside2 |
| 43, 44, 45 | illumination ratio Gmain/Gside2, Gside2/Gmain, Gside2/Gside1 |
| 46 | light correction, factor v / 128 (128 off, 255 = 2×) |
| 47, 48 | desired level 2, lx |
| 49, 50, 51 | "current directs" for Gmain, Gside1, Gside2 |
| 52, 53 | switch-on level when changing from desired level 1 to 2 and from 2 to 1 (codes as offset 10) |

Scene action codes: 0 stop regulation, 1 start regulation at level 1, 2 stop regulation and switch
off, 3 start and set level 1, 4 start regulation at level 2, 5 start and set level 2 (4 and 5
only on banks that have desired level 2).

Desired level 1 and maximum illuminance had the same value on every unit read; a test write of
501 to offsets 7-8 showed up in DALIconfig as desired level 1 (2026-12-01). The LED values were
checked the same day by looking at the sensor.

## Older DALIpir and DALIlux

DALIconfig keeps the original DALIpir and DALIlux in a separate table for eDALI units, Foxtron's
earlier extended DALI with addresses C0-C7 / eA0-eA63, and gives them their own screens (presence
and absence values, desired level in lx, threshold, delay, dusk-dawn control). The library does
not speak eDALI, so their settings are not decoded.
