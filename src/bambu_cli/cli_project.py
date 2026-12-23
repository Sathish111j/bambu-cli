"""Commands that edit saved projects and model files — the app's Prepare tab without the app."""

from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

from . import app, calibrate, mesh, slicer, solid
from .cli_util import done, ints, numbers, out, parse_numbered, parse_overrides, table
from .project import PART_TYPES, Project, ProjectError


def _output(a, stem_suffix: str, ext: str = ".stl") -> Path:
    if a.output:
        return Path(a.output)
    src = Path(a.models[0] if hasattr(a, "models") else a.model)
    return src.with_name(f"{slicer.output_stem(src)}-{stem_suffix}{ext}")


def _finish(a, project: Project, message: str, **data) -> None:
    dest = Path(a.output) if a.output else project.path
    project.save(dest)
    done(f"{message} → {dest}", a.json, project=str(dest), **data)
    if app.is_running() and not a.open and not a.json:
        print("If it's open in Bambu Studio, re-open the file there to see the change.", file=sys.stderr)
    if a.open:
        app.open_in_app(dest)


# ------------------------------------------------------------------ projects


def cmd_project_info(a):
    data = Project(Path(a.project)).describe()
    if a.json:
        out(data, True)
        return
    print(f"# {data['project']}")
    out({k: data[k] for k in ("printer", "process", "bed_type")}, False)
    for f in data["filaments"]:
        print(f"filament {f['number']}: {f['preset']}  {f['color'] or ''}")
    for p in data["plates"]:
        extra = ", ".join(f"{k}={v}" for k, v in p.items() if k not in ("number", "objects") and v)
        print(f"plate {p['number']}: {p['objects']} object(s)" + (f"  ({extra})" if extra else ""))
    for o in data["objects"]:
        size = "×".join(f"{v:g}" for v in o.get("size_mm", [])) or "not on a plate"
        at = f" at {o['center_mm'][0]:g},{o['center_mm'][1]:g}" if "center_mm" in o else ""
        notes = [f"{k}={v}" for k, v in o["settings"].items()]
        notes += [f"painted: {', '.join(o['painted'])}"] if o["painted"] else []
        if not o.get("printable", True):
            notes.append("not printed")
        print(f"object {o['number']}: {o['name']}  {size} mm, plate {o['plate']}{at}, filament {o['filament']}"
              + (f"  ({'; '.join(notes)})" if notes else ""))  # fmt: skip
        if len(o["parts"]) > 1:
            for p in o["parts"]:
                tuned = "; ".join(f"{k}={v}" for k, v in p["settings"].items())
                print(f"    part {p['number']}: {p['name']} [{p['type']}]" + (f"  ({tuned})" if tuned else ""))
        for r in o["height_ranges"]:
            tuned = "; ".join(f"{k}={v}" for k, v in r["settings"].items())
            print(f"    {r['from']:g}–{r['to']:g} mm: {tuned}")
    for e in data["layer_events"]:
        what = {"filament": f"change to filament {e.get('filament')}", "gcode": f"G-code {e.get('gcode')!r}"}
        print(f"plate {e['plate']} at {e['z']:g} mm: {what.get(e['type'], e['type'])}")
    if data["needs_repair"]:
        print(f"! Needs `bambu project-repair {data['project']}` (wrong printer G-code from an old bambu-cli)")


def cmd_project_set(a):
    given = (a.set, a.obj, a.plate_set, a.color, a.delete, a.clone, a.add_plate, a.delete_plate)
    if not any(given):
        raise SystemExit("error: nothing to change; see `bambu project-set --help`")
    project = Project(Path(a.project))
    changed = project.set_settings(parse_overrides(a.set))
    if a.color:
        project.set_colours(a.color)
    if a.add_plate:
        project.add_plate()
    objects = parse_numbered(a.obj)
    for num, opts in objects.items():
        project.set_object(num, opts)
    for num, opts in parse_numbered(a.plate_set, "--plate-set").items():
        project.set_plate(num, opts)
    added: list[int] = []
    for spec in a.clone or []:
        num, _, count = spec.partition(":")
        if not num.isdigit() or (count and not count.isdigit()) or count == "0":
            raise SystemExit(f"error: --clone needs N or N:COUNT, got {spec!r}")
        added += project.clone(int(num), int(count or 1))
    if a.delete:
        project.delete(ints(a.delete, "--delete"))
    if a.delete_plate:
        project.delete_plates(ints(a.delete_plate, "--delete-plate"))
    dest = Path(a.output) if a.output else project.path
    project.save(dest)
    out(
        {
            "project": str(dest),
            "settings_changed": changed,
            "objects_changed": len(objects),
            "objects": len(project.objects),
            "plates": len(project.plates),
        },
        a.json,
    )
    if added and not a.json:
        print("Clones stand beside the original; `bambu project FILE --arrange` spreads them out.", file=sys.stderr)
    if a.open:
        app.open_in_app(dest)


def cmd_project_repair(a):
    rows = []
    for name in a.projects:
        try:
            project = Project(Path(name))
        except ProjectError as e:
            rows.append({"project": name, "status": "failed", "details": str(e)})
            continue
        fixed = project.repair()
        if fixed:
            backup = slicer.backup_name(project.path)
            shutil.copy2(project.path, backup)
            project.save()
        rows.append({"project": name, "status": "repaired" if fixed else "nothing to repair",
                     "details": ", ".join(fixed) or None, "backup": str(backup) if fixed else None})  # fmt: skip
    table(rows, a.json)
    failed = sum(r["status"] == "failed" for r in rows)
    if failed:
        raise ProjectError(f"{failed} of {len(rows)} project(s) couldn't be repaired")


def _part_mesh(a) -> tuple[list[mesh.Tri], str]:
    given = [k for k in ("model", "box", "cylinder", "sphere", "cone", "text") if getattr(a, k)]
    if len(given) != 1:
        raise SystemExit("error: give one of --model, --box, --cylinder, --sphere, --cone or --text")
    kind = given[0]
    value = getattr(a, kind)
    if kind == "model":
        path = Path(value)
        if not path.exists():
            raise ProjectError(f"Model not found: {path}")
        return mesh.read(path), path.name
    if kind == "text":
        return solid.triangles(solid.text(value, size=a.size, depth=a.depth, font=a.font)), value
    return solid.triangles(solid.shape(kind, numbers(value, f"--{kind}"))), kind


def cmd_part_add(a):
    project = Project(Path(a.project))
    tris, name = _part_mesh(a)
    if a.turn:
        x, y, z = numbers(a.turn, "--turn", 3)
        tris = mesh.transform(tris, rotate_x=x, rotate_y=y, rotate_z=z)
    at = numbers(a.at, "--at", 3) if a.at else None
    n = project.add_part(a.obj, tris, a.type, name=a.name or name, settings=parse_overrides(a.set),
                         at=(at[0], at[1], at[2]) if at else None, filament=a.filament)  # fmt: skip
    _finish(a, project, f"Added {a.type} {a.name or name!r} to object {a.obj}", part=n)


def cmd_part_remove(a):
    project = Project(Path(a.project))
    project.remove_part(a.obj, a.part)
    _finish(a, project, f"Removed part {a.part} of object {a.obj}")


def cmd_height_range(a):
    project = Project(Path(a.project))
    if a.clear:
        project.clear_height_ranges(a.obj)
        _finish(a, project, f"Removed the height ranges of object {a.obj}")
        return
    if a.low is None or a.high is None or not a.set:
        raise SystemExit("error: give --from, --to and --set (or --clear)")
    project.add_height_range(a.obj, a.low, a.high, parse_overrides(a.set))
    _finish(a, project, f"Object {a.obj}: own settings from {a.low:g} to {a.high:g} mm")


def cmd_layer_height(a):
    project = Project(Path(a.project))
    bands = []
    for spec in a.bands:
        span, sep, height = spec.partition("=")
        low, dash, high = span.partition("-")
        if not (sep and dash):
            raise SystemExit(f"error: layer heights look like 0-5=0.2 (from-to=height, mm), got {spec!r}")
        try:
            bands.append((float(low), float(high), float(height)))
        except ValueError:
            raise SystemExit(f"error: layer heights look like 0-5=0.2 (from-to=height, mm), got {spec!r}") from None
    if not bands and not a.clear:
        raise SystemExit("error: give bands like 0-5=0.2 5-12=0.08 (or --clear)")
    project.set_layer_heights(a.obj, [] if a.clear else bands)
    _finish(a, project, f"Object {a.obj}: " + ("normal layer height" if a.clear else "variable layer height set"))


def cmd_layer_event(a):
    project = Project(Path(a.project))
    if not (a.clear or a.pause_at or a.filament_at or a.gcode_at):
        raise SystemExit("error: give --pause-at, --filament-at, --gcode-at or --clear")
    if a.clear:
        project.clear_layer_events(a.plate)
    count = 0
    for z in a.pause_at or []:
        project.add_layer_event(a.plate, z, "pause")
        count += 1
    for flag, kind, specs in (("--filament-at", "filament", a.filament_at), ("--gcode-at", "gcode", a.gcode_at)):
        for spec in specs or []:
            z, sep, value = spec.partition(":")
            if not sep:
                raise SystemExit(f"error: {flag} needs HEIGHT:VALUE, got {spec!r}")
            project.add_layer_event(a.plate, numbers(z, flag, 1)[0], kind, value)
            count += 1
    _finish(a, project, f"Plate {a.plate}: {count} layer event(s) added" if count else "Layer events removed")


def cmd_paint(a):
    project = Project(Path(a.project))
    box = None
    if a.box or a.z:
        lo, hi = [-1e9] * 3, [1e9] * 3
        if a.box:
            v = numbers(a.box, "--box", 6)
            lo, hi = v[:3], v[3:]
        if a.z:
            lo[2], hi[2] = numbers(a.z.replace("-", ","), "--z", 2)
        if any(p >= q for p, q in zip(lo, hi, strict=True)):
            raise SystemExit("error: the area to paint is empty (give the lower corner first)")
        box = ((lo[0], lo[1], lo[2]), (hi[0], hi[1], hi[2]))
    if not (a.facing or box or a.all or a.clear):
        raise SystemExit("error: say where: --facing, --z, --box or --all (or --clear)")
    if a.what == "color" and not a.filament and not a.clear:
        raise SystemExit("error: painting a colour needs --filament N")
    n = project.paint(a.obj, a.what, filament=a.filament or 0, facing=a.facing, angle=a.angle, box=box, clear=a.clear)
    if not n and not a.clear:
        raise ProjectError("Nothing on this object matches that area")
    _finish(a, project, f"Object {a.obj}: {'cleared' if a.clear else 'painted'} {a.what} on {n} triangle(s)",
            triangles=n)  # fmt: skip


# ------------------------------------------------------------------ models


def _saved(a, body, dest: Path) -> None:
    if dest.resolve() in [Path(m).resolve() for m in getattr(a, "models", [getattr(a, "model", "")])]:
        raise SystemExit(f"error: {dest} is an input file; choose another -o name")
    solid.save(body, dest)
    out({"file": str(dest), **solid.info(body)}, a.json)


def cmd_cut(a):
    body = solid.load(Path(a.model))
    box = body.bounding_box()
    if a.normal:
        n = numbers(a.normal, "--normal", 3)
        normal = (n[0], n[1], n[2])
        length = sum(v * v for v in normal) ** 0.5
        offset = a.at if length else 0.0
    else:
        i = "xyz".index(a.axis)
        normal = tuple(float(k == i) for k in range(3))  # type: ignore[assignment]
        offset = a.at + box[i]  # measured from the model's own lower side
    upper, lower = solid.cut(body, normal, offset)
    if upper.is_empty() or lower.is_empty():
        raise mesh.MeshError(f"The plane at {a.at:g} mm doesn't pass through the model")
    if a.peg:
        if a.normal or a.axis != "z":
            raise SystemExit("error: --peg works with a horizontal cut (--axis z)")
        points = [tuple(numbers(p, "--peg", 2)) for p in a.peg]
        spots = [(x + box[0], y + box[1]) for x, y in points]
        upper, lower = solid.pegs(upper, lower, offset, spots, a.peg_size, a.peg_depth, a.peg_gap)
    base = Path(a.output) if a.output else Path(a.model).with_name(f"{slicer.output_stem(Path(a.model))}-cut.stl")
    rows = []
    for name, half in (("upper", upper), ("lower", lower)):
        if a.keep in (name, "both"):
            dest = base.with_name(f"{base.stem}-{name}.stl")
            solid.save(half, dest)
            rows.append({"part": name, "file": str(dest), **solid.info(half)})
    table(rows, a.json)


def cmd_boolean(a):
    if len(a.models) < 2:
        raise SystemExit("error: a boolean operation needs two or more models")
    _saved(a, solid.combine([solid.load(Path(m)) for m in a.models], a.how), _output(a, a.how))


def cmd_text(a):
    if not a.on:
        dest = Path(a.output or "text.stl")
        body = solid.text(a.text, size=a.size, depth=a.depth, font=a.font)
        solid.save(body, dest)
        out({"file": str(dest), **solid.info(body)}, a.json)
        return
    a.model = a.on
    body = solid.load(Path(a.on))
    label = solid.text(a.text, size=a.size, depth=a.depth + 0.2, font=a.font)
    at = numbers(a.at, "--at", 2) if a.at else None
    label = solid.on_face(label, body.bounding_box(), a.face, (at[0], at[1]) if at else None, a.depth, a.engrave)
    result = solid.combine([body, label], "difference" if a.engrave else "union")
    if abs(result.volume() - body.volume()) < 1e-3:
        raise mesh.MeshError(f"The text doesn't touch the model's {a.face} side there; try --at")
    _saved(a, result, _output(a, "text"))


def cmd_shape(a):
    body = solid.shape(a.kind, numbers(a.size, "SIZE"))
    dest = solid.save(body, Path(a.output or f"{a.kind}.stl"))
    out({"file": str(dest), **solid.info(body)}, a.json)


def cmd_split(a):
    pieces = sorted(solid.load(Path(a.model)).decompose(), key=lambda b: -b.volume())
    if len(pieces) < 2:
        raise mesh.MeshError(f"{Path(a.model).name} is a single body; use `bambu cut` to divide it")
    folder = Path(a.out)
    folder.mkdir(parents=True, exist_ok=True)
    rows = []
    for i, piece in enumerate(pieces, start=1):
        dest = solid.save(piece, folder / f"{slicer.output_stem(Path(a.model))}-{i}.stl")
        rows.append({"file": str(dest), **solid.info(piece)})
    table(rows, a.json)


def cmd_simplify(a):
    if a.tolerance <= 0:
        raise SystemExit("error: --tolerance must be above 0")
    body = solid.load(Path(a.model))
    result = body.simplify(a.tolerance)
    if not a.json:
        print(f"{body.num_tri()} → {result.num_tri()} triangles", file=sys.stderr)
    _saved(a, result, _output(a, "simple"))


# ------------------------------------------------------------------ calibration


def cmd_calibrate(a, build_job):
    a.models = [str(Path(tempfile.gettempdir()) / "calibration.stl")]  # replaced by the builder
    a.app_settings = True
    job = build_job(a, do_slice=False)
    result, rows = calibrate.build(a.test, job, a.start, a.end, a.step, a.test_pass)
    data = {"project": str(result.output), "profiles": result.profiles}
    if a.slice:
        sliced = slicer.slice_models(
            slicer.SliceJob(models=[result.output], out_dir=Path(a.out), use_project_settings=True, orient=False,
                            arrange=False)
        )  # fmt: skip
        data.update({k: v for k, v in sliced.summary().items() if k in ("file", "preview", "print_time", "filament_g")})
    if a.json:
        out({**data, "values": rows}, True)
    else:
        out(data, False)
        print()
        table(rows, False)
    if a.open:
        app.open_in_app(result.output)


def add_commands(sub, add_slice_options, build_job) -> None:
    def project_command(name: str, fn, text: str, **kw):
        p = sub.add_parser(name, help=text, **kw)
        p.add_argument("project", help="a .3mf project")
        p.add_argument("-o", "--output", help="write to this file instead of changing the project in place")
        p.add_argument("--open", action="store_true", help="open the result in Bambu Studio")
        p.set_defaults(fn=fn)
        return p

    p = sub.add_parser("project-info", help="what's in a saved project: plates, objects, settings, layer events")
    p.add_argument("project")
    p.set_defaults(fn=cmd_project_info)

    p = project_command(
        "project-set", cmd_project_set, "change a saved .3mf project without re-arranging it",
        description="Change settings, objects, plates and colours of a saved project. Objects are numbered as "
        "`bambu project-info` shows them. Edits the file in place unless -o is given.",
    )  # fmt: skip
    p.add_argument("--set", action="append", metavar="KEY=VALUE", help="global setting, e.g. enable_support=1")
    p.add_argument(
        "--obj",
        action="append",
        metavar="N:KEY=VALUE[;…]",
        help="per object: filament, name, printable=0, x, y, plate, rotate_x/y/z, scale (or scale_x…), mirror, "
        "or any print setting (KEY= with nothing after it goes back to the global value)",
    )
    p.add_argument("--plate-set", action="append", metavar="N:KEY=VALUE[;…]",
                   help="per plate: name, bed_type, print_sequence=layer|object, spiral_mode, locked")  # fmt: skip
    p.add_argument("--color", action="append", metavar="HEX", help="colour of each filament in order ('' = keep)")
    p.add_argument("--clone", action="append", metavar="N[:COUNT]", help="add copies of object N")
    p.add_argument("--delete", metavar="N,N", help="remove objects (after all other changes)")
    p.add_argument("--add-plate", action="store_true", help="add an empty plate")
    p.add_argument("--delete-plate", metavar="N,N", help="remove empty plates")

    p = sub.add_parser("project-repair", help="put the printer's own G-code back into projects from bambu-cli ≤ 0.2.0")
    p.add_argument("projects", nargs="+")
    p.set_defaults(fn=cmd_project_repair)

    p = project_command("part-add", cmd_part_add,
                        "add a modifier, negative part, support blocker/enforcer or part to an object")  # fmt: skip
    p.add_argument("--obj", type=int, required=True, metavar="N")
    p.add_argument("--type", choices=list(PART_TYPES), default="modifier")
    p.add_argument("--model", metavar="FILE", help="STL/OBJ to use as the shape")
    p.add_argument("--box", metavar="WxDxH", help="mm")
    p.add_argument("--cylinder", metavar="DxH")
    p.add_argument("--cone", metavar="DxH")
    p.add_argument("--sphere", metavar="D")
    p.add_argument("--text", help="letters as the shape (see --size, --depth, --font)")
    p.add_argument("--size", type=float, default=8, help="letter height, mm (default 8)")
    p.add_argument("--depth", type=float, default=1, help="letter thickness, mm (default 1)")
    p.add_argument("--font", help="font name or file (default Arial Bold)")
    p.add_argument("--at", metavar="X,Y,Z",
                   help="its centre, mm from the object's left-front-bottom corner (default: the middle)")  # fmt: skip
    p.add_argument("--turn", metavar="RX,RY,RZ", help="rotate the shape first, degrees")
    p.add_argument("--set", action="append", metavar="KEY=VALUE", help="print settings inside a modifier or part")
    p.add_argument("--filament", type=int, metavar="N", help="filament for a modifier or part")
    p.add_argument("--name")

    p = project_command("part-remove", cmd_part_remove, "remove a part or modifier from an object")
    p.add_argument("--obj", type=int, required=True, metavar="N")
    p.add_argument("--part", type=int, required=True, metavar="N", help="part number from `bambu project-info`")

    p = project_command("height-range", cmd_height_range, "different settings between two heights of an object")
    p.add_argument("--obj", type=int, required=True, metavar="N")
    p.add_argument("--from", dest="low", type=float, metavar="MM")
    p.add_argument("--to", dest="high", type=float, metavar="MM")
    p.add_argument("--set", action="append", metavar="KEY=VALUE", help="print setting, or filament=N")
    p.add_argument("--clear", action="store_true", help="remove all height ranges of the object")

    p = project_command("layer-height", cmd_layer_height, "variable layer height for an object")
    p.add_argument("bands", nargs="*", metavar="FROM-TO=HEIGHT", help="mm, e.g. 0-5=0.2 5-12=0.08")
    p.add_argument("--obj", type=int, required=True, metavar="N")
    p.add_argument("--clear", action="store_true", help="back to one layer height")

    p = project_command("layer-event", cmd_layer_event, "pause, change filament or run G-code at a height")
    p.add_argument("--plate", type=int, default=1)
    p.add_argument("--pause-at", type=float, action="append", metavar="MM")
    p.add_argument("--filament-at", action="append", metavar="MM:N", help="continue with filament N from this height")
    p.add_argument("--gcode-at", action="append", metavar="MM:GCODE", help="'\\n' separates lines")
    p.add_argument("--clear", action="store_true", help="remove the plate's existing events first")

    p = project_command("paint", cmd_paint, "paint supports, seams, fuzzy skin or colours onto an object")
    p.add_argument("what", choices=["support", "no-support", "seam", "no-seam", "fuzzy", "color"])
    p.add_argument("--obj", type=int, required=True, metavar="N")
    p.add_argument("--filament", type=int, metavar="N", help="for color: which filament")
    p.add_argument("--facing", choices=["up", "down", "left", "right", "front", "back", "side"],
                   help="only surfaces that face this way")  # fmt: skip
    p.add_argument("--angle", type=float, default=45, help="how far a surface may lean from --facing (default 45°)")
    p.add_argument("--z", metavar="FROM-TO", help="only between these heights (mm above the object's bottom)")
    p.add_argument("--box", metavar="X0,Y0,Z0,X1,Y1,Z1",
                   help="only inside this box (mm from the object's left-front-bottom corner)")  # fmt: skip
    p.add_argument("--all", action="store_true", help="the whole object")
    p.add_argument("--clear", action="store_true", help="remove this kind of paint")

    p = sub.add_parser("cut", help="cut a model in two with a plane")
    p.add_argument("model")
    p.add_argument("--axis", choices=["x", "y", "z"], default="z", help="cut across this axis (default z)")
    p.add_argument("--at", type=float, required=True, metavar="MM", help="distance from the model's lower side")
    p.add_argument("--normal", metavar="X,Y,Z", help="tilted plane: its direction (then --at is from the origin)")
    p.add_argument("--keep", choices=["both", "upper", "lower"], default="both")
    p.add_argument("--peg", action="append", metavar="X,Y",
                   help="alignment peg here (mm from the model's left-front corner; repeatable)")  # fmt: skip
    p.add_argument("--peg-size", type=float, default=5, help="peg diameter, mm")
    p.add_argument("--peg-depth", type=float, default=5, help="peg length, mm")
    p.add_argument("--peg-gap", type=float, default=0.15, help="clearance around the peg, mm")
    p.add_argument("-o", "--output", help="base name; -upper/-lower is added")
    p.set_defaults(fn=cmd_cut)

    p = sub.add_parser("boolean", help="join, subtract or intersect models")
    p.add_argument("how", choices=["union", "difference", "intersection"], help="difference = first minus the others")
    p.add_argument("models", nargs="+")
    p.add_argument("-o", "--output")
    p.set_defaults(fn=cmd_boolean)

    p = sub.add_parser("text", help="make 3D text, or emboss/engrave it on a model")
    p.add_argument("text")
    p.add_argument("--on", metavar="MODEL", help="put the text on this STL/OBJ")
    p.add_argument("--face", choices=["top", "bottom", "front", "back", "left", "right"], default="top")
    p.add_argument("--at", metavar="X,Y", help="centre of the text on that side, mm from its lower-left corner")
    p.add_argument("--engrave", action="store_true", help="cut the text in instead of raising it")
    p.add_argument("--size", type=float, default=8, help="letter height, mm (default 8)")
    p.add_argument("--depth", type=float, default=1, help="how far it stands out or goes in, mm (default 1)")
    p.add_argument("--font", help="font name or file (default Arial Bold)")
    p.add_argument("-o", "--output")
    p.set_defaults(fn=cmd_text)

    p = sub.add_parser("shape", help="make a box, cylinder, cone or sphere")
    p.add_argument("kind", choices=["box", "cylinder", "cone", "sphere"])
    p.add_argument("size", help="mm: box WxDxH, cylinder/cone DxH, sphere D")
    p.add_argument("-o", "--output")
    p.set_defaults(fn=cmd_shape)

    p = sub.add_parser("split", help="save the separate bodies of a model as separate files")
    p.add_argument("model")
    p.add_argument("-o", "--out", default=".", help="output folder")
    p.set_defaults(fn=cmd_split)

    p = sub.add_parser("simplify", help="reduce the number of triangles")
    p.add_argument("model")
    p.add_argument("--tolerance", type=float, default=0.02, help="largest allowed deviation, mm (default 0.02)")
    p.add_argument("-o", "--output")
    p.set_defaults(fn=cmd_simplify)

    p = sub.add_parser("calibrate", help="build a calibration print (temperature, flow, pressure advance, speed, VFA)")
    p.add_argument("test", choices=list(calibrate.DEFAULTS),
                   help="temp tower, flow ratio tiles, pa (pressure advance), speed (max volumetric), vfa")  # fmt: skip
    p.add_argument("--from", dest="start", type=float, help="first value (temp: the highest)")
    p.add_argument("--to", dest="end", type=float, help="last value")
    p.add_argument("--step", type=float)
    p.add_argument("--pass", dest="test_pass", type=int, choices=[1, 2], default=1, help="flow: 1 coarse, 2 fine")
    p.add_argument("--slice", action="store_true", help="slice it too")
    p.add_argument("--open", action="store_true", help="open it in Bambu Studio")
    add_slice_options(p)
    p.set_defaults(fn=lambda a: cmd_calibrate(a, build_job))
