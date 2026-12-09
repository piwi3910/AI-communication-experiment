import pytest
from fastapi.testclient import TestClient

from ace import web


def _state(current: str | None) -> web.MigrationState:
    return web.MigrationState(current=current, head=web.head_revision())


def test_head_revision_is_the_newest_migration() -> None:
    assert web.head_revision() == "c1e5a7b9d3f6"


def test_healthy_when_schema_is_at_head(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(web, "check_database", lambda: _state(web.head_revision()))
    r = TestClient(web.app).get("/healthz")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_unhealthy_while_migrations_are_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(web, "check_database", lambda: _state("f07d11135acb"))
    r = TestClient(web.app).get("/healthz")
    assert r.status_code == 503
    assert r.json()["status"] == "migrations pending"


def test_unhealthy_when_the_database_is_down(monkeypatch: pytest.MonkeyPatch) -> None:
    def down() -> web.MigrationState:
        raise ConnectionError("no route")

    monkeypatch.setattr(web, "check_database", down)
    r = TestClient(web.app).get("/healthz")
    assert r.status_code == 503
    assert "no route" not in r.text  # no internals leak from the health check
