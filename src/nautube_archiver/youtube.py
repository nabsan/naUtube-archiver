"""Deterministic offline test double. Keep one instance across workflow restarts.

Session URIs and video IDs are synthetic. This model makes no claims about
real YouTube behavior or exactly-once delivery. The workflow owns the rule
that an ambiguous upload or a known video ID prevents automatic resend.
"""

from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from urllib.parse import urlsplit
from uuid import UUID

from .auth import AuthPolicy, GateDecision, OAuthUnavailable
from .resumable import Outcome, ResponseDecision, classify_transfer, retry_after_deadline


class FakeYouTubeError(Exception):
    """Base class for fake service errors."""


class RequestRejected(FakeYouTubeError):
    """Request was invalid and made no remote changes."""


class ResourceUnavailable(FakeYouTubeError):
    """Session or video could not be read. Its absence proves no upload outcome."""


class UploadInterrupted(FakeYouTubeError):
    """Transfer stopped. Query the existing session before sending more bytes."""


class ResponseLost(FakeYouTubeError):
    """A mutation may have committed. A lost final response requires reconciliation."""


class FaultPoint(StrEnum):
    """One-shot faults at the boundaries of fake remote mutations."""

    BEFORE_CREATE = "before_create"
    AFTER_CREATE = "after_create"
    BEFORE_CHUNK = "before_chunk"
    AFTER_CHUNK = "after_chunk"
    BEFORE_FINAL = "before_final"
    AFTER_FINAL = "after_final"
    BEFORE_PLAYLIST_CREATE = "before_playlist_create"
    AFTER_PLAYLIST_CREATE = "after_playlist_create"
    BEFORE_PLAYLIST_ADD = "before_playlist_add"
    AFTER_PLAYLIST_ADD = "after_playlist_add"


class ProcessingState(StrEnum):
    PENDING = "pending"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


@dataclass(frozen=True)
class UploadProgress:
    """Authoritative byte count and the video ID if the session completed."""

    accepted_offset: int
    video_id: str | None = None


@dataclass(frozen=True)
class VideoStatus:
    """Observed fields for the workflow to check before archival."""

    video_id: str
    channel_id: str
    privacy: str
    processing: ProcessingState


@dataclass(frozen=True)
class Reconciliation:
    """Visible IDs in creation order. Zero or multiple IDs leave UNKNOWN unresolved.

    A single ID is a candidate that still requires video verification.
    """

    video_ids: tuple[str, ...]


class PlaylistState(StrEnum):
    NEW = "new"
    READY = "ready"
    UNKNOWN = "unknown"
    BLOCKED = "blocked"


@dataclass(frozen=True)
class PlaylistStatus:
    playlist_id: str
    name: str
    owner_channel: str
    privacy: str


@dataclass(frozen=True)
class PlaylistResult:
    """Persist state with the operation's channel/name or playlist/video keys."""

    state: PlaylistState
    playlist_id: str | None = None


@dataclass
class _Session:
    archive_id: str
    total_bytes: int
    made_for_kids: bool
    progress: UploadProgress = UploadProgress(0)


def _archive_marker(archive_id: str) -> str:
    try:
        return str(UUID(archive_id))
    except (ValueError, AttributeError, TypeError) as error:
        raise RequestRejected("archive_id must be a UUID string") from error


class FakeYouTube:
    """In-memory uploads for one exact channel.

    Fixture options control observed final video fields and marker visibility.
    Every operation increments its attempt count, including rejected requests.
    Session and video counts reflect committed creations only.
    """

    def __init__(
        self,
        channel_id: str,
        *,
        observed_channel_id: str | None = None,
        observed_privacy: str = "private",
        processing: ProcessingState = ProcessingState.SUCCEEDED,
        markers_visible: bool = True,
        playlists: tuple[PlaylistStatus, ...] = (),
    ) -> None:
        if not channel_id.strip():
            raise ValueError("channel_id is required")
        self._channel_id = channel_id
        self._policy = AuthPolicy(channel_id)
        self._playlists = {playlist.playlist_id: playlist for playlist in playlists}
        if len(self._playlists) != len(playlists):
            raise ValueError("Playlist fixture IDs must be unique")
        self._next_playlist_id = 1
        self._memberships: set[tuple[str, str]] = set()
        self._observed_channel_id = (
            channel_id if observed_channel_id is None else observed_channel_id
        )
        self._observed_privacy = observed_privacy
        self._processing = processing
        self._markers_visible = markers_visible
        self._sessions: dict[str, _Session] = {}
        self._videos: dict[str, tuple[str, VideoStatus]] = {}
        self._calls: Counter[str] = Counter()
        self._faults: Counter[FaultPoint] = Counter()

    @property
    def calls(self) -> dict[str, int]:
        """Snapshot of attempted service calls keyed by method name."""
        return dict(self._calls)

    @property
    def session_count(self) -> int:
        return len(self._sessions)

    @property
    def video_count(self) -> int:
        return len(self._videos)

    def inject_fault(self, point: FaultPoint) -> None:
        """Fail the next valid operation reaching point. Repeated calls queue faults."""
        self._faults[point] += 1

    def _raise_fault(self, point: FaultPoint, error: type[FakeYouTubeError]) -> None:
        if self._faults[point]:
            self._faults[point] -= 1
            raise error("Injected fake service failure")

    def _require_channel(self, channel_id: str) -> None:
        if channel_id != self._channel_id:
            raise RequestRejected("channel_id must match the configured channel")

    def _session(self, session_uri: str) -> _Session:
        try:
            return self._sessions[session_uri]
        except KeyError:
            raise ResourceUnavailable("Session is unavailable") from None

    def create_session(
        self,
        *,
        channel_id: str,
        archive_id: str,
        privacy: str,
        made_for_kids: bool,
        total_bytes: int,
    ) -> str:
        """Create an empty session and return its URI for persistence before transfer.

        Invalid requests raise RequestRejected. ResponseLost leaves the session URI
        unknown to the caller. Session creation alone never accepts media.
        Multiple sessions can have the same marker.
        """
        self._calls["create_session"] += 1
        self._require_channel(channel_id)
        if privacy != "private":
            raise RequestRejected("Explicit private privacy is required")
        if type(made_for_kids) is not bool:
            raise RequestRejected("Explicit made_for_kids is required")
        if type(total_bytes) is not int or total_bytes <= 0:
            raise RequestRejected("total_bytes must be a positive integer")
        marker = _archive_marker(archive_id)

        self._raise_fault(FaultPoint.BEFORE_CREATE, RequestRejected)
        uri = f"fake://session/{self.session_count + 1}"
        self._sessions[uri] = _Session(marker, total_bytes, made_for_kids)
        self._raise_fault(FaultPoint.AFTER_CREATE, ResponseLost)
        return uri

    def query_session(self, session_uri: str) -> UploadProgress:
        """Return the current offset and any completed video ID for a saved URI.

        Unknown URIs raise ResourceUnavailable. Successful reads leave state intact.
        """
        self._calls["query_session"] += 1
        return self._session(session_uri).progress

    def transfer_chunk(
        self, session_uri: str, *, channel_id: str, offset: int, data: bytes
    ) -> UploadProgress:
        """Accept a whole chunk at the current offset for the exact channel.

        RequestRejected covers invalid chunks, offsets, completed sessions and
        channel mismatch. ResourceUnavailable covers unknown sessions.
        UploadInterrupted can occur before or after byte acceptance. The final
        chunk commits the offset and video together. ResponseLost on that chunk
        means the caller must treat completion as uncertain.
        """
        self._calls["transfer_chunk"] += 1
        self._require_channel(channel_id)
        session = self._session(session_uri)
        if session.progress.video_id is not None:
            raise RequestRejected("Session already completed")
        if type(offset) is not int or offset != session.progress.accepted_offset:
            raise RequestRejected("Chunk offset must match the accepted offset")
        if not isinstance(data, bytes) or not data:
            raise RequestRejected("Chunk must contain bytes")
        next_offset = offset + len(data)
        if next_offset > session.total_bytes:
            raise RequestRejected("Chunk exceeds declared upload size")

        if next_offset == session.total_bytes:
            self._raise_fault(FaultPoint.BEFORE_FINAL, UploadInterrupted)
            video_id = f"fake-video-{self.video_count + 1}"
            video = VideoStatus(
                video_id, self._observed_channel_id, self._observed_privacy, self._processing
            )
            self._videos[video_id] = (session.archive_id, video)
            session.progress = UploadProgress(next_offset, video_id)
            self._raise_fault(FaultPoint.AFTER_FINAL, ResponseLost)
        else:
            self._raise_fault(FaultPoint.BEFORE_CHUNK, UploadInterrupted)
            session.progress = UploadProgress(next_offset)
            self._raise_fault(FaultPoint.AFTER_CHUNK, UploadInterrupted)
        return session.progress

    def verify_video(self, video_id: str) -> VideoStatus:
        """Read observed channel, privacy and processing, including unsafe values.

        An unknown ID raises ResourceUnavailable. The caller must check the
        returned fields against its archival requirements.
        """
        self._calls["verify_video"] += 1
        try:
            return self._videos[video_id][1]
        except KeyError:
            raise ResourceUnavailable("Video is unavailable") from None

    def reconcile(self, *, channel_id: str, archive_id: str) -> Reconciliation:
        """Find visible archive UUID matches for the exact configured channel.

        Invalid channel or UUID raises RequestRejected. An empty result provides
        no evidence that a prior upload did not occur and never authorizes resend.
        """
        self._calls["reconcile"] += 1
        self._require_channel(channel_id)
        marker = _archive_marker(archive_id)
        if not self._markers_visible:
            return Reconciliation(())
        return Reconciliation(tuple(
            video.video_id
            for stored_marker, video in self._videos.values()
            if stored_marker == marker and video.channel_id == channel_id
        ))

    @property
    def playlist_count(self) -> int:
        return len(self._playlists)

    def _private_playlist(self, playlist_id: str) -> bool:
        playlist = self._playlists.get(playlist_id)
        return playlist is not None and (
            self._policy.check_resource(playlist.owner_channel, playlist.privacy)
            is GateDecision.ALLOWED
        )

    def ensure_playlist(
        self, *, channel_id: str, name: str, prior: PlaylistState, known_id: str | None = None
    ) -> PlaylistResult:
        """Resolve a unique safe match. Only a fresh, missing name permits creation.

        Persist UNKNOWN before acting on a fresh NEW intent. After interruption,
        pass the persisted state. Absence never clears that uncertainty. A
        READY checkpoint pins its known ID for subsequent verification.
        """
        self._require_channel(channel_id)
        if not isinstance(prior, PlaylistState) or not name.strip():
            raise RequestRejected("Expected a playlist name and prior state")
        self._calls["lookup_playlist"] += 1
        matches = [playlist for playlist in self._playlists.values() if playlist.name == name]
        if len(matches) == 1 and self._private_playlist(matches[0].playlist_id):
            match_id = matches[0].playlist_id
            if match_id == known_id or (known_id is None and prior is not PlaylistState.READY):
                return PlaylistResult(PlaylistState.READY, match_id)
        if prior is PlaylistState.UNKNOWN:
            return PlaylistResult(PlaylistState.UNKNOWN, known_id)
        if matches or known_id is not None or prior is not PlaylistState.NEW:
            return PlaylistResult(PlaylistState.BLOCKED, known_id)
        try:
            self._calls["create_playlist"] += 1
            self._raise_fault(FaultPoint.BEFORE_PLAYLIST_CREATE, ResponseLost)
            playlist_id = f"fake-playlist-{self._next_playlist_id}"
            while playlist_id in self._playlists:
                self._next_playlist_id += 1
                playlist_id = f"fake-playlist-{self._next_playlist_id}"
            self._next_playlist_id += 1
            self._playlists[playlist_id] = PlaylistStatus(playlist_id, name, channel_id, "private")
            self._raise_fault(FaultPoint.AFTER_PLAYLIST_CREATE, ResponseLost)
        except ResponseLost:
            return PlaylistResult(PlaylistState.UNKNOWN)
        return PlaylistResult(PlaylistState.READY, playlist_id)

    def ensure_membership(
        self, *, channel_id: str, playlist_id: str, video_id: str, prior: PlaylistState
    ) -> PlaylistResult:
        """Resolve exact IDs and mutate only on a fresh intent.

        Persist UNKNOWN before a fresh mutation, as for playlist creation.
        """
        self._require_channel(channel_id)
        if not isinstance(prior, PlaylistState):
            raise RequestRejected("Expected prior membership state")
        unavailable = PlaylistState.UNKNOWN if prior is PlaylistState.UNKNOWN else PlaylistState.BLOCKED
        self._calls["lookup_membership"] += 1
        video = self._videos.get(video_id)
        if not self._private_playlist(playlist_id) or video is None:
            return PlaylistResult(unavailable, playlist_id)
        status = video[1]
        if self._policy.check_resource(status.channel_id, status.privacy) is not GateDecision.ALLOWED:
            return PlaylistResult(unavailable, playlist_id)
        membership = (playlist_id, video_id)
        if membership in self._memberships:
            return PlaylistResult(PlaylistState.READY, playlist_id)
        if prior is not PlaylistState.NEW:
            return PlaylistResult(unavailable, playlist_id)
        try:
            self._calls["add_membership"] += 1
            self._raise_fault(FaultPoint.BEFORE_PLAYLIST_ADD, ResponseLost)
            self._memberships.add(membership)
            self._raise_fault(FaultPoint.AFTER_PLAYLIST_ADD, ResponseLost)
        except ResponseLost:
            return PlaylistResult(PlaylistState.UNKNOWN, playlist_id)
        return PlaylistResult(PlaylistState.READY, playlist_id)

_API = "https://www.googleapis.com/youtube/v3"
_INSERT = "https://www.googleapis.com/upload/youtube/v3/videos"
_CHUNK_ALIGNMENT = 256 * 1024


def _valid_session_uri(uri):
    if not isinstance(uri, str) or any(ord(char) <= 32 for char in uri) or "\\" in uri:
        return False
    try:
        url = urlsplit(uri)
    except ValueError:
        return False
    return (url.scheme == "https" and url.netloc in {
        "www.googleapis.com", "youtube.googleapis.com", "upload.youtube.com",
    } and url.path == "/upload/youtube/v3/videos" and not url.fragment and bool(url.query))


def _payload(response):
    try:
        value = response.json()
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _field(value, part, key):
    section = value.get(part)
    return section.get(key) if isinstance(section, dict) else None


def _single_item(value):
    items = value.get("items")
    if (isinstance(items, list) and len(items) == 1 and isinstance(items[0], dict)
            and "nextPageToken" not in value):
        return items[0]
    return {}


class LiveYouTube:
    """One explicitly enabled upload client using an injected HTTP transport."""

    def __init__(self, channel_id, *, live=False, http_factory, clock=None):
        if live is not True:
            raise RequestRejected("Explicit live enablement is required")
        self._policy = AuthPolicy(channel_id)
        self._http = http_factory()
        self._clock = clock if clock is not None else lambda: datetime.now(UTC)
        self.last_rejection_reason = None

    def _matches(self, resource, audience):
        return (self._policy.check_resource(_field(resource, "snippet", "channelId"),
                                            _field(resource, "status", "privacyStatus"))
                is GateDecision.ALLOWED
                and _field(resource, "status", "madeForKids") is audience)

    def _request(self, method, url, **kwargs):
        try:
            return self._http.request(method, url, **kwargs)
        except OAuthUnavailable:
            # Refresh failed before sending any request.
            raise
        except Exception:
            # The underlying exception can contain a sensitive session URI.
            return None

    def _verify(self, video_id, audience):
        response = self._request("GET", _API + "/videos", params={
            "part": "snippet,status,processingDetails", "id": video_id,
        })
        if response is None or response.status_code != 200:
            return Outcome.VERIFY_VIDEO
        video = _single_item(_payload(response))
        if not video:
            return Outcome.VERIFY_VIDEO
        # During YouTube processing, snippet/status fields can be temporarily
        # incomplete. Never classify that state as a permanent rejection: the
        # video ID proves the remote upload already exists.
        if video.get("id") != video_id:
            return Outcome.VERIFY_VIDEO
        channel_id = _field(video, "snippet", "channelId")
        privacy = _field(video, "status", "privacyStatus")
        made_for_kids = _field(video, "status", "madeForKids")
        if channel_id is None or privacy is None or made_for_kids is None:
            return Outcome.VERIFY_VIDEO
        if not self._matches(video, audience):
            return Outcome.REJECTED
        processing = _field(video, "processingDetails", "processingStatus")
        if processing == "succeeded":
            return Outcome.VERIFIED
        if processing in ("failed", "terminated"):
            return Outcome.REJECTED
        return Outcome.VERIFY_VIDEO

    def upload(self, stream, *, total, title, archive_id, privacy, made_for_kids,
               persist, session_uri=None, saved_offset=0, video_id=None,
               chunk_size=8 * 1024 * 1024):
        """Transfer one seekable stream. Callbacks must persist synchronously.

        persist(uri, offset, video_id) stores remote state. A saved URI is queried
        before transmitting media. The caller owns retry scheduling, durable
        intent and UNKNOWN handling. VERIFIED with a video ID means verification
        succeeded. VERIFY_VIDEO with an ID permits read-only verification later.
        """
        if (privacy != "private" or type(made_for_kids) is not bool
                or type(total) is not int or total <= 0
                or type(saved_offset) is not int or not 0 <= saved_offset <= total
                or type(chunk_size) is not int or chunk_size <= 0
                or chunk_size % _CHUNK_ALIGNMENT
                or not isinstance(title, str) or not title.strip() or len(title) > 100
                or (session_uri is None and saved_offset and not video_id)
                or (session_uri is not None and not _valid_session_uri(session_uri))):
            raise RequestRejected("Invalid private upload parameters")
        marker = _archive_marker(archive_id)
        channel = self._request("GET", _API + "/channels", params={"part": "id", "mine": "true"})
        if (channel is None or channel.status_code != 200
                or _single_item(_payload(channel)).get("id") != self._policy.channel_id):
            self.last_rejection_reason = "authenticated_channel_does_not_match_expected"
            return ResponseDecision(Outcome.REJECTED)
        if video_id:
            return ResponseDecision(self._verify(video_id, made_for_kids), total, video_id)
        if saved_offset == total:
            return ResponseDecision(Outcome.UNKNOWN)
        if session_uri is None:
            response = self._request("POST", _INSERT,
                params={"uploadType": "resumable", "part": "snippet,status"},
                headers={"X-Upload-Content-Length": str(total),
                         "X-Upload-Content-Type": "application/octet-stream"},
                json={"snippet": {"title": title, "description": f"archive_id: {marker}",
                                  "categoryId": "22"},
                      "status": {"privacyStatus": "private", "selfDeclaredMadeForKids": made_for_kids}})
            if response is None:
                return ResponseDecision(Outcome.UNKNOWN)
            deadline = retry_after_deadline(response.headers.get("Retry-After"), self._clock())
            if response.status_code in (408, 429) or response.status_code >= 500:
                return ResponseDecision(Outcome.UNKNOWN, retry_at=deadline)
            if response.status_code not in (200, 201):
                self.last_rejection_reason = f"youtube_upload_session_http_{response.status_code}"
                error = _payload(response).get("error", {})
                if isinstance(error, dict):
                    reasons = {item.get("reason") for item in error.get("errors", []) if isinstance(item, dict)}
                    if reasons & {"quotaExceeded", "dailyLimitExceeded", "uploadLimitExceeded"}:
                        self.last_rejection_reason = "daily_upload_limit_reached"
                return ResponseDecision(Outcome.REJECTED)
            session_uri = response.headers.get("Location")
            if not _valid_session_uri(session_uri):
                return ResponseDecision(Outcome.UNKNOWN)
            persist(session_uri, 0, None)
            probe = False
        else:
            probe = True

        offset = saved_offset
        while True:
            if probe:
                data, sent, byte_range = b"", None, f"bytes */{total}"
            else:
                stream.seek(offset)
                length = min(chunk_size, total - offset)
                data = stream.read(length)
                if len(data) != length:
                    return ResponseDecision(Outcome.UNKNOWN)
                sent, byte_range = length, f"bytes {offset}-{offset + length - 1}/{total}"
            response = self._request("PUT", session_uri, data=data, headers={
                "Content-Length": str(len(data)), "Content-Range": byte_range,
                "Content-Type": "application/octet-stream",
            })
            status = None if response is None else response.status_code
            resource = _payload(response) if status in (200, 201) else {}
            decision = classify_transfer(
                status=status, total=total, offset=offset, sent=sent, now=self._clock(),
                range_header=None if response is None else response.headers.get("Range"),
                retry_after=None if response is None else response.headers.get("Retry-After"),
                video_id=resource.get("id"),
            )
            if decision.outcome is Outcome.VERIFY_VIDEO:
                persist(session_uri, total, decision.video_id)
                if ((_field(resource, "snippet", "channelId") not in (None, self._policy.channel_id))
                        or (_field(resource, "status", "privacyStatus") not in (None, "private"))
                        or (_field(resource, "status", "madeForKids") not in (None, made_for_kids))):
                    return ResponseDecision(Outcome.REJECTED, total, decision.video_id)
                verified = self._verify(decision.video_id, made_for_kids)
                return ResponseDecision(verified, total, decision.video_id)

            if decision.offset is not None:
                offset = decision.offset
                persist(session_uri, offset, None)
            if decision.outcome is not Outcome.CONTINUE:
                return decision
            probe = False

    def wait_verified(self, video_id, audience, *, sleep=None, attempts=31):
        """Read existing video only; poll once per minute for up to 30 minutes."""
        import time
        pause = time.sleep if sleep is None else sleep
        for attempt in range(attempts):
            outcome = self._verify(video_id, audience)
            if outcome is not Outcome.VERIFY_VIDEO:
                return outcome
            if attempt + 1 < attempts:
                pause(60)
        return Outcome.VERIFY_VIDEO
