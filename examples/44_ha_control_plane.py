"""
Fereld Example 44: real control-plane failover.

What it does (everything printed is read back from the running control planes' HA API):
  1. Starts two control-plane processes (uvicorn, two free ports on 127.0.0.1) that share one database.
  2. Shows which process holds the `scheduler_leader` lease and its fencing token.
  3. Hands leadership to the other process with POST /v1/cluster/ha/elect (a lease handover:
     the leader steps down, the target acquires the lease with a higher fencing token).
  4. Kills the current leader with SIGKILL (no graceful lease release) and measures how long the
     survivor takes to acquire the lease. It must happen within the 15s lease TTL (plus the ~2s
     scheduler poll interval).

Prerequisites:
  - Run from the repository root with the control-plane dependencies installed (fastapi, uvicorn):
        PYTHONPATH=$PWD/sdk python examples/44_ha_control_plane.py
  - No running control plane or worker is needed; the example starts and stops its own processes and
    generates throwaway API credentials for them. It needs POSIX signals (macOS/Linux).
  - Database: by default both processes share a fresh SQLite file in a temporary directory. That is
    correct for processes on ONE host (SQLite serializes the lease update with BEGIN IMMEDIATE).
    Control planes on different hosts must share PostgreSQL: set FERELD_DATABASE_URL=postgresql://...
    and the example uses it instead (it writes HA rows into that database).

Expected output (node ids, ports, tokens and timings vary per run):
    Database: sqlite (shared file /tmp/.../ha-demo.db)
    Started cp-a on :PORT_A (pid ...) and cp-b on :PORT_B (pid ...)
    [1] Leader elected by lease: cp-X (fencing token 1)
        cp-a sees: holder=cp-X token=1 is_leader=...
        cp-b sees: holder=cp-X token=1 is_leader=...
        registered nodes: cp-a@127.0.0.1:PORT_A role=... active=1, cp-b@127.0.0.1:PORT_B role=... active=1
    [2] Transfer leadership cp-X -> cp-Y via POST /v1/cluster/ha/elect
        result: TRANSFERRED, holder=cp-Y token=2 (was cp-X token=1), took ~2-4s
    [3] SIGKILL leader cp-Y (pid ...), no graceful lease release
        survivor cp-X acquired the lease after ~13-17s: token 3 (lease TTL 15s)
    Failover observed: PASS
"""
import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
LEASE_TTL_S = 15.0
SCHEDULER_POLL_S = 2.0


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _api(port: int, api_key: str, path: str, method: str = "GET", body: dict | None = None, timeout: float = 30.0):
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method=method,
    )
    try:
        with OPENER.open(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


def _wait_ready(proc: subprocess.Popen, port: int, log_path: Path, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"control plane on :{port} exited ({proc.returncode}):\n{log_path.read_text()[-3000:]}")
        try:
            with OPENER.open(f"http://127.0.0.1:{port}/health/ready", timeout=2) as r:
                if r.status == 200:
                    return
        except Exception:
            time.sleep(0.1)
    raise RuntimeError(f"control plane on :{port} not ready after {timeout}s:\n{log_path.read_text()[-3000:]}")


def _lease(port: int, api_key: str) -> dict:
    _, st = _api(port, api_key, "/v1/cluster/ha/status")
    lease = st.get("scheduler_lease") or {}
    active = bool(lease.get("is_active")) and bool(lease.get("holder_id"))
    return {
        "holder": lease.get("holder_id") if active else None,
        "token": int(lease.get("fencing_token") or 0),
        "is_leader": st.get("is_leader"),
        "nodes": st.get("nodes", []),
    }


def _wait_for_holder(port: int, api_key: str, timeout: float, predicate) -> dict | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            info = _lease(port, api_key)
            if info["holder"] and predicate(info):
                return info
        except Exception:
            pass
        time.sleep(0.1)
    return None


def main() -> int:
    api_key = "demo-" + secrets.token_hex(16)
    cluster_token = "demo-" + secrets.token_hex(16)
    db_url = os.getenv("FERELD_DATABASE_URL", "").strip()
    tmp = tempfile.TemporaryDirectory(prefix="fereld-ha-demo-")
    db_path = Path(tmp.name) / "ha-demo.db"
    print("=" * 72)
    print("Fereld Example 44: real control-plane failover (scheduler_leader lease)")
    print("=" * 72)
    print(f"Database: {'postgresql (FERELD_DATABASE_URL)' if db_url else f'sqlite (shared file {db_path})'}")

    base_env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(REPO_ROOT), str(REPO_ROOT / "sdk"), os.environ.get("PYTHONPATH", "")]),
        "FERELD_DB_PATH": str(db_path),
        "FERELD_DATABASE_URL": db_url,
        "FERELD_API_KEY": api_key,
        "FERELD_CLUSTER_TOKEN": cluster_token,
        "FERELD_HOST": "127.0.0.1",
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
    }
    procs: dict = {}
    try:
        for name in ("cp-a", "cp-b"):
            port = _free_port()
            log_path = Path(tmp.name) / f"{name}.log"
            log_f = open(log_path, "w")
            proc = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "control_plane.main:app", "--host", "127.0.0.1", "--port", str(port)],
                cwd=str(REPO_ROOT),
                env={**base_env, "FERELD_PORT": str(port), "FERELD_NODE_ID": name,
                     "FERELD_ADVERTISE_URL": f"http://127.0.0.1:{port}"},
                stdout=log_f, stderr=subprocess.STDOUT,
            )
            procs[name] = {"proc": proc, "port": port, "log": log_path, "log_f": log_f}
            _wait_ready(proc, port, log_path)
        print(f"Started cp-a on :{procs['cp-a']['port']} (pid {procs['cp-a']['proc'].pid}) "
              f"and cp-b on :{procs['cp-b']['port']} (pid {procs['cp-b']['proc'].pid})")

        port_a = procs["cp-a"]["port"]
        first = _wait_for_holder(port_a, api_key, 20.0, lambda i: True)
        if not first:
            print("No process acquired the scheduler_leader lease within 20s: FAIL")
            return 1
        # wait until both processes have registered in the membership registry
        _wait_for_holder(port_a, api_key, 10.0, lambda i: len([n for n in i["nodes"] if n.get("is_active") == 1]) >= 2)
        leader = first["holder"]
        follower = "cp-b" if leader == "cp-a" else "cp-a"
        print(f"[1] Leader elected by lease: {leader} (fencing token {first['token']})")
        for name in ("cp-a", "cp-b"):
            info = _lease(procs[name]["port"], api_key)
            print(f"    {name} sees: holder={info['holder']} token={info['token']} is_leader={info['is_leader']}")
        nodes = _lease(port_a, api_key)["nodes"]
        print("    registered nodes: " + ", ".join(
            f"{n['node_id']}@{n['host']}:{n['port']} role={n['role']} active={n['is_active']}" for n in nodes))

        # 2. Controlled handover through the lease
        print(f"[2] Transfer leadership {leader} -> {follower} via POST /v1/cluster/ha/elect")
        t0 = time.monotonic()
        code, res = _api(procs[leader]["port"], api_key, "/v1/cluster/ha/elect", "POST", {"node_id": follower, "wait_seconds": 20})
        took = time.monotonic() - t0
        if code != 200:
            print(f"    elect failed: HTTP {code} {res}")
            return 1
        lease = res.get("lease") or {}
        prev = res.get("previous_lease") or {}
        print(f"    result: {res['status']}, holder={lease.get('holder_id')} token={lease.get('fencing_token')} "
              f"(was {prev.get('holder_id')} token={prev.get('fencing_token')}), took {took:.1f}s")
        observed = _lease(procs[follower]["port"], api_key)
        if observed["holder"] != follower:
            print(f"    {follower} does not hold the lease after elect (holder={observed['holder']}): FAIL")
            return 1
        leader, survivor = follower, leader
        token_before_kill = observed["token"]

        # 3. Crash the leader: SIGKILL, so it cannot release its lease
        victim = procs[leader]["proc"]
        print(f"[3] SIGKILL leader {leader} (pid {victim.pid}), no graceful lease release")
        t_kill = time.monotonic()
        victim.send_signal(signal.SIGKILL)
        victim.wait(timeout=10)
        limit = LEASE_TTL_S + SCHEDULER_POLL_S + 5.0
        taken = _wait_for_holder(procs[survivor]["port"], api_key, limit,
                                 lambda i: i["holder"] == survivor and i["token"] > token_before_kill)
        elapsed = time.monotonic() - t_kill
        if not taken:
            print(f"    {survivor} did not acquire the lease within {limit:.0f}s: FAIL")
            return 1
        print(f"    survivor {survivor} acquired the lease after {elapsed:.1f}s: token {taken['token']} "
              f"(lease TTL {LEASE_TTL_S:.0f}s)")
        ok = elapsed <= LEASE_TTL_S + SCHEDULER_POLL_S + 1.0
        print(f"Failover observed: {'PASS' if ok else 'SLOWER THAN TTL + poll interval'}")
        return 0 if ok else 1
    finally:
        for p in procs.values():
            if p["proc"].poll() is None:
                p["proc"].terminate()
                try:
                    p["proc"].wait(timeout=15)
                except subprocess.TimeoutExpired:
                    p["proc"].kill()
            p["log_f"].close()
        tmp.cleanup()


if __name__ == "__main__":
    sys.exit(main())
