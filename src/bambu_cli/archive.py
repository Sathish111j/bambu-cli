"""Edit files inside a .3mf (a zip) without unpacking the rest: unchanged entries are copied as they are.

Projects with hundreds of parts hold gigabytes of geometry; recompressing it to change one setting took
minutes.
"""

from __future__ import annotations

import copy
import os
import struct
import tempfile
import zipfile
from collections.abc import Iterator, MutableMapping
from pathlib import Path


class Archive(MutableMapping[str, bytes]):
    """The files of a zip as a dictionary: read when asked for, written back with `write`."""

    def __init__(self, path: Path):
        self.path = path
        with zipfile.ZipFile(path) as z:
            self._stored = {i.filename: i for i in z.infolist()}
        self._changed: dict[str, bytes] = {}

    def __getitem__(self, name: str) -> bytes:
        if name in self._changed:
            return self._changed[name]
        if name not in self._stored:
            raise KeyError(name)
        with zipfile.ZipFile(self.path) as z:
            return z.read(name)

    def __setitem__(self, name: str, data: bytes) -> None:
        self._changed[name] = data

    def __delitem__(self, name: str) -> None:
        if name not in self:
            raise KeyError(name)
        self._changed.pop(name, None)
        self._stored.pop(name, None)

    def __contains__(self, name: object) -> bool:
        return name in self._changed or name in self._stored

    def __iter__(self) -> Iterator[str]:
        yield from self._stored
        yield from (n for n in self._changed if n not in self._stored)

    def __len__(self) -> int:
        return len(set(self._stored) | set(self._changed))

    def write(self, dest: Path) -> Path:
        """Save to `dest` (may be the same file); it's replaced only once the new one is complete."""
        fd, tmp = tempfile.mkstemp(prefix=f".{dest.name}.", dir=dest.parent)
        try:
            with (
                os.fdopen(fd, "wb") as fh,
                self.path.open("rb") as source,
                zipfile.ZipFile(fh, "w", zipfile.ZIP_DEFLATED) as z,
            ):
                for name in self:
                    if name in self._changed:
                        z.writestr(name, self._changed[name])
                    else:
                        _copy_entry(source, self._stored[name], z)
            if dest.exists():
                os.chmod(tmp, dest.stat().st_mode & 0o777)
            else:
                umask = os.umask(0)
                os.umask(umask)
                os.chmod(tmp, 0o666 & ~umask)
            os.replace(tmp, dest)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        self.__init__(dest)  # type: ignore[misc]
        return dest


def _copy_entry(source, info: zipfile.ZipInfo, z: zipfile.ZipFile) -> None:
    """Append an entry's compressed bytes to another zip without unpacking them."""
    source.seek(info.header_offset)
    header = source.read(30)
    if header[:4] != b"PK\x03\x04":
        raise zipfile.BadZipFile(f"Damaged entry {info.filename!r}")
    name_len, extra_len = struct.unpack("<HH", header[26:30])
    source.seek(name_len + extra_len, 1)
    new = copy.copy(info)
    new.flag_bits &= ~0x08  # sizes go in the header, not after the data
    new.extra = b""
    fh = z.fp
    assert fh is not None
    fh.seek(z.start_dir)
    new.header_offset = fh.tell()
    fh.write(new.FileHeader())
    left = info.compress_size
    while left:
        block = source.read(min(left, 1 << 20))
        if not block:
            raise zipfile.BadZipFile(f"Entry {info.filename!r} is cut short")
        fh.write(block)
        left -= len(block)
    z.filelist.append(new)
    z.NameToInfo[new.filename] = new
    z.start_dir = fh.tell()
    z._didModify = True  # type: ignore[attr-defined]


def replace_entries(path: Path, entries: dict[str, bytes]) -> None:
    archive = Archive(path)
    archive.update(entries)
    archive.write(path)
