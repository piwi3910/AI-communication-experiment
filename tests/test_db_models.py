"""Schema rules that hold without a database."""

from sqlalchemy import ForeignKey

from ace.db.models import Base

ENTITY_TABLES = {
    "experiments",
    "runs",
    "populations",
    "agents",
    "tasks",
    "episodes",
    "messages",
    "protocol_versions",
    "proposals",
    "negotiations",
    "evaluations",
    "metrics",
    "artifacts",
}


def test_every_brief_entity_has_a_table() -> None:
    assert set(Base.metadata.tables) >= ENTITY_TABLES


def test_hidden_answers_are_kept_apart_from_tasks() -> None:
    tasks = Base.metadata.tables["tasks"]
    assert "answer" not in tasks.columns
    assert "task_answers" in Base.metadata.tables


def test_artifact_references_are_content_hashes() -> None:
    artifact_columns = [
        column
        for table in Base.metadata.tables.values()
        for column in table.columns
        if "artifact" in column.name
    ]
    assert artifact_columns, "expected tables to reference artifacts"
    for column in artifact_columns:
        targets = {fk.target_fullname for fk in column.foreign_keys}
        assert targets == {"artifacts.hash"}, f"{column.table.name}.{column.name}"
        assert column.type.length == 64  # type: ignore[attr-defined]


def test_no_row_stores_a_path_or_url() -> None:
    for table in Base.metadata.tables.values():
        for column in table.columns:
            assert "path" not in column.name, f"{table.name}.{column.name}"
            assert "url" not in column.name, f"{table.name}.{column.name}"


def test_foreign_key_type_is_used() -> None:
    # Guards the helper: a refactor dropping ForeignKey from _artifact() fails here.
    column = Base.metadata.tables["messages"].columns["payload_artifact_hash"]
    assert any(isinstance(fk, ForeignKey) for fk in column.foreign_keys)
