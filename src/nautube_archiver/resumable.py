"""Deterministic policy for caller-supplied upload and retry observations."""

from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta, tzinfo
from email.utils import parsedate_to_datetime
from enum import StrEnum
import re

from .auth import require_aware


class ResumeAction(StrEnum):
    CREATE_SESSION = "create_session"
    QUERY_SESSION = "query_session"
    VERIFY_VIDEO = "verify_video"
    RECONCILE = "reconcile"


def resume_action(
    *, has_session: bool, video_id: str | None, completion_uncertain: bool
) -> ResumeAction:
    if video_id:
        return ResumeAction.VERIFY_VIDEO
    if completion_uncertain:
        return ResumeAction.RECONCILE
    if has_session:
        return ResumeAction.QUERY_SESSION
    return ResumeAction.CREATE_SESSION


class Outcome(StrEnum):
    CONTINUE = "continue"
    VERIFY_VIDEO = "verify_video"
    VERIFIED = "verified"
    QUERY_SESSION = "query_session"
    RETRY_WAIT = "retry_wait"
    QUOTA_WAIT = "quota_wait"
    UNKNOWN = "unknown"
    REJECTED = "rejected"


class Operation(StrEnum):
    READ = "read"
    CHUNK = "chunk"
    MUTATION = "mutation"


@dataclass(frozen=True)
class ResponseDecision:
    outcome: Outcome
    offset: int | None = None
    video_id: str | None = None
    retry_at: datetime | None = None
    query_before_retry: bool = False


_RANGE = re.compile(r"bytes=0-([0-9]{1,19})")


def upload_progress(
    *, status: int, total: int, saved_offset: int, range_header: str | None = None,
    video_id: str | None = None,
) -> ResponseDecision:
    if type(total) is not int or type(saved_offset) is not int or not 0 <= saved_offset < total:
        raise ValueError("Expected an incomplete upload with a valid saved offset")
    if status in (200, 201):
        if isinstance(video_id, str) and video_id.strip():
            return ResponseDecision(Outcome.VERIFY_VIDEO, offset=total, video_id=video_id)
        return ResponseDecision(Outcome.UNKNOWN)
    if status in (404, 410):
        return ResponseDecision(Outcome.UNKNOWN)
    if status != 308:
        return ResponseDecision(Outcome.REJECTED)
    if range_header is None:
        offset = 0
    else:
        match = _RANGE.fullmatch(range_header.strip())
        if match is None:
            return ResponseDecision(Outcome.UNKNOWN)
        offset = int(match[1]) + 1
    if not saved_offset <= offset < total:
        return ResponseDecision(Outcome.UNKNOWN)
    return ResponseDecision(Outcome.CONTINUE, offset=offset)


def retry_after_deadline(value: str | None, now: datetime) -> datetime | None:
    if value is None:
        return None
    value = value.strip()
    try:
        if re.fullmatch(r"[0-9]{1,10}", value):
            deadline = now + timedelta(seconds=int(value))
        else:
            deadline = parsedate_to_datetime(value)
            require_aware(deadline)
    except (ValueError, TypeError, OverflowError):
        return None
    return max(now, deadline.astimezone(UTC))


@dataclass(frozen=True)
class RetryPolicy:
    """Supply the quota calendar zone explicitly, normally America/Los_Angeles."""

    quota_zone: tzinfo
    initial_delay: timedelta = timedelta(seconds=30)
    max_delay: timedelta = timedelta(hours=1)
    channel_cooldown: timedelta = timedelta(hours=24)

    def __post_init__(self) -> None:
        if not isinstance(self.quota_zone, tzinfo):
            raise ValueError("An explicit quota calendar zone is required")
        if not timedelta(0) < self.initial_delay <= self.max_delay:
            raise ValueError("Invalid retry delay bounds")
        if self.channel_cooldown <= timedelta(0):
            raise ValueError("Channel cooldown must be positive")

    def decide(
        self, *, now: datetime, operation: Operation, attempt: int = 0,
        status: int | None = None, retry_after: str | None = None,
        reason: str | None = None, commit_uncertain: bool = False,
    ) -> ResponseDecision:
        require_aware(now)
        now = now.astimezone(UTC)
        if type(attempt) is not int or attempt < 0:
            raise ValueError("Attempt must be a nonnegative integer")
        if not isinstance(operation, Operation):
            raise ValueError("Expected a typed operation")
        server_error = status is not None and 500 <= status <= 599
        if operation is not Operation.READ and (
            commit_uncertain or (operation is Operation.MUTATION and (status is None or server_error))
        ):
            return ResponseDecision(Outcome.UNKNOWN)
        query = operation is Operation.CHUNK
        header = retry_after_deadline(retry_after, now) or now
        if status == 403 and reason == "quotaExceeded":
            next_day = now.astimezone(self.quota_zone).date() + timedelta(days=1)
            reset = datetime.combine(next_day, time.min, self.quota_zone).astimezone(UTC)
            return ResponseDecision(Outcome.QUOTA_WAIT, retry_at=max(reset, header),
                                    query_before_retry=query)
        if status == 403 and reason == "uploadLimitExceeded":
            return ResponseDecision(Outcome.QUOTA_WAIT,
                                    retry_at=max(now + self.channel_cooldown, header),
                                    query_before_retry=query)
        if status == 429 or server_error or status is None:
            delay = min(self.initial_delay * 2 ** min(attempt, 30), self.max_delay)
            outcome = Outcome.QUERY_SESSION if query else Outcome.RETRY_WAIT
            return ResponseDecision(outcome, retry_at=max(now + delay, header),
                                    query_before_retry=query)
        return ResponseDecision(Outcome.REJECTED)

def classify_transfer(*, status, total, offset, sent, now, range_header=None,
                      retry_after=None, video_id=None):
    """Classify one response. sent=None denotes a status probe."""
    final = sent is not None and offset + sent == total
    if status is None or status in (401, 408, 429) or 500 <= status <= 599:
        deadline = retry_after_deadline(retry_after, now)
        if final:
            return ResponseDecision(Outcome.UNKNOWN, retry_at=deadline)
        outcome = Outcome.RETRY_WAIT if sent is None else Outcome.QUERY_SESSION
        return ResponseDecision(outcome, retry_at=deadline, query_before_retry=True)
    result = upload_progress(status=status, total=total, saved_offset=offset,
                             range_header=range_header, video_id=video_id)
    if result.outcome is Outcome.CONTINUE and sent is not None and (
        not offset < result.offset <= offset + sent
    ):
        return ResponseDecision(Outcome.UNKNOWN)
    if result.outcome is Outcome.VERIFY_VIDEO and sent is not None and not final:
        return ResponseDecision(Outcome.UNKNOWN)
    if result.outcome is Outcome.CONTINUE:
        deadline = retry_after_deadline(retry_after, now)
        if deadline is not None and deadline > now:
            return ResponseDecision(Outcome.RETRY_WAIT, offset=result.offset, retry_at=deadline,
                                    query_before_retry=True)
    if final and result.outcome is Outcome.REJECTED:
        return ResponseDecision(Outcome.UNKNOWN)
    return result
