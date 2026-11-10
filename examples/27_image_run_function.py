"""
Example 27: Image.run_function() - Bake Assets & Model Weights at Image Build-Time
Demonstrates executing a Python function during Docker container image building,
committing the filesystem changes (downloaded weights/data) directly into the cached Docker layer.
"""

import os
import openmodal

app = openmodal.App("example-run-function")

# Define build-time Python function that bakes assets into the image layer
def bake_model_weights():
    import os
    os.makedirs("/opt/models", exist_ok=True)
    with open("/opt/models/weights.bin", "w") as f:
        f.write("OPENMODAL_PRE_BAKED_WEIGHTS_V1")
    print("🔥 [bake_model_weights] Wrote /opt/models/weights.bin during Docker build!", flush=True)

# Build image with the Python function executed at build time
image = (
    openmodal.Image.debian_slim()
    .run_function(bake_model_weights)
)

@app.function(image=image)
def verify_baked_weights() -> dict:
    import os
    path = "/opt/models/weights.bin"
    exists = os.path.exists(path)
    content = ""
    if exists:
        with open(path, "r") as f:
            content = f.read().strip()

    return {
        "file_exists": exists,
        "content": content,
        "status": "BAKED_IMAGE_VERIFIED"
    }

if __name__ == "__main__":
    print("🚀 Testing Image.run_function() build-time execution...")
    res = verify_baked_weights.remote()
    print("✔ Execution Result:", res)
    assert res["file_exists"] is True, f"Expected /opt/models/weights.bin to exist! Got: {res}"
    assert res["content"] == "OPENMODAL_PRE_BAKED_WEIGHTS_V1", f"Unexpected content: {res}"
    print("🎉 Example 27 (Image.run_function) PASSED perfectly!")

