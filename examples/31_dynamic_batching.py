"""
Example 31: Dynamic Micro-Batching (batched=True / max_batch_size=N / wait_ms=T)

Demonstrates automatically coalescing concurrent single-item invocations into
efficient batch executions for deep learning, embedding models, and LLM inference.
"""

import time
import concurrent.futures
import openmodal

app = openmodal.App("example-dynamic-batching")

# Define a batched function: accepts a batch (list) and returns a list of results
@app.function(batched=True, max_batch_size=4, wait_ms=100)
def embed_batch(texts: list) -> list:
    import time
    print(f"⚡ [Batch Worker] Processing batch of {len(texts)} items: {texts}")
    # Simulate embedding generation
    time.sleep(0.2)
    return [f"EMBEDDING({t.upper()})" for t in texts]

if __name__ == "__main__":
    print("=" * 70)
    print("⚡ OpenModal: Dynamic Micro-Batching Verification")
    print("=" * 70)

    # 1. Test concurrent individual callers coalescing into micro-batches
    prompts = [f"doc_{i}" for i in range(8)]
    print(f"👉 Launching 8 concurrent individual calls via .remote()...")

    results = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        future_map = {pool.submit(embed_batch.remote, p): p for p in prompts}
        for fut in concurrent.futures.as_completed(future_map):
            prompt = future_map[fut]
            res = fut.result()
            results[prompt] = res
            print(f"  • Result for '{prompt}': {res}")

    for p in prompts:
        assert p in results
        assert results[p] == f"EMBEDDING({p.upper()})"

    print("\n✔ All 8 concurrent calls succeeded with exact individual results!")

    # 2. Test batched .map() execution
    print("\n👉 Testing batched .map() over 12 items...")
    map_inputs = [f"item_{i}" for i in range(12)]
    map_results = list(embed_batch.map(map_inputs))
    print(f"✔ Batched Map completed with {len(map_results)} results:")
    for inp, out in zip(map_inputs, map_results):
        assert out == f"EMBEDDING({inp.upper()})"

    print("\n🎉 Example 31 (Dynamic Micro-Batching) PASSED successfully!")
