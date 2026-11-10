"""
Example 34: Compute Telemetry & Cost Metering

Demonstrates tracking compute resources across CPU cores, GPU hardware,
runtime duration, estimated self-hosted cost, and estimated commercial cloud savings.
"""

import time
import json
import urllib.request
import openmodal

app = openmodal.App("telemetry-demo-app")

@app.function(cpu=2.0)
def compute_heavy_task(duration_sec: float):
    import time
    time.sleep(duration_sec)
    return {"cpu": 2.0, "duration": duration_sec}

@app.function(gpu="apple")
def gpu_inference_task(duration_sec: float):
    import time
    time.sleep(duration_sec)
    return {"gpu": "apple", "duration": duration_sec}

if __name__ == "__main__":
    print("=" * 70)
    print("📊 OpenModal: Compute Telemetry & Cost Metering Verification")
    print("=" * 70)

    # 1. Execute CPU and GPU tasks
    print("👉 [Step 1] Executing 2-core CPU task (0.3s)...")
    res_cpu = compute_heavy_task.remote(0.3)
    print("✔ CPU task completed:", res_cpu)

    print("\n👉 [Step 2] Executing Apple Metal / GPU task (0.3s)...")
    res_gpu = gpu_inference_task.remote(0.3)
    print("✔ GPU task completed:", res_gpu)

    # Wait 0.5s for telemetry flush
    time.sleep(0.5)

    # 2. Query telemetry endpoint
    print("\n👉 [Step 3] Querying /v1/telemetry/usage...")
    url = f"{openmodal.config.control_plane_url}/v1/telemetry/usage"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {openmodal.config.api_key}"})
    with urllib.request.urlopen(req, timeout=5) as res:
        telemetry = json.loads(res.read().decode())

    print("\n" + "-" * 70)
    print("⚡ OpenModal Compute Telemetry Summary:")
    print("-" * 70)
    print(f"  • Total Tasks:            {telemetry['total_tasks']}")
    print(f"  • Cumulative CPU-Seconds: {telemetry['total_cpu_seconds']:.2f}s")
    print(f"  • Cumulative GPU-Seconds: {telemetry['total_gpu_seconds']:.2f}s")
    print(f"  • Total Duration:         {telemetry['total_duration_seconds']:.2f}s")
    print(f"  • Self-Hosted Cost:       ${telemetry['total_estimated_cost_usd']:.4f}")
    print(f"  • Est. Cloud Savings:     ${telemetry['estimated_cloud_savings_usd']:.2f} (vs AWS / Modal)")

    assert telemetry["total_tasks"] >= 2
    assert telemetry["total_cpu_seconds"] > 0
    assert telemetry["total_gpu_seconds"] > 0
    assert telemetry["total_estimated_cost_usd"] > 0
    assert telemetry["estimated_cloud_savings_usd"] > 0

    print("-" * 70)
    print("✔ App Consumption Breakdown:")
    for app_stat in telemetry.get("apps", []):
        print(f"  • {app_stat['app_name']:<25} Tasks: {app_stat['task_count']:<4} Duration: {app_stat['duration']:>6.2f}s  Cost: ${app_stat['cost']:.4f}")

    print("\n🎉 Example 34 (Compute Telemetry & Cost Metering) PASSED successfully!")
