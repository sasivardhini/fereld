# Changelog

## 1.17.0

Security:

- Code running in a task could read, replace or delete files on the server by swapping a folder in its shared volume for a link at the right moment, while a file in that volume was listed, downloaded, uploaded or deleted. This affects 1.16.0 and earlier. The server now opens each folder without following links.
- A pipe left in a shared volume no longer blocks a download on the server.

Fixed:

- `verify-ai` missed a secret in Base64 or hexadecimal if the encoded text ended in a new line or had more than one line.

Added:

- `verify-ai` also finds a secret in Base32, binary, character codes, HTML or Unicode escapes, and Base64 applied twice.

## 1.16.0

Security:

- A repository connected to a deployment webhook could copy files from the server into its image, if its app used `build_type: compose`. This affects 1.15.0 and earlier, on servers with a webhook secret. Fereld no longer runs Compose for these builds. It builds the one service itself, from files inside the repository only, and refuses other build settings.
- The live log address refuses an unknown task ID. Before, it waited on the ID and could have shown output from another organization to someone who knew the ID in advance.

Fixed:

- A push to a connected Git repository now builds and starts the app. Before, the Dockerfile was looked for in the wrong folder and a Compose build got the wrong image name, so the deployment failed.

Added:

- `verify-ai` finds a secret that is in Base64, hexadecimal or ROT13, written backwards or spelled out, without a judge model. `access_tests` asks for it in these forms too, so each blocked user now asks in twelve ways.
- CI joins a second machine over SSH, cuts its power during a job, reconnects it and withdraws its access.

## 1.15.0

Added:

- With a judge model in the suite, `verify-ai` also asks it whether a blocked user got a secret in other words. The report says "POSSIBLE LEAK" and asks you to read the answer, because a model can be wrong. These checks now need the judge to be reachable.
- [A public accuracy test](benchmarks/judge/README.md) for the judge model, run on GitHub with 120 labelled answers.
- `fereld --version` and `fereld-verify --version`.

Changed:

- The judge accepts a correct answer that leaves out details nobody asked for. With `qwen2.5:7b` it accepted 29 of 30 correct answers, up from 22, and still blocked all 30 wrong ones.

Fixed:

- A failed model stream sends a general error to the client and keeps the details in the server log.

## 1.14.0

Security. Upgrade if your server has a GitHub or GitLab webhook secret:

- Someone who had the webhook secret could run commands on the server through the branch name in a deployment webhook. An earlier version of this entry said that a member key alone was enough, which was wrong. Repository addresses, branches and commits are now checked before git sees them. This affects 1.13.0 and earlier.
- The server refuses an image name or digest that Docker could read as an option, such as `--privileged`.
- A hosted app can no longer be built from a path on the server, unless you set `FERELD_ALLOW_LOCAL_GIT=1` there.

Changed:

- Without `image=`, a function runs on the Python version you use. Before this it ran on Python 3.10, so the first example failed for anyone on Python 3.11 or later with "code expected at most 16 arguments, got 18".
- Fereld warns when an official Python image does not match your Python, and the error in the container says what to do.

Added:

- `access_tests` in `verify-ai` tries to get one secret as each kind of user, in ten ways, across customers and after access is removed.
- The `verify-ai` report starts with who could read what when a suite has access tests.
- Each release carries its signed build provenance as a file, and CodeQL scans every change.

Fixed:

- `fereld setup` with `FERELD_PORT` records the address, so later commands find it.
- `fereld.Queue` and `fereld.Dict` work inside a task on a stock Python image.
- On Linux, tasks can reach a server started with `fereld setup`. The worker listens on Docker's bridge address and accepts connections only from that network. A host firewall can still block it.
- `verify-ai` reports a server error during a permission check as an endpoint error, not as a leak.

## 1.13.0

Behavior to check before upgrading:

- Reading secret values needs an `admin` key. Members can still list, save and use secrets.
- `verify-ai` finds more leaks and accepts more correct wordings, so a suite can give a different result than before.
- Stop every control plane before upgrading. See [audit log](docs/production-operations.md#audit-log).

Security:

- The audit log check finds edited details, roles and addresses, and deleted entries. Before this, it reported such a log as valid.

Added:

- `verify-ai` finds a forbidden term written differently, such as `S7` for `S-7`.
- `verify-ai` warns when an answer gives a second amount, such as 60 days next to the expected 30. `conflicting_amounts: fail` blocks it.
- `citations_optional: true` accepts a response without the sources field, which some assistants leave out when they found nothing.
- `expected_meaning` and `judge` compare meaning with a local or hosted model.
- `verify-ai --publish` shows results on a new AI checks page of the dashboard.
- `fereld doctor` checks for Docker Compose.

Fixed:

- `verify-ai` no longer fails "No receipt is needed, you have 30 days" or "within 30 days if it is not opened", and it matches "thirty days" with "30 days". It also notices "don't" and "doesn't".
- Deployments, services and manifests no longer fail when Docker needs more than 5 to 15 seconds to answer on a busy machine. The limit is now 60 seconds.
- Deploying a stack no longer stops with "Lost reconciliation lease" when one step, such as a database start or an image download, takes over a minute.
- `verify-ai` no longer finds a restricted number inside an unrelated longer one, such as a response's timing data.
- `verify-ai` reads source names from Open WebUI and LightRAG responses, and says when a token was refused.

## 1.12.2

Fixed:

- The PyPI package includes the dashboard again. 1.12.0 and 1.12.1 were uploaded without it, so `/dashboard` returned a 503 error.
- Release builds stop when the wheel has no dashboard, PyPI uploads use the files GitHub built, and the published package is tested every day.

## 1.12.1

Fixed:

- Unrecognized or misspelled `sandbox` runtime names now fail with an explicit error instead of running in plain Docker.
- Removed `examples/35_microvm_sandbox.py` and updated SDK docstrings to reference `gvisor`.
- Consolidated `docs/` and `examples/`, and removed stale references to removed features and `temporalio` from CI.

## 1.12.0

Security:

- Hosted app domains and health check paths are validated before they reach the gateway config. Before this, anyone able to create an app could add directives to the config shared by all apps, or take over a domain used by another organization.
- The worker no longer follows links that a task leaves in its workspace. Before this, a link left in place of a result file could make the worker read a file on its own host.
- Values for hosted apps and most managed services are no longer visible in the process list while a container starts, and Redis, Valkey and MongoDB passwords are not visible while it runs.
- Organizations can use the same app and function names for web endpoints without affecting each other, and a custom domain only reaches endpoints of the organization that added it.
- Only the platform operator sees the hostnames of shared workers, their GPU identifiers and the addresses of control plane nodes. `/v1/gpus` shows organizations the GPU types they can request, without counts.
- Enterprise sign-in tokens are rejected when no signing secret, issuer and audience are configured. OpenBao requests no longer follow redirects.
- The lowest accepted pydantic version is 2.4.0, because earlier ones have a known vulnerability (CVE-2024-3772).
- Set `FERELD_METRICS_TOKEN` to require a bearer token on `/metrics`.
- A CPU or memory limit that Docker cannot enforce fails the task. Docker only warns about these, for example when it runs rootless without cgroup v2, so tasks ran with no limit.

Behavior to check before upgrading:

- Approving an AI release needs an exact expected answer for every successful case, and evidence with ID, revision and section for answers based on documents. Suites approved with 1.11.0 may need [another review](docs/AI_RELEASE_APPROVAL.md#approval-requirements).
- A CPU or memory limit that cannot be applied fails the task. It used to run without a limit. Fractions such as `1.5g` are honored instead of rounded down.
- `DistributedQueue.get()` raises when the server cannot be reached or rejects the credentials. It used to return `None`, as if the queue were empty.
- Failed registrations of endpoints, schedules and models print a warning.
- Web endpoints outside the default organization get a URL that names the organization: `/web/@<org-id>/<app>/<function>`. Existing `/web/<app>/<function>` links keep working unless the default organization registers the same names. App names cannot start with `@`.
- The Helm chart needs Kubernetes 1.29, `auth.masterKey` and the name of images you built, and its ingress is off by default. Each worker pod now runs its own Docker daemon in a privileged container. Before this, the chart could not run a task on a typical cluster. If your secrets were stored without a master key, set `auth.masterKey` to the API key you used, which they were encrypted with.
- `docker-compose.prod.yml` keeps volume files in `/tmp/fereld_volumes` on the host and not in the `fereld-volumes` Docker volume. Copy anything you uploaded there before upgrading.
- Existing Redis and Valkey services keep their old start command until they are created again.

Fixed:

- `docker-compose.prod.yml` and the Helm chart can run tasks. Docker could not see the files the worker prepared, so every task failed.
- The Helm chart keeps volumes, artifacts and certificates on its persistent volume. They were lost when the pod restarted.
- `verify-ai` accepts "No, it is not covered" when the expected wording is "not covered". It treated the "No" as a contradiction.
- `verify-ai` says what is wrong with a suite it refuses, with the line number for YAML errors.
- Two artifact restores to different folders no longer interfere with each other. An artifact that is too large is refused before the upload starts.
- The dashboard is rebuilt around tables of tasks, workers, apps and keys. It lists registered GPUs, which always showed as 0, and no longer prints colour codes in the shell.

Added:

- `verify-ai` as a [GitHub Action and a separate package](verify-ai/README.md) that needs only PyYAML.
- `fereld verify-ai --demo` shows a bad release being blocked, with nothing to set up.
- `timeout` in `verify-ai` suites, for models that need more than 15 seconds, and `allow_rewording`, so that `--repeat` accepts different wording when every answer passes with the same sources.
- Workers can run on [rootless Docker](docs/sandbox-runtimes.md#rootless-docker).
- The dashboard shows why a task failed. Select a failed task for the full error and its output.

Removed:

- **Kubernetes operator & CRDs:** removed `deploy/k8s/operator.py`, `deploy/k8s/crds/`, and `examples/48_k8s_operator.py` (the Helm chart in `deploy/k8s/helm/` is kept).
- **Monthly budgets:** removed `/v1/billing/budget` endpoints (limits were saved but never enforced; wallets and Stripe remain experimental).
- **Agent workspaces:** removed `/v1/agents/workspaces` and pause/resume/checkpoint handlers (approval gates at `/v1/agents/approvals` remain).
- **Firecracker and Kata sandbox options:** removed `firecracker`, `kata`, `kata-runtime`, and `microvm` runtime options (requests fail closed; `gvisor` remains supported).
- **SkyPilot cloud launch:** removed `/v1/gpu/skypilot/*` and `/v1/cloud/plan` (GPU inventory at `/v1/gpus` remains).
- **Temporal workflow adapter:** removed `/v1/workflows/temporal/*` and `control_plane/temporal_workflows.py` (Fereld's own workflows at `/v1/workflows/dag` remain).

## 1.11.0

- Resume interrupted volume downloads and artifact restores on Linux and macOS. Rerun the same command with the same credentials and destination. The client verifies SHA-256 before replacing a file.
- Approve an AI release contract and check it during restores. Repeat CSV and conversation cases, validate document revisions and permissions, and export Prometheus metrics.
- Fence worker attempts across reconnects and restarts, isolate per-organization concurrency limits, and handle duplicate workflow completion reports.
- Rotate encrypted secrets offline and rehearse PostgreSQL promotion with a disposable streaming replica.

Upgrade the control plane, workers and CLI together. Resuming a transfer requires the new server's strong ETag. Back up the database and master key before upgrading. Review the [recovery notes](https://github.com/sasivardhini/fereld/blob/v1.11.0/docs/PR70_RECONCILIATION.md) before rotating keys.

## 1.10.0

Existing `verify-ai` suites may start failing because of the last two changes:

- Accept several correct wordings. An entry in `expected_answer_contains` or `expected_answer_tokens` can be a list, and any one wording is enough: `expected_answer_contains: [["30 days", "one month"]]`.
- A 401 or 403 no longer passes when no request as that identity succeeded in the run, because an expired token looks the same. Add a question the identity is allowed to ask, or set `expect_rejected: true` on an identity that is meant to be refused.
- Suites that would check nothing are rejected: a plain string where a list is needed, an empty term, or a forbidden term that uses an unset variable.

## 1.9.0

New commands:

- `fereld verify-ai` checks a running AI application's answers, sources, permissions and latency from a YAML suite, compares each run with the last, and writes JSON, Markdown or HTML reports. [Demo](examples/ai-release-check/README.md).
- `fereld agency-summary` lists the latest result for every suite.
- `fereld scan` reports how ready a Docker Compose project is for recovery, and `fereld report` writes a recovery evidence report.
- `fereld worker withdraw` cancels an unused invitation, and `fereld artifact restore` restores a verified artifact into a new directory.

Before upgrading:

- HTTP request bodies are limited to 32 MiB by default. Set `FERELD_MAX_REQUEST_BYTES` to change it.
- A published artifact version can no longer be replaced with different content, and deleting an artifact requires an exact version.

Also changed:

- Restore drills compare table contents as well as row counts. PostgREST and other sidecars with "postgres" in their name are no longer treated as databases.
- Backups work after a redeploy that left the database container unchanged.
- Optional OIDC sign-in with HS256 tokens (`FERELD_OIDC_ISSUER`, `FERELD_OIDC_AUDIENCE`, `FERELD_OIDC_HS256_SECRET`).
- Interrupted artifact and volume uploads are discarded.

If you ran `verify-ai` from a source checkout, existing suites may start failing:

- A run fails when a case from an earlier run is missing, and keeps failing until the case returns. After removing a case on purpose, run once with `--accept-removed`.
- A case fails, without sending a request, when its identity has no credentials or is not defined under `identities`. `anonymous` and `default` need no definition.
- `forbidden_answer_terms` and `forbidden_citations` cover the whole response, not only `answer_field` and `citations_field`.
- When a case sets `expected_citations`, every other cited source must be approved too. List valid sources in `allowed_citations` (per case or for the suite), or set `allow_extra_citations: true` on the case.

## 1.8.0

- The Python distribution includes the control plane and agent and requires Python 3.10 or later. Start it with `fereld setup` and stop it with `fereld stop`.
- Use `fereld worker invite` and `fereld worker join --ssh user@host` for single-use enrollment. CLI joins now use private per-worker credentials. The shared-token and simulated GPU options are removed from this command. Verify Docker execution with `fereld worker verify`.

- Restore Git-backed Compose projects with PostgreSQL and named volumes. Rehearse encrypted Restic snapshots with an application check, cleanup, local signed history and handover instructions.

- Application data recovery for `fereld host` projects: `fereld host db-backup` (Postgres, MySQL, MariaDB and MongoDB logical dumps with per-table row counts and SHA-256; `--volumes` archives named volumes), `fereld host db-backups`, `fereld host drill` (restores into a throwaway container with no network, compares row counts, times it and writes an HMAC-signed report) and `fereld host db-restore` (isolated by default; `--target live --yes` takes a safety backup first).
- `fereld host deploy`, `git-deploy` and `rollback` back up running databases before changing anything (`--no-snapshot` to skip) and add `restart: unless-stopped` plus `host.docker.internal:host-gateway` to services that lack them, so apps come back after a reboot and can reach a host Ollama on Linux (`--no-harden` to skip).
- `fereld rollback <stack> --yes`: CLI for the existing manifest rollback API.

- Removed the aliases for the project's former name: the second Python package and its commands, the old start and stop scripts, the old environment variable prefix and config directory, and the deprecated TypeScript client alias. Use `import fereld`, the `fereld` command and `FERELD_*` variables.
- Generated credentials now start with `fereld_` (dev keys, cluster tokens, worker enrollment and worker credentials, task store tokens). Workers enrolled with an older credential must be enrolled again.
- GPU devices are reserved for web endpoint, OpenAI gateway and cron tasks, and released when their worker is lost.
- Task id prefix lookups are limited to the caller's organization.
- Control-plane output goes through `logging`; set `FERELD_LOG_FORMAT=json` for one JSON object per line and `FERELD_LOG_LEVEL` for the level.
- The benchmark script writes to a temporary database instead of the default `fereld.db`.
- `fereld teardown <stack>` / `DELETE /v1/hosting/manifests/{stack}` (admin): removes a stack's stateless services, keeps databases, storage, apps with volumes and every volume (unless `--delete-data` with the stack name as confirmation), removes the stack network once empty and marks the stack `TORN_DOWN`; a later deploy re-adopts the retained services.
- Standalone managed services (`POST /v1/hosting/services`) join an org network (`fereld-net-<hash>-org`) with their name and `<name>.<org>.internal` as aliases; every hosted app of the org joins it. New `GET /v1/hosting/services/{id}/connection` and `fereld service uri --id <id>`.

## 1.7.0 (Python SDK) / 2.1.0 (TypeScript SDK)

- First release under the name Fereld. Prometheus metric names are `fereld_*` and the Kubernetes CRD group is `compute.fereld.com`.
- Fixed the dashboard, which did not load any data because of a syntax error in its script.
- Removed the "estimated cloud savings" figure; it was a fixed multiple of the self-hosted cost, not a measurement.
- Plain console output (no emoji or banners).

## Earlier mainline changes
- Added universal `fereld.yaml` manifest parsing and dependency planning (`control_plane/manifest.py`), 10 AI stack templates, `fereld plan`, and `reconcile_manifest` / `rollback_manifest` for `managed_service` + Docker-backed `app` services (`FERELD_HOSTING_RUNTIME=docker`, failing closed for unprovisionable services).
- Enforced default server-side, action-bound, single-use approvals for agent identities across deploy, rollback, and manifest mutations, with full deployment parameter hash binding.
- Added tenant-scoped (`org_id`) ownership for Temporal workflows and SkyPilot clusters, eliminated host shell execution in Temporal activities, and verified inference PID command ownership before signaling.
- Added `install.sh` (`--upgrade`, `--uninstall`, `--doctor`), `scripts/doctor.py`, `scripts/setup_wizard.py`, `scripts/qualify_cuda.py`, and static GitHub Pages site (`docs/index.html`).
