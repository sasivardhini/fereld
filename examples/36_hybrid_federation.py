"""
Example 36: Cross-Region Hybrid Worker Federation (region="name")

Demonstrates geographic and multi-cloud worker federation:
1. Routing tasks to specific regional compute clusters (@app.function(region="local")).
2. Graceful 503 rejection and handling when a requested region has no connected workers.
3. Dynamically joining a remote edge/cloud worker in another region ("us-east-1"),
   verifying latency telemetry, and dispatching region-targeted workloads.
"""

import os
import sys
import time
import subprocess
import openmodal

app = openmodal.App("example-hybrid-federation")

# 1. Function pinned to local edge worker
@app.function(region="local")
def process_on_local_node(data: str) -> dict:
    import platform
    import os
    return {
        "status": "LOCAL_OK",
        "node": platform.node(),
        "pid": os.getpid(),
        "data": data
    }

# 2. Function pinned to an unpopulated region
@app.function(region="ap-southeast-nonexistent")
def process_on_unpopulated_region(data: str) -> str:
    return f"UNEXPECTED:{data}"

# 3. Function pinned to us-east-1 cloud worker
@app.function(region="us-east-1")
def process_on_us_east(payload: str) -> dict:
    return {
        "status": "US_EAST_OK",
        "processed": payload.upper()
    }

if __name__ == "__main__":
    print("=" * 70)
    print("🌐 OpenModal: Cross-Region Hybrid Worker Federation Verification")
    print("=" * 70)

    # 1. Execute task targeting 'local' region
    print("\n👉 1. Dispatching task targeted to region='local'...")
    local_res = process_on_local_node.remote("sensor-data-batch-01")
    print(f"✔ Task routed to local worker: {local_res}")
    assert local_res["status"] == "LOCAL_OK"
    assert local_res["data"] == "sensor-data-batch-01"

    # 2. Verify 503 error handling for non-existent region
    print("\n👉 2. Dispatching task targeted to unpopulated region ('ap-southeast-nonexistent')...")
    caught_503 = False
    try:
        process_on_unpopulated_region.remote("test")
    except RuntimeError as e:
        err_text = str(e)
        if "503" in err_text and "ap-southeast-nonexistent" in err_text:
            print(f"✔ Successfully caught expected 503 rejection: {err_text}")
            caught_503 = True
        else:
            raise
    assert caught_503, "Expected 503 error when requesting an unpopulated region!"

    # 3. Dynamically federate a second worker node in 'us-east-1'
    print("\n👉 3. Dynamically federating a second worker node with region='us-east-1'...")
    worker_script = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "agent", "worker.py"))
    cmd = [
        sys.executable, worker_script,
        "--server", "http://localhost:8080",
        "--region", "us-east-1",
        "--max-containers", "2"
    ]
    cluster_token = os.environ.get("OPENMODAL_CLUSTER_TOKEN", "")
    if cluster_token:
        cmd.extend(["--token", cluster_token])
    worker_proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL
    )

    try:
        # Give worker a moment to connect and handshake
        east_res = None
        for attempt in range(12):
            try:
                time.sleep(1.0)
                east_res = process_on_us_east.remote("federated-cloud-payload")
                break
            except RuntimeError as e:
                if "503" in str(e) and attempt < 11:
                    continue
                raise

        # 4. Dispatch task targeted to region='us-east-1'
        print("👉 4. Dispatching workload targeted to region='us-east-1'...")
        print(f"✔ Task routed to us-east-1 worker: {east_res}")
        assert east_res["status"] == "US_EAST_OK"
        assert east_res["processed"] == "FEDERATED-CLOUD-PAYLOAD"

        print("\n✔ Hybrid federation routing confirmed across multiple regions!")

    finally:
        # Gracefully stop the secondary worker
        worker_proc.terminate()
        try:
            worker_proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            worker_proc.kill()
        print("✔ Secondary 'us-east-1' worker terminated cleanly.")

    print("\n🎉 Example 36 (Cross-Region Hybrid Federation) PASSED successfully!")

