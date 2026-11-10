"""
OpenModal Example 10: Specific GPU Model Routing and Filtering
Demonstrates routing tasks to specific GPU hardware (e.g., gpu="apple", gpu="4090", gpu="A100").
"""

import time
import openmodal

app = openmodal.App(name="gpu-routing-demo")

# 1. Target matching GPU on this host (Apple Silicon / Metal / MPS)
@app.function(image="python:3.10-slim", gpu="apple")
def run_on_apple_gpu():
    import sys
    return f"Executed on host platform: {sys.platform} with Apple GPU filter!"

# 2. Target specific NVIDIA GPU that is NOT currently connected
@app.function(image="python:3.10-slim", gpu="4090")
def run_on_rtx_4090():
    return "This should require an RTX 4090 node!"

if __name__ == "__main__":
    print("=" * 65)
    print("🎮 [OpenModal] Testing Specific GPU Model Routing & Filtering")
    print("=" * 65)

    print("\n1️⃣  Testing Matching GPU Request (gpu='apple'):")
    try:
        res = run_on_apple_gpu.remote()
        print(f"\033[32m✔ SUCCESS:\033[0m Task routed to matching worker: {res}")
    except Exception as e:
        print(f"\033[31m❌ Failed:\033[0m {e}")

    print("\n2️⃣  Testing Non-Existent GPU Request (gpu='4090'):")
    try:
        res = run_on_rtx_4090.remote()
        print(f"\033[31m❌ Unexpected Success:\033[0m {res}")
    except RuntimeError as e:
        print(f"\033[32m✔ EXPECTED REJECTION:\033[0m Control plane rejected unavailable GPU:")
        print(f"   {e}")

    print("\n" + "=" * 65)
    print("✔ GPU Filtering Verification Complete!")
    print("=" * 65)

