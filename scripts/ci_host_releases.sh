#!/usr/bin/env bash
set -euo pipefail
work="$(mktemp -d)"
project=openmodal-ci-release
export OPENMODAL_HOST_STATE_DIR="$work/state"
repo="$work/repo"
mkdir -p "$repo/site"
cleanup() {
    rc=$?
    trap - EXIT
    if [ -f "$repo/compose.yaml" ]; then
        docker compose --project-name "$project" --file "$repo/compose.yaml" down || true
    fi
    rm -rf "$work"
    exit "$rc"
}
trap cleanup EXIT
git -C "$repo" init
git -C "$repo" config user.name "CI Release Test"
git -C "$repo" config user.email "ci@example.invalid"
cat > "$repo/compose.yaml" <<'YAML'
services:
  web:
    image: python:3.10-slim
    command: ["python", "-m", "http.server", "8000"]
    working_dir: /site
    volumes:
      - ./site:/site:ro
    ports:
      - "127.0.0.1::8000"
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000', timeout=2)"]
      interval: 2s
      timeout: 3s
      retries: 20
YAML
printf 'release-one' > "$repo/site/index.html"
git -C "$repo" add .
git -C "$repo" commit -m first
first="$(git -C "$repo" rev-parse HEAD)"
printf 'release-two' > "$repo/site/index.html"
git -C "$repo" commit -am second
second="$(git -C "$repo" rev-parse HEAD)"
check_version() {
    address="$(docker compose --project-name "$project" --file "$repo/compose.yaml" port web 8000)"
    actual="$(curl --fail --silent --show-error --max-time 10 "http://$address/")"
    test "$actual" = "$1"
}
openmodal host git-deploy --project "$project" --repo "$repo" --ref "$first" --file compose.yaml
check_version release-one
release_id="$(openmodal host history --project "$project" | python -c 'import json,sys; print(json.load(sys.stdin)["current"]["id"])')"
openmodal host git-deploy --project "$project" --repo "$repo" --ref "$second" --file compose.yaml
check_version release-two
openmodal host rollback --project "$project" --release "$release_id" --yes
check_version release-one
openmodal host history --project "$project" | python -c 'import json,sys; s=json.load(sys.stdin); assert len(s["operations"]) == 3 and all(op["status"] == "succeeded" for op in s["operations"])'
echo "Verified live HTTP release upgrade and rollback"
