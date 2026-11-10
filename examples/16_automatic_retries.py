"""
Example 16: Automatic Task Retries (retries=2, retry_backoff=1.5)

Demonstrates automatic fault tolerance and resilient execution:
1. Function configured with retries=2.
2. First attempt fails due to simulated transient error / crash.
3. OpenModal Control Plane automatically catches the failure and logs retry warnings.
4. OpenModal waits for exponential backoff and re-dispatches the task to an available worker.
5. Second attempt succeeds and the client receives the result cleanly!
"""

import openmodal

app = openmodal.App(name="retry-demo")
state_dict = openmodal.Dict("retry-test-state")

@app.function(retries=2, retry_backoff=1.5)
def flaky_compute(job_key: str) -> str:
    import openmodal
    import time
    d = openmodal.Dict("retry-test-state")
    attempt = d.get(job_key, 0) + 1
    d[job_key] = attempt

    print(f"Executing remote attempt #{attempt} for job '{job_key}'...")
    if attempt == 1:
        print("💥 Simulating transient container crash / OOM!")
        raise RuntimeError("Transient network / memory error")
    
    print("✔ Transient error resolved! Remote computation succeeded.")
    return f"Success on attempt #{attempt}"

def main():
    print("=" * 60)
    print("🔁 OpenModal: Automatic Task Retries & Exponential Backoff")
    print("=" * 60)

    job_key = f"job-{int(time.time())}"
    state_dict[job_key] = 0

    print(f"\nInvoking flaky_compute.remote('{job_key}') with retries=2...")
    result = flaky_compute.remote(job_key)

    print(f"\n✔ Final Remote Result: \033[32m{result}\033[0m")
    assert result == "Success on attempt #2", f"Expected 'Success on attempt #2', got: {result}"
    print("🎉 Automatic Task Retries verified successfully!")

if __name__ == "__main__":
    import time
    main()
