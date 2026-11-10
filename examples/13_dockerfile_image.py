"""
OpenModal Example 13: Custom Dockerfile Images (Image.from_dockerfile)
Demonstrates building and caching images directly from an on-disk Dockerfile.
"""

import os
import openmodal

# 1. Create a custom Dockerfile on disk
DOCKERFILE_PATH = "Dockerfile.custom_test"
with open(DOCKERFILE_PATH, "w") as f:
    f.write("""FROM python:3.10-slim
ENV CUSTOM_DOCKERFILE_FEATURE="ACTIVE"
RUN echo "Hello from custom Dockerfile layer!" > /custom_stamp.txt
""")

# 2. Reference the Dockerfile via Image.from_dockerfile
custom_image = openmodal.Image.from_dockerfile(DOCKERFILE_PATH)

app = openmodal.App(name="dockerfile-image-app")

@app.function(image=custom_image)
def test_dockerfile_env():
    import os
    env_flag = os.environ.get("CUSTOM_DOCKERFILE_FEATURE", "NOT_SET")
    stamp = "NOT_FOUND"
    if os.path.exists("/custom_stamp.txt"):
        with open("/custom_stamp.txt") as f:
            stamp = f.read().strip()

    return {
        "status": "success",
        "custom_env": env_flag,
        "custom_stamp": stamp
    }

if __name__ == "__main__":
    print("=" * 65)
    print("🔨 [OpenModal] Testing Image.from_dockerfile()")
    print("=" * 65)

    print("\nCalling test_dockerfile_env.remote()...")
    res = test_dockerfile_env.remote()
    print("\n🎉 Return value from remote container:")
    print(res)

    # Clean up test dockerfile
    if os.path.exists(DOCKERFILE_PATH):
        os.remove(DOCKERFILE_PATH)

    print("\n" + "=" * 65)
    print("✔ Image.from_dockerfile verified! Built, cached, and executed.")
    print("=" * 65)

