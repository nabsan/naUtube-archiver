import json
import os
import stat
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace
from uuid import UUID

import pytest

from nautube_archiver import repository
from nautube_archiver.repository import LockUnavailable, Repository, RepositoryError


DIGEST = "a" * 64
IDENTITY = (1, 2, 12, 34, 56)
SESSION = "https://example.invalid/synthetic-session"


def register(repo, name="first.mp4", *, channel="test-channel", identity=IDENTITY):
    return repo.register_occurrence(channel, DIGEST, name, identity, {"title": name})


def move_intent(source, destination, *, error=False, metadata=False):
    return {
        "source": source,
        "destination": destination,
        "sha256": DIGEST,
        "size": IDENTITY[2],
        "identity": list(IDENTITY),
        "result": {"error_code": "PROCESSING"} if error else {"video_id": "synthetic-id"},
        "sidecars": {
            "result_path": destination + (".error.json" if error else ".youtube.json"),
            "metadata": [{"source": source + ".metadata.yaml",
                          "destination": destination + ".metadata.yaml"}] if metadata else [],
        },
    }


def test_duplicate_content_preserves_independent_occurrences(tmp_path):
    path = tmp_path / "state.db"
    with Repository(path) as repo:
        content, first = register(repo)
        assert register(repo) == (content, first)
        assert repo.register_occurrence("test-channel", DIGEST.upper(), "first.mp4", IDENTITY, {}) == (
            content, first
        )
        assert json.loads(repo.get_occurrence(first)["metadata_json"]) == {"title": "first.mp4"}
        assert repo.get_occurrence(first)["content_id"] == content
        same_content, second = register(repo, "other/second.mp4")
        assert same_content == content and first != second
        changed_content, changed = register(repo, identity=(1, 3, 12, 34, 56))
        assert changed_content == content and changed not in (first, second)
        other_channel, _ = register(repo, channel="other-channel")
        assert other_channel != content
        archive = repo.get_content(content)["archive_id"]
        assert UUID(archive).version == 4
    with Repository(path) as repo:
        assert register(repo) == (content, first)
        assert repo.get_content(content)["archive_id"] == archive


def test_restart_before_session_stops_and_reconciles(tmp_path):
    path = tmp_path / "state.db"
    with Repository(path) as repo:
        content, occurrence = register(repo)
        repo.begin_upload(content)
    with Repository(path) as repo:
        assert repo.get_content(content)["state"] == "UPLOADING"
        with pytest.raises(RepositoryError):
            repo.begin_upload(content)
        with pytest.raises(RepositoryError):
            repo.session_for_transfer(content)
        with pytest.raises(RepositoryError):
            repo.record_video(content, "synthetic-id")
        repo.mark_unknown(content)
    with Repository(path) as repo:
        assert repo.get_content(content)["state"] == "UNKNOWN"
        for operation, args in [
            (repo.begin_upload, (content,)),
            (repo.save_session, (content, SESSION)),
            (repo.session_for_transfer, (content,)),
            (repo.defer_upload, (content, 0, "QUOTA")),
            (repo.resume_due_upload, (content,)),
            (repo.advance_occurrence, (occurrence, "PENDING", "VERIFYING")),
        ]:
            with pytest.raises(RepositoryError):
                operation(*args)
        repo.record_video(content, "synthetic-id")
        assert repo.get_content(content)["video_id"] == "synthetic-id"


def test_session_offset_known_id_and_move_replay(tmp_path):
    path = tmp_path / "state.db"
    with Repository(path) as repo:
        content, first = register(repo)
        _, duplicate = register(repo, "duplicate.mp4")
        with pytest.raises(RepositoryError):
            repo.save_session(content, SESSION)
        repo.begin_upload(content)
        with pytest.raises(RepositoryError):
            repo.save_offset(content, 8)
        repo.save_session(content, SESSION)
        with pytest.raises(RepositoryError):
            repo.save_session(content, "https://example.invalid/another-session")
        repo.save_offset(content, 8)
    with Repository(path) as repo:
        assert SESSION not in repr(repo.get_content(content))
        assert repo.session_for_transfer(content) == SESSION
        assert repo.get_content(content)["uploaded_bytes"] == 8
        repo.save_offset(content, 4)
        repo.record_video(content, "synthetic-id")
    with Repository(path) as repo:
        assert repo.get_content(content)["uploaded_bytes"] == 4
        repo.record_video(content, "synthetic-id")
        with pytest.raises(RepositoryError):
            repo.record_video(content, "different-id")
        with pytest.raises(RepositoryError):
            repo.begin_upload(content)
        with pytest.raises(RepositoryError):
            repo.session_for_transfer(content)
        with pytest.raises(RepositoryError):
            repo.plan_move(first, "PENDING", "first.mp4", {})
        repo.advance_occurrence(first, "PENDING", "VERIFYING")
        repo.advance_occurrence(first, "VERIFYING", "PLAYLIST_PENDING")
        intent = move_intent("first.mp4", "done/first.mp4", metadata=True)
        repo.plan_move(first, "PLAYLIST_PENDING", "done/first.mp4", intent)
    with Repository(path) as repo:
        saved = repo.get_occurrence(first)
        assert saved["state"] == "MOVE_PENDING"
        assert saved["destination_path"] == "done/first.mp4"
        assert json.loads(saved["move_intent_json"]) == intent
        with pytest.raises(RepositoryError):
            repo.finish_move(first, "ERROR_PENDING")
        repo.finish_move(first, "MOVE_PENDING")
        assert repo.pending_occurrences() == [duplicate]
        repo.advance_occurrence(duplicate, "PENDING", "VERIFYING")
        repo.plan_move(
            duplicate, "VERIFYING", "error/duplicate.mp4",
            move_intent("duplicate.mp4", "error/duplicate.mp4", error=True), error=True,
        )
        repo.finish_move(duplicate, "ERROR_PENDING")
        repo.advance_occurrence(duplicate, "ERROR", "PENDING")
        assert repo.get_content(content)["video_id"] == "synthetic-id"
        with pytest.raises(RepositoryError):
            repo.begin_upload(content)


def test_retry_retains_session_and_enforces_deadline(tmp_path, monkeypatch):
    path = tmp_path / "state.db"
    monkeypatch.setattr(repository.time, "time", lambda: 99)
    with Repository(path) as repo:
        content, _ = register(repo)
        repo.defer_upload(content, 100, "QUOTA")
    with Repository(path) as repo:
        snapshot = repo.get_content(content)
        assert (snapshot["retry_target"], snapshot["next_retry_at"], snapshot["retry_count"]) == (
            "PENDING", 100, 1
        )
        with pytest.raises(RepositoryError):
            repo.resume_due_upload(content)
        monkeypatch.setattr(repository.time, "time", lambda: 100)
        repo.resume_due_upload(content)
        repo.begin_upload(content)
        repo.save_session(content, SESSION)
        repo.save_offset(content, 8)
        repo.defer_upload(content, 100, "THROTTLED")
    with Repository(path) as repo:
        assert repo.get_content(content)["retry_target"] == "UPLOADING"
        with pytest.raises(RepositoryError):
            repo.session_for_transfer(content)
        repo.resume_due_upload(content)
        with pytest.raises(RepositoryError):
            repo.begin_upload(content)
        assert repo.session_for_transfer(content) == SESSION
        assert repo.get_content(content)["uploaded_bytes"] == 8
        repo.mark_unknown(content)
    with Repository(path) as repo:
        assert repo.get_content(content)["has_session"]
        with pytest.raises(RepositoryError):
            repo.session_for_transfer(content)
        with pytest.raises(RepositoryError):
            repo.begin_upload(content)


def test_failed_commit_requires_reopen_and_preserves_upload_intent(tmp_path):
    path = tmp_path / "state.db"
    with Repository(path) as repo:
        content, _ = register(repo)
        repo.begin_upload(content)
        repo.save_session(content, SESSION)

        def deny_commit(action, first, second, db, trigger):
            if action == sqlite3.SQLITE_TRANSACTION and first == "COMMIT":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        repo._db.set_authorizer(deny_commit)
        with pytest.raises(RepositoryError, match="SQLite transaction failed"):
            repo.record_video(content, "synthetic-id")
        with pytest.raises(RepositoryError, match="unavailable"):
            repo.begin_upload(content)
    with Repository(path) as repo:
        assert repo.get_content(content)["video_id"] is None
        assert repo.session_for_transfer(content) == SESSION
        with pytest.raises(RepositoryError):
            repo.begin_upload(content)
        repo.mark_unknown(content)


def test_failed_occurrence_insert_rolls_back_content(tmp_path):
    path = tmp_path / "state.db"
    with Repository(path) as repo:
        repo._db.execute(
            """CREATE TRIGGER inject_failure BEFORE INSERT ON occurrence
               BEGIN SELECT RAISE(ABORT, 'synthetic-sensitive-text'); END"""
        )
        with pytest.raises(RepositoryError) as error:
            register(repo)
        assert "synthetic-sensitive-text" not in str(error.value)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM content").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM occurrence").fetchone() == (0,)


def test_migration_rolls_back_ddl_and_version(tmp_path, monkeypatch):
    path = tmp_path / "state.db"
    with monkeypatch.context() as patch:
        patch.setattr(repository, "_SCHEMA", (*repository._SCHEMA, "CREATE TABLE content (id)"))
        with pytest.raises(RepositoryError, match="SQLite transaction failed"):
            with Repository(path):
                pytest.fail("Migration should have failed")
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (0,)
        assert db.execute("SELECT name FROM sqlite_schema").fetchall() == []
    with Repository(path) as repo:
        register(repo)
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (repository.SCHEMA_VERSION,)


@pytest.mark.parametrize("version", [0, 99])
def test_reject_unrecognized_database_without_modifying_it(tmp_path, version):
    path = tmp_path / "state.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE old_data(value)")
        db.execute("INSERT INTO old_data VALUES ('saved')")
        db.execute(f"PRAGMA user_version = {version}")
    before = path.read_bytes()
    with pytest.raises(RepositoryError):
        with Repository(path):
            pytest.fail("Unrecognized database opened")
    assert path.read_bytes() == before


def test_backup_restore_no_overwrite_and_failed_publication(tmp_path, monkeypatch):
    path = tmp_path / "state.db"
    saved = tmp_path / "snapshot.db"
    failed = tmp_path / "failed.db"
    with Repository(path) as repo:
        # Exercise SQLite's online backup with committed data in a WAL.
        assert repo._db.execute("PRAGMA journal_mode = WAL").fetchone()[0] == "wal"
        content, occurrence = register(repo)
        repo.begin_upload(content)
        repo.save_session(content, SESSION)
        repo.backup(saved)
        snapshot_bytes = saved.read_bytes()
        repo.record_video(content, "synthetic-id")
        with pytest.raises(RepositoryError, match="already exists"):
            repo.backup(saved)

        def fail_link(*args):
            raise OSError("synthetic failure before publication")

        with monkeypatch.context() as patch:
            patch.setattr(repository.os, "link", fail_link)
            with pytest.raises(RepositoryError, match="backup failed"):
                repo.backup(failed)
        assert not failed.exists()
        assert saved.read_bytes() == snapshot_bytes
        assert repo.get_content(content)["video_id"] == "synthetic-id"
    with Repository(saved) as restored:
        assert restored.session_for_transfer(content) == SESSION
        assert restored.get_occurrence(occurrence)["content_id"] == content
    with Repository(path) as original:
        assert original.get_content(content)["video_id"] == "synthetic-id"


def test_lock_contention_and_recovery_after_termination(tmp_path):
    path = tmp_path / "state.db"
    ready = tmp_path / "owner-ready"
    lock = tmp_path / "run.lock"
    owner_code = """
from pathlib import Path
import sys
import time
from nautube_archiver.repository import Repository
with Repository(Path(sys.argv[1])):
    Path(sys.argv[2]).touch()
    time.sleep(30)
"""
    with subprocess.Popen([sys.executable, "-B", "-c", owner_code, str(path), str(ready)]) as owner:
        try:
            deadline = time.monotonic() + 10
            while not ready.exists() and owner.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            assert ready.exists()
            identity = lock.stat()
            with pytest.raises(LockUnavailable):
                with Repository(path):
                    pytest.fail("Concurrent writer acquired lock")
            assert lock.stat().st_ino == identity.st_ino
        finally:
            if owner.poll() is None:
                owner.terminate()
            owner.wait(timeout=10)

    # Windows can finish closing a terminated process's file handles after wait().
    deadline = time.monotonic() + 5
    while True:
        try:
            with Repository(path) as repo:
                assert lock.stat().st_ino == identity.st_ino
                register(repo)
            break
        except LockUnavailable:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


@pytest.mark.parametrize("leaf", ["state.db", "run.lock", "state.db-wal"])
def test_repository_rejects_linked_leaves_before_open(tmp_path, monkeypatch, record_property, leaf):
    target = tmp_path / "untouched"
    target.write_bytes(b"synthetic target")
    path = tmp_path / leaf
    make_link_or_mock(path, target, monkeypatch, record_property)
    monkeypatch.setattr(repository.sqlite3, "connect", lambda *a, **kw: pytest.fail("SQLite opened"))
    with pytest.raises(RepositoryError, match="Unsafe repository file"):
        with Repository(tmp_path / "state.db"):
            pytest.fail("Repository opened")
    assert target.read_bytes() == b"synthetic target"
    if leaf != "run.lock":
        assert not (tmp_path / "run.lock").exists()


def make_link_or_mock(path, target, monkeypatch, record_property):
    try:
        path.symlink_to(target, target_is_directory=target.is_dir())
        record_property("link_fixture", "real symlink")
    except (OSError, NotImplementedError) as error:
        record_property("symlink_unavailable", f"{type(error).__name__}: {error.errno if isinstance(error, OSError) else None}")
        if os.name == "nt" and target.is_dir():
            from _winapi import CreateJunction

            try:
                CreateJunction(str(target), str(path))
            except OSError as junction_error:
                record_property("junction_unavailable", junction_error.winerror)
            else:
                record_property("link_fixture", "real junction")
                return
        record_property("link_fixture", "mocked reparse point")
        original = type(path).lstat

        def lstat(candidate):
            if candidate == path:
                return SimpleNamespace(
                    st_mode=stat.S_IFDIR if target.is_dir() else stat.S_IFREG,
                    st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
                )
            return original(candidate)

        monkeypatch.setattr(type(path), "lstat", lstat)


def test_repository_and_backup_reject_linked_ancestors(tmp_path, monkeypatch, record_property):
    target = tmp_path / "untouched"
    target.mkdir()
    nested = target / "nested"
    nested.mkdir()
    alias = tmp_path / "alias"
    make_link_or_mock(alias, target, monkeypatch, record_property)
    path = tmp_path / "state.db"
    with Repository(path) as repo:
        content, _ = register(repo)
        before = path.read_bytes()
        for destination in (alias / "snapshot.db", alias / "nested" / "snapshot.db"):
            with pytest.raises(RepositoryError, match="Unsafe repository path or parent"):
                repo.backup(destination)
        assert repo.get_content(content)["state"] == "PENDING"
        assert path.read_bytes() == before
    with pytest.raises(RepositoryError, match="Unsafe repository path or parent"):
        with Repository(alias / "nested" / "state.db"):
            pytest.fail("Repository opened")
    assert list(nested.iterdir()) == []
    assert list(target.iterdir()) == [nested]


def test_database_hard_link_cannot_select_another_lock(tmp_path, monkeypatch, record_property):
    path = tmp_path / "state.db"
    other = tmp_path / "other"
    other.mkdir()
    alias = other / path.name
    with Repository(path) as repo:
        register(repo)
    before = path.read_bytes()
    try:
        os.link(path, alias)
        record_property("link_fixture", "real hard link")
    except (OSError, NotImplementedError) as error:
        record_property("hard_link_unavailable", f"{type(error).__name__}: {getattr(error, 'winerror', None) or getattr(error, 'errno', None)}")
        alias.write_bytes(before)
        original = type(path).stat

        def stat_with_link_count(candidate, *args, **kwargs):
            if candidate == alias:
                return SimpleNamespace(st_nlink=2)
            return original(candidate, *args, **kwargs)

        monkeypatch.setattr(type(path), "stat", stat_with_link_count)
    with pytest.raises(RepositoryError, match="link count"):
        with Repository(alias):
            pytest.fail("Aliased database opened")
    assert not (other / "run.lock").exists()
    assert path.read_bytes() == before


def test_backup_rejects_occupied_and_unsafe_paths(tmp_path, monkeypatch, record_property):
    path = tmp_path / "state.db"
    occupied = tmp_path / "snapshot.db"
    sidecar = tmp_path / "sidecar.db-wal"
    sidecar.write_bytes(b"occupied sidecar")
    make_link_or_mock(occupied, sidecar, monkeypatch, record_property)
    with Repository(path) as repo:
        register(repo)
        before = path.read_bytes()
        for destination in (occupied, tmp_path / "sidecar.db"):
            with pytest.raises(RepositoryError, match="already exists"):
                repo.backup(destination)
        with pytest.raises(RepositoryError, match="Unsafe repository path"):
            repo.backup(tmp_path / ".." / "unsafe.db")
        original = repository._local_path

        def other_volume(destination):
            checked, parent = original(destination)
            return checked, SimpleNamespace(st_dev=parent.st_dev + 1)

        monkeypatch.setattr(repository, "_local_path", other_volume)
        with pytest.raises(RepositoryError, match="repository volume"):
            repo.backup(tmp_path / "other-volume.db")
        assert path.read_bytes() == before
    assert sidecar.read_bytes() == b"occupied sidecar"
    assert not (tmp_path / "sidecar.db").exists()
    assert not (tmp_path / "other-volume.db").exists()
    assert not list(tmp_path.glob(".repository-backup-*"))


def test_invalid_move_intents_leave_durable_state_unchanged(tmp_path):
    path = tmp_path / "state.db"
    destination = "error/first.mp4"
    intent = move_intent("first.mp4", destination, error=True)
    invalid = [None, [], {}]
    invalid.extend({key: value for key, value in intent.items() if key != field} for field in intent)
    invalid.extend({**intent, field: value} for field, value in [
        ("source", "../first.mp4"),
        ("source", "another.mp4"),
        ("destination", "error/another.mp4"),
        ("sha256", "b" * 64),
        ("size", True),
        ("size", IDENTITY[2] + 1),
        ("identity", [True, *IDENTITY[1:]]),
        ("identity", [*IDENTITY[:-1], 0]),
        ("result", None),
        ("result", {"error_code": "PROCESSING", "nested": {"session_uri": SESSION}}),
        ("sidecars", None),
        ("sidecars", {**intent["sidecars"], "metadata": [
            {"source": "metadata.yaml", "destination": "error/metadata.yaml"},
        ]}),
    ])
    with Repository(path) as repo:
        content, occurrence = register(repo)
        before = repo.get_content(content), repo.get_occurrence(occurrence)
        for value in invalid:
            with pytest.raises(RepositoryError):
                repo.plan_move(occurrence, "PENDING", destination, value, error=True)
    with Repository(path) as repo:
        assert (repo.get_content(content), repo.get_occurrence(occurrence)) == before
        repo.plan_move(occurrence, "PENDING", destination, intent, error=True)
        repo.finish_move(occurrence, "ERROR_PENDING")
        assert repo.get_occurrence(occurrence)["state"] == "ERROR"
        assert repo.get_content(content)["state"] == "PENDING"


def test_reviewer_unknown_null_intent_repro_in_memory():
    repo = Repository("unused")
    repo._db = sqlite3.connect(":memory:", isolation_level=None)
    try:
        repo._db.row_factory = sqlite3.Row
        repo._db.execute("PRAGMA foreign_keys = ON")
        repo._failed = False
        repo._migrate()
        content, occurrence = register(repo)
        before = repo.get_occurrence(occurrence)
        with pytest.raises(RepositoryError, match="Incomplete move intent"):
            repo.plan_move(occurrence, "PENDING", "error/first.mp4", None, error=True)
        repo.begin_upload(content)
        repo.mark_unknown(content)
        unknown = repo.get_content(content)
        with pytest.raises(RepositoryError):
            repo.finish_move(occurrence, "ERROR_PENDING")
        assert repo.get_occurrence(occurrence) == before
        assert unknown["state"] == "UNKNOWN"
        assert repo.get_content(content) == unknown

        # A journal already persisted by the old implementation also fails closed.
        repo._db.execute(
            "UPDATE occurrence SET state = 'ERROR_PENDING', destination_path = ?, move_intent_json = 'null' WHERE id = ?",
            ("error/first.mp4", occurrence),
        )
        legacy = repo.get_occurrence(occurrence)
        with pytest.raises(RepositoryError):
            repo.finish_move(occurrence, "ERROR_PENDING")
        assert repo.get_occurrence(occurrence) == legacy
        assert repo.get_content(content) == unknown

        repo.record_video(content, "synthetic-id")
        with pytest.raises(RepositoryError, match="Incomplete move intent"):
            repo.finish_move(occurrence, "ERROR_PENDING")
        assert repo.get_occurrence(occurrence) == legacy
    finally:
        repo._close()


@pytest.mark.parametrize("state", ["UNKNOWN", "UPLOADING", "RETRY_WAIT"])
def test_error_move_rechecks_content_state_after_reopen(tmp_path, state):
    path = tmp_path / "state.db"
    destination = "error/first.mp4"
    intent = move_intent("first.mp4", destination, error=True)
    with Repository(path) as repo:
        content, occurrence = register(repo)
        repo.plan_move(occurrence, "PENDING", destination, intent, error=True)
        if state == "RETRY_WAIT":
            repo.defer_upload(content, 0, "QUOTA")
        else:
            repo.begin_upload(content)
            if state == "UNKNOWN":
                repo.mark_unknown(content)
        before = repo.get_content(content), repo.get_occurrence(occurrence)
        assert before[0]["state"] == state
    with Repository(path) as repo:
        with pytest.raises(RepositoryError):
            repo.finish_move(occurrence, "ERROR_PENDING")
    with Repository(path) as repo:
        assert (repo.get_content(content), repo.get_occurrence(occurrence)) == before


def test_backup_rejects_live_database_names_even_when_vacant(tmp_path):
    path = tmp_path / "state.db"
    other = tmp_path / "unrelated.txt"
    other.write_bytes(b"keep")
    lock = tmp_path / "run.lock"
    lock.write_bytes(b"lock")
    with Repository(path) as repo:
        assert repo._db.execute("PRAGMA journal_mode = DELETE").fetchone()[0] == "delete"
        content, occurrence = register(repo)
        for suffix in ("-journal", "-wal", "-shm"):
            assert not path.with_name(path.name + suffix).exists()
        before = path.read_bytes(), other.read_bytes(), lock.stat(), set(tmp_path.iterdir())
        for name in ("state.db", "state.db-journal", "state.db-wal", "state.db-shm", "run.lock"):
            for spelling in (name, name.upper()):
                with pytest.raises(RepositoryError, match="reserved"):
                    repo.backup(tmp_path / spelling)
                assert (path.read_bytes(), other.read_bytes(), lock.stat(), set(tmp_path.iterdir())) == before

        _, later = register(repo, "later.mp4")
        assert not (tmp_path / "state.db-journal").exists()
        saved = tmp_path / "snapshot.db"
        repo.backup(saved)
    assert lock.read_bytes() == b"lock"
    with Repository(saved) as restored:
        assert restored.get_occurrence(occurrence)["content_id"] == content
        assert restored.get_occurrence(later)["content_id"] == content


@pytest.mark.parametrize("error", [False, True])
def test_invalid_move_tree_rejected_when_planning_and_replaying(tmp_path, error):
    path = tmp_path / "state.db"
    area = "error" if error else "done"
    wrong_area = "done" if error else "error"
    expected = "PENDING" if error else "PLAYLIST_PENDING"
    pending = "ERROR_PENDING" if error else "MOVE_PENDING"
    source = "clip.mp4"
    destinations = [
        source, "income/clip.mp4", f"{wrong_area}/clip.mp4",
        f"{area.upper()}/clip.mp4", area, f"{area}/../income/clip.mp4",
    ]
    with Repository(path) as repo:
        content, occurrence = register(repo, source)
        if not error:
            repo.begin_upload(content)
            repo.save_session(content, SESSION)
            repo.record_video(content, "synthetic-id")
            repo.advance_occurrence(occurrence, "PENDING", "VERIFYING")
            repo.advance_occurrence(occurrence, "VERIFYING", expected)
        before = repo.get_content(content), repo.get_occurrence(occurrence)
        for destination in destinations:
            intent = move_intent(source, destination, error=error)
            with pytest.raises(RepositoryError):
                repo.plan_move(occurrence, expected, destination, intent, error=error)

    with Repository(path) as repo:
        assert (repo.get_content(content), repo.get_occurrence(occurrence)) == before

    for destination in destinations:
        intent = move_intent(source, destination, error=error)
        with Repository(path) as repo:
            repo._db.execute(
                """UPDATE occurrence SET state = ?, destination_path = ?, move_intent_json = ?
                   WHERE id = ?""",
                (pending, destination, json.dumps(intent), occurrence),
            )
            legacy = repo.get_content(content), repo.get_occurrence(occurrence)
            with pytest.raises(RepositoryError):
                repo.finish_move(occurrence, pending)
        with Repository(path) as repo:
            assert (repo.get_content(content), repo.get_occurrence(occurrence)) == legacy
