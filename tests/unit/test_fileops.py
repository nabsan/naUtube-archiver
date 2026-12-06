import hashlib
import json
import os
from pathlib import Path
import stat
from types import SimpleNamespace

import pytest

from nautube_archiver import fileops
from nautube_archiver.config import Layout
from nautube_archiver.fileops import ArchiveReviewRequired, execute_archive, plan_archive
from nautube_archiver.repository import Repository
from nautube_archiver.scanner import signature


@pytest.fixture
def archive(tmp_path):
    layout = Layout(tmp_path, tmp_path / "income")
    for directory in layout.directories():
        directory.mkdir(exist_ok=True)
    # Unicode and a nested path, with several joints that need creating.
    relative = "/".join(["\u6620\u50cf"] + ["nested-folder"] * 6 + ["clip.MOV"])
    source = layout.income / relative
    source.parent.mkdir(parents=True)
    source.write_bytes(b"synthetic video")
    info = signature(source.lstat())
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    return SimpleNamespace(layout=layout, relative=relative, source=source, info=info, digest=digest)


def sidecar(path):
    return path.with_name(path.name + ".metadata.yaml")


def plan(archive, **overrides):
    args = dict(
        identity=archive.info, sha256=archive.digest,
        archive_id="01234567-89ab-cdef-0123-456789abcdef", result={"error_code": "SYNTHETIC"},
        error=True,
    )
    return plan_archive(archive.layout, archive.relative, **(args | overrides))


def inventory(root):
    return {path.relative_to(root).as_posix(): path.read_bytes()
            for area in ("income", "done", "error") for path in (root / area).rglob("*")
            if path.is_file()}


@pytest.fixture
def pending(archive):
    with Repository(archive.layout.config / "state.db") as repository:
        _, occurrence = repository.register_occurrence(
            "synthetic", archive.digest, archive.relative, archive.info, {}
        )
        yield repository, occurrence


def persist(pending, intent):
    repository, occurrence = pending
    repository.plan_move(occurrence, "PENDING", intent["destination"], intent, error=True)


def execute(archive, pending):
    return execute_archive(archive.layout, *pending)


def test_planning_collision_is_read_only_and_archive_verifies(archive, pending):
    shared = archive.source.parent / "metadata.yaml"
    shared.write_bytes(b"shared")
    sidecar(archive.source).write_bytes(b"individual")
    occupied = archive.layout.root / "error" / archive.relative
    occupied.parent.mkdir(parents=True)
    occupied.write_bytes(b"preexisting video")
    before = inventory(archive.layout.root)
    intent = plan(archive)
    assert plan(archive) == intent
    assert inventory(archive.layout.root) == before
    assert archive.digest[:12] in intent["destination"]
    assert "0123456789abcdef0123456789abcdef" in intent["destination"]
    persist(pending, intent)
    assert execute(archive, pending) == "ERROR_PENDING"
    assert execute(archive, pending) == "ERROR_PENDING"
    destination = archive.layout.root / intent["destination"]
    assert signature(fileops._native(destination).lstat()) == archive.info
    assert fileops._native(sidecar(destination)).read_bytes() == b"individual"
    assert occupied.read_bytes() == b"preexisting video"
    assert shared.read_bytes() == b"shared"
    repository, occurrence = pending
    repository.finish_move(occurrence, "ERROR_PENDING")
    assert repository.get_occurrence(occurrence)["state"] == "ERROR"


@pytest.mark.parametrize("suffix", ["", ".error.json", ".metadata.yaml"])
def test_directory_collision_is_read_only(archive, suffix):
    root = archive.layout.root
    occupied = root / ("error/" + archive.relative + suffix)
    occupied.mkdir(parents=True)
    marker = occupied / "keep"
    marker.write_bytes(b"directory contents")
    before = inventory(root)
    intent = plan(archive)
    assert plan(archive) == intent
    assert intent["destination"] != "error/" + archive.relative
    assert archive.digest[:12] in intent["destination"]
    assert inventory(root) == before


@pytest.mark.parametrize("suffix", ["", ".error.json", ".metadata.yaml"])
def test_late_directory_is_invalid_execution_evidence(archive, pending, suffix):
    intent = plan(archive)
    persist(pending, intent)
    root = archive.layout.root
    occupied = root / (intent["destination"] + suffix)
    occupied.mkdir(parents=True)
    before = inventory(root)
    with pytest.raises(ArchiveReviewRequired, match="Unsafe entry"):
        execute(archive, pending)
    assert occupied.is_dir()
    assert inventory(root) == before


@pytest.mark.parametrize("fault", ["link", "reparse"])
def test_unsafe_destination_stops_planning(archive, monkeypatch, fault):
    occupied = archive.layout.root / ("error/" + archive.relative + ".error.json")
    occupied.mkdir(parents=True)
    real_lstat = Path.lstat

    def unsafe(path):
        info = real_lstat(path)
        if path == fileops._native(occupied):
            return SimpleNamespace(
                st_mode=stat.S_IFLNK if fault == "link" else info.st_mode,
                st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT if fault == "reparse" else 0,
                st_dev=info.st_dev,
            )
        return info

    with monkeypatch.context() as patch:
        patch.setattr(Path, "lstat", unsafe)
        with pytest.raises(ArchiveReviewRequired, match="Unsafe entry"):
            plan(archive)
    assert occupied.is_dir()
    assert archive.source.is_file()


@pytest.mark.parametrize(("stem", "extension", "has_sidecar", "collision"), [
    ("a" * 251, ".MOV", False, False),
    ("\U0001f680" * 125 + "a", ".MOV", False, False),
    ("a" * 216, ".MOV", True, True),
    ("\U0001f680" * 108, ".MOV", True, True),
    ("a" * 239, ".AbCdEf012345678", False, False),
    ("\U0001f680" * 112 + "a", ".AbCdEf012345678", True, True),
])
def test_long_source_uses_bounded_alternate(archive, pending, stem, extension, has_sidecar, collision):
    root = archive.layout.root
    archive.relative = stem + extension
    long_source = archive.layout.income / archive.relative
    fileops._rename(archive.source, long_source)
    archive.info = signature(fileops._native(long_source).lstat())
    if has_sidecar:
        fileops._native(sidecar(long_source)).write_bytes(b"individual")
    default = root / "error" / archive.relative
    if collision:
        fileops._native(default).write_bytes(b"keep")
    intent = plan(archive)
    assert plan(archive) == intent
    assert fileops._native(long_source).read_bytes() == b"synthetic video"
    destination = root / intent["destination"]
    result = root / intent["sidecars"]["result_path"]
    marker = f".{archive.digest[:12]}.0123456789abcdef0123456789abcdef{extension}"
    assert destination.name.endswith(marker)
    assert stem.startswith(destination.name[:-len(marker)])
    for artifact in (destination, result, sidecar(destination)):
        assert len(artifact.name.encode("utf-16-le")) // 2 <= 255
        assert not fileops._native(artifact).exists()
    repository, _ = pending
    _, occurrence = repository.register_occurrence("synthetic", archive.digest, archive.relative, archive.info, {})
    persist((repository, occurrence), intent)
    assert execute_archive(archive.layout, repository, occurrence) == "ERROR_PENDING"
    assert not fileops._native(long_source).exists()
    assert fileops._native(destination).read_bytes() == b"synthetic video"
    assert json.loads(fileops._native(result).read_text(encoding="ascii")) == intent["result"]
    if has_sidecar:
        assert fileops._native(sidecar(destination)).read_bytes() == b"individual"
        assert not fileops._native(sidecar(long_source)).exists()
    if collision:
        assert fileops._native(default).read_bytes() == b"keep"


@pytest.mark.parametrize("filename", ["a." + "e" * 253, "a." + "\U0001f680" * 8])
def test_overlong_source_extension_stops_before_writes(archive, filename):
    archive.relative = filename
    source = archive.layout.income / filename
    fileops._rename(archive.source, source)
    archive.info = signature(fileops._native(source).lstat())
    before = inventory(archive.layout.root)
    with pytest.raises(ArchiveReviewRequired, match="Source extension exceeds"):
        plan(archive, destination="error/short.MOV")
    assert inventory(archive.layout.root) == before


def test_suffixless_source_can_plan_error_archive(archive):
    archive.relative = "suffixless"
    source = archive.layout.income / archive.relative
    fileops._rename(archive.source, source)
    archive.info = signature(source.lstat())
    assert plan(archive)["destination"] == "error/suffixless"


@pytest.mark.parametrize("reason", ["file", "directory", "length"])
def test_suffixless_alternate_replays_after_repository_reopen(archive, monkeypatch, reason):
    root = archive.layout.root
    archive.relative = "\U0001f680" * 127 + "a" if reason == "length" else "suffixless"
    source = archive.layout.income / archive.relative
    fileops._rename(archive.source, source)
    archive.info = signature(fileops._native(source).lstat())
    default = root / "error" / archive.relative
    occupied = default
    if reason == "directory":
        default.mkdir()
        occupied = default / "keep"
    if reason != "length":
        occupied.write_bytes(b"preexisting destination")
        sidecar(source).write_bytes(b"individual")
    else:
        assert len(source.name.encode("utf-16-le")) // 2 == 255

    intent = plan(archive)
    assert plan(archive) == intent
    assert intent["source"] == archive.relative
    assert fileops._native(source).read_bytes() == b"synthetic video"
    destination = root / intent["destination"]
    result = root / intent["sidecars"]["result_path"]
    metadata = sidecar(destination)
    assert destination != default
    assert destination.suffix == ""
    assert destination.name.endswith(f"-{archive.digest[:12]}-0123456789abcdef0123456789abcdef")
    for artifact in (destination, result, metadata):
        assert len(artifact.name.encode("utf-16-le")) // 2 <= 255

    real_rename = fileops._rename

    def interrupt(before, after):
        if after == destination:
            raise OSError("synthetic interruption before video rename")
        real_rename(before, after)

    db = archive.layout.config / "state.db"
    with Repository(db) as repository:
        _, occurrence = repository.register_occurrence(
            "synthetic", archive.digest, archive.relative, archive.info, {}
        )
        persist((repository, occurrence), intent)
        row = repository.get_occurrence(occurrence)
        assert row["destination_path"] == intent["destination"]
        assert json.loads(row["move_intent_json"]) == intent
        with monkeypatch.context() as patch:
            patch.setattr(fileops, "_rename", interrupt)
            with pytest.raises(OSError, match="synthetic interruption before video rename"):
                execute_archive(archive.layout, repository, occurrence)

    expected_result = json.dumps(intent["result"], sort_keys=True).encode("ascii") + b"\n"
    assert fileops._native(result).read_bytes() == expected_result
    result_identity = signature(fileops._native(result).lstat())
    assert fileops._native(source).is_file()
    assert not fileops._native(destination).exists()
    with Repository(db) as repository:
        assert repository.get_occurrence(occurrence) == row
        state = execute_archive(archive.layout, repository, occurrence)
        assert state == "ERROR_PENDING"
        assert not fileops._native(source).exists()
        assert fileops._native(destination).read_bytes() == b"synthetic video"
        assert fileops._native(result).read_bytes() == expected_result
        assert signature(fileops._native(result).lstat()) == result_identity
        if reason == "length":
            assert not fileops._native(default).exists()
            assert not fileops._native(metadata).exists()
        else:
            assert occupied.read_bytes() == b"preexisting destination"
            assert fileops._native(metadata).read_bytes() == b"individual"
        repository.finish_move(occurrence, state)
        assert repository.get_occurrence(occurrence)["state"] == "ERROR"


@pytest.mark.parametrize("destination", ["error/a." + "e" * 253, "error/" + "\U0001f680" * 128,
                                         "error/invalid\ud800.MOV"])
def test_unrepresentable_archive_stops_before_writes(archive, destination):
    before = inventory(archive.layout.root)
    with pytest.raises(ArchiveReviewRequired):
        plan(archive, destination=destination)
    assert inventory(archive.layout.root) == before


def test_unpersisted_plan_cannot_execute(archive, pending):
    plan(archive)
    with pytest.raises(ArchiveReviewRequired):
        execute(archive, pending)
    assert archive.source.is_file()


@pytest.mark.parametrize(("operation", "after"), [
    ("result", False), ("result", True), ("video", False), ("video", True),
    ("metadata", False), ("metadata", True),
])
def test_crash_at_rename_boundaries(archive, monkeypatch, operation, after):
    sidecar(archive.source).write_bytes(b"individual")
    shared = archive.source.parent / "metadata.yaml"
    shared.write_bytes(b"shared")
    intent = plan(archive)
    dest = archive.layout.root / intent["destination"]
    result = archive.layout.root / intent["sidecars"]["result_path"]
    target = {"result": result, "video": dest, "metadata": sidecar(dest)}[operation]
    scratch = archive.layout.root / "error" / ".archive-result-existing.tmp"
    scratch.write_bytes(b"independent evidence")
    real_rename = fileops._rename

    def interrupt(source, destination):
        if destination != target or after:
            real_rename(source, destination)
        if destination == target:
            raise OSError("synthetic interruption")

    db = archive.layout.config / "state.db"
    with Repository(db) as repository:
        _, occurrence = repository.register_occurrence(
            "synthetic", archive.digest, archive.relative, archive.info, {}
        )
        persist((repository, occurrence), intent)
        with monkeypatch.context() as patch:
            patch.setattr(fileops, "_rename", interrupt)
            with pytest.raises(OSError, match="synthetic interruption"):
                execute_archive(archive.layout, repository, occurrence)
        interrupted = repository.get_occurrence(occurrence)
        assert interrupted["state"] == "ERROR_PENDING"

    assert target.exists() == after
    published = {path: signature(path.lstat()) for path in (dest, result, sidecar(dest)) if path.exists()}
    with Repository(db) as repository:
        assert repository.get_occurrence(occurrence) == interrupted
        state = execute_archive(archive.layout, repository, occurrence)
        assert state == "ERROR_PENDING"
        assert repository.get_occurrence(occurrence) == interrupted
        assert {path: signature(path.lstat()) for path in published} == published
        assert list(archive.layout.root.rglob("*.MOV")) == [dest]
        assert list(archive.layout.root.rglob("*.metadata.yaml")) == [sidecar(dest)]
        assert list(archive.layout.root.rglob("*.error.json")) == [result]
        assert dest.read_bytes() == b"synthetic video"
        assert sidecar(dest).read_bytes() == b"individual"
        assert shared.read_bytes() == b"shared"
        assert scratch.read_bytes() == b"independent evidence"
        expected_result = json.dumps(intent["result"], sort_keys=True).encode("ascii") + b"\n"
        assert result.read_bytes() == expected_result
        repository.finish_move(occurrence, state)
        assert repository.get_occurrence(occurrence)["state"] == "ERROR"


@pytest.mark.parametrize("correct", [True, False])
def test_independently_moved_metadata(archive, pending, correct):
    sidecar(archive.source).write_bytes(b"individual")
    intent = plan(archive)
    persist(pending, intent)
    dest = archive.layout.root / intent["destination"]
    dest.parent.mkdir(parents=True)
    if correct:
        os.rename(sidecar(archive.source), sidecar(dest))
        assert execute(archive, pending) == "ERROR_PENDING"
    else:
        sidecar(archive.source).unlink()
        sidecar(dest).write_bytes(b"unrelated")
        before = inventory(archive.layout.root)
        with pytest.raises(ArchiveReviewRequired, match="fingerprint"):
            execute(archive, pending)
        assert inventory(archive.layout.root) == before


@pytest.mark.parametrize("fault", ["both", "neither", "hash", "identity", "result", "sidecar", "unplanned"])
def test_ambiguous_evidence_left_intact(archive, pending, fault):
    if fault == "sidecar":
        sidecar(archive.source).write_bytes(b"individual")
    intent = plan(archive)
    if fault == "hash":
        # Use a persisted occurrence with a matching stat signature and a
        # deliberately incorrect content digest.
        repository, _ = pending
        digest = "0" * 64
        _, occurrence = repository.register_occurrence(
            "synthetic", digest, archive.relative, archive.info, {}
        )
        pending = repository, occurrence
        intent["sha256"] = digest
    persist(pending, intent)
    dest = archive.layout.root / intent["destination"]
    dest.parent.mkdir(parents=True)
    if fault == "both":
        dest.write_bytes(b"collision")
    elif fault == "neither":
        archive.source.unlink()
    elif fault == "identity":
        os.rename(archive.source, archive.source.with_suffix(".saved"))
        archive.source.write_bytes(b"synthetic video")
    elif fault == "result":
        (archive.layout.root / intent["sidecars"]["result_path"]).write_bytes(b"{}")
    elif fault == "sidecar":
        sidecar(dest).write_bytes(b"collision")
    elif fault == "unplanned":
        sidecar(archive.source).write_bytes(b"new")
    before = inventory(archive.layout.root)
    with pytest.raises(ArchiveReviewRequired):
        execute(archive, pending)
    assert inventory(archive.layout.root) == before


@pytest.mark.parametrize("destination", ["error/../clip", "error/C:clip", "done/clip", "error//clip",
                                         "error/clip.", "error/CON", "error\\clip"])
def test_invalid_path(archive, destination):
    with pytest.raises(ArchiveReviewRequired):
        plan(archive, destination=destination)


@pytest.mark.parametrize("fault", ["link", "reparse", "volume"])
def test_unsafe_source_stat_is_rejected(archive, monkeypatch, fault):
    real_lstat = Path.lstat

    def unsafe(path):
        info = real_lstat(path)
        if path == fileops._native(archive.source):
            return SimpleNamespace(
                st_mode=stat.S_IFLNK if fault == "link" else info.st_mode,
                st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT if fault == "reparse" else 0,
                st_dev=info.st_dev + (fault == "volume"),
            )
        return info

    with monkeypatch.context() as patch:
        patch.setattr(Path, "lstat", unsafe)
        with pytest.raises(ArchiveReviewRequired, match="Unsafe entry"):
            plan(archive)
    assert archive.source.is_file()


def test_platform_without_no_replace_fails_closed(archive, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(os, "name", "posix")
        with pytest.raises(ArchiveReviewRequired, match="no-replace"):
            plan(archive)
    assert archive.source.is_file()


def test_native_rename_never_overwrites_late_collision(archive):
    target = archive.layout.root / "error" / "existing"
    target.write_bytes(b"keep")
    with pytest.raises(FileExistsError):
        fileops._rename(archive.source, target)
    assert archive.source.read_bytes() == b"synthetic video"
    assert target.read_bytes() == b"keep"


def test_legacy_sidecar_plan_is_rejected_before_mutation(archive, pending):
    sidecar(archive.source).write_bytes(b"individual")
    intent = plan(archive)
    del intent["result"]["metadata_fingerprint"]
    persist(pending, intent)
    before = inventory(archive.layout.root)
    with pytest.raises(ArchiveReviewRequired, match="fingerprint"):
        execute(archive, pending)
    assert inventory(archive.layout.root) == before


def test_done_replays_after_repository_reopen(archive):
    db = archive.layout.config / "state.db"
    with Repository(db) as repository:
        content, occurrence = repository.register_occurrence(
            "synthetic", archive.digest, archive.relative, archive.info, {}
        )
        repository.begin_upload(content)
        repository.mark_unknown(content)
        repository.record_video(content, "synthetic-id")
        repository.advance_occurrence(occurrence, "PENDING", "VERIFYING")
        repository.advance_occurrence(occurrence, "VERIFYING", "PLAYLIST_PENDING")
        intent = plan(
            archive, error=False, result={"video_id": "synthetic-id", "privacy": "private"},
            archive_id=repository.get_content(content)["archive_id"],
        )
        repository.plan_move(occurrence, "PLAYLIST_PENDING", intent["destination"], intent)

    with Repository(db) as repository:
        state = execute_archive(archive.layout, repository, occurrence)
        assert state == "MOVE_PENDING"
        repository.finish_move(occurrence, state)
        assert repository.get_occurrence(occurrence)["state"] == "DONE"
    result = archive.layout.root / intent["sidecars"]["result_path"]
    assert result.name == "clip.MOV.youtube.json"
    assert json.loads(result.read_text(encoding="ascii")) == intent["result"]


def test_existing_result_scratch_name_is_preserved(archive, pending):
    intent = plan(archive)
    persist(pending, intent)
    target = archive.layout.root / intent["destination"]
    target.parent.mkdir(parents=True)
    scratch = target.parent / ".archive-result-existing.tmp"
    scratch.write_bytes(b"independent evidence")
    assert execute(archive, pending) == "ERROR_PENDING"
    assert scratch.read_bytes() == b"independent evidence"

