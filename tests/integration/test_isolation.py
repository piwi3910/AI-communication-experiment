"""Agent credentials cannot reach hidden tasks, answers or scores; only the evaluator
writes scores. Each test acts as a role with SET ROLE, which drops superuser rights."""

import uuid
from collections.abc import Iterator

import pytest
from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import DBAPIError

pytestmark = pytest.mark.integration

REPRO = (  # a complete (if minimal) reproducibility record, as the constraint requires
    '{"config_hash": "h", "models": {}, "seeds": {}, "hardware": {}, "protocol": {}, "task": {}}'
)
HIDDEN = ("tasks", "task_answers", "scores", "evaluations", "metrics", "episodes")
AGENT_ALLOWED_READ = {
    "protocol_versions",
    "artifacts",
    "messages",
    "proposals",
    "negotiations",
    "protocol_events",
    "active_protocols",
    "populations",
    "approved_feedback",
}
# Column grants only: an agent may see who is in its population, nothing else.
AGENT_ALLOWED_COLUMNS = {("agents", "id"), ("agents", "population_id"), ("agents", "role")}


@pytest.fixture
def seeded(migrated_engine: Engine) -> Engine:
    """One run with a test-split task, its answer and an episode."""
    with migrated_engine.begin() as c:
        exp, run, task, ep = (uuid.uuid4() for _ in range(4))
        c.execute(
            text(
                "insert into experiments (id, name, config, config_hash) "
                "values (:i, 'x', '{}', 'h')"
            ),
            {"i": exp},
        )
        c.execute(
            text(
                "insert into runs (id, experiment_id, arm, seed, config_hash, "
                "idempotency_key) values (:i, :e, 'A', 1, 'h', :k)"
            ),
            {"i": run, "e": exp, "k": uuid.uuid4().hex},
        )
        c.execute(
            text(
                "insert into tasks (id, family, generator_version, seed, split, "
                "sender_view, receiver_view) values (:i, 'referential', "
                "'referential-2', 1, 'test', '{}', '{}')"
            ),
            {"i": task},
        )
        c.execute(
            text('insert into task_answers (task_id, answer) values (:t, \'{"id": "obj-1"}\')'),
            {"t": task},
        )
        c.execute(
            text(
                "insert into episodes (id, run_id, task_id, action, repro) "
                'values (:i, :r, :t, \'{"id": "obj-1"}\', :repro)'
            ),
            {"i": ep, "r": run, "t": task, "repro": REPRO},
        )
    return migrated_engine


def _as(engine: Engine, role: str) -> Iterator[Connection]:
    with engine.connect() as c:
        c.execute(text(f"SET ROLE {role}"))
        yield c
        c.rollback()


def _denied(c: Connection, sql: str) -> bool:
    try:
        with c.begin_nested():
            c.execute(text(sql))
    except DBAPIError as e:
        return "permission denied" in str(e) or "only the evaluator" in str(e)
    return False


@pytest.mark.parametrize("table", HIDDEN)
def test_agent_credentials_cannot_read_hidden_tables(seeded: Engine, table: str) -> None:
    for c in _as(seeded, "ace_agent"):
        assert _denied(c, f"select * from {table}")


@pytest.mark.parametrize(
    "sql",
    [
        "update runs set status = 'succeeded'",
        "update experiments set config = '{\"budgets\": {}}'",
        "insert into scores (episode_id, success, accuracy, fields, scorer) "
        "select id, true, 1, '{}', 'agent' from episodes",
        "insert into metrics (run_id, name, value, unit, provenance) "
        "select id, 'success', 1, 'bool', 'measured' from runs",
        "update protocol_versions set status = 'active'",
        "delete from messages",
    ],
)
def test_agent_credentials_cannot_change_scoring_or_budgets(seeded: Engine, sql: str) -> None:
    for c in _as(seeded, "ace_agent"):
        assert _denied(c, sql)


def test_agent_privileges_are_exactly_the_allow_list(seeded: Engine) -> None:
    """A new table must be granted to agents deliberately, never by accident."""
    with seeded.connect() as c:
        readable = set(
            c.scalars(
                text(
                    "select table_name from information_schema.role_table_grants "
                    "where grantee = 'ace_agent' and privilege_type = 'SELECT' "
                    "and table_schema = current_schema()"
                )
            )
        )
        writable = set(
            c.scalars(
                text(
                    "select table_name from information_schema.role_table_grants "
                    "where grantee = 'ace_agent' and privilege_type in ('UPDATE', 'DELETE', "
                    "'TRUNCATE') and table_schema = current_schema()"
                )
            )
        )
    assert readable == AGENT_ALLOWED_READ
    with seeded.connect() as c:
        columns = {
            tuple(r)
            for r in c.execute(
                text(
                    "select table_name, column_name from information_schema.column_privileges "
                    "where grantee = 'ace_agent' and privilege_type = 'SELECT' "
                    "and table_schema = current_schema() and table_name <> all(:tables)"
                ),
                {"tables": list(AGENT_ALLOWED_READ)},
            )
        }
    assert columns == AGENT_ALLOWED_COLUMNS
    assert writable == set()


def test_the_evaluator_reads_answers_and_writes_scores(seeded: Engine) -> None:
    from sqlalchemy.orm import Session

    from ace.evaluator.service import score_episode

    for c in _as(seeded, "ace_evaluator"):
        assert c.execute(text("select count(*) from task_answers")).scalar_one() == 1
        ep = c.execute(text("select id from episodes")).scalar_one()
        with Session(bind=c) as s:
            assert score_episode(s, ep).success
            s.flush()
        assert c.execute(text("select count(*) from scores")).scalar_one() == 1


def test_no_other_role_writes_scores_even_with_table_rights(seeded: Engine) -> None:
    with seeded.begin() as c:  # a controller-like role given full rights on scores
        c.execute(
            text(
                "grant usage on schema "
                + c.execute(text("select quote_ident(current_schema())")).scalar_one()
                + " to ace_test_controller"
            )
        )
        c.execute(text("grant all on scores, episodes to ace_test_controller"))
    for c in _as(seeded, "ace_test_controller"):
        assert _denied(
            c,
            "insert into scores (episode_id, success, accuracy, fields, scorer) "
            "select id, true, 1, '{}', 'controller' from episodes",
        )
