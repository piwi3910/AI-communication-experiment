# AGENTS.md

This file provides guidance to AI coding agents working with code in this repository.

## Current state

Milestone 1 (the scaffold) is in progress. `emergent-communication-research.md` is the full brief: read it before doing anything here. It is the spec, and it defines the milestones and the acceptance criteria for each. The backlog, sprints and decision records live in the Orbit project ACE, worked through procoder.

## Commands

The project is a uv-managed Python 3.13 package (`src/ace`, tests in `tests/`).

- `make setup`: `uv sync`, which creates `.venv` and installs everything.
- `make lint`: `ruff check`, `ruff format --check` and `mypy` (strict). It exits non-zero on any finding.
- `make format`: apply ruff formatting and safe fixes.
- `make test`: the full pytest suite. Integration tests (marked `integration`) run only when `ACE_TEST_DATABASE_URL` is set; each migrates a throwaway schema and drops it. CI sets it to a PostgreSQL service. Locally, port-forward shared-pg and add `?gssencmode=disable` to the URL.
- Migrations: Alembic, configured in `alembic.ini` with scripts in `src/ace/db/migrations`. The URL comes from `ACE_DATABASE_URL`: `uv run alembic upgrade head`; new revision: `uv run alembic revision --autogenerate -m "..."`.
- `make check`: lint, then test.
- One test: `uv run pytest tests/test_cli.py::test_version_prints_package_version`.
- The CLI: `uv run ace --help`.
- Deploy to kw: `deploy/kw/secrets.sh` (refreshes Secret `ace-env` out of band), `deploy/kw/build.sh [tag]` (prints the image), `deploy/kw/apply.sh IMAGE`. The app is at `https://ace.kw.watteel.lab`; `/healthz` is healthy only when the schema is at the newest migration.

## What is being built

The project is a research platform. It tests whether frozen LLM agents (no weight changes) can evolve a shared communication protocol through tools: dictionaries, grammars and executable codecs. The protocol that evolves is the thing being studied. The goal is not a chatbot or a compression library.

Stack, decided 2026-12-09. This overrides the brief's Go, React and WebAssembly defaults; the reasons are in Orbit decision records ACE-ADR-1 to ACE-ADR-5.

- **Everything is Python:** controller, agent runtime, evaluator, MCP service, CLI and analysis (pandas and scipy for the statistics).
- **Dashboard:** FastAPI + HTMX, served by the same app as the REST API, with Plotly charts.
- **Metadata:** PostgreSQL.
- **Artifacts:** content-addressed immutable storage.
- **Codecs:** agents write them in Python. They run in a hardened container or gVisor sandbox with wall-clock, memory and output limits and no network, filesystem or secrets. The limits are wall-clock, not a deterministic step count, so record codec timeouts as a reproducibility limitation.
- **Models:** Qwen through the fastllm proxy's OpenAI-compatible gateway (`http://192.168.10.125/v1`, bearer key required). Never call the DGX Spark directly. `fastllm.kw.watteel.lab` is the proxy's admin API, not the gateway.
- **Hosting:** the kw Kubernetes cluster (`kubectl --context kw`), never local Docker (ACE-ADR-5). The app runs in namespace `ace`. PostgreSQL is database `ace` (role `ace`) on the shared CloudNativePG cluster `shared-pg`, with credentials in the Secret `ace-pg` in namespace `shared-pg`. Images are built on the cluster's BuildKit, pushed to Ant at `ant.azrty.com/oci-hosted/azrtydxb` and pulled on kw as `ant.kw.watteel.lab/oci-hosted/azrtydxb`; never use the Nexus registry. From the Mac, reach cluster services with `kubectl port-forward`; unit tests need none of them.

The seven components and how they relate:

- **Experiment controller:** deterministic tasks, seeds, budgets, scheduling.
- **Agent runtime:** isolated contexts, model adapters, scoped memory.
- **MCP communication service:** the agent-facing tools (`send_message`, `propose_protocol`, `negotiate_protocol`, `request_promotion` and the rest, listed in the brief).
- **Protocol registry:** immutable versions with parent hashes and lineage.
- **Codec sandbox:** runs untrusted, agent-written encode/decode code.
- **Independent evaluator:** holds the hidden tasks and answers, and alone controls promotion.
- **Dashboard and CLI.**

## Invariants that must not be broken

These rules keep the experiment scientifically valid. Breaking one invalidates the results, even if every test passes.

- **Agents cannot reach the evaluator.** Agents never read hidden tasks or answers, and never modify scoring, sandbox permissions or budgets. Agent credentials are separate from administrator and evaluator credentials.
- **Proposals never activate themselves.** `propose_protocol` only registers an immutable candidate. Promotion happens only through the evaluator, transactionally, with rollback to a known-good version.
- **The sandbox has no ambient capabilities.** No network, filesystem, secrets, subprocesses or shared state across agents. Time, memory and output-size limits are enforced. Decompression bombs and malformed input are rejected.
- **No hidden side channels.** Agents must not communicate through filenames, timing, logs, shared storage or evaluator feedback. Document any residual channels.
- **Measurement is honest.** Results are never fabricated, and simulated measurements never stand in for real ones. Metrics that are unavailable are marked missing. Provider-reported tokens are kept separate from estimates. Any report built from mock runs is labeled synthetic.
- **Experimental arms are matched.** Arms A–G use identical tasks, models, budgets and seeds. The final test set is kept apart from repeated promotion decisions.
- **Every cost is counted.** Dictionary, state, setup and negotiation bytes count toward the results.

## How to work

- Implement milestone by milestone (1 → 7), with tests. Meet each milestone's acceptance criteria before starting the next.
- Prefer a minimal end-to-end experiment that is scientifically valid over breadth of features.
- Keep the deliverables the brief asks for current as they are built: the research log, the decision log, the threat model, the MCP tool spec, the protocol ABI and the outstanding limitations.
- External services (Postgres, model endpoints) must stay optional for the mock tests. A deterministic mock model has to run a full episode on a fresh checkout.
