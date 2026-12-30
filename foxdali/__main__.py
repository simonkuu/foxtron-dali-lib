"""python -m foxdali monitor|scan|info HOST [--bus b0=23 --bus b1=24]
   python -m foxdali monitor|scan|info --serial /dev/ttyUSB0      (DALI232, DALIusb: one bus, b0)

discover: find converters on the local network (Foxtron's UDP search, docs/discovery.md).

monitor: read-only; prints every frame seen on the bus, decoded.
scan:    read-only; queries all control gear (and with --devices the 24-bit control devices)
         and writes one JSON file per bus.
info:    read-only; the converter's serial number, firmware and hardware versions and bus power.
touch:   DALItouch panel configuration (docs/dalitouch.md), one bus:
         python -m foxdali touch read HOST --port 24 [--out panel.json]
         python -m foxdali touch write HOST panel.json --port 24 [--yes]
         write reads the panel first, saves a backup, shows what changes, and writes only with
         --yes; afterwards it reads the panel again and compares.
gateway: share each converter port with any number of clients (daliproxy successor):
         python -m foxdali gateway --bus b0=CONVERTER_IP:23:23 --bus b1=CONVERTER_IP:24:24
         or --options /data/options.json (HA add-on).

Connects like any other client, sends nothing but the keepalive, and prints every frame seen on
the bus, decoded. Instance 4 of a device is treated as an absolute input (temperature probe) when
given with --absolute b0:28/4.
"""
import argparse
import asyncio
import json
import logging
from datetime import datetime

from . import wire
from .bus import Bus, SerialBus
from .scan import BusScan, scan_bus
from .monitor import AbsoluteInput, BusMonitor, DeviceEvent, UnknownFrame


def describe(ev) -> str:
    if isinstance(ev, AbsoluteInput):
        return f"cA{ev.short_address}/{ev.instance_number} value {ev.value}"
    if isinstance(ev, DeviceEvent):
        return str(ev.event)
    if isinstance(ev, UnknownFrame):
        return f"unknown {ev.echo.bits}-bit {ev.echo.data:0{ev.echo.bits // 4}X}"
    answer = "" if ev.answer is None else f" -> {ev.answer}"
    return f"{ev.command}{answer}{' (ours)' if ev.ours else ''}"


def bus_specs(args) -> list[tuple[str, int]]:
    if args.serial:
        return [("b0", 0)]
    return [(name, int(port)) for name, port in (s.split("=") for s in args.bus or ["b0=23", "b1=24"])]


def make_bus(args, name: str, port: int) -> Bus:
    return SerialBus(args.host, name) if args.serial else Bus(args.host, port, name)


async def monitor(args) -> None:
    buses = []
    for name, port in bus_specs(args):
        mon = BusMonitor(name)
        if args.scan:
            with open(f"{args.scan}-{name}.json") as f:
                mon.instance_types.update(BusScan.from_json(f.read()).instance_types())
        for a in args.absolute:
            bus, rest = a.split(":")
            if bus == name:
                short, inst = rest.split("/")
                mon.set_instance_type(int(short), int(inst), 2)
        bus = make_bus(args, name, port)

        def show(echo, mon=mon):
            print(f"{datetime.now():%H:%M:%S.%f}"[:-3], mon.bus, describe(mon.decode(echo)), flush=True)

        bus.add_echo_listener(show)
        bus.add_state_listener(lambda up, n=name: print(f"{n}: {'connected' if up else 'disconnected'}"))
        bus.start()
        buses.append(bus)
    await asyncio.Event().wait()


async def scan(args) -> None:
    async def one(name, port):
        bus = make_bus(args, name, port)
        bus.start()
        await bus.wait_connected(10)
        result = await scan_bus(bus, devices=args.devices)
        await bus.stop()
        path = f"{args.out}-{name}.json"
        with open(path, "w") as f:
            f.write(result.to_json())
        print(f"{name}: {len(result.gear)} control gear, {len(result.devices)} control devices -> {path}")

    await asyncio.gather(*(one(name, port) for name, port in bus_specs(args)))


async def info(args) -> None:
    async def one(name, port):
        bus = make_bus(args, name, port)
        bus.start()
        await bus.wait_connected(10)
        await asyncio.sleep(1.5)  # the answers to the converter queries sent on connect
        i = bus.info
        power = "?" if bus.power is None else wire.SPECIAL_NAMES[bus.power]
        await bus.stop()
        print(f"{name}: serial {i.serial if i.serial is not None else '?'}, firmware {i.firmware or '?'}, "
              f"hardware {i.hardware or '?'}, {power}")

    for name, port in bus_specs(args):
        await one(name, port)


async def gateway(args) -> None:
    from .gateway import Gateway

    buses, allowed = {}, list(args.allow or [])
    if args.options:
        with open(args.options) as f:
            opts = json.load(f)
        logging.getLogger().setLevel(opts.get("log_level", "info").upper())
        for b in opts["buses"]:
            buses[b["name"]] = (b["converter_host"], int(b["converter_port"]), int(b["listen_port"]))
        allowed += opts.get("allowed_clients", [])
    for spec in args.bus or []:
        name, rest = spec.split("=")
        host, port, listen = rest.rsplit(":", 2)
        buses[name] = (host, int(port), int(listen))
    gw = Gateway(buses, allowed=allowed)
    await gw.start()
    await asyncio.Event().wait()


async def find(args) -> None:
    from .discovery import discover
    found = await discover(args.timeout, broadcasts=args.broadcast or ["255.255.255.255"],
                           hosts=args.host or [])
    for c in found:
        ports = " ".join(f"{b}={p}" for b, p in (c.bus_ports or {}).items())
        note = "" if c.is_foxtron else "  (not a Foxtron unit)"
        ident = c.mac or (f"serial {c.serial}" if c.serial else "-")
        detail = c.title or c.module or ", ".join(
            f"{k} {v}" for k, v in (("fw", c.firmware), ("hw", c.hardware), ("uid", c.uid)) if v)
        print(f"{c.host:15} {c.model or '?':9} {ident:17} {ports or '-':11} {detail}{note}")
    if not found:
        print("nothing answered")


async def touch(args) -> None:
    from .dalitouch import TouchConfig, diff, read_config, write_config
    bus = SerialBus(args.host, "b0") if args.serial else Bus(args.host, args.port, "b0")
    bus.start()
    try:
        await bus.wait_connected(10)
        status = lambda msg: print(f"  {msg}", flush=True)  # noqa: E731
        print(f"reading panel {args.panel} …", flush=True)
        current = await read_config(bus, args.panel, progress=status)
        if args.action == "read":
            text = json.dumps(current.to_dict(), ensure_ascii=False, indent=1)
            if args.out:
                with open(args.out, "w") as f:
                    f.write(text + "\n")
                print(f"wrote {args.out}")
            else:
                print(text)
            return
        backup = args.backup or f"dalitouch-backup-{datetime.now():%Y%m%d-%H%M%S}.json"
        with open(backup, "w") as f:
            f.write(json.dumps(current.to_dict(), ensure_ascii=False, indent=1) + "\n")
        print(f"backup of the panel: {backup}")
        with open(args.file) as f:
            wanted = TouchConfig.from_dict(json.load(f))
        wanted.blocks()  # check limits before touching the panel
        changes = diff(current, wanted)
        print("changes:" if changes else "no changes (the write still sets the configuration date)")
        for c in changes:
            print(f"  {c}")
        if not args.yes:
            print("dry run: nothing written (add --yes to write)")
            return
        await write_config(bus, wanted, args.panel, progress=status)
        print("written; reading back …", flush=True)
        back = await read_config(bus, args.panel)
        left = diff(wanted, back)
        print("panel matches the file" if not left else "panel differs from the file:\n  " + "\n  ".join(left))
    finally:
        await bus.stop()


async def import_foxsoft(args) -> None:
    from .foxsoft import load_owned, write
    for path in write(args.folder, args.out, load_owned(args.owned)):
        print(path)


def main() -> None:
    p = argparse.ArgumentParser(prog="python -m foxdali")
    sub = p.add_subparsers(dest="cmd", required=True)
    serial_help = "HOST is a serial port (DALI232, DALIusb), one bus b0"
    m = sub.add_parser("monitor", help="print decoded bus traffic")
    m.add_argument("host")
    m.add_argument("--bus", action="append", help="NAME=PORT (default b0=23, b1=24)")
    m.add_argument("--serial", action="store_true", help=serial_help)
    m.add_argument("--absolute", action="append", default=[], help="BUS:SHORT/INSTANCE absolute input")
    m.add_argument("--scan", help="scan output prefix (scan -> scan-b0.json) for instance types")
    s = sub.add_parser("scan", help="read-only inventory of each bus, as JSON")
    s.add_argument("host")
    s.add_argument("--bus", action="append", help="NAME=PORT (default b0=23, b1=24)")
    s.add_argument("--serial", action="store_true", help=serial_help)
    n = sub.add_parser("info", help="converter serial number, versions and bus power")
    n.add_argument("host")
    n.add_argument("--bus", action="append", help="NAME=PORT (default b0=23, b1=24)")
    n.add_argument("--serial", action="store_true", help=serial_help)
    s.add_argument("--devices", action="store_true", help="also scan 24-bit control devices (see D19)")
    s.add_argument("--out", default="scan", help="output prefix (default scan -> scan-b0.json)")
    g = sub.add_parser("gateway", help="share converter ports with many clients")
    g.add_argument("--bus", action="append", help="NAME=CONVERTER_HOST:PORT:LISTEN_PORT")
    g.add_argument("--options", help="HA add-on options.json")
    g.add_argument("--allow", action="append", help="client address or network allowed to connect (default: any)")
    d = sub.add_parser("discover", help="find converters on the local network")
    d.add_argument("--broadcast", action="append", help="broadcast address (default 255.255.255.255)")
    d.add_argument("--host", action="append", help="also probe this address directly")
    d.add_argument("--timeout", type=float, default=2.0)
    t = sub.add_parser("touch", help="read or write a DALItouch panel's configuration")
    t.add_argument("action", choices=["read", "write"])
    t.add_argument("host")
    t.add_argument("file", nargs="?", help="write: JSON from touch read, edited")
    t.add_argument("--port", type=int, default=23, help="converter or gateway port of the panel's bus")
    t.add_argument("--serial", action="store_true", help=serial_help)
    t.add_argument("--panel", type=int, default=0, help="panel address 0-15 (default 0)")
    t.add_argument("--out", help="read: write the JSON here instead of printing it")
    t.add_argument("--backup", help="write: where to save the panel's configuration first")
    t.add_argument("--yes", action="store_true", help="write: really write (default: dry run)")
    i = sub.add_parser("import-foxsoft", help="FOXsoft project folder or backup zip -> HA package, rules, report")
    i.add_argument("folder", help="folder with project.dali, daliscenes.xml, …, or a zip of it")
    i.add_argument("--out", default="foxsoft-import", help="output folder (default foxsoft-import)")
    i.add_argument("--owned", help="YAML {scenes: [ids]} of scenes HA runs (their automations start on)")
    args = p.parse_args()
    if args.cmd == "touch" and args.action == "write" and not args.file:
        p.error("touch write needs the JSON file")
    logging.basicConfig(level=logging.INFO if args.cmd == "gateway" else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        asyncio.run({"monitor": monitor, "scan": scan, "info": info, "gateway": gateway,
                     "import-foxsoft": import_foxsoft, "discover": find, "touch": touch}[args.cmd](args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
