#!/usr/bin/env bash
# Create or refresh the app's Secret `ace-env` in namespace ace, out of band:
#   ACE_DATABASE_URL from shared-pg's Secret ace-pg,
#   ACE_EVALUATOR_DATABASE_URL from ace-evaluator-pg (role ace_evaluator; deploy/kw/roles.sh),
#   ACE_AGENT_DATABASE_URL from ace-agent-pg (role ace_agent: what the agent tools run as),
#   FASTLLM_API_KEY from the macOS keychain,
#   ACE_ADMIN_TOKEN, ACE_EVALUATOR_TOKEN, ACE_AGENT_TOKEN: the REST API's bearer
#   tokens, generated once and kept on refresh (read one with kubectl when needed).
# Nothing is printed and nothing is written to the repository.
set -euo pipefail
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
source "$here/kw.env"
python3 - "$KW_CONTEXT" "$KW_NAMESPACE" <<'PY' | kubectl --context "$KW_CONTEXT" apply -f - >/dev/null
import base64, json, secrets, subprocess, sys, urllib.parse
ctx, ns = sys.argv[1], sys.argv[2]
def kc(*a): return subprocess.check_output(["kubectl", "--context", ctx, *a])
def url(secret):
    pg = json.loads(kc("-n", "shared-pg", "get", "secret", secret, "-o", "json"))["data"]
    user = base64.b64decode(pg["username"]).decode()
    password = urllib.parse.quote(base64.b64decode(pg["password"]).decode(), safe="")
    return f"postgresql+psycopg://{user}:{password}@shared-pg-rw.shared-pg.svc:5432/ace"
key = subprocess.check_output(
    ["security", "find-generic-password", "-s", "fastllm", "-a", "ai-communication-experiment", "-w"]
).decode().strip()
try:
    current = json.loads(kc("-n", ns, "get", "secret", "ace-env", "-o", "json")).get("data", {})
except subprocess.CalledProcessError:
    current = {}
def token(name):
    old = current.get(name)
    return base64.b64decode(old).decode() if old else secrets.token_urlsafe(32)
print(json.dumps({
    "apiVersion": "v1", "kind": "Secret", "type": "Opaque",
    "metadata": {"name": "ace-env", "namespace": ns},
    "stringData": {
        "ACE_DATABASE_URL": url("ace-pg"),
        "ACE_EVALUATOR_DATABASE_URL": url("ace-evaluator-pg"),
        "ACE_AGENT_DATABASE_URL": url("ace-agent-pg"),
        "FASTLLM_API_KEY": key,
        **{n: token(n) for n in ("ACE_ADMIN_TOKEN", "ACE_EVALUATOR_TOKEN", "ACE_AGENT_TOKEN")},
    },
}))
PY
echo "secret ace-env applied in namespace $KW_NAMESPACE"
