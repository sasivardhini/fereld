import uvicorn
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from .routes import tasks, workers, dashboard, web_endpoints, cron, state_stores, secrets, shell, volumes, apps, rbac, telemetry, workflows, metrics, autoscaler as autoscaler_route, artifacts, cluster_ha, billing, openai, sandboxes, lora, domains
from .scheduler import scheduler
from .autoscaler import autoscaler
from .database import init_db, Database

app = FastAPI(
    title="OpenModal Control Plane",
    description="Serverless Python Compute Orchestrator for GPU and CPU Worker Nodes",
    version="1.6.0"
)

# Custom Vanity Domain Routing Middleware
@app.middleware("http")
async def custom_domain_middleware(request: Request, call_next):
    host_header = request.headers.get("host", "").split(":")[0].lower()
    if host_header and host_header not in ("localhost", "127.0.0.1", "0.0.0.0") and not host_header.startswith("openmodal"):
        dom = Database.get_custom_domain(host_header)
        if dom:
            # Route request to mapped web endpoint if requesting root
            if request.scope.get("path") in ("/", ""):
                request.scope["path"] = f"/web/{dom['app_name']}/{dom['endpoint_name']}"
    return await call_next(request)

# Enable CORS for dashboard and external clients
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Include routes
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

@app.on_event("startup")
async def startup_services():
    init_db()
    scheduler.start()
    autoscaler.start()
    banner = """
    ╔════════════════════════════════════════════════════════════════════╗
    ║       ⚡ OpenModal Control Plane v1.6.0 - Online & Ready           ║
    ║                                                                    ║
    ║   • Web Dashboard:    http://localhost:8080/dashboard              ║
    ║   • API Documentation: http://localhost:8080/docs                   ║
    ║   • OpenAI Gateway:   http://localhost:8080/v1/chat/completions    ║
    ║   • Sandboxes API:    http://localhost:8080/v1/sandboxes           ║
    ║   • LoRA Adapters:    http://localhost:8080/v1/lora                ║
    ║   • Custom Domains:   http://localhost:8080/v1/domains             ║
    ║   • Scale-to-Zero:    http://localhost:8080/web/{app}/{fn}        ║
    ║   • Storage:          Persistent SQLite (openmodal.db)             ║
    ╚════════════════════════════════════════════════════════════════════╝
    """
    print(banner)

@app.on_event("shutdown")
async def shutdown_services():
    autoscaler.stop()
    scheduler.stop()

def start():
    uvicorn.run("control_plane.main:app", host="0.0.0.0", port=8080, reload=False)

if __name__ == "__main__":
    start()
