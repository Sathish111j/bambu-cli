"""Drive Bambu Studio's headless slicer and summarise the result."""

from __future__ import annotations

import contextlib
import dataclasses
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from . import mesh, profiles

TIMEOUT = int(os.environ.get("BAMBU_CLI_TIMEOUT", "900"))  # seconds per engine run
DEBUG = os.environ.get("BAMBU_CLI_DEBUG") == "1"

DEFAULT_PRINTER = "Bambu Lab A1 mini 0.4 nozzle"
DEFAULT_PROCESS = "0.20mm Standard"
DEFAULT_FILAMENT = "Bambu PLA Basic"
DEFAULT_PLATE = "textured"

# Short names -> Bambu's internal `curr_bed_type` values. The A1 mini ships with Textured PEI.
PLATE_TYPES = {
    "textured": "Textured PEI Plate",
    "smooth": "High Temp Plate",  # Smooth PEI / High Temp plate
    "cool": "Cool Plate",
    "engineering": "Engineering Plate",
    "supertack": "Supertack Plate",
}


class SliceError(Exception):
    pass


# Colours used when several filaments are loaded and none were given (green, red, blue, yellow).
DEFAULT_COLOURS = ["#00AE42", "#F72323", "#0A2CA5", "#F4EE2A"]

# Settings Bambu keeps per project (not in preset files) that --set may still change.
PROJECT_KEYS = {"wipe_tower_x", "wipe_tower_y", "wipe_tower_rotation_angle"}

# Per-object option keys that are not print settings.
OBJECT_KEYS = {"filament", "plate", "x", "y", "mirror"}
PLACEMENT_KEYS = {"plate", "x", "y"}  # these need assemble mode; the rest work with auto-arrange


@dataclass
class SliceJob:
    models: list[Path]
    out_dir: Path
    name: str | None = None
    printer: str = DEFAULT_PRINTER
    process: str | None = DEFAULT_PROCESS
    filaments: list[str] = field(default_factory=lambda: [DEFAULT_FILAMENT])
    colours: list[str] = field(default_factory=list)
    plate_type: str = DEFAULT_PLATE
    use_project_settings: bool = False  # slice a .3mf with the settings saved inside it
    orient: bool = True
    arrange: bool = True
    scale: float | None = None
    rotate_x: float | None = None
    rotate_y: float | None = None
    rotate_z: float | None = None
    mirror: str | None = None
    copies: int = 1
    overrides: dict[str, str] = field(default_factory=dict)
    # 1-based model number -> {filament, plate, x, y, mirror, <setting>: value}
    objects: dict[int, dict[str, str]] = field(default_factory=dict)
    merge: bool = False  # merge all models into one object (multi-part)
    skip: list[int] = field(default_factory=list)  # object numbers to leave out (3mf input)
    slice: bool = True  # False = only build a project .3mf to open/edit in Bambu Studio
    # presets as sent to the engine, kept to undo the exporter's lossy reformatting
    resolved_presets: dict[str, dict] = field(default_factory=dict, repr=False)

    @property
    def filament(self) -> str | None:  # backwards-compatible single-filament view
        return self.filaments[0] if self.filaments else None

    def needs_assemble(self) -> bool:
        """Plates and exact positions need Bambu's assemble-list mode (no auto-orient/arrange)."""
        return any(k in PLACEMENT_KEYS for opts in self.objects.values() for k in opts)

    def needs_object_pass(self) -> bool:
        """Per-object filament/settings with auto-arrange: written into the arranged project."""
        return not self.needs_assemble() and any(
            k == "filament" or k not in OBJECT_KEYS for opts in self.objects.values() for k in opts
        )

    def needs_mesh_edit(self) -> bool:
        return bool(self.mirror or self.rotate_x or self.rotate_y or any("mirror" in o for o in self.objects.values()))


@dataclass
class SliceResult:
    output: Path
    preview: Path | None
    seconds: float
    filament_g: float
    layers: int | None
    profiles: dict[str, str]
    raw: dict

    def summary(self) -> dict:
        if not self.seconds and not self.filament_g:  # project export, not sliced
            return {
                "project": str(self.output),
                "preview": str(self.preview) if self.preview else None,
                "plates": _plate_count(self.output) if self.output.exists() else None,
                "profiles": self.profiles,
            }
        per_plate = [
            {
                "plate": p.get("id"),
                "print_time": fmt_duration(p.get("main_predication", 0)),
                "print_seconds": round(p.get("main_predication", 0)),
                "filament_g": round(sum(f.get("total_used_g", 0) for f in p.get("filaments", [])), 2),
            }
            for p in self.raw.get("sliced_plates", [])
        ]
        return {
            "file": str(self.output),
            "preview": str(self.preview) if self.preview else None,
            "print_time": fmt_duration(self.seconds),
            "print_seconds": round(self.seconds),
            "filament_g": round(self.filament_g, 2),
            "plates": len(per_plate) or 1,
            "layers": self.layers,
            "per_plate": per_plate if len(per_plate) > 1 else None,
            "profiles": self.profiles,
        }


def fmt_duration(seconds: float) -> str:
    s = int(round(seconds))
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h {m:02d}m" if h else f"{m}m {s:02d}s"


def _coerce(existing, value: str):
    """Match Bambu's config conventions: list-valued keys take one entry per extruder."""
    if isinstance(existing, list):
        return [v.strip() for v in value.split(",")] if "," in value else [value] * max(1, len(existing))
    return value


def _resolve_profiles(job: SliceJob, work: Path) -> tuple[list[str], dict[str, str]]:
    machine = profiles.pick("machine", job.printer)
    # Bundled A1 mini process/filament names end with "@BBL A1M"; keep picks compatible.
    tag = _printer_tag(machine)
    chosen = {"printer": machine}
    resolved = {"machine": profiles.resolve("machine", machine)}
    if job.process:
        chosen["process"] = profiles.pick("process", job.process, must_contain=tag)
        resolved["process"] = profiles.resolve("process", chosen["process"])
        # Without this the CLI assumes a Cool Plate, which rejects PETG/ABS/TPU etc.
        if job.plate_type not in PLATE_TYPES:
            raise SliceError(f"Unknown plate type {job.plate_type!r}; choose from {', '.join(PLATE_TYPES)}")
        resolved["process"]["curr_bed_type"] = PLATE_TYPES[job.plate_type]
        chosen["plate"] = PLATE_TYPES[job.plate_type]
    filaments: list[dict] = []
    names: list[str] = []
    for i, query in enumerate(job.filaments or []):
        name = profiles.pick("filament", query, must_contain=tag)
        names.append(name)
        data = profiles.resolve("filament", name)
        colour = (
            job.colours[i]
            if i < len(job.colours)
            else (DEFAULT_COLOURS[i % len(DEFAULT_COLOURS)] if len(job.filaments) > 1 else None)
        )
        if colour:
            colour = colour if colour.startswith("#") else f"#{colour}"
            data["filament_colour"] = [colour.upper()]
            data["default_filament_colour"] = [colour.upper()]
        filaments.append(data)
    if names:
        chosen["filament"] = (
            names[0]
            if len(names) == 1
            else ", ".join(
                f"{i + 1}={n}" + (f" {filaments[i]['filament_colour'][0]}" if "filament_colour" in filaments[i] else "")
                for i, n in enumerate(names)
            )
        )

    # Prime-tower position lists hold one entry per plate.
    n_plates = max([int(o.get("plate", 1)) for o in job.objects.values()] or [1])
    for key, value in job.overrides.items():
        if key in PROJECT_KEYS and "process" in resolved:  # per-project, not in any preset file
            resolved["process"][key] = [value] * n_plates if key != "wipe_tower_rotation_angle" else value
            continue
        target = next((k for k in ("process", "machine") if k in resolved and key in resolved[k]), None)
        in_filament = filaments and key in filaments[0]
        if target is None and not in_filament:
            raise SliceError(f"Unknown setting {key!r}. Use `bambu settings` to look up keys.")
        if target:
            resolved[target][key] = _coerce(resolved[target][key], value)
        elif in_filament:
            for f in filaments:  # filament settings apply to every loaded filament
                f[key] = _coerce(f[key], value)

    # Multi-colour needs a prime tower. Bambu's default spot (back-left, y≈142 on the A1 mini)
    # leaves too little room once the tower grows, so start it near the front unless told otherwise.
    if len(filaments) > 1 and "process" in resolved and "wipe_tower_y" not in job.overrides:
        resolved["process"]["wipe_tower_x"] = [job.overrides.get("wipe_tower_x", "15")] * n_plates
        resolved["process"]["wipe_tower_y"] = ["20"] * n_plates

    # Per-object settings must be real process settings.
    for num, opts in job.objects.items():
        for key in opts:
            if key not in OBJECT_KEYS and key not in resolved.get("process", {}):
                raise SliceError(f"Object {num}: {key!r} is not a print (process) setting")

    job.resolved_presets = dict(resolved)
    if len(filaments) == 1:  # restore_preset_values only understands single-filament projects
        job.resolved_presets["filament"] = filaments[0]
    args: list[str] = []
    settings = [work / "machine.json"]
    (work / "machine.json").write_text(json.dumps(resolved["machine"]), encoding="utf-8")
    if "process" in resolved:
        (work / "process.json").write_text(json.dumps(resolved["process"]), encoding="utf-8")
        settings.append(work / "process.json")
    args += ["--load-settings", ";".join(str(p) for p in settings)]
    if filaments:
        paths = []
        for i, data in enumerate(filaments):
            p = work / f"filament{i + 1}.json"
            p.write_text(json.dumps(data), encoding="utf-8")
            paths.append(str(p))
        args += ["--load-filaments", ";".join(paths)]
    return args, chosen


def _printer_tag(machine_name: str) -> str | None:
    tags = {
        "A1 mini": "A1M",
        "A1": "A1",
        "P1S": "P1S",
        "P1P": "P1P",
        "X1 Carbon": "X1C",
        "X1E": "X1E",
        "P2S": "P2S",
        "H2D": "H2D",
        "H2S": "H2S",
    }
    for model, tag in tags.items():  # dict order: "A1 mini" checked before "A1"
        if f"Bambu Lab {model} " in machine_name + " ":
            return f"@BBL {tag}"
    return None


def slice_models(job: SliceJob) -> SliceResult:
    binary = profiles.studio_binary()
    models = [m.resolve() for m in job.models]
    for m in models:
        if not m.exists():
            raise SliceError(f"Model not found: {m}")
    out_dir = job.out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    name = job.name or models[0].name.split(".")[0]
    out_name = f"{name}.gcode.3mf" if job.slice else f"{name}.3mf"

    for num in job.objects:
        if not 1 <= num <= len(models):
            raise SliceError(f"Object {num} doesn't exist: {len(models)} model(s) given")
    assemble = job.needs_assemble()
    if (assemble or job.needs_mesh_edit()) and job.use_project_settings:
        raise SliceError("Per-object options, mirror and X/Y rotation need STL/OBJ models, not a .3mf project")
    if job.merge and job.objects:
        raise SliceError("--merge can't be combined with per-object options")
    if job.needs_object_pass():
        return _slice_with_object_pass(job, models, out_dir, name)

    workdir = (
        contextlib.nullcontext(tempfile.mkdtemp(prefix="bambu-debug-"))
        if DEBUG
        else tempfile.TemporaryDirectory(prefix="bambu-slice-")
    )
    with workdir as tmp:
        work = Path(tmp)
        cmd = [str(binary), "--debug", "1"] + (["--slice", "0"] if job.slice else [])

        chosen: dict[str, str] = {}
        if not job.use_project_settings:
            extra, chosen = _resolve_profiles(job, work)
            cmd += extra
        else:
            chosen = {"settings": "from project file"}

        if assemble:
            asm = _build_assemble_list(job, models, work)
            _place_prime_tower(job, asm, work)
            for plate in asm["plates"]:
                for o in plate["objects"]:
                    o.pop("_rect", None)
            (work / "assemble.json").write_text(json.dumps(asm, indent=1), encoding="utf-8")
            cmd += ["--load-assemble-list", str(work / "assemble.json")]
            load_list: list[Path] = []
            chosen["plates"] = str(len(asm["plates"]))
        else:
            if job.orient:
                cmd += ["--orient", "1"]
            cmd += ["--arrange", "1" if job.arrange else "0"]
            if job.scale:
                cmd += ["--scale", str(job.scale)]
            if job.rotate_z:
                cmd += ["--rotate", str(job.rotate_z)]
            if job.merge:
                cmd += ["--assemble"]
            if job.skip:
                if len(models) != 1 or not models[0].name.lower().endswith(".3mf"):
                    raise SliceError("--skip works on a .3mf project")
                cmd += ["--skip-objects", ",".join(_identify_ids(models[0], job.skip))]
            sources = [_prepare_mesh(job, m, i + 1, work) if job.needs_mesh_edit() else m for i, m in enumerate(models)]
            # Copies: load each model N times and let arrange place them. (--repetitions is
            # rejected by A1 profiles; --clone-objects writes unescaped XML that breaks re-opening.)
            load_list = [m for m in sources for _ in range(max(1, job.copies))]

        # Bambu Studio writes its temp files relative to the working directory and joins
        # --outputdir with the --export-3mf name, so run inside the work dir with a bare name.
        cmd += ["--outputdir", str(work), "--export-3mf", out_name, *map(str, load_list)]
        if DEBUG:
            cmd[cmd.index("--debug") + 1] = "3"
            (work / "command.txt").write_text(" ".join(f'"{c}"' for c in cmd))
            print(f"[debug] working folder (kept): {work}", file=sys.stderr)
        try:
            proc = subprocess.run(cmd, cwd=work, capture_output=True, text=True, timeout=TIMEOUT)
        except subprocess.TimeoutExpired as e:
            if DEBUG:
                (work / "engine.log").write_bytes((e.stdout or b"") + (e.stderr or b""))
            raise SliceError(
                f"Bambu Studio's slicer didn't finish within {TIMEOUT}s and was stopped "
                "(set BAMBU_CLI_TIMEOUT to allow longer, BAMBU_CLI_DEBUG=1 to keep its inputs)"
            ) from e
        if DEBUG:
            (work / "engine.log").write_text(proc.stdout + proc.stderr)
        result_file = work / "result.json"
        raw = json.loads(result_file.read_text()) if result_file.exists() else {}
        if proc.returncode != 0 or raw.get("return_code", 1) != 0 or not (work / out_name).exists():
            msg = raw.get("error_string") or _last_error(proc.stdout + proc.stderr)
            raise SliceError(f"Slicing failed: {msg}")

        final = out_dir / out_name
        if final.resolve() in models:
            raise SliceError(f"Output would overwrite the input {final}; use --name or --out")
        shutil.move(str(work / out_name), final)

    clean_project(final)
    fix_object_filaments(final)
    if job.resolved_presets:
        restore_preset_values(final, job.resolved_presets)
    preview = extract_preview(final, out_dir / f"{name}.png")
    if not job.slice:
        return SliceResult(
            output=final, preview=preview, seconds=0, filament_g=0, layers=None, profiles=chosen, raw=raw
        )
    plates = raw.get("sliced_plates", [])
    seconds = sum(p.get("main_predication", 0) for p in plates)
    grams = sum(f.get("total_used_g", 0) for p in plates for f in p.get("filaments", []))
    info = read_3mf_info(final)
    multi = len(plates) > 1  # the G-code header only describes plate 1
    return SliceResult(
        output=final,
        preview=preview,
        seconds=seconds if multi or not info.get("seconds") else info["seconds"],
        filament_g=grams if multi or not info.get("filament_g") else info["filament_g"],
        layers=None if multi else info.get("layers"),
        profiles=chosen,
        raw=raw,
    )


def _slice_with_object_pass(job: SliceJob, models: list[Path], out_dir: Path, name: str) -> SliceResult:
    """Auto-orient/arrange first, then write per-object filaments/settings, then slice.

    Bambu's engine arranges and slices in one run and only knows per-object settings from a
    project, so: export the arranged project, edit its objects, and (if slicing) slice it.
    """
    project_job = dataclasses.replace(job, slice=False, objects={}, name=f"{name}.arranged")
    project_job.resolved_presets = {}
    with tempfile.TemporaryDirectory(prefix="bambu-objpass-") as tmp:
        arranged = slice_models(dataclasses.replace(project_job, out_dir=Path(tmp)))
        counts = [max(1, job.copies)] * len(models)
        apply_object_options(arranged.output, job.objects, counts, n_filaments=len(job.filaments))
        # With several filaments the first arrange didn't know which objects use which colour,
        # so it left no room for the prime tower: arrange again now that it does.
        rearrange = len(job.filaments) > 1 and job.arrange
        if len(job.filaments) > 1:
            _spread_prime_tower(arranged.output, job.overrides, spare=rearrange)
        if not job.slice and not rearrange:
            final = out_dir / f"{name}.3mf"
            shutil.move(str(arranged.output), final)
            preview = extract_preview(final, out_dir / f"{name}.png")
            arranged.profiles["objects tuned"] = str(len(job.objects))
            return dataclasses.replace(arranged, output=final, preview=preview)
        result = slice_models(
            SliceJob(
                models=[arranged.output],
                out_dir=out_dir,
                name=name,
                use_project_settings=True,
                orient=False,
                arrange=rearrange,
                slice=job.slice,
            )
        )
    result.profiles = {**arranged.profiles, "objects tuned": str(len(job.objects))}
    return result


def _object_elements(root: ET.Element) -> list[ET.Element]:
    return root.findall("object")


def _meta(el: ET.Element, key: str) -> ET.Element | None:
    return next((m for m in el.findall("metadata") if m.get("key") == key), None)


def _set_meta(el: ET.Element, key: str, value: str) -> None:
    m = _meta(el, key)
    if m is None:
        el.insert(len(el.findall("metadata")), ET.Element("metadata", key=key, value=value))
    else:
        m.set("value", value)


def _rewrite_zip(path: Path, replace: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path) as z:
        items = [(info, replace.get(info.filename, z.read(info.filename))) for info in z.infolist()]
    tmp = path.with_suffix(path.suffix + ".tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for info, data in items:
            z.writestr(info, data)
    tmp.replace(path)


def apply_object_options(
    project: Path, objects: dict[int, dict[str, str]], counts: list[int], *, n_filaments: int = 1
) -> int:
    """Write per-object filament and print settings into a saved project.

    `objects` uses 1-based model numbers; `counts[i]` is how many objects model i+1 produced
    (copies). Objects appear in the project in load order. Returns objects changed.
    """
    with zipfile.ZipFile(project) as z:
        data = z.read("Metadata/model_settings.config")
        known = set(json.loads(z.read("Metadata/project_settings.config")))
    for num, opts in objects.items():
        for key in opts:
            if key not in OBJECT_KEYS and key not in known:
                raise SliceError(f"Object {num}: {key!r} is not a print setting")
    root = ET.fromstring(data)
    objs = _object_elements(root)
    if len(objs) != sum(counts):
        raise SliceError(f"Project has {len(objs)} objects but {sum(counts)} were expected; can't match --obj")
    owner = [num for num, c in enumerate(counts, start=1) for _ in range(c)]
    changed = 0
    for obj, num in zip(objs, owner, strict=True):
        wanted = objects.get(num)
        if not wanted:
            continue
        for key, value in wanted.items():
            if key == "filament":
                if not 1 <= int(value) <= n_filaments:
                    raise SliceError(f"Object {num}: filament {value} isn't loaded (use --filament once per filament)")
                _set_meta(obj, "extruder", value)
                for part in obj.findall("part"):
                    _set_meta(part, "extruder", value)
            elif key not in OBJECT_KEYS:
                _set_meta(obj, key, value)
        changed += 1
    xml = b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="utf-8")
    _rewrite_zip(project, {"Metadata/model_settings.config": xml})
    return changed


def _plate_count(project: Path) -> int:
    root = ET.fromstring(zipfile.ZipFile(project).read("Metadata/model_settings.config"))
    return max(1, len(root.findall("plate")))


def _spread_prime_tower(project: Path, overrides: dict[str, str], *, spare: bool = False) -> None:
    """Prime-tower positions are per plate; auto-arrange may have added plates, so give every
    plate the front-left spot (or the user's --set values). `spare` adds entries for plates a
    later re-arrange may create."""
    n = _plate_count(project)
    n = max(2 * n, n + 5) if spare else n
    x, y = overrides.get("wipe_tower_x", "15"), overrides.get("wipe_tower_y", "20")
    set_project_settings(project, {"wipe_tower_x": [x] * n, "wipe_tower_y": [y] * n})


def set_project_settings(project: Path, values: dict[str, object]) -> None:
    cfg = json.loads(zipfile.ZipFile(project).read("Metadata/project_settings.config"))
    cfg.update(values)
    _rewrite_zip(project, {"Metadata/project_settings.config": json.dumps(cfg, indent=4).encode("utf-8")})


def edit_project(
    project: Path,
    out: Path,
    *,
    settings: dict[str, str],
    objects: dict[int, dict[str, str]],
) -> dict:
    """Change settings of a saved project without re-arranging it (the `project-set` command).

    Global settings go into the project config (values keep Bambu's list/string shape);
    per-object options (filament, any print setting) go onto objects, numbered 1, 2, 3 … in
    the order they appear in the project.
    """
    if not project.exists():
        raise SliceError(f"Project not found: {project}")
    if project.name.lower().endswith(".gcode.3mf"):
        raise SliceError("That's a sliced file; edit the .3mf project and slice it again")
    try:
        cfg = json.loads(zipfile.ZipFile(project).read("Metadata/project_settings.config"))
    except (KeyError, zipfile.BadZipFile, ValueError) as e:
        raise SliceError(f"{project.name} is not a Bambu Studio project") from e
    if out.resolve() != project.resolve():
        shutil.copyfile(project, out)
    new: dict[str, object] = {}
    for key, value in settings.items():
        if key not in cfg and key not in PROJECT_KEYS:
            raise SliceError(f"Unknown setting {key!r}. Use `bambu settings` to look up keys.")
        cur = cfg.get(key)
        new[key] = _coerce(cur, value) if cur is not None else value
    if new:
        set_project_settings(out, new)
    changed = 0
    if objects:
        n_obj = len(_object_elements(ET.fromstring(zipfile.ZipFile(out).read("Metadata/model_settings.config"))))
        bad = [n for n in objects if not 1 <= n <= n_obj]
        if bad:
            raise SliceError(f"Object(s) {bad} don't exist; the project has {n_obj} object(s)")
        for opts in objects.values():
            for key in opts:
                if key in PLACEMENT_KEYS or key == "mirror":
                    raise SliceError(f"{key!r} can't be changed in a saved project; move/mirror it in the app")
                if key != "filament" and key not in cfg:
                    raise SliceError(f"{key!r} is not a print setting")
        n_fil = len(cfg.get("filament_settings_id", [])) or 1
        changed = apply_object_options(out, objects, [1] * n_obj, n_filaments=n_fil)
    return {
        "project": str(out),
        "settings_changed": sorted(new),
        "objects_changed": changed,
        "plates": _plate_count(out),
    }


def _prepare_mesh(job: SliceJob, model: Path, num: int, work: Path, *, bake: bool = False):
    """Write a transformed copy of an STL/OBJ (mirror, X/Y rotation; with bake=True also Z
    rotation and scale, for assemble mode which has no such options). Returns its path, or
    (path, bbox) when bake=True."""
    opts = job.objects.get(num, {})
    mirror = opts.get("mirror") or job.mirror
    try:
        tris = mesh.read(model)
        tris = mesh.transform(
            tris,
            mirror=mirror,
            rotate_x=job.rotate_x,
            rotate_y=job.rotate_y,
            rotate_z=job.rotate_z if bake else None,
            scale=job.scale if bake else None,
        )
    except mesh.MeshError as e:
        raise SliceError(str(e)) from e
    out = mesh.write_stl(tris, work / f"model{num}_{model.stem}.stl")
    return (out, mesh.bbox(tris)) if bake else out


def _build_assemble_list(job: SliceJob, models: list[Path], work: Path) -> dict:
    """Describe plates and objects for Bambu's --load-assemble-list.

    Positions in that format offset the mesh's own coordinates (no re-centering, no drop to
    the bed), and copies inside one entry accumulate offsets, so every object gets its own
    entry and we compute the offset from the mesh's bounding box.
    """
    plates: dict[int, list[dict]] = {}
    placed: dict[int, list[bool]] = {}
    for num, model in enumerate(models, start=1):
        opts = job.objects.get(num, {})
        path, ((x0, y0, z0), (x1, y1, z1)) = _prepare_mesh(job, model, num, work, bake=True)
        plate = int(opts.get("plate", 1))
        filament = int(opts.get("filament", 1))
        if filament < 1 or filament > max(1, len(job.filaments)):
            raise SliceError(f"Object {num}: filament {filament} isn't loaded (use --filament once per filament)")
        has_xy = "x" in opts or "y" in opts
        if has_xy and job.copies > 1:
            raise SliceError(f"Object {num}: exact x/y can't be combined with --copies")
        cx = float(opts.get("x", 90))  # default: bed centre of the A1 mini (180 x 180)
        cy = float(opts.get("y", 90))
        params = {k: v for k, v in opts.items() if k not in OBJECT_KEYS}
        for _ in range(max(1, job.copies)):
            w, d = x1 - x0, y1 - y0
            entry = {
                "path": str(path),
                "count": 1,
                "filaments": [filament],
                "assemble_index": [len(plates.get(plate, []))],
                "pos_x": [cx - (x0 + x1) / 2],
                "pos_y": [cy - (y0 + y1) / 2],
                "pos_z": [-z0],
                "_rect": (cx - w / 2, cy - d / 2, cx + w / 2, cy + d / 2),  # bed footprint (removed later)
            }
            if params:
                entry["print_params"] = params
            plates.setdefault(plate, []).append(entry)
            placed.setdefault(plate, []).append(has_xy)

    out = []
    for n in range(1, max(plates) + 1):
        objs = plates.get(n)
        if not objs:
            raise SliceError(f"Plate {n} is empty; number plates 1, 2, 3 … without gaps")
        flags = placed[n]
        if any(flags) and not all(flags):
            raise SliceError(f"Plate {n}: give x/y for every object on it, or for none (then it's auto-arranged)")
        out.append({"plate_name": f"Plate {n}", "need_arrange": not all(flags), "objects": objs})
    return {"plates": out}


BED = 180.0  # A1 mini bed size (mm)
TOWER_W, TOWER_D = 45.0, 55.0  # prime tower footprint incl. brim, with room to grow
TOWER_SPOTS = [(15, 20), (BED - 15 - TOWER_W, 20), (15, BED - 20 - TOWER_D), (BED - 15 - TOWER_W, BED - 20 - TOWER_D)]


def _place_prime_tower(job: SliceJob, asm: dict, work: Path) -> None:
    """With several filaments and objects at fixed positions, move the prime tower to a
    corner that doesn't overlap them (per plate). Arranged plates keep the front-left spot."""
    if len(job.filaments) < 2 or "wipe_tower_y" in job.overrides or not (work / "process.json").exists():
        return
    proc = json.loads((work / "process.json").read_text())
    xs, ys = [], []
    for plate in asm["plates"]:
        spot = TOWER_SPOTS[0]
        if not plate["need_arrange"]:
            rects = [o["_rect"] for o in plate["objects"]]
            free = [
                s
                for s in TOWER_SPOTS
                if not any(
                    s[0] < r[2] + 5 and r[0] - 5 < s[0] + TOWER_W and s[1] < r[3] + 5 and r[1] - 5 < s[1] + TOWER_D
                    for r in rects
                )
            ]
            if not free:
                print(
                    f"warning: no free corner for the prime tower on {plate['plate_name']}; "
                    "set --set wipe_tower_x=…/wipe_tower_y=… if slicing fails",
                    file=sys.stderr,
                )
            spot = free[0] if free else spot
        xs.append(str(spot[0]))
        ys.append(str(spot[1]))
    proc["wipe_tower_x"], proc["wipe_tower_y"] = xs, ys
    (work / "process.json").write_text(json.dumps(proc), encoding="utf-8")
    if job.resolved_presets and "process" in job.resolved_presets:
        job.resolved_presets["process"].update(wipe_tower_x=xs, wipe_tower_y=ys)


def _identify_ids(project: Path, numbers: list[int]) -> list[str]:
    """Map 1-based object numbers in a .3mf to the identify_id values --skip-objects expects."""
    try:
        text = zipfile.ZipFile(project).read("Metadata/model_settings.config").decode()
    except (KeyError, zipfile.BadZipFile) as e:
        raise SliceError(f"{project.name} has no object list") from e
    ids = re.findall(r'key="identify_id" value="(\d+)"', text)
    bad = [n for n in numbers if not 1 <= n <= len(ids)]
    if bad:
        raise SliceError(f"Object(s) {bad} don't exist; the project has {len(ids)} object(s)")
    return [ids[n - 1] for n in numbers]


def model_info(path: Path) -> dict:
    """Size, bounding box, volume, facet count and manifold check via the engine's --info."""
    proc = subprocess.run(
        [str(profiles.studio_binary()), "--info", str(path.resolve())],
        capture_output=True,
        text=True,
        cwd=path.resolve().parent,
    )
    info: dict = {}
    for line in proc.stdout.splitlines():
        if "=" in line and not line.startswith("["):
            k, v = (s.strip() for s in line.split("=", 1))
            try:
                info[k] = round(float(v), 2)
            except ValueError:
                info[k] = v
    if not info:
        raise SliceError(f"Could not read {path.name}: {_last_error(proc.stdout + proc.stderr)}")
    return info


def export_stl(models: list[Path], out_dir: Path, *, separate: bool, name: str | None = None) -> list[Path]:
    """Export models (or a project's objects) as STL: one merged file, or one per object."""
    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="bambu-stl-") as tmp:
        work = Path(tmp)
        cmd = [str(profiles.studio_binary()), "--debug", "1"]
        if separate:
            (work / "stls").mkdir()
            cmd += ["--export-stls", str(work / "stls")]
        else:
            cmd += ["--assemble", "--export-stl", "--outputdir", str(work)]
        cmd += [str(m.resolve()) for m in models]
        proc = subprocess.run(cmd, cwd=work, capture_output=True, text=True)
        # --export-stls writes into the given folder; --export-stl writes <outputdir>/stl/obj_1_Assembly.stl
        produced = sorted((work / ("stls" if separate else "stl")).glob("*.stl"))
        if not produced:
            raise SliceError(f"STL export failed: {_last_error(proc.stdout + proc.stderr)}")
        results = []
        for p in produced:
            target = out_dir / (p.name if separate else f"{name or models[0].name.split('.')[0]}-merged.stl")
            shutil.move(str(p), target)
            results.append(target)
    return results


_META_LINE = re.compile(r'^(\s*)<metadata key="([^"]+)" value="(.*)"/>\s*$')
# Object/part identity keys that must stay even if a same-named global setting exists.
_KEEP_OBJECT_KEYS = {
    "name",
    "extruder",
    "matrix",
    "source_file",
    "source_object_id",
    "source_volume_id",
    "source_offset_x",
    "source_offset_y",
    "source_offset_z",
}


def clean_project(path: Path) -> int:
    """Repair a CLI-exported 3MF so Bambu Studio (GUI and CLI) can open it.

    The headless exporter copies every global print setting onto each object as an
    override, and writes list values with unescaped quotes (invalid XML). We drop the
    overrides that duplicate project settings — so objects follow the global settings
    the user edits in the app — and escape any remaining values. Returns lines removed.
    """
    with zipfile.ZipFile(path) as z:
        items = [(info, z.read(info.filename)) for info in z.infolist()]
    names = {i.filename for i, _ in items}
    if "Metadata/model_settings.config" not in names:
        return 0
    project: dict = {}
    for info, data in items:
        if info.filename == "Metadata/project_settings.config":
            project = json.loads(data)

    removed = 0
    out_items = []
    for info, data in items:
        if info.filename == "Metadata/model_settings.config":
            lines = []
            for line in data.decode("utf-8").splitlines():
                m = _META_LINE.match(line)
                if m:
                    indent, key, value = m.groups()
                    # Drop only copies of the global value; keep real per-object overrides.
                    if (
                        key in project
                        and key not in _KEEP_OBJECT_KEYS
                        and _matches_global(html.unescape(value), project[key])
                    ):
                        removed += 1
                        continue
                    if '"' in value or "<" in value or "&" in value and "&amp;" not in value:
                        value = html.escape(html.unescape(value), quote=True)
                        line = f'{indent}<metadata key="{key}" value="{value}"/>'
                lines.append(line)
            data = ("\n".join(lines) + "\n").encode("utf-8")
        out_items.append((info, data))

    tmp = path.with_suffix(path.suffix + ".tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for info, data in out_items:
            z.writestr(info, data)
    tmp.replace(path)
    return removed


def _matches_global(obj_value: str, global_value) -> bool:
    """Does an object-level value (as written in model_settings.config) equal the global one?"""
    if isinstance(global_value, list):
        cand = [v.strip().strip('"') for v in obj_value.split(";")] if ";" in obj_value else [obj_value.strip('"')]
        g = [str(v) for v in global_value]
        return cand == g or (len(cand) == 1 and len(set(g)) == 1 and _same_value(cand[0], g[0]))
    return _same_value(obj_value.strip('"'), global_value)


def fix_object_filaments(path: Path) -> int:
    """Make each object's filament match its part's, as projects saved by the app do.

    Objects built from an assemble list carry the filament ("extruder") only on the part
    and are named "assemble_N"; the app then shows them as filament 1 and mixes colours.
    For single-part objects we copy the part's extruder (and name) up to the object.
    """
    import xml.etree.ElementTree as ET

    with zipfile.ZipFile(path) as z:
        items = [(info, z.read(info.filename)) for info in z.infolist()]
    idx = next((i for i, (info, _) in enumerate(items) if info.filename == "Metadata/model_settings.config"), None)
    if idx is None:
        return 0
    root = ET.fromstring(items[idx][1])
    changed = 0

    def meta(el, key):
        return next((m for m in el.findall("metadata") if m.get("key") == key), None)

    for obj in root.findall("object"):
        parts = obj.findall("part")
        if len(parts) != 1:
            continue
        part = parts[0]
        p_ext, o_ext = meta(part, "extruder"), meta(obj, "extruder")
        ext = (p_ext.get("value") if p_ext is not None else None) or (o_ext.get("value") if o_ext is not None else "1")
        for el, m in ((obj, o_ext), (part, p_ext)):
            if m is None:
                el.insert(1 if el is obj else 0, ET.Element("metadata", key="extruder", value=ext))
                changed += 1
            elif m.get("value") != ext:
                m.set("value", ext)
                changed += 1
        o_name, p_name = meta(obj, "name"), meta(part, "name")
        if o_name is not None and p_name is not None and o_name.get("value", "").startswith("assemble_"):
            o_name.set("value", p_name.get("value"))
            changed += 1
        # Per-object print settings from the assemble list land on the part; move them up to
        # the object so the app lists them under the object like its own projects.
        for m in list(part.findall("metadata")):
            key = m.get("key") or ""
            if not key or key in _KEEP_OBJECT_KEYS or key in ("extruder",) or key.startswith("source_"):
                continue
            part.remove(m)
            existing = meta(obj, key)
            if existing is None:
                obj.insert(len(obj.findall("metadata")), m)
            changed += 1
    if not changed:
        return 0
    data = b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="utf-8")
    items[idx] = (items[idx][0], data)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for info, d in items:
            z.writestr(info, d)
    tmp.replace(path)
    return changed


def _same_value(a, b) -> bool:
    """True if two config values differ only by formatting ('12.0' vs '12')."""
    try:
        return float(a) == float(b)
    except (TypeError, ValueError):
        return str(a) == str(b)


def restore_preset_values(path: Path, resolved: dict[str, dict]) -> int:
    """Undo the headless exporter's lossy normalisation of preset values.

    It shortens some per-extruder/AMS lists to one entry and reformats numbers, so the
    app flags the preset as modified ('*') though nothing that affects printing changed.
    Only values that are a truncation/reformat of the preset value are touched.
    """
    with zipfile.ZipFile(path) as z:
        items = [(info, z.read(info.filename)) for info in z.infolist()]
    target = next((i for i, (info, _) in enumerate(items) if info.filename == "Metadata/project_settings.config"), None)
    if target is None:
        return 0
    project = json.loads(items[target][1])
    fixed = 0
    for preset in resolved.values():
        for key, want in preset.items():
            have = project.get(key)
            if have is None or have == want or key in ("name", "from", "inherits"):
                continue
            if _is_reformat_of(have, want):
                project[key] = want
                fixed += 1
    if not fixed:
        return 0
    info, _ = items[target]
    items[target] = (info, json.dumps(project, indent=4).encode("utf-8"))
    tmp = path.with_suffix(path.suffix + ".tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for i, data in items:
            z.writestr(i, data)
    tmp.replace(path)
    return fixed


def _is_reformat_of(have, want) -> bool:
    """True if the exporter's value `have` is only a shortened/reformatted preset value `want`."""
    if isinstance(want, list) and isinstance(have, list):
        same_prefix = all(_same_value(h, w) for h, w in zip(have, want, strict=False))
        if len(have) == len(want):
            return same_prefix  # same entries, different number formatting
        # a list of identical values cut down to fewer entries (e.g. AMS drying temps)
        return bool(have) and len(have) < len(want) and same_prefix and len(set(map(str, have))) == 1
    if not isinstance(want, list) and not isinstance(have, list):
        return _same_value(have, want)
    return False


def _last_error(log: str) -> str:
    lines = [ln for ln in log.splitlines() if "[error]" in ln or "failed" in ln.lower()]
    return lines[-1].split("]")[-1].strip() if lines else "unknown error (see Bambu Studio log)"


def extract_preview(gcode_3mf: Path, dest: Path, plate: int = 1) -> Path | None:
    try:
        with zipfile.ZipFile(gcode_3mf) as z:
            data = z.read(f"Metadata/plate_{plate}.png")
    except (KeyError, zipfile.BadZipFile, FileNotFoundError):
        return None
    dest.write_bytes(data)
    return dest


def read_3mf_info(gcode_3mf: Path, plate: int = 1) -> dict:
    """Pull print time, filament use and layer count from the G-code header."""
    info: dict = {}
    try:
        with zipfile.ZipFile(gcode_3mf) as z:
            names = z.namelist()
            info["plates"] = sorted(
                int(n.split("_")[1].split(".")[0])
                for n in names
                if n.startswith("Metadata/plate_") and n.endswith(".gcode")
            )
            with z.open(f"Metadata/plate_{plate}.gcode") as fh:
                for i, line in enumerate(fh):
                    if i > 400:
                        break
                    text = line.decode("utf-8", "replace").strip()
                    if "model printing time:" in text:
                        info["time_text"] = text.split("model printing time:")[1].split(";")[0].strip()
                        info["seconds"] = _parse_duration(info["time_text"])
                    elif text.startswith("; total filament weight [g]"):
                        info["filament_g"] = float(text.split(":")[1].split(",")[0])
                    elif text.startswith("; total layer number:"):
                        info["layers"] = int(text.split(":")[1])
                    elif text.startswith("; printer_model ="):
                        info["printer_model"] = text.split("=", 1)[1].strip()
    except (KeyError, zipfile.BadZipFile, FileNotFoundError, ValueError):
        pass
    return info


def _parse_duration(text: str) -> float:
    total = 0.0
    for part in text.split():
        unit = part[-1]
        try:
            val = float(part[:-1])
        except ValueError:
            continue
        total += val * {"d": 86400, "h": 3600, "m": 60, "s": 1}.get(unit, 0)
    return total
