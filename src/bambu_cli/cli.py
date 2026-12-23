"""`bambu` — command-line control of Bambu Studio slicing and Bambu Lab printers."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from . import __version__, app, cli_printer, cli_project, gcode, profiles, slicer
from .cli_util import confirm, done, ints, out, parse_numbered, parse_overrides, table
from .mesh import MeshError
from .printer import PrinterError
from .project import ProjectError, is_project

parse_objects = parse_numbered


# ------------------------------------------------------------------ slicing commands


def _profile_printer(text: str) -> str:
    return profiles.pick("machine", text)


def cmd_profiles(a):
    printer = _profile_printer(a.printer) if a.printer else None
    hits = profiles.search(a.kind, *a.terms, instantiable_only=not a.all, printer=printer)
    if printer and a.kind == "machine":
        hits = [p for p in hits if p.name == printer]
    out([p.name for p in hits], a.json)


def _current_presets(printer: str | None) -> dict[str, str]:
    """Printer, process and filament that fit together: explicit printer, else the app's selection."""
    sel = app.current_selection()
    machine = _profile_printer(printer) if printer else sel.get("printer", "")
    if machine not in profiles.index()["machine"]:
        machine = slicer.DEFAULT_PRINTER
    found = {"machine": machine}
    for kind in ("process", "filament"):
        name = sel.get(kind)
        usable = name in profiles.index()[kind] and profiles.is_compatible(kind, name, machine)
        found[kind] = name if name and usable else profiles.default_for(kind, machine)
    return found


def cmd_settings(a):
    kind = a.kind
    machine = _profile_printer(a.printer) if a.printer else None
    name = (
        profiles.pick(kind, a.profile, printer=machine if kind != "machine" else None)
        if a.profile
        else _current_presets(a.printer)[kind]
    )
    data = profiles.all_settings(kind, name)
    terms = [t.lower() for t in a.terms]
    rows = {
        k: v
        for k, v in sorted(data.items())
        if (any(t in k.lower() for t in terms) if terms else not k.endswith("gcode"))
    }
    if not a.json:
        print(f"# {kind}: {name}")
    out(rows, a.json)


def load_layout(path: str) -> tuple[list[str], dict[int, dict[str, str]], list[str], list[str]]:
    """Read a layout JSON (see README) → models, per-object options, filaments, colours."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise SystemExit(f"error: can't read layout {path}: {e}") from e
    base = Path(path).resolve().parent
    models, objects = [], {}
    if not isinstance(data, dict):
        raise SystemExit(f'error: layout {path} must be a JSON object with an "objects" list')
    for i, item in enumerate(data.get("objects", []), start=1):
        if not isinstance(item, dict) or not item.get("model"):
            raise SystemExit(f'error: layout {path}: object {i} has no "model"')
        unknown = set(item) - slicer.OBJECT_KEYS - {"model", "copies", "settings"}
        if unknown:
            raise SystemExit(f"error: layout {path}: object {i}: unknown key {sorted(unknown)[0]!r} "
                             "(print settings go inside \"settings\")")  # fmt: skip
        model = Path(item["model"]).expanduser()
        model = model if model.is_absolute() else base / model
        opts = {k: str(v) for k, v in item.items() if k in slicer.OBJECT_KEYS}
        opts.update({k: str(v) for k, v in item.get("settings", {}).items()})
        copies = item.get("copies", 1)
        if not isinstance(copies, int) or copies < 1:
            raise SystemExit(f"error: layout {path}: object {i}: copies must be a whole number above 0")
        for _ in range(copies):
            models.append(str(model))
            if opts:
                objects[len(models)] = dict(opts)
    listed = data.get("filaments", [])
    if any(isinstance(f, dict) and not f.get("preset") for f in listed):
        raise SystemExit(f'error: layout {path}: every filament needs a "preset"')
    filaments = [f["preset"] if isinstance(f, dict) else str(f) for f in listed]
    # One entry per filament, so a missing colour doesn't shift the others.
    colours = [f.get("color") or "" if isinstance(f, dict) else "" for f in listed]
    while colours and not colours[-1]:
        colours.pop()
    if not models:
        raise SystemExit(f"error: layout {path} has no objects")
    return models, objects, filaments, colours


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

    project_input = len(models) == 1 and is_project(Path(models[0]))
    if a.project_settings and not project_input:
        raise SystemExit("error: --project-settings needs one .3mf project saved by Bambu Studio")
    use_project = project_input and not a.app_settings
    printer, process = a.printer, a.process
    if not use_project:  # fill in what wasn't given from the app, as far as it fits the printer
        sel = {} if a.no_app_defaults else app.current_selection()
        printer = printer or sel.get("printer") or slicer.DEFAULT_PRINTER
        machine = profiles.pick("machine", printer)

        def from_app(kind: str) -> str | None:
            name = sel.get(kind)
            known = name in profiles.index()[kind] and profiles.is_compatible(kind, name, machine)
            return name if name and known else None

        process = process or from_app("process")
        filaments = filaments or [f for f in [from_app("filament")] if f]
    job = slicer.SliceJob(
        models=[Path(m) for m in models],
        out_dir=Path(a.out),
        name=a.name,
        printer=printer,
        process=process,
        filaments=filaments,
        colours=colours,
        plate_type=a.plate_type,
        use_project_settings=use_project,
        # A saved project keeps the layout the user made in the app unless asked otherwise.
        orient=a.orient or not (a.no_orient or use_project),
        arrange=a.arrange or not (a.no_arrange or use_project),
        allow_rotations=a.allow_rotations,
        scale=a.scale,
        rotate_x=a.rotate_x,
        rotate_y=a.rotate_y,
        rotate_z=a.rotate,
        mirror=a.mirror,
        copies=a.copies,
        overrides=parse_overrides(a.set),
        objects=objects,
        merge=a.merge,
        skip=ints(a.skip, "--skip") if getattr(a, "skip", None) else [],
        plate=getattr(a, "plate", None) if do_slice else None,
        slice=do_slice,
    )
    if use_project and a.merge:
        raise SystemExit("error: --merge works on model files, not on a saved project")
    a.models = models  # cmd_print reads this back
    if use_project and not do_slice and not a.name:
        job.name = Path(models[0]).name[:-4] + "-cli"  # never overwrite the user's project
    return job


def cmd_model_info(a):
    rows = {}
    machine = _current_presets(a.printer)["machine"]
    bed = profiles.bed_size(machine)
    for f in a.files:
        info = slicer.model_info(Path(f))
        size = [float(info.get(k, 0)) for k in ("size_x", "size_y", "size_z")]
        w, d = sorted(size[:2])  # it may be turned by 90°
        info["fits"] = w <= min(bed[:2]) and d <= max(bed[:2]) and size[2] <= bed[2]
        info["printer"] = machine
        rows[f] = info
    if a.json:
        out(rows if len(rows) > 1 else next(iter(rows.values())), True)
        return
    for f, info in rows.items():
        size = f"{info.get('size_x')} × {info.get('size_y')} × {info.get('size_z')} mm"
        print(f"# {f}")
        out(
            {
                "size": size,
                "fits": f"{'yes' if info['fits'] else 'NO'} ({machine}, {bed[0]:.0f}×{bed[1]:.0f}×{bed[2]:.0f} mm)",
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


def run_slice(a) -> slicer.SliceResult:
    job = build_job(a)
    if not a.json:
        src = "project settings" if job.use_project_settings else "CLI/app settings"
        print(f"Slicing {', '.join(m.name for m in job.models)} ({src}) …", file=sys.stderr)
    return slicer.slice_models(job)


def report(res: slicer.SliceResult, as_json: bool) -> None:
    out(res.summary(), as_json)


def cmd_slice(a):
    res = run_slice(a)
    report(res, a.json)
    if a.open:
        app.open_in_app(res.output)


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
    done(f"Opened {path.name} in Bambu Studio", a.json)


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
    data = profiles.all_settings(kind, profiles.pick(kind, a.name))
    terms = [t.lower() for t in a.terms]
    out(
        {
            k: v
            for k, v in sorted(data.items())
            if (any(t in k.lower() for t in terms) if terms else not k.endswith("gcode"))
        },
        a.json,
    )


def cmd_preset_delete(a):
    confirm(f"Delete user {a.kind} preset {a.name!r}? (also removes it from Bambu Studio)", a.yes)
    app.delete_preset(a.kind, a.name)
    done(f"Deleted {a.name}", a.json)


def cmd_info(a):
    path = Path(a.file)
    if is_project(path):
        raise SystemExit(f"error: {path} isn't sliced yet; see `bambu project-info {path}` or run `bambu slice`")
    info = gcode.info(path, a.plate)
    for key, name in (("seconds", "print_time"), ("total_seconds", "total_time")):
        if key in info:
            info[name] = slicer.fmt_duration(info[key])
    info.pop("total_seconds", None)
    if "seconds" in info:
        info["print_seconds"] = round(info.pop("seconds"))
    if stale := info.pop("stale_gcode"):
        info["warning"] = STALE.format(what=", ".join(stale))
    out({"file": str(path), "plate": a.plate, **info}, a.json)


STALE = cli_printer.STALE


def cmd_preview(a):
    source = Path(a.file)
    dest = Path(a.output) if a.output else source.with_name(f"{slicer.output_stem(source)}.png")
    p = slicer.extract_preview(source, dest, a.plate)
    if not p:
        raise SystemExit(f"error: {source} has no preview image for plate {a.plate}")
    out(str(p), a.json)


def cmd_layers(a):
    path = Path(a.file)
    if a.layer is not None or a.z is not None:
        layer = gcode.pick_layer(path, a.plate, a.layer, a.z)
        dest = Path(a.output or f"{slicer.output_stem(path)}-layer{layer.number}.png")
        gcode.draw(layer, dest)
        out(
            {
                "image": str(dest),
                "layer": layer.number,
                "z_mm": layer.z,
                "layer_height_mm": layer.height,
                "events": layer.events,
                "line_length_mm": layer.features(),
            },
            a.json,
        )
        return
    rows = [
        {
            "layer": x.number,
            "z_mm": x.z,
            "height_mm": x.height,
            "events": ", ".join(x.events) or None,
            "features": x.features() if a.json else ", ".join(x.features()),
        }
        for x in gcode.layers(path, a.plate)
    ]
    table(rows, a.json)


def cmd_export_gcode(a):
    path = Path(a.file)
    dest = Path(a.output) if a.output else path.with_name(f"{slicer.output_stem(path)}-plate{a.plate}.gcode")
    out(str(gcode.export(path, dest, a.plate)), a.json)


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
    p.add_argument("--rotate-x", type=float, help="rotate around X in degrees (STL/OBJ or a project)")
    p.add_argument("--rotate-y", type=float, help="rotate around Y in degrees (STL/OBJ or a project)")
    p.add_argument(
        "--mirror", choices=["x", "y", "z", "xy", "xz", "yz"], help="mirror all models (STL/OBJ or a project)"
    )
    p.add_argument("--merge", action="store_true", help="merge all models into one multi-part object")
    p.add_argument(
        "--plate-type",
        choices=list(slicer.PLATE_TYPES),
        help="build plate (default: textured, or the one saved in the project)",
    )
    p.add_argument(
        "--project-settings",
        action="store_true",
        help="use the settings saved in a .3mf project (this is the default; other options are applied on top)",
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
    p.add_argument("--orient", action="store_true", help="auto-orient the objects of a .3mf project too")
    p.add_argument("--arrange", action="store_true", help="auto-arrange the objects of a .3mf project too")
    p.add_argument("--allow-rotations", action="store_true", help="let arrange turn objects to fit more on a plate")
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
    p.add_argument("--profile", help="profile name (default: what's selected in the app)")
    p.add_argument("--printer", help="use this printer's defaults, e.g. 'P1S'")
    p.set_defaults(fn=cmd_settings)

    p = sub.add_parser("slice", help="slice STL/3MF/STEP/OBJ into a printable .gcode.3mf")
    p.add_argument("models", nargs="*")
    add_slice_options(p)
    p.add_argument("--skip", metavar="N,N", help="leave these objects out (when slicing a .3mf project)")
    p.add_argument("--plate", type=int, help="slice only this plate (default: all)")
    p.add_argument("--open", action="store_true", help="open the result in Bambu Studio")
    p.set_defaults(fn=cmd_slice)

    p = sub.add_parser("model-info", help="size, volume, triangles, watertight check of models")
    p.add_argument("files", nargs="+")
    p.add_argument("--printer", help="check the size against this printer (default: the app's)")
    p.set_defaults(fn=cmd_model_info)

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

    p = sub.add_parser("layers", help="look inside a sliced file: list the layers, or draw one")
    p.add_argument("file")
    p.add_argument("--layer", type=int, metavar="N", help="draw this layer (1 = first)")
    p.add_argument("--z", type=float, metavar="MM", help="draw the layer nearest to this height")
    p.add_argument("-o", "--output", help="image to write (.png or .svg)")
    p.add_argument("--plate", type=int, default=1)
    p.set_defaults(fn=cmd_layers)

    p = sub.add_parser("export-gcode", help="save the plain .gcode of a sliced plate")
    p.add_argument("file")
    p.add_argument("-o", "--output")
    p.add_argument("--plate", type=int, default=1)
    p.set_defaults(fn=cmd_export_gcode)

    cli_project.add_commands(sub, add_slice_options, build_job)
    cli_printer.add_commands(sub, add_slice_options, run_slice, report)
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    a = ap.parse_args(argv)
    try:
        a.fn(a)
    except (ProjectError, MeshError, profiles.ProfileError, PrinterError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except subprocess.TimeoutExpired:
        print("error: Bambu Studio's engine took too long (BAMBU_CLI_TIMEOUT sets the limit)", file=sys.stderr)
        return 1
    except ModuleNotFoundError as e:
        if (e.name or "").startswith("bambu_cli"):
            raise
        print(f"error: this command needs the Python package {e.name!r}; reinstall bambu-cli to get it "
              "(uv tool install --force …)", file=sys.stderr)  # fmt: skip
        return 1
    except BrokenPipeError:  # output piped into e.g. `head`
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 0
    except OSError as e:
        print(f"error: {e.strerror or e}{f': {e.filename}' if e.filename else ''}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
