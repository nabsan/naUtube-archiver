import hashlib
import os
from pathlib import Path
import stat
from types import SimpleNamespace

import pytest

from nautube_archiver import scanner


@pytest.fixture
def candidate(tmp_path):
    path = tmp_path / "candidate.mp4"
    path.write_bytes(b"synthetic candidate")
    return path


def test_digest_bounded_reads_and_revalidation(candidate, monkeypatch):
    data = b"synthetic candidate"
    reads = []
    real_open = open

    class TracedFile:
        def __enter__(self):
            self.file = real_open(candidate, "rb", buffering=0)
            return self

        def __exit__(self, *args):
            self.file.close()

        def fileno(self):
            return self.file.fileno()

        def read(self, size):
            assert size == 4
            chunk = self.file.read(size)
            reads.append(chunk)
            return chunk

    monkeypatch.setattr(scanner, "_HASH_CHUNK_SIZE", 4)
    monkeypatch.setattr(scanner, "open", lambda *args, **kwargs: TracedFile(), raising=False)
    proof = scanner.hash_candidate(candidate.parent, Path(candidate.name))
    assert reads[-1] == b"" and len(reads) > 2
    assert b"".join(reads) == data
    assert proof.sha256 == hashlib.sha256(data).hexdigest()
    assert proof.identity == scanner.signature(candidate.lstat())
    assert proof.size == len(data)
    reads.clear()
    scanner.revalidate_candidate(candidate.parent, candidate.name, proof)
    assert reads == []
    candidate.write_bytes(data + b" changed")
    with pytest.raises(scanner.FileVerificationError, match="since hashing"):
        scanner.revalidate_candidate(candidate.parent, candidate.name, proof)
    assert reads == []


def test_mutation_during_hash(candidate, monkeypatch):
    real_sha256 = hashlib.sha256
    original = candidate.read_bytes()

    class MutatingDigest:
        def __init__(self):
            self.digest = real_sha256()
            self.changed = False

        def update(self, chunk):
            self.digest.update(chunk)
            if not self.changed:
                self.changed = True
                with candidate.open("r+b") as writer:
                    writer.write(b"X")
                info = candidate.stat()
                os.utime(candidate, ns=(info.st_atime_ns, info.st_mtime_ns - 2_000_000_000))

    monkeypatch.setattr(scanner, "_HASH_CHUNK_SIZE", 4)
    monkeypatch.setattr(scanner.hashlib, "sha256", MutatingDigest)
    with pytest.raises(scanner.FileVerificationError, match="changed during verification"):
        scanner.hash_candidate(candidate.parent, candidate.name)
    assert candidate.read_bytes() == b"X" + original[1:]


def test_replacement_before_open_rejected_before_hashing(candidate, monkeypatch):
    replacement = candidate.with_name("replacement.mp4")
    replacement.write_bytes(candidate.read_bytes())
    backup = candidate.with_name("original.mp4")
    real_open = open

    def replace_and_open(path, *args, **kwargs):
        candidate.rename(backup)
        replacement.rename(candidate)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(scanner, "open", replace_and_open, raising=False)
    monkeypatch.setattr(scanner.hashlib, "sha256", lambda: pytest.fail("Hashing replaced file"))
    with pytest.raises(scanner.FileVerificationError, match="path and open handle"):
        scanner.hash_candidate(candidate.parent, candidate.name)
    assert backup.is_file() and candidate.is_file()


@pytest.mark.parametrize("name", ["missing.mp4", ".", "../other.mp4", "C:other.mp4"])
def test_bad_candidate_never_opened(candidate, monkeypatch, name):
    if name == ".":
        (candidate.parent / "directory.mp4").mkdir()
    monkeypatch.setattr(scanner, "open", lambda *args, **kwargs: pytest.fail("Unexpected open"), raising=False)
    for relative in (name, candidate.absolute()):
        with pytest.raises(scanner.FileVerificationError):
            scanner.hash_candidate(candidate.parent, relative)
    if name == ".":
        with pytest.raises(scanner.FileVerificationError):
            scanner.hash_candidate(candidate.parent, "directory.mp4")


def test_hard_link_rejected(candidate, monkeypatch):
    alias = candidate.with_name("alias.mp4")
    os.link(candidate, alias)
    monkeypatch.setattr(scanner, "open", lambda *args, **kwargs: pytest.fail("Unexpected open"), raising=False)
    for path in (alias, candidate):
        with pytest.raises(scanner.FileVerificationError, match="unlinked regular file"):
            scanner.hash_candidate(path.parent, path.name)


@pytest.mark.parametrize("component", ["candidate.mp4", "linked-parent"])
def test_reparse_entry_never_opened(candidate, monkeypatch, component):
    parent = candidate.parent / "linked-parent"
    parent.mkdir()
    leaf = parent / candidate.name
    candidate.rename(leaf)
    original_lstat = Path.lstat

    def reparse_lstat(path):
        if path == leaf or path == parent:
            if path.name == component:
                return SimpleNamespace(
                    st_mode=original_lstat(path).st_mode,
                    st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
                )
        return original_lstat(path)

    monkeypatch.setattr(Path, "lstat", reparse_lstat)
    monkeypatch.setattr(scanner, "open", lambda *args, **kwargs: pytest.fail("Unexpected open"), raising=False)
    with pytest.raises(scanner.FileVerificationError, match="unsafe or unavailable"):
        scanner.hash_candidate(parent.parent, leaf.relative_to(parent.parent))
