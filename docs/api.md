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

| Method and path                                   | What                                                                                                                                                                                                                    |
| ------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `GET /api/experiments`, `POST /api/experiments`   | List experiments, or register one from a config (validated)                                                                                                                                                             |
| `GET /api/experiments/{id}`                       | Config, runs (label, arm, seed, status), populations                                                                                                                                                                    |
| `GET /api/experiments/{id}/comparison`            | Per-arm summary with confidence intervals, paired differences, Pareto                                                                                                                                                   |
| `GET /api/experiments/{id}/export.csv` / `.jsonl` | One row per episode: score, every metric, reproducibility metadata                                                                                                                                                      |
| `GET /api/experiments/{id}/report.md`             | Markdown research report (labelled synthetic for mock models)                                                                                                                                                           |
| `POST /api/experiments/launch`                    | Register an experiment and queue one run per arm label and seed (body: `config`, optional `labels`, `limit`, `split`)                                                                                                   |
| `POST /api/experiments/{id}/variants`             | Queue probe (`probes: ["corrupt:0.05", "version_mismatch"]`) and final-test (`final_test: true`) variants of the finished runs; the final test freezes them                                                             |
| `GET /api/approvals`                              | Evaluations held for an operator (`promotion.manual_approval`), with the evaluator's evidence. Operators only                                                                                                           |
| `POST /api/evaluations/{id}/decision`             | `{"decision": "approve" or "decline", "note"}`: records the operator's decision, then the evaluator applies it in its own transaction (activates or rejects). Operators only                                            |
| `GET /api/experiments/{id}/progress`              | Per run: status, episodes done of planned, latest generation                                                                                                                                                            |
| `GET /api/experiments/{id}/events`                | Server-sent `progress` events whenever a run changes; `done` when all finish                                                                                                                                            |
| `POST /api/runs/{id}/pause` / `resume` / `cancel` | Takes effect between episodes or generations; recorded as run events                                                                                                                                                    |
| `POST /api/experiments/{id}/control/{action}`     | `pause`, `resume`, `cancel` or `retry` every run of the experiment it applies to (unfinished runs; held runs; failed runs). Returns `{"runs", "statuses"}`                                                              |
| `GET /api/experiments/{id}/messages`              | Newest messages first (`limit` ≤ 200, optional `since`): run label and seed, codec, raw and wire bytes, what the sender meant, and the wire (text, or the frame in hex). A message appears once its episode is recorded |
| `POST /api/runs/{id}/retry`                       | Queue a failed run again: it resumes without repeating recorded tasks, and the previous error is kept in a `submitted` event                                                                                            |
| `GET /api/runs/{id}/events`                       | The run's append-only event log (submitted, pause, resume, cancel, episode, generation, finished)                                                                                                                       |
| `GET /api/runs/{id}`                              | Status, episodes and evolution generations                                                                                                                                                                              |
| `GET /api/episodes/{id}/trace`                    | Messages raw (with byte counts) and as decoded for the receiver                                                                                                                                                         |
| `POST /api/episodes/{id}/replay`                  | Replays the episode from its trace and reports whether it is faithful                                                                                                                                                   |
| `GET /api/populations/{id}/lineage`               | Every protocol version with parent, status and evaluation decision                                                                                                                                                      |
| `GET /api/protocols/{id}`                         | Source and unified diff against its parent                                                                                                                                                                              |
| `GET /api/evaluations?population_id=`             | Evaluation records with evidence (evaluator and operators)                                                                                                                                                              |
| `GET /api/agent/protocols/{hash}?population_id=`  | The agent-scoped protocol view                                                                                                                                                                                          |

The same report and exports are available offline: `ace report EXPERIMENT_ID` and `ace export EXPERIMENT_ID --format csv|jsonl`, both using `ACE_DATABASE_URL`.

## Artifacts

When `ACE_DATABASE_URL` is set, artifacts (traces, codec sources, frames) are stored in the table `artifact_blobs`. The table is content-addressed and immutable, enforced by a trigger, so traces from Jobs on kw are readable by the app. Without a database URL, artifacts go to a local `FileStore`.

## Launched runs

A launch registers the experiment and creates the matched task set once (tasks and their separately stored answers). It then queues one run per arm label and seed, each with a `plan` naming its tasks. The `ace-worker` Deployment executes queued runs one at a time:

- Arms E and F first evolve their protocol under the run, so its generations show live.
- Each episode is recorded and scored by the evaluator as soon as it ends.
- Each run gets the configured budget.
- If a worker stops heartbeating, its run is requeued, or failed after three attempts.

## Variants: generalization and robustness

`POST /api/experiments/{id}/variants` queues one variant per finished run of the experiment. Arms E and F reuse the protocol their run evolved, and nothing evolves again.

- **Final test** (`final_test: true`): freezes each base run, then plays the sealed test split once. The evaluator opens the test split only for frozen runs. For referential tasks the test split includes held-out attribute combinations. The report's **Generalization** section sets validation accuracy beside test in-distribution and test held-out accuracy.
- **Observer** (`observer_examples: K`): a third agent reads each run's messages. It learns from the first K, with what their sender described, decodes the rest, and the evaluator scores it like a receiver. The report's **Observer** section compares it with the arm's own receiver. A and C are the readable controls (`ace.observer` lists what the observer may see).
- **Transfer** (`transfer: [["sender-model", "receiver-model"], ...]`, optional `models` to add endpoints): hands each run's protocol to new agents (fresh population and memory) on that model pair and replays the run's tasks. For E, F and G the agents get the protocol package (source, schema and dictionary), whose bytes are charged as setup. The report's **Transfer** section gives, per arm and model pair, accuracy and its difference from the run, onboarding bytes and onboarding tokens per seed, and the per-episode token difference.
- **Probes** (`ace.probes`):
  - `corrupt:<rate>` flips that share of the transmitted bytes, at least one.
  - `version_mismatch` makes the receiver run another protocol version. Arm C swaps msgpack and CBOR. Arms E and F decode with the parent version or the reference codec. Only arms C, E and F are probed this way.
  - A probed episode replays its clean twin (same task and seed). The report's **Robustness** section pairs the two: the accuracy difference with intervals over pairs and over seeds, and how often the receiver could not decode at all.

`limit` caps the final test's tasks. Replaying variants (probes, observer and transfer) play only the first `limit` of their base run's tasks, so they stay paired with it.

If a run's worker dies, the run is requeued and resumes. It skips the tasks it already recorded, and arms E and F keep the protocol their evolution promoted before the interruption, logged as a `resumed` event.
