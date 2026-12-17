"""
Fereld Example 11: Shared Cloud Storage for Volumes (S3/MinIO Sync)
Demonstrates persistent named volumes with multi-server cloud synchronization.
"""

import time
import fereld

app = fereld.App(name="cloud-volume-app")

# The worker operator must configure FERELD_S3_BUCKET and credentials.
# The volume name determines the object prefix; without configured S3,
# this is a local persistent volume, not cross-machine storage.
cloud_vol = fereld.Volume.persisted(name="shared-checkpoints")

@app.function(
    image="python:3.10-slim",
    volumes={"/checkpoints": cloud_vol}
)
def train_and_save_checkpoint(epoch: int, loss: float):
    import os
    import time

    os.makedirs("/checkpoints", exist_ok=True)
    checkpoint_file = f"/checkpoints/model_epoch_{epoch}.txt"

    with open(checkpoint_file, "w") as f:
        f.write(f"Checkpoint Epoch {epoch}\nLoss: {loss}\nTimestamp: {time.time()}\n")

    # List all files currently in the shared volume
    all_files = sorted(os.listdir("/checkpoints"))
    return {
        "saved_file": checkpoint_file,
        "total_files_in_volume": len(all_files),
        "files": all_files
    }

if __name__ == "__main__":
    print("=" * 65)
    print("[Fereld] Testing Shared Cloud Storage for Volumes (S3/MinIO)")
    print("=" * 65)

    print("\n1. Running Remote Job 1: Saving Epoch 1 Checkpoint...")
    res1 = train_and_save_checkpoint.remote(epoch=1, loss=0.452)
    print(f"Result: {res1}")

    print("\n2. Running Remote Job 2: Saving Epoch 2 Checkpoint...")
    res2 = train_and_save_checkpoint.remote(epoch=2, loss=0.281)
    print(f"Result: {res2}")

    print("\n" + "=" * 65)
    print("Volume contents observed across these invocations (not proof of cross-machine sync).")
    print(f"Total Checkpoints in Volume: {res2['total_files_in_volume']}")
    print(f"Files: {res2['files']}")
    print("=" * 65)

