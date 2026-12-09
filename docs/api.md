# REST API

The app serves the API under `/api`. The OpenAPI spec is at `/openapi.json`, with the interactive docs at `/docs`. A copy is committed in [`openapi.json`](openapi.json), and a test keeps the copy current: after changing the API, run `uv run ace openapi > docs/openapi.json`, then apply the repository formatter (`procoder format`).

## Credentials

Every endpoint needs `Authorization: Bearer <token>`. There are three tokens, one per role. They live in the Secret `ace-env` (`deploy/kw/secrets.sh` generates them once and keeps them on refresh):

| Token                 | Role      | Reaches                                                                        |
| --------------------- | --------- | ------------------------------------------------------------------------------ |
| `ACE_ADMIN_TOKEN`     | operator  | experiments, runs, traces, lineage, comparisons, exports, reports, evaluations |
| `ACE_EVALUATOR_TOKEN` | evaluator | `/api/evaluations` only                                                        |
| `ACE_AGENT_TOKEN`     | agent     | `/api/agent/...` only                                                          |

An agent token is refused (403) by every operator and evaluator endpoint, and operator and evaluator tokens are refused by agent views. A test checks every operation in the spec. Agent views never return scores, answers, evaluations or traces. A role whose token is unset cannot be used.

To read the operator token:

```sh
kubectl --context kw -n ace get secret ace-env -o jsonpath='{.data.ACE_ADMIN_TOKEN}' | base64 -d
```

## Operations

| Method and path                                   | What                                                                  |
| ------------------------------------------------- | --------------------------------------------------------------------- |
| `GET /api/experiments`, `POST /api/experiments`   | List experiments, or register one from a config (validated)           |
| `GET /api/experiments/{id}`                       | Config, runs (label, arm, seed, status), populations                  |
| `GET /api/experiments/{id}/comparison`            | Per-arm summary with confidence intervals, paired differences, Pareto |
| `GET /api/experiments/{id}/export.csv` / `.jsonl` | One row per episode: score, every metric, reproducibility metadata    |
| `GET /api/experiments/{id}/report.md`             | Markdown research report (labelled synthetic for mock models)         |
| `GET /api/runs/{id}`                              | Status, episodes and evolution generations                            |
| `GET /api/episodes/{id}/trace`                    | Messages raw (with byte counts) and as decoded for the receiver       |
| `POST /api/episodes/{id}/replay`                  | Replays the episode from its trace and reports whether it is faithful |
| `GET /api/populations/{id}/lineage`               | Every protocol version with parent, status and evaluation decision    |
| `GET /api/protocols/{id}`                         | Source and unified diff against its parent                            |
| `GET /api/evaluations?population_id=`             | Evaluation records with evidence (evaluator and operators)            |
| `GET /api/agent/protocols/{hash}?population_id=`  | The agent-scoped protocol view                                        |

The same report and exports are available offline: `ace report EXPERIMENT_ID` and `ace export EXPERIMENT_ID --format csv|jsonl`, both using `ACE_DATABASE_URL`.

## Artifacts

When `ACE_DATABASE_URL` is set, artifacts (traces, codec sources, frames) are stored in the table `artifact_blobs`. The table is content-addressed and immutable, enforced by a trigger, so traces from Jobs on kw are readable by the app. Without a database URL, artifacts go to a local `FileStore`.
