"""
Example 39: Cloud-Bursting BYOC Autoscaler Engine

Demonstrates automated queue saturation monitoring, dynamic provisioning
of cloud worker nodes (e.g. RunPod / EC2 simulation), task queue draining,
and automatic scale-to-zero idle reaping.
"""

import time
import urllib.request
import urllib.error
import json
import openmodal
from openmodal.config import config

app = openmodal.App("example-cloud-burst")

# Define a task that simulates compute work
@app.function(timeout=60)
def process_workload(task_index: int) -> dict:
    import time
    import platform
    time.sleep(1.0)
    return {
        "task_index": task_index,
        "node": platform.node(),
        "status": "PROCESSED_OK"
    }

def api_call(path: str, method: str = "GET", data: dict = None) -> dict:
    url = f"{config.control_plane_url}{path}"
    headers = {
        "Authorization": f"Bearer {config.api_key}",
        "Content-Type": "application/json"
    }
    body = json.dumps(data).encode("utf-8") if data is not None else None
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=10) as res:
        return json.loads(res.read().decode())

if __name__ == "__main__":
    print("=" * 70)
    print("🚀 OpenModal: Cloud-Bursting Autoscaler Engine Verification")
    print("=" * 70)

    # 1. Query initial Autoscaler status
    print("\n👉 1. Inspecting initial Autoscaler status...")
    status = api_call("/v1/autoscaler/status")
    print(f"✔ Autoscaler status: enabled={status['enabled']}, provider={status.get('provider')}, cloud_workers={status['active_cloud_workers_count']}")

    if not status["enabled"]:
        print("\n👉 Cloud-burst autoscaler is disabled (no real cloud provisioning provider configured).")
        check_res = api_call("/v1/autoscaler/check", method="POST")
        assert check_res["status"] == "disabled" and check_res["configured"] is False
        caught_501 = False
        try:
            api_call("/v1/autoscaler/config", method="POST", data={"enabled": True})
        except urllib.error.HTTPError as err:
            if err.code == 501:
                caught_501 = True
                print(f"✔ Verified explicit HTTP 501 when enabling unconfigured autoscaler: {err.read().decode('utf-8')}")
            else:
                raise
        assert caught_501, "Expected HTTP 501 when enabling autoscaler without a cloud provider"
        print("\n🎉 Example 39 (Explicit Unconfigured Autoscaler Behavior) PASSED cleanly!")
        raise SystemExit(0)

    # Configure short idle timeout for verification test
    api_call("/v1/autoscaler/config", method="POST", data={
        "scale_up_queue_threshold": 1,
        "idle_timeout_seconds": 2.0
    })

    # 2. Trigger auto-provisioning test
    print("\n👉 2. Testing Cloud-Burst auto-provisioning...")
    # Spawn tasks to saturate local capacity
    calls = [process_workload.spawn(i) for i in range(6)]
    print(f"⚡ Spawned 6 tasks across cluster: {[c.task_id[:8] for c in calls]}")

    time.sleep(0.5)
    # Trigger scale check
    scale_res = api_call("/v1/autoscaler/check", method="POST")
    print(f"✔ Scale evaluation result: {scale_res}")

    # Inspect status to confirm cloud worker was launched
    status = api_call("/v1/autoscaler/status")
    print(f"✔ Active Cloud Workers: {status['active_cloud_workers_count']}, Queue Depth: {status['queue_depth']}")
    events = status.get("recent_events", [])
    scale_up_events = [e for e in events if e.get("type") == "SCALE_UP"]
    assert len(scale_up_events) > 0, "Expected at least 1 SCALE_UP event!"
    print(f"✔ Confirmed SCALE_UP event: {scale_up_events[-1]}")

    # 3. Wait for all 6 tasks to complete across the combined local and cloud cluster
    print("\n👉 3. Awaiting task completions across hybrid cluster...")
    results = [c.get() for c in calls]
    assert len(results) == 6
    for r in results:
        assert r["status"] == "PROCESSED_OK"
    print("✔ All 6 tasks completed successfully!")

    # 4. Verify Scale-to-Zero idle reaping
    print("\n👉 4. Testing Scale-to-Zero idle reaper (after idle cooldown)...")
    reaped = False
    for _ in range(12):
        time.sleep(0.5)
        api_call("/v1/autoscaler/check", method="POST")
        status = api_call("/v1/autoscaler/status")
        if status["active_cloud_workers_count"] == 0:
            reaped = True
            break

    final_status = api_call("/v1/autoscaler/status")
    scale_down_events = [e for e in final_status.get("recent_events", []) if e.get("type") == "SCALE_DOWN_ZERO"]
    print(f"✔ Confirmed Scale-to-Zero event: {scale_down_events[-1] if scale_down_events else 'Already drained'}")
    assert reaped and final_status["active_cloud_workers_count"] == 0, "Expected 0 active cloud workers after scale-to-zero!"

    print("\n🎉 Example 39 (Cloud-Bursting Autoscaler Engine) PASSED successfully!")
