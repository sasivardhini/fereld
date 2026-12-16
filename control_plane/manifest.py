"""Universal `fereld.yaml` application manifest parser and dependency planner."""
from __future__ import annotations

import logging
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

import yaml

log = logging.getLogger("fereld.manifest")

# Managed-service template categories whose containers own persistent data. The reconciler never
# removes, replaces or "repairs" these implicitly: they are preserved and reported for manual action.
DATA_BEARING_CATEGORIES = frozenset({"database", "vector-db", "storage"})
TORN_DOWN = "TORN_DOWN"


# Per-service runtime configuration applied to image-based app/worker services (e.g. from `fereld import compose`).
CONFIG_KEYS = ("env", "secrets", "volumes", "command", "entrypoint", "working_dir", "user", "healthcheck", "cpu", "memory")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_VOLUME_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")
_USER_RE = re.compile(r"^[A-Za-z0-9_.-]+(:[A-Za-z0-9_.-]+)?$")
_DURATION_RE = re.compile(r"^(\d+(\.\d+)?(ns|us|ms|s|m|h))+$")
_MEMORY_RE = re.compile(r"^\d+(\.\d+)?[bkmg]?$")
_DURATION_NS = {"ns": 1, "us": 1_000, "ms": 1_000_000, "s": 1_000_000_000, "m": 60_000_000_000, "h": 3_600_000_000_000}
_MEMORY_MULT = {"b": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}
# env value `${services.<name>.uri}`: the in-network connection URI of managed service <name> in the same stack.
_SERVICE_URI_REF_RE = re.compile(r"^\$\{services\.(.+)\.uri\}$")


def _duration(sname: str, field: str, value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(f"Service '{sname}' healthcheck.{field} must be a duration such as '10s' or a number of seconds")
    if isinstance(value, (int, float)):
        if value < 0:
            raise ValueError(f"Service '{sname}' healthcheck.{field} must not be negative")
        return f"{int(value) if float(value).is_integer() else value}s"
    if not _DURATION_RE.match(value.strip()):
        raise ValueError(f"Service '{sname}' healthcheck.{field} '{value}' is not a duration such as '10s', '1m30s' or '500ms'")
    return value.strip()


def duration_ns(value: str) -> int:
    total = 0.0
    for num, _frac, unit in re.findall(r"(\d+(\.\d+)?)(ns|us|ms|s|m|h)", value):
        total += float(num) * _DURATION_NS[unit]
    return int(total)


def memory_bytes(value: str) -> int:
    v = str(value).strip().lower()
    unit = v[-1] if v[-1] in _MEMORY_MULT else "b"
    return int(float(v.rstrip("bkmg")) * _MEMORY_MULT[unit])


def _argv(sname: str, field: str, value: Any) -> List[str]:
    import shlex

    if isinstance(value, str):
        if not value.strip():
            raise ValueError(f"Service '{sname}' {field} must not be empty")
        try:
            return shlex.split(value)
        except ValueError as exc:
            raise ValueError(f"Service '{sname}' {field} is not a valid shell-style command: {exc}") from exc
    if isinstance(value, list) and value and all(isinstance(v, (str, int, float)) and not isinstance(v, bool) for v in value):
        return [str(v) for v in value]
    raise ValueError(f"Service '{sname}' {field} must be a string or a non-empty list of strings")


def _abs_container_path(sname: str, field: str, value: Any) -> str:
    if not isinstance(value, str) or not value.startswith("/") or ".." in value.split("/") or ":" in value or "," in value:
        raise ValueError(f"Service '{sname}' {field} must be an absolute container path without '..', ':' or ','")
    return value


def service_config(sname: str, service: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Validates and normalizes the per-service runtime keys; None when the service declares none."""
    present = [k for k in CONFIG_KEYS if k in service]
    if not present:
        if "build" in service:
            _validate_build(sname, service["build"])
        return None
    if any(k in service for k in ("template", "engine")):
        raise ValueError(
            f"Service '{sname}': {', '.join(present)} only apply to image-based app/worker services, not template or engine services"
        )
    cfg: Dict[str, Any] = {}
    if "env" in service:
        env = service["env"]
        if not isinstance(env, dict):
            raise ValueError(f"Service '{sname}' env must be a mapping of NAME: value")
        out = {}
        refs: Dict[str, str] = {}
        for k, v in env.items():
            if not isinstance(k, str) or not _ENV_KEY_RE.match(k):
                raise ValueError(f"Service '{sname}' env key {k!r} is not a valid environment variable name")
            if v is None or isinstance(v, (dict, list)):
                raise ValueError(f"Service '{sname}' env value for '{k}' must be a string, number or boolean")
            if isinstance(v, str) and "${services." in v:
                match = _SERVICE_URI_REF_RE.match(v.strip())
                if not match:
                    raise ValueError(
                        f"Service '{sname}' env '{k}': a service reference must be the whole value, written ${{services.<name>.uri}}"
                    )
                refs[k] = match.group(1)
                continue
            out[k] = ("true" if v else "false") if isinstance(v, bool) else str(v)
        if out:
            cfg["env"] = dict(sorted(out.items()))
        if refs:
            # Resolved at deploy time from the managed service; the URI carries a password, so it is handled
            # like a secret: never recorded, compared but never reported by drift.
            cfg["service_uris"] = dict(sorted(refs.items()))
    if "secrets" in service:
        secrets = service["secrets"]
        if not isinstance(secrets, list):
            raise ValueError(f"Service '{sname}' secrets must be a list of {{name, keys}} entries")
        norm = []
        for entry in secrets:
            if not isinstance(entry, dict) or not isinstance(entry.get("name"), str) or not entry["name"].strip():
                raise ValueError(f"Service '{sname}' secrets entries require a 'name' (a Fereld secret name)")
            keys = entry.get("keys")
            if keys is not None and (not isinstance(keys, list) or not keys or any(not isinstance(k, str) or not _ENV_KEY_RE.match(k) for k in keys)):
                raise ValueError(f"Service '{sname}' secret '{entry['name']}' keys must be a non-empty list of variable names")
            extra = set(entry) - {"name", "keys"}
            if extra:
                raise ValueError(f"Service '{sname}' secret '{entry['name']}' has unsupported fields: {sorted(extra)}")
            norm.append({"name": entry["name"].strip(), "keys": sorted(keys) if keys else None})
        cfg["secrets"] = norm
    if "volumes" in service:
        vols = service["volumes"]
        if not isinstance(vols, list):
            raise ValueError(f"Service '{sname}' volumes must be a list")
        norm_v = []
        targets = set()
        for vol in vols:
            if not isinstance(vol, dict):
                raise ValueError(f"Service '{sname}' volume entries must be mappings ({{volume, target, read_only}})")
            if "bind" in vol:
                raise ValueError(
                    f"Service '{sname}' bind mount of host path {vol.get('bind')!r} is not allowed: Fereld has no host-path "
                    "allowlist policy for manifest deployments. Use a named volume instead ({volume: <name>, target: <path>})."
                )
            if not isinstance(vol.get("volume"), str) or not _VOLUME_NAME_RE.match(vol["volume"]):
                raise ValueError(f"Service '{sname}' volume name {vol.get('volume')!r} must match [A-Za-z0-9][A-Za-z0-9_.-]*")
            target = _abs_container_path(sname, "volume target", vol.get("target"))
            if target in targets:
                raise ValueError(f"Service '{sname}' mounts two volumes at {target}")
            targets.add(target)
            ro = vol.get("read_only", False)
            if not isinstance(ro, bool):
                raise ValueError(f"Service '{sname}' volume read_only must be a boolean")
            extra = set(vol) - {"volume", "target", "read_only"}
            if extra:
                raise ValueError(f"Service '{sname}' volume '{vol['volume']}' has unsupported fields: {sorted(extra)}")
            norm_v.append({"volume": vol["volume"], "target": target, "read_only": ro})
        cfg["volumes"] = norm_v
    for key in ("command", "entrypoint"):
        if key in service:
            cfg[key] = _argv(sname, key, service[key])
    if "working_dir" in service:
        cfg["working_dir"] = _abs_container_path(sname, "working_dir", service["working_dir"])
    if "user" in service:
        user = service["user"]
        if isinstance(user, int) and not isinstance(user, bool):
            user = str(user)
        if not isinstance(user, str) or not _USER_RE.match(user):
            raise ValueError(f"Service '{sname}' user must look like 'name', 'uid' or 'uid:gid'")
        cfg["user"] = user
    if "healthcheck" in service:
        hc = service["healthcheck"]
        if not isinstance(hc, dict) or "test" not in hc:
            raise ValueError(f"Service '{sname}' healthcheck must be a mapping with a 'test'")
        extra = set(hc) - {"test", "interval", "timeout", "retries", "start_period"}
        if extra:
            raise ValueError(f"Service '{sname}' healthcheck has unsupported fields: {sorted(extra)}")
        test = hc["test"]
        if test == "NONE" or test == ["NONE"]:
            cfg["healthcheck"] = {"test": ["NONE"]}
        else:
            if isinstance(test, list) and test and test[0] in ("CMD", "CMD-SHELL"):
                argv = _argv(sname, "healthcheck.test", test[1:])
                shell = argv[0] if test[0] == "CMD-SHELL" and len(argv) == 1 else __import__("shlex").join(argv)
            elif isinstance(test, str) and test.strip():
                shell = test.strip()
            else:
                raise ValueError(f"Service '{sname}' healthcheck.test must be a shell string, [CMD, ...], [CMD-SHELL, cmd] or NONE")
            norm_hc: Dict[str, Any] = {"test": ["CMD-SHELL", shell]}
            for field in ("interval", "timeout", "start_period"):
                if field in hc:
                    norm_hc[field] = _duration(sname, field, hc[field])
            if "retries" in hc:
                if type(hc["retries"]) is not int or hc["retries"] < 0:
                    raise ValueError(f"Service '{sname}' healthcheck.retries must be a non-negative integer")
                norm_hc["retries"] = hc["retries"]
            cfg["healthcheck"] = norm_hc
    if "cpu" in service:
        cpu = service["cpu"]
        if isinstance(cpu, bool) or not isinstance(cpu, (int, float)) or not 0 < cpu <= 512:
            raise ValueError(f"Service '{sname}' cpu must be a number of CPUs greater than 0")
        cfg["cpu"] = float(cpu)
    if "memory" in service:
        mem = service["memory"]
        if isinstance(mem, bool) or not isinstance(mem, (int, str)) or (isinstance(mem, str) and not _MEMORY_RE.match(mem.strip().lower())):
            raise ValueError(f"Service '{sname}' memory must be bytes (integer) or a size such as '512m' or '2g'")
        mem_s = str(mem).strip().lower()
        if memory_bytes(mem_s) < 6 * 1024 * 1024:
            raise ValueError(f"Service '{sname}' memory must be at least 6m (Docker minimum)")
        cfg["memory"] = mem_s
    if "build" in service:
        _validate_build(sname, service["build"])
    return cfg


def _validate_build(sname: str, build: Any) -> None:
    if isinstance(build, str):
        return
    if not isinstance(build, dict) or not isinstance(build.get("context", ""), str):
        raise ValueError(f"Service '{sname}' build must be a context path or a mapping {{context, dockerfile, args}}")
    if "dockerfile" in build and not isinstance(build["dockerfile"], str):
        raise ValueError(f"Service '{sname}' build.dockerfile must be a string")
    if "args" in build and not isinstance(build["args"], dict):
        raise ValueError(f"Service '{sname}' build.args must be a mapping")


def parse_manifest(raw_yaml: str) -> Dict[str, Any]:
    try:
        data = yaml.safe_load(raw_yaml)
    except yaml.YAMLError as exc:
        raise ValueError("Invalid YAML manifest") from exc
    if not isinstance(data, dict):
        raise ValueError("fereld.yaml must parse to a mapping")
    name = data.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Manifest 'name' is required")
    version = data.get("version", "1")
    if str(version) != "1":
        raise ValueError("Unsupported manifest version")
    services = data.get("services")
    if not isinstance(services, dict) or not 1 <= len(services) <= 100:
        raise ValueError("Manifest 'services' must contain 1 to 100 entries")
    for name_in_manifest, service in services.items():
        if not isinstance(name_in_manifest, str) or not name_in_manifest.strip() or not isinstance(service, dict):
            raise ValueError("Each manifest service requires a name and a mapping")
        dependencies = service.get("depends_on", [])
        if not isinstance(dependencies, list) or any(not isinstance(dep, str) for dep in dependencies):
            raise ValueError("Service dependencies must be a list of names")
        if any(key in service and (not isinstance(service[key], str) or not service[key].strip())
               for key in ("template", "engine", "runtime")):
            raise ValueError("Runtime selectors must be nonempty strings")
        if sum(key in service for key in ("template", "engine", "runtime")) > 1:
            raise ValueError("A service can specify only one runtime selector")
        if "required" in service and not isinstance(service["required"], bool):
            raise ValueError("Service 'required' must be a boolean")
        port = service.get("port", 8080)
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("Service port must be an integer from 1 to 65535")
        service_config(name_in_manifest, service)
    for name_in_manifest, service in services.items():
        for key, ref in ((service_config(name_in_manifest, service) or {}).get("service_uris") or {}).items():
            target = services.get(ref)
            if not isinstance(target, dict) or not target.get("template"):
                raise ValueError(
                    f"Service '{name_in_manifest}' env '{key}' references ${{services.{ref}.uri}}, but '{ref}' is not a "
                    "managed (template) service in this manifest"
                )
    policies = data.get("policies", {})
    if not isinstance(policies, dict):
        raise ValueError("Manifest 'policies' must be a mapping")
    return {"version": "1", "name": name.strip(), "services": services, "policies": policies}


def plan_manifest(manifest: Dict[str, Any]) -> Dict[str, Any]:
    """Topologically orders services (databases -> inference -> workers -> apps) and detects cycles."""
    services = manifest["services"]
    visiting = set()
    visited = set()
    order: List[str] = []

    def _kind_rank(svc: Dict[str, Any]) -> int:
        if svc.get("template"):
            return 0
        if svc.get("engine"):
            return 1
        if svc.get("runtime"):
            return 2
        return 3

    def _visit(svc_name: str) -> None:
        if svc_name in visited:
            return
        if svc_name in visiting:
            raise ValueError(f"Circular dependency detected at service '{svc_name}'")
        visiting.add(svc_name)
        svc = services[svc_name]
        refs = list(((service_config(svc_name, svc) or {}).get("service_uris") or {}).values()) if not svc.get("template") else []
        for dep in [*(svc.get("depends_on") or []), *refs]:
            if dep not in services:
                raise ValueError(f"Service '{svc_name}' depends on unknown service '{dep}'")
            _visit(dep)
        visiting.remove(svc_name)
        visited.add(svc_name)
        order.append(svc_name)

    for sname in sorted(services.keys(), key=lambda k: (_kind_rank(services[k]), k)):
        _visit(sname)

    actions = []
    for sname in order:
        svc = services[sname]
        if svc.get("template"):
            actions.append({"service": sname, "kind": "managed_service", "template": svc["template"]})
        elif svc.get("engine"):
            actions.append({"service": sname, "kind": "inference", "engine": svc["engine"], "model": svc.get("model"), "port": svc.get("port")})
        elif svc.get("runtime"):
            actions.append({
                "service": sname,
                "kind": "worker",
                "runtime": svc["runtime"],
                "cpu": svc.get("cpu", 1),
                "memory": svc.get("memory"),
                "image": svc.get("image"),
                "port": int(svc.get("port") or 8080),
            })
        else:
            actions.append({
                "service": sname,
                "kind": "app",
                "port": int(svc.get("port") or 8080),
                "build": svc.get("build"),
                "image": svc.get("image"),
            })

    # `required: false` and runtime config are recorded only when declared so existing spec hashes stay stable.
    for action in actions:
        if services[action["service"]].get("required") is False:
            action["required"] = False
        if action["kind"] in ("app", "worker"):
            cfg = service_config(action["service"], services[action["service"]])
            if cfg:
                action["config"] = cfg

    from .hosting import SERVICE_TEMPLATES

    data_bearing = [
        a["service"] for a in actions
        if a["kind"] == "managed_service"
        and (SERVICE_TEMPLATES.get(str(a["template"]).lower()) or {}).get("category") in DATA_BEARING_CATEGORIES
    ]
    return {
        "name": manifest["name"],
        "version": manifest["version"],
        "policies": manifest["policies"],
        "order": order,
        "actions": actions,
        "data_bearing": data_bearing,
    }


def _manifest_spec_hash(plan: Dict[str, Any], policies: Dict[str, Any]) -> str:
    import hashlib
    import json

    return hashlib.sha256(json.dumps({"actions": plan["actions"], "policies": policies}, sort_keys=True).encode("utf-8")).hexdigest()


class ManifestFenceLost(RuntimeError):
    """The reconciliation lease or its fencing token was lost: no further side effects or state commits are allowed."""


class ManifestApplyError(RuntimeError):
    """A manifest apply failed part-way. ``report`` records what was applied, what failed and what is still pending."""

    def __init__(self, message: str, report: Dict[str, Any]):
        super().__init__(message)
        self.report = report


# ---------------------------------------------------------------------------
# Runtime inspection helpers (Docker, hosting tables, inference endpoints)
# ---------------------------------------------------------------------------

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


def _image_matches_digest(image_id: Optional[str], digest: Optional[str]) -> bool:
    """`digest` is either a local image ID or a registry repo digest (`sha256:...` without the repo part)."""
    import json

    if not image_id or not digest:
        return False
    if image_id == digest or image_id.endswith(digest):
        return True
    proc = _docker_cmd(["image", "inspect", "--format", "{{json .RepoDigests}}", image_id])
    if proc is None or proc.returncode != 0:
        return False
    try:
        repo_digests = json.loads(proc.stdout or "[]") or []
    except ValueError:
        return False
    return any(str(rd) == digest or str(rd).endswith("@" + digest) for rd in repo_digests)


def _container_host_port(container: Dict[str, Any], port: int) -> Optional[int]:
    bindings = ((container.get("NetworkSettings") or {}).get("Ports") or {}).get(f"{port}/tcp") or []
    for binding in bindings:
        try:
            return int(binding.get("HostPort"))
        except (TypeError, ValueError):
            continue
    return None


def _probe_http(url: str, timeout: float = 2.0) -> bool:
    import urllib.request

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(urllib.request.Request(url, method="GET"), timeout=timeout) as resp:
            return 200 <= resp.status < 400
    except Exception:
        return False


def _probe_tcp(port: Optional[int], timeout: float = 2.0) -> bool:
    import socket

    if not port:
        return False
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _served_models(endpoint: str, timeout: float = 3.0) -> Optional[List[str]]:
    """Lists models an inference endpoint really serves (OpenAI `/models` or Ollama `/api/tags`); None if not exposed."""
    import json
    import urllib.request

    base = endpoint.rstrip("/")
    root = base[:-3] if base.endswith("/v1") else base
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for url, key, field in ((f"{base}/models", "data", "id"), (f"{root}/api/tags", "models", "name")):
        try:
            with opener.open(url, timeout=timeout) as resp:
                if not 200 <= resp.status < 300:
                    continue
                doc = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
        except Exception:
            continue
        items = doc.get(key) if isinstance(doc, dict) else None
        if isinstance(items, list):
            return [str(i.get(field) or i.get("model") or "") for i in items if isinstance(i, dict)]
    return None


def _model_matches(declared: str, served: List[str]) -> bool:
    want = declared.strip().lower()
    for model in served:
        have = model.strip().lower()
        if not have:
            continue
        if have == want or have == f"{want}:latest" or want == f"{have}:latest":
            return True
        if have.endswith("/" + want) or want.endswith("/" + have):
            return True
    return False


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


def _is_data_bearing(org_id: str, rec: Dict[str, Any]) -> bool:
    """Databases, vector stores, object storage and apps with attached volumes own persistent data."""
    from .hosting import SERVICE_TEMPLATES

    kind = rec.get("kind")
    if kind == "managed_service":
        tpl = SERVICE_TEMPLATES.get(str(rec.get("template") or "").lower()) or {}
        return tpl.get("category") in DATA_BEARING_CATEGORIES
    if kind in ("app", "worker") and (rec.get("config") or {}).get("volumes"):
        return True
    if kind in ("app", "worker") and rec.get("app_id"):
        row = _query_one("SELECT COUNT(*) AS n FROM app_volumes WHERE app_id = ? AND org_id = ?", (rec["app_id"], org_id))
        return bool(row and int(row["n"] or 0) > 0)
    return False


def _new_component(name: str, rec: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "component": name,
        "kind": rec.get("kind") or "unknown",
        "state": "in_sync",
        "required": rec.get("required", True) is not False,
        "data_bearing": False,
        "retained": bool(rec.get("retained")),
        "running": None,
        "healthy": None,
        "diffs": [],
        "warnings": [],
        "notes": [],
        "repairable": False,
    }


def _add_diff(comp: Dict[str, Any], field: str, expected: Any, actual: Any, repairable: bool = True) -> None:
    comp["diffs"].append({"field": field, "expected": expected, "actual": actual, "repairable": repairable})


def _check_app_config(org_id: str, stack: Optional[str], name: str, rec: Dict[str, Any], ctr: Dict[str, Any], comp: Dict[str, Any]) -> None:
    """Compares declared runtime config (env, secrets, volumes, command, healthcheck, limits...) with the container."""
    config = rec.get("config") or {}
    if not config:
        return
    cfg = ctr.get("Config") or {}
    host = ctr.get("HostConfig") or {}
    env: Dict[str, str] = {}
    for item in cfg.get("Env") or []:
        key, _, value = str(item).partition("=")
        env[key] = value
    for key, value in (config.get("env") or {}).items():
        if env.get(key) != value:
            _add_diff(comp, f"env.{key}", value, env.get(key))
    if config.get("secrets"):
        try:
            current = resolve_secret_env(org_id, name, config)
        except RuntimeError as exc:
            current = None
            comp["warnings"].append(str(exc))
        for sec in config["secrets"]:
            for key in sec.get("keys") or sorted((current or {}).keys()):
                if key not in env:
                    _add_diff(comp, f"secret.{sec['name']}.{key}", "set", "unset")
                elif current is not None and key in current and current[key] != env[key]:
                    # Values are compared, never reported.
                    _add_diff(comp, f"secret.{sec['name']}.{key}", "<current secret value>", "<stale value>")
    if config.get("service_uris"):
        try:
            current_uris = _resolve_service_uris(org_id, stack or "", name, config, None) if stack else {}
        except RuntimeError as exc:
            current_uris = {}
            comp["warnings"].append(str(exc))
        for key, ref in config["service_uris"].items():
            if key not in env:
                _add_diff(comp, f"service_uri.{ref}.{key}", "set", "unset")
            elif key in current_uris and current_uris[key] != env[key]:
                _add_diff(comp, f"service_uri.{ref}.{key}", "<current connection URI>", "<stale value>")  # never the URI
    mounts = {m.get("Destination"): m for m in ctr.get("Mounts") or []}
    for vol in config.get("volumes") or []:
        expected = stack_volume_name(org_id, stack, vol["volume"]) if stack else None
        mount = mounts.get(vol["target"])
        actual = None if not mount else f"{mount.get('Type')}:{mount.get('Name') or mount.get('Source')}{'' if mount.get('RW', True) else ':ro'}"
        want = f"volume:{expected or vol['volume']}{':ro' if vol['read_only'] else ''}"
        if not mount or mount.get("Type") != "volume" or (expected and mount.get("Name") != expected) or bool(mount.get("RW", True)) == bool(vol["read_only"]):
            _add_diff(comp, f"volume.{vol['target']}", want, actual)
    want_ep, want_cmd = _expected_argv(config)
    if want_ep is not None and list(cfg.get("Entrypoint") or []) != want_ep:
        _add_diff(comp, "entrypoint", want_ep, cfg.get("Entrypoint"))
    if want_cmd is not None and list(cfg.get("Cmd") or []) != want_cmd:
        _add_diff(comp, "command", want_cmd, cfg.get("Cmd"))
    if config.get("working_dir") and cfg.get("WorkingDir") != config["working_dir"]:
        _add_diff(comp, "working_dir", config["working_dir"], cfg.get("WorkingDir"))
    if config.get("user") and cfg.get("User") != config["user"]:
        _add_diff(comp, "user", config["user"], cfg.get("User"))
    hc = config.get("healthcheck")
    if hc:
        actual_hc = cfg.get("Healthcheck") or {}
        if list(actual_hc.get("Test") or []) != hc["test"]:
            _add_diff(comp, "healthcheck.test", hc["test"], actual_hc.get("Test"))
        for field, docker_field in (("interval", "Interval"), ("timeout", "Timeout"), ("start_period", "StartPeriod")):
            if field in hc and int(actual_hc.get(docker_field) or 0) != duration_ns(hc[field]):
                _add_diff(comp, f"healthcheck.{field}", hc[field], f"{int(actual_hc.get(docker_field) or 0) / 1e9:g}s")
        if "retries" in hc and int(actual_hc.get("Retries") or 0) != hc["retries"]:
            _add_diff(comp, "healthcheck.retries", hc["retries"], actual_hc.get("Retries"))
    if config.get("cpu") is not None and int(host.get("NanoCpus") or 0) != int(round(config["cpu"] * 1e9)):
        _add_diff(comp, "cpu", config["cpu"], (host.get("NanoCpus") or 0) / 1e9)
    if config.get("memory") is not None and int(host.get("Memory") or 0) != memory_bytes(config["memory"]):
        _add_diff(comp, "memory", config["memory"], host.get("Memory"))


def _inspect_app(org_id: str, rec: Dict[str, Any], comp: Dict[str, Any], stack: Optional[str] = None) -> None:
    import time

    app_id = rec.get("app_id")
    comp["app_id"] = app_id
    if not app_id:
        comp["state"] = "missing"
        _add_diff(comp, "hosted_app", "hosted app record", None)
        return
    comp["data_bearing"] = _is_data_bearing(org_id, rec)
    app = _query_one("SELECT * FROM hosted_apps WHERE app_id = ? AND org_id = ?", (app_id, org_id))
    if not app or app.get("status") == "REMOVED":
        comp["state"] = "missing"
        _add_diff(comp, "hosted_app", "RUNNING", (app or {}).get("status") or "absent")
        return
    active_dep = app.get("active_deployment_id")
    comp["deployment_id"] = active_dep
    if not active_dep:
        comp["state"] = "missing"
        _add_diff(comp, "active_deployment", rec.get("deployment_id") or "an active deployment", None)
        return
    if rec.get("deployment_id") and active_dep != rec["deployment_id"]:
        _add_diff(comp, "deployment_id", rec["deployment_id"], active_dep)
    dep = _query_one("SELECT image_tag, image_digest, status FROM app_deployments WHERE deployment_id = ?", (active_dep,)) or {}
    expected_digest = dep.get("image_digest") or app.get("active_image_digest")
    comp["image_digest"] = expected_digest
    if rec.get("image") and dep.get("image_tag") and dep["image_tag"] != rec["image"]:
        _add_diff(comp, "image", rec["image"], dep["image_tag"])

    expected_name = f"fereld-app-{app_id}-{active_dep}"
    reachable, ctr = _docker_inspect("container", expected_name)
    if not reachable:
        comp["state"] = "unknown"
        comp["notes"].append("Docker runtime unavailable; container state could not be verified")
        return
    if ctr is None:
        others = _find_app_containers(app_id)
        if others:
            reachable, ctr = _docker_inspect("container", others[0])
            if ctr is not None:
                _add_diff(comp, "container", expected_name, others[0])
    if ctr is None:
        comp["state"] = "missing"
        comp["running"] = False
        _add_diff(comp, "container", expected_name, None)
        return
    comp["container"] = str(ctr.get("Name") or "").lstrip("/")
    state = ctr.get("State") or {}
    comp["running"] = bool(state.get("Running"))
    if not comp["running"]:
        comp["state"] = "unhealthy"
        comp["healthy"] = False
        _add_diff(comp, "running", True, f"{state.get('Status')} (exit code {state.get('ExitCode')})")
        return
    if expected_digest and not _image_matches_digest(ctr.get("Image"), expected_digest):
        _add_diff(comp, "image_digest", expected_digest, ctr.get("Image"))
    port = int(rec.get("port") or app.get("port") or 8080)
    bound = set(((ctr.get("HostConfig") or {}).get("PortBindings") or {}).keys()) | set(((ctr.get("Config") or {}).get("ExposedPorts") or {}).keys())
    if f"{port}/tcp" not in bound:
        _add_diff(comp, "port", port, sorted(bound))
    _check_app_config(org_id, stack, comp["component"], rec, ctr, comp)
    _network_diffs(org_id, stack, comp["component"], ctr, comp)
    health = state.get("Health") or {}
    if health.get("Status"):
        comp["healthy"] = health["Status"] == "healthy"
    else:
        host_port = _container_host_port(ctr, port)
        path = str(app.get("healthcheck_path") or "")
        comp["healthy"] = _probe_http(f"http://127.0.0.1:{host_port}{path}") if (host_port and path) else _probe_tcp(host_port)
    if not comp["healthy"]:
        comp["state"] = "unhealthy"
        _add_diff(comp, "health", "passing healthcheck", "failing")
    if rec.get("kind") == "worker":
        hostname = (ctr.get("Config") or {}).get("Hostname") or ""
        worker = _query_one(
            "SELECT worker_id, last_heartbeat FROM workers_state WHERE hostname = ? AND status = 'ONLINE' AND last_heartbeat >= ?",
            (hostname, time.time() - 90.0),
        ) if hostname else None
        comp["enrolled"] = bool(worker)
        if worker:
            comp["worker_id"] = worker["worker_id"]
        else:
            comp["warnings"].append(
                "runs as a generic container: no Fereld worker heartbeat comes from this container, "
                "so it is not enrolled in the scheduler"
            )


def _inspect_managed_service(org_id: str, rec: Dict[str, Any], comp: Dict[str, Any], stack: Optional[str] = None) -> None:
    from .hosting import SERVICE_TEMPLATES

    sid = rec.get("service_id")
    template = str(rec.get("template") or "").lower()
    tpl = SERVICE_TEMPLATES.get(template) or {}
    comp["service_id"] = sid
    comp["template"] = template
    comp["data_bearing"] = tpl.get("category") in DATA_BEARING_CATEGORIES
    if not sid:
        comp["state"] = "missing"
        _add_diff(comp, "managed_service", "provisioned service", None)
        return
    row = _query_one("SELECT status, image FROM managed_services WHERE service_id = ? AND org_id = ?", (sid, org_id))
    if not row or row.get("status") == "REMOVED":
        comp["state"] = "missing"
        _add_diff(comp, "managed_service", "RUNNING", (row or {}).get("status") or "absent", repairable=not comp["data_bearing"])
        return
    if row.get("status") not in ("RUNNING", "ACTIVE"):
        _add_diff(comp, "status", "RUNNING", row.get("status"))
    reachable, ctr = _docker_inspect("container", f"fereld-svc-{sid}")
    if not reachable:
        comp["state"] = "unknown"
        comp["notes"].append("Docker runtime unavailable; container state could not be verified")
        return
    if comp["data_bearing"]:
        volume = f"fereld-svc-{sid}-data"
        comp["volume"] = volume
        vol_reachable, vol = _docker_inspect("volume", volume)
        comp["volume_present"] = vol is not None if vol_reachable else None
        if vol_reachable and vol is None:
            _add_diff(comp, "volume", volume, None, repairable=False)
    if ctr is None:
        comp["state"] = "missing"
        comp["running"] = False
        _add_diff(comp, "container", f"fereld-svc-{sid}", None, repairable=not comp["data_bearing"])
        return
    state = ctr.get("State") or {}
    comp["running"] = bool(state.get("Running"))
    expected_image = tpl.get("image") or row.get("image")
    actual_image = (ctr.get("Config") or {}).get("Image")
    if expected_image and actual_image != expected_image:
        _add_diff(comp, "image", expected_image, actual_image, repairable=not comp["data_bearing"])
    _network_diffs(org_id, stack, comp["component"], ctr, comp)
    if not comp["running"]:
        comp["state"] = "unhealthy"
        comp["healthy"] = False
        _add_diff(comp, "running", True, f"{state.get('Status')} (exit code {state.get('ExitCode')})", repairable=not comp["data_bearing"])
        return
    health = state.get("Health") or {}
    if health.get("Status"):
        comp["healthy"] = health["Status"] == "healthy"
    else:
        comp["healthy"] = _probe_tcp(_container_host_port(ctr, int(tpl.get("port") or 0)))
    if not comp["healthy"]:
        comp["state"] = "unhealthy"
        _add_diff(comp, "health", "accepting connections", "failing", repairable=not comp["data_bearing"])


def _inspect_inference(rec: Dict[str, Any], comp: Dict[str, Any]) -> None:
    from .agent_platform import InferenceEngineAdapter

    endpoint = rec.get("endpoint")
    comp.update({"engine": rec.get("engine"), "model": rec.get("model"), "endpoint": endpoint})
    if not endpoint:
        comp["state"] = "missing"
        _add_diff(comp, "endpoint", "serving endpoint", None)
        return
    healthy = bool(InferenceEngineAdapter.check_server_health(endpoint, timeout=2.0))
    comp["running"] = healthy
    comp["healthy"] = healthy
    if not healthy:
        comp["state"] = "unhealthy"
        _add_diff(comp, "endpoint", f"{endpoint} serving", "unreachable")
        return
    model = rec.get("model")
    if not model:
        return
    served = _served_models(endpoint)
    if served is None:
        comp["model_verified"] = None
        comp["notes"].append("endpoint does not list its models; declared model could not be verified")
    elif _model_matches(str(model), served):
        comp["model_verified"] = True
    else:
        comp["model_verified"] = False
        # A missing model needs a pull/download on the engine; redeploying the endpoint does not fix it.
        _add_diff(comp, "model", model, served[:20], repairable=False)


def inspect_component(org_id: str, name: str, rec: Dict[str, Any], stack: Optional[str] = None) -> Dict[str, Any]:
    """Compares one recorded (desired) component against what is actually running."""
    comp = _new_component(name, rec)
    apply_state = rec.get("apply_state")
    if apply_state in ("pending", "failed"):
        comp["state"] = apply_state
        comp["data_bearing"] = _is_data_bearing(org_id, rec) if rec.get("kind") else False
        if rec.get("apply_error"):
            comp["notes"].append(f"last apply error: {rec['apply_error']}")
        if rec.get("desired"):
            comp["desired"] = rec["desired"]
        return comp
    if rec.get("pending_removal"):
        comp["notes"].append("removed from the manifest; removal is pending until an apply completes")
    try:
        kind = rec.get("kind")
        if kind in ("app", "worker"):
            _inspect_app(org_id, rec, comp, stack)
        elif kind == "managed_service":
            _inspect_managed_service(org_id, rec, comp, stack)
        elif kind == "inference":
            _inspect_inference(rec, comp)
        else:
            comp["state"] = "unknown"
            comp["notes"].append(f"unknown component kind {kind!r}")
    except Exception as exc:  # inspection must never take the API down
        log.warning("Drift inspection failed for component %s", name, exc_info=True)
        comp["state"] = "unknown"
        comp["notes"].append(f"inspection error: {exc}")
    if comp["state"] == "in_sync" and comp["diffs"]:
        comp["state"] = "drifted"
    comp["repairable"] = (
        comp["state"] in ("missing", "unhealthy", "drifted")
        and not comp["data_bearing"]
        and all(d.get("repairable", True) for d in comp["diffs"])
    )
    return comp


def _ordered_names(services: Dict[str, Any], order: Optional[List[str]]) -> List[str]:
    names = [n for n in (order or []) if n in services]
    return names + sorted(n for n in services if n not in names)


def _inspect_services(org_id: str, services: Dict[str, Any], order: Optional[List[str]] = None, stack: Optional[str] = None) -> List[Dict[str, Any]]:
    return [inspect_component(org_id, n, services[n], stack) for n in _ordered_names(services, order)]


def _apply_complete(services: Dict[str, Any]) -> bool:
    return all(
        rec.get("apply_state", "applied") in ("applied", "retained") and not rec.get("pending_removal")
        for rec in services.values()
    )


def compute_stack_status(components: List[Dict[str, Any]], apply_complete: bool = True) -> str:
    """ACTIVE only when every managed component is verified in sync.

    FAILED: the last apply is incomplete, or a required component is missing / not running.
    DEGRADED: something is drifted or unhealthy (or an optional component is down).
    UNKNOWN: nothing is known to be wrong but some component could not be verified (e.g. Docker unreachable).
    Retained (data-bearing, no longer declared) services are reported but do not affect status.
    """
    active = [c for c in components if not c.get("retained")]
    if not apply_complete or any(c["state"] in ("pending", "failed") for c in active):
        return "FAILED"
    for c in active:
        down = c["state"] == "missing" or (c["state"] == "unhealthy" and c.get("running") is False)
        if down and c.get("required", True):
            return "FAILED"
    if any(c["state"] in ("missing", "unhealthy", "drifted") for c in active):
        return "DEGRADED"
    if any(c["state"] == "unknown" for c in active):
        return "UNKNOWN"
    return "ACTIVE"


def _summarize(components: List[Dict[str, Any]]) -> Dict[str, int]:
    summary: Dict[str, int] = {}
    for c in components:
        summary[c["state"]] = summary.get(c["state"], 0) + 1
    return summary


def _load_deployment_row(org_id: str, name: str) -> Dict[str, Any]:
    return _query_one("SELECT * FROM manifest_deployments WHERE org_id = ? AND name = ?", (org_id, name)) or {}


def _latest_revision(org_id: str, name: str) -> Dict[str, Any]:
    return _query_one(
        "SELECT * FROM manifest_revisions WHERE org_id = ? AND name = ? ORDER BY created_at DESC LIMIT 1",
        (org_id, name),
    ) or {}


def manifest_drift(org_id: str, name: str, manifest: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """Read-only drift report: last applied revision (desired) vs. what is actually running.

    When `manifest` is given, also reports whether that spec differs from the last applied one.
    """
    import json
    import time

    row = _load_deployment_row(org_id, name)
    if not row:
        return None
    services = json.loads(row.get("services_json") or "{}")
    order = json.loads(row.get("order_json") or "[]")
    components = _inspect_services(org_id, services, order, name)
    complete = _apply_complete(services)
    torn_down = row.get("status") == TORN_DOWN
    status = TORN_DOWN if torn_down else compute_stack_status(components, complete)
    report: Dict[str, Any] = {
        "name": name,
        "project_id": row.get("project_id"),
        "spec_hash": row.get("spec_hash"),
        "recorded_status": row.get("status"),
        "status": status,
        "in_sync": status == "ACTIVE",
        "apply_complete": complete,
        "components": [c for c in components if not c["retained"]],
        "retained_services": [c for c in components if c["retained"]],
        "summary": _summarize([c for c in components if not c["retained"]]),
        "manual_action_required": [
            c["component"] for c in components
            if c["state"] in ("missing", "unhealthy", "drifted") and not c["repairable"]
        ],
        "checked_at": time.time(),
    }
    if torn_down:
        report["torn_down"] = True
        report["hint"] = ("Stack was torn down; the services listed as retained (and their volumes) were kept. "
                          "`fereld deploy` re-creates the stack and re-adopts them.")
    if manifest is not None:
        local_hash = _manifest_spec_hash(plan_manifest(manifest), manifest["policies"])
        report["spec_changed"] = local_hash != row.get("spec_hash")
        report["local_spec_hash"] = local_hash
    return report


# ---------------------------------------------------------------------------
# Side-effecting helpers
# ---------------------------------------------------------------------------

def _cleanup_removed_service(org_id: str, svc_record: Dict[str, Any], *, failed_attempt: bool = False,
                             force_data: bool = False) -> Dict[str, Any]:
    """Stops/removes a stateless component's runtime and marks its DB record.

    Data-bearing components (databases, vector stores, object storage, apps with volumes) are NEVER removed
    here: they are returned as ``{"action": "retained"}`` so the caller preserves and reports them. The only
    exception is ``failed_attempt=True``: the container of a managed service whose provisioning in this very run
    never became healthy is removed (its named volume is kept; volumes are never deleted).
    """
    import shutil
    import subprocess
    from .db_backend import db_transaction

    if not force_data and (svc_record.get("retained") or (not failed_attempt and _is_data_bearing(org_id, svc_record))):
        return {"action": "retained", "reason": "data-bearing service preserved; remove it manually if intended"}

    kind = svc_record.get("kind")
    docker_bin = shutil.which("docker")
    if kind in ("app", "worker") and svc_record.get("app_id"):
        app_id = svc_record["app_id"]
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute("UPDATE app_deployments SET status = 'STOPPED' WHERE app_id = ? AND org_id = ?", (app_id, org_id))
            cur.execute("UPDATE hosted_apps SET status = 'REMOVED' WHERE app_id = ? AND org_id = ?", (app_id, org_id))
        if docker_bin:
            ps = subprocess.run([docker_bin, "ps", "-a", "-q", "--filter", f"name={app_id}"], capture_output=True, text=True, check=False, timeout=10)
            for cid in (ps.stdout or "").splitlines():
                if cid.strip():
                    subprocess.run([docker_bin, "rm", "-f", cid.strip()], capture_output=True, check=False, timeout=15)
        return {"action": "removed"}
    if kind == "inference" and svc_record.get("process_id"):
        from .agent_platform import InferenceEngineAdapter
        try:
            InferenceEngineAdapter.stop_local_server(svc_record["process_id"])
        except Exception:
            log.warning("Could not stop inference server %s", svc_record["process_id"], exc_info=True)
        return {"action": "stopped"}
    if kind == "managed_service" and svc_record.get("service_id"):
        svc_id = svc_record["service_id"]
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                "UPDATE managed_services SET status = ? WHERE service_id = ? AND org_id = ?",
                ("FAILED" if failed_attempt else "REMOVED", svc_id, org_id),
            )
        if docker_bin:
            ps = subprocess.run([docker_bin, "ps", "-a", "-q", "--filter", f"name={svc_id}"], capture_output=True, text=True, check=False, timeout=10)
            for cid in (ps.stdout or "").splitlines():
                if cid.strip():
                    # No `-v`: named data volumes survive container removal.
                    subprocess.run([docker_bin, "rm", "-f", cid.strip()], capture_output=True, check=False, timeout=15)
        return {"action": "removed"}
    return {"action": "noop"}


def _was_retained(result: Any) -> bool:
    return isinstance(result, dict) and result.get("action") == "retained"


def _retained_key(services: Dict[str, Any], name: str, rec: Dict[str, Any]) -> str:
    if name not in services:
        return name
    ident = rec.get("service_id") or rec.get("app_id") or "prev"
    return f"{name}.retained.{ident}"


def _target_image(action: Dict[str, Any]) -> str:
    return str(action.get("image") or ("python:3.10-slim" if str(action.get("runtime")).lower() == "python" else f"{action.get('runtime')}:latest"))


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


def _network_diffs(org_id: str, stack: Optional[str], name: str, ctr: Dict[str, Any], comp: Dict[str, Any]) -> None:
    """Every stack container must be on the stack network with its service name as an alias."""
    networks = (ctr.get("NetworkSettings") or {}).get("Networks")
    if not stack or not isinstance(networks, dict):
        return  # the runtime does not report networks: nothing to compare
    net = stack_network_name(org_id, stack)
    attached = networks.get(net)
    if attached is None:
        _add_diff(comp, "network", f"{net} (alias {name})", sorted(networks))
    elif name not in (attached.get("Aliases") or []) + (attached.get("DNSNames") or []):
        _add_diff(comp, "network.alias", name, attached.get("Aliases"))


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


def _reusable(prev: Optional[Dict[str, Any]], action: Dict[str, Any], forced: bool) -> bool:
    """True when the recorded component already satisfies `action` and needs no side effect."""
    if not prev or forced or prev.get("apply_state", "applied") not in ("applied", "retained"):
        return False
    kind = action["kind"]
    if kind == "managed_service":
        return (
            prev.get("kind", "managed_service") == "managed_service"
            and bool(prev.get("service_id"))
            and prev.get("template") == action["template"]
            and prev.get("status") in ("RUNNING", "ACTIVE")
        )
    if kind == "inference":
        return (
            prev.get("kind") == "inference"
            and prev.get("engine") == action["engine"]
            and prev.get("model") == action.get("model")
            and prev.get("status") == "ACTIVE"
        )
    return (
        prev.get("kind", kind) == kind
        and bool(prev.get("app_id"))
        and prev.get("image") == _target_image(action)
        and int(prev.get("port") or 8080) == int(action.get("port") or 8080)
        and prev.get("config") == action.get("config")
    )


def _same_instance(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    for key in ("service_id", "app_id", "process_id"):
        if a.get(key) or b.get(key):
            return a.get(key) == b.get(key)
    return True


def _find_or_create_project(org_id: str, name: str) -> Tuple[str, str]:
    """Reuses the project a previous (failed) first apply of this stack created instead of duplicating it."""
    from .hosting import HostingPlatform

    proj = _query_one(
        "SELECT project_id FROM projects WHERE org_id = ? AND name = ? AND description = ? ORDER BY created_at ASC LIMIT 1",
        (org_id, name, "Managed by fereld manifest"),
    )
    if proj:
        env = _query_one(
            "SELECT env_id FROM environments WHERE project_id = ? AND org_id = ? AND name = 'production' ORDER BY created_at ASC LIMIT 1",
            (proj["project_id"], org_id),
        )
        if env:
            return proj["project_id"], env["env_id"]
    created = HostingPlatform.create_project(org_id, name, description="Managed by fereld manifest")
    return created["project_id"], created["default_env_id"]


def _commit_state(
    org_id: str,
    name: str,
    project_id: str,
    env_id: str,
    spec_hash: str,
    policies: Dict[str, Any],
    services: Dict[str, Any],
    order: List[str],
    status: str,
    fencing_token: int,
    push_revision: Optional[Dict[str, Any]] = None,
    delete_revision_id: Optional[str] = None,
) -> None:
    """Fenced upsert of the stack state; a writer holding an older fencing token is rejected."""
    import json
    import time
    import uuid
    from .db_backend import db_transaction

    now = time.time()
    with db_transaction(immediate=True) as (_conn, cur):
        cur.execute(
            """
            INSERT INTO manifest_deployments (org_id, name, project_id, env_id, spec_hash, policies_json, services_json, order_json, status, fencing_token, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (org_id, name) DO UPDATE SET
                spec_hash = EXCLUDED.spec_hash,
                policies_json = EXCLUDED.policies_json,
                services_json = EXCLUDED.services_json,
                order_json = EXCLUDED.order_json,
                status = EXCLUDED.status,
                fencing_token = EXCLUDED.fencing_token,
                updated_at = EXCLUDED.updated_at
            WHERE manifest_deployments.fencing_token <= EXCLUDED.fencing_token
            """,
            (org_id, name, project_id, env_id, spec_hash, json.dumps(policies), json.dumps(services), json.dumps(order), status, fencing_token, now),
        )
        if cur.rowcount == 0:
            raise RuntimeError(f"Stale manifest fencing token {fencing_token} rejected for '{name}'")
        if push_revision:
            cur.execute(
                """
                INSERT INTO manifest_revisions (revision_id, org_id, name, spec_hash, services_json, order_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"mrev_{uuid.uuid4().hex[:12]}",
                    org_id,
                    name,
                    push_revision["spec_hash"],
                    push_revision["services_json"],
                    push_revision["order_json"],
                    now,
                ),
            )
        if delete_revision_id:
            cur.execute("DELETE FROM manifest_revisions WHERE revision_id = ?", (delete_revision_id,))


def _persist_status(org_id: str, name: str, status: str, fencing_token: int) -> None:
    import time
    from .db_backend import db_transaction

    with db_transaction(immediate=True) as (_conn, cur):
        cur.execute(
            "UPDATE manifest_deployments SET status = ?, fencing_token = ?, updated_at = ? WHERE org_id = ? AND name = ? AND fencing_token <= ?",
            (status, fencing_token, time.time(), org_id, name, fencing_token),
        )
        if cur.rowcount == 0:
            raise RuntimeError(f"Stale manifest fencing token {fencing_token} rejected for '{name}'")


def _restore_services(
    org_id: str,
    stack: str,
    current_services: Dict[str, Any],
    target_services: Dict[str, Any],
    fence: Callable[[], None],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Brings runtime back to `target_services` (a recorded revision). Returns (restored_services, retained)."""
    from .hosting import HostingPlatform

    restored: Dict[str, Any] = {}
    for sname, prev_svc in target_services.items():
        fence()
        if prev_svc.get("kind") in ("app", "worker") and prev_svc.get("app_id") and prev_svc.get("deployment_id") and not prev_svc.get("retained"):
            rb = HostingPlatform.rollback_app(prev_svc["app_id"], org_id, prev_svc["deployment_id"], fence_check=fence,
                                              run_options=build_run_options(org_id, stack, sname, prev_svc.get("config"), target_services))
            restored[sname] = {
                **prev_svc,
                "status": "ACTIVE",
                "apply_state": "applied",
                "deployment_id": rb.get("active_deployment_id") or rb.get("deployment_id") or prev_svc["deployment_id"],
            }
        else:
            restored[sname] = prev_svc

    retained: Dict[str, Any] = {}
    for cur_name, cur_svc in current_services.items():
        target = target_services.get(cur_name)
        if target is not None and _same_instance(cur_svc, target):
            continue
        if cur_svc.get("apply_state") in ("pending", "failed") and not (cur_svc.get("service_id") or cur_svc.get("app_id") or cur_svc.get("process_id")):
            continue  # never provisioned: nothing to compensate
        fence()
        if cur_svc.get("retained"):
            res: Any = {"action": "retained"}
        else:
            res = _cleanup_removed_service(org_id, cur_svc)
        if _was_retained(res):
            key = _retained_key(restored, cur_name, cur_svc)
            retained[key] = {**cur_svc, "retained": True, "apply_state": "retained"}
    restored.update(retained)
    return restored, retained


def _compensate_run(org_id: str, stack: str, touched: List[Dict[str, Any]], fence: Callable[[], None]) -> Dict[str, Any]:
    """Undoes the side effects of one failed apply in reverse order. Data-bearing services are retained."""
    from .hosting import HostingPlatform

    compensated: List[Dict[str, Any]] = []
    retained: List[Tuple[str, Dict[str, Any]]] = []
    restored_deployments: Dict[str, str] = {}
    errors: List[Dict[str, Any]] = []
    for item in reversed(touched):
        fence()
        sname, rec, prev = item["service"], item["rec"], item.get("prev") or {}
        kind = rec.get("kind")
        try:
            if kind in ("app", "worker"):
                if item["created"]:
                    res = _cleanup_removed_service(org_id, rec)
                    compensated.append({"service": sname, "action": res.get("action") if isinstance(res, dict) else "removed"})
                elif prev.get("deployment_id") and prev["deployment_id"] != rec.get("deployment_id"):
                    rb = HostingPlatform.rollback_app(rec["app_id"], org_id, prev["deployment_id"], fence_check=fence,
                                                      run_options=build_run_options(org_id, stack, sname, prev.get("config")))
                    dep_id = rb.get("active_deployment_id") or rb.get("deployment_id") or prev["deployment_id"]
                    restored_deployments[sname] = dep_id
                    compensated.append({"service": sname, "action": "rolled_back", "deployment_id": dep_id})
            elif item["created"]:
                res = _cleanup_removed_service(org_id, rec)
                if _was_retained(res):
                    retained.append((sname, rec))
                    compensated.append({"service": sname, "action": "retained", "reason": res.get("reason")})
                else:
                    compensated.append({"service": sname, "action": res.get("action") if isinstance(res, dict) else "removed"})
        except ManifestFenceLost:
            raise
        except Exception as exc:
            log.warning("Compensating action failed for manifest component %s", sname, exc_info=True)
            errors.append({"service": sname, "error": str(exc)})
    return {"compensated": compensated, "retained": retained, "restored_deployments": restored_deployments, "errors": errors}


def _make_fence(lease_name: str, holder: str, fencing_token: int) -> Callable[[], None]:
    from .ha_coordinator import HACoordinator

    def _fence() -> None:
        res = HACoordinator.try_acquire_or_renew_lease(lease_name, holder_id=holder, ttl_seconds=60.0)
        if not res.get("is_leader") or int(res.get("fencing_token", -1)) != int(fencing_token):
            raise ManifestFenceLost(f"Lost reconciliation lease for manifest '{lease_name.rsplit(':', 1)[-1]}' (fencing token {fencing_token})")

    return _fence


# ---------------------------------------------------------------------------
# Reconciler
# ---------------------------------------------------------------------------

def reconcile_manifest(
    org_id: str,
    manifest: Dict[str, Any],
    *,
    repair: bool = False,
    rollback_on_failure: bool = False,
) -> Dict[str, Any]:
    """Idempotently reconciles a manifest under a fenced lease.

    - Re-running an unchanged, fully applied manifest is a no-op that reports live status.
    - A failed apply keeps (and records) the components that were applied; re-running resumes from there
      without duplicating containers. With ``rollback_on_failure`` the run's side effects are compensated
      instead and the stack returns to its last healthy revision.
    - ``repair`` redeploys drifted/missing/unhealthy *stateless* components; data-bearing ones are only reported.
    - Data-bearing services are never removed implicitly (removed from the manifest -> retained and reported).
    """
    import json
    import os
    import uuid
    from .ha_coordinator import HACoordinator
    from .hosting import HostingPlatform

    plan = plan_manifest(manifest)
    for action in plan["actions"]:
        if action["kind"] in ("app", "worker"):
            if action["kind"] == "app" and not action.get("image"):
                hint = (" (`build:` is not executed by manifest deploys: build and push the image, then set 'image')"
                        if action.get("build") else "")
                raise NotImplementedError(f"App service '{action['service']}' requires an explicit 'image' for live manifest reconciliation{hint}")
            if os.getenv("FERELD_HOSTING_RUNTIME", "").strip().lower() != "docker":
                raise NotImplementedError(f"FERELD_HOSTING_RUNTIME=docker is required for live {action['kind']} manifest deployment")

    name = manifest["name"]
    lease_name = f"manifest:{org_id}:{name}"
    holder = f"manifest:{HACoordinator.get_node_id()}:{uuid.uuid4().hex[:8]}"
    lease = HACoordinator.try_acquire_or_renew_lease(lease_name, holder_id=holder, ttl_seconds=60.0)
    if not lease.get("is_leader"):
        raise RuntimeError(f"Manifest '{name}' is currently being reconciled by another worker")
    fencing_token = int(lease["fencing_token"])
    _fence = _make_fence(lease_name, holder, fencing_token)

    try:
        spec_hash = _manifest_spec_hash(plan, manifest["policies"])
        existing_row = _load_deployment_row(org_id, name)
        prior_services: Dict[str, Any] = json.loads(existing_row.get("services_json") or "{}") if existing_row else {}
        prior_complete = _apply_complete(prior_services)
        torn_down = existing_row.get("status") == TORN_DOWN if existing_row else False
        same_spec = bool(existing_row) and existing_row.get("spec_hash") == spec_hash and not torn_down

        def _public(services: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
            return ({k: v for k, v in services.items() if not v.get("retained")}, {k: v for k, v in services.items() if v.get("retained")})

        def _noop_response(components: List[Dict[str, Any]], extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
            status = compute_stack_status(components, True)
            if status != existing_row.get("status"):
                _fence()
                _persist_status(org_id, name, status, fencing_token)
            services, retained = _public(prior_services)
            out = {
                "dry_run": False,
                "idempotent_noop": True,
                "name": name,
                "project_id": existing_row["project_id"],
                "env_id": existing_row["env_id"],
                "policies": json.loads(existing_row["policies_json"]),
                "services": services,
                "retained_services": retained,
                "order": json.loads(existing_row["order_json"]),
                "spec_hash": spec_hash,
                "status": status,
                "drift_summary": _summarize([c for c in components if not c["retained"]]),
            }
            if status != "ACTIVE":
                out["hint"] = "Live state differs from the applied revision; run `fereld drift` for details or deploy with --repair"
            out.update(extra or {})
            return out

        # 0. Containers recorded before stack networks existed (or detached by hand) rejoin the stack network.
        #    `docker network connect` does not restart anything, so this is safe for data-bearing services too.
        if prior_services and os.getenv("FERELD_HOSTING_RUNTIME", "").strip().lower() == "docker":
            _fence()
            attach_stack_network(org_id, name, prior_services)

        # 1. Repair planning: which recorded components are drifted, and may we touch them?
        force: set = set()
        manual_actions: List[Dict[str, Any]] = []
        if repair and prior_services:
            planned = {a["service"] for a in plan["actions"]}
            for comp in _inspect_services(org_id, {k: v for k, v in prior_services.items() if k in planned}, plan["order"], name):
                if comp["state"] not in ("missing", "unhealthy", "drifted"):
                    continue
                if comp["repairable"]:
                    force.add(comp["component"])
                else:
                    manual_actions.append({
                        "component": comp["component"],
                        "state": comp["state"],
                        "data_bearing": comp["data_bearing"],
                        "diffs": comp["diffs"],
                        "reason": (
                            "data-bearing component: Fereld never recreates, replaces or restarts it automatically; "
                            "inspect its container and volume and fix it manually"
                            if comp["data_bearing"]
                            else "drift cannot be fixed by redeploying (e.g. model not pulled on the engine)"
                        ),
                    })

        if same_spec and prior_complete and not force:
            reused = {k: v for k, v in prior_services.items()}
            components = _inspect_services(org_id, reused, json.loads(existing_row.get("order_json") or "[]"), name)
            extra = {"repair": {"repaired": [], "manual_actions": manual_actions}} if repair else None
            return _noop_response(components, extra)

        if existing_row.get("project_id"):
            project_id, env_id = existing_row["project_id"], existing_row["env_id"]
        else:
            project_id, env_id = _find_or_create_project(org_id, name)

        new_services: Dict[str, Any] = {}
        readopted: List[str] = []  # retained data services (e.g. kept by a teardown) taken back into the stack
        touched: List[Dict[str, Any]] = []
        replaced: List[Tuple[str, Dict[str, Any]]] = []
        current: Optional[str] = None
        inflight: Dict[str, Any] = {}
        try:
            for action in plan["actions"]:
                sname = action["service"]
                current, inflight = sname, {}
                prev = prior_services.get(sname)
                required = action.get("required", True) is not False
                _fence()
                if _reusable(prev, action, sname in force):
                    rec = {k: v for k, v in prev.items() if k not in ("retained", "pending_removal", "apply_error", "desired")}
                    if prev.get("retained"):
                        readopted.append(sname)
                elif action["kind"] == "managed_service":
                    res = HostingPlatform.provision_managed_service(org_id, project_id, env_id, action["template"], sname,
                                                                    network=stack_network(org_id, name, sname))
                    rec = {"kind": "managed_service", "service_id": res["service_id"], "template": action["template"], "status": res["status"]}
                    inflight["created"] = rec
                    if res.get("status") not in ("RUNNING", "ACTIVE"):
                        raise RuntimeError(f"Manifest managed service '{sname}' provisioning failed with status: {res.get('status')}"
                                           + (f": {res['error']}" if res.get("error") else ""))
                    touched.append({"service": sname, "created": True, "prev": prev, "rec": rec})
                    if prev and prev.get("service_id") and prev["service_id"] != rec["service_id"]:
                        replaced.append((sname, prev))
                elif action["kind"] == "inference":
                    from .agent_platform import InferenceEngineAdapter

                    key = str(action["engine"]).strip().lower().replace("-", "_")
                    probed = InferenceEngineAdapter.probe_engines().get(key) or {}
                    endpoint = probed.get("endpoint")
                    process_id = None
                    if endpoint and InferenceEngineAdapter.check_server_health(endpoint, timeout=2.0):
                        pass
                    elif key in ("ollama", "llama_cpp") and probed.get("installed"):
                        started = InferenceEngineAdapter.start_local_server(
                            key,
                            model_path=str(action.get("model") or ""),
                            port=int(action.get("port") or 11435),
                        )
                        endpoint = started["endpoint"]
                        process_id = started["process_id"]
                    else:
                        raise RuntimeError(f"Inference service '{sname}' ({action['engine']}) has no healthy endpoint or installed local runtime")
                    rec = {
                        "kind": "inference",
                        "engine": action["engine"],
                        "model": action.get("model"),
                        "endpoint": endpoint,
                        "process_id": process_id,
                        "status": "ACTIVE",
                    }
                    touched.append({"service": sname, "created": bool(process_id), "prev": prev, "rec": rec})
                    if prev and prev.get("process_id") and prev["process_id"] != process_id:
                        replaced.append((sname, prev))
                else:  # app / worker
                    target_image = _target_image(action)
                    target_port = int(action.get("port") or 8080)
                    if prev and prev.get("app_id"):
                        app_id = prev["app_id"]  # resume / update in place: never create a second app
                        created = prev.get("apply_state") == "failed" and not prev.get("deployment_id")
                    else:
                        app = HostingPlatform.create_app(org_id, project_id, env_id, sname, port=target_port)
                        app_id = app["app_id"]
                        created = True
                    inflight["app_id"] = app_id
                    inflight["app_created"] = created
                    run_options = build_run_options(org_id, name, sname, action.get("config"), {**prior_services, **new_services})
                    _fence()
                    dep = HostingPlatform.deploy_app(app_id, org_id, f"manifest-{name}", target_image, fence_check=_fence, run_options=run_options)
                    if dep.get("status") != "ACTIVE":
                        raise RuntimeError(f"Manifest {action['kind']} '{sname}' deployment failed: {dep.get('error') or dep.get('build_logs') or dep.get('status')}")
                    rec = {
                        "kind": action["kind"],
                        "app_id": app_id,
                        "deployment_id": dep["deployment_id"],
                        "image": target_image,
                        "port": target_port,
                        "status": dep["status"],
                    }
                    if action["kind"] == "worker":
                        rec["runtime"] = action["runtime"]
                        rec["cpu"] = action.get("cpu", 1)
                    if action.get("config"):
                        rec["config"] = action["config"]  # names/keys only: secret values are never recorded
                    touched.append({"service": sname, "created": created, "prev": prev, "rec": rec})
                rec["required"] = required
                rec["apply_state"] = "applied"
                new_services[sname] = rec
            current = None
        except ManifestFenceLost:
            raise  # another holder owns the stack now: no compensation, no state commit
        except Exception as exc:
            error = str(exc)
            failed_name = current
            created_attempt = inflight.get("created")
            if created_attempt is not None:
                _fence()
                try:
                    _cleanup_removed_service(org_id, created_attempt, failed_attempt=True)
                except ManifestFenceLost:
                    raise
                except Exception:
                    log.warning("Could not clean up the failed attempt of manifest component %s", failed_name, exc_info=True)

            touched_names = [t["service"] for t in touched]
            report: Dict[str, Any] = {
                "name": name,
                "status": "FAILED",
                "error": error,
                "failed_component": failed_name,
                "applied": touched_names,
                "reused": [n for n in new_services if n not in touched_names],
                "pending": [],
                "rolled_back": False,
                "retained_services": [],
                "fencing_token": fencing_token,
            }
            if rollback_on_failure:
                if inflight.get("app_created") and inflight.get("app_id"):
                    # The failing app was created in this run and never became active: drop its record too.
                    touched.append({"service": failed_name, "created": True, "prev": None,
                                    "rec": {"kind": "app", "app_id": inflight["app_id"]}})
                report["rollback"] = _rollback_after_failure(
                    org_id, name, existing_row, prior_services, prior_complete, touched, project_id, env_id,
                    manifest["policies"], fencing_token, _fence,
                )
                report["rolled_back"] = True
                report["status"] = report["rollback"]["status"]
                report["retained_services"] = report["rollback"]["retained_services"]
            else:
                partial: Dict[str, Any] = dict(new_services)
                reached = False
                for action in plan["actions"]:
                    sname = action["service"]
                    if sname == failed_name:
                        reached = True
                        base = dict(prior_services.get(sname) or {})
                        rec = {**base, "kind": action["kind"], "apply_state": "failed", "apply_error": error[:500], "desired": action}
                        if action["kind"] == "managed_service":
                            rec.setdefault("template", action["template"])
                            if not base.get("service_id"):
                                rec["status"] = "FAILED"
                        elif action["kind"] in ("app", "worker") and inflight.get("app_id"):
                            rec["app_id"] = inflight["app_id"]
                        rec["required"] = action.get("required", True) is not False
                        partial[sname] = rec
                    elif reached:
                        prev = prior_services.get(sname)
                        if _reusable(prev, action, sname in force):
                            partial[sname] = prev
                        else:
                            partial[sname] = {**(prev or {"kind": action["kind"]}), "apply_state": "pending", "desired": action,
                                              "required": action.get("required", True) is not False}
                            report["pending"].append(sname)
                for old_name, old_svc in prior_services.items():
                    if old_name not in partial:
                        partial[old_name] = old_svc if old_svc.get("retained") else {**old_svc, "pending_removal": True}
                if existing_row or new_services or inflight.get("app_id"):  # anything with an id must be resumable
                    push = existing_row if (existing_row and prior_complete and prior_services and not same_spec and not torn_down) else None
                    _fence()
                    _commit_state(org_id, name, project_id, env_id, spec_hash, manifest["policies"], partial, plan["order"],
                                  "FAILED", fencing_token, push_revision=push)
                    report["recorded"] = True
                    report["hint"] = "Fix the cause and re-run `fereld deploy` to resume, or deploy with --rollback-on-failure"
                else:
                    report["recorded"] = False
            raise ManifestApplyError(error, report) from exc

        # 2. Remove services dropped from the manifest and instances superseded in this run (stateless only).
        retained: Dict[str, Any] = {}
        removed: List[str] = []
        for old_name, old_svc in [(n, s) for n, s in prior_services.items() if n not in new_services] + replaced:
            if old_svc.get("retained"):
                res: Any = {"action": "retained"}
            else:
                _fence()
                res = _cleanup_removed_service(org_id, old_svc)
            if _was_retained(res):
                key = _retained_key({**new_services, **retained}, old_name, old_svc)
                retained[key] = {**{k: v for k, v in old_svc.items() if k != "pending_removal"}, "retained": True, "apply_state": "retained"}
            else:
                removed.append(old_name)

        # 3. Status: components touched in this run were verified by the platform; re-check the reused ones live.
        touched_names = {t["service"] for t in touched}
        components = _inspect_services(org_id, {k: v for k, v in new_services.items() if k not in touched_names}, plan["order"], name)
        for t in touched:
            comp = _new_component(t["service"], new_services[t["service"]])
            comp["running"] = comp["healthy"] = True
            comp["notes"].append("verified healthy at apply time")
            components.append(comp)
        status = compute_stack_status(components, True)

        final_services = {**new_services, **retained}
        push = existing_row if (existing_row and prior_complete and prior_services and not same_spec and not torn_down) else None
        _fence()
        _commit_state(org_id, name, project_id, env_id, spec_hash, manifest["policies"], final_services, plan["order"],
                      status, fencing_token, push_revision=push)
        out: Dict[str, Any] = {
            "dry_run": False,
            "idempotent_noop": False,
            "name": name,
            "project_id": project_id,
            "env_id": env_id,
            "policies": manifest["policies"],
            "services": new_services,
            "retained_services": retained,
            "removed_services": removed,
            "applied": [t["service"] for t in touched],
            "resumed": bool(existing_row) and not prior_complete,
            "readopted": readopted,
            "redeployed_after_teardown": torn_down,
            "order": plan["order"],
            "spec_hash": spec_hash,
            "fencing_token": fencing_token,
            "status": status,
            "drift_summary": _summarize(components),
        }
        build_ignored = [a["service"] for a in plan["actions"] if a.get("build") and a.get("image")]
        if build_ignored:
            out["warnings"] = [f"service '{n}': `build:` was not executed; the declared image was deployed" for n in build_ignored]
        if repair:
            out["repair"] = {"repaired": sorted(force & touched_names), "manual_actions": manual_actions}
        return out
    finally:
        HACoordinator.release_lease(lease_name, holder_id=holder)


def _rollback_after_failure(
    org_id: str,
    name: str,
    existing_row: Dict[str, Any],
    prior_services: Dict[str, Any],
    prior_complete: bool,
    touched: List[Dict[str, Any]],
    project_id: str,
    env_id: str,
    policies: Dict[str, Any],
    fencing_token: int,
    fence: Callable[[], None],
) -> Dict[str, Any]:
    """Compensates a failed run and returns the stack to its last healthy (fully applied) revision."""
    import json

    comp = _compensate_run(org_id, name, touched, fence)
    services = {k: dict(v) for k, v in prior_services.items()}
    for sname, dep_id in comp["restored_deployments"].items():
        if sname in services:
            services[sname]["deployment_id"] = dep_id
    for sname, rec in comp["retained"]:
        key = _retained_key(services, sname, rec)
        services[key] = {**rec, "retained": True, "apply_state": "retained"}

    result: Dict[str, Any] = {
        "compensated": comp["compensated"],
        "errors": comp["errors"],
        "retained_services": [k for k, v in services.items() if v.get("retained")],
    }
    if existing_row and prior_complete:
        # A failed redeploy of a torn-down stack returns it to TORN_DOWN (not a no-op-able ROLLED_BACK).
        back_to = TORN_DOWN if existing_row.get("status") == TORN_DOWN else "ROLLED_BACK"
        fence()
        _commit_state(org_id, name, project_id, env_id, existing_row["spec_hash"], json.loads(existing_row["policies_json"]),
                      services, json.loads(existing_row["order_json"]), back_to, fencing_token)
        result.update({"status": back_to, "restored_spec_hash": existing_row["spec_hash"]})
        return result
    rev = _latest_revision(org_id, name) if existing_row else {}
    if rev:
        restored, _retained = _restore_services(org_id, name, services, json.loads(rev["services_json"] or "{}"), fence)
        fence()
        _commit_state(org_id, name, project_id, env_id, rev["spec_hash"], json.loads(existing_row["policies_json"]),
                      restored, json.loads(rev["order_json"]), "ROLLED_BACK", fencing_token, delete_revision_id=rev["revision_id"])
        result.update({
            "status": "ROLLED_BACK",
            "restored_spec_hash": rev["spec_hash"],
            "retained_services": [k for k, v in restored.items() if v.get("retained")],
        })
        return result
    if existing_row:
        fence()
        _commit_state(org_id, name, project_id, env_id, existing_row["spec_hash"], json.loads(existing_row["policies_json"]),
                      services, json.loads(existing_row["order_json"]), "FAILED", fencing_token)
        result.update({"status": "FAILED", "note": "no healthy revision recorded; this run's changes were compensated"})
        return result
    if services:  # first apply: only retained data-bearing services remain; keep tracking them
        fence()
        _commit_state(org_id, name, project_id, env_id, "", policies, services, [], "ROLLED_BACK", fencing_token)
    result.update({"status": "ROLLED_BACK", "note": "first apply rolled back; no previous revision exists"})
    return result


def rollback_manifest(org_id: str, name: str) -> Optional[Dict[str, Any]]:
    """Rolls back manifest services and state to the previous recorded manifest revision."""
    import json
    import uuid
    from .ha_coordinator import HACoordinator

    lease_name = f"manifest:{org_id}:{name}"
    holder = f"manifest-rb:{HACoordinator.get_node_id()}:{uuid.uuid4().hex[:8]}"
    lease = HACoordinator.try_acquire_or_renew_lease(lease_name, holder_id=holder, ttl_seconds=60.0)
    if not lease.get("is_leader"):
        raise RuntimeError(f"Manifest '{name}' is currently locked by another operation")
    fencing_token = int(lease["fencing_token"])
    fence = _make_fence(lease_name, holder, fencing_token)

    try:
        existing_row = _load_deployment_row(org_id, name)
        if not existing_row:
            return None
        if existing_row.get("status") == TORN_DOWN:
            raise ValueError(f"Stack '{name}' was torn down; deploy it again (`fereld deploy`) instead of rolling back")
        rev_row = _latest_revision(org_id, name)
        if not rev_row:
            raise ValueError("No previous manifest revision available for rollback")

        current_services = json.loads(existing_row.get("services_json") or "{}")
        target_services = json.loads(rev_row.get("services_json") or "{}")
        restored_services, retained = _restore_services(org_id, name, current_services, target_services, fence)

        fence()
        _commit_state(
            org_id, name, existing_row["project_id"], existing_row["env_id"], rev_row["spec_hash"],
            json.loads(existing_row.get("policies_json") or "{}"), restored_services, json.loads(rev_row["order_json"]),
            "ROLLED_BACK", fencing_token, delete_revision_id=rev_row["revision_id"],
        )
        return {
            "name": name,
            "project_id": existing_row["project_id"],
            "env_id": existing_row["env_id"],
            "services": {k: v for k, v in restored_services.items() if not v.get("retained")},
            "retained_services": retained,
            "order": json.loads(rev_row["order_json"]),
            "spec_hash": rev_row["spec_hash"],
            "fencing_token": fencing_token,
            "status": "ROLLED_BACK",
        }
    finally:
        HACoordinator.release_lease(lease_name, holder_id=holder)


def _component_volumes(org_id: str, stack: str, rec: Dict[str, Any]) -> List[str]:
    """Docker named volumes owned by one stack component."""
    if rec.get("kind") == "managed_service" and rec.get("service_id"):
        return [f"fereld-svc-{rec['service_id']}-data"]
    if rec.get("kind") in ("app", "worker"):
        return [stack_volume_name(org_id, stack, v["volume"]) for v in (rec.get("config") or {}).get("volumes") or []]
    return []


def _remove_volume(volume: str) -> Tuple[bool, Optional[str]]:
    """(gone, error). A volume that does not exist counts as gone."""
    proc = _docker_cmd(["volume", "rm", volume], timeout=30.0)
    if proc is None:
        return False, "Docker runtime unavailable"
    if proc.returncode == 0 or "no such volume" in (proc.stderr or "").lower():
        return True, None
    return False, (proc.stderr or "").strip() or "docker volume rm failed"


def teardown_manifest(org_id: str, name: str, *, delete_data: bool = False, confirm: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Tears a deployed stack down under the stack's fenced reconciliation lease.

    Default: stateless apps/workers, inference processes and stateless managed services are removed; data-bearing
    services (databases, vector DBs, object storage, apps with volumes) keep running and every volume is kept. They
    stay recorded as retained, so a later deploy of the same stack re-adopts them with their data.
    ``delete_data`` (requires ``confirm == name``) also removes the data-bearing services and every stack volume.
    The stack network is removed once nothing is attached to it. The stack record is marked TORN_DOWN (revisions are
    kept). Re-running is idempotent. Returns None when the stack was never deployed.
    """
    import json
    import uuid
    from .ha_coordinator import HACoordinator
    from .hosting import HostingPlatform

    if delete_data and confirm != name:
        raise ValueError(f"delete_data removes databases and volumes permanently: pass confirm='{name}' (the stack name) to proceed")

    lease_name = f"manifest:{org_id}:{name}"
    holder = f"manifest-td:{HACoordinator.get_node_id()}:{uuid.uuid4().hex[:8]}"
    lease = HACoordinator.try_acquire_or_renew_lease(lease_name, holder_id=holder, ttl_seconds=60.0)
    if not lease.get("is_leader"):
        raise RuntimeError(f"Manifest '{name}' is currently being reconciled by another worker")
    fencing_token = int(lease["fencing_token"])
    fence = _make_fence(lease_name, holder, fencing_token)
    try:
        row = _load_deployment_row(org_id, name)
        if not row:
            return None
        was_torn_down = row.get("status") == TORN_DOWN
        services: Dict[str, Any] = json.loads(row.get("services_json") or "{}")
        order = json.loads(row.get("order_json") or "[]")
        removed: List[str] = []
        deleted_data: List[str] = []
        kept: Dict[str, Any] = {}
        retained_volumes: List[str] = []
        deleted_volumes: List[str] = []
        errors: List[Dict[str, Any]] = []

        # Dependents first: apps go before the databases they use.
        for sname in reversed(_ordered_names(services, order)):
            rec = services[sname]
            volumes = _component_volumes(org_id, name, rec)
            data = bool(rec.get("retained")) or _is_data_bearing(org_id, rec)
            never_provisioned = not (rec.get("service_id") or rec.get("app_id") or rec.get("process_id"))
            fence()
            if never_provisioned:
                removed.append(sname)  # a pending/failed record with nothing behind it
                continue
            if data and not delete_data:
                kept[sname] = {**{k: v for k, v in rec.items() if k not in ("pending_removal", "desired", "apply_error")},
                               "retained": True, "apply_state": "retained"}
                retained_volumes.extend(volumes)
                continue
            try:
                _cleanup_removed_service(org_id, rec, force_data=data)
            except ManifestFenceLost:
                raise
            except Exception as exc:
                log.warning("Teardown of manifest component %s failed", sname, exc_info=True)
                errors.append({"service": sname, "error": str(exc)})
                kept[sname] = rec
                continue
            (deleted_data if data else removed).append(sname)
            for vol in volumes:
                if not delete_data:
                    retained_volumes.append(vol)
                    continue
                fence()
                gone, err = _remove_volume(vol)
                if gone:
                    deleted_volumes.append(vol)
                else:
                    errors.append({"volume": vol, "error": err})

        network = stack_network_name(org_id, name)
        fence()
        network_removed = HostingPlatform.remove_network_if_empty(network)
        fence()
        _commit_state(org_id, name, row["project_id"], row["env_id"], row.get("spec_hash") or "",
                      json.loads(row.get("policies_json") or "{}"), kept, order, TORN_DOWN, fencing_token)
        retained = sorted(k for k, v in kept.items() if v.get("retained"))
        out: Dict[str, Any] = {
            "name": name,
            "status": TORN_DOWN,
            "delete_data": bool(delete_data),
            "already_torn_down": was_torn_down and not removed and not deleted_data,
            "removed_services": sorted(removed),
            "deleted_data_services": sorted(deleted_data),
            "retained_services": retained,
            "retained_volumes": sorted(set(retained_volumes)),
            "deleted_volumes": sorted(deleted_volumes),
            "network": network,
            "network_removed": network_removed,
            "errors": errors,
            "fencing_token": fencing_token,
        }
        if retained:
            out["hint"] = (f"Data-bearing services {retained} and their volumes were kept; `fereld deploy` re-adopts them. "
                           f"To delete them permanently: `fereld teardown {name} --delete-data`.")
        if not network_removed:
            out["network_note"] = "network kept: containers are still attached to it" if retained or errors else "network could not be removed"
        return out
    finally:
        HACoordinator.release_lease(lease_name, holder_id=holder)


def standalone_service_connection(org_id: str, service_id: str) -> Dict[str, Any]:
    """Connection details of a managed service by id. A manifest stack's service is answered like
    managed_service_connection; a standalone one gets `uri` with host = its name, an alias on the org network
    (`<name>.<org>.internal` is one too). A standalone container that predates the org network is attached to it
    (`docker network connect`, no restart). Contains the password: never log it."""
    from urllib.parse import urlsplit, urlunsplit
    from .hosting import HostingPlatform
    from .security import decrypt_secret_payload

    row = _query_one(
        "SELECT service_id, name, template_type, port, status, internal_host, connection_uri_enc FROM managed_services "
        "WHERE service_id = ? AND org_id = ?",
        (service_id, org_id),
    )
    if not row or row.get("status") == "REMOVED":
        raise LookupError(f"managed service '{service_id}' not found in this organization")
    owner = HostingPlatform.manifest_service_ids(org_id).get(service_id)
    if owner:
        res = managed_service_connection(org_id, owner[0], owner[1])
        return {**res, "scope": "stack", "name": row["name"]}

    stored = urlsplit(decrypt_secret_payload(row["connection_uri_enc"])["uri"])
    port = int(row.get("port") or stored.port or 0)
    creds = stored.netloc.rsplit("@", 1)[0]
    name = row["name"]
    container = f"fereld-svc-{service_id}"
    net = HostingPlatform.org_network(org_id, [name, row["internal_host"]])
    reachable, ctr = _docker_inspect("container", container)
    networks = ((ctr or {}).get("NetworkSettings") or {}).get("Networks")
    if reachable and isinstance(networks, dict) and net["name"] not in networks:
        try:
            HostingPlatform.ensure_network(net["name"], net["labels"])
            HostingPlatform.connect_network(container, net["name"], net["aliases"])
        except RuntimeError:
            log.warning("Could not attach %s to the org network", container, exc_info=True)
    host_uri = None
    proc = _docker_cmd(["port", container, f"{port}/tcp"])
    if proc is not None and proc.returncode == 0 and (proc.stdout or "").strip():
        host_port = (proc.stdout or "").strip().splitlines()[0].rsplit(":", 1)[-1]
        host_uri = urlunsplit((stored.scheme, f"{creds}@127.0.0.1:{host_port}", stored.path, stored.query, ""))
    return {
        "scope": "org",
        "service_id": service_id,
        "name": name,
        "template": row.get("template_type"),
        "status": row.get("status"),
        "network": net["name"],
        "host": name,
        "internal_host": row["internal_host"],
        "port": port,
        "username": stored.username,
        "database": stored.path.lstrip("/") or None,
        "uri": urlunsplit((stored.scheme, f"{creds}@{name}:{port}", stored.path, stored.query, "")),
        "internal_uri": urlunsplit((stored.scheme, f"{creds}@{row['internal_host']}:{port}", stored.path, stored.query, "")),
        "host_uri": host_uri,
    }


STACK_TEMPLATES: Dict[str, Dict[str, Any]] = {
    "private-chatgpt": {
        "title": "Private ChatGPT Alternative",
        "target_users": "Local AI enthusiasts",
        "yaml": """version: "1"
name: private-chatgpt
services:
  database:
    template: postgres
  inference:
    engine: ollama
    model: qwen2.5:0.5b
  webui:
    template: open-webui
    depends_on: [database, inference]
policies:
  network: private
  auto_recovery: true
  cloud_spending: disabled
""",
    },
    "private-rag": {
        "title": "Private Document RAG",
        "target_users": "Businesses handling confidential data",
        "yaml": """version: "1"
name: private-rag
services:
  database:
    template: postgres
  vectors:
    template: qdrant
  inference:
    engine: ollama
    model: qwen2.5:0.5b
  api:
    template: fastapi
    depends_on: [database, vectors, inference]
policies:
  network: private
  auto_recovery: true
  cloud_spending: disabled
""",
    },
    "coding-agent-workspace": {
        "title": "AI Coding-Agent Workspace",
        "target_users": "Software developers",
        "yaml": """version: "1"
name: coding-agent-workspace
services:
  database:
    template: postgres
  cache:
    template: redis
  worker:
    runtime: python
    cpu: 2
  api:
    template: fastapi
    depends_on: [database, cache, worker]
policies:
  network: private
  auto_recovery: true
  cloud_spending: disabled
""",
    },
    "multi-gpu-inference": {
        "title": "Multi-GPU Inference Cluster",
        "target_users": "AI startups",
        "yaml": """version: "1"
name: multi-gpu-inference
services:
  vllm_primary:
    engine: vllm
    model: meta-llama/Llama-3.1-8B-Instruct
  sglang_secondary:
    engine: sglang
    model: Qwen/Qwen2.5-7B-Instruct
  observability:
    template: langfuse
    depends_on: [vllm_primary, sglang_secondary]
policies:
  network: private
  auto_recovery: true
  cloud_spending: disabled
""",
    },
    "ai-image-gen": {
        "title": "AI Image Generation Platform",
        "target_users": "Creators",
        "yaml": """version: "1"
name: ai-image-gen
services:
  artifacts:
    template: minio
  studio:
    template: comfyui
    depends_on: [artifacts]
policies:
  network: private
  auto_recovery: true
  cloud_spending: disabled
""",
    },
    "private-voice-ai": {
        "title": "Private Voice AI Application",
        "target_users": "AI developers",
        "yaml": """version: "1"
name: private-voice-ai
services:
  cache:
    template: redis
  inference:
    engine: ollama
    model: qwen2.5:0.5b
  voice_api:
    template: fastapi
    depends_on: [cache, inference]
policies:
  network: private
  auto_recovery: true
  cloud_spending: disabled
""",
    },
    "ai-automation-n8n": {
        "title": "AI Automation with n8n",
        "target_users": "Small businesses",
        "yaml": """version: "1"
name: ai-automation-n8n
services:
  database:
    template: postgres
  inference:
    engine: ollama
    model: qwen2.5:0.5b
  automation:
    template: n8n
    depends_on: [database, inference]
policies:
  network: private
  auto_recovery: true
  cloud_spending: disabled
""",
    },
    "distributed-python": {
        "title": "Distributed Python Execution",
        "target_users": "Python engineers",
        "yaml": """version: "1"
name: distributed-python
services:
  database:
    template: postgres
  broker:
    template: redis
  worker:
    runtime: python
    cpu: 4
    depends_on: [database, broker]
policies:
  network: private
  auto_recovery: true
  cloud_spending: disabled
""",
    },
    "nextjs-ai-saas": {
        "title": "Full-Stack Next.js AI SaaS",
        "target_users": "Startup founders",
        "yaml": """version: "1"
name: nextjs-ai-saas
services:
  database:
    template: pgvector
  cache:
    template: valkey
  backend:
    template: fastapi
    depends_on: [database, cache]
  frontend:
    template: nextjs
    depends_on: [backend]
policies:
  network: private
  auto_recovery: true
  cloud_spending: disabled
""",
    },
    "ai-research-lab": {
        "title": "Private AI Research Environment",
        "target_users": "Researchers",
        "yaml": """version: "1"
name: ai-research-lab
services:
  vectors:
    template: qdrant
  artifacts:
    template: minio
  observability:
    template: langfuse
  worker:
    runtime: python
    cpu: 4
    depends_on: [vectors, artifacts, observability]
policies:
  network: private
  auto_recovery: true
  cloud_spending: disabled
""",
    },
}
