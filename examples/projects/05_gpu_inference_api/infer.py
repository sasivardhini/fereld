"""GPU inference API example targeting NVIDIA workers with fail-closed GPU allocation."""
import fereld

app = fereld.App("gpu-inference-api")


@app.function(gpu="any", cpu=2.0, memory="4GiB")
def infer_embedding(text: str) -> dict:
    import os
    return {
        "cuda_visible_devices": os.getenv("CUDA_VISIBLE_DEVICES", ""),
        "text_length": len(text),
    }


if __name__ == "__main__":
    print(app.run_remote(infer_embedding, "Hello from Fereld GPU worker"))
