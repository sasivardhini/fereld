"""Enroll a trusted Docker worker over HTTPS or an OpenSSH local forward."""
import asyncio
from contextlib import contextmanager
import getpass
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

import requests

from .config import _is_loopback_url, config


def require_docker():
    try:
        subprocess.run(["docker", "info"], check=True, timeout=15, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("Start Docker and check that 'docker info' works for this user.") from exc


def _endpoint(url):
    parsed = urlsplit(url)
    if (not parsed.hostname or parsed.username is not None or parsed.query or parsed.fragment
            or parsed.path not in ("", "/") or any(c.isspace() or c == chr(92) for c in url)):
        raise ValueError("Use a server origin without credentials, path, query or fragment.")
    if parsed.scheme != "https" and not (parsed.scheme == "http" and _is_loopback_url(url)):
        raise ValueError("Use HTTPS for remote servers or --ssh for the default local setup.")
    return url.rstrip("/")


@contextmanager
def _connection(args):
    if not args.ssh:
        yield _endpoint(args.server), None
        return
    if args.ssh.startswith("-") or any(c.isspace() for c in args.ssh):
        raise ValueError("Use a trusted SSH config alias or user@hostname.")
    with tempfile.TemporaryDirectory(prefix="fereld-ssh-") as tmp:
        control = str(Path(tmp) / "socket")
        ssh = ["ssh", "-S", control, "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes"]
        tunnel = subprocess.Popen([*ssh, "-M", "-N", "-o", "ExitOnForwardFailure=yes",
                                   "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
                                   "-L", "127.0.0.1:18080:127.0.0.1:8080", args.ssh],
                                  stdin=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 20
            while not Path(control).exists() and time.monotonic() < deadline and tunnel.poll() is None:
                time.sleep(0.1)
            if tunnel.poll() is not None or not Path(control).exists():
                raise RuntimeError("SSH tunnel failed. Check SSH key access, known_hosts and local port 18080.")
            subprocess.run([*ssh, "-O", "check", args.ssh], check=True, timeout=5)
            yield "http://127.0.0.1:18080", tunnel
        finally:
            tunnel.terminate()
            try:
                tunnel.wait(timeout=5)
            except subprocess.TimeoutExpired:
                tunnel.kill()
                tunnel.wait()


def _private_text(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
            raise RuntimeError("Credential files must be private regular files owned by this user (chmod 600).")
        return stream.read(8192)


def _identity(server, destination, token_file):
    root = Path.home() / ".fereld" / "workers"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = root / (hashlib.sha256(destination.encode()).hexdigest() + ".json")
    if path.exists():
        if token_file:
            raise ValueError("This destination already has a saved identity. Omit --token to reconnect.")
        identity = json.loads(_private_text(path))
        if identity["destination"] != destination:
            raise ValueError("Stored worker destination differs from the requested server.")
        return identity

    with requests.Session() as session:
        session.trust_env = False
        health = session.get(server + "/health/ready", timeout=8, allow_redirects=False)
        if health.status_code != 200 or health.json().get("status") != "ready":
            raise RuntimeError("Control plane is not ready. Run fereld setup on the first machine.")
        if token_file:
            try:
                token = _private_text(Path(token_file).expanduser()).strip()
            except OSError:
                raise ValueError("--token expects the path to a readable private invitation file.") from None
        elif sys.stdin.isatty():
            token = getpass.getpass("Paste the single-use invitation from 'fereld worker invite': ")
        else:
            token = sys.stdin.readline().strip()
        if not token:
            raise ValueError("A single-use invitation is required.")
        worker_id = "node-" + secrets.token_hex(12)
        response = session.post(server + "/v1/security/workers/enroll", timeout=10, allow_redirects=False,
                                json={"worker_id": worker_id, "enrollment_token": token})
        if response.status_code != 200:
            raise RuntimeError(f"Enrollment rejected (HTTP {response.status_code}). Request a fresh invitation.")
        enrolled = response.json()
        if enrolled["worker_id"] != worker_id or not enrolled["worker_credential"]:
            raise ValueError("The server returned an invalid worker identity.")
    identity = {"worker_id": worker_id, "credential": enrolled["worker_credential"], "destination": destination}
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
        json.dump(identity, stream)
        stream.flush()
        os.fsync(stream.fileno())
    print(f"Enrolled {worker_id}. Credential saved in {path}.", flush=True)
    return identity


async def _run_connected(worker, tunnel):
    task = asyncio.create_task(worker.run())
    try:
        while not task.done():
            if tunnel is not None and tunnel.poll() is not None:
                raise RuntimeError("SSH tunnel closed. Rerun worker join to reconnect.")
            await asyncio.wait([task], timeout=1)
        await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def run_worker(args, request):
    try:
        if args.worker_cmd == "verify":
            from .app import App
            workers = request("/api/status")["workers"]
            if not any(w["region"] == args.region for w in workers):
                raise RuntimeError(f"No connected worker in region {args.region!r}. Check fereld status.")
            app = App("fereld-onboarding")

            @app.function(image=f"python:{sys.version_info.major}.{sys.version_info.minor}-slim",
                          region=args.region, timeout=90)
            def square(n):
                import os
                return n * n, os.path.exists("/.dockerenv")

            answer, in_container = square.spawn(12).get(timeout=120)
            if answer != 144 or not in_container:
                raise RuntimeError("Expected 144 from a Docker worker.")
            print(f"Verified Docker execution in {args.region}: 12 × 12 = {answer}")
            return
        if args.worker_cmd == "invite":
            _endpoint(config.control_plane_url)
            result = request("/v1/security/workers/enroll-token", method="POST",
                             data={"ttl_seconds": 300, "max_uses": 1})
            print("Invitation ID:", result["invitation_id"], file=sys.stderr)
            print("Valid once for 5 minutes. Share privately with a trusted operator.", file=sys.stderr)
            print(result["enrollment_token"])
            return
        if args.worker_cmd == "withdraw":
            _endpoint(config.control_plane_url)
            invitation_id = args.invitation_id
            if len(invitation_id) != 64 or not all(c in "0123456789abcdef" for c in invitation_id):
                raise ValueError("Use the invitation ID, never the secret token")
            request(f"/v1/security/workers/invitations/{invitation_id}", method="DELETE")
            print("Invitation withdrawn")
            return
        if args.worker_cmd == "revoke":
            _endpoint(config.control_plane_url)
            if not all(c.isascii() and (c.isalnum() or c in "_-") for c in args.worker_id) or not args.worker_id:
                raise ValueError("Invalid worker ID")
            request(f"/v1/security/workers/{args.worker_id}/revoke", method="POST")
            print(f"Revoked {args.worker_id}")
            return

        from fereld_agent.worker import FereldWorker
        if args.max_containers < 1:
            raise ValueError("Use a positive container limit.")
        require_docker()
        with _connection(args) as (server, tunnel):
            identity = _identity(server, "ssh:" + args.ssh if args.ssh else server, args.token)
            worker = FereldWorker(server_url=server, token=identity["credential"],
                                  worker_id=identity["worker_id"], max_containers=args.max_containers,
                                  region=args.region)
            asyncio.run(_run_connected(worker, tunnel))
    except KeyboardInterrupt:
        print("Worker stopped.", file=sys.stderr)
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        raise SystemExit(f"Worker onboarding failed: {exc}") from None
