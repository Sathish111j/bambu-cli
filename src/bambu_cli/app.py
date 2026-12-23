"""Link the CLI with the Bambu Studio desktop app.

Bambu Studio has no remote-control API, so the two share state through files:
  * the app's current printer / filament / quality selection (BambuStudio.conf),
  * user presets (user/<folder>/<kind>/<name>.json + .info) — shown in the app's dropdowns,
  * project files (.3mf) — opened in the app with `open -a`.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

from . import profiles
from .profiles import DATA_DIR, ProfileError
from .project import coerce

CONF = DATA_DIR / "BambuStudio.conf"

# The key that carries the preset's own name, per kind (Bambu convention).
_ID_KEY = {"process": "print_settings_id", "filament": "filament_settings_id", "machine": "printer_settings_id"}


def current_selection() -> dict[str, str]:
    """Printer / process / filament currently selected in the app (empty if unknown)."""
    try:
        presets = json.loads(CONF.read_text())["presets"]
    except (OSError, ValueError, KeyError):
        return {}
    filaments = presets.get("filaments") or []
    return {
        k: v
        for k, v in {
            "printer": presets.get("machine"),
            "process": presets.get("process"),
            "filament": filaments[0] if filaments else None,
        }.items()
        if v
    }


def is_running() -> bool:
    return subprocess.run(["pgrep", "-x", "BambuStudio"], capture_output=True).returncode == 0


def open_in_app(path: Path) -> None:
    app = profiles.studio_app()
    subprocess.run(["open", "-a", str(app), str(path.resolve())], check=True)


def _user_dir(kind: str) -> Path:
    roots = profiles.user_roots()
    # Logged-in accounts get a numeric folder; otherwise the app uses "default".
    accounts = [r for r in roots if r.name.isdigit()]
    base = max(accounts, key=lambda p: p.stat().st_mtime) if accounts else DATA_DIR / "user" / "default"
    d = base / kind
    d.mkdir(parents=True, exist_ok=True)
    return d


def _safe(name: str) -> str:
    return "".join(c if c not in '/\\:*?"<>|' else "_" for c in name).strip()


def save_preset(kind: str, name: str, parent: str, overrides: dict[str, str]) -> Path:
    """Create/replace a user preset that inherits from `parent` with the given changes."""
    if not _safe(name):
        raise ProfileError("The preset needs a name")
    parent_name = profiles.pick(kind, parent)
    base = profiles.all_settings(kind, parent_name)
    for key in overrides:
        if key not in base:
            raise ProfileError(f"Unknown {kind} setting {key!r}. Use `bambu settings {kind}` to find keys.")
    if name in profiles.index()[kind] and profiles.index()[kind][name].source == "system":
        raise ProfileError(f"{name!r} is a system preset name; choose another name")

    parent_prof = profiles.index()[kind][parent_name]
    if parent_prof.source == "user":
        # Flatten: inherit from the parent's own system base and carry its changes.
        parent_raw = json.loads(parent_prof.path.read_text(encoding="utf-8"))
        # A preset made from scratch in the app inherits from nothing and holds every value itself.
        system_parent = parent_raw.get("inherits") or ""
        changes = {k: v for k, v in parent_raw.items() if k not in _BOOKKEEPING}
    else:
        system_parent, changes = parent_name, {}

    for key, value in overrides.items():
        changes[key] = coerce(key, base[key], value)

    version = base.get("version") or _app_version()
    preset = {
        "from": "User",
        "inherits": system_parent,
        "is_custom_defined": "0",
        "name": name,
        _ID_KEY[kind]: [name] if kind == "filament" else name,
        "version": version,
        **changes,
    }
    if kind == "filament":
        # Filament presets also record which printers they apply to.
        preset.setdefault("compatible_printers", base.get("compatible_printers", []))
    folder = _user_dir(kind)
    path = folder / f"{_safe(name)}.json"
    path.write_text(json.dumps(preset, indent=4), encoding="utf-8")
    base_id = profiles.resolve(kind, system_parent).get("setting_id", "") if system_parent else ""
    (folder / f"{_safe(name)}.info").write_text(
        f"sync_info = \nuser_id = \nsetting_id = \nbase_id = {base_id}\nupdated_time = {int(time.time())}\n",
        encoding="utf-8",
    )
    profiles.reload()
    return path


_BOOKKEEPING = {
    "from",
    "inherits",
    "is_custom_defined",
    "name",
    "version",
    "print_settings_id",
    "filament_settings_id",
    "printer_settings_id",
}


def delete_preset(kind: str, name: str) -> None:
    prof = profiles.index()[kind].get(name)
    if prof is None or prof.source != "user":
        raise ProfileError(f"No user {kind} preset named {name!r}")
    prof.path.unlink()
    prof.path.with_suffix(".info").unlink(missing_ok=True)
    profiles.reload()


def user_presets(kind: str) -> list[dict]:
    rows = []
    for p in sorted(profiles.index()[kind].values(), key=lambda p: p.name):
        if p.source != "user":
            continue
        raw = json.loads(p.path.read_text(encoding="utf-8"))
        rows.append(
            {
                "name": p.name,
                "based_on": raw.get("inherits"),
                "changes": {k: v for k, v in raw.items() if k not in _BOOKKEEPING and k != "compatible_printers"},
            }
        )
    return rows


def _app_version() -> str:
    try:
        return json.loads(CONF.read_text())["app"]["version"]
    except (OSError, ValueError, KeyError):
        return ""
