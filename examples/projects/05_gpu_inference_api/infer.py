"""Text generation with a small Hugging Face model on a Fereld GPU worker.

Requests any NVIDIA GPU (gpu="any"), loads a small causal language model with
transformers + torch on that GPU, generates text, and reports the device used.

Usage:
    python infer.py "Self-hosting GPUs is"
    python infer.py "Self-hosting GPUs is" --max-new-tokens 48

Environment (read where you run this script and forwarded to the worker):
    GPU_EXAMPLE_MODEL      Hugging Face model id (default distilgpt2)
    GPU_EXAMPLE_ALLOW_CPU  "1" requests no GPU and runs on CPU. Otherwise the
                           function refuses to run without CUDA.
"""
import argparse
import json
import os
import sys
import time

import fereld

MODEL_ID = os.getenv("GPU_EXAMPLE_MODEL", "distilgpt2")
ALLOW_CPU = os.getenv("GPU_EXAMPLE_ALLOW_CPU", "") == "1"


def select_device(cuda_available: bool, allow_cpu: bool) -> str:
    if cuda_available:
        return "cuda"
    if allow_cpu:
        return "cpu"
    raise RuntimeError(
        "CUDA is not available in this container and GPU_EXAMPLE_ALLOW_CPU is not '1'. "
        "Check the worker's NVIDIA driver and container toolkit (nvidia-smi inside a container)."
    )


app = fereld.App("gpu-inference-api")

# torch from PyPI on Linux x86_64 ships with CUDA libraries; the host needs only the
# NVIDIA driver and the NVIDIA Container Toolkit.
image = (
    fereld.Image.debian_slim()
    .pip_install("torch>=2.2,<3", "transformers>=4.40,<5")
    .env({"NVIDIA_DRIVER_CAPABILITIES": "compute,utility"})
)
settings = fereld.Secret.from_dict({
    "GPU_EXAMPLE_MODEL": MODEL_ID,
    "GPU_EXAMPLE_ALLOW_CPU": "1" if ALLOW_CPU else "0",
})


@app.function(image=image, gpu=False if ALLOW_CPU else "any", cpu=2.0, memory="8GiB",
              timeout=900, secrets=[settings])
def generate(prompt: str, max_new_tokens: int = 32) -> dict:
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer

    device = select_device(torch.cuda.is_available(), os.environ.get("GPU_EXAMPLE_ALLOW_CPU") == "1")
    model_id = os.environ.get("GPU_EXAMPLE_MODEL", "distilgpt2")

    t0 = time.perf_counter()
    tokenizer = AutoTokenizer.from_pretrained(model_id)
    model = AutoModelForCausalLM.from_pretrained(model_id).to(device).eval()
    load_s = time.perf_counter() - t0

    inputs = tokenizer(prompt, return_tensors="pt").to(device)
    t1 = time.perf_counter()
    with torch.no_grad():
        output = model.generate(
            **inputs,
            max_new_tokens=max(1, min(int(max_new_tokens), 256)),
            do_sample=False,
            pad_token_id=tokenizer.eos_token_id,
        )
    if device == "cuda":
        torch.cuda.synchronize()
    gen_s = time.perf_counter() - t1

    new_tokens = output[0][inputs["input_ids"].shape[1]:]
    return {
        "model": model_id,
        "device": device,
        "gpu_name": torch.cuda.get_device_name(0) if device == "cuda" else None,
        "cuda_visible_devices": os.environ.get("CUDA_VISIBLE_DEVICES", ""),
        "torch": torch.__version__,
        "torch_cuda": torch.version.cuda,
        "prompt": prompt,
        "completion": tokenizer.decode(new_tokens, skip_special_tokens=True),
        "new_tokens": int(new_tokens.shape[0]),
        "load_seconds": round(load_s, 2),
        "generate_seconds": round(gen_s, 3),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Small-model text generation on a Fereld GPU worker")
    parser.add_argument("prompt", nargs="?", default="Running your own GPU cluster means")
    parser.add_argument("--max-new-tokens", type=int, default=32)
    args = parser.parse_args(argv)
    print(json.dumps(generate.remote(args.prompt, max_new_tokens=args.max_new_tokens), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
