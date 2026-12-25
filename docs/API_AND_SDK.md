# API and SDK quick reference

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

- `GET /health/ready`: schema & database readiness check
- `GET /api/status`: cluster workers and recent task state (`read_only`+)
- `POST /v1/tasks`: submit remote function execution (`member`+)
- `POST /v1/hosting/projects`, `/environments`, `/apps`, `/apps/{app_id}/deploy`, `/apps/{app_id}/rollback`, `/services`: hosting lifecycle (`member`+)
- `GET /v1/hosting/services/{service_id}/connection`: a managed service's connection URI (`member`+, agent keys refused, audit-logged without the password)
- `POST /v1/hosting/manifests/apply`, `GET /v1/hosting/manifests/{stack}/drift`, `POST /v1/hosting/manifests/{stack}/rollback`, `GET /v1/hosting/manifests/{stack}/services/{service}/connection`: fereld.yaml stacks (`member`+)
- `DELETE /v1/hosting/manifests/{stack}`: tear a stack down, keeping databases and volumes unless `delete_data=true&confirm=<stack>` (`admin`, audit-logged)
- `POST /v1/workflows/dag`: run a persistent local DAG workflow (`member`+)
- `POST /v1/agents/browser/session`: isolated browser sandbox session (`member`+, out-of-process `gVisor` required for execution)
- `GET /v1/inference/engines`, `/v1/inference/usage`: inference engine status and token usage (`read_only`+)
- `GET /v1/cluster/ha/status`: `scheduler_leader` lease, fencing token, and active replicas (`read_only`+)
- `GET /v1/security/audit-logs`, `/v1/security/audit-logs/verify`: audit logs and tamper-evident hash chain verification
