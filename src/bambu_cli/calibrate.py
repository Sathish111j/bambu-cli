"""Calibration prints, built like Bambu Studio's Calibration menu (Plater::calib_*).

The app changes a value while it writes the G-code; here the same change is stored in the project
(custom G-code at a height, or height ranges), so the result can also be opened and sliced in the app.
"""

from __future__ import annotations

import dataclasses
import json
import math
import re
import tempfile
from pathlib import Path

from . import mesh, profiles, slicer, solid
from .project import Project, ProjectError

DEFAULTS = {  # start, end, step — the app's own defaults
    "temp": (230.0, 190.0, 5.0),
    "pa": (0.0, 0.05, 0.002),
    "speed": (5.0, 20.0, 0.5),
    "vfa": (40.0, 200.0, 10.0),
    "flow": (0.0, 0.0, 0.0),
}


def _model(name: str) -> Path:
    path = profiles.studio_app() / "Contents/Resources/calib" / name
    if not path.exists():
        raise ProjectError(f"Bambu Studio's calibration model {name} wasn't found")
    return path


def _trim(tris: list[mesh.Tri], low: float, high: float) -> list[mesh.Tri]:
    """The part of a tower between two heights, standing on Z = 0."""
    body = solid.solid(tris, "calibration tower")
    if low > 0:
        body = body.trim_by_plane((0, 0, 1), low)
    body = body.trim_by_plane((0, 0, -1), -high)
    return solid.triangles(body.translate((0, 0, -low)))


def _steps(start: float, end: float, step: float) -> int:
    if step <= 0:
        raise ProjectError("--step must be above 0")
    return int(math.floor(abs(end - start) / step + 1e-6)) + 1


def build(kind: str, job: slicer.SliceJob, start: float | None, end: float | None, step: float | None,
          test_pass: int = 1) -> tuple[slicer.SliceResult, list[dict]]:  # fmt: skip
    """Write the project; returns it with a table saying which height (or tile) has which value."""
    d = DEFAULTS[kind]
    lo, hi, by = (g if g is not None else v for g, v in zip((start, end, step), d, strict=True))
    machine, process, filaments = slicer._choose_presets(job)
    preset, fil = profiles.resolve("process", process), profiles.resolve("filament", filaments[0])
    nozzle = float(profiles.resolve("machine", machine)["nozzle_diameter"][0])
    width = profiles.bed_size(machine)[0]
    layer = float(job.overrides.get("layer_height", preset["layer_height"]))
    overrides: dict[str, str] = {}
    objects: dict[str, str] = {}
    table: list[dict] = []
    ranges: list[tuple[float, float, dict[str, str]]] = []
    events: list[tuple[float, str]] = []

    with tempfile.TemporaryDirectory(prefix="bambu-calib-") as tmp:
        work = Path(tmp)
        if kind == "flow":
            return _flow(job, machine, preset, nozzle, test_pass, work)
        if kind == "temp":
            lo, hi, by = round(lo), round(hi), 5
            if not 350 >= lo > hi >= 170 or lo % 5 or hi % 5:
                raise ProjectError("Temperatures go from high to low in steps of 5, between 350 and 170 °C")
            tris = _trim(mesh.read(_model("temperature_tower/temperature_tower.stl")),
                         (350 - lo) / 5 * 10, ((350 - hi) / 5 + 1) * 10)  # fmt: skip
            overrides = {"nozzle_temperature": str(lo), "nozzle_temperature_initial_layer": str(lo)}
            objects = {"brim_type": "outer_only", "brim_width": "5", "brim_object_gap": "0"}
            for i in range(_steps(lo, hi, 5)):
                table.append({"from_mm": i * 10, "to_mm": i * 10 + 10, "nozzle_c": int(lo - 5 * i)})
                if i:
                    events.append((round(i * 10 + layer, 3), f"M104 S{int(lo - 5 * i)}"))
        elif kind == "pa":
            count = _steps(lo, hi, by)
            if hi <= lo or count > 60:
                raise ProjectError("Pressure advance goes from low to high in at most 60 steps")
            tris = _trim(mesh.read(_model("pressure_advance/tower_with_seam.stl")), 0, count)
            overrides = {"slow_down_layer_time": "1"}
            objects = {"seam_position": "back"}
            for i in range(count):
                k = round(lo + i * by, 5)
                table.append({"from_mm": i, "to_mm": i + 1, "pressure_advance_k": k})
                events.append((round(i + layer, 3), f"M400\nM900 K{k:g}"))
        elif kind == "vfa":
            count = _steps(lo, hi, by)
            if hi <= lo or count > 60:
                raise ProjectError("VFA speeds go from low to high in at most 60 steps")
            tris = _trim(mesh.read(_model("vfa/VFA.stl")), 0, 5 * count)
            overrides = _single_wall(fil, process)
            objects = {"brim_type": "outer_only", "brim_width": "3", "brim_object_gap": "0"}
            for i in range(count):
                speed = round(lo + i * by)
                table.append({"from_mm": 5 * i, "to_mm": 5 * i + 5, "wall_speed_mm_s": speed})
                ranges.append((5 * i, 5 * i + 5, {"outer_wall_speed": str(speed)}))
        else:  # speed: maximum volumetric speed
            line, layer = nozzle * 1.75, nozzle * 0.8
            count = int((hi - lo + 1) / by)
            if hi <= lo or by <= 0 or count > 60:
                raise ProjectError("Volumetric speeds go from low to high in at most 60 steps")
            tris = _trim(mesh.read(_model("volumetric_speed/SpeedTestStructure.step")), 0, count)
            (x0, _, _), (x1, _, _) = mesh.bbox(tris)
            k = min(1.0, (width - 10) / (x1 - x0))
            tris = [tuple((x * k, y, z) for x, y, z in t) for t in tris]  # type: ignore[misc]
            overrides = _single_wall(fil, process)
            overrides["outer_wall_line_width"] = f"{line:g}"
            overrides["layer_height"] = overrides["initial_layer_print_height"] = f"{layer:g}"
            objects = {"brim_type": "outer_and_inner", "brim_width": "3", "brim_object_gap": "0"}
            area = layer * (line - layer * (1 - math.pi / 4)) * float(fil["filament_flow_ratio"][0])
            for i in range(count):
                flow = lo + i * by
                table.append({"from_mm": i, "to_mm": i + 1, "flow_mm3_s": round(flow, 2)})
                ranges.append((i, i + 1, {"outer_wall_speed": str(round(flow / area)), "layer_height": f"{layer:g}"}))
        stl_path = mesh.write_stl(tris, work / f"{kind}-tower.stl")
        result = slicer.slice_models(
            dataclasses.replace(job, models=[stl_path], name=job.name or f"calibrate-{kind}", slice=False,
                                orient=False, overrides={**overrides, **job.overrides})
        )  # fmt: skip
    project = Project(result.output)
    project.set_object(1, objects)
    for a, b, settings in ranges:
        project.add_height_range(1, a, b, settings)
    for z, code in events:
        project.add_layer_event(1, z, "gcode", code)
    project.save()
    return result, table


def _single_wall(fil: dict, process: str) -> dict[str, str]:
    """One thin wall, without the limits that would hide what's being tested. The app also uses spiral
    mode here, but that can't be combined with height ranges, so these towers have a seam at the back."""
    out = {"slow_down_layer_time": "0", "filament_max_volumetric_speed": "200", "enable_overhang_speed": "0",
           "enable_height_slowdown": "0", "timelapse_type": "0", "wall_loops": "1", "top_shell_layers": "0",
           "bottom_shell_layers": "1", "sparse_infill_density": "0%", "seam_position": "back"}  # fmt: skip
    flush = fil.get("filament_flush_volumetric_speed")
    if isinstance(flush, list) and "0" in flush:  # else flushing would follow the raised limit above
        out["filament_flush_volumetric_speed"] = str(fil["filament_max_volumetric_speed"][0])
    known = set(fil) | set(profiles.app_defaults("filament")) | set(profiles.all_settings("process", process))
    return {k: v for k, v in out.items() if k in known}


def _flow(job, machine: str, preset: dict, nozzle: float, test_pass: int, work: Path):
    """Flow-ratio tiles: each tile prints with a slightly different flow; the smoothest top wins."""
    if test_pass not in (1, 2):
        raise ProjectError("--pass must be 1 or 2")
    source = _model(f"filament_flow/flowrate-test-pass{test_pass}.3mf")
    layer = nozzle / 2
    first = max(float(preset["initial_layer_print_height"]), layer)
    overrides = {"layer_height": f"{layer:g}", "initial_layer_print_height": f"{first:g}", "reduce_crossing_wall": "1"}
    result = slicer.slice_models(
        dataclasses.replace(job, models=[source], name=job.name or f"calibrate-flow-pass{test_pass}", slice=False,
                            orient=False, overrides={**overrides, **job.overrides})
    )  # fmt: skip
    project = Project(result.output)
    xy = nozzle / 0.6 if nozzle / 0.6 > 1.2 else 1.0
    tile = {
        "wall_loops": "3", "top_one_wall_type": "topmost", "sparse_infill_density": "35%", "top_area_threshold": "100%",
        "bottom_shell_layers": "1", "top_shell_layers": "5", "detect_thin_wall": "1", "filter_out_gap_fill": "0",
        "sparse_infill_pattern": "zig-zag", "top_surface_line_width": f"{nozzle * 1.2:g}",
        "internal_solid_infill_line_width": f"{nozzle * 1.2:g}", "top_surface_pattern": "monotonic",
        "infill_direction": "45", "ironing_type": "no ironing",
    }  # fmt: skip
    known = {**profiles.app_defaults("process"), **preset}
    tile = {k: v for k, v in tile.items() if k in known}
    table: list[dict] = []
    for obj in project.objects:
        m = re.search(r"flowrate_(m?)(\d+)", obj.name)
        if not m:
            raise ProjectError(f"Unexpected tile name {obj.name!r} in Bambu Studio's flow test")
        percent = int(m.group(2)) * (-1 if m.group(1) else 1)
        options = {**tile, "scale_x": f"{xy:g}", "scale_y": f"{xy:g}", "scale_z": f"{(first + 6 * layer) / 1.4:g}"}
        project.set_object(obj.number, options)
        obj_el = project.object(obj.number).settings
        slicer._set_meta(obj_el, "print_flow_ratio", f"{1 + percent / 100:g}")
        table.append({"tile": obj.name, "change_percent": percent})
    project.save()
    old = float(profiles.resolve("filament", slicer._choose_presets(job)[2][0])["filament_flow_ratio"][0])
    for row in table:
        row["new_flow_ratio"] = round(old * (1 + row["change_percent"] / 100), 4)
    return result, sorted(table, key=lambda r: r["change_percent"])


def save_table(table: list[dict], path: Path) -> Path:
    path.write_text(json.dumps(table, indent=2), encoding="utf-8")
    return path
