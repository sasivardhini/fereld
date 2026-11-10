"""
Example 18: Local Directory & Code Mounts (openmodal.Mount)

Demonstrates syncing local files and Python modules directly into remote
containers without rebuilding Docker images.
1. Local directory with helper code and configuration is mounted into /workspace/config.
2. Remote function imports and executes the mounted local code seamlessly.
"""

import os
import shutil
import openmodal

# Setup a local directory with sample data and python module
LOCAL_DIR = "/tmp/openmodal_test_mount"
os.makedirs(LOCAL_DIR, exist_ok=True)

with open(os.path.join(LOCAL_DIR, "config.json"), "w") as f:
    f.write('{"model_name": "llama-3-8b", "batch_size": 32, "quantization": "4-bit"}')

with open(os.path.join(LOCAL_DIR, "calculator.py"), "w") as f:
    f.write("""# Mounted custom module
def multiply_add(a, b, c):
    return (a * b) + c
""")

app = openmodal.App(name="mount-demo")

# Mount local folder into /workspace/app_data
mount = openmodal.Mount.from_local_dir(
    local_path=LOCAL_DIR,
    remote_path="/workspace/app_data"
)

@app.function(mounts=[mount])
def process_with_mounts(x: int, y: int, z: int) -> dict:
    import json
    import sys
    sys.path.append("/workspace/app_data")
    import calculator  # Import mounted local Python file!

    # Read mounted json file
    with open("/workspace/app_data/config.json", "r") as f:
        cfg = json.load(f)

    calc_val = calculator.multiply_add(x, y, z)
    print(f"✔ Mounted calculator module returned: ({x} * {y}) + {z} = {calc_val}")
    print(f"✔ Mounted config read: {cfg['model_name']} with batch size {cfg['batch_size']}")

    return {
        "calc_result": calc_val,
        "model_name": cfg["model_name"],
        "batch_size": cfg["batch_size"]
    }

def main():
    print("=" * 60)
    print("📁 OpenModal: Local Code & Directory Mounts (openmodal.Mount)")
    print("=" * 60)

    print(f"\nMounting local path {LOCAL_DIR} into container /workspace/app_data...")
    res = process_with_mounts.remote(5, 10, 3)

    print(f"\nRemote Result: {res}")
    assert res["calc_result"] == 53  # (5 * 10) + 3
    assert res["model_name"] == "llama-3-8b"
    assert res["batch_size"] == 32

    # Clean up local temp directory
    shutil.rmtree(LOCAL_DIR, ignore_errors=True)
    print("\n🎉 Local Directory Code Mounts verified successfully!")

if __name__ == "__main__":
    main()

