"""Find Bambu Studio's bundled system profiles and flatten their `inherits` chains.

Bambu Studio's command-line slicer needs complete settings files, but the bundled
profiles only store the keys that differ from their parent. This module merges each
profile with all of its ancestors and writes a self-contained JSON file.
"""

from __future__ import annotations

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
_META_KEYS = {"inherits", "instantiation", "setting_id", "base_id", "filament_id", "from"}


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


def _scan(folder: Path, kind: str, source: str, into: dict[str, Profile]) -> None:
    for path in folder.rglob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        name = data.get("name")
        if not isinstance(name, str):
            continue
        inst = source == "user" or str(data.get("instantiation", "false")).lower() == "true"
        into[name] = Profile(kind=kind, name=name, path=path, instantiable=inst, source=source)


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


def resolve(kind: str, name: str) -> dict:
    """Return the profile merged with all its ancestors (child keys win)."""
    chain: list[dict] = []
    seen: set[str] = set()
    current: str | None = name
    while current:
        if current in seen:
            raise ProfileError(f"Inheritance loop at {current!r}")
        seen.add(current)
        data = _raw(kind, current)
        chain.append(data)
        current = data.get("inherits") or None

    merged: dict = {}
    for data in reversed(chain):  # base first, child last
        merged.update(data)
    for key in _META_KEYS - {"setting_id", "filament_id"}:
        merged.pop(key, None)
    merged["name"] = name
    merged["from"] = "system"  # the CLI expects resolved system presets to say so
    return merged


def search(kind: str, *terms: str, instantiable_only: bool = True) -> list[Profile]:
    """Case-insensitive search: every term must appear in the profile name."""
    terms_l = [t.lower() for t in terms if t]
    hits = [
        p
        for p in index()[kind].values()
        if (p.instantiable or not instantiable_only) and all(t in p.name.lower() for t in terms_l)
    ]
    return sorted(hits, key=lambda p: p.name)


def pick(kind: str, query: str, *, must_contain: str | None = None) -> str:
    """Resolve a short user query (e.g. 'PLA Basic') to one exact profile name.

    Exact name wins; otherwise all query words must match, optionally restricted to
    names containing `must_contain` (used to keep picks compatible with the printer).
    """
    if query in index()[kind]:
        return query
    words = query.split()
    candidates = search(kind, *words)
    if must_contain:
        narrowed = [p for p in candidates if must_contain.lower() in p.name.lower()]
        candidates = narrowed or candidates
    if not candidates:
        raise ProfileError(f"No {kind} profile matches {query!r}. Try `bambu profiles {kind}`.")
    # Prefer the shortest name: "Bambu PLA Basic @BBL A1M" over "... 0.2 nozzle".
    candidates.sort(key=lambda p: (len(p.name), p.name))
    return candidates[0].name


def write_resolved(kind: str, name: str, dest_dir: Path) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    safe = "".join(c if c.isalnum() or c in "-_.@ " else "_" for c in name)
    path = dest_dir / f"{kind}-{safe}.json"
    path.write_text(json.dumps(resolve(kind, name), indent=2), encoding="utf-8")
    return path
