"""FOXsoft importer.

The import tests run on an invented project (fixtures/foxsoft-sample, golden output in
fixtures/foxsoft-sample-import). To run them on a real project as well, set FOXSOFT_EXPORT to
its folder and FOXSOFT_GOLDEN to a folder of expected output. UPDATE_GOLDEN=1 rewrites the
golden files after an intended change.
"""
import io
import os
import zipfile
from pathlib import Path

import pytest

from foxdali import foxsoft
from foxdali.foxsoft import (BackupError, Importer, convert, dali4sw_targets, load, load_zip, simple_scenes,
                             write)

FIXTURES = Path(__file__).parent / "fixtures"
SAMPLE = FIXTURES / "foxsoft-sample" / "Sample"
EXPORT = Path(os.environ["FOXSOFT_EXPORT"]) if os.environ.get("FOXSOFT_EXPORT") else None
GOLDEN = Path(os.environ["FOXSOFT_GOLDEN"]) if os.environ.get("FOXSOFT_GOLDEN") else None
PROJECTS = [pytest.param(SAMPLE, FIXTURES / "foxsoft-sample-import", id="sample"),
            pytest.param(EXPORT, GOLDEN, id="export", marks=pytest.mark.skipif(
                EXPORT is None, reason="set FOXSOFT_EXPORT to a FOXsoft project folder"))]

END = 0xC0  # last command of an event
SHORT_PRESS, LONG_PRESS_START = 4, 5


def dapc(address: int, level: int, end: bool = False, fade: int | None = None) -> list[int]:
    return [1 | (END if end else 0), 0x10 | fade if fade is not None else 0, 2 * address, level]


def group_command(group: int, opcode: int, end: bool = False) -> list[int]:
    return [1 | (END if end else 0), 0, 128 + 2 * group + 1, opcode]


def bank(events: dict[int, int], commands: list[list[int]], leftovers: list[list[int]] = ()) -> str:
    """A DALI4sw input bank as FOXsoft stores it: header, event table, commands, leftovers."""
    table = [255] * 12
    for event, first in events.items():
        table[event - 1] = first
    data = [165, 0, 255] + [0] * 9 + table + [255] * 4 + [0] * 4
    for c in [*commands, *leftovers]:
        data += c
    return ",".join(map(str, data))


def test_dali4sw_only_counts_commands_the_event_table_reaches():
    array = "4,0:" + bank({SHORT_PRESS: 0}, [dapc(27, 200, end=True, fade=1)],
                          leftovers=[group_command(11, 5, end=True)])  # an older configuration
    assert dali4sw_targets(array) == {0: {"A27"}}


def test_dali4sw_walks_each_event_to_its_end():
    commands = [
        dapc(27, 254, end=True),                     # 0: short press
        [5, 0, 1, 44],                               # 1: long press start: SetTimer 30 s (not a frame)
        group_command(3, 8),                         # 2:   G3 ON AND STEP UP
        [1 | END, 0x17, 255, 1],                     # 3:   broadcast UP, end of event
        dapc(40, 0, end=True),                       # 4: unused leftover
    ]
    array = "5,0:" + bank({SHORT_PRESS: 0, LONG_PRESS_START: 1}, commands)
    assert dali4sw_targets(array) == {1: {"A27", "G3", "broadcast"}}


def test_dali4sw_unused_input_has_no_targets():
    assert dali4sw_targets("6,0:" + bank({}, [], leftovers=[dapc(5, 254, end=True)])) == {2: set()}
    assert dali4sw_targets("") == {}


def test_load_decodes_dali4sw_only(tmp_path):
    dali4sw = bank({SHORT_PRESS: 0}, [dapc(27, 200, end=True)])
    other = bank({SHORT_PRESS: 0}, [dapc(5, 254, end=True)])  # another unit's layout, not DALI4sw commands
    (tmp_path / "project.dali").write_text(f"""<Project>
  <Port Address="TCP:DALI1">
    <HmiDevices><Device Address="27" DevType="6"/></HmiDevices>
    <HmiCDevices>
      <Device CDaliAddr="10" UnitName="DALI4sw" Dali2DataArray="4,0:{dali4sw}">
        <Instance InstNum="0" InstType="IT1-PushBtns" Comment_BasicFn="Usr,A27"/>
      </Device>
      <Device CDaliAddr="22" UnitName="DALImiw" Dali2DataArray="4,0:{other}">
        <Instance InstNum="0" InstType="IT3-OccupSens"/>
      </Device>
    </HmiCDevices>
  </Port>
</Project>""")
    (tmp_path / "daliscenes.xml").write_text("<Scenes/>")
    project = load(tmp_path)
    assert project.local_targets == {("b0", 10, 0): {"A27"}}
    assert ("b0", 22, 0, "IT3-OccupSens", "") in project.controls


@pytest.mark.parametrize(("folder", "golden"), PROJECTS)
def test_golden_files(tmp_path, folder, golden):
    if golden is None:
        pytest.skip("set FOXSOFT_GOLDEN to compare the output")
    written = write(folder, tmp_path)
    if os.environ.get("UPDATE_GOLDEN"):
        golden.mkdir(exist_ok=True)
        for f in written:
            (golden / f.name).write_text(f.read_text(encoding="utf-8"), encoding="utf-8")
    for f in written:
        assert f.read_text(encoding="utf-8") == (golden / f.name).read_text(encoding="utf-8"), f.name


@pytest.mark.parametrize(("folder", "golden"), PROJECTS)
def test_everything_imported_starts_disabled(folder, golden):
    package, _, _ = convert(folder)
    assert package["automation"] and all(a["initial_state"] is False for a in package["automation"])


def test_owned_scenes_start_enabled():
    package, _, _ = convert(SAMPLE, owned={1})
    states = {a["id"]: a["initial_state"] for a in package["automation"]}
    assert states["foxsoft_1_time0"] is True and states["foxsoft_2_input0"] is False


def test_sample_project():
    p = load(SAMPLE)
    assert p.buses == {0: "b0", 1: "b1"}
    assert p.local_targets[("b0", 11, 0)] == {"A5"}  # a DALI4swT has the same banks
    assert ("b0", 20, 0) not in p.local_targets      # a DALImiw does not
    assert p.gear_names[("b1", 0)] == "Hall ceiling" and p.group_names[("b0", 1)] == "Kitchen"
    assert p.metagroups == {0: ("Kitchen and hall", [("b0", 1), ("b1", 2)])}
    package, rules, report = convert(SAMPLE)
    assert package["timer"]["foxsoft_4"]["duration"] == "00:10:00"
    assert [r.source for r in rules.rules] == ["A5", "broadcast"]
    assert "Kitchen on: Holiday" in report and "b0 cA11/IN0 (IT1-PushBtns, local: A5)" in report


@pytest.mark.parametrize(("folder", "golden"), PROJECTS)
def test_no_device_config_writes(folder, golden):
    package, _, _ = convert(folder)
    allowed = {"foxtron_dali.gear_command", "foxtron_dali.recall_scene", "script.turn_on", "script.turn_off",
               "timer.start", "timer.cancel", "input_number.set_value", "input_boolean.turn_on",
               "input_boolean.turn_off"}

    def actions(seq):
        for step in seq:
            if "action" in step:
                yield step["action"]
            for key in ("then", "else"):
                yield from actions(step.get(key, []))
    used = {a for s in package["script"].values() for a in actions(s["sequence"])}
    used |= {a for au in package["automation"] for a in actions(au["actions"])}
    assert used <= allowed


def zipped(folder: Path, prefix: str = "USB/FoxoftDali/", extra: dict[str, bytes] | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for f in sorted(folder.iterdir()):
            z.write(f, prefix + folder.name + "/" + f.name)
        for name, data in (extra or {}).items():
            z.writestr(name, data)
    return buf.getvalue()


def test_load_zip_reads_the_project_folder():
    data = zipped(SAMPLE, extra={"__MACOSX/USB/._project.dali": b"junk",
                                 "USB/FoxoftDali/Sample/FoxoftDali.log": b"log",
                                 "USB/other/readme.txt": b"x"})
    from_zip = load_zip(data)
    assert from_zip.folder.name == "Sample"
    imp_zip, imp_dir = Importer(from_zip), Importer(load(SAMPLE))
    imp_zip.convert(), imp_dir.convert()
    assert imp_zip.package() == imp_dir.package() and imp_zip.report() == imp_dir.report()


def test_load_zip_rejects_bad_backups(monkeypatch):
    def zip_of(files: dict[str, bytes]) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            for name, content in files.items():
                z.writestr(name, content)
        return buf.getvalue()
    project = (SAMPLE / "project.dali").read_bytes()
    scenes = (SAMPLE / "daliscenes.xml").read_bytes()
    with pytest.raises(BackupError, match="no project.dali"):
        load_zip(zip_of({"x/daliscenes.xml": scenes}))
    with pytest.raises(BackupError, match="more than one project.dali"):
        load_zip(zip_of({"a/project.dali": project, "b/project.dali": project}))
    with pytest.raises(BackupError, match="both needed"):
        load_zip(zip_of({"a/project.dali": project}))
    with pytest.raises(BackupError, match="daliscenes.xml"):
        load_zip(zip_of({"a/project.dali": project, "a/daliscenes.xml": b"<Dali><Screen>"}))
    monkeypatch.setattr(foxsoft, "MAX_FILE_BYTES", 1000)
    with pytest.raises(BackupError, match="larger than"):
        load_zip(zip_of({"a/project.dali": project, "a/daliscenes.xml": scenes}))


def test_bus_names_swap_the_buses():
    p = load(SAMPLE, {0: "b1", 1: "b0"})
    assert p.gear_names[("b0", 0)] == "Hall ceiling" and p.gear_names[("b1", 1)] == "Kitchen ceiling"
    assert p.rules.rules[0].source_bus == "b1" and p.rules.rules[0].target_bus == "b0"


def test_simple_scenes_become_scene_entities():
    p = load(SAMPLE)
    assert [s.id for s in simple_scenes(p)] == [1, 2]
    entities = {1: "scene.foxsoft_kitchen_on", 2: "scene.foxsoft_kitchen_off"}
    imp = Importer(p, scene_entities=entities,
                   event_entities=lambda bus, ca, inst: f"event.{bus}_ca{ca}_in{inst}" if ca == 10 else None,
                   group_entities=lambda bus, g: "light.kitchen" if (bus, g) == ("b0", 1) else None,
                   customize=False)
    kitchen_off = next(s for s in p.scenes if s.id == 2)
    assert imp.scene_actions(kitchen_off) == [
        {"action": "foxtron_dali.gear_command", "data": {"bus": "b0", "target": "G1", "command": "off"}},
        {"action": "foxtron_dali.gear_command", "data": {"bus": "b0", "target": "G1", "command": "off"}},
        {"action": "foxtron_dali.gear_command", "data": {"bus": "b1", "target": "G2", "command": "off"}}]
    imp.convert()
    pkg = imp.package()
    assert "homeassistant" not in pkg
    assert pkg["light"][0]["entities"] == ["light.kitchen", "light.dali_b1_g2"]
    assert "foxsoft_1" not in pkg["script"] and "foxsoft_2" not in pkg["script"] and "foxsoft_4" in pkg["script"]
    autos = {a["id"]: a for a in pkg["automation"]}
    # A button trigger on the event entity, running the scene entity
    assert autos["foxsoft_1_input0"]["triggers"] == [
        {"trigger": "state", "entity_id": "event.b0_ca10_in1", "not_from": ["unavailable", "unknown"]}]
    assert autos["foxsoft_1_input0"]["conditions"] == [
        {"condition": "state", "entity_id": "event.b0_ca10_in1", "attribute": "event_type", "state": "short_press"}]
    assert autos["foxsoft_1_input0"]["actions"] == [
        {"action": "scene.turn_on", "target": {"entity_id": "scene.foxsoft_kitchen_on"}}]
    # cA11 has no event entity here: the raw bus event stays
    assert autos["foxsoft_2_input0"]["triggers"][0]["event_type"] == "foxtron_dali_input"
    assert autos["foxsoft_1_time0"]["actions"][0]["action"] == "scene.turn_on"
    # Calls from scripts (RmtScene, next scene) go to the scene entity too
    night_off = pkg["script"]["foxsoft_5"]["sequence"]
    assert night_off[2] == night_off[-1] == {"action": "scene.turn_on", "target": {"entity_id": "scene.foxsoft_kitchen_off"}}
