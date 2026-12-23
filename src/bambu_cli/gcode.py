"""Read sliced files (.gcode.3mf): print time, filament, layers — and draw any layer."""

from __future__ import annotations

import json
import math
import struct
import zipfile
import zlib
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from .project import ProjectError, stale_printer_gcode


class GcodeError(ProjectError):
    pass


# Colours close to the app's preview legend.
COLOURS = {
    "Outer wall": "#FF7D38", "Inner wall": "#FFE64D", "Overhang wall": "#1F1FFF", "Sparse infill": "#B03029",
    "Internal solid infill": "#9654CC", "Top surface": "#F04040", "Bottom surface": "#665CC7", "Ironing": "#FF8C69",
    "Bridge": "#4D80BA", "Internal Bridge": "#4D80BA", "Gap infill": "#FFFFFF", "Skirt": "#00876E", "Brim": "#00876E",
    "Support": "#00FF00", "Support interface": "#008000", "Support transition": "#004000", "Prime tower": "#B3E3AB",
    "Custom": "#5ED194",
}  # fmt: skip


def _open(path: Path) -> zipfile.ZipFile:
    if not path.exists():
        raise GcodeError(f"File not found: {path}")
    try:
        return zipfile.ZipFile(path)
    except zipfile.BadZipFile as e:
        raise GcodeError(f"{path.name} is not a sliced .gcode.3mf file") from e


def plates(path: Path) -> list[int]:
    with _open(path) as z:
        return sorted(
            int(n[len("Metadata/plate_") : -len(".gcode")])
            for n in z.namelist()
            if n.startswith("Metadata/plate_") and n.endswith(".gcode")
        )


def check_plate(path: Path, plate: int) -> None:
    have = plates(path)
    if not have:
        raise GcodeError(f"{path} is not a sliced .gcode.3mf file")
    if plate not in have:
        raise GcodeError(f"{path.name} has no sliced plate {plate} (it has {', '.join(map(str, have))})")


def info(path: Path, plate: int = 1) -> dict:
    """Print time, filament use, layer count and printer of one plate."""
    check_plate(path, plate)
    out: dict = {"plates": plates(path)}
    with _open(path) as z:
        cfg = json.loads(z.read("Metadata/project_settings.config")) if (
            "Metadata/project_settings.config" in z.namelist()) else {}  # fmt: skip
        with z.open(f"Metadata/plate_{plate}.gcode") as fh:
            for line in fh:
                text = line.decode("utf-8", "replace").strip()
                if text.startswith("; HEADER_BLOCK_END"):
                    break
                name, _, value = text.lstrip("; ").partition(":")
                name = name.strip()
                if name == "model printing time":
                    out["seconds"] = parse_duration(value.split(";")[0])
                    if "total estimated time:" in value:
                        out["total_seconds"] = parse_duration(value.split("total estimated time:")[1])
                elif name == "total layer number":
                    out["layers"] = int(value)
                elif name == "total filament weight [g]":
                    out["filament_g"] = round(sum(float(v) for v in value.split(",") if v.strip()), 2)
    out["printer"] = cfg.get("printer_settings_id")
    out["printer_model"] = cfg.get("printer_model")
    out["filaments"] = cfg.get("filament_settings_id") or []
    out["stale_gcode"] = stale_printer_gcode(cfg) if cfg else []
    return out


def export(path: Path, dest: Path, plate: int = 1) -> Path:
    """Write the plain G-code of one plate."""
    check_plate(path, plate)
    with _open(path) as z:
        dest.write_bytes(z.read(f"Metadata/plate_{plate}.gcode"))
    return dest


def parse_duration(text: str) -> float:
    total = 0.0
    for part in text.split():
        try:
            total += float(part[:-1]) * {"d": 86400, "h": 3600, "m": 60, "s": 1}.get(part[-1], 0)
        except ValueError:
            continue
    return total


Point = tuple[float, float]


@dataclass
class Layer:
    number: int
    z: float = 0.0
    height: float = 0.0
    moves: list[tuple[str, float, Point, Point]] = field(default_factory=list)  # feature, width, from, to
    events: list[str] = field(default_factory=list)

    def features(self) -> dict[str, float]:
        """Extruded length (mm) per feature."""
        total: dict[str, float] = {}
        for name, _, (ax, ay), (bx, by) in self.moves:
            total[name] = total.get(name, 0.0) + math.hypot(bx - ax, by - ay)
        return {k: round(v, 1) for k, v in sorted(total.items(), key=lambda kv: -kv[1])}


def layers(path: Path, plate: int = 1) -> Iterator[Layer]:
    """The printed layers of a plate (start and end G-code left out)."""
    check_plate(path, plate)
    x = y = 0.0
    feature, width = "Custom", 0.42
    layer: Layer | None = None
    count = 0
    with _open(path) as z, z.open(f"Metadata/plate_{plate}.gcode") as fh:
        for raw in fh:
            line = raw.decode("utf-8", "replace").strip()
            if line.startswith(";"):
                name, _, value = line[1:].strip().partition(":")
                if name == "CHANGE_LAYER":
                    if layer:
                        yield layer
                    count += 1
                    layer = Layer(count)
                elif name == "FEATURE":
                    feature = value.strip()
                elif name == "LINE_WIDTH":
                    width = float(value)
                elif layer and name == "Z_HEIGHT":
                    layer.z = float(value)
                elif layer and name == "LAYER_HEIGHT":
                    layer.height = float(value)
                elif name == "MACHINE_END_GCODE_START" or line.startswith("; filament end gcode"):
                    if name == "MACHINE_END_GCODE_START":
                        break
                elif layer and name in ("PAUSE_PRINTING", "PAUSE_PRINT"):
                    layer.events.append("pause")
                elif layer and name == "CUSTOM_GCODE":
                    layer.events.append("gcode")
                continue
            code = line.split(";", 1)[0].split()
            if not code:
                continue
            if layer and code[0] == "M400" and "U1" in code[1:]:
                layer.events.append("pause")
            elif layer and code[0] == "M620" and len(code) > 1 and code[1][:1] == "S":
                layer.events.append(f"filament {code[1][1:].rstrip('A')}")
            if code[0] not in ("G0", "G1", "G2", "G3"):
                continue
            args = {}
            for word in code[1:]:
                try:
                    args[word[0]] = float(word[1:])
                except ValueError:
                    continue
            nx, ny = args.get("X", x), args.get("Y", y)
            arc = code[0] in ("G2", "G3")
            if layer and args.get("E", 0) > 0 and (arc or (nx, ny) != (x, y)):
                points = [(nx, ny)]
                if arc:
                    points = _arc((x, y), (nx, ny), args.get("I", 0), args.get("J", 0), code[0] == "G2")
                at = (x, y)
                for p in points:
                    layer.moves.append((feature, width, at, p))
                    at = p
            x, y = nx, ny
    if layer:
        yield layer


def _arc(a: Point, b: Point, i: float, j: float, clockwise: bool) -> list[Point]:
    cx, cy, r = a[0] + i, a[1] + j, math.hypot(i, j)
    if r < 1e-6:
        return [b]
    start, end = math.atan2(a[1] - cy, a[0] - cx), math.atan2(b[1] - cy, b[0] - cx)
    sweep = (start - end if clockwise else end - start) % (2 * math.pi) or 2 * math.pi
    n = max(1, int(sweep * r / 0.5))
    sign = -1 if clockwise else 1
    pts = [(cx + r * math.cos(start + sign * sweep * k / n), cy + r * math.sin(start + sign * sweep * k / n))
           for k in range(1, n)]  # fmt: skip
    return [*pts, b]


def pick_layer(path: Path, plate: int, number: int | None, z: float | None) -> Layer:
    best: Layer | None = None
    for layer in layers(path, plate):
        if number is not None and layer.number == number:
            return layer
        if z is not None and (best is None or abs(layer.z - z) < abs(best.z - z)):
            best = layer
    if best is None:
        raise GcodeError(f"Plate {plate} has no layer {number}")
    return best


def draw(layer: Layer, dest: Path, *, scale: float = 10) -> Path:
    """Draw a layer as .svg or .png (chosen by the file name), coloured by feature like the app's preview."""
    if not layer.moves:
        raise GcodeError(f"Layer {layer.number} has no extrusion to draw")
    xs = [p[0] for m in layer.moves for p in m[2:]]
    ys = [p[1] for m in layer.moves for p in m[2:]]
    x0, y0, x1, y1 = min(xs) - 2, min(ys) - 2, max(xs) + 2, max(ys) + 2
    suffix = dest.suffix.lower()
    if suffix == ".svg":
        rows = [
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {x1 - x0:.2f} {y1 - y0:.2f}" '
            f'width="{(x1 - x0) * scale:.0f}" height="{(y1 - y0) * scale:.0f}">',
            f"<title>Layer {layer.number}, Z {layer.z} mm</title>",
            '<rect width="100%" height="100%" fill="#2B2B2B"/><g stroke-linecap="round" fill="none">',
        ]
        for name, width, (ax, ay), (bx, by) in layer.moves:
            rows.append(
                f'<path d="M{ax - x0:.3f} {y1 - ay:.3f}L{bx - x0:.3f} {y1 - by:.3f}" '
                f'stroke="{COLOURS.get(name, "#CCCCCC")}" stroke-width="{width * 0.9:.2f}"/>'
            )
        dest.write_text("\n".join([*rows, "</g></svg>"]), encoding="utf-8")
        return dest
    if suffix != ".png":
        raise GcodeError("Give an output name ending in .png or .svg")
    scale = min(scale, 2400 / max(x1 - x0, y1 - y0))
    w, h = int((x1 - x0) * scale) + 1, int((y1 - y0) * scale) + 1
    pixels = bytearray(b"\x2b\x2b\x2b" * (w * h))
    for name, width, (ax, ay), (bx, by) in layer.moves:
        shade = bytes.fromhex(COLOURS.get(name, "#CCCCCC")[1:])
        r = max(0, int(width * 0.45 * scale))
        steps = max(1, int(math.hypot(bx - ax, by - ay) * scale / max(1, r)))
        for k in range(steps + 1):
            px = int((ax + (bx - ax) * k / steps - x0) * scale)
            py = int((y1 - ay - (by - ay) * k / steps) * scale)
            for row in range(max(0, py - r), min(h, py + r + 1)):
                left, right = max(0, px - r), min(w, px + r + 1)
                pixels[(row * w + left) * 3 : (row * w + right) * 3] = shade * (right - left)

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    raw = b"".join(b"\0" + bytes(pixels[r * w * 3 : (r + 1) * w * 3]) for r in range(h))
    dest.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw, 6))
        + chunk(b"IEND", b"")
    )
    return dest
