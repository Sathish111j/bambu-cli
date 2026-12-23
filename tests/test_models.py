"""Cut, boolean, text, split, simplify, layer pictures and calibration prints."""

import json
import re

import pytest
from helpers import HAVE_STUDIO, box, gcode_of

from bambu_cli import gcode, mesh, solid
from bambu_cli.cli import main
from bambu_cli.project import Project


def run(*args) -> int:
    return main([str(a) for a in args])


def volume(path) -> float:
    return solid.load(path).volume()


def size(path) -> list[float]:
    lo, hi = mesh.bbox(mesh.read(path))
    return [round(b - a, 2) for a, b in zip(lo, hi, strict=True)]


def test_cut_with_pegs(tmp_path):
    part = box(tmp_path / "a.stl", 30, 20, 20)
    assert run("cut", part, "--at", 8) == 0
    assert size(tmp_path / "a-cut-upper.stl") == [30, 20, 12] and size(tmp_path / "a-cut-lower.stl") == [30, 20, 8]
    assert run("cut", part, "--at", 8, "--peg", "8,10", "--peg", "22,10", "-o", tmp_path / "p") == 0
    lower, upper = tmp_path / "p-lower.stl", tmp_path / "p-upper.stl"
    assert size(lower)[2] == 13 and volume(upper) < 30 * 20 * 12
    # The halves fit together: no overlap between peg and hole.
    assert solid.combine([solid.load(lower), solid.load(upper)], "intersection").volume() < 1e-2
    assert run("cut", part, "--axis", "x", "--at", 10, "--keep", "lower", "-o", tmp_path / "x.stl") == 0
    assert size(tmp_path / "x-lower.stl") == [10, 20, 20] and not (tmp_path / "x-upper.stl").exists()


def test_boolean_and_split(tmp_path):
    a = box(tmp_path / "a.stl", 20, 20, 10)
    b = mesh.write_stl([tuple((x + 10, y, z) for x, y, z in t) for t in mesh.read(a)], tmp_path / "b.stl")
    for how, want in (("union", 6000), ("difference", 2000), ("intersection", 2000)):
        assert run("boolean", how, a, b, "-o", tmp_path / f"{how}.stl") == 0
        assert volume(tmp_path / f"{how}.stl") == pytest.approx(want)
    far = [tuple((x + 50, y, z) for x, y, z in t) for t in mesh.read(a)]
    both = mesh.write_stl(mesh.read(a) + far, tmp_path / "both.stl")
    assert run("split", both, "-o", tmp_path / "s") == 0
    assert sorted(p.name for p in (tmp_path / "s").iterdir()) == ["both-1.stl", "both-2.stl"]
    assert run("split", a, "-o", tmp_path / "s") == 1


def test_output_never_replaces_an_input(tmp_path):
    a = box(tmp_path / "a.stl", 20, 20, 10)
    before = a.read_bytes()
    with pytest.raises(SystemExit):
        run("simplify", a, "-o", a)
    assert a.read_bytes() == before


@pytest.mark.parametrize("face", ["top", "bottom", "front", "back", "left", "right"])
def test_text_on_every_side(tmp_path, face):
    a = box(tmp_path / "a.stl", 40, 40, 40)
    assert run("text", "Ab", "--on", a, "--face", face, "--size", 8, "-o", tmp_path / "up.stl") == 0
    assert run("text", "Ab", "--on", a, "--face", face, "--size", 8, "--engrave", "-o", tmp_path / "in.stl") == 0
    raised, cut = volume(tmp_path / "up.stl") - 64000, 64000 - volume(tmp_path / "in.stl")
    assert raised == pytest.approx(cut, rel=0.01) and raised > 10
    assert max(size(tmp_path / "up.stl")) == 41 and size(tmp_path / "in.stl") == [40, 40, 40]


def test_shapes(tmp_path):
    for kind, dims, want in (
        ("box", "10x20x5", [10, 20, 5]),
        ("cylinder", "8x12", [8, 8, 12]),
        ("sphere", "9", [9] * 3),
    ):
        assert run("shape", kind, dims, "-o", tmp_path / f"{kind}.stl") == 0
        assert size(tmp_path / f"{kind}.stl") == pytest.approx(want, abs=0.05)
    assert run("shape", "box", "10x20", "-o", tmp_path / "x.stl") == 1


def test_simplify(tmp_path):
    solid.save(solid.shape("sphere", [30]), tmp_path / "ball.stl")
    assert run("simplify", tmp_path / "ball.stl", "--tolerance", 0.2) == 0
    small = tmp_path / "ball-simple.stl"
    assert len(mesh.read(small)) < 0.7 * len(mesh.read(tmp_path / "ball.stl"))
    assert volume(small) == pytest.approx(volume(tmp_path / "ball.stl"), rel=0.05)


needs_studio = pytest.mark.skipif(not HAVE_STUDIO, reason="Bambu Studio not installed")


@needs_studio
def test_layers_and_export(tmp_path, capsys, no_user_presets):
    a = box(tmp_path / "a.stl", 20, 20, 4)
    assert run("slice", a, "-o", tmp_path, "--no-app-defaults") == 0
    f = tmp_path / "a.gcode.3mf"
    capsys.readouterr()
    assert run("--json", "layers", f) == 0
    rows = json.loads(capsys.readouterr().out)
    assert len(rows) == gcode.info(f)["layers"] == 20
    assert "Top surface" in rows[-1]["features"] and "Bottom surface" in rows[0]["features"]
    for ext in ("png", "svg"):
        assert run("layers", f, "--z", 2, "-o", tmp_path / f"l.{ext}") == 0
    assert (tmp_path / "l.png").read_bytes()[:4] == b"\x89PNG" and "<path" in (tmp_path / "l.svg").read_text()
    assert run("layers", f, "--layer", 99, "-o", tmp_path / "x.png") == 1
    assert run("export-gcode", f, "-o", tmp_path / "a.gcode") == 0
    assert (tmp_path / "a.gcode").read_text() == gcode_of(f)


@needs_studio
@pytest.mark.parametrize("printer", ["A1 mini", "P1S"])
@pytest.mark.parametrize("test", ["temp", "pa", "vfa", "speed", "flow"])
def test_calibration_prints(tmp_path, capsys, no_user_presets, test, printer):
    assert run("--json", "calibrate", test, "--slice", "-o", tmp_path, "--no-app-defaults", "--printer", printer) == 0
    data = json.loads(capsys.readouterr().out)
    rows = data["values"]
    sliced = tmp_path / f"calibrate-{test}{'-pass1' if test == 'flow' else ''}.gcode.3mf"
    text = gcode_of(sliced)
    layers = list(gcode.layers(sliced))
    assert Project(tmp_path / data["project"]).describe()["objects"]
    if test == "temp":
        assert [r["nozzle_c"] for r in rows] == list(range(230, 185, -5))
        assert all(f"M104 S{t}" in text for t in range(190, 230, 5)) and layers[-1].z == pytest.approx(90, abs=0.2)
    elif test == "pa":
        assert len(rows) == 26 and all(f"M900 K{r['pressure_advance_k']:g}" in text for r in rows[1:])
    elif test in ("vfa", "speed"):
        speed = {}  # height → fastest outer wall move, mm/s
        z, feature, feed = 0.0, "", 0.0
        for line in text.splitlines():
            if m := re.match(r"; Z_HEIGHT: ([\d.]+)", line):
                z = float(m.group(1))
            elif line.startswith("; FEATURE: "):
                feature = line[11:]
            if m := re.match(r"G[0123] .*F([\d.]+)$", line):
                feed = float(m.group(1)) / 60
            if re.match(r"G[123] X\S+ Y\S+ .*E\.?\d", line) and feature == "Outer wall":
                speed[z] = max(speed.get(z, 0), feed)
        for row in rows[2:]:
            seen = [v for h, v in speed.items() if row["from_mm"] + 0.4 < h < row["to_mm"]]
            assert seen
            if test == "vfa":
                assert max(seen) == pytest.approx(row["wall_speed_mm_s"], abs=1)
        if test == "speed":  # flow = line cross-section × speed
            low, high = (next(v for h, v in speed.items() if r["from_mm"] + 0.4 < h < r["to_mm"]) for r in rows[2::20])
            assert high / low == pytest.approx(rows[22]["flow_mm3_s"] / rows[2]["flow_mm3_s"], rel=0.05)
    else:
        assert {r["change_percent"] for r in rows} >= {-20, 0, 20}


STEP_MODEL = "Contents/Resources/calib/volumetric_speed/SpeedTestStructure.step"


@needs_studio
def test_step_files(tmp_path, capsys, no_user_presets):
    """The headless engine can't open STEP, so 0.2.0 failed on every STEP file."""
    from bambu_cli import profiles

    step = profiles.studio_app() / STEP_MODEL
    assert run("--json", "model-info", step, "--printer", "H2D") == 0
    info = json.loads(capsys.readouterr().out)
    assert info["manifold"] == "yes" and info["size_z"] > 50
    assert run("export-stl", step, "-o", tmp_path) == 0
    assert run("project", step, "-o", tmp_path, "--no-app-defaults", "--scale", 0.5, "--no-orient", "--name", "s") == 0
    (made,) = Project(tmp_path / "s.3mf").describe()["objects"]
    assert made["name"] == "SpeedTestStructure.stl" and made["size_mm"] == pytest.approx([90, 50, 140], abs=0.1)
    (tmp_path / "bad.step").write_text("nonsense")
    assert run("slice", tmp_path / "bad.step", "-o", tmp_path, "--no-app-defaults") == 1


@needs_studio
def test_settings_missing_from_the_preset_files(tmp_path, capsys, no_user_presets):
    a = box(tmp_path / "a.stl", 20, 20, 2)
    assert run("--json", "settings", "process", "brim_type") == 0
    assert json.loads(capsys.readouterr().out) == {"brim_type": "auto_brim"}
    assert run("slice", a, "-o", tmp_path, "--no-app-defaults", "--set", "brim_type=outer_only", "--set",
               "wall_sequence=outer wall/inner wall", "--obj", "1:brim_width=4") == 0  # fmt: skip
    f = tmp_path / "a.gcode.3mf"
    assert "Brim" in next(iter(gcode.layers(f))).features()
    assert "; wall_sequence = outer wall/inner wall" in gcode_of(f)
