"""
Phase 5 — BuildKit / Docker Compose / Buildpacks Build Runner.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional


def build_image_plan(
    *,
    repo_dir: str,
    image_tag: str,
    build_type: str = "dockerfile",
    dockerfile_path: str = "Dockerfile",
    compose_path: str = "docker-compose.yml",
) -> List[str]:
    """Constructs the exact non-interactive build command for Dockerfile, Compose, or Buildpacks."""
    bt = (build_type or "dockerfile").lower().strip()
    if bt == "dockerfile":
        return ["docker", "buildx", "build", "--load", "-f", dockerfile_path, "-t", image_tag, repo_dir]
    if bt == "compose":
        return ["docker", "compose", "-f", str(Path(repo_dir) / compose_path), "build"]
    if bt == "buildpacks":
        return ["pack", "build", image_tag, "--path", repo_dir, "--builder", "paketobuildpacks/builder-jammy-base"]
    raise ValueError(f"Unsupported build_type '{build_type}'")


def _terminate_process_group(proc: subprocess.Popen[str]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        try:
            proc.terminate()
        except OSError:
            return
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        proc.wait(timeout=2.0)


def _drain_stream(stream: Any, chunks: List[str], max_chars: int = 65536) -> None:
    if stream is None:
        return
    try:
        while True:
            chunk = stream.read(4096)
            if not chunk or not isinstance(chunk, str):
                break
            chunks.append(chunk)
            # Keep bounded tail in memory while draining full pipe to prevent deadlock
            if sum(len(c) for c in chunks) > max_chars:
                joined = "".join(chunks)[-max_chars:]
                chunks[:] = [joined]
    finally:
        try:
            stream.close()
        except Exception:
            pass


def run_build_if_available(
    *,
    repo_dir: str,
    image_tag: str,
    build_type: str = "dockerfile",
    dockerfile_path: str = "Dockerfile",
    compose_path: str = "docker-compose.yml",
    dry_run: bool = False,
    cancel_event: Optional[threading.Event] = None,
    fencing_check: Optional[Callable[[], None]] = None,
    timeout_seconds: float = 300.0,
) -> Dict[str, Any]:
    cmd = build_image_plan(
        repo_dir=repo_dir,
        image_tag=image_tag,
        build_type=build_type,
        dockerfile_path=dockerfile_path,
        compose_path=compose_path,
    )
    if dry_run or not shutil.which(cmd[0]):
        return {"status": "PLANNED" if dry_run else "BINARY_UNAVAILABLE", "command": cmd}

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    out_chunks: List[str] = []
    err_chunks: List[str] = []
    t_out = threading.Thread(target=_drain_stream, args=(proc.stdout, out_chunks), daemon=True)
    t_err = threading.Thread(target=_drain_stream, args=(proc.stderr, err_chunks), daemon=True)
    t_out.start()
    t_err.start()

    deadline = time.monotonic() + max(1.0, float(timeout_seconds))
    while proc.poll() is None:
        if cancel_event is not None and cancel_event.is_set():
            _terminate_process_group(proc)
            t_out.join(timeout=1.0)
            t_err.join(timeout=1.0)
            return {
                "status": "CANCELLED",
                "returncode": -signal.SIGTERM,
                "command": cmd,
                "stdout": "".join(out_chunks)[-4000:],
                "stderr": "Build cancelled by graceful shutdown",
            }
        if fencing_check is not None:
            try:
                fencing_check()
            except Exception:
                _terminate_process_group(proc)
                t_out.join(timeout=1.0)
                t_err.join(timeout=1.0)
                raise
        if time.monotonic() >= deadline:
            _terminate_process_group(proc)
            t_out.join(timeout=1.0)
            t_err.join(timeout=1.0)
            return {
                "status": "FAILED",
                "returncode": -1,
                "command": cmd,
                "stdout": "".join(out_chunks)[-4000:],
                "stderr": f"Build timed out after {timeout_seconds}s",
            }
        time.sleep(0.05)

    t_out.join(timeout=2.0)
    t_err.join(timeout=2.0)
    return {
        "status": "SUCCEEDED" if proc.returncode == 0 else "FAILED",
        "returncode": proc.returncode,
        "command": cmd,
        "stdout": "".join(out_chunks)[-4000:],
        "stderr": "".join(err_chunks)[-4000:],
    }
