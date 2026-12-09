# Changelog

All notable changes to this project are recorded here.

## Unreleased

- Python 3.13 project scaffold managed with uv: the `ace` package and CLI, ruff, mypy (strict) and pytest, with Makefile targets for setup, lint, format and test.
- The experiment entities (experiments, runs, populations, agents, tasks with answers kept apart, episodes, messages, protocol versions, proposals, negotiations, evaluations, metrics, artifacts) as SQLAlchemy models with an Alembic migration. Artifacts are referenced by SHA-256 hash only, and a missing metric is NULL with provenance `missing`, never zero.
- A content-addressed artifact store: `FileStore` keeps artifacts as read-only files named by their SHA-256, stores identical bytes once, never overwrites, and refuses bytes that no longer match their hash on read. `ArtifactStore` is the interface for object storage later.
