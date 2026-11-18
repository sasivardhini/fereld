"""
OpenModal Example 54: Inside-Container NVIDIA GPU & CUDA Verification.
Proves that a containerized task sees and can use an NVIDIA GPU via Docker
--gpus / DeviceRequest passthrough (nvidia-smi and PyTorch CUDA when present).
"""

import os
import sys
import openmodal

app = openmodal.App(name="nvidia-gpu-verify")
GPU_TYPE = os.environ.get("OPENMODAL_GPU_TYPE", "nvidia")


@app.function(image="python:3.10-slim", gpu=GPU_TYPE, timeout=120)
def verify_cuda_inside_container() -> dict:
    import shutil
    import subprocess

    info = {
        "nvidia_visible_devices": os.environ.get("NVIDIA_VISIBLE_DEVICES"),
        "cuda_visible_devices": os.environ.get("CUDA_VISIBLE_DEVICES"),
        "nvidia_smi_path": shutil.which("nvidia-smi"),
        "nvidia_smi_output": None,
        "torch_cuda_available": None,
        "torch_device_name": None,
    }

    if info["nvidia_smi_path"]:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total,driver_version", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"nvidia-smi failed inside container (exit {proc.returncode}): {proc.stderr.strip()}")
        info["nvidia_smi_output"] = proc.stdout.strip()
    else:
        raise RuntimeError(
            "nvidia-smi was not found inside the container. Ensure the worker host has NVIDIA drivers "
            "and NVIDIA Container Toolkit configured for Docker."
        )

    try:
        import torch  # Optional unless running on a CUDA PyTorch image

        info["torch_cuda_available"] = bool(torch.cuda.is_available())
        if info["torch_cuda_available"]:
            info["torch_device_name"] = torch.cuda.get_device_name(0)
            x = torch.ones((4, 4), device="cuda")
            info["tensor_sum"] = float(x.sum().item())
    except ImportError:
        info["torch_cuda_available"] = None

    return info


if __name__ == "__main__":
    print("=" * 70)
    print(f"OpenModal Example 54: Inside-Container NVIDIA GPU Verification (gpu={GPU_TYPE!r})")
    print("=" * 70)
    try:
        result = verify_cuda_inside_container.remote()
    except Exception as exc:
        print(f"\nVerification could not complete on this cluster: {exc}")
        print(
            "To run this check on an NVIDIA host:\n"
            "  1. Start an NVIDIA Linux worker with Docker + NVIDIA Container Toolkit.\n"
            "  2. Run `openmodal worker join --server http://<control-plane>:8080 --token <cluster-token>`.\n"
            "  3. Re-run `python examples/54_nvidia_gpu_verify.py` (or set OPENMODAL_GPU_TYPE=any)."
        )
        sys.exit(1)

    print("Inside-container GPU check succeeded:")
    for key, val in result.items():
        print(f"  {key}: {val}")
    assert result["nvidia_smi_output"], "Expected nvidia-smi output inside container"
