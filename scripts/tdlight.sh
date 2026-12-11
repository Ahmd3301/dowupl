#!/usr/bin/env bash
# Start tdlightbotapi in local mode without docker: pull the image layers from
# Docker Hub and run the binary against the image's own musl loader.
# Usage: tdlight.sh <api_id> <api_hash> <dir> <port>
set -euo pipefail
API_ID="$1"; API_HASH="$2"; DIR="${3:-/tmp/tdlight}"; PORT="${4:-8081}"
REPO=tdlight/tdlightbotapi

TOKEN=$(curl -s "https://auth.docker.io/token?service=registry.docker.io&scope=repository:${REPO}:pull" | jq -r .token)
ACC='application/vnd.oci.image.index.v1+json,application/vnd.docker.distribution.manifest.list.v2+json,application/vnd.oci.image.manifest.v1+json,application/vnd.docker.distribution.manifest.v2+json'
curl -s -H "Authorization: Bearer $TOKEN" -H "Accept: $ACC" "https://registry-1.docker.io/v2/${REPO}/manifests/latest" > /tmp/idx.json
DIGEST=$(jq -r '.manifests[] | select(.platform.architecture=="amd64" and .platform.os=="linux") | .digest' /tmp/idx.json | head -1)
curl -s -H "Authorization: Bearer $TOKEN" -H "Accept: $ACC" "https://registry-1.docker.io/v2/${REPO}/manifests/${DIGEST}" > /tmp/man.json

mkdir -p "$DIR/rootfs" "$DIR/data"
i=0
for D in $(jq -r '.layers[].digest' /tmp/man.json); do
  i=$((i+1))
  curl -sL -H "Authorization: Bearer $TOKEN" "https://registry-1.docker.io/v2/${REPO}/blobs/${D}" -o "$DIR/layer-$i.tgz"
  tar -xzf "$DIR/layer-$i.tgz" -C "$DIR/rootfs" 2>/dev/null || true
done

R="$DIR/rootfs"
echo "tdlight $(LD_LIBRARY_PATH=$R/usr/lib:$R/lib $R/lib/ld-musl-x86_64.so.1 --library-path $R/usr/lib:$R/lib $R/usr/local/bin/telegram-bot-api --version)"
LD_LIBRARY_PATH=$R/usr/lib:$R/lib nohup "$R/lib/ld-musl-x86_64.so.1" --library-path "$R/usr/lib:$R/lib" \
  "$R/usr/local/bin/telegram-bot-api" --api-id="$API_ID" --api-hash="$API_HASH" --local \
  --http-port="$PORT" --dir="$DIR/data" --log="$DIR/server.log" --verbosity=5 \
  > "$DIR/stdout.log" 2>&1 &
echo $! > "$DIR/pid"
for _ in $(seq 1 40); do
  sleep 1
  if curl -s --max-time 2 "http://127.0.0.1:${PORT}/" >/dev/null 2>&1; then echo "tdlight listening on ${PORT}"; exit 0; fi
done
echo "tdlight did not start" >&2
tail -5 "$DIR/server.log" >&2 || true
exit 1
