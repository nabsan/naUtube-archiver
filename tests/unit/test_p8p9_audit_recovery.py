from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3

import pytest

from nautube_archiver import cli, repository
from nautube_archiver.repository import Repository, RepositoryError, restore_snapshot


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def backup(tmp_path):
    source = tmp_path / "state.db"
    snapshot = tmp_path / "backup.db"
    with Repository(source) as repo:
        repo.register_occurrence("synthetic", "b" * 64, "sample.mp4", (1, 2, 3, 4, 5), {})
        repo.backup(snapshot)
    return snapshot


def test_audit_reports_only_credential_name_presence_and_config(tmp_path, capsys, monkeypatch):
    root = tmp_path / "archive"
    assert cli.main(["--root", str(root), "init"]) == 0
    capsys.readouterr()
    secret = root / "config" / "synthetic-secret-token.json"
    secret.write_bytes(b"synthetic credential content")
    media = root / "income" / "private-synthetic.mp4"
    media.write_bytes(b"synthetic media")
    before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
    original = Path.open
    allowed = {"config.yaml", "categories.yaml", ".gitignore", "pyproject.toml"}

    def permitted_open(path, mode="r", *args, **kwargs):
        assert path.name in allowed and mode in ("r", "rb")
        return original(path, mode, *args, **kwargs)

    args = ["--root", str(root), "audit"]
    with monkeypatch.context() as guarded:
        guarded.setattr(Path, "open", permitted_open)
        assert cli.main(args) == 0
        first = capsys.readouterr()
        assert cli.main(args) == 0
        assert capsys.readouterr() == first

    result = json.loads(first.out)
    assert first.err == ""
    assert result["phase"] == "P8" and result["live_ready"] is False
    assert result["credential_entries"] == "names_present"
    assert result["checks"]["config"] == "validated"
    assert result["checks"]["video_privacy"] == result["checks"]["playlist_privacy"] == "private"
    assert result["checks"]["live_approval"] == "missing"
    assert result["release_rules"] == {
        "ignore": "required_rules_declared", "package": "scoped_allowlist_declared",
    }
    for private in (str(root), secret.name, media.name, "synthetic credential content"):
        assert private not in first.out
    assert {path: path.read_bytes() for path in root.rglob("*") if path.is_file()} == before


def test_audit_refuses_to_read_linked_config_payload(tmp_path, capsys, monkeypatch):
    root = tmp_path / "archive"
    assert cli.main(["--root", str(root), "init"]) == 0
    capsys.readouterr()
    path = root / "config" / "config.yaml"
    alias = root / "config" / "token.json"
    os.link(path, alias)

    def forbidden(*args):
        pytest.fail("Audit attempted to load an aliased configuration")

    monkeypatch.setattr(cli, "load_config", forbidden)
    assert cli.main(["--root", str(root), "audit"]) == 0
    assert json.loads(capsys.readouterr().out)["checks"]["config"] == "invalid_or_unavailable"


def test_rehearsal_creates_and_cleans_only_synthetic_state(tmp_path, capsys):
    args = ["--root", str(tmp_path), "recovery-rehearsal"]
    assert cli.main(args) == 0
    first = capsys.readouterr()
    assert not list(tmp_path.iterdir())
    assert cli.main(args) == 0
    assert capsys.readouterr() == first
    assert not list(tmp_path.iterdir())

    result = json.loads(first.out)
    assert first.err == "" and str(tmp_path) not in first.out
    assert result["status"] == "passed" and result["live_ready"] is False
    assert result["checks"] == {
        "sqlite_integrity": "verified", "checksum": "matched", "restored_state": "matched",
        "existing_destination": "preserved", "sqlite_sidecars": "refused",
        "temporary_state": "removed",
    }


def test_rehearsal_refuses_nonempty_root_without_opening_state(tmp_path, capsys, monkeypatch):
    existing = tmp_path / "state.db"
    existing.write_bytes(b"preexisting state")

    def forbidden(*args, **kwargs):
        pytest.fail("Rehearsal opened preexisting state")

    with monkeypatch.context() as guarded:
        guarded.setattr(Path, "open", forbidden)
        assert cli.main(["--root", str(tmp_path), "recovery-rehearsal"]) == 3
    assert json.loads(capsys.readouterr().out)["status"] == "refused"
    assert existing.read_bytes() == b"preexisting state"


@pytest.mark.parametrize("command", ["audit", "recovery-rehearsal"])
def test_commands_reject_production_before_filesystem_probe(command, capsys, monkeypatch):
    def forbidden(*args):
        pytest.fail("Production drive was probed")

    monkeypatch.setattr(cli, "_local_path", forbidden)
    monkeypatch.setattr(cli, "require_directory", forbidden)
    assert cli.main(["--root", r"f:\do-not-probe", command]) == 3
    output = capsys.readouterr().out
    assert json.loads(output)["live_ready"] is False
    assert "do-not-probe" not in output


def test_restore_checks_bytes_and_preserves_existing_destination(backup):
    destination = backup.with_name("restored.db")
    checksum = digest(backup)
    restore_snapshot(backup, destination, expected_sha256=checksum)
    assert digest(destination) == checksum
    with pytest.raises(RepositoryError, match="already exists"):
        restore_snapshot(backup, destination, expected_sha256=checksum)
    assert digest(backup) == digest(destination) == checksum


@pytest.mark.parametrize("side", ["source", "destination"])
@pytest.mark.parametrize("suffix", ["-journal", "-wal", "-shm"])
def test_restore_rejects_both_sets_of_sidecars(backup, side, suffix):
    destination = backup.with_name("restored.db")
    origin = backup if side == "source" else destination
    sidecar = origin.with_name(origin.name + suffix)
    sidecar.write_bytes(b"synthetic sidecar")
    with pytest.raises(RepositoryError, match="sidecars"):
        restore_snapshot(backup, destination, expected_sha256=digest(backup))
    assert not destination.exists()
    assert sidecar.read_bytes() == b"synthetic sidecar"


def test_restore_rejects_wrong_checksum_and_corruption_with_matching_checksum(backup):
    target = backup.with_name("restored.db")
    with pytest.raises(RepositoryError, match="checksum mismatch"):
        restore_snapshot(backup, target, expected_sha256="0" * 64)
    corrupted = backup.with_name("corrupt.db")
    data = backup.read_bytes()
    corrupted.write_bytes(data[:100] + b"\x00" * (len(data) - 100))
    with pytest.raises(RepositoryError):
        restore_snapshot(corrupted, target, expected_sha256=digest(corrupted))
    assert not target.exists()
    assert not list(backup.parent.glob(".repository-restore-*"))


def test_restore_refuses_cross_tree_destination(backup):
    other = backup.parent / "other"
    other.mkdir()
    with pytest.raises(RepositoryError, match="same directory"):
        restore_snapshot(backup, other / "restored.db", expected_sha256=digest(backup))
    assert not list(other.iterdir())


def test_restore_rolls_back_own_publication_on_cleanup_failure(backup, monkeypatch):
    original = repository.tempfile.TemporaryDirectory

    @contextmanager
    def cleanup_failure(*args, **kwargs):
        with original(*args, **kwargs) as work:
            yield work
        raise OSError("synthetic post-publication failure")

    destination = backup.with_name("restored.db")
    checksum = digest(backup)
    monkeypatch.setattr(repository.tempfile, "TemporaryDirectory", cleanup_failure)
    with pytest.raises(RepositoryError, match="SQLite restore failed"):
        restore_snapshot(backup, destination, expected_sha256=checksum)
    assert not destination.exists()
    assert digest(backup) == checksum


def test_restore_publication_race_preserves_other_writer_file(backup, monkeypatch):
    destination = backup.with_name("restored.db")

    def compete(source, target):
        target.write_bytes(b"other writer")
        raise FileExistsError

    monkeypatch.setattr(repository.os, "link", compete)
    with pytest.raises(RepositoryError, match="SQLite restore failed"):
        restore_snapshot(backup, destination, expected_sha256=digest(backup))
    assert destination.read_bytes() == b"other writer"
    assert not list(backup.parent.glob(".repository-restore-*"))


def test_restore_checks_schema_version_even_for_healthy_sqlite(backup):
    unrelated = backup.with_name("unrelated.db")
    with closing(sqlite3.connect(unrelated, autocommit=True)) as db:
        db.execute("CREATE TABLE example (id INTEGER)")
    destination = backup.with_name("restored.db")
    with pytest.raises(RepositoryError, match="schema verification"):
        restore_snapshot(unrelated, destination, expected_sha256=digest(unrelated))
    assert not destination.exists()
