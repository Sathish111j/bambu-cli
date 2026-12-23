"""Talk to a Bambu Lab printer over the local network (LAN mode / Developer Mode).

Command payloads follow Bambu Studio's own source (DeviceManager.cpp, DeviceCore/), the transport the
community documentation (OpenBambuAPI):
  * MQTT over TLS on port 8883, user "bblp", password = access code.
    Reports arrive on  device/<serial>/report, commands go to device/<serial>/request.
  * Implicit FTPS on port 990 (same credentials) for uploading / listing files.
  * A1 / P1 camera: TLS socket on port 6000 streaming JPEG frames.

NOTE: written against the documented protocol; not yet tested on a real printer.
"""

from __future__ import annotations

import contextlib
import ftplib
import json
import select
import socket
import ssl
import struct
import threading
import time
from dataclasses import dataclass
from pathlib import Path

USERNAME = "bblp"
MQTT_PORT = 8883
FTPS_PORT = 990
CAMERA_PORT = 6000
DISCOVERY_PORTS = (2021, 1990)  # printers announce themselves here every few seconds

SPEED_LEVELS = {"silent": 1, "standard": 2, "sport": 3, "ludicrous": 4}

# Human-readable names for the gcode_state field.
STATES = {
    "IDLE": "idle",
    "PREPARE": "preparing",
    "RUNNING": "printing",
    "PAUSE": "paused",
    "FINISH": "finished",
    "FAILED": "failed",
    "SLICING": "slicing",
}


# First characters of the serial number -> model (sn_prefix in Bambu Studio's printers/*.json).
SERIAL_MODELS = {
    "00M": "Bambu Lab X1 Carbon", "00W": "Bambu Lab X1", "01S": "Bambu Lab P1P", "01P": "Bambu Lab P1S",
    "03W": "Bambu Lab X1E", "030": "Bambu Lab A1 mini", "039": "Bambu Lab A1", "22E": "Bambu Lab P2S",
    "20P": "Bambu Lab X2D", "26A": "Bambu Lab A2L", "093": "Bambu Lab H2S", "094": "Bambu Lab H2D",
    "239": "Bambu Lab H2D Pro", "31B": "Bambu Lab H2C", "32X": "Bambu Lab H3C", "331": "Bambu Lab P3C",
}  # fmt: skip

# On/off options of the app's Device page: section, command, field.
OPTIONS = {
    "auto-recovery": ("print", "print_option", "auto_recovery"),  # continue after a step loss
    "sound": ("print", "print_option", "sound_enable"),
    "auto-refill": ("print", "print_option", "auto_switch_filament"),  # next AMS spool when one runs out
    "tangle-detection": ("print", "print_option", "filament_tangle_detect"),
    "air-print-detection": ("print", "print_option", "air_print_detect"),
    "nozzle-clump-detection": ("print", "print_option", "nozzle_blob_detect"),
    "first-layer-inspection": ("xcam", "xcam_control_set", "first_layer_inspector"),
    "spaghetti-detection": ("xcam", "xcam_control_set", "spaghetti_detector"),
    "plate-detection": ("xcam", "xcam_control_set", "buildplate_marker_detector"),
    "video-recording": ("camera", "ipcam_record_set", "control"),
    "timelapse": ("camera", "ipcam_timelapse", "control"),
}
CALIBRATIONS = {"lidar": 0, "bed-leveling": 1, "vibration": 2, "motor-noise": 3, "nozzle-offset": 4, "high-temp-bed": 5,
                "nozzle-clumping": 6}  # bit numbers  # fmt: skip
FANS = {"part": 1, "aux": 2, "chamber": 3}
AXIS_SPEED = {"x": 3000, "y": 3000, "z": 900}
BUSY = ("RUNNING", "PAUSE", "PREPARE", "SLICING")


class PrinterError(Exception):
    """A printer couldn't be reached or refused something."""


@dataclass
class PrinterConfig:
    ip: str
    serial: str
    access_code: str
    name: str = "printer"

    @property
    def model(self) -> str | None:
        return SERIAL_MODELS.get(self.serial[:3])


def _tls_context() -> ssl.SSLContext:
    # The printer uses a self-signed certificate issued by Bambu; we trust the LAN device.
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


# --------------------------------------------------------------------------- MQTT


class Mqtt:
    """Minimal request/report client. Use as a context manager."""

    def __init__(self, cfg: PrinterConfig, timeout: float = 10):
        try:
            import paho.mqtt.client as mqtt
        except ImportError as e:  # pragma: no cover
            raise PrinterError("paho-mqtt is missing; reinstall bambu-cli") from e
        self.cfg = cfg
        self.timeout = timeout
        self.state: dict = {}
        self.versions: list[dict] = []
        self._got_report = threading.Event()
        self._got_versions = threading.Event()
        self._replies: dict[str, dict] = {}
        self._reply = threading.Condition()
        self._connected = threading.Event()
        self._rc = None
        self._seq = int(time.time()) % 100000
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"bambu-cli-{self._seq}")
        self.client.username_pw_set(USERNAME, cfg.access_code)
        self.client.tls_set_context(_tls_context())
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message

    @property
    def report_topic(self) -> str:
        return f"device/{self.cfg.serial}/report"

    @property
    def request_topic(self) -> str:
        return f"device/{self.cfg.serial}/request"

    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        self._rc = reason_code
        if not reason_code.is_failure:
            client.subscribe(self.report_topic)
        self._connected.set()

    def _on_message(self, client, userdata, msg):
        try:
            data = json.loads(msg.payload)
        except ValueError:
            return
        if not isinstance(data, dict):
            return
        body = next((v for v in data.values() if isinstance(v, dict)), {})
        if "result" in body and body.get("sequence_id"):  # the printer's answer to one of our commands
            with self._reply:
                self._replies[str(body["sequence_id"])] = body
                self._reply.notify_all()
        report = data.get("print")
        if isinstance(report, dict) and report.get("command", "push_status") == "push_status":
            # P1/A1 send partial updates; merge so self.state is always complete.
            self.state.update(report)
            if "gcode_state" in self.state:
                self._got_report.set()
        if isinstance(data.get("info"), dict) and "module" in data["info"]:
            self.versions = data["info"]["module"]
            self._got_versions.set()

    def __enter__(self):
        try:
            self.client.connect(self.cfg.ip, MQTT_PORT, keepalive=30)
        except OSError as e:
            raise PrinterError(
                f"Cannot reach printer at {self.cfg.ip}:{MQTT_PORT} ({e}). "
                "Is it on, on the same network, with LAN mode enabled?"
            ) from e
        self.client.loop_start()
        if not self._connected.wait(self.timeout):
            self.__exit__()
            raise PrinterError("Timed out connecting to the printer")
        if self._rc is not None and self._rc.is_failure:
            self.__exit__()
            raise PrinterError(f"Printer refused the connection ({self._rc}). Check the access code.")
        return self

    def __exit__(self, *exc):
        self.client.disconnect()
        self.client.loop_stop()

    def _next_seq(self) -> str:
        self._seq += 1
        return str(self._seq)

    def send(self, section: str, command: str, *, reply_within: float = 3, **fields) -> bool:
        """Send a command. True if the printer confirmed it, False if it said nothing in time;
        raises when it refused."""
        seq = self._next_seq()
        payload = {section: {"sequence_id": seq, "command": command, **fields}}
        info = self.client.publish(self.request_topic, json.dumps(payload), qos=0)
        try:
            info.wait_for_publish(self.timeout)
            sent = info.is_published()
        except (RuntimeError, ValueError) as e:
            raise PrinterError(f"Couldn't send {command!r} to the printer: {e}") from e
        if not sent:
            raise PrinterError(f"Couldn't send {command!r} to the printer (connection lost)")
        if not reply_within:
            return False
        with self._reply:
            self._reply.wait_for(lambda: seq in self._replies, reply_within)
            answer = self._replies.pop(seq, None)
        if answer is None:
            return False
        if str(answer.get("result", "")).lower() in ("fail", "failed", "failure"):
            raise PrinterError(f"The printer refused {command!r}: {answer.get('reason') or 'no reason given'}")
        return True

    def refresh(self) -> dict:
        """Ask for a full status report and wait for it. (Ask rarely: it's heavy work for A1/P1 printers;
        between requests `state` keeps following the updates they send by themselves.)"""
        self._got_report.clear()
        self.send("pushing", "pushall", reply_within=0, version=1, push_target=1)
        if not self._got_report.wait(self.timeout):
            raise PrinterError("Printer did not send a status report")
        time.sleep(0.5)  # let follow-up partial reports arrive
        return dict(self.state)

    def get_versions(self) -> list[dict]:
        self._got_versions.clear()
        self.send("info", "get_version", reply_within=0)
        if not self._got_versions.wait(self.timeout):
            raise PrinterError("Printer did not report its versions")
        return self.versions

    # ---- commands -------------------------------------------------------------
    def pause(self):
        return self.send("print", "pause", param="")

    def resume(self):
        return self.send("print", "resume", param="")

    def stop(self):
        return self.send("print", "stop", param="")

    def gcode(self, lines: str):
        return self.send("print", "gcode_line", param=lines.rstrip("\n") + "\n")

    def speed(self, level: str):
        return self.send("print", "print_speed", param=str(SPEED_LEVELS[level]))

    def light(self, on: bool, node: str = "chamber_light"):
        return self.send(
            "system",
            "ledctrl",
            led_node=node,
            led_mode="on" if on else "off",
            led_on_time=500,
            led_off_time=500,
            loop_times=0,
            interval_time=0,
        )

    def home(self):
        return self.gcode("G28")

    def jog(self, axis: str, distance: float, speed: int | None = None):
        """Move one axis with the end stops respected (as the app's arrow buttons do)."""
        f = speed or AXIS_SPEED[axis]
        return self.gcode(
            f"M211 S\nM211 X1 Y1 Z1\nM1002 push_ref_mode\nG91\nG1 {axis.upper()}{distance:.1f} F{f}\n"
            "M1002 pop_ref_mode\nM211 R"
        )

    def extrude(self, length: float):
        return self.gcode(f"M83\nG0 E{length:.1f} F900")

    def fan(self, which: str, percent: int):
        return self.gcode(f"M106 P{FANS[which]} S{round(percent * 255 / 100)}")

    def load_filament(self, tray: int | None, temp: int):
        """Feed from an AMS tray (0-based over all units)."""
        now = round(float(self.state.get("nozzle_temper", 0) or 0))
        if tray is None:  # unload
            return self.send("print", "ams_change_filament", target=255, slot_id=255, ams_id=0, curr_temp=temp,
                             tar_temp=temp)  # fmt: skip
        return self.send("print", "ams_change_filament", target=tray, ams_id=tray // 4, slot_id=tray % 4,
                         curr_temp=now, tar_temp=temp)  # fmt: skip

    def set_tray(
        self, tray: int | None, filament_id: str, setting_id: str, kind: str, colour: str, low: int, high: int
    ):
        """Tell the printer what's in an AMS tray (None = the external spool)."""
        ams, slot, tag = (255, 0, 254) if tray is None else (tray // 4, tray % 4, tray % 4)
        return self.send("print", "ams_filament_setting", ams_id=ams, slot_id=slot, tray_id=tag,
                         tray_info_idx=filament_id, setting_id=setting_id, tray_color=colour.lstrip("#").upper() + "FF",
                         nozzle_temp_min=low, nozzle_temp_max=high, tray_type=kind)  # fmt: skip

    def ams_control(self, action: str):
        return self.send("print", "ams_control", param=action)

    def read_rfid(self, tray: int):
        return self.gcode(f"M620 R{tray}")

    def calibrate(self, what: list[str]):
        return self.send("print", "calibration", option=sum(1 << CALIBRATIONS[w] for w in set(what)))

    def set_option(self, name: str, on: bool):
        section, command, key = OPTIONS[name]
        if section == "xcam":
            return self.send(section, command, module_name=key, control=on, enable=on, print_halt=True)
        if section == "camera":
            return self.send(section, command, control="enable" if on else "disable")
        extra = {"option": int(on)} if name == "auto-recovery" else {}
        return self.send(section, command, **{key: on}, **extra)

    def skip_objects(self, ids: list[int]):
        return self.send("print", "skip_objects", obj_list=ids)

    def clear_error(self):
        return self.send("print", "clean_print_error", subtask_id=str(self.state.get("subtask_id", "0")),
                         print_error=int(self.state.get("print_error", 0) or 0))  # fmt: skip

    def start_print(
        self,
        remote_name: str,
        *,
        plate: int = 1,
        bed_leveling: bool = True,
        timelapse: bool = False,
        use_ams: bool = False,
        flow_cali: bool = True,
        vibration_cali: bool = True,
        ams_mapping: list[int] | None = None,
        task_name: str | None = None,
    ):
        return self.send(
            "print",
            "project_file",
            reply_within=10,
            param=f"Metadata/plate_{plate}.gcode",
            url=f"file:///sdcard/{remote_name}",
            subtask_name=task_name or remote_name.rsplit("/", 1)[-1].removesuffix(".3mf").removesuffix(".gcode"),
            md5="",
            bed_type="auto",
            bed_leveling=bed_leveling,
            bed_levelling=bed_leveling,  # firmware variants use both spellings
            flow_cali=flow_cali,
            vibration_cali=vibration_cali,
            layer_inspect=False,
            timelapse=timelapse,
            use_ams=use_ams,
            ams_mapping=ams_mapping if ams_mapping is not None else ([0] if use_ams else []),
            profile_id="0",
            project_id="0",
            subtask_id="0",
            task_id="0",
        )


def describe(state: dict) -> dict:
    """Turn a raw report into the fields people care about."""

    def g(key, default=None):
        return state.get(key, default)

    remaining = g("mc_remaining_time")
    return {
        "state": STATES.get(g("gcode_state", ""), g("gcode_state")),
        "job": g("subtask_name") or g("gcode_file"),
        "progress_pct": g("mc_percent"),
        "layer": f"{g('layer_num')}/{g('total_layer_num')}" if g("total_layer_num") else None,
        "remaining_min": remaining,
        "nozzle_c": _temp(g("nozzle_temper"), g("nozzle_target_temper")),
        "bed_c": _temp(g("bed_temper"), g("bed_target_temper")),
        "speed": {v: k for k, v in SPEED_LEVELS.items()}.get(int(g("spd_lvl", 0) or 0)),
        "fan_part_pct": _fan(g("cooling_fan_speed")),
        "wifi": g("wifi_signal"),
        "filament_in_use": _tray_name(g("ams", {}).get("tray_now")),
        "error_code": f"{int(g('print_error')):08X}" if g("print_error") else None,
        "hms_alerts": [h for h in g("hms", [])] or None,
    }


def _tray_name(raw) -> str | None:
    try:
        tray = int(raw)
    except (TypeError, ValueError):
        return None
    if tray == 254:
        return "external spool"
    return f"AMS {tray // 4 + 1} slot {tray % 4 + 1}" if 0 <= tray < 64 else None


def trays(state: dict) -> list[dict]:
    """What's loaded in the AMS slots and on the external spool."""
    rows = []
    for unit in (state.get("ams") or {}).get("ams", []):
        for slot in unit.get("tray", []):
            number = int(unit.get("id", 0)) * 4 + int(slot.get("id", 0))
            loaded = bool(slot.get("tray_type"))
            rows.append(
                {
                    "tray": number + 1,
                    "ams": int(unit.get("id", 0)) + 1,
                    "slot": int(slot.get("id", 0)) + 1,
                    "type": slot.get("tray_type") or None,
                    "name": slot.get("tray_sub_brands") or None,
                    "color": f"#{slot['tray_color'][:6]}" if loaded and slot.get("tray_color") else None,
                    "remaining_pct": slot.get("remain") if (slot.get("remain") or -1) >= 0 else None,
                    "humidity": unit.get("humidity"),
                }
            )
    outside = state.get("vt_tray") or {}
    if outside.get("tray_type"):
        rows.append({"tray": "external", "type": outside["tray_type"], "name": outside.get("tray_sub_brands") or None,
                     "color": f"#{str(outside.get('tray_color', ''))[:6]}"})  # fmt: skip
    return rows


def match_trays(filaments: list[dict], loaded: list[dict]) -> list[int]:
    """Choose an AMS tray per used filament like the app does: same material, closest colour.
    Returns Bambu's mapping: one entry per project filament, 0-based tray or -1 if unused."""

    def rgb(c: str | None) -> tuple[int, ...]:
        raw = (c or "#000000").lstrip("#")
        return tuple(int(raw[i : i + 2], 16) for i in (0, 2, 4))

    slots = [t for t in loaded if isinstance(t["tray"], int) and t["type"]]
    mapping = [-1] * max((f["id"] for f in filaments), default=0)
    for f in filaments:
        same = [t for t in slots if t["type"].upper() == f["type"].upper()]
        if not same:
            raise PrinterError(f"No AMS tray holds {f['type']} for filament {f['id']}; load it or give --ams-map")
        best = min(same, key=lambda t: sum((a - b) ** 2 for a, b in zip(rgb(t["color"]), rgb(f["color"]), strict=True)))
        mapping[f["id"] - 1] = best["tray"] - 1
    return mapping


def _temp(cur, target):
    if cur is None:
        return None
    return f"{float(cur):.0f}" + (f" → {float(target):.0f}" if target else "")


def _fan(raw):
    try:  # reported as 0-15
        return round(int(raw) / 15 * 100)
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- FTPS


class _ImplicitFTPS(ftplib.FTP_TLS):
    """ftplib only does explicit TLS; Bambu printers use implicit TLS on port 990 and
    require the data connection to reuse the control connection's TLS session."""

    def __init__(self, *a, **kw):
        super().__init__(*a, context=_tls_context(), **kw)
        self._sock = None

    @property
    def sock(self):
        return self._sock

    @sock.setter
    def sock(self, value):
        if value is not None and not isinstance(value, ssl.SSLSocket):
            value = self.context.wrap_socket(value)
        self._sock = value

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(conn, server_hostname=self.host, session=self.sock.session)
        return conn, size

    def storbinary(self, cmd, fp, blocksize=8192, callback=None, rest=None):
        """Like ftplib's, but tolerates printers that drop the data connection without a TLS goodbye."""
        self.voidcmd("TYPE I")
        conn = self.transfercmd(cmd, rest)
        try:
            while buf := fp.read(blocksize):
                conn.sendall(buf)
                if callback:
                    callback(buf)
            if isinstance(conn, ssl.SSLSocket):
                conn.settimeout(3)
                with contextlib.suppress(OSError):
                    conn.unwrap()
        finally:
            conn.close()
        return self.voidresp()


@contextlib.contextmanager
def _session(cfg: PrinterConfig, doing: str):
    ftp = _ftp(cfg)
    try:
        yield ftp
    except ftplib.error_perm as e:
        raise PrinterError(f"{doing} failed: the printer answered {e}") from e
    except ftplib.all_errors as e:
        raise PrinterError(f"{doing} failed: {e}") from e
    finally:
        try:
            ftp.quit()
        except Exception:
            ftp.close()


def _ftp(cfg: PrinterConfig) -> _ImplicitFTPS:
    ftp = _ImplicitFTPS()
    try:
        ftp.connect(cfg.ip, FTPS_PORT, timeout=15)
        ftp.login(USERNAME, cfg.access_code)
        ftp.prot_p()
    except (OSError, ftplib.Error) as e:
        raise PrinterError(f"FTPS connection to {cfg.ip}:{FTPS_PORT} failed: {e}") from e
    return ftp


def upload(cfg: PrinterConfig, local: Path, remote_name: str | None = None, progress=None) -> str:
    if not local.is_file():
        raise PrinterError(f"File not found: {local}")
    remote_name = remote_name or local.name
    size = local.stat().st_size
    sent = 0

    def cb(chunk):
        nonlocal sent
        sent += len(chunk)
        if progress:
            progress(sent, size)

    with _session(cfg, f"Uploading {local.name}") as ftp, local.open("rb") as fh:
        ftp.storbinary(f"STOR {remote_name}", fh, blocksize=64 * 1024, callback=cb)
    return remote_name


def list_files(cfg: PrinterConfig, path: str = "/") -> list[str]:
    with _session(cfg, f"Listing {path}") as ftp:
        return sorted(ftp.nlst(path))


def delete_file(cfg: PrinterConfig, remote_name: str) -> None:
    with _session(cfg, f"Deleting {remote_name}") as ftp:
        ftp.delete(remote_name)


def download(cfg: PrinterConfig, remote_name: str, dest: Path) -> Path:
    partial = dest.with_name(dest.name + ".part")
    try:
        with _session(cfg, f"Downloading {remote_name}") as ftp, partial.open("wb") as fh:
            ftp.retrbinary(f"RETR {remote_name}", fh.write, blocksize=64 * 1024)
        partial.replace(dest)
    finally:
        partial.unlink(missing_ok=True)
    return dest


# --------------------------------------------------------------------------- camera


def snapshot(cfg: PrinterConfig, dest: Path, timeout: float = 10) -> Path:
    """Grab one JPEG frame from the A1/P1 camera stream (TLS, port 6000)."""
    auth = struct.pack("<IIII", 0x40, 0x3000, 0, 0)
    auth += USERNAME.encode().ljust(32, b"\0") + cfg.access_code.encode().ljust(32, b"\0")
    try:
        raw = socket.create_connection((cfg.ip, CAMERA_PORT), timeout=timeout)
        with _tls_context().wrap_socket(raw, server_hostname=cfg.ip) as s:
            s.sendall(auth)
            size = struct.unpack("<I", _recv_exact(s, 16)[:4])[0]
            if not 0 < size < 10_000_000:
                raise PrinterError("Unexpected camera frame header")
            frame = _recv_exact(s, size)
    except OSError as e:
        raise PrinterError(
            f"Camera at {cfg.ip}:{CAMERA_PORT} didn't answer ({e}). Only A1 and P1 printers have this camera port."
        ) from e
    if not frame.startswith(b"\xff\xd8"):
        raise PrinterError("Camera did not return a JPEG image")
    dest.write_bytes(frame)
    return dest


def _recv_exact(s, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = s.recv(n - len(buf))
        if not chunk:
            raise PrinterError("Camera connection closed")
        buf += chunk
    return buf


# --------------------------------------------------------------------------- finding printers


def discover(seconds: float = 6, ports: tuple[int, ...] = DISCOVERY_PORTS) -> list[dict]:
    """Listen for the announcements Bambu printers broadcast on the local network."""
    socks = []
    for port in ports:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):  # Bambu Studio may be listening too
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        try:
            s.bind(("", port))
        except OSError:
            s.close()
            continue
        with contextlib.suppress(OSError):
            group = socket.inet_aton("239.255.255.250") + socket.inet_aton("0.0.0.0")
            s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, group)
        socks.append(s)
    if not socks:
        raise PrinterError(f"Couldn't listen on UDP ports {', '.join(map(str, ports))}")
    found: dict[str, dict] = {}
    end = time.monotonic() + seconds
    try:
        while (left := end - time.monotonic()) > 0:
            for s in select.select(socks, [], [], left)[0]:
                data, (ip, _) = s.recvfrom(4096)
                row = parse_announcement(data.decode("utf-8", "replace"), ip)
                if row:
                    found[row["serial"]] = row
    finally:
        for s in socks:
            s.close()
    return sorted(found.values(), key=lambda r: r["name"] or "")


def parse_announcement(text: str, sender: str) -> dict | None:
    headers = {}
    for line in text.splitlines()[1:]:
        key, sep, value = line.partition(":")
        if sep:
            headers[key.strip().lower()] = value.strip()
    if "bambulab" not in text.lower() or not headers.get("usn"):
        return None
    serial = headers["usn"]
    return {
        "name": headers.get("devname.bambu.com"),
        "ip": headers.get("location") or sender,
        "serial": serial,
        "model": SERIAL_MODELS.get(serial[:3]) or headers.get("devmodel.bambu.com"),
        "mode": headers.get("devconnect.bambu.com"),
    }
