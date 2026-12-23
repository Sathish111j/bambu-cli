"""A pretend Bambu printer on localhost: MQTT, FTPS and camera over real TLS sockets."""

import contextlib
import json
import socket
import ssl
import struct
import subprocess
import threading
from pathlib import Path

CODE = "12345678"


def make_cert(folder: Path) -> Path:
    pem = folder / "cert.pem"
    key, crt = folder / "k.pem", folder / "c.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-out", crt, "-days",
                    "2", "-subj", "/CN=fake"], check=True, capture_output=True)  # fmt: skip
    pem.write_bytes(key.read_bytes() + crt.read_bytes())
    return pem


class FakePrinter:
    def __init__(self, pem: Path, serial: str):
        self.serial = serial
        self.commands: list[dict] = []
        self.files: dict[str, bytes] = {}
        self.refuse: set[str] = set()
        self.silent = False
        self.state = {"command": "push_status", "gcode_state": "IDLE", "nozzle_temper": 25.0, "bed_temper": 24,
                      "nozzle_diameter": "0.4", "spd_lvl": 2, "mc_percent": 0}  # fmt: skip
        self.frame = b"\xff\xd8 picture \xff\xd9"
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.maximum_version = ssl.TLSVersion.TLSv1_2  # like the printers
        self.ctx.load_cert_chain(pem)
        self._listeners = []
        self.mqtt_port = self._serve(self._mqtt)
        self.ftp_port = self._serve(self._ftp)
        self.camera_port = self._serve(self._camera)

    def _serve(self, handler) -> int:
        srv = socket.create_server(("127.0.0.1", 0))
        self._listeners.append(srv)

        def loop():
            while True:
                try:
                    conn, _ = srv.accept()
                except OSError:
                    return
                threading.Thread(target=self._guard, args=(handler, conn), daemon=True).start()

        threading.Thread(target=loop, daemon=True).start()
        return srv.getsockname()[1]

    def _guard(self, handler, conn):
        with contextlib.suppress(OSError, EOFError), self.ctx.wrap_socket(conn, server_side=True) as tls:
            handler(tls)

    def close(self):
        for s in self._listeners:
            s.close()

    @staticmethod
    def _exact(s, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            part = s.recv(n - len(buf))
            if not part:
                raise EOFError
            buf += part
        return buf

    # ---- MQTT 3.1.1, just enough

    def _mqtt(self, s):
        def publish(payload: dict):
            topic = f"device/{self.serial}/report".encode()
            body = struct.pack(">H", len(topic)) + topic + json.dumps(payload).encode()
            size, rest = b"", len(body)
            while True:
                rest, low = rest >> 7, rest & 0x7F
                size += bytes([low | (0x80 if rest else 0)])
                if not rest:
                    break
            s.sendall(b"\x30" + size + body)

        while True:
            kind = self._exact(s, 1)[0] >> 4
            size = shift = 0
            while True:
                b = self._exact(s, 1)[0]
                size |= (b & 0x7F) << shift
                shift += 7
                if not b & 0x80:
                    break
            body = self._exact(s, size)
            if kind == 1:  # CONNECT
                good = body.endswith(struct.pack(">H", len(CODE)) + CODE.encode())
                s.sendall(b"\x20\x02\x00" + (b"\x00" if good else b"\x05"))
            elif kind == 8:
                s.sendall(b"\x90\x03" + body[:2] + b"\x00")
            elif kind == 12:
                s.sendall(b"\xd0\x00")
            elif kind == 14:
                return
            elif kind == 3:
                n = struct.unpack(">H", body[:2])[0]
                assert body[2 : 2 + n].decode() == f"device/{self.serial}/request"
                self._command(json.loads(body[2 + n :]), publish)

    def _command(self, message: dict, publish):
        [(section, body)] = message.items()
        self.commands.append({section: {k: v for k, v in body.items() if k != "sequence_id"}})
        if body["command"] == "pushall":
            half = dict(list(self.state.items())[:1])
            publish({"print": {**half, "wifi_signal": "-40dBm"}})  # P1/A1 send partial reports first
            publish({"print": self.state})
        elif body["command"] == "get_version":
            publish({"info": {"command": "get_version", "module": [{"name": "ota", "sw_ver": "01.08.00.00"}]}})
        elif not self.silent:
            bad = body["command"] in self.refuse
            answer = {"result": "failed", "reason": "not now"} if bad else {"result": "success"}
            publish({section: {"command": body["command"], "sequence_id": body["sequence_id"], **answer}})

    def sent(self, command: str) -> dict:
        return next(b for m in reversed(self.commands) for b in m.values() if b["command"] == command)

    # ---- implicit FTPS

    def _ftp(self, s):
        def say(text):
            s.sendall(text.encode() + b"\r\n")

        lines = s.makefile("rb")
        say("220 ready")
        data = None

        def channel():
            conn, _ = data.accept()
            tls = self.ctx.wrap_socket(conn, server_side=True)
            assert tls.session_reused  # the printers insist on this
            return tls

        while line := lines.readline():
            cmd, _, arg = line.decode().strip().partition(" ")
            if cmd == "USER":
                say("331 password")
            elif cmd == "PASS":
                say("230 ok" if arg == CODE else "530 wrong password")
            elif cmd in ("PBSZ", "PROT", "TYPE"):
                say("200 ok")
            elif cmd == "EPSV":
                say("500 no")
            elif cmd == "PASV":
                data = socket.create_server(("127.0.0.1", 0))
                port = data.getsockname()[1]
                say(f"227 Entering Passive Mode (127,0,0,1,{port >> 8},{port & 255})")
            elif cmd == "STOR":
                say("150 go")
                conn, got = channel(), b""
                while part := conn.recv(65536):
                    got += part
                conn.close()
                self.files[arg] = got
                say("226 done")
            elif cmd in ("RETR", "NLST"):
                if cmd == "RETR" and arg not in self.files:
                    say("550 no such file")
                    continue
                say("150 go")
                conn = channel()
                conn.sendall(self.files[arg] if cmd == "RETR" else "".join(f"{n}\r\n" for n in self.files).encode())
                conn.unwrap()
                conn.close()
                say("226 done")
            elif cmd == "DELE":
                say("250 ok" if self.files.pop(arg, None) is not None else "550 no such file")
            elif cmd == "QUIT":
                say("221 bye")
                return
            else:
                say("502 unknown")

    def _camera(self, s):
        auth = self._exact(s, 80)
        if auth[48 : 48 + len(CODE)].decode() == CODE:
            s.sendall(struct.pack("<IIII", len(self.frame), 0, 1, 0) + self.frame)
