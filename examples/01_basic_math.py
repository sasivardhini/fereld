import openmodal
import time

app = openmodal.App("math-pipeline")

@app.function(image="python:3.10-slim")
def calculate_primes(limit: int):
    import platform
    import os
    print(f"🚀 Running remotely inside isolated container!")
    print(f"🖥️  Container OS: {platform.system()} {platform.release()}")
    print(f"🐍 Python Version: {platform.python_version()}")
    print(f"📦 PID: {os.getpid()}")
    print(f"Calculating primes up to {limit:,}...")

    primes = []
    for num in range(2, limit):
        if all(num % i != 0 for i in range(2, int(num**0.5) + 1)):
            primes.append(num)

    print(f"Found {len(primes):,} primes!")
    return {
        "count": len(primes),
        "largest": primes[-1] if primes else None,
        "sample": primes[:5]
    }

if __name__ == "__main__":
    print("Calling calculate_primes.remote(50000)...")
    start = time.time()
    result = calculate_primes.remote(50000)
    elapsed = time.time() - start

    print("\n🎉 Return value received from remote worker:")
    print(result)
    print(f"⏱️ Total round-trip time: {elapsed:.2f}s")
