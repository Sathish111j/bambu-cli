"""Read and edit saved Bambu Studio projects (.3mf) without the app.

A project is a zip. The parts this module understands, as Bambu Studio's bbs_3mf.cpp writes them:
  3D/3dmodel.model                     objects (made of parts) and where they stand on the bed
  3D/Objects/*.model                   the meshes; triangles carry the paint_* attributes
  Metadata/model_settings.config       names, per-object/part settings, part types, plates
  Metadata/project_settings.config     global settings (JSON)
  Metadata/layer_config_ranges.xml     height-range modifiers
  Metadata/layer_heights_profile.txt   variable layer height
  Metadata/custom_gcode_per_layer.xml  pauses, filament changes, custom G-code at a height
"""

from __future__ import annotations

import copy
import html
import json
import math
import re
import uuid
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path

from . import mesh, profiles
from .archive import Archive

CORE = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
PROD = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"
ET.register_namespace("", CORE)
ET.register_namespace("p", PROD)
ET.register_namespace("BambuStudio", "http://schemas.bambulab.com/package/2021")

MODEL = "3D/3dmodel.model"
MODEL_RELS = "3D/_rels/3dmodel.model.rels"
SETTINGS = "Metadata/model_settings.config"
CONFIG = "Metadata/project_settings.config"
RANGES = "Metadata/layer_config_ranges.xml"
HEIGHTS = "Metadata/layer_heights_profile.txt"
LAYER_GCODE = "Metadata/custom_gcode_per_layer.xml"
CUT_INFO = "Metadata/cut_information.xml"

PLATE_GAP = 1 / 5  # Bambu Studio lays plates out in a grid, one fifth of a bed apart

# Short names -> Bambu's `curr_bed_type` values.
PLATE_TYPES = {
    "textured": "Textured PEI Plate",
    "smooth": "High Temp Plate",  # Smooth PEI / High Temp plate
    "cool": "Cool Plate",
    "engineering": "Engineering Plate",
    "supertack": "Supertack Plate",
}

# Settings Bambu keeps per project (not in preset files) that --set may still change.
PROJECT_KEYS = {
    "wipe_tower_x",
    "wipe_tower_y",
    "wipe_tower_rotation_angle",
    "flush_volumes_matrix",
    "flush_volumes_vector",
    "flush_multiplier",
}

PART_TYPES = {
    "part": "normal_part",
    "modifier": "modifier_part",
    "negative": "negative_part",
    "blocker": "support_blocker",
    "enforcer": "support_enforcer",
}

# What `bambu paint` can put on a surface: attribute and state (1 = enforce, 2 = block).
PAINTS = {
    "support": ("paint_supports", 1),
    "no-support": ("paint_supports", 2),
    "seam": ("paint_seam", 1),
    "no-seam": ("paint_seam", 2),
    "fuzzy": ("paint_fuzzy_skin", 1),
    "color": ("paint_color", 0),  # state = filament number
}

_PLATE_KEYS = {"name": "plater_name", "bed_type": "bed_type", "print_sequence": "print_sequence",
               "spiral_mode": "spiral_mode", "locked": "locked"}  # fmt: skip
_IDENTITY = {"name", "extruder", "matrix", "source_file", "module", "text_info"}


class ProjectError(Exception):
    """Something in a project, or in what was asked of it, isn't right (shown to the user as is)."""


Affine = tuple[float, ...]  # 12 numbers, 3MF row-vector convention: v' = v · M(3x3) + t
IDENTITY: Affine = (1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0)


def _apply(t: Affine, v: mesh.Vec) -> mesh.Vec:
    x, y, z = v
    return (
        x * t[0] + y * t[3] + z * t[6] + t[9],
        x * t[1] + y * t[4] + z * t[7] + t[10],
        x * t[2] + y * t[5] + z * t[8] + t[11],
    )


def _compose(first: Affine, then: Affine) -> Affine:
    rows = [_apply((*then[:9], 0, 0, 0), (first[i], first[i + 1], first[i + 2])) for i in (0, 3, 6)]
    return (*rows[0], *rows[1], *rows[2], *_apply(then, (first[9], first[10], first[11])))


def _invert(t: Affine) -> Affine:
    a, b, c, d, e, f, g, h, i = t[:9]
    det = a * (e * i - f * h) - b * (d * i - f * g) + c * (d * h - e * g)
    if abs(det) < 1e-12:
        raise ProjectError("Object has a flat (zero-size) transform")
    m = [e * i - f * h, c * h - b * i, b * f - c * e, f * g - d * i, a * i - c * g, c * d - a * f,
         d * h - e * g, b * g - a * h, a * e - b * d]  # fmt: skip
    inv = tuple(v / det for v in m)
    return (*inv, *_apply((*inv, 0, 0, 0), (-t[9], -t[10], -t[11])))


def _parse_affine(text: str | None) -> Affine:
    vals = tuple(float(v) for v in (text or "").split())
    return vals if len(vals) == 12 else IDENTITY


def _fmt(v: float) -> str:
    return f"{v:.9g}"


def _affine_text(t: Affine) -> str:
    return " ".join(_fmt(v) for v in t)


def _q(tag: str) -> str:
    return f"{{{CORE}}}{tag}"


def meta(el: ET.Element, key: str) -> str | None:
    return next((m.get("value") for m in el.findall("metadata") if m.get("key") == key), None)


def set_meta(el: ET.Element, key: str, value: str | None) -> None:
    """Set (or with None remove) a <metadata key= value=> child, keeping metadata first."""
    found = next((m for m in el.findall("metadata") if m.get("key") == key), None)
    if value is None:
        if found is not None:
            el.remove(found)
    elif found is not None:
        found.set("value", value)
    else:
        el.insert(len(el.findall("metadata")), ET.Element("metadata", key=key, value=value))


def coerce(key: str, existing, value: str):
    """Match Bambu's config conventions: list-valued keys take one entry per extruder/filament.
    G-code and notes may contain commas, so they are never split."""
    text = key.endswith(("gcode", "notes"))
    if text:
        value = value.replace("\\n", "\n")
    if isinstance(existing, list):
        if "," in value and not text:
            return [v.strip() for v in value.split(",")]
        return [value] * max(1, len(existing))
    return value


_META_LINE = re.compile(r'^(\s*)<metadata key="([^"]+)" value="(.*)"/>\s*$')


def escape_values(text: str) -> str:
    """Bambu's headless exporter writes list values with bare quotes, which is invalid XML: escape them."""
    lines = text.split("\n")
    for i, line in enumerate(lines):
        if m := _META_LINE.match(line):
            indent, key, value = m.groups()
            if '"' in value or "<" in value or re.search(r"&(?!\w+;|#\w+;)", value):
                value = html.escape(html.unescape(value), quote=True)
                lines[i] = f'{indent}<metadata key="{key}" value="{value}"/>'
    return "\n".join(lines)


def is_project(path: Path) -> bool:
    """A project saved by Bambu Studio (or this tool), as opposed to a plain .3mf model."""
    if not path.name.lower().endswith(".3mf") or path.name.lower().endswith(".gcode.3mf"):
        return False
    try:
        with zipfile.ZipFile(path) as z:
            return CONFIG in z.namelist()
    except (OSError, zipfile.BadZipFile):
        return False


def stale_printer_gcode(cfg: dict) -> list[str]:
    """G-code settings holding the generic fallback that bambu-cli 0.2.0 and older wrote instead
    of the printer's own start/end/filament-change G-code."""
    machine = cfg.get("printer_settings_id")
    if not isinstance(machine, str) or machine not in profiles.index()["machine"]:
        return []
    right, old = profiles.resolve("machine", machine), profiles.resolve("machine", machine, includes=False)
    changed_by_user = set(str((cfg.get("different_settings_to_system") or [""])[-1]).split(";"))

    def same(a, b) -> bool:
        return str(a or "").strip() == str(b or "").strip()

    return [
        k
        for k in right
        if k.endswith("gcode")
        and k not in changed_by_user
        and same(cfg.get(k), old.get(k))
        and not same(cfg.get(k), right[k])
    ]


@dataclass
class Object:
    number: int
    id: str
    settings: ET.Element  # <object> in model_settings.config
    items: list[ET.Element]  # its <item>s (instances) on the bed

    @property
    def name(self) -> str:
        return meta(self.settings, "name") or f"object {self.number}"


class Project:
    def __init__(self, path: Path):
        self.path = path
        if not path.exists():
            raise ProjectError(f"Project not found: {path}")
        if path.name.lower().endswith(".gcode.3mf"):
            raise ProjectError("That's a sliced file; edit the .3mf project and slice it again")
        try:
            self.files = Archive(path)
            self.config: dict = json.loads(self.files[CONFIG])
            self.model = ET.fromstring(self.files[MODEL])
            raw = self.files[SETTINGS]
            text = escape_values(raw.decode("utf-8"))
            self.malformed = text != raw.decode("utf-8")
            self.settings = ET.fromstring(text.encode("utf-8"))
        except (KeyError, zipfile.BadZipFile, ValueError, ET.ParseError) as e:
            raise ProjectError(f"{path.name} is not a Bambu Studio project") from e
        self._meshes: dict[str, ET.Element] = {}

    # ------------------------------------------------------------------ saving

    def save(self, dest: Path | None = None) -> Path:
        dest = dest or self.path
        xml = b'<?xml version="1.0" encoding="UTF-8"?>\n'
        self.files[MODEL] = xml + ET.tostring(self.model, encoding="utf-8")
        self.files[SETTINGS] = xml + ET.tostring(self.settings, encoding="utf-8")
        self.files[CONFIG] = json.dumps(self.config, indent=4, ensure_ascii=False).encode("utf-8")
        for name, root in self._meshes.items():
            if name != MODEL:
                self.files[name] = xml + ET.tostring(root, encoding="utf-8")
        return self.files.write(dest)

    # ------------------------------------------------------------------ looking things up

    @property
    def objects(self) -> list[Object]:
        items: dict[str, list[ET.Element]] = {}
        for item in self.model.iter(_q("item")):
            items.setdefault(item.get("objectid", ""), []).append(item)
        return [
            Object(i, o.get("id", ""), o, items.get(o.get("id", ""), []))
            for i, o in enumerate(self.settings.findall("object"), start=1)
        ]

    def object(self, number: int) -> Object:
        objs = self.objects
        if not 1 <= number <= len(objs):
            raise ProjectError(f"Object {number} doesn't exist; the project has {len(objs)} object(s)")
        return objs[number - 1]

    @property
    def plates(self) -> list[ET.Element]:
        return self.settings.findall("plate")

    def plate(self, number: int) -> ET.Element:
        if not 1 <= number <= len(self.plates):
            raise ProjectError(f"Plate {number} doesn't exist; the project has {len(self.plates)} plate(s)")
        return self.plates[number - 1]

    def plate_of(self, obj: Object) -> int | None:
        for i, plate in enumerate(self.plates, start=1):
            if any(meta(inst, "object_id") == obj.id for inst in plate.findall("model_instance")):
                return i
        return None

    @property
    def n_filaments(self) -> int:
        return len(self.config.get("filament_settings_id") or []) or 1

    @property
    def bed(self) -> tuple[float, float]:
        pts = [tuple(float(c) for c in p.split("x")) for p in self.config.get("printable_area", [])]
        if not pts:
            return 180.0, 180.0
        return max(p[0] for p in pts), max(p[1] for p in pts)

    def plate_origin(self, number: int, count: int | None = None) -> tuple[float, float]:
        count = count or max(1, len(self.plates))
        cols = math.isqrt(count - 1) + 1  # = ceil(sqrt(count))
        row, col = divmod(number - 1, cols)
        w, d = self.bed
        return col * w * (1 + PLATE_GAP), -row * d * (1 + PLATE_GAP)

    def _model_object(self, object_id: str) -> ET.Element:
        for o in self.model.iter(_q("object")):
            if o.get("id") == object_id:
                return o
        raise ProjectError(f"Object id {object_id} has no geometry")

    def _mesh_file(self, name: str) -> ET.Element:
        if name == MODEL:
            return self.model
        if name not in self._meshes:
            self._meshes[name] = ET.fromstring(self.files[name])
        return self._meshes[name]

    def _parts(self, obj: Object) -> list[tuple[str, str, Affine, ET.Element]]:
        """(part id, mesh file, transform into the object, <mesh>) for each part of an object."""
        holder = self._model_object(obj.id)
        direct = holder.find(_q("mesh"))
        if direct is not None:
            return [(obj.id, MODEL, IDENTITY, direct)]
        found = []
        for comp in holder.iter(_q("component")):
            file = (comp.get(f"{{{PROD}}}path") or f"/{MODEL}").lstrip("/")
            pid = comp.get("objectid", "")
            for o in self._mesh_file(file).iter(_q("object")):
                m = o.find(_q("mesh"))
                if o.get("id") == pid and m is not None:
                    found.append((pid, file, _parse_affine(comp.get("transform")), m))
        return found

    def _subtype(self, obj: Object, part_id: str) -> str:
        for part in obj.settings.findall("part"):
            if part.get("id") == part_id:
                return part.get("subtype", "normal_part")
        return "normal_part"

    @staticmethod
    def _vertices(m: ET.Element) -> list[mesh.Vec]:
        return [(float(v.get("x", 0)), float(v.get("y", 0)), float(v.get("z", 0))) for v in m.iter(_q("vertex"))]

    def bounds(self, obj: Object, item: ET.Element | None = None) -> tuple[mesh.Vec, mesh.Vec]:
        """Bounding box of the printed parts, in bed coordinates."""
        item = item if item is not None else (obj.items[0] if obj.items else None)
        world = _parse_affine(item.get("transform")) if item is not None else IDENTITY
        lo, hi = [math.inf] * 3, [-math.inf] * 3
        for pid, _, t, m in self._parts(obj):
            if self._subtype(obj, pid) != "normal_part":
                continue
            full = _compose(t, world)
            for v in self._vertices(m):
                p = _apply(full, v)
                for a in range(3):
                    lo[a], hi[a] = min(lo[a], p[a]), max(hi[a], p[a])
        if lo[0] == math.inf:
            raise ProjectError(f"Object {obj.number} ({obj.name}) has no printable part")
        return (lo[0], lo[1], lo[2]), (hi[0], hi[1], hi[2])

    def describe(self) -> dict:
        ranges, events = self._ranges_root(), self._events_root()
        out_objects = []
        for o in self.objects:
            row: dict = {"number": o.number, "name": o.name, "plate": self.plate_of(o)}
            if o.items:
                (x0, y0, z0), (x1, y1, z1) = self.bounds(o)
                ox, oy = self.plate_origin(row["plate"] or 1)
                row["size_mm"] = [round(x1 - x0, 2), round(y1 - y0, 2), round(z1 - z0, 2)]
                row["center_mm"] = [round((x0 + x1) / 2 - ox, 2), round((y0 + y1) / 2 - oy, 2)]
                row["printable"] = o.items[0].get("printable", "1") != "0"
            if len(o.items) > 1:
                row["instances"] = len(o.items)
            row["filament"] = int(meta(o.settings, "extruder") or 1)
            row["settings"] = self._overrides(o.settings)
            row["parts"] = [
                {
                    "number": i,
                    "name": meta(p, "name"),
                    "type": next((k for k, v in PART_TYPES.items() if v == p.get("subtype")), p.get("subtype")),
                    "filament": int(meta(p, "extruder") or 0) or None,
                    "settings": self._overrides(p),
                }
                for i, p in enumerate(o.settings.findall("part"), start=1)
            ]
            row["height_ranges"] = [
                {
                    "from": float(r.get("min_z", 0)),
                    "to": float(r.get("max_z", 0)),
                    "settings": {
                        x.get("opt_key"): x.text for x in r.findall("option") if x.get("opt_key") != "extruder"
                    },
                }
                for el in ranges.findall("object")
                if el.get("id") == str(o.number)
                for r in el.findall("range")
            ]
            row["painted"] = sorted(
                {
                    attr.removeprefix("paint_")
                    for _, _, _, m in self._parts(o)
                    for t in m.iter(_q("triangle"))
                    for attr in t.attrib
                    if attr.startswith("paint_")
                }
            )
            out_objects.append(row)
        kinds = {"0": "color change", "1": "pause", "2": "filament", "4": "gcode"}
        layer_events = [
            {
                "plate": int(p.find("plate_info").get("id")),  # type: ignore[union-attr, arg-type]
                "z": float(e.get("top_z", 0)),
                "type": kinds.get(e.get("type", ""), e.get("type")),
                **({"filament": int(e.get("extruder", 1))} if e.get("type") == "2" else {}),
                **({"gcode": e.get("extra")} if e.get("type") == "4" else {}),
            }
            for p in events.findall("plate")
            for e in p.findall("layer")
        ]
        cfg = self.config
        colours = cfg.get("filament_colour") or []
        return {
            "project": str(self.path),
            "printer": cfg.get("printer_settings_id"),
            "process": cfg.get("print_settings_id"),
            "bed_type": cfg.get("curr_bed_type"),
            "filaments": [
                {"number": i, "preset": n, "color": colours[i - 1] if i <= len(colours) else None}
                for i, n in enumerate(cfg.get("filament_settings_id") or [], start=1)
            ],
            "plates": [
                {
                    "number": i,
                    "name": meta(p, "plater_name") or None,
                    **{k: meta(p, v) for k, v in _PLATE_KEYS.items() if k not in ("name", "locked") and meta(p, v)},
                    "objects": sum(1 for o in out_objects if o["plate"] == i),
                }
                for i, p in enumerate(self.plates, start=1)
            ],
            "objects": out_objects,
            "layer_events": layer_events,
            "needs_repair": stale_printer_gcode(cfg),
        }

    @staticmethod
    def _overrides(el: ET.Element) -> dict[str, str]:
        return {
            m.get("key", ""): m.get("value", "")
            for m in el.findall("metadata")
            if m.get("key") and m.get("key") not in _IDENTITY and not (m.get("key") or "").startswith("source_")
        }

    # ------------------------------------------------------------------ settings

    def repair(self) -> list[str]:
        """Put the printer's own G-code back into projects written by bambu-cli 0.2.0 and older, and
        settings that only a printer or filament can have off their objects. Returns what was fixed."""
        keys = stale_printer_gcode(self.config)
        if keys:
            right = profiles.resolve("machine", self.config["printer_settings_id"])
            self.config.update({k: right[k] for k in keys})
        if self.malformed:
            for el in self.settings.iter():
                if el.tag in ("object", "part"):
                    set_meta(el, "compatible_printers", None)
            keys = [*keys, "object settings"]
        return keys

    def set_settings(self, values: dict[str, str]) -> list[str]:
        for key in values:
            if key not in self.config and key not in PROJECT_KEYS:
                raise ProjectError(f"Unknown setting {key!r}. Use `bambu settings` to look up keys.")
        for key, value in values.items():
            current = self.config.get(key)
            if current is None and key in ("wipe_tower_x", "wipe_tower_y"):
                current = [""] * max(1, len(self.plates))
            self.config[key] = coerce(key, current, value)
            self._mark_changed(key)
        return sorted(values)

    def _mark_changed(self, key: str) -> None:
        """Bambu Studio resets settings to the preset's values when opening a project, except those
        named in `different_settings_to_system` ([process, filament 1…n, printer])."""
        slots = self.config.get("different_settings_to_system")
        if not isinstance(slots, list) or len(slots) < 3:
            return
        ids = self.config.get("filament_settings_id") or []
        owners = [("process", 0, self.config.get("print_settings_id"))]
        owners += [("filament", i + 1, n) for i, n in enumerate(ids)]
        owners += [("machine", len(slots) - 1, self.config.get("printer_settings_id"))]
        for kind, slot, name in owners:
            if not isinstance(name, str) or name not in profiles.index()[kind] or slot >= len(slots):
                continue
            listed = [k for k in str(slots[slot]).split(";") if k]
            # An empty list means "take the project's values as they are", so leave it empty.
            if listed and key not in listed and key in profiles.all_settings(kind, name):
                slots[slot] = ";".join([*listed, key])

    def set_colours(self, colours: list[str]) -> None:
        current = list(self.config.get("filament_colour") or [])
        if len(colours) > self.n_filaments:
            raise ProjectError(f"{len(colours)} colours given but the project has {self.n_filaments} filament(s)")
        current += ["#00AE42"] * (self.n_filaments - len(current))
        for i, c in enumerate(colours):
            if c:
                current[i] = colour(c)
        self.config["filament_colour"] = current

    def set_plate(self, number: int, options: dict[str, str]) -> None:
        plate = self.plate(number)
        for key, value in options.items():
            if key not in _PLATE_KEYS:
                raise ProjectError(f"Plate {number}: {key!r} isn't a plate option ({', '.join(_PLATE_KEYS)})")
            if key == "bed_type":
                value = PLATE_TYPES.get(value, value)
                if value not in PLATE_TYPES.values():
                    raise ProjectError(f"bed_type must be one of {', '.join(PLATE_TYPES)}")
            if key == "print_sequence":
                value = {"object": "by object", "layer": "by layer"}.get(value, value)
                if value not in ("by object", "by layer"):
                    raise ProjectError("print_sequence must be 'by layer' or 'by object'")
            if key in ("spiral_mode", "locked"):
                on = value.lower() in ("1", "true", "yes", "on")
                value = str(on).lower() if key == "locked" else str(int(on))
            set_meta(plate, _PLATE_KEYS[key], value)

    def check_print_setting(self, key: str, where: str) -> None:
        process = self.config.get("print_settings_id")
        known = profiles.index()["process"].get(process) if isinstance(process, str) else None
        keys = profiles.all_settings("process", known.name) if known else self.config
        if key not in keys:
            raise ProjectError(f"{where}: {key!r} is not a print (process) setting")

    # ------------------------------------------------------------------ objects

    def set_object(self, number: int, options: dict[str, str]) -> None:
        """filament, name, printable, x/y (centre on its plate), rotate_x/y/z, scale, mirror, plate,
        or any print setting (empty value = back to the global setting)."""
        obj = self.object(number)
        where = f"Object {number}"
        for key in options:
            if key not in OBJECT_OPTIONS:
                self.check_print_setting(key, where)
        opts = dict(options)
        if "filament" in opts:
            slot = whole(opts.pop("filament"), f"{where}: filament")
            if not 1 <= slot <= self.n_filaments:
                raise ProjectError(f"{where}: filament {slot} isn't loaded (the project has {self.n_filaments})")
            set_meta(obj.settings, "extruder", str(slot))
            for part in obj.settings.findall("part"):
                if part.get("subtype", "normal_part") == "normal_part":
                    set_meta(part, "extruder", str(slot))
        if "name" in opts:
            set_meta(obj.settings, "name", opts.pop("name"))
        if "printable" in opts:
            on = opts.pop("printable").lower() in ("1", "true", "yes", "on")
            for item in obj.items:
                item.set("printable", str(int(on)))
        geometry = {k: opts.pop(k) for k in list(opts) if k in OBJECT_OPTIONS}
        if geometry:
            self._transform(obj, geometry, where)
        for key, value in opts.items():
            set_meta(obj.settings, key, value if value != "" else None)

    def _transform(self, obj: Object, o: dict[str, str], where: str) -> None:
        if not obj.items:
            raise ProjectError(f"{where} isn't on a plate")
        if "plate" in o:
            self._to_plate(obj, whole(o["plate"], f"{where}: plate"))
        turn = _affine_for(o, where)
        ox, oy = self.plate_origin(self.plate_of(obj) or 1)
        for item in obj.items:
            old = _parse_affine(item.get("transform"))
            (x0, y0, _), (x1, y1, _) = self.bounds(obj, item)
            cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
            new = _compose(old, turn) if turn != IDENTITY else old
            item.set("transform", _affine_text(new))
            (x0, y0, z0), (x1, y1, _) = self.bounds(obj, item)
            if item is obj.items[0]:
                cx = ox + number(o["x"], f"{where}: x") if "x" in o else cx
                cy = oy + number(o["y"], f"{where}: y") if "y" in o else cy
            drop = -z0 if turn != IDENTITY else 0.0  # keep turned/scaled objects on the bed
            shift = (cx - (x0 + x1) / 2, cy - (y0 + y1) / 2, drop)
            item.set("transform", _affine_text(_compose(new, (1, 0, 0, 0, 1, 0, 0, 0, 1, *shift))))

    def _relayout(self, count: int) -> None:
        """Adding a plate can change the plate grid; move every object along with its plate."""
        old = len(self.plates)
        for obj in self.objects:
            n = self.plate_of(obj)
            if n is None:
                continue
            self._shift(obj, self.plate_origin(n, old), self.plate_origin(n, count))

    @staticmethod
    def _shift(obj: Object, before: tuple[float, float], after: tuple[float, float]) -> None:
        move: Affine = (1, 0, 0, 0, 1, 0, 0, 0, 1, after[0] - before[0], after[1] - before[1], 0)
        for item in obj.items:
            item.set("transform", _affine_text(_compose(_parse_affine(item.get("transform")), move)))

    def add_plate(self) -> int:
        count = len(self.plates) + 1
        self._relayout(count)
        plate = ET.Element("plate")
        for key, value in (("plater_id", str(count)), ("plater_name", ""), ("locked", "false")):
            set_meta(plate, key, value)
        self.settings.insert(list(self.settings).index(self.plates[-1]) + 1, plate)
        for key in ("wipe_tower_x", "wipe_tower_y"):  # one entry per plate
            vals = self.config.get(key)
            if isinstance(vals, list) and vals and len(vals) < count:
                self.config[key] = vals + [vals[-1]] * (count - len(vals))
        return count

    def empty_plates(self) -> list[int]:
        used = {self.plate_of(o) for o in self.objects}
        return [n for n in range(1, len(self.plates) + 1) if n not in used]

    def delete_plates(self, numbers: list[int]) -> dict[int, int]:
        """Remove empty plates; the others move up. Returns {old number: new number} of the plates kept."""
        gone = set(numbers)
        for n in gone:
            self.plate(n)
        if busy := sorted(gone - set(self.empty_plates())):
            raise ProjectError(f"Plate {busy[0]} still has objects; move or delete them first")
        old = len(self.plates)
        if len(gone) == old:
            raise ProjectError("A project needs at least one plate")
        kept = {n: i for i, n in enumerate((n for n in range(1, old + 1) if n not in gone), start=1)}
        for obj in self.objects:
            at = self.plate_of(obj)
            if at is not None:
                self._shift(obj, self.plate_origin(at, old), self.plate_origin(kept[at], len(kept)))
        for n, plate in enumerate(self.plates, start=1):
            if n in gone:
                self.settings.remove(plate)
                continue
            set_meta(plate, "plater_id", str(kept[n]))
            if kept[n] != n:  # its pictures are stored under the old number; they're drawn again when needed
                for m in list(plate.findall("metadata")):
                    if (m.get("key") or "").endswith("_file"):
                        plate.remove(m)
        for name in list(self.files):
            pic = re.fullmatch(r"Metadata/(?:plate|plate_no_light|top|pick)_(\d+)(?:_small)?\.(?:png|json)", name)
            if pic and kept.get(int(pic.group(1))) != int(pic.group(1)):
                del self.files[name]
        for key in ("wipe_tower_x", "wipe_tower_y"):  # one entry per plate
            vals = self.config.get(key)
            if isinstance(vals, list) and len(vals) >= old:
                self.config[key] = [v for i, v in enumerate(vals, start=1) if i not in gone]
        root = self._events_root()
        for p in root.findall("plate"):
            info = p.find("plate_info")
            n = int(info.get("id", 0)) if info is not None else 0
            if n in kept and info is not None:
                info.set("id", str(kept[n]))
            else:
                root.remove(p)
        self._save_events(root)
        return kept

    def _to_plate(self, obj: Object, target: int) -> None:
        if target == len(self.plates) + 1:
            self.add_plate()
        self.plate(target)
        now = self.plate_of(obj)
        if now == target:
            return
        (ax, ay), (bx, by) = self.plate_origin(now or 1), self.plate_origin(target)
        moved = []
        for plate in self.plates:
            for inst in plate.findall("model_instance"):
                if meta(inst, "object_id") == obj.id:
                    plate.remove(inst)
                    moved.append(inst)
        self.plate(target).extend(moved)
        for item in obj.items:
            t = _parse_affine(item.get("transform"))
            item.set("transform", _affine_text(_compose(t, (1, 0, 0, 0, 1, 0, 0, 0, 1, bx - ax, by - ay, 0))))

    def _next_id(self) -> int:
        ids = [int(o.get("id", 0)) for o in self.settings.iter("object")]
        ids += [int(p.get("id", 0)) for p in self.settings.iter("part")]
        ids += [int(o.get("id", 0)) for o in self.model.iter(_q("object"))]
        return max(ids, default=0) + 1

    def clone(self, number: int, copies: int = 1) -> list[int]:
        """Add copies of an object, offset sideways (arrange afterwards with `bambu project --arrange`)."""
        src = self.object(number)
        if not src.items:
            raise ProjectError(f"Object {number} isn't on a plate")
        holder = self._model_object(src.id)
        if holder.find(_q("mesh")) is not None:
            raise ProjectError("Open this project in Bambu Studio and save it once before cloning")
        resources, build = self.model.find(_q("resources")), self.model.find(_q("build"))
        assert resources is not None and build is not None
        plate = self.plate(self.plate_of(src) or 1)
        width = self.bounds(src)[1][0] - self.bounds(src)[0][0]
        identify = max((int(m.get("value", 0)) for m in self.settings.iter("metadata")
                        if m.get("key") == "identify_id"), default=0)  # fmt: skip
        for n in range(1, copies + 1):
            new_id = self._next_id()
            twin = copy.deepcopy(holder)
            files: dict[str, tuple[str, ET.Element]] = {}
            twin.set("id", str(new_id))
            twin.set(f"{{{PROD}}}UUID", str(uuid.uuid4()))
            settings = copy.deepcopy(src.settings)
            settings.set("id", str(new_id))
            next_part = new_id + 1
            for comp in twin.iter(_q("component")):
                file = (comp.get(f"{{{PROD}}}path") or "").lstrip("/")
                if file not in files:
                    files[file] = (f"3D/Objects/object_{new_id}_{len(files)}.model", ET.fromstring(
                        ET.tostring(self._mesh_file(file))))  # fmt: skip
                old = comp.get("objectid")
                for o in files[file][1].iter(_q("object")):
                    if o.get("id") == old:
                        o.set("id", str(next_part))
                        o.set(f"{{{PROD}}}UUID", str(uuid.uuid4()))
                        break
                for part in settings.findall("part"):
                    if part.get("id") == old:
                        part.set("id", str(next_part))
                        if part.get("uuid"):
                            part.set("uuid", str(uuid.uuid4()))
                        break
                comp.set("objectid", str(next_part))
                comp.set(f"{{{PROD}}}path", "/" + files[file][0])
                comp.set(f"{{{PROD}}}UUID", str(uuid.uuid4()))
                next_part += 1
            for name, root in files.values():
                self._meshes[name] = root
                self.files[name] = b""
                self._add_rel(name)
            resources.append(twin)
            item = copy.deepcopy(src.items[0])
            item.set("objectid", str(new_id))
            item.set(f"{{{PROD}}}UUID", str(uuid.uuid4()))
            shift = (1, 0, 0, 0, 1, 0, 0, 0, 1, n * (width + 5), 0, 0)
            item.set("transform", _affine_text(_compose(_parse_affine(item.get("transform")), shift)))
            build.append(item)
            self.settings.insert(len(self.settings.findall("object")), settings)
            inst = ET.SubElement(plate, "model_instance")
            for field, ident in (("object_id", new_id), ("instance_id", 0), ("identify_id", identify + n)):
                set_meta(inst, field, str(ident))
            self._copy_numbered(number, len(self.settings.findall("object")))
        total = len(self.settings.findall("object"))
        return list(range(total - copies + 1, total + 1))

    def _add_rel(self, name: str) -> None:
        rels = self.files.get(MODEL_RELS, b"").decode() or (
            '<?xml version="1.0" encoding="UTF-8"?>\n<Relationships '
            'xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n</Relationships>'
        )
        entry = (
            f' <Relationship Target="/{name}" Id="rel-{uuid.uuid4().hex[:12]}" '
            'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>\n'
        )
        self.files[MODEL_RELS] = rels.replace("</Relationships>", entry + "</Relationships>").encode()

    def _copy_numbered(self, src: int, dest: int) -> None:
        """Height ranges and layer heights refer to objects by position; give a clone its own."""
        root = self._ranges_root()
        for el in root.findall("object"):
            if el.get("id") == str(src):
                twin = copy.deepcopy(el)
                twin.set("id", str(dest))
                root.append(twin)
                break
        self._save_ranges(root)
        heights = self._heights()
        if src in heights:
            self._save_heights({**heights, dest: heights[src]})

    def delete(self, numbers: list[int]) -> None:
        doomed = [self.object(n) for n in sorted(set(numbers))]
        if len(doomed) == len(self.objects):
            raise ProjectError("That would delete every object in the project")
        ids = {o.id for o in doomed}
        resources, build = self.model.find(_q("resources")), self.model.find(_q("build"))
        assert resources is not None and build is not None
        for o in list(resources):
            if o.get("id") in ids:
                resources.remove(o)
        for item in list(build):
            if item.get("objectid") in ids:
                build.remove(item)
        for obj in doomed:
            self.settings.remove(obj.settings)
        for plate in self.plates:
            for inst in plate.findall("model_instance"):
                if meta(inst, "object_id") in ids:
                    plate.remove(inst)
        for assemble in self.settings.findall("assemble"):
            for item in list(assemble):
                if item.get("object_id") in ids:
                    assemble.remove(item)
        self.files.pop(CUT_INFO, None)  # refers to objects by position; only used to re-join cut parts
        gone = {o.number for o in doomed}

        def renumber(n: int) -> int | None:
            return None if n in gone else n - sum(1 for g in gone if g < n)

        root = self._ranges_root()
        for el in root.findall("object"):
            new = renumber(int(el.get("id", 0)))
            if new is None:
                root.remove(el)
            else:
                el.set("id", str(new))
        self._save_ranges(root)
        heights = {renumber(n): v for n, v in self._heights().items()}
        self._save_heights({n: v for n, v in heights.items() if n is not None})

    # ------------------------------------------------------------------ parts, ranges, layer events

    def add_part(
        self,
        number: int,
        tris: list[mesh.Tri],
        kind: str,
        *,
        name: str,
        settings: dict[str, str] | None = None,
        at: mesh.Vec | None = None,
        filament: int | None = None,
    ) -> int:
        """Add a mesh to an object as a part, modifier, negative part, support blocker or enforcer.

        `at` is where the mesh's centre goes, in mm from the object's left-front-bottom corner
        as it stands on the bed (default: the object's centre).
        """
        obj = self.object(number)
        if kind not in PART_TYPES:
            raise ProjectError(f"Part type must be one of {', '.join(PART_TYPES)}")
        settings = settings or {}
        if settings and kind not in ("modifier", "part"):
            raise ProjectError(f"A {kind} can't carry print settings; use --type modifier")
        for key in settings:
            self.check_print_setting(key, f"Object {number}")
        if filament is not None and not 1 <= filament <= self.n_filaments:
            raise ProjectError(f"Filament {filament} isn't loaded (the project has {self.n_filaments})")
        holder = self._model_object(obj.id)
        components = holder.find(_q("components"))
        if components is None:
            raise ProjectError("Open this project in Bambu Studio and save it once before adding parts")
        (x0, y0, z0), (x1, y1, z1) = self.bounds(obj)
        size = (x1 - x0, y1 - y0, z1 - z0)
        at = at or (size[0] / 2, size[1] / 2, size[2] / 2)
        lo, hi = mesh.bbox(tris)
        mid = tuple((a + b) / 2 for a, b in zip(lo, hi, strict=True))
        world = _parse_affine(obj.items[0].get("transform")) if obj.items else IDENTITY
        place: Affine = (1, 0, 0, 0, 1, 0, 0, 0, 1, x0 + at[0], y0 + at[1], z0 + at[2])
        transform = _compose(place, _invert(world))  # mesh is stored around its own centre

        part_id = self._next_id()
        file = f"3D/Objects/part_{part_id}.model"
        root = ET.Element(_q("model"), {"unit": "millimeter"})
        res = ET.SubElement(root, _q("resources"))
        o = ET.SubElement(res, _q("object"), {"id": str(part_id), "type": "model",
                                              f"{{{PROD}}}UUID": str(uuid.uuid4())})  # fmt: skip
        _write_mesh(ET.SubElement(o, _q("mesh")), tris, mid)
        root.append(ET.Element(_q("build")))
        self._meshes[file] = root
        self.files[file] = b""
        self._add_rel(file)
        ET.SubElement(components, _q("component"), {
            f"{{{PROD}}}path": f"/{file}", "objectid": str(part_id), f"{{{PROD}}}UUID": str(uuid.uuid4()),
            "transform": _affine_text(transform)})  # fmt: skip
        part = ET.Element("part", id=str(part_id), subtype=PART_TYPES[kind])
        t = transform
        matrix = (t[0], t[3], t[6], t[9], t[1], t[4], t[7], t[10], t[2], t[5], t[8], t[11], 0, 0, 0, 1)
        set_meta(part, "name", name)
        set_meta(part, "matrix", " ".join(_fmt(v) for v in matrix))
        if filament is None and kind == "part":
            filament = int(meta(obj.settings, "extruder") or 1)
        if filament is not None:
            set_meta(part, "extruder", str(filament))
        for key, value in settings.items():
            set_meta(part, key, value)
        ET.SubElement(part, "mesh_stat", face_count=str(len(tris)), edges_fixed="0", degenerate_facets="0",
                      facets_removed="0", facets_reversed="0", backwards_edges="0")  # fmt: skip
        parts = obj.settings.findall("part")
        obj.settings.insert(list(obj.settings).index(parts[-1]) + 1 if parts else len(obj.settings), part)
        return len(parts) + 1

    def remove_part(self, number: int, part_number: int) -> None:
        obj = self.object(number)
        parts = obj.settings.findall("part")
        if not 1 <= part_number <= len(parts):
            raise ProjectError(f"Object {number} has {len(parts)} part(s)")
        part = parts[part_number - 1]
        left = [p for p in parts if p is not part and p.get("subtype", "normal_part") == "normal_part"]
        if not left:
            raise ProjectError("That's the object's only printed part; delete the object instead")
        components = self._model_object(obj.id).find(_q("components"))
        if components is not None:
            for comp in list(components):
                if comp.get("objectid") == part.get("id"):
                    components.remove(comp)
        obj.settings.remove(part)

    def _ranges_root(self) -> ET.Element:
        return ET.fromstring(self.files[RANGES]) if self.files.get(RANGES) else ET.Element("objects")

    def _save_ranges(self, root: ET.Element) -> None:
        if root.find("object") is None:
            self.files.pop(RANGES, None)
        else:
            self.files[RANGES] = b'<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root, encoding="utf-8")

    def add_height_range(self, number: int, low: float, high: float, settings: dict[str, str]) -> None:
        """Different settings between two heights (mm above the bed) of one object."""
        self.object(number)
        if not 0 <= low < high:
            raise ProjectError(f"Height range {low}–{high} mm is empty")
        filament = whole(settings.get("filament", "0"), "filament")
        if not 0 <= filament <= self.n_filaments:
            raise ProjectError(f"Filament {filament} isn't loaded (the project has {self.n_filaments})")
        options = {k: v for k, v in settings.items() if k != "filament"}
        for key in options:
            self.check_print_setting(key, f"Object {number}")
        # The engine crashes on ranges without these two, so always write them (as the app does).
        obj_height = meta(self.object(number).settings, "layer_height")
        full = {"extruder": str(filament), "layer_height": obj_height or str(self.config["layer_height"]), **options}
        root = self._ranges_root()
        el = next((o for o in root.findall("object") if o.get("id") == str(number)), None)
        if el is None:
            el = ET.SubElement(root, "object", id=str(number))
        for r in el.findall("range"):
            a, b = float(r.get("min_z", 0)), float(r.get("max_z", 0))
            if (a, b) == (low, high):
                el.remove(r)
            elif a < high - 1e-6 and low < b - 1e-6:
                raise ProjectError(f"Height range {low}–{high} overlaps the existing {a}–{b} mm range")
        new = ET.Element("range", min_z=_fmt(low), max_z=_fmt(high))
        for key, value in full.items():
            ET.SubElement(new, "option", opt_key=key).text = value
        ordered = sorted([*el.findall("range"), new], key=lambda r: float(r.get("min_z", 0)))
        el[:] = ordered
        root[:] = sorted(root, key=lambda o: int(o.get("id", 0)))
        self._save_ranges(root)

    def clear_height_ranges(self, number: int) -> None:
        self.object(number)
        root = self._ranges_root()
        for el in root.findall("object"):
            if el.get("id") == str(number):
                root.remove(el)
        self._save_ranges(root)

    def _heights(self) -> dict[int, str]:
        found = {}
        for line in self.files.get(HEIGHTS, b"").decode().splitlines():
            m = re.match(r"object_id=(\d+)\|(.+)", line.strip())
            if m:
                found[int(m.group(1))] = m.group(2)
        return found

    def _save_heights(self, rows: dict[int, str]) -> None:
        if rows:
            self.files[HEIGHTS] = "".join(f"object_id={n}|{v}\n" for n, v in sorted(rows.items())).encode()
        else:
            self.files.pop(HEIGHTS, None)

    def set_layer_heights(self, number: int, bands: list[tuple[float, float, float]]) -> None:
        """Variable layer height: (from, to, layer height) bands; the rest keeps the normal height."""
        obj = self.object(number)
        rows = self._heights()
        rows.pop(number, None)
        if bands:
            (_, _, z0), (_, _, z1) = self.bounds(obj)
            top = z1 - z0
            normal = float(meta(obj.settings, "layer_height") or self.config["layer_height"])
            limits = [float((self.config.get(k) or [d])[0]) for k, d in
                      (("min_layer_height", 0.04), ("max_layer_height", 0.32))]  # fmt: skip
            # The engine drops the whole profile unless it starts with the first layer's height.
            first = float(self.config["initial_layer_print_height"])
            points = [0.0, first, first, first]
            z = first
            for low, high, height in sorted(bands):
                if not 0 <= low < high:
                    raise ProjectError(f"Layer height band {low}–{high} mm is empty")
                low = max(low, first) if z == first else low
                if high <= first:
                    continue
                if low < z - 1e-6:
                    raise ProjectError(f"Layer height bands overlap at {low} mm")
                if not limits[0] <= height <= limits[1]:
                    raise ProjectError(f"Layer height {height} mm is outside this nozzle's {limits[0]}–{limits[1]} mm")
                if low >= top:
                    raise ProjectError(f"Object {number} is only {top:.2f} mm tall")
                if low > z:
                    points += [z, normal, low, normal]
                z = min(high, top)
                points += [low, height, z, height]
            if z < top:
                points += [z, normal, top, normal]
            rows[number] = ";".join(f"{p:.6f}" for p in points)
        self._save_heights(rows)

    def _events_root(self) -> ET.Element:
        data = self.files.get(LAYER_GCODE)
        return ET.fromstring(data) if data else ET.Element("custom_gcodes_per_layer")

    def add_layer_event(self, plate: int, z: float, kind: str, value: str = "") -> None:
        """At height z of a plate: 'pause', 'filament' (value = filament number) or 'gcode' (value = lines)."""
        self.plate(plate)
        if z <= 0:
            raise ProjectError("The height must be above 0 mm")
        root = self._events_root()
        el = next((p for p in root.findall("plate") if (p.find("plate_info") is not None
                   and p.find("plate_info").get("id") == str(plate))), None)  # type: ignore[union-attr]  # fmt: skip
        if el is None:
            el = ET.SubElement(root, "plate")
            ET.SubElement(el, "plate_info", id=str(plate))
        filament, extra, colour_ = 1, "", ""
        if kind == "pause":
            code, gcode = 1, str(self.config.get("machine_pause_gcode") or "M400 U1")
        elif kind == "gcode":
            code, extra = 4, value.replace("\\n", "\n")
            gcode = extra
        elif kind == "filament":
            filament = whole(value, "filament")
            if not 1 <= filament <= self.n_filaments:
                raise ProjectError(f"Filament {filament} isn't loaded (the project has {self.n_filaments})")
            code, gcode = 2, "tool_change"
            colour_ = (self.config.get("filament_colour") or [""] * filament)[filament - 1]
        else:
            raise ProjectError(f"Unknown layer event {kind!r}")
        layer = ET.Element("layer", top_z=_fmt(z), type=str(code), extruder=str(filament), color=colour_,
                           extra=extra, gcode=gcode)  # fmt: skip
        layers = [e for e in el.findall("layer") if (float(e.get("top_z", 0)), e.get("type")) != (z, str(code))]
        for old in [*el.findall("layer"), *el.findall("mode")]:
            el.remove(old)
        el.extend(sorted([*layers, layer], key=lambda e: float(e.get("top_z", 0))))
        used = {meta(o.settings, "extruder") or "1" for o in self.objects if self.plate_of(o) == plate}
        mode = "SingleExtruder" if self.n_filaments == 1 else "MultiAsSingle" if len(used) == 1 else "MultiExtruder"
        ET.SubElement(el, "mode", value=mode)
        self.files[LAYER_GCODE] = b'<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root, encoding="utf-8")

    def clear_layer_events(self, plate: int) -> None:
        self.plate(plate)
        root = self._events_root()
        for p in root.findall("plate"):
            info = p.find("plate_info")
            if info is not None and info.get("id") == str(plate):
                root.remove(p)
        self._save_events(root)

    def _save_events(self, root: ET.Element) -> None:
        if root.find("plate") is None:
            self.files.pop(LAYER_GCODE, None)
        else:
            self.files[LAYER_GCODE] = b'<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root, encoding="utf-8")

    # ------------------------------------------------------------------ painting

    def paint(
        self,
        number: int,
        what: str,
        *,
        filament: int = 0,
        facing: str | None = None,
        angle: float = 45,
        box: tuple[mesh.Vec, mesh.Vec] | None = None,
        clear: bool = False,
    ) -> int:
        """Paint supports, seams, fuzzy skin or a filament colour onto surfaces of an object.

        `facing` picks surfaces within `angle`° of a direction (up, down, left, right, front, back, side).
        `box` is (low, high) in mm from the object's left-front-bottom corner; triangles that cross its
        faces are split, so the painted edge is exact. Returns the number of triangles painted.
        """
        if what not in PAINTS:
            raise ProjectError(f"Can paint {', '.join(PAINTS)}; got {what!r}")
        attr, state = PAINTS[what]
        if what == "color" and not clear:
            state = filament
            if not 1 <= filament <= self.n_filaments:
                raise ProjectError(f"Filament {filament} isn't loaded (the project has {self.n_filaments})")
        directions = {"up": (0, 0, 1), "down": (0, 0, -1), "left": (-1, 0, 0), "right": (1, 0, 0),
                      "front": (0, -1, 0), "back": (0, 1, 0)}  # fmt: skip
        if facing and facing not in directions and facing != "side":
            raise ProjectError(f"--facing must be one of {', '.join(directions)}, side")
        obj = self.object(number)
        if not obj.items:
            raise ProjectError(f"Object {number} isn't on a plate")
        world = _parse_affine(obj.items[0].get("transform"))
        origin, top = self.bounds(obj)
        limit = math.cos(math.radians(angle))
        count = 0
        for pid, _, t, m in self._parts(obj):
            if self._subtype(obj, pid) != "normal_part":
                continue
            triangles = m.find(_q("triangles"))
            assert triangles is not None
            full = _compose(t, world)
            if clear:
                for tri in triangles:
                    count += tri.attrib.pop(attr, None) is not None
                continue
            if box:
                self._split_at(m, triangles, full, origin, top, box)
            pts = [_apply(full, v) for v in self._vertices(m)]
            flip = -1 if _det(full) < 0 else 1
            for tri in triangles:
                a, b, c = (pts[int(tri.get(k, 0))] for k in ("v1", "v2", "v3"))
                if facing:
                    n = _normal(a, b, c, flip)
                    if n is None:
                        continue
                    if facing == "side":
                        if abs(n[2]) > math.sin(math.radians(angle)):
                            continue
                    elif sum(p * q for p, q in zip(n, directions[facing], strict=True)) < limit - 1e-9:
                        continue
                if box:
                    mid = [(a[i] + b[i] + c[i]) / 3 - origin[i] for i in range(3)]
                    if not all(box[0][i] - 1e-6 <= mid[i] <= box[1][i] + 1e-6 for i in range(3)):
                        continue
                tri.set(attr, _paint_code(state))
                count += 1
        return count

    def _split_at(self, m, triangles, full: Affine, origin, top, box) -> None:
        """Split triangles where the selection box cuts through the surface."""
        vertices = m.find(_q("vertices"))
        local = self._vertices(m)
        pts = [_apply(full, v) for v in local]
        for axis in range(3):
            for level in (box[0][axis] + origin[axis], box[1][axis] + origin[axis]):
                if not origin[axis] + 1e-6 < level < top[axis] - 1e-6:
                    continue  # box face lies outside the object
                cache: dict[tuple[int, int], int] = {}

                def cut(i: int, j: int, axis=axis, level=level, cache=cache) -> int:
                    key = (min(i, j), max(i, j))
                    if key not in cache:
                        i, j = key
                        f = (level - pts[i][axis]) / (pts[j][axis] - pts[i][axis])
                        for store in (local, pts):
                            p, q = store[i], store[j]
                            store.append(tuple(p[k] + f * (q[k] - p[k]) for k in range(3)))
                        x, y, z = local[-1]
                        ET.SubElement(vertices, _q("vertex"), x=_fmt(x), y=_fmt(y), z=_fmt(z))
                        cache[key] = len(local) - 1
                    return cache[key]

                for tri in list(triangles):
                    paints = [v for k, v in tri.attrib.items() if k.startswith("paint_")]
                    if any(len(v) > 2 for v in paints):
                        continue  # hand-painted detail inside this triangle: keep it as it is
                    ids = [int(tri.get(k, 0)) for k in ("v1", "v2", "v3")]
                    side = [0 if abs(pts[i][axis] - level) < 1e-6 else (1 if pts[i][axis] > level else -1) for i in ids]
                    if not (1 in side and -1 in side):
                        continue
                    if 0 in side:  # through a corner: two triangles
                        k = side.index(0)
                        a, b, c = ids[k], ids[(k + 1) % 3], ids[(k + 2) % 3]
                        n = cut(b, c)
                        pieces = [(a, b, n), (a, n, c)]
                    else:  # one corner alone on its side: three triangles
                        k = next(i for i in range(3) if side.count(side[i]) == 1)
                        a, b, c = ids[k], ids[(k + 1) % 3], ids[(k + 2) % 3]
                        ab, ca = cut(a, b), cut(a, c)
                        pieces = [(a, ab, ca), (ab, b, c), (ab, c, ca)]
                    extra = {k: v for k, v in tri.attrib.items() if k.startswith("paint_")}
                    for key, v in zip(("v1", "v2", "v3"), pieces[0], strict=True):
                        tri.set(key, str(v))
                    for p in pieces[1:]:
                        ET.SubElement(triangles, _q("triangle"),
                                      {"v1": str(p[0]), "v2": str(p[1]), "v3": str(p[2]), **extra})  # fmt: skip


# Per-object options that aren't print settings.
OBJECT_OPTIONS = {"filament", "name", "printable", "x", "y", "plate", "rotate_x", "rotate_y", "rotate_z",
                  "scale", "scale_x", "scale_y", "scale_z", "mirror"}  # fmt: skip


def _affine_for(o: dict[str, str], where: str) -> Affine:
    t = IDENTITY
    for axis in (o.get("mirror") or "").lower():
        if axis not in "xyz":
            raise ProjectError(f"{where}: mirror must be x, y or z")
        t = _compose(t, tuple(-1 if i == "xyz".index(axis) * 4 else v for i, v in enumerate(IDENTITY)))
    whole_scale = number(o.get("scale", "1"), f"{where}: scale")
    s = [whole_scale * number(o.get(f"scale_{a}", "1"), f"{where}: scale_{a}") for a in "xyz"]
    if min(s) <= 0:
        raise ProjectError(f"{where}: scale must be above 0")
    t = _compose(t, (s[0], 0, 0, 0, s[1], 0, 0, 0, s[2], 0, 0, 0))
    for axis in "xyz":
        deg = number(o.get(f"rotate_{axis}", "0"), f"{where}: rotate_{axis}")
        if deg:
            c, n = math.cos(math.radians(deg)), math.sin(math.radians(deg))
            turn = {"x": (1, 0, 0, 0, c, n, 0, -n, c), "y": (c, 0, -n, 0, 1, 0, n, 0, c),
                    "z": (c, n, 0, -n, c, 0, 0, 0, 1)}[axis]  # fmt: skip
            t = _compose(t, (*turn, 0, 0, 0))
    return t


def _det(t: Affine) -> float:
    a, b, c, d, e, f, g, h, i = t[:9]
    return a * (e * i - f * h) - b * (d * i - f * g) + c * (d * h - e * g)


def _normal(a: mesh.Vec, b: mesh.Vec, c: mesh.Vec, flip: int = 1) -> mesh.Vec | None:
    u, v = [b[i] - a[i] for i in range(3)], [c[i] - a[i] for i in range(3)]
    n = (u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0])
    length = math.sqrt(sum(x * x for x in n)) * flip
    return None if abs(length) < 1e-12 else (n[0] / length, n[1] / length, n[2] / length)


def _paint_code(state: int) -> str:
    """How Bambu Studio stores a whole triangle in one state (TriangleSelector::serialize)."""
    if state <= 2:
        return {1: "4", 2: "8"}[state]
    if state > 16:
        raise ProjectError("Only filaments 1–16 can be painted")
    return f"{state - 3:X}C"


def _write_mesh(el: ET.Element, tris: list[mesh.Tri], center: tuple[float, ...]) -> None:
    index: dict[mesh.Vec, int] = {}
    faces = []
    for tri in tris:
        ids = []
        for v in tri:
            key = (round(v[0] - center[0], 6), round(v[1] - center[1], 6), round(v[2] - center[2], 6))
            ids.append(index.setdefault(key, len(index)))
        if len(set(ids)) == 3:
            faces.append(ids)
    vertices = ET.SubElement(el, _q("vertices"))
    for x, y, z in index:
        ET.SubElement(vertices, _q("vertex"), x=_fmt(x), y=_fmt(y), z=_fmt(z))
    triangles = ET.SubElement(el, _q("triangles"))
    for a, b, c in faces:
        ET.SubElement(triangles, _q("triangle"), v1=str(a), v2=str(b), v3=str(c))


def number(text: str, what: str) -> float:
    try:
        value = float(text)
    except (TypeError, ValueError):
        value = math.nan
    if not math.isfinite(value):
        raise ProjectError(f"{what} must be a number, got {text!r}")
    return value


def whole(text: str, what: str) -> int:
    try:
        return int(str(text))
    except ValueError:
        raise ProjectError(f"{what} must be a whole number, got {text!r}") from None


def colour(text: str) -> str:
    """Normalise '#rgb', 'rrggbb' or '#RRGGBB' to '#RRGGBB'."""
    raw = text.strip().lstrip("#")
    if len(raw) == 3:
        raw = "".join(c * 2 for c in raw)
    if not re.fullmatch(r"[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?", raw):
        raise ProjectError(f"{text!r} is not a colour; use hex like '#FF8800'")
    return f"#{raw.upper()}"
