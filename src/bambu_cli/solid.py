"""Model editing the app does in its toolbar: cut, boolean, text, split, simplify, basic shapes.

Built on manifold3d (exact, watertight results) and fontTools (letter outlines).
"""

from __future__ import annotations

import importlib
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import mesh
from .mesh import MeshError, Tri, Vec

if TYPE_CHECKING:
    import manifold3d as m3
    import numpy as np
else:

    class _Lazy:
        """A library loaded when first used, so slicing and printing don't need it."""

        def __init__(self, name: str):
            self._name = name

        def __getattr__(self, attr: str) -> Any:
            return getattr(importlib.import_module(self._name), attr)

    m3, np = _Lazy("manifold3d"), _Lazy("numpy")

FONT_DIRS = [Path.home() / "Library/Fonts", Path("/Library/Fonts"), Path("/System/Library/Fonts/Supplemental"),
             Path("/System/Library/Fonts")]  # fmt: skip


def solid(tris: Sequence[Tri], name: str = "model") -> m3.Manifold:
    pts = np.array(tris, dtype=np.float32).reshape(-1, 3)
    unique, index = np.unique(pts, axis=0, return_inverse=True)
    faces = index.reshape(-1, 3).astype(np.uint32)
    keep = (faces[:, 0] != faces[:, 1]) & (faces[:, 1] != faces[:, 2]) & (faces[:, 0] != faces[:, 2])
    data = m3.Mesh(np.ascontiguousarray(unique), np.ascontiguousarray(faces[keep]))
    data.merge()  # close hairline gaps between nearly equal points
    body = m3.Manifold(data)
    if body.status() != m3.Error.NoError or body.is_empty():
        raise MeshError(f"{name} is not a watertight solid ({body.status().name}); repair it first")
    return body


def load(path: Path) -> m3.Manifold:
    if not path.exists():
        raise MeshError(f"Model not found: {path}")
    return solid(mesh.read(path), path.name)


def triangles(body: m3.Manifold) -> list[Tri]:
    data = body.to_mesh()
    v = data.vert_properties[:, :3].tolist()
    return [(tuple(v[a]), tuple(v[b]), tuple(v[c])) for a, b, c in data.tri_verts.tolist()]


def save(body: m3.Manifold, path: Path) -> Path:
    if body.is_empty():
        raise MeshError("Nothing is left of the model after this operation")
    return mesh.write_stl(triangles(body), path)


def info(body: m3.Manifold) -> dict:
    box = body.bounding_box()
    return {
        "size_mm": [round(box[i + 3] - box[i], 2) for i in range(3)],
        "volume_cm3": round(body.volume() / 1000, 3),
        "triangles": body.num_tri(),
    }


def cut(body: m3.Manifold, normal: Vec, offset: float) -> tuple[m3.Manifold, m3.Manifold]:
    """Split by a plane; returns (the side the normal points to, the other side)."""
    if not any(normal):
        raise MeshError("The cutting plane needs a direction")
    return body.split_by_plane(normal, offset)


def pegs(upper: m3.Manifold, lower: m3.Manifold, z: float, points: Sequence[tuple[float, float]],
         diameter: float, depth: float, clearance: float) -> tuple[m3.Manifold, m3.Manifold]:  # fmt: skip
    """Alignment pegs for a horizontal cut: pegs grow out of the lower half into holes in the upper half."""
    for x, y in points:
        peg = m3.Manifold.cylinder(depth, diameter / 2, diameter / 2 * 0.9, 48).translate((x, y, z))
        root = m3.Manifold.cylinder(0.5, diameter / 2, diameter / 2, 48).translate((x, y, z - 0.5))
        hole = m3.Manifold.cylinder(depth + clearance, diameter / 2 + clearance, diameter / 2 + clearance, 48)
        lower = lower + peg + root
        upper = upper - hole.translate((x, y, z))
    return upper, lower


def combine(bodies: Sequence[m3.Manifold], how: str) -> m3.Manifold:
    ops = {"union": m3.OpType.Add, "difference": m3.OpType.Subtract, "intersection": m3.OpType.Intersect}
    return m3.Manifold.batch_boolean(list(bodies), ops[how])


def shape(kind: str, size: Sequence[float]) -> m3.Manifold:
    """box W,D,H · cylinder D,H · sphere D · cone D,H — centred on the origin."""
    counts = {"box": 3, "cylinder": 2, "sphere": 1, "cone": 2}
    if kind not in counts:
        raise MeshError(f"Shape must be one of {', '.join(counts)}")
    if len(size) != counts[kind] or min(size) <= 0:
        raise MeshError(f"{kind} needs {counts[kind]} size value(s) above 0")
    if kind == "box":
        return m3.Manifold.cube((size[0], size[1], size[2]), True)
    if kind == "sphere":
        return m3.Manifold.sphere(size[0] / 2, 64)
    top = size[0] / 2 if kind == "cylinder" else 0.0
    return m3.Manifold.cylinder(size[1], size[0] / 2, top, 64, True)


def font_path(name: str | None) -> Path:
    if name and Path(name).expanduser().is_file():
        return Path(name).expanduser()
    wanted = (name or "Arial Bold").lower()
    files = [p for d in FONT_DIRS if d.is_dir() for p in sorted(d.iterdir())]
    fonts = [p for p in files if p.suffix.lower() in (".ttf", ".otf", ".ttc")]
    for test in (lambda s: s == wanted, lambda s: s.startswith(wanted), lambda s: wanted in s):
        for p in fonts:
            if test(p.stem.lower()):
                return p
    raise MeshError(f"Font {name!r} not found; give a name from Font Book or a .ttf/.otf file")


def text(value: str, *, size: float, depth: float, font: str | None = None) -> m3.Manifold:
    """Solid letters lying on the XY plane; `size` is the height of a capital letter, centred on X/Y."""
    from fontTools.pens.recordingPen import DecomposingRecordingPen
    from fontTools.ttLib import TTFont

    if size <= 0 or depth <= 0:
        raise MeshError("Text size and depth must be above 0")
    path = font_path(font)
    face = TTFont(path, fontNumber=0, lazy=True)
    glyphs, cmap = face.getGlyphSet(), face.getBestCmap()
    missing = sorted({c for c in value if ord(c) not in cmap and not c.isspace()})
    if missing:
        raise MeshError(f"{path.stem} has no letter for {' '.join(missing)}; choose another --font")
    pen_h = DecomposingRecordingPen(glyphs)
    glyphs[cmap.get(ord("H"), next(iter(cmap.values())))].draw(pen_h)
    cap = max((p[1] for _, args in pen_h.value for p in args if p), default=0) or face["head"].unitsPerEm * 0.7
    contours: list[list[tuple[float, float]]] = []
    y = 0.0
    for line in value.replace("\\n", "\n").split("\n"):
        x = 0.0
        for char in line:
            glyph = glyphs[cmap[ord(char)]] if ord(char) in cmap else None
            if glyph is None:
                x += cap * 0.4
                continue
            pen = DecomposingRecordingPen(glyphs)
            glyph.draw(pen)
            contours += [[(px + x, py + y) for px, py in c] for c in _flatten(pen.value)]
            x += glyph.width
        y -= cap * 1.6
    if not contours:
        raise MeshError("The text is empty")
    k = size / cap
    flat = m3.CrossSection.non_zero([np.array(c, dtype=np.float64) for c in contours]).scale((k, k))
    x0, y0, x1, y1 = flat.bounds()
    return flat.translate((-(x0 + x1) / 2, -(y0 + y1) / 2)).extrude(depth)


def _flatten(commands, steps: int = 10) -> list[list[tuple[float, float]]]:
    """Letter outlines → polygons."""
    done, cur = [], []
    for op, args in commands:
        if op == "moveTo":
            cur = [args[0]]
        elif op == "lineTo":
            cur.append(args[0])
        elif op == "qCurveTo":
            pts = list(args)
            if pts[-1] is None:  # TrueType contour without an on-curve point
                pts = pts[:-1]
                start = ((pts[-1][0] + pts[0][0]) / 2, (pts[-1][1] + pts[0][1]) / 2)
                cur, pts = [start], [*pts, start]
            for i, ctrl in enumerate(pts[:-1]):
                last = i == len(pts) - 2
                end = pts[-1] if last else ((ctrl[0] + pts[i + 1][0]) / 2, (ctrl[1] + pts[i + 1][1]) / 2)
                a = cur[-1]
                for s in range(1, steps + 1):
                    t = s / steps
                    cur.append(tuple((1 - t) ** 2 * a[n] + 2 * t * (1 - t) * ctrl[n] + t * t * end[n] for n in (0, 1)))
        elif op == "curveTo":
            a, (b, c, d) = cur[-1], args
            for s in range(1, steps + 1):
                t = s / steps
                u = 1 - t
                w = (u**3, 3 * u * u * t, 3 * u * t * t, t**3)
                cur.append(tuple(sum(k * q[n] for k, q in zip(w, (a, b, c, d), strict=True)) for n in (0, 1)))
        elif op in ("closePath", "endPath"):
            if len(cur) > 2:
                done.append(cur)
            cur = []
    return done


def on_face(label: m3.Manifold, box: Sequence[float], face: str, at: tuple[float, float] | None,
            depth: float, engrave: bool) -> m3.Manifold:  # fmt: skip
    """Stand text on a side of a bounding box. `at` is its centre, in mm from that side's lower-left corner."""
    x0, y0, z0, x1, y1, z1 = box
    sides = {  # width, height, rotation, position of the side's lower-left corner
        "top": (x1 - x0, y1 - y0, (0, 0, 0), (x0, y0, z1)),
        "bottom": (x1 - x0, y1 - y0, (180, 0, 0), (x0, y1, z0)),
        "front": (x1 - x0, z1 - z0, (90, 0, 0), (x0, y0, z0)),
        "back": (x1 - x0, z1 - z0, (90, 0, 180), (x1, y1, z0)),
        "left": (y1 - y0, z1 - z0, (90, 0, -90), (x0, y1, z0)),
        "right": (y1 - y0, z1 - z0, (90, 0, 90), (x1, y0, z0)),
    }
    if face not in sides:
        raise MeshError(f"--face must be one of {', '.join(sides)}")
    w, h, turn, corner = sides[face]
    u, v = at or (w / 2, h / 2)
    # Overlap the surface a little so the letters fuse with (or cut cleanly into) the model.
    lift = -depth if engrave else -0.2
    return label.translate((u, v, lift)).rotate(turn).translate(corner)
