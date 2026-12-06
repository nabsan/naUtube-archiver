"""Exercise recovery boundaries with a shared fake and fresh callers."""

from dataclasses import dataclass

import pytest

from nautube_archiver.youtube import (
    FakeYouTube,
    FaultPoint,
    ProcessingState,
    Reconciliation,
    RequestRejected,
    ResourceUnavailable,
    ResponseLost,
    UploadInterrupted,
    UploadProgress,
    VideoStatus,
)


CHANNEL = "fake-archive-channel"
ARCHIVE_ID = "9f880fd9-c69d-4c60-b6f9-204a806772da"
OTHER_ARCHIVE_ID = "25d04350-330f-4f6c-abf7-557cd357915a"
MEDIA = b"abcd"


def create_session(fake, **overrides):
    request = {
        "channel_id": CHANNEL,
        "archive_id": ARCHIVE_ID,
        "privacy": "private",
        "made_for_kids": False,
        "total_bytes": len(MEDIA),
    }
    return fake.create_session(**(request | overrides))


@dataclass
class RestartedWorkflow:
    """Minimal test caller supplied with persisted references on reconstruction."""

    fake: FakeYouTube

    def resume(self, saved_uri: str) -> UploadProgress:
        progress = self.fake.query_session(saved_uri)
        if progress.video_id is not None:
            return progress
        return self.fake.transfer_chunk(
            saved_uri,
            channel_id=CHANNEL,
            offset=progress.accepted_offset,
            data=MEDIA[progress.accepted_offset:],
        )

    def reverify(self, saved_video_id: str) -> VideoStatus:
        return self.fake.verify_video(saved_video_id)


@pytest.mark.parametrize(
    "overrides",
    [
        {"privacy": "public"},
        {"privacy": "unlisted"},
        {"channel_id": CHANNEL.upper()},
        {"channel_id": CHANNEL + " "},
        {"made_for_kids": None},
        {"made_for_kids": 1},
        {"archive_id": "invalid"},
        {"total_bytes": 0},
    ],
)
def test_reject_invalid_create_before_remote_write(overrides):
    fake = FakeYouTube(CHANNEL)
    with pytest.raises(RequestRejected):
        create_session(fake, **overrides)
    assert fake.session_count == fake.video_count == 0
    assert fake.calls == {"create_session": 1}


@pytest.mark.parametrize(
    ("point", "error", "sessions"),
    [
        (FaultPoint.BEFORE_CREATE, RequestRejected, 0),
        (FaultPoint.AFTER_CREATE, ResponseLost, 1),
    ],
)
def test_create_fault_boundaries(point, error, sessions):
    fake = FakeYouTube(CHANNEL)
    fake.inject_fault(point)
    with pytest.raises(error):
        create_session(fake)
    assert fake.session_count == sessions
    assert fake.video_count == 0
    assert fake.calls == {"create_session": 1}
    assert create_session(fake) == f"fake://session/{sessions + 1}"


@pytest.mark.parametrize(
    ("point", "accepted_offset"),
    [(FaultPoint.BEFORE_CHUNK, 0), (FaultPoint.AFTER_CHUNK, 2), (FaultPoint.BEFORE_FINAL, 0)],
)
def test_resume_at_remote_offset_on_reconstruction(point, accepted_offset):
    fake = FakeYouTube(CHANNEL)
    saved_uri = create_session(fake)
    first_caller = RestartedWorkflow(fake)
    fake.inject_fault(point)
    data = MEDIA if point == FaultPoint.BEFORE_FINAL else MEDIA[:2]
    with pytest.raises(UploadInterrupted):
        first_caller.fake.transfer_chunk(saved_uri, channel_id=CHANNEL, offset=0, data=data)
    assert fake.query_session(saved_uri) == UploadProgress(accepted_offset)
    assert fake.video_count == 0

    recovered = RestartedWorkflow(fake).resume(saved_uri)
    assert recovered == UploadProgress(len(MEDIA), "fake-video-1")
    verified = RestartedWorkflow(fake).reverify(recovered.video_id)
    assert verified == VideoStatus("fake-video-1", CHANNEL, "private", ProcessingState.SUCCEEDED)
    assert fake.session_count == fake.video_count == 1
    assert fake.calls == {
        "create_session": 1, "transfer_chunk": 2, "query_session": 2, "verify_video": 1,
    }


def test_chunk_validation_precedes_mutation_and_completed_session_cannot_resend():
    fake = FakeYouTube(CHANNEL)
    uri = create_session(fake, made_for_kids=True)
    for channel_id, offset, data in [
        (CHANNEL.upper(), 0, MEDIA),
        (CHANNEL, 1, MEDIA),
        (CHANNEL, False, MEDIA),
        (CHANNEL, 0, b""),
        (CHANNEL, 0, MEDIA + b"x"),
    ]:
        with pytest.raises(RequestRejected):
            fake.transfer_chunk(uri, channel_id=channel_id, offset=offset, data=data)
    assert fake.query_session(uri) == UploadProgress(0)
    assert fake.video_count == 0
    assert fake.transfer_chunk(uri, channel_id=CHANNEL, offset=0, data=MEDIA[:2]) == UploadProgress(2)
    with pytest.raises(RequestRejected):
        fake.transfer_chunk(uri, channel_id=CHANNEL, offset=0, data=MEDIA[:2])
    completed = fake.transfer_chunk(uri, channel_id=CHANNEL, offset=2, data=MEDIA[2:])
    with pytest.raises(RequestRejected):
        fake.transfer_chunk(uri, channel_id=CHANNEL, offset=0, data=MEDIA)
    assert RestartedWorkflow(fake).resume(uri) == completed
    assert fake.session_count == fake.video_count == 1
    assert fake.calls == {"create_session": 1, "transfer_chunk": 9, "query_session": 2}


@pytest.mark.parametrize("visible", [True, False])
def test_lost_final_response_with_visible_or_hidden_remote_video(visible):
    fake = FakeYouTube(CHANNEL, markers_visible=visible)
    uri = create_session(fake)
    fake.inject_fault(FaultPoint.AFTER_FINAL)
    with pytest.raises(ResponseLost):
        fake.transfer_chunk(uri, channel_id=CHANNEL, offset=0, data=MEDIA)
    assert fake.video_count == 1

    matches = fake.reconcile(channel_id=CHANNEL, archive_id=ARCHIVE_ID)
    assert matches == Reconciliation(("fake-video-1",) if visible else ())
    if matches.video_ids:
        status = RestartedWorkflow(fake).reverify(matches.video_ids[0])
        assert status == VideoStatus("fake-video-1", CHANNEL, "private", ProcessingState.SUCCEEDED)

    assert fake.session_count == fake.video_count == 1
    assert fake.calls == (
        {"create_session": 1, "transfer_chunk": 1, "reconcile": 1}
        | ({"verify_video": 1} if visible else {})
    )


def test_duplicate_marker_is_reported_without_choosing_a_match():
    fake = FakeYouTube(CHANNEL)
    for archive_id in (ARCHIVE_ID, OTHER_ARCHIVE_ID, ARCHIVE_ID):
        uri = create_session(fake, archive_id=archive_id)
        fake.transfer_chunk(uri, channel_id=CHANNEL, offset=0, data=MEDIA)

    assert fake.reconcile(channel_id=CHANNEL, archive_id=ARCHIVE_ID.upper()) == Reconciliation(
        ("fake-video-1", "fake-video-3")
    )
    assert fake.session_count == fake.video_count == 3
    assert fake.calls == {"create_session": 3, "transfer_chunk": 3, "reconcile": 1}


@pytest.mark.parametrize(
    ("channel", "privacy", "processing"),
    [
        (CHANNEL.upper(), "private", ProcessingState.SUCCEEDED),
        (CHANNEL, "public", ProcessingState.SUCCEEDED),
        (CHANNEL, "private", ProcessingState.PENDING),
        (CHANNEL, "private", ProcessingState.FAILED),
    ],
)
def test_verification_surfaces_observed_state(channel, privacy, processing):
    fake = FakeYouTube(
        CHANNEL, observed_channel_id=channel, observed_privacy=privacy, processing=processing
    )
    uri = create_session(fake)
    progress = fake.transfer_chunk(uri, channel_id=CHANNEL, offset=0, data=MEDIA)
    status = RestartedWorkflow(fake).reverify(progress.video_id)
    assert status == VideoStatus("fake-video-1", channel, privacy, processing)
    if channel != CHANNEL:
        assert fake.reconcile(channel_id=CHANNEL, archive_id=ARCHIVE_ID) == Reconciliation(())
    assert fake.session_count == fake.video_count == 1
    assert fake.calls == (
        {"create_session": 1, "transfer_chunk": 1, "verify_video": 1}
        | ({"reconcile": 1} if channel != CHANNEL else {})
    )


def test_missing_resources_and_invalid_reconciliation_return_explicit_errors():
    fake = FakeYouTube(CHANNEL)
    with pytest.raises(ResourceUnavailable):
        fake.query_session("fake://session/123")
    with pytest.raises(ResourceUnavailable):
        fake.transfer_chunk("fake://session/123", channel_id=CHANNEL, offset=0, data=MEDIA)
    with pytest.raises(ResourceUnavailable):
        fake.verify_video("fake-video-123")
    with pytest.raises(RequestRejected):
        fake.reconcile(channel_id=CHANNEL + " ", archive_id=ARCHIVE_ID)
    with pytest.raises(RequestRejected):
        fake.reconcile(channel_id=CHANNEL, archive_id="invalid")
    assert fake.session_count == fake.video_count == 0
    assert fake.calls == {"query_session": 1, "transfer_chunk": 1, "verify_video": 1, "reconcile": 2}
