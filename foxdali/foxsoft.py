"""FOXsoft importer: a FoxoftDali project folder -> HA package, forwarding rules and a report.

Input files (FoxoftDali export or C:\\FoxoftDali on the tablet): project.dali (buses, gear,
control devices), dalinames.xml (names, Mem labels), daliscenes.xml (scenes and their
triggers), forwrules.xml, metagroups.xml. Output, for review before anything reaches HA:

- `foxsoft.yaml`: an HA package. Every scene becomes `script.foxsoft_<id>` that sends the same
  DALI commands through the foxtron_dali services. Scene triggers become automations, all with
  `initial_state: false` (design: imported items start disabled), except for the scenes HA has
  taken over (`owned`), whose automations are `initial_state: true`. `NextScene` delays of 30 s or
  more become restorable `timer` helpers (D8), shorter ones a script delay. `Mem[n]` becomes
  `input_number.foxsoft_mem_<n>`. Meta groups become light groups; names go to `customize`.
- `forwarding.yaml`: the forwarding rules (`foxtron_dali.import_rules` format).
- `report.md`: what was skipped and why, and which wall buttons and sensors depend on FOXsoft.

Semantics follow FOXsoft as far as the export shows them; anything that only drives the
tablet UI (button highlight state, dimmer and value widgets) is reported, not imported.

The Home Assistant integration uses the same converter on an uploaded backup zip (`load_zip`).
It imports command-only scenes as its own scene entities (`simple_scenes`, `Importer.scene_actions`)
and offers the rest as a package that calls those scenes (`scene_entities`) and triggers on its
event entities (`event_entities`) instead of raw bus events.
"""
from __future__ import annotations

import io
import re
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from . import dali4sw
from .forwarding import Rule, RuleSet

TIMER_MIN_DELAY = 30.0  # seconds; shorter NextScene delays stay inside the script

# FOXsoft CommandNum -> foxtron_dali.gear_command name
GEAR_COMMANDS = {
    0: "off", 1: "up", 2: "down", 3: "step_up", 4: "step_down", 5: "recall_max_level",
    6: "recall_min_level", 7: "step_down_and_off", 8: "on_and_step_up", 10: "go_to_last_active_level",
}
# FOXsoft CommandNum -> python-dali class name, as in the foxtron_dali_command event
EVENT_COMMANDS = {
    0: "Off", 1: "Up", 2: "Down", 3: "StepUp", 4: "StepDown", 5: "RecallMaxLevel",
    6: "RecallMinLevel", 7: "StepDownAndOff", 8: "OnAndStepUp", 10: "GoToLastActiveLevel",
}
DIRECT = 288
SPECIAL = 289  # DaliUserSpec: Mem, Pause, RmtScene
SCENE_FIRST, SCENE_LAST = 16, 31
QUERIES = {144 + n for n in range(16)} | {160 + n for n in range(16)} | {152}
CONFIG_WRITES = {33, 257} | set(range(32, 130))  # DTR, store actual level, store as scene, …
WEEKDAYS = {"Mo": "mon", "Tu": "tue", "We": "wed", "Th": "thu", "Fr": "fri", "Sa": "sat", "Su": "sun"}
UI_ONLY_SCENES = {"DimmerSceneUp", "DimmerSceneDn", "ValueScene", "FillerScene"}
UI_ONLY_EVENTS = {"PressButton", "ReleaseButton", "DrawValue_Mem"}
DT_RELAY = "7"
# IEC 62386-301 push-button event codes (FOXsoft EventNum) -> event entity event type
BUTTON_EVENTS = {0: "button_released", 1: "button_pressed", 2: "short_press", 5: "double_press",
                 9: "long_press_start", 11: "long_press_repeat", 12: "long_press_stop",
                 14: "button_free", 15: "button_stuck"}
# Backup zip limits (the upload is untrusted): whole zip, entries, one file uncompressed.
MAX_ZIP_BYTES = 20 * 1024 * 1024
MAX_ZIP_ENTRIES = 500
MAX_FILE_BYTES = 10 * 1024 * 1024


class BackupError(ValueError):
    """The upload is not a usable FOXsoft backup."""


@dataclass
class Scene:
    id: int
    label: str
    type: str
    element: ET.Element

    @property
    def script(self) -> str:
        return f"foxsoft_{self.id}"

    @property
    def title(self) -> str:
        return self.label.replace(",,", " / ").replace("//", " / ")


@dataclass
class Project:
    folder: Path
    bus_names: dict[int, str] = field(default_factory=dict)  # FOXsoft bus index -> name, default b<index>
    buses: dict[int, str] = field(default_factory=dict)
    relays: set[tuple[str, int]] = field(default_factory=set)
    gear: set[tuple[str, int]] = field(default_factory=set)
    controls: list[tuple[str, int, int, str, str]] = field(default_factory=list)  # bus, cA, inst, type, local fn
    local_targets: dict[tuple[str, int, int], set[str]] = field(default_factory=dict)  # DALI4sw local actions
    gear_names: dict[tuple[str, int], str] = field(default_factory=dict)
    group_names: dict[tuple[str, int], str] = field(default_factory=dict)
    mem_labels: dict[int, str] = field(default_factory=dict)
    metagroups: dict[int, tuple[str, list[tuple[str, int]]]] = field(default_factory=dict)
    scenes: list[Scene] = field(default_factory=list)
    rules: RuleSet = field(default_factory=RuleSet)

    def bus(self, index: str | int) -> str:
        i = int(index)
        return self.buses.get(i) or self.bus_names.get(i, f"b{i}")


def dali4sw_targets(array: str) -> dict[int, set[str]]:
    """Addresses each DALI4sw input acts on by itself, from FOXsoft's Dali2DataArray, which
    holds memory banks 4-7 (instances 0-3) as `bank,offset:values;…` (dali4sw.decode)."""
    banks: dict[int, list[int]] = {}
    for seg in array.split(";"):
        key, _, values = seg.partition(":")
        if not values or "," not in key:
            continue
        bank, offset = (int(x) for x in key.split(","))
        if offset == 0:
            banks[bank] = [int(x) for x in values.split(",") if x.strip()]
    out = {}
    for inst in range(4):
        data = banks.get(dali4sw.FIRST_BANK + inst)
        if not data or data[0] != dali4sw.LAST_LOCATION:
            continue
        try:
            out[inst] = set(dali4sw.decode(bytes(data), inst).targets)
        except ValueError:
            out[inst] = set()
    return out


def _children(e: ET.Element, tag: str) -> list[ET.Element]:
    found = e.find(tag)
    return [] if found is None else list(found)


def _xml(read: Callable[[str], bytes | None], name: str) -> ET.Element | None:
    data = read(name)
    if data is None:
        return None
    try:
        return ET.fromstring(data)  # expat limits entity expansion; no DTDs are loaded
    except ET.ParseError as err:
        raise BackupError(f"{name}: {err}") from err


def load(folder: str | Path, bus_names: dict[int, str] | None = None) -> Project:
    """A FOXsoft project folder -> Project. `bus_names`: FOXsoft bus index -> bus name."""
    folder = Path(folder)

    def read(name: str) -> bytes | None:
        path = folder / name
        return path.read_bytes() if path.exists() else None
    return _load(read, folder, bus_names)


def load_zip(data: bytes, bus_names: dict[int, str] | None = None) -> Project:
    """A zip of a FOXsoft backup folder -> Project, read in memory with size limits.

    The project folder is the one holding `project.dali`, at any depth; files elsewhere (the
    log, `.bak` copies, macOS `__MACOSX`) are ignored."""
    if len(data) > MAX_ZIP_BYTES:
        raise BackupError(f"the zip is larger than {MAX_ZIP_BYTES // 2**20} MB")
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as err:
        raise BackupError("not a zip file") from err
    infos = [i for i in z.infolist() if not i.is_dir() and not i.filename.startswith("__MACOSX/")]
    if len(infos) > MAX_ZIP_ENTRIES:
        raise BackupError(f"more than {MAX_ZIP_ENTRIES} files in the zip")
    projects = [i for i in infos if PurePosixPath(i.filename).name.lower() == "project.dali"]
    if not projects:
        raise BackupError("no project.dali in the zip")
    if len(projects) > 1:
        raise BackupError("more than one project.dali in the zip: "
                          + ", ".join(sorted(i.filename for i in projects)))
    folder = PurePosixPath(projects[0].filename).parent
    files = {PurePosixPath(i.filename).name.lower(): i for i in infos
             if PurePosixPath(i.filename).parent == folder}

    def read(name: str) -> bytes | None:
        info = files.get(name.lower())
        if info is None:
            return None
        if info.file_size > MAX_FILE_BYTES:
            raise BackupError(f"{name} is larger than {MAX_FILE_BYTES // 2**20} MB")
        with z.open(info) as f:
            content = f.read(MAX_FILE_BYTES + 1)
        if len(content) > MAX_FILE_BYTES:  # the size in the zip directory was wrong
            raise BackupError(f"{name} is larger than {MAX_FILE_BYTES // 2**20} MB")
        return content
    return _load(read, Path(folder.name or "backup"), bus_names)


def _load(read: Callable[[str], bytes | None], folder: Path, bus_names: dict[int, str] | None) -> Project:
    p = Project(folder, dict(bus_names or {}))
    project = _xml(read, "project.dali")
    scenes = _xml(read, "daliscenes.xml")
    if project is None or scenes is None:
        raise BackupError("project.dali and daliscenes.xml are both needed")
    for port in project.iter("Port"):
        m = re.search(r":DALI(\d+)$", port.get("Address", ""))
        index = int(m.group(1)) - 1 if m else len(p.buses)
        bus = p.buses.setdefault(index, p.bus_names.get(index, f"b{index}"))
        for d in _children(port, "HmiDevices"):
            a = int(d.get("Address"))
            p.gear.add((bus, a))
            if d.get("DevType") == DT_RELAY:
                p.relays.add((bus, a))
        for d in _children(port, "HmiCDevices"):
            ca = int(d.get("CDaliAddr"))
            for i in d.iter("Instance"):
                p.controls.append((bus, ca, int(i.get("InstNum")), i.get("InstType", ""), i.get("Comment_BasicFn", "")))
            if not d.get("UnitName", "").startswith("DALI4sw"):
                continue  # DALI4sw and DALI4swT share the layout; others (DALImiw, …) do not
            for inst, targets in dali4sw_targets(d.get("Dali2DataArray", "")).items():
                p.local_targets[(bus, ca, inst)] = targets

    names = _xml(read, "dalinames.xml")
    if names is not None:
        for tag, target in (("Devices/Device", p.gear_names), ("Groups/Group", p.group_names)):
            for e in names.iterfind(f"BaseLanguage/{tag}"):
                a = int(e.get("Address"))
                for index, bus in p.buses.items():
                    label = (e.get("Label") if index == 0 else e.get(f"Label_b{index}")) or ""
                    if label.strip():
                        target[(bus, a)] = label.strip()
        for m in names.iter("MemVal"):
            p.mem_labels[int(m.get("MemIdx"))] = m.get("Label", "")

    meta = _xml(read, "metagroups.xml")
    if meta is not None:
        for g in meta.iter("MetaGroup"):
            p.metagroups[int(g.get("Index"))] = (
                g.get("Label", ""), [(p.bus(d.get("DaliBusIndex")), int(d.get("GroupIndex"))) for d in g])

    for s in scenes.iter("Scene"):
        p.scenes.append(Scene(int(s.get("SceneId")), s.get("SceneLabel", ""), s.get("SceneType", ""), s))

    fw = _xml(read, "forwrules.xml")
    if fw is not None:
        for rules in fw.iter("Rules"):
            src = p.bus(rules.get("SrcDaliBusIndex"))
            for r in rules.iter("Rule"):
                kind = {"A": "A", "G": "G"}.get(r.get("AddrType"), "broadcast")
                address = f"{kind}{r.get('Addr')}" if kind != "broadcast" else "broadcast"
                p.rules.rules.append(Rule(
                    source_bus=src, source=address, target_bus=p.bus(r.get("TrgDaliBusIndex")),
                    commands=(int(r.get("CmdNumStart")), int(r.get("CmdNumEnd"))), owner="foxsoft"))
    return p


def simple_scenes(project: Project) -> list[Scene]:
    """On scenes that only send DALI commands (no pauses, Mem, calls, conditions, next scene or
    off commands): the integration imports these as its own scene entities (design D1)."""
    out = []
    for s in project.scenes:
        e = s.element
        commands = e.findall("Commands/Command")
        nums = [int(c.get("CommandNum")) for c in commands]
        if (s.type == "OnScene" and nums and e.find("NextScene") is None
                and not e.findall("ConditionScenes/ConditionScene") and not e.findall("OffCommands/Command")
                and all(n in GEAR_COMMANDS or n == DIRECT or SCENE_FIRST <= n <= SCENE_LAST or n in QUERIES
                        for n in nums)
                and any(n not in QUERIES for n in nums)):
            out.append(s)
    return out


class Importer:
    def __init__(self, project: Project, owned: set[int] | None = None, *,
                 scene_entities: dict[int, str] | None = None,
                 event_entities: Callable[[str, int, int], str | None] | None = None,
                 group_entities: Callable[[str, int], str | None] | None = None,
                 customize: bool = True) -> None:
        """`scene_entities`: scene id -> entity id of scenes imported as scene entities; they get
        no script, and everything that ran them calls `scene.turn_on`. `event_entities`: (bus,
        device, instance) -> event entity id, or None; push-button triggers then use the entity.
        `group_entities`: (bus, group) -> light entity id, or None, for the meta group helpers.
        `customize`: put the names into the package (off when the integration imported them)."""
        self.p = project
        self.owned = owned or set()  # scene ids HA has taken over from FOXsoft: automations on
        self.scene_entities = scene_entities or {}
        self.event_entities = event_entities
        self.group_entities = group_entities
        self.customize = customize
        self.by_label = {s.label: s for s in project.scenes}
        self.scripts: dict[str, dict] = {}
        self.automations: list[dict] = []
        self.timers: dict[str, dict] = {}
        self.mems: set[int] = set()
        self.toggles: dict[str, dict] = {}
        self.skipped: dict[str, list[str]] = defaultdict(list)
        self.counts: Counter = Counter()
        self.cancelled: set[int] = set()  # scenes some event cancels (CallSceneTo0)

    # --- commands ----------------------------------------------------------------------------

    def targets(self, c: ET.Element) -> list[tuple[str, str]]:
        kind, a = c.get("AddrType"), c.get("Address")
        if kind == "MG":
            return [(bus, f"G{g}") for bus, g in self.p.metagroups.get(int(a), ("", []))[1]]
        bus = self.p.bus(c.get("DaliBusIndex"))
        if kind == "A":
            return [(bus, f"A{a}")]
        if kind == "G":
            return [(bus, f"G{a}")]
        if kind == "Bcast":
            return [(bus, "broadcast")]
        return []

    def action(self, scene: Scene, c: ET.Element) -> list[dict]:
        num = int(c.get("CommandNum"))
        spec = c.get("DaliUserSpec")
        if num == SPECIAL and spec == "Mem":
            idx = int(c.get("Address"))
            self.mems.add(idx)
            return [{"action": "input_number.set_value", "target": {"entity_id": f"input_number.foxsoft_mem_{idx}"},
                     "data": {"value": int(c.get("FadeTime"))}}]
        if num == SPECIAL and spec == "Pause":
            return [{"delay": {"milliseconds": int(c.get("Value"))}}]
        if num == SPECIAL and spec == "RmtScene":
            target = self.by_label.get(c.get("SceneName", ""))
            if target is None:
                self.skipped["Calls to scenes that do not exist"].append(f"{scene.title} → {c.get('SceneName')}")
                return []
            return [self.run_action(target)]
        out = []
        if num in GEAR_COMMANDS or num == DIRECT or SCENE_FIRST <= num <= SCENE_LAST:
            if num == DIRECT and c.get("FadeTime") not in (None, "-1"):
                self.counts["fade times ignored"] += 1
            for bus, target in self.targets(c):
                if num == DIRECT:
                    out.append({"action": "foxtron_dali.gear_command",
                                "data": {"bus": bus, "target": target, "command": "dapc", "level": int(c.get("Value"))}})
                elif num in GEAR_COMMANDS:
                    out.append({"action": "foxtron_dali.gear_command",
                                "data": {"bus": bus, "target": target, "command": GEAR_COMMANDS[num]}})
                else:
                    out.append({"action": "foxtron_dali.recall_scene",
                                "data": {"bus": bus, "target": target, "scene": num - SCENE_FIRST}})
            return out
        if num in QUERIES:
            self.counts["queries dropped (state tracking reads levels itself)"] += 1
            return []
        reason = "Device configuration writes (not imported)" if num in CONFIG_WRITES else "Unsupported commands"
        self.skipped[reason].append(f"{scene.title}: {c.get('FoxComment', num)}")
        return []

    def actions(self, scene: Scene, section: str) -> list[dict]:
        out: list[dict] = []
        for c in scene.element.findall(f"{section}/Command"):
            out += self.action(scene, c)
        return out

    def scene_actions(self, scene: Scene) -> list[dict]:
        """The foxtron_dali actions a command-only scene sends, for a scene entity."""
        return self.actions(scene, "Commands")

    def group_entity(self, bus: str, group: int) -> str:
        found = self.group_entities(bus, group) if self.group_entities else None
        return found or f"light.dali_{bus}_g{group}"

    def run_action(self, scene: Scene) -> dict:
        if scene.id in self.scene_entities:
            return {"action": "scene.turn_on", "target": {"entity_id": self.scene_entities[scene.id]}}
        return {"action": "script.turn_on", "target": {"entity_id": f"script.{scene.script}"}}

    # --- scenes ------------------------------------------------------------------------------

    def convert(self) -> None:
        for s in self.p.scenes:
            for c in s.element.iterfind("EventCommands/Command"):
                if c.get("WhatEventDo") == "CallSceneTo0":
                    self.cancelled.add(s.id)
        for s in self.p.scenes:
            if s.type in UI_ONLY_SCENES:
                self.skipped[f"Tablet-only {s.type} (use the light entity)"].append(s.title)
                continue
            writes = [c.get("FoxComment", "") for c in s.element.iterfind("*/Command")
                      if int(c.get("CommandNum")) in CONFIG_WRITES and c.get("WhatEventDo") is None]
            if writes:
                self.skipped["Scenes that write device configuration (not imported)"].append(
                    f"{s.title}: {len(writes)} writes, e.g. {writes[0]}")
                continue
            if s.id in self.scene_entities:
                self.counts["scenes imported as scene entities"] += 1
            else:
                self.scene(s)
            self.triggers(s)

    def scene(self, s: Scene) -> None:
        seq = self.actions(s, "Commands")
        for cond in s.element.iterfind("ConditionScenes/ConditionScene"):
            target = self.by_label.get(cond.get("SceneLabel", ""))
            if target is None:
                self.skipped["Calls to scenes that do not exist"].append(f"{s.title} → {cond.get('SceneLabel')}")
                continue
            idx = int(cond.get("Address"))
            self.mems.add(idx)
            seq.append({"if": [{"condition": "numeric_state", "entity_id": f"input_number.foxsoft_mem_{idx}",
                                "above": int(cond.get("Value")) - 0.5, "below": int(cond.get("Value")) + 0.5}],
                        "then": [self.run_action(target)]})
        nxt = s.element.find("NextScene")
        if nxt is not None:
            target = self.by_label.get(nxt.get("SceneLabel", ""))
            delay = float(nxt.get("Delay"))
            if target is None:
                self.skipped["Calls to scenes that do not exist"].append(f"{s.title} → {nxt.get('SceneLabel')} (next)")
            elif delay >= TIMER_MIN_DELAY:
                timer = f"timer.{s.script}"
                self.timers[s.script] = {"name": f"FOXsoft {s.title}", "restore": True,
                                         "duration": _hms(delay)}
                seq.append({"action": "timer.start", "target": {"entity_id": timer}})
                self.automations.append(self.automation(
                    s, "timer", [{"trigger": "event", "event_type": "timer.finished",
                                  "event_data": {"entity_id": timer}}],
                    [self.run_action(target)], f"after {_hms(delay)} → {target.title}"))
            else:
                seq += [{"delay": {"milliseconds": round(delay * 1000)}}, self.run_action(target)]
        if s.type == "ToggleScene":
            flag = f"input_boolean.{s.script}"
            self.toggles[s.script] = {"name": f"FOXsoft {s.title}"}
            seq = [{"if": [{"condition": "state", "entity_id": flag, "state": "on"}],
                    "then": [*self.actions(s, "OffCommands"),
                             {"action": "input_boolean.turn_off", "target": {"entity_id": flag}}],
                    "else": [*seq, {"action": "input_boolean.turn_on", "target": {"entity_id": flag}}]}]
            self.skipped["Toggle state follows only the script itself (tablet button state not imported)"].append(s.title)
        elif s.element.find("OffCommands") is not None and len(s.element.find("OffCommands")):
            self.scripts[f"{s.script}_off"] = {"alias": f"FOXsoft {s.title} (off)", "mode": "parallel",
                                                "sequence": self.actions(s, "OffCommands")}
        self.scripts[s.script] = {"alias": f"FOXsoft {s.title}", "mode": "parallel", "max": 10,
                                  "sequence": seq}
        self.counts["scripts"] += 1

    def cancel_actions(self, s: Scene) -> list[dict] | None:
        """What cancels a running scene; None for a scene entity, which has nothing running."""
        if s.id in self.scene_entities:
            self.counts["cancel triggers dropped (scene entities finish at once)"] += 1
            return None
        if s.script in self.timers:
            return [{"action": "timer.cancel", "target": {"entity_id": f"timer.{s.script}"}}]
        return [{"action": "script.turn_off", "target": {"entity_id": f"script.{s.script}"}}]

    def triggers(self, s: Scene) -> None:
        run = [self.run_action(s)]
        for t in s.element.iterfind("OnTriggers/OnTrigger"):
            kind, days = t.get("Trigger"), t.get("WeekTimer")
            conditions = [] if days == "Every" else [{"condition": "time", "weekday": [WEEKDAYS[days]]}]
            if kind == "Time":
                at = (t.text or "").split("T")[-1]
                if t.get("Correction") not in (None, "+00:00"):
                    self.counts["time-trigger corrections ignored"] += 1
                trigger = {"trigger": "time", "at": at}
                desc = f"{days} {at}"
            elif kind in ("Dusk", "Dawn"):
                trigger = {"trigger": "sun", "event": "sunset" if kind == "Dusk" else "sunrise",
                           "offset": _offset(t.get("Correction", "+00:00"))}
                desc = f"{days} {kind.lower()} {t.get('Correction')}"
            else:
                self.skipped["Unsupported time triggers"].append(f"{s.title}: {kind}")
                continue
            self.automations.append(self.automation(s, "time", [trigger], run, desc, conditions))
        for e in s.element.iterfind("EventCommands/CDaliEvent"):
            what = e.get("WhatEventDo")
            bus, ca, inst, code = self.p.bus(e.get("DaliBusIndex")), int(e.get("CAddress")), int(e.get("CInstance")), int(e.get("EventNum"))
            if what in UI_ONLY_EVENTS:
                self.counts[f"{what} events skipped (tablet button state)"] += 1
                continue
            actions = self.cancel_actions(s) if what == "CallSceneTo0" else run
            if actions is None:
                continue
            entity = self.event_entities(bus, ca, inst) if self.event_entities and code in BUTTON_EVENTS else None
            if entity:
                # The integration's event entity: readable in the automation editor.
                trigger = {"trigger": "state", "entity_id": entity, "not_from": ["unavailable", "unknown"]}
                when = [{"condition": "state", "entity_id": entity, "attribute": "event_type",
                         "state": BUTTON_EVENTS[code]}]
                desc = f"{bus} cA{ca} IN{inst} {BUTTON_EVENTS[code]}"
            else:
                trigger = {"trigger": "event", "event_type": "foxtron_dali_input",
                           "event_data": {"bus": bus, "device": ca, "instance": inst, "code": code}}
                when, desc = [], f"{bus} cA{ca} IN{inst} event {code}"
            self.automations.append(self.automation(s, "input", [trigger], actions, desc, when))
        for c in s.element.iterfind("EventCommands/Command"):
            what = c.get("WhatEventDo")
            if what in UI_ONLY_EVENTS:
                self.counts[f"{what} events skipped (tablet button state)"] += 1
                continue
            num = int(c.get("CommandNum"))
            data: dict[str, Any] = {}
            when: list = []
            if num == DIRECT:
                # Value: a level, -1 any level, -2 any level above 0 ("Direct(>0)")
                value = int(c.get("Value"))
                data = {"command": "DAPC"}
                if value == -2:
                    when = [{"condition": "template", "value_template": "{{ trigger.event.data.power > 0 }}"}]
                elif value >= 0:
                    data["power"] = value
            elif num in EVENT_COMMANDS:
                data = {"command": EVENT_COMMANDS[num]}
            elif SCENE_FIRST <= num <= SCENE_LAST:
                data = {"command": "GoToScene", "param": num - SCENE_FIRST}
            else:
                self.skipped["Unsupported bus-command triggers"].append(f"{s.title}: {c.get('FoxComment')}")
                continue
            for bus, target in self.targets(c):
                trigger = {"trigger": "event", "event_type": "foxtron_dali_command",
                           "event_data": {"bus": bus, "target": target, **data}}
                actions = self.cancel_actions(s) if what == "CallSceneTo0" else run
                if actions is None:
                    continue
                verb = "cancel" if what == "CallSceneTo0" else "run"
                self.automations.append(self.automation(
                    s, "command", [trigger], actions, f"{verb} on {data['command']} {bus} {target}", when))

    def automation(self, s: Scene, kind: str, triggers: list, actions: list, desc: str,
                   conditions: list | None = None) -> dict:
        n = sum(1 for a in self.automations if a["id"].startswith(f"foxsoft_{s.id}_{kind}"))
        self.counts[f"automations ({kind})"] += 1
        owner = "ha" if s.id in self.owned else "foxsoft"
        return {"id": f"foxsoft_{s.id}_{kind}{n}", "alias": f"FOXsoft {s.title} ({desc})",
                "description": f"Imported from FOXsoft (owner: {owner}).", "initial_state": owner == "ha",
                "mode": "queued", "triggers": triggers, "conditions": conditions or [], "actions": actions}

    # --- output ------------------------------------------------------------------------------

    def package(self) -> dict:
        p = self.p
        pkg: dict[str, Any] = {}
        if self.customize:
            # Light and relay names are device names (set in HA), so only groups here.
            pkg["homeassistant"] = {"customize": {f"light.dali_{bus}_g{g}": {"friendly_name": label}
                                                  for (bus, g), label in sorted(p.group_names.items())}}
        if p.metagroups:
            pkg["light"] = [{"platform": "group", "name": f"FOXsoft {label}", "unique_id": f"foxsoft_mg{idx}",
                             "entities": [self.group_entity(bus, g) for bus, g in groups]}
                            for idx, (label, groups) in sorted(p.metagroups.items())]
        if self.mems:
            pkg["input_number"] = {f"foxsoft_mem_{i}": {"name": f"FOXsoft Mem[{i}] {p.mem_labels.get(i, '')}".strip(),
                                                        "min": 0, "max": 255, "step": 1, "mode": "box"}
                                   for i in sorted(self.mems)}
        if self.toggles:
            pkg["input_boolean"] = dict(sorted(self.toggles.items()))
        if self.timers:
            pkg["timer"] = dict(sorted(self.timers.items()))
        pkg["script"] = dict(sorted(self.scripts.items(), key=lambda kv: _natural(kv[0])))
        pkg["automation"] = sorted(self.automations, key=lambda a: _natural(a["id"]))
        return pkg

    def report(self) -> str:
        p = self.p
        lines = [f"# FOXsoft import report: {p.folder.name}", "",
                 "Everything below is generated; automations start **disabled** (`initial_state: false`).", "",
                 "## Imported", ""]
        lines += [f"- {k}: {v}" for k, v in sorted(self.counts.items())]
        lines += [f"- timers (restorable): {len(self.timers)}", f"- Mem helpers: {len(self.mems)}",
                  f"- forwarding rules: {len(p.rules.rules)}", f"- names: {len(p.gear_names) + len(p.group_names)}",
                  f"- meta groups: {len(p.metagroups)}", "", "## Not imported", ""]
        for reason, items in sorted(self.skipped.items()):
            lines.append(f"### {reason} ({len(items)})")
            lines += [f"- {i}" for i in sorted(set(items))]
            lines.append("")
        lines += ["## Wall buttons and sensors that depend on FOXsoft", "",
                  "Inputs whose function needs FOXsoft (now: the imported automations or forwarding):", ""]
        lines += self.dependencies()
        return "\n".join(lines).rstrip() + "\n"

    def dependencies(self) -> list[str]:
        p = self.p
        used: dict[tuple[str, int, int], set[str]] = defaultdict(set)
        for s in p.scenes:
            for e in s.element.iterfind("EventCommands/CDaliEvent"):
                if e.get("WhatEventDo") not in UI_ONLY_EVENTS:
                    used[(p.bus(e.get("DaliBusIndex")), int(e.get("CAddress")), int(e.get("CInstance")))].add(
                        f"event {e.get('EventNum')} → {s.title}")
        forwarded = {(r.source_bus, r.source): r.target_bus for r in p.rules.rules}
        for (bus, ca, inst), targets in p.local_targets.items():
            for t in sorted(targets):
                if (bus, t) in forwarded:
                    used[(bus, ca, inst)].add(f"acts on {t}, forwarded to {forwarded[(bus, t)]}")
        out = []
        types = {(b, ca, i): k for b, ca, i, k, _ in p.controls}
        for key in sorted(used):
            bus, ca, inst = key
            local = ", ".join(sorted(p.local_targets.get(key, ()))) or "-"
            out.append(f"- {bus} cA{ca}/IN{inst} ({types.get(key, '?')}, local: {local}): "
                       + "; ".join(sorted(used[key])))
        return out or ["- none"]


def _hms(seconds: float) -> str:
    s = int(round(seconds))
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def _offset(correction: str) -> str:
    sign = "-" if correction.startswith("-") else "+"
    hh, mm = correction.lstrip("+-").split(":")
    return f"{sign}{int(hh):02d}:{int(mm):02d}:00"


def _natural(text: str) -> list:
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", text)]


def convert(folder: str | Path, owned: set[int] | None = None) -> tuple[dict, RuleSet, str]:
    """Folder or backup zip -> (HA package dict, forwarding rules, report markdown). `owned`: scene
    ids HA runs."""
    path = Path(folder)
    project = load_zip(path.read_bytes()) if path.suffix.lower() == ".zip" else load(path)
    imp = Importer(project, owned)
    imp.convert()
    return imp.package(), project.rules, imp.report()


def load_owned(path: str | Path | None) -> set[int]:
    """`ha-owned.yaml`: {scenes: [288, ...]} -> {288, ...}."""
    import yaml

    if not path:
        return set()
    return {int(i) for i in (yaml.safe_load(Path(path).read_text()) or {}).get("scenes") or []}


def write(folder: str | Path, out: str | Path, owned: set[int] | None = None) -> list[Path]:
    import yaml

    package, rules, report = convert(folder, owned)
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    files = {
        "foxsoft.yaml": "# Generated by `python -m foxdali import-foxsoft`; review before use.\n"
                        + yaml.safe_dump(package, sort_keys=False, allow_unicode=True, width=120),
        "forwarding.yaml": yaml.safe_dump(rules.to_dict(), sort_keys=False, allow_unicode=True),
        "report.md": report,
    }
    for name, text in files.items():
        (out / name).write_text(text, encoding="utf-8")
    return [out / n for n in files]
