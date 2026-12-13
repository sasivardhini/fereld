"""Universal `openmodal.yaml` application manifest parser and dependency planner."""
from __future__ import annotations

from typing import Any, Dict, List

import yaml


def parse_manifest(raw_yaml: str) -> Dict[str, Any]:
    try:
        data = yaml.safe_load(raw_yaml)
    except yaml.YAMLError as exc:
        raise ValueError("Invalid YAML manifest") from exc
    if not isinstance(data, dict):
        raise ValueError("openmodal.yaml must parse to a mapping")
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
        port = service.get("port", 8080)
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("Service port must be an integer from 1 to 65535")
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
        for dep in svc.get("depends_on") or []:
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
            actions.append({"service": sname, "kind": "inference", "engine": svc["engine"], "model": svc.get("model")})
        elif svc.get("runtime"):
            actions.append({"service": sname, "kind": "worker", "runtime": svc["runtime"], "cpu": svc.get("cpu", 1)})
        else:
            actions.append({"service": sname, "kind": "app", "port": int(svc.get("port") or 8080), "build": svc.get("build")})

    return {
        "name": manifest["name"],
        "version": manifest["version"],
        "policies": manifest["policies"],
        "order": order,
        "actions": actions,
    }
