"""Printer commands against a pretend printer on localhost (no real printer is ever contacted)."""

import json
import shutil
import socket
import threading
import zipfile

import pytest
from fake_printer import CODE, FakePrinter, make_cert
from helpers import HAVE_STUDIO, box

from bambu_cli import config, printer, profiles, slicer
from bambu_cli.cli import main

pytestmark = pytest.mark.skipif(not shutil.which("openssl"), reason="openssl not installed")
SERIAL = "0300DA000000001"  # 030 = A1 mini


def run(*args) -> int:
    return main([str(a) for a in args])


@pytest.fixture(scope="session")
def pem(tmp_path_factory):
    return make_cert(tmp_path_factory.mktemp("cert"))


@pytest.fixture
def fake(pem, monkeypatch):
    p = FakePrinter(pem, SERIAL)
    monkeypatch.setattr(printer, "MQTT_PORT", p.mqtt_port)
    monkeypatch.setattr(printer, "FTPS_PORT", p.ftp_port)
    monkeypatch.setattr(printer, "CAMERA_PORT", p.camera_port)
    config.add(printer.PrinterConfig(ip="127.0.0.1", serial=SERIAL, access_code=CODE, name="mini"))
    yield p
    p.close()


def test_status(fake, capsys):
    fake.state.update(gcode_state="RUNNING", mc_percent=42, layer_num=3, total_layer_num=90, nozzle_target_temper=220,
                      ams={"tray_now": "1"})  # fmt: skip
    assert run("--json", "status") == 0
    data = json.loads(capsys.readouterr().out)
    assert data["state"] == "printing" and data["layer"] == "3/90" and data["nozzle_c"] == "25 → 220"
    assert data["filament_in_use"] == "AMS 1 slot 2" and data["wifi"] == "-40dBm"  # partial reports are merged


def test_wrong_access_code(fake, capsys):
    config.add(printer.PrinterConfig(ip="127.0.0.1", serial=SERIAL, access_code="wrong", name="mini"))
    assert run("status") == 1
    assert "access code" in capsys.readouterr().err
    assert run("files") == 1


@pytest.mark.parametrize(
    ("args", "command", "fields"),
    [
        (["pause"], "pause", {"param": ""}),
        (["resume"], "resume", {"param": ""}),
        (["stop", "-y"], "stop", {"param": ""}),
        (["light", "on"], "ledctrl", {"led_node": "chamber_light", "led_mode": "on"}),
        (["speed", "sport"], "print_speed", {"param": "3"}),
        (["temp", "--nozzle", "200", "--bed", "0"], "gcode_line", {"param": "M104 S200\nM140 S0\n"}),
        (["fan", "part", "50"], "gcode_line", {"param": "M106 P1 S128\n"}),
        (["home", "-y"], "gcode_line", {"param": "G28\n"}),
        (["ams", "load", "6", "-y"], "ams_change_filament", {"target": 5, "ams_id": 1, "slot_id": 1, "tar_temp": 220}),
        (["ams", "unload", "-y"], "ams_change_filament", {"target": 255}),
        (["ams", "control", "resume"], "ams_control", {"param": "resume"}),
        (["calibrate-printer", "bed-leveling", "vibration", "-y"], "calibration", {"option": 6}),
        (["option", "sound", "off"], "print_option", {"sound_enable": False}),
        (["option", "spaghetti-detection", "on"], "xcam_control_set", {"module_name": "spaghetti_detector"}),
        (["skip", "11,12", "-y"], "skip_objects", {"obj_list": [11, 12]}),
        (["gcode", r"M400\nM106 S0", "-y"], "gcode_line", {"param": "M400\nM106 S0\n"}),
        (["raw", '{"print": {"command": "pause", "param": "x"}}', "-y"], "pause", {"param": "x"}),
    ],
)
def test_commands_reach_the_printer(fake, args, command, fields):
    assert run(*args) == 0
    body = fake.sent(command)
    assert {k: body[k] for k in fields} == fields


@pytest.mark.parametrize(
    "args",
    [["stop"], ["home"], ["jog", "--x", "5"], ["extrude", "5"], ["ams", "load", "1"], ["gcode", "G28"], ["skip", "1"],
     ["calibrate-printer"], ["delete", "a"], ["raw", '{"print": {"command": "stop"}}'], ["print-stored", "a.3mf"]],
)  # fmt: skip
def test_risky_commands_need_a_yes(fake, args):
    with pytest.raises(SystemExit) as e:
        run(*args)
    assert "refusing without --yes" in str(e.value) and fake.commands == []


@pytest.mark.parametrize("args", [["home", "-y"], ["jog", "--z", "5", "-y"], ["ams", "unload", "-y"],
                                  ["calibrate-printer", "-y"], ["print-stored", "a.3mf", "-y"]])  # fmt: skip
def test_nothing_moves_while_printing(fake, capsys, args):
    fake.state["gcode_state"] = "RUNNING"
    assert run(*args) == 1
    assert "busy" in capsys.readouterr().err
    assert [c for m in fake.commands for c in m] == ["pushing"]


def test_no_cold_extrusion_and_limits(fake, capsys):
    assert run("extrude", 10, "-y") == 1
    assert "heat it first" in capsys.readouterr().err
    for args in (["temp", "--nozzle", 900], ["temp", "--bed", 200], ["fan", "part", 150], ["jog", "--x", 500, "-y"]):
        with pytest.raises(SystemExit):
            run(*args)


def test_refusal_and_silence(fake, capsys):
    fake.refuse.add("print_speed")
    assert run("speed", "sport") == 1
    assert "refused 'print_speed': not now" in capsys.readouterr().err
    fake.silent = True
    assert run("pause") == 0
    assert "didn't confirm" in capsys.readouterr().out


def test_files(fake, tmp_path, capsys):
    f = tmp_path / "part one.gcode.3mf"
    f.write_bytes(bytes(range(256)) * 2000)
    assert run("upload", f) == 0
    assert fake.files == {"part one.gcode.3mf": f.read_bytes()}
    capsys.readouterr()
    assert run("--json", "files") == 0
    assert json.loads(capsys.readouterr().out) == ["part one.gcode.3mf"]
    assert run("download", "part one.gcode.3mf", "-o", tmp_path / "back") == 0
    assert (tmp_path / "back").read_bytes() == f.read_bytes()
    assert run("download", "nope", "-o", tmp_path / "nope") == 1 and not (tmp_path / "nope").exists()
    assert not (tmp_path / "nope.part").exists()
    assert run("delete", "part one.gcode.3mf", "-y") == 0 and fake.files == {}


def test_snapshot(fake, tmp_path):
    assert run("snapshot", "-o", tmp_path / "s.jpg") == 0
    assert (tmp_path / "s.jpg").read_bytes() == fake.frame


def test_ams(fake, capsys):
    fake.state["ams"] = {"ams": [{"id": "0", "humidity": "4", "tray": [
        {"id": "0", "tray_type": "PLA", "tray_color": "FFFFFFFF", "remain": 80},
        {"id": "1", "tray_type": "PLA", "tray_color": "FF1010FF", "remain": -1}, {"id": "2"}]}]}  # fmt: skip
    assert run("--json", "ams", "list") == 0
    rows = json.loads(capsys.readouterr().out)
    assert [(r["tray"], r["type"], r["color"]) for r in rows] == [(1, "PLA", "#FFFFFF"), (2, "PLA", "#FF1010"),
                                                                 (3, None, None)]  # fmt: skip
    used = [{"id": 1, "type": "PLA", "color": "#FF0000"}, {"id": 3, "type": "PLA", "color": "#EEEEEE"}]
    assert printer.match_trays(used, rows) == [1, -1, 0]
    with pytest.raises(printer.PrinterError):
        printer.match_trays([{"id": 1, "type": "PETG", "color": "#000000"}], rows)


@pytest.mark.skipif(not HAVE_STUDIO, reason="Bambu Studio not installed")
def test_ams_set_uses_the_preset(fake):
    assert run("ams", "set", 2, "PLA Basic", "--color", "#ff0000") == 0
    body = fake.sent("ams_filament_setting")
    assert body["tray_info_idx"] == "GFA00" and body["tray_color"] == "FF0000FF" and body["tray_type"] == "PLA"
    assert (body["ams_id"], body["tray_id"]) == (0, 1) and body["nozzle_temp_min"] < body["nozzle_temp_max"]


@pytest.mark.skipif(not HAVE_STUDIO, reason="Bambu Studio not installed")
class TestPrint:
    @pytest.fixture(autouse=True)
    def presets(self, no_user_presets):
        pass

    @pytest.fixture
    def sliced(self, tmp_path):
        assert run("slice", box(tmp_path / "a.stl", 20, 20, 2), "-o", tmp_path, "--no-app-defaults") == 0
        return tmp_path / "a.gcode.3mf"

    def test_starts_the_print(self, fake, sliced, capsys):
        capsys.readouterr()
        assert run("--json", "print", sliced, "-y") == 0
        assert json.loads(capsys.readouterr().out)["confirmed"] is True  # one JSON document
        assert fake.files["a.gcode.3mf"] == sliced.read_bytes()
        body = fake.sent("project_file")
        assert body["param"] == "Metadata/plate_1.gcode" and body["use_ams"] is False and body["ams_mapping"] == []

    def test_slices_models_first(self, fake, sliced, tmp_path, capsys):
        capsys.readouterr()
        assert run("--json", "print", tmp_path / "a.stl", "-o", tmp_path / "x", "--no-app-defaults", "-y") == 0
        json.loads(capsys.readouterr().out)
        assert "a.gcode.3mf" in fake.files

    def test_asks_first(self, fake, sliced):
        with pytest.raises(SystemExit) as e:
            run("print", sliced)
        assert "bed is clear" in str(e.value) and fake.files == {}
        assert not any("project_file" in str(c) for c in fake.commands)

    @pytest.mark.parametrize("problem", ["busy", "nozzle", "model", "old", "plate", "missing"])
    def test_refuses(self, fake, sliced, tmp_path, capsys, problem):
        args = ["print", sliced, "-y"]
        if problem == "busy":
            fake.state["gcode_state"] = "PAUSE"
        elif problem == "nozzle":
            fake.state["nozzle_diameter"] = "0.6"
        elif problem == "model":
            assert run("slice", tmp_path / "a.stl", "-o", tmp_path, "--no-app-defaults", "--printer", "P1S") == 0
        elif problem == "old":
            generic = profiles.resolve("machine", "Bambu Lab A1 mini 0.4 nozzle", includes=False)
            slicer.set_project_settings(sliced, {k: v for k, v in generic.items() if k.endswith("gcode")})
        elif problem == "plate":
            args += ["--plate", 3]
        else:
            args[1] = tmp_path / "nope.gcode.3mf"
        assert run(*args) == 1
        want = {"busy": "busy", "nozzle": "0.6 mm nozzle", "model": "sliced for Bambu Lab P1S", "old": "0.2.0",
                "plate": "no sliced plate 3", "missing": "not found"}  # fmt: skip
        assert want[problem] in capsys.readouterr().err
        assert fake.files == {}

    def test_two_colours_need_ams(self, fake, tmp_path, capsys):
        a = box(tmp_path / "a.stl", 20, 20, 2)
        assert run("slice", a, a, "-o", tmp_path, "--no-app-defaults", "--name", "two", "--filament", "PLA Basic",
                   "--filament", "PLA Basic", "--color", "#FFFFFF", "--color", "#FF0000",
                   "--obj", "2:filament=2") == 0  # fmt: skip
        two = tmp_path / "two.gcode.3mf"
        assert run("print", two, "-y") == 1
        assert "--ams" in capsys.readouterr().err
        fake.state["ams"] = {"ams": [{"id": "0", "tray": [
            {"id": "0", "tray_type": "PLA", "tray_color": "EE0000FF"},
            {"id": "3", "tray_type": "PLA", "tray_color": "FAFAFAFF"}]}]}  # fmt: skip
        assert run("print", two, "--ams", "-y") == 0
        assert fake.sent("project_file")["ams_mapping"] == [3, 0] and fake.sent("project_file")["use_ams"] is True
        assert run("print", two, "--ams-map", "2,1", "-y") == 0
        assert fake.sent("project_file")["ams_mapping"] == [1, 0]

    def test_skip_by_object_number(self, fake, sliced):
        info = zipfile.ZipFile(sliced).read("Metadata/slice_info.config").decode()
        assert run("skip", 1, "--file", sliced, "-y") == 0
        (number,) = fake.sent("skip_objects")["obj_list"]
        assert f'identify_id="{number}"' in info


def test_discover():
    text = ("NOTIFY * HTTP/1.1\r\nHost: 239.255.255.250:1990\r\nLocation: 192.168.1.9\r\n"
            "NT: urn:bambulab-com:device:3dprinter:1\r\nUSN: 0300DA000000001\r\nDevModel.bambu.com: N1\r\n"
            "DevName.bambu.com: Mini\r\nDevConnect.bambu.com: lan\r\n\r\n")  # fmt: skip
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    timer = threading.Timer(0.3, lambda: out.sendto(text.encode(), ("127.0.0.1", port)))
    timer.start()
    rows = printer.discover(1, (port,))
    out.close()
    assert rows == [
        {"name": "Mini", "ip": "192.168.1.9", "serial": SERIAL, "model": "Bambu Lab A1 mini", "mode": "lan"}
    ]
    assert printer.parse_announcement("NOTIFY * HTTP/1.1\r\nUSN: other", "1.2.3.4") is None


def test_saved_printers(capsys):
    assert run("printer", "add", "--ip", "1.2.3.4", "--serial", SERIAL.lower(), "--code", CODE, "--name", "one") == 0
    assert run("printer", "add", "--ip", "1.2.3.5", "--serial", "01P00A000000001", "--code", CODE, "--name", "two") == 0
    assert oct(config.CONFIG_FILE.stat().st_mode & 0o777) == "0o600"
    assert run("printer", "default", "one") == 0
    capsys.readouterr()
    assert run("--json", "printer", "list") == 0
    text = capsys.readouterr().out
    assert CODE not in text  # never print the access code
    assert [(r["name"], r["model"], r["default"]) for r in json.loads(text)] == [
        ("one", "Bambu Lab A1 mini", "yes"), ("two", "Bambu Lab P1S", None)]  # fmt: skip
    assert run("printer", "remove", "one") == 0
    assert run("printer", "remove", "one") == 1
    config.CONFIG_FILE.write_text("{broken")
    assert run("status") == 1
    assert "damaged" in capsys.readouterr().err
