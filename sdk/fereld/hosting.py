"""Operator-side Docker Compose hosting for trusted application manifests.

Runs on the deployment host, not inside the Fereld control plane.
Docker access is privileged; only trusted operators and manifests are supported.
"""
from pathlib import Path
import re
import subprocess
import sys


def compose_prefix(project: str, manifest: str):
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", project):
        raise ValueError("Project must contain 1-63 lowercase letters, digits, underscores or hyphens and begin with a letter or digit")
    path = Path(manifest).expanduser().resolve(strict=True)
    if not path.is_file():
        raise ValueError("Compose manifest must be a regular file")
    return ["docker", "compose", "--project-name", project, "--project-directory", str(path.parent), "--file", str(path)]


def compose_command(project: str, manifest: str, action: str, wait_timeout: int = 120, tail: int = 100, follow: bool = False):
    return compose_action(compose_prefix(project, manifest), action, wait_timeout, tail, follow)


def compose_action(base, action, wait_timeout=120, tail=100, follow=False):
    if not 1 <= wait_timeout <= 3600:
        raise ValueError("Wait timeout must be 1-3600 seconds")
    if not 0 <= tail <= 10000:
        raise ValueError("Log tail must be 0-10000 lines")
    actions = {
        "validate": ["config", "--quiet"],
        "deploy": ["up", "--detach", "--build", "--wait", "--wait-timeout", str(wait_timeout)],
        "status": ["ps", "--all"],
        "logs": ["logs", "--tail", str(tail)] + (["--follow"] if follow else []),
        "start": ["start"],
        "stop": ["stop"],
        "remove": ["down"],  # Never implicitly remove named volumes or images.
    }
    if action not in actions:
        raise ValueError("Unknown hosting action")
    return base + actions[action]


def add_host_parser(subparsers):
    parser = subparsers.add_parser("host", help="Deploy trusted Docker Compose services on the local Docker host")
    sub = parser.add_subparsers(dest="host_action", required=True)
    for action in ("validate", "deploy", "status", "logs", "start", "stop", "remove"):
        p = sub.add_parser(action)
        p.add_argument("--project", required=True, help="Unique Compose project name")
        if action != "start":
            p.add_argument("--file", required=action in ("validate", "deploy"),
                           help="Path to trusted Compose manifest. Omit for a restored project.")
        if action == "deploy":
            p.add_argument("--wait-timeout", type=int, default=120)
        if action == "logs":
            p.add_argument("--tail", type=int, default=100)
            p.add_argument("--follow", action="store_true")
        if action == "remove":
            p.add_argument("--yes", action="store_true", help="Confirm removal of project containers and networks")
    for action in ("git-deploy", "rollback", "history", "backup", "restore"):
        p = sub.add_parser(action)
        p.add_argument("--project", required=True)
        if action == "git-deploy":
            p.add_argument("--repo", required=True, help="Trusted local Git checkout")
            p.add_argument("--ref", default="HEAD")
            p.add_argument("--file", required=True, help="Repository-relative tracked Compose manifest")
        if action == "rollback":
            p.add_argument("--release", required=True, help="Successful release ID from host history")
            p.add_argument("--yes", action="store_true")
        if action in ("backup", "restore"):
            p.add_argument("--backup-dir", required=True, help="Backup directory on operator-managed storage")
        if action == "backup":
            p.add_argument("--database", required=True, help="Compose service using the official PostgreSQL image")
            p.add_argument("--allow-downtime", action="store_true", help="Allow stopping app services while backing up")
        if action == "restore":
            p.add_argument("--verify-service", required=True, help="Compose service containing the application check")
            p.add_argument("--verify-argv", required=True, help="JSON array for a read-only command that checks data, files and inference")
        if action in ("git-deploy", "rollback", "restore"):
            p.add_argument("--wait-timeout", type=int, default=120)
    return parser


def run_host(args):
    if args.host_action in ("git-deploy", "rollback", "history", "backup", "restore"):
        from .releases import run_release
        return run_release(args)
    try:
        if args.host_action == "remove" and not args.yes:
            raise ValueError("Removal requires --yes; named volumes are retained")
        if getattr(args, "file", None) is None:
            from .releases import run_release
            return run_release(args)
        options = dict(wait_timeout=getattr(args, "wait_timeout", 120), tail=getattr(args, "tail", 100), follow=getattr(args, "follow", False))
        cmd = compose_command(args.project, args.file, args.host_action, **options)
        if args.host_action == "deploy":
            subprocess.run(compose_command(args.project, args.file, "validate"), check=True)
        subprocess.run(cmd, check=True)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"Fereld hosting failed: {exc}", file=sys.stderr)
        return 1
    return 0
