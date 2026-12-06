"""Synthetic single-video workflow and restart fault matrix."""

import json

import pytest

from nautube_archiver.config import Layout
from nautube_archiver.repository import Repository, RepositoryError
from nautube_archiver.workflow import OfflineWorkflow, Outcome
from nautube_archiver.youtube import FakeYouTube, FaultPoint, ProcessingState


CHANNEL = "synthetic-channel"
RELATIVE = "nested/clip.mov"
MEDIA = b"synthetic media"


@pytest.fixture
def layout(tmp_path):
    layout = Layout(tmp_path, tmp_path / "income")
    for directory in layout.directories():
        directory.mkdir(exist_ok=True)
    source = layout.income / RELATIVE
    source.parent.mkdir()
    source.write_bytes(MEDIA)
    return layout


def workflow(layout, fake, *, channel_id=CHANNEL):
    return OfflineWorkflow(layout, fake, channel_id=channel_id, made_for_kids=False, chunk_size=5)


def snapshots(layout, occurrence_id):
    with Repository(layout.config / "state.db") as repo:
        occurrence = repo.get_occurrence(occurrence_id)
        return occurrence, repo.get_content(occurrence["content_id"])


def inventory(layout):
    return {
        path.relative_to(layout.root).as_posix()
        for area in ("income", "done", "error")
        for path in (layout.root / area).rglob("*")
        if path.is_file()
    }


def test_private_video_and_individual_metadata_archive(layout):
    fake = FakeYouTube(CHANNEL)
    copied = layout.income / (RELATIVE + ".metadata.yaml")
    copied.write_text("individual", encoding="ascii")
    shared = copied.parent / "metadata.yaml"
    shared.write_text("shared", encoding="ascii")

    first = workflow(layout, fake)
    occurrence_id = first.prepare(RELATIVE)
    assert first.run(occurrence_id) == Outcome.DONE
    assert workflow(layout, fake).run(occurrence_id) == Outcome.DONE
    occurrence, content = snapshots(layout, occurrence_id)
    assert (occurrence["state"], content["state"], content["uploaded_bytes"]) == (
        "DONE", "UPLOADED", len(MEDIA),
    )
    destination = layout.root / "done" / RELATIVE
    assert destination.read_bytes() == MEDIA
    assert destination.with_suffix(".mov.metadata.yaml").read_text(encoding="ascii") == "individual"
    assert shared.read_text(encoding="ascii") == "shared"
    result = json.loads(destination.with_suffix(".mov.youtube.json").read_text(encoding="ascii"))
    assert result["sha256"] == content["sha256"]
    assert result["archive_id"] == content["archive_id"]
    assert (result["video_id"], result["channel_id"], result["privacy"]) == (
        content["video_id"], CHANNEL, "private",
    )
    assert inventory(layout) == {
        f"done/{RELATIVE}", f"done/{RELATIVE}.metadata.yaml", f"done/{RELATIVE}.youtube.json",
        "income/nested/metadata.yaml",
    }
    assert fake.calls == {
        "create_session": 1, "query_session": 1, "transfer_chunk": 3, "verify_video": 1,
    }


@pytest.mark.parametrize(
    ("point", "transfers"),
    [(FaultPoint.BEFORE_CHUNK, 4), (FaultPoint.AFTER_CHUNK, 3), (FaultPoint.BEFORE_FINAL, 4)],
)
def test_restart_resumes_durable_session_at_remote_offset(layout, point, transfers):
    fake = FakeYouTube(CHANNEL)
    first = workflow(layout, fake)
    occurrence_id = first.prepare(RELATIVE)
    fake.inject_fault(point)
    assert first.run(occurrence_id) == Outcome.INTERRUPTED
    _, content = snapshots(layout, occurrence_id)
    assert content["has_session"]
    assert content["uploaded_bytes"] == (10 if point == FaultPoint.BEFORE_FINAL else 0)
    assert inventory(layout) == {f"income/{RELATIVE}"}
    assert workflow(layout, fake).run(occurrence_id) == Outcome.DONE
    assert fake.session_count == fake.video_count == 1
    assert fake.calls == {
        "create_session": 1, "query_session": 2, "transfer_chunk": transfers, "verify_video": 1,
    }


def test_uri_not_persisted_stops_automatic_create_on_restart(layout, monkeypatch):
    fake = FakeYouTube(CHANNEL)
    first = workflow(layout, fake)
    occurrence_id = first.prepare(RELATIVE)

    def fail_save(*args):
        raise RepositoryError("synthetic session commit interruption")

    with monkeypatch.context() as patch:
        patch.setattr(Repository, "save_session", fail_save)
        with pytest.raises(RepositoryError):
            first.run(occurrence_id)

    assert snapshots(layout, occurrence_id)[1]["state"] == "UPLOADING"
    assert workflow(layout, fake).run(occurrence_id) == Outcome.UNKNOWN
    assert workflow(layout, fake).reconcile(occurrence_id) == Outcome.UNKNOWN
    assert snapshots(layout, occurrence_id)[1]["state"] == "UNKNOWN"
    assert inventory(layout) == {f"income/{RELATIVE}"}
    assert fake.calls == {"create_session": 1, "reconcile": 1}


@pytest.mark.parametrize("visibility", ["single", "hidden", "duplicate"])
def test_final_response_loss_requires_explicit_reconciliation(layout, visibility):
    fake = FakeYouTube(CHANNEL, markers_visible=visibility != "hidden")
    first = workflow(layout, fake)
    occurrence_id = first.prepare(RELATIVE)
    fake.inject_fault(FaultPoint.AFTER_FINAL)
    assert first.run(occurrence_id) == Outcome.UNKNOWN
    _, content = snapshots(layout, occurrence_id)
    assert content["state"] == "UNKNOWN" and content["video_id"] is None
    if visibility == "duplicate":
        uri = fake.create_session(
            channel_id=CHANNEL, archive_id=content["archive_id"], privacy="private",
            made_for_kids=False, total_bytes=len(MEDIA),
        )
        fake.transfer_chunk(uri, channel_id=CHANNEL, offset=0, data=MEDIA)

    restarted = workflow(layout, fake)
    calls = fake.calls
    assert restarted.run(occurrence_id) == Outcome.UNKNOWN
    assert fake.calls == calls
    if visibility == "single":
        assert restarted.reconcile(occurrence_id) == Outcome.DONE
        assert fake.calls == calls | {"reconcile": 1, "verify_video": 1}
        assert snapshots(layout, occurrence_id)[1]["video_id"] == "fake-video-1"
    else:
        assert restarted.reconcile(occurrence_id) == Outcome.UNKNOWN
        assert snapshots(layout, occurrence_id)[1]["state"] == "UNKNOWN"
        assert inventory(layout) == {f"income/{RELATIVE}"}
        assert fake.calls == calls | {"reconcile": 1}


def test_changed_source_blocks_recovery_and_new_registration(layout):
    fake = FakeYouTube(CHANNEL)
    first = workflow(layout, fake)
    occurrence_id = first.prepare(RELATIVE)
    fake.inject_fault(FaultPoint.AFTER_CHUNK)
    assert first.run(occurrence_id) == Outcome.INTERRUPTED
    (layout.income / RELATIVE).write_bytes(b"changed")
    calls = fake.calls

    restarted = workflow(layout, fake)
    assert restarted.run(occurrence_id) == Outcome.SOURCE_CHANGED
    with pytest.raises(RepositoryError, match="Resolve the pending"):
        restarted.prepare(RELATIVE)
    assert fake.calls == calls
    assert fake.session_count == 1 and fake.video_count == 0
    assert inventory(layout) == {f"income/{RELATIVE}"}


@pytest.mark.parametrize(
    ("observed_channel", "privacy", "processing", "outcome"),
    [
        ("other-channel", "private", ProcessingState.SUCCEEDED, Outcome.VERIFICATION_BLOCKED),
        (CHANNEL, "unlisted", ProcessingState.SUCCEEDED, Outcome.VERIFICATION_BLOCKED),
        (CHANNEL, "private", ProcessingState.PENDING, Outcome.PROCESSING_PENDING),
        (CHANNEL, "private", ProcessingState.FAILED, Outcome.ERROR),
    ],
)
def test_verification_gates_never_resend(layout, observed_channel, privacy, processing, outcome):
    fake = FakeYouTube(
        CHANNEL, observed_channel_id=observed_channel, observed_privacy=privacy, processing=processing
    )
    first = workflow(layout, fake)
    occurrence_id = first.prepare(RELATIVE)
    assert first.run(occurrence_id) == outcome
    assert workflow(layout, fake).run(occurrence_id) == outcome
    occurrence, content = snapshots(layout, occurrence_id)
    assert content["video_id"] == "fake-video-1"
    if outcome == Outcome.ERROR:
        assert occurrence["state"] == "ERROR"
        assert inventory(layout) == {f"error/{RELATIVE}", f"error/{RELATIVE}.error.json"}
        result = layout.root / "error" / (RELATIVE + ".error.json")
        assert json.loads(result.read_text(encoding="ascii"))["error_code"] == "PROCESSING_FAILED"
    else:
        assert occurrence["state"] == "VERIFYING"
        assert inventory(layout) == {f"income/{RELATIVE}"}
    assert fake.calls == {
        "create_session": 1, "query_session": 1, "transfer_chunk": 3,
        "verify_video": 1 if outcome == Outcome.ERROR else 2,
    }


@pytest.mark.parametrize("boundary", ["video_commit", "move_commit"])
def test_restart_after_remote_success_or_completed_move(layout, monkeypatch, boundary):
    fake = FakeYouTube(CHANNEL)
    first = workflow(layout, fake)
    occurrence_id = first.prepare(RELATIVE)

    def fail_commit(*args):
        raise RepositoryError("synthetic commit interruption")

    method = "record_video" if boundary == "video_commit" else "finish_move"
    with monkeypatch.context() as patch:
        patch.setattr(Repository, method, fail_commit)
        with pytest.raises(RepositoryError):
            first.run(occurrence_id)

    occurrence, content = snapshots(layout, occurrence_id)
    if boundary == "video_commit":
        assert content["has_session"] and content["video_id"] is None
        assert inventory(layout) == {f"income/{RELATIVE}"}
    else:
        assert occurrence["state"] == "MOVE_PENDING"
        assert content["video_id"] == "fake-video-1"
        assert inventory(layout) == {f"done/{RELATIVE}", f"done/{RELATIVE}.youtube.json"}

    assert workflow(layout, fake).run(occurrence_id) == Outcome.DONE
    assert fake.calls == {
        "create_session": 1, "transfer_chunk": 3,
        "query_session": 2 if boundary == "video_commit" else 1,
        "verify_video": 1 if boundary == "video_commit" else 2,
    }


def test_reconstructed_caller_cannot_switch_channel(layout):
    fake = FakeYouTube(CHANNEL)
    occurrence_id = workflow(layout, fake).prepare(RELATIVE)
    assert workflow(layout, fake, channel_id=CHANNEL.upper()).run(occurrence_id) == (
        Outcome.VERIFICATION_BLOCKED
    )
    assert fake.calls == {}
    assert inventory(layout) == {f"income/{RELATIVE}"}
