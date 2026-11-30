"""Tests for bambu-cli. Slicing tests need Bambu Studio installed (skipped otherwise)."""

import json
import struct
import zipfile
from pathlib import Path

import pytest

from bambu_cli import app, mesh, profiles, slicer
from bambu_cli.cli import main

try:
    profiles.studio_binary()
    HAVE_STUDIO = True
except profiles.ProfileError:
    HAVE_STUDIO = False

needs_studio = pytest.mark.skipif(not HAVE_STUDIO, reason="Bambu Studio not installed")


@pytest.fixture
def cube(tmp_path) -> Path:
    v = [(0, 0, 0), (20, 0, 0), (20, 20, 0), (0, 20, 0), (0, 0, 20), (20, 0, 20), (20, 20, 20), (0, 20, 20)]
    faces = [
        (0, 2, 1),
        (0, 3, 2),
        (4, 5, 6),
        (4, 6, 7),
        (0, 1, 5),
        (0, 5, 4),
        (1, 2, 6),
        (1, 6, 5),
        (2, 3, 7),
        (2, 7, 6),
        (3, 0, 4),
        (3, 4, 7),
    ]
    path = tmp_path / "cube.stl"
    with path.open("wb") as fh:
        fh.write(b"\0" * 80 + struct.pack("<I", len(faces)))
        for a, b, c in faces:
            fh.write(struct.pack("<12fH", 0, 0, 0, *v[a], *v[b], *v[c], 0))
    return path


@pytest.fixture
def isolated_user_presets(tmp_path, monkeypatch):
    """Point user presets at a temp folder so tests never touch the real app data."""
    user = tmp_path / "user" / "default"
    for k in profiles.KINDS:
        (user / k).mkdir(parents=True)
    monkeypatch.setattr(profiles, "user_roots", lambda: [user])
    monkeypatch.setattr(app, "_user_dir", lambda kind: user / kind)
    profiles.reload()
    yield user
    profiles.reload()


@needs_studio
def test_resolve_merges_inheritance():
    data = profiles.resolve("process", "0.20mm Standard @BBL A1M")
    assert len(data) > 150 and data["layer_height"] == "0.2"
    assert "inherits" not in data


@needs_studio
def test_pick_prefers_printer_specific_profile():
    assert profiles.pick("filament", "PLA Basic", must_contain="@BBL A1M") == "Bambu PLA Basic @BBL A1M"


def test_coerce_list_values():
    assert slicer._coerce(["10", "10"], "5") == ["5", "5"]
    assert slicer._coerce(["10"], "1,2") == ["1", "2"]
    assert slicer._coerce("15%", "30%") == "30%"


def test_parse_duration():
    assert slicer._parse_duration("1h 2m 3s") == 3723
    assert slicer.fmt_duration(736) == "12m 16s"


def test_clean_project_escapes_and_drops_duplicates(tmp_path):
    p = tmp_path / "x.3mf"
    model = (
        '<config>\n<object id="1">\n'
        '    <metadata key="name" value="cube"/>\n'
        '    <metadata key="wall_loops" value="2"/>\n'
        '    <metadata key="odd" value=""quoted""/>\n'
        "</object>\n</config>\n"
    )
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("Metadata/model_settings.config", model)
        z.writestr("Metadata/project_settings.config", json.dumps({"wall_loops": "2", "name": "x"}))
    assert slicer.clean_project(p) == 1
    text = zipfile.ZipFile(p).read("Metadata/model_settings.config").decode()
    assert 'key="name" value="cube"' in text  # identity kept even though project has "name"
    assert "wall_loops" not in text
    assert "&quot;quoted&quot;" in text
    import xml.dom.minidom

    xml.dom.minidom.parseString(text)


@needs_studio
def test_preset_roundtrip(isolated_user_presets):
    path = app.save_preset(
        "process", "Test Strong", "0.20mm Standard @BBL A1M", {"wall_loops": "4", "sparse_infill_density": "30%"}
    )
    raw = json.loads(path.read_text())
    assert raw["inherits"] == "0.20mm Standard @BBL A1M" and raw["from"] == "User"
    assert path.with_suffix(".info").exists()
    resolved = profiles.resolve("process", "Test Strong")
    assert resolved["wall_loops"] == "4" and resolved["sparse_infill_density"] == "30%"
    assert [p["name"] for p in app.user_presets("process")] == ["Test Strong"]
    app.delete_preset("process", "Test Strong")
    assert not path.exists()


@needs_studio
def test_preset_rejects_unknown_key(isolated_user_presets):
    with pytest.raises(profiles.ProfileError):
        app.save_preset("process", "Bad", "0.20mm Standard @BBL A1M", {"no_such_key": "1"})


@needs_studio
def test_slice_and_project_roundtrip(cube, tmp_path, isolated_user_presets):
    out = tmp_path / "out"
    assert (
        main(
            [
                "slice",
                str(cube),
                "-o",
                str(out),
                "--no-app-defaults",
                "--filament",
                "PETG HF",
                "--copies",
                "2",
                "--set",
                "wall_loops=3",
            ]
        )
        == 0
    )
    info = slicer.read_3mf_info(out / "cube.gcode.3mf")
    assert info["seconds"] > 0 and info["filament_g"] > 0
    gcode = zipfile.ZipFile(out / "cube.gcode.3mf").read("Metadata/plate_1.gcode").decode()
    assert "; wall_loops = 3" in gcode and "; curr_bed_type = Textured PEI Plate" in gcode

    assert main(["project", str(cube), "-o", str(out), "--no-app-defaults", "--name", "proj"]) == 0
    assert main(["slice", str(out / "proj.3mf"), "-o", str(out), "--name", "proj-sliced"]) == 0
    assert (out / "proj-sliced.gcode.3mf").exists()


# ---------------------------------------------------------------- per-object / layout features


def test_mesh_mirror_rotate_bbox(cube, tmp_path):
    tris = mesh.read(cube)
    assert mesh.bbox(tris) == ((0, 0, 0), (20, 20, 20))
    m = mesh.transform(tris, mirror="x")
    assert mesh.bbox(m)[0][0] == -20
    r = mesh.transform(tris, rotate_y=90, scale=2)
    (x0, y0, z0), (x1, y1, z1) = mesh.bbox(r)
    assert round(x1 - x0) == 40 and round(z1 - z0) == 40
    out = mesh.write_stl(m, tmp_path / "m.stl")
    assert len(mesh.read(out)) == 12


def test_parse_objects_and_layout(tmp_path, cube):
    from bambu_cli.cli import load_layout, parse_objects

    assert parse_objects(["2:filament=2;sparse_infill_density=100%", "2:x=60"]) == {
        2: {"filament": "2", "sparse_infill_density": "100%", "x": "60"}
    }
    layout = tmp_path / "l.json"
    layout.write_text(
        json.dumps(
            {
                "filaments": [{"preset": "PLA Basic", "color": "#FFFFFF"}, "PETG HF"],
                "objects": [{"model": cube.name, "copies": 2, "plate": 2, "settings": {"wall_loops": 3}}],
            }
        )
    )
    models, objects, fils, cols = load_layout(str(layout))
    assert len(models) == 2 and objects[2] == {"plate": "2", "wall_loops": "3"}
    assert fils == ["PLA Basic", "PETG HF"] and cols == ["#FFFFFF"]


@needs_studio
def test_per_object_features(cube, tmp_path, isolated_user_presets):
    out = tmp_path / "o"
    rc = main(
        [
            "slice",
            str(cube),
            str(cube),
            str(cube),
            "-o",
            str(out),
            "--no-app-defaults",
            "--name",
            "multi",
            "--filament",
            "PLA Basic",
            "--filament",
            "PLA Basic",
            "--color",
            "#FFFFFF",
            "--color",
            "#FF0000",
            "--obj",
            "1:x=40;y=40",
            "--obj",
            "2:x=130;y=130;filament=2;sparse_infill_density=100%",
            "--obj",
            "3:plate=2",
        ]
    )
    assert rc == 0
    z = zipfile.ZipFile(out / "multi.gcode.3mf")
    assert {"Metadata/plate_1.gcode", "Metadata/plate_2.gcode"} <= set(z.namelist())
    boxes = {o["name"]: o["bbox"] for o in json.loads(z.read("Metadata/plate_1.json"))["bbox_objects"]}
    tower = boxes.pop("wipe_tower")  # 2 colours on plate 1 → prime tower
    centres = sorted((round((b[0] + b[2]) / 2), round((b[1] + b[3]) / 2)) for b in boxes.values())
    assert centres == [(40, 40), (130, 130)]
    for b in boxes.values():  # tower was moved clear of the placed objects
        assert tower[2] < b[0] or b[2] < tower[0] or tower[3] < b[1] or b[3] < tower[1]
    import xml.etree.ElementTree as ET

    root = ET.fromstring(z.read("Metadata/model_settings.config"))

    def meta(el, k):
        return next((m.get("value") for m in el.findall("metadata") if m.get("key") == k), None)

    objs = {meta(o, "name"): o for o in root.findall("object")}
    assert not any(n.startswith("assemble_") for n in objs)  # real names, not assemble_N
    for o in objs.values():  # object & part agree on filament
        assert meta(o, "extruder") == meta(o.find("part"), "extruder")
    second = next(o for n, o in objs.items() if n.startswith("model2"))
    assert meta(second, "extruder") == "2" and meta(second, "sparse_infill_density") == "100%"
    colours = json.loads(z.read("Metadata/project_settings.config"))["filament_colour"]
    assert colours == ["#FFFFFF", "#FF0000"]


@needs_studio
def test_model_info_export_and_skip(cube, tmp_path, isolated_user_presets):
    info = slicer.model_info(cube)
    assert info["size_x"] == 20 and info["manifold"] == "yes"
    merged = slicer.export_stl([cube, cube], tmp_path / "s", separate=False)
    assert len(merged) == 1 and merged[0].exists()
    separate = slicer.export_stl([cube, cube], tmp_path / "s2", separate=True)
    assert len(separate) == 2
    out = tmp_path / "k"
    assert main(["project", str(cube), "-o", str(out), "--no-app-defaults", "--copies", "3", "--name", "p"]) == 0
    assert main(["slice", str(out / "p.3mf"), "-o", str(out), "--skip", "2", "--name", "sk"]) == 0
    info = zipfile.ZipFile(out / "sk.gcode.3mf").read("Metadata/slice_info.config").decode()
    assert info.count('skipped="true"') == 1


# ---------------------------------------------------------------- 0.2.0: arrange + per-object, project-set


def _objects(path):
    import xml.etree.ElementTree as ET

    root = ET.fromstring(zipfile.ZipFile(path).read("Metadata/model_settings.config"))

    def meta(el, k):
        return next((m.get("value") for m in el.findall("metadata") if m.get("key") == k), None)

    return [
        {"name": meta(o, "name"), "extruder": meta(o, "extruder"), "infill": meta(o, "sparse_infill_density")}
        for o in root.findall("object")
    ]


def _box(path, sx, sy, sz):
    v = [(0, 0, 0), (sx, 0, 0), (sx, sy, 0), (0, sy, 0), (0, 0, sz), (sx, 0, sz), (sx, sy, sz), (0, sy, sz)]
    f = [(0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4),
         (1, 2, 6), (1, 6, 5), (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7)]  # fmt: skip
    mesh.write_stl([(v[a], v[b], v[c]) for a, b, c in f], path)
    return path


@needs_studio
def test_per_object_settings_keep_auto_arrange(tmp_path, isolated_user_presets):
    small, big = _box(tmp_path / "small.stl", 8, 8, 8), _box(tmp_path / "big.stl", 60, 40, 10)
    out = tmp_path / "o"
    rc = main(["slice", str(small), str(big), "-o", str(out), "--no-app-defaults", "--copies", "2",
               "--obj", "1:sparse_infill_density=100%", "--name", "a"])  # fmt: skip
    assert rc == 0
    objs = _objects(out / "a.gcode.3mf")
    assert len(objs) == 4
    assert {o["infill"] for o in objs if o["name"] == "small.stl"} == {"100%"}
    assert {o["infill"] for o in objs if o["name"] == "big.stl"} == {None}


@needs_studio
def test_multicolour_with_auto_arrange(tmp_path, isolated_user_presets):
    a, b = _box(tmp_path / "a.stl", 30, 30, 10), _box(tmp_path / "b.stl", 25, 25, 10)
    out = tmp_path / "o"
    rc = main(["project", str(a), str(b), "-o", str(out), "--no-app-defaults", "--name", "mc",
               "--filament", "PLA Basic", "--filament", "PLA Basic", "--obj", "2:filament=2"])  # fmt: skip
    assert rc == 0
    by_name = {o["name"]: o["extruder"] for o in _objects(out / "mc.3mf")}
    assert by_name == {"a.stl": "1", "b.stl": "2"}
    assert main(["slice", str(out / "mc.3mf"), "-o", str(out), "--name", "mc-s"]) == 0
    tower = json.loads(zipfile.ZipFile(out / "mc-s.gcode.3mf").read("Metadata/plate_1.json"))["bbox_objects"]
    assert any(o["name"] == "wipe_tower" for o in tower)


@needs_studio
def test_project_set(tmp_path, isolated_user_presets):
    a = _box(tmp_path / "a.stl", 20, 20, 10)
    out = tmp_path / "o"
    assert main(["project", str(a), str(a), "-o", str(out), "--no-app-defaults", "--name", "p"]) == 0
    res = slicer.edit_project(out / "p.3mf", out / "q.3mf", settings={"enable_support": "1"},
                              objects={2: {"sparse_infill_density": "60%"}})  # fmt: skip
    assert res["settings_changed"] == ["enable_support"] and res["objects_changed"] == 1
    assert [o["infill"] for o in _objects(out / "q.3mf")] == [None, "60%"]
    cfg = json.loads(zipfile.ZipFile(out / "q.3mf").read("Metadata/project_settings.config"))
    assert cfg["enable_support"] == "1"
    assert [o["infill"] for o in _objects(out / "p.3mf")] == [None, None]  # original untouched
    with pytest.raises(slicer.SliceError):
        slicer.edit_project(out / "p.3mf", out / "r.3mf", settings={"no_such": "1"}, objects={})
    with pytest.raises(slicer.SliceError):
        slicer.edit_project(out / "p.3mf", out / "r.3mf", settings={}, objects={1: {"x": "50"}})


@needs_studio
def test_json_slice_reports_plates(tmp_path, isolated_user_presets, capsys):
    big = _box(tmp_path / "big.stl", 150, 150, 5)
    rc = main(["--json", "slice", str(big), str(big), "-o", str(tmp_path), "--no-app-defaults", "--name", "two"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["plates"] == 2 and len(data["per_plate"]) == 2
