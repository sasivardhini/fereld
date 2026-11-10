import openmodal
import time

app = openmodal.App("volume-pipeline")

# 1. Custom Image defined purely in Python (installs pip package on demand)
custom_image = (
    openmodal.Image.debian_slim(python_version="3.10")
    .pip_install("cowsay")
)

# 2. Persistent Volume mounted to container
weights_volume = openmodal.Volume.persisted("checkpoint-storage")

@app.function(image=custom_image, volumes={"/weights": weights_volume})
def train_and_cache(epoch: int):
    import os
    import cowsay

    # Verify custom pip package works inside container
    cowsay.cow(f"OpenModal running epoch {epoch}!")

    # Check volume persistence
    state_file = "/weights/run_history.txt"
    runs = 0
    if os.path.exists(state_file):
        with open(state_file, "r") as f:
            runs = int(f.read().strip())

    runs += 1
    with open(state_file, "w") as f:
        f.write(str(runs))

    print(f"📦 [Volume] Persistent run count updated: {runs}")

    return {
        "status": "success",
        "current_epoch": epoch,
        "persistent_total_runs": runs,
        "volume_path": "/weights"
    }

if __name__ == "__main__":
    print("Testing Custom Image & Persistent Volume...")
    res = train_and_cache.remote(epoch=1)
    print("\n🎉 Result 1:", res)

    print("\nRunning second invocation to verify volume persistence...")
    res2 = train_and_cache.remote(epoch=2)
    print("\n🎉 Result 2:", res2)

