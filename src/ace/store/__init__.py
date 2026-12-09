"""Content-addressed, immutable artifact storage.

An artifact is addressed by the SHA-256 of its bytes. Storing the same bytes twice
yields the same hash and one copy; a stored artifact is never overwritten; reading
one re-hashes it and refuses bytes that no longer match.

``ArtifactStore`` is the interface object storage can implement later.
``FileStore`` keeps artifacts on a local filesystem, which on the cluster is a
persistent volume.
"""

import contextlib
import hashlib
import os
import re
import tempfile
from pathlib import Path
from typing import Protocol

_HASH = re.compile(r"^[0-9a-f]{64}$")


class ArtifactError(Exception):
    """An artifact is missing, malformed or corrupt."""


class CorruptArtifactError(ArtifactError):
    """Stored bytes no longer hash to their address."""


def content_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _check_hash(digest: str) -> None:
    if not _HASH.match(digest):
        raise ArtifactError(f"not a SHA-256 hex digest: {digest!r}")


class ArtifactStore(Protocol):
    def put(self, data: bytes) -> str: ...

    def get(self, digest: str) -> bytes: ...

    def exists(self, digest: str) -> bool: ...


class FileStore:
    """Artifacts as read-only files under ``root``, fanned out by hash prefix."""

    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)

    def _path(self, digest: str) -> Path:
        _check_hash(digest)
        return self.root / digest[:2] / digest[2:]

    def exists(self, digest: str) -> bool:
        return self._path(digest).is_file()

    def put(self, data: bytes) -> str:
        digest = content_hash(data)
        path = self._path(digest)
        if path.exists():
            return digest
        path.parent.mkdir(exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".incoming-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, 0o444)
            # link() fails if the name exists, so a concurrent writer of the same
            # bytes can never replace a stored artifact; it already has our content.
            with contextlib.suppress(FileExistsError):
                os.link(tmp, path)
        finally:
            os.unlink(tmp)
        return digest

    def get(self, digest: str) -> bytes:
        path = self._path(digest)
        try:
            data = path.read_bytes()
        except FileNotFoundError as e:
            raise ArtifactError(f"no artifact {digest}") from e
        if content_hash(data) != digest:
            raise CorruptArtifactError(f"artifact {digest} does not match its hash")
        return data
