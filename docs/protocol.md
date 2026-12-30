# Converter protocol

Foxtron publishes the protocol of its DALI converters: "Komunikační protokol", version 1.10,
for firmware 4.1 and later, valid for DALI232, DALI232e, DALInet and DALI2net. The DALIusb
product page links the same document, and Foxtron confirmed (2026-11-30) that DALIusb, DALI232,
DALInet and DALI2net speak the same protocol.

- Czech: <https://www.foxtron.cz/images/ke_stazeni/KomunikacniProtokol/DALI232-komunikacni-protokol.pdf>
- English: <https://www.foxtron.cz/images/ke_stazeni/KomunikacniProtokol/DALI232-communication-protocol.pdf>

This page is a summary of what `foxdali` uses, with notes from the wire. The document is the
reference. Implemented in `foxdali.wire` and `foxdali.bus`.

## Links

| Converter | Link | Settings |
|---|---|---|
| DALI2net | TCP | port 23 = bus 1, port 24 = bus 2; default IP 192.168.1.241 (static, DHCP optional) |
| DALInet | TCP | port 23; default IP 192.168.1.241 |
| DALI232 | RS-232 (D-SUB DE-9) | 19200 baud, 8 data bits, even parity, 1 stop bit, no flow control, **DTR on**: the unit is powered from DTR (5-12 V) |
| DALIusb | USB-C, virtual serial port (CH340/CH341 chip) | as DALI232; has its own switchable 128 mA bus supply |
| DALI232e | TTL UART module (2.54 mm pins) | as DALI232 |

One client per port. A second TCP client knocks the first off; the gateway (`foxdali.gateway`)
shares a port.

## Frames

A frame is SOH (0x01), the data as hex ASCII (two characters per byte, `0-9`, `A-F`), a checksum
byte as hex ASCII, ETB (0x17). The checksum is the one's complement of the data bytes' sum,
modulo 0x100. Byte 0 of the data is the message type. The converter buffers 16 messages.

A signed frame (STX, two hex characters of the sender's sign, then the frame) is not in the
document: daliproxy and the gateway add the sign to route replies to type-11 commands.

## Message types

| Type | Direction | Data | Meaning |
|---|---|---|---|
| 1 | to converter | `01 prio bits data…` | send a DALI frame (1-64 bits, most significant byte first); echoed as 3/4 |
| 11 | to converter | `0B prio bits data… flags` | the same, echoed as 13/14 so the sender can tell its own frames; flag 0x02 = part of a sequence |
| 3 | from converter | `03 bits data… 08 answer` | a frame seen on the bus and its answer (also on a framing error) |
| 4 | from converter | `04 bits data…` | a frame seen on the bus, no answer |
| 13, 14 | from converter | as 3, 4 | the same, for frames sent with type 11 |
| 5 | from converter | `05 code` | special event, sent by itself (below) |
| 6 | to converter | `06 item` | read a converter item (below) |
| 7 | from converter | `07 item hi lo` | the item's 16-bit value |
| 8 | to converter | `08 item hi lo` | write a converter item |
| 9 | from converter | `09 item hi lo result` | write acknowledged: 0 done, 1 read-only, 2 out of range |
| 10 | to converter | `0A 00` | end of a sequence (we send `0A` alone; the converter accepts it) |
| 12 | to converter | as 1 | send without the usual pause between frames (service use only) |
| 254, 255 | both | | firmware upload (bootloader) |

Priority: 0 = chosen by the converter, 1 (highest) to 5.

### Type 5 codes

| Code | Meaning |
|---|---|
| 0 | valid bus voltage |
| 1 | bus voltage lost (no supply, or the bus is shorted) |
| 2 | mains voltage on the bus |
| 3 | a faulty supply, or a plain voltage source that cannot power a DALI bus |
| 4 | the buffer of frames to send is full |
| 5 | checksum error |
| 6 | invalid command |

Code 4 was seen on the wire twice in a row during heavy traffic (2026-11-24, `05 04`).

### Converter items (types 6-8)

| Item | Read | Write | Meaning |
|---|---|---|---|
| 1 | 0-65535 | | serial number |
| 2 | | | firmware version, high.low (258 = "1.2") |
| 3 | 0-3 | | bus power: 0 ok, 1 lost or shorted, 2 mains on the bus, 3 unsuitable supply |
| 4 | 0-16 | 0 | frames in the buffer; writing 0 clears it |
| 5 | | | hardware version, high.low |
| 6 | 0-1 | 0-1 | 1 = no checksum check |
| 253, 254 | | | flash size, bootloader version (bootloader only) |
| 255 | | 0x424C | switch to the bootloader |

Checked on a DALI2net (2026-11-28): items 1, 2, 3 and 5 answer on both ports, and each port has
its own serial number (two consecutive numbers), firmware 4.6, hardware 8.2. A DALI2net is
two converters in one box. A DALIusb (firmware 4.7, 2026-12-17) answers items 1 and 5
with 0xFFFF: it has no serial number and no hardware version. `foxdali.bus` keeps both None
and stops asking for them.

`foxdali.bus` asks for items 1, 2, 5 and 3 after connecting and with each keepalive (items 1, 2
and 5 only until they have answered), and follows type 5 codes 0-3 as the bus power state. Type-6
queries and their answers stay between client and converter; they put nothing on the DALI bus.
Through the gateway, item 4 is answered by the gateway itself (each client's own queue length);
other items go to the converter, and the answers (type 7) and type 5 messages reach every client.

Not used: Modbus. DALI2net, DALInet and DALI232 also speak Modbus TCP or RTU at the same time,
to set levels, fade time and DT8 colour by register (map in the converters' user manuals).
