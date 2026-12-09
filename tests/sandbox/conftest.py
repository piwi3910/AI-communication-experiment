"""Sandbox tests need the pinned WASI runtime (``ace runtime fetch``). Locally they
skip without it; CI sets ACE_REQUIRE_SANDBOX=1 so a missing runtime fails instead."""

import os
from collections.abc import Iterator

import pytest

from ace.sandbox import SandboxPool
from ace.sandbox.runtime import RuntimeMissing, runtime_path


@pytest.fixture(scope="session")
def pool() -> Iterator[SandboxPool]:
    try:
        runtime_path()
    except RuntimeMissing as e:
        if os.environ.get("ACE_REQUIRE_SANDBOX"):
            raise
        pytest.skip(str(e))
    p = SandboxPool(size=2)
    yield p
    p.close()
