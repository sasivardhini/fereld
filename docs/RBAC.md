# Fereld RBAC matrix

Generated from the control plane's routes (`control_plane/main.py` and every router in `control_plane/routes/`) and confirmed by real requests: each route was called with every role against a running control plane, and each role got exactly what the table says (see `reports/fereld-maturity/evidence/security.md`, item F13.3). Regenerate it whenever a route or its auth dependency changes.

## Roles

| Role | Credential | Rank | Notes |
|---|---|---|---|
| `read_only` (alias `viewer`) | API key or OIDC JWT | 1 | Reads org-scoped status, logs and metadata. Never reads secret values. |
| `agent` | API key with role `agent` | 2 | Read-only access, plus only the routes marked *agent ok* (approval requests, deploy/rollback, manifest apply/drift). |
| `member` (alias `developer`) | API key or OIDC JWT | 2 | Runs tasks, deploys, manages its org's secrets, volumes, stores and workflows. |
| `admin` | API key or OIDC JWT | 3 | Org administrator: keys in its own org, budgets, approvals, app teardown. Cannot touch platform-wide operations. |
| `root` | `FERELD_API_KEY` | - | Platform operator: everything, across all orgs. Only credential for platform-wide operations. |
| worker | `FERELD_CLUSTER_TOKEN` or an enrolled `fereld_wrk_` credential | - | Only `/ws/worker`. No API key of any role is accepted there. |

All non-root roles are confined to their own organization by ownership checks inside the handlers; a 403/404 from an ownership check is not an RBAC denial.

`yes` = allowed, `-` = denied (401 without a credential, 403 with an insufficient one). "Restriction" lists checks made inside the handler.

## HTTP routes

| Method | Path | Min role | read_only | agent | member | admin | root | Restriction |
|---|---|---|---|---|---|---|---|---|
| GET | `/api/status` | read_only | yes | yes | yes | yes | yes | root sees cluster-wide data |
| POST | `/v1/tasks` | member | - | - | yes | yes | yes |  |
| GET | `/api/ps` | read_only | yes | yes | yes | yes | yes |  |
| GET | `/v1/tasks/{task_id}/logs` | read_only | yes | yes | yes | yes | yes |  |
| POST | `/v1/tasks/{task_id}/cancel` | member | - | - | yes | yes | yes |  |
| GET | `/v1/tasks/dlq` | read_only | yes | yes | yes | yes | yes |  |
| POST | `/v1/tasks/dlq/{task_id}/requeue` | member | - | - | yes | yes | yes |  |
| GET | `/v1/tasks/{task_id}` | read_only | yes | yes | yes | yes | yes |  |
| GET | `/v1/tasks/{task_id}/debug` | read_only | yes | yes | yes | yes | yes |  |
| POST | `/v1/tasks/{task_id}/debug/eval` | member | - | - | yes | yes | yes |  |
| POST | `/v1/tasks/{task_id}/debug/release` | member | - | - | yes | yes | yes |  |
| POST | `/v1/web/register` | member | - | - | yes | yes | yes |  |
| GET | `/v1/web/list` | read_only | yes | yes | yes | yes | yes |  |
| POST | `/v1/cron/register` | member | - | - | yes | yes | yes |  |
| GET | `/v1/cron/list` | read_only | yes | yes | yes | yes | yes |  |
| DELETE | `/v1/cron/{app_name}/{function_name}` | member | - | - | yes | yes | yes |  |
| GET | `/v1/stores/dict/{dict_name}/{key}` | read_only | yes | yes | yes | yes | yes | also task store token |
| PUT | `/v1/stores/dict/{dict_name}/{key}` | member | - | - | yes | yes | yes | also task store token |
| DELETE | `/v1/stores/dict/{dict_name}/{key}` | member | - | - | yes | yes | yes | also task store token |
| GET | `/v1/stores/dict/{dict_name}` | read_only | yes | yes | yes | yes | yes | also task store token |
| POST | `/v1/stores/queue/{queue_name}/put` | member | - | - | yes | yes | yes | also task store token |
| POST | `/v1/stores/queue/{queue_name}/pop` | member | - | - | yes | yes | yes | also task store token |
| GET | `/v1/stores/queue/{queue_name}/size` | read_only | yes | yes | yes | yes | yes | also task store token |
| POST | `/v1/secrets` | member | - | - | yes | yes | yes |  |
| GET | `/v1/secrets` | read_only | yes | yes | yes | yes | yes |  |
| GET | `/v1/secrets/{name}` | member | - | - | yes | yes | yes |  |
| DELETE | `/v1/secrets/{name}` | member | - | - | yes | yes | yes |  |
| GET | `/v1/volumes/{name}/ls` | read_only | yes | yes | yes | yes | yes |  |
| POST | `/v1/volumes/{name}/upload` | member | - | - | yes | yes | yes |  |
| GET | `/v1/volumes/{name}/download` | read_only | yes | yes | yes | yes | yes |  |
| DELETE | `/v1/volumes/{name}/file` | member | - | - | yes | yes | yes |  |
| GET | `/v1/apps` | read_only | yes | yes | yes | yes | yes |  |
| DELETE | `/v1/apps/{app_name}` | admin | - | - | - | yes | yes |  |
| POST | `/v1/apps/{app_name}/stop` | admin | - | - | - | yes | yes |  |
| GET | `/v1/orgs` | read_only | yes | yes | yes | yes | yes | non-root: own org only |
| POST | `/v1/orgs` | admin | - | - | - | - | yes | root operator only |
| GET | `/v1/keys` | read_only | yes | yes | yes | yes | yes | non-root: own org only |
| POST | `/v1/keys` | admin | - | - | - | yes | yes | non-root admin: own org only |
| DELETE | `/v1/keys/{key_id}` | admin | - | - | - | yes | yes | non-root admin: own org's keys only |
| GET | `/v1/telemetry/usage` | read_only | yes | yes | yes | yes | yes | root sees all orgs |
| POST | `/v1/workflows` | member | - | - | yes | yes | yes |  |
| PATCH | `/v1/workflows/{workflow_id}/steps/{step_name}` | member | - | - | yes | yes | yes |  |
| PATCH | `/v1/workflows/{workflow_id}/complete` | member | - | - | yes | yes | yes |  |
| GET | `/v1/workflows/{workflow_id}` | member | - | - | yes | yes | yes |  |
| POST | `/v1/workflows/{workflow_id}/recover` | member | - | - | yes | yes | yes |  |
| GET | `/v1/workflows` | member | - | - | yes | yes | yes |  |
| GET | `/v1/autoscaler/status` | read_only | yes | yes | yes | yes | yes |  |
| POST | `/v1/autoscaler/check` | admin | - | - | - | - | yes | root operator only |
| POST | `/v1/autoscaler/config` | admin | - | - | - | - | yes | root operator only |
| POST | `/v1/artifacts/register` | member | - | - | yes | yes | yes |  |
| GET | `/v1/artifacts/blobs/{sha256}/check` | read_only | yes | yes | yes | yes | yes |  |
| POST | `/v1/artifacts/blobs/{sha256}` | member | - | - | yes | yes | yes |  |
| GET | `/v1/artifacts/blobs/{sha256}` | read_only | yes | yes | yes | yes | yes |  |
| GET | `/v1/artifacts/list` | read_only | yes | yes | yes | yes | yes |  |
| GET | `/v1/artifacts` | read_only | yes | yes | yes | yes | yes |  |
| GET | `/v1/artifacts/{name}` | read_only | yes | yes | yes | yes | yes |  |
| GET | `/v1/artifacts/{name}/{version}` | read_only | yes | yes | yes | yes | yes |  |
| DELETE | `/v1/artifacts/{name}/{version}` | member | - | - | yes | yes | yes |  |
| GET | `/v1/cluster/ha/status` | read_only | yes | yes | yes | yes | yes |  |
| POST | `/v1/cluster/ha/heartbeat` | admin | - | - | - | - | yes | root operator only |
| POST | `/v1/cluster/ha/transfer` | admin | - | - | - | - | yes | root operator only |
| POST | `/v1/cluster/ha/elect` | admin | - | - | - | - | yes | root operator only |
| GET | `/v1/billing/wallet` | read_only | yes | yes | yes | yes | yes |  |
| POST | `/v1/billing/topup` | admin | - | - | - | - | yes | root operator only |
| GET | `/v1/billing/transactions` | read_only | yes | yes | yes | yes | yes |  |
| GET | `/v1/billing/export` | read_only | yes | yes | yes | yes | yes |  |
| POST | `/v1/billing/reconcile` | admin | - | - | - | - | yes | root operator only |
| POST | `/v1/billing/budget` | admin | - | - | - | yes | yes |  |
| GET | `/v1/billing/budget` | read_only | yes | yes | yes | yes | yes |  |
| GET | `/v1/billing/cost-allocation` | read_only | yes | yes | yes | yes | yes |  |
| POST | `/v1/billing/checkout-binding` | admin | - | - | - | yes | yes |  |
| GET | `/v1/models` | read_only | yes | yes | yes | yes | yes |  |
| GET | `/v1/models/{model_id:path}` | read_only | yes | yes | yes | yes | yes |  |
| POST | `/v1/llm/register` | member | - | - | yes | yes | yes |  |
| POST | `/v1/chat/completions` | member | - | - | yes | yes | yes |  |
| POST | `/v1/sandboxes` | member | - | - | yes | yes | yes |  |
| GET | `/v1/sandboxes` | read_only | yes | yes | yes | yes | yes |  |
| GET | `/v1/sandboxes/{sandbox_id}` | read_only | yes | yes | yes | yes | yes |  |
| POST | `/v1/sandboxes/{sandbox_id}/exec` | member | - | - | yes | yes | yes |  |
| POST | `/v1/sandboxes/{sandbox_id}/terminate` | member | - | - | yes | yes | yes |  |
| POST | `/v1/lora/register` | member | - | - | yes | yes | yes |  |
| GET | `/v1/lora` | read_only | yes | yes | yes | yes | yes |  |
| GET | `/v1/lora/{adapter_id}` | read_only | yes | yes | yes | yes | yes |  |
| POST | `/v1/domains` | member | - | - | yes | yes | yes |  |
| POST | `/v1/domains/{domain}/challenge` | member | - | - | yes | yes | yes |  |
| POST | `/v1/domains/{domain}/renew` | member | - | - | yes | yes | yes |  |
| GET | `/v1/domains/{domain}/cert` | member | - | - | yes | yes | yes |  |
| GET | `/v1/domains` | member | - | - | yes | yes | yes |  |
| DELETE | `/v1/domains/{domain}` | member | - | - | yes | yes | yes |  |
| GET | `/v1/security/audit-logs` | read_only | yes | yes | yes | yes | yes |  |
| GET | `/v1/security/audit-logs/verify` | admin | - | - | - | yes | yes |  |
| POST | `/v1/security/workers/enroll-token` | admin | - | - | - | - | yes | root operator only |
| POST | `/v1/security/workers/enroll-token/revoke` | admin | - | - | - | - | yes | root operator only |
| POST | `/v1/security/workers/{worker_id}/revoke` | admin | - | - | - | - | yes | root operator only |
| POST | `/v1/hosting/projects` | member | - | - | yes | yes | yes |  |
| POST | `/v1/hosting/environments` | member | - | - | yes | yes | yes |  |
| POST | `/v1/hosting/apps` | member | - | - | yes | yes | yes |  |
| POST | `/v1/hosting/apps/{app_id}/deploy` | member | - | yes | yes | yes | yes | agent ok |
| POST | `/v1/hosting/apps/{app_id}/rollback` | member | - | yes | yes | yes | yes | agent ok |
| GET | `/v1/hosting/templates` | read_only | yes | yes | yes | yes | yes |  |
| GET | `/v1/hosting/stacks` | read_only | yes | yes | yes | yes | yes |  |
| GET | `/v1/hosting/apps/{app_id}/deployments` | read_only | yes | yes | yes | yes | yes |  |
| POST | `/v1/hosting/services` | member | - | - | yes | yes | yes |  |
| GET | `/v1/hosting/services/{service_id}/connection` | member | - | - | yes | yes | yes |  |
| GET | `/v1/hosting/discovery/{service_name}` | read_only | yes | yes | yes | yes | yes |  |
| GET | `/v1/hosting/networking/gateway-config` | read_only | yes | yes | yes | yes | yes |  |
| POST | `/v1/hosting/manifests/apply` | member | - | yes | yes | yes | yes | agent ok |
| GET | `/v1/hosting/manifests/{name}/drift` | read_only | yes | yes | yes | yes | yes | agent ok |
| POST | `/v1/hosting/manifests/drift` | read_only | yes | yes | yes | yes | yes | agent ok |
| POST | `/v1/hosting/manifests/{name}/rollback` | member | - | - | yes | yes | yes |  |
| DELETE | `/v1/hosting/manifests/{name}` | admin | - | - | - | yes | yes |  |
| GET | `/v1/hosting/manifests/{name}/services/{service}/connection` | member | - | - | yes | yes | yes |  |
| GET | `/v1/gpus` | read_only | yes | yes | yes | yes | yes | root only with `worker_id`; others see name/VRAM/MIG only |
| POST | `/v1/cloud/plan` | admin | - | - | - | yes | yes |  |
| GET | `/v1/inference/usage` | read_only | yes | yes | yes | yes | yes |  |
| GET | `/v1/inference/engines` | read_only | yes | yes | yes | yes | yes |  |
| POST | `/v1/inference/chat/completions` | member | - | - | yes | yes | yes |  |
| POST | `/v1/agents/workspaces` | member | - | - | yes | yes | yes |  |
| POST | `/v1/agents/workspaces/{workspace_id}/checkpoint` | member | - | - | yes | yes | yes |  |
| POST | `/v1/agents/workspaces/{workspace_id}/pause` | member | - | - | yes | yes | yes |  |
| POST | `/v1/agents/workspaces/{workspace_id}/resume` | member | - | - | yes | yes | yes |  |
| POST | `/v1/agents/approvals` | member | - | yes | yes | yes | yes | agent ok |
| POST | `/v1/agents/approvals/{gate_id}/resolve` | admin | - | - | - | yes | yes | own org's gates only |
| POST | `/v1/agents/approvals/{gate_id}/consume` | member | - | - | yes | yes | yes |  |
| GET | `/v1/ops/diagnostics` | admin | - | - | - | - | yes | root operator only |
| POST | `/v1/workflows/dag` | member | - | - | yes | yes | yes | root only when `use_temporal`/`require_temporal` |
| GET | `/v1/workflows/dag/{run_id}` | viewer | yes | yes | yes | yes | yes |  |
| GET | `/v1/workflows/temporal/{workflow_id}` | read_only | - | - | - | - | yes | root operator only |
| POST | `/v1/workflows/temporal/{workflow_id}/cancel` | member | - | - | - | - | yes | root operator only |
| POST | `/v1/gpu/skypilot/launch` | admin | - | - | - | - | yes | root operator only |
| GET | `/v1/gpu/skypilot/{cluster_name}/status` | read_only | - | - | - | - | yes | root operator only |
| POST | `/v1/gpu/skypilot/{cluster_name}/terminate` | admin | - | - | - | - | yes | root operator only |
| POST | `/v1/agents/browser/session` | member | - | - | yes | yes | yes |  |
| POST | `/v1/cluster/ha/drain` | admin | - | - | - | - | yes | root operator only |

## WebSocket routes

| Path | anon | read_only | agent | member | admin | root | worker credential |
|---|---|---|---|---|---|---|---|
| `/ws/shell` | - | - | - | yes | yes | yes | n/a |
| `/v1/tasks/{task_id}/stream` | - | yes | yes | yes | yes | yes | n/a |
| `/ws/worker` | - | - | - | - | - | - | yes |

`/web/{app}/{function}` WebSockets follow the endpoint's own `auth` flag (member token when set).

## Routes without an API credential

| Method | Path | Protection |
|---|---|---|
| GET | `/health/live` | liveness |
| GET | `/health/ready` | readiness |
| GET | `/dashboard` | static HTML; data comes from authenticated `/api/status` |
| GET | `/` | static HTML |
| DELETE | `/web/{app_name}/{function_name}/{subpath:path}` | endpoint's own `auth` flag (member token when set) |
| GET | `/web/{app_name}/{function_name}/{subpath:path}` | endpoint's own `auth` flag (member token when set) |
| DELETE | `/web/{app_name}/{function_name}` | endpoint's own `auth` flag (member token when set) |
| GET | `/web/{app_name}/{function_name}` | endpoint's own `auth` flag (member token when set) |
| GET | `/metrics` | Prometheus counts only (task status counts, worker region/8-char id prefix); no credentials or secret values (verified, F13.5). Restrict at the network edge if worker ids are sensitive. |
| POST | `/v1/billing/webhook/stripe` | Stripe signature (`FERELD_STRIPE_WEBHOOK_SECRET`) |
| GET | `/.well-known/acme-challenge/{token}` | public by protocol |
| POST | `/v1/security/workers/enroll` | single-use, expiring enrollment token issued by root |
| POST | `/v1/hosting/webhooks/github` | HMAC webhook signature |
| POST | `/v1/hosting/webhooks/gitlab` | webhook secret token |
| GET | `/app` | static SPA |
