import asyncio
import ipaddress

import pytest
from dali.address import GearShort
from dali.gear import colour, general as gear

from foxdali import Bus, LinkDown, wire
from foxdali.fake import FakeBus
from foxdali.gateway import BusGateway


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 15))


async def setup(lights=None):
    fake = FakeBus(lights or {1: 0, 11: 0, 27: 0})
    await fake.start()
    gw = BusGateway("b0", "127.0.0.1", fake.port, 0, listen_host="127.0.0.1")
    await gw.start()
    await asyncio.wait_for(gw.upstream_connected.wait(), 2)
    await fake.wait_client()
    return fake, gw


async def client(gw, **kw):
    bus = Bus("127.0.0.1", gw.port, "c", backoff=(0.05, 0.1), **kw)
    bus.start()
    await bus.wait_connected(2)
    await asyncio.sleep(0.05)
    return bus


def upstream(fake):
    return [f for f in fake.received if f.payload[0] != wire.CONFIG_QUERY]


def test_replies_go_to_the_sender_and_others_see_plain_echoes():
    async def t():
        fake, gw = await setup()
        a, b = await client(gw), await client(gw)
        seen_b = []
        b.add_echo_listener(seen_b.append)
        r = await a.send(gear.QueryActualLevel(GearShort(27)))
        assert r.value == 0
        await asyncio.sleep(0.05)
        assert [(e.data, e.ours) for e in seen_b] == [(0x37A0, False)]
        # Signs: lowest unused, 0 and 1; the converter saw A's command signed with 0.
        assert sorted(c.sign for c in gw.clients) == [0, 1]
        assert upstream(fake)[0].sign == 0
        await a.stop(); await b.stop(); await gw.stop()
    run(t())


def test_bus_traffic_reaches_every_client():
    async def t():
        fake, gw = await setup()
        a, b = await client(gw), await client(gw)
        got = {"a": [], "b": []}
        a.add_echo_listener(got["a"].append)
        b.add_echo_listener(got["b"].append)
        fake.inject(24, 0x148802)
        await asyncio.sleep(0.05)
        assert len(got["a"]) == len(got["b"]) == 1
        await a.stop(); await b.stop(); await gw.stop()
    run(t())


def test_empty_signed_frame_from_converter_is_ignored():
    async def t():
        fake, gw = await setup()
        a = await client(gw)
        got = []
        a.add_echo_listener(got.append)
        fake._writer.write(wire.encode(b"", sign=5))  # nothing but a checksum
        fake.inject(24, 0x148802)
        await asyncio.sleep(0.05)
        assert a.connected and len(got) == 1  # the upstream loop still runs
        await a.send(gear.Off(GearShort(1)))
        await a.stop(); await gw.stop()
    run(t())


def test_sequence_is_not_interleaved_with_another_client():
    """D14: a DTR + DT8 sequence reaches the converter in one piece while another client sends."""
    async def t():
        fake, gw = await setup()
        a, b = await client(gw), await client(gw)

        def set_tc(addr):
            yield gear.DTR0(0x4D)
            yield gear.DTR1(0x01)
            yield colour.SetTemporaryColourTemperature(addr)
            yield colour.Activate(addr)

        async def noise():
            for _ in range(10):
                await b.send(gear.DTR0(0x99))  # would corrupt A's colour if interleaved

        await asyncio.gather(a.send(set_tc(GearShort(11))), noise())
        await asyncio.sleep(0.1)
        frames = [(f.sign, f.payload) for f in upstream(fake)]
        a_sign = next(s for s, p in frames if p[3:5] == bytes.fromhex("A34D"))
        start = next(i for i, (s, p) in enumerate(frames) if s == a_sign)
        end = next(i for i, (s, p) in enumerate(frames) if p == wire.END_SEQUENCE_PAYLOAD)
        assert all(s == a_sign for s, _ in frames[start:end])
        assert [p[3:5].hex().upper() for _, p in frames[start:end]] == ["A34D", "C301", "C108", "17E7", "C108", "17E2"]
        assert sum(1 for s, p in frames if p[3:5] == bytes.fromhex("A399")) == 10
        await a.stop(); await b.stop(); await gw.stop()
    run(t())


def test_priority_beats_age_between_clients_and_each_client_stays_in_order():
    async def t():
        fake, gw = await setup()
        gw._buflen = 15  # converter "full": everything queues
        r1, w1 = await asyncio.open_connection("127.0.0.1", gw.port)
        r2, w2 = await asyncio.open_connection("127.0.0.1", gw.port)
        w1.write(wire.encode(bytes([1, 5, 16, 0x03, 0x00])))  # client 1, priority 5, oldest
        w1.write(wire.encode(bytes([1, 1, 16, 0x07, 0x00])))  # client 1, priority 1, behind it
        await asyncio.sleep(0.02)
        w2.write(wire.encode(bytes([1, 2, 16, 0x05, 0x00])))  # client 2, priority 2
        await asyncio.sleep(0.05)
        w1.write(wire.encode(wire.BUFFER_QUERY_PAYLOAD))
        (count,) = wire.StreamDecoder().feed(await r1.read(100))
        assert count.payload == bytes([7, 4, 0, 2])  # client 1's own queue length
        gw._buflen = 0
        gw._pump()
        await asyncio.sleep(0.05)
        assert [f.payload[3] for f in upstream(fake)] == [0x05, 0x03, 0x07]
        w1.close(); w2.close(); await gw.stop()
    run(t())


def test_converter_loss_drops_clients_and_refuses_new_ones():
    """D13: clients see the outage, so D10 (reject at once) works through the gateway."""
    async def t():
        fake, gw = await setup()
        a = await client(gw)
        await fake.stop()
        await asyncio.sleep(0.1)
        assert not a.connected
        with pytest.raises(LinkDown):
            await a.send(gear.Off(GearShort(1)))
        r, w = await asyncio.open_connection("127.0.0.1", gw.port)
        assert await r.read(10) == b""  # refused while the converter is down
        await a.stop(); await gw.stop()
    run(t())


def test_lowest_unused_sign_after_disconnect():
    async def t():
        fake, gw = await setup()
        a, b = await client(gw), await client(gw)
        await a.stop()
        await asyncio.sleep(0.05)
        c = await client(gw)
        assert sorted(x.sign for x in gw.clients) == [0, 1]
        await b.stop(); await c.stop(); await gw.stop()
    run(t())


def test_clients_outside_allowed_are_refused():
    async def t():
        fake, gw = await setup()
        gw.allowed = [ipaddress.ip_network("192.0.2.30/32")]
        r, w = await asyncio.open_connection("127.0.0.1", gw.port)
        assert await r.read(10) == b""  # 127.0.0.1 is not on the list
        assert gw.clients == []
        gw.allowed.append(ipaddress.ip_network("127.0.0.0/8"))
        a = await client(gw)
        assert (await a.send(gear.QueryActualLevel(GearShort(27)))).value == 0
        await a.stop(); await gw.stop()
    run(t())
