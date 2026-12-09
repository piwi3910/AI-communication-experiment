#!/usr/bin/env bash
# Run one ace CLI command as a Kubernetes Job on kw, with the app's Secret (model
# key, database and evaluator URLs) and a scratch volume at /work, then print its
# logs. The key stays in the Secret; it never passes through this machine.
#   deploy/kw/run-job.sh IMAGE matched examples/qwen-matched-m5.yaml --limit 10 --out /work
set -euo pipefail
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
source "$here/kw.env"
image="${1:?usage: run-job.sh IMAGE ACE-ARGS...}"
shift
name="ace-run-$(date +%Y%m%d-%H%M%S)"
args=$(printf '"%s",' "$@")
kubectl --context "$KW_CONTEXT" apply -f - <<YAML
apiVersion: batch/v1
kind: Job
metadata:
  name: $name
  namespace: $KW_NAMESPACE
  labels: { app.kubernetes.io/name: ace-run }
spec:
  backoffLimit: 0
  ttlSecondsAfterFinished: 604800
  activeDeadlineSeconds: ${ACE_JOB_DEADLINE:-7200}
  template:
    metadata:
      labels: { app.kubernetes.io/name: ace-run }
    spec:
      restartPolicy: Never
      securityContext:
        runAsNonRoot: true
        runAsUser: 10001
        seccompProfile: { type: RuntimeDefault }
      volumes: [{ name: work, emptyDir: {} }, { name: tmp, emptyDir: {} }]
      containers:
        - name: ace
          image: $image
          command: ["ace"]
          args: [${args%,}]
          envFrom: [{ secretRef: { name: ace-env } }]
          securityContext:
            allowPrivilegeEscalation: false
            readOnlyRootFilesystem: true
            capabilities: { drop: ["ALL"] }
          volumeMounts: [{ name: work, mountPath: /work }, { name: tmp, mountPath: /tmp }]
          resources:
            requests: { cpu: 500m, memory: 512Mi }
            limits: { memory: 2Gi }
YAML
echo "job $name" >&2
k() { kubectl --context "$KW_CONTEXT" -n "$KW_NAMESPACE" "$@"; }
until [ -n "$(k get "job/$name" -o jsonpath='{.status.succeeded}{.status.failed}')" ]; do
	sleep 10
done
k logs "job/$name"
k get "job/$name" -o jsonpath='{.status.succeeded}' | grep -q 1
