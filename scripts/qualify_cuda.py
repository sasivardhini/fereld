"""Reproducible community NVIDIA CUDA & Docker GPU qualification script.

Outputs structured JSON with exact hardware specs, commit hash, and pass/fail.
Never simulates success when no NVIDIA GPU is present; returns BLOCKED_EXTERNAL.
"""
from __future__ import annotations

import argparse
import json
import platform
import shutil
import subprocess
from typing import Any, Dict


def run_cuda_qualification(execute_docker_gpu: bool = True) -> Dict[str, Any]:
    commit = "unknown"
    git_bin = shutil.which("git")
    if git_bin:
        g = subprocess.run([git_bin, "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=False, timeout=5)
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

    gpus = [
        dict(zip(("uuid", "name", "memory_total", "driver_version"), [p.strip() for p in line.split(",")]))
        for line in smi.stdout.splitlines()
        if line.strip()
    ]

    docker_gpu_ok = None
    docker_err = ""
    if execute_docker_gpu:
        docker_bin = shutil.which("docker")
        if not docker_bin:
            return {"status": "FAILED", "reason": "docker not found", "commit": commit, "gpus": gpus}
        chk = subprocess.run(
            [docker_bin, "run", "--rm", "--gpus", "all", "nvidia/cuda:12.4.1-base-ubuntu22.04", "nvidia-smi", "-L"],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        docker_gpu_ok = chk.returncode == 0
        docker_err = chk.stderr.strip()

    return {
        "status": "PASS" if (docker_gpu_ok is not False) else "FAILED",
        "os": platform.system().lower(),
        "arch": platform.machine().lower(),
        "commit": commit,
        "gpus": gpus,
        "docker_gpu_passthrough": docker_gpu_ok,
        "docker_error": docker_err,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Community NVIDIA GPU qualification for OpenModal")
    parser.add_argument("--no-docker", action="store_true", help="Skip Docker --gpus container test")
    args = parser.parse_args()
    print(json.dumps(run_cuda_qualification(execute_docker_gpu=not args.no_docker), indent=2))


if __name__ == "__main__":
    main()
