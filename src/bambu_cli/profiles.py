"""Find Bambu Studio's bundled system profiles and flatten their `inherits` chains.

Bambu Studio's command-line slicer needs complete settings files, but the bundled
profiles only store the keys that differ from their parent. This module merges each
profile with all of its ancestors and writes a self-contained JSON file.
"""

from __future__ import annotations

import copy
import json
import os
from dataclasses import dataclass
from functools import cache
from pathlib import Path

KINDS = ("machine", "process", "filament")

APP_CANDIDATES = [
    Path(os.environ.get("BAMBU_STUDIO_APP", "/Applications/BambuStudio.app")),
    Path.home() / "Applications/BambuStudio.app",
]

# Metadata keys that describe a profile file rather than a print setting.
_META_KEYS = {"inherits", "instantiation", "setting_id", "base_id", "filament_id", "from", "include"}


class ProfileError(Exception):
    pass


def studio_app() -> Path:
    for app in APP_CANDIDATES:
        if (app / "Contents/MacOS/BambuStudio").exists():
            return app
    raise ProfileError("Bambu Studio not found. Install it in /Applications or set BAMBU_STUDIO_APP.")


def studio_binary() -> Path:
    _prevent_restore_prompt()
    return studio_app() / "Contents/MacOS/BambuStudio"


@cache
def _prevent_restore_prompt() -> None:
    """If an engine run is ever killed, macOS counts it as a crash and the next headless run
    blocks forever on an invisible "reopen windows?" alert. Turning off window restoration
    for Bambu Studio (which doesn't use it) prevents that."""
    import plistlib
    import subprocess

    try:
        info = plistlib.loads((studio_app() / "Contents/Info.plist").read_bytes())
        bundle = info.get("CFBundleIdentifier", "com.bambulab.bambu-studio")
        current = subprocess.run(
            ["defaults", "read", bundle, "ApplePersistenceIgnoreState"], capture_output=True, text=True
        ).stdout.strip()
        if current != "1":
            subprocess.run(
                ["defaults", "write", bundle, "ApplePersistenceIgnoreState", "-bool", "YES"], capture_output=True
            )
    except (OSError, ProfileError, plistlib.InvalidFileException):
        pass


DATA_DIR = Path(os.environ.get("BAMBU_STUDIO_DATA", Path.home() / "Library/Application Support/BambuStudio"))


def profiles_root(vendor: str = "BBL") -> Path:
    """System profiles: the copy Bambu Studio keeps (and updates) in its data folder,
    falling back to the ones bundled inside the app."""
    for root in (DATA_DIR / "system" / vendor, studio_app() / "Contents/Resources/profiles" / vendor):
        if (root / "machine").is_dir():
            return root
    raise ProfileError("Bambu Studio system profiles not found")


def user_roots() -> list[Path]:
    """Folders holding presets the user saved in Bambu Studio (user/default, user/<account id>)."""
    base = DATA_DIR / "user"
    return sorted((p for p in base.iterdir() if p.is_dir()), key=lambda p: p.name) if base.is_dir() else []


@dataclass(frozen=True)
class Profile:
    kind: str
    name: str
    path: Path
    instantiable: bool  # True for profiles shown in the Studio UI (not internal bases)
    source: str = "system"  # "system" or "user"
    compatible: tuple[str, ...] | None = None  # printers named in the file itself; None = not stated
    inherits: str | None = None


def _scan(folder: Path, kind: str, source: str, into: dict[str, Profile]) -> None:
    for path in folder.rglob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        name = data.get("name", path.stem)  # included templates may have no name of their own
        if not isinstance(name, str):
            continue
        inst = source == "user" or str(data.get("instantiation", "false")).lower() == "true"
        compat = data.get("compatible_printers")
        into[name] = Profile(
            kind=kind,
            name=name,
            path=path,
            instantiable=inst,
            source=source,
            compatible=tuple(compat) if isinstance(compat, list) else None,
            inherits=data.get("inherits") or None,
        )


@cache
def index(vendor: str = "BBL") -> dict[str, dict[str, Profile]]:
    """Map kind -> profile name -> Profile for every system and user profile."""
    root = profiles_root(vendor)
    out: dict[str, dict[str, Profile]] = {k: {} for k in KINDS}
    for kind in KINDS:
        _scan(root / kind, kind, "system", out[kind])
        for user in user_roots():
            if (user / kind).is_dir():
                _scan(user / kind, kind, "user", out[kind])  # user presets win on name clash
    return out


def reload() -> None:
    index.cache_clear()


def _raw(kind: str, name: str) -> dict:
    prof = index().get(kind, {}).get(name)
    if prof is None:
        raise ProfileError(f"No {kind} profile named {name!r}")
    return json.loads(prof.path.read_text(encoding="utf-8"))


def resolve(kind: str, name: str, *, includes: bool = True) -> dict:
    """Return the preset merged the way Bambu Studio does it (PresetBundle.cpp): the parent's
    values, then the `include`d templates in order, then the preset's own keys.

    Includes carry the printer's real start, end and filament-change G-code. `includes=False`
    reproduces what bambu-cli 0.2.0 and older did, to recognise files made by them.
    """
    merged = _merge(kind, name, includes, ())
    for key in _META_KEYS - {"setting_id", "filament_id"}:
        merged.pop(key, None)
    merged["name"] = name
    merged["from"] = "system"  # the CLI expects resolved system presets to say so
    return merged


@cache
def _app_settings() -> dict[str, dict]:
    return json.loads((Path(__file__).parent / "data/app_settings.json").read_text(encoding="utf-8"))


def app_defaults(kind: str) -> dict:
    """Settings the app offers that Bambu's preset files don't mention, with the app's default values
    (from Bambu Studio's Preset.cpp, version 2.9)."""
    return copy.deepcopy(_app_settings()[kind])


def all_settings(kind: str, name: str) -> dict:
    """Every setting of a preset, including those left at the app's default."""
    return {**app_defaults(kind), **resolve(kind, name)}


def _merge(kind: str, name: str, includes: bool, seen: tuple[str, ...]) -> dict:
    if name in seen:
        raise ProfileError(f"Inheritance loop at {name!r}")
    data = _raw(kind, name)
    parent = data.get("inherits")
    merged = _merge(kind, parent, includes, (*seen, name)) if parent else {}
    if includes:
        listed = data.get("include") or []
        for template in [listed] if isinstance(listed, str) else listed:
            part = _raw(kind, template)
            merged.update({k: v for k, v in part.items() if k not in _META_KEYS and k not in ("name", "type")})
    merged.update(data)
    return merged


def _system_machine(machine: str) -> str:
    """Presets list system printers as compatible; a user printer preset counts as its system parent."""
    prof = index()["machine"].get(machine)
    while prof is not None and prof.source == "user" and prof.inherits:
        machine = prof.inherits
        prof = index()["machine"].get(machine)
    return machine


def compatible_printers(kind: str, name: str) -> tuple[str, ...]:
    """Printers a process/filament preset is made for (empty = any)."""
    prof, seen = index()[kind].get(name), set()
    while prof is not None and prof.name not in seen:
        if prof.compatible is not None:
            return prof.compatible
        seen.add(prof.name)
        prof = index()[kind].get(prof.inherits or "")
    return ()


def is_compatible(kind: str, name: str, machine: str) -> bool:
    printers = compatible_printers(kind, name)
    return not printers or machine in printers or _system_machine(machine) in printers


def default_for(kind: str, machine: str) -> str:
    """The process/filament preset Bambu Studio selects when you choose this printer."""
    data = resolve("machine", machine)
    wanted = data.get("default_print_profile" if kind == "process" else "default_filament_profile")
    names = wanted if isinstance(wanted, list) else [wanted]
    for name in names:
        if name in index()[kind] and is_compatible(kind, name, machine):
            return name
    for query in ("0.20mm Standard", "Standard") if kind == "process" else ("Bambu PLA Basic", "PLA"):
        try:
            return pick(kind, query, printer=machine)
        except ProfileError:
            continue
    raise ProfileError(f"No {kind} preset is made for {machine}")


def search(kind: str, *terms: str, instantiable_only: bool = True, printer: str | None = None) -> list[Profile]:
    """Case-insensitive search: every term must appear in the profile name. `printer` (an exact
    machine preset name) keeps only presets made for that printer and nozzle."""
    terms_l = [t.lower() for t in terms if t]
    hits = [
        p
        for p in index()[kind].values()
        if (p.instantiable or not instantiable_only)
        and all(t in p.name.lower() for t in terms_l)
        and (printer is None or kind == "machine" or is_compatible(kind, p.name, printer))
    ]
    return sorted(hits, key=lambda p: p.name)


def pick(kind: str, query: str, *, printer: str | None = None) -> str:
    """Resolve a short user query (e.g. 'PLA Basic') to one exact profile name.

    An exact name wins; otherwise all query words must match. With `printer` (an exact machine
    preset name) only presets made for that printer and nozzle size are considered.
    """
    exact = index()[kind].get(query)
    if exact and (exact.instantiable or kind != "machine"):  # "Bambu Lab A1 mini" is a data sheet, not a preset
        if printer and not is_compatible(kind, query, printer):
            raise ProfileError(
                f"{kind} preset {query!r} isn't made for {printer}. See `bambu profiles {kind} --printer {printer!r}`."
            )
        return query
    words = query.split()
    candidates = search(kind, *words, printer=printer)
    if not candidates:
        elsewhere = search(kind, *words) if printer else []
        if elsewhere:
            raise ProfileError(
                f"{kind} preset {query!r} isn't made for {printer} (found e.g. {elsewhere[0].name!r}). "
                f"See `bambu profiles {kind} --printer {printer!r}`."
            )
        raise ProfileError(f"No {kind} profile matches {query!r}. Try `bambu profiles {kind}`.")
    if kind == "machine" and "nozzle" not in query and not any(w.startswith("0.") for w in words):
        candidates = [p for p in candidates if "0.4 nozzle" in p.name] or candidates  # as shipped
    # Prefer the shortest name: "Bambu PLA Basic @BBL A1M" over "... 0.2 nozzle".
    candidates.sort(key=lambda p: (len(p.name), p.name))
    return candidates[0].name


def bed_size(machine: str) -> tuple[float, float, float]:
    """Printable width, depth and height (mm) of a printer."""
    data = resolve("machine", machine)
    points = [tuple(float(c) for c in str(p).split("x")) for p in data.get("printable_area", [])]
    if not points:
        raise ProfileError(f"{machine} has no printable area")
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return max(xs) - min(xs), max(ys) - min(ys), float(data.get("printable_height", 0))


def machine_model(machine: str) -> dict:
    """Bambu's data sheet of a printer: model_id, default_bed_type, not_support_bed_type …"""
    name = resolve("machine", machine).get("printer_model")
    prof = index()["machine"].get(str(name))
    return _raw("machine", prof.name) if prof else {}


def write_resolved(kind: str, name: str, dest_dir: Path) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    safe = "".join(c if c.isalnum() or c in "-_.@ " else "_" for c in name)
    path = dest_dir / f"{kind}-{safe}.json"
    path.write_text(json.dumps(resolve(kind, name), indent=2), encoding="utf-8")
    return path
