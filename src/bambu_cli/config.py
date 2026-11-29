"""Printer connection details, stored in ~/.config/bambu-cli/printers.json (mode 600)."""

from __future__ import annotations

import json
import os
from pathlib import Path

from .printer import PrinterConfig, PrinterError

CONFIG_DIR = Path(os.environ.get("BAMBU_CLI_CONFIG", Path.home() / ".config/bambu-cli"))
CONFIG_FILE = CONFIG_DIR / "printers.json"


def _load() -> dict:
    if not CONFIG_FILE.exists():
        return {"default": None, "printers": {}}
    return json.loads(CONFIG_FILE.read_text())


def _save(data: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(json.dumps(data, indent=2))
    CONFIG_FILE.chmod(0o600)  # contains the printer access code


def add(cfg: PrinterConfig, make_default: bool = True) -> None:
    data = _load()
    data["printers"][cfg.name] = {"ip": cfg.ip, "serial": cfg.serial, "access_code": cfg.access_code}
    if make_default or not data.get("default"):
        data["default"] = cfg.name
    _save(data)


def remove(name: str) -> None:
    data = _load()
    data["printers"].pop(name, None)
    if data.get("default") == name:
        data["default"] = next(iter(data["printers"]), None)
    _save(data)


def get(name: str | None = None) -> PrinterConfig:
    data = _load()
    name = name or data.get("default")
    if not name or name not in data["printers"]:
        raise PrinterError(
            "No printer configured. Run: bambu printer add --ip <IP> --serial <SERIAL> --code <ACCESS CODE>"
        )
    p = data["printers"][name]
    return PrinterConfig(ip=p["ip"], serial=p["serial"], access_code=p["access_code"], name=name)


def all_printers() -> dict:
    return _load()
