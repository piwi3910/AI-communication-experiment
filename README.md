# Emergent Agent Communication Laboratory

A research platform that tests whether frozen, off-the-shelf LLM agents can evolve a shared communication protocol through tools: dictionaries, grammars and executable codecs, with no change to model weights. The evolving protocol is the subject of study. The full brief is in [emergent-communication-research.md](emergent-communication-research.md).

Work is in progress. Milestones 1 to 4 are done: baselines, the codec sandbox, the agent tools, and protocol evolution demonstrated with scripted agents. Real-model experiments (milestone 5) are being built; nothing here is a research result yet.

## Quick start

Requires [uv](https://docs.astral.sh/uv/). It installs Python 3.13 if needed.

```sh
make setup   # uv sync: create .venv and install everything
make check   # lint (ruff, mypy) and test (pytest)
uv run ace run examples/mock-episode.yaml
```

The last command runs one sender/receiver episode with the deterministic mock model and prints its result as JSON: whether the receiver chose the target, the message with its raw and wire bytes, and token counts marked as estimates. It needs no network or database. The record is written under `.ace/runs/`.

To run the same episode with Qwen3.6 through the fastllm gateway, and to record it in PostgreSQL as well:

```sh
export FASTLLM_API_KEY="$(security find-generic-password -s fastllm -a ai-communication-experiment -w)"
export ACE_DATABASE_URL=postgresql+psycopg://ace:PASSWORD@127.0.0.1:15432/ace?gssencmode=disable  # via kubectl port-forward
uv run ace run examples/baseline-qwen.yaml
```

## Models: the fastllm gateway

Models are reached only through the fastllm proxy's OpenAI-compatible gateway, never the DGX Spark directly (ACE-ADR-4).

| Setting     | Value                                                                                    |
| ----------- | ---------------------------------------------------------------------------------------- |
| Gateway URL | `http://192.168.10.125/v1`, set as `base_url` in the config                              |
| Key         | Bearer key in the environment variable the config names (`api_key_env: FASTLLM_API_KEY`) |
| Model       | `qwen3-6-35b-a3b` (Qwen3.6, NVFP4) for both sender and receiver                          |
| Admin API   | `fastllm.kw.watteel.lab` is the proxy's admin API, not the gateway                       |

Use only Qwen3.6 for now. The gateway also lists `qwen3.5-9b` and embedding models; the experiments do not use them. The key is never written to a config, a log or a prompt. Locally it comes from the keychain:

```sh
export FASTLLM_API_KEY="$(security find-generic-password -s fastllm -a ai-communication-experiment -w)"
uv run ace check examples/baseline-qwen.yaml
```

`ace check` confirms, for each configured model, that its key variable is set, that the gateway answers `GET /models` and lists the model, and that a one-line completion comes back, with its latency. It exits non-zero on any failure and names the stage that failed. `ace run` and `ace matched` run the same check first and refuse to start if it fails (`--skip-check` bypasses it). On kw the key comes from the Secret `ace-env`.

For real-model runs (budgets, the kw Job runner, what gets recorded), see [docs/running-experiments.md](docs/running-experiments.md).

## Matched baselines

`uv run ace matched examples/mock-baselines.yaml` runs every configured arm (control, A, B, and C with and without compression) on the same validation tasks and seeds, pairs the results per task, and writes `outcomes.jsonl` and `report.json` under `.ace/matched/`. With the mock model the report is marked `synthetic`. A matched run refuses to start if the arms differ in tasks, models, budgets or seeds.

## Deployment

The app runs on the kw cluster at `https://ace.kw.watteel.lab` (ACE-ADR-5). See `deploy/kw/`: `secrets.sh` creates the app's Secret from shared-pg and the keychain, `build.sh` builds the image on kw's BuildKit and pushes it to Ant, and `apply.sh IMAGE` deploys it. Migrations run in an init container.

## Development

| Task                | Command                                      |
| ------------------- | -------------------------------------------- |
| Install             | `make setup`                                 |
| Lint and type check | `make lint`                                  |
| Format              | `make format`                                |
| All tests           | `make test`                                  |
| One test            | `uv run pytest tests/test_cli.py::test_name` |

Design decisions are recorded in the Orbit project ACE as decision records (ACE-ADR-1 onward). Assumptions about the model gateway are in [docs/assumptions.md](docs/assumptions.md).
