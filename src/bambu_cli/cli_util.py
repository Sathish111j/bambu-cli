"""Helpers shared by the command modules."""

from __future__ import annotations

import json
import sys
from pathlib import Path


def out(data, as_json: bool):
    if as_json:
        print(json.dumps(data, indent=2, default=str))
        return
    if isinstance(data, dict):
        width = max((len(k) for k in data), default=0)
        for k, v in data.items():
            if v is None or v == []:
                continue
            if isinstance(v, dict):
                v = ", ".join(f"{a}: {b}" for a, b in v.items())
            elif isinstance(v, list) and not isinstance(v[0], dict):
                v = ", ".join(map(str, v))
            print(f"{k.replace('_', ' '):<{width}}  {v}")
    elif isinstance(data, list):
        for item in data:
            print(item)
    else:
        print(data)


def table(rows: list[dict], as_json: bool, empty: str = "Nothing to show.") -> None:
    if as_json:
        out(rows, True)
        return
    if not rows:
        print(empty)
        return
    keys = [k for k in rows[0] if any(r.get(k) is not None for r in rows)]
    cells = [[k.replace("_", " ") for k in keys]] + [
        ["" if r.get(k) is None else str(r.get(k)) for k in keys] for r in rows
    ]
    widths = [max(len(row[i]) for row in cells) for i in range(len(keys))]
    for row in cells:
        print("  ".join(c.ljust(w) for c, w in zip(row, widths, strict=True)).rstrip())


def done(message: str, as_json: bool, **data) -> None:
    """Report an action: a sentence, or with --json an object."""
    out({"ok": True, "message": message, **data} if as_json else message, as_json)


def confirm(question: str, assume_yes: bool) -> None:
    if assume_yes:
        return
    if not sys.stdin.isatty():
        raise SystemExit(f"{question} — refusing without --yes (not an interactive terminal)")
    print(f"{question} [y/N] ", end="", file=sys.stderr, flush=True)
    if input().strip().lower() not in ("y", "yes"):
        raise SystemExit("Cancelled.")


def parse_overrides(pairs: list[str] | None) -> dict[str, str]:
    """KEY=VALUE pairs; KEY=@file reads the value from a file (handy for G-code)."""
    result = {}
    for pair in pairs or []:
        if "=" not in pair:
            raise SystemExit(f"error: --set needs key=value, got {pair!r}")
        k, v = pair.split("=", 1)
        v = v.strip()
        if v.startswith("@"):
            try:
                v = Path(v[1:]).expanduser().read_text(encoding="utf-8")
            except OSError as e:
                raise SystemExit(f"error: --set {k}: can't read {v[1:]}: {e.strerror}") from e
        result[k.strip()] = v
    return result


def parse_numbered(specs: list[str] | None, flag: str = "--obj") -> dict[int, dict[str, str]]:
    """--obj "2:filament=2;sparse_infill_density=100%" → {2: {...}} (1-based number)."""
    result: dict[int, dict[str, str]] = {}
    for spec in specs or []:
        num, sep, rest = spec.partition(":")
        if not sep or not num.strip().isdigit():
            raise SystemExit(f"error: {flag} needs N:key=value[;key=value], got {spec!r}")
        opts = result.setdefault(int(num), {})
        for pair in filter(None, (p.strip() for p in rest.split(";"))):
            if "=" not in pair:
                raise SystemExit(f"error: {flag} {spec!r}: expected key=value, got {pair!r}")
            k, v = pair.split("=", 1)
            opts[k.strip()] = v.strip()
    return result


def numbers(text: str, flag: str, count: int | None = None) -> list[float]:
    """'10,20,5' or '10x20x5' → [10.0, 20.0, 5.0]"""
    try:
        values = [float(v) for v in text.lower().replace("x", ",").split(",")]
    except ValueError:
        raise SystemExit(f"error: {flag} needs numbers like 10,20, got {text!r}") from None
    if count and len(values) != count:
        raise SystemExit(f"error: {flag} needs {count} numbers, got {text!r}")
    return values


def ints(text: str, flag: str) -> list[int]:
    try:
        return [int(v) for v in text.split(",")]
    except ValueError:
        raise SystemExit(f"error: {flag} needs whole numbers like 2,3, got {text!r}") from None
