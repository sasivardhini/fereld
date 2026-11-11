"""
Example 43: Model Memory State Snapshotting & Sub-Millisecond Fast Restore.
Demonstrates checkpointing initialized neural network weights and pre-warmed
process state to disk memory snapshots, eliminating serverless cold-start penalties.
"""
import time
import openmodal

app = openmodal.App(name="snapshot-app")

class MockHeavyNeuralNetwork:
    def __init__(self, model_name: str = "llama-3-8b"):
        self.model_name = model_name
        # Simulate heavy weight initialization (e.g. allocating tensor buffers)
        time.sleep(0.35)  # Heavy initialization simulation
        self.weights = [i * 0.001 for i in range(100_000)]
        self.initialized_at = time.time()

    def predict(self, input_text: str) -> str:
        return f"Prediction for '{input_text}' from {self.model_name} (weights={len(self.weights)})"

@app.function(snapshot=True)
def run_fast_model_inference(input_text: str) -> dict:
    """Uses memory state snapshotting for instantaneous sub-millisecond warm recovery."""
    snapshot_id = "llama3_8b_pretrained"

    if openmodal.Snapshot.exists(snapshot_id):
        # FAST RESTORE: Sub-millisecond snapshot load
        t0 = time.perf_counter()
        model = openmodal.Snapshot.restore(snapshot_id)
        restore_latency_ms = (time.perf_counter() - t0) * 1000
        is_cold = False
    else:
        # COLD START: Heavy initial model allocation & weight parsing
        t0 = time.perf_counter()
        model = MockHeavyNeuralNetwork()
        restore_latency_ms = (time.perf_counter() - t0) * 1000
        # Capture memory state snapshot for all future calls
        openmodal.Snapshot.create(snapshot_id, model)
        is_cold = True

    prediction = model.predict(input_text)
    return {
        "prediction": prediction,
        "is_cold": is_cold,
        "init_latency_ms": restore_latency_ms
    }

def main():
    print("=" * 70)
    print("⚡ OpenModal Example 43: Model Memory Snapshots & Instant Restore")
    print("=" * 70)

    # 1. Clean existing snapshot for clean test
    snap_id = "llama3_8b_pretrained"
    import os
    snap_path = f"/tmp/openmodal_snapshots/{snap_id}.snap"
    if os.path.exists(snap_path):
        os.remove(snap_path)

    # 2. First Run: Cold Start (Generates and dumps memory snapshot)
    print("❄ Invocation 1 (Cold Start: Loading 100,000 model weights into memory)...")
    res1 = run_fast_model_inference.remote("Translate English to French")
    print(f"   • Status:       {'COLD START' if res1['is_cold'] else 'WARM'}")
    print(f"   • Init Latency: \033[33m{res1['init_latency_ms']:.2f}ms\033[0m")
    print(f"   • Result:       {res1['prediction']}")
    assert res1["is_cold"] is True

    # 3. Second Run: Instant Memory Snapshot Restore
    print("\n⚡ Invocation 2 (Fast Snapshot Restore from disk memory dump)...")
    res2 = run_fast_model_inference.remote("Summarize legal document")
    print(f"   • Status:       {'COLD START' if res2['is_cold'] else '⚡ FAST SNAPSHOT RESTORE'}")
    print(f"   • Init Latency: \033[1;32m{res2['init_latency_ms']:.2f}ms\033[0m")
    print(f"   • Result:       {res2['prediction']}")
    assert res2["is_cold"] is False

    speedup = res1["init_latency_ms"] / max(res2["init_latency_ms"], 0.01)
    print(f"\n🚀 \033[1;32mCold-Start Speedup Factor: {speedup:.1f}x faster!\033[0m")
    assert speedup > 5.0, "Expected significant speedup with memory snapshots"

    # 4. Inspect snapshot registry
    snapshots = openmodal.Snapshot.list()
    print(f"✔ Active Memory Snapshots ({len(snapshots)}):")
    for s in snapshots:
        print(f"   - {s['snapshot_id']}: {s['size_bytes'] / 1024:.1f} KB")

    print("=" * 70)
    print("🎉 Example 43 passed successfully!\n")

if __name__ == "__main__":
    main()
