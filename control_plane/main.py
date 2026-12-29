import logging
import os
from contextlib import asynccontextmanager
import uvicorn
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from . import __version__
from .routes import ai_checks, tasks, workers, dashboard, web_endpoints, cron, state_stores, secrets, shell, volumes, apps, rbac, telemetry, workflows, metrics, autoscaler as autoscaler_route, artifacts, cluster_ha, billing, openai, sandboxes, lora, domains, health, security as security_route, hosting as hosting_route, platform as platform_route
from .security import SlidingWindowRateLimiter
from .request_limits import MAX_REQUEST_BYTES, RequestBodyLimitMiddleware
from .config import HOST, PORT, is_loopback_host, validate_startup_credentials, DEV_SECRETS_FILE, database_backend
from .scheduler import scheduler
from .autoscaler import autoscaler
from .database import init_db, Database
from .state import state
from .observability import configure_logging

configure_logging()
log = logging.getLogger("fereld.main")

@asynccontextmanager
async def lifespan(app: FastAPI):
    validate_startup_credentials(HOST)
    init_db()
    recovery = Database.prepare_startup_recovery()
    state._load_from_db()
    if recovery["requeued"] or recovery["failed"]:
        log.info(
            "Startup recovery: requeued %d task(s), marked %d unrecoverable task(s) failed",
            recovery["requeued"], recovery["failed"],
        )
    scheduler.start()
    autoscaler.start()
    cluster_ha.start_membership()
    dev_note = ""
    if is_loopback_host(HOST) and (not os.getenv("FERELD_API_KEY") or not os.getenv("FERELD_CLUSTER_TOKEN")):
        dev_note = f"\n  local dev credentials: {DEV_SECRETS_FILE}"
    banner = (
        f"Fereld control plane {__version__} listening on http://{HOST}:{PORT}\n"
        f"  dashboard: http://{HOST}:{PORT}/dashboard\n"
        f"  API docs:  http://{HOST}:{PORT}/docs\n"
        f"  storage:   {database_backend()}{dev_note}"
    )
    print(banner)
    try:
        yield
    finally:
        from .ha_coordinator import HACoordinator
        HACoordinator.set_draining(True)
        await cluster_ha.stop_membership()
        autoscaler.stop()
        await scheduler.drain(timeout=10.0)

app = FastAPI(
    title="Fereld Control Plane",
    description="Serverless Python Compute Orchestrator for GPU and CPU Worker Nodes",
    version=__version__,
    lifespan=lifespan,
)

class CustomDomainMiddleware:
    """Routes custom vanity domain requests directly to their registered app endpoint."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") in ("http", "websocket"):
            headers = dict(scope.get("headers") or [])
            host_raw = headers.get(b"host", b"").decode("latin1")
            host_header = host_raw.split(":")[0].lower().strip()
            if host_header and host_header not in ("localhost", "127.0.0.1", "0.0.0.0") and not host_header.startswith("fereld"):
                dom = Database.get_custom_domain(host_header)
                if dom:
                    req_path = scope.get("path", "/")
                    if not req_path.startswith("/.well-known/"):
                        base_target = f"/web/@{dom['org_id'] or 'default-org'}/{dom['app_name']}/{dom['endpoint_name']}"
                        if req_path in ("/", ""):
                            new_path = base_target
                        else:
                            new_path = f"{base_target}/{req_path.lstrip('/')}"
                        scope = dict(scope)
                        scope["path"] = new_path
                        scope["raw_path"] = new_path.encode("latin1")
        await self.app(scope, receive, send)


app.add_middleware(CustomDomainMiddleware)

_RATE_LIMITER = SlidingWindowRateLimiter(
    max_requests=int(os.getenv("FERELD_RATE_LIMIT_RPM", "600")),
    window_seconds=60.0,
)
app.add_middleware(RequestBodyLimitMiddleware, max_bytes=MAX_REQUEST_BYTES)


@app.middleware("http")
async def security_limits_middleware(request: Request, call_next):
    client_ip = request.client.host if request.client else "unknown"
    allowed, _ = _RATE_LIMITER.allow(client_ip)
    if not allowed:
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=429, content={"detail": "Rate limit exceeded"})
    import uuid
    corr_id = request.headers.get("x-correlation-id") or f"req-{uuid.uuid4().hex[:12]}"
    response = await call_next(request)
    response.headers["X-Correlation-ID"] = corr_id
    return response

# Enable CORS for dashboard and configured external origins
_cors_origins_env = os.getenv("FERELD_CORS_ORIGINS", "http://localhost:8080,http://127.0.0.1:8080")
_cors_origins = [o.strip() for o in _cors_origins_env.split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=("*" not in _cors_origins),
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Accept-Ranges", "Content-Range", "ETag", "Content-Disposition"],
)

# Include routes
app.include_router(health.router)
app.include_router(dashboard.router)
app.include_router(workers.router)
app.include_router(tasks.router)
app.include_router(web_endpoints.router)
app.include_router(cron.router)
app.include_router(state_stores.router)
app.include_router(secrets.router)
app.include_router(shell.router)
app.include_router(volumes.router)
app.include_router(apps.router)
app.include_router(rbac.router)
app.include_router(telemetry.router)
app.include_router(workflows.router)
app.include_router(metrics.router)
app.include_router(autoscaler_route.router)
app.include_router(artifacts.router)
app.include_router(cluster_ha.router)
app.include_router(billing.router)
app.include_router(openai.router)
app.include_router(sandboxes.router)
app.include_router(lora.router)
app.include_router(domains.router)
app.include_router(security_route.router)
app.include_router(hosting_route.router)
app.include_router(platform_route.router)
app.include_router(ai_checks.router)

serve_react_dashboard = dashboard.dashboard_ui
_UI_ASSETS_DIR = os.path.join(dashboard.UI_DIST, "assets")
if os.path.isdir(_UI_ASSETS_DIR):
    from fastapi.staticfiles import StaticFiles

    app.mount("/assets", StaticFiles(directory=_UI_ASSETS_DIR), name="dashboard-assets")


def start():
    validate_startup_credentials(HOST)
    uvicorn.run("control_plane.main:app", host=HOST, port=PORT, reload=False)

if __name__ == "__main__":
    start()
