"""Qualify an actual Fereld-dispatched CUDA workload on a trusted NVIDIA worker."""

import argparse
import json
import platform
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path


def check_result(result, task, expected_worker, region, image):
    if not isinstance(result, dict):
        return False
    return (
        result.get("container") is True
        and result.get("cuda_available") is True
        and result.get("device_count") == 1
        and result.get("value") == 32.0
        and bool(result.get("device_name"))
        and bool(result.get("cuda_version"))
        and result.get("python_minor") == f"{sys.version_info.major}.{sys.version_info.minor}"
        and task.get("status") == "COMPLETED"
        and task.get("worker_id") == expected_worker
        and task.get("region") == region
        and task.get("image") == image
        and task.get("gpu") is True
    )


def run(args, report):
    import fereld
    from fereld.config import config

    if not config.api_key:
        raise RuntimeError("API key required")

    def api_get(path):
        req = urllib.request.Request(
            config.control_plane_url.rstrip("/") + path,
            headers={"Authorization": "Bearer " + config.api_key},
        )
        with urllib.request.urlopen(req, timeout=10) as response:
            return json.load(response)

    status = api_get("/api/status")
    workers = [w for w in status.get("workers", []) if w.get("region") == args.region]
    if len(workers) != 1 or workers[0].get("worker_id") != args.worker_id:
        report.update(status="BLOCKED", reason="Use a dedicated region containing only the expected worker.")
        return
    gpus = workers[0].get("gpus") or []
    if not any(str(g.get("uuid", "")).startswith("GPU-") for g in gpus):
        report.update(status="BLOCKED", reason="Expected worker has no registered NVIDIA GPU UUID.")
        return

    app = fereld.App("qualification-cuda")
    @app.function(image=args.image, gpu=True, region=args.region, timeout=args.timeout, retries=0)
    def probe():
        import os
        import sys
        import torch

        if not torch.cuda.is_available():
            raise RuntimeError("CUDA unavailable in dispatched container")
        a = torch.full((32, 32), 1.0, device="cuda")
        b = a @ a
        torch.cuda.synchronize()
        if not torch.all(b == 32).item():
            raise RuntimeError("Incorrect CUDA matrix product")
        return {
            "container": os.path.exists("/.dockerenv"),
            "cuda_available": torch.cuda.is_available(),
            "device_count": torch.cuda.device_count(),
            "device_name": torch.cuda.get_device_name(0),
            "cuda_version": torch.version.cuda,
            "value": float(b[0, 0].item()),
            "python_minor": f"{sys.version_info.major}.{sys.version_info.minor}",
        }

    start = time.monotonic()
    call = probe.spawn()
    report["task_id"] = call.task_id
    result = call.get(timeout=args.timeout + 30)
    task = api_get("/v1/tasks/" + urllib.parse.quote(call.task_id, safe=""))
    report["elapsed_seconds"] = round(time.monotonic() - start, 3)
    report["result"] = {key: result.get(key) for key in (
        "container", "cuda_available", "device_count", "device_name", "cuda_version", "value", "python_minor"
    )} if isinstance(result, dict) else None
    report["task"] = {key: task.get(key) for key in ("status", "worker_id", "region", "image", "gpu")}
    report["status"] = "PASS" if check_result(result, task, args.worker_id, args.region, args.image) else "FAILED"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker-id", required=True)
    parser.add_argument("--region", required=True, help="Dedicated region with one trusted NVIDIA worker")
    parser.add_argument("--image", required=True, help="Trusted PyTorch CUDA image; Python minor must match client")
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    report = {
        "status": "FAILED", "scope": "single GPU, Fereld scheduler and Docker execution",
        "worker_id": args.worker_id, "region": args.region, "image": args.image,
        "client_python": platform.python_version(),
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    try:
        run(args, report)
    except Exception as exc:
        report.update(status="FAILED", error_type=type(exc).__name__)
        if "task_id" in report:
            report["hint"] = "Inspect task logs with fereld logs and cancel the task if it is still running."
    with args.out.open("x", encoding="utf-8") as output:
        json.dump(report, output, indent=2)
        output.write("\n")
    print(f"{report['status']}: {args.out}")
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
