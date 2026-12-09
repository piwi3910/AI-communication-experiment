"""Persistent agent memory, scoped to one agent in one experiment.

A ``Memory`` is a small JSON key-value store. The store hands out a separate one per
(experiment, agent) pair, so no agent can read another agent's memory, and none
carries over between experiments.
"""

import json
import re
import uuid
from pathlib import Path
from typing import Any

_SAFE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")


class Memory:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._data: dict[str, Any] = json.loads(path.read_text()) if path.exists() else {}

    def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self._data[key] = value
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, sort_keys=True))
        tmp.replace(self._path)

    def keys(self) -> list[str]:
        return sorted(self._data)


class FileMemoryStore:
    def __init__(self, root: Path) -> None:
        self.root = root

    def for_agent(self, experiment_id: uuid.UUID | str, agent_id: uuid.UUID | str) -> Memory:
        exp, agent = str(experiment_id), str(agent_id)
        for part in (exp, agent):
            if not _SAFE.match(part):
                raise ValueError(f"unsafe memory scope component: {part!r}")
        return Memory(self.root / exp / f"{agent}.json")
