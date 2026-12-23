"""Drive Bambu Studio's headless slicer and summarise the result."""

from __future__ import annotations

import contextlib
import dataclasses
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

from . import gcode, mesh, profiles
from .archive import replace_entries
from .project import (
    PLATE_TYPES,
    PROJECT_KEYS,
    Project,
    ProjectError,
    coerce,
    colour,
    escape_values,
    is_project,
    number,
    whole,
)

TIMEOUT = int(os.environ.get("BAMBU_CLI_TIMEOUT", "900"))  # seconds per engine run
DEBUG = os.environ.get("BAMBU_CLI_DEBUG") == "1"

DEFAULT_PRINTER = "Bambu Lab A1 mini 0.4 nozzle"
DEFAULT_PLATE = "textured"


class SliceError(ProjectError):
    pass


# Colours used when several filaments are loaded and none were given (green, red, blue, yellow).
DEFAULT_COLOURS = ["#00AE42", "#F72323", "#0A2CA5", "#F4EE2A"]

# Per-object option keys that are not print settings.
OBJECT_KEYS = {"filament", "plate", "x", "y", "mirror"}
PLACEMENT_KEYS = {"plate", "x", "y"}  # these need assemble mode; the rest work with auto-arrange


@dataclass
class SliceJob:
    models: list[Path]
    out_dir: Path
    name: str | None = None
    printer: str | None = None  # None = the project's own, or the A1 mini
    process: str | None = None  # None = the project's own, or the printer's default
    filaments: list[str] = field(default_factory=list)  # empty = like process
    colours: list[str] = field(default_factory=list)
    plate_type: str | None = None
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
    plate: int | None = None  # slice only this plate
    allow_rotations: bool = False  # let arrange turn objects to fit more on a plate
    slice: bool = True  # False = only build a project .3mf to open/edit in Bambu Studio
    # presets as sent to the engine, kept to undo the exporter's lossy reformatting
    resolved_presets: dict[str, dict] = field(default_factory=dict, repr=False)
    bed: tuple[float, float] = (180.0, 180.0)  # filled in from the printer preset

    def needs_assemble(self) -> bool:
        """Plates and exact positions need Bambu's assemble-list mode (no auto-orient/arrange)."""
        return any(k in PLACEMENT_KEYS for opts in self.objects.values() for k in opts)

    def needs_object_pass(self) -> bool:
        """Per-object filament/settings with auto-arrange: written into the arranged project."""
        return not self.needs_assemble() and any(
            k == "filament" or k not in OBJECT_KEYS for opts in self.objects.values() for k in opts
        )

    def needs_mesh_edit(self) -> bool:
        # The engine's own --scale works around the model's middle: it ends up floating or sunk into the bed.
        whole_job = self.mirror or self.rotate_x or self.rotate_y or self.scale
        return bool(whole_job or any("mirror" in o for o in self.objects.values()))


@dataclass
class SliceResult:
    output: Path
    preview: Path | None
    seconds: float
    filament_g: float
    layers: int | None
    profiles: dict[str, str]
    raw: dict
    total_seconds: float | None = None  # including heat-up, levelling and the other start steps
    notes: list[str] = field(default_factory=list)

    def summary(self) -> dict:
        if not self.seconds and not self.filament_g:  # project export, not sliced
            return {
                "project": str(self.output),
                "preview": str(self.preview) if self.preview else None,
                "plates": _plate_count(self.output) if self.output.exists() else None,
                "profiles": self.profiles,
                **({"notes": self.notes} if self.notes else {}),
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
            "total_time": fmt_duration(self.total_seconds) if self.total_seconds else None,
            "filament_g": round(self.filament_g, 2),
            "plates": len(per_plate) or 1,
            "layers": self.layers,
            "per_plate": per_plate if len(per_plate) > 1 else None,
            "profiles": self.profiles,
            **({"notes": self.notes} if self.notes else {}),
        }


def fmt_duration(seconds: float) -> str:
    s = int(round(seconds))
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h {m:02d}m" if h else f"{m}m {s:02d}s"


def _choose_presets(job: SliceJob) -> tuple[str, str, list[str]]:
    """Exact printer, process and filament preset names that belong together."""
    machine = profiles.pick("machine", job.printer or DEFAULT_PRINTER)
    process = (
        profiles.pick("process", job.process, printer=machine)
        if job.process
        else profiles.default_for("process", machine)
    )
    filaments = [profiles.pick("filament", f, printer=machine) for f in job.filaments]
    return machine, process, filaments or [profiles.default_for("filament", machine)]


def _write_presets(resolved: dict[str, dict], filaments: list[dict], work: Path) -> list[str]:
    """Save resolved presets for the engine; returns the command-line options that load them."""
    args: list[str] = []
    paths = []
    for kind in ("machine", "process"):
        if kind in resolved:
            (work / f"{kind}.json").write_text(json.dumps(resolved[kind]), encoding="utf-8")
            paths.append(str(work / f"{kind}.json"))
    if paths:
        args += ["--load-settings", ";".join(paths)]
    if filaments:
        paths = []
        for i, data in enumerate(filaments, start=1):
            (work / f"filament{i}.json").write_text(json.dumps(data), encoding="utf-8")
            paths.append(str(work / f"filament{i}.json"))
        args += ["--load-filaments", ";".join(paths)]
    return args


def _apply_overrides(
    overrides: dict[str, str], resolved: dict[str, dict], filaments: list[dict], n_plates: int = 1
) -> set[str]:
    """Put --set values into the presets they belong to; returns the keys that were used."""
    used = set()
    for key, value in overrides.items():
        if key in PROJECT_KEYS and "process" in resolved:  # per project, not in any preset file
            per_plate = key in ("wipe_tower_x", "wipe_tower_y")
            listed = [v.strip() for v in value.split(",")] if key.startswith("flush_volumes") else value
            resolved["process"][key] = [value] * n_plates if per_plate else listed
            used.add(key)
            continue
        known = {k: {**profiles.app_defaults(k), **resolved[k]} for k in ("process", "machine") if k in resolved}
        target = next((k for k in known if key in known[k]), None)
        extra = profiles.app_defaults("filament")
        if target:
            resolved[target][key] = coerce(key, known[target][key], value)
            used.add(key)
        elif filaments and (key in extra or any(key in f for f in filaments)):
            for f in filaments:  # filament settings apply to every loaded filament
                f[key] = coerce(key, f.get(key, extra.get(key, [""])), value)
            used.add(key)
    return used


def _plate_type(name: str) -> str:
    if name not in PLATE_TYPES:
        raise SliceError(f"Unknown plate type {name!r}; choose from {', '.join(PLATE_TYPES)}")
    return PLATE_TYPES[name]


def _default_plate(machine: str) -> str:
    """The build plate this printer ships with (Textured PEI unless Bambu's data says otherwise)."""
    wanted = str(profiles.machine_model(machine).get("default_bed_type", ""))
    return wanted if wanted in PLATE_TYPES.values() else PLATE_TYPES[DEFAULT_PLATE]


def _check_plate_fits(machine: str, bed_type: str) -> None:
    unsupported = str(profiles.machine_model(machine).get("not_support_bed_type", "")).split(";")
    usable = {k: v for k, v in PLATE_TYPES.items() if not any(v == u or v in u.split(" / ") for u in unsupported)}
    if bed_type not in usable.values():
        raise SliceError(f"Bambu has no {bed_type} for {machine}; choose from {', '.join(usable)}")


def _object_int(num: int, opts: dict[str, str], key: str, default: int = 1) -> int:
    return whole(opts[key], f"Object {num}: {key}") if key in opts else default


def _resolve_profiles(job: SliceJob, work: Path) -> tuple[list[str], dict[str, str]]:
    machine, process, names = _choose_presets(job)
    resolved = {"machine": profiles.resolve("machine", machine), "process": profiles.resolve("process", process)}
    # Without this the CLI assumes a Cool Plate, which rejects PETG/ABS/TPU etc.
    bed_type = _plate_type(job.plate_type) if job.plate_type else _default_plate(machine)
    _check_plate_fits(machine, bed_type)
    resolved["process"]["curr_bed_type"] = bed_type
    chosen = {"printer": machine, "process": process, "plate": bed_type}
    width, depth, _ = profiles.bed_size(machine)
    job.bed = (width, depth)
    if len(job.colours) > len(names):
        raise SliceError(f"{len(job.colours)} colours given for {len(names)} filament(s)")
    filaments: list[dict] = []
    for i, name in enumerate(names):
        data = profiles.resolve("filament", name)
        given = job.colours[i] if i < len(job.colours) else ""
        shade = colour(given) if given else DEFAULT_COLOURS[i % len(DEFAULT_COLOURS)] if len(names) > 1 else None
        if shade:
            data["filament_colour"] = [shade]
            data["default_filament_colour"] = [shade]
        filaments.append(data)
    listed = [f"{i}={n} {filaments[i - 1]['filament_colour'][0]}" for i, n in enumerate(names, 1) if len(names) > 1]
    chosen["filament"] = ", ".join(listed) or names[0]

    # Prime-tower position lists hold one entry per plate.
    n_plates = max([_object_int(n, o, "plate") for n, o in job.objects.items()] or [1])
    unknown = set(job.overrides) - _apply_overrides(job.overrides, resolved, filaments, n_plates)
    if unknown:
        raise SliceError(f"Unknown setting {sorted(unknown)[0]!r}. Use `bambu settings` to look up keys.")

    # Multi-colour needs a prime tower. Bambu's default spot (back-left, y≈142 on a 180 mm bed)
    # leaves too little room once the tower grows, so start it near the front unless told otherwise.
    if len(filaments) > 1 and _small_bed(job.bed) and "wipe_tower_y" not in job.overrides:
        resolved["process"]["wipe_tower_x"] = [job.overrides.get("wipe_tower_x", "15")] * n_plates
        resolved["process"]["wipe_tower_y"] = ["20"] * n_plates

    # Per-object settings must be real process settings.
    known = {**profiles.app_defaults("process"), **resolved["process"]}
    for num, opts in job.objects.items():
        for key in opts:
            if key not in OBJECT_KEYS and key not in known:
                raise SliceError(f"Object {num}: {key!r} is not a print (process) setting")

    job.resolved_presets = dict(resolved)
    if len(filaments) == 1:  # restore_preset_values only understands single-filament projects
        job.resolved_presets["filament"] = filaments[0]
    return _write_presets(resolved, filaments, work), chosen


def _small_bed(bed: tuple[float, float]) -> bool:
    return min(bed) < 200


def _project_filament(name: str, machine: str) -> str:
    """The version of a filament preset made for another printer ('Bambu PLA Basic @BBL A1M' → '… P1S')."""
    if name in profiles.index()["filament"] and profiles.is_compatible("filament", name, machine):
        return name
    try:
        return profiles.pick("filament", name.split(" @")[0], printer=machine)
    except profiles.ProfileError:
        return profiles.default_for("filament", machine)


def _prepare_project(job: SliceJob, source: Path, work: Path) -> tuple[Path, list[str], dict[str, str], list[str]]:
    """Apply explicit options to a copy of a saved project, keeping everything else it contains.

    Returns the copy, engine options, the chosen presets and notes for the user."""
    project = Project(source)
    notes = []
    if project.repair():
        notes.append(
            "This project was made by bambu-cli 0.2.0 or older and lacked the printer's own start/end G-code; "
            "it was put back for this run. Fix the file itself with `bambu project-repair`."
        )
    args: list[str] = []
    chosen: dict[str, str] = {}
    if job.printer or job.process or job.filaments:
        cfg = project.config
        old_machine = str(cfg.get("printer_settings_id", ""))
        machine = profiles.pick("machine", job.printer) if job.printer else old_machine
        if machine not in profiles.index()["machine"]:
            raise SliceError(f"The project's printer {machine!r} isn't installed; give --printer")
        switched = machine != old_machine
        names = [profiles.pick("filament", f, printer=machine) for f in job.filaments]
        current = [str(n) for n in cfg.get("filament_settings_id", [])]
        if not names and switched:
            names = [_project_filament(n, machine) for n in current]
        if names and len(names) != len(current):
            if len(names) > 1:
                raise SliceError(f"The project has {len(current)} filament(s); give --filament once or {len(current)}×")
            names = names * len(current)
        resolved: dict[str, dict] = {}
        if switched:
            resolved["machine"] = profiles.resolve("machine", machine)
            chosen["printer"] = machine
        if job.process or switched:
            name = (
                profiles.pick("process", job.process, printer=machine)
                if job.process
                else profiles.default_for("process", machine)
            )
            resolved["process"] = profiles.resolve("process", name)
            resolved["process"]["curr_bed_type"] = cfg.get("curr_bed_type", _default_plate(machine))
            if job.plate_type:
                resolved["process"]["curr_bed_type"] = _plate_type(job.plate_type)
            chosen["process"] = name
        filaments = [profiles.resolve("filament", n) for n in names]
        colours = cfg.get("filament_colour") or []
        for i, f in enumerate(filaments):
            shade = colour(job.colours[i]) if i < len(job.colours) and job.colours[i] else None
            if shade or i < len(colours):
                f["filament_colour"] = [shade or colours[i]]
        if names:
            chosen["filament"] = ", ".join(names)
        _apply_overrides({k: v for k, v in job.overrides.items() if k not in PROJECT_KEYS}, resolved, filaments)
        args = _write_presets(resolved, filaments, work)
        job.arrange = job.arrange or switched  # another bed: the old positions don't mean anything
    if job.overrides:
        project.set_settings(job.overrides)
    if job.plate_type:
        machine = chosen.get("printer") or str(project.config.get("printer_settings_id", ""))
        if machine in profiles.index()["machine"]:
            _check_plate_fits(machine, _plate_type(job.plate_type))
        project.config["curr_bed_type"] = _plate_type(job.plate_type)
    if job.colours:
        project.set_colours(job.colours)
    geometry = {
        k: str(v)
        for k, v in (("scale", job.scale), ("rotate_x", job.rotate_x), ("rotate_y", job.rotate_y),
                     ("rotate_z", job.rotate_z), ("mirror", job.mirror))
        if v
    }  # fmt: skip
    count = len(project.objects)
    for num in range(1, count + 1) if geometry else []:
        project.set_object(num, geometry)
    for num, opts in job.objects.items():
        project.set_object(num, opts)
    if job.copies > 1:
        for num in range(1, count + 1):
            project.clone(num, job.copies - 1)
        job.arrange = True
    empty = project.empty_plates()
    if job.slice and empty and len(empty) < len(project.plates):  # the app skips them, the engine refuses them
        if job.plate in empty:
            raise SliceError(f"Plate {job.plate} is empty")
        kept = project.delete_plates(empty)
        moved = [f"{old} → {new}" for old, new in kept.items() if old != new]
        job.plate = kept.get(job.plate, job.plate) if job.plate else None
        renumbered = f"; plates renumbered {', '.join(moved)}" if moved else ""
        notes.append(f"Left out {len(empty)} empty plate(s){renumbered}")
    chosen = chosen or {"settings": "from project file"}
    if chosen.get("printer") is None and "settings" not in chosen:
        chosen["other settings"] = "from project file"
    return project.save(work / "input.3mf"), args, chosen, notes


def output_stem(path: Path) -> str:
    """'bracket-1.5mm.stl' → 'bracket-1.5mm', 'part.gcode.3mf' → 'part'."""
    name = path.name
    return name[: -len(".gcode.3mf")] if name.lower().endswith(".gcode.3mf") else path.stem


def slice_models(job: SliceJob) -> SliceResult:
    job = dataclasses.replace(job)  # details are filled in below; leave the caller's job alone
    binary = profiles.studio_binary()
    models = [m.resolve() for m in job.models]
    for m in models:
        if not m.exists():
            raise SliceError(f"Model not found: {m}")
    if job.copies < 1:
        raise SliceError("--copies must be 1 or more")
    if job.scale is not None and job.scale <= 0:
        raise SliceError("--scale must be above 0")
    if job.use_project_settings and (len(models) != 1 or not is_project(models[0])):
        raise SliceError("Using project settings needs exactly one .3mf project saved by Bambu Studio")
    out_dir = job.out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    name = job.name or output_stem(models[0])
    out_name = f"{name}.gcode.3mf" if job.slice else f"{name}.3mf"

    assemble = not job.use_project_settings and job.needs_assemble()
    if job.merge and job.objects:
        raise SliceError("--merge can't be combined with per-object options")
    if not job.use_project_settings:
        several = len(models) == 1 and not mesh.is_mesh(models[0])  # a STEP/3MF may hold many objects
        for num in job.objects:
            if num < 1 or (num > len(models) and not several):
                raise SliceError(f"Object {num} doesn't exist: {len(models)} model(s) given")
        if job.needs_mesh_edit() and not assemble and not all(mesh.is_mesh(m) for m in models):
            return _transform_via_project(job, out_dir, name)
        if job.needs_object_pass():
            return _slice_with_object_pass(job, models, out_dir, name)

    workdir = (
        contextlib.nullcontext(tempfile.mkdtemp(prefix="bambu-debug-"))
        if DEBUG
        else tempfile.TemporaryDirectory(prefix="bambu-slice-")
    )
    with workdir as tmp:
        work = Path(tmp)
        cmd = [str(binary), "--debug", "1"]

        notes: list[str] = []
        if job.use_project_settings:
            source, extra, chosen, notes = _prepare_project(job, models[0], work)
        else:
            extra, chosen = _resolve_profiles(job, work)
        if job.slice:
            cmd += ["--slice", str(job.plate or 0)]
        cmd += extra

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
            if job.allow_rotations:
                cmd += ["--allow-rotations"]
            if job.rotate_z and not job.use_project_settings:
                cmd += ["--rotate", str(job.rotate_z)]
            if job.merge:
                cmd += ["--assemble"]
            if job.skip:
                if not job.use_project_settings:
                    raise SliceError("--skip works on a .3mf project")
                cmd += ["--skip-objects", ",".join(_identify_ids(source, job.skip))]
            edit = job.needs_mesh_edit() and not job.use_project_settings
            sources = [
                _prepare_mesh(job, m, i, work) if edit else _readable(m, work / f"in{i}")
                for i, m in enumerate(models, start=1)
            ]
            # Copies: load each model N times and let arrange place them. (--repetitions is
            # rejected by A1 profiles; --clone-objects writes unescaped XML that breaks re-opening.)
            load_list = [source] if job.use_project_settings else [m for m in sources for _ in range(job.copies)]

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
            log = proc.stdout + proc.stderr
            raise SliceError(f"Slicing failed: {_reason(log) or raw.get('error_string') or _last_error(log)}")

        final = out_dir / out_name
        if final.resolve() in models:
            raise SliceError(f"Output would overwrite the input {final}; use --name or --out")
        if not job.slice:
            _keep_backup(final, notes)
        shutil.move(str(work / out_name), final)

    clean_project(final)
    fix_object_filaments(final)
    if job.resolved_presets:
        restore_preset_values(final, job.resolved_presets)
    preview = extract_preview(final, out_dir / f"{name}.png", job.plate or 1)
    if job.slice:
        _name_printer(final)
    if not job.slice:
        return SliceResult(
            output=final, preview=preview, seconds=0, filament_g=0, layers=None, profiles=chosen, raw=raw, notes=notes
        )
    plates = raw.get("sliced_plates", [])
    seconds = sum(p.get("main_predication", 0) for p in plates)
    grams = sum(f.get("total_used_g", 0) for p in plates for f in p.get("filaments", []))
    info = gcode.info(final, job.plate or plates[0].get("id", 1) if plates else 1)
    multi = len(plates) > 1  # the G-code header only describes plate 1
    return SliceResult(
        output=final,
        preview=preview,
        seconds=seconds if multi or not info.get("seconds") else info["seconds"],
        filament_g=grams if multi or not info.get("filament_g") else info["filament_g"],
        layers=None if multi else info.get("layers"),
        profiles=chosen,
        raw=raw,
        total_seconds=sum(p.get("total_predication", 0) for p in plates) if multi else info.get("total_seconds"),
        notes=notes,
    )


def _name_printer(path: Path) -> None:
    """Fill in which printer model the file is for, as the app does; the headless engine leaves it empty."""
    with zipfile.ZipFile(path) as z:
        if _INFO not in z.namelist() or _CONFIG not in z.namelist():
            return
        machine = json.loads(z.read(_CONFIG)).get("printer_settings_id")
        root = ET.fromstring(z.read(_INFO))
    if machine not in profiles.index()["machine"]:
        return
    model_id = str(profiles.machine_model(machine).get("model_id", ""))
    for el in root.iter("metadata"):
        if el.get("key") == "printer_model_id" and not el.get("value"):
            el.set("value", model_id)
    replace_entries(path, {_INFO: b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="utf-8")})


def backup_name(path: Path) -> Path:
    """'car.3mf' → 'car.bak.3mf', or bak2, bak3 … so an earlier backup is never replaced."""
    stem, n = path.name[:-4], 1
    while (spare := path.with_name(f"{stem}.bak{n if n > 1 else ''}.3mf")).exists():
        n += 1
    return spare


def _keep_backup(path: Path, notes: list[str]) -> None:
    """Someone may have edited the previous project in the app: keep it next to the new one."""
    if path.exists():
        backup = backup_name(path)
        os.replace(path, backup)
        notes.append(f"The previous {path.name} was kept as {backup.name}")


def _transform_via_project(job: SliceJob, out_dir: Path, name: str) -> SliceResult:
    """Scale, mirror or turn models we can't edit as a mesh (.3mf, .amf, .glb …): make a project, change it there."""
    if any("mirror" in o for o in job.objects.values()):
        raise SliceError("Mirroring single objects needs STL, OBJ or STEP files; or use `bambu project-set` afterwards")
    plain = dataclasses.replace(job, scale=None, mirror=None, rotate_x=None, rotate_y=None, plate=None, slice=False)
    with tempfile.TemporaryDirectory(prefix="bambu-transform-") as tmp:
        first = slice_models(dataclasses.replace(plain, out_dir=Path(tmp), name="models"))
        change = SliceJob(models=[first.output], out_dir=out_dir, name=name, use_project_settings=True, orient=False,
                          arrange=job.arrange, allow_rotations=job.allow_rotations, plate=job.plate, slice=job.slice,
                          scale=job.scale, mirror=job.mirror, rotate_x=job.rotate_x, rotate_y=job.rotate_y)  # fmt: skip
        result = slice_models(change)
    result.profiles = first.profiles
    return result


def _slice_with_object_pass(job: SliceJob, models: list[Path], out_dir: Path, name: str) -> SliceResult:
    """Auto-orient/arrange first, then write per-object filaments/settings, then slice.

    Bambu's engine arranges and slices in one run and only knows per-object settings from a
    project, so: export the arranged project, edit its objects, and (if slicing) slice it.
    """
    mirrors = {n: {"mirror": o["mirror"]} for n, o in job.objects.items() if "mirror" in o}
    project_job = dataclasses.replace(job, slice=False, objects=mirrors, name=f"{name}.arranged", plate=None)
    project_job.resolved_presets = {}
    with tempfile.TemporaryDirectory(prefix="bambu-objpass-") as tmp:
        arranged = slice_models(dataclasses.replace(project_job, out_dir=Path(tmp)))
        counts = [job.copies] * len(models)
        in_project = len(Project(arranged.output).objects)
        if len(models) == 1 and job.copies == 1:
            counts = [1] * in_project  # a STEP/3MF with several objects: number them directly
            missing = [n for n in job.objects if n > in_project]
            if missing:
                raise SliceError(f"Object {missing[0]} doesn't exist: {models[0].name} has {in_project} object(s)")
        apply_object_options(arranged.output, job.objects, counts, n_filaments=max(1, len(job.filaments)))
        # With several filaments the first arrange didn't know which objects use which colour,
        # so it left no room for the prime tower: arrange again now that it does.
        rearrange = len(job.filaments) > 1 and job.arrange
        if len(job.filaments) > 1 and _small_bed(Project(arranged.output).bed):
            _spread_prime_tower(arranged.output, job.overrides, spare=rearrange)
        if not job.slice and not rearrange:
            final = out_dir / f"{name}.3mf"
            _keep_backup(final, arranged.notes)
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
                allow_rotations=job.allow_rotations,
                plate=job.plate,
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
                if not 1 <= whole(value, f"Object {num}: filament") <= n_filaments:
                    raise SliceError(f"Object {num}: filament {value} isn't loaded (use --filament once per filament)")
                _set_meta(obj, "extruder", value)
                for part in obj.findall("part"):
                    _set_meta(part, "extruder", value)
            elif key not in OBJECT_KEYS:
                _set_meta(obj, key, value)
        changed += 1
    xml = b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="utf-8")
    replace_entries(project, {"Metadata/model_settings.config": xml})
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
    replace_entries(project, {"Metadata/project_settings.config": json.dumps(cfg, indent=4).encode("utf-8")})


def _readable(model: Path, folder: Path) -> Path:
    """Bambu's headless engine can't open STEP files (only the app can): hand it a mesh of them."""
    if not mesh.is_step(model):
        return model
    folder.mkdir(parents=True, exist_ok=True)
    return mesh.write_stl(mesh.read(model), folder / f"{model.stem}.stl")


def _prepare_mesh(job: SliceJob, model: Path, num: int, work: Path, *, bake: bool = False):
    """Write a transformed copy of a mesh (mirror, scale, X/Y rotation; with bake=True also Z
    rotation, for assemble mode which has no such option). Returns its path, or (path, bbox)
    when bake=True."""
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
            scale=job.scale,
        )
    except mesh.MeshError as e:
        raise SliceError(str(e)) from e
    folder = work / f"in{num}"  # the file name becomes the object's name in the app
    folder.mkdir(exist_ok=True)
    out = mesh.write_stl(tris, folder / f"{model.stem}.stl")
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
        plate = _object_int(num, opts, "plate")
        filament = _object_int(num, opts, "filament")
        if filament < 1 or filament > max(1, len(job.filaments)):
            raise SliceError(f"Object {num}: filament {filament} isn't loaded (use --filament once per filament)")
        has_xy = "x" in opts or "y" in opts
        if has_xy and job.copies > 1:
            raise SliceError(f"Object {num}: exact x/y can't be combined with --copies")
        cx = number(opts["x"], f"Object {num}: x") if "x" in opts else job.bed[0] / 2
        cy = number(opts["y"], f"Object {num}: y") if "y" in opts else job.bed[1] / 2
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
    if min(plates) < 1:
        raise SliceError("Plates are numbered from 1")
    for n in range(1, max(plates) + 1):
        objs = plates.get(n)
        if not objs:
            raise SliceError(f"Plate {n} is empty; number plates 1, 2, 3 … without gaps")
        flags = placed[n]
        if any(flags) and not all(flags):
            raise SliceError(f"Plate {n}: give x/y for every object on it, or for none (then it's auto-arranged)")
        out.append({"plate_name": f"Plate {n}", "need_arrange": not all(flags), "objects": objs})
    return {"plates": out}


TOWER_W, TOWER_D = 45.0, 55.0  # prime tower footprint incl. brim, with room to grow


def _tower_spots(bed: tuple[float, float]) -> list[tuple[float, float]]:
    """Front-left, front-right, back-left, back-right. Bigger printers reserve the front-left corner."""
    w, d = bed
    left = 15 if _small_bed(bed) else 35
    front = 20 if _small_bed(bed) else 35
    return [(left, front), (w - 15 - TOWER_W, front), (left, d - 20 - TOWER_D), (w - 15 - TOWER_W, d - 20 - TOWER_D)]


def _place_prime_tower(job: SliceJob, asm: dict, work: Path) -> None:
    """With several filaments and objects at fixed positions, move the prime tower to a
    corner that doesn't overlap them (per plate). Arranged plates keep the front-left spot."""
    if len(job.filaments) < 2 or "wipe_tower_y" in job.overrides or not (work / "process.json").exists():
        return
    proc = json.loads((work / "process.json").read_text())
    spots = _tower_spots(job.bed)
    xs, ys = [], []
    for plate in asm["plates"]:
        spot = spots[0]
        if not plate["need_arrange"]:
            rects = [o["_rect"] for o in plate["objects"]]
            free = [
                s
                for s in spots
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
    if not path.exists():
        raise SliceError(f"Model not found: {path}")
    with tempfile.TemporaryDirectory(prefix="bambu-info-") as tmp:  # the engine drops a result.json where it runs
        proc = subprocess.run(
            [str(profiles.studio_binary()), "--info", str(_readable(path.resolve(), Path(tmp)))],
            capture_output=True,
            text=True,
            cwd=tmp,
            timeout=TIMEOUT,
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
    for m in models:
        if not m.exists():
            raise SliceError(f"Model not found: {m}")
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
        cmd += [str(_readable(m.resolve(), work / f"in{i}")) for i, m in enumerate(models)]
        proc = subprocess.run(cmd, cwd=work, capture_output=True, text=True, timeout=TIMEOUT)
        # --export-stls writes into the given folder; --export-stl writes <outputdir>/stl/obj_1_Assembly.stl
        produced = sorted((work / ("stls" if separate else "stl")).glob("*.stl"))
        if not produced:
            raise SliceError(f"STL export failed: {_last_error(proc.stdout + proc.stderr)}")
        results = []
        for p in produced:
            target = out_dir / (p.name if separate else f"{name or output_stem(models[0])}-merged.stl")
            shutil.move(str(p), target)
            results.append(target)
    return results


_SETTINGS, _CONFIG = "Metadata/model_settings.config", "Metadata/project_settings.config"
_INFO = "Metadata/slice_info.config"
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

    The headless exporter copies every global setting onto each object as an override, and
    writes list values with unescaped quotes (invalid XML). We escape those, then drop the
    overrides that duplicate the global setting — so objects follow the settings the user edits
    in the app — and filament/printer settings, which an object can't override. Settings on
    modifiers are always the user's own and stay. Returns the number of overrides removed.
    """
    with zipfile.ZipFile(path) as z:
        if _SETTINGS not in z.namelist():
            return 0
        text = z.read(_SETTINGS).decode("utf-8")
        project = json.loads(z.read(_CONFIG)) if _CONFIG in z.namelist() else {}
    root = ET.fromstring(escape_values(text).encode("utf-8"))

    not_per_object = _non_process_keys(project)
    removed = 0
    for obj in root.findall("object"):
        kept: set[str] = set()
        for el in (obj, *(p for p in obj.findall("part") if p.get("subtype", "normal_part") == "normal_part")):
            for entry in list(el.findall("metadata")):
                key = entry.get("key")
                if not key or key in _KEEP_OBJECT_KEYS:
                    continue
                same = key in project and _matches_global(entry.get("value", ""), project[key])
                # A part may set the global value on purpose when its object overrides it.
                if key in not_per_object or (same and key not in kept):
                    el.remove(entry)
                    removed += 1
                elif el is obj:
                    kept.add(key)
    xml = b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="utf-8")
    replace_entries(path, {_SETTINGS: xml})
    return removed


def _non_process_keys(project: dict) -> set[str]:
    """Filament and printer settings of this project (never valid as per-object overrides)."""
    keys = {"compatible_printers", "print_compatible_printers"}
    try:
        index = profiles.index()
        process = project.get("print_settings_id")
        owners = [("machine", project.get("printer_settings_id"))]
        owners += [("filament", n) for n in project.get("filament_settings_id") or []]
        for kind, name in owners:
            if name in index[kind]:
                keys |= set(profiles.resolve(kind, name))
        if process in index["process"]:
            keys -= set(profiles.all_settings("process", process)) - {"compatible_printers"}
    except profiles.ProfileError:
        pass
    return keys - _KEEP_OBJECT_KEYS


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
    with zipfile.ZipFile(path) as z:
        if _SETTINGS not in z.namelist():
            return 0
        root = ET.fromstring(z.read(_SETTINGS))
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
    replace_entries(
        path, {_SETTINGS: b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="utf-8")}
    )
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
        if _CONFIG not in z.namelist():
            return 0
        project = json.loads(z.read(_CONFIG))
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
    replace_entries(path, {_CONFIG: json.dumps(project, indent=4).encode("utf-8")})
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


def _reason(log: str) -> str:
    """What the engine found wrong; its result file only holds a general sentence."""
    for ln in log.splitlines():
        if "got error when validate:" in ln:
            return ln.split("got error when validate:")[1].strip()
    for ln in log.splitlines():
        if ln.startswith("The print is empty"):
            return "the model has nothing thick enough to print at this size, or lies outside the bed"
    return ""


def extract_preview(gcode_3mf: Path, dest: Path, plate: int = 1) -> Path | None:
    try:
        with zipfile.ZipFile(gcode_3mf) as z:
            data = z.read(f"Metadata/plate_{plate}.png")
    except (KeyError, zipfile.BadZipFile, FileNotFoundError):
        return None
    dest.write_bytes(data)
    return dest
