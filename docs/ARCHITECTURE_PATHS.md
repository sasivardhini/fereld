# Execution paths and duplicates

Audit of operations that have more than one implementation. Line numbers refer to the `qual/audit` branch, 2026-12-18. "Canonical" is the path new work should use. Nothing listed as a follow-up has been refactored.

## Summary

| Operation | Implementations | Canonical | Status of the others |
| --- | --- | --- | --- |
| Task queue and claiming | `DurableScheduler` and the in-memory `SystemState.pending_queue` | `DurableScheduler` | The in-memory queue is a mirror. Follow-up |
| Task dispatch (`RUN_TASK`) | Six send sites | `SystemState.dispatch_next_pending` | Five other payload builders. Follow-up |
| Periodic scheduling loop | `CronScheduler._loop` | Only one | Not a duplicate scheduler. It also runs lease reclaim and backups |
| Workflows | Three engines | Depends on use | All reachable. Follow-up to document or merge |
| Dashboard | `/dashboard` HTML and `/app` React SPA | `/app` (React, tested by Playwright) | `/dashboard` still served and linked from the README. Follow-up |
| OpenAI-compatible chat | `/v1/chat/completions` and `/v1/inference/chat/completions` | Neither yet | Different backends and billing. Follow-up |
| Database access | `db_backend.py` and `postgres.py` | `db_backend.py` | `postgres.py` removed (dead) |
| OIDC token check | `oidc.py` and `enterprise_auth.py` | `oidc.py` | `enterprise_auth.py` used only by tests and the CI coverage list. Follow-up |
| Environment diagnostics | `scripts/doctor.py` and `sdk/fereld/doctor.py` | `sdk/fereld/doctor.py` | Byte-identical copy. Follow-up |
| Deploy and rollback | Three hosting paths | Depends on use | Separate products with separate state. Documented |
| Backups | Four mechanisms | Depends on what is backed up | Different targets. Documented |

## Task queue and dispatch

- `control_plane/durable_scheduler.py:155` `DurableScheduler` stores the task queue in the database: `enqueue_task` (:329), `claim_next_task_for_worker` (:537), `complete_task_attempt` (:789), `fail_task_attempt` (:858), `reclaim_expired_leases` (:990). This is the canonical queue, and it fences with `SKIP LOCKED`.
- `control_plane/state.py:103` `SystemState` keeps `tasks` and `pending_queue` in memory beside the database. `dispatch_next_pending` (:405) re-enqueues any in-memory `QUEUED` task (:413), then claims through `DurableScheduler`. Tasks are appended to `pending_queue` at `state.py:176, 254, 665`, `scheduler.py:255` and `routes/tasks.py:184, 267, 411`.
- `RUN_TASK` payloads are built separately at:
  - `state.py:455`, the queued dispatch path
  - `routes/tasks.py:227`, an immediate claim with `target_task_id` (:189) on submit
  - `scheduler.py:379`, cron triggers
  - `routes/web_endpoints.py:227, 411`, web and ASGI requests
  - `routes/openai.py:245`, the LLM gateway

  The fields sent differ between sites, so a new task field has to be added six times.
- Follow-up: one `build_run_task_payload(task)` helper, and drop `pending_queue` in favour of the database queue.

## Scheduling loop

`control_plane/scheduler.py:141` `CronScheduler` is the only background loop (`_loop`, :205). Despite its name it also reclaims expired leases (:246), enforces deadlines (:263), dispatches pending tasks (:274), reaps sandboxes (:187) and writes scheduled backups (:312). There is one scheduler, not two: `durable_scheduler.py` is the queue it drives. Follow-up: rename it or split the cron part out.

## Workflows

| Path | Code | Engine |
| --- | --- | --- |
| `POST /v1/workflows` and the step, complete and recover routes | `routes/workflows.py:28-98`, `Database.save_workflow` | Step records written by the SDK `fereld.Workflow` (`sdk/fereld/workflow.py:51`) |
| `POST /v1/workflows/dag` | `routes/platform.py:197`, `PersistentWorkflowEngine` (`durable_scheduler.py:1366`) | Server-side DAG with step claiming |
| `POST /v1/workflows/dag` with `use_temporal: true` | `routes/platform.py:197`, `control_plane/temporal_workflows.py` | Temporal timers only |

The first two record overlapping workflow state in different tables. Follow-up: decide which DAG model the SDK targets.

## Dashboard

- `control_plane/routes/dashboard.py:102-104` serves a server-rendered HTML page at `/` and `/dashboard`. The README and `fereld setup` output link to it.
- `control_plane/main.py:156-170` serves the built React SPA (`dashboard-ui/`) at `/app` and `/assets`. CI builds it and runs Playwright against it.
- Follow-up: pick one. If `/app` is canonical, redirect `/dashboard` to it and update the README and setup output.

## OpenAI-compatible chat completions

- `control_plane/routes/openai.py:274` `POST /v1/chat/completions` runs a registered LLM function as a task on a worker (`RUN_TASK`, :245) and debits the wallet (:328).
- `control_plane/routes/platform.py:87` `POST /v1/inference/chat/completions` forwards to an external Ollama, llama.cpp, vLLM or SGLang server through `InferenceEngineAdapter` (`agent_platform.py:456`). It records token usage but does not debit the wallet.
- These are two different products under similar names, and only one is billed. Follow-up: document both on one page and decide whether forwarding should be billed.

## Database backends

- `control_plane/db_backend.py:222` `get_db` and `db_transaction` (:241) are the canonical SQLite and PostgreSQL abstraction. Everything in `control_plane/` uses them.
- `control_plane/postgres.py` was a separate psycopg cursor adapter. Nothing in `control_plane/`, `agent/`, `sdk/`, `scripts/`, `tests/`, CI or packaging imported it. **Removed in this audit**, and the full test suite stayed green.
- `scripts/migrate_sqlite_to_postgres.py` is a one-way offline migration tool, not a backend.

## Authentication

- `control_plane/oidc.py:38` `verify_oidc_jwt` is the verifier that `auth.py:85` calls.
- `control_plane/enterprise_auth.py:21` holds a second `verify_oidc_jwt` and an `OpenBaoClient` (:75). Nothing in the runtime imports it. Only `tests/test_enterprise_and_scale.py:21`, `tests/test_tenancy_and_approvals.py:253` and the CI lint and coverage lists (`ci.yml:43, 59`) refer to it.
- Follow-up: remove it with its tests and CI entries, or move `OpenBaoClient` to a module the runtime uses. Not removed here because tests and CI reference it.

## Diagnostics

`scripts/doctor.py` and `sdk/fereld/doctor.py` are byte-identical. `install.sh:67, 83` and `tests/test_install_tooling_and_manifest.py:18` use the script, and `fereld doctor` uses the package module. Follow-up: make `scripts/doctor.py` a thin wrapper that imports `fereld.doctor`. Left alone here because `sdk/fereld/doctor.py` is being changed in parallel work.

## Deploy and rollback

| Path | Code | State |
| --- | --- | --- |
| Image apps through the API | `control_plane/hosting.py:686` `deploy_app`, `:858` `rollback_app` (digest-pinned) | Control-plane database |
| `fereld.yaml` stacks | `control_plane/manifest.py:1445` `reconcile_manifest`, `:1858` `rollback_manifest`, `:1926` `teardown_manifest` | Control-plane database |
| `fereld host` Compose and Git releases | `sdk/fereld/hosting.py`, `sdk/fereld/releases.py:137` `run_release` | Local state directory (`~/.local/state/fereld/hosting`) |

These are three separate products with separate state, so they are not dead code. They do share concepts such as rollback and managed databases without sharing code. Follow-up: say in user docs which one to choose. This audit already fixed the README claim that conflated them.

## Backups

| Target | Code |
| --- | --- |
| Control-plane SQLite (offline copy) | `scripts/backup_sqlite.py:11` |
| Control-plane SQLite or PostgreSQL (scheduled and API) | `DurableScheduler.backup_database` (`durable_scheduler.py:1292`), `restore_database` (:1335) |
| Control-plane PostgreSQL point-in-time recovery | `scripts/postgres_pitr.py` |
| Hosted app databases and volumes | `sdk/fereld/dbrecovery.py:299-561`, `sdk/fereld/recovery.py` |

The first two overlap for SQLite. Follow-up: have `scripts/backup_sqlite.py` call `DurableScheduler.backup_database`, or document why the offline copy is separate.
