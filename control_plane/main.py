import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from .routes import tasks, workers, dashboard, web_endpoints, cron, state_stores, secrets, shell, volumes, apps, rbac, telemetry
from .scheduler import scheduler
from .database import init_db

app = FastAPI(
    title="OpenModal Control Plane",
    description="Serverless Python Compute Orchestrator for GPU and CPU Worker Nodes",
    version="1.2.0"
)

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

@app.on_event("startup")
async def startup_services():
    init_db()
    scheduler.start()
    banner = """
    ╔════════════════════════════════════════════════════════════════════╗
    ║       ⚡ OpenModal Control Plane v0.3 - Online & Ready             ║
    ║                                                                    ║
    ║   • Web Dashboard:    http://localhost:8080/dashboard              ║
    ║   • API Documentation: http://localhost:8080/docs                   ║
    ║   • Scale-to-Zero:    http://localhost:8080/web/{app}/{fn}        ║
    ║   • Distributed State: http://localhost:8080/v1/stores/{dict|queue}║
    ║   • Worker Gateway:   ws://localhost:8080/ws/worker                ║
    ║   • Storage:          Persistent SQLite (openmodal.db)             ║
    ╚════════════════════════════════════════════════════════════════════╝
    """
    print(banner)

@app.on_event("shutdown")
async def shutdown_services():
    scheduler.stop()

def start():
    uvicorn.run("control_plane.main:app", host="0.0.0.0", port=8080, reload=False)

if __name__ == "__main__":
    start()
