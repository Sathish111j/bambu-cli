"""Preset resolution: includes, printer compatibility, sensible picks."""

import pytest

from bambu_cli import profiles

try:
    profiles.studio_binary()
    HAVE_STUDIO = True
except profiles.ProfileError:
    HAVE_STUDIO = False

pytestmark = pytest.mark.skipif(not HAVE_STUDIO, reason="Bambu Studio not installed")

A1M = "Bambu Lab A1 mini 0.4 nozzle"


def test_machine_includes_supply_the_real_start_gcode():
    """The printer's start/end/filament-change G-code lives in `include`d templates."""
    data = profiles.resolve("machine", A1M)
    template = profiles._raw("machine", f"{A1M} template machine_start_gcode")["machine_start_gcode"]
    assert data["machine_start_gcode"] == template
    assert "A1 mini" in data["machine_start_gcode"]
    assert "include" not in data


def test_includes_beat_the_parent_but_not_the_preset_itself():
    name = "Bambu PLA Basic @BBL P1S 0.4 nozzle"
    data, own = profiles.resolve("filament", name), profiles._raw("filament", name)
    assert len(data["filament_extruder_variant"]) == 2  # only the included template has both
    for key in ("filament_max_volumetric_speed", "filament_flow_ratio"):
        if key in own:
            assert data[key] == own[key]


@pytest.mark.parametrize(
    "query,expected",
    [
        ("A1 mini", A1M),
        ("A1", "Bambu Lab A1 0.4 nozzle"),
        ("A1 mini 0.6", "Bambu Lab A1 mini 0.6 nozzle"),
        ("P1S", "Bambu Lab P1S 0.4 nozzle"),
        ("X1 Carbon", "Bambu Lab X1 Carbon 0.4 nozzle"),
        ("H2D", "Bambu Lab H2D 0.4 nozzle"),
    ],
)
def test_pick_machine_defaults_to_the_04_nozzle(query, expected):
    assert profiles.pick("machine", query) == expected


@pytest.mark.parametrize("machine", [p.name for p in profiles.search("machine")] if HAVE_STUDIO else [])
def test_every_printer_gets_compatible_defaults(machine):
    for kind in ("process", "filament"):
        name = profiles.default_for(kind, machine)
        assert profiles.is_compatible(kind, name, machine), (kind, name)


def test_pick_accepts_full_model_names():
    assert profiles.pick("machine", "Bambu Lab A1 mini") == "Bambu Lab A1 mini 0.4 nozzle"
    assert profiles.pick("machine", "Bambu Lab P1S 0.6 nozzle") == "Bambu Lab P1S 0.6 nozzle"


def test_pick_respects_nozzle_size():
    assert "0.6 nozzle" in profiles.pick("process", "Standard", printer="Bambu Lab A1 mini 0.6 nozzle")


def test_pick_explains_incompatible_presets():
    with pytest.raises(profiles.ProfileError, match="isn't made for"):
        profiles.pick("process", "0.20mm Standard @BBL A1M", printer="Bambu Lab P1S 0.4 nozzle")
