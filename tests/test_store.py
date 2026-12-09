import os
from pathlib import Path

import pytest

from ace.store import ArtifactError, CorruptArtifactError, FileStore, content_hash


@pytest.fixture
def store(tmp_path: Path) -> FileStore:
    return FileStore(tmp_path / "artifacts")


def _files(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if p.is_file()]


def test_put_returns_the_sha256_of_the_bytes(store: FileStore) -> None:
    assert store.put(b"hello") == content_hash(b"hello")


def test_same_bytes_twice_give_one_hash_and_one_copy(store: FileStore) -> None:
    first = store.put(b"same bytes")
    second = store.put(b"same bytes")
    assert first == second
    assert len(_files(store.root)) == 1


def test_get_returns_what_was_put(store: FileStore) -> None:
    digest = store.put(b"\x00\x01payload")
    assert store.get(digest) == b"\x00\x01payload"
    assert store.exists(digest)


def test_get_refuses_corrupted_bytes(store: FileStore) -> None:
    digest = store.put(b"original")
    (path,) = _files(store.root)
    os.chmod(path, 0o644)
    path.write_bytes(b"tampered")
    with pytest.raises(CorruptArtifactError):
        store.get(digest)


def test_stored_artifact_is_read_only(store: FileStore) -> None:
    store.put(b"immutable")
    (path,) = _files(store.root)
    assert path.stat().st_mode & 0o222 == 0
    with pytest.raises(PermissionError):
        path.write_bytes(b"changed")


def test_putting_again_never_rewrites_a_stored_artifact(store: FileStore) -> None:
    digest = store.put(b"keep me")
    (path,) = _files(store.root)
    inode = path.stat().st_ino
    store.put(b"keep me")
    assert path.stat().st_ino == inode
    assert store.get(digest) == b"keep me"


def test_missing_and_malformed_hashes_are_errors(store: FileStore) -> None:
    with pytest.raises(ArtifactError):
        store.get("0" * 64)
    with pytest.raises(ArtifactError):
        store.get("../../etc/passwd")
    assert not store.exists("f" * 64)
