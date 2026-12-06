"""Same-volume archival under the repository's single-writer lock.

Use local NTFS on Windows. Windows os.rename performs a no-replace rename
without a cross-volume copy fallback. Directory names and files must be
controlled by cooperating processes throughout planning and replay. Path
checks do not protect against a concurrent adversarial namespace swap.
"""
import ctypes
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import tempfile
from uuid import UUID

from .config import MAX_SOURCE_EXTENSION_UNITS, absolute, layout_for, linked, require_directory
from .scanner import signature


class ArchiveReviewRequired(RuntimeError):
    """Stop processing and retain the pending intent and on-disk evidence."""


_METADATA_PROOF = "metadata_fingerprint"
_FIELDS = {"source", "destination", "sha256", "size", "identity", "result", "sidecars"}


_COMPONENT_LIMIT = 255
_METADATA_SUFFIX = ".metadata.yaml"


def _units(component):
    try:
        return len(component.encode("utf-16-le")) // 2
    except UnicodeEncodeError as exc:
        raise ArchiveReviewRequired("Path cannot be encoded as UTF-16") from exc


def _relative(value):
    if not isinstance(value, str) or "\\" in value or PureWindowsPath(value).anchor:
        raise ArchiveReviewRequired("Expected a canonical relative path")
    if any(
        part in {"", ".", ".."} or part.endswith((".", " "))
        or PureWindowsPath(part).is_reserved() or re.search(r'[<>:"|?*\x00-\x1f]', part)
        or _units(part) > _COMPONENT_LIMIT
        for part in value.split("/")
    ):
        raise ArchiveReviewRequired("Unsafe relative path")
    return value


def _native(path):
    # The layout and relative components have already been validated. The
    # extended-length spelling preserves case and avoids the Win32 MAX_PATH limit.
    return Path("\\\\?\\" + str(path))


def _volume(layout):
    if os.name != "nt":
        raise ArchiveReviewRequired("Atomic no-replace archival requires Windows NTFS")
    root, income = layout.root, layout.income
    if root != absolute(root) or income != absolute(income):
        raise ArchiveReviewRequired("Expected an absolute layout")
    layout_for(root, income)
    root_info = require_directory(_native(root))
    if require_directory(_native(income)).st_dev != root_info.st_dev:
        raise ArchiveReviewRequired("Income is on a different volume")
    kernel = ctypes.windll.kernel32
    filesystem = ctypes.create_unicode_buffer(32)
    if kernel.GetDriveTypeW(root.anchor) != 3 or not kernel.GetVolumeInformationW(
        root.anchor, None, 0, None, None, None, filesystem, len(filesystem)
    ) or filesystem.value != "NTFS":
        raise ArchiveReviewRequired("Archive requires a local fixed NTFS volume")
    return root_info.st_dev


def _entry(path, device, *, directory=False, allow_occupied_directory=False):
    try:
        info = _native(path).lstat()
    except FileNotFoundError:
        return None
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    allowed = expected(info.st_mode) or (allow_occupied_directory and stat.S_ISDIR(info.st_mode))
    if linked(info) or not allowed or info.st_dev != device:
        raise ArchiveReviewRequired("Unsafe entry or different volume")
    if stat.S_ISREG(info.st_mode) and (info.st_nlink != 1 or not info.st_ino):
        raise ArchiveReviewRequired("Archive requires an identifiable, unlinked file")
    return info


def _parents(base, parent, device, *, create=False):
    if _entry(base, device, directory=True) is None:
        raise ArchiveReviewRequired("Configured directory is missing")
    current = base
    for component in parent.relative_to(base).parts:
        current /= component
        if _entry(current, device, directory=True) is None and create:
            _native(current).mkdir(exist_ok=True)
            if _entry(current, device, directory=True) is None:
                raise ArchiveReviewRequired("Archive directory disappeared")


def _fingerprint(path, device, *, read_bytes=None):
    info = _entry(path, device)
    if info is None:
        raise ArchiveReviewRequired("Expected file is missing")
    identity = signature(info)
    digest = hashlib.sha256()
    with _native(path).open("rb") as stream:
        opened = os.fstat(stream.fileno())
        # On CPython 3.12 Windows lstat reports creation time in st_ctime,
        # while fstat can report the NTFS change time after a rename.
        if signature(opened)[:4] != identity[:4] or opened.st_birthtime_ns != info.st_birthtime_ns:
            raise ArchiveReviewRequired("File identity changed before reading")
        if read_bytes is None:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        elif stream.read(len(read_bytes) + 1) != read_bytes:
            raise ArchiveReviewRequired("Result JSON differs from the persisted payload")
        if signature(os.fstat(stream.fileno())) != signature(opened):
            raise ArchiveReviewRequired("File changed during reading")
    latest = _entry(path, device)
    if latest is None or signature(latest) != identity:
        raise ArchiveReviewRequired("File changed after reading")
    return {"identity": list(identity), "sha256": digest.hexdigest()}


def _proof(value):
    if (
        not isinstance(value, dict) or value.keys() != {"identity", "sha256"}
        or not isinstance(value["identity"], (list, tuple)) or len(value["identity"]) != 5
        or any(type(field) is not int for field in value["identity"])
        or value["identity"][1] <= 0 or value["identity"][2] < 0
        or not isinstance(value["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", value["sha256"])
    ):
        raise ArchiveReviewRequired("Invalid file fingerprint")
    return {"identity": list(value["identity"]), "sha256": value["sha256"]}


def _pair(source, destination, device, proof):
    source_exists = _entry(source, device) is not None
    destination_exists = _entry(destination, device) is not None
    if source_exists == destination_exists:
        raise ArchiveReviewRequired("Both or neither archive paths exist")
    current = source if source_exists else destination
    if _fingerprint(current, device) != proof:
        raise ArchiveReviewRequired("Archive fingerprint mismatch")
    return source_exists


def _json_bytes(value):
    try:
        return (json.dumps(value, sort_keys=True, allow_nan=False) + "\n").encode("ascii")
    except (TypeError, ValueError, OverflowError) as exc:
        raise ArchiveReviewRequired("Invalid JSON payload") from exc


def _decode(encoded):
    def object_from_pairs(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ArchiveReviewRequired("Duplicate JSON intent field")
        return result

    if not isinstance(encoded, str):
        raise ArchiveReviewRequired("Missing persisted move intent")
    try:
        return json.loads(encoded, object_pairs_hook=object_from_pairs)
    except ValueError as exc:
        raise ArchiveReviewRequired("Invalid persisted move intent") from exc


def _validate(intent, area):
    if not isinstance(intent, dict) or intent.keys() != _FIELDS:
        raise ArchiveReviewRequired("Invalid move intent fields")
    source = _relative(intent["source"])
    destination = _relative(intent["destination"])
    if source.rsplit("/", 1)[-1].casefold() == "metadata.yaml":
        raise ArchiveReviewRequired("Shared metadata cannot be moved")
    if not destination.startswith(area + "/"):
        raise ArchiveReviewRequired("Wrong archive tree")
    video = _proof({key: intent[key] for key in ("identity", "sha256")})
    if type(intent["size"]) is not int or intent["size"] != video["identity"][2]:
        raise ArchiveReviewRequired("Invalid intent size")
    sidecars = intent["sidecars"]
    suffix = ".error.json" if area == "error" else ".youtube.json"
    result_path = _relative(destination + suffix)
    metadata_source = source + _METADATA_SUFFIX
    metadata_destination = _relative(destination + _METADATA_SUFFIX)
    metadata_pair = {"source": metadata_source, "destination": metadata_destination}
    if (
        not isinstance(sidecars, dict) or sidecars.keys() != {"metadata", "result_path"}
        or sidecars["metadata"] not in ([], [metadata_pair])
        or sidecars["result_path"] != result_path
    ):
        raise ArchiveReviewRequired("Invalid sidecar paths")
    result = intent["result"]
    if not isinstance(result, dict) or result.get("sha256", video["sha256"]) != video["sha256"]:
        raise ArchiveReviewRequired("Invalid result object")
    if area == "error":
        code = result.get("error_code")
        if not isinstance(code, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,39}", code):
            raise ArchiveReviewRequired("Invalid error code")
    elif not isinstance(result.get("video_id"), str) or not result["video_id"]:
        raise ArchiveReviewRequired("Invalid result video ID")
    payload = _json_bytes(result)
    if re.search(rb'"(?:resumable[_-]?uri|session[_-]?(?:uri|url)|upload[_-]?id)"\s*:', payload, re.I):
        raise ArchiveReviewRequired("Result contains session data")
    metadata = None
    if sidecars["metadata"]:
        _relative(metadata_source)
        metadata = _proof(result.get(_METADATA_PROOF))
    elif _METADATA_PROOF in result:
        raise ArchiveReviewRequired("Unexpected metadata fingerprint")
    return video, metadata, payload


def plan_archive(layout, source, *, identity, sha256, archive_id, result, destination=None, error=False):
    """Read only and return a plan for Repository.plan_move.

    The caller supplies sanitized result data. The reserved metadata_fingerprint
    result member binds the optional sidecar to its original bytes and identity
    using the existing repository JSON format.
    """
    area = "error" if error else "done"
    source = _relative(source)
    source_suffix = Path(source).suffix
    if _units(source_suffix) > MAX_SOURCE_EXTENSION_UNITS:
        raise ArchiveReviewRequired("Source extension exceeds the UTF-16 length limit")
    destination = _relative(f"{area}/{source}" if destination is None else destination)
    basename = Path(destination)
    if basename.suffix != source_suffix:
        raise ArchiveReviewRequired("Archive destination must preserve the source extension")
    if not destination.startswith(area + "/") or Path(source).name.casefold() == "metadata.yaml":
        raise ArchiveReviewRequired("Invalid archival endpoints")
    if not isinstance(result, dict) or _METADATA_PROOF in result:
        raise ArchiveReviewRequired("Expected a sanitized result without reserved members")
    video = _proof({"identity": identity, "sha256": sha256})
    device = _volume(layout)
    source_path = layout.income / source
    _parents(layout.income, source_path.parent, device)
    if _fingerprint(source_path, device) != video:
        raise ArchiveReviewRequired("Source fingerprint mismatch")
    metadata_name = source + _METADATA_SUFFIX
    metadata_path = layout.income / metadata_name
    result = _decode(_json_bytes(result).decode("ascii"))
    if _units(metadata_path.name) <= _COMPONENT_LIMIT and _entry(metadata_path, device) is not None:
        result[_METADATA_PROOF] = _fingerprint(metadata_path, device)

    try:
        discriminator = UUID(str(archive_id)).hex
    except ValueError as exc:
        raise ArchiveReviewRequired("Expected an archive UUID") from exc
    suffix = ".error.json" if error else ".youtube.json"
    artifact_units = max(_units(suffix), _units(_METADATA_SUFFIX))
    separator = "." if source_suffix else "-"
    tail = f"{separator}{sha256[:12]}{separator}{discriminator}{source_suffix}"
    stem_budget = _COMPONENT_LIMIT - artifact_units - _units(tail)
    candidates = [destination]
    if stem_budget >= 0:
        # Drop a partial surrogate pair at the truncation boundary.
        stem = basename.stem.encode("utf-16-le")[:2 * stem_budget].decode("utf-16-le", errors="ignore")
        candidates.append(basename.with_name(stem + tail).as_posix())
    for name in candidates:
        result_name = name + suffix
        metadata_destination = name + _METADATA_SUFFIX
        _parents(layout.root / area, (layout.root / name).parent, device)
        components = (name, result_name, metadata_destination)
        fitting = [candidate for candidate in components
                   if _units(candidate.rsplit("/", 1)[-1]) <= _COMPONENT_LIMIT]
        entries = [
            _entry(layout.root / _relative(candidate), device, allow_occupied_directory=True)
            for candidate in fitting
        ]
        if len(fitting) == len(components) and all(entry is None for entry in entries):
            intent = {
                "source": source, "destination": name, **video, "size": video["identity"][2],
                "result": result, "sidecars": {
                    "result_path": result_name,
                    "metadata": [{"source": metadata_name, "destination": metadata_destination}]
                    if _METADATA_PROOF in result else [],
                },
            }
            _validate(intent, area)
            return intent
    raise ArchiveReviewRequired("No free, representable deterministic destination")


def move_verified_source_to_done(layout, source):
    """Move a verified income file to done while preserving its relative path.

    The operation is no-replace: an occupied destination is a review condition,
    never an overwrite. Callers must invoke this only after remote verification.
    """
    source = _relative(source)
    src = layout.income / source
    dst = layout.root / "done" / source
    if not src.is_file():
        raise ArchiveReviewRequired("Verified source is missing")
    if dst.exists():
        digest = hashlib.sha256()
        with src.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        collision, _ = classify_done_collision(layout, source, source_sha256=digest.hexdigest())
        if collision == "same":
            return quarantine_duplicate_source(layout, source)
        renamed = rename_income_collision(layout, source)
        raise ArchiveReviewRequired(f"Different content retained for retry: {renamed.name}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    _rename(src, dst)
    return dst


def classify_done_collision(layout, source, *, source_sha256):
    """Classify an existing done destination without changing either file.

    Returns ``("same", path)`` for identical content, ``("different", path)``
    for a same-path collision, and ``("none", path)`` when it is free. The
    caller may move identical incoming content to pending, or choose a
    deterministic incoming rename for a different-content collision.
    """
    source = _relative(source)
    destination = layout.root / "done" / source
    if not destination.exists():
        return "none", destination
    if not destination.is_file():
        raise ArchiveReviewRequired("Done destination is not a regular file")
    digest = hashlib.sha256()
    with destination.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return ("same" if digest.hexdigest() == source_sha256 else "different"), destination


def quarantine_duplicate_source(layout, source):
    """Move an identical incoming file to pending, preserving its path."""
    source = _relative(source)
    src = layout.income / source
    dst = layout.root / "pending" / source
    if not src.is_file():
        raise ArchiveReviewRequired("Duplicate source is missing")
    if dst.exists():
        raise ArchiveReviewRequired("Pending destination already exists")
    dst.parent.mkdir(parents=True, exist_ok=True)
    _rename(src, dst)
    return dst


def rename_income_collision(layout, source):
    """Assign the next deterministic ``__duplicate-N`` suffix in income."""
    source = _relative(source)
    src = layout.income / source
    if not src.is_file():
        raise ArchiveReviewRequired("Collision source is missing")
    stem, suffix = src.stem, src.suffix
    for number in range(1, 10000):
        candidate = src.with_name(f"{stem}__duplicate-{number}{suffix}")
        if not candidate.exists():
            _rename(src, candidate)
            return candidate
    raise ArchiveReviewRequired("No free collision suffix")


def _rename(source, destination):
    if os.name != "nt":
        raise ArchiveReviewRequired("Windows no-replace rename is unavailable")
    os.rename(_native(source), _native(destination))


def _publish(path, payload):
    # An interrupted write can leave an unpublished scratch file. Use a new
    # exclusive name on replay and leave abandoned names for operator review.
    with tempfile.NamedTemporaryFile(
        mode="wb", dir=_native(path.parent), prefix=".archive-result-", suffix=".tmp", delete=False
    ) as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
    _rename(path.parent / Path(stream.name).name, path)


def execute_archive(layout, repository, occurrence_id):
    """Replay the current persisted intent while the caller holds Repository open.

    Return only after all checks succeed. The caller may then call finish_move
    with the pending state. Filesystem failures propagate with intent intact.
    """
    occurrence = repository.get_occurrence(occurrence_id)
    state = occurrence["state"] if occurrence else None
    area = {"MOVE_PENDING": "done", "ERROR_PENDING": "error"}.get(state)
    if area is None:
        raise ArchiveReviewRequired("Occurrence has no pending archive intent")
    intent = _decode(occurrence["move_intent_json"])
    video, metadata, payload = _validate(intent, area)
    if (
        intent["source"] != occurrence["relative_path"]
        or intent["destination"] != occurrence["destination_path"]
        or video["identity"] != _decode(occurrence["identity_json"])
    ):
        raise ArchiveReviewRequired("Intent differs from its persisted occurrence")

    device = _volume(layout)
    source = layout.income / intent["source"]
    destination = layout.root / intent["destination"]
    result_path = layout.root / intent["sidecars"]["result_path"]
    metadata_source = source.with_name(source.name + _METADATA_SUFFIX)
    metadata_destination = destination.with_name(destination.name + _METADATA_SUFFIX)
    archive = layout.root / area

    def inspect():
        _parents(layout.income, source.parent, device)
        _parents(archive, destination.parent, device)
        move_video = _pair(source, destination, device, video)
        move_metadata = False
        if metadata is not None:
            move_metadata = _pair(metadata_source, metadata_destination, device, metadata)
        elif any(
            _units(path.name) <= _COMPONENT_LIMIT and _entry(path, device) is not None
            for path in (metadata_source, metadata_destination)
        ):
            raise ArchiveReviewRequired("Unplanned individual metadata")
        publish = _entry(result_path, device) is None
        if not publish:
            _fingerprint(result_path, device, read_bytes=payload)
        return move_video, move_metadata, publish

    move_video, move_metadata, publish = inspect()
    _parents(archive, destination.parent, device, create=True)
    if publish:
        _publish(result_path, payload)
    if move_video:
        _rename(source, destination)
    if move_metadata:
        _rename(metadata_source, metadata_destination)
    if any(inspect()):
        raise ArchiveReviewRequired("Archive is incomplete after replay")
    return state

