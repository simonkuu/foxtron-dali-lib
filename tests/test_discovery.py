import asyncio
import ipaddress
import struct
import zlib

from foxdali import discovery
from foxdali.discovery import NBURN, STM32, Converter, discover, nburn_probe, parse_reply, stm32_probe


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 10))


def netbr(ip="192.0.2.30", mac="00:03:f4:00:00:01") -> bytes:
    """A NETBR reply laid out like a DALI2net's (docs/discovery.md), with documentation values."""
    d = bytearray(201)
    d[0:5] = b"NETBR"
    d[9:13] = ipaddress.IPv4Address(ip).packed
    d[13:17] = ipaddress.IPv4Address("255.255.255.0").packed
    d[17:21] = ipaddress.IPv4Address("192.0.2.1").packed
    d[0x70:0x76] = bytes.fromhex(mac.replace(":", ""))
    tail = b"_SBL2E\0SBL2E Dual Serial-to-Ethernet Application\0"
    d[0x98:0x98 + len(tail)] = tail
    return bytes(d)


def foxun2pc(ip="192.0.2.31", details=False, chip_id=True, serial=123456) -> bytes:
    d = bytearray(0x148)
    d[0:8] = b"FOXUN2PC"
    d[14] = 0x45
    d[0x8E:0x92] = ipaddress.IPv4Address(ip).packed
    if details:  # layout from DALIconfig, see foxdali.discovery
        d[0x1D:0x24] = b"Foxtron"
        d[0x29:0x31] = b"DALI2net"
        d[0x33:0x38] = bytes([2, 1, 3, 2, 0])
        struct.pack_into("<I", d, 0x38, serial)
        if chip_id:  # older firmware only
            d[0x40:0x4C] = bytes(range(1, 13))
    struct.pack_into("<I", d, 0x144, zlib.crc32(d[:0x144]))
    return bytes(d)


def test_probes():
    p = nburn_probe()
    assert len(p) == 0x99 and p[:5] == b"BURNR" and not any(p[5:])
    s = stm32_probe(7)
    assert len(s) == 0x148 and s[:10] == b"FOXPC2UN\0\0"
    assert struct.unpack_from("<HHBH", s, 10) == (0, 0x148, 0x52, 7)
    assert s[17:27] == b"\xff" * 10
    assert struct.unpack_from("<I", s, 0x144)[0] == zlib.crc32(s[:0x144])


def test_parse_nburn():
    c = parse_reply(netbr(), "192.0.2.30")
    assert c == Converter(host="192.0.2.30", kind=NBURN, mac="00:03:f4:00:00:01",
                          netmask="255.255.255.0", gateway="192.0.2.1",
                          module="SBL2E Dual Serial-to-Ethernet Application")
    assert not c.is_foxtron  # no page title read yet


def test_parse_stm32_checks_crc():
    assert parse_reply(foxun2pc(), "192.0.2.31") == Converter(host="192.0.2.31", kind=STM32)
    bad = bytearray(foxun2pc())
    bad[0x8E] ^= 1
    assert parse_reply(bytes(bad), "192.0.2.31") is None


def test_parse_stm32_details():
    c = parse_reply(foxun2pc(details=True), "192.0.2.31")
    assert (c.name, c.buses, c.firmware, c.hardware, c.serial) == ("DALI2net", 2, "1.3", "2.0", 123456)
    assert c.uid == "0102030405060708090a0b0c"
    assert c.model == "DALI2net" and c.bus_ports == {"b0": 23, "b1": 24}
    assert c.key == "serial_123456"  # not the chip ID, which newer firmware no longer sends


def test_stm32_without_chip_id():
    c = parse_reply(foxun2pc(details=True, chip_id=False), "192.0.2.31")
    assert c.uid is None and c.serial == 123456 and c.key == "serial_123456"


def test_key():
    assert parse_reply(netbr(), "192.0.2.30").key == "00:03:f4:00:00:01"
    assert Converter(host="192.0.2.31", kind=STM32, uid="0102030405060708090a0b0c").key == "0102030405060708090a0b0c"
    assert Converter(host="192.0.2.31", kind=STM32).key == "192.0.2.31"


def test_parse_ignores_other_traffic():
    assert parse_reply(nburn_probe(), "192.0.2.9") is None  # our own broadcast, looped back
    assert parse_reply(stm32_probe(), "192.0.2.9") is None
    assert parse_reply(b"NETBR", "192.0.2.9") is None


def test_model_and_ports():
    c = Converter(host="192.0.2.30", kind=NBURN, title="Foxtron DALI2net Setup")
    assert c.is_foxtron and c.model == "DALI2net" and c.bus_ports == {"b0": 23, "b1": 24}
    assert Converter(host="192.0.2.31", kind=NBURN, title="Foxtron DALInet Setup").bus_ports == {"b0": 23}
    other = Converter(host="192.0.2.40", kind=NBURN, title="NetBurner Example")
    assert not other.is_foxtron and other.model is None and other.bus_ports is None


class FakeUnit(asyncio.DatagramProtocol):
    """Answers probes like a converter: NETBR to BURN, FOXUN2PC to FOXPC2UN, unicast to the sender."""

    def __init__(self):
        self.probes = []

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        self.probes.append(data[:8])
        if data[:5] == b"BURNR":
            self.transport.sendto(netbr("127.0.0.1"), addr)
        elif data[:8] == b"FOXPC2UN":
            self.transport.sendto(foxun2pc("127.0.0.1"), addr)


async def web(title: str):
    async def page(reader, writer):
        line = await reader.readline()
        await reader.readuntil(b"\r\n\r\n")
        if b"/aindex.html" in line:
            writer.write(b"HTTP/1.0 404 Not Found\r\n\r\n")
        else:
            writer.write(b"HTTP/1.0 200 OK\r\nContent-Type: text/html\r\n\r\n<html><head>\r\n"
                         + f"<title> {title} </title></head></html>".encode())
        await writer.drain()
        writer.close()
    server = await asyncio.start_server(page, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


def test_discover_against_a_fake_unit():
    async def t():
        loop = asyncio.get_running_loop()
        transport, unit = await loop.create_datagram_endpoint(FakeUnit, local_addr=("127.0.0.1", 0))
        server, http_port = await web("Foxtron DALI2net Setup")
        found = await discover(0.6, broadcasts=(), hosts=["127.0.0.1"],
                               port=transport.get_extra_info("sockname")[1], http_port=http_port)
        transport.close()
        server.close()
        assert set(unit.probes) == {b"BURNR\0\0\0", b"FOXPC2UN"}
        assert len(unit.probes) == 4  # both probes, sent twice
        # One unit per key: the MAC (NBurn), or the address for a Stm32 reply without a serial.
        assert sorted((c.kind, c.host) for c in found) == [(NBURN, "127.0.0.1"), (STM32, "127.0.0.1")]
        nburn = next(c for c in found if c.kind == NBURN)
        assert nburn.title == "Foxtron DALI2net Setup" and nburn.bus_ports == {"b0": 23, "b1": 24}
    run(t())


def test_page_title_unreachable():
    async def t():
        server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        server.close()
        await server.wait_closed()
        assert await discovery.page_title("127.0.0.1", port, timeout=1) is None
    run(t())
