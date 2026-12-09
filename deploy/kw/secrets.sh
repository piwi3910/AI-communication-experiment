#!/usr/bin/env bash
# Create or refresh the app's Secret `ace-env` in namespace ace, out of band:
#   ACE_DATABASE_URL from shared-pg's Secret ace-pg,
#   FASTLLM_API_KEY from the macOS keychain.
# Nothing is printed and nothing is written to the repository.
set -euo pipefail
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
source "$here/kw.env"
python3 - "$KW_CONTEXT" "$KW_NAMESPACE" <<'PY' | kubectl --context "$KW_CONTEXT" apply -f - >/dev/null
import base64, json, subprocess, sys, urllib.parse
ctx, ns = sys.argv[1], sys.argv[2]
def kc(*a): return subprocess.check_output(["kubectl", "--context", ctx, *a])
pg = json.loads(kc("-n", "shared-pg", "get", "secret", "ace-pg", "-o", "json"))["data"]
user = base64.b64decode(pg["username"]).decode()
password = urllib.parse.quote(base64.b64decode(pg["password"]).decode(), safe="")
key = subprocess.check_output(
    ["security", "find-generic-password", "-s", "fastllm", "-a", "ai-communication-experiment", "-w"]
).decode().strip()
print(json.dumps({
    "apiVersion": "v1", "kind": "Secret", "type": "Opaque",
    "metadata": {"name": "ace-env", "namespace": ns},
    "stringData": {
        "ACE_DATABASE_URL": f"postgresql+psycopg://{user}:{password}@shared-pg-rw.shared-pg.svc:5432/ace",
        "FASTLLM_API_KEY": key,
    },
}))
PY
echo "secret ace-env applied in namespace $KW_NAMESPACE"
