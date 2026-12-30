# Converter discovery (UDP)

Foxtron converters do not announce themselves with mDNS, SSDP or a fixed MAC prefix. DALIconfig
finds them with Foxtron's own UDP search. Recovered from DALIconfig's "FOXnet finder";
Foxtron agreed to publishing it. Implemented in `foxdali.discovery`
(`python -m foxdali discover`).

DALIconfig runs two searches, each one broadcast per network interface, from and to UDP port
**20034** (0x4E42). The converter answers by unicast to the sender's address and port; a probe
from an ephemeral port gets its answer too (DALI2net, 2026-11-22), so `discover()` does not bind
20034 and runs next to DALIconfig.

## NBurn search (NetBurner-based units: DALInet, DALI2net)

Request, 153 bytes (0x99): `"BURN"` + `0x52` ('R'), the rest zero.

Reply, 201 bytes:

| Offset | Bytes | Meaning |
|---|---|---|
| 0x00 | `NETBR\0\0\0` | magic |
| 0x09 | 4 | IP address |
| 0x0D | 4 | netmask |
| 0x11 | 4 | default gateway |
| 0x70 | 6 | MAC address (NetBurner prefix `00:03:F4`, shared with other vendors' products) |
| 0x82 | 4+4+4 | IP / mask / gateway again (configured vs. current?) |
| 0x98 | C string | short module tag, e.g. `_SBL2E` |
| 0x9F | C string | module description, e.g. `SBL2E Dual Serial-to-Ethernet Application` |

DALIconfig then fetches `http://<ip>/aindex.html`, falling back to `index.html`, to identify the
product. A DALI2net's page title is "Foxtron DALI2net Setup". This check matters: NetBurner's
own IPSetup tool uses the same port and probe, so other NetBurner-based products answer too.

## Stm32 search (newer units)

Request, 328 bytes (0x148): `"FOXPC2UN\0\0"`, `u16le 0` at 10, `u16le 0x0148` at 12, `0x52` ('R')
at 14, `u16le` sequence number at 15, `FF×8` at 17, `FF FF` at 25, rest zero, CRC-32 (zlib) of
bytes 0..0x143 as `u32le` at 0x144.

Reply: magic `"FOXUN2PC"`, same length and CRC, type `'E'` (0x45) at 14. Field offsets from
DALIconfig's log of the reply and FOXnet Finder's field names:

| Offset | Bytes | Meaning |
|---|---|---|
| 0x1D | 12 | manufacturer |
| 0x29 | 10 | unit name |
| 0x33 | 1 | number of DALI buses |
| 0x34, 0x35 | 1+1 | firmware version, major.minor |
| 0x36, 0x37 | 1+1 | hardware version, major.minor |
| 0x38 | u32le | serial number |
| 0x3C | 4 | reserved |
| 0x40 | 12 | STM32 unique ID (factory-programmed, one per chip); older firmware only |
| 0x4C | 4 | uptime |
| 0x50 | 1 | password needed |
| 0x8E | 4 | IP address |
| 0x92 | 1 | IP-valid flag |
| 0x93, 0x94 | 1+1 | IP mode (static/DHCP) |
| 0xAB | 1 | MAC override enabled |

FOXnet Finder can override these units' MAC address, which explains Foxtron's "random MAC".
Foxtron (2026-11-30): newer firmware no longer sends the STM32 ID at all. `discover()` therefore
identifies a Stm32 unit by its serial number (design D26). Not checked against a real unit yet (a
DALI2net does not answer this search).

## Which unit answers which search

Not confirmed by Foxtron; inferred from FOXnet Finder 3.0 (downloaded from the DALInet and
DALI2net product pages, 2026-11-30) and the DALI2net that answers NBurn:

- **NBurn:** DALInet and DALI2net built on a NetBurner module (a DALI2net reports
  `SBL2E Dual Serial-to-Ethernet Application`). FOXnet Finder tells the model only from the
  unit's web page (`aindex.html`, then `index.html`; titles containing "dalinet" or "dali2net"),
  and can send a new IP or a basic configuration.
- **Stm32:** DALInet and DALI2net built on Foxtron's own STM32 Ethernet board. FOXnet Finder has
  a settings dialog only for these (device name and DHCP, Ethernet link, password, MAC override,
  and two serial-port modes with presets named "DALInet-modbus", "DALI2net-modbus" and
  "DALI232"), and a "Find only Stm32" option. The reply's bus count tells DALInet (1) from
  DALI2net (2). The current user manuals (v1.2) describe these settings.
- **Neither:** DALI232, DALI232e and DALIusb are serial converters.

Which production years or hardware versions use which board is not known. It does not matter
to `discover()`, which always sends both searches.

## Notes

- Broadcast reaches only the local network segment. A converter in another VLAN must be added by IP.
- NetBurner units are identified by their MAC, Stm32 units by their serial number
  (`Converter.key`, design D26). The NetBurner MAC comes from the module and Foxtron does not
  change it (Foxtron, 2026-11-30); a DALI2net answered with the same MAC on 2026-11-22 and
  2026-11-28. Every converter
  also answers converter item 1 (serial number, [protocol.md](protocol.md)) once connected.
- Factory setting of DALI2net and DALInet: static IP 192.168.1.241. DHCP can be switched on in
  FOXnet Finder, together with a "Device Name".
- On macOS, an unsigned command-line binary's broadcasts are blocked by Local Network privacy;
  unicast probes to a known IP still work.
