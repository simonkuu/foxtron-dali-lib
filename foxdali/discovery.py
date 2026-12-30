"""Find Foxtron converters on the local network with Foxtron's UDP search (docs/discovery.md).

`discover()` broadcasts DALIconfig's two probes to UDP port 20034 and collects the replies:
- NBurn (NetBurner-based units: DALInet, DALI2net). Any NetBurner product answers this probe,
  so each reply is checked against the unit's web page title ("Foxtron DALI2net Setup").
- Stm32 (newer units). Format from DALIconfig and FOXnet Finder, not checked against a real unit
  yet. The reply carries the unit name, bus count, versions and a serial number, which identifies
  the unit (its MAC can be overridden; newer firmware no longer sends the STM32 chip ID).

The converter answers by unicast to the sender's address and port (checked against a DALI2net,
2026-11-22), so the probe goes out from an ephemeral port and nothing has to own port 20034.
Broadcasts stay in the local network segment; a converter in another VLAN must be given by IP
(`hosts`), which gets the same probes by unicast.
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
import struct
import zlib
from collections.abc import Iterable
from dataclasses import dataclass, replace

_LOGGER = logging.getLogger(__name__)

PORT = 20034
HTTP_PORT = 80
NBURN = "nburn"
STM32 = "stm32"

# Bus ports per model; a DALI2net serves bus 1 on port 23 and bus 2 on port 24, a DALInet its one
# bus on port 23.
BUS_PORTS = {"DALI2net": {"b0": 23, "b1": 24}, "DALInet": {"b0": 23}}


@dataclass(frozen=True)
class Converter:
    host: str  # the address the reply came from
    kind: str  # NBURN or STM32
    mac: str | None = None  # NBurn replies only, "00:03:f4:…"
    netmask: str | None = None
    gateway: str | None = None
    module: str = ""  # NetBurner module description
    title: str | None = None  # web page title, "Foxtron DALI2net Setup"
    # Stm32 replies only:
    name: str = ""  # unit name
    buses: int | None = None
    firmware: str | None = None  # "1.2"
    hardware: str | None = None
    serial: int | None = None
    uid: str | None = None  # STM32 unique ID, 24 hex digits; older firmware only

    @property
    def key(self) -> str:
        """What identifies the unit across restarts and address changes: a NetBurner unit's MAC
        (fixed by the module), a Stm32 unit's serial number, else the address."""
        if self.mac:
            return self.mac
        if self.serial:
            return f"serial_{self.serial}"
        return self.uid or self.host

    @property
    def is_foxtron(self) -> bool:
        return self.kind == STM32 or (self.title or "").startswith("Foxtron")

    @property
    def model(self) -> str | None:
        """'DALI2net' from the page title 'Foxtron DALI2net Setup', or a Stm32 unit's name."""
        if self.kind == STM32:
            return self.name or None
        words = (self.title or "").split()
        return words[1] if len(words) > 1 and words[0] == "Foxtron" else None

    @property
    def bus_ports(self) -> dict[str, int] | None:
        if self.kind == STM32 and self.buses:
            return {f"b{n}": 23 + n for n in range(min(self.buses, 2))}
        return BUS_PORTS.get(self.model or "")


def nburn_probe() -> bytes:
    p = bytearray(0x99)
    p[0:5] = b"BURNR"
    return bytes(p)


def stm32_probe(seq: int = 0) -> bytes:
    p = bytearray(0x148)
    p[0:8] = b"FOXPC2UN"
    struct.pack_into("<HHBH", p, 10, 0, 0x148, 0x52, seq)
    p[17:27] = b"\xff" * 10
    struct.pack_into("<I", p, 0x144, zlib.crc32(p[:0x144]))
    return bytes(p)


def parse_reply(data: bytes, sender: str) -> Converter | None:
    """A probe reply -> Converter, or None for anything else."""
    if len(data) >= 0x99 and data[:5] == b"NETBR":
        def ip(o: int) -> str:
            return str(ipaddress.IPv4Address(data[o:o + 4]))
        # A short module tag ("_SBL2E"), then the description.
        names = [n.decode("latin-1") for n in data[0x98:].split(b"\0")[:2]]
        return Converter(host=sender, kind=NBURN, mac=data[0x70:0x76].hex(":"),
                         netmask=ip(13), gateway=ip(17), module=names[-1] or names[0])
    if (len(data) >= 0x148 and data[:8] == b"FOXUN2PC" and data[14] == 0x45
            and struct.unpack_from("<I", data, 0x144)[0] == zlib.crc32(data[:0x144])):
        # Offsets from DALIconfig's log of the reply.
        def text(o: int, n: int) -> str:
            return data[o:o + n].split(b"\0")[0].decode("latin-1").strip()
        def version(o: int) -> str | None:
            return f"{data[o]}.{data[o + 1]}" if data[o] or data[o + 1] else None
        uid = data[0x40:0x4C]
        return Converter(host=sender, kind=STM32, name=text(0x29, 10), buses=data[0x33] or None,
                         firmware=version(0x34), hardware=version(0x36),
                         serial=struct.unpack_from("<I", data, 0x38)[0] or None,
                         uid=uid.hex() if any(uid) and uid != b"\xff" * 12 else None)
    return None


class _Collector(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.found: dict[str, Converter] = {}

    def datagram_received(self, data: bytes, addr) -> None:
        if (c := parse_reply(data, addr[0])) is not None:
            self.found.setdefault(c.key, c)

    def error_received(self, exc: Exception) -> None:
        _LOGGER.debug("Discovery: %s", exc)


async def discover(timeout: float = 2.0, broadcasts: Iterable[str] = ("255.255.255.255",),
                   hosts: Iterable[str] = (), *, titles: bool = True, port: int = PORT,
                   http_port: int = HTTP_PORT) -> list[Converter]:
    """Probe for `timeout` seconds; returns every unit that answered, sorted by address.

    `broadcasts`: broadcast addresses to probe (Home Assistant passes one per network adapter;
    255.255.255.255 alone may leave through one interface only). `hosts`: addresses to probe
    directly. `titles`: read each NBurn unit's web page title, which tells Foxtron units apart.
    """
    loop = asyncio.get_running_loop()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.setblocking(False)
    sock.bind(("0.0.0.0", 0))
    transport, collector = await loop.create_datagram_endpoint(_Collector, sock=sock)
    targets = {*broadcasts, *hosts}
    try:
        for attempt in range(2):  # UDP: send twice, half a second apart
            for dest in targets:
                for probe in (nburn_probe(), stm32_probe(attempt)):
                    transport.sendto(probe, (dest, port))
            await asyncio.sleep(min(0.5, timeout) if attempt == 0 else max(timeout - 0.5, 0))
    finally:
        transport.close()
    found = sorted(collector.found.values(), key=lambda c: ipaddress.IPv4Address(c.host))
    if titles:
        found = list(await asyncio.gather(*(_with_title(c, http_port) for c in found)))
    return found


async def _with_title(c: Converter, http_port: int) -> Converter:
    if c.kind != NBURN:
        return c
    return replace(c, title=await page_title(c.host, http_port))


async def page_title(host: str, port: int = HTTP_PORT, timeout: float = 3.0) -> str | None:
    """<title> of the unit's web page (DALIconfig reads aindex.html, then index.html)."""
    for page in ("aindex.html", "index.html"):
        try:
            async with asyncio.timeout(timeout):
                reader, writer = await asyncio.open_connection(host, port)
                try:
                    writer.write(f"GET /{page} HTTP/1.0\r\nHost: {host}\r\n\r\n".encode())
                    body = b""
                    while len(body) < 65536 and (chunk := await reader.read(4096)):
                        body += chunk
                finally:
                    writer.close()
        except (OSError, TimeoutError):
            return None
        if body.split(b" ", 2)[1:2] != [b"200"]:
            continue
        if m := re.search(rb"<title>(.*?)</title>", body, re.I | re.S):
            return m.group(1).decode("latin-1").strip()
    return None
