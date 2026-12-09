# Deploying ace to kw

Everything runs on the kw cluster (ACE-ADR-5). In order:

1. `deploy/kw/roles.sh`: makes sure the database roles `ace_agent` and `ace_evaluator` exist on shared-pg as CNPG managed roles, with generated passwords in Secrets `ace-agent-pg` and `ace-evaluator-pg`. The migration that isolates the evaluator grants to these roles and refuses to run without them.
2. `deploy/kw/secrets.sh`: writes Secret `ace-env` in namespace `ace` with `ACE_DATABASE_URL` (role `ace`, the owner), `ACE_EVALUATOR_DATABASE_URL` (role `ace_evaluator`) and `FASTLLM_API_KEY` (from the macOS keychain). Nothing is printed or committed.
3. `deploy/kw/build.sh [tag]`: builds the image on kw's BuildKit and pushes it to Ant; prints the image to deploy.
4. `deploy/kw/apply.sh IMAGE`: applies `manifests.yaml`; migrations run in an init container; waits for the rollout.

`https://ace.kw.watteel.lab/healthz` is healthy only when the schema is at the newest migration.

## Database roles

| Role            | Used by                       | Can                                                                                |
| --------------- | ----------------------------- | ---------------------------------------------------------------------------------- |
| `ace`           | controller, migrations        | owns the schema; cannot write scores or evaluations (trigger)                      |
| `ace_evaluator` | the evaluator                 | reads tasks, answers, episodes, messages; alone writes scores and evaluations      |
| `ace_agent`     | agent-facing services (later) | reads protocols and artifacts; reads and adds messages, proposals and negotiations |
