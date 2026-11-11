"""
Example 41: Zero-Copy Shared Memory Object Store (Plasma-grade IPC).
Demonstrates zero-copy sharing of large data buffers between functions and processes via /dev/shm.
"""
import time
import array
import openmodal

app = openmodal.App(name="plasma-app")

@app.function()
def compute_tensor_stats(ref_dict: dict) -> dict:
    """Consumes ObjectRef from shared memory with zero memory copies."""
    t0 = time.perf_counter()
    arr = openmodal.get(ref_dict)
    read_latency_us = (time.perf_counter() - t0) * 1_000_000

    # Compute array statistics directly on shared memory buffer
    mean_val = float(sum(arr[:1000])) / 1000.0
    return {
        "len": len(arr),
        "dtype": getattr(arr, "dtype", getattr(arr, "typecode", "unknown")),
        "sample_mean": mean_val,
        "read_latency_us": read_latency_us
    }

def main():
    print("=" * 70)
    print("⚡ OpenModal Example 41: Zero-Copy Plasma Shared Memory Object Store")
    print("=" * 70)

    # 1. Allocate large 2,000,000 float64 elements (~16 MB)
    n_elements = 2_000_000
    print(f"📊 Allocating {n_elements:,} double-precision float elements ({n_elements * 8 / (1024*1024):.1f} MB)...")
    orig_arr = array.array('d', (i * 0.05 for i in range(n_elements)))

    # 2. Put into OpenModal shared memory
    t0 = time.perf_counter()
    ref = openmodal.put(orig_arr)
    put_latency_ms = (time.perf_counter() - t0) * 1000
    print(f"✔ \033[32mopenmodal.put()\033[0m: Allocated {ref.size_bytes / (1024*1024):.1f} MB in {put_latency_ms:.2f}ms")
    print(f"   Handle: {ref}")

    # 3. Read back locally via zero-copy view
    t0 = time.perf_counter()
    view = openmodal.get(ref)
    local_read_us = (time.perf_counter() - t0) * 1_000_000
    print(f"⚡ Local Zero-Copy Read Latency: \033[1;36m{local_read_us:.2f} µs\033[0m")
    assert len(view) == n_elements
    assert view[0] == orig_arr[0] and view[10] == orig_arr[10]

    # 4. Pass ObjectRef to remote function
    print("🚀 Passing ObjectRef to remote function...")
    res = compute_tensor_stats.remote(ref.to_dict())
    print(f"✔ Remote Function Stats:")
    print(f"   • Elements:    {res['len']:,}")
    print(f"   • Sample Mean: {res['sample_mean']:.4f}")
    print(f"   • Read Time:   \033[1;32m{res['read_latency_us']:.2f} µs\033[0m (Zero-Copy Plasma!)")

    assert res["len"] == n_elements

    # 5. Free shared memory
    openmodal.free(ref)
    print("✔ Shared memory segment safely unlinked.")
    print("=" * 70)
    print("🎉 Example 41 passed successfully!\n")

if __name__ == "__main__":
    main()
