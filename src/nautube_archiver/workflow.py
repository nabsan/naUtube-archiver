"""Offline P1 workflow for one explicit synthetic occurrence.

Use a validated synthetic layout and keep the same FakeYouTube instance across
reconstruction. The repository owns the process lock and durable references.
Remote acceptance and SQLite commits are independent. UNKNOWN requires explicit
reconciliation, and no match never permits resend. Playlists are deferred to P3.
"""

from enum import StrEnum
import hashlib
import json
import os
from pathlib import Path

from .config import Layout
from .fileops import ArchiveReviewRequired, execute_archive, plan_archive
from .repository import Repository, RepositoryError
from .scanner import (
    FileVerificationError,
    VerifiedFile,
    hash_candidate,
    revalidate_candidate,
    signature,
)
from .youtube import (
    FakeYouTube,
    ProcessingState,
    RequestRejected,
    ResourceUnavailable,
    ResponseLost,
    UploadInterrupted,
    VideoStatus,
)

# The offline workflow snapshots synthetic media before transfer so every byte
# sent belongs to the verified digest, even if the source later changes.
_MAX_MEDIA_BYTES = 8 * 1024 * 1024


class Outcome(StrEnum):
    DONE = "done"
    ERROR = "error"
    INTERRUPTED = "interrupted"
    UNKNOWN = "unknown"
    SOURCE_CHANGED = "source_changed"
    VERIFICATION_BLOCKED = "verification_blocked"
    PROCESSING_PENDING = "processing_pending"
    REVIEW_REQUIRED = "review_required"


class OfflineWorkflow:
    """Prepare one candidate, then run or explicitly reconcile its saved ID.

    Call run again after INTERRUPTED or PROCESSING_PENDING to resume the same
    session or reverify the same video. UNKNOWN never triggers automatic resend.
    Repository and unexpected I/O errors propagate and stop the current call.
    """

    def __init__(
        self, layout: Layout, youtube: FakeYouTube, *, channel_id: str,
        made_for_kids: bool, chunk_size: int = 1024 * 1024,
    ) -> None:
        if not isinstance(youtube, FakeYouTube):
            raise TypeError("Offline workflow requires FakeYouTube")
        if not isinstance(channel_id, str) or not channel_id.strip():
            raise ValueError("An exact channel ID is required")
        if type(made_for_kids) is not bool:
            raise ValueError("Explicit made_for_kids is required")
        if type(chunk_size) is not int or chunk_size <= 0:
            raise ValueError("A positive integer chunk size is required")
        self._layout = layout
        self._youtube = youtube
        self._channel_id = channel_id
        self._made_for_kids = made_for_kids
        self._chunk_size = chunk_size
        self._db_path = layout.config / "state.db"

    def prepare(self, relative_path: str) -> int:
        """Hash and register a new candidate after resolving existing work.

        Keep the returned occurrence ID for run and reconcile. If interrupted
        before receiving it, recover the ID from Repository.pending_occurrences.
        """
        with Repository(self._db_path) as repo:
            if repo.pending_occurrences():
                raise RepositoryError("Resolve the pending occurrence before preparing new work")
            proof = hash_candidate(self._layout.income, relative_path)
            if not 0 < proof.size <= _MAX_MEDIA_BYTES:
                raise FileVerificationError("Expected nonempty synthetic media up to 8 MiB")
            _, occurrence_id = repo.register_occurrence(
                self._channel_id, proof.sha256, Path(relative_path).as_posix(),
                proof.identity, {"made_for_kids": self._made_for_kids},
            )
            return occurrence_id

    def run(self, occurrence_id: int) -> Outcome:
        """Process or recover the specified persisted occurrence."""
        return self._run(occurrence_id, reconcile=False)

    def reconcile(self, occurrence_id: int) -> Outcome:
        """Resolve UNKNOWN only when the archive marker yields one verified channel match."""
        return self._run(occurrence_id, reconcile=True)

    def _run(self, occurrence_id: int, *, reconcile: bool) -> Outcome:
        with Repository(self._db_path) as repo:
            occurrence = repo.get_occurrence(occurrence_id)
            if occurrence is None:
                raise RepositoryError("Unknown occurrence")
            content = repo.get_content(occurrence["content_id"])
            if content["channel_id"] != self._channel_id:
                return Outcome.VERIFICATION_BLOCKED
            try:
                return self._process(repo, occurrence, content, reconcile=reconcile)
            except FileVerificationError:
                return Outcome.SOURCE_CHANGED
            except ArchiveReviewRequired:
                return Outcome.REVIEW_REQUIRED

    def _process(self, repo, occurrence, content, *, reconcile: bool) -> Outcome:
        state = occurrence["state"]
        video_id = content["video_id"]
        content_id = content["id"]
        if reconcile and content["state"] != "UNKNOWN":
            return Outcome.REVIEW_REQUIRED
        if state in ("DONE", "ERROR"):
            return Outcome.DONE if state == "DONE" else Outcome.ERROR
        if state == "ERROR_PENDING":
            return self._finish_archive(repo, occurrence["id"])
        if state == "MOVE_PENDING":
            if not video_id:
                return Outcome.REVIEW_REQUIRED
            status = self._verify(video_id)
            blocked = self._verification_block(status)
            if blocked is not None:
                return blocked
            if status.processing != ProcessingState.SUCCEEDED:
                return Outcome.REVIEW_REQUIRED
            return self._finish_archive(repo, occurrence["id"])

        # A create may have completed before its URI could be saved.
        if content["state"] == "UPLOADING" and not content["has_session"] and not video_id:
            repo.mark_unknown(content_id)
            return Outcome.UNKNOWN
        if content["state"] == "UNKNOWN" and not reconcile:
            return Outcome.UNKNOWN

        source = occurrence["relative_path"]
        proof = hash_candidate(self._layout.income, source)
        if proof.sha256 != content["sha256"] or list(proof.identity) != json.loads(
            occurrence["identity_json"]
        ):
            return Outcome.SOURCE_CHANGED

        if reconcile:
            return self._reconcile(repo, occurrence, content, proof)
        if video_id is None:
            if (
                content["state"] not in ("PENDING", "UPLOADING")
                or json.loads(occurrence["metadata_json"]).get("made_for_kids")
                is not self._made_for_kids
            ):
                return Outcome.REVIEW_REQUIRED
            outcome = self._upload(repo, occurrence, content, proof)
            if isinstance(outcome, Outcome):
                return outcome
            video_id = outcome
        return self._archive_verified(repo, occurrence, content, proof, self._verify(video_id))

    def _snapshot(self, source: str, proof: VerifiedFile) -> bytes:
        if not 0 < proof.size <= _MAX_MEDIA_BYTES:
            raise FileVerificationError("Expected nonempty synthetic media up to 8 MiB")
        revalidate_candidate(self._layout.income, source, proof)
        try:
            flags = os.O_RDONLY | os.O_BINARY if os.name == "nt" else os.O_RDONLY
            flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            fd = os.open(self._layout.income / source, flags)
            with os.fdopen(fd, "rb") as stream:
                if signature(os.fstat(fd)) != proof.handle_identity:
                    raise FileVerificationError("Candidate handle changed before reading")
                media = stream.read(proof.size + 1)
                if signature(os.fstat(fd)) != proof.handle_identity:
                    raise FileVerificationError("Candidate handle changed during reading")
        except OSError as error:
            raise FileVerificationError("Candidate could not be read") from error
        revalidate_candidate(self._layout.income, source, proof)
        if len(media) != proof.size or hashlib.sha256(media).hexdigest() != proof.sha256:
            raise FileVerificationError("Candidate bytes differ from the registered digest")
        return media

    def _upload(self, repo, occurrence, content, proof: VerifiedFile) -> str | Outcome:
        source = occurrence["relative_path"]
        media = self._snapshot(source, proof)
        content_id = content["id"]
        try:
            if content["state"] == "PENDING":
                repo.begin_upload(content_id)
                uri = self._youtube.create_session(
                    channel_id=self._channel_id, archive_id=content["archive_id"],
                    privacy="private", made_for_kids=self._made_for_kids, total_bytes=proof.size,
                )
                repo.save_session(content_id, uri)
            uri = repo.session_for_transfer(content_id)
            progress = self._youtube.query_session(uri)
            repo.save_offset(content_id, progress.accepted_offset)
            while progress.video_id is None:
                revalidate_candidate(self._layout.income, source, proof)
                offset = progress.accepted_offset
                progress = self._youtube.transfer_chunk(
                    uri, channel_id=self._channel_id, offset=offset,
                    data=media[offset:offset + self._chunk_size],
                )
                repo.save_offset(content_id, progress.accepted_offset)
        except UploadInterrupted:
            return Outcome.INTERRUPTED
        except (RequestRejected, ResourceUnavailable, ResponseLost):
            repo.mark_unknown(content_id)
            return Outcome.UNKNOWN
        repo.record_video(content_id, progress.video_id)
        return progress.video_id

    def _reconcile(self, repo, occurrence, content, proof: VerifiedFile) -> Outcome:
        matches = self._youtube.reconcile(
            channel_id=self._channel_id, archive_id=content["archive_id"]
        ).video_ids
        if len(matches) != 1:
            return Outcome.UNKNOWN
        status = self._verify(matches[0])
        if status is None or status.channel_id != self._channel_id:
            return Outcome.VERIFICATION_BLOCKED
        repo.record_video(content["id"], status.video_id)
        return self._archive_verified(repo, occurrence, content, proof, status)

    def _verify(self, video_id: str) -> VideoStatus | None:
        try:
            status = self._youtube.verify_video(video_id)
        except ResourceUnavailable:
            return None
        return status if status.video_id == video_id else None

    def _verification_block(self, status: VideoStatus | None) -> Outcome | None:
        if status is None or status.channel_id != self._channel_id or status.privacy != "private":
            return Outcome.VERIFICATION_BLOCKED
        if status.processing == ProcessingState.PENDING:
            return Outcome.PROCESSING_PENDING
        return None

    def _archive_verified(self, repo, occurrence, content, proof, status) -> Outcome:
        occurrence_id = occurrence["id"]
        state = occurrence["state"]
        if state == "PENDING":
            repo.advance_occurrence(occurrence_id, state, "VERIFYING")
            state = "VERIFYING"
        blocked = self._verification_block(status)
        if blocked is not None:
            return blocked

        error = status.processing == ProcessingState.FAILED
        if not error and status.processing != ProcessingState.SUCCEEDED:
            return Outcome.VERIFICATION_BLOCKED
        result = {"archive_id": content["archive_id"], "video_id": status.video_id}
        if error:
            result["error_code"] = "PROCESSING_FAILED"
        else:
            result.update(channel_id=status.channel_id, privacy=status.privacy, sha256=proof.sha256)
            if state == "VERIFYING":
                # P1 has no playlist jobs.
                repo.advance_occurrence(occurrence_id, state, "PLAYLIST_PENDING")
                state = "PLAYLIST_PENDING"

        revalidate_candidate(self._layout.income, occurrence["relative_path"], proof)
        intent = plan_archive(
            self._layout, occurrence["relative_path"], identity=proof.identity,
            sha256=proof.sha256, archive_id=content["archive_id"], result=result, error=error,
        )
        repo.plan_move(occurrence_id, state, intent["destination"], intent, error=error)
        return self._finish_archive(repo, occurrence_id)

    def _finish_archive(self, repo, occurrence_id: int) -> Outcome:
        state = execute_archive(self._layout, repo, occurrence_id)
        repo.finish_move(occurrence_id, state)
        return Outcome.DONE if state == "MOVE_PENDING" else Outcome.ERROR
