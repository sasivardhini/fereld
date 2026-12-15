# ⚡ Fereld (OpenModal)

**Your servers. Your GPUs. Your AI cloud.**

Deploy full-stack web apps, execute Python CPU/GPU workloads, serve private LLMs, and run isolated AI agents on infrastructure you already own.

- **PyPI**: `pip install fereld` ([pypi.org/project/fereld](https://pypi.org/project/fereld/))
- **npm**: `npm install fereld` ([npmjs.com/package/fereld](https://www.npmjs.com/package/fereld))

> **Preview Security Notice:** Fereld / OpenModal is currently a self-hosted preview for trusted teams, homelabs, and private clusters. Run trusted workloads only. Live public ACME TLS, multi-node cloud bursting, and 7-day 1,000-worker soak qualification are still in progress; see [docs/RELEASE_QUALIFICATION.md](docs/RELEASE_QUALIFICATION.md) and [SECURITY.md](SECURITY.md).

---

## Local quickstart

```bash
git clone https://github.com/sasivardhini/fereld.git && cd fereld
./install.sh
source .venv/bin/activate
./openmodal_up.sh
```

Open `http://127.0.0.1:8080/dashboard` or run your first remote Python workload:

```python
import openmodal

app = openmodal.App("hello-ai")

@app.function(cpu=1.0, memory=512)
def square(x: int) -> int:
    return x * x

with app.run():
    print(square.remote(12))
```

Run `./openmodal_down.sh` to stop the local control plane and worker.

For production PostgreSQL + Docker Compose setup, see [docs/DEPLOYMENT_PROFILES.md](docs/DEPLOYMENT_PROFILES.md) and [docs/PRODUCTION_OPERATIONS.md](docs/PRODUCTION_OPERATIONS.md).

---

## Three Core Workflows

### 1. Deploy Full-Stack Apps & Managed Databases
- Push-to-deploy Git repositories with exact commit checkout, immutable OCI digest rollbacks, health-probed Caddy gateway switching, and managed **PostgreSQL**, **Redis**, **MySQL**, **MongoDB**, **Qdrant**, and **MinIO** services.
- Pinned one-click AI infrastructure templates: **Ollama**, **Open WebUI**, **vLLM**, **ComfyUI**, **n8n**, **Dify**, **Flowise**, and **Langfuse**.

### 2. Execute Python & GPU Workloads on Owned Hardware
- Connect any Linux server, workstation, or GPU machine behind NAT via outbound WebSocket (`openmodal worker join --region local`).
- Run `@app.function`, `@app.workflow` DAGs, cron jobs, distributed KV/queues, and OpenAI-compatible inference forwarding (`/v1/inference/chat/completions`, JSON + SSE streaming with per-org token metering).

### 3. Operate Infrastructure Safely via Coding Agents (MCP)
OpenModal ships an official stdio Model Context Protocol server (`python -m openmodal.mcp_server`) for Claude Code, Cursor, Codex, and Antigravity with dry-run planning (`openmodal_plan_deploy`) and explicit human-approval gating (`openmodal_execute_deploy`).

```json
{
  "mcpServers": {
    "openmodal": {
      "command": "python",
      "args": ["-m", "openmodal.mcp_server"],
      "env": {
        "OPENMODAL_API_URL": "http://127.0.0.1:8080",
        "OPENMODAL_API_KEY": "<scoped-api-key>",
        "OPENMODAL_MCP_REQUIRE_APPROVAL": "1"
      }
    }
  }
}
```

---

## Architecture Overview

```
Developer / Coding Agent (SDK · CLI · MCP · OpenAI API)
                        │
                        ▼
Control Plane (FastAPI · PostgreSQL / SQLite · Caddy)
  ├── Durable Scheduler & Monotonic Fencing
  ├── App Hosting & Managed Service Templates
  ├── Inference Gateway & Token Metering
  └── RBAC · Audit Log Chain · OpenTelemetry / Prometheus
                        │  (Outbound WebSocket)
                        ▼
Worker Nodes (Docker · gVisor runsc · NVIDIA GPUs)
```

---

## Verified Capabilities & Limitations

| Capability | Current Status | Notes |
| --- | --- | --- |
| Self-hosted control plane + PostgreSQL 17 / SQLite | Verified | `psycopg_pool`, versioned migrations, `SKIP LOCKED` claims |
| Application hosting, immutable digest rollback & Caddy probe | Verified | Live Docker tests; public ACME TLS requires external DNS |
| Managed Postgres / Redis / Qdrant / AI templates | Verified | Live Docker Postgres & Redis connectivity tests pass |
| Isolated Python & gVisor (`runsc`) sandboxes | Verified | `--internal` + filtering proxy egress enforcement |
| OpenAI-compatible forwarding + SSE streaming + metering | Verified | Live local `vLLM` / `SGLang` / `llama.cpp` endpoints |
| SkyPilot cloud bursting / Temporal live workers / Firecracker | Partial / External | Adapters implemented; live external cluster qualification pending |

See [docs/BENCHMARK_RESULTS.md](docs/BENCHMARK_RESULTS.md), [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), and [DEVELOPMENT_PROGRESS.md](DEVELOPMENT_PROGRESS.md) for measured local benchmarks and remaining release gates.

---

## Documentation & Community

- [Architecture](docs/ARCHITECTURE.md) · [API & SDK](docs/API_AND_SDK.md) · [Hosting Guide](docs/hosting.md)
- [Disaster Recovery](docs/DISASTER_RECOVERY.md) · [Sandbox Runtimes](docs/sandbox-runtimes.md)
- [Contributing](CONTRIBUTING.md) · [Security Policy](SECURITY.md)

## License

Licensed under the [Apache License 2.0](LICENSE).
