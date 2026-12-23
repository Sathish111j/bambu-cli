"""Tiny STL/OBJ/STEP helpers: read, measure, mirror/rotate, write binary STL.

Used to place objects precisely (Bambu's assemble list positions a mesh by offsetting
its own coordinates, without re-centering or dropping it onto the bed) and to mirror or
rotate models before slicing.
"""

from __future__ import annotations

import json
import math
import struct
import tempfile
from pathlib import Path

Vec = tuple[float, float, float]
Tri = tuple[Vec, Vec, Vec]

STEP_SUFFIXES = (".step", ".stp")
MESH_SUFFIXES = (".stl", ".obj", *STEP_SUFFIXES)


class MeshError(Exception):
    """A model that can't be read or edited."""


def is_mesh(path: Path) -> bool:
    return path.suffix.lower() in MESH_SUFFIXES


def is_step(path: Path) -> bool:
    return path.suffix.lower() in STEP_SUFFIXES


def read(path: Path) -> list[Tri]:
    if not path.is_file():
        raise MeshError(f"Model not found: {path}")
    suffix = path.suffix.lower()
    if is_step(path):
        return _read_step(path)
    if suffix == ".stl":
        return _read_stl(path)
    if suffix == ".obj":
        return _read_obj(path)
    raise MeshError(f"{path.name}: this needs an STL, OBJ or STEP file")


def _read_step(path: Path) -> list[Tri]:
    """Mesh a STEP file, at most 0.01 mm off the true surface (finer than a printer can show)."""
    import cascadio

    with tempfile.TemporaryDirectory(prefix="bambu-step-") as tmp:
        glb = Path(tmp) / "model.glb"
        try:
            failed = cascadio.step_to_glb(str(path), str(glb), 0.01, 0.5)
        except (RuntimeError, ValueError) as e:
            raise MeshError(f"{path.name}: can't read this STEP file ({e})") from e
        if failed or not glb.exists():
            raise MeshError(f"{path.name}: can't read this STEP file")
        return _read_glb(glb.read_bytes(), path.name)


def _read_glb(data: bytes, name: str) -> list[Tri]:
    """Triangles of a binary glTF file, in mm (glTF uses metres)."""
    size = struct.unpack_from("<I", data, 12)[0]
    doc, body = json.loads(data[20 : 20 + size]), data[20 + size + 8 :]

    def values(index: int, fmt: str, width: int) -> list[tuple]:
        acc = doc["accessors"][index]
        view = doc["bufferViews"][acc["bufferView"]]
        start = view.get("byteOffset", 0) + acc.get("byteOffset", 0)
        step = view.get("byteStride") or struct.calcsize(fmt) * width
        return [struct.unpack_from(f"<{width}{fmt}", body, start + i * step) for i in range(acc["count"])]

    def place(node: dict, p: Vec) -> Vec:
        if m := node.get("matrix"):  # column-major
            return tuple(m[r] * p[0] + m[4 + r] * p[1] + m[8 + r] * p[2] + m[12 + r] for r in range(3))  # type: ignore[return-value]
        s, t = node.get("scale", (1, 1, 1)), node.get("translation", (0, 0, 0))
        qx, qy, qz, qw = node.get("rotation", (0, 0, 0, 1))
        x, y, z = (a * b for a, b in zip(p, s, strict=True))
        cx, cy, cz = qy * z - qz * y + qw * x, qz * x - qx * z + qw * y, qx * y - qy * x + qw * z
        return (
            x + 2 * (qy * cz - qz * cy) + t[0],
            y + 2 * (qz * cx - qx * cz) + t[1],
            z + 2 * (qx * cy - qy * cx) + t[2],
        )

    tris: list[Tri] = []

    def walk(index: int, parents: tuple[dict, ...]) -> None:
        node = doc["nodes"][index]
        chain = (node, *parents)
        if "mesh" in node:
            for prim in doc["meshes"][node["mesh"]]["primitives"]:
                pts = []
                for p in values(prim["attributes"]["POSITION"], "f", 3):
                    for n in chain:
                        p = place(n, p)
                    pts.append(tuple(round(v * 1000, 5) for v in p))
                fmt = {5121: "B", 5123: "H", 5125: "I"}[doc["accessors"][prim["indices"]]["componentType"]]
                ids = [i for (i,) in values(prim["indices"], fmt, 1)]
                tris.extend((pts[a], pts[b], pts[c]) for a, b, c in zip(ids[::3], ids[1::3], ids[2::3], strict=True))
        for child in node.get("children", []):
            walk(child, chain)

    for root in doc["scenes"][doc.get("scene", 0)].get("nodes", []):
        walk(root, ())
    if not tris:
        raise MeshError(f"{name} holds no solid geometry")
    return tris


def _read_stl(path: Path) -> list[Tri]:
    data = path.read_bytes()
    if len(data) >= 84:
        count = struct.unpack_from("<I", data, 80)[0]
        exact = 84 + count * 50 == len(data)
        # Some programs append extra bytes; accept those unless the file reads as ASCII STL.
        if exact or (count and 84 + count * 50 < len(data) and b"vertex" not in data[:1000]):
            tris = []
            for i in range(count):
                vals = struct.unpack_from("<12f", data, 84 + i * 50)
                tris.append((tuple(vals[3:6]), tuple(vals[6:9]), tuple(vals[9:12])))
            return tris
    # ASCII STL
    verts: list[Vec] = []
    for line in data.decode("utf-8", "replace").splitlines():
        parts = line.split()
        if len(parts) == 4 and parts[0] == "vertex":
            verts.append((float(parts[1]), float(parts[2]), float(parts[3])))
    if not verts or len(verts) % 3:
        raise MeshError(f"{path.name}: not a valid STL file")
    return [(verts[i], verts[i + 1], verts[i + 2]) for i in range(0, len(verts), 3)]


def _read_obj(path: Path) -> list[Tri]:
    verts: list[tuple[float, float, float]] = []
    tris: list[Tri] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        parts = line.split()
        if not parts:
            continue
        if parts[0] == "v" and len(parts) >= 4:  # (colours may follow the coordinates)
            verts.append((float(parts[1]), float(parts[2]), float(parts[3])))
        elif parts[0] == "f" and len(parts) >= 4:
            idx = [int(p.split("/")[0]) for p in parts[1:]]
            idx = [i - 1 if i > 0 else len(verts) + i for i in idx]
            if not all(0 <= i < len(verts) for i in idx):
                raise MeshError(f"{path.name}: a face refers to a point that doesn't exist")
            for k in range(1, len(idx) - 1):  # fan-triangulate polygons
                tris.append((verts[idx[0]], verts[idx[k]], verts[idx[k + 1]]))
    if not tris:
        raise MeshError(f"{path.name}: no faces found in OBJ file")
    return tris


def bbox(tris: list[Tri]) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
    xs = [v[0] for t in tris for v in t]
    ys = [v[1] for t in tris for v in t]
    zs = [v[2] for t in tris for v in t]
    return (min(xs), min(ys), min(zs)), (max(xs), max(ys), max(zs))


def transform(
    tris: list[Tri],
    *,
    mirror: str | None = None,
    rotate_x: float | None = None,
    rotate_y: float | None = None,
    rotate_z: float | None = None,
    scale: float | None = None,
) -> list[Tri]:
    """Mirror across axis planes, then rotate (degrees) around X, Y, Z, then scale."""
    m = [[1.0, 0, 0], [0, 1.0, 0], [0, 0, 1.0]]
    if mirror:
        for axis in mirror.lower():
            if axis not in "xyz":
                raise MeshError(f"mirror axis must be x, y or z, got {mirror!r}")
            i = "xyz".index(axis)
            m[i] = [-c for c in m[i]]
    if rotate_x:
        a = math.radians(rotate_x)
        m = _matmul([[1, 0, 0], [0, math.cos(a), -math.sin(a)], [0, math.sin(a), math.cos(a)]], m)
    if rotate_y:
        a = math.radians(rotate_y)
        m = _matmul([[math.cos(a), 0, math.sin(a)], [0, 1, 0], [-math.sin(a), 0, math.cos(a)]], m)
    if rotate_z:
        a = math.radians(rotate_z)
        m = _matmul([[math.cos(a), -math.sin(a), 0], [math.sin(a), math.cos(a), 0], [0, 0, 1]], m)
    if scale:
        m = [[c * scale for c in row] for row in m]
    det = (
        m[0][0] * (m[1][1] * m[2][2] - m[1][2] * m[2][1])
        - m[0][1] * (m[1][0] * m[2][2] - m[1][2] * m[2][0])
        + m[0][2] * (m[1][0] * m[2][1] - m[1][1] * m[2][0])
    )

    def apply(v: Vec) -> Vec:
        x, y, z = (m[r][0] * v[0] + m[r][1] * v[1] + m[r][2] * v[2] for r in range(3))
        return (x, y, z)

    out: list[Tri] = []
    for tri in tris:
        p0, p1, p2 = (apply(v) for v in tri)
        out.append((p0, p2, p1) if det < 0 else (p0, p1, p2))  # keep normals pointing outwards
    return out


def _matmul(a, b):
    return [[sum(a[r][k] * b[k][c] for k in range(3)) for c in range(3)] for r in range(3)]


def write_stl(tris: list[Tri], path: Path) -> Path:
    with path.open("wb") as fh:
        fh.write(b"bambu-cli".ljust(80, b"\0") + struct.pack("<I", len(tris)))
        for a, b, c in tris:
            ux, uy, uz = (b[i] - a[i] for i in range(3))
            vx, vy, vz = (c[i] - a[i] for i in range(3))
            n = (uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx)
            length = math.sqrt(sum(x * x for x in n)) or 1.0
            fh.write(struct.pack("<12fH", *(x / length for x in n), *a, *b, *c, 0))
    return path
