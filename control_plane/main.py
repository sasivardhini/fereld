import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from .routes import tasks, workers, dashboard

app = FastAPI(
    title="OpenModal Control Plane",
    description="Serverless Python Compute Orchestrator for GPU and CPU Worker Nodes",
    version="0.1.0"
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

@app.on_event("startup")
async def startup_banner():
    banner = """
    ╔════════════════════════════════════════════════════════════════════╗
    ║       ⚡ OpenModal Control Plane - Online & Ready                  ║
    ║                                                                    ║
    ║   • Web Dashboard:    http://localhost:8080/dashboard              ║
    ║   • API Documentation: http://localhost:8080/docs                   ║
    ║   • Worker Gateway:   ws://localhost:8080/ws/worker                ║
    ║   • API Key:          dev-secret-key                               ║
    ║   • Cluster Token:    cluster-secret-token                         ║
    ╚════════════════════════════════════════════════════════════════════╝
    """
    print(banner)

def start():
    uvicorn.run("control_plane.main:app", host="0.0.0.0", port=8080, reload=False)

if __name__ == "__main__":
    start()
