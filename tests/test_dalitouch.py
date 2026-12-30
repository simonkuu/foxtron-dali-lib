"""DALItouch configuration: frames, block layout, reading and writing over a fake bus."""
import asyncio
from datetime import datetime

import pytest

from foxdali import Bus, dalitouch
from foxdali.dalitouch import (BASIC, Control, Frame, Screen, TouchConfig, TouchError, address_byte, address_text,
                               checksum, control_block, read_config, request_frame, screen_block, write_config,
                               write_frames)
from foxdali.fake import FakeBus, FakeTouchPanel


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 20))


def sample() -> TouchConfig:
    """An invented panel: one screen with a slider and two buttons, a second with one button."""
    return TouchConfig(
        program_version="1.0.2.5", name="Hall panel", version="2.3", password="1234", theme=4,
        screens=[
            Screen("Living", 3, 0x82, 15, [
                Control("Ceiling", 6, "G2", 1, 0, 254, (0, 0), (1, 3), 255),
                Control("Reading", 3, "A7", None, 0, 128, (1, 0), (1, 1), 2),
                Control("Kväll", 4, "BC", 4, 5, 0, (1, 1), (1, 2), 0),
            ]),
            Screen("Blinds", 1, 0x82, 6, [Control("Down", 9, "A40")]),
        ])


def memory(cfg: TouchConfig) -> dict[int, bytes]:
    """Panel memory holding `cfg`, laid out bank by bank."""
    mem: dict[int, bytearray] = {}
    for block, data in cfg.blocks(datetime(2026, 1, 2, 3, 4)):
        mem.setdefault(block.bank, bytearray(256))[block.offset:block.offset + block.length] = data
    return {b: bytes(v) for b, v in mem.items()}


async def with_bus(fake: FakeBus, fn):
    port = await fake.start()
    bus = Bus("127.0.0.1", port, "b0")
    bus.start()
    try:
        await bus.wait_connected(2)
        return await fn(bus)
    finally:
        await bus.stop()
        await fake.stop()


def test_frames_match_the_wire():
    # A read request and a write block as Foxtron's tool sends them (bus capture).
    assert f"{request_frame(0, BASIC).encode():016X}" == "1043034A0000464A"
    assert f"{request_frame(0, screen_block(1)).encode():016X}" == "10443F290000464A"
    assert f"{request_frame(0, control_block(3, 0)).encode():016X}" == "107503230000464A"
    data = bytes([4, 0x82, ord("1")]) + bytes(27) + bytes([15]) + bytes(11)
    frames = [f"{f.encode():016X}" for f in write_frames(0, screen_block(0), data, final=False)]
    assert frames[0] == "9044032946" + "6F7821"  # "Fox!"
    assert frames[1] == "5044030482310000"
    assert frames[7] == "5044210F00000000"
    assert frames[-1] == "D044032909" + "80FF39"
    assert len(frames) == 11
    last = write_frames(0, control_block(3, 0), bytes(36), final=True)[-1]
    assert last.encode().to_bytes(8, "big")[5] == 0x81
    assert Frame.decode(0x9003034A466F7821) == Frame(9, 0, 0, 3, 3, bytes([0x4A]) + b"Fox!")


def test_checksum():
    assert checksum(b"") == 0xFFFF
    data = bytes(range(40))
    assert (sum(data) + checksum(data)) & 0xFFFF == 0xFFFF


def test_targets():
    assert [address_text(b) for b in (0x2C, 0x8C, 0x7A, 0xFE, 0)] == ["A22", "G6", "A61", "BC", "A0"]
    assert [address_byte(t) for t in ("A22", "g6", "BC")] == [0x2C, 0x8C, 0xFE]
    with pytest.raises(ValueError):
        address_byte("A64")


def test_round_trip_through_bytes():
    cfg = sample()
    mem = memory(cfg)
    basic = mem[3][3:78]
    screens = [mem[4][3 + 60 * i:45 + 60 * i] for i in range(2)]
    controls = [[mem[5 + 16 * i + j][3:39] for j in range(n)] for i, n in enumerate((3, 1))]
    back = TouchConfig.decode(basic, screens, controls)
    assert back.date == "2026-01-02 03:04"
    assert back.name == "Hall panel" and back.version == "2.3" and back.password == "1234"
    assert [s.name for s in back.screens] == ["Living", "Blinds"]
    c = back.screens[0].controls[2]
    assert (c.name, c.function, c.target, c.fade, c.scene, c.position, c.size, c.icon) == \
        ("Kväll", 4, "BC", 4, 5, (1, 1), (1, 2), 0)
    assert back.screens[0].controls[1].fade is None
    assert TouchConfig.from_dict(back.to_dict()).blocks(datetime(2026, 1, 2, 3, 4)) == back.blocks(datetime(2026, 1, 2, 3, 4))


def test_unknown_bytes_survive():
    cfg = sample()
    cfg.raw = bytes([0x46]) + bytes(72) + bytes([3, 0])  # bytes we do not decode
    cfg.screens[0].controls[0].raw = bytes(35) + bytes([7])
    basic = cfg.encode_basic()
    assert basic[0] == 0x46 and basic[73] == 3
    assert cfg.screens[0].controls[0].encode()[35] == 255  # icon is decoded: overwritten


def test_limits():
    cfg = sample()
    cfg.screens[0].controls[0].name = "x" * 28
    with pytest.raises(ValueError, match="at most 27"):
        cfg.blocks()
    cfg = sample()
    cfg.screens = cfg.screens * 3
    with pytest.raises(ValueError, match="screens"):
        cfg.blocks()


def test_read_config():
    panel = FakeTouchPanel(0, memory(sample()))
    fake = FakeBus(touch=[panel])
    cfg = run(with_bus(fake, read_config))
    assert [len(s.controls) for s in cfg.screens] == [3, 1]
    assert cfg.screens[0].controls[0].target == "G2"
    assert cfg.screens[1].controls[0].name == "Down"
    sent = [f.payload for f in fake.received if f.payload[0] == 11]
    assert sent[0][2:6] == bytes([24, 0xFF, 0xFE, 0x1D]) and sent[1][2:6] == bytes([24, 0xFF, 0xFE, 0x1D])
    assert sent[-1][2:6] == bytes([24, 0xFF, 0xFE, 0x1E])


def test_read_asks_again_after_a_lost_frame():
    panel = FakeTouchPanel(0, memory(sample()))
    panel.drop = {3}  # a data frame of the first block
    cfg = run(with_bus(FakeBus(touch=[panel]), read_config))
    assert cfg.name == "Hall panel"


def test_read_without_a_panel_fails():
    async def go(bus):
        return await read_config(bus, timeout=0.2, retries=2)
    with pytest.raises(TouchError, match="no answer"):
        run(with_bus(FakeBus(), go))


def test_write_config():
    panel = FakeTouchPanel(0, {})
    cfg = sample()
    when = datetime(2026, 5, 6, 7, 8)

    async def go(bus):
        await write_config(bus, cfg, now=when)
        return await read_config(bus)
    back = run(with_bus(FakeBus(touch=[panel]), go))
    assert [w[:3] for w in panel.writes] == [(3, 3, 75), (4, 3, 42), (4, 63, 42), (5, 3, 36), (6, 3, 36),
                                             (7, 3, 36), (21, 3, 36)]
    assert [w[3] for w in panel.writes] == [False] * 6 + [True]
    assert back.date == "2026-05-06 07:08"
    assert back.to_dict()["screens"] == TouchConfig.decode(*_blocks(cfg, when)).to_dict()["screens"]


def test_write_without_confirmation_fails():
    panel = FakeTouchPanel(0, {})
    panel.drop = set(range(100))  # never confirms

    async def go(bus):
        await write_config(bus, sample(), timeout=0.2, retries=2)
    with pytest.raises(TouchError, match="no confirmation"):
        run(with_bus(FakeBus(touch=[panel]), go))
    assert len(panel.writes) == 2  # the first block, written twice


def _blocks(cfg: TouchConfig, when: datetime):
    blocks = [d for _, d in cfg.blocks(when)]
    n = [len(s.controls) for s in cfg.screens]
    screens = blocks[1:1 + len(n)]
    rest = blocks[1 + len(n):]
    controls = []
    for k in n:
        controls.append(rest[:k])
        rest = rest[k:]
    return blocks[0], screens, controls


def test_cli_write_is_a_dry_run_without_yes(tmp_path, capsys):
    import argparse
    import json

    from foxdali.__main__ import touch

    panel = FakeTouchPanel(0, memory(sample()))
    fake = FakeBus(touch=[panel])
    wanted = sample()
    wanted.screens[0].controls[1].name = "Desk"
    path = tmp_path / "panel.json"
    path.write_text(json.dumps(wanted.to_dict()))

    async def go(yes: bool):
        port = await fake.start()
        try:
            await touch(argparse.Namespace(action="write", host="127.0.0.1", port=port, serial=False, panel=0,
                                           file=str(path), out=None, backup=str(tmp_path / "backup.json"), yes=yes))
        finally:
            await fake.stop()

    run(go(False))
    out = capsys.readouterr().out
    assert "screens[0].controls[1].name: 'Reading' -> 'Desk'" in out and "dry run" in out
    assert panel.writes == []
    assert json.loads((tmp_path / "backup.json").read_text())["name"] == "Hall panel"
    run(go(True))
    assert "panel matches the file" in capsys.readouterr().out
    assert len(panel.writes) == 7


def test_at_most_eight_controls_per_screen():
    cfg = sample()
    cfg.screens[1].controls = [Control(f"B{i}") for i in range(9)]
    with pytest.raises(ValueError, match="at most 8"):
        cfg.blocks()


class _DropAfter(FakeTouchPanel):
    """A panel whose converter refuses the next frame once the panel has sent `after` blocks."""

    def __init__(self, fake_bus: FakeBus, after: int, *args) -> None:
        super().__init__(*args)
        self.fake_bus, self.after, self.blocks = fake_bus, after, 0

    def handle(self, data: int) -> list[int]:
        out = super().handle(data)
        if any(Frame.decode(f).kind in (dalitouch.DATA_LAST, dalitouch.CONFIRM) for f in out):
            self.blocks += 1
            if self.blocks == self.after:
                self.fake_bus.drop_sends = 1
        return out


def _quick_bus(fake: FakeBus, fn):
    async def go():
        port = await fake.start()
        bus = Bus("127.0.0.1", port, "b0", reply_timeout=0.3)
        bus.start()
        try:
            await bus.wait_connected(2)
            return await fn(bus)
        finally:
            await bus.stop()
            await fake.stop()
    return run(go())


def test_read_and_write_survive_a_refused_frame():
    fake = FakeBus()
    panel = _DropAfter(fake, 1, 0, memory(sample()))
    fake.touch = [panel]  # read: the request after the first block gets no reply from the converter
    assert _quick_bus(fake, read_config).name == "Hall panel"
    assert fake.drop_sends == 0

    fake = FakeBus()
    panel = _DropAfter(fake, 2, 0, {})
    fake.touch = [panel]  # write: a frame of the third block is refused, the block is written again
    _quick_bus(fake, lambda bus: write_config(bus, sample()))
    assert fake.drop_sends == 0
    assert [w[:3] for w in panel.writes][:4] == [(3, 3, 75), (4, 3, 42), (4, 63, 42), (5, 3, 36)]
    assert len(panel.writes) == 7


def test_find_panels_diff_and_dali_curve():
    fake = FakeBus(touch=[FakeTouchPanel(0, memory(sample())), FakeTouchPanel(3, memory(sample()))])
    found = run(with_bus(fake, lambda bus: dalitouch.find_panels(bus, range(5), timeout=0.15)))
    assert found == [0, 3]
    assert not fake.quiescent

    a, b = sample(), sample()
    b.screens[0].controls[0].name = "Main"
    assert dalitouch.diff(a, b) == ["screens[0].controls[0].name: 'Ceiling' -> 'Main'"]
    assert dalitouch.diff(a, a) == []

    # IEC 62386-102 dimming curve: 48 % <-> 227, 0 % <-> 0, 100 % <-> 254.
    assert dalitouch.dali_curve_to_percent(0) == 0.0
    assert round(dalitouch.dali_curve_to_percent(227)) == 48
    assert round(dalitouch.dali_curve_to_percent(254)) == 100
    assert dalitouch.percent_to_dali_curve(0) == 0
    assert dalitouch.percent_to_dali_curve(48) == 227
    assert dalitouch.percent_to_dali_curve(100) == 254
