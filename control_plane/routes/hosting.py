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


@router.post("/apps/{app_id}/deploy")
async def deploy_app(app_id: str, req: DeployReq, auth: dict = Depends(require_role("member"))):
    import os
    from ..agent_platform import AgentPlatform

    org_id = auth.get("org_id", "default-org")
    is_agent = bool(auth.get("is_agent") or str(auth.get("role") or "").lower() == "agent")
    require_approval = is_agent or os.getenv("OPENMODAL_REQUIRE_DEPLOY_APPROVAL", "").strip() == "1"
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
async def rollback_app(app_id: str, req: RollbackReq, auth: dict = Depends(require_role("member"))):
    import os
    from ..agent_platform import AgentPlatform

    org_id = auth.get("org_id", "default-org")
    is_agent = bool(auth.get("is_agent") or str(auth.get("role") or "").lower() == "agent")
    require_approval = is_agent or os.getenv("OPENMODAL_REQUIRE_DEPLOY_APPROVAL", "").strip() == "1"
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
    try:
        return HostingPlatform.provision_managed_service(
            org_id=auth.get("org_id", "default-org"),
            project_id=req.project_id,
            env_id=req.env_id,
            template_type=req.template_type,
            name=req.name,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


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
    secret = os.getenv("OPENMODAL_GITHUB_WEBHOOK_SECRET", "").strip()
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
    secret = os.getenv("OPENMODAL_GITLAB_WEBHOOK_SECRET", "").strip()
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


@router.post("/manifests/apply")
async def apply_manifest_route(req: ManifestApplyReq, auth: dict = Depends(require_role("member"))):
    from ..manifest import apply_manifest, parse_manifest

    org_id = auth.get("org_id", "default-org")
    if bool(auth.get("is_agent") or str(auth.get("role") or "").lower() == "agent") and not req.dry_run:
        raise HTTPException(status_code=403, detail="Agent identities must use dry_run=true or server-side approval gates")
    try:
        manifest = parse_manifest(req.yaml_content)
        return apply_manifest(org_id, manifest, dry_run=req.dry_run)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/manifests/{name}")
async def get_manifest_state(name: str, auth: dict = Depends(require_role("read_only"))):
    from ..database import Database

    org_id = auth.get("org_id", "default-org")
    rec = Database.kv_get("manifests", f"manifest:{name}", org_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Manifest deployment not found")
    return rec


@router.delete("/manifests/{name}")
async def destroy_manifest_route(name: str, confirm: bool = False, auth: dict = Depends(require_role("member"))):
    from ..manifest import teardown_manifest

    if bool(auth.get("is_agent") or str(auth.get("role") or "").lower() == "agent"):
        raise HTTPException(status_code=403, detail="Agent identities cannot destroy manifest stacks directly")
    if not confirm:
        raise HTTPException(status_code=400, detail="Explicit confirmation (?confirm=true) required to destroy manifest stack")
    res = teardown_manifest(auth.get("org_id", "default-org"), name)
    if not res:
        raise HTTPException(status_code=404, detail="Manifest deployment not found")
    return res
