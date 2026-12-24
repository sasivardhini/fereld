"""Compares a running stack with its manifest and reports drift."""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from . import manifest_runtime
from .manifest_runtime import (
    _expected_argv,
    _load_deployment_row,
    _query_one,
    _resolve_service_uris,
    resolve_secret_env,
    stack_network_name,
    stack_volume_name,
)
from .manifest_schema import (
    DATA_BEARING_CATEGORIES,
    duration_ns,
    memory_bytes,
    plan_manifest,
)

log = logging.getLogger("fereld.manifest")



TORN_DOWN = "TORN_DOWN"


def _manifest_spec_hash(plan: Dict[str, Any], policies: Dict[str, Any]) -> str:
    import hashlib
    import json

    return hashlib.sha256(json.dumps({"actions": plan["actions"], "policies": policies}, sort_keys=True).encode("utf-8")).hexdigest()


def _image_matches_digest(image_id: Optional[str], digest: Optional[str]) -> bool:
    """`digest` is either a local image ID or a registry repo digest (`sha256:...` without the repo part)."""
    import json

    if not image_id or not digest:
        return False
    if image_id == digest or image_id.endswith(digest):
        return True
    proc = manifest_runtime._docker_cmd(["image", "inspect", "--format", "{{json .RepoDigests}}", image_id])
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
    reachable, ctr = manifest_runtime._docker_inspect("container", expected_name)
    if not reachable:
        comp["state"] = "unknown"
        comp["notes"].append("Docker runtime unavailable; container state could not be verified")
        return
    if ctr is None:
        others = manifest_runtime._find_app_containers(app_id)
        if others:
            reachable, ctr = manifest_runtime._docker_inspect("container", others[0])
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
    reachable, ctr = manifest_runtime._docker_inspect("container", f"fereld-svc-{sid}")
    if not reachable:
        comp["state"] = "unknown"
        comp["notes"].append("Docker runtime unavailable; container state could not be verified")
        return
    if comp["data_bearing"]:
        volume = f"fereld-svc-{sid}-data"
        comp["volume"] = volume
        vol_reachable, vol = manifest_runtime._docker_inspect("volume", volume)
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
