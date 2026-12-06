from datetime import UTC, datetime, timedelta, timezone
from uuid import UUID

import pytest

from nautube_archiver.auth import AuthPolicy, GateDecision
from nautube_archiver.resumable import (
    Operation, Outcome, ResponseDecision, ResumeAction, RetryPolicy, resume_action, upload_progress,
)
from nautube_archiver.youtube import (
    FakeYouTube, FaultPoint, PlaylistResult, PlaylistState, PlaylistStatus, RequestRejected,
    ResponseLost, UploadInterrupted,
)


CHANNEL = "synthetic-channel"
NOW = datetime(2026, 6, 1, 23, 55, tzinfo=UTC)
ARCHIVE = str(UUID(int=1))


@pytest.mark.parametrize(("expires", "channel", "privacy", "expected"), [
    (0, CHANNEL, "private", GateDecision.TOKEN_EXPIRED),
    (-1, CHANNEL, "private", GateDecision.TOKEN_EXPIRED),
    (1, CHANNEL.upper(), "private", GateDecision.CHANNEL_MISMATCH),
    (1, CHANNEL, "public", GateDecision.PRIVACY_MISMATCH),
    (1, CHANNEL, "unlisted", GateDecision.PRIVACY_MISMATCH),
    (1, CHANNEL, "private", GateDecision.ALLOWED),
])
def test_auth_facts(expires, channel, privacy, expected):
    assert AuthPolicy(CHANNEL).authorize(
        now=NOW, expires_at=NOW + timedelta(seconds=expires),
        observed_channel=channel, privacy=privacy,
    ) is expected


@pytest.mark.parametrize(("saved", "header", "outcome", "offset"), [
    (0, None, Outcome.CONTINUE, 0),
    (5, None, Outcome.UNKNOWN, None),
    (0, "bytes=0-0", Outcome.CONTINUE, 1),
    (3, "bytes=0-4", Outcome.CONTINUE, 5),
    (6, "bytes=0-4", Outcome.UNKNOWN, None),
    (0, "bytes=0-9", Outcome.UNKNOWN, None),
    (0, "bytes=1-5", Outcome.UNKNOWN, None),
    (0, "bytes=0-4,6-8", Outcome.UNKNOWN, None),
])
def test_session_308(saved, header, outcome, offset):
    assert upload_progress(status=308, total=10, saved_offset=saved, range_header=header) == (
        ResponseDecision(outcome, offset=offset)
    )


@pytest.mark.parametrize("status", [404, 410, 200])
def test_session_without_completion_proof_preserves_unknown(status):
    assert upload_progress(status=status, total=10, saved_offset=8).outcome is Outcome.UNKNOWN


def test_completion_yields_verification_not_another_upload():
    progress = upload_progress(status=201, total=10, saved_offset=8, video_id="known")
    assert progress == ResponseDecision(Outcome.VERIFY_VIDEO, offset=10, video_id="known")
    assert resume_action(has_session=False, video_id=progress.video_id, completion_uncertain=True) is (
        ResumeAction.VERIFY_VIDEO
    )


@pytest.mark.parametrize(("status", "operation", "header", "delay", "expected"), [
    (429, Operation.READ, "120", 120, Outcome.RETRY_WAIT),
    (503, Operation.READ, "Tue, 02 Jun 2026 00:00:00 GMT", 300, Outcome.RETRY_WAIT),
    (500, Operation.READ, "bad", 60, Outcome.RETRY_WAIT),
    (429, Operation.CHUNK, "0", 60, Outcome.QUERY_SESSION),
    (502, Operation.CHUNK, None, 60, Outcome.QUERY_SESSION),
    (503, Operation.MUTATION, "120", None, Outcome.UNKNOWN),
    (None, Operation.MUTATION, None, None, Outcome.UNKNOWN),
    (400, Operation.READ, None, None, Outcome.REJECTED),
])
def test_retry_decisions(status, operation, header, delay, expected):
    policy = RetryPolicy(quota_zone=UTC)
    result = policy.decide(now=NOW, operation=operation, attempt=1, status=status, retry_after=header)
    assert result.outcome is expected
    assert result.query_before_retry is (operation is Operation.CHUNK)
    assert result.retry_at == (None if delay is None else NOW + timedelta(seconds=delay))


def test_quota_calendar_and_channel_cooldown():
    policy = RetryPolicy(quota_zone=timezone(timedelta(hours=-7)))
    result = policy.decide(now=NOW, operation=Operation.CHUNK, status=403, reason="quotaExceeded")
    assert result == ResponseDecision(
        Outcome.QUOTA_WAIT, retry_at=datetime(2026, 6, 2, 7, tzinfo=UTC), query_before_retry=True
    )
    assert policy.decide(
        now=NOW, operation=Operation.MUTATION, status=403, reason="uploadLimitExceeded",
        retry_after="90000",
    ).retry_at == NOW + timedelta(hours=25)
    assert policy.decide(
        now=NOW, operation=Operation.MUTATION, status=429, commit_uncertain=True,
    ).outcome is Outcome.UNKNOWN


def create_session(fake):
    return fake.create_session(
        channel_id=CHANNEL, archive_id=ARCHIVE, privacy="private", made_for_kids=False, total_bytes=1,
    )


def test_restart_after_lost_upload_uses_reconciliation_then_verification():
    fake = FakeYouTube(CHANNEL)
    uri = create_session(fake)
    fake.inject_fault(FaultPoint.AFTER_FINAL)
    with pytest.raises(ResponseLost):
        fake.transfer_chunk(uri, channel_id=CHANNEL, offset=0, data=b"x")

    assert resume_action(has_session=True, video_id=None, completion_uncertain=True) is ResumeAction.RECONCILE
    video_id, = fake.reconcile(channel_id=CHANNEL, archive_id=ARCHIVE).video_ids
    assert resume_action(has_session=True, video_id=video_id, completion_uncertain=False) is (
        ResumeAction.VERIFY_VIDEO
    )
    assert fake.verify_video(video_id).privacy == "private"
    assert fake.calls == {"create_session": 1, "transfer_chunk": 1, "reconcile": 1, "verify_video": 1}


@pytest.mark.parametrize(("owner", "privacy"), [(CHANNEL, "public"), ("foreign", "private")])
def test_unsafe_playlist_is_neither_reused_nor_duplicated(owner, privacy):
    fake = FakeYouTube(CHANNEL, playlists=(PlaylistStatus("unsafe", "Dance", owner, privacy),))
    video = fake.transfer_chunk(create_session(fake), channel_id=CHANNEL, offset=0, data=b"x")
    assert fake.ensure_playlist(channel_id=CHANNEL, name="Dance", prior=PlaylistState.NEW).state is (
        PlaylistState.BLOCKED
    )
    assert fake.ensure_membership(
        channel_id=CHANNEL, playlist_id="unsafe", video_id=video.video_id, prior=PlaylistState.NEW
    ).state is PlaylistState.BLOCKED
    assert "create_playlist" not in fake.calls and "add_membership" not in fake.calls
    with pytest.raises(RequestRejected):
        fake.ensure_playlist(channel_id="foreign", name="Dance", prior=PlaylistState.NEW)


def test_playlist_uses_exact_unique_match():
    fake = FakeYouTube(CHANNEL)
    first = fake.ensure_playlist(channel_id=CHANNEL, name="Dance", prior=PlaylistState.NEW)
    assert first.state is PlaylistState.READY
    assert fake.ensure_playlist(channel_id=CHANNEL, name="Dance", prior=PlaylistState.NEW) == first
    assert fake.calls == {"lookup_playlist": 2, "create_playlist": 1}
    assert fake.playlist_count == 1


def test_duplicate_names_block_creation_and_selection():
    fake = FakeYouTube(CHANNEL, playlists=tuple(
        PlaylistStatus(identifier, "Dance", CHANNEL, "private") for identifier in ("one", "two")
    ))
    assert fake.ensure_playlist(channel_id=CHANNEL, name="Dance", prior=PlaylistState.NEW) == (
        PlaylistResult(PlaylistState.BLOCKED)
    )
    assert fake.calls == {"lookup_playlist": 1}


@pytest.mark.parametrize(("fault", "end"), [
    (FaultPoint.BEFORE_PLAYLIST_CREATE, PlaylistState.UNKNOWN),
    (FaultPoint.AFTER_PLAYLIST_CREATE, PlaylistState.READY),
])
def test_create_lost_response_restarts_without_another_mutation(fault, end):
    fake = FakeYouTube(CHANNEL)
    fake.inject_fault(fault)
    first = fake.ensure_playlist(channel_id=CHANNEL, name="Dance", prior=PlaylistState.NEW)
    assert first == PlaylistResult(PlaylistState.UNKNOWN)
    assert fake.ensure_playlist(channel_id=CHANNEL, name="Dance", prior=first.state).state is end
    assert fake.calls == {"lookup_playlist": 2, "create_playlist": 1}
    assert fake.playlist_count == (end is PlaylistState.READY)


@pytest.mark.parametrize(("fault", "first_state", "end"), [
    (FaultPoint.BEFORE_PLAYLIST_ADD, PlaylistState.UNKNOWN, PlaylistState.UNKNOWN),
    (FaultPoint.AFTER_PLAYLIST_ADD, PlaylistState.UNKNOWN, PlaylistState.READY),
    (None, PlaylistState.READY, PlaylistState.READY),
])
def test_membership_lost_response_recovers_without_duplicate_add(fault, first_state, end):
    fake = FakeYouTube(CHANNEL, playlists=(PlaylistStatus("playlist", "Dance", CHANNEL, "private"),))
    video = fake.transfer_chunk(create_session(fake), channel_id=CHANNEL, offset=0, data=b"x")
    if fault is not None:
        fake.inject_fault(fault)
    keys = dict(channel_id=CHANNEL, playlist_id="playlist", video_id=video.video_id)
    first = fake.ensure_membership(**keys, prior=PlaylistState.NEW)
    assert first.state is first_state
    assert fake.ensure_membership(**keys, prior=first.state).state is end
    if end is PlaylistState.READY:
        assert fake.ensure_membership(**keys, prior=PlaylistState.NEW).state is end
    assert fake.calls["add_membership"] == 1


def test_membership_blocks_nonprivate_video():
    fake = FakeYouTube(
        CHANNEL, observed_privacy="public",
        playlists=(PlaylistStatus("playlist", "Dance", CHANNEL, "private"),),
    )
    video = fake.transfer_chunk(create_session(fake), channel_id=CHANNEL, offset=0, data=b"x")
    result = fake.ensure_membership(
        channel_id=CHANNEL, playlist_id="playlist", video_id=video.video_id, prior=PlaylistState.NEW
    )
    assert result.state is PlaylistState.BLOCKED
    assert "add_membership" not in fake.calls


def test_known_playlist_checkpoint_rejects_a_different_id_with_the_same_name():
    fake = FakeYouTube(
        CHANNEL, playlists=(PlaylistStatus("replacement", "Dance", CHANNEL, "private"),)
    )
    result = fake.ensure_playlist(
        channel_id=CHANNEL, name="Dance", prior=PlaylistState.READY, known_id="original"
    )
    assert result.state is PlaylistState.BLOCKED
    assert fake.calls == {"lookup_playlist": 1}


def test_resumable_checkpoint_queries_before_sending_remaining_bytes():
    fake = FakeYouTube(CHANNEL)
    uri = fake.create_session(
        channel_id=CHANNEL, archive_id=ARCHIVE, privacy="private",
        made_for_kids=False, total_bytes=4,
    )
    fake.inject_fault(FaultPoint.AFTER_CHUNK)
    with pytest.raises(UploadInterrupted):
        fake.transfer_chunk(uri, channel_id=CHANNEL, offset=0, data=b"ab")
    assert resume_action(has_session=True, video_id=None, completion_uncertain=False) is (
        ResumeAction.QUERY_SESSION
    )
    observed = fake.query_session(uri)
    decision = upload_progress(
        status=308, total=4, saved_offset=0, range_header=f"bytes=0-{observed.accepted_offset - 1}"
    )
    assert decision == ResponseDecision(Outcome.CONTINUE, offset=2)
    final = fake.transfer_chunk(uri, channel_id=CHANNEL, offset=decision.offset, data=b"cd")
    assert final.video_id is not None
    assert fake.calls == {"create_session": 1, "transfer_chunk": 2, "query_session": 1}
