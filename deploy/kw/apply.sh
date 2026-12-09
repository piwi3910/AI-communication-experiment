#!/usr/bin/env bash
# Apply the manifests with the given image and wait for the rollout.
#   deploy/kw/apply.sh ant.kw.watteel.lab/oci-hosted/piwi3910/ace:<tag>
set -euo pipefail
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
source "$here/kw.env"
image="${1:?usage: apply.sh IMAGE}"
sed "s#image: IMAGE#image: $image#" "$here/manifests.yaml" | kubectl --context "$KW_CONTEXT" apply -f -
kubectl --context "$KW_CONTEXT" -n "$KW_NAMESPACE" rollout status deploy/ace --timeout=300s
kubectl --context "$KW_CONTEXT" -n "$KW_NAMESPACE" rollout status deploy/ace-worker --timeout=300s
