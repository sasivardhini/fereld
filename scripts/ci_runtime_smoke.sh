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
export OPENMODAL_HOST=127.0.0.1
export OPENMODAL_PORT=18080
export OPENMODAL_CONTROL_PLANE_URL=http://127.0.0.1:18080
export OPENMODAL_DB_PATH="$work/openmodal.db"
unset OPENMODAL_DATABASE_URL
export OPENMODAL_API_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
export OPENMODAL_CLUSTER_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
echo "::add-mask::$OPENMODAL_API_KEY"
echo "::add-mask::$OPENMODAL_CLUSTER_TOKEN"
export PYTHONPATH=.
docker info >/dev/null
docker pull python:3.10-slim
python -m uvicorn control_plane.main:app --host "$OPENMODAL_HOST" --port "$OPENMODAL_PORT" >"$work/control-plane.log" 2>&1 &
cp_pid=$!
python - <<'PY'
import os, time, requests
url = os.environ["OPENMODAL_CONTROL_PLANE_URL"] + "/health/ready"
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
python -u agent/worker.py --server "$OPENMODAL_CONTROL_PLANE_URL" --region ci-smoke --max-containers 1 >"$work/worker.log" 2>&1 &
worker_pid=$!
python - <<'PY'
import os, time, requests
url = os.environ["OPENMODAL_CONTROL_PLANE_URL"] + "/api/status"
headers = {"Authorization": "Bearer " + os.environ["OPENMODAL_API_KEY"]}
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
import openmodal
app = openmodal.App("ci-real-docker")
@app.function(image="python:3.10-slim", region="ci-smoke", timeout=60)
def compute(value):
    import os
    return {"answer": value * value, "container": os.path.exists("/.dockerenv")}
result = compute.remote(7)
assert result == {"answer": 49, "container": True}, result
print("Verified real Docker task result:", result)
PY
