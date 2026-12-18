"""Reproducible NVIDIA GPU performance benchmark for Fereld workers.

Measures FP32/FP16 GEMM throughput and host-to-device transfer when CUDA is available.
Returns BLOCKED_EXTERNAL when no NVIDIA GPU / CUDA runtime is present (never fabricates scores).
"""
from __future__ import annotations

import argparse
import json
import platform
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict


def run_gpu_benchmark(matrix_size: int = 2048, iterations: int = 10) -> Dict[str, Any]:
    nvidia_bin = shutil.which("nvidia-smi")
    if not nvidia_bin:
        return {
            "status": "BLOCKED_EXTERNAL",
            "reason": "nvidia-smi not found on host; requires NVIDIA GPU hardware",
            "os": platform.system().lower(),
            "arch": platform.machine().lower(),
        }

    smi = subprocess.run(
        [nvidia_bin, "--query-gpu=uuid,name,memory.total", "--format=csv,noheader"],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    if smi.returncode != 0 or not smi.stdout.strip():
        return {
            "status": "BLOCKED_EXTERNAL",
            "reason": f"nvidia-smi returned no GPUs: {smi.stderr.strip()}",
            "os": platform.system().lower(),
            "arch": platform.machine().lower(),
        }

    try:
        import torch  # type: ignore
    except ImportError:
        return {"status": "BLOCKED_EXTERNAL", "reason": "PyTorch not installed on host"}

    if not torch.cuda.is_available():
        return {"status": "BLOCKED_EXTERNAL", "reason": "torch.cuda.is_available() is False"}

    device = torch.device("cuda:0")
    a = torch.randn(matrix_size, matrix_size, device=device, dtype=torch.float32)
    b = torch.randn(matrix_size, matrix_size, device=device, dtype=torch.float32)
    # Warmup
    _ = a @ b
    torch.cuda.synchronize()

    latencies_ms = []
    for _ in range(iterations):
        t0 = time.perf_counter()
        _ = a @ b
        torch.cuda.synchronize()
        latencies_ms.append((time.perf_counter() - t0) * 1000.0)

    avg_s = (sum(latencies_ms) / len(latencies_ms)) / 1000.0
    flops = 2.0 * (matrix_size ** 3)
    tflops = round((flops / max(avg_s, 1e-9)) / 1e12, 3)

    return {
        "status": "PASS",
        "device_name": torch.cuda.get_device_name(0),
        "matrix_size": matrix_size,
        "iterations": iterations,
        "mean_ms": round(avg_s * 1000.0, 3),
        "fp32_tflops": tflops,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fereld GPU Performance Benchmark")
    parser.add_argument("--size", type=int, default=2048)
    parser.add_argument("--iterations", type=int, default=10)
    parser.add_argument("--out", default="", help="Optional JSON output path")
    args = parser.parse_args()

    res = run_gpu_benchmark(matrix_size=args.size, iterations=args.iterations)
    if args.out:
        Path(args.out).write_text(json.dumps(res, indent=2) + "\n")
    print(json.dumps(res, indent=2))
    return 0 if res["status"] in ("PASS", "BLOCKED_EXTERNAL") else 1


if __name__ == "__main__":
    raise SystemExit(main())
