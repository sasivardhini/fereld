"""Operator-side Docker Compose hosting for trusted application manifests.

Runs on the deployment host, not inside the OpenModal control plane.
Docker access is privileged; only trusted operators and manifests are supported.
"""
import argparse
from pathlib import Path
import re
import subprocess
import sys


def compose_command(project: str, manifest: str, action: str, wait_timeout: int = 120, tail: int = 100, follow: bool = False):
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", project):
        raise ValueError("Project must contain 1-63 lowercase letters, digits, underscores or hyphens and begin with a letter or digit")
    path = Path(manifest).expanduser().resolve(strict=True)
    if not path.is_file():
        raise ValueError("Compose manifest must be a regular file")
    if not 1 <= wait_timeout <= 3600:
        raise ValueError("Wait timeout must be 1-3600 seconds")
    if not 0 <= tail <= 10000:
        raise ValueError("Log tail must be 0-10000 lines")
    base = ["docker", "compose", "--project-name", project, "--project-directory", str(path.parent), "--file", str(path)]
    actions = {
        "validate": ["config", "--quiet"],
        "deploy": ["up", "--detach", "--build", "--wait", "--wait-timeout", str(wait_timeout)],
        "status": ["ps", "--all"],
        "logs": ["logs", "--tail", str(tail)] + (["--follow"] if follow else []),
        "stop": ["stop"],
        "remove": ["down"],  # Never implicitly remove named volumes or images.
    }
    if action not in actions:
        raise ValueError("Unknown hosting action")
    return base + actions[action]


def add_host_parser(subparsers):
    parser = subparsers.add_parser("host", help="Deploy trusted Docker Compose services on the local Docker host")
    sub = parser.add_subparsers(dest="host_action", required=True)
    for action in ("validate", "deploy", "status", "logs", "stop", "remove"):
        p = sub.add_parser(action)
        p.add_argument("--project", required=True, help="Unique Compose project name")
        p.add_argument("--file", required=True, help="Path to trusted Compose manifest")
        if action == "deploy":
            p.add_argument("--wait-timeout", type=int, default=120)
        if action == "logs":
            p.add_argument("--tail", type=int, default=100)
            p.add_argument("--follow", action="store_true")
        if action == "remove":
            p.add_argument("--yes", action="store_true", help="Confirm removal of project containers and networks")
    for action in ("git-deploy", "rollback", "history"):
        p = sub.add_parser(action)
        p.add_argument("--project", required=True)
        if action == "git-deploy":
            p.add_argument("--repo", required=True, help="Trusted local Git checkout")
            p.add_argument("--ref", default="HEAD")
            p.add_argument("--file", required=True, help="Repository-relative tracked Compose manifest")
        if action == "rollback":
            p.add_argument("--release", required=True, help="Successful release ID from host history")
            p.add_argument("--yes", action="store_true")
        if action != "history":
            p.add_argument("--wait-timeout", type=int, default=120)
    return parser


def run_host(args):
    if args.host_action in ("git-deploy", "rollback", "history"):
        from .releases import run_release
        return run_release(args)
    try:
        if args.host_action == "remove" and not args.yes:
            raise ValueError("Removal requires --yes; named volumes are retained")
        options = dict(wait_timeout=getattr(args, "wait_timeout", 120), tail=getattr(args, "tail", 100), follow=getattr(args, "follow", False))
        cmd = compose_command(args.project, args.file, args.host_action, **options)
        if args.host_action == "deploy":
            subprocess.run(compose_command(args.project, args.file, "validate"), check=True)
        subprocess.run(cmd, check=True)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"OpenModal hosting failed: {exc}", file=sys.stderr)
        return 1
    return 0
