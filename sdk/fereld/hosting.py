"""Operator-side Docker Compose hosting for trusted application manifests.

Runs on the deployment host, not inside the Fereld control plane.
Docker access is privileged; only trusted operators and manifests are supported.
"""
from pathlib import Path
import re
import subprocess
import sys


def compose_prefix(project: str, manifest: str, extra_files=()):
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", project):
        raise ValueError("Project must contain 1-63 lowercase letters, digits, underscores or hyphens and begin with a letter or digit")
    path = Path(manifest).expanduser().resolve(strict=True)
    if not path.is_file():
        raise ValueError("Compose manifest must be a regular file")
    base = ["docker", "compose", "--project-name", project, "--project-directory", str(path.parent), "--file", str(path)]
    for extra in extra_files:
        base += ["--file", str(extra)]
    return base


def compose_command(project: str, manifest: str, action: str, wait_timeout: int = 120, tail: int = 100, follow: bool = False,
                    extra_files=()):
    return compose_action(compose_prefix(project, manifest, extra_files), action, wait_timeout, tail, follow)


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


def hardening_override(config: dict) -> dict:
    """Compose override that keeps hosted services up across reboots and lets
    them reach host services (for example Ollama) at host.docker.internal.

    Only fills gaps: an explicit restart policy or host entry is never changed.
    """
    services = {}
    for name, svc in (config.get("services") or {}).items():
        patch = {}
        if not svc.get("restart") and not (svc.get("deploy") or {}).get("restart_policy"):
            patch["restart"] = "unless-stopped"
        hosts = svc.get("extra_hosts") or []
        hosts = list(hosts.keys()) if isinstance(hosts, dict) else [str(h).split(":")[0].split("=")[0] for h in hosts]
        if not svc.get("network_mode") and "host.docker.internal" not in hosts:
            patch["extra_hosts"] = ["host.docker.internal:host-gateway"]
        if patch:
            services[name] = patch
    return {"services": services} if services else {}


def prepare_deploy(project: str, manifest: str, harden: bool = True, snapshot: bool = True):
    """Write the hardening override and back up running databases. Returns extra Compose files."""
    import json
    from . import dbrecovery as recovery
    extra = []
    if harden:
        override = hardening_override(recovery.compose_config(project, manifest))
        if override:
            from .releases import _project_dir
            path = _project_dir(project) / "compose.fereld-override.yaml"
            path.write_text(json.dumps(override, indent=2))  # JSON is valid YAML.
            extra.append(path)
    if snapshot:
        for meta in recovery.pre_deploy_snapshot(project, manifest):
            print(f"Pre-deploy backup of {meta['service']}: {meta['id']}", file=sys.stderr)
    return extra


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
            p.add_argument("--no-snapshot", action="store_true", help="Skip the pre-deploy database backup")
            p.add_argument("--no-harden", action="store_true", help="Do not add restart policies or host.docker.internal")
        if action == "logs":
            p.add_argument("--tail", type=int, default=100)
            p.add_argument("--follow", action="store_true")
        if action == "remove":
            p.add_argument("--yes", action="store_true", help="Confirm removal of project containers and networks")
    for action in ("git-deploy", "rollback", "history", "backup", "restore", "rehearse"):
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
            storage = p.add_mutually_exclusive_group(required=True)
            storage.add_argument("--backup-dir", help="Backup directory on operator-managed storage")
            if action == "backup":
                storage.add_argument("--restic", action="store_true", help="Upload to the configured encrypted Restic repository")
            else:
                storage.add_argument("--snapshot", help="Full Restic snapshot ID")
        if action in ("backup", "rehearse"):
            p.add_argument("--database", required=True, help="Compose service using the official PostgreSQL image")
            p.add_argument("--allow-downtime", action="store_true", help="Allow stopping app services while backing up")
        if action in ("restore", "rehearse"):
            p.add_argument("--verify-service", required=True, help="Compose service containing the application check")
            p.add_argument("--ai-suite", help="Path to a Fereld suite inside the verification service")
            p.add_argument("--ai-baseline", help="Local approved contract for the restored service")
            p.add_argument("--verify-argv", required=True, help="JSON array for a read-only command that checks data, files and inference")
        if action in ("git-deploy", "rollback", "restore", "rehearse"):
            p.add_argument("--wait-timeout", type=int, default=120)
        if action in ("git-deploy", "rollback"):
            p.add_argument("--no-snapshot", action="store_true", help="Skip the pre-deploy database backup")
            p.add_argument("--no-harden", action="store_true", help="Do not add restart policies or host.docker.internal")
    from .dbrecovery import add_db_recovery_actions
    add_db_recovery_actions(sub)
    from .handover import add_handover_actions
    add_handover_actions(sub)
    return parser


def run_host(args):
    if args.host_action in ("git-deploy", "rollback", "history", "backup", "restore", "rehearse"):
        from .releases import run_release
        return run_release(args)
    from .dbrecovery import DB_RECOVERY_ACTIONS, run_db_recovery
    if args.host_action in DB_RECOVERY_ACTIONS:
        return run_db_recovery(args)
    if args.host_action in ("preflight", "verify", "runbook"):
        from .handover import run_handover
        return run_handover(args)
    try:
        if args.host_action == "remove" and not args.yes:
            raise ValueError("Removal requires --yes; named volumes are retained")
        if getattr(args, "file", None) is None:
            from .releases import run_release
            return run_release(args)
        options = dict(wait_timeout=getattr(args, "wait_timeout", 120), tail=getattr(args, "tail", 100), follow=getattr(args, "follow", False))
        if args.host_action == "deploy":
            subprocess.run(compose_command(args.project, args.file, "validate"), check=True)
            options["extra_files"] = prepare_deploy(args.project, args.file, not args.no_harden, not args.no_snapshot)
        cmd = compose_command(args.project, args.file, args.host_action, **options)
        subprocess.run(cmd, check=True)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"Fereld hosting failed: {exc}", file=sys.stderr)
        return 1
    return 0
