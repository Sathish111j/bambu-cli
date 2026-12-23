"""Commands that talk to a printer on the local network — the app's Device tab."""

from __future__ import annotations

import json
import sys
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from . import config, gcode, profiles, slicer
from . import printer as prn
from .cli_util import confirm, done, ints, out, table
from .printer import SPEED_LEVELS, Mqtt, PrinterConfig, PrinterError, describe
from .project import colour

STALE = (
    "sliced by bambu-cli 0.2.0 or older without the printer's own G-code ({what}); don't print it — "
    "slice the model or project again"
)


def _cfg(a) -> PrinterConfig:
    return config.get(getattr(a, "printer_name", None))


def _sent(a, confirmed: bool, message: str, **data) -> None:
    done(message + ("" if confirmed else " (sent; the printer didn't confirm)"), a.json, confirmed=confirmed, **data)


def cmd_printer_add(a):
    cfg = PrinterConfig(ip=a.ip, serial=a.serial.strip().upper(), access_code=a.code.strip(), name=a.name)
    config.add(cfg, make_default=not a.no_default)
    done(f"Saved printer {cfg.name!r} ({cfg.model or 'unknown model'}, {cfg.ip}). Test it with: bambu status", a.json)


def cmd_printer_list(a):
    data = config.all_printers()
    rows = [
        {
            "name": name,
            "model": prn.SERIAL_MODELS.get(p["serial"][:3]),
            "ip": p["ip"],
            "serial": p["serial"],
            "default": "yes" if name == data.get("default") else None,
        }
        for name, p in data["printers"].items()
    ]
    table(rows, a.json, "No printers saved yet. Find yours with `bambu printer discover`.")


def cmd_printer_remove(a):
    config.remove(a.name)
    done(f"Removed {a.name!r}", a.json)


def cmd_printer_default(a):
    config.set_default(a.name)
    done(f"{a.name!r} is now the default printer", a.json)


def cmd_printer_discover(a):
    if not a.json:
        print(f"Listening for printers for {a.seconds:g} s …", file=sys.stderr)
    table(
        prn.discover(a.seconds), a.json, "No printer announced itself. Same network? Is the Mac's firewall blocking it?"
    )


def cmd_status(a):
    if a.watch and a.interval < 1:
        raise SystemExit("error: --interval must be 1 or more seconds")
    cfg = _cfg(a)
    with Mqtt(cfg) as m:
        m.refresh()  # once; after that the printer sends its changes by itself
        while True:
            state = dict(m.state) if a.raw else describe(m.state)
            if a.watch and a.json:
                print(json.dumps(state, default=str), flush=True)  # one JSON object per line
            else:
                if a.watch:
                    print("\033[2J\033[H", end="")
                    print(f"{cfg.name} @ {cfg.ip}   {time.strftime('%H:%M:%S')}   (Ctrl+C to stop)\n")
                out(state, a.json)
            if not a.watch:
                break
            time.sleep(a.interval)


def _simple(action: str, confirm_msg: str | None = None):
    def run(a):
        if confirm_msg:
            confirm(confirm_msg, a.yes)
        with Mqtt(_cfg(a)) as m:
            _sent(a, getattr(m, action)(), f"{action.replace('_', ' ').capitalize()}")

    return run


def cmd_light(a):
    with Mqtt(_cfg(a)) as m:
        ok = m.light(a.state == "on")
        if (m.cfg.model or "").startswith("Bambu Lab H"):  # these have a second lamp
            m.light(a.state == "on", "chamber_light2")
    _sent(a, ok, f"Light {a.state}")


def cmd_speed(a):
    with Mqtt(_cfg(a)) as m:
        _sent(a, m.speed(a.level), f"Speed set to {a.level}")


def cmd_temp(a):
    lines = []
    for value, top, code in ((a.nozzle, 350, "M104"), (a.bed, 120, "M140")):
        if value is None:
            continue
        if not 0 <= value <= top:
            raise SystemExit(f"error: {'--nozzle' if code == 'M104' else '--bed'} must be 0–{top} °C")
        lines.append(f"{code} S{value}")
    if not lines:
        raise SystemExit("error: give --nozzle and/or --bed")
    with Mqtt(_cfg(a)) as m:
        _sent(a, m.gcode("\n".join(lines)), "Temperature set: " + "; ".join(lines))


def cmd_fan(a):
    if not 0 <= a.percent <= 100:
        raise SystemExit("error: fan speed must be 0–100 %")
    with Mqtt(_cfg(a)) as m:
        _sent(a, m.fan(a.which, a.percent), f"{a.which.capitalize()} fan at {a.percent} %")


def _idle(m: Mqtt, doing: str) -> None:
    m.refresh()
    if m.state.get("gcode_state") in prn.BUSY:
        raise PrinterError(f"The printer is busy ({describe(m.state)['state']}); can't {doing} now")


def cmd_home(a):
    confirm("Home all axes? The print head and bed will move.", a.yes)
    with Mqtt(_cfg(a)) as m:
        _idle(m, "home")
        _sent(a, m.home(), "Homing")


def cmd_jog(a):
    moves = [(axis, getattr(a, axis)) for axis in "xyz" if getattr(a, axis)]
    if not moves:
        raise SystemExit("error: give --x, --y and/or --z (mm)")
    if any(abs(d) > 100 for _, d in moves):
        raise SystemExit("error: move at most 100 mm at a time")
    text = ", ".join(f"{axis.upper()} {d:+g} mm" for axis, d in moves)
    confirm(f"Move {text}? Make sure nothing is in the way.", a.yes)
    with Mqtt(_cfg(a)) as m:
        _idle(m, "move")
        oks = [m.jog(axis, d) for axis, d in moves]
    _sent(a, all(oks), f"Moved {text}")


def cmd_extrude(a):
    if not a.length or abs(a.length) > 100:
        raise SystemExit("error: length must be between -100 and 100 mm (negative = pull back)")
    confirm(f"Push {a.length:g} mm of filament through the nozzle?", a.yes)
    with Mqtt(_cfg(a)) as m:
        _idle(m, "extrude")
        hot = float(m.state.get("nozzle_temper", 0) or 0)
        if hot < 170:
            raise PrinterError(f"The nozzle is at {hot:.0f} °C; heat it first (`bambu temp --nozzle 220`)")
        _sent(a, m.extrude(a.length), f"Extruding {a.length:g} mm")


def cmd_calibrate_printer(a):
    what = a.what or ["bed-leveling", "vibration"]
    confirm(f"Start printer calibration ({', '.join(what)})? It moves and heats the printer; clear the bed.", a.yes)
    with Mqtt(_cfg(a)) as m:
        _idle(m, "calibrate")
        _sent(a, m.calibrate(what), f"Calibration started: {', '.join(what)}")


def cmd_option(a):
    with Mqtt(_cfg(a)) as m:
        _sent(a, m.set_option(a.name, a.state == "on"), f"{a.name} {a.state}")


def cmd_skip(a):
    if a.file:
        rows = plate_objects(Path(a.file), a.plate)
        numbers = ints(a.objects, "OBJECTS")
        bad = [n for n in numbers if not 1 <= n <= len(rows)]
        if bad:
            raise SystemExit(f"error: plate {a.plate} has {len(rows)} object(s); no object {bad[0]}")
        ids, names = [rows[n - 1]["id"] for n in numbers], [rows[n - 1]["name"] for n in numbers]
    else:
        ids = ints(a.objects, "OBJECTS")
        names = [str(i) for i in ids]
    confirm(f"Stop printing {', '.join(names)} (the rest continues)? This cannot be undone.", a.yes)
    with Mqtt(_cfg(a)) as m:
        _sent(a, m.skip_objects(ids), f"Skipping {', '.join(names)}")


def cmd_clear_error(a):
    with Mqtt(_cfg(a)) as m:
        m.refresh()
        _sent(a, m.clear_error(), "Error message cleared")


def cmd_version(a):
    with Mqtt(_cfg(a)) as m:
        rows = [{"module": v.get("name"), "firmware": v.get("sw_ver"), "hardware": v.get("hw_ver"),
                 "serial": v.get("sn")} for v in m.get_versions()]  # fmt: skip
    table(rows, a.json)


# ------------------------------------------------------------------ AMS


def _tray(text: str) -> int | None:
    """'external' or a tray number: 1–4 = AMS 1, 5–8 = AMS 2 … → Bambu's 0-based number."""
    if text == "external":
        return None
    if not text.isdigit() or not 1 <= int(text) <= 16:
        raise SystemExit(f"error: tray must be 1–16 or 'external', got {text!r}")
    return int(text) - 1


def cmd_ams_list(a):
    with Mqtt(_cfg(a)) as m:
        table(prn.trays(m.refresh()), a.json, "No AMS found and no external spool set.")


def cmd_ams_load(a):
    tray = _tray(a.tray)
    if tray is None:
        raise SystemExit("error: the external spool is loaded by hand at the printer")
    confirm(f"Load filament from tray {a.tray}? The nozzle heats to {a.temp} °C.", a.yes)
    with Mqtt(_cfg(a)) as m:
        _idle(m, "load filament")
        _sent(a, m.load_filament(tray, a.temp), f"Loading tray {a.tray}")


def cmd_ams_unload(a):
    confirm(f"Unload the filament? The nozzle heats to {a.temp} °C.", a.yes)
    with Mqtt(_cfg(a)) as m:
        _idle(m, "unload filament")
        _sent(a, m.load_filament(None, a.temp), "Unloading")


def cmd_ams_set(a):
    cfg = _cfg(a)
    machine = profiles.pick("machine", cfg.model) if cfg.model else None
    name = profiles.pick("filament", a.filament, printer=machine)
    data = profiles.resolve("filament", name)

    def first(key: str, default: str = "") -> str:
        v = data.get(key, default)
        return str(v[0] if isinstance(v, list) and v else v)

    low, high = (int(float(first(f"nozzle_temperature_range_{k}", d))) for k, d in (("low", "190"), ("high", "240")))
    ids = str(data.get("filament_id", "")), str(data.get("setting_id", ""))
    with Mqtt(cfg) as m:
        ok = m.set_tray(_tray(a.tray), *ids, first("filament_type"), colour(a.color), low, high)
    _sent(a, ok, f"Tray {a.tray} set to {name} {colour(a.color)}")


def cmd_ams_read(a):
    tray = _tray(a.tray)
    if tray is None:
        raise SystemExit("error: only AMS trays have a tag reader")
    with Mqtt(_cfg(a)) as m:
        _idle(m, "read the spool tag")
        _sent(a, m.read_rfid(tray), f"Reading the tag of tray {a.tray}")


def cmd_ams_control(a):
    with Mqtt(_cfg(a)) as m:
        _sent(a, m.ams_control(a.action), f"AMS {a.action}")


# ------------------------------------------------------------------ files, printing


def cmd_gcode(a):
    confirm(f"Send raw G-code to the printer: {a.lines!r}?", a.yes)
    with Mqtt(_cfg(a)) as m:
        _sent(a, m.gcode(a.lines.replace("\\n", "\n")), "G-code sent")


def cmd_raw(a):
    try:
        payload = json.loads(a.payload)
        [(section, body)] = payload.items()
        fields = dict(body)
        command = fields.pop("command")
    except (ValueError, AttributeError, KeyError, TypeError):
        raise SystemExit('error: give JSON like \'{"print": {"command": "pause"}}\'') from None
    fields.pop("sequence_id", None)
    confirm(f"Send raw MQTT command {payload}?", a.yes)
    with Mqtt(_cfg(a)) as m:
        _sent(a, m.send(section, command, **fields), "Command sent")


def _progress(sent, total):
    pct = sent * 100 // total if total else 100
    print(f"\rUploading … {pct:3d}%", end="", file=sys.stderr, flush=True)
    if sent >= total:
        print(file=sys.stderr)


def cmd_upload(a):
    name = prn.upload(_cfg(a), Path(a.file), a.remote_name, progress=None if a.json else _progress)
    out({"uploaded": name}, a.json)


def cmd_files(a):
    out(prn.list_files(_cfg(a), a.path), a.json)


def cmd_download(a):
    dest = Path(a.output or Path(a.remote_name).name)
    if dest.is_dir():
        dest = dest / Path(a.remote_name).name
    if dest.exists() and not a.force:
        raise SystemExit(f"error: {dest} already exists; use -o or --force")
    out(str(prn.download(_cfg(a), a.remote_name, dest)), a.json)


def cmd_delete(a):
    confirm(f"Delete {a.remote_name!r} from the printer's storage?", a.yes)
    prn.delete_file(_cfg(a), a.remote_name)
    done(f"Deleted {a.remote_name}", a.json)


def cmd_snapshot(a):
    dest = Path(a.output or f"snapshot-{time.strftime('%Y%m%d-%H%M%S')}.jpg")
    out(str(prn.snapshot(_cfg(a), dest)), a.json)


def _slice_info(path: Path, plate: int) -> ET.Element | None:
    with zipfile.ZipFile(path) as z:
        if "Metadata/slice_info.config" not in z.namelist():
            return None
        root = ET.fromstring(z.read("Metadata/slice_info.config"))
    for el in root.findall("plate"):
        if any(m.get("key") == "index" and m.get("value") == str(plate) for m in el.findall("metadata")):
            return el
    return None


def used_filaments(path: Path, plate: int) -> list[dict]:
    el = _slice_info(path, plate)
    return [
        {"id": int(f.get("id", 1)), "type": f.get("type", ""), "color": f.get("color", "")}
        for f in (el.findall("filament") if el is not None else [])
    ]


def plate_objects(path: Path, plate: int) -> list[dict]:
    gcode.check_plate(path, plate)
    el = _slice_info(path, plate)
    return [
        {"id": int(o.get("identify_id", 0)), "name": o.get("name", "")}
        for o in (el.findall("object") if el is not None else [])
    ]


def _mapping(a, path: Path, state: dict) -> list[int] | None:
    """Which AMS tray feeds each filament (None = external spool)."""
    used = used_filaments(path, a.plate)
    if a.ams_map:
        trays = [_tray(t.strip()) for t in a.ams_map.split(",")]
        if len(trays) != len(used):
            raise SystemExit(f"error: plate {a.plate} uses {len(used)} filament(s); --ams-map has {len(trays)}")
        if None in trays:
            raise SystemExit("error: --ams-map takes AMS tray numbers only")
        mapping = [-1] * max(f["id"] for f in used)
        for f, t in zip(used, trays, strict=True):
            mapping[f["id"] - 1] = t if t is not None else -1
        return mapping
    if a.ams:
        return prn.match_trays(used, prn.trays(state))
    if len(used) > 1:
        raise PrinterError(f"Plate {a.plate} uses {len(used)} filaments; add --ams (or --ams-map 1,2,…)")
    return None


def cmd_print(a, run_slice, report):
    cfg = _cfg(a)
    path = Path(a.file)
    if not path.exists():
        raise PrinterError(f"File not found: {path}")
    if not path.name.lower().endswith(".gcode.3mf"):
        # A model or project: slice it first with the same options as `bambu slice`.
        a.models = [a.file]
        plate, a.plate = a.plate, None  # number plates as in the finished file
        res = run_slice(a)
        a.plate = plate
        if not a.json:
            report(res, False)
        path = res.output
    info = gcode.info(path, a.plate)
    if info["stale_gcode"]:
        raise PrinterError(f"{path.name} was {STALE.format(what=', '.join(info['stale_gcode']))}")
    if cfg.model and info.get("printer_model") and cfg.model != info["printer_model"]:
        raise PrinterError(f"{path.name} was sliced for {info['printer_model']}, but {cfg.name} is a {cfg.model}")
    with Mqtt(cfg) as m:
        _idle(m, "start a print")
        mapping = _mapping(a, path, m.state)
        nozzle, wanted = m.state.get("nozzle_diameter"), str(info.get("printer") or "")
        if nozzle and " nozzle" in wanted and f" {nozzle} nozzle" not in wanted:
            raise PrinterError(f"{path.name} was sliced for {wanted}, but the printer reports a {nozzle} mm nozzle")
    when = slicer.fmt_duration(info["seconds"]) if info.get("seconds") else "unknown time"
    feed = "external spool" if mapping is None else "AMS trays " + ", ".join(str(t + 1) for t in mapping if t >= 0)
    confirm(
        f"Start printing {path.name} (plate {a.plate}, ~{when}, {info.get('filament_g', '?')} g, {feed}) "
        f"on {cfg.name}? Make sure the bed is clear.",
        a.yes,
    )
    remote = prn.upload(cfg, path, progress=None if a.json else _progress)
    with Mqtt(cfg) as m:
        ok = m.start_print(
            remote,
            plate=a.plate,
            bed_leveling=not a.no_level,
            timelapse=a.timelapse,
            use_ams=mapping is not None,
            ams_mapping=mapping,
            flow_cali=not a.no_flow_cali,
            vibration_cali=not a.no_vibration_cali,
        )
    out({"started": remote, "plate": a.plate, "estimated": when, "filament_from": feed, "confirmed": ok}, a.json)


def cmd_print_stored(a):
    if a.ams_map:
        trays = [_tray(t.strip()) for t in a.ams_map.split(",")]
    confirm(
        f"Start printing {a.remote_name} (plate {a.plate}) from {a.printer_name or 'the printer'}'s storage? "
        "Its settings can't be checked from here. Make sure the bed is clear.",
        a.yes,
    )
    with Mqtt(_cfg(a)) as m:
        _idle(m, "start a print")
        mapping = [-1 if t is None else t for t in trays] if a.ams_map else None
        ok = m.start_print(a.remote_name.lstrip("/"), plate=a.plate, bed_leveling=not a.no_level,
                           timelapse=a.timelapse, use_ams=mapping is not None, ams_mapping=mapping)  # fmt: skip
    _sent(a, ok, f"Started {a.remote_name}")


def add_commands(sub, add_slice_options, run_slice, report) -> None:
    def ask(p):
        p.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation")

    pr = sub.add_parser("printer", help="find and manage printers").add_subparsers(
        dest="sub", required=True, metavar="action"
    )
    p = pr.add_parser("discover", help="find Bambu printers on this network")
    p.add_argument("--seconds", type=float, default=6)
    p.set_defaults(fn=cmd_printer_discover)
    p = pr.add_parser("add", help="save a printer (IP, serial, access code from its screen)")
    p.add_argument("--ip", required=True)
    p.add_argument("--serial", required=True)
    p.add_argument("--code", required=True, help="8-digit LAN access code")
    p.add_argument("--name", default="a1mini")
    p.add_argument("--no-default", action="store_true")
    p.set_defaults(fn=cmd_printer_add)
    p = pr.add_parser("list", help="show saved printers")
    p.set_defaults(fn=cmd_printer_list)
    p = pr.add_parser("default", help="choose the printer used when -p isn't given")
    p.add_argument("name")
    p.set_defaults(fn=cmd_printer_default)
    p = pr.add_parser("remove", help="forget a printer")
    p.add_argument("name")
    p.set_defaults(fn=cmd_printer_remove)

    p = sub.add_parser("status", help="live printer status")
    p.add_argument("-w", "--watch", action="store_true", help="keep refreshing")
    p.add_argument("--interval", type=float, default=5)
    p.add_argument("--raw", action="store_true", help="full raw report")
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("print", help="(slice if needed,) upload and start a print")
    p.add_argument("file", help=".gcode.3mf, or a model or project to slice first")
    add_slice_options(p)
    p.add_argument("--plate", type=int, default=1)
    p.add_argument("--no-level", action="store_true", help="skip auto bed leveling")
    p.add_argument("--no-flow-cali", action="store_true", help="skip flow calibration")
    p.add_argument("--no-vibration-cali", action="store_true", help="skip vibration calibration")
    p.add_argument("--timelapse", action="store_true")
    p.add_argument("--ams", action="store_true", help="feed from the AMS; trays are matched by material and colour")
    p.add_argument("--ams-map", metavar="T,T", help="AMS tray for each used filament in order, e.g. 1,3")
    ask(p)
    p.set_defaults(fn=lambda a: cmd_print(a, run_slice, report))

    p = sub.add_parser("print-stored", help="start a file that's already on the printer (see `bambu files`)")
    p.add_argument("remote_name")
    p.add_argument("--plate", type=int, default=1)
    p.add_argument("--no-level", action="store_true", help="skip auto bed leveling")
    p.add_argument("--timelapse", action="store_true")
    p.add_argument("--ams-map", metavar="T,T", help="AMS tray for each filament in order")
    ask(p)
    p.set_defaults(fn=cmd_print_stored)

    for name, msg, helptext in (
        ("pause", None, "pause the current print"),
        ("resume", None, "resume a paused print"),
        ("stop", "Stop (cancel) the current print? This cannot be undone.", "cancel the current print"),
    ):
        p = sub.add_parser(name, help=helptext)
        ask(p)
        p.set_defaults(fn=_simple(name, msg))

    p = sub.add_parser("skip", help="stop printing some objects while the rest continues")
    p.add_argument("objects", metavar="OBJECTS", help="object numbers on the plate, e.g. 2,3 (raw ids without --file)")
    p.add_argument("--file", help="the .gcode.3mf that's printing, to look up its objects")
    p.add_argument("--plate", type=int, default=1)
    ask(p)
    p.set_defaults(fn=cmd_skip)

    p = sub.add_parser("light", help="turn the printer light on/off")
    p.add_argument("state", choices=["on", "off"])
    p.set_defaults(fn=cmd_light)

    p = sub.add_parser("speed", help="set print speed mode")
    p.add_argument("level", choices=list(SPEED_LEVELS))
    p.set_defaults(fn=cmd_speed)

    p = sub.add_parser("temp", help="set nozzle/bed target temperature (°C, 0 = off)")
    p.add_argument("--nozzle", type=int)
    p.add_argument("--bed", type=int)
    p.set_defaults(fn=cmd_temp)

    p = sub.add_parser("fan", help="set a fan's speed")
    p.add_argument("which", choices=list(prn.FANS))
    p.add_argument("percent", type=int)
    p.set_defaults(fn=cmd_fan)

    p = sub.add_parser("home", help="home all axes")
    ask(p)
    p.set_defaults(fn=cmd_home)

    p = sub.add_parser("jog", help="move the axes by hand")
    for axis in "xyz":
        p.add_argument(f"--{axis}", type=float, metavar="MM")
    ask(p)
    p.set_defaults(fn=cmd_jog)

    p = sub.add_parser("extrude", help="push (or pull back) filament")
    p.add_argument("length", type=float, metavar="MM")
    ask(p)
    p.set_defaults(fn=cmd_extrude)

    ams = sub.add_parser("ams", help="AMS and spools: list, load, unload, set, read").add_subparsers(
        dest="sub", required=True, metavar="action"
    )
    p = ams.add_parser("list", help="what's in the trays")
    p.set_defaults(fn=cmd_ams_list)
    p = ams.add_parser("load", help="load a tray into the nozzle")
    p.add_argument("tray", help="1–4 = AMS 1, 5–8 = AMS 2, …")
    p.add_argument("--temp", type=int, default=220)
    ask(p)
    p.set_defaults(fn=cmd_ams_load)
    p = ams.add_parser("unload", help="pull the filament back out")
    p.add_argument("--temp", type=int, default=220)
    ask(p)
    p.set_defaults(fn=cmd_ams_unload)
    p = ams.add_parser("set", help="tell the printer which filament is in a tray")
    p.add_argument("tray", help="1–16 or external")
    p.add_argument("filament", help="filament preset, e.g. 'PLA Basic'")
    p.add_argument("--color", required=True, metavar="HEX")
    p.set_defaults(fn=cmd_ams_set)
    p = ams.add_parser("read", help="read a Bambu spool's tag again")
    p.add_argument("tray")
    p.set_defaults(fn=cmd_ams_read)
    p = ams.add_parser("control", help="answer an AMS problem")
    p.add_argument("action", choices=["resume", "reset", "pause", "done", "abort"])
    p.set_defaults(fn=cmd_ams_control)

    p = sub.add_parser("calibrate-printer", help="run the printer's own calibration")
    p.add_argument("what", nargs="*", metavar="WHAT",
                   help=f"{', '.join(prn.CALIBRATIONS)} (default: bed-leveling vibration)")  # fmt: skip
    ask(p)
    p.set_defaults(fn=cmd_calibrate_printer)

    p = sub.add_parser("option", help="printer options: sound, auto-recovery, detections, timelapse, …")
    p.add_argument("name", choices=list(prn.OPTIONS))
    p.add_argument("state", choices=["on", "off"])
    p.set_defaults(fn=cmd_option)

    p = sub.add_parser("clear-error", help="dismiss the error shown on the printer")
    p.set_defaults(fn=cmd_clear_error)

    p = sub.add_parser("firmware", help="firmware versions of the printer and its modules")
    p.set_defaults(fn=cmd_version)

    p = sub.add_parser("gcode", help="send raw G-code lines (advanced)")
    p.add_argument("lines")
    ask(p)
    p.set_defaults(fn=cmd_gcode)

    p = sub.add_parser("upload", help="copy a file to the printer's storage")
    p.add_argument("file")
    p.add_argument("--remote-name")
    p.set_defaults(fn=cmd_upload)

    p = sub.add_parser("files", help="list files on the printer")
    p.add_argument("path", nargs="?", default="/")
    p.set_defaults(fn=cmd_files)

    p = sub.add_parser("download", help="copy a file (e.g. a timelapse) from the printer")
    p.add_argument("remote_name")
    p.add_argument("-o", "--output")
    p.add_argument("--force", action="store_true", help="replace an existing file")
    p.set_defaults(fn=cmd_download)

    p = sub.add_parser("delete", help="delete a file from the printer")
    p.add_argument("remote_name")
    ask(p)
    p.set_defaults(fn=cmd_delete)

    p = sub.add_parser("snapshot", help="save a photo from the printer camera")
    p.add_argument("-o", "--output")
    p.set_defaults(fn=cmd_snapshot)

    p = sub.add_parser("raw", help="send a raw MQTT JSON command (advanced)")
    p.add_argument("payload", help='e.g. \'{"print": {"command": "pause"}}\'')
    ask(p)
    p.set_defaults(fn=cmd_raw)
