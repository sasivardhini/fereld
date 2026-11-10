"""
Example 24: Per-Function Concurrency Limits (concurrency_limit=N)
Demonstrates throttling function concurrency so no more than N instances run simultaneously,
with remaining tasks automatically buffered and queued in the control plane.
"""

import time
import openmodal

app = openmodal.App("example-concurrency")

@app.function(concurrency_limit=2)
def throttled_worker(worker_id: int) -> dict:
    import time
    start = time.time()
    time.sleep(1.2)
    end = time.time()
    return {
        "worker_id": worker_id,
        "elapsed": round(end - start, 2),
        "status": "COMPLETED"
    }

if __name__ == "__main__":
    print("🚀 Testing Per-Function Concurrency Limits (concurrency_limit=2)...")

    # Spawn 5 tasks concurrently
    calls = [throttled_worker.spawn(i) for i in range(5)]
    print(f"⚡ Spawned 5 tasks: {[c.task_id[:8] for c in calls]}")

    time.sleep(0.4)
    statuses = [c.status() for c in calls]
    print(f"📊 Initial Status Snapshot: {statuses}")

    running_count = statuses.count("RUNNING")
    queued_count = statuses.count("QUEUED")
    print(f"  • Running tasks: {running_count} (Limit is 2)")
    print(f"  • Queued/throttled tasks: {queued_count}")

    assert running_count <= 2, f"Expected at most 2 running tasks, got {running_count}!"
    assert queued_count >= 3, f"Expected at least 3 queued tasks, got {queued_count}!"

    # Wait for all tasks to complete
    results = [c.get() for c in calls]
    print("✔ All 5 tasks completed successfully:", results)
    assert len(results) == 5
    for r in results:
        assert r["status"] == "COMPLETED"

    print("🎉 Example 24 (Per-Function Concurrency Limit) PASSED perfectly!")

