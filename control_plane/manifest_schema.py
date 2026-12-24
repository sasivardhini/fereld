"""Parsing, validation and dependency planning for `fereld.yaml`. Nothing here touches Docker or the database."""
from __future__ import annotations

import re
import shlex
from typing import Any, Dict, List, Optional

import yaml

# Managed-service template categories whose containers own persistent data. The reconciler never
# removes, replaces or "repairs" these implicitly: they are preserved and reported for manual action.
DATA_BEARING_CATEGORIES = frozenset({"database", "vector-db", "storage"})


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
                shell = argv[0] if test[0] == "CMD-SHELL" and len(argv) == 1 else shlex.join(argv)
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
