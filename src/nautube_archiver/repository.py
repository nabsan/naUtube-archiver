"""Durable local state for one serial, cooperating archiver workflow."""

from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import sqlite3
import stat
import tempfile
import time
import uuid

from .config import ConfigError, absolute, linked, require_directory


SCHEMA_VERSION = 1
_SCHEMA = (
    """CREATE TABLE content (
        id INTEGER PRIMARY KEY,
        channel_id TEXT NOT NULL,
        sha256 TEXT NOT NULL,
        archive_id TEXT NOT NULL UNIQUE,
        state TEXT NOT NULL DEFAULT 'PENDING'
            CHECK (state IN ('PENDING','UPLOADING','UNKNOWN','UPLOADED','RETRY_WAIT')),
        video_id TEXT,
        resumable_uri TEXT,
        uploaded_bytes INTEGER NOT NULL DEFAULT 0 CHECK (uploaded_bytes >= 0),
        retry_count INTEGER NOT NULL DEFAULT 0,
        next_retry_at INTEGER,
        retry_target TEXT,
        last_error TEXT,
        created_at INTEGER NOT NULL DEFAULT (unixepoch()),
        updated_at INTEGER NOT NULL DEFAULT (unixepoch()),
        UNIQUE (channel_id, sha256),
        CHECK ((state = 'UPLOADED') = (video_id IS NOT NULL)),
        CHECK ((state = 'RETRY_WAIT') = (next_retry_at IS NOT NULL)),
        CHECK ((state = 'RETRY_WAIT') = (retry_target IS NOT NULL)),
        CHECK (retry_target IS NULL OR retry_target IN ('PENDING','UPLOADING'))
    )""",
    """CREATE TABLE occurrence (
        id INTEGER PRIMARY KEY,
        content_id INTEGER NOT NULL REFERENCES content(id),
        relative_path TEXT NOT NULL,
        identity_json TEXT NOT NULL,
        metadata_json TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'PENDING'
            CHECK (state IN ('PENDING','VERIFYING','PLAYLIST_PENDING','MOVE_PENDING',
                             'DONE','ERROR_PENDING','ERROR')),
        destination_path TEXT,
        move_intent_json TEXT,
        created_at INTEGER NOT NULL DEFAULT (unixepoch()),
        updated_at INTEGER NOT NULL DEFAULT (unixepoch()),
        UNIQUE (content_id, relative_path, identity_json)
    )""",
)

_OCCURRENCE_TRANSITIONS = {
    ("PENDING", "VERIFYING"),
    ("VERIFYING", "PLAYLIST_PENDING"),
    ("ERROR", "PENDING"),
}


class RepositoryError(RuntimeError):
    """A sanitized state or storage failure requiring the caller to stop."""


class LockUnavailable(RepositoryError):
    """The process lock could not be acquired."""


_SQLITE_SIDECARS = ("-journal", "-wal", "-shm")


def _local_path(path):
    try:
        path = absolute(path)
        if path == path.parent:
            raise RepositoryError("Expected a local file path")
        if os.name == "nt":
            from ctypes import c_wchar_p, windll

            # Removable, fixed and RAM disks are local. Reject mapped shares.
            if windll.kernel32.GetDriveTypeW(c_wchar_p(path.anchor)) not in (2, 3, 6):
                raise RepositoryError("Expected a local volume")
        require_directory(path.parent)
        if "\x00" in path.name:
            raise RepositoryError("Unsafe repository filename")
        return path, path.parent.stat()
    except (OSError, ConfigError, ValueError):
        raise RepositoryError("Unsafe repository path or parent") from None


def _existing_leaf(path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _check_file(path):
    info = _existing_leaf(path)
    if info is None:
        return
    if linked(info) or not stat.S_ISREG(info.st_mode):
        raise RepositoryError("Unsafe repository file")
    # stat supplies the link count on Windows after the lstat link check.
    if path.stat().st_nlink != 1:
        raise RepositoryError("Unsafe repository file link count")
    if os.name == "nt":
        actual = Path(os.path.realpath(path, strict=True))
        if actual.name.casefold() != path.name.casefold():
            raise RepositoryError("Unsafe repository file alias")


@contextmanager
def process_lock(path):
    """Hold a nonblocking OS lock until exit. Keep the lock file in place.

    Cooperating processes must use the same file in a prevalidated directory
    and must never unlink or replace it, including while it appears idle.
    """
    try:
        path, _ = _local_path(path)
        _check_file(path)
        handle = open(path, "a+b")
    except RepositoryError as error:
        raise LockUnavailable(str(error)) from None
    except OSError:
        raise LockUnavailable("Cannot open process lock") from None
    with handle:
        try:
            if os.name == "nt":
                import msvcrt

                # Windows permits locking a byte range beyond EOF.
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise LockUnavailable("Cannot acquire process lock") from None
        yield


def _relative_path(value):
    if not isinstance(value, str):
        raise RepositoryError("Expected a relative path")
    path = PureWindowsPath(value)
    if path.anchor or not path.parts or any(
        part == ".." or part.endswith((".", " ")) or PureWindowsPath(part).is_reserved()
        or re.search(r'[<>:"|?*\x00-\x1f]', part)
        for part in path.parts
    ):
        raise RepositoryError("Expected a relative path")
    return path.as_posix()


def _json(value):
    try:
        return json.dumps(value, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError, OverflowError):
        raise RepositoryError("Invalid JSON data") from None


def _move_intent(row, destination, intent, error):
    area = "error" if error else "done"
    # The source is income-relative. Only a sibling archive tree is valid.
    if not destination.startswith(area + "/"):
        raise RepositoryError(f"Move destination must be under {area}/")
    fields = {"source", "destination", "sha256", "size", "identity", "result", "sidecars"}
    if not isinstance(intent, dict) or intent.keys() != fields:
        raise RepositoryError("Incomplete move intent")
    source = _relative_path(intent["source"])
    if (
        source != row["relative_path"]
        or _relative_path(intent["destination"]) != destination
        or intent["sha256"] != row["sha256"]
    ):
        raise RepositoryError("Move intent does not match occurrence")
    identity = intent["identity"]
    if (
        not isinstance(identity, (list, tuple)) or len(identity) != 5
        or any(type(value) is not int for value in identity)
        or _json(identity) != row["identity_json"]
        or type(intent["size"]) is not int or intent["size"] < 0 or intent["size"] != identity[2]
    ):
        raise RepositoryError("Invalid move identity or size")

    expected_suffix = ".error.json" if error else ".youtube.json"
    metadata_move = {
        "source": source + ".metadata.yaml",
        "destination": destination + ".metadata.yaml",
    }
    sidecars = intent["sidecars"]
    if (
        not isinstance(sidecars, dict) or sidecars.keys() != {"result_path", "metadata"}
        or sidecars["result_path"] != destination + expected_suffix
        or sidecars["metadata"] not in ([], [metadata_move])
    ):
        raise RepositoryError("Invalid per-video sidecar plan")

    result = intent["result"]
    if not isinstance(result, dict):
        raise RepositoryError("Invalid move result")
    if error:
        code = result.get("error_code")
        if not isinstance(code, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,39}", code):
            raise RepositoryError("Move result requires an error code")
    elif result.get("video_id") != row["video_id"] or row["video_id"] is None:
        raise RepositoryError("Move result does not match verified video")
    for key, expected in (("video_id", row["video_id"]), ("sha256", row["sha256"])):
        if key in result and result[key] != expected:
            raise RepositoryError("Move result does not match occurrence")
    encoded = _json({**intent, "source": source, "destination": destination})
    # Check nested result data too. The caller supplies only sanitized sidecar
    # fields, and the repository never copies the stored session into a plan.
    if re.search(r'"(?:resumable[_-]?uri|session[_-]?(?:uri|url)|upload[_-]?id)"\s*:', encoded, re.I):
        raise RepositoryError("Move intent contains session data")
    if row["resumable_uri"] and _json(row["resumable_uri"])[1:-1] in encoded:
        raise RepositoryError("Move intent contains session data")
    return encoded


class Repository:
    """Open with 'with' to hold sibling run.lock for the full workflow.

    Pass paths from a validated local layout. Keep the repository on one
    thread and stop external work on a repository error. The caller must
    recover pending intents before starting new work and supply verified
    external facts when recording success or finalizing a move.
    """

    def __init__(self, path):
        self._path = Path(path)
        self._db = None

    def __enter__(self):
        if self._db is not None:
            raise RepositoryError("Repository already open")
        path, parent = _local_path(self._path)
        if path.name.casefold() == "run.lock":
            raise RepositoryError("Database and lock must be separate files")
        try:
            _check_file(path)
            for suffix in _SQLITE_SIDECARS:
                _check_file(path.with_name(path.name + suffix))
        except OSError:
            raise RepositoryError("Cannot validate database files") from None
        lock = process_lock(path.with_name("run.lock"))
        lock.__enter__()
        try:
            self._db = sqlite3.connect(path, isolation_level=None, timeout=0)
            self._db.row_factory = sqlite3.Row
            self._db.execute("PRAGMA foreign_keys = ON")
            self._db.execute("PRAGMA synchronous = FULL")
            self._failed = False
            self._migrate()
        except BaseException as error:
            try:
                self._close()
            finally:
                lock.__exit__(None, None, None)
            if isinstance(error, sqlite3.Error):
                raise RepositoryError("Cannot open repository") from None
            raise
        self._lock = lock
        self._opened_path = path
        self._opened_parent = parent
        return self

    def __exit__(self, *exc):
        try:
            self._close()
        finally:
            self._lock.__exit__(*exc)

    def _close(self):
        if self._db is not None:
            try:
                self._db.close()
            except sqlite3.Error:
                raise RepositoryError("Cannot close repository") from None
            finally:
                self._db = None

    @contextmanager
    def _transaction(self):
        if self._db is None or self._failed:
            raise RepositoryError("Repository unavailable")
        try:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
                self._db.execute("COMMIT")
            except BaseException:
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK")
                raise
        except sqlite3.Error:
            self._failed = True
            raise RepositoryError("SQLite transaction failed; reopen and recover") from None

    def _migrate(self):
        with self._transaction() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == SCHEMA_VERSION:
                return
            if version != 0:
                raise RepositoryError("Unsupported repository schema version")
            if db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                raise RepositoryError("Unrecognized unversioned repository")
            for statement in _SCHEMA:
                db.execute(statement)
            db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def register_occurrence(self, channel_id, sha256, relative_path, identity, metadata):
        """Upsert content and one observed occurrence, preserving the first plan.

        Pass the observed stat signature as identity. An identical observation
        returns the same IDs. A changed identity creates a fresh occurrence.
        """
        if not isinstance(channel_id, str) or not channel_id.strip():
            raise RepositoryError("Channel identity is required")
        if not isinstance(sha256, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", sha256):
            raise RepositoryError("Invalid SHA-256")
        sha256 = sha256.lower()
        relative_path = _relative_path(relative_path)
        identity, metadata = _json(identity), _json(metadata)
        with self._transaction() as db:
            db.execute(
                """INSERT INTO content (channel_id, sha256, archive_id) VALUES (?, ?, ?)
                   ON CONFLICT (channel_id, sha256) DO NOTHING""",
                (channel_id, sha256, str(uuid.uuid4())),
            )
            content_id = db.execute(
                "SELECT id FROM content WHERE channel_id = ? AND sha256 = ?",
                (channel_id, sha256),
            ).fetchone()[0]
            db.execute(
                """INSERT INTO occurrence (content_id, relative_path, identity_json, metadata_json)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT (content_id, relative_path, identity_json) DO NOTHING""",
                (content_id, relative_path, identity, metadata),
            )
            occurrence_id = db.execute(
                """SELECT id FROM occurrence
                   WHERE content_id = ? AND relative_path = ? AND identity_json = ?""",
                (content_id, relative_path, identity),
            ).fetchone()[0]
            return content_id, occurrence_id

    def get_content(self, content_id):
        """Return a content snapshot with session presence and without its URI."""
        with self._transaction() as db:
            row = db.execute(
                """SELECT id, channel_id, sha256, archive_id, state, video_id, uploaded_bytes,
                          resumable_uri IS NOT NULL AS has_session, retry_count, next_retry_at,
                          retry_target, last_error, created_at, updated_at
                   FROM content WHERE id = ?""",
                (content_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def get_occurrence(self, occurrence_id):
        """Return the occurrence snapshot, including serialized plan and move intent."""
        with self._transaction() as db:
            row = db.execute("SELECT * FROM occurrence WHERE id = ?", (occurrence_id,)).fetchone()
            return dict(row) if row is not None else None

    def pending_occurrences(self):
        """Return nonterminal occurrence IDs in registration order for recovery."""
        with self._transaction() as db:
            return [row[0] for row in db.execute(
                "SELECT id FROM occurrence WHERE state NOT IN ('DONE','ERROR') ORDER BY id"
            )]

    @staticmethod
    def _require_change(cursor):
        if cursor.rowcount != 1:
            raise RepositoryError("Invalid state transition")

    def begin_upload(self, content_id):
        """Commit intent before creating a session for fresh content.

        An interrupted UPLOADING row without a session requires review.
        Local state alone cannot authorize recreating an uncertain upload.
        """
        with self._transaction() as db:
            self._require_change(db.execute(
                """UPDATE content SET state = 'UPLOADING', updated_at = unixepoch()
                   WHERE id = ? AND state = 'PENDING' AND video_id IS NULL
                         AND resumable_uri IS NULL""",
                (content_id,),
            ))

    def save_session(self, content_id, uri):
        """Persist the newly issued URI before any media transfer."""
        if not isinstance(uri, str) or not uri.strip():
            raise RepositoryError("Session URI is required")
        with self._transaction() as db:
            self._require_change(db.execute(
                """UPDATE content SET resumable_uri = ?, updated_at = unixepoch()
                   WHERE id = ? AND state = 'UPLOADING' AND resumable_uri IS NULL""",
                (uri, content_id),
            ))

    def session_for_transfer(self, content_id):
        """Return the sensitive active URI for the adapter. Never log the return value.

        After restart, query the server's offset before sending further bytes.
        """
        with self._transaction() as db:
            row = db.execute(
                """SELECT resumable_uri FROM content
                   WHERE id = ? AND state = 'UPLOADING' AND resumable_uri IS NOT NULL""",
                (content_id,),
            ).fetchone()
            if row is None:
                raise RepositoryError("No transferable session")
            return row[0]

    def save_offset(self, content_id, offset):
        """Persist the server-confirmed offset, including corrections after a probe."""
        if type(offset) is not int or not 0 <= offset < 2**63:
            raise RepositoryError("Invalid upload offset")
        with self._transaction() as db:
            self._require_change(db.execute(
                """UPDATE content SET uploaded_bytes = ?, updated_at = unixepoch()
                   WHERE id = ? AND state = 'UPLOADING' AND resumable_uri IS NOT NULL""",
                (offset, content_id),
            ))

    def mark_unknown(self, content_id):
        """Block automation when remote completion cannot be determined."""
        with self._transaction() as db:
            self._require_change(db.execute(
                """UPDATE content SET state = 'UNKNOWN', updated_at = unixepoch(),
                       next_retry_at = NULL, retry_target = NULL
                   WHERE id = ? AND (state = 'UPLOADING' OR
                       (state = 'RETRY_WAIT' AND retry_target = 'UPLOADING'))""",
                (content_id,),
            ))

    def record_video(self, content_id, video_id):
        """Persist success immediately or bind a positively reconciled video.

        For UNKNOWN the caller must verify the archive UUID and channel match.
        The existing ID is immutable and recording that same ID is idempotent.
        """
        if not isinstance(video_id, str) or not video_id.strip():
            raise RepositoryError("Video ID is required")
        with self._transaction() as db:
            self._require_change(db.execute(
                """UPDATE content SET video_id = ?, state = 'UPLOADED', resumable_uri = NULL,
                       last_error = NULL, updated_at = unixepoch()
                   WHERE id = ? AND (state = 'UNKNOWN'
                       OR (state = 'UPLOADING' AND resumable_uri IS NOT NULL)
                       OR (state = 'UPLOADED' AND video_id = ?))""",
                (video_id, content_id, video_id),
            ))

    def defer_upload(self, content_id, next_retry_at, reason_code):
        """Persist a Unix-second deadline and retry target for unambiguous work.

        An active upload can only resume its saved session. Use a static reason
        code from the caller, never a raw exception or external response.
        """
        if type(next_retry_at) is not int or not 0 <= next_retry_at < 2**63:
            raise RepositoryError("Invalid retry deadline")
        if not isinstance(reason_code, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,39}", reason_code):
            raise RepositoryError("Invalid retry reason code")
        with self._transaction() as db:
            self._require_change(db.execute(
                """UPDATE content SET retry_target = state, state = 'RETRY_WAIT',
                       next_retry_at = ?, last_error = ?, retry_count = retry_count + 1,
                       updated_at = unixepoch()
                   WHERE id = ? AND (state = 'PENDING'
                       OR (state = 'UPLOADING' AND resumable_uri IS NOT NULL))""",
                (next_retry_at, reason_code, content_id),
            ))

    def resume_due_upload(self, content_id):
        """Restore the saved retry target once its persisted deadline is due."""
        with self._transaction() as db:
            self._require_change(db.execute(
                """UPDATE content SET state = retry_target, retry_target = NULL,
                       next_retry_at = NULL, updated_at = unixepoch()
                   WHERE id = ? AND state = 'RETRY_WAIT' AND next_retry_at <= ?""",
                (content_id, int(time.time())),
            ))

    def advance_occurrence(self, occurrence_id, expected, target):
        """Start verification, record verified video, or explicitly requeue ERROR.

        VERIFYING enters PLAYLIST_PENDING after private/processing verification.
        Retrying ERROR preserves the content's upload identity and restrictions.
        """
        if (expected, target) not in _OCCURRENCE_TRANSITIONS:
            raise RepositoryError("Invalid occurrence transition")
        with self._transaction() as db:
            self._require_change(db.execute(
                """UPDATE occurrence SET state = ?, destination_path = NULL,
                       move_intent_json = NULL, updated_at = unixepoch()
                   WHERE id = ? AND state = ? AND (? = 'ERROR' OR EXISTS (
                       SELECT 1 FROM content WHERE id = occurrence.content_id AND video_id IS NOT NULL
                   ))""",
                (target, occurrence_id, expected, expected),
            ))

    @staticmethod
    def _move_row(db, occurrence_id, expected, error):
        row = db.execute(
            """SELECT occurrence.*, content.sha256, content.video_id, content.resumable_uri
               FROM occurrence JOIN content ON content.id = occurrence.content_id
               WHERE occurrence.id = ? AND occurrence.state = ?
                   AND (content.state = 'UPLOADED' OR (? AND content.state = 'PENDING'))""",
            (occurrence_id, expected, error),
        ).fetchone()
        if row is None:
            raise RepositoryError("Invalid move transition")
        return row

    def plan_move(self, occurrence_id, expected, destination, intent, *, error=False):
        """Commit the replay plan before touching files.

        The JSON object has source (income-relative), destination (layout-root
        relative), sha256, size in bytes, and identity (scanner's device, inode,
        size, mtime_ns, ctime_ns, serialized as an array). Paths are stored with
        forward slashes. Result is the sanitized JSON object to publish, with
        video_id for success or error_code for failure. Sidecars contains
        result_path (destination plus .youtube.json or .error.json) and metadata
        (an empty list or one source/destination pair with .metadata.yaml added
        to each video path). Shared metadata.yaml stays in income.

        Successful moves require verified video and completed playlists.
        Error moves require a definitive local or processing failure.
        """
        if expected not in (("PENDING", "VERIFYING", "PLAYLIST_PENDING") if error else ("PLAYLIST_PENDING",)):
            raise RepositoryError("Invalid move transition")
        destination = _relative_path(destination)
        target = "ERROR_PENDING" if error else "MOVE_PENDING"
        with self._transaction() as db:
            row = self._move_row(db, occurrence_id, expected, error)
            encoded = _move_intent(row, destination, intent, error)
            db.execute(
                """UPDATE occurrence SET state = ?, destination_path = ?,
                       move_intent_json = ?, updated_at = unixepoch() WHERE id = ?""",
                (target, destination, encoded, occurrence_id),
            )

    def finish_move(self, occurrence_id, expected):
        """Record completion after the caller verifies the move and its sidecars."""
        target = {"MOVE_PENDING": "DONE", "ERROR_PENDING": "ERROR"}.get(expected)
        if target is None:
            raise RepositoryError("Invalid move completion")
        error = target == "ERROR"
        with self._transaction() as db:
            row = self._move_row(db, occurrence_id, expected, error)
            try:
                intent = json.loads(row["move_intent_json"])
            except (TypeError, ValueError):
                raise RepositoryError("Invalid persisted move intent") from None
            _move_intent(row, _relative_path(row["destination_path"]), intent, error)
            db.execute(
                "UPDATE occurrence SET state = ?, updated_at = unixepoch() WHERE id = ?",
                (target, occurrence_id),
            )

    def backup(self, destination):
        """Publish an integrity-checked SQLite snapshot to a fresh local path.

        The destination directory must support hard links. A crash before
        publication can leave an unpublished temporary file. Treat snapshots
        as sensitive local state and close the live repository before restore.
        Reconcile against remote state before allowing uploads from a restored
        snapshot, which may predate later successful uploads.
        """
        if self._db is None or self._failed:
            raise RepositoryError("Repository unavailable")
        try:
            self._publish_backup(Path(destination))
        except FileExistsError:
            raise RepositoryError("Backup destination already exists") from None
        except (OSError, sqlite3.Error):
            raise RepositoryError("SQLite backup failed") from None

    def _publish_backup(self, destination):
        destination, parent = _local_path(destination)
        if destination.drive.casefold() != self._opened_path.drive.casefold() or (
            parent.st_dev != self._opened_parent.st_dev
        ):
            raise RepositoryError("Backup must use the repository volume")
        db_name = self._opened_path.name.casefold()
        if os.path.samestat(parent, self._opened_parent) and destination.name.casefold() in {
            "run.lock", db_name, *(db_name + suffix for suffix in _SQLITE_SIDECARS)
        }:
            raise RepositoryError("Backup destination is reserved by the repository")
        for suffix in ("", *_SQLITE_SIDECARS):
            if _existing_leaf(destination.with_name(destination.name + suffix)) is not None:
                raise FileExistsError
        with tempfile.TemporaryDirectory(prefix=".repository-backup-", dir=destination.parent) as work:
            snapshot = Path(work) / "snapshot.db"
            target = sqlite3.connect(snapshot)
            try:
                def stop_if_busy(status, remaining, total):
                    if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                        raise RepositoryError("SQLite backup source is busy")

                self._db.backup(target, pages=128, progress=stop_if_busy)
                if target.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise RepositoryError("Backup failed integrity check")
                # Publish one self-contained file, independent of the source journal mode.
                mode = target.execute("PRAGMA journal_mode = DELETE").fetchone()[0]
                if mode != "delete":
                    raise RepositoryError("Backup journal mode is unavailable")
            finally:
                target.close()
            with snapshot.open("r+b") as handle:
                os.fsync(handle.fileno())
            if os.name == "nt":
                os.link(snapshot, destination)
            else:
                directory = os.open(destination.parent, os.O_RDONLY)
                try:
                    os.link(snapshot, destination)
                    try:
                        os.fsync(directory)
                    except OSError:
                        # The published name belongs to this backup under the
                        # same trusted-directory model as the repository lock.
                        destination.unlink()
                        raise
                finally:
                    os.close(directory)


def restore_snapshot(source, destination, *, expected_sha256):
    """Verify and publish a snapshot as a fresh sibling database.

    Use a controlled local directory and cooperate through its run.lock. The
    caller supplies a checksum recorded independently of the restore attempt.
    Existing databases and SQLite sidecars are preserved.
    """
    source, source_parent = _local_path(source)
    destination, destination_parent = _local_path(destination)
    if source.parent != destination.parent or not os.path.samestat(source_parent, destination_parent):
        raise RepositoryError("Restore paths must be in the same directory")
    if (source.suffix.casefold() != ".db" or destination.suffix.casefold() != ".db"
            or source.name.casefold() == destination.name.casefold()):
        raise RepositoryError("Restore requires distinct database filenames")
    if not isinstance(expected_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
        raise RepositoryError("Restore requires a SHA-256 checksum")

    def check_sidecars(path):
        for suffix in _SQLITE_SIDECARS:
            if _existing_leaf(path.with_name(path.name + suffix)) is not None:
                raise RepositoryError("Restore refuses SQLite sidecars")

    def check_destination():
        if _existing_leaf(destination) is not None:
            raise RepositoryError("Restore destination already exists")
        check_sidecars(destination)

    try:
        with process_lock(source.parent / "run.lock"):
            check_destination()
            _check_file(source)
            check_sidecars(source)
            published = None
            try:
                with tempfile.TemporaryDirectory(prefix=".repository-restore-", dir=source.parent) as work:
                    staged = Path(work) / "snapshot.db"
                    with source.open("rb") as original, staged.open("xb") as copy:
                        shutil.copyfileobj(original, copy)
                        copy.flush()
                        os.fsync(copy.fileno())
                    with staged.open("rb") as copy:
                        header = copy.read(20)
                        copy.seek(0)
                        checksum = hashlib.file_digest(copy, "sha256").hexdigest()
                    if checksum != expected_sha256:
                        raise RepositoryError("Restore checksum mismatch")
                    if not header.startswith(b"SQLite format 3\x00") or header[18:20] != b"\x01\x01":
                        raise RepositoryError("Restore requires a standalone rollback-journal snapshot")
                    with closing(sqlite3.connect(f"{staged.as_uri()}?mode=ro", uri=True, timeout=0)) as db:
                        if (db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
                                or db.execute("PRAGMA foreign_key_check").fetchone() is not None
                                or db.execute("PRAGMA user_version").fetchone() != (SCHEMA_VERSION,)):
                            raise RepositoryError("Snapshot integrity or schema verification failed")
                        # Force resolution of the tables the restored application requires.
                        db.execute("SELECT id, state FROM content LIMIT 0")
                        db.execute("SELECT id, content_id, state FROM occurrence LIMIT 0")
                    check_sidecars(staged)
                    check_sidecars(source)
                    check_destination()
                    # A hard link publishes the fully verified inode without replacing any name.
                    staged_info = staged.stat()
                    os.link(staged, destination)
                    published = staged_info
                    if os.name != 'nt':
                        directory = os.open(destination.parent, os.O_RDONLY)
                        try:
                            os.fsync(directory)
                        finally:
                            os.close(directory)
            except BaseException:
                existing = _existing_leaf(destination) if published is not None else None
                if existing is not None and os.path.samestat(existing, published):
                    destination.unlink()
                raise
    except (OSError, sqlite3.Error):
        raise RepositoryError("SQLite restore failed") from None
