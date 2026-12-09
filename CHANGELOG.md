# Changelog

All notable changes to this project are recorded here.

## Unreleased

- Python 3.13 project scaffold managed with uv: the `ace` package and CLI, ruff, mypy (strict) and pytest, with Makefile targets for setup, lint, format and test.
- The experiment entities (experiments, runs, populations, agents, tasks with answers kept apart, episodes, messages, protocol versions, proposals, negotiations, evaluations, metrics, artifacts) as SQLAlchemy models with an Alembic migration. Artifacts are referenced by SHA-256 hash only, and a missing metric is NULL with provenance `missing`, never zero.
- A content-addressed artifact store: `FileStore` keeps artifacts as read-only files named by their SHA-256, stores identical bytes once, never overwrites, and refuses bytes that no longer match their hash on read. `ArtifactStore` is the interface for object storage later.
- Typed experiment configuration (`ace.config`): YAML validated by pydantic with unknown fields rejected and every error naming its field; all four budgets required; secrets referenced by environment variable name only. The resolved config and its SHA-256 are stored on the experiment and each run. Example configs in `examples/`.
- Model adapters (`ace.models`): one interface for an OpenAI-compatible endpoint (the fastllm gateway) and a deterministic mock. Each reply carries a call record (requested and served model, quantization, decoding parameters, seed, latency) and token usage marked provider-reported or estimated, with reasoning tokens kept separate. The key is read from the environment variable the config names and appears only in the Authorization header.
- Agent runtime (`ace.agents`): each agent has its own role prompt, context and tool instances, and runs a tool-call loop under token, time and step budgets, reporting why it stopped. Persistent JSON memory is scoped to one agent in one experiment.
- `ace run CONFIG`: runs one arm-A referential episode end to end (the sender alone sees the target; the receiver alone chooses among candidates with random ids) with the mock or a real model, prints the result, and records it under `.ace/` and, when `ACE_DATABASE_URL` is set, in PostgreSQL: experiment, run with config hash, agents, task and its separate answer, episode, messages, artifacts and metrics.
- Research documents: `docs/research-log.md` (dated entries, first entry 2026-12-09), `docs/limitations.md` (residual side channels and open limitations), `docs/decisions.md` (index of ACE-ADR-1 to 5) and the brief-reading assumptions in `docs/assumptions.md`.
- The web app (FastAPI) with `/healthz`, healthy only when the database is at the newest migration; a Dockerfile; and `deploy/kw/` scripts and manifests that build on kw BuildKit, push to Ant, run migrations in an init container and serve at `https://ace.kw.watteel.lab`.
- Seeded referential-game generator (`ace.tasks.ReferentialGenerator`, version `referential-2`): four attributes, random candidate ids, held-out combinations excludable, output pinned per version by a golden hash. The episode and recording now take the task family and generator version from the task.
- Structured record reconstruction generator (`ace.tasks.RecordGenerator`, version `record-1`, default `shipment` schema of eight typed fields) and the evaluator's field-by-field scoring (`ace.evaluator.scoring`); episodes now score through the evaluator.
