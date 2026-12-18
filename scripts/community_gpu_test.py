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


def run_fereld_gpu_task(fereld_url: str, api_key: str) -> Dict[str, Any]:
    """Dispatch a real @app.function(gpu='any') CUDA check through a live Fereld control plane."""
    import os
    import fereld

    prev_url = os.environ.get("FERELD_URL")
    prev_key = os.environ.get("FERELD_API_KEY")
    try:
        os.environ["FERELD_URL"] = fereld_url.rstrip("/")
        if api_key:
            os.environ["FERELD_API_KEY"] = api_key
        app = fereld.App("community-gpu-qualification")

        @app.function(gpu="any", cpu=1.0, memory="2GiB")
        def verify_cuda_tensor() -> Dict[str, Any]:
            import os as _os
            cuda_devs = _os.getenv("CUDA_VISIBLE_DEVICES", "")
            if not cuda_devs or cuda_devs in ("none", "-1"):
                raise RuntimeError(f"CUDA_VISIBLE_DEVICES not bound: {cuda_devs!r}")
            return {"cuda_visible_devices": cuda_devs, "ok": True}

        result = app.run_remote(verify_cuda_tensor)
        return {"status": "PASS", "result": result}
    except Exception as exc:
        return {"status": "FAILED", "error": str(exc)}
    finally:
        if prev_url is None:
            os.environ.pop("FERELD_URL", None)
        else:
            os.environ["FERELD_URL"] = prev_url
        if prev_key is None:
            os.environ.pop("FERELD_API_KEY", None)
        else:
            os.environ["FERELD_API_KEY"] = prev_key


def build_community_report(
    execute_docker_gpu: bool = True,
    *,
    fereld_url: str = "",
    api_key: str = "",
) -> Dict[str, Any]:
    cuda_res = run_cuda_qualification(execute_docker_gpu=execute_docker_gpu)
    fereld_gpu = None
    if fereld_url and cuda_res.get("status") == "PASS":
        fereld_gpu = run_fereld_gpu_task(fereld_url, api_key)
    overall = cuda_res.get("status", "UNKNOWN")
    if fereld_gpu is not None and fereld_gpu.get("status") != "PASS":
        overall = "FAILED"
    return {
        "kit_version": "1.1",
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "host": {
            "os": platform.system(),
            "release": platform.release(),
            "arch": platform.machine(),
            "python": platform.python_version(),
        },
        "cuda_qualification": cuda_res,
        "fereld_gpu_dispatch": fereld_gpu,
        "status": overall,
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
    parser.add_argument("--fereld-url", default="", help="Optional Fereld control-plane URL for live GPU task dispatch")
    parser.add_argument("--api-key", default="", help="Bearer API key for --fereld-url")
    parser.add_argument("--out", default="community_gpu_report.json", help="Output JSON report path")
    args = parser.parse_args()

    report = build_community_report(
        execute_docker_gpu=not args.no_docker,
        fereld_url=args.fereld_url,
        api_key=args.api_key,
    )
    Path(args.out).write_text(json.dumps(report, indent=2) + "\n")
    print(format_markdown(report))
    print(f"Saved JSON report to {args.out}")
    return 0 if report["status"] in ("PASS", "BLOCKED_EXTERNAL") else 1


if __name__ == "__main__":
    raise SystemExit(main())
