"""
OpenModal Example 09: Container Keep-Warm (keep_warm=30)
Demonstrates 0ms warm execution by keeping containers alive across consecutive calls.
"""

import time
import openmodal

app = openmodal.App(name="keep-warm-demo")

# keep_warm=30 instructs OpenModal to keep this container alive for 30s after each call
@app.function(image="python:3.10-slim", keep_warm=30)
def fast_inference(x: int):
    import time
    return {
        "input": x,
        "square": x * x,
        "container_time": time.time()
    }

if __name__ == "__main__":
    print("=" * 65)
    print("🔥 [OpenModal] Testing Container Keep-Warm (keep_warm=30)")
    print("=" * 65)

    print("\n1️⃣  First Call (Cold Start - Booting Container):")
    t0 = time.time()
    res1 = fast_inference.remote(10)
    t1 = time.time()
    cold_duration = t1 - t0
    print(f"Result: {res1}")
    print(f"⏱️  Cold Start Duration: \033[33m{cold_duration:.3f}s\033[0m")

    print("\n2️⃣  Second Call (Warm Execution - Container Reused):")
    t2 = time.time()
    res2 = fast_inference.remote(20)
    t3 = time.time()
    warm_duration_1 = t3 - t2
    print(f"Result: {res2}")
    print(f"⏱️  Warm Call Duration: \033[32m{warm_duration_1:.3f}s\033[0m")

    print("\n3️⃣  Third Call (Warm Execution - Container Reused):")
    t4 = time.time()
    res3 = fast_inference.remote(30)
    t5 = time.time()
    warm_duration_2 = t5 - t4
    print(f"Result: {res3}")
    print(f"⏱️  Warm Call Duration: \033[32m{warm_duration_2:.3f}s\033[0m")

    speedup = cold_duration / max(warm_duration_1, 0.001)
    print("\n" + "=" * 65)
    print(f"✔ Keep-Warm Success: Warm calls are \033[1m{speedup:.1f}x faster\033[0m than cold boot!")
    print("=" * 65)

