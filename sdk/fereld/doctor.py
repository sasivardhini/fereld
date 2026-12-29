"""Fereld environment and cluster diagnostics."""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import urllib.request
from typing import Any, Dict


def collect_diagnostics(api_url: str = "http://127.0.0.1:8080") -> Dict[str, Any]:
    arch = platform.machine().lower()
    arch_norm = "amd64" if arch in ("x86_64", "amd64") else ("arm64" if arch in ("arm64", "aarch64") else arch)
    docker_bin = shutil.which("docker")
    docker_ok = False
    if docker_bin:
        try:
            docker_ok = subprocess.run([docker_bin, "info"], capture_output=True, check=False, timeout=15).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            docker_ok = False

    compose_ok = False
    if docker_bin:
        try:
            compose_ok = subprocess.run([docker_bin, "compose", "version"], capture_output=True, check=False, timeout=15).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            compose_ok = False

    runsc_ok = shutil.which("runsc") is not None
    nvidia_bin = shutil.which("nvidia-smi")
    gpus = []
    if nvidia_bin:
        res = subprocess.run([nvidia_bin, "--query-gpu=name,memory.total", "--format=csv,noheader"], capture_output=True, text=True, check=False, timeout=5)
        if res.returncode == 0:
            gpus = [line.strip() for line in res.stdout.splitlines() if line.strip()]

    api_healthy = False
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"{api_url.rstrip('/')}/health/ready", timeout=2.0) as resp:
            api_healthy = resp.status == 200
    except Exception:
        api_healthy = False

    return {
        "os": platform.system().lower(),
        "arch": arch_norm,
        "python": sys.version.split()[0],
        "python_ok": sys.version_info >= (3, 10),
        "docker_installed": bool(docker_bin),
        "docker_daemon_ok": docker_ok,
        "docker_compose_ok": compose_ok,
        "gvisor_runsc_installed": runsc_ok,
        "nvidia_smi_installed": bool(nvidia_bin),
        "gpus": gpus,
        "database_backend": "postgresql" if os.getenv("FERELD_DATABASE_URL", "").startswith("postgres") else "sqlite",
        "control_plane_healthy": api_healthy,
    }


def print_diagnostics(api_url: str, *, as_json: bool = False) -> None:
    diag = collect_diagnostics(api_url)
    if as_json:
        print(json.dumps(diag, indent=2))
    else:
        print(f"OS/Arch:        {diag['os']}/{diag['arch']}")
        print(f"Python:         {diag['python']} ({'ok' if diag['python_ok'] else 'upgrade required'})")
        print(f"Docker Daemon:  {'ok' if diag['docker_daemon_ok'] else ('installed but stopped' if diag['docker_installed'] else 'not found')}")
        print(f"Docker Compose: {'ok' if diag['docker_compose_ok'] else 'not found, needed by fereld host'}")
        print(f"gVisor (runsc): {'ok' if diag['gvisor_runsc_installed'] else 'not found'}")
        print(f"NVIDIA GPUs:    {len(diag['gpus'])} detected ({', '.join(diag['gpus']) if diag['gpus'] else 'none'})")
        print(f"DB Backend:     {diag['database_backend']}")
        print(f"Control Plane:  {'healthy' if diag['control_plane_healthy'] else 'offline'}")


def print_recovery_diagnostics(project: str | None, database: str | None) -> int:
    from .recovery import recovery_preflight

    if not project or not database:
        print("Recovery readiness requires --host-project and --database together", file=sys.stderr)
        return 1
    try:
        print(json.dumps(recovery_preflight(project, database), indent=2))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Recovery readiness check failed: {exc}", file=sys.stderr)
        return 1
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Fereld environment diagnostics")
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    parser.add_argument("--api-url", default=os.getenv("FERELD_API_URL", "http://127.0.0.1:8080"))
    args = parser.parse_args()
    print_diagnostics(args.api_url, as_json=args.json)


if __name__ == "__main__":
    main()
