"""Start and stop the services owned by this checkout."""
import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import sys
import time

import psutil
import requests

# Accept the old OPENMODAL_* variable names; FERELD_* wins when both are set.
for _k, _v in list(os.environ.items()):
    if _k.startswith("OPENMODAL_"):
        os.environ.setdefault("FERELD_" + _k[len("OPENMODAL_"):], _v)


ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / ".fereld.pids"
if not STATE.exists() and (ROOT / ".openmodal.pids").exists():
    STATE = ROOT / ".openmodal.pids"  # services started before the rename
LOGS = ROOT / "logs"


@contextmanager
def cluster_lock():
    LOGS.mkdir(exist_ok=True)
    with (LOGS / "local-cluster.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def load_processes() -> list[psutil.Process]:
    if not STATE.exists():
        return []
    try:
        records = json.loads(STATE.read_text())
        processes = []
        for record in records:
            try:
                proc = psutil.Process(record["pid"])
                if proc.create_time() == record["created_at"] and proc.status() != psutil.STATUS_ZOMBIE:
                    processes.append(proc)
            except psutil.NoSuchProcess:
                continue
        return processes
    except (ValueError, TypeError, KeyError) as exc:
        raise RuntimeError(f"Cannot verify the process records in {STATE}") from exc


def stop() -> None:
    processes = list(reversed(load_processes()))
    for proc in processes:
        try:
            proc.terminate()
        except psutil.NoSuchProcess:
            continue
    _, alive = psutil.wait_procs(processes, timeout=10)
    if alive:
        raise RuntimeError(f"Services are still stopping. Process records remain in {STATE}")
    STATE.unlink(missing_ok=True)


def wait_until_ready(proc: subprocess.Popen, check, name: str) -> None:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"{name} exited with status {proc.returncode}. See {LOGS}")
        try:
            if check():
                return
        except requests.RequestException:
            pass
        time.sleep(0.2)
    raise RuntimeError(f"{name} did not become ready within 30 seconds. See {LOGS}")


def start() -> None:
    if load_processes():
        raise RuntimeError("This checkout already has running Fereld services")

    sys.path.insert(0, str(ROOT))
    from control_plane import config

    config.validate_startup_credentials()
    host = config.HOST
    probe_host = "127.0.0.1" if host == "0.0.0.0" else "::1" if host == "::" else host
    if ":" in probe_host:
        probe_host = f"[{probe_host}]"
    worker_id = f"local-{secrets.token_hex(8)}"
    env = {**os.environ, "FERELD_CLUSTER_TOKEN": config.CLUSTER_TOKEN}
    session = requests.Session()
    session.trust_env = False
    records = []
    children = []

    def launch(name: str, args: list[str], *, pass_fds: tuple[int, ...] = ()) -> subprocess.Popen:
        with (LOGS / f"{name}.log").open("wb") as log:
            child = subprocess.Popen([sys.executable, *args], cwd=ROOT, env=env,
                                     stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                     start_new_session=True, pass_fds=pass_fds)
        children.append(child)
        records.append({"pid": child.pid, "created_at": psutil.Process(child.pid).create_time()})
        temp = LOGS / "local-cluster-state.tmp"
        temp.write_text(json.dumps(records))
        temp.replace(STATE)
        return child

    def control_plane_ready() -> bool:
        response = session.get(base_url + "/health/ready", timeout=1)
        return response.ok and response.json().get("status") == "ready"

    def worker_registered() -> bool:
        response = session.get(base_url + "/api/status", timeout=1,
                               headers={"Authorization": f"Bearer {config.ADMIN_API_KEY}"})
        return response.ok and any(worker["worker_id"] == worker_id for worker in response.json()["workers"])

    try:
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        # Bind before starting the child so its probes can reach only our listener.
        with socket.create_server((host, config.PORT), family=family) as listener:
            port = listener.getsockname()[1]
            base_url = f"http://{probe_host}:{port}"
            env["FERELD_PORT"] = str(port)
            fd = listener.fileno()
            control = launch("control_plane", ["-m", "uvicorn", "control_plane.main:app",
                                              "--fd", str(fd)], pass_fds=(fd,))
        wait_until_ready(control, control_plane_ready, "Control plane")
        worker = launch("agent", ["-u", "agent/worker.py", "--server", base_url, "--id", worker_id])
        wait_until_ready(worker, worker_registered, "Worker")
        if control.poll() is not None:
            raise RuntimeError(f"Control plane exited during startup. See {LOGS}")
    except BaseException:
        for child in reversed(children):
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        STATE.unlink(missing_ok=True)
        raise
    finally:
        session.close()
    print(f"Fereld control plane and worker ready at {base_url}")
    print(f"Dashboard at {base_url}/dashboard. Logs in {LOGS}")


def handle_interrupt(_signum, _frame) -> None:
    raise KeyboardInterrupt


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("up", "down"))
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, handle_interrupt)
    try:
        with cluster_lock():
            if args.action == "up":
                start()
            else:
                stop()
    except (RuntimeError, OSError, KeyboardInterrupt) as exc:
        raise SystemExit(str(exc) or "Fereld startup interrupted") from None
