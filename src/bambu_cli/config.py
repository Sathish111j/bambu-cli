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
    try:
        data = json.loads(CONFIG_FILE.read_text())
        return {"default": data.get("default"), "printers": dict(data["printers"])}
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        raise PrinterError(f"{CONFIG_FILE} is damaged ({e}); fix or delete it and add the printer again") from e


def _save(data: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    # Contains the printer access code: never readable by others, not even for a moment.
    tmp = CONFIG_FILE.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as fh:
        json.dump(data, fh, indent=2)
    tmp.replace(CONFIG_FILE)


def add(cfg: PrinterConfig, make_default: bool = True) -> None:
    data = _load()
    data["printers"][cfg.name] = {"ip": cfg.ip, "serial": cfg.serial, "access_code": cfg.access_code}
    if make_default or not data.get("default"):
        data["default"] = cfg.name
    _save(data)


def remove(name: str) -> None:
    data = _load()
    if name not in data["printers"]:
        raise PrinterError(f"No saved printer named {name!r}{_saved(data)}")
    del data["printers"][name]
    if data.get("default") == name:
        data["default"] = next(iter(data["printers"]), None)
    _save(data)


def get(name: str | None = None) -> PrinterConfig:
    data = _load()
    name = name or data.get("default")
    if name and name not in data["printers"] and data["printers"]:
        raise PrinterError(f"No saved printer named {name!r}{_saved(data)}")
    if not name or name not in data["printers"]:
        raise PrinterError(
            "No printer configured. Run: bambu printer add --ip <IP> --serial <SERIAL> --code <ACCESS CODE>"
        )
    p = data["printers"][name]
    return PrinterConfig(ip=p["ip"], serial=p["serial"], access_code=p["access_code"], name=name)


def set_default(name: str) -> None:
    data = _load()
    if name not in data["printers"]:
        raise PrinterError(f"No saved printer named {name!r}{_saved(data)}")
    data["default"] = name
    _save(data)


def _saved(data: dict) -> str:
    return f" (saved: {', '.join(data['printers'])})" if data["printers"] else ""


def all_printers() -> dict:
    return _load()
