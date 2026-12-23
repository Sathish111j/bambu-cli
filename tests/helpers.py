import json
import zipfile
from pathlib import Path

from bambu_cli import mesh, profiles

try:
    profiles.studio_binary()
    HAVE_STUDIO = True
except profiles.ProfileError:
    HAVE_STUDIO = False


def box(path, sx, sy, sz) -> Path:
    v = [(0, 0, 0), (sx, 0, 0), (sx, sy, 0), (0, sy, 0), (0, 0, sz), (sx, 0, sz), (sx, sy, sz), (0, sy, sz)]
    f = [(0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4),
         (1, 2, 6), (1, 6, 5), (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7)]  # fmt: skip
    mesh.write_stl([(v[a], v[b], v[c]) for a, b, c in f], path)
    return path


def gcode_of(path, plate=1) -> str:
    return zipfile.ZipFile(path).read(f"Metadata/plate_{plate}.gcode").decode()


def config_of(path) -> dict:
    return json.loads(zipfile.ZipFile(path).read("Metadata/project_settings.config"))
