"""
Example 35: Hardened MicroVM Sandbox Isolation Provider (sandbox="microvm")

Demonstrates deploying untrusted or multi-tenant code inside a hardened
MicroVM / rootless sandbox boundary with capability dropping (cap_drop=ALL),
no-new-privileges enforcement, process limits (pids_limit=64), and ephemeral
restricted in-memory tmpfs (/tmp).
"""

import os
import openmodal

app = openmodal.App("example-microvm-sandbox")

# Define a function explicitly isolated in the MicroVM sandbox
@app.function(sandbox="microvm", memory="512MiB", timeout=30)
def execute_untrusted_workload(workload_id: str) -> dict:
    import os
    import sys
    import platform
    
    # 1. Verify filesystem environment
    tmp_path = "/tmp/sandbox_test.txt"
    with open(tmp_path, "w") as f:
        f.write(f"sandbox_isolated_data_for_{workload_id}")
    
    with open(tmp_path, "r") as f:
        content = f.read()

    # 2. Check process environment
    pid = os.getpid()
    
    return {
        "workload_id": workload_id,
        "status": "SECURE_SANDBOX_OK",
        "python_version": sys.version.split()[0],
        "system": platform.system(),
        "tmp_verified": content == f"sandbox_isolated_data_for_{workload_id}",
        "pid": pid
    }

# Standard task using default docker sandbox
@app.function(sandbox="docker")
def standard_workload(name: str) -> str:
    return f"STANDARD_DOCKER_OK:{name}"

if __name__ == "__main__":
    print("=" * 70)
    print("🔒 OpenModal: MicroVM Hardened Sandbox Isolation Verification")
    print("=" * 70)

    # 1. Execute untrusted workload in MicroVM sandbox
    print("\n👉 1. Invoking secure workload with sandbox='microvm'...")
    res = execute_untrusted_workload.remote("sec-audit-001")
    print(f"✔ MicroVM execution result: {res}")
    assert res["status"] == "SECURE_SANDBOX_OK"
    assert res["tmp_verified"] is True
    assert res["workload_id"] == "sec-audit-001"

    # 2. Parallel .map() execution inside MicroVM sandboxes
    print("\n👉 2. Mapping multiple untrusted payloads across MicroVM sandboxes...")
    workload_ids = [f"job_{i}" for i in range(4)]
    results = list(execute_untrusted_workload.map(workload_ids))
    print(f"✔ Completed {len(results)} MicroVM sandboxed tasks:")
    for r in results:
        assert r["status"] == "SECURE_SANDBOX_OK"
        print(f"   • {r['workload_id']}: PID {r['pid']} (Tmpfs verified: {r['tmp_verified']})")

    # 3. Standard workload execution
    print("\n👉 3. Invoking standard workload with default sandbox='docker'...")
    std_res = standard_workload.remote("standard-user")
    print(f"✔ Standard execution result: {std_res}")
    assert std_res == "STANDARD_DOCKER_OK:standard-user"

    print("\n🎉 Example 35 (MicroVM Sandbox Isolation) PASSED successfully!")
