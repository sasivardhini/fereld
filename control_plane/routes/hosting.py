import json
import os
from typing import Dict, Optional
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel

from ..auth import require_role
from ..hosting import HostingPlatform, SERVICE_TEMPLATES
from ..networking import compute_domain_verification_token, generate_caddyfile, generate_traefik_dynamic_config, resolve_internal_service

router = APIRouter(prefix="/v1/hosting", tags=["hosting"])


class ProjectCreateReq(BaseModel):
    name: str
    description: str = ""


class EnvCreateReq(BaseModel):
    project_id: str
    name: str
    variables: Dict[str, str] = {}


class AppCreateReq(BaseModel):
    project_id: str
    env_id: str
    name: str
    git_url: str = ""
    git_branch: str = "main"
    build_type: str = "dockerfile"
    port: int = 8080
    healthcheck_path: str = "/health"
    custom_domain: Optional[str] = None


class DeployReq(BaseModel):
    commit_sha: str
    image_tag: str
    image_digest: Optional[str] = None
    branch: str = "main"
    is_preview: bool = False
    pr_number: Optional[int] = None
    approval_gate_id: Optional[str] = None
    approval_token: Optional[str] = None


class RollbackReq(BaseModel):
    target_deployment_id: str
    approval_gate_id: Optional[str] = None
    approval_token: Optional[str] = None


class ServiceProvisionReq(BaseModel):
    project_id: str
    env_id: str
    template_type: str
    name: str


@router.post("/projects")
async def create_project(req: ProjectCreateReq, auth: dict = Depends(require_role("member"))):
    return HostingPlatform.create_project(auth.get("org_id", "default-org"), req.name, req.description)


@router.post("/environments")
async def create_environment(req: EnvCreateReq, auth: dict = Depends(require_role("member"))):
    return HostingPlatform.create_environment(auth.get("org_id", "default-org"), req.project_id, req.name, req.variables)


@router.post("/apps")
async def create_app(req: AppCreateReq, auth: dict = Depends(require_role("member"))):
    try:
        return HostingPlatform.create_app(
            org_id=auth.get("org_id", "default-org"),
            project_id=req.project_id,
            env_id=req.env_id,
            name=req.name,
            git_url=req.git_url,
            git_branch=req.git_branch,
            build_type=req.build_type,
            port=req.port,
            healthcheck_path=req.healthcheck_path,
            custom_domain=req.custom_domain,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/apps/{app_id}/deploy")
async def deploy_app(app_id: str, req: DeployReq, auth: dict = Depends(require_role("member", allow_agent=True))):
    import os
    from ..agent_platform import AgentPlatform

    org_id = auth.get("org_id", "default-org")
    is_agent = auth.get("is_agent") is True
    require_approval = is_agent or os.getenv("FERELD_REQUIRE_DEPLOY_APPROVAL", "").strip() == "1"
    if require_approval or req.approval_gate_id or req.approval_token:
        try:
            AgentPlatform.consume_approval(
                gate_id=req.approval_gate_id or "",
                org_id=org_id,
                action_name="hosting.deploy",
                payload={
                    "app_id": app_id,
                    "commit_sha": req.commit_sha,
                    "image_tag": req.image_tag,
                    "image_digest": req.image_digest,
                    "branch": req.branch,
                    "is_preview": bool(req.is_preview),
                    "pr_number": req.pr_number,
                },
                approval_token=req.approval_token or "",
            )
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))
    try:
        return HostingPlatform.deploy_app(
            app_id=app_id,
            org_id=org_id,
            commit_sha=req.commit_sha,
            image_tag=req.image_tag,
            image_digest=req.image_digest,
            branch=req.branch,
            is_preview=req.is_preview,
            pr_number=req.pr_number,
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/apps/{app_id}/rollback")
async def rollback_app(app_id: str, req: RollbackReq, auth: dict = Depends(require_role("member", allow_agent=True))):
    import os
    from ..agent_platform import AgentPlatform

    org_id = auth.get("org_id", "default-org")
    is_agent = auth.get("is_agent") is True
    require_approval = is_agent or os.getenv("FERELD_REQUIRE_DEPLOY_APPROVAL", "").strip() == "1"
    if require_approval or req.approval_gate_id or req.approval_token:
        try:
            AgentPlatform.consume_approval(
                gate_id=req.approval_gate_id or "",
                org_id=org_id,
                action_name="hosting.rollback",
                payload={"app_id": app_id, "target_deployment_id": req.target_deployment_id},
                approval_token=req.approval_token or "",
            )
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))
    try:
        return HostingPlatform.rollback_app(
            app_id=app_id,
            org_id=org_id,
            target_deployment_id=req.target_deployment_id,
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/templates")
async def list_service_templates(auth: dict = Depends(require_role("read_only"))):
    return {"templates": SERVICE_TEMPLATES}


@router.get("/stacks")
async def list_stack_templates(auth: dict = Depends(require_role("read_only"))):
    from ..manifest import STACK_TEMPLATES

    return {"stacks": STACK_TEMPLATES}


@router.get("/apps/{app_id}/deployments")
async def list_app_deployments(app_id: str, auth: dict = Depends(require_role("read_only"))):
    from contextlib import closing
    from ..db_backend import get_db

    org_id = auth.get("org_id", "default-org")
    with closing(get_db()) as conn:
        rows = conn.execute(
            "SELECT deployment_id, app_id, commit_sha, branch, image_tag, status, build_logs, created_at FROM app_deployments WHERE app_id = ? AND org_id = ? ORDER BY created_at DESC LIMIT 20",
            (app_id, org_id),
        ).fetchall()
        return {"app_id": app_id, "deployments": [dict(r) for r in rows]}


@router.post("/services")
async def provision_service(req: ServiceProvisionReq, auth: dict = Depends(require_role("member"))):
    """Standalone managed service: joins the org network (alias = its name and `<name>.<org>.internal`), which every
    hosted app of the org joins too. Read its connection URI with GET /services/{service_id}/connection."""
    try:
        return HostingPlatform.provision_managed_service(
            org_id=auth.get("org_id", "default-org"),
            project_id=req.project_id,
            env_id=req.env_id,
            template_type=req.template_type,
            name=req.name,
            standalone=True,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))


def _actor(auth: dict) -> Dict[str, str]:
    return {"org_id": auth.get("org_id", "default-org"), "actor_id": auth.get("key_id") or auth.get("user_id") or "api",
            "actor_role": auth.get("role", "member")}


@router.get("/services/{service_id}/connection")
async def service_connection_route(service_id: str, auth: dict = Depends(require_role("member"))):
    """Connection URI of a managed service by id. Standalone services: `uri` host = the service name, an alias on
    the org network every hosted app of the org joins; `host_uri` is published on the control-plane host. Stack
    services are answered as by /manifests/{stack}/services/{svc}/connection. Every read is audit-logged (no password)."""
    from starlette.concurrency import run_in_threadpool
    from ..manifest import standalone_service_connection
    from ..security import AuditLog

    if auth.get("is_agent"):
        raise HTTPException(status_code=403, detail="Agent credentials cannot read managed service credentials")
    org_id = auth.get("org_id", "default-org")
    audit = {**_actor(auth), "action": "MANAGED_SERVICE_CONNECTION_READ", "resource_type": "managed_service",
             "resource_id": service_id}
    try:
        res = await run_in_threadpool(standalone_service_connection, org_id, service_id)
    except LookupError as exc:
        await run_in_threadpool(lambda: AuditLog.record(**audit, status="NOT_FOUND", details={"service_id": service_id}))
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    await run_in_threadpool(lambda: AuditLog.record(**audit, status="ALLOWED",
                                                    details={"service_id": service_id, "scope": res.get("scope"), "name": res.get("name")}))
    return res


@router.get("/discovery/{service_name}")
async def discover_internal_service(service_name: str, auth: dict = Depends(require_role("read_only"))):
    svc = resolve_internal_service(auth.get("org_id", "default-org"), service_name)
    if not svc:
        raise HTTPException(status_code=404, detail="Internal service not found in organization")
    return svc


@router.post("/webhooks/github")
async def github_webhook(
    request: Request,
    x_hub_signature_256: str = Header(default="", alias="X-Hub-Signature-256"),
    x_github_delivery: str = Header(default="", alias="X-GitHub-Delivery"),
    x_github_event: str = Header(default="push", alias="X-GitHub-Event"),
):
    secret = os.getenv("FERELD_GITHUB_WEBHOOK_SECRET", "").strip()
    if not secret:
        raise HTTPException(status_code=503, detail="GitHub webhook secret not configured")
    raw = await request.body()
    if not HostingPlatform.verify_github_webhook(raw, x_hub_signature_256, secret, x_github_delivery, x_github_event):
        raise HTTPException(status_code=401, detail="Invalid signature or replayed delivery ID")
    try:
        payload = json.loads(raw.decode("utf-8") or "{}")
    except Exception:
        payload = {}
    triggered = HostingPlatform.trigger_webhook_deployments(x_github_event, payload)
    return {
        "status": "ACCEPTED",
        "delivery_id": x_github_delivery,
        "event": x_github_event,
        "triggered_deployments": triggered,
    }


@router.post("/webhooks/gitlab")
async def gitlab_webhook(
    request: Request,
    x_gitlab_token: str = Header(default="", alias="X-Gitlab-Token"),
    x_gitlab_event: str = Header(default="Push Hook", alias="X-Gitlab-Event"),
    x_gitlab_event_uuid: str = Header(default="", alias="X-Gitlab-Event-UUID"),
):
    secret = os.getenv("FERELD_GITLAB_WEBHOOK_SECRET", "").strip()
    if not secret:
        raise HTTPException(status_code=503, detail="GitLab webhook secret not configured")
    if not HostingPlatform.verify_gitlab_webhook(x_gitlab_token, secret, x_gitlab_event_uuid, x_gitlab_event):
        raise HTTPException(status_code=401, detail="Invalid token or replayed/missing delivery UUID")
    raw = await request.body()
    try:
        payload = json.loads(raw.decode("utf-8") or "{}")
    except Exception:
        payload = {}
    project = payload.get("project") or {}
    repo_obj = payload.get("repository") or {}
    repo_url = project.get("git_http_url") or project.get("web_url") or repo_obj.get("url") or ""
    if "Merge Request" in x_gitlab_event:
        attrs = payload.get("object_attributes") or {}
        if str(attrs.get("action") or "").lower() in ("close", "merge"):
            return {
                "status": "IGNORED",
                "delivery_id": x_gitlab_event_uuid,
                "event": x_gitlab_event,
                "triggered_deployments": [],
            }
        commit_sha = (attrs.get("last_commit") or {}).get("id") or payload.get("checkout_sha") or ""
        target_branch = attrs.get("target_branch") or "main"
        normalized = {
            "repository": {"clone_url": repo_url, "html_url": project.get("web_url") or repo_url},
            "pull_request": {
                "number": attrs.get("iid"),
                "base": {"ref": target_branch},
                "head": {"ref": attrs.get("source_branch") or target_branch, "sha": commit_sha},
            },
        }
        event_name = "pull_request"
    else:
        ref = payload.get("ref") or "main"
        commit_sha = payload.get("checkout_sha") or payload.get("after") or ""
        normalized = {
            "repository": {"clone_url": repo_url, "html_url": project.get("web_url") or repo_url},
            "ref": ref if str(ref).startswith("refs/") else f"refs/heads/{ref}",
            "after": commit_sha,
        }
        event_name = "push"
    triggered = HostingPlatform.trigger_webhook_deployments(event_name, normalized)
    return {
        "status": "ACCEPTED",
        "delivery_id": x_gitlab_event_uuid,
        "event": x_gitlab_event,
        "triggered_deployments": triggered,
    }


@router.get("/networking/gateway-config")
async def get_gateway_config(domain: str, upstream: str = "127.0.0.1:8080", auth: dict = Depends(require_role("read_only"))):
    routes = [{"domain": domain, "upstream": upstream, "health_uri": "/health"}]
    return {
        "caddyfile": generate_caddyfile(routes),
        "traefik": generate_traefik_dynamic_config(routes),
        "dns_verification_txt": compute_domain_verification_token(auth.get("org_id", "default-org"), domain),
    }


class ManifestApplyReq(BaseModel):
    yaml_content: str
    dry_run: bool = False
    repair: bool = False
    rollback_on_failure: bool = False


class ManifestDriftReq(BaseModel):
    yaml_content: str


@router.post("/manifests/apply")
async def apply_manifest_route(req: ManifestApplyReq, auth: dict = Depends(require_role("member", allow_agent=True))):
    from ..manifest import ManifestApplyError, parse_manifest, plan_manifest, reconcile_manifest

    try:
        parsed = parse_manifest(req.yaml_content)
        if req.dry_run:
            return {"dry_run": True, "plan": plan_manifest(parsed)}
        if auth.get("is_agent"):
            raise HTTPException(status_code=403, detail="Agent credentials may only plan manifests")
        return reconcile_manifest(
            auth.get("org_id", "default-org"),
            parsed,
            repair=req.repair,
            rollback_on_failure=req.rollback_on_failure,
        )
    except NotImplementedError as exc:
        raise HTTPException(status_code=501, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ManifestApplyError as exc:
        # Partial failure: the report says what was applied, what failed, what is pending or was rolled back.
        raise HTTPException(status_code=409, detail={"error": str(exc), "report": exc.report}) from exc


@router.get("/manifests/{name}/drift")
async def manifest_drift_route(name: str, auth: dict = Depends(require_role("read_only", allow_agent=True))):
    from starlette.concurrency import run_in_threadpool
    from ..manifest import manifest_drift

    res = await run_in_threadpool(manifest_drift, auth.get("org_id", "default-org"), name)
    if not res:
        raise HTTPException(status_code=404, detail="Manifest deployment not found")
    return res


@router.post("/manifests/drift")
async def manifest_drift_from_yaml_route(req: ManifestDriftReq, auth: dict = Depends(require_role("read_only", allow_agent=True))):
    from starlette.concurrency import run_in_threadpool
    from ..manifest import manifest_drift, parse_manifest

    try:
        parsed = parse_manifest(req.yaml_content)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    res = await run_in_threadpool(manifest_drift, auth.get("org_id", "default-org"), parsed["name"], parsed)
    if not res:
        raise HTTPException(status_code=404, detail=f"Manifest '{parsed['name']}' has not been deployed")
    return res


@router.post("/manifests/{name}/rollback")
async def rollback_manifest_route(name: str, confirm: bool = False, auth: dict = Depends(require_role("member"))):
    from ..manifest import rollback_manifest

    if auth.get("is_agent"):
        raise HTTPException(status_code=403, detail="Agent credentials cannot roll back manifest stacks directly")
    if not confirm:
        raise HTTPException(status_code=400, detail="Explicit confirmation (?confirm=true) required to roll back manifest")
    try:
        res = rollback_manifest(auth.get("org_id", "default-org"), name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not res:
        raise HTTPException(status_code=404, detail="Manifest deployment not found")
    return res


class ManifestTeardownReq(BaseModel):
    delete_data: bool = False
    confirm: Optional[str] = None


@router.delete("/manifests/{name}")
async def teardown_manifest_route(name: str, delete_data: bool = False, confirm: Optional[str] = None,
                                  req: Optional[ManifestTeardownReq] = None, auth: dict = Depends(require_role("admin"))):
    """Tears a stack down (admin). Stateless components are removed; data-bearing services and every volume are kept
    and reported unless `delete_data=true` with `confirm=<stack name>` (query or JSON body). Idempotent; audit-logged."""
    from starlette.concurrency import run_in_threadpool
    from ..manifest import ManifestFenceLost, teardown_manifest
    from ..security import AuditLog

    if auth.get("is_agent"):
        raise HTTPException(status_code=403, detail="Agent credentials cannot tear down manifest stacks")
    if req is not None:
        delete_data = bool(delete_data or req.delete_data)
        confirm = confirm if confirm is not None else req.confirm
    org_id = auth.get("org_id", "default-org")
    audit = {**_actor(auth), "action": "MANIFEST_TEARDOWN", "resource_type": "manifest", "resource_id": name}
    try:
        res = await run_in_threadpool(lambda: teardown_manifest(org_id, name, delete_data=delete_data, confirm=confirm))
    except ValueError as exc:
        await run_in_threadpool(lambda: AuditLog.record(**audit, status="REJECTED", details={"delete_data": delete_data, "reason": "confirmation"}))
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (RuntimeError, ManifestFenceLost) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not res:
        raise HTTPException(status_code=404, detail="Manifest deployment not found")
    details = {k: res[k] for k in ("delete_data", "removed_services", "deleted_data_services", "retained_services",
                                    "retained_volumes", "deleted_volumes", "network_removed", "already_torn_down")}
    await run_in_threadpool(lambda: AuditLog.record(**audit, status="ALLOWED" if not res["errors"] else "PARTIAL", details=details))
    return res


@router.get("/manifests/{name}/services/{service}/connection")
async def managed_service_connection_route(name: str, service: str, auth: dict = Depends(require_role("member"))):
    """Connection URI of a stack's managed service: `uri` (host = service alias on the stack network, for app
    containers) and `host_uri` (published on the control-plane host). Every read is audit-logged; the password is not."""
    from starlette.concurrency import run_in_threadpool
    from ..manifest import managed_service_connection
    from ..security import AuditLog

    if auth.get("is_agent"):
        raise HTTPException(status_code=403, detail="Agent credentials cannot read managed service credentials")
    org_id = auth.get("org_id", "default-org")
    audit = {"org_id": org_id, "actor_id": auth.get("key_id") or auth.get("user_id") or "api",
             "actor_role": auth.get("role", "member"), "action": "MANAGED_SERVICE_CONNECTION_READ",
             "resource_type": "managed_service", "details": {"stack": name, "service": service}}
    try:
        res = await run_in_threadpool(managed_service_connection, org_id, name, service)
    except LookupError as exc:
        await run_in_threadpool(lambda: AuditLog.record(**audit, resource_id=f"{name}/{service}", status="NOT_FOUND"))
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    await run_in_threadpool(lambda: AuditLog.record(**audit, resource_id=res["service_id"], status="ALLOWED"))
    return res
