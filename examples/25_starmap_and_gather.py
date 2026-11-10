"""
Example 25: Starmap & Gather (fn.starmap & openmodal.gather)
Demonstrates parallel execution with tuple argument unpacking (starmap)
and blocking on multiple asynchronous FunctionCall handles simultaneously (gather).
"""

import time
import openmodal

app = openmodal.App("example-starmap-gather")

@app.function()
def calculate_power(base: int, exponent: int) -> int:
    return base ** exponent

@app.function()
def multiply_add(a: int, b: int, c: int) -> int:
    return (a * b) + c

if __name__ == "__main__":
    print("🚀 Testing fn.starmap()...")

    # 1. Test starmap with 2 arguments
    inputs = [(2, 3), (3, 4), (5, 3), (10, 2)]
    starmap_results = calculate_power.starmap(inputs)
    print("✔ Starmap results (base ** exponent):", starmap_results)
    assert starmap_results == [8, 81, 125, 100], f"Unexpected starmap results: {starmap_results}"

    # 2. Test starmap with 3 arguments
    inputs_3 = [(2, 5, 10), (3, 4, 1), (10, 10, 50)]
    starmap_3_results = multiply_add.starmap(inputs_3)
    print("✔ Starmap (3 args) results ((a * b) + c):", starmap_3_results)
    assert starmap_3_results == [20, 13, 150], f"Unexpected starmap 3-args results: {starmap_3_results}"

    # 3. Test openmodal.gather(*calls)
    print("\n🚀 Testing openmodal.gather()...")
    call1 = calculate_power.spawn(2, 8)   # 256
    call2 = calculate_power.spawn(4, 3)   # 64
    call3 = multiply_add.spawn(7, 8, 4)  # 60

    print(f"⚡ Spawned calls: {call1.task_id[:8]}, {call2.task_id[:8]}, {call3.task_id[:8]}")
    gathered_results = openmodal.gather(call1, call2, call3)
    print("✔ Gathered results:", gathered_results)
    assert gathered_results == [256, 64, 60], f"Unexpected gather results: {gathered_results}"

    print("🎉 Example 25 (Starmap & Gather) PASSED perfectly!")

