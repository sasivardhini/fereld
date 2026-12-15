#!/usr/bin/env bash
set -euo pipefail
project=fereld-ci-host
manifest=examples/hosting/compose.yaml
cleanup() {
    rc=$?
    trap - EXIT
    if [ "$rc" -ne 0 ]; then fereld host logs --project "$project" --file "$manifest" || true; fi
    fereld host remove --project "$project" --file "$manifest" --yes || true
    exit "$rc"
}
trap cleanup EXIT
fereld host validate --project "$project" --file "$manifest"
fereld host deploy --project "$project" --file "$manifest" --wait-timeout 90
fereld host status --project "$project" --file "$manifest"
address="$(docker compose --project-name "$project" --file "$manifest" port web 8000)"
curl --fail --silent --show-error --max-time 10 "http://$address/" >/dev/null
fereld host logs --project "$project" --file "$manifest" --tail 10
fereld host stop --project "$project" --file "$manifest"
fereld host remove --project "$project" --file "$manifest" --yes
echo "Verified hosted HTTP service and Compose lifecycle"
