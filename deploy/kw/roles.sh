#!/usr/bin/env bash
# Ensure the database roles ace_agent and ace_evaluator exist on shared-pg, as CNPG
# managed roles with generated passwords in Secrets ace-agent-pg / ace-evaluator-pg
# (namespace shared-pg). Idempotent; prints no secret. Run before migrating to
# c4e8a1f6d3b2, which grants to these roles and refuses to run without them.
set -euo pipefail
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
source "$here/kw.env"
python3 - "$KW_CONTEXT" <<'PY'
import json, secrets, subprocess, sys
ctx = sys.argv[1]
def kc(*a, input=None):
    return subprocess.run(["kubectl", "--context", ctx, "-n", "shared-pg", *a],
                          input=input, capture_output=True, text=True)
roles = {"ace_agent": "ace-agent-pg", "ace_evaluator": "ace-evaluator-pg"}
for role, secret in roles.items():
    if kc("get", "secret", secret).returncode != 0:
        body = {"apiVersion": "v1", "kind": "Secret", "type": "kubernetes.io/basic-auth",
                "metadata": {"name": secret, "namespace": "shared-pg",
                             "labels": {"cnpg.io/reload": "true"}},
                "stringData": {"username": role, "password": secrets.token_urlsafe(32)}}
        r = kc("apply", "-f", "-", input=json.dumps(body))
        if r.returncode: sys.exit(f"could not create {secret}: {r.stderr.strip()}")
        print(f"created secret {secret}")
cluster = json.loads(kc("get", "cluster", "shared-pg", "-o", "json").stdout)
have = {r["name"] for r in cluster["spec"].get("managed", {}).get("roles", [])}
patch = [{"op": "add", "path": "/spec/managed/roles/-",
          "value": {"name": role, "ensure": "present", "login": True, "inherit": True,
                    "connectionLimit": -1, "passwordSecret": {"name": secret}}}
         for role, secret in roles.items() if role not in have]
if patch:
    r = kc("patch", "cluster", "shared-pg", "--type=json", "-p", json.dumps(patch))
    if r.returncode: sys.exit(f"could not add managed roles: {r.stderr.strip()}")
print("managed roles present:", ", ".join(roles))
PY
