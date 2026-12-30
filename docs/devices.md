# Foxtron devices

What is known about Foxtron's DALI products beyond the IEC 62386 standard, from Foxtron's user
manuals and examples (foxtron.cz, product pages and "Podpora"), their answers (2026-11-28) and
live reads. Foxtron agreed to publishing it.

## Converters

See [protocol.md](protocol.md). DALI2net and DALInet are set up with Foxtron's FOXnet Finder
(IP address, static or DHCP with a "Device Name"); the search protocol is in
[discovery.md](discovery.md). Foxtron's driver for the DALI232 is for an ATEN UC232A USB-RS232
adapter; any adapter with real RS-232 levels and a DTR line should do. The DALIusb needs no driver
on Linux or macOS (CH340/CH341).

## DALI4sw (push-button inputs)

Four inputs, powered from the bus (4 mA). Leads: red DA/DA (either way round), white IN (one per
input), blue COM. Each input's local function is memory bank 4 + input, decoded in
[dali4sw-banks.md](dali4sw-banks.md). Factory functions: IN0 dimming up (preset 4), IN1 dimming
down (preset 3), IN2 one-button dimming (preset 6), IN3 minimum level.

Firmware rule (Foxtron): a higher second number (5.11 → 5.12) only adds; nothing existing
changes. Writing the banks from another program is safe: a wrong write can break the
configuration, never the device.

## DALIrsw (rotary control)

From Foxtron's user manual (version 1.1, firmware 3.2 and later), and checked on a real unit
(firmware 3.3, 2026-12-30). A DALI-2 control device for a flush box, powered from the bus (4 mA),
set up in DALIconfig. Its events (event filter bit in brackets) carry a type in data bits 9-6
and, for turning, the step count 1-63 in bits 5-0:

| Bits 9-6 | Event |
|---|---|
| 0000 / 0001 | turned left / right (bit 0) |
| 0010 / 0011 | turned left / right with the knob pressed (bit 0) |
| 0100, data 0 / 1 | released (bit 1) / pressed (bit 2) |
| 0100, data 2 | short press (bit 3) |
| 0100, data 3 / 4 | long press start / stop (bit 4) |

Observed on a factory-state unit (firmware 3.3): bank 0 reports last accessible bank `4`; bank 2
carries `"Foxtron"`, `"DALIrsw"`, unit code `0x0b` (11). It has 1 instance (`IN0`) with
**instance type 0** (generic — not push-button type 1), 8-bit resolution, enabled by default,
default `EventScheme = 0` and `EventFilterL = 8` (short press). Out of the box (`application
controller active`), turning sets extended fade time (`DTR0(17)`) and streams `ArcPower(broadcast)`
every ~100 ms; pressing emits the 24-bit event `0x808102` (scheme 0, type 0, `0x02` = short
press) followed by broadcast `ArcPower(OFF/254)` or `RecallMaxLevel`. The integration does not
decode DALIrsw rotary events yet.

Memory banks (read on fw 3.3, 2026-12-30):
- Bank 1 and Bank 3 are empty headers (`02 00 ff`).
- Bank 4 holds all configuration (24 bytes, `0x00–0x17`; factory dump:
  `17 00 ff ff fe ff 00 fe 55 fe fe ff 80 ff 05 00 b7 11 b7 ff 00 ff 05 01`):
  - `0x17`: **backlight LED** (`0x00` off, `0x01` on) — verified live on fw 3.3 (written `0x00` →
    LED turned off; reverted to `0x01`).
  - Observed matches with factory bus traffic (unconfirmed by Foxtron): `0x03` target (`0xff`
    broadcast), `0x08` min level (`0x55` = 85), `0x09` max level (`0xfe` = 254), `0x0f` press
    extended fade (`0x00`), `0x11` turn extended fade (`0x11` = 17), `0x16` long-press command
    (`0x05` = `RecallMaxLevel`). Remaining offsets need Foxtron's bank table.

## DALIrel1, DALIrel2, DALIrel4 (relays)

IEC 62386-208 (device type 7). The relay follows a virtual light level through the four
standard switching thresholds (up switch-on/off, down switch-on/off, 0-254 or MASK), set and
queried with the standard commands. A DALIrel2 or DALIrel4 has one short address per relay,
all with the same serial number.

Bank 3 (from DALIconfig's relay dialog; checked on DALIrel1,
DALIrel2 and DALIrel4 units at firmware 1.4 to 4.10, 2026-11-30):

| Offset | Meaning |
|---|---|
| 0 | last accessible location, 5 |
| 3 | which relay of the unit this address is, from 0 (DALIconfig shows it plus 1, "Relay position") |
| 4 | "Run time": the longest blind travel, seconds (0-255; 255 = not set) |
| 5 | "Safe delay": pause before reversing, in 10 ms (DALIconfig: 200-2550 ms; 255 = not set) |

Relay mode ("Standard" or "Blinds"): a DALIrel1 or DALIrel2 is always standard, a DALIrelJ
always blinds. A DALIrel4 from firmware 2.0 can be either; the mode is the standard
operating mode (IEC 62386-102), 0 standard and 0x81 blinds. Firmware 2.0 kept it in bank 3
offset 4 instead (0 or 0x81). DALIconfig shows run time and safe delay only in blinds mode.
Checked against DALIconfig's screen on a DALIrel4 at firmware 4.9 in blinds mode: bank 3 offsets
3-5 = 2, 36, 20 and operating mode 0x81 showed as relay position 3, run time 36 s, safe delay
200 ms, Blinds (2026-12-01).

`foxdali.relays` reads these and writes the mode, run time and safe delay on the units and
firmware listed in `foxdali.support` (D30); each write is read back. Bank 3's lock byte reads 0xFF,
does not take a write, and the bank takes writes without unlocking (DALIrel4 at 4.10).

Blinds mode is per relay pair, positions 0+1 and 2+3 (DALIconfig: 1+2 and 3+4), so one unit can
drive two blinds, or one blind and two plain relays. The mode is set on the pair's first relay;
the second relay then stops answering at its address. When the first relay returns to standard
mode, the second comes back **without a short address** (its other settings kept) and needs
commissioning; DALIconfig says "To find the address of the new relay, run the Read All DALI
operation!". `relays.set_mode` does that commissioning to the old address, after checking that no
other unaddressed gear is on the bus (checked on a DALIrel4 at 4.10 and 4.9, 2026-12-03; accepted
if the second relay comes back with its address instead). The second relay comes back **switched
on** (level 254 on 4.9) and the first keeps its level, so on a wired blind both directions would be
powered: `set_mode` sends OFF to the first relay before the change (stop, in blinds mode) and,
right after it, OFF to both relays (the returning one through broadcast unaddressed). A DALIrel4
does not answer QUERY VERSION NUMBER.

## DALIrelJ (one blind)

Blind mode is fixed. Standard commands: OFF stops, UP opens, DOWN closes. Two settings of its
own, "Run time" (the longest travel, a little more than the slower direction) and "Safe delay"
(pause before reversing, usually 300-400 ms), in bank 3 as on the other relays (above; from
DALIconfig, not checked on a DALIrelJ). The integration's covers estimate the position from
run time themselves (`foxdali.blinds`).

## DALIdim (phase dimmer)

IEC 62386-204 (device type 4) for R, L and C loads, up to 2 A. It answers the standard DT4
queries (dimmer status shows which edge is running), but its features byte is 0, so it does not
offer the standard way to choose the edge. The edge is in bank 3, offset 3:

| Value | Dimming mode |
|---|---|
| 0 | automatic: the dimmer detects the load when switched on |
| 1 | leading edge (resistive or inductive load) |
| 2 | trailing edge (resistive or capacitive load) |

Found on 2026-12-01 by switching the mode with the two front-panel buttons (hold both: the P/D
LED blinks 1× trailing, 2× leading, 3× automatic, then moves on; see the user manual) and reading
the bank after each step, then setting it back over DALI: unlock (0x55 to offset 2), ENABLE WRITE
MEMORY, WRITE MEMORY LOCATION, lock again (0xFF). DALIconfig never reads this bank. A change made
on the panel while the load was on showed on the bus only after the next change; a change written
over DALI showed at once. Bank 3 offset 0 is 7; offsets 4-7 read 0xFF, meaning not known.

Other DT4 answers (firmware 3.9): QUERY DIMMER TEMPERATURE gives °C + 40 (77 = 37 °C, as DALIconfig
shows it), QUERY FAILURE STATUS works, and the RMS voltage, current, power and load rating
queries answer 0xFF (not measured). DALIconfig's DALIdim screen shows no edge setting.

## DALIpir3 (presence and light sensor)

Memory bank 5, offsets 7-8: "Desired level 1", the target illuminance, 16 bits, high byte first
(Foxtron example 1, "Konfigurace zápisu do Memory Bank"). Its occupancy and light banks follow
the same layout as the DALImiw's: [sensor-banks.md](sensor-banks.md).

## DALImiw / DALImiwe (motion and light sensor)

Bank 4 + instance: the occupancy instance's "DALI2+ motion control" (presence and absence levels,
times, fades, scene responses) and the light instance's "DALI2+ ambient light control" (desired
lux levels, groups, daylight ratios), in [sensor-banks.md](sensor-banks.md). The library reads
neither bank yet. Light-sensor instance: lux in events (type 4), see design D15.

## Bank 0 (identification)

Read from three units on 2026-11-28: the last accessible location is 20 (0x14), so bank 0 ends
with the hardware version; the IEC 62386 version bytes are not there. GTIN (bytes 3-8) is zero.
The identification number (bytes 11-18) holds a 16-bit number in its last two bytes, a serial
number.

| Unit | Last bank | Firmware | Hardware |
|---|---|---|---|
| DALI4sw (control device) | 7 | 4.7 | 6.0 |
| DALImiw (control device) | 5 | 1.2 | 1.0 |
| DALIpwm15 (control gear) | 2 | 2.1 | 6.0 |

The DALI4sw at firmware 4.7 has the bank layout up to offset 165 (no LED or output-state byte).

## Bank 2 (unit type)

Foxtron has no GTIN numbers yet (planned from 2027), so bank 0 does not tell the model. Bank 2
does, on control gear and control devices alike. Found in DALIconfig (it names the unit from this bank,
and its "It is not a Foxtron unit!" check uses it), then checked
against the bank-2 dumps a FOXsoft project stores for each control device and relay (every code
matched its name) and by reading a DALIpwm15 and a DALIdim live (2026-11-30).

| Offset | Meaning |
|---|---|
| 0 | last accessible location: 44 on most units, 26 on DALIrel4 |
| 2 | lock byte, 0xFF |
| 3-12 | manufacturer, ASCII, zero-padded: `Foxtron`. DALIconfig accepts the unit as Foxtron only if this reads "foxtron" (case-insensitive) |
| 13-22 | unit name, ASCII, zero-padded: `DALI4sw`, `DALIpwm15`, … |
| 23 | unit code (table below); DALIconfig uses it only if byte 3 is `F` and the bank reaches offset 23 |
| 24 | 0 on every unit seen; DALIconfig's reader can return it, but no screen uses it |
| 28 | bus current in 0.5 mA ("x mA" in DALIconfig): 6-8 on DALI4sw and DALI4swT (3-4 mA), 20 on DALImiw (10 mA), 3 on relays |
| 29-44 | text, ending at `@` or 0xFF; `@` and spaces on the units seen. The reader can return the 8 bytes after an `@`, but no screen uses them |

Unit codes (DALIconfig's table): 0 DALI device, 1 DALImiw30, 2 DALIpir20, 3 DALIpir, 4 DALIlux,
5 DALI4sw, 6 DALIdim, 7 DALIrel4, 8 DALI4in, 9 DALI4swT, 10 DALIvin, 11 DALIrsw, 12 DALIcus,
13 DALIcuse, 14 DALIpir1, 15 DALIpir2, 16 DALIpir3, 17 DALItime, 18 DALImiwe, 19 DALI4out,
20 DALImiw, 21 DALItouch, 22 DALIrel1, 23 DALIrel2, 24 DALIrelJ, 25 DALI10V2, 26 DALI10V4,
27 DALIrep, 28 DALIpwm, 29 DALIpwm15, 30 DALI4io, 31 DALI8btnA, 32 DALI8btnB, 204 DALIdim_,
255 unknown unit.

Units from other makers have no bank 2 (or garbage in bank 0), so a missing or non-Foxtron bank
2 means "not a Foxtron unit", not an error.
The scan reads it for every unit (`Gear.unit`, `Device.unit`, design D27).

## Other banks seen

Which banks each unit has, from the same dumps and live reads; the content beyond the header is
decoded only where linked. Sizes are the last accessible location + 1, read live on 2026-12-01
(the DALIpwm15 was not read that day). Every Foxtron unit read also answers bank 1, but with the
header only (last location 2), so bank 1 exists and is empty. Bank 0 is 21 bytes, bank 2 45
(27 on the DALIrel4 at firmware 4.9).

| Unit | Banks | Bytes in all | Notes |
|---|---|---|---|
| DALIpwm15 | 0, 2 | – | No configuration bank: its settings are the standard DT6 ones. |
| DALIdim | 0-3 | 77 | Bank 3 (8 bytes): dimming mode at offset 3 (DALIdim above); offsets 4-7 not known. |
| DALIrel1, DALIrel2, DALIrel4 | 0-3 | 75 (DALIrel4 57) | Bank 3 (6 bytes): relay position, run time, safe delay (relays above). |
| DALI4sw | 0-7 | 737 | Banks 4-7 (166 bytes each): [dali4sw-banks.md](dali4sw-banks.md). Bank 3 has no data bytes. |
| DALI4swT | 0-8 | 797 | Banks 4-7 as DALI4sw. Bank 8 (60 bytes) is the temperature input (instance 4) with a built-in thermostat: [below](#dali4swt-thermostat-bank-8). |
| DALImiw, DALImiwe | 0-5 (DALImiwe 0-4) | 176 (DALImiwe 122) | Bank 4 + instance (49 and 54 bytes): [sensor-banks.md](sensor-banks.md). The DALImiwe's bank 0 says its last bank is 3, yet bank 4 answers: probe the banks, do not trust that byte. |

## DALI4swT thermostat (bank 8)

The temperature input has a thermostat that switches one DALI address by itself. From
DALIconfig's "Ambient temper. control" dialog, checked on six DALI4swT at firmware 5.4
(2026-11-30). Temperatures are
signed 16-bit, high byte first, in 0.1 °C.

| Offset | Meaning |
|---|---|
| 0 | last accessible location, 59 |
| 3-4 | measured temperature, the same value as the input's events (DALIconfig does not show it) |
| 5 | thermostat on (non-zero) |
| 6-7 | desired temperature, comfort |
| 8-9 | desired temperature, saving |
| 10 | hysteresis, 0.1 °C (DALIconfig: 0-25 °C) |
| 11 | what it switches. Before firmware 5.4: a group, 0-15 (0xFF none). From 5.4: a DALI address byte (0AAAAAA1 short address, 100GGGG1 group, 0xFF broadcast) |
| 12-27 | response to scenes 0-15: 0 off, 1 comfort, 2 saving, 0xFF no change |
| 28-59 | sensor table, 16 temperatures (two bytes each): value / 10 - 37.6 °C, for 16 fixed resistances of the probe ("Table for R=" in DALIconfig) |

A relay at the target address heats. The forwarding rules a FOXsoft installation made for such
thermostats pass on only OFF and RECALL MAX LEVEL, so those are most likely the commands it
sends (not seen on the bus yet). A controller that also drives the relay should turn the
thermostat off (offset 5 = 0, or recall a scene whose response is "off"). With offset 5 = 0 the
input keeps reporting the temperature every 5 s (checked on six units, 2026-11-30).

## Not known yet

DALIdim bank 3 offsets 4-7 and DALI4sw input bytes 28-31 (DALIconfig never touches them), the settings of the
older eDALI DALIpir and DALIlux ([sensor-banks.md](sensor-banks.md)), and a check of the DALIpir3
and DALIrelJ layouts on real units. Foxtron will send its bank tables after a clean-up
(2026-11-28).
