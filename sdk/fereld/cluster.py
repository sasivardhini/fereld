"""Manage the local Fereld control plane and Docker worker."""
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



ROOT = Path(os.getenv("FERELD_HOME", Path.home() / ".fereld" / "local")).expanduser().resolve()
STATE = ROOT / ".fereld.pids"
LOGS = ROOT / "logs"
URL_FILE = ROOT / "url"


@contextmanager
def cluster_lock():
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    LOGS.mkdir(mode=0o700, exist_ok=True)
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
    URL_FILE.unlink(missing_ok=True)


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

    from fereld_server import config
    from .onboarding import require_docker

    require_docker()

    config.validate_startup_credentials()
    host = config.HOST
    probe_host = "127.0.0.1" if host == "0.0.0.0" else "::1" if host == "::" else host
    if ":" in probe_host:
        probe_host = f"[{probe_host}]"
    worker_id = f"local-{secrets.token_hex(8)}"
    env = {**os.environ, "FERELD_CLUSTER_TOKEN": config.CLUSTER_TOKEN,
           "FERELD_API_KEY": config.ADMIN_API_KEY}
    env.setdefault("FERELD_DB_PATH", str(ROOT / "fereld.db"))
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
            control = launch("control_plane", ["-m", "uvicorn", "fereld_server.main:app",
                                              "--fd", str(fd)], pass_fds=(fd,))
        wait_until_ready(control, control_plane_ready, "Control plane")
        del env["FERELD_API_KEY"]
        worker = launch("agent", ["-u", "-m", "fereld_agent.worker", "--server", base_url, "--id", worker_id])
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
    URL_FILE.write_text(base_url)
    print(f"Fereld control plane and worker ready at {base_url}")
    print(f"Dashboard at {base_url}/dashboard. Logs in {LOGS}")
    print("Verify Docker execution with 'fereld worker verify'. Add another machine with 'fereld worker invite'.")


def handle_interrupt(_signum, _frame) -> None:
    raise KeyboardInterrupt


def manage(action):
    signal.signal(signal.SIGTERM, handle_interrupt)
    try:
        with cluster_lock():
            if action == "setup":
                start()
            else:
                stop()
                print("Local Fereld services stopped. Data retained in", ROOT)
    except (RuntimeError, OSError, KeyboardInterrupt) as exc:
        raise SystemExit(str(exc) or "Fereld startup interrupted") from None
