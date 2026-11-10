"""
Example 23: Image.run_commands() - Raw Shell Commands During Container Image Build
Demonstrates executing arbitrary shell commands during Docker container build layer caching.
"""

import openmodal

app = openmodal.App("example-run-commands")

# Define a custom container image with raw shell commands executed during build
custom_image = (
    openmodal.Image.debian_slim()
    .run_commands(
        "echo 'OpenModal Build Layer Active' > /tmp/build_marker.txt",
        "mkdir -p /opt/openmodal_custom && echo 'v1.0' > /opt/openmodal_custom/version"
    )
)

@app.function(image=custom_image)
def verify_build_layer() -> dict:
    import os
    marker_content = ""
    version_content = ""

    if os.path.exists("/tmp/build_marker.txt"):
        with open("/tmp/build_marker.txt", "r") as f:
            marker_content = f.read().strip()

    if os.path.exists("/opt/openmodal_custom/version"):
        with open("/opt/openmodal_custom/version", "r") as f:
            version_content = f.read().strip()

    return {
        "marker": marker_content,
        "version": version_content,
        "status": "BUILD_COMMANDS_VERIFIED"
    }

if __name__ == "__main__":
    print("🚀 Testing Image.run_commands()...")
    res = verify_build_layer.remote()
    print("✔ Execution Result:", res)
    assert res["marker"] == "OpenModal Build Layer Active", f"Expected marker file, got: {res}"
    assert res["version"] == "v1.0", f"Expected version v1.0, got: {res}"
    print("🎉 Example 23 (Image.run_commands) PASSED perfectly!")

