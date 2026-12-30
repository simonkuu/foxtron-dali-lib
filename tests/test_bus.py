import asyncio

import pytest
from dali.address import GearShort
from dali.gear import colour, general as gear

from foxdali import Bus, ConverterInfo, LinkDown, NoReply, SerialBus, wire
from foxdali.fake import FakeBus


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 10))


async def connected(fake: FakeBus, **kw) -> Bus:
    bus = Bus("127.0.0.1", fake.port, "b0", backoff=(0.05, 0.1), **kw)
    bus.start()
    await bus.wait_connected(2)
    await fake.wait_client()
    return bus


def sent(fake: FakeBus):
    """Payloads the fake received, without keepalive polls and converter queries (type 6)."""
    return [f.payload for f in fake.received if f.payload[0] != wire.CONFIG_QUERY]


def test_command_and_query():
    async def t():
        fake = FakeBus({27: 0})
        await fake.start()
        bus = await connected(fake)
        await bus.send(gear.DAPC(GearShort(27), 200))
        r = await bus.send(gear.QueryActualLevel(GearShort(27)))
        assert r.value == 200
        r = await bus.send(gear.QueryActualLevel(GearShort(5)))  # no such light
        assert r.raw_value is None
        assert sent(fake)[0] == wire.send_payload(16, 0x36C8)  # type 11, not a sequence
        await bus.stop()
    run(t())


def test_link_down_rejects_at_once_and_reconnects():
    async def t():
        fake = FakeBus({1: 0})
        port = await fake.start()
        bus = await connected(fake)
        states = []
        bus.add_state_listener(states.append)
        await fake.stop()
        await asyncio.sleep(0.05)
        assert not bus.connected
        with pytest.raises(LinkDown):
            await bus.send(gear.Off(GearShort(1)))
        await fake.start(port)
        await bus.wait_connected(2)
        await bus.send(gear.Off(GearShort(1)))
        assert states == [False, True]
        # Nothing sent while down was replayed: one Off in total.
        assert sent(fake).count(wire.send_payload(16, 0x0300)) == 1
        await bus.stop()
    run(t())


def test_link_lost_during_command_fails_it():
    async def t():
        fake = FakeBus({1: 0})
        await fake.start()
        bus = await connected(fake)
        fake.silent = True
        task = asyncio.create_task(bus.send(gear.Off(GearShort(1))))
        await asyncio.sleep(0.05)
        fake.drop()
        with pytest.raises(LinkDown):
            await task
        await bus.stop()
    run(t())


def test_no_reply_times_out():
    async def t():
        fake = FakeBus({1: 0})
        await fake.start()
        bus = await connected(fake, reply_timeout=0.1)
        fake.silent = True
        with pytest.raises(NoReply):
            await bus.send(gear.Off(GearShort(1)))
        await bus.stop()
    run(t())


def test_config_command_is_sent_twice_in_a_locked_sequence():
    async def t():
        fake = FakeBus({27: 0})
        await fake.start()
        bus = await connected(fake)
        await bus.send(gear.SetFadeTime(GearShort(27)))
        await asyncio.sleep(0.05)  # end-of-sequence has no reply
        frames = sent(fake)
        seq = wire.send_payload(16, 0x372E, sequence=True)
        assert frames == [seq, seq, wire.END_SEQUENCE_PAYLOAD]
        await bus.stop()
    run(t())


def test_send_twice_copies_do_not_wait_for_a_slow_link():
    """IEC 62386 ignores the second copy if it comes more than 100 ms after the first, so it must
    not wait for the first copy's echo (a round trip over Wi-Fi can take longer than that)."""
    async def t():
        fake = FakeBus({27: 0})
        fake.echo_delay = 0.15
        await fake.start()
        bus = await connected(fake)
        await bus.send(gear.DTR0(4))
        n = len(fake.received)
        await bus.send(gear.SetFadeTime(GearShort(27)))
        copies = [t for f, t in zip(fake.received[n:], fake.received_at[n:]) if f.payload[3:5] == b"\x37\x2e"]
        assert len(copies) == 2 and copies[1] - copies[0] < 0.05
        await bus.send(gear.DTR0(0))  # the bus is free again: both echoes were taken
        await bus.stop()
    run(t())


def test_dtr_sequence_is_locked_end_to_end():
    """D14: DTR + DT8 command go out as one sequence, EnableDeviceType included."""
    async def t():
        fake = FakeBus({11: 0})
        await fake.start()
        bus = await connected(fake)

        def set_tc(addr, mirek):
            yield gear.DTR0(mirek & 0xFF)
            yield gear.DTR1(mirek >> 8)
            yield colour.SetTemporaryColourTemperature(addr)
            yield colour.Activate(addr)

        await bus.send(set_tc(GearShort(11), 333))
        await asyncio.sleep(0.05)  # end-of-sequence has no reply
        frames = sent(fake)
        assert frames[-1] == wire.END_SEQUENCE_PAYLOAD
        body = frames[:-1]
        assert all(p[0] == wire.SEND_SIGNED and p[-1] == wire.PARAM_SEQUENCE for p in body)
        data = [p[3:5].hex().upper() for p in body]
        assert data == ["A34D", "C301", "C108", "17E7", "C108", "17E2"]
        await bus.stop()
    run(t())


def test_bus_traffic_reaches_listeners_and_is_not_taken_as_our_reply():
    async def t():
        fake = FakeBus({27: 0})
        await fake.start()
        bus = await connected(fake)
        seen = []
        bus.add_echo_listener(seen.append)
        fake.inject(24, 0x1488 << 8 | 0x02)  # cA10 IN2 short press
        fake.inject(16, 0x36C8)  # a wall button setting A27, same frame we will send
        await asyncio.sleep(0.05)
        await bus.send(gear.DAPC(GearShort(27), 200))
        assert [(e.bits, e.ours) for e in seen] == [(24, False), (16, False), (16, True)]
        await bus.stop()
    run(t())


def _broken_listener(_):
    raise ValueError("bug in a listener")


def test_failing_echo_listener_does_not_stop_the_bus():
    async def t():
        fake = FakeBus({27: 0})
        await fake.start()
        bus = await connected(fake)
        seen = []
        bus.add_echo_listener(_broken_listener)
        bus.add_echo_listener(seen.append)
        fake.inject(24, 0x1488 << 8 | 0x02)  # cA10 IN2 short press
        await asyncio.sleep(0.05)
        await bus.send(gear.DAPC(GearShort(27), 200))  # the read loop still runs
        assert bus.connected
        assert [e.bits for e in seen] == [24, 16]  # listeners after the broken one still run
        await bus.stop()
    run(t())


def test_failing_state_listener_does_not_stop_reconnecting():
    async def t():
        fake = FakeBus({1: 0})
        port = await fake.start()
        bus = await connected(fake)
        bus.add_state_listener(_broken_listener)
        await fake.stop()
        await asyncio.sleep(0.05)
        assert not bus.connected
        await fake.start(port)
        await bus.wait_connected(2)
        await bus.send(gear.Off(GearShort(1)))
        await bus.stop()
    run(t())


def test_new_client_displaces_old_one():
    async def t():
        fake = FakeBus({1: 0})
        await fake.start()
        first = await connected(fake)
        second = await connected(fake)
        await asyncio.sleep(0.05)
        assert second.connected
        await first.stop()
        await second.stop()
    run(t())


def test_converter_info_and_bus_power():
    async def t():
        fake = FakeBus({1: 0})
        await fake.start()
        bus = Bus("127.0.0.1", fake.port, "b0", backoff=(0.05, 0.1))
        powers = []
        bus.add_power_listener(powers.append)
        bus.start()
        await bus.wait_connected(2)
        await asyncio.sleep(0.05)
        assert bus.info == ConverterInfo(serial=4242, firmware="4.5", hardware="1.2")
        assert bus.power == wire.POWER_OK
        fake.special(wire.POWER_LOST)
        await asyncio.sleep(0.05)
        assert bus.power == wire.POWER_LOST
        fake.special(wire.SPECIAL_BUFFER_FULL)  # a converter error, not a power state
        await asyncio.sleep(0.05)
        assert bus.power == wire.POWER_LOST
        fake.special(wire.POWER_OK)
        await asyncio.sleep(0.05)
        await fake.stop()
        await asyncio.sleep(0.05)
        assert bus.power is None
        assert powers == [wire.POWER_OK, wire.POWER_LOST, wire.POWER_OK, None]
        await bus.stop()
    run(t())


def test_converter_without_serial_number():
    """A DALIusb answers 0xFFFF for its serial number and hardware version: both stay None, and
    the keepalive does not ask for them again."""
    async def t():
        fake = FakeBus({1: 0})
        fake.info[wire.ITEM_SERIAL] = fake.info[wire.ITEM_HARDWARE] = wire.NOT_AVAILABLE
        await fake.start()
        bus = await connected(fake, keepalive=0.1)
        await asyncio.sleep(0.35)
        assert bus.info == ConverterInfo(serial=None, firmware="4.5", hardware=None)
        assert bus.power == wire.POWER_OK
        asked = [f.payload[1] for f in fake.received if f.payload[0] == wire.CONFIG_QUERY]
        assert asked.count(wire.ITEM_SERIAL) == asked.count(wire.ITEM_HARDWARE) == 1
        assert asked.count(wire.ITEM_BUS_POWER) > 1
        await bus.stop()
        await fake.stop()
    run(t())


def test_serial_bus_over_a_pty():
    """SerialBus against the fake converter on a pseudo-terminal: opening the port with the
    converter's settings, framing, commands, queries and converter items."""
    pytest.importorskip("serialx")

    async def t():
        fake = FakeBus({27: 0})
        bus = SerialBus(fake.start_pty(), "b0", backoff=(0.05, 0.1))
        try:
            bus.start()
            await bus.wait_connected(2)
            await bus.send(gear.DAPC(GearShort(27), 200))
            r = await bus.send(gear.QueryActualLevel(GearShort(27)))
            assert r.value == 200
            await asyncio.sleep(0.05)
            assert bus.info.serial == 4242
            assert bus.power == wire.POWER_OK
        finally:
            await bus.stop()
            await fake.stop()
    run(t())


def test_cli_info_prints_bus_power(capsys):
    """foxdali info must read bus.power before stopping the bus (stop() resets it to None)."""
    from types import SimpleNamespace
    from foxdali.__main__ import info

    async def t():
        fake = FakeBus({1: 0})
        await fake.start()
        try:
            await info(SimpleNamespace(host="127.0.0.1", bus=[f"b0={fake.port}"], serial=False))
        finally:
            await fake.stop()
    run(t())
    out = capsys.readouterr().out
    assert "bus power ok" in out and "serial 4242" in out
