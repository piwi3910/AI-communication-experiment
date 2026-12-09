"""Dashboard sign-in and access, without a database."""

import pytest
from fastapi.testclient import TestClient

from ace import web


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("ACE_ADMIN_TOKEN", "adm-secret")
    monkeypatch.setenv("ACE_AGENT_TOKEN", "agent-secret")
    return TestClient(web.app, base_url="https://testserver")


def test_pages_need_a_session(client: TestClient) -> None:
    for path in ("/ui", "/ui/new", "/ui/experiments/00000000-0000-0000-0000-000000000001"):
        r = client.get(path, follow_redirects=False)
        assert (r.status_code, r.headers["location"]) == (303, "/ui/login"), path


def test_the_agent_token_does_not_sign_in(client: TestClient) -> None:
    r = client.post("/ui/login", data={"token": "agent-secret"}, follow_redirects=False)
    assert r.status_code == 200 and "not the operator token" in r.text
    assert "ace_session" not in r.headers.get("set-cookie", "")


def test_signing_in_sets_a_strict_http_only_cookie(client: TestClient) -> None:
    r = client.post("/ui/login", data={"token": "adm-secret"}, follow_redirects=False)
    assert (r.status_code, r.headers["location"]) == (303, "/ui")
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "secure" in cookie


def test_the_session_cookie_grants_the_operator_role_only(client: TestClient) -> None:
    client.cookies.set("ace_session", "agent-secret")
    assert client.get("/api/experiments").status_code == 403  # an agent token stays an agent
    client.cookies.set("ace_session", "nope")
    assert client.get("/api/experiments").status_code == 401


def test_static_assets_and_root_redirect(client: TestClient) -> None:
    assert client.get("/static/ace.js").status_code == 200
    assert "text/css" in client.get("/static/ace.css").headers["content-type"]
    assert client.get("/", follow_redirects=False).headers["location"] == "/ui"


def test_the_new_experiment_form_offers_the_examples(client: TestClient) -> None:
    client.cookies.set("ace_session", "adm-secret")
    r = client.get("/ui/new?example=mock-baselines.yaml")
    assert r.status_code == 200
    assert "mock-baselines.yaml" in r.text and "name: mock-baselines" in r.text
