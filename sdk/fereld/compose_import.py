"""Convert a Docker Compose file into a Fereld ``fereld.yaml`` manifest.

Runs entirely client-side: it does not contact the control plane and does not import
``control_plane``. It needs PyYAML (``pip install 'fereld[compose]'``).

The manifest reconciler (control_plane/manifest.py) applies, per app service: ``image``,
``port``, ``depends_on``, ``env``, ``secrets``, named ``volumes``, ``command``, ``entrypoint``,
``working_dir``, ``user``, ``healthcheck``, ``cpu`` and ``memory``; managed services use
``template``. ``build`` is reported by the planner, but deploy does not run builds. Anything
else this module writes is kept in the file and listed in the preview as not applied.
"""
from __future__ import annotations

import os
import re
import sys
from typing import Any, Dict, List, Mapping, Optional, Tuple

EXIT_OK = 0
EXIT_FATAL = 1
EXIT_USAGE = 2

# Fields the reconciler applies on deploy; anything else is carried for reference.
APPLIED_KEYS = (
    "template", "image", "port", "depends_on", "env", "secrets", "volumes", "command",
    "entrypoint", "working_dir", "user", "healthcheck", "cpu", "memory",
)

SECRET_NAME_RE = re.compile(r"PASSWORD|PASSWD|SECRET|TOKEN|KEY|CREDENTIAL|PRIVATE", re.I)
URL_CREDENTIALS_RE = re.compile(r"[a-z][a-z0-9+.-]*://[^/\s:@]+:[^@\s]+@", re.I)
URL_HOST_RE = re.compile(r"^[a-z][a-z0-9+.-]*://(?:[^@/\s]*@)?([^:/?#\s@]+)(?::\d+)?(?:[/?#]\S*)?$", re.I)

# Official images that map onto Fereld managed templates (control_plane/hosting.py SERVICE_TEMPLATES).
DATABASES: Dict[str, Dict[str, Any]] = {
    "postgres": {"template": "postgres", "managed_image": "postgres:17-alpine", "data_dirs": ["/var/lib/postgresql/data"],
                 "env": {"POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB"},
                 "credentials": "user 'fereld', database named after the service, generated password"},
    "pgvector/pgvector": {"template": "pgvector", "managed_image": "pgvector/pgvector:pg17", "data_dirs": ["/var/lib/postgresql/data"],
                          "env": {"POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB"},
                          "credentials": "user 'fereld', database named after the service, generated password"},
    "mysql": {"template": "mysql", "managed_image": "mysql:8.4", "data_dirs": ["/var/lib/mysql"],
              "env": {"MYSQL_ROOT_PASSWORD", "MYSQL_DATABASE", "MYSQL_USER", "MYSQL_PASSWORD"},
              "credentials": "user 'fereld', database named after the service, generated password"},
    "mariadb": {"template": "mariadb", "managed_image": "mariadb:11.4", "data_dirs": ["/var/lib/mysql"],
                "env": {"MYSQL_ROOT_PASSWORD", "MYSQL_DATABASE", "MYSQL_USER", "MYSQL_PASSWORD",
                        "MARIADB_ROOT_PASSWORD", "MARIADB_DATABASE", "MARIADB_USER", "MARIADB_PASSWORD"},
                "credentials": "user 'fereld', database named after the service, generated password"},
    "mongo": {"template": "mongodb", "managed_image": "mongo:8.0", "data_dirs": ["/data/db"],
              "env": {"MONGO_INITDB_ROOT_USERNAME", "MONGO_INITDB_ROOT_PASSWORD", "MONGO_INITDB_DATABASE"},
              "credentials": "root user 'fereld', generated password"},
    "redis": {"template": "redis", "managed_image": "redis:7-alpine", "data_dirs": ["/data"], "env": set(),
              "credentials": "generated password for the 'default' user (--requirepass)"},
    "valkey/valkey": {"template": "valkey", "managed_image": "valkey/valkey:8.0-alpine", "data_dirs": ["/data"], "env": set(),
                      "credentials": "generated password for the 'default' user (--requirepass)"},
}

# Constructs that cannot be represented and whose loss would change behaviour or lose data.
FATAL_SERVICE_FIELDS = {
    "extends": "service inheritance is not resolved; inline the parent service first",
    "volumes_from": "sharing another container's volumes has no Fereld equivalent",
    "privileged": "privileged containers are not supported",
    "devices": "host device passthrough is not supported",
    "pid": "sharing the host/another PID namespace is not supported",
    "ipc": "sharing an IPC namespace is not supported",
    "configs": "Compose configs (files injected into containers) have no Fereld equivalent",
}
FATAL_TOP_LEVEL = {
    "include": "included Compose files are not resolved; merge them first (docker compose config)",
    "configs": "Compose configs (files injected into containers) have no Fereld equivalent",
}
IGNORED_SERVICE_FIELDS = {
    "container_name": "Fereld names containers itself",
    "hostname": "Fereld assigns container hostnames",
    "domainname": "Fereld assigns container hostnames",
    "labels": "container labels are not carried over",
    "logging": "Fereld collects container logs itself",
    "restart": "fereld.yaml has no per-service restart policy",
    "stdin_open": "interactive TTY settings do not apply to hosted services",
    "tty": "interactive TTY settings do not apply to hosted services",
    "init": "not configurable in fereld.yaml",
    "stop_signal": "not configurable in fereld.yaml",
    "stop_grace_period": "not configurable in fereld.yaml",
    "pull_policy": "not configurable in fereld.yaml",
    "platform": "Fereld picks the worker platform; check the image supports it",
    "extra_hosts": "custom /etc/hosts entries are not supported",
    "dns": "custom DNS servers are not supported",
    "dns_search": "custom DNS search domains are not supported",
    "ulimits": "ulimits are not configurable in fereld.yaml",
    "sysctls": "sysctls are not configurable in fereld.yaml",
    "cap_add": "Linux capabilities are not configurable in fereld.yaml",
    "cap_drop": "Linux capabilities are not configurable in fereld.yaml",
    "security_opt": "security options are not configurable in fereld.yaml",
    "tmpfs": "tmpfs mounts are not supported (data was not persistent anyway)",
    "shm_size": "not configurable in fereld.yaml",
    "profiles": "profiles are not supported; every service is converted",
    "scale": "replicas are not supported in fereld.yaml",
    "mem_reservation": "resource reservations are not supported; only limits are recorded",
    "cpu_shares": "only cpu/memory limits are recorded",
    "cpuset": "only cpu/memory limits are recorded",
    "expose": "used only to pick the service port when no ports are published",
}
PRESERVED_FIELDS = ("working_dir", "user")
# Free-form values that are scanned for leaked secret values before writing.
REDACTED_KEYS = ("env", "command", "entrypoint", "healthcheck", "working_dir", "user")
HANDLED_SERVICE_FIELDS = {
    "image", "build", "command", "entrypoint", "environment", "env_file", "ports", "volumes",
    "depends_on", "healthcheck", "deploy", "networks", "network_mode", "secrets", "cpus", "mem_limit",
} | set(PRESERVED_FIELDS)


class ComposeImportError(Exception):
    """Raised for unreadable input (exit code 2)."""


# --------------------------------------------------------------------------- interpolation

def parse_env_file(path: str) -> Dict[str, str]:
    """Parses a dotenv-style file (KEY=VALUE, optional quotes, '#' comments, 'export ')."""
    values: Dict[str, str] = {}
    with open(path, "r", encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export "):].lstrip()
            if "=" not in line:
                values[line] = ""
                continue
            key, value = line.split("=", 1)
            key, value = key.strip(), value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            elif " #" in value:
                value = value.split(" #", 1)[0].rstrip()
            values[key] = value
    return values


class _Interpolator:
    def __init__(self, env: Mapping[str, str]):
        self.env = env
        self.missing: List[str] = []
        self.errors: List[str] = []
        self.secret_values: Dict[str, str] = {}  # value -> variable name, for secret-looking variables

    def _lookup(self, name: str) -> Optional[str]:
        value = self.env.get(name)
        if value is not None and SECRET_NAME_RE.search(name) and value:
            self.secret_values[value] = name
        return value

    def _expand_braced(self, body: str) -> str:
        match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)(?:(:?[-?+])(.*))?$", body, re.S)
        if not match:
            self.errors.append(f"invalid interpolation '${{{body}}}'")
            return ""
        name, op, arg = match.group(1), match.group(2), match.group(3) or ""
        value = self._lookup(name)
        unset = value is None
        empty = unset or value == ""
        if op is None:
            if unset:
                self.missing.append(name)
                return ""
            return value
        if op in (":-", "-"):
            if (op == ":-" and empty) or (op == "-" and unset):
                return self.interpolate(arg)
            return value
        if op in (":+", "+"):
            if (op == ":+" and not empty) or (op == "+" and not unset):
                return self.interpolate(arg)
            return ""
        # :? / ?
        if (op == ":?" and empty) or (op == "?" and unset):
            self.errors.append(f"required variable {name} is not set: {self.interpolate(arg) or 'no message'}")
            return ""
        return value

    def interpolate(self, text: str) -> str:
        out: List[str] = []
        i = 0
        while i < len(text):
            ch = text[i]
            if ch != "$":
                out.append(ch)
                i += 1
                continue
            nxt = text[i + 1] if i + 1 < len(text) else ""
            if nxt == "$":
                out.append("$")
                i += 2
            elif nxt == "{":
                depth, j = 1, i + 2
                while j < len(text) and depth:
                    if text[j] == "{":
                        depth += 1
                    elif text[j] == "}":
                        depth -= 1
                    j += 1
                if depth:
                    self.errors.append(f"unterminated interpolation in '{text}'")
                    out.append(text[i:])
                    break
                out.append(self._expand_braced(text[i + 2:j - 1]))
                i = j
            else:
                match = re.match(r"[A-Za-z_][A-Za-z0-9_]*", text[i + 1:])
                if match:
                    name = match.group(0)
                    value = self._lookup(name)
                    if value is None:
                        self.missing.append(name)
                    out.append(value or "")
                    i += 1 + len(name)
                else:
                    out.append("$")
                    i += 1
        return "".join(out)

    def walk(self, node: Any) -> Any:
        if isinstance(node, str):
            return self.interpolate(node)
        if isinstance(node, list):
            return [self.walk(item) for item in node]
        if isinstance(node, dict):
            return {key: self.walk(value) for key, value in node.items()}
        return node


# --------------------------------------------------------------------------- helpers

def looks_secret(name: str, value: Optional[str] = None) -> bool:
    if SECRET_NAME_RE.search(name):
        return True
    return bool(value and URL_CREDENTIALS_RE.search(value))


def _slug(text: str) -> str:
    slug = re.sub(r"[^a-z0-9-]+", "-", text.lower()).strip("-")
    return slug or "app"


def _image_repo(image: str) -> Tuple[str, str]:
    """Returns (repository without registry/library prefix, tag) for an image reference."""
    ref = image.split("@", 1)[0]
    tag = ""
    last = ref.rsplit("/", 1)[-1]
    if ":" in last:
        ref, tag = ref.rsplit(":", 1)
    parts = ref.split("/")
    if len(parts) > 1 and ("." in parts[0] or ":" in parts[0] or parts[0] == "localhost"):
        if parts[0] not in ("docker.io", "index.docker.io", "registry-1.docker.io"):
            return ref, tag  # third-party registry: never treated as an official image
        parts = parts[1:]
    if len(parts) == 2 and parts[0] == "library":
        parts = parts[1:]
    return "/".join(parts), tag


def _environment_items(raw: Any) -> List[Tuple[str, Optional[str]]]:
    items: List[Tuple[str, Optional[str]]] = []
    if raw is None:
        return items
    if isinstance(raw, dict):
        for key, value in raw.items():
            items.append((str(key), None if value is None else _scalar(value)))
    elif isinstance(raw, list):
        for entry in raw:
            entry = str(entry)
            if "=" in entry:
                key, value = entry.split("=", 1)
                items.append((key.strip(), value))
            else:
                items.append((entry.strip(), None))
    else:
        raise ValueError("environment must be a list or a mapping")
    return items


def _scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _parse_port(entry: Any) -> Tuple[Optional[int], Optional[str]]:
    """Returns (container port, note) for a short- or long-syntax port entry."""
    if isinstance(entry, dict):
        target, protocol = entry.get("target"), str(entry.get("protocol") or "tcp")
        published = entry.get("published")
        text = f"{published}:{target}" if published is not None else str(target)
    else:
        text = str(entry)
        protocol = "tcp"
        if "/" in text:
            text, protocol = text.rsplit("/", 1)
        target = text.rsplit(":", 1)[-1]
    note = None
    if protocol.lower() != "tcp":
        note = f"{protocol} port {text} is not supported (Fereld routes TCP only)"
        return None, note
    target_text = str(target)
    if "-" in target_text:
        target_text = target_text.split("-", 1)[0]
        note = f"port range {text} reduced to its first port {target_text}"
    try:
        port = int(target_text)
    except (TypeError, ValueError):
        return None, f"could not parse port '{text}'"
    if not 1 <= port <= 65535:
        return None, f"port {port} is out of range"
    return port, note


def _parse_volume(entry: Any) -> Dict[str, Any]:
    """Normalizes a short/long volume entry into {type, source, target, read_only}."""
    if isinstance(entry, dict):
        vtype = str(entry.get("type") or ("bind" if str(entry.get("source", "")).startswith((".", "/", "~")) else "volume"))
        return {"type": vtype, "source": entry.get("source"), "target": entry.get("target"),
                "read_only": bool(entry.get("read_only"))}
    parts = str(entry).split(":")
    if len(parts) == 1:
        return {"type": "anonymous", "source": None, "target": parts[0], "read_only": False}
    source, target = parts[0], parts[1]
    mode = parts[2] if len(parts) > 2 else ""
    vtype = "bind" if source.startswith((".", "/", "~")) else "volume"
    return {"type": vtype, "source": source, "target": target, "read_only": "ro" in mode.split(",")}


def _memory(value: Any) -> Optional[str]:
    """Compose byte value (``128M``, ``512mb``, ``1GB``, ``268435456``) -> manifest size (``128m``); None if invalid."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value) if value > 0 else None
    match = re.match(r"^(\d+(?:\.\d+)?)\s*([bkmg]?)b?$", str(value).strip().lower())
    if not match:
        return None
    return match.group(1) + match.group(2)


def _cpus(value: Any) -> Optional[float]:
    try:
        cpus = float(value)
    except (TypeError, ValueError):
        return None
    return int(cpus) if cpus.is_integer() else cpus


# --------------------------------------------------------------------------- conversion

class ConversionResult:
    def __init__(self) -> None:
        self.manifest: Dict[str, Any] = {}
        self.services: Dict[str, Dict[str, Any]] = {}  # name -> {"became": str, "notes": [...]}
        self.unsupported: List[str] = []  # "service.field: reason" (ignored, not in output)
        self.kept_not_applied: List[str] = []  # "service: keys" preserved but not applied by deploy
        self.actions_required: List[str] = []
        self.fatal: List[str] = []
        self.secret_commands: List[str] = []
        self.secret_values: List[str] = []  # never printed; used by callers/tests to check redaction

    @property
    def ok(self) -> bool:
        return not self.fatal

    def note(self, service: str, text: str) -> None:
        self.services.setdefault(service, {"became": "", "notes": []})["notes"].append(text)


def convert_compose(
    compose_text: str,
    *,
    base_dir: str = ".",
    env: Optional[Mapping[str, str]] = None,
    name: Optional[str] = None,
    managed_databases: bool = True,
) -> ConversionResult:
    """Converts Compose YAML text into a fereld.yaml manifest dict plus a migration report."""
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover - exercised only without PyYAML
        raise ComposeImportError("PyYAML is required: pip install 'fereld[compose]'") from exc

    result = ConversionResult()
    try:
        raw = yaml.safe_load(compose_text)
    except yaml.YAMLError as exc:
        raise ComposeImportError(f"invalid YAML: {exc}") from exc
    if not isinstance(raw, dict) or not isinstance(raw.get("services"), dict) or not raw["services"]:
        raise ComposeImportError("compose file must contain a non-empty 'services' mapping")

    interp = _Interpolator(dict(env or {}))
    data = interp.walk(raw)
    for err in interp.errors:
        result.fatal.append(f"interpolation: {err}")
    for var in sorted(set(interp.missing)):
        result.unsupported.append(f"${{{var}}}: variable is not set; substituted an empty string (same as docker compose)")

    for key, reason in FATAL_TOP_LEVEL.items():
        if key in data:
            result.fatal.append(f"top-level '{key}': {reason}")
    for key in data:
        if key not in ("services", "volumes", "networks", "secrets", "name", "version", "include", "configs") and not str(key).startswith("x-"):
            result.unsupported.append(f"top-level '{key}': not recognised; ignored")
    if "version" in data:
        result.unsupported.append("top-level 'version': obsolete in Compose; ignored")
    top_networks = data.get("networks") or {}
    if top_networks:
        result.unsupported.append(
            f"top-level networks ({', '.join(sorted(map(str, top_networks)))}): not needed; fereld.yaml has no networks, "
            "services are not isolated from each other by network")
    top_volumes = data.get("volumes") or {}
    for vname, vdef in (top_volumes.items() if isinstance(top_volumes, dict) else []):
        if isinstance(vdef, dict) and (vdef.get("external") or vdef.get("driver") or vdef.get("driver_opts")):
            result.unsupported.append(f"volume '{vname}': external/driver options are not supported; it is recorded by name only")
    top_secrets = data.get("secrets") or {}

    stack_name = _slug(str(name or data.get("name") or os.path.basename(os.path.abspath(base_dir)) or "app"))
    services_out: Dict[str, Dict[str, Any]] = {}
    secret_values: Dict[str, str] = {}  # value -> "SECRET_NAME/KEY" location
    db_hosts: Dict[str, str] = {}  # compose service name -> template for managed DBs
    raw_envs: Dict[str, Dict[str, Optional[str]]] = {}  # app service -> merged Compose environment

    for sname, svc in data["services"].items():
        sname = str(sname)
        if svc is None:
            svc = {}
        if not isinstance(svc, dict):
            result.fatal.append(f"{sname}: service definition must be a mapping")
            continue
        out: Dict[str, Any] = {}
        result.services[sname] = {"became": "", "notes": []}

        for field, reason in FATAL_SERVICE_FIELDS.items():
            if field in svc and svc[field] not in (None, False, [], {}):
                result.fatal.append(f"{sname}.{field}: {reason}")
        network_mode = svc.get("network_mode")
        if network_mode and network_mode not in ("bridge", "default"):
            result.fatal.append(f"{sname}.network_mode: '{network_mode}' networking is not supported")
        for field in svc:
            if field in IGNORED_SERVICE_FIELDS:
                if field != "expose":
                    result.unsupported.append(f"{sname}.{field}: {IGNORED_SERVICE_FIELDS[field]}")
            elif field not in HANDLED_SERVICE_FIELDS and field not in FATAL_SERVICE_FIELDS and field not in ("network_mode",):
                if str(field).startswith("x-"):
                    continue
                result.unsupported.append(f"{sname}.{field}: not supported by the importer; ignored")

        # ---- environment (env_file first, environment overrides) ----
        env_items: List[Tuple[str, Optional[str]]] = []
        env_files = svc.get("env_file")
        if env_files:
            for ef in env_files if isinstance(env_files, list) else [env_files]:
                required = True
                if isinstance(ef, dict):
                    required = ef.get("required", True) is not False
                    ef = ef.get("path")
                path = os.path.join(base_dir, str(ef))
                if not os.path.isfile(path):
                    if required:
                        result.fatal.append(f"{sname}.env_file: '{ef}' not found")
                    else:
                        result.note(sname, f"optional env_file '{ef}' not found; skipped")
                    continue
                env_items.extend(parse_env_file(path).items())
                result.note(sname, f"env_file '{ef}' inlined into env/secrets")
        try:
            env_items.extend(_environment_items(svc.get("environment")))
        except ValueError as exc:
            result.fatal.append(f"{sname}.environment: {exc}")
        merged: Dict[str, Optional[str]] = {}
        for key, value in env_items:
            merged[key] = value

        image = svc.get("image")
        db = None
        if image and managed_databases:
            repo, tag = _image_repo(str(image))
            db = DATABASES.get(repo)
            if db:
                blockers = _db_blockers(svc, db, merged)
                if blockers:
                    result.note(sname, f"kept as a plain container, not the managed '{db['template']}' template, because it "
                                       f"has {'; '.join(blockers)}")
                    db = None
        if db:
            repo, tag = _image_repo(str(image))
            _convert_database(result, sname, svc, db, str(image), tag, merged, out)
            db_hosts[sname] = db["template"]
        else:
            raw_envs[sname] = merged
            _convert_app(result, sname, svc, merged, out, stack_name, top_secrets, base_dir, secret_values, interp)

        deps = svc.get("depends_on")
        if deps:
            dep_names: List[str] = []
            if isinstance(deps, dict):
                for dep, opts in deps.items():
                    dep_names.append(str(dep))
                    opts = opts or {}
                    cond = opts.get("condition", "service_started")
                    if cond != "service_started":
                        result.note(sname, f"depends_on {dep} (condition: {cond}) became start ordering only; "
                                           "Fereld does not wait for health or completion")
                    if opts.get("required") is False:
                        result.note(sname, f"depends_on {dep} required: false became a hard dependency")
                    if opts.get("restart"):
                        result.unsupported.append(f"{sname}.depends_on.{dep}.restart: restart propagation is not supported")
            else:
                dep_names = [str(d) for d in deps]
            out["depends_on"] = dep_names

        networks = svc.get("networks")
        if networks:
            names = list(networks) if isinstance(networks, (list, dict)) else [networks]
            result.unsupported.append(f"{sname}.networks ({', '.join(map(str, names))}): not needed; fereld.yaml has no networks")
            if isinstance(networks, dict) and any(isinstance(v, dict) and v.get("aliases") for v in networks.values()):
                result.unsupported.append(f"{sname}.networks aliases: network aliases are not supported; use the service name")

        services_out[sname] = out

    for sname, out in services_out.items():
        for dep in out.get("depends_on") or []:
            if dep not in services_out:
                result.fatal.append(f"{sname}.depends_on: unknown service '{dep}'")

    # Connection URLs that point at a managed database become `${services.<db>.uri}`: deploy fills in the managed
    # service's real URI (Fereld credentials, host = service alias on the stack network). Other references are noted.
    for sname, out in services_out.items():
        if sname not in raw_envs:
            continue
        rewritten: Dict[str, str] = {}
        for key, value in raw_envs[sname].items():
            match = URL_HOST_RE.match(str(value or "").strip())
            if match and match.group(1) in db_hosts and match.group(1) != sname:
                rewritten[key] = match.group(1)
        if rewritten:
            env_out = out.get("env") or {}
            out["env"] = {k: (f"${{services.{rewritten[k]}.uri}}" if k in rewritten else env_out[k])
                          for k in raw_envs[sname] if k in rewritten or k in env_out}
            for key, host in rewritten.items():
                result.note(sname, f"env {key} (a URL to '{host}') became ${{services.{host}.uri}}: deploy sets it to the managed "
                                   f"{db_hosts[host]} connection URI (Fereld's user, password and database, host '{host}' on the "
                                   "stack network). Check that your app accepts that URI form")
            _drop_secret_keys(result, out, set(rewritten))
        for key, value in (out.get("env") or {}).items():
            if key in rewritten:
                continue
            for host, template in db_hosts.items():
                if host != sname and re.search(rf"(^|[/@:]){re.escape(host)}([:/]|$)", str(value)):
                    result.note(sname, f"env {key} points at '{host}'. The host name resolves on the stack network, but the "
                                       f"managed {template} uses Fereld-generated credentials: use ${{services.{host}.uri}} or "
                                       f"`fereld service uri {stack_name} {host}`")
        for secret in out.get("secrets") or []:
            for key in secret.get("keys", []):
                if db_hosts and re.search(r"URL|URI|DSN", key):
                    result.note(sname, f"secret {secret['name']}/{key} may point at a Compose database host; set it to the "
                                       f"output of `fereld service uri {stack_name} <service>` after the database is deployed")

    # Final redaction pass: no secret value may appear anywhere in the output.
    all_secret_values = dict(secret_values)
    for value, var in interp.secret_values.items():
        all_secret_values.setdefault(value, var)
    for sname, out in services_out.items():
        for key in REDACTED_KEYS:
            if key in out:
                out[key] = _redact(out[key], all_secret_values, result, sname)
        if isinstance(out.get("build"), dict) and "args" in out["build"]:
            out["build"]["args"] = _redact(out["build"]["args"], all_secret_values, result, sname)
    result.secret_values = [v for v in all_secret_values if v]

    result.manifest = {"version": "1", "name": stack_name, "services": services_out}
    for sname, out in services_out.items():
        kept = [k for k in out if k not in APPLIED_KEYS and k != "build"]
        if kept:
            result.kept_not_applied.append(f"{sname}: {', '.join(kept)}")
    return result


def _drop_secret_keys(result: ConversionResult, out: Dict[str, Any], keys: set) -> None:
    """Removes env-derived secret keys that no longer need a Fereld secret, and fixes the printed command."""
    kept: List[Dict[str, Any]] = []
    for secret in out.get("secrets") or []:
        old = list(secret["keys"])
        secret["keys"] = [k for k in old if k not in keys]
        prefix = f"fereld secret set {secret['name']} "
        for i, cmd in enumerate(result.secret_commands):
            if cmd == prefix + " ".join(f"{k}=<value>" for k in old):
                result.secret_commands[i] = prefix + " ".join(f"{k}=<value>" for k in secret["keys"]) if secret["keys"] else ""
        if secret["keys"]:
            kept.append(secret)
    result.secret_commands = [c for c in result.secret_commands if c]
    if kept:
        out["secrets"] = kept
    else:
        out.pop("secrets", None)


def _db_blockers(svc: Dict[str, Any], db: Dict[str, Any], env: Dict[str, Optional[str]]) -> List[str]:
    blockers: List[str] = []
    if svc.get("command") or svc.get("entrypoint"):
        blockers.append("a custom command/entrypoint")
    if svc.get("build"):
        blockers.append("a build section")
    extra_env = sorted(k for k in env if k not in db["env"] and k not in ("TZ", "PGTZ"))
    if extra_env:
        blockers.append(f"settings the template cannot apply ({', '.join(extra_env)})")
    for vol in svc.get("volumes") or []:
        parsed = _parse_volume(vol)
        if parsed["type"] != "volume" or parsed["target"] not in db["data_dirs"]:
            blockers.append(f"a mount the template cannot apply ({parsed['source'] or ''}:{parsed['target']})")
    if svc.get("secrets"):
        blockers.append("file-based secrets")
    return blockers


def _convert_database(result: ConversionResult, sname: str, svc: Dict[str, Any], db: Dict[str, Any], image: str,
                      tag: str, env: Dict[str, Optional[str]], out: Dict[str, Any]) -> None:
    out["template"] = db["template"]
    result.services[sname]["became"] = f"managed {db['template']} template (was image {image})"
    managed_tag = db["managed_image"].rsplit(":", 1)[-1]
    if tag and tag != managed_tag and not managed_tag.startswith(tag) and tag != "latest":
        result.note(sname, f"image tag '{tag}' differs from the managed image {db['managed_image']}; "
                           "a different major version cannot read the old data files, so dump and restore")
    if env:
        result.note(sname, f"{', '.join(sorted(env))} replaced by managed credentials ({db['credentials']}); "
                           "read the connection URI from Fereld")
    # Managed templates own their data volume, so the Compose volume is not written to fereld.yaml
    # (deploy rejects volumes on template services); it is reported for a dump/restore instead.
    for vol in svc.get("volumes") or []:
        parsed = _parse_volume(vol)
        result.note(sname, f"data volume '{parsed['source']}' is not reused; the managed service starts on its own NEW "
                           f"empty volume at {parsed['target']}. Existing data is not copied: dump and restore it")
        result.actions_required.append(f"{sname}: migrate data from Compose volume '{parsed['source']}' (dump/restore)")
    if svc.get("ports"):
        result.note(sname, "published ports replaced by the template port (published on 127.0.0.1 of the control-plane host)")
    if svc.get("healthcheck"):
        result.note(sname, "healthcheck replaced by the managed template's own readiness check")
    if svc.get("deploy") or svc.get("cpus") or svc.get("mem_limit"):
        result.unsupported.append(f"{sname}.deploy/resources: managed templates do not take resource limits")


def _convert_app(result: ConversionResult, sname: str, svc: Dict[str, Any], env: Dict[str, Optional[str]],
                 out: Dict[str, Any], stack_name: str, top_secrets: Dict[str, Any], base_dir: str,
                 secret_values: Dict[str, str], interp: _Interpolator) -> None:
    image = svc.get("image")
    build = svc.get("build")
    if image:
        out["image"] = str(image)
    if build:
        if isinstance(build, str):
            out["build"] = {"context": build}
        elif isinstance(build, dict):
            b: Dict[str, Any] = {"context": str(build.get("context") or ".")}
            if build.get("dockerfile"):
                b["dockerfile"] = str(build["dockerfile"])
            args = build.get("args")
            if args:
                kept_args: Dict[str, str] = {}
                for key, value in _environment_items(args):
                    if looks_secret(key, value):
                        result.unsupported.append(f"{sname}.build.args.{key}: looks like a secret; value NOT written "
                                                  "(pass it with Docker build secrets instead)")
                        if value:
                            secret_values[value] = f"build arg {key}"
                    elif value is not None:
                        kept_args[key] = value
                if kept_args:
                    b["args"] = kept_args
            for key in build:
                if key not in ("context", "dockerfile", "args"):
                    result.unsupported.append(f"{sname}.build.{key}: not supported; ignored")
            out["build"] = b
        if not image:
            result.actions_required.append(
                f"{sname}: build-only service. `fereld plan` accepts it, but live deploy requires an 'image': "
                "build and push the image, then add `image:` to this service")
    if not image and not build:
        result.fatal.append(f"{sname}: service has neither image nor build")
    kind = "app (image + build)" if image and build else ("app built from source" if build else f"app container (image {image})")
    if image or build:
        result.services[sname]["became"] = kind

    for field in ("command", "entrypoint"):
        if svc.get(field) is not None:
            out[field] = svc[field] if isinstance(svc[field], list) else str(svc[field])

    # ---- ports ----
    ports = svc.get("ports") or []
    chosen: Optional[int] = None
    for entry in ports:
        port, note = _parse_port(entry)
        if note:
            result.unsupported.append(f"{sname}.ports: {note}")
        if port is None:
            continue
        if chosen is None:
            chosen = port
            published = entry.get("published") if isinstance(entry, dict) else (":" in str(entry))
            if published:
                result.note(sname, f"port mapping {entry} became port {port}; the host-side port is chosen by Fereld")
        else:
            result.unsupported.append(f"{sname}.ports: extra port {entry} dropped; fereld.yaml takes one port per service")
    if chosen is None and svc.get("expose"):
        port, _ = _parse_port((svc["expose"] or [None])[0])
        chosen = port
        if port:
            result.note(sname, f"no published port; using exposed port {port}")
    if chosen is not None:
        out["port"] = chosen
    elif not ports:
        result.note(sname, "no port published; Fereld assumes 8080")

    # ---- environment / secrets ----
    plain: Dict[str, str] = {}
    secret_keys: List[str] = []
    for key, value in env.items():
        if value is None:
            if looks_secret(key):
                secret_keys.append(key)
            else:
                result.unsupported.append(f"{sname}.environment.{key}: no value (passed through from the shell in "
                                          "Compose); not written, set it explicitly")
            continue
        if looks_secret(key, value):
            secret_keys.append(key)
            if value:
                secret_values[value] = key
        else:
            plain[key] = value
    if plain:
        out["env"] = plain
    secret_refs: List[Dict[str, Any]] = []
    if secret_keys:
        secret_name = f"{stack_name}-{_slug(sname)}"
        secret_refs.append({"name": secret_name, "keys": secret_keys})
        result.secret_commands.append(f"fereld secret set {secret_name} " + " ".join(f"{k}=<value>" for k in secret_keys))
        result.note(sname, f"{len(secret_keys)} secret-looking variable(s) moved to Fereld secret '{secret_name}': "
                           + ", ".join(secret_keys))

    for entry in svc.get("secrets") or []:
        src = entry.get("source") if isinstance(entry, dict) else str(entry)
        target = entry.get("target") if isinstance(entry, dict) else None
        definition = top_secrets.get(src) if isinstance(top_secrets, dict) else None
        if definition is None:
            result.fatal.append(f"{sname}.secrets: '{src}' is not defined in top-level secrets")
            continue
        key = re.sub(r"[^A-Z0-9_]", "_", str(target or src).upper())
        secret_refs.append({"name": _slug(str(src)), "keys": [key]})
        if isinstance(definition, dict) and definition.get("file"):
            path = os.path.join(base_dir, str(definition["file"]))
            if os.path.isfile(path):
                with open(path, "r", encoding="utf-8") as fh:
                    content = fh.read().strip()
                if content:
                    secret_values[content] = key
            how = f"{key}=\"$(cat {definition['file']})\""
        elif isinstance(definition, dict) and definition.get("environment"):
            how = f"{key}=\"${definition['environment']}\""
        else:
            how = f"{key}=<value>"
        result.secret_commands.append(f"fereld secret set {_slug(str(src))} {how}")
        result.note(sname, f"file secret '{src}' became Fereld secret '{_slug(str(src))}' key {key}; Fereld secrets are "
                           f"environment variables, so read ${key} instead of /run/secrets/{target or src}")
    if secret_refs:
        out["secrets"] = secret_refs

    # ---- volumes ----
    volumes: List[Dict[str, Any]] = []
    for vol in svc.get("volumes") or []:
        parsed = _parse_volume(vol)
        if parsed["type"] == "volume":
            item = {"volume": parsed["source"], "target": parsed["target"]}
        elif parsed["type"] == "bind":
            # Deploy rejects bind mounts (host paths are not portable across workers), so it is
            # not written; it is listed as an action instead of being dropped silently.
            result.actions_required.append(
                f"{sname}: bind mount {parsed['source']} -> {parsed['target']} was not converted; Fereld deploy "
                "rejects host bind mounts. Bake the files into the image or use a named volume."
            )
            continue
        elif parsed["type"] == "anonymous":
            result.unsupported.append(f"{sname}.volumes: anonymous volume {parsed['target']} is not persistent; ignored")
            continue
        else:
            result.unsupported.append(f"{sname}.volumes: {parsed['type']} mount {parsed['target']} is not supported; ignored")
            continue
        if parsed["read_only"]:
            item["read_only"] = True
        volumes.append(item)
    if volumes:
        out["volumes"] = volumes

    # ---- healthcheck ----
    hc = svc.get("healthcheck")
    if hc:
        if hc.get("disable"):
            result.note(sname, "healthcheck disabled in Compose; nothing to carry over")
        else:
            out["healthcheck"] = {k: hc[k] for k in ("test", "interval", "timeout", "retries", "start_period") if k in hc}

    # ---- resources ----
    limits = (((svc.get("deploy") or {}).get("resources") or {}).get("limits") or {})
    cpus = limits.get("cpus", svc.get("cpus"))
    memory = limits.get("memory", svc.get("mem_limit"))
    if cpus is not None and _cpus(cpus) is not None:
        out["cpu"] = _cpus(cpus)
    if memory is not None:
        if _memory(memory) is not None:
            out["memory"] = _memory(memory)
        else:
            result.unsupported.append(f"{sname}.memory: '{memory}' is not a byte value such as '512m'; not written")
    deploy = svc.get("deploy") or {}
    for key in deploy:
        if key != "resources":
            result.unsupported.append(f"{sname}.deploy.{key}: not supported in fereld.yaml")
    resources = deploy.get("resources") or {}
    if resources.get("reservations"):
        reservations = resources["reservations"]
        if reservations.get("devices"):
            result.unsupported.append(f"{sname}.deploy.resources.reservations.devices: GPU/device reservations are not "
                                      "expressible in fereld.yaml services")
        if set(reservations) - {"devices"}:
            result.unsupported.append(f"{sname}.deploy.resources.reservations: only limits are recorded")
    for key in limits:
        if key not in ("cpus", "memory"):
            result.unsupported.append(f"{sname}.deploy.resources.limits.{key}: not supported")

    for field in PRESERVED_FIELDS:
        if svc.get(field) is not None:
            out[field] = str(svc[field])


def _redact(node: Any, secret_values: Dict[str, str], result: ConversionResult, sname: str) -> Any:
    if isinstance(node, str):
        redacted = node
        for value, var in sorted(secret_values.items(), key=lambda kv: -len(kv[0])):
            if len(value) >= 3 and value in redacted:
                redacted = redacted.replace(value, f"${{{var}}}")
        if redacted != node:
            result.note(sname, f"a secret value inside '{redacted}' was replaced by a ${{VAR}} placeholder; "
                               "Fereld does not interpolate it, set it at runtime")
        return redacted
    if isinstance(node, list):
        return [_redact(item, secret_values, result, sname) for item in node]
    if isinstance(node, dict):
        return {key: _redact(value, secret_values, result, sname) for key, value in node.items()}
    return node


# --------------------------------------------------------------------------- output

def render_manifest(result: ConversionResult, source: str) -> str:
    import yaml

    header = (
        f"# Generated by `fereld import compose` from {os.path.basename(source)}.\n"
        "# Review it before `fereld deploy`: see the migration preview and docs/migrating-from-docker-compose.md.\n"
    )
    return header + yaml.safe_dump(result.manifest, sort_keys=False, default_flow_style=False)


def render_preview(result: ConversionResult) -> str:
    lines = ["Migration preview", "=================", ""]
    for sname, info in result.services.items():
        lines.append(f"  {sname} -> {info['became'] or 'not converted'}")
        for note in info["notes"]:
            if note:
                lines.append(f"      - {note}")
    lines.append("")
    if result.fatal:
        lines.append("FATAL (nothing written):")
        lines.extend(f"  ! {item}" for item in result.fatal)
        lines.append("")
    if result.unsupported:
        lines.append("Unsupported / ignored fields:")
        lines.extend(f"  - {item}" for item in result.unsupported)
        lines.append("")
    if result.kept_not_applied:
        lines.append("Kept in fereld.yaml but NOT applied by deploy:")
        lines.extend(f"  - {item}" for item in result.kept_not_applied)
        lines.append("")
    if result.actions_required:
        lines.append("Action required:")
        lines.extend(f"  * {item}" for item in result.actions_required)
        lines.append("")
    if result.secret_commands:
        lines.append("Create these secrets (values were NOT written to fereld.yaml; fill them in yourself):")
        lines.extend(f"  {cmd}" for cmd in result.secret_commands)
        lines.append("")
    return "\n".join(lines)


def add_import_parser(subparsers) -> None:
    parser = subparsers.add_parser("import", help="Import another stack format into fereld.yaml")
    sub = parser.add_subparsers(dest="import_format")
    compose = sub.add_parser("compose", help="Convert a docker-compose.yml into fereld.yaml")
    compose.add_argument("compose_file", help="Path to docker-compose.yml / compose.yaml")
    compose.add_argument("-o", "--output", default="fereld.yaml", help="Output path (default: fereld.yaml)")
    compose.add_argument("--env-file", default=None, help="Variables for ${VAR} interpolation (default: .env next to the compose file)")
    compose.add_argument("--name", default=None, help="Manifest name (default: compose 'name' or the directory name)")
    compose.add_argument("--dry-run", action="store_true", help="Print the preview and manifest; write nothing")
    compose.add_argument("--force", action="store_true", help="Overwrite an existing output file")
    compose.add_argument("--no-managed-databases", action="store_true",
                         help="Keep postgres/mysql/mariadb/redis/mongo as plain containers instead of managed templates")


def run_import(args, environ: Optional[Mapping[str, str]] = None, out=None) -> int:
    out = out or sys.stdout
    if getattr(args, "import_format", None) != "compose":
        print("usage: fereld import compose <docker-compose.yml> [-o fereld.yaml] [--env-file .env] [--dry-run]", file=out)
        return EXIT_USAGE
    compose_path = args.compose_file
    base_dir = os.path.dirname(os.path.abspath(compose_path))
    try:
        with open(compose_path, "r", encoding="utf-8") as fh:
            text = fh.read()
        variables: Dict[str, str] = {}
        env_file = args.env_file
        if env_file is None and os.path.isfile(os.path.join(base_dir, ".env")):
            env_file = os.path.join(base_dir, ".env")
        if env_file:
            if not os.path.isfile(env_file):
                raise ComposeImportError(f"env file '{env_file}' not found")
            variables.update(parse_env_file(env_file))
        variables.update(os.environ if environ is None else environ)  # shell wins, as in docker compose
        result = convert_compose(text, base_dir=base_dir, env=variables, name=args.name,
                                 managed_databases=not args.no_managed_databases)
    except (OSError, ComposeImportError) as exc:
        print(f"error: {exc}", file=out)
        return EXIT_USAGE

    print(render_preview(result), file=out)
    if not result.ok:
        print(f"Import failed: {len(result.fatal)} fatal unsupported construct(s); no file written.", file=out)
        return EXIT_FATAL
    manifest_text = render_manifest(result, compose_path)
    if args.dry_run:
        print("--- fereld.yaml (dry run, not written) ---", file=out)
        print(manifest_text, file=out)
        return EXIT_OK
    if os.path.exists(args.output) and not args.force:
        print(f"error: {args.output} already exists (use --force to overwrite)", file=out)
        return EXIT_USAGE
    with open(args.output, "w", encoding="utf-8") as fh:
        fh.write(manifest_text)
    print(f"Wrote {args.output}. Next: fereld plan {args.output}", file=out)
    return EXIT_OK
