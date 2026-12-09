# Running experiments

How to run a real-model experiment. Every run is bounded by its config's budget and is recorded with provider-reported tokens and full reproducibility metadata. Nothing is simulated: if the gateway or a model does not answer, the run does not start.

## Prerequisites

- **Gateway.** The fastllm gateway at `http://192.168.10.125/v1` and the key in `FASTLLM_API_KEY`. See the README section on the gateway.
- **Database.** For recording, `ACE_DATABASE_URL` (owner role) and `ACE_EVALUATOR_DATABASE_URL` (the evaluator role, which alone scores). Without the evaluator URL, episodes are recorded but unscored.
- **Sandbox.** For codec arms, the WASI runtime: `uv run ace runtime fetch`.

## On kw (recommended)

The cluster holds the key and the database URLs in the Secret `ace-env`, so nothing secret passes through your machine.

```sh
C=$(git rev-parse --short HEAD)
img=$(deploy/kw/build.sh "$C" | tail -1)       # build on kw's BuildKit, push to Ant
deploy/kw/apply.sh "$img"                       # migrate and deploy
deploy/kw/run-job.sh "$img" check examples/qwen-matched-m5.yaml
ACE_JOB_DEADLINE=4000 deploy/kw/run-job.sh "$img" \
  matched examples/qwen-matched-m5.yaml --limit 10 --out /work
```

`run-job.sh` starts a Job with the app's Secret and a `/work` scratch volume, waits for it, and prints its output: the paired report as JSON, with the budget spent and the database experiment id. The Job and its logs are kept for 7 days.

## Queued experiments and variants (the worker pool)

For long experiments, launch them as queued runs instead of a Job. The `ace-worker` Deployment executes one run per arm and seed. A run whose worker dies is requeued and resumes without repeating recorded tasks.

```sh
T=$(kubectl --context kw -n ace get secret ace-env -o jsonpath='{.data.ACE_ADMIN_TOKEN}' | base64 -d)
API=https://ace.kw.watteel.lab/api
# body: {"config": <the YAML as JSON>, "limit": 20}
curl -sk -H "Authorization: Bearer $T" -H 'Content-Type: application/json' \
  --data @launch.json "$API/experiments/launch"
curl -sk -H "Authorization: Bearer $T" "$API/experiments/$ID/progress"
```

Once the base runs have succeeded, queue variants of them (see [api.md](api.md)):

```sh
curl -sk -H "Authorization: Bearer $T" -H 'Content-Type: application/json' "$API/experiments/$ID/variants" \
  --data '{"final_test": true, "limit": 20, "probes": ["version_mismatch", "corrupt:0.05"],
           "observer_examples": 5, "transfer": [["qwen", "qwen"]]}'
curl -sk -H "Authorization: Bearer $T" "$API/experiments/$ID/report.md"
```

The final test freezes the base runs, so queue it only when they are final. The dashboard (`/ui`) shows the same progress live.

## Locally

```sh
export FASTLLM_API_KEY="$(security find-generic-password -s fastllm -a ai-communication-experiment -w)"
uv run ace check examples/qwen-matched-m5.yaml
uv run ace matched examples/qwen-matched-m5.yaml --limit 10 --no-db
```

The 192.168.10.x gateway must be reachable from your machine. With `--no-db` the report is written under `.ace/matched/` only.

## Budgets

`budgets.tokens` and `budgets.wall_clock_seconds` (and `budgets.cost`, when every model has list prices) bound the whole run.

- The run gives each episode its share of what remains.
- It stops between complete task groups once the costliest episode so far no longer fits.
- The report's `budget.stop_reason` says why it stopped.
- The run can overshoot by at most one model call, since an agent checks its cap after each completion.

## What is recorded

Per episode:

- messages with raw, framing, body and wire bytes;
- tokens per role (`tokens.provider.*`, or `tokens.estimated.*` when the provider did not report them);
- model calls, retries and latency;
- cost (missing without prices);
- the evaluator's score;
- arm D notes sizes;
- reproducibility metadata: model, served model, quantization, decoding parameters, seeds, hardware, protocol and task generator version.

## If no endpoint is available

`ace check` names the failing stage (`key`, `gateway`, `listed`, `completion`), and runs refuse to start. Record the blocker in the research log with the check's output. Never substitute mock results: a report built from mock models is marked `synthetic: true`.
