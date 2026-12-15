"""Universal `openmodal.yaml` application manifest parser and dependency planner."""
from __future__ import annotations

from typing import Any, Dict, List, Optional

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


def apply_manifest(org_id: str, manifest: Dict[str, Any], *, dry_run: bool = False) -> Dict[str, Any]:
    """Idempotently reconciles an `openmodal.yaml` stack into OpenModal HostingPlatform resources."""
    from .database import Database
    from .hosting import HostingPlatform

    plan = plan_manifest(manifest)
    if dry_run:
        return {"dry_run": True, "plan": plan}

    proj_key = f"manifest:{manifest['name']}"
    existing = Database.kv_get("manifests", proj_key, org_id)
    if existing and existing.get("project_id"):
        project_id = existing["project_id"]
        env_id = existing["env_id"]
    else:
        proj = HostingPlatform.create_project(org_id, manifest["name"], description="Managed by openmodal.yaml")
        project_id = proj["project_id"]
        env_id = proj["default_env_id"]

    created_services: Dict[str, Any] = dict((existing or {}).get("services") or {})
    for action in plan["actions"]:
        sname = action["service"]
        if sname in created_services:
            continue
        if action["kind"] == "managed_service":
            res = HostingPlatform.provision_managed_service(org_id, project_id, env_id, action["template"], sname)
            created_services[sname] = {"kind": "managed_service", "service_id": res["service_id"], "status": res["status"]}
        elif action["kind"] == "app":
            res = HostingPlatform.create_app(org_id, project_id, env_id, sname, port=int(action["port"]))
            created_services[sname] = {"kind": "app", "app_id": res["app_id"], "name": sname}
        else:
            created_services[sname] = {"kind": action["kind"], "status": "CONFIGURED", **action}

    state = {
        "name": manifest["name"],
        "project_id": project_id,
        "env_id": env_id,
        "policies": manifest["policies"],
        "services": created_services,
        "order": plan["order"],
    }
    Database.kv_set("manifests", proj_key, state, org_id)
    return {"dry_run": False, **state}


def teardown_manifest(org_id: str, name: str) -> Optional[Dict[str, Any]]:
    from .database import Database

    proj_key = f"manifest:{name}"
    existing = Database.kv_get("manifests", proj_key, org_id)
    if not existing:
        return None
    Database.kv_set("manifests", proj_key, {**existing, "status": "TORN_DOWN"}, org_id)
    return {"name": name, "status": "TORN_DOWN"}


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
