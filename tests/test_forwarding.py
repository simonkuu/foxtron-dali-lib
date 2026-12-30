import asyncio

import pytest

from foxdali import Bus, wire
from foxdali.fake import FakeBus
from foxdali.forwarding import Forwarder, Rule, RuleSet, decode_address


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 10))


# An invented installation.
RULES = {"version": 1, "rules": [
    {"source_bus": "b0", "source": "G2", "target_bus": "b1", "commands": [-1, 10], "owner": "foxsoft"},
    {"source_bus": "b1", "source": "G2", "target_bus": "b0", "commands": [-1, 10], "owner": "foxsoft"},
    {"source_bus": "b0", "source": "A40", "target_bus": "b1", "commands": [-1, 10]},
    {"source_bus": "b0", "source": "A44", "target_bus": "b1", "commands": [5, 5]},
    {"source_bus": "b0", "source": "A7", "target_bus": "b1", "target": "G3", "commands": [0, 0]},
]}


def sent16(fake: FakeBus) -> list[int]:
    out = []
    for f in fake.received:
        p = f.payload
        if p[0] in (wire.SEND, wire.SEND_SIGNED) and p[2] == 16:
            out.append(int.from_bytes(p[3:5], "big"))
    return out


async def setup(rules=RULES):
    fakes = {n: FakeBus({}) for n in ("b0", "b1")}
    buses = {}
    for n, f in fakes.items():
        await f.start()
        buses[n] = Bus("127.0.0.1", f.port, n, backoff=(0.05, 0.1))
        buses[n].start()
        await buses[n].wait_connected(2)
        await f.wait_client()
    fw = Forwarder(buses, RuleSet.from_dict(rules))
    fw.start()
    return fakes, buses, fw


async def teardown(buses, fw):
    await fw.stop()
    for b in buses.values():
        await b.stop()


def test_rules_round_trip_and_validation():
    rs = RuleSet.from_dict(RULES)
    assert RuleSet.from_dict(rs.to_dict()).to_dict() == rs.to_dict()
    assert rs.to_dict()["rules"][0] == RULES["rules"][0] | {"enabled": True}
    with pytest.raises(ValueError):
        Rule("b0", "A1", "b1", commands=(-1, 40))  # config commands
    with pytest.raises(ValueError):
        Rule("b0", "A1", "b0")  # to itself
    with pytest.raises(ValueError):
        Rule("b0", "A64", "b1")
    assert decode_address(0x84) == ("G", 2) and decode_address(0x51) == ("A", 40)
    assert decode_address(0xFF) == ("BC", 0) and decode_address(0xA3) is None


def test_bidirectional_pair_forwards_once_without_looping():
    async def t():
        fakes, buses, fw = await setup()
        notified = []
        fw.listeners.append(lambda: notified.append(1))
        fakes["b0"].inject(16, 0x8464)   # wall button: b0 G2 DAPC 100
        await asyncio.sleep(0.3)
        assert sent16(fakes["b1"]) == [0x8464]
        assert sent16(fakes["b0"]) == []  # the echo on b1 did not come back
        fakes["b1"].inject(16, 0x8500)   # FOXsoft on b1: G2 Off
        await asyncio.sleep(0.3)
        assert sent16(fakes["b0"]) == [0x8500]
        assert sent16(fakes["b1"]) == [0x8464]
        assert fw.forwarded == 2 and len(notified) == 2
        await teardown(buses, fw)
    run(t())


def test_our_own_commands_are_forwarded_too():
    async def t():
        fakes, buses, fw = await setup()
        from dali.address import GearGroup
        from dali.gear.general import RecallMaxLevel
        await buses["b0"].send(RecallMaxLevel(GearGroup(2)))  # HA turns b0 G2 on
        await asyncio.sleep(0.3)
        assert sent16(fakes["b1"]) == [0x8505]
        await teardown(buses, fw)
    run(t())


def test_command_ranges_targets_and_filters():
    async def t():
        fakes, buses, fw = await setup()
        b0 = fakes["b0"]
        b0.inject(16, 0x5900)            # A44 Off: rule is RecallMax only
        b0.inject(16, 0x5905)            # A44 RecallMax: forwarded
        b0.inject(16, 0x0F00)            # A7 Off -> b1 G3 Off
        b0.inject(16, 0x0F05)            # A7 RecallMax: not in range
        b0.inject(16, 0x5100)            # A40 Off (blind stop)
        b0.inject(16, 0x51A0, answer=0)  # query: never
        b0.inject(16, 0x512A)            # config command 42: never
        b0.inject(24, 0x148802)          # device event: never
        await asyncio.sleep(0.4)
        assert sent16(fakes["b1"]) == [0x5905, 0x8700, 0x5100]
        fw.enabled = False
        b0.inject(16, 0x5100)
        await asyncio.sleep(0.2)
        assert len(sent16(fakes["b1"])) == 3
        await teardown(buses, fw)
    run(t())


def test_link_down_target_counts_failure():
    async def t():
        fakes, buses, fw = await setup()
        await fakes["b1"].stop()
        await asyncio.sleep(0.2)
        fakes["b0"].inject(16, 0x5100)
        await asyncio.sleep(0.3)
        assert fw.failed == 1 and fw.forwarded == 0
        await teardown(buses, fw)
    run(t())


def test_rules_yaml_round_trip():
    import yaml
    text = """
version: 1
rules:
- {source_bus: b0, source: G2, target_bus: b1, commands: [-1, 10], name: Both floors}
- {source_bus: b1, source: G2, target_bus: b0, commands: [-1, 10]}
- {source_bus: b0, source: A44, target_bus: b1, target: A11, commands: [5, 5], owner: foxsoft}
"""
    rs = RuleSet.from_dict(yaml.safe_load(text))
    assert len(rs.rules) == 3
    assert {(r.source_bus, r.source) for r in rs.rules if r.source == "G2"} == {("b0", "G2"), ("b1", "G2")}
    assert RuleSet.from_dict(yaml.safe_load(yaml.safe_dump(rs.to_dict()))).to_dict() == rs.to_dict()
