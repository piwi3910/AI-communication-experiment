#!/usr/bin/env bash
# Build the image on kw's BuildKit and push it to Ant. Prints the image reference
# to deploy. Push credentials come from your `docker login ant.azrty.com`.
set -euo pipefail
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
source "$here/kw.env"
tag="${1:-$(git -C "$here" rev-parse --short HEAD)}"
certs="$(mktemp -d)"
trap 'rm -rf -- "$certs"' EXIT
for key in ca.crt tls.crt tls.key; do
  kubectl --context "$KW_CONTEXT" -n buildkit get secret buildkit-client-tls \
    -o "jsonpath={.data.${key/./\\.}}" | base64 -d > "$certs/$key"
done
buildctl --addr "$KW_BUILDKIT_ADDR" \
  --tlscacert "$certs/ca.crt" --tlscert "$certs/tls.crt" --tlskey "$certs/tls.key" \
  build --frontend dockerfile.v0 --local context="$here/../.." --local dockerfile="$here/../.." \
  --opt platform=linux/arm64 \
  --output "type=image,name=$KW_REGISTRY_PUSH/ace:$tag,push=true"
echo "$KW_REGISTRY_PULL/ace:$tag"
