"""The pinned CPython-for-WASI runtime that agent codecs run in (ACE-ADR-6).

The build is fetched once, checked against its pinned SHA-256 and unpacked under
``ACE_RUNTIME_DIR`` (default ``.ace/runtime``). Nothing is trusted that does not
match the hash, and the archive is unpacked only inside its target directory.
"""

import hashlib
import os
import shutil
import tempfile
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Pinned:
    version: str
    url: str
    sha256: str

    @property
    def name(self) -> str:
        return f"python-{self.version}-wasi"


CPYTHON_WASI = Pinned(
    version="3.13.17",
    url=(
        "https://github.com/brettcannon/cpython-wasi-build/releases/download/"
        "v3.13.17/python-3.13.17-wasi_sdk-24.zip"
    ),
    sha256="ceec2512d4bf2d2377a4791603e9879329c9b6aa0e7514a19ef827cdefe3b274",
)


class RuntimeMissing(RuntimeError):
    """The WASI runtime has not been fetched. Run ``ace runtime fetch``."""


def runtime_root() -> Path:
    return Path(os.environ.get("ACE_RUNTIME_DIR", ".ace/runtime"))


def runtime_path(pinned: Pinned = CPYTHON_WASI) -> Path:
    """The unpacked runtime: ``python.wasm`` and ``lib/``. Raises if absent."""
    path = runtime_root() / pinned.name
    if not (path / "python.wasm").is_file() or not (path / "lib").is_dir():
        raise RuntimeMissing(f"no WASI runtime at {path}; run `ace runtime fetch`")
    return path


def fetch(pinned: Pinned = CPYTHON_WASI) -> Path:
    """Download, verify and unpack the runtime. Idempotent."""
    target = runtime_root() / pinned.name
    if (target / "python.wasm").is_file():
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        archive = Path(tmp) / "runtime.zip"
        with (
            urllib.request.urlopen(pinned.url, timeout=120) as response,
            archive.open("wb") as f,
        ):
            shutil.copyfileobj(response, f)
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        if digest != pinned.sha256:
            raise RuntimeError(f"runtime hash mismatch: got {digest}, pinned {pinned.sha256}")
        unpacked = Path(tmp) / "unpacked"
        with zipfile.ZipFile(archive) as z:
            for member in z.namelist():
                dest = (unpacked / member).resolve()
                if not dest.is_relative_to(unpacked.resolve()):
                    raise RuntimeError(f"archive entry escapes its directory: {member}")
            z.extractall(unpacked)
        unpacked.rename(target)
    return target
