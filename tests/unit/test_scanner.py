import os
from contextlib import nullcontext
from pathlib import Path, PureWindowsPath
import stat
from types import SimpleNamespace

from nautube_archiver import scanner
from nautube_archiver.config import linked


def test_real_shared_observation(tmp_path):
    for name in ("fixed.MOV", "growing.mov", "gone.mov"):
        path = tmp_path / name
        path.write_bytes(b"first")
        os.utime(path, (1_000_000, 1_000_000))

    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        (tmp_path / "growing.mov").write_bytes(b"longer")
        (tmp_path / "gone.mov").unlink()
        (tmp_path / "late.mov").write_bytes(b"late")

    options = {"extensions": [".mov"], "stable_seconds": 120, "recursive": True}
    candidates, warnings = scanner.scan(
        tmp_path, options, sleep=sleep, clock=lambda: sum(sleeps)
    )
    assert sleeps == [120]
    assert candidates == [Path("fixed.MOV")]
    assert [name for name, _ in warnings] == ["gone.mov", "growing.mov"]


def test_inaccessible_file_is_skipped(tmp_path, monkeypatch):
    denied = tmp_path / "denied.mov"
    denied.touch()
    original = scanner.checked_stat

    def check(path):
        if path == denied:
            raise PermissionError
        return original(path)

    monkeypatch.setattr(scanner, "checked_stat", check)
    assert scanner.scan(tmp_path, {"extensions": [".mov"], "stable_seconds": 0,
                                   "recursive": True}) == (
        [], [("denied.mov", "entry unavailable or linked")]
    )


def test_reparse_attribute_is_independent_of_mode():
    assert linked(SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x400))



def test_case_distinct_windows_candidates_are_order_independent(monkeypatch):
    income = PureWindowsPath("C:/synthetic/income")
    names = ["Clip.mov", "clip.mov"]
    info = {
        name: SimpleNamespace(st_mode=stat.S_IFREG, st_dev=1, st_ino=index,
                              st_size=5, st_mtime_ns=1, st_ctime_ns=1)
        for index, name in enumerate(names, start=1)
    }
    monkeypatch.setattr(scanner, "checked_stat", lambda path: info[path.name])
    monkeypatch.setattr(scanner, "require_directory", lambda path: None)
    monkeypatch.setattr(scanner.os, "scandir", lambda path: nullcontext(
        [SimpleNamespace(name=name) for name in names]
    ))

    options = {"extensions": [".mov"], "stable_seconds": 0, "recursive": True}
    for _ in range(2):
        candidates, warnings = scanner.scan(income, options)
        assert [path.as_posix() for path in candidates] == ["Clip.mov", "clip.mov"]
        assert warnings == []
        names.reverse()
