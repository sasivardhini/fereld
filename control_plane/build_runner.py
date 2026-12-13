"""
Phase 5 — BuildKit / Docker Compose / Buildpacks Build Runner.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List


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


def run_build_if_available(
    *,
    repo_dir: str,
    image_tag: str,
    build_type: str = "dockerfile",
    dockerfile_path: str = "Dockerfile",
    compose_path: str = "docker-compose.yml",
    dry_run: bool = False,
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

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300, check=False)
    return {
        "status": "SUCCEEDED" if proc.returncode == 0 else "FAILED",
        "returncode": proc.returncode,
        "command": cmd,
        "stdout": proc.stdout[-4000:],
        "stderr": proc.stderr[-4000:],
    }
