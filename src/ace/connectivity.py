"""Pre-flight connectivity check: does the gateway answer, and does each configured
model serve a completion, before a run spends anything.

For each configured model the check:

1. Confirms the API key's environment variable is set. It never reads the key
   anywhere else, and never prints it.
2. Lists the gateway's models and confirms the configured model is among them.
3. Asks for a minimal completion and records its latency.

Mock models pass without a network. ``ace check CONFIG`` prints the result;
``ace run`` and ``ace matched`` run it first unless ``--skip-check`` is given.
"""

import os
import time
from dataclasses import asdict, dataclass
from typing import Any

import httpx2

from ace.config import ExperimentConfig, ModelEndpoint


@dataclass(frozen=True)
class ModelCheck:
    name: str
    model: str
    ok: bool
    stage: str  # key, gateway, listed, completion or mock
    detail: str
    latency_seconds: float | None = None


def _check_one(name: str, endpoint: ModelEndpoint, client: httpx2.Client) -> ModelCheck:
    if endpoint.kind == "mock":
        return ModelCheck(name, endpoint.model, True, "mock", "deterministic mock model")
    headers: dict[str, str] = {}
    if endpoint.api_key_env:
        key = os.environ.get(endpoint.api_key_env, "")
        if not key:
            return ModelCheck(
                name, endpoint.model, False, "key", f"{endpoint.api_key_env} is not set"
            )
        headers["Authorization"] = f"Bearer {key}"
    base = (endpoint.base_url or "").rstrip("/")
    try:
        listed = client.get(f"{base}/models", headers=headers)
    except httpx2.HTTPError as e:
        return ModelCheck(
            name, endpoint.model, False, "gateway", f"unreachable: {type(e).__name__}"
        )
    if listed.status_code != 200:
        return ModelCheck(
            name, endpoint.model, False, "gateway", f"GET /models returned {listed.status_code}"
        )
    ids = [m.get("id") for m in listed.json().get("data", [])]
    if endpoint.model not in ids:
        return ModelCheck(
            name,
            endpoint.model,
            False,
            "listed",
            f"not served; the gateway lists {', '.join(str(i) for i in ids)}",
        )
    started = time.perf_counter()
    try:
        reply = client.post(
            f"{base}/chat/completions",
            headers=headers,
            json={
                "model": endpoint.model,
                "messages": [{"role": "user", "content": "Reply with the single word OK."}],
                "max_tokens": 16,
                "temperature": 0,
            },
        )
    except httpx2.HTTPError as e:
        return ModelCheck(name, endpoint.model, False, "completion", type(e).__name__)
    latency = time.perf_counter() - started
    if reply.status_code != 200 or not reply.json().get("choices"):
        return ModelCheck(
            name,
            endpoint.model,
            False,
            "completion",
            f"POST /chat/completions returned {reply.status_code}",
            latency,
        )
    return ModelCheck(name, endpoint.model, True, "completion", "answered", round(latency, 3))


def check(
    config: ExperimentConfig, client: httpx2.Client | None = None, timeout: float = 60.0
) -> list[ModelCheck]:
    own = client is None
    client = client or httpx2.Client(timeout=timeout)
    try:
        return [_check_one(name, ep, client) for name, ep in sorted(config.models.items())]
    finally:
        if own:
            client.close()


def report(checks: list[ModelCheck]) -> dict[str, Any]:
    return {"ok": all(c.ok for c in checks), "models": [asdict(c) for c in checks]}
