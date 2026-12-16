# Fereld — API and SDK Quick Reference

## Python SDK (`sdk/`)

```python
import fereld

app = fereld.App("my-app")

@app.function(image="python:3.10-slim", region="default", timeout=60, keep_warm=15)
def square(x: int) -> int:
    return x * x

result = square.remote(9)
```

## TypeScript SDK (`sdk-ts/`)

Build JS + `.d.ts` declarations reproducibly:

```bash
cd sdk-ts && npm ci && npm run build
```

## Core Control-Plane REST Endpoints

- `GET /health/ready` — schema & database readiness check
- `GET /api/status` — cluster workers and recent task state (`read_only`+)
- `POST /v1/tasks` — submit remote function execution (`member`+)
- `POST /v1/hosting/projects`, `/environments`, `/apps`, `/apps/{app_id}/deploy`, `/apps/{app_id}/rollback`, `/services` — hosting lifecycle (`member`+)
- `GET /v1/hosting/services/{service_id}/connection` — a managed service's connection URI (`member`+, agent keys refused, audit-logged without the password)
- `POST /v1/hosting/manifests/apply`, `GET /v1/hosting/manifests/{stack}/drift`, `POST /v1/hosting/manifests/{stack}/rollback`, `GET /v1/hosting/manifests/{stack}/services/{service}/connection` — fereld.yaml stacks (`member`+)
- `DELETE /v1/hosting/manifests/{stack}` — tear a stack down, keeping databases and volumes unless `delete_data=true&confirm=<stack>` (`admin`, audit-logged)
- `POST /v1/workflows/dag` — run a persistent local DAG workflow (`member`+)
- `POST /v1/workflows/dag` with `use_temporal: true` — run a Temporal timer workflow (platform root administrator)
- `POST /v1/agents/browser/session` — isolated browser sandbox session (`member`+, out-of-process `gVisor`/`Kata`/`Firecracker` required for execution)
- `GET /v1/inference/engines`, `/v1/inference/usage` — inference engine status and token usage (`read_only`+)
- `GET /v1/cluster/ha/status` — `scheduler_leader` lease, fencing token, and active replicas (`read_only`+)
- `GET /v1/security/audit-logs`, `/v1/security/audit-logs/verify` — audit logs and tamper-evident hash chain verification

## Temporal timers

Install `temporalio==1.35.0` in the control-plane environment and point the API and worker at a trusted, private Temporal service. Set `FERELD_TEMPORAL_ADDRESS` on both processes. The optional `FERELD_TEMPORAL_NAMESPACE` and `FERELD_TEMPORAL_TASK_QUEUE` settings default to `default` and `fereld-workflows`. The transport currently connects without client TLS configuration. Keep it within the operator's trusted network boundary.

Run the worker with `python -m control_plane.temporal_workflows`. Submit this request body to `POST /v1/workflows/dag` using the platform root key.

```json
{
  "use_temporal": true,
  "workflow_name": "maintenance-delay",
  "steps": [{"action": "sleep", "seconds": 5}]
}
```

The API accepts 1–100 sequential timers of 1–86,400 seconds each. Use the returned ID with `GET /v1/workflows/temporal/{workflow_id}` or `POST /v1/workflows/temporal/{workflow_id}/cancel`. These operations require platform root, the owning organization, and the namespace recorded at submission. Shut down existing workers running the prior activity implementation before deploying this revision. Reconcile existing runs and SkyPilot clusters through the operators' provider tooling.

SkyPilot status and teardown require platform root and a recorded cluster. Paid launches additionally require the server-side `FERELD_ALLOW_CLOUD_PROVISION=1` opt-in. The catalog estimate is indicative. Review the live provider price before enabling launches. Worker enrollment onto provisioned clusters remains unqualified.
