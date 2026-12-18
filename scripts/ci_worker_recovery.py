"""Crash a real worker during a Docker task and verify a single durable completion.

Run only against the disposable SQLite control plane started by ci_runtime_smoke.sh.
The original container may finish after its worker dies; this checks committed
results, not exactly-once side effects of arbitrary user code.
"""

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid

import fereld
from fereld.config import config


def api(path):
    request = urllib.request.Request(
        config.control_plane_url + path,
        headers={"Authorization": "Bearer " + config.api_key},
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.load(response)


def wait_until(check, timeout=45):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(.2)
    raise RuntimeError("Worker recovery condition timed out")


def remove_worker_containers(wid):
    """Retry concurrent Docker removals, but fail if any test container remains."""
    deadline = time.monotonic() + 20
    while True:
        containers = subprocess.check_output(
            ["docker", "ps", "-aq", "--filter", "label=fereld.managed=true",
             "--filter", f"label=fereld.worker_id={wid}"], text=True,
        ).splitlines()
        if not containers:
            return
        if time.monotonic() >= deadline:
            raise RuntimeError(f"Test worker {wid} still owns containers: {containers}")
        subprocess.run(["docker", "rm", "-f", *containers], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(.3)


def main():
    if os.getenv("FERELD_CI_WORKER_RECOVERY") != "1" or os.getenv("FERELD_DATABASE_URL"):
        raise RuntimeError("Requires the explicitly enabled disposable SQLite CI environment")
    db_path = Path(os.environ["FERELD_DB_PATH"])
    region = "ci-loss-" + uuid.uuid4().hex[:12]
    ids = (region + "-a", region + "-b")
    processes = {}
    app = fereld.App("ci-worker-loss")

    @app.function(image=os.environ["FERELD_SMOKE_IMAGE"], region=region, timeout=90)
    def compute():
        import os
        import time
        print("RECOVERY_PROBE_STARTED", flush=True)
        time.sleep(12)
        return {"answer": 144, "container": os.path.exists("/.dockerenv")}

    with tempfile.TemporaryDirectory() as directory:
        try:
            for wid in ids:
                with open(Path(directory) / (wid + ".log"), "w") as log:
                    processes[wid] = subprocess.Popen(
                        [sys.executable, "-u", "agent/worker.py", "--server", config.control_plane_url,
                         "--id", wid, "--region", region, "--max-containers", "1"],
                        stdout=log, stderr=subprocess.STDOUT,
                        env={**os.environ, "FERELD_REAP_ORPHANS": "0"},
                    )
            wait_until(lambda: set(ids) <= {w["worker_id"] for w in api("/api/status")["workers"]})
            call = compute.spawn()
            path = "/v1/tasks/" + call.task_id

            def running():
                task = api(path)
                if task["status"] in ("FAILED", "COMPLETED", "CANCELED"):
                    raise RuntimeError("Task ended before fault injection")
                if task["status"] == "RUNNING" and any(
                    "RECOVERY_PROBE_STARTED" in line for line in api(path + "/logs")["logs"]
                ):
                    return task
                return None

            original = wait_until(running)
            owner = original["worker_id"]
            assert owner in ids
            processes[owner].kill()
            processes[owner].wait(timeout=5)
            survivor = next(wid for wid in ids if wid != owner)
            result = call.get(timeout=100)
            final = api(path)
            assert result == {"answer": 144, "container": True}, result
            assert final["status"] == "COMPLETED" and final["worker_id"] == survivor, final["status"]
            assert final["fencing_token"] > original["fencing_token"], "No newer fenced attempt"
            assert final["worker_recovery_count"] >= 1
            with sqlite3.connect(db_path) as connection:
                row = connection.execute(
                    "SELECT status, worker_id, fencing_token FROM tasks WHERE task_id = ?", (call.task_id,)
                ).fetchone()
                attempts = connection.execute(
                    "SELECT worker_id, status, fencing_token FROM task_attempts WHERE task_id = ?", (call.task_id,)
                ).fetchall()
            assert row == ("COMPLETED", survivor, final["fencing_token"]), row
            completed = [attempt for attempt in attempts if attempt[1] == "COMPLETED"]
            assert completed == [(survivor, "COMPLETED", final["fencing_token"])], completed
            assert any(attempt[0] == owner for attempt in attempts), attempts
            print("Verified real worker crash, newer fencing token, surviving Docker worker and one committed completion.")
        except BaseException:
            for wid in ids:
                log = Path(directory) / (wid + ".log")
                if log.exists():
                    print(log.read_text(errors="replace")[-8000:], file=sys.stderr)
            raise
        finally:
            for proc in processes.values():
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)
            for wid in ids:
                remove_worker_containers(wid)


if __name__ == "__main__":
    main()
