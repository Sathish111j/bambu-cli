"""Everything `bambu project-set`, `part-add`, `paint` … write must be understood by the real engine."""

import json
import re
import zipfile

import pytest
from helpers import HAVE_STUDIO, box, config_of, gcode_of

from bambu_cli import gcode
from bambu_cli.cli import main
from bambu_cli.project import Project

pytestmark = [
    pytest.mark.skipif(not HAVE_STUDIO, reason="Bambu Studio not installed"),
    pytest.mark.usefixtures("no_user_presets"),
]


def run(*args) -> int:
    return main([str(a) for a in args])


@pytest.fixture
def project(tmp_path):
    """Two 20×20×12 mm blocks, two filaments."""
    a = box(tmp_path / "a.stl", 20, 20, 12)
    assert run("project", a, a, "-o", tmp_path, "--no-app-defaults", "--name", "p", "--filament", "PLA Basic",
               "--filament", "PLA Basic", "--color", "#FFFFFF", "--color", "#FF0000") == 0  # fmt: skip
    return tmp_path / "p.3mf"


def sliced(project, name="s"):
    assert run("slice", project, "-o", project.parent, "--name", name) == 0
    return project.parent / f"{name}.gcode.3mf"


def describe(project) -> dict:
    return Project(project).describe()


def boxes(path, plate=1) -> list[list[float]]:
    data = json.loads(zipfile.ZipFile(path).read(f"Metadata/plate_{plate}.json"))
    return [o["bbox"] for o in data["bbox_objects"] if o["name"] != "wipe_tower"]


def test_object_position_size_and_name(project):
    assert run("project-set", project, "--obj", "1:x=40;y=50;rotate_z=45;scale=0.5;name=small one",
               "--obj", "2:x=140;y=130;scale_z=2;printable=1") == 0  # fmt: skip
    first, second = describe(project)["objects"]
    assert first["name"] == "small one" and first["center_mm"] == pytest.approx([40, 50], abs=0.01)
    assert first["size_mm"] == pytest.approx([14.14, 14.14, 6], abs=0.01)
    assert second["size_mm"] == pytest.approx([20, 20, 24], abs=0.01)
    out = sliced(project)
    centres = sorted(((b[0] + b[2]) / 2, (b[1] + b[3]) / 2) for b in boxes(out))
    assert centres[0] == pytest.approx((40, 50), abs=0.6) and centres[1] == pytest.approx((140, 130), abs=0.6)
    assert gcode.info(out)["layers"] == 120


def test_unprintable_object_is_left_out(project):
    assert run("project-set", project, "--obj", "2:printable=0") == 0
    assert len(boxes(sliced(project))) == 1


def test_clone_delete_and_plates(project):
    assert run("project-set", project, "--obj", "2:sparse_infill_density=77%") == 0
    assert run("project-set", project, "--clone", "2:2", "--add-plate") == 0
    d = describe(project)
    assert [o["settings"].get("sparse_infill_density") for o in d["objects"]] == [None, "77%", "77%", "77%"]
    assert len(d["plates"]) == 2
    assert run("project-set", project, "--delete", "1", "--obj", "4:plate=2;x=90;y=90",
               "--plate-set", "2:name=second;bed_type=smooth;print_sequence=object") == 0  # fmt: skip
    d = describe(project)
    assert [o["plate"] for o in d["objects"]] == [1, 1, 2]
    assert d["objects"][2]["center_mm"] == pytest.approx([90, 90], abs=0.01)
    assert run("project", project, "--arrange", "-o", project.parent, "--name", "q") == 0
    out = sliced(project.parent / "q.3mf")
    assert gcode.plates(out)
    # Slicing one plate gives that plate only, with its own bed type.
    assert run("slice", project, "--plate", 2, "-o", project.parent, "--name", "two") == 0
    two = project.parent / "two.gcode.3mf"
    assert gcode.plates(two) == [2]
    assert "; curr_bed_type = High Temp Plate" in gcode_of(two, 2)


def test_empty_plates_are_skipped(project, capsys):
    """The app skips empty plates; the engine refuses the whole project."""
    assert run("project-set", project, "--add-plate") == 0
    assert run("project-set", project, "--add-plate") == 0
    assert run("project-set", project, "--add-plate") == 0
    assert run("project-set", project, "--obj", "2:plate=3;x=50;y=60") == 0
    capsys.readouterr()
    assert run("--json", "slice", project, "-o", project.parent, "--name", "s") == 0
    data = json.loads(capsys.readouterr().out)
    assert data["plates"] == 2 and "3 → 2" in data["notes"][0]
    ((x0, y0, x1, y1),) = boxes(project.parent / "s.gcode.3mf", 2)
    assert ((x0 + x1) / 2, (y0 + y1) / 2) == pytest.approx((50, 60), abs=0.6)
    assert run("slice", project, "-o", project.parent, "--name", "one", "--plate", 2) == 1
    assert run("slice", project, "-o", project.parent, "--name", "one", "--plate", 3) == 0
    assert len(describe(project)["plates"]) == 4  # the project itself stays as it is
    assert run("project-set", project, "--delete-plate", "3") == 1  # not empty
    assert run("project-set", project, "--delete-plate", "2,4") == 0
    d = describe(project)
    assert [p["objects"] for p in d["plates"]] == [1, 1]
    assert d["objects"][1]["center_mm"] == pytest.approx([50, 60], abs=0.01)


def test_modifier_negative_and_blocker(project):
    plain = gcode.info(sliced(project, "plain"))["filament_g"]
    assert run("part-add", project, "--obj", 1, "--type", "negative", "--box", "16x16x40") == 0
    holed = gcode.info(sliced(project, "holed"))["filament_g"]
    assert holed < plain
    assert run("part-add", project, "--obj", 2, "--type", "modifier", "--box", "10x10x20", "--set",
               "sparse_infill_density=100%", "--at", "5,5,6") == 0  # fmt: skip
    assert run("part-add", project, "--obj", 2, "--type", "blocker", "--sphere", "4") == 0
    denser = gcode.info(sliced(project, "denser"))["filament_g"]
    assert denser > holed
    parts = describe(project)["objects"][1]["parts"]
    assert [p["type"] for p in parts] == ["part", "modifier", "blocker"]
    assert run("part-remove", project, "--obj", 2, "--part", 2) == 0
    assert gcode.info(sliced(project, "back"))["filament_g"] == pytest.approx(holed, abs=0.03)


def test_text_part_in_a_second_colour(project):
    assert run("part-add", project, "--obj", 1, "--type", "part", "--text", "Hi", "--size", 6, "--depth", 1,
               "--at", "10,10,12.5", "--filament", 2) == 0  # fmt: skip
    text = gcode_of(sliced(project))
    top = [x for x in gcode.layers(project.parent / "s.gcode.3mf") if x.z > 12.1]
    assert top and re.search(r"^T1", text, re.M)


def test_height_range(project):
    assert run("height-range", project, "--obj", 1, "--from", 4, "--to", 8, "--set", "sparse_infill_density=100%",
               "--set", "wall_loops=6") == 0  # fmt: skip
    assert run("height-range", project, "--obj", 1, "--from", 6, "--to", 9, "--set", "wall_loops=1") == 1  # overlaps
    by_z = {round(x.z, 2): x.features() for x in gcode.layers(sliced(project))}
    assert by_z[6.0]["Inner wall"] > 1.5 * by_z[2.0]["Inner wall"]
    assert run("height-range", project, "--obj", 1, "--clear") == 0
    assert describe(project)["objects"][0]["height_ranges"] == []


def test_variable_layer_height(project):
    assert run("project-set", project, "--delete", "2") == 0
    assert run("layer-height", project, "--obj", 1, "0-4=0.28", "8-12=0.08") == 0
    heights = {round(x.z, 1): x.height for x in gcode.layers(sliced(project))}
    assert max(h for z, h in heights.items() if 1 < z < 3) == pytest.approx(0.28, abs=0.021)
    assert min(h for z, h in heights.items() if z > 10) == pytest.approx(0.08, abs=0.011)
    assert run("layer-height", project, "--obj", 1, "0-4=0.9") == 1


def test_layer_events(project):
    assert (
        run("layer-event", project, "--pause-at", 3, "--gcode-at", r"5:M117 hello\nM400", "--filament-at", "7:2") == 0
    )
    assert [e["type"] for e in describe(project)["layer_events"]] == ["pause", "gcode", "filament"]
    out = sliced(project)
    text = gcode_of(out)
    assert "M117 hello\nM400" in text
    events = {round(x.z, 1): x.events for x in gcode.layers(out)}
    near = lambda z: [e for k, v in events.items() if abs(k - z) < 0.25 for e in v]  # noqa: E731
    assert "pause" in near(3) and "gcode" in near(5) and "filament 1" in near(7)
    assert run("layer-event", project, "--clear") == 0
    assert describe(project)["layer_events"] == []


def test_paint(project):
    plain = sliced(project, "plain")
    assert run("paint", project, "color", "--obj", 1, "--filament", 2, "--z", "6-12") == 0
    out = sliced(project, "col")
    changes = [x.z for x in gcode.layers(out) if any(e.startswith("filament") for e in x.events)]
    assert changes and min(changes) == pytest.approx(6.2, abs=0.25)  # the painted edge is exactly at 6 mm
    assert run("paint", project, "fuzzy", "--obj", 2, "--facing", "side") == 0
    rough = sliced(project, "fuzzy")
    moves = lambda f: sum(len(x.moves) for x in gcode.layers(f))  # noqa: E731
    assert moves(rough) - moves(out) > moves(plain)
    assert describe(project)["objects"][1]["painted"] == ["fuzzy_skin"]
    assert run("paint", project, "fuzzy", "--obj", 2, "--clear") == 0
    assert describe(project)["objects"][1]["painted"] == []


def test_painted_support(tmp_path):
    """A table: support only where painted."""
    from bambu_cli import solid

    table = solid.shape("box", [40, 20, 3]).translate((0, 0, 11.5)) + solid.shape("box", [6, 20, 10]).translate(
        (0, 0, 5)
    )
    solid.save(table, tmp_path / "t.stl")
    assert run("project", tmp_path / "t.stl", "-o", tmp_path, "--no-app-defaults", "--no-orient", "--name", "t",
               "--set", "enable_support=1", "--set", "support_type=normal(manual)") == 0  # fmt: skip
    p = tmp_path / "t.3mf"

    def support(name):
        return sum(v for x in gcode.layers(sliced(p, name)) for k, v in x.features().items() if k.startswith("Support"))

    assert support("none") == 0
    assert run("paint", p, "support", "--obj", 1, "--facing", "down", "--box", "0,0,5,15,20,11") == 0
    one_side = support("one")
    assert one_side > 100
    assert run("paint", p, "support", "--obj", 1, "--facing", "down", "--z", "5-11") == 0
    assert support("both") > 1.6 * one_side


def test_failed_edit_changes_nothing(project):
    before = project.read_bytes()
    assert run("project-set", project, "--set", "wall_loops=9", "--obj", "7:x=3") == 1
    assert project.read_bytes() == before


def test_project_info_text(project, capsys):
    capsys.readouterr()
    assert run("project-info", project) == 0
    text = capsys.readouterr().out
    assert "plate 1: 2 object(s)" in text and "object 2: a.stl  20×20×12 mm" in text
    assert config_of(project)["filament_colour"] == ["#FFFFFF", "#FF0000"]
