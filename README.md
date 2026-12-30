# foxdali

Python library for Foxtron DALI converters, on top of
[python-dali](https://github.com/sde1000/python-dali): DALI2net and DALInet over TCP, DALIusb
and DALI232 over a serial port (`pip install 'foxdali[serial]'`; DALIusb tested on real hardware,
DALI232 uses the same protocol).
asyncio, no Home Assistant dependency.
Used by the Home Assistant integration
[foxtron-dali-ha](https://github.com/simonkuu/foxtron-dali-ha).

```sh
pip install foxdali             # TCP converters (DALI2net, DALInet)
pip install 'foxdali[serial]'   # also USB/serial converters (DALIusb, DALI232)
```

| Module | What |
|---|---|
| `wire` | Converter frame format: SOH/hex/checksum/ETB, signed frames, stream resync, echoes |
| `bus` | `Bus`: one DALI bus over TCP, `SerialBus` over a serial port; python-dali `send()` API, locked sequences, reconnect, `LinkDown` while down, converter info and bus power |
| `monitor` | `BusMonitor`: bus traffic → `BusCommand`, `DeviceEvent` (buttons, occupancy), `AbsoluteInput` (temperature) |
| `scan` | Read-only inventory: control gear (levels, groups, scenes, fade, DT8 colour) and, opt-in, control devices |
| `state` | Light state from bus traffic, targeted re-reads and a slow sweep |
| `forwarding` | Repeats commands seen on one bus on another (rules with YAML import/export) |
| `blinds` | Position estimate for relay-driven blinds from run time |
| `gateway` | Shares each converter port with any number of clients |
| `discovery` | Finds converters on the local network (Foxtron's UDP search) |
| `dali4sw` | DALI4sw input banks (local functions, Lighting based), event filter and scheme |
| `foxsoft` | FOXsoft project folder or backup zip → HA package (scripts, automations, timers), forwarding rules, report; the integration's FOXsoft import uses it too |
| `fake` | Fake converter for tests |

```sh
python -m foxdali discover                              # find converters on the local network
python -m foxdali monitor CONVERTER_IP                 # read-only: print decoded bus traffic
python -m foxdali scan CONVERTER_IP [--devices]         # read-only: inventory as JSON, one file per bus
python -m foxdali info CONVERTER_IP                     # read-only: serial number, versions, bus power
python -m foxdali monitor --serial /dev/ttyUSB0         # DALIusb or DALI232: one bus
python -m foxdali gateway --bus b0=CONVERTER_IP:23:23 --bus b1=CONVERTER_IP:24:24
python -m foxdali import-foxsoft FOXSOFT_FOLDER_OR_ZIP --out OUT
```

A converter port serves one client well. Connecting directly while FOXsoft or DALIconfig is
connected knocks one of them off; run them through the gateway instead.

## Development

```sh
python3 -m venv .venv && .venv/bin/pip install -e '.[test]'
.venv/bin/pytest
```

The FOXsoft import tests run on an invented project (`tests/fixtures/foxsoft-sample`, expected
output in `tests/fixtures/foxsoft-sample-import`). To check a real project as well:
`FOXSOFT_EXPORT=/path/to/project FOXSOFT_GOLDEN=/path/to/expected .venv/bin/pytest tests/test_foxsoft.py`.
`UPDATE_GOLDEN=1` rewrites the expected output after an intended change.

The bus tests use an invented installation as well: `tests/fixtures/make_sample_bus.py` writes its
scans (`scan-sample-b0.json`, `scan-sample-b1.json`) and a capture of its bus traffic
(`capture-sample.jsonl`).

## Docs

- [Design decisions](docs/design.md) (the `Dn` references in the code)
- [Converter protocol](docs/protocol.md) (summary of Foxtron's published document)
- [Foxtron devices](docs/devices.md)
- [DALI4sw memory banks](docs/dali4sw-banks.md)
- [Sensor memory banks](docs/sensor-banks.md) (DALImiw, DALImiwe, DALIpir3)
- [DALItouch panel configuration](docs/dalitouch.md)
- [Converter discovery over UDP](docs/discovery.md)

## Licence

Apache License 2.0, see [LICENSE](LICENSE). "Foxtron" and the product names are Foxtron's;
the licence gives no rights to them.
