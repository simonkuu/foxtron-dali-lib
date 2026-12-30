# DALItouch panel configuration

The DALItouch is Foxtron's 4" touch panel on the DALI bus (unit type 21). Its buttons and
sliders send ordinary DALI commands. Its configuration (screens, controls, names, targets) is not
kept in DALI memory banks: it moves in blocks of Foxtron's own 64-bit frames.

`foxdali.dalitouch` discovers panels (`find_panels`), reads and writes that configuration
(`read_config`, `write_config`, `TouchConfig`, `diff`), converts slider levels on the IEC 62386-102
dimming curve (`dali_curve_to_percent`, `percent_to_dali_curve`), and
`python -m foxdali touch read|write` does it from the command line.

Sources: bus captures of Foxtron's configuration tool reading and writing a panel (firmware
1.0.2.5), checked field by field against the tool's own XML export, and reads and writes by
this library on a real panel checked the same way (every block confirmed, read back equal). Foxtron agreed to publishing this. Bytes marked "not decoded" are kept as
read: a write starts from the panel's own bytes and changes only the decoded fields.

## Frames

Every frame is a 64-bit forward frame, 8 bytes, sent through the converter like any other frame
(message type 1 or 11 with 64 bits) and reported back as type 3/4. Standard DALI devices ignore
the length.

| Byte | Meaning |
|---|---|
| 0 | high nibble: message type; low nibble: panel address 0-15 |
| 1 | bits 0-5: bank; bits 6-7: select (below) |
| 2 | offset in the bank (in a data frame: the offset of its 5 bytes) |
| 3-7 | depends on the type |

| Type | Name | Bytes 3-7 | Sent by |
|---|---|---|---|
| 1 | request | length - 1, `00 00 46 4A` | reader |
| 9 | first | length - 1, magic: `DTch` from the panel, `Fox!` to the panel | sender of the block |
| 5 | data | 5 data bytes (the last frame zero padded) | sender of the block |
| 13 | last | length - 1, number of data frames, status, checksum (2 bytes, big endian) | sender of the block |
| 6 | confirm | as the last frame, status 01 | panel, after a written block |

Checksum: the block's data bytes plus the checksum add up to 0xFFFF (16 bits). Status in the last
frame: FF from the panel; 80 from the writer when more blocks follow, 81 on the final block of a
write.

Select: 1 in every read. In a write: 0 for the basic settings (bank 3), 1 for screens (bank 4),
2 for controls (banks 5 and up). The panel answers and confirms with the select it was sent.

`00 00 46 4A` in a request is copied from Foxtron's tool; its meaning is not known.

## A read

1. START QUIESCENT MODE to all control devices (`FF FE 1D`, sent twice), so buttons and sensors
   stay quiet.
2. For each block: a request; the panel answers with first, data and last frames, about 75 ms
   apart. Nothing is confirmed. A block with a missing data frame or a wrong checksum is asked
   for again.
3. STOP QUIESCENT MODE (`FF FE 1E`, twice).

The basic settings come first: they say how many screens and controls follow.

## A write

The same quiescent wrapper. For each block: first, data and last frames from the writer, then the
panel's confirmation (about 100 ms later). The tool writes every block, in the read order, and
marks the last one with status 81. A write sets the configuration date to the current time.

Other masters (a controller polling lights) may send between the frames; the panel copes. This
library sends each written block as one locked sequence anyway, so a gateway keeps other clients'
frames out of it.

## Blocks

| Block | Bank | Offset | Length |
|---|---|---|---|
| basic settings | 3 | 3 | 75 |
| screen s (0-3) | 4 | 3 + 60·s | 42 |
| control c (0-15) of screen s | 5 + 16·s + c | 3 | 36 |

### Basic settings (bank 3, offset 3)

| Byte | Meaning |
|---|---|
| 0 | not decoded (0x46, "F") |
| 1-4 | program version, one byte each ("1.0.2.5") |
| 5 | number of screens (1-4) |
| 6-9 | number of controls on screens 1-4 |
| 10 | configuration version: high nibble major, low nibble minor (0-15 each) |
| 11 | not decoded |
| 12-47 | configuration name, UTF-8, zero padded |
| 48-52 | configuration date: year - 2000, month, day, hour, minute |
| 53-72 | password of the panel's own settings menu, zero padded |
| 73 | not decoded |
| 74 | colour theme |

### Screen (bank 4)

| Byte | Meaning |
|---|---|
| 0 | number of columns |
| 1 | layout flags (0x82 as the tool writes them) |
| 2-29 | screen name, UTF-8, zero padded |
| 30 | icon of the button that opens the screen |
| 31-41 | not decoded (0) |

### Control (banks 5 and up)

| Byte | Meaning |
|---|---|
| 0 | function (below) |
| 1 | target: the address byte of a 16-bit DALI frame (`2·a` short address a, `0x80 + 2·g` group g, `0xFE` broadcast) |
| 2 | fade: 0x80 + fade time 0-15 sent with the command; 0 = the light's own |
| 3 | scene (go to scene, store to scene) |
| 4 | value 0-254 |
| 5-32 | control name, UTF-8, zero padded |
| 33 | position: high nibble row, low nibble column |
| 34 | size: high nibble rows, low nibble columns (position and size 0 = automatic layout) |
| 35 | icon (255 = none, 0 = bulb, … as in the tool's list) |

Functions: 0 none, 1 push-button off, 2 push-button on, 3 push-button value, 4 push-button go to
scene, 5 toggle off/on (lighting based), 6 dimming slider (lighting based), 7 store actual level
to scene, 8 store value to scene, 9 blinds down (DALIrel4), 10 blinds up (DALIrel4), 11-13
push-button off/on/value (lighting based), 14 slider sending go to scene. "Lighting based"
controls show the target's state.

Names: this library keeps a terminating zero, so a name has at most 27 bytes of UTF-8 (35 for the
configuration name, 19 for the password).

## Open questions

- Basic settings bytes 0, 11 and 73. Byte 73 changed from 0 to 3 when a newer version of the tool
  wrote the panel.
- Whether a single block can be written alone (this library writes all blocks, like the tool).
- The panel's limits: the tool's export says 4 screens and 8 controls per screen for this
  firmware, while the bank layout leaves room for 16. This library refuses more than 8.
