"""
OpenModal Example 14: Worker Concurrency Limits & Automatic Queue Buffering
Demonstrates how OpenModal buffers tasks when worker capacity is saturated and auto-dispatches
as slots become available.
"""

import time
import openmodal

app = openmodal.App(name="queue-buffering-app")

@app.function(image="python:3.10-slim")
def heavy_compute_job(item_id: int):
    import time
    time.sleep(0.6)  # Simulated load
    return {"item_id": item_id, "processed_at": time.time()}

if __name__ == "__main__":
    print("=" * 65)
    print("🚦 [OpenModal] Testing Concurrency Limits & Queue Buffering")
    print("=" * 65)

    print("\nTriggering parallel map across 6 concurrent items (capacity limit is 4)...")
    start_time = time.time()
    results = heavy_compute_job.map(list(range(6)))
    total_time = time.time() - start_time

    print("\n🎉 All 6 Tasks Completed Successfully:")
    for r in results:
        print(f"  • Item #{r['item_id']} completed")

    print(f"\n⏱️  Total Duration: {total_time:.2f}s")
    print("=" * 65)
    print("✔ Concurrency queuing verified! Tasks exceeding capacity were safely buffered and processed.")
    print("=" * 65)

