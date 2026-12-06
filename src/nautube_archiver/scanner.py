"""Read-only candidate discovery using two shared observations."""
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import stat
import time

from .config import ConfigError, absolute, checked_stat, linked, require_directory


def signature(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


_HASH_CHUNK_SIZE = 1024 * 1024


class FileVerificationError(RuntimeError):
    """The candidate could not be verified safely."""


@dataclass(frozen=True)
class VerifiedFile:
    sha256: str
    identity: tuple[int, int, int, int, int]
    handle_identity: tuple[int, int, int, int, int]

    @property
    def size(self) -> int:
        return self.identity[2]


def _candidate_path(income, relative_path):
    relative = Path(relative_path)
    if not relative.parts or relative.anchor or ".." in relative.parts:
        raise FileVerificationError("Expected a relative candidate without parent traversal")
    return absolute(absolute(income) / relative)


def _file_identity(info):
    if linked(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_ino:
        raise FileVerificationError("Expected an identifiable, unlinked regular file")
    return signature(info)


def _read_only_opener(path, flags):
    # Where available, refuse a swapped leaf symlink and avoid blocking on a FIFO.
    return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))


def _verify(income, relative_path, expected):
    try:
        path = _candidate_path(income, relative_path)
        before = checked_stat(path)
        identity = _file_identity(before)
        if expected is not None and expected.identity != identity:
            raise FileVerificationError("Candidate changed since hashing")
        with open(path, "rb", buffering=0, opener=_read_only_opener) as stream:
            opened = os.fstat(stream.fileno())
            handle_identity = _file_identity(opened)
            # CPython 3.12 on Windows can report creation time in path st_ctime
            # and NTFS change time in handle st_ctime. Compare birth time across
            # the two views and each view's full signature over time.
            same_file = handle_identity == identity
            if os.name == "nt":
                same_file = (
                    handle_identity[:4] == identity[:4]
                    and opened.st_birthtime_ns == before.st_birthtime_ns
                )
            if (
                not same_file
                or _file_identity(checked_stat(path)) != identity
                or (expected is not None and expected.handle_identity != handle_identity)
            ):
                raise FileVerificationError("Candidate path and open handle could not be verified")

            if expected is None:
                digest = hashlib.sha256()
                hashed_bytes = 0
                while chunk := stream.read(_HASH_CHUNK_SIZE):
                    hashed_bytes += len(chunk)
                    if hashed_bytes > before.st_size:
                        raise FileVerificationError("Candidate grew during hashing")
                    digest.update(chunk)
                if hashed_bytes != before.st_size:
                    raise FileVerificationError("Candidate byte count changed during hashing")

            if (
                _file_identity(checked_stat(path)) != identity
                or _file_identity(os.fstat(stream.fileno())) != handle_identity
            ):
                raise FileVerificationError("Candidate changed during verification")
            if expected is None:
                return VerifiedFile(digest.hexdigest(), identity, handle_identity)
    except (OSError, ValueError, ConfigError) as exc:
        raise FileVerificationError("Candidate is unsafe or unavailable") from exc


def hash_candidate(income, relative_path) -> VerifiedFile:
    """Hash a scanner-relative file using bounded reads and identity observations.

    Windows path checks are separate from opening the handle. The comparisons
    detect observed changes, but cannot rule out a swap and restoration between
    observations or pin the path after return. Use a controlled source tree.
    """
    return _verify(income, relative_path, None)


def revalidate_candidate(income, relative_path, expected: VerifiedFile) -> None:
    """Raise on identity mismatch before transfer or archival, without reading bytes."""
    if not isinstance(expected, VerifiedFile):
        raise FileVerificationError("Expected verified file evidence")
    _verify(income, relative_path, expected)


def scan(income, source, *, sleep=time.sleep, clock=time.monotonic):
    extensions = {item.lower() for item in source["extensions"]}
    warnings = set()
    observed = {}
    stack = [income]

    def warn(path, reason):
        warnings.add((path.relative_to(income).as_posix(), reason))

    while stack:
        directory = stack.pop()
        try:
            require_directory(directory)
            with os.scandir(directory) as entries:
                names = [entry.name for entry in entries]
        except (OSError, ConfigError):
            if str(directory) == str(income):
                raise
            warn(directory, "directory unavailable or linked")
            continue
        for name in names:
            path = directory / name
            try:
                info = checked_stat(path)
            except (OSError, ConfigError):
                warn(path, "entry unavailable or linked")
                continue
            if stat.S_ISDIR(info.st_mode) and source["recursive"]:
                stack.append(path)
            elif stat.S_ISREG(info.st_mode) and path.suffix.lower() in extensions:
                observed[path.relative_to(income).as_posix()] = signature(info)

    if observed and source["stable_seconds"]:
        deadline = clock() + source["stable_seconds"]
        while (remaining := deadline - clock()) > 0:
            sleep(remaining)

    require_directory(income)
    candidates = []
    for name in sorted(observed):
        path = income / name
        try:
            info = checked_stat(path)
            if stat.S_ISREG(info.st_mode) and signature(info) == observed[name]:
                candidates.append(path.relative_to(income))
                continue
        except (OSError, ConfigError):
            pass
        warn(path, "entry changed or became unavailable during observation")
    return candidates, sorted(warnings)
