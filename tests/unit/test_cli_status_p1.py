import json
import sqlite3
from contextlib import closing

import pytest

from nautube_archiver.cli import main
from nautube_archiver.repository import Repository


@pytest.fixture
def root(tmp_path, capsys):
    root = tmp_path / "archive #1"
    assert main(["--root", str(root), "init"]) == 0
    capsys.readouterr()
    return root


def snapshot(root):
    return {
        path.relative_to(root): (path.stat().st_mtime_ns, path.read_bytes())
        for path in root.rglob("*") if path.is_file()
    }


@pytest.mark.parametrize("database", ["missing", "empty", "ready"])
def test_status_without_records(root, capsys, database):
    path = root / "config" / "state.db"
    if database == "empty":
        path.touch()
    elif database == "ready":
        with Repository(path):
            pass

    before = snapshot(root)
    assert main(["--root", str(root), "status"]) == 0
    state = json.loads(capsys.readouterr().out)
    assert state["phase"] == "P1"
    assert state["live_ready"] is False
    assert state["local_state"] == {"database": database, "content": {}, "occurrence": {}}
    assert snapshot(root) == before


def test_status_counts_content_and_occurrences_without_exposing_details(root, capsys):
    path = root / "config" / "state.db"
    identity = (1, 2, 12, 34, 56)
    with Repository(path) as repo:
        unknown, _ = repo.register_occurrence(
            "private-channel", "a" * 64, "private-first.mp4", identity, {}
        )
        repo.register_occurrence("private-channel", "a" * 64, "private-copy.mp4", identity, {})
        repo.begin_upload(unknown)
        repo.mark_unknown(unknown)
        recorded, occurrence = repo.register_occurrence(
            "private-channel", "b" * 64, "private-second.mp4", identity, {}
        )
        repo.begin_upload(recorded)
        repo.save_session(recorded, "https://example.invalid/private-session")
        repo.record_video(recorded, "private-video-id")
        repo.advance_occurrence(occurrence, "PENDING", "VERIFYING")

    before = snapshot(root)
    args = ["--root", str(root), "status"]
    assert main(args) == 0
    output = capsys.readouterr().out
    assert main(args) == 0
    assert capsys.readouterr().out == output
    assert json.loads(output)["local_state"] == {
        "database": "ready",
        "content": {"UNKNOWN": 1, "VIDEO_ID_RECORDED": 1},
        "occurrence": {"PENDING": 2, "VERIFYING": 1},
    }
    assert "private-" not in output
    assert snapshot(root) == before


@pytest.mark.parametrize("condition", ["corrupt", "future", "wal", "journal"])
def test_status_rejects_unavailable_state_without_changes(root, capsys, condition):
    path = root / "config" / "state.db"
    if condition == "corrupt":
        path.write_bytes(b"private-invalid-state")
    elif condition == "journal":
        with Repository(path):
            pass
        path.with_suffix(".db-journal").write_bytes(b"private-journal")
    else:
        with closing(sqlite3.connect(path)) as db:
            if condition == "wal":
                assert db.execute("PRAGMA journal_mode = WAL").fetchone() == ("wal",)
            else:
                db.execute("PRAGMA user_version = 99")

    before = snapshot(root)
    assert main(["--root", str(root), "status"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "Unable to read local SQLite state safely.\n"
    assert snapshot(root) == before