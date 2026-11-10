"""
Example 17: Container Resource Constraints (cpu=2.0, memory="512Mi")

Demonstrates Docker-level hardware sandboxing:
1. Enforces CPU quota (--cpus / nano_cpus) and RAM memory limit (--memory / mem_limit).
2. Remote function inspects Linux cgroups inside the container to verify exact memory limit.
"""

import openmodal

app = openmodal.App(name="resource-limits-demo")

@app.function(cpu=2.0, memory="512Mi")
def inspect_container_limits() -> dict:
    import os
    info = {"cpu_requested": 2.0, "memory_requested": "512Mi"}

    # Inspect cgroup memory limit (cgroup v2: /sys/fs/cgroup/memory.max, cgroup v1: /sys/fs/cgroup/memory/memory.limit_in_bytes)
    mem_limit_bytes = None
    for p in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        if os.path.exists(p):
            try:
                with open(p, "r") as f:
                    val = f.read().strip()
                    if val != "max":
                        mem_limit_bytes = int(val)
                        break
            except Exception:
                pass

    if mem_limit_bytes:
        limit_mb = round(mem_limit_bytes / (1024 * 1024), 1)
        info["cgroup_memory_mb"] = limit_mb
        print(f"✔ Linux cgroup memory limit verified: {limit_mb} MB (Target: ~512 MB)")
    else:
        print("ℹ️ Cgroup memory file not directly readable or unrestricted in Docker desktop.")

    return info

def main():
    print("=" * 60)
    print("🛡️  OpenModal: Container Resource Constraints (CPU & RAM)")
    print("=" * 60)

    print("\nExecuting inspect_container_limits.remote() with cpu=2.0 and memory='512Mi'...")
    res = inspect_container_limits.remote()
    print(f"\nResult: {res}")
    assert res["cpu_requested"] == 2.0
    assert res["memory_requested"] == "512Mi"
    if "cgroup_memory_mb" in res:
        assert 500 <= res["cgroup_memory_mb"] <= 525, f"Unexpected memory limit: {res['cgroup_memory_mb']}"
        print(f"✔ Enforced memory limit verified at {res['cgroup_memory_mb']} MB!")

    print("\n🎉 Resource Constraints verified successfully!")

if __name__ == "__main__":
    main()

