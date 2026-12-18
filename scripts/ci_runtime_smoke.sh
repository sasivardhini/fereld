#!/usr/bin/env bash
# Exercise real control-plane -> worker -> Docker -> SDK result on a Linux runner.
set -euo pipefail
work="$(mktemp -d)"
cp_pid=""
worker_pid=""
cleanup() {
    rc=$?
    trap - EXIT
    if [ "$rc" -ne 0 ]; then
        echo "Runtime smoke failed; control-plane and worker logs follow."
        cat "$work/control-plane.log" "$work/worker.log" 2>/dev/null || true
    fi
    if [ -n "$worker_pid" ]; then kill "$worker_pid" 2>/dev/null || true; wait "$worker_pid" 2>/dev/null || true; fi
    if [ -n "$cp_pid" ]; then kill "$cp_pid" 2>/dev/null || true; wait "$cp_pid" 2>/dev/null || true; fi
    rm -rf "$work"
    exit "$rc"
}
trap cleanup EXIT
export FERELD_HOST=127.0.0.1
export FERELD_PORT=18080
export FERELD_CONTROL_PLANE_URL=http://127.0.0.1:18080
export FERELD_DB_PATH="$work/fereld.db"
if [ "${FERELD_TEST_POSTGRES:-0}" != "1" ]; then unset FERELD_DATABASE_URL; fi
export FERELD_API_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
export FERELD_CLUSTER_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
echo "::add-mask::$FERELD_API_KEY"
echo "::add-mask::$FERELD_CLUSTER_TOKEN"
export PYTHONPATH=.
docker info >/dev/null
export FERELD_SMOKE_IMAGE="$(python -c 'import sys; print(f"python:{sys.version_info.major}.{sys.version_info.minor}-slim")')"
docker pull "$FERELD_SMOKE_IMAGE"
python -m uvicorn control_plane.main:app --host "$FERELD_HOST" --port "$FERELD_PORT" >"$work/control-plane.log" 2>&1 &
cp_pid=$!
python - <<'PY'
import os, time, requests
url = os.environ["FERELD_CONTROL_PLANE_URL"] + "/health/ready"
deadline = time.monotonic() + 30
while time.monotonic() < deadline:
    try:
        if requests.get(url, timeout=2).status_code == 200:
            break
    except requests.RequestException:
        pass
    time.sleep(0.5)
else:
    raise RuntimeError("Control plane never became ready")
PY
python -u agent/worker.py --server "$FERELD_CONTROL_PLANE_URL" --region ci-smoke --max-containers 1 >"$work/worker.log" 2>&1 &
worker_pid=$!
python - <<'PY'
import os, time, requests
url = os.environ["FERELD_CONTROL_PLANE_URL"] + "/api/status"
headers = {"Authorization": "Bearer " + os.environ["FERELD_API_KEY"]}
deadline = time.monotonic() + 45
while time.monotonic() < deadline:
    try:
        data = requests.get(url, headers=headers, timeout=2)
        if data.status_code == 200 and any(w.get("region") == "ci-smoke" for w in data.json().get("workers", [])):
            break
    except requests.RequestException:
        pass
    time.sleep(0.5)
else:
    raise RuntimeError("Worker did not register")
PY
timeout 120s python - <<'PY'
import os
import fereld
app = fereld.App("ci-real-docker")
@app.function(image=os.environ["FERELD_SMOKE_IMAGE"], region="ci-smoke", timeout=60)
def compute(value):
    import os
    return {"answer": value * value, "container": os.path.exists("/.dockerenv")}
result = compute.remote(7)
assert result == {"answer": 49, "container": True}, result
print("Verified real Docker task result:", result)
PY

if [ "${FERELD_CI_WORKER_RECOVERY:-0}" = "1" ]; then
    timeout 180s python scripts/ci_worker_recovery.py
fi

if [ "${FERELD_TEST_GVISOR:-0}" = "1" ]; then
timeout 120s python - <<'PY'
import json
import os
import subprocess
import fereld
import requests
from fereld.config import config

with fereld.Sandbox.create(runtime="gvisor", image="python:3.10-slim", timeout=90, memory="512MiB") as sb:
    info = requests.get(config.control_plane_url + "/v1/sandboxes/" + sb.sandbox_id, headers={"Authorization": "Bearer " + config.api_key}, timeout=5)
    info.raise_for_status()
    assert info.json()["sandbox"]["runtime"] == "gvisor"
    result = sb.exec("python", "-c", "import os, socket; s=socket.socket(); s.settimeout(1); print(os.getuid()); print(s.connect_ex(('192.0.2.1', 80)))")
    assert result.returncode == 0, result.stderr.read()
    uid, network_status = result.stdout.read().strip().splitlines()
    assert uid == "65534" and int(network_status) != 0
    inspect = json.loads(subprocess.check_output(["docker", "inspect", "om-sb-" + sb.sandbox_id], text=True))[0]
    assert inspect["HostConfig"]["Runtime"] == "runsc"
    assert inspect["HostConfig"]["NetworkMode"] == "none"
    print("Verified live runsc sandbox, unprivileged execution and disabled networking")
PY
fi
