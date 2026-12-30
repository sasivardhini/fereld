"""Docker images, networks, containers and health checks for hosted apps."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import socket
import subprocess
import time
import urllib.request
from typing import Any, Callable, Dict, List, Optional


_IMAGE_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@+-]*")


def checked_image_ref(value: str) -> str:
    """Refuse anything the Docker CLI could read as an option, such as `--privileged`."""
    if not isinstance(value, str) or len(value) > 512 or not _IMAGE_REF.fullmatch(value):
        raise ValueError("Invalid image name. It must start with a letter or digit and contain no spaces.")
    return value


class ContainerOps:
    @classmethod
    def resolve_oci_image_digest(cls, image_tag: str, _pull_attempted: bool = False) -> str:
        """Resolves a real OCI image digest from local Docker/OCI runtime; fails closed if unavailable."""
        checked_image_ref(image_tag)
        docker_bin = shutil.which("docker")
        if not docker_bin:
            raise ValueError(f"Cannot resolve real OCI digest for '{image_tag}': docker binary unavailable and image_digest not provided")
        res = subprocess.run(
            [docker_bin, "image", "inspect", "--format={{index .RepoDigests 0}}", image_tag],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        raw = (res.stdout or "").strip()
        if res.returncode == 0 and "@" in raw:
            return raw.split("@", 1)[1].strip()
        res_id = subprocess.run(
            [docker_bin, "image", "inspect", "--format={{.Id}}", image_tag],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        raw_id = (res_id.stdout or "").strip()
        if res_id.returncode == 0 and raw_id.startswith("sha256:"):
            return raw_id
        if os.getenv("FERELD_HOSTING_RUNTIME", "").strip().lower() == "docker" and not _pull_attempted:
            cls.ensure_image(image_tag)  # not local: pull it (raises a clear error if the pull fails)
            return cls.resolve_oci_image_digest(image_tag, _pull_attempted=True)
        raise ValueError(f"Cannot resolve real OCI digest for '{image_tag}': {res_id.stderr.strip() or 'image not found'}")

    @staticmethod
    def ensure_image(image: str, timeout: float = 900.0) -> None:
        """Pulls `image` unless it is already present locally. Raises RuntimeError when the pull fails."""
        checked_image_ref(image)
        docker_bin = shutil.which("docker")
        if not docker_bin:
            raise RuntimeError(f"Cannot pull image '{image}': docker binary unavailable")
        if subprocess.run([docker_bin, "image", "inspect", image], capture_output=True, text=True, check=False, timeout=60).returncode == 0:
            return
        try:
            pull = subprocess.run([docker_bin, "pull", image], capture_output=True, text=True, check=False, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"Pulling image '{image}' timed out after {int(timeout)}s") from exc
        if pull.returncode != 0:
            detail = (pull.stderr or pull.stdout or "").strip().splitlines()
            raise RuntimeError(f"Image '{image}' is not available locally and could not be pulled: {detail[-1] if detail else 'docker pull failed'}")

    @staticmethod
    def ensure_network(name: str, labels: Optional[Dict[str, str]] = None) -> None:
        """Creates a user-defined bridge network unless it exists (safe under concurrent creators)."""
        docker_bin = shutil.which("docker")
        if not docker_bin:
            raise RuntimeError(f"Cannot create network '{name}': docker binary unavailable")
        if subprocess.run([docker_bin, "network", "inspect", name], capture_output=True, text=True, check=False, timeout=60).returncode == 0:
            return
        cmd = [docker_bin, "network", "create", "--driver", "bridge"]
        for key, value in sorted((labels or {}).items()):
            cmd.extend(["--label", f"{key}={value}"])
        res = subprocess.run([*cmd, name], capture_output=True, text=True, check=False, timeout=60)
        if res.returncode != 0 and "already exists" not in (res.stderr or ""):
            raise RuntimeError(f"Could not create Docker network '{name}': {(res.stderr or '').strip()}")

    @staticmethod
    def connect_network(container: str, network: str, aliases: List[str]) -> None:
        """Attaches a running container to `network` with `aliases` (no restart). Idempotent."""
        docker_bin = shutil.which("docker")
        if not docker_bin:
            raise RuntimeError("docker binary unavailable")
        cmd = [docker_bin, "network", "connect"]
        for alias in aliases:
            cmd.extend(["--alias", alias])
        res = subprocess.run([*cmd, network, container], capture_output=True, text=True, check=False, timeout=60)
        if res.returncode != 0 and "already exists" not in (res.stderr or ""):
            raise RuntimeError(f"Could not attach {container} to network '{network}': {(res.stderr or '').strip()}")

    @staticmethod
    def remove_network_if_empty(name: str) -> bool:
        """Removes `name` only when no container is attached to it. Returns True when it is gone."""
        docker_bin = shutil.which("docker")
        if not docker_bin:
            return False
        res = subprocess.run([docker_bin, "network", "inspect", "--format", "{{len .Containers}}", name],
                             capture_output=True, text=True, check=False, timeout=60)
        if res.returncode != 0:
            return "not found" in (res.stderr or "").lower()
        if (res.stdout or "").strip() != "0":
            return False
        return subprocess.run([docker_bin, "network", "rm", name], capture_output=True, check=False, timeout=60).returncode == 0

    @staticmethod
    def org_network_name(org_id: str) -> str:
        """Org-scoped Docker network for standalone managed services (POST /v1/hosting/services).

        Every hosted app container of the org joins it, so standalone services are reachable by name.
        The digest input differs from a stack network's, so no stack name can collide with it."""
        digest = hashlib.sha256(f"{org_id}\0\0org-services".encode("utf-8")).hexdigest()[:10]
        return f"fereld-net-{digest}-org"

    @classmethod
    def org_network(cls, org_id: str, aliases: Optional[List[str]] = None) -> Dict[str, Any]:
        return {"name": cls.org_network_name(org_id), "aliases": list(aliases or []),
                "labels": {"fereld.org": org_id, "fereld.scope": "org"}}

    @classmethod
    def _with_org_network(cls, org_id: str, run_options: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """App containers join the org network: as their only network, or next to their stack network."""
        opts = dict(run_options or {})
        org_net = cls.org_network(org_id)
        primary = opts.get("network")
        if not primary:
            opts["network"] = org_net
        elif primary.get("name") != org_net["name"]:
            extras = [n for n in opts.get("extra_networks") or [] if n.get("name") != org_net["name"]]
            opts["extra_networks"] = [*extras, org_net]
        return opts

    @staticmethod
    def _env_args(env: Dict[str, str]) -> tuple[List[str], Dict[str, str]]:
        """Passes values through the Docker CLI's environment, because its arguments are visible in `ps`."""
        args: List[str] = []
        cli_env = dict(os.environ)
        for key, value in env.items():
            # A name the CLI itself reads cannot be borrowed without changing how the CLI behaves.
            if key in os.environ or key.startswith(("DOCKER_", "LD_", "DYLD_")) or key.lower().endswith("_proxy"):
                args.extend(["-e", f"{key}={value}"])
            else:
                args.extend(["-e", key])
                cli_env[key] = str(value)
        return args, cli_env

    @classmethod
    def _run_docker_container(
        cls,
        container_name: str,
        image_ref: str,
        port: int,
        env_vars: Optional[Dict[str, str]] = None,
        volume_mount: Optional[str] = None,
        command_args: Optional[List[str]] = None,
        run_options: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        checked_image_ref(image_ref)
        docker_bin = shutil.which("docker")
        if not docker_bin:
            return {"ok": False, "host_port": None}
        network = (run_options or {}).get("network")
        if network:
            cls.ensure_network(network["name"], network.get("labels"))
        extra_networks = list((run_options or {}).get("extra_networks") or [])
        for extra in extra_networks:
            cls.ensure_network(extra["name"], extra.get("labels"))
        # With extra networks: create, attach, then start, so the process never runs without them.
        verb = ["create"] if extra_networks else ["run", "-d"]
        cmd = [docker_bin, *verb, "--name", container_name, "-p", f"127.0.0.1::{port}"]
        if volume_mount:
            cmd.extend(["-v", volume_mount])
        merged_env = dict(env_vars or {})
        merged_env.update((run_options or {}).get("env") or {})
        env_args, cli_env = cls._env_args(merged_env)
        cmd.extend(env_args)
        cmd.extend(cls._run_option_args(run_options))
        cmd.append(image_ref)
        if run_options and run_options.get("command") is not None:
            cmd.extend(list(run_options["command"]))
        elif command_args:
            cmd.extend(command_args)
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=30, env=cli_env)
        if proc.returncode != 0:
            return {"ok": False, "host_port": None}
        if extra_networks:
            try:
                for extra in extra_networks:
                    cls.connect_network(container_name, extra["name"], list(extra.get("aliases") or []))
                started = subprocess.run([docker_bin, "start", container_name], capture_output=True, text=True, check=False, timeout=30)
                if started.returncode != 0:
                    raise RuntimeError((started.stderr or "").strip() or "docker start failed")
            except Exception:
                subprocess.run([docker_bin, "rm", "-f", container_name], capture_output=True, check=False, timeout=60)
                return {"ok": False, "host_port": None}
        port_proc = subprocess.run([docker_bin, "port", container_name, str(port)], capture_output=True, text=True, check=False, timeout=60)
        host_port: Optional[int] = None
        if port_proc.returncode == 0:
            last_line = (port_proc.stdout or "").strip().splitlines()[-1] if (port_proc.stdout or "").strip() else ""
            if ":" in last_line:
                try:
                    host_port = int(last_line.rsplit(":", 1)[1].strip())
                except ValueError:
                    host_port = None
        return {"ok": True, "host_port": host_port}

    @staticmethod
    def _run_option_args(run_options: Optional[Dict[str, Any]]) -> List[str]:
        """Translates normalized manifest run options (see control_plane.manifest) into `docker run` flags."""
        if not run_options:
            return []
        args: List[str] = []
        network = run_options.get("network")
        if network:
            args.extend(["--network", str(network["name"])])
            for alias in network.get("aliases") or []:
                args.extend(["--network-alias", str(alias)])
        for vol in run_options.get("volumes") or []:
            spec = f"{vol['source']}:{vol['target']}"
            args.extend(["-v", spec + (":ro" if vol.get("read_only") else "")])
        if run_options.get("entrypoint") is not None:
            args.extend(["--entrypoint", str(run_options["entrypoint"])])
        if run_options.get("working_dir"):
            args.extend(["-w", str(run_options["working_dir"])])
        if run_options.get("user"):
            args.extend(["-u", str(run_options["user"])])
        hc = run_options.get("healthcheck") or {}
        if hc.get("disable"):
            args.append("--no-healthcheck")
        elif hc.get("cmd"):
            args.extend(["--health-cmd", str(hc["cmd"])])
            for key, flag in (("interval", "--health-interval"), ("timeout", "--health-timeout"), ("start_period", "--health-start-period")):
                if hc.get(key):
                    args.extend([flag, str(hc[key])])
            if hc.get("retries") is not None:
                args.extend(["--health-retries", str(int(hc["retries"]))])
        if run_options.get("cpus") is not None:
            args.extend(["--cpus", str(run_options["cpus"])])
        if run_options.get("memory") is not None:
            args.extend(["--memory", str(run_options["memory"])])
        for key, value in sorted((run_options.get("labels") or {}).items()):
            args.extend(["--label", f"{key}={value}"])
        return args

    @staticmethod
    def _wait_docker_health(container_name: str, timeout: float) -> bool:
        """Waits for a container's own Docker HEALTHCHECK to report healthy."""
        docker_bin = shutil.which("docker")
        if not docker_bin:
            return False
        deadline = time.time() + max(5.0, float(timeout))
        while time.time() < deadline:
            res = subprocess.run(
                [docker_bin, "inspect", "--format", "{{.State.Running}} {{if .State.Health}}{{.State.Health.Status}}{{end}}", container_name],
                capture_output=True, text=True, check=False, timeout=60,
            )
            out = (res.stdout or "").strip().split()
            if res.returncode != 0 or not out or out[0] != "true":
                return False
            if len(out) > 1 and out[1] == "healthy":
                return True
            if len(out) > 1 and out[1] == "unhealthy":
                return False
            time.sleep(0.5)
        return False

    @classmethod
    def _launch_and_check(cls, candidate_name: str, image_ref: str, app: Dict[str, Any], env_vars: Dict[str, str],
                          run_options: Optional[Dict[str, Any]], healthcheck_fn: Optional[Callable[[], bool]]) -> Dict[str, Any]:
        run_options = cls._with_org_network(str(app.get("org_id") or "default-org"), run_options)
        run_res = cls._run_docker_container(candidate_name, image_ref, int(app.get("port") or 8080), env_vars, run_options=run_options)
        if not run_res.get("ok"):
            return {**run_res, "healthy": False}
        if healthcheck_fn is not None:
            healthy = bool(healthcheck_fn())
        elif run_options and (run_options.get("healthcheck") or {}).get("cmd"):
            healthy = cls._wait_docker_health(candidate_name, float(run_options.get("health_timeout") or 60.0))
        else:
            healthy = cls._verify_container_health(run_res.get("host_port"), str(app.get("healthcheck_path") or "/health"))
        return {**run_res, "healthy": healthy}

    @staticmethod
    def _verify_container_health(host_port: Optional[int], healthcheck_path: str = "/health", timeout: float = 10.0) -> bool:
        if not host_port:
            return False
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if healthcheck_path:
                    req = urllib.request.Request(f"http://127.0.0.1:{host_port}{healthcheck_path}", method="GET")
                    with urllib.request.urlopen(req, timeout=2.0) as resp:
                        if 200 <= resp.status < 400:
                            return True
                else:
                    with socket.create_connection(("127.0.0.1", host_port), timeout=2.0):
                        return True
            except Exception:
                time.sleep(0.25)
        return False

    @staticmethod
    def _retire_other_app_containers(app_id: str, keep_container_name: str) -> None:
        docker_bin = shutil.which("docker")
        if not docker_bin:
            return
        prefix = f"fereld-app-{app_id}-"
        ps = subprocess.run([docker_bin, "ps", "-a", "--format", "{{.Names}}"], capture_output=True, text=True, check=False, timeout=60)
        if ps.returncode != 0:
            return
        for name in (ps.stdout or "").splitlines():
            cname = name.strip()
            if cname.startswith(prefix) and cname != keep_container_name:
                subprocess.run([docker_bin, "rm", "-f", cname], capture_output=True, check=False, timeout=60)

    @staticmethod
    def _immutable_image_ref(image_tag: str, digest: str) -> str:
        """
        Distinguishes registry OCI manifest digests (`repo@sha256:...`) from local Docker image IDs (`sha256:...`).
        """
        checked_image_ref(image_tag)
        if digest:
            checked_image_ref(digest)
        if "@" in digest:
            return digest
        if digest.startswith("sha256:"):
            docker_bin = shutil.which("docker")
            if docker_bin:
                chk = subprocess.run(
                    [docker_bin, "image", "inspect", "--format={{.Id}}", image_tag],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=60,
                )
                if chk.returncode == 0 and (chk.stdout or "").strip() == digest:
                    return digest
            repo = image_tag.split("@", 1)[0]
            if repo.rfind(":") > repo.rfind("/"):
                repo = repo.rsplit(":", 1)[0]
            return f"{repo}@{digest}" if repo else digest
        return image_tag
