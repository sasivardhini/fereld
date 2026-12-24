"""Names, networks, volumes, connections and run options of the containers in a stack."""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Tuple

from .manifest_schema import (
    duration_ns,
)

log = logging.getLogger("fereld.manifest")



def _docker_cmd(args: List[str], timeout: float = 10.0) -> Optional[Any]:
    import shutil
    import subprocess

    docker_bin = shutil.which("docker")
    if not docker_bin:
        return None
    try:
        return subprocess.run([docker_bin, *args], capture_output=True, text=True, check=False, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None


def _docker_inspect(object_type: str, name: str) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """Returns ``(runtime_reachable, inspect_document_or_None)``; ``(True, None)`` means the object does not exist."""
    import json

    proc = _docker_cmd(["inspect", "--type", object_type, name])
    if proc is None:
        return False, None
    if proc.returncode != 0:
        err = (proc.stderr or "").lower()
        if "no such" in err or "not found" in err:
            return True, None
        return False, None
    try:
        data = json.loads(proc.stdout or "[]")
    except ValueError:
        return False, None
    return True, (data[0] if isinstance(data, list) and data else None)


def _find_app_containers(app_id: str) -> List[str]:
    prefix = f"fereld-app-{app_id}-"
    proc = _docker_cmd(["ps", "-a", "--filter", f"name={prefix}", "--format", "{{.Names}}"])
    if proc is None or proc.returncode != 0:
        return []
    return sorted(n.strip() for n in (proc.stdout or "").splitlines() if n.strip().startswith(prefix))


def _query_one(sql: str, params: Tuple[Any, ...]) -> Optional[Dict[str, Any]]:
    from .db_backend import get_db

    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute(sql, params)
        row = cur.fetchone()
        return dict(row) if row else None
    finally:
        cur.close()
        conn.close()


def _load_deployment_row(org_id: str, name: str) -> Dict[str, Any]:
    return _query_one("SELECT * FROM manifest_deployments WHERE org_id = ? AND name = ?", (org_id, name)) or {}


def _latest_revision(org_id: str, name: str) -> Dict[str, Any]:
    return _query_one(
        "SELECT * FROM manifest_revisions WHERE org_id = ? AND name = ? ORDER BY created_at DESC LIMIT 1",
        (org_id, name),
    ) or {}


def stack_volume_name(org_id: str, stack: str, volume: str) -> str:
    """Docker named volume for a manifest volume, scoped per org + stack. Never deleted implicitly."""
    import hashlib

    digest = hashlib.sha256(f"{org_id}\0{stack}".encode("utf-8")).hexdigest()[:10]
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", stack).strip("-.")[:32] or "stack"
    return f"fereld-mv-{digest}-{slug}-{volume}"


def stack_network_name(org_id: str, stack: str) -> str:
    """User-defined Docker network shared by every container of one org's stack (aliases = service names)."""
    import hashlib

    digest = hashlib.sha256(f"{org_id}\0{stack}".encode("utf-8")).hexdigest()[:10]
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", stack).strip("-.")[:32] or "stack"
    return f"fereld-net-{digest}-{slug}"


def stack_network(org_id: str, stack: str, sname: str) -> Dict[str, Any]:
    return {
        "name": stack_network_name(org_id, stack),
        "aliases": [sname],
        "labels": {"fereld.org": org_id, "fereld.manifest": stack},
    }


def _component_container(rec: Dict[str, Any]) -> Optional[str]:
    if rec.get("kind") == "managed_service" and rec.get("service_id"):
        return f"fereld-svc-{rec['service_id']}"
    if rec.get("kind") in ("app", "worker") and rec.get("app_id") and rec.get("deployment_id"):
        return f"fereld-app-{rec['app_id']}-{rec['deployment_id']}"
    return None


def attach_stack_network(org_id: str, stack: str, services: Dict[str, Any]) -> List[str]:
    """Attaches running stack containers that are not yet on the stack network (no restart). Returns their names."""
    from .hosting import HostingPlatform

    attached: List[str] = []
    for sname, rec in services.items():
        if rec.get("retained"):
            continue
        container = _component_container(rec)
        if not container:
            continue
        reachable, ctr = _docker_inspect("container", container)
        networks = ((ctr or {}).get("NetworkSettings") or {}).get("Networks")
        if not reachable or not isinstance(networks, dict):
            continue
        net = stack_network(org_id, stack, sname)
        if net["name"] in networks:
            continue
        HostingPlatform.ensure_network(net["name"], net["labels"])
        HostingPlatform.connect_network(container, net["name"], net["aliases"])
        attached.append(sname)
    return attached


def _recorded_services(org_id: str, stack: str) -> Dict[str, Any]:
    import json

    row = _load_deployment_row(org_id, stack)
    return json.loads(row.get("services_json") or "{}") if row else {}


def managed_service_connection(org_id: str, stack: str, sname: str, services: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Connection details of managed service `sname` in `stack`: the in-network URI (host = service alias on the
    stack network) and the URI published on the control-plane host. Contains the password: never log it."""
    from urllib.parse import urlsplit, urlunsplit

    from .security import decrypt_secret_payload

    recs = services if services is not None and sname in services else _recorded_services(org_id, stack)
    rec = recs.get(sname)
    if not rec or rec.get("kind") != "managed_service" or not rec.get("service_id"):
        raise LookupError(f"'{sname}' is not a provisioned managed service of stack '{stack}'")
    row = _query_one(
        "SELECT service_id, template_type, port, status, connection_uri_enc FROM managed_services WHERE service_id = ? AND org_id = ?",
        (rec["service_id"], org_id),
    )
    if not row or row.get("status") == "REMOVED":
        raise LookupError(f"managed service '{sname}' of stack '{stack}' no longer exists")
    stored = urlsplit(decrypt_secret_payload(row["connection_uri_enc"])["uri"])
    port = int(row.get("port") or stored.port or 0)
    creds = stored.netloc.rsplit("@", 1)[0]
    uri = urlunsplit((stored.scheme, f"{creds}@{sname}:{port}", stored.path, stored.query, ""))
    host_uri = None
    proc = _docker_cmd(["port", f"fereld-svc-{rec['service_id']}", f"{port}/tcp"])
    if proc is not None and proc.returncode == 0 and (proc.stdout or "").strip():
        host_port = (proc.stdout or "").strip().splitlines()[0].rsplit(":", 1)[-1]
        host_uri = urlunsplit((stored.scheme, f"{creds}@127.0.0.1:{host_port}", stored.path, stored.query, ""))
    return {
        "stack": stack,
        "service": sname,
        "service_id": rec["service_id"],
        "template": row.get("template_type"),
        "network": stack_network_name(org_id, stack),
        "host": sname,
        "port": port,
        "username": stored.username,
        "database": stored.path.lstrip("/") or None,
        "uri": uri,
        "host_uri": host_uri,
    }


def _resolve_service_uris(org_id: str, stack: str, sname: str, config: Dict[str, Any], services: Optional[Dict[str, Any]]) -> Dict[str, str]:
    env: Dict[str, str] = {}
    for key, ref in (config.get("service_uris") or {}).items():
        try:
            env[key] = managed_service_connection(org_id, stack, ref, services)["uri"]
        except LookupError as exc:
            raise RuntimeError(f"Service '{sname}' env '{key}': {exc}") from exc
    return env


def _expected_argv(config: Dict[str, Any]) -> Tuple[Optional[List[str]], Optional[List[str]]]:
    """(Entrypoint, Cmd) Docker will record for `config`; None means "image default, not checked"."""
    ep, cmd = config.get("entrypoint"), config.get("command")
    if ep:
        return [ep[0]], list(ep[1:]) + list(cmd or [])
    return None, (list(cmd) if cmd else None)


def resolve_secret_env(org_id: str, sname: str, config: Dict[str, Any]) -> Dict[str, str]:
    """Resolves `secrets:` entries from the org-scoped secrets store. Values are never logged or recorded."""
    from .database import Database

    env: Dict[str, str] = {}
    for sec in config.get("secrets") or []:
        values = Database.get_secret(sec["name"], org_id=org_id)
        if values is None:
            raise RuntimeError(f"Service '{sname}': Fereld secret '{sec['name']}' does not exist in this organization")
        keys = sec.get("keys") or sorted(values)
        missing = [k for k in keys if k not in values]
        if missing:
            raise RuntimeError(f"Service '{sname}': Fereld secret '{sec['name']}' has no key(s) {missing}")
        env.update({k: str(values[k]) for k in keys})
    return env


def build_run_options(org_id: str, stack: str, sname: str, config: Optional[Dict[str, Any]],
                      services: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Normalized `docker run` options for HostingPlatform.deploy_app/rollback_app (secret values included in memory only).

    Every stack container joins the stack network with its service name as alias. `services` are the stack's
    current component records, used to resolve `${services.<name>.uri}` (defaults to the recorded revision).
    """
    config = config or {}
    env = dict(config.get("env") or {})
    env.update(resolve_secret_env(org_id, sname, config))
    env.update(_resolve_service_uris(org_id, stack, sname, config, services))
    opts: Dict[str, Any] = {
        "env": env,
        "network": stack_network(org_id, stack, sname),
        "labels": {"fereld.manifest": stack, "fereld.manifest.service": sname},
        "volumes": [
            {"source": stack_volume_name(org_id, stack, v["volume"]), "target": v["target"], "read_only": v["read_only"]}
            for v in config.get("volumes") or []
        ],
    }
    ep, cmd = _expected_argv(config)
    if ep:
        opts["entrypoint"] = ep[0]
        opts["command"] = cmd or []
    elif cmd:
        opts["command"] = cmd
    for key in ("working_dir", "user"):
        if config.get(key):
            opts[key] = config[key]
    hc = config.get("healthcheck")
    if hc:
        if hc["test"] == ["NONE"]:
            opts["healthcheck"] = {"disable": True}
        else:
            opts["healthcheck"] = {"cmd": hc["test"][1], **{k: hc[k] for k in ("interval", "timeout", "start_period", "retries") if k in hc}}
            interval = duration_ns(hc.get("interval", "30s")) / 1e9
            timeout = duration_ns(hc.get("timeout", "30s")) / 1e9
            start = duration_ns(hc.get("start_period", "0s")) / 1e9
            opts["health_timeout"] = min(300.0, max(15.0, start + (interval + timeout) * (int(hc.get("retries", 3)) + 1)))
    if config.get("cpu") is not None:
        opts["cpus"] = config["cpu"]
    if config.get("memory") is not None:
        opts["memory"] = config["memory"]
    return opts
