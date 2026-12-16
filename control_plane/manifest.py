"""Universal `fereld.yaml` application manifest parser and dependency planner."""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

import yaml

log = logging.getLogger("fereld.manifest")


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

    return {
        "name": manifest["name"],
        "version": manifest["version"],
        "policies": manifest["policies"],
        "order": order,
        "actions": actions,
    }


def _manifest_spec_hash(plan: Dict[str, Any], policies: Dict[str, Any]) -> str:
    import hashlib
    import json

    return hashlib.sha256(json.dumps({"actions": plan["actions"], "policies": policies}, sort_keys=True).encode("utf-8")).hexdigest()


def _cleanup_removed_service(org_id: str, svc_record: Dict[str, Any]) -> None:
    """Stops/removes Docker containers & updates DB records when a service is removed or rolled back."""
    import shutil
    import subprocess
    from .db_backend import db_transaction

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
    elif kind == "inference" and svc_record.get("process_id"):
        from .agent_platform import InferenceEngineAdapter
        try:
            InferenceEngineAdapter.stop_local_server(svc_record["process_id"])
        except Exception:
            log.warning("Could not stop inference server %s", svc_record["process_id"], exc_info=True)
    elif kind == "managed_service" and svc_record.get("service_id"):
        svc_id = svc_record["service_id"]
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute("UPDATE managed_services SET status = 'REMOVED' WHERE service_id = ? AND org_id = ?", (svc_id, org_id))
        if docker_bin:
            ps = subprocess.run([docker_bin, "ps", "-a", "-q", "--filter", f"name={svc_id}"], capture_output=True, text=True, check=False, timeout=10)
            for cid in (ps.stdout or "").splitlines():
                if cid.strip():
                    subprocess.run([docker_bin, "rm", "-f", cid.strip()], capture_output=True, check=False, timeout=15)


def reconcile_manifest(org_id: str, manifest: Dict[str, Any]) -> Dict[str, Any]:
    """Idempotently reconciles runnable manifest services in dedicated tables with locking & partial-failure cleanup."""
    import json
    import os
    import time
    import uuid
    from .db_backend import db_transaction, get_db
    from .ha_coordinator import HACoordinator
    from .hosting import HostingPlatform

    plan = plan_manifest(manifest)
    for action in plan["actions"]:
        if action["kind"] in ("app", "worker"):
            if action["kind"] == "app" and not action.get("image"):
                raise NotImplementedError(f"App service '{action['service']}' requires an explicit 'image' for live manifest reconciliation")
            if os.getenv("FERELD_HOSTING_RUNTIME", "").strip().lower() != "docker":
                raise NotImplementedError(f"FERELD_HOSTING_RUNTIME=docker is required for live {action['kind']} manifest deployment")

    lease_name = f"manifest:{org_id}:{manifest['name']}"
    holder = f"manifest:{HACoordinator.get_node_id()}:{uuid.uuid4().hex[:8]}"
    lease = HACoordinator.try_acquire_or_renew_lease(lease_name, holder_id=holder, ttl_seconds=60.0)
    if not lease.get("is_leader"):
        raise RuntimeError(f"Manifest '{manifest['name']}' is currently being reconciled by another worker")
    fencing_token = int(lease["fencing_token"])

    try:
        spec_hash = _manifest_spec_hash(plan, manifest["policies"])
        conn = get_db()
        cur = conn.cursor()
        try:
            cur.execute("SELECT * FROM manifest_deployments WHERE org_id = ? AND name = ?", (org_id, manifest["name"]))
            existing_row = dict(cur.fetchone() or {})
        finally:
            cur.close()
            conn.close()

        if existing_row and existing_row.get("spec_hash") == spec_hash and existing_row.get("status") == "ACTIVE":
            return {
                "dry_run": False,
                "idempotent_noop": True,
                "name": manifest["name"],
                "project_id": existing_row["project_id"],
                "env_id": existing_row["env_id"],
                "policies": json.loads(existing_row["policies_json"]),
                "services": json.loads(existing_row["services_json"]),
                "order": json.loads(existing_row["order_json"]),
                "spec_hash": spec_hash,
                "status": "ACTIVE",
            }

        if existing_row.get("project_id"):
            project_id = existing_row["project_id"]
            env_id = existing_row["env_id"]
            prior_services = json.loads(existing_row.get("services_json") or "{}")
        else:
            proj = HostingPlatform.create_project(org_id, manifest["name"], description="Managed by fereld manifest")
            project_id = proj["project_id"]
            env_id = proj["default_env_id"]
            prior_services = {}

        new_services: Dict[str, Any] = {}
        created_this_run: List[Dict[str, Any]] = []
        try:
            for action in plan["actions"]:
                if not HACoordinator.try_acquire_or_renew_lease(lease_name, holder_id=holder, ttl_seconds=60.0).get("is_leader"):
                    raise RuntimeError(f"Lost reconciliation lease for manifest '{manifest['name']}'")
                sname = action["service"]
                if action["kind"] == "managed_service":
                    prev = prior_services.get(sname)
                    if prev and prev.get("service_id") and prev.get("template") == action["template"] and prev.get("status") in ("RUNNING", "ACTIVE"):
                        new_services[sname] = prev
                    else:
                        res = HostingPlatform.provision_managed_service(org_id, project_id, env_id, action["template"], sname)
                        rec = {"kind": "managed_service", "service_id": res["service_id"], "template": action["template"], "status": res["status"]}
                        created_this_run.append(rec)
                        if res.get("status") not in ("RUNNING", "ACTIVE"):
                            raise RuntimeError(f"Manifest managed service '{sname}' provisioning failed with status: {res.get('status')}")
                        new_services[sname] = rec
                elif action["kind"] == "inference":
                    from .agent_platform import InferenceEngineAdapter

                    prev = prior_services.get(sname)
                    if prev and prev.get("kind") == "inference" and prev.get("engine") == action["engine"] and prev.get("model") == action.get("model") and prev.get("status") == "ACTIVE":
                        new_services[sname] = prev
                    else:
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
                        new_services[sname] = rec
                        if process_id:
                            created_this_run.append(rec)
                elif action["kind"] in ("app", "worker"):
                    target_image = str(action.get("image") or ("python:3.10-slim" if str(action.get("runtime")).lower() == "python" else f"{action.get('runtime')}:latest"))
                    target_port = int(action.get("port") or 8080)
                    prev = prior_services.get(sname)
                    if prev and prev.get("app_id") and prev.get("image") == target_image and int(prev.get("port") or 8080) == target_port:
                        new_services[sname] = prev
                    else:
                        if prev and prev.get("app_id"):
                            app_id = prev["app_id"]
                        else:
                            app = HostingPlatform.create_app(org_id, project_id, env_id, sname, port=target_port)
                            app_id = app["app_id"]
                        dep = HostingPlatform.deploy_app(app_id, org_id, f"manifest-{manifest['name']}", target_image)
                        if dep.get("status") != "ACTIVE":
                            raise RuntimeError(f"Manifest {action['kind']} '{sname}' deployment failed: {dep.get('error') or dep.get('status')}")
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
                        new_services[sname] = rec
                        if not (prev and prev.get("app_id")):
                            created_this_run.append(rec)
        except Exception:
            for rec in created_this_run:
                try:
                    _cleanup_removed_service(org_id, rec)
                except Exception:
                    log.warning("Could not clean up service created by a failed manifest apply", exc_info=True)
            raise

        # Clean up services removed in the new manifest
        for old_name, old_svc in prior_services.items():
            if old_name not in new_services:
                _cleanup_removed_service(org_id, old_svc)

        now = time.time()
        with db_transaction(immediate=True) as (tx_conn, tx_cur):
            tx_cur.execute(
                """
                INSERT INTO manifest_deployments (org_id, name, project_id, env_id, spec_hash, policies_json, services_json, order_json, status, fencing_token, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?, ?)
                ON CONFLICT (org_id, name) DO UPDATE SET
                    spec_hash = EXCLUDED.spec_hash,
                    policies_json = EXCLUDED.policies_json,
                    services_json = EXCLUDED.services_json,
                    order_json = EXCLUDED.order_json,
                    status = 'ACTIVE',
                    fencing_token = EXCLUDED.fencing_token,
                    updated_at = EXCLUDED.updated_at
                WHERE manifest_deployments.fencing_token <= EXCLUDED.fencing_token
                """,
                (
                    org_id,
                    manifest["name"],
                    project_id,
                    env_id,
                    spec_hash,
                    json.dumps(manifest["policies"]),
                    json.dumps(new_services),
                    json.dumps(plan["order"]),
                    fencing_token,
                    now,
                ),
            )
            if tx_cur.rowcount == 0:
                raise RuntimeError(f"Stale manifest fencing token {fencing_token} rejected for '{manifest['name']}'")
            if existing_row and prior_services:
                tx_cur.execute(
                    """
                    INSERT INTO manifest_revisions (revision_id, org_id, name, spec_hash, services_json, order_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        f"mrev_{uuid.uuid4().hex[:12]}",
                        org_id,
                        manifest["name"],
                        existing_row["spec_hash"],
                        existing_row["services_json"],
                        existing_row["order_json"],
                        now,
                    ),
                )
        return {
            "dry_run": False,
            "idempotent_noop": False,
            "name": manifest["name"],
            "project_id": project_id,
            "env_id": env_id,
            "policies": manifest["policies"],
            "services": new_services,
            "order": plan["order"],
            "spec_hash": spec_hash,
            "fencing_token": fencing_token,
            "status": "ACTIVE",
        }
    finally:
        HACoordinator.release_lease(lease_name, holder_id=holder)


def rollback_manifest(org_id: str, name: str) -> Optional[Dict[str, Any]]:
    """Rolls back manifest services and state to the previous recorded manifest revision."""
    import json
    import time
    import uuid
    from .db_backend import db_transaction, get_db
    from .ha_coordinator import HACoordinator
    from .hosting import HostingPlatform

    lease_name = f"manifest:{org_id}:{name}"
    holder = f"manifest-rb:{HACoordinator.get_node_id()}:{uuid.uuid4().hex[:8]}"
    lease = HACoordinator.try_acquire_or_renew_lease(lease_name, holder_id=holder, ttl_seconds=60.0)
    if not lease.get("is_leader"):
        raise RuntimeError(f"Manifest '{name}' is currently locked by another operation")
    fencing_token = int(lease["fencing_token"])

    try:
        conn = get_db()
        cur = conn.cursor()
        try:
            cur.execute("SELECT * FROM manifest_deployments WHERE org_id = ? AND name = ?", (org_id, name))
            existing_row = dict(cur.fetchone() or {})
            if not existing_row:
                return None
            cur.execute(
                "SELECT * FROM manifest_revisions WHERE org_id = ? AND name = ? ORDER BY created_at DESC LIMIT 1",
                (org_id, name),
            )
            rev_row = dict(cur.fetchone() or {})
        finally:
            cur.close()
            conn.close()

        if not rev_row:
            raise ValueError("No previous manifest revision available for rollback")

        current_services = json.loads(existing_row.get("services_json") or "{}")
        target_services = json.loads(rev_row.get("services_json") or "{}")
        restored_services: Dict[str, Any] = {}

        for sname, prev_svc in target_services.items():
            if not HACoordinator.try_acquire_or_renew_lease(lease_name, holder_id=holder, ttl_seconds=60.0).get("is_leader"):
                raise RuntimeError(f"Lost rollback lease for manifest '{name}'")
            if prev_svc.get("kind") in ("app", "worker") and prev_svc.get("app_id") and prev_svc.get("deployment_id"):
                rb = HostingPlatform.rollback_app(prev_svc["app_id"], org_id, prev_svc["deployment_id"])
                restored_services[sname] = {**prev_svc, "status": rb.get("status", "ACTIVE"), "deployment_id": rb.get("deployment_id", prev_svc["deployment_id"])}
            else:
                restored_services[sname] = prev_svc

        for cur_name, cur_svc in current_services.items():
            if cur_name not in target_services:
                _cleanup_removed_service(org_id, cur_svc)

        now = time.time()
        with db_transaction(immediate=True) as (tx_conn, tx_cur):
            tx_cur.execute(
                """
                UPDATE manifest_deployments
                SET spec_hash = ?, services_json = ?, order_json = ?, status = 'ROLLED_BACK', fencing_token = ?, updated_at = ?
                WHERE org_id = ? AND name = ? AND fencing_token <= ?
                """,
                (rev_row["spec_hash"], json.dumps(restored_services), rev_row["order_json"], fencing_token, now, org_id, name, fencing_token),
            )
            if tx_cur.rowcount == 0:
                raise RuntimeError(f"Stale rollback fencing token {fencing_token} rejected for '{name}'")
            tx_cur.execute("DELETE FROM manifest_revisions WHERE revision_id = ?", (rev_row["revision_id"],))
        return {
            "name": name,
            "project_id": existing_row["project_id"],
            "env_id": existing_row["env_id"],
            "services": restored_services,
            "order": json.loads(rev_row["order_json"]),
            "spec_hash": rev_row["spec_hash"],
            "fencing_token": fencing_token,
            "status": "ROLLED_BACK",
        }
    finally:
        HACoordinator.release_lease(lease_name, holder_id=holder)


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
