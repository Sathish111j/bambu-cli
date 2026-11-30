"""`bambu` — command-line control of Bambu Studio slicing and Bambu Lab printers."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from . import __version__, app, config, profiles, slicer
from . import printer as prn
from .printer import SPEED_LEVELS, Mqtt, PrinterConfig, PrinterError, describe


def out(data, as_json: bool):
    if as_json:
        print(json.dumps(data, indent=2, default=str))
        return
    if isinstance(data, dict):
        width = max((len(k) for k in data), default=0)
        for k, v in data.items():
            if v is None or v == []:
                continue
            if isinstance(v, dict):
                v = ", ".join(f"{a}: {b}" for a, b in v.items())
            print(f"{k.replace('_', ' '):<{width}}  {v}")
    elif isinstance(data, list):
        for item in data:
            print(item)
    else:
        print(data)


def confirm(question: str, assume_yes: bool) -> None:
    if assume_yes:
        return
    if not sys.stdin.isatty():
        raise SystemExit(f"{question} — refusing without --yes (not an interactive terminal)")
    if input(f"{question} [y/N] ").strip().lower() not in ("y", "yes"):
        raise SystemExit("Cancelled.")


def parse_overrides(pairs: list[str]) -> dict[str, str]:
    result = {}
    for pair in pairs or []:
        if "=" not in pair:
            raise SystemExit(f"--set needs key=value, got {pair!r}")
        k, v = pair.split("=", 1)
        result[k.strip()] = v.strip()
    return result


# ------------------------------------------------------------------ slicing commands


def cmd_profiles(a):
    hits = profiles.search(a.kind, *a.terms, instantiable_only=not a.all)
    if a.printer:
        machine = profiles.pick("machine", a.printer)
        tag = slicer._printer_tag(machine)
        if tag and a.kind != "machine":
            hits = [p for p in hits if tag in p.name]
    out([p.name for p in hits], a.json)


def cmd_settings(a):
    kind = a.kind
    name = (
        profiles.pick(kind, a.profile)
        if a.profile
        else {
            "machine": slicer.DEFAULT_PRINTER,
            "process": profiles.pick("process", slicer.DEFAULT_PROCESS, must_contain="@BBL A1M"),
            "filament": profiles.pick("filament", slicer.DEFAULT_FILAMENT, must_contain="@BBL A1M"),
        }[kind]
    )
    data = profiles.resolve(kind, name)
    terms = [t.lower() for t in a.terms]
    rows = {
        k: v
        for k, v in sorted(data.items())
        if (not terms or any(t in k.lower() for t in terms)) and not k.endswith("gcode")
    }
    if not a.json:
        print(f"# {kind}: {name}")
    out(rows, a.json)


def _is_project(path: str) -> bool:
    p = path.lower()
    return p.endswith(".3mf") and not p.endswith(".gcode.3mf")


def parse_objects(specs: list[str] | None) -> dict[int, dict[str, str]]:
    """--obj "2:filament=2;sparse_infill_density=100%" → {2: {...}} (1-based model number)."""
    result: dict[int, dict[str, str]] = {}
    for spec in specs or []:
        num, sep, rest = spec.partition(":")
        if not sep or not num.strip().isdigit():
            raise SystemExit(f"--obj needs N:key=value[;key=value], got {spec!r}")
        opts = result.setdefault(int(num), {})
        for pair in filter(None, (p.strip() for p in rest.split(";"))):
            if "=" not in pair:
                raise SystemExit(f"--obj {spec!r}: expected key=value, got {pair!r}")
            k, v = pair.split("=", 1)
            opts[k.strip()] = v.strip()
    return result


def load_layout(path: str) -> tuple[list[str], dict[int, dict[str, str]], list[str], list[str]]:
    """Read a layout JSON (see README) → models, per-object options, filaments, colours."""
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError) as e:
        raise SystemExit(f"error: can't read layout {path}: {e}") from e
    base = Path(path).resolve().parent
    models, objects = [], {}
    for item in data.get("objects", []):
        model = Path(item["model"])
        model = model if model.is_absolute() else base / model
        opts = {k: str(v) for k, v in item.items() if k in slicer.OBJECT_KEYS}
        opts.update({k: str(v) for k, v in item.get("settings", {}).items()})
        for _ in range(int(item.get("copies", 1))):
            models.append(str(model))
            if opts:
                objects[len(models)] = dict(opts)
    filaments = [f["preset"] if isinstance(f, dict) else f for f in data.get("filaments", [])]
    colours = [f.get("color", "") for f in data.get("filaments", []) if isinstance(f, dict)]
    if not models:
        raise SystemExit(f"error: layout {path} has no objects")
    return models, objects, filaments, [c for c in colours if c]


def build_job(a, *, do_slice: bool = True) -> slicer.SliceJob:
    """Settings priority: explicit options > settings saved in a .3mf project > the app's
    current selection > built-in A1 mini defaults."""
    models, objects = list(a.models or []), parse_objects(getattr(a, "obj", None))
    filaments, colours = list(a.filament or []), list(a.color or [])
    if getattr(a, "layout", None):
        l_models, l_objects, l_fil, l_col = load_layout(a.layout)
        offset = len(models)
        models += l_models
        objects.update({n + offset: o for n, o in l_objects.items()})
        filaments, colours = filaments or l_fil, colours or l_col
    if not models:
        raise SystemExit("error: give model files or --layout")

    explicit = any(v for v in (a.printer, a.process, filaments, a.set, objects)) or a.plate_type is not None
    project_input = len(models) == 1 and _is_project(models[0])
    use_project = a.project_settings or (project_input and not explicit and not a.app_settings)

    sel = app.current_selection() if not a.no_app_defaults else {}
    job = slicer.SliceJob(
        models=[Path(m) for m in models],
        out_dir=Path(a.out),
        name=a.name,
        printer=a.printer or sel.get("printer") or slicer.DEFAULT_PRINTER,
        process=a.process or sel.get("process") or slicer.DEFAULT_PROCESS,
        filaments=filaments or [sel.get("filament") or slicer.DEFAULT_FILAMENT],
        colours=colours,
        plate_type=a.plate_type or slicer.DEFAULT_PLATE,
        use_project_settings=use_project,
        orient=not a.no_orient and not use_project,  # keep the layout the user made in the app
        arrange=not a.no_arrange and not use_project,
        scale=a.scale,
        rotate_x=a.rotate_x,
        rotate_y=a.rotate_y,
        rotate_z=a.rotate,
        mirror=a.mirror,
        copies=a.copies,
        overrides=parse_overrides(a.set),
        objects=objects,
        merge=a.merge,
        skip=[int(s) for s in a.skip.split(",")] if getattr(a, "skip", None) else [],
        slice=do_slice,
    )
    a.models = models  # cmd_print reads this back
    if project_input and not do_slice and not a.name:
        job.name = Path(models[0]).name[:-4] + "-cli"  # never overwrite the user's project
    return job


def cmd_model_info(a):
    rows = {}
    for f in a.files:
        info = slicer.model_info(Path(f))
        rows[f] = info
    if a.json:
        out(rows if len(rows) > 1 else next(iter(rows.values())), True)
        return
    for f, info in rows.items():
        size = f"{info.get('size_x')} × {info.get('size_y')} × {info.get('size_z')} mm"
        fits = all(float(info.get(k, 0)) <= 180 for k in ("size_x", "size_y", "size_z"))
        print(f"# {f}")
        out(
            {
                "size": size,
                "fits_a1_mini": "yes" if fits else "NO (180×180×180 mm bed)",
                "volume_cm3": round(float(info.get("volume", 0)) / 1000, 2),
                "triangles": info.get("number_of_facets"),
                "parts": info.get("number_of_parts"),
                "watertight": info.get("manifold"),
                "bounds": f"x {info.get('min_x')}…{info.get('max_x')}, y {info.get('min_y')}…{info.get('max_y')}, "
                f"z {info.get('min_z')}…{info.get('max_z')}",
            },
            False,
        )


def cmd_export_stl(a):
    files = slicer.export_stl([Path(f) for f in a.files], Path(a.out), separate=a.separate, name=a.name)
    out([str(f) for f in files], a.json)


def cmd_project_set(a):
    src = Path(a.project)
    dest = Path(a.output) if a.output else src
    if not a.set and not a.obj:
        raise SystemExit("error: give --set and/or --obj")
    result = slicer.edit_project(src, dest, settings=parse_overrides(a.set), objects=parse_objects(a.obj))
    out(result, a.json)
    if a.open:
        app.open_in_app(dest)


def cmd_slice(a):
    job = build_job(a)
    if not a.json:
        src = "project settings" if job.use_project_settings else "CLI/app settings"
        print(f"Slicing {', '.join(m.name for m in job.models)} ({src}) …", file=sys.stderr)
    res = slicer.slice_models(job)
    out(res.summary(), a.json)
    if getattr(a, "open", False):
        app.open_in_app(res.output)
    return res


def cmd_project(a):
    job = build_job(a, do_slice=False)
    res = slicer.slice_models(job)
    out(res.summary(), a.json)
    if a.open:
        app.open_in_app(res.output)
        if not a.json:
            print(
                "Opened in Bambu Studio. Edit, then File → Save, and run `bambu slice` / `bambu print` on it.",
                file=sys.stderr,
            )


def cmd_open(a):
    path = Path(a.file)
    if not path.exists():
        raise SystemExit(f"error: file not found: {path}")
    app.open_in_app(path)
    print(f"Opened {path.name} in Bambu Studio")


def cmd_app(a):
    sel = app.current_selection()
    out(
        {
            "bambu_studio": str(profiles.studio_app()),
            "running": app.is_running(),
            "version": app._app_version(),
            **{f"selected_{k}": v for k, v in sel.items()},
            "user_presets": {k: len(app.user_presets(k)) for k in profiles.KINDS},
        },
        a.json,
    )


def cmd_preset_list(a):
    kinds = [a.kind] if a.kind else list(profiles.KINDS)
    rows = {k: app.user_presets(k) for k in kinds}
    if a.json:
        out(rows, True)
        return
    any_rows = False
    for kind, presets in rows.items():
        for p in presets:
            any_rows = True
            changes = ", ".join(
                f"{k}={v[0] if isinstance(v, list) and len(set(map(str, v))) == 1 else v}"
                for k, v in p["changes"].items()
            )
            print(f"[{kind}] {p['name']}  ← {p['based_on']}" + (f"  ({changes})" if changes else ""))
    if not any_rows:
        print("No user presets yet. Create one with `bambu preset save` or in Bambu Studio.")


def cmd_preset_save(a):
    path = app.save_preset(a.kind, a.name, a.based_on, parse_overrides(a.set))
    out({"saved": a.name, "file": str(path)}, a.json)
    if not a.json:
        hint = (
            "Restart Bambu Studio to see it in the dropdown."
            if app.is_running()
            else "It will appear in Bambu Studio's dropdown."
        )
        print(hint, file=sys.stderr)


def cmd_preset_show(a):
    kind = a.kind
    data = profiles.resolve(kind, profiles.pick(kind, a.name))
    terms = [t.lower() for t in a.terms]
    out(
        {
            k: v
            for k, v in sorted(data.items())
            if (not terms or any(t in k.lower() for t in terms)) and not k.endswith("gcode")
        },
        a.json,
    )


def cmd_preset_delete(a):
    confirm(f"Delete user {a.kind} preset {a.name!r}? (also removes it from Bambu Studio)", a.yes)
    app.delete_preset(a.kind, a.name)
    print(f"Deleted {a.name}")


def cmd_info(a):
    path = Path(a.file)
    if not path.exists():
        raise SystemExit(f"error: file not found: {path}")
    info = slicer.read_3mf_info(path, a.plate)
    if not info.get("plates"):
        raise SystemExit(f"error: {path} is not a sliced .gcode.3mf file")
    if "seconds" in info:
        info["print_time"] = slicer.fmt_duration(info.pop("seconds"))
    info.pop("time_text", None)
    out({"file": str(path), **info}, a.json)


def cmd_preview(a):
    dest = Path(a.output or Path(a.file).with_suffix("").with_suffix(".png"))
    p = slicer.extract_preview(Path(a.file), dest, a.plate)
    if not p:
        raise SystemExit("No preview image in that file (is it a sliced .gcode.3mf?)")
    out(str(p), a.json)


# ------------------------------------------------------------------ printer commands


def _cfg(a) -> PrinterConfig:
    return config.get(getattr(a, "printer_name", None))


def cmd_printer_add(a):
    cfg = PrinterConfig(ip=a.ip, serial=a.serial.upper(), access_code=a.code, name=a.name)
    config.add(cfg, make_default=not a.no_default)
    print(f"Saved printer {cfg.name!r} ({cfg.ip}). Test it with: bambu status")


def cmd_printer_list(a):
    data = config.all_printers()
    rows = {
        name: f"{p['ip']}  serial {p['serial']}" + ("  (default)" if name == data.get("default") else "")
        for name, p in data["printers"].items()
    }
    out(rows or "No printers saved yet.", a.json)


def cmd_printer_remove(a):
    config.remove(a.name)
    print(f"Removed {a.name!r}")


def cmd_status(a):
    cfg = _cfg(a)
    with Mqtt(cfg) as m:
        while True:
            state = describe(m.refresh()) if not a.raw else m.refresh()
            if a.watch and not a.json:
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
            getattr(m, action)()
        print(f"Sent: {action}")

    return run


def cmd_light(a):
    with Mqtt(_cfg(a)) as m:
        m.light(a.state == "on")
    print(f"Light {a.state}")


def cmd_speed(a):
    with Mqtt(_cfg(a)) as m:
        m.speed(a.level)
    print(f"Speed set to {a.level}")


def cmd_temp(a):
    lines = []
    if a.nozzle is not None:
        lines.append(f"M104 S{a.nozzle}")
    if a.bed is not None:
        lines.append(f"M140 S{a.bed}")
    if not lines:
        raise SystemExit("Give --nozzle and/or --bed")
    with Mqtt(_cfg(a)) as m:
        m.gcode("\n".join(lines))
    print("Sent: " + "; ".join(lines))


def cmd_gcode(a):
    confirm(f"Send raw G-code to the printer: {a.lines!r}?", a.yes)
    with Mqtt(_cfg(a)) as m:
        m.gcode(a.lines)
    print("Sent.")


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


def cmd_delete(a):
    confirm(f"Delete {a.remote_name!r} from the printer's storage?", a.yes)
    prn.delete_file(_cfg(a), a.remote_name)
    print(f"Deleted {a.remote_name}")


def cmd_print(a):
    cfg = _cfg(a)
    path = Path(a.file)
    if not path.name.endswith(".gcode.3mf"):
        # A raw model or project: slice it first with the same options as `bambu slice`.
        a.models, a.name = [a.file], a.name
        res = cmd_slice(a)
        path = res.output
    info = slicer.read_3mf_info(path, a.plate)
    if info.get("printer_model") and "A1 mini" not in info["printer_model"] and not a.yes:
        print(f"Warning: file was sliced for {info['printer_model']}", file=sys.stderr)
    when = slicer.fmt_duration(info.get("seconds", 0)) if info.get("seconds") else "unknown time"
    confirm(
        f"Start printing {path.name} (plate {a.plate}, ~{when}, "
        f"{info.get('filament_g', '?')} g) on {cfg.name}? Make sure the bed is clear.",
        a.yes,
    )
    remote = prn.upload(cfg, path, progress=None if a.json else _progress)
    with Mqtt(cfg) as m:
        m.start_print(
            remote,
            plate=a.plate,
            bed_leveling=not a.no_level,
            timelapse=a.timelapse,
            use_ams=a.ams,
            flow_cali=not a.no_flow_cali,
        )
    out({"started": remote, "plate": a.plate, "estimated": when}, a.json)


def cmd_snapshot(a):
    dest = Path(a.output or f"snapshot-{time.strftime('%Y%m%d-%H%M%S')}.jpg")
    out(str(prn.snapshot(_cfg(a), dest)), a.json)


def cmd_raw(a):
    payload = json.loads(a.payload)
    section, body = next(iter(payload.items()))
    confirm(f"Send raw MQTT command {payload}?", a.yes)
    with Mqtt(_cfg(a)) as m:
        m.send(section, body.pop("command"), **body)
    print("Sent.")


# ------------------------------------------------------------------ parser


def add_slice_options(p):
    p.add_argument("--printer", help="printer profile (default: the app's current printer, else A1 mini 0.4)")
    p.add_argument("--process", help="quality preset, e.g. '0.16mm Optimal' or one of your user presets")
    p.add_argument(
        "--filament",
        action="append",
        help="filament preset; repeat for multi-colour (1st = filament 1, 2nd = filament 2, …)",
    )
    p.add_argument(
        "--color",
        action="append",
        metavar="HEX",
        help="colour of each filament in order, e.g. --color '#FF0000' --color '#FFFFFF'",
    )
    p.add_argument(
        "--obj",
        action="append",
        metavar="N:KEY=VALUE[;…]",
        help="per-object options for model N (1-based): filament=2, plate=2, x=60, y=90 "
        "(centre on the bed, mm), mirror=x, or any print setting, e.g. sparse_infill_density=100%%",
    )
    p.add_argument("--layout", help="JSON file describing objects/plates/filaments (see README)")
    p.add_argument("--rotate-x", type=float, help="rotate around X in degrees (STL/OBJ)")
    p.add_argument("--rotate-y", type=float, help="rotate around Y in degrees (STL/OBJ)")
    p.add_argument("--mirror", choices=["x", "y", "z", "xy", "xz", "yz"], help="mirror all models (STL/OBJ)")
    p.add_argument("--merge", action="store_true", help="merge all models into one multi-part object")
    p.add_argument(
        "--plate-type",
        choices=list(slicer.PLATE_TYPES),
        help="build plate (default: textured, as shipped with the A1 mini)",
    )
    p.add_argument(
        "--project-settings",
        action="store_true",
        help="force using the settings saved in a .3mf (the default for .3mf projects)",
    )
    p.add_argument(
        "--app-settings",
        action="store_true",
        help="for a .3mf project: ignore its saved settings, use the app's current selection",
    )
    p.add_argument("--no-app-defaults", action="store_true", help="don't follow the app's current selection")
    p.add_argument(
        "--set", action="append", metavar="KEY=VALUE", help="override any setting, e.g. sparse_infill_density=25%%"
    )
    p.add_argument("--scale", type=float, help="scale factor, e.g. 1.5")
    p.add_argument("--rotate", type=float, help="rotate around Z in degrees")
    p.add_argument("--copies", type=int, default=1, help="number of copies")
    p.add_argument("--no-orient", action="store_true", help="keep the model's orientation")
    p.add_argument("--no-arrange", action="store_true", help="keep the model's position")
    p.add_argument("--name", help="output file name (default: model name)")
    p.add_argument("-o", "--out", default=".", help="output folder (default: current)")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="bambu", description=__doc__)
    ap.add_argument("--version", action="version", version=f"bambu-cli {__version__}")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("-p", "--printer-name", help="saved printer to use (default: the default printer)")
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="command")

    p = sub.add_parser("profiles", help="list/search printer, process or filament profiles")
    p.add_argument("kind", choices=profiles.KINDS)
    p.add_argument("terms", nargs="*", help="words that must appear in the name")
    p.add_argument("--printer", help="only show profiles made for this printer, e.g. 'A1 mini'")
    p.add_argument("--all", action="store_true", help="include internal base profiles")
    p.set_defaults(fn=cmd_profiles)

    p = sub.add_parser("settings", help="show resolved setting values (find keys for --set)")
    p.add_argument("kind", choices=profiles.KINDS)
    p.add_argument("terms", nargs="*", help="filter keys, e.g. infill")
    p.add_argument("--profile", help="profile name (default: the A1 mini defaults)")
    p.set_defaults(fn=cmd_settings)

    p = sub.add_parser("slice", help="slice STL/3MF/STEP/OBJ into a printable .gcode.3mf")
    p.add_argument("models", nargs="*")
    add_slice_options(p)
    p.add_argument("--skip", metavar="N,N", help="leave these objects out (when slicing a .3mf project)")
    p.add_argument("--open", action="store_true", help="open the result in Bambu Studio")
    p.set_defaults(fn=cmd_slice)

    p = sub.add_parser("model-info", help="size, volume, triangles, watertight check of models")
    p.add_argument("files", nargs="+")
    p.set_defaults(fn=cmd_model_info)

    p = sub.add_parser(
        "project-set",
        help="change settings of a saved .3mf project without re-arranging it",
        description="Change global settings (--set) and/or per-object settings and filaments (--obj, objects "
        "numbered 1, 2, 3 … in project order) of a saved project. Edits the file in place unless -o is given.",
    )
    p.add_argument("project")
    p.add_argument("--set", action="append", metavar="KEY=VALUE", help="global setting, e.g. enable_support=1")
    p.add_argument("--obj", action="append", metavar="N:KEY=VALUE[;…]", help="per-object: filament=2 or any setting")
    p.add_argument("-o", "--output", help="write to this file instead of editing in place")
    p.add_argument("--open", action="store_true", help="open the result in Bambu Studio")
    p.set_defaults(fn=cmd_project_set)

    p = sub.add_parser("export-stl", help="export models or a project's objects as STL")
    p.add_argument("files", nargs="+")
    p.add_argument("--separate", action="store_true", help="one STL per object (default: one merged STL)")
    p.add_argument("--name", help="name for the merged STL")
    p.add_argument("-o", "--out", default=".")
    p.set_defaults(fn=cmd_export_stl)

    p = sub.add_parser("project", help="build an (unsliced) project .3mf to view/edit in Bambu Studio")
    p.add_argument("models", nargs="*")
    add_slice_options(p)
    p.add_argument("--open", action="store_true", help="open it in Bambu Studio")
    p.set_defaults(fn=cmd_project)

    p = sub.add_parser("open", help="open a model, project or sliced file in Bambu Studio")
    p.add_argument("file")
    p.set_defaults(fn=cmd_open)

    p = sub.add_parser("app", help="show Bambu Studio's current selection and preset counts")
    p.set_defaults(fn=cmd_app)

    ps = sub.add_parser("preset", help="user presets shared with Bambu Studio").add_subparsers(
        dest="sub", required=True, metavar="action"
    )
    p = ps.add_parser("list", help="list your user presets")
    p.add_argument("kind", nargs="?", choices=profiles.KINDS)
    p.set_defaults(fn=cmd_preset_list)
    p = ps.add_parser("save", help="create/replace a user preset (appears in the app's dropdown)")
    p.add_argument("kind", choices=profiles.KINDS)
    p.add_argument("name")
    p.add_argument("--based-on", required=True, help="preset to start from, e.g. '0.20mm Standard @BBL A1M'")
    p.add_argument("--set", action="append", metavar="KEY=VALUE", default=[], help="settings to change")
    p.set_defaults(fn=cmd_preset_save)
    p = ps.add_parser("show", help="show all resolved values of a preset")
    p.add_argument("kind", choices=profiles.KINDS)
    p.add_argument("name")
    p.add_argument("terms", nargs="*", help="filter keys")
    p.set_defaults(fn=cmd_preset_show)
    p = ps.add_parser("delete", help="delete a user preset")
    p.add_argument("kind", choices=profiles.KINDS)
    p.add_argument("name")
    p.add_argument("-y", "--yes", action="store_true")
    p.set_defaults(fn=cmd_preset_delete)

    p = sub.add_parser("info", help="print time, filament and layers of a sliced file")
    p.add_argument("file")
    p.add_argument("--plate", type=int, default=1)
    p.set_defaults(fn=cmd_info)

    p = sub.add_parser("preview", help="save the plate preview image of a sliced file")
    p.add_argument("file")
    p.add_argument("-o", "--output")
    p.add_argument("--plate", type=int, default=1)
    p.set_defaults(fn=cmd_preview)

    pr = sub.add_parser("printer", help="manage saved printers").add_subparsers(
        dest="sub", required=True, metavar="action"
    )
    p = pr.add_parser("add", help="save a printer (IP, serial, access code from its screen)")
    p.add_argument("--ip", required=True)
    p.add_argument("--serial", required=True)
    p.add_argument("--code", required=True, help="8-digit LAN access code")
    p.add_argument("--name", default="a1mini")
    p.add_argument("--no-default", action="store_true")
    p.set_defaults(fn=cmd_printer_add)
    p = pr.add_parser("list", help="show saved printers")
    p.set_defaults(fn=cmd_printer_list)
    p = pr.add_parser("remove", help="forget a printer")
    p.add_argument("name")
    p.set_defaults(fn=cmd_printer_remove)

    p = sub.add_parser("status", help="live printer status")
    p.add_argument("-w", "--watch", action="store_true", help="keep refreshing")
    p.add_argument("--interval", type=float, default=5)
    p.add_argument("--raw", action="store_true", help="full raw report")
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("print", help="(slice if needed,) upload and start a print")
    p.add_argument("file", help=".gcode.3mf, or a model to slice first")
    add_slice_options(p)
    p.add_argument("--plate", type=int, default=1)
    p.add_argument("--no-level", action="store_true", help="skip auto bed leveling")
    p.add_argument("--no-flow-cali", action="store_true", help="skip flow calibration")
    p.add_argument("--timelapse", action="store_true")
    p.add_argument("--ams", action="store_true", help="feed from the AMS lite")
    p.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation")
    p.set_defaults(fn=cmd_print)

    for name, action, msg, helptext in (
        ("pause", "pause", None, "pause the current print"),
        ("resume", "resume", None, "resume a paused print"),
        ("stop", "stop", "Stop (cancel) the current print? This cannot be undone.", "cancel the current print"),
    ):
        p = sub.add_parser(name, help=helptext)
        p.add_argument("-y", "--yes", action="store_true")
        p.set_defaults(fn=_simple(action, msg))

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

    p = sub.add_parser("gcode", help="send raw G-code lines (advanced)")
    p.add_argument("lines")
    p.add_argument("-y", "--yes", action="store_true")
    p.set_defaults(fn=cmd_gcode)

    p = sub.add_parser("upload", help="copy a file to the printer's storage")
    p.add_argument("file")
    p.add_argument("--remote-name")
    p.set_defaults(fn=cmd_upload)

    p = sub.add_parser("files", help="list files on the printer")
    p.add_argument("path", nargs="?", default="/")
    p.set_defaults(fn=cmd_files)

    p = sub.add_parser("delete", help="delete a file from the printer")
    p.add_argument("remote_name")
    p.add_argument("-y", "--yes", action="store_true")
    p.set_defaults(fn=cmd_delete)

    p = sub.add_parser("snapshot", help="save a photo from the printer camera")
    p.add_argument("-o", "--output")
    p.set_defaults(fn=cmd_snapshot)

    p = sub.add_parser("raw", help="send a raw MQTT JSON command (advanced)")
    p.add_argument("payload", help='e.g. \'{"print": {"command": "pause"}}\'')
    p.add_argument("-y", "--yes", action="store_true")
    p.set_defaults(fn=cmd_raw)
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    a = ap.parse_args(argv)
    try:
        a.fn(a)
    except (profiles.ProfileError, slicer.SliceError, PrinterError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
