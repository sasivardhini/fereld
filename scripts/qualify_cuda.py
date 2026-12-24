"""Reproducible community NVIDIA CUDA & Docker GPU qualification script.

Outputs structured JSON with exact hardware specs, commit hash, and pass/fail.
Never simulates success when no NVIDIA GPU is present; returns BLOCKED_EXTERNAL.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import platform
import shutil
import subprocess
import sys
from typing import Any, Dict


def run_cuda_qualification(execute_docker_gpu: bool = True) -> Dict[str, Any]:
    commit = "unknown"
    git_bin = shutil.which("git")
    if git_bin:
        g = subprocess.run([git_bin, "rev-parse", "HEAD"], capture_output=True, text=True, check=False, timeout=5)
        if g.returncode == 0 and g.stdout.strip():
            commit = g.stdout.strip()

    nvidia_bin = shutil.which("nvidia-smi")
    if not nvidia_bin:
        return {
            "status": "BLOCKED_EXTERNAL",
            "reason": "nvidia-smi not found on host; requires contributed NVIDIA GPU hardware",
            "os": platform.system().lower(),
            "arch": platform.machine().lower(),
            "commit": commit,
            "gpus": [],
        }

    smi = subprocess.run(
        [nvidia_bin, "--query-gpu=uuid,name,memory.total,driver_version", "--format=csv,noheader"],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    if smi.returncode != 0 or not smi.stdout.strip():
        return {
            "status": "BLOCKED_EXTERNAL",
            "reason": f"nvidia-smi failed or returned no GPUs: {smi.stderr.strip()}",
            "os": platform.system().lower(),
            "arch": platform.machine().lower(),
            "commit": commit,
            "gpus": [],
        }

    fields = ("uuid", "name", "memory_total", "driver_version")
    gpus = [dict(zip(fields, row, strict=True))
            for row in csv.reader(smi.stdout.splitlines(), skipinitialspace=True) if row]
    if not gpus or len({gpu["uuid"] for gpu in gpus}) != len(gpus):
        raise ValueError("Expected unique GPU identifiers")
    image = ("pytorch/pytorch:2.5.1-cuda12.4-cudnn9-runtime@sha256:"
             "c8268a92a69bd500f8be0e665b2630ee006dadaf7bfbc24249141b15ff622755")
    docker_gpu_ok = None
    cuda_tensor_ok = False
    docker_err = ""
    if execute_docker_gpu:
        docker_bin = shutil.which("docker")
        if not docker_bin:
            return {"status": "FAILED", "reason": "docker not found", "commit": commit, "gpus": gpus}
        tensor_cmd = """
import time
import torch
if torch.cuda.device_count() != 1:
    raise RuntimeError("Expected exactly one visible GPU")
a = torch.ones((256, 256), device="cuda")
torch.cuda.synchronize()
started = time.perf_counter()
c = a @ a
torch.cuda.synchronize()
elapsed = (time.perf_counter() - started) * 1000
if not torch.all(c == 256).item():
    raise RuntimeError("Matrix product is incorrect")
print(f"TENSOR_OK {elapsed:.6f}ms {tuple(c.shape)}")
"""
        for gpu in gpus:
            try:
                chk = subprocess.run(
                    [docker_bin, "run", "--rm", "--gpus", "device=" + gpu["uuid"],
                     image, "python3", "-c", tensor_cmd],
                    capture_output=True, text=True, check=False, timeout=600,
                )
            except subprocess.TimeoutExpired:
                gpu.update(passthrough=False, tensor_ok=False, error="GPU command timed out")
                continue
            gpu.update(passthrough=chk.returncode == 0, tensor_ok=False)
            if chk.returncode:
                gpu["error"] = chk.stderr.strip()[:500]
                continue
            line = chk.stdout.strip().splitlines()
            parts = line[-1].split(maxsplit=2) if line else []
            if len(parts) == 3 and parts[0] == "TENSOR_OK" and parts[1].endswith("ms") and parts[2] == "(256, 256)":
                try:
                    elapsed = float(parts[1][:-2])
                except ValueError:
                    continue
                if math.isfinite(elapsed) and elapsed > 0:
                    gpu.update(tensor_ok=True, elapsed_ms=elapsed)
        docker_gpu_ok = all(g["passthrough"] for g in gpus)
        cuda_tensor_ok = all(g["tensor_ok"] for g in gpus)
        docker_err = "\n".join(g["error"] for g in gpus if g.get("error"))

    return {
        "status": ("PASS" if cuda_tensor_ok else "FAILED") if execute_docker_gpu else "INVENTORY_ONLY",
        "image": image,
        "scope": "individual devices",
        "os": platform.system().lower(),
        "arch": platform.machine().lower(),
        "commit": commit,
        "gpus": gpus,
        "docker_gpu_passthrough": docker_gpu_ok,
        "cuda_tensor_ok": cuda_tensor_ok,
        "docker_error": docker_err,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Community NVIDIA GPU qualification for Fereld")
    parser.add_argument("--no-docker", action="store_true", help="Skip Docker --gpus container test")
    args = parser.parse_args()
    result = run_cuda_qualification(execute_docker_gpu=not args.no_docker)
    print(json.dumps(result, indent=2))
    if result["status"] == "BLOCKED_EXTERNAL":
        sys.exit(2)
    if result["status"] == "FAILED":
        sys.exit(1)


if __name__ == "__main__":
    main()
