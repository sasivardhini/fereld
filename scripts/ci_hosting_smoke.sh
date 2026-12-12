#!/usr/bin/env bash
set -euo pipefail
project=openmodal-ci-host
manifest=examples/hosting/compose.yaml
cleanup() {
    rc=$?
    trap - EXIT
    if [ "$rc" -ne 0 ]; then openmodal host logs --project "$project" --file "$manifest" || true; fi
    openmodal host remove --project "$project" --file "$manifest" --yes || true
    exit "$rc"
}
trap cleanup EXIT
openmodal host validate --project "$project" --file "$manifest"
openmodal host deploy --project "$project" --file "$manifest" --wait-timeout 90
openmodal host status --project "$project" --file "$manifest"
address="$(docker compose --project-name "$project" --file "$manifest" port web 8000)"
curl --fail --silent --show-error --max-time 10 "http://$address/" >/dev/null
openmodal host logs --project "$project" --file "$manifest" --tail 10
openmodal host stop --project "$project" --file "$manifest"
openmodal host remove --project "$project" --file "$manifest" --yes
echo "Verified hosted HTTP service and Compose lifecycle"
