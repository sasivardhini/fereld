#!/usr/bin/env bash
# Join a second machine over SSH, run jobs on both, pull the plug on it, reconnect it and withdraw its access.
# The second machine is a container with its own Docker daemon, hostname and network. Needs Linux, sshd and sudo.
set -euo pipefail
work="$(mktemp -d)"
image="python:$(python -c 'import sys; print("%d.%d" % sys.version_info[:2])')-slim"
b() { docker exec machine-b "$@"; }
cleanup() {
    rc=$?
    trap - EXIT
    if [ "$rc" -ne 0 ]; then
        echo "--- second machine"; b cat /root/worker.log || true
        echo "--- first machine"; tail -n 60 ~/.fereld/local/*.log || true
    fi
    docker rm -f machine-b >/dev/null 2>&1 || true
    fereld stop || true
    rm -rf "$work"
    exit "$rc"
}
trap cleanup EXIT

docker pull -q "$image"
fereld setup
gateway="$(docker network inspect bridge --format '{{(index .IPAM.Config 0).Gateway}}')"

echo "== Start the second machine"
docker run -d --privileged --name machine-b --hostname machine-b "$DIND_IMAGE" >/dev/null
b apk add --no-cache -q python3 py3-pip openssh-client
timeout 60 bash -c 'until docker exec machine-b docker info >/dev/null 2>&1; do sleep 1; done'
docker save "$image" | docker exec -i machine-b docker load -q
python -m pip wheel -q --no-deps . -w "$work"
docker cp "$work/." machine-b:/root/wheel
b sh -c 'python3 -m venv /root/env && /root/env/bin/pip install -q /root/wheel/*.whl'
b sh -c 'mkdir -m 700 -p /root/.ssh && ssh-keygen -q -t ed25519 -N "" -f /root/.ssh/id_ed25519'
mkdir -m 700 -p ~/.ssh
b cat /root/.ssh/id_ed25519.pub | sed 's/^/restrict,port-forwarding,permitopen="127.0.0.1:8080" /' >> ~/.ssh/authorized_keys
chmod 600 ~/.ssh/authorized_keys
sudo systemctl start ssh
echo "$gateway $(cat /etc/ssh/ssh_host_ed25519_key.pub)" | docker exec -i machine-b sh -c 'cat > /root/.ssh/known_hosts'

join() {
    docker exec -d machine-b sh -c "/root/env/bin/fereld worker join --ssh $USER@$gateway --region remote $* >> /root/worker.log 2>&1"
    timeout 60 bash -c 'until fereld status | grep -q machine-b; do sleep 1; done'
}
echo "== Join it with a single-use invitation"
fereld worker invite 2>/dev/null | docker exec -i machine-b sh -c 'umask 077; cat > /root/invitation'
join --token /root/invitation
fereld worker verify --region remote
worker_id="$(b sh -c 'cat /root/.fereld/workers/*.json' | python -c 'import json,sys; print(json.load(sys.stdin)["worker_id"])')"

echo "== A used invitation is refused"
b cat /root/invitation | python -c '
import json, sys, urllib.error, urllib.request
body = json.dumps({"worker_id": "node-again", "enrollment_token": sys.stdin.read().strip()}).encode()
request = urllib.request.Request("http://127.0.0.1:8080/v1/security/workers/enroll", body, {"Content-Type": "application/json"})
try:
    urllib.request.urlopen(request, timeout=10)
except urllib.error.HTTPError as error:
    assert error.code == 401, error.code
    print("The server refused it with 401")
else:
    raise SystemExit("A used invitation was accepted")
'

echo "== Run jobs on both, then pull the plug on the second machine"
IMAGE="$image" timeout 240 python - <<'PY'
import os, subprocess, time
import fereld

app = fereld.App("two-machines")

@app.function(image=os.environ["IMAGE"], timeout=200)
def work(number):
    import time
    time.sleep(12)
    return number * number

def running(*prefix):
    names = subprocess.check_output([*prefix, "docker", "ps", "--format", "{{.Image}}"], text=True).splitlines()
    return sum(name == os.environ["IMAGE"] for name in names)

calls = [work.spawn(number) for number in range(4)]
deadline = time.monotonic() + 40
while not (running() and running("docker", "exec", "machine-b")):
    assert time.monotonic() < deadline, "the jobs did not spread over both machines"
    time.sleep(0.3)
print("Jobs are running on the first machine:", running(), "and on the second:", running("docker", "exec", "machine-b"))
subprocess.run(["docker", "kill", "machine-b"], check=True, stdout=subprocess.DEVNULL)
started = time.monotonic()
assert [call.get(timeout=180) for call in calls] == [0, 1, 4, 9]
print(f"The second machine lost power. All 4 results still arrived, {time.monotonic() - started:.0f} seconds later")
PY

echo "== Switch it on again. It reconnects with its saved identity"
docker start machine-b >/dev/null
timeout 60 bash -c 'until docker exec machine-b docker info >/dev/null 2>&1; do sleep 1; done'
join
fereld worker verify --region remote

echo "== Withdraw its access"
fereld worker revoke "$worker_id"
timeout 60 bash -c 'while fereld status | grep -q machine-b; do sleep 1; done'
if timeout 60 fereld worker verify --region remote; then echo "A revoked machine still ran a job"; exit 1; fi
echo "Two-machine test passed"
