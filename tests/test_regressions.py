"""One test per bug found in 0.2.0. They run the real Bambu Studio engine."""

import json
import re
import shutil
import subprocess
import sys
import zipfile

import pytest
from helpers import HAVE_STUDIO, box, config_of, gcode_of

from bambu_cli import gcode, profiles, slicer
from bambu_cli.cli import load_layout, main
from bambu_cli.project import Project, _apply, _compose, _parse_affine, stale_printer_gcode

pytestmark = [
    pytest.mark.skipif(not HAVE_STUDIO, reason="Bambu Studio not installed"),
    pytest.mark.usefixtures("no_user_presets"),
]


@pytest.fixture
def part(tmp_path):
    return box(tmp_path / "bracket-1.5mm.stl", 20, 20, 4)


def run(*args) -> int:
    return main([str(a) for a in args])


@pytest.mark.parametrize("printer", ["A1 mini", "A1 mini 0.6", "P1S 0.4", "X1 Carbon", "H2S"])
def test_every_printer_slices_with_its_own_start_gcode(part, tmp_path, printer):
    assert run("slice", part, "-o", tmp_path, "--no-app-defaults", "--printer", printer) == 0
    sliced = tmp_path / "bracket-1.5mm.gcode.3mf"  # and the name keeps its ".5mm"
    cfg, text = config_of(sliced), gcode_of(sliced)
    assert cfg["machine_start_gcode"] == profiles.resolve("machine", cfg["printer_settings_id"])["machine_start_gcode"]
    assert re.search(r"^;=+ ?machine: ", text, re.M)
    assert gcode.info(sliced)["stale_gcode"] == []
    info = zipfile.ZipFile(sliced).read("Metadata/slice_info.config").decode()
    assert re.search(r'printer_model_id" value="[A-Z0-9-]+"', info)


def test_overrides_on_a_project_keep_its_settings(part, tmp_path):
    assert run("project", part, "-o", tmp_path, "--no-app-defaults", "--name", "p", "--set", "wall_loops=5") == 0
    assert run("slice", tmp_path / "p.3mf", "-o", tmp_path, "--set", "sparse_infill_density=40%") == 0
    cfg = config_of(tmp_path / "p.gcode.3mf")
    assert (cfg["wall_loops"], cfg["sparse_infill_density"]) == ("5", "40%")
    # Another filament or quality keeps them too, unless the new preset sets them.
    assert run("slice", tmp_path / "p.3mf", "-o", tmp_path, "--name", "petg", "--filament", "PETG HF") == 0
    cfg = config_of(tmp_path / "petg.gcode.3mf")
    assert cfg["wall_loops"] == "5" and "PETG HF" in cfg["filament_settings_id"][0]


def test_project_for_another_printer(part, tmp_path):
    assert run("project", part, "-o", tmp_path, "--no-app-defaults", "--name", "p") == 0
    assert run("slice", tmp_path / "p.3mf", "-o", tmp_path, "--printer", "P1S") == 0
    cfg = config_of(tmp_path / "p.gcode.3mf")
    assert cfg["printer_model"] == "Bambu Lab P1S"
    assert "machine: P1S" in gcode_of(tmp_path / "p.gcode.3mf")


def test_copies_and_objects_on_a_project(part, tmp_path):
    assert run("project", part, "-o", tmp_path, "--no-app-defaults", "--name", "p") == 0
    assert run("slice", tmp_path / "p.3mf", "-o", tmp_path, "--copies", 3, "--obj", "1:wall_loops=4") == 0
    objects = Project(tmp_path / "p.3mf").describe()["objects"]
    assert len(objects) == 1  # the project itself is untouched
    sliced = json.loads(zipfile.ZipFile(tmp_path / "p.gcode.3mf").read("Metadata/plate_1.json"))
    boxes = [o["bbox"] for o in sliced["bbox_objects"]]
    assert len(boxes) == 3
    for i, a in enumerate(boxes):
        for b in boxes[i + 1 :]:
            assert a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1]


@pytest.mark.parametrize("change", [["--scale", "2"], ["--rotate", "90"], ["--rotate-x", "90"], ["--mirror", "x"]])
def test_transforms_on_a_project(tmp_path, change):
    part = box(tmp_path / "bar.stl", 30, 10, 4)
    assert run("project", part, "-o", tmp_path, "--no-app-defaults", "--no-orient", "--name", "p") == 0
    assert run("project", tmp_path / "p.3mf", "-o", tmp_path, "--name", "q", *change) == 0
    size = Project(tmp_path / "q.3mf").describe()["objects"][0]["size_mm"]
    want = {"--scale": [60, 20, 8], "--rotate": [10, 30, 4], "--rotate-x": [30, 4, 10], "--mirror": [30, 10, 4]}
    assert size == pytest.approx(want[change[0]], abs=0.01)
    assert run("slice", tmp_path / "q.3mf", "-o", tmp_path) == 0
    assert gcode.info(tmp_path / "q.gcode.3mf")["layers"] == round(size[2] / 0.2)


@pytest.mark.parametrize(("size", "scale"), [((30, 30, 30), 2), ((60, 60, 280), 0.3), ((300, 300, 20), 0.5)])
def test_scale_keeps_the_model_on_the_bed(tmp_path, size, scale):
    """The engine scales around the model's middle: without auto-orient it floated or sank into the bed."""
    part = box(tmp_path / "b.stl", *size)
    assert run("slice", part, "-o", tmp_path, "--no-app-defaults", "--no-orient", "--scale", scale) == 0
    assert gcode.info(tmp_path / "b.gcode.3mf")["layers"] == round(size[2] * scale / 0.2)


def test_the_engines_reason_is_shown(part, tmp_path, capsys):
    assert run("project", part, "-o", tmp_path, "--no-app-defaults", "--name", "p", "--set", "spiral_mode=1") == 0
    assert run("height-range", tmp_path / "p.3mf", "--obj", 1, "--from", 1, "--to", 2, "--set", "wall_loops=4") == 0
    assert run("slice", tmp_path / "p.3mf", "-o", tmp_path) == 1
    assert "spiral vase mode does not work" in capsys.readouterr().err.lower()


def test_project_never_loses_an_edited_one(part, tmp_path):
    args = ("project", part, "-o", tmp_path, "--no-app-defaults", "--name", "p")
    assert run(*args) == 0
    assert run("project-set", tmp_path / "p.3mf", "--set", "wall_loops=7") == 0
    assert run(*args) == 0
    assert config_of(tmp_path / "p.bak.3mf")["wall_loops"] == "7"
    assert run(*args) == 0  # and an earlier backup stays too
    assert config_of(tmp_path / "p.bak.3mf")["wall_loops"] == "7" and (tmp_path / "p.bak2.3mf").exists()


def test_project_set_survives_reopening_in_the_app(part, tmp_path):
    """Once the app has listed changed settings, it resets every setting that isn't listed."""
    p = tmp_path / "p.3mf"
    assert run("project", part, "-o", tmp_path, "--no-app-defaults", "--name", "p", "--set", "wall_loops=5") == 0
    slicer.set_project_settings(p, {"different_settings_to_system": ["wall_loops", "", ""]})  # as saved by the app
    assert run("project-set", p, "--set", "enable_support=1") == 0
    assert config_of(p)["different_settings_to_system"] == ["wall_loops;enable_support", "", ""]


def test_mirror_together_with_object_settings(tmp_path):
    from bambu_cli import mesh

    wedge = [((0, 0, 0), (0, 20, 0), (30, 0, 0)), ((0, 0, 5), (30, 0, 5), (0, 20, 5)),
             ((0, 0, 0), (30, 0, 0), (30, 0, 5)), ((0, 0, 0), (30, 0, 5), (0, 0, 5)),
             ((30, 0, 0), (0, 20, 0), (0, 20, 5)), ((30, 0, 0), (0, 20, 5), (30, 0, 5)),
             ((0, 20, 0), (0, 0, 0), (0, 0, 5)), ((0, 20, 0), (0, 0, 5), (0, 20, 5))]  # fmt: skip
    part = mesh.write_stl(wedge, tmp_path / "wedge.stl")

    def corner_side(project):
        """+1/-1: on which side of the middle the wedge's right angle is."""
        p = Project(project)
        obj = p.object(1)
        ((_, _, local, m),) = p._parts(obj)
        world = _compose(local, _parse_affine(obj.items[0].get("transform")))
        pts = {_apply(world, v) for v in p._vertices(m)}
        mid = (min(v[0] for v in pts) + max(v[0] for v in pts)) / 2
        left = len({round(v[1], 2) for v in pts if v[0] < mid})
        return -1 if left > 1 else 1

    common = ("-o", tmp_path, "--no-app-defaults", "--no-orient")
    assert run("project", part, *common, "--name", "a", "--obj", "1:wall_loops=4") == 0
    assert run("project", part, *common, "--name", "b", "--obj", "1:wall_loops=4;mirror=x") == 0
    assert corner_side(tmp_path / "a.3mf") == -corner_side(tmp_path / "b.3mf")


def test_grams_cover_all_filaments(tmp_path):
    a, b = box(tmp_path / "a.stl", 25, 25, 6), box(tmp_path / "b.stl", 25, 25, 6)
    assert run("slice", a, b, "-o", tmp_path, "--no-app-defaults", "--name", "two", "--filament", "PLA Basic",
               "--filament", "PLA Basic", "--obj", "2:filament=2") == 0  # fmt: skip
    sliced = tmp_path / "two.gcode.3mf"
    line = next(x for x in gcode_of(sliced).splitlines() if x.startswith("; total filament weight"))
    each = [float(v) for v in line.split(":")[1].split(",")]
    assert len(each) == 2 and gcode.info(sliced)["filament_g"] == pytest.approx(sum(each), abs=0.02)


@pytest.mark.parametrize(
    "args",
    [
        ["slice", "PART", "--obj", "1:plate=abc"],
        ["slice", "PART", "--obj", "1:x=abc"],
        ["slice", "PART", "--obj", "5:wall_loops=3"],
        ["slice", "PART", "--skip", "a"],
        ["slice", "PART", "--copies", "0"],
        ["slice", "PART", "--scale", "0"],
        ["slice", "PART", "--set", "no_such=1"],
        ["slice", "PART", "--set", "wall_loops"],
        ["slice", "PART", "--plate-type", "engineering"],
        ["slice", "missing.stl"],
        ["slice", "PART", "--process", "0.20mm Standard @BBL X1C"],
        ["slice", "PART", "--color", "red-ish", "--filament", "PLA Basic"],
        ["info", "PART"],
        ["info", "missing.gcode.3mf"],
        ["raw", "{bad"],
        ["raw", '{"print": 5}'],
        ["raw", "[]"],
        ["project-info", "PART"],
        ["project-set", "PART", "--set", "wall_loops=3"],
        ["cut", "PART", "--at", "99"],
        ["cut", "missing.stl", "--at", "1"],
        ["model-info", "missing.stl"],
        ["printer", "remove", "nothere"],
        ["status"],
    ],
)
def test_mistakes_get_one_line_errors(part, tmp_path, monkeypatch, capsys, args):
    monkeypatch.chdir(tmp_path)
    args = [str(part) if a == "PART" else a for a in args]
    extra = ["--no-app-defaults"] if args[0] == "slice" else []
    try:
        code = main([*args, *extra])
        text = capsys.readouterr().err.strip().splitlines()[-1]
    except SystemExit as e:
        code, text = e.code, str(e.code)
    assert code not in (0, None)
    assert text.startswith("error: ") and "\n" not in text


def test_model_info_leaves_no_files(part, capsys):
    before = sorted(part.parent.iterdir())
    assert run("--json", "model-info", part, "--printer", "A1 mini") == 0
    assert json.loads(capsys.readouterr().out)["fits"] is True
    assert sorted(part.parent.iterdir()) == before


def test_info_of_a_missing_plate(part, tmp_path, capsys):
    assert run("slice", part, "-o", tmp_path, "--no-app-defaults", "--name", "p") == 0
    assert run("info", tmp_path / "p.gcode.3mf", "--plate", 4) == 1
    assert "no sliced plate 4" in capsys.readouterr().err


def test_layout_colours_stay_with_their_filament(tmp_path, part):
    layout = tmp_path / "l.json"
    layout.write_text(json.dumps({"filaments": ["PLA Basic", {"preset": "PLA Basic", "color": "#112233"}],
                                  "objects": [{"model": part.name}]}))  # fmt: skip
    assert load_layout(str(layout))[3] == ["", "#112233"]


def test_old_files_are_recognised_and_repaired(part, tmp_path, monkeypatch, capsys):
    """Projects by 0.2.0 hold a generic start G-code; repair puts the printer's own back."""
    assert run("project", part, "-o", tmp_path, "--no-app-defaults", "--name", "good") == 0
    old = tmp_path / "old.3mf"
    shutil.copy(tmp_path / "good.3mf", old)
    generic = profiles.resolve("machine", "Bambu Lab A1 mini 0.4 nozzle", includes=False)
    slicer.set_project_settings(old, {k: v for k, v in generic.items() if k.endswith("gcode")})
    assert "machine_start_gcode" in stale_printer_gcode(config_of(old))
    # Slicing it anyway works on the repaired settings and says so.
    assert run("slice", old, "-o", tmp_path) == 0
    assert "machine: A1 mini" in gcode_of(tmp_path / "old.gcode.3mf")
    assert "project-repair" in capsys.readouterr().out
    assert run("project-repair", old, tmp_path / "good.3mf") == 0
    assert stale_printer_gcode(config_of(old)) == []
    assert (tmp_path / "old.bak.3mf").exists() and not (tmp_path / "good.bak.3mf").exists()


# ruff: noqa: E501
def test_repair_fixes_unreadable_object_settings(part, tmp_path, capsys):
    """Seen in a real project from 0.2.0: a list value with bare quotes made the whole object list invalid."""
    from bambu_cli.archive import Archive

    p = tmp_path / "p.3mf"
    assert run("project", part, "-o", tmp_path, "--no-app-defaults", "--name", "p") == 0
    files = Archive(p)
    text = files["Metadata/model_settings.config"].decode()
    bad = '    <metadata key="compatible_printers" value=""Bambu Lab A1 mini 0.4 nozzle""/>\n    <part '
    files["Metadata/model_settings.config"] = text.replace("<part ", bad, 1).encode()
    files.write(p)
    (tmp_path / "junk.3mf").write_text("junk")
    assert run("project-repair", tmp_path / "junk.3mf", p) == 1  # one bad file doesn't stop the rest
    assert "1 of 2" in capsys.readouterr().err
    fixed = zipfile.ZipFile(p).read("Metadata/model_settings.config").decode()
    assert "compatible_printers" not in fixed
    assert run("slice", p, "-o", tmp_path) == 0


def test_missing_library_only_affects_commands_that_use_it(part, tmp_path):
    """After `git pull` on an editable install the new libraries are missing; slicing must still work."""
    code = (
        "import sys\nfor n in ('manifold3d', 'numpy', 'fontTools', 'cascadio'): sys.modules[n] = None\n"
        "from bambu_cli.cli import main\nsys.exit(main(sys.argv[1:]))"
    )

    def cli(*args):
        return subprocess.run([sys.executable, "-c", code, *map(str, args)], capture_output=True, text=True)

    assert cli("model-info", part).returncode == 0
    assert cli("settings", "process", "brim_type").returncode == 0
    r = cli("cut", part, "--at", 5, "-o", tmp_path)
    assert r.returncode == 1 and "reinstall" in r.stderr and "Traceback" not in r.stderr


def test_plain_3mf_is_a_model_not_a_project(tmp_path):
    model = tmp_path / "plain.3mf"
    with zipfile.ZipFile(model, "w") as z:
        z.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/></Types>',
        )  # noqa: E501
        z.writestr(
            "_rels/.rels",
            '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Target="/3D/3dmodel.model" Id="r0" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/></Relationships>',
        )  # noqa: E501
        v = [(0, 0, 0), (9, 0, 0), (0, 9, 0), (0, 0, 9)]
        f = [(0, 2, 1), (0, 1, 3), (1, 2, 3), (0, 3, 2)]
        z.writestr("3D/3dmodel.model", '<?xml version="1.0"?><model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"><resources><object id="1" type="model"><mesh><vertices>'  # noqa: E501
                   + "".join(f'<vertex x="{x}" y="{y}" z="{k}"/>' for x, y, k in v) + "</vertices><triangles>"
                   + "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in f)
                   + '</triangles></mesh></object></resources><build><item objectid="1"/></build></model>')  # fmt: skip
    assert run("slice", model, "-o", tmp_path, "--no-app-defaults") == 0
    normal = gcode.info(tmp_path / "plain.gcode.3mf")["layers"]
    assert run("slice", model, "-o", tmp_path, "--no-app-defaults", "--scale", 2, "--mirror", "x", "--no-orient") == 0
    assert gcode.info(tmp_path / "plain.gcode.3mf")["layers"] > 1.5 * normal
