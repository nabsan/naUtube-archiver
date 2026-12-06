"""Bounded local event logging for a cooperating process."""

from contextlib import contextmanager
from enum import StrEnum
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .repository import _check_file, process_lock


class OperationEvent(StrEnum):
    STARTED = "started"
    FINISHED = "finished"
    COOLDOWN = "cooldown"
    OVERLAP = "overlap"
    FAILED = "failed"


class _BoundedHandler(RotatingFileHandler):
    def _open(self):
        # ASCII records and fixed newlines keep the rotation threshold in bytes.
        return open(self.baseFilename, self.mode, encoding="ascii", newline="\n")

    def handleError(self, record):
        raise OSError("Unable to write the operational event log") from None


@contextmanager
def operational_log(directory: Path, *, max_bytes: int = 1024 * 1024, backups: int = 3):
    """Yield an event writer while holding the log's separate rotation lock.

    Only fixed event names are accepted. The writer has no input for arbitrary
    text, exception details, credential material, or paths.
    """
    if type(max_bytes) is not int or max_bytes < 16:
        raise ValueError("The log size limit must be at least 16 bytes")
    if type(backups) is not int or not 1 <= backups <= 32:
        raise ValueError("Expected 1 to 32 log backups")
    path = directory / "operations.log"
    with process_lock(directory / "operations.lock"):
        for candidate in (path, *directory.glob("operations.log.*")):
            _check_file(candidate)
            if candidate.exists() and (candidate.stat().st_size > max_bytes or (
                candidate != path
                and candidate.name not in {f"operations.log.{index}" for index in range(1, backups + 1)}
            )):
                raise ValueError("Existing log history exceeds the requested rotation bounds")

        handler = _BoundedHandler(path, maxBytes=max_bytes, backupCount=backups, delay=True)
        active = True

        def emit(event: OperationEvent) -> None:
            if not active:
                raise RuntimeError("Operational log is closed")
            if not isinstance(event, OperationEvent):
                raise TypeError("Expected a fixed operational event")
            record = logging.LogRecord("operations", logging.INFO, "", 0, event.value, (), None)
            handler.handle(record)

        try:
            yield emit
        finally:
            active = False
            handler.close()
