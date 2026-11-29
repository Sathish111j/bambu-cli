"""Talk to a Bambu Lab printer over the local network (LAN mode / Developer Mode).

Protocols (community-documented, see OpenBambuAPI):
  * MQTT over TLS on port 8883, user "bblp", password = access code.
    Reports arrive on  device/<serial>/report, commands go to device/<serial>/request.
  * Implicit FTPS on port 990 (same credentials) for uploading / listing files.
  * A1 / P1 camera: TLS socket on port 6000 streaming JPEG frames.

NOTE: written against the documented protocol; not yet tested on a real printer.
"""

from __future__ import annotations

import ftplib
import json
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


class PrinterError(Exception):
    pass


@dataclass
class PrinterConfig:
    ip: str
    serial: str
    access_code: str
    name: str = "printer"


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
        self._got_report = threading.Event()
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
        if "print" in data:
            # P1/A1 send partial updates; merge so self.state is always complete.
            self.state.update(data["print"])
            self._got_report.set()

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
            raise PrinterError("Timed out connecting to the printer")
        if self._rc is not None and self._rc.is_failure:
            raise PrinterError(f"Printer refused the connection ({self._rc}). Check the access code.")
        return self

    def __exit__(self, *exc):
        self.client.loop_stop()
        self.client.disconnect()

    def _next_seq(self) -> str:
        self._seq += 1
        return str(self._seq)

    def send(self, section: str, command: str, **fields) -> None:
        payload = {section: {"sequence_id": self._next_seq(), "command": command, **fields}}
        info = self.client.publish(self.request_topic, json.dumps(payload))
        info.wait_for_publish(self.timeout)

    def refresh(self) -> dict:
        """Ask for a full status report and wait for it."""
        self._got_report.clear()
        self.send("pushing", "pushall", version=1, push_target=1)
        if not self._got_report.wait(self.timeout):
            raise PrinterError("Printer did not send a status report")
        time.sleep(0.5)  # let follow-up partial reports arrive
        return dict(self.state)

    # ---- commands -------------------------------------------------------------
    def pause(self):
        self.send("print", "pause")

    def resume(self):
        self.send("print", "resume")

    def stop(self):
        self.send("print", "stop")

    def gcode(self, lines: str):
        self.send("print", "gcode_line", param=lines.rstrip("\n") + "\n")

    def speed(self, level: str):
        self.send("print", "print_speed", param=str(SPEED_LEVELS[level]))

    def light(self, on: bool):
        self.send(
            "system",
            "ledctrl",
            led_node="chamber_light",
            led_mode="on" if on else "off",
            led_on_time=500,
            led_off_time=500,
            loop_times=0,
            interval_time=0,
        )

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
        self.send(
            "print",
            "project_file",
            param=f"Metadata/plate_{plate}.gcode",
            url=f"file:///sdcard/{remote_name}",
            subtask_name=task_name or remote_name.split(".")[0],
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
        "error_code": g("print_error") or None,
        "hms_alerts": [h for h in g("hms", [])] or None,
    }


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
    remote_name = remote_name or local.name
    size = local.stat().st_size
    sent = 0

    def cb(chunk):
        nonlocal sent
        sent += len(chunk)
        if progress:
            progress(sent, size)

    ftp = _ftp(cfg)
    try:
        with local.open("rb") as fh:
            ftp.storbinary(f"STOR {remote_name}", fh, blocksize=64 * 1024, callback=cb)
    finally:
        try:
            ftp.quit()
        except Exception:
            ftp.close()
    return remote_name


def list_files(cfg: PrinterConfig, path: str = "/") -> list[str]:
    ftp = _ftp(cfg)
    try:
        return sorted(ftp.nlst(path))
    finally:
        ftp.close()


def delete_file(cfg: PrinterConfig, remote_name: str) -> None:
    ftp = _ftp(cfg)
    try:
        ftp.delete(remote_name)
    finally:
        ftp.close()


# --------------------------------------------------------------------------- camera


def snapshot(cfg: PrinterConfig, dest: Path, timeout: float = 10) -> Path:
    """Grab one JPEG frame from the A1/P1 camera stream (TLS, port 6000)."""
    auth = struct.pack("<IIII", 0x40, 0x3000, 0, 0)
    auth += USERNAME.encode().ljust(32, b"\0") + cfg.access_code.encode().ljust(32, b"\0")
    raw = socket.create_connection((cfg.ip, CAMERA_PORT), timeout=timeout)
    with _tls_context().wrap_socket(raw, server_hostname=cfg.ip) as s:
        s.sendall(auth)
        header = _recv_exact(s, 16)
        size = struct.unpack("<I", header[:4])[0]
        if not 0 < size < 10_000_000:
            raise PrinterError("Unexpected camera frame header")
        frame = _recv_exact(s, size)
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
