"""The web app: API and (from milestone 6) dashboard, served by FastAPI.

``/healthz`` is healthy only when the database answers and its schema is at the
newest migration, so a pod is not ready before its migrations have run.
"""

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from fastapi import FastAPI, Response
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import Engine

from ace import __version__, dashboard
from ace.api import router as api_router
from ace.dashboard import router as dashboard_router
from ace.db import database_url


@dataclass(frozen=True)
class MigrationState:
    current: str | None
    head: str

    @property
    def up_to_date(self) -> bool:
        return self.current == self.head


def head_revision() -> str:
    script = ScriptDirectory.from_config(
        Config(
            attributes={},
            ini_section="alembic",
            config_args={"script_location": "ace.db:migrations"},
        )
    )
    head = script.get_current_head()
    assert head is not None
    return head


def migration_state(engine: Engine) -> MigrationState:
    with engine.connect() as conn:
        current = MigrationContext.configure(conn).get_current_revision()
    return MigrationState(current=current, head=head_revision())


@lru_cache(maxsize=1)
def _engine() -> Engine:
    from ace.db import shared_engine

    return shared_engine(database_url())


def check_database() -> MigrationState:
    return migration_state(_engine())


app = FastAPI(title="ace", version=__version__)
app.include_router(api_router)
app.include_router(dashboard_router)
app.mount(
    "/static", StaticFiles(directory=Path(dashboard.__file__).parent / "static"), name="static"
)


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse("/ui")


@app.get("/healthz")
def healthz(response: Response) -> dict[str, object]:
    try:
        state = check_database()
    except Exception as e:
        response.status_code = 503
        return {"status": "unavailable", "error": type(e).__name__}
    if not state.up_to_date:
        response.status_code = 503
        return {"status": "migrations pending", "current": state.current, "head": state.head}
    return {"status": "ok", "version": __version__, "migration": state.current}
