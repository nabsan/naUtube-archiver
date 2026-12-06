"""Offline commands and the explicitly gated live pilot."""
import argparse
from contextlib import closing
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
import tempfile
import tomllib
from importlib.resources import files
from pathlib import Path, PureWindowsPath
from uuid import uuid4

from .auth import GoogleOAuth, OAuthUnavailable
from .resumable import Outcome
from .youtube import LiveYouTube, RequestRejected

from .config import (
    ConfigError, absolute, checked_stat, layout_for, load_config, require_directory, require_file,
)
from .metadata import preview
from .fileops import move_verified_source_to_done
from .repository import (
    SCHEMA_VERSION, Repository, RepositoryError, _SQLITE_SIDECARS, _check_file, _local_path,
    restore_snapshot,
)
from .scanner import scan


EXAMPLES = ("config.yaml", "categories.yaml")


def publish_example(target, data):
    require_directory(target.parent)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".init-", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())

        require_directory(target.parent)
        require_file(temporary)
        try:
            os.link(temporary, target)
        except FileExistsError:
            require_file(target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def initialize(layout):
    pending_directories = []
    require_directory(layout.root.parent)
    for directory in layout.directories():
        try:
            require_directory(directory)
        except FileNotFoundError:
            pending_directories.append(directory)

    packaged = files("nautube_archiver").joinpath("config_examples")
    if not packaged.is_dir():
        packaged = Path(__file__).absolute().parents[2] / "config_examples"
    missing_examples = {}
    for name in EXAMPLES:
        target = layout.config / name
        try:
            require_file(target)
        except FileNotFoundError:
            missing_examples[target] = packaged.joinpath(name).read_bytes()

    for directory in pending_directories:
        require_directory(directory.parent)
        directory.mkdir(exist_ok=True)
        require_directory(directory)
    for target, data in missing_examples.items():
        publish_example(target, data)


def local_state_summary(db_path):
    path, _ = _local_path(db_path)
    summary = {"database": "missing", "content": {}, "occurrence": {}}
    _check_file(path)
    try:
        with path.open("rb") as handle:
            header = handle.read(20)
    except FileNotFoundError:
        return summary

    # A read-only SQLite connection can create auxiliary files in WAL mode.
    if 2 in header[18:20]:
        raise RepositoryError("Unsupported journal mode for local status")
    for suffix in _SQLITE_SIDECARS:
        try:
            path.with_name(path.name + suffix).lstat()
        except FileNotFoundError:
            continue
        raise RepositoryError("Database has active or unrecovered journal files")

    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=0)) as db:
        db.execute("BEGIN")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0 and db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone() is None:
            summary["database"] = "empty"
            return summary
        if version != SCHEMA_VERSION:
            raise RepositoryError("Unsupported repository schema version")
        summary["database"] = "ready"
        summary["content"] = dict(db.execute(
            "SELECT state, count(*) FROM content GROUP BY state ORDER BY state"
        ))
        # Repository UPLOADED records an ID before privacy and processing checks.
        if "UPLOADED" in summary["content"]:
            summary["content"]["VIDEO_ID_RECORDED"] = summary["content"].pop("UPLOADED")
        summary["occurrence"] = dict(db.execute(
            "SELECT state, count(*) FROM occurrence GROUP BY state ORDER BY state"
        ))
    return summary


_PLAN_APPROVAL = "APPROVE-ONE-VIDEO-PLAN"
_PLAN_CONFIRMATION = "PRIVATE-ONE-VIDEO"


class _ArgumentError(Exception):
    pass


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise _ArgumentError(message)


def _write_json(result):
    print(json.dumps(result, ensure_ascii=True, indent=2))


def _gate_layout(root, income, *, allow_production=False):
    # Resolve lexically before layout_for can compare filesystem identities.
    paths = []
    for raw in (root, income):
        if raw is None:
            paths.append(None)
            continue
        windows = PureWindowsPath(raw)
        if windows.drive and (not windows.is_absolute() or windows.drive.startswith("\\")
                              or (not allow_production and windows.drive.casefold() == "f:")):
            raise ConfigError("An ordinary non-production local path is required")
        path = absolute(raw)
        if not allow_production and path.drive.casefold() == "f:":
            raise ConfigError("Production drive is excluded")
        paths.append(path)
    root_path, income_path = paths
    if root_path is not None and income_path is not None and root_path != income_path.parent:
        raise ConfigError("The income directory must be a direct child of the root")
    # Derive a single root spelling, preventing layout_for from probing mismatched aliases.
    layout = layout_for(None, income_path) if income_path is not None else layout_for(root_path, None)
    _local_path(layout.root)
    return layout


def _preflight(args, *, allow_production=False):
    layout = config = None
    checks = {
        "live_approval": "missing",
        "interpreter": "supported" if sys.version_info >= (3, 12) and sys.executable else "unsupported",
        "root_layout": "unavailable",
        "config": "unchecked",
        "configured_channel": "unchecked",
        "channel_identity": "unchecked",
        "audience": "unchecked",
        "video_privacy": "unchecked",
        "playlist_privacy": "unchecked",
        "oauth": "unverified",
        "authenticated_channel": "unverified",
        "production_write_permissions": "unverified",
        "live_capability": "disabled",
    }
    try:
        layout = _gate_layout(args.root, args.income, allow_production=allow_production)
    except (ConfigError, RepositoryError, OSError, ValueError):
        checks["root_layout"] = "invalid_or_excluded"
    if layout is not None:
        try:
            for directory in layout.directories():
                require_directory(directory)
        except (ConfigError, OSError, ValueError):
            pass
        else:
            checks["root_layout"] = "validated"
        try:
            require_directory(layout.config)
            for name in EXAMPLES:
                _check_file(layout.config / name)
            config, _ = load_config(layout.config)
        except (ConfigError, RepositoryError, OSError, ValueError):
            checks["config"] = "invalid_or_unavailable"
        else:
            checks["config"] = "validated"
            youtube = config["youtube"]
            configured = youtube["channel_id"]
            checks["configured_channel"] = "present" if configured else "missing"
            if configured:
                checks["channel_identity"] = (
                    "expected_channel_missing" if args.expected_channel is None else
                    "match" if args.expected_channel == configured else "mismatch"
                )
            else:
                checks["channel_identity"] = "configured_channel_missing"
            checks["audience"] = "missing" if youtube["made_for_kids"] is None else "explicit"
            checks["video_privacy"] = youtube["privacy_status"]
            checks["playlist_privacy"] = config["playlist"]["privacy_status"]
    return layout, config, checks


def _pilot_refusal(reasons):
    _write_json({"phase": "P7", "mode": "refused", "live_ready": False, "reasons": reasons})
    return 3


def _selected_candidate(value):
    windows = PureWindowsPath(value)
    parts = value.split("/")
    if (
        windows.anchor or any(part in ("", ".", "..") for part in parts)
        or any(char in value for char in '\\:*?"<>|')
        or any(ord(char) < 32 for char in value)
        or any(part.endswith((" ", ".")) or PureWindowsPath(part).is_reserved() for part in parts)
        or _PLAN_APPROVAL in value
    ):
        return None
    return Path(*parts)


def _pilot_plan(args):
    reasons = []
    live = args.command == "pilot-upload"
    if live and not args.live:
        return _pilot_refusal(["explicit_live_flag_required"])
    if args.approval_token != [_PLAN_APPROVAL]:
        reasons.append("explicit_plan_approval_required")
    if args.confirm != [_PLAN_CONFIRMATION]:
        reasons.append("second_private_confirmation_required")
    candidate = _selected_candidate(args.candidate[0]) if len(args.candidate) == 1 else None
    if candidate is None:
        reasons.append("exactly_one_safe_relative_candidate_required")
    if not args.expected_channel:
        reasons.append("expected_channel_required")
    if reasons:
        return _pilot_refusal(reasons)

    # Only this call follows the live flag and both P7 approvals.
    layout, config, checks = _preflight(args, allow_production=live)
    required = {
        "root_layout": "validated", "config": "validated", "interpreter": "supported",
        "channel_identity": "match", "audience": "explicit",
        "video_privacy": "private", "playlist_privacy": "private",
    }
    reasons = [key for key, expected in required.items() if checks[key] != expected]
    if reasons:
        return _pilot_refusal(reasons)

    source = config["source"]
    if ((len(candidate.parts) != 1 and not source["recursive"])
            or candidate.suffix.lower() not in source["extensions"]):
        return _pilot_refusal(["candidate_outside_configured_scope"])
    try:
        info = checked_stat(layout.income / candidate)
    except (ConfigError, OSError, ValueError):
        return _pilot_refusal(["candidate_unavailable_or_unsafe"])
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        return _pilot_refusal(["candidate_unavailable_or_unsafe"])

    _, categories = load_config(layout.config)
    metadata_plan = preview(layout.income, candidate, config, categories)
    if live:
        return _pilot_upload(layout, config["youtube"], candidate, info, metadata_plan)

    _write_json({
        "phase": "P7", "mode": "plan_only", "live_ready": False,
        "candidate": candidate.as_posix(), "video_privacy": "private", "playlist_privacy": "private",
        "metadata_plan": metadata_plan,
        "plan_approval": "confirmed", "private_confirmation": "confirmed",
        "channel_identity": "configured_match", "live_approval_required": True,
    })
    return 0


def _pilot_upload(layout, config, candidate, info, metadata_plan):
    """Record a one-shot intent in the operational config directory."""
    token_path = layout.config / "token.json"
    journal_path = layout.config / "pilot-upload.jsonl"
    archive_id = str(uuid4())
    source_digest = hashlib.sha256()
    with (layout.income / candidate).open("rb") as digest_stream:
        for block in iter(lambda: digest_stream.read(1024 * 1024), b""):
            source_digest.update(block)
    sha256 = source_digest.hexdigest()
    ledger_path = layout.config / "live_content_history.db"
    with sqlite3.connect(ledger_path) as ledger:
        ledger.execute("CREATE TABLE IF NOT EXISTS uploaded_content (channel TEXT NOT NULL, sha256 TEXT NOT NULL, video_id TEXT NOT NULL, PRIMARY KEY(channel, sha256))")
        known = ledger.execute("SELECT video_id FROM uploaded_content WHERE channel=? AND sha256=?", (config["channel_id"], sha256)).fetchone()
    if known:
        with closing(GoogleOAuth.from_token_file(token_path)) as http:
            adapter = LiveYouTube(config["channel_id"], live=True, http_factory=lambda: http)
            outcome = adapter.wait_verified(known[0], config["made_for_kids"])
        verified = outcome is Outcome.VERIFIED
        if verified:
            move_verified_source_to_done(layout, candidate.as_posix())
        _write_json({"mode": "content_history", "verified": verified, "outcome": outcome.value})
        return 0 if verified else 3
    if journal_path.exists():
        rows = [json.loads(line) for line in journal_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        intent = next((row for row in rows if row.get("state") == "intent"), {})
        video_id = next((row["video_id"] for row in reversed(rows) if row.get("video_id")), None)
        session = next((row for row in reversed(rows) if row.get("session_uri")), None)
        if intent.get("candidate") == candidate.as_posix() and session and not video_id:
            if intent.get("total") != info.st_size:
                return _pilot_refusal(["checkpoint_source_size_mismatch"])
            with closing(GoogleOAuth.from_token_file(token_path)) as http:
                adapter = LiveYouTube(config["channel_id"], live=True, http_factory=lambda: http)
                with journal_path.open("a", encoding="utf-8") as journal:
                    def persist_resume(uri, offset, remote_id):
                        journal.write(json.dumps({"session_uri": uri, "offset": offset, "video_id": remote_id}) + "\n")
                        journal.flush()
                        os.fsync(journal.fileno())
                    with (layout.income / candidate).open("rb") as stream:
                        decision = adapter.upload(stream, total=info.st_size,
                            title=intent.get("title", metadata_plan["planned_title"]), archive_id=intent["archive_id"],
                            privacy=config["privacy_status"], made_for_kids=config["made_for_kids"],
                            persist=persist_resume, session_uri=session["session_uri"],
                            saved_offset=session.get("offset", 0))
                video_id = decision.video_id
            if not video_id:
                return _pilot_refusal(["existing_session_requires_reconciliation"])
        if intent.get("candidate") == candidate.as_posix() and video_id:
            with sqlite3.connect(ledger_path) as ledger:
                ledger.execute("INSERT OR IGNORE INTO uploaded_content VALUES (?, ?, ?)",
                               (config["channel_id"], sha256, video_id))
            with closing(GoogleOAuth.from_token_file(token_path)) as http:
                adapter = LiveYouTube(config["channel_id"], live=True, http_factory=lambda: http)
                outcome = adapter.wait_verified(video_id, config["made_for_kids"])
            verified = outcome is Outcome.VERIFIED
            if verified:
                move_verified_source_to_done(layout, candidate.as_posix())
            _write_json({"mode": "verification_resume", "verified": verified,
                         "outcome": outcome.value})
            return 0 if verified else 3
        return _pilot_refusal(["existing_pilot_checkpoint_requires_review"])
    # A terminal journal containing a video ID is an upload ledger. Never
    # allow a manually moved checkpoint to make the same source upload again.
    for prior in layout.config.glob("pilot-upload*.jsonl"):
        if prior == journal_path:
            continue
        try:
            rows = [json.loads(line) for line in prior.read_text(encoding="utf-8").splitlines() if line.strip()]
        except (OSError, ValueError, json.JSONDecodeError):
            continue
        intent = next((row for row in rows if row.get("state") == "intent"), None)
        video = next((row.get("video_id") for row in rows if row.get("video_id")), None)
        if intent and video and intent.get("candidate") == candidate.as_posix():
            return _pilot_refusal(["existing_candidate_video_id_requires_reconciliation"])
    try:
        _check_file(token_path)
        require_file(token_path)
        _check_file(layout.income / candidate)
        with (layout.income / candidate).open("rb") as stream:
            opened = os.fstat(stream.fileno())
            if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                    or not os.path.samestat(info, opened) or opened.st_size <= 0
                    or (info.st_size, info.st_mtime_ns) != (opened.st_size, opened.st_mtime_ns)):
                return _pilot_refusal(["candidate_unavailable_or_unsafe"])
            with journal_path.open("x", encoding="utf-8") as journal:
                def record(**data):
                    journal.write(json.dumps(data) + "\n")
                    journal.flush()
                    os.fsync(journal.fileno())

                def persist(uri, offset, video_id):
                    record(session_uri=uri, offset=offset, video_id=video_id)
                    if video_id:
                        with sqlite3.connect(ledger_path) as ledger:
                            ledger.execute("INSERT OR IGNORE INTO uploaded_content VALUES (?, ?, ?)",
                                           (config["channel_id"], sha256, video_id))

                record(state="intent", candidate=candidate.as_posix(), archive_id=archive_id,
                       total=opened.st_size, channel_id=config["channel_id"],
                       title=metadata_plan["planned_title"], metadata_plan=metadata_plan)
                with closing(GoogleOAuth.from_token_file(token_path)) as http:
                    adapter = LiveYouTube(config["channel_id"], live=True, http_factory=lambda: http)
                    decision = adapter.upload(
                        stream, total=opened.st_size, title=metadata_plan["planned_title"],
                        archive_id=archive_id, privacy=config["privacy_status"],
                        made_for_kids=config["made_for_kids"], persist=persist,
                    )
                    rejection_reason = getattr(adapter, "last_rejection_reason", None)
                    if rejection_reason == "daily_upload_limit_reached":
                        from datetime import datetime, timezone, timedelta
                        today = datetime.now(timezone(timedelta(hours=9))).date().isoformat()
                        lock_dir = layout.root / "logs" / "lock_files"
                        lock_dir.mkdir(parents=True, exist_ok=True)
                        (lock_dir / f"quota-{today}.lock").touch(exist_ok=True)
                    if decision.video_id and decision.outcome is Outcome.VERIFY_VIDEO:
                        from dataclasses import replace
                        decision = replace(decision, outcome=adapter.wait_verified(
                            decision.video_id, config["made_for_kids"]))
                # A remote video ID means the mutation completed. Even if the
                # first read-back is incomplete, persist it as pending rather
                # than rejected so a retry cannot create a duplicate upload.
                journal_state = ("verification_pending"
                                 if decision.video_id and decision.outcome is Outcome.REJECTED
                                 else decision.outcome.value)
                record(state=journal_state,
                       video_id=decision.video_id,
                       retry_at=decision.retry_at.isoformat() if decision.retry_at else None,
                       reason=rejection_reason if decision.outcome is Outcome.REJECTED else None)
    except FileExistsError:
        return _pilot_refusal(["existing_pilot_checkpoint_requires_review"])
    except (ConfigError, RepositoryError, OSError, ValueError, OAuthUnavailable, RequestRejected):
        return _pilot_refusal(["live_pilot_stopped_check_local_checkpoint"])
    verified = decision.outcome is Outcome.VERIFIED and decision.video_id is not None
    if verified:
        move_verified_source_to_done(layout, candidate.as_posix())
    public_outcome = ("verification_pending"
                      if decision.video_id and decision.outcome is Outcome.REJECTED
                      else decision.outcome.value)
    _write_json({"phase": "P7", "mode": "live_pilot", "verified": verified,
                 "outcome": public_outcome,
                 "reason": rejection_reason if decision.outcome is Outcome.REJECTED else None})
    return 0 if verified else 3


_AUDIT_IGNORE_RULES = {
    "/config/", "/income/", "/done/", "/error/", "/logs/",
    "token.json", "client_secrets.json", "credentials.json", "*.db", "*.db-*", "*.log",
}
_AUDIT_PACKAGE_FILES = {
    "pyproject.toml", ".gitignore", "AGENTS.md", "HARNESS_GUIDE.md", "README.md", "README_JP.md",
    "docs/design.md", "docs/decisions.md", "docs/implementation-plan.md", "docs/operations.md",
    "scripts/run.ps1", "scripts/register_task.ps1",
}
_AUDIT_EXAMPLES = {f"config_examples/{name}": f"nautube_archiver/config_examples/{name}" for name in EXAMPLES}
_AUDIT_CODE = re.compile(r"src/nautube_archiver/[a-z_]+\.py")
_AUDIT_TEST = re.compile(r"tests/(?:unit|integration)/test_[a-z0-9_]+\.py")
_CREDENTIAL_NAME = re.compile(r"token|credentials?|secret|private[_-]?key|^\.env(?:\.|$)", re.I)


def _audit_release_rules():
    project = Path(__file__).absolute().parents[2]
    findings = {"ignore": "unavailable", "package": "unavailable"}
    if Path(__file__).absolute().parent.parent.name != "src":
        return findings
    try:
        ignore = project / ".gitignore"
        _check_file(ignore)
        rules = set(ignore.read_text(encoding="utf-8").splitlines())
        findings["ignore"] = (
            "required_rules_declared" if _AUDIT_IGNORE_RULES <= rules
            and not any(line.startswith("!") for line in rules) else "needs_review"
        )
    except (OSError, ValueError, RepositoryError):
        pass
    try:
        path = project / "pyproject.toml"
        _check_file(path)
        manifest = tomllib.loads(path.read_text(encoding="utf-8"))
        build = manifest["tool"]["hatch"]["build"]
        targets = build["targets"]
        sdist = targets["sdist"]["only-include"]
        wheel = targets["wheel"]["only-include"]
        forced = targets["wheel"]["force-include"]
        safe = (
            set(build) == {"ignore-vcs", "targets"} and build["ignore-vcs"] is True
            and set(targets) == {"sdist", "wheel"}
            and set(targets["sdist"]) == {"only-include"}
            and set(targets["wheel"]) == {"only-include", "sources", "force-include"}
            and targets["wheel"]["sources"] == ["src"]
            and type(sdist) is list and type(wheel) is list and bool(wheel)
            and all(isinstance(name, str) and not _CREDENTIAL_NAME.search(name)
                    and (name in _AUDIT_PACKAGE_FILES or name in _AUDIT_EXAMPLES
                         or _AUDIT_CODE.fullmatch(name) or _AUDIT_TEST.fullmatch(name))
                    for name in sdist)
            and all(isinstance(name, str) and not _CREDENTIAL_NAME.search(name)
                    and _AUDIT_CODE.fullmatch(name) for name in wheel)
            and set(wheel) <= set(sdist)
            and _AUDIT_EXAMPLES.keys() <= set(sdist)
            and forced == _AUDIT_EXAMPLES
        )
        findings["package"] = "scoped_allowlist_declared" if safe else "needs_review"
    except (OSError, ValueError, TypeError, KeyError, RepositoryError):
        pass
    return findings


def _audit(args):
    layout, _, checks = _preflight(args)
    credentials = "unchecked"
    if checks["root_layout"] == "validated":
        try:
            with os.scandir(layout.config) as entries:
                credentials = (
                    "names_present" if any(_CREDENTIAL_NAME.search(entry.name) for entry in entries)
                    else "no_matching_names"
                )
        except OSError:
            credentials = "unavailable"
    _write_json({
        "phase": "P8", "mode": "read_only", "live_ready": False, "checks": checks,
        "credential_entries": credentials, "release_rules": _audit_release_rules(),
    })
    return 3 if layout is None else 0


def _checksum(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _exercise_recovery(work):
    backup = work / "backup.db"
    restored = work / "restored.db"
    with Repository(work / "state.db") as repo:
        repo.register_occurrence("synthetic-channel", "a" * 64, "sample.mp4", (1, 2, 3, 4, 5), {})
        repo.backup(backup)

    checksum = _checksum(backup)
    restore_snapshot(backup, restored, expected_sha256=checksum)
    if _checksum(restored) != checksum:
        raise RepositoryError("Rehearsal restore checksum mismatch")
    if local_state_summary(restored) != {
        "database": "ready", "content": {"PENDING": 1}, "occurrence": {"PENDING": 1},
    }:
        raise RepositoryError("Rehearsal restore state mismatch")

    try:
        restore_snapshot(backup, restored, expected_sha256=checksum)
    except RepositoryError:
        if _checksum(restored) != checksum:
            raise RepositoryError("Repeated restore changed the destination") from None
    else:
        raise RepositoryError("Repeated restore was accepted")

    sidecar_target = work / "sidecar-probe.db"
    sidecar_target.with_suffix(".db-wal").touch()
    try:
        restore_snapshot(backup, sidecar_target, expected_sha256=checksum)
    except RepositoryError:
        if sidecar_target.exists() or not sidecar_target.with_suffix(".db-wal").is_file():
            raise RepositoryError("Sidecar refusal changed the destination") from None
    else:
        raise RepositoryError("Restore accepted an existing sidecar")


def _recovery_rehearsal(args):
    result = {"phase": "P9", "mode": "synthetic_rehearsal", "live_ready": False}
    try:
        layout = _gate_layout(args.root, args.income)
        if args.income is not None:
            raise ConfigError("Supply an explicit empty scratch root")
        require_directory(layout.root)
        if any(layout.root.iterdir()):
            raise ConfigError("The scratch root must be empty")
    except (ConfigError, RepositoryError, OSError, ValueError):
        _write_json(dict(result, status="refused", reason="empty_local_scratch_root_required"))
        return 3

    try:
        with tempfile.TemporaryDirectory(prefix="recovery-", dir=layout.root) as work:
            _exercise_recovery(Path(work))
    except (ConfigError, RepositoryError, OSError, ValueError, sqlite3.Error):
        _write_json(dict(result, status="failed", reason="synthetic_verification_failed"))
        return 1
    _write_json(dict(result, status="passed", checks={
        "sqlite_integrity": "verified", "checksum": "matched",
        "restored_state": "matched", "existing_destination": "preserved",
        "sqlite_sidecars": "refused", "temporary_state": "removed",
    }))
    return 0


def main(argv=None):
    cli_args = list(sys.argv[1:] if argv is None else argv)
    parser = _ArgumentParser(prog="nautube_archiver", allow_abbrev=False)
    parser.add_argument("--root")
    parser.add_argument("--income")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("init", "doctor", "status", "retry", "reconcile"):
        commands.add_parser(name)
    auth = commands.add_parser("auth", allow_abbrev=False)
    auth.add_argument("--init", action="store_true")
    run = commands.add_parser("run")
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--max-files", type=int)
    preflight = commands.add_parser("preflight", allow_abbrev=False)
    preflight.add_argument("--expected-channel")
    audit = commands.add_parser("audit", allow_abbrev=False)
    audit.add_argument("--expected-channel")
    commands.add_parser("recovery-rehearsal", allow_abbrev=False)
    for name in ("pilot-plan", "pilot-upload"):
        pilot = commands.add_parser(name, allow_abbrev=False)
        pilot.add_argument("--expected-channel")
        pilot.add_argument("--candidate", action="append", default=[])
        pilot.add_argument("--approval-token", action="append", default=[])
        pilot.add_argument("--confirm", action="append", default=[])
        if name == "pilot-upload":
            pilot.add_argument("--live", action="store_true")
    try:
        args = parser.parse_args(cli_args)
    except _ArgumentError as error:
        if {"pilot-plan", "pilot-upload"}.intersection(cli_args):
            return _pilot_refusal(["invalid_pilot_arguments"])
        if any(arg.startswith("--approval-token") for arg in cli_args):
            parser.exit(2, "Invalid approval arguments.\n")
        argparse.ArgumentParser.error(parser, str(error))

    if args.command == "preflight":
        _, _, checks = _preflight(args)
        satisfied = {"supported", "validated", "present", "match", "explicit", "private"}
        _write_json({
            "phase": "P6", "mode": "read_only", "live_ready": False, "checks": checks,
            "unmet": [key for key, status in checks.items() if status not in satisfied],
        })
        return 0
    if args.command in {"pilot-plan", "pilot-upload"}:
        return _pilot_plan(args)
    if args.command == "audit":
        return _audit(args)
    if args.command == "recovery-rehearsal":
        return _recovery_rehearsal(args)
    if args.root is not None and args.income is not None:
        try:
            layout_for(args.root, args.income)
        except ConfigError as error:
            print(str(error), file=sys.stderr)
            return 2
    if args.command == "auth" and args.init:
        try:
            layout = layout_for(args.root, args.income)
            client_secret = layout.config / "client_secret.json"
            token = layout.config / "token.json"
            _check_file(client_secret)
            require_file(client_secret)
            GoogleOAuth.authorize_from_client_secret(client_secret, token)
            _write_json({"phase": "P2", "mode": "oauth_initialized", "token_created": True})
            return 0
        except (ConfigError, RepositoryError, OSError, ValueError, OAuthUnavailable):
            _write_json({"phase": "P2", "mode": "oauth_refused", "token_created": False})
            return 3
    if args.command in {"auth", "retry", "reconcile"} or (
        args.command == "run" and not args.dry_run
    ):
        print("Safety stop: live and state-changing workflows are deferred in P0.", file=sys.stderr)
        return 3
    try:
        layout = layout_for(args.root, args.income)
        if args.command == "init":
            initialize(layout)
            print("Skeleton available. Existing example destinations were preserved.")
            return 0

        for directory in layout.directories():
            require_directory(directory)
        config, categories = load_config(layout.config)
        missing = [
            f"youtube.{key} must be configured before live use"
            for key in ("channel_id", "made_for_kids") if config["youtube"][key] is None
        ]
        result = {
            "phase": "P0", "layout": "validated", "config": "validated",
            "live_ready": False, "readiness_diagnostics": missing,
            "deferred_checks": ["OAuth", "authenticated channel identity", "SQLite state",
                                "write permissions", "FFprobe"],
        }
        if args.command == "status":
            result["phase"] = "P1"
            result["local_state"] = local_state_summary(layout.config / "state.db")
        if args.command == "run":
            if args.max_files is not None and args.max_files < 1:
                raise ConfigError("--max-files must be positive")
            candidates, warnings = scan(layout.income, config["source"])
            result.update(
                mode="dry-run", metadata="local metadata plan",
                candidates=[
                    preview(layout.income, path, config, categories)
                    for path in candidates[:args.max_files]
                ],
                warnings=[{"path": path, "reason": reason} for path, reason in warnings],
            )
        print(json.dumps(result, ensure_ascii=True, indent=2))
        return 0
    except ConfigError as error:
        print(str(error), file=sys.stderr)
        return 2
    except FileNotFoundError:
        print("Required directory or initialization parent unavailable. Check the explicit paths.", file=sys.stderr)
        return 2
    except (RepositoryError, sqlite3.Error):
        print("Unable to read local SQLite state safely.", file=sys.stderr)
        return 1
    except (OSError, ValueError):
        print("Unable to access the requested local layout.", file=sys.stderr)
        return 1
