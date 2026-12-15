"""Community GPU Test Kit: runs CUDA + Fereld GPU discovery checks and formats a submittable report."""
from __future__ import annotations

import argparse
import json
import platform
import sys
import time
from pathlib import Path
from typing import Any, Dict

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.qualify_cuda import run_cuda_qualification  # noqa: E402


def build_community_report(execute_docker_gpu: bool = True) -> Dict[str, Any]:
    cuda_res = run_cuda_qualification(execute_docker_gpu=execute_docker_gpu)
    return {
        "kit_version": "1.0",
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "host": {
            "os": platform.system(),
            "release": platform.release(),
            "arch": platform.machine(),
            "python": platform.python_version(),
        },
        "cuda_qualification": cuda_res,
        "status": cuda_res.get("status", "UNKNOWN"),
    }


def format_markdown(report: Dict[str, Any]) -> str:
    cq = report["cuda_qualification"]
    gpus = cq.get("gpus") or []
    gpu_lines = "\n".join(
        f"- `{g.get('name', 'unknown')}` (VRAM: `{g.get('memory_total', '?')}`, driver: `{g.get('driver_version', '?')}`)"
        for g in gpus
    ) or "- None detected"
    return (
        "### Fereld Community GPU Test Report\n"
        f"- **Status:** `{report['status']}`\n"
        f"- **Commit:** `{cq.get('commit', 'unknown')}`\n"
        f"- **Host:** `{report['host']['os']} {report['host']['arch']}` (Python `{report['host']['python']}`)\n"
        f"- **Docker GPU Passthrough:** `{cq.get('docker_gpu_passthrough')}`\n"
        f"- **CUDA Tensor Check:** `{cq.get('cuda_tensor_ok')}`\n"
        f"- **Detected GPUs:**\n{gpu_lines}\n"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Fereld Community GPU Test Kit")
    parser.add_argument("--no-docker", action="store_true", help="Skip Docker GPU container tensor check")
    parser.add_argument("--out", default="community_gpu_report.json", help="Output JSON report path")
    args = parser.parse_args()

    report = build_community_report(execute_docker_gpu=not args.no_docker)
    Path(args.out).write_text(json.dumps(report, indent=2) + "\n")
    print(format_markdown(report))
    print(f"Saved JSON report to {args.out}")
    return 0 if report["status"] in ("PASS", "BLOCKED_EXTERNAL") else 1


if __name__ == "__main__":
    raise SystemExit(main())
