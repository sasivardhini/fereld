#!/usr/bin/env bash
# Installs the Helm chart on the current cluster, runs a task on it, and checks that data survives a pod restart.
# Needs kubectl, helm, the SDK, and both Fereld images already loaded into the cluster.
set -euo pipefail
name=fereld-smoke
forward=""
random() { python3 -c 'import secrets; print(secrets.token_urlsafe(32))'; }
cleanup() {
    rc=$?
    trap - EXIT
    if [ "$rc" -ne 0 ]; then
        kubectl get pods,pvc || true
        kubectl get events --sort-by=.lastTimestamp | tail -30 || true
        kubectl logs -l app.kubernetes.io/instance=$name --all-containers --prefix --tail=40 || true
    fi
    if [ -n "$forward" ]; then kill "$forward" 2>/dev/null || true; fi
    helm uninstall $name --wait >/dev/null 2>&1 || true
    exit "$rc"
}
trap cleanup EXIT
FERELD_API_KEY="$(random)"
export FERELD_API_KEY
export FERELD_CONTROL_PLANE_URL=http://127.0.0.1:18080
helm install $name deploy/k8s/helm --wait --timeout 4m \
    --set auth.apiKey="$FERELD_API_KEY" --set auth.clusterToken="$(random)" --set auth.masterKey="$(random)" \
    --set controlPlane.image.repository=fereld/control-plane --set workerDaemonSet.image.repository=fereld/worker-agent \
    --set controlPlane.resources.requests.cpu=100m --set workerDaemonSet.docker.resources.requests.cpu=100m

connect() {
    if [ -n "$forward" ]; then kill "$forward" 2>/dev/null || true; wait "$forward" 2>/dev/null || true; fi
    kubectl port-forward "service/$name-control-plane" 18080:8080 >/dev/null &
    forward=$!
    python3 - <<'PY'
import os, time, requests
deadline = time.monotonic() + 90
while time.monotonic() < deadline:
    try:
        status = requests.get(os.environ["FERELD_CONTROL_PLANE_URL"] + "/api/status", timeout=3,
                              headers={"Authorization": "Bearer " + os.environ["FERELD_API_KEY"]})
        if status.status_code == 200 and status.json()["workers"]:
            break
    except requests.RequestException:
        pass
    time.sleep(1)
else:
    raise SystemExit("No worker registered")
PY
}

connect
timeout 180 python3 - <<'PY'
import sys
import fereld

image = f"python:{sys.version_info.major}.{sys.version_info.minor}-slim"
app = fereld.App("ci-kubernetes")

@app.function(image=image, timeout=120)
def square(value):
    import os
    return value * value, os.path.exists("/.dockerenv")

result = square.remote(12)
assert tuple(result) == (144, True), result
print("Ran a task in a container on the cluster:", result)
fereld.Dict.from_name("ci-kubernetes")["kept"] = 42
PY

kubectl rollout restart "deployment/$name-control-plane"
kubectl rollout status "deployment/$name-control-plane" --timeout=2m
connect
timeout 60 python3 - <<'PY'
import fereld

assert fereld.Dict.from_name("ci-kubernetes")["kept"] == 42
print("Data survived a control plane restart")
PY
