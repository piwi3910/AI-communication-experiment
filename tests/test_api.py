"""REST API credentials: three roles, kept apart. No database is reached: the
role check runs before any handler."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ace import web

ID = "00000000-0000-0000-0000-000000000001"
TOKENS = {"admin": "adm-secret", "evaluator": "eval-secret", "agent": "agent-secret"}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    for role, token in TOKENS.items():
        monkeypatch.setenv(f"ACE_{role.upper()}_TOKEN", token)
    return TestClient(web.app)


def _routes() -> list[tuple[str, str]]:
    """Every API operation, from the OpenAPI spec, with its parameters filled in."""
    fill = {
        "{experiment_id}": ID,
        "{run_id}": ID,
        "{episode_id}": ID,
        "{population_id}": ID,
        "{version_id}": ID,
        "{version_hash}": "ab" * 32,
        "{fmt}": "csv",
        "{action}": "pause",
    }
    out = []
    for path, ops in web.app.openapi()["paths"].items():
        if not path.startswith("/api"):
            continue
        for key, value in fill.items():
            path = path.replace(key, value)
        out += [(method.upper(), path) for method in ops]
    return out


def _call(client: TestClient, method: str, path: str, token: str | None) -> int:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    params = {"population_id": "00000000-0000-0000-0000-000000000001"}
    body = {"config": {}} if method == "POST" else None
    return client.request(method, path, headers=headers, params=params, json=body).status_code


def test_every_endpoint_needs_a_token(client: TestClient) -> None:
    for method, path in _routes():
        assert _call(client, method, path, None) == 401, path
        assert _call(client, method, path, "guess") == 401, path


def test_agent_credentials_are_refused_by_admin_and_evaluator_endpoints(
    client: TestClient,
) -> None:
    routes = [(m, p) for m, p in _routes() if not p.startswith("/api/agent/")]
    assert len(routes) >= 12
    for method, path in routes:
        assert _call(client, method, path, TOKENS["agent"]) == 403, path


def test_operators_and_the_evaluator_cannot_use_agent_views(client: TestClient) -> None:
    for method, path in _routes():
        if path.startswith("/api/agent/"):
            for role in ("admin", "evaluator"):
                assert _call(client, method, path, TOKENS[role]) == 403


def test_the_evaluator_reaches_only_evaluation_views(client: TestClient) -> None:
    for method, path in _routes():
        if not path.startswith(("/api/evaluations", "/api/agent/")):
            assert _call(client, method, path, TOKENS["evaluator"]) == 403, path


def test_no_token_configured_means_no_access(monkeypatch: pytest.MonkeyPatch) -> None:
    for role in TOKENS:
        monkeypatch.delenv(f"ACE_{role.upper()}_TOKEN", raising=False)
    c = TestClient(web.app)
    assert c.get("/api/experiments", headers={"Authorization": "Bearer "}).status_code == 401


def test_the_committed_openapi_spec_is_current() -> None:
    committed = json.loads((Path(__file__).parent.parent / "docs" / "openapi.json").read_text())
    assert committed == web.app.openapi(), "run: uv run ace openapi > docs/openapi.json"
