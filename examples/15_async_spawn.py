"""
Example 15: Asynchronous Background Jobs (.spawn() & .get())

Demonstrates Modal-style non-blocking async execution:
1. Spawning remote tasks in the background without waiting.
2. Checking task status (QUEUED, RUNNING, COMPLETED).
3. Blocking on .get() when results are required.
4. Spawning multiple background tasks and collecting them.
"""

import time
import openmodal

app = openmodal.App(name="async-spawn-demo")

@app.function()
def slow_square(x: int) -> int:
    import time
    print(f"Computing square of {x} remotely...")
    time.sleep(1)
    return x * x

def main():
    print("=" * 60)
    print("🚀 OpenModal: Asynchronous Job Spawning (.spawn() & .get())")
    print("=" * 60)

    # 1. Spawn a single job non-blocking
    print("\n[Step 1] Spawning slow_square.spawn(7)...")
    t0 = time.time()
    call = slow_square.spawn(7)
    spawn_time = time.time() - t0
    print(f"✔ Spawn returned immediately in {spawn_time:.4f}s! Task ID: {call.task_id[:8]}")

    print(f"Current task status: {call.status()}")
    print("Doing local work while remote function executes in parallel...")
    time.sleep(0.5)
    print(f"Current task status: {call.status()}")

    print("Waiting for result with call.get()...")
    res = call.get(timeout=30)
    print(f"✔ call.get() returned result: {res} (Expected: 49)")
    assert res == 49, f"Expected 49, got {res}"

    # 2. Spawn a fan-out batch of 3 tasks in parallel
    print("\n[Step 2] Spawning 3 background tasks in parallel...")
    calls = [slow_square.spawn(i) for i in (3, 5, 9)]
    print(f"Spawned 3 tasks: {[c.task_id[:8] for c in calls]}")

    print("Gathering results with .get()...")
    t0 = time.time()
    results = [c.get(timeout=30) for c in calls]
    total_time = time.time() - t0
    print(f"✔ All 3 tasks finished in {total_time:.2f}s! Results: {results} (Expected: [9, 25, 81])")
    assert results == [9, 25, 81], f"Unexpected results: {results}"

    print("\n🎉 Asynchronous Background Jobs verified successfully!")

if __name__ == "__main__":
    main()

