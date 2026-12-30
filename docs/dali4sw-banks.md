# DALI4sw local configuration (memory banks 4–7)

A Foxtron DALI4sw is a DALI-2 control device (IEC 62386-103) with four push-button instances
(301) and, on some models, a temperature input. What an input does by itself, without any
controller ("DALI2+ parameters" in DALIconfig), is stored in one memory bank per input:
**bank 4 + instance number**.

`foxdali.dali4sw` decodes and encodes these banks (`decode`, `encode`, `build_preset`,
`detect_preset`, `InputConfig.describe`), reads and writes them on the bus (`read_input`,
`write_input`, checked against `foxdali.support.DALI4SW_BANK`) and reads or writes an input's
event filter. `write_input` writes only changed slices in writable regions (never touching live
timer/counter offsets 3–6 or undecoded offsets 28–31) and reads back to verify.

Sources: DALIconfig's behaviour and screens, Foxtron's video "DALI4sw pro pokročilé"
(YouTube `fGiUNuOajN4`), Foxtron's example PDFs (foxtron.cz/podpora), live bank reads checked
against FOXsoft project files, and Foxtron's description of the bank (2026-11-28). Foxtron agreed
to publishing this. Fields marked "not decoded" are open questions.

Foxtron on compatibility: a firmware update that raises only the second number (5.11 → 5.12) adds
fields and changes none. Writing the banks from another program is safe for the device: a wrong
write breaks only the input's configuration.

## Bank layout

| Offset | Meaning |
|---|---|
| 0 | last accessible location: 0xA5 (165); 0xA7 on firmware with offsets 166–167 |
| 1 | not decoded (0) |
| 2 | lock byte (0xFF; write 0x55 to unlock, standard 103) |
| 3–4 | current timer value, 100 ms units (SetTimer, event 11) |
| 5–6 | press counter |
| 7 | sequence pointer: the sequence that runs next (0xFF = first) |
| 8–9 | counter compare value: event 12 fires when the press counter reaches it (0 = never) |
| 10, 11 | "Lighting based" slots 1 and 2 (address byte, 0xFF = empty; DALIconfig's defaults 254, 255) |
| 12–23 | first command index for events 1–12, 0xFF = event unused |
| 24–27 | reserved for events 13–16 (0xFF) |
| 28–31 | not decoded (seen as 0); DALIconfig never reads or writes them |
| 32–159 | up to 32 commands of 4 bytes |
| 160–165 | "Lighting based" slots 3–8 |
| 166 | bit 0: the input's LED follows the Lighting based addresses (newer firmware) |
| 167 | bit 0: output state, in RAM (firmware 5.12 and later) |

"Lighting based" (presets 6 and 7): the input watches commands to these addresses on the bus and
keeps its toggle state, and its LED, in step with them. A hallway toggle that switches G1 holds G1
here, so a press after someone else switched G1 off turns it on again instead of off.
`InputConfig.lighting_based` and `led_follows` hold them; `read_input` reads offsets 160 up to the
last accessible location, and leaves them unset if the device does not answer there.

Events, in bank order: 1 After start, 2 Button pressed, 3 Button released, 4 Short press,
5 Long press start, 6 Long press repeat, 7 Long press stop, 8 Double press, 9 Button stuck start,
10 Button stuck stop, 11 Timer reached, 12 Counter comparing.

## Commands

Each command is 4 bytes `b0 b1 b2 b3`. `b0 & 0x3F` is the kind. `b0 & 0xC0 == 0xC0` marks the last
command of an event; `0x40` alone ends a sequence. An event can hold several sequences, and
SetNextSequence picks the one that runs on the next trigger. Bytes after the last list are
leftovers of older configurations: read only what the event table reaches.

| Kind | Command | Bytes |
|---|---|---|
| 0 | no operation | |
| 1 / 2 | 16-bit DALI frame (2 = sent twice) | b1 = fade (below), b2 b3 = the frame |
| 3 / 4 | 24-bit DALI frame (4 = sent twice) | b1 b2 b3 = the frame |
| 5 | SetTimer | b2:b3 = time in 0.1 s |
| 6 | SetNextSequence | b3 = sequence 0–15 |
| 7 | LED control | b2 = on/off, b3 = input |

The address byte of a 16-bit frame follows DALI: `2n` = DAPC to An, `2n+1` = command to An,
`0x80 + 2g (+1)` = group g, `0xFE`/`0xFF` = broadcast.

**Fade byte (b1).** `0` = the light keeps its own fade settings. `0x10 + n` = before the command,
the DALI4sw writes `n` into the light: `DTR0 n`, then SET FADE TIME (0x2E), or SET FADE RATE (0x2F)
for UP/DOWN, each sent twice. **This permanently changes the light's stored fade.** Any controller
that relies on the stored fade (for example a motion scene sent without its own fade) then fades
differently depending on which button was pressed last.

## Presets

DALIconfig's "basic function" fills these lists from a preset. FOXsoft records the preset and
its target in `Comment_BasicFn` (`"3,G6"`, `"Usr,A26"` for a user-edited list, `"0,Bcast"` for none).
Presets seen: 0 none, 1 OFF, 2 RECALL MAX, 3 dimming down (short: DAPC 0; long: DOWN, repeat
DOWN, stop STEP DOWN), 4 dimming up (short: DAPC 254; long: ON AND STEP UP + UP, repeat UP, stop
STEP UP), 5 toggle, 6 dimming with one button, 7 switch.

## Push-button settings (standard 301, per instance)

- Timers, set and queried with the instance commands: short (opcode 0x00 / query 0x0A),
  double (0x01 / 0x0C), repeat (0x02 / 0x0E), stuck (0x03 / 0x0F); short-min and double-min are
  query only (0x0B, 0x0D). Units of 20 ms, stuck in seconds.
- Event filter bits: 1 released, 2 pressed, 4 short press, 8 double press, 16 long press start,
  32 long press repeat, 64 long press stop, 128 stuck. An input reports to a controller (and so to
  Home Assistant) only the events its filter allows.
- Event scheme 2 (device/instance) makes events carry the device's short address and instance
  number; a controller needs it to tell inputs apart. `set_event_filter(..., scheme=2)` sets it
  in the same sequence.
- Foxtron's advice (2026-11-28): let the filter report only what the controller uses. Push
  buttons: short press and long press start/repeat/stop (`REPORT_PRESSES`); not double press,
  which delays every short press by the double-press time. Switches: pressed and released
  (`REPORT_SWITCH`). `presses_for(config)` picks one from what the input does locally.

## Reading a bank

DTR1 = bank, DTR0 = offset, then READ MEMORY LOCATION once per byte; DTR0 counts up after each
read. `read_input` reads the 32-byte header, then only the command slots the event table
reaches, eight bytes per locked sequence so that other clients of a gateway get the bus in
between. Through the foxdali gateway one input takes 7-10 s (checked 2026-11-22 against a bank
dump of the same input).

## Writing a bank

1. Write 0x55 to the lock byte (offset 2).
2. Write the bytes: DTR1 = bank, DTR0 = offset, ENABLE WRITE MEMORY (sent twice), then WRITE
   MEMORY LOCATION per byte.
3. Read back and compare; restore the lock byte.

Any frame on the bus, including event messages from other devices, ends ENABLE WRITE MEMORY
(103 §9.7.3), and the device then ignores the rest silently. Write in short chunks, enable again
before each chunk, and repeat whatever does not read back right. Back up the bank first.
