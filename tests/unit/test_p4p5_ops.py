import json
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import subprocess
import tomllib

import pytest

from nautube_archiver.cli import main
from nautube_archiver.logging_setup import OperationEvent, operational_log
from nautube_archiver.repository import LockUnavailable, _check_file, _local_path, process_lock


PROJECT = Path(__file__).resolve().parents[2]
PUBLIC_FILES = {
    ".gitignore", "pyproject.toml", "README.md", "README_JP.md", "AGENTS.md", "HARNESS_GUIDE.md",
    "docs/design.md", "docs/decisions.md", "docs/implementation-plan.md", "docs/operations.md",
    "scripts/run.ps1", "scripts/register_task.ps1",
    "config_examples/config.yaml", "config_examples/categories.yaml",
}
PUBLIC_CODE = re.compile(r"(?:src/nautube_archiver/[a-z_]+|tests/(?:unit|integration)/test_[a-z0-9_]+)\.py")
SECRET_FILE = re.compile(r"credentials?|client_secret|token|private_key", re.I)
SECRET_SIGNATURE = re.compile(
    rb"-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----|"
    rb"\b(?:AIza[0-9A-Za-z_-]{35}|ya29\.[0-9A-Za-z_-]{12,}|1//[0-9A-Za-z_-]{12,})\b|"
    rb"""(?im:^[ \t]*(?:client_secret|refresh_token|access_token|private_key)[ \t]*[:=][ \t]*["'][^"'\r\n]{12,}["'])"""
)


def test_release_privacy():
    # Establish the filename boundary before reading any candidate content.
    settings = tomllib.loads((PROJECT / "pyproject.toml").read_text(encoding="utf-8"))
    targets = settings["tool"]["hatch"]["build"]["targets"]
    names = (set(targets["sdist"]["only-include"]) | set(targets["wheel"]["only-include"])
             | set(targets["wheel"]["force-include"]))
    discovered = {
        path.relative_to(PROJECT).as_posix()
        for pattern in ("src/nautube_archiver/*.py", "tests/*/test_*.py")
        for path in PROJECT.glob(pattern)
    }
    if discovered - names:
        pytest.fail("Unexpected source input to the package check", pytrace=False)
    for name in sorted(names):
        if name not in PUBLIC_FILES and (not PUBLIC_CODE.fullmatch(name) or SECRET_FILE.search(name)):
            pytest.fail("Unexpected or private release input path", pytrace=False)
    for name in sorted(names):
        path, _ = _local_path(PROJECT / name)
        _check_file(path)
        if SECRET_SIGNATURE.search(path.read_bytes()):
            pytest.fail("Credential-like content in release inputs", pytrace=False)


def test_release_secret_signatures():
    samples = (
        b"-----BEGIN " + b"PRIVATE KEY-----",
        b"ya" + b"29." + b"x" * 20,
        b"refresh_" + b'token: "' + b"x" * 20 + b'"',
    )
    assert all(SECRET_SIGNATURE.search(sample) for sample in samples)
    assert not SECRET_SIGNATURE.search(b"access_token: null")


def test_release_offline_cli(tmp_path, monkeypatch, capsys):
    root = tmp_path / "archive"
    assert main(["--root", str(root), "init"]) == 0
    capsys.readouterr()
    before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}

    def forbidden(*args, **kwargs):
        pytest.fail("Offline health check attempted network, subprocess, or SQLite access")

    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(sqlite3, "connect", forbidden)
    for command in (["doctor"], ["status"], ["run", "--dry-run"]):
        assert main(["--root", str(root), *command]) == 0
        result = json.loads(capsys.readouterr().out)
        assert result["live_ready"] is False
    assert result["candidates"] == []
    assert {path: path.read_bytes() for path in root.rglob("*") if path.is_file()} == before


def test_operational_log_is_bounded_and_has_no_free_text(tmp_path):
    diagnostic = "synthetic credential path"
    with operational_log(tmp_path, max_bytes=32, backups=2) as emit:
        with pytest.raises(TypeError) as error:
            emit(diagnostic)
        assert diagnostic not in str(error.value)
        for _ in range(24):
            emit(OperationEvent.STARTED)
        emit(OperationEvent.FINISHED)
    with pytest.raises(RuntimeError):
        emit(OperationEvent.FAILED)
    logs = sorted(tmp_path.glob("operations.log*"))
    assert [path.name for path in logs] == ["operations.log", "operations.log.1", "operations.log.2"]
    for path in logs:
        data = path.read_bytes()
        assert len(data) <= 32
        assert set(data.splitlines()) <= {b"started", b"finished"}
    assert logs[0].read_bytes().endswith(b"finished\n")


def test_operational_lock_refuses_overlap_and_reopens(tmp_path):
    with operational_log(tmp_path) as emit:
        with pytest.raises(LockUnavailable):
            with operational_log(tmp_path):
                pytest.fail("Overlapping log writer acquired lock")
        emit(OperationEvent.COOLDOWN)
    with operational_log(tmp_path) as emit:
        emit(OperationEvent.FINISHED)
    path = tmp_path / "run.lock"
    with process_lock(path):
        with pytest.raises(LockUnavailable):
            with process_lock(path):
                pytest.fail("Overlapping workflow acquired lock")
    with process_lock(path):
        assert path.is_file()


def scheduler(*args):
    shell = shutil.which("powershell") or shutil.which("pwsh")
    if shell is None:
        pytest.skip("PowerShell required")
    return subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
         str(PROJECT / "scripts/register_task.ps1"), *args],
        capture_output=True, text=True, timeout=30,
    )


def test_schedule_plan_is_deterministic_and_approval_gated():
    root = r"C:\Synthetic Archive"
    args = ("-Root", root, "-RunAs", r"EXAMPLE\Operator")
    first, second = scheduler(*args), scheduler(*args)
    assert first.returncode == second.returncode == 0
    assert first.stdout == second.stdout
    assert first.stderr == second.stderr == ""
    plan = json.loads(first.stdout)
    assert plan["mode"] == "plan_only"
    assert plan["approval_required"] is True
    assert plan["user"] == r"EXAMPLE\Operator"
    assert plan["schedule"] == {
        "frequency": "daily", "time": "07:00", "timezone": "Tokyo Standard Time",
        "start_when_available": True,
    }
    assert plan["action"]["arguments"][-3:] == ["--root", root, "run"]
    assert plan["duplicate_run_policy"] == "IgnoreNew"
    assert plan["process_lock"] == "config/run.lock"
    assert plan["cooldown_policy"]


@pytest.mark.parametrize(("root", "user", "time"), [
    ("relative", r"EXAMPLE\Operator", "07:00"),
    (r"C:\incoming\..\escape", r"EXAMPLE\Operator", "07:00"),
    (r"C:\archive", "Operator", "07:00"),
    (r"C:\archive", r"EXAMPLE\Operator", "24:00"),
])
def test_schedule_rejects_invalid_inputs(root, user, time):
    result = scheduler("-Root", root, "-RunAs", user, "-DailyAt", time)
    assert result.returncode != 0
    assert result.stdout == ""
