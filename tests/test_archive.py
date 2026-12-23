import os
import zipfile

import pytest

from bambu_cli.archive import Archive, replace_entries


@pytest.fixture
def bundle(tmp_path):
    p = tmp_path / "a.3mf"
    with zipfile.ZipFile(p, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("big", b"geometry " * 100_000)
        z.writestr("ünïcode/name.txt", "hi")
        z.writestr("setting", b"1")
        with z.open(zipfile.ZipInfo("stream"), "w") as fh:  # written like a pipe would
            fh.write(b"abc" * 1000)
    with p.open("rb") as src, (tmp_path / "piped.3mf").open("wb") as out:

        class Pipe:  # not seekable: sizes end up after the data
            def write(self, data):
                return out.write(data)

            def flush(self):
                pass

        with zipfile.ZipFile(src) as a, zipfile.ZipFile(Pipe(), "w", zipfile.ZIP_DEFLATED) as z:
            for n in a.namelist():
                z.writestr(n, a.read(n))
    return p


@pytest.mark.parametrize("name", ["a.3mf", "piped.3mf"])
def test_only_the_changed_entry_changes(bundle, name):
    path = bundle.with_name(name)
    os.chmod(path, 0o640)
    before = {n: zipfile.ZipFile(path).read(n) for n in zipfile.ZipFile(path).namelist()}
    replace_entries(path, {"setting": b"2", "new": b"n"})
    with zipfile.ZipFile(path) as z:
        assert z.testzip() is None
        assert {n: z.read(n) for n in z.namelist()} == {**before, "setting": b"2", "new": b"n"}
    assert path.stat().st_mode & 0o777 == 0o640
    assert sorted(p.name for p in path.parent.iterdir()) == ["a.3mf", "piped.3mf"]  # no temp files left


def test_delete_and_save_elsewhere(bundle, tmp_path):
    a = Archive(bundle)
    del a["big"]
    assert "big" not in a and a.get("big") is None and len(a) == 3
    a.write(tmp_path / "b.3mf")
    assert "big" in zipfile.ZipFile(bundle).namelist()
    assert a["setting"] == b"1" and zipfile.ZipFile(tmp_path / "b.3mf").testzip() is None
