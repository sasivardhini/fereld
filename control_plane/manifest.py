"""Universal `fereld.yaml` application manifest parser and dependency planner."""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

import yaml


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
            actions.append({
                "service": sname,
                "kind": "app",
                "port": int(svc.get("port") or 8080),
                "build": svc.get("build"),
                "image": svc.get("image"),
            })

    return {
        "name": manifest["name"],
        "version": manifest["version"],
        "policies": manifest["policies"],
        "order": order,
        "actions": actions,
    }


def reconcile_manifest(org_id: str, manifest: Dict[str, Any]) -> Dict[str, Any]:
    """Reconciles runnable manifest services (`managed_service` and Docker-backed `app`), failing closed otherwise."""
    import os
    from .database import Database
    from .hosting import HostingPlatform

    plan = plan_manifest(manifest)
    for action in plan["actions"]:
        if action["kind"] in ("inference", "worker"):
            raise NotImplementedError(f"Live manifest reconciliation is unavailable for {action['kind']} service '{action['service']}'")
        if os.getenv("FERELD_HOSTING_RUNTIME", "").strip().lower() != "docker":
            raise NotImplementedError("FERELD_HOSTING_RUNTIME=docker is required for live manifest deployment")
        if action["kind"] == "app":
            if not action.get("image"):
                raise NotImplementedError(f"App service '{action['service']}' requires an explicit 'image' for live manifest reconciliation")

    # Deployment records are control-plane state, not tenant-writable Dict data.
    # Do not import legacy public Dict entries: their provenance cannot be trusted.
    proj_key = json.dumps([org_id, manifest["name"]], separators=(",", ":"))
    existing = Database.get_provider_resource("manifest", proj_key, org_id) or {}
    prior_names = set(existing.get("services") or {})
    desired_names = set(manifest["services"])
    if prior_names - desired_names:
        raise NotImplementedError("Removing manifest services is not supported yet")
    for action in plan["actions"]:
        prev = (existing.get("services") or {}).get(action["service"])
        if not prev:
            continue
        if prev.get("kind") != action["kind"]:
            raise NotImplementedError("Changing an existing manifest service kind is not supported")
        if action["kind"] == "managed_service" and prev.get("template") != action["template"]:
            raise NotImplementedError("Changing an existing managed service template is not supported")
        if action["kind"] == "app" and prev.get("port") != action["port"]:
            raise NotImplementedError("Changing an existing manifest app port is not supported")
    if existing.get("project_id"):
        project_id = existing["project_id"]
        env_id = existing["env_id"]
    else:
        proj = HostingPlatform.create_project(org_id, manifest["name"], description="Managed by fereld manifest")
        project_id = proj["project_id"]
        env_id = proj["default_env_id"]

    prior_services = dict(existing.get("services") or {})
    new_services: Dict[str, Any] = {}
    for action in plan["actions"]:
        sname = action["service"]
        if action["kind"] == "managed_service":
            prev = prior_services.get(sname)
            if prev and prev.get("service_id"):
                new_services[sname] = prev
            else:
                res = HostingPlatform.provision_managed_service(org_id, project_id, env_id, action["template"], sname)
                if res["status"] != "RUNNING":
                    raise RuntimeError(f"Manifest service '{sname}' failed to provision")
                new_services[sname] = {"kind": "managed_service", "service_id": res["service_id"], "status": res["status"], "template": action["template"]}
        elif action["kind"] == "app":
            prev = prior_services.get(sname)
            if prev and prev.get("app_id"):
                if prev.get("image") == str(action["image"]) and prev.get("status") == "ACTIVE" and prev.get("port") == action["port"]:
                    new_services[sname] = prev
                    continue
                app_id = prev["app_id"]
            else:
                app = HostingPlatform.create_app(org_id, project_id, env_id, sname, port=int(action["port"]))
                app_id = app["app_id"]
            dep = HostingPlatform.deploy_app(app_id, org_id, f"manifest-{manifest['name']}", str(action["image"]))
            if dep["status"] != "ACTIVE":
                raise RuntimeError(f"Manifest application '{sname}' failed to deploy")
            new_services[sname] = {
                "kind": "app",
                "port": action["port"],
                "app_id": app_id,
                "deployment_id": dep["deployment_id"],
                "image": str(action["image"]),
                "status": dep["status"],
            }

    history = list(existing.get("history") or [])
    if existing.get("services") and new_services != prior_services:
        history.append({"services": prior_services, "order": existing.get("order") or []})
    state = {
        "name": manifest["name"],
        "project_id": project_id,
        "env_id": env_id,
        "policies": manifest["policies"],
        "services": new_services,
        "order": plan["order"],
        "history": history[-10:],
    }
    Database.save_provider_resource("manifest", proj_key, org_id, state)
    return {"dry_run": False, **state}


def rollback_manifest(org_id: str, name: str) -> Optional[Dict[str, Any]]:
    """Rolls back manifest `app` services to the previous recorded manifest revision."""
    from .database import Database
    from .hosting import HostingPlatform

    proj_key = json.dumps([org_id, name], separators=(",", ":"))
    existing = Database.get_provider_resource("manifest", proj_key, org_id)
    if not existing:
        return None
    history = list(existing.get("history") or [])
    if not history:
        raise ValueError("No previous manifest revision available for rollback")
    target = history.pop()
    current_services = existing.get("services") or {}
    if set(target.get("services") or {}) != set(current_services):
        raise ValueError("Rollback across changes in stack membership is not supported")
    restored_services: Dict[str, Any] = dict(current_services)
    for sname, prev_svc in (target.get("services") or {}).items():
        if prev_svc.get("kind") == "app" and prev_svc.get("app_id") and prev_svc.get("deployment_id"):
            if current_services[sname].get("deployment_id") == prev_svc["deployment_id"]:
                continue
            rb = HostingPlatform.rollback_app(prev_svc["app_id"], org_id, prev_svc["deployment_id"])
            # HostingPlatform returns the updated hosted_apps row, not an
            # app_deployments row. Track the newly created rollback deployment.
            if rb.get("status") != "RUNNING" or not rb.get("active_deployment_id"):
                raise RuntimeError(f"Manifest rollback failed for '{sname}'")
            restored_services[sname] = {**prev_svc, "status": "ACTIVE", "deployment_id": rb["active_deployment_id"]}

    updated = {**existing, "services": restored_services, "history": history, "status": "ROLLED_BACK"}
    Database.save_provider_resource("manifest", proj_key, org_id, updated)
    return updated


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
