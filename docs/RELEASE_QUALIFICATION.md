# OpenModal release qualification

The 13 December 2026 qualification pass used founder-owned hardware and incurred ₹0 in additional infrastructure expense. The repository remains private. Preview approval and deployment require the release gates below.


## Ordered execution plan

Only Phase 1 is active. Its exit gate requires the tenant authorization and runtime correctness review to close and the exact candidate revision to pass GitHub Actions. The local suite and critical-path coverage now pass on the verified revision below. Later phases are queued behind that gate. The prior local installation and benchmark measurements below remain historical evidence.

| Phase 1 requirement | Revision and implementation | Evidence and limits |
| --- | --- | --- |
| Reconcile PR #11 and eliminate Temporal host activities | `cf5b8895a28358092759b8d58c759e8eb4b6b9e4` in `control_plane/agent_platform.py`, `control_plane/temporal_workflows.py`, and `control_plane/routes/platform.py` | The branch implements the fix on the latest `main` and verifies local Temporal timer completion and cancellation. PR #11 is still open and conflicting on GitHub. |
| Agent and worker authority | `58dd986f1b35a3108751131138cabc4266b31ad5` in `control_plane/auth.py`, `control_plane/security.py`, `control_plane/migrations.py`, and the platform, security, hosting, and web endpoint routes | A live HTTP operator enrolled a worker. An organization administrator was denied enrollment-token creation. A scoped agent inspected cluster status and requested approval, while an unapproved hosting mutation was denied. Reviewed 77 mutation-capable or WebSocket route functions for their entry guards. That review alone does not certify all resource ownership and direct transport behavior. |
| Artifact tenant authorization | `70e6ee4c08b86a84f7bf3d66d3b92217cba60859` and `e5970ab6dd0624c64f93897c5911477dbe252542` in `control_plane/routes/artifacts.py`, `control_plane/database.py`, and `sdk/openmodal/artifact.py` | Two organizations used the same artifact name and digest against live PostgreSQL. The second organization could neither discover nor download the first upload. Registration required the second organization to upload the bytes and pass digest verification. The SDK constrains download destinations. |
| Honest workflow completion | `58dd986f1b35a3108751131138cabc4266b31ad5` in `control_plane/durable_scheduler.py`, `control_plane/routes/workflows.py`, and `sdk/openmodal/workflow.py` | PostgreSQL rejected completion of an unclaimed DAG step and completed the run after two concurrent completions of claimed steps. The SDK now propagates reporting failures. The client-run workflow API records SDK reports. This qualification does not cover server-side execution of arbitrary actions. |
| Inference process ownership | `58dd986f1b35a3108751131138cabc4266b31ad5` in `control_plane/agent_platform.py` | A real Ollama process passed occupied-port rejection, duplicate launch rejection, readiness inspection, and owned shutdown. Runtime management is local to the launching process. |
| Atomic GPU allocation | `58dd986f1b35a3108751131138cabc4266b31ad5` in `control_plane/gpu_manager.py` | Two concurrent PostgreSQL requests each asked for both inventory rows. One got both and the other got none. This covered database reservation only. Physical NVIDIA allocation and worker enforcement remain unqualified. |
| Workflow attempt fencing | `87cf1418e6ced7225da6d538621a9177206cb6bf` in `control_plane/durable_scheduler.py` | In PostgreSQL, claim a step as worker A, recover it, then claim it as worker B. A's success and failure reports were rejected. B's report completed the run. Recovery and terminal updates serialize on the same run row. |
| Worker mount and reuse boundary | `3247a414de1159554677b03a1a070a38ccfa2b5e` in `agent/worker.py` and `control_plane/scheduler.py` | Two SDK calls from one organization used the same warm Docker container. A second organization running the same app and function received a different container. A benign SDK file mount was readable in a fresh real container. Local archive mounts accept regular files and directories and use Python's data extraction filter. Shared-memory and snapshot isolation remain open. |
| Volume authorization | `0ef44a4e6a03cf7cef05a827f949a2b9a9bdb835` in `control_plane/volume_access.py`, task and endpoint routes, cron and queued dispatch, and `agent/worker.py` | The volume owner uploaded a file through the API and read it from its worker container. A different organization was denied both API access and task creation with the volume. A concurrent first claim in PostgreSQL admitted one owner. Local symlink paths that resolve outside the volume are rejected. Live S3 synchronization and hardening against concurrent filesystem path changes are unqualified. |
| Credential history | The redacted audit covered all fetched refs and PR #11 as of the initial Phase 1 history review. | Gitleaks 8.30.0 reported three Stripe-pattern matches for one fixture value in `tests/test_phase4_security.py` at `21753d6a92c521020bff3ffdb1314dcb47b1e636`. All three were in a storage-encryption test. No production credential was verified. |
| Local suite and live runtime qualification | `637220bab47143bde23f02404f022de1a3c1dd16` in `tests/test_phase2_9_13_14_gates.py` and `.github/workflows/ci.yml` | On Python 3.10.20 and 3.11.18, each run passed 153 checks with zero failures, zero skips and 90.74% coverage. The suite ran live Docker, PostgreSQL, the Playwright dashboard and a local Temporal server with SDK 1.35.0. The old assertions were updated to enforce the hardened behavior and test stale results and retry exhaustion. |
| Reconcile current `main` | `637220bab47143bde23f02404f022de1a3c1dd16` integrates `e47d0f66091640cb1451f3c10600d3b33abcf2ea` | The candidate retains the verified Temporal worker. The incoming manifest route now validates and plans without reporting resources deployed or torn down. A wheel installed outside the checkout detected live control-plane readiness with `openmodal doctor --json`. Two `openmodal init` invocations preserved the first manifest. The live manifest API returned a plan and rejected runtime apply. Manifest runtime reconciliation and installation matrices remain open. |
| Remote CI | Workflow syntax fix at `befc5e68416681aafc0be39cb783bb5f30e6a864` | `actionlint` passed. `BLOCKED_EXTERNAL` until a runner with confirmed zero overage is available. GitHub denies branch-protection access on the current private plan. |

Reproduce the credential audit after fetching the branch and PR refs with `gitleaks git --redact=100 --log-opts=--all .`. For the full local suite, build `dashboard-ui` with `npm ci && npm run build`, install Playwright and `temporalio==1.35.0` in the test environment, and point `OPENMODAL_POSTGRES_TEST_URL` and `OPENMODAL_TEST_POSTGRES_URL` at disposable PostgreSQL. Point `OPENMODAL_POSTGRES_MIGRATION_TEST_URL` at a separate empty database. Run:

```bash
OPENMODAL_REQUIRE_POSTGRES=1 OPENMODAL_REQUIRE_POSTGRES_MIGRATION=1 OPENMODAL_REQUIRE_LIVE_DOCKER=1 \
  coverage run --source=control_plane -m unittest discover -s tests -v
```

The previous run on `0ef44a4e6a03cf7cef05a827f949a2b9a9bdb835` reported four failures and 86% critical-path coverage. The current local suite supersedes those results. The candidate remains ineligible for merge pending successful remote CI.

Existing schedules and endpoints with unclaimed volumes require the owning organization to register the volume before dispatch. S3-backed volume tasks use the worker operator's configured bucket, endpoint, and the registered volume name as the object prefix. Existing deployments with custom per-task object storage settings require operator migration.

On migration 13, workers with credentials issued before issuer provenance was recorded must re-enroll using a new root-issued token. Migration 14 requires organizations to re-upload prior shared blobs using their original bytes before retrieving them through the API. The content-addressed files are retained.

## Changes and evidence

| Area | Commit | Reproduction and result |
| --- | --- | --- |
| GitHub Actions | `befc5e68416681aafc0be39cb783bb5f30e6a864` | Run `actionlint` 1.7.7 on `.github/workflows/ci.yml`. The repaired workflow validates locally. The dedicated Chromium job now fails on a skipped dashboard check. |
| Provider trust boundary | `cf5b8895a28358092759b8d58c759e8eb4b6b9e4` | Migration 12 puts provider ownership in a private table. The local verification wrote an ordinary Dict entry and confirmed that the provider lookup remained empty and isolated by organization. Temporal 1.32.3 with SDK 1.35.0 completed a real timer and returned `CANCELED` for a canceled timer. Follow the [Temporal operator instructions](API_AND_SDK.md#temporal-timers) to reproduce. |
| Dashboard dependencies | `727767672d5818b2e2c23201754db4b840f39d5f` | In `dashboard-ui`, run `npm ci`, `npm audit --audit-level=low`, and `npm run build`. The Vite 6.4.6 lockfile reported zero advisories. `python -m unittest tests.test_dashboard_e2e -v` passed against live FastAPI using Playwright 1.66.0 and local Chrome. |
| Local setup and runtimes | `f7aaa5ed48872186a93963aefe5a57f603fd22c1` | A fresh `./install.sh` on macOS arm64 and Python 3.14.6 succeeded. `bash scripts/ci_runtime_smoke.sh` then dispatched a real Docker task through the SDK and returned 49. The TypeScript SDK built with `npm ci && npm run build` in `sdk-ts`. Ollama 0.32.1 served local SmolLM2 through the authenticated OpenModal HTTP inference route and persisted the upstream total of 45 tokens. |
| Local launcher | `834223723ea823f9ab5dc918714dfbfe70fc1b55` | Run `./openmodal_up.sh`, confirm a registered worker with `openmodal status`, dispatch the README workload, and run `./openmodal_down.sh`. A live Docker worker returned 144. A port conflict failed before startup, and clean shutdown released the listener. |
| Concurrent schema startup and offline migration | `f1099dd01c93afd9e5f6511b0a843af52e170860` | The [benchmark reproduction](BENCHMARK_RESULTS.md#reproduce) starts two control planes against a fresh PostgreSQL database. Both started and scheduler leadership passed to the surviving process. `python -m unittest tests.test_sqlite_postgres_migration -v` passed against a separate empty database. A rejected SQLite import left its PostgreSQL target empty. |
| Local performance baseline | `f1099dd01c93afd9e5f6511b0a843af52e170860` | The [benchmark report](BENCHMARK_RESULTS.md) records the clean revision, environment, workload, and measured values. Independent competitor comparisons are pending. |

To repeat the inference check, start local Ollama bound to loopback and pull `smollm2:135m-instruct-q2_K`. The measured model manifest was `888e2e49aff1c1ff0c073a0c46afa26f54f4fad02f31bb5ad911b0124830852b`. Before launching the API, set `OPENMODAL_OLLAMA_URL` to the local Ollama address with a `/v1` suffix. Send an authenticated request to `POST /v1/inference/chat/completions` with `engine: "ollama"`, the model tag, and a message. Check that the response includes generated text and that the token delta from `GET /v1/inference/usage` matches the response's token usage.

## PR #11 review and merge gate

[PR #11](https://github.com/sasivardhini/openmodal/pull/11) at `e27e5b21f927060faef17f8130ff7dd4036131f8` conflicts with `main` at `96f1c205664f338ebcda33c51025904128b9362b`. The PR correctly removes unsafe Temporal activities and restricts provider operations to platform root. A merge of the proposed patch would leave tenant-writable authorization records and caller-controlled Temporal connection settings unresolved. The security commit above closes those gaps and removes the SkyPilot bootstrap that referenced an unverified worker package.

GitHub recorded zero jobs for the newer [main run at e47d0f6](https://github.com/sasivardhini/openmodal/actions/runs/49141693717), [PR #11's latest run](https://github.com/sasivardhini/openmodal/actions/runs/49133405865) and the [main run](https://github.com/sasivardhini/openmodal/actions/runs/49134307147). The repaired workflow has local validation only. The authenticated GitHub API denied branch protection and rules access on the current private plan. The account's Actions overage controls could not be confirmed and the repository has no registered self-hosted runner.

The initial local suite on `f1099dd01c93afd9e5f6511b0a843af52e170860` ran 149 checks with live Docker, PostgreSQL, and the dashboard browser enabled. It reported 147 passes, one failure, one error, zero skips, and 88% critical-path coverage against a 90% requirement. The two cases still assert the removed implicit Temporal fallback and trust in persisted user-facing inference Dict records. The existing test files are unmodified. Merge qualification remains open.

## Mission checklist

| Priority | Current state |
| --- | --- |
| 1. Critical security and correctness | Provider trust, migration concurrency, and dashboard dependency fixes are locally verified. The full suite and coverage gates are open. |
| 2. Review PR #11 | Reviewed at the exact head above. Conflicts and incomplete trust boundaries block approval. |
| 3. Establish remote CI | `BLOCKED_EXTERNAL`. Requires a confirmed zero-overage Actions configuration or a suitable authorized runner. GitHub branch protection is unavailable on the current private plan. |
| 4. Genuine runtime integrations | Real Docker execution, PostgreSQL, Temporal timers, and local Ollama inference verified. Isolated Temporal tasks and SkyPilot worker enrollment are implementation work. External managed Temporal, cloud bursting, microVMs, and GPU qualification are `BLOCKED_EXTERNAL`. |
| 5. Installation and onboarding | Fresh macOS arm64 install, registered-worker readiness, first Docker workload, and checkout-scoped shutdown verified. Other operating systems and installation-to-first-result timing remain open. |
| 6. Full AI application deployment | Live hosting and private inference verified individually. A single deployment with persistent app state, isolated execution, and durable orchestration remains open. |
| 7. Secure coding-agent infrastructure | Existing approval expiry, replay, tenant isolation, and MCP gate cases passed in the local suite. End-to-end approval and rollback in a real coding-agent client remain open. |
| 8. Portability and resource optimization | Offline SQLite-to-PostgreSQL migration verified. Cross-provider restore and comparative cost, placement, and utilization measurements remain open. |
| 9. Secure public preview | `BLOCKED_EXTERNAL`. Requires successful CI, branch protection, independent security qualification, and owner approval. |
| 10. Organic distribution and community hardware | `BLOCKED_EXTERNAL`. Requires preview approval and opt-in users and hardware contributors. |
| 11. Competitive benchmarks | The local baseline is reproducible. Independent same-hardware comparisons remain `BLOCKED_EXTERNAL`. |
| 12. Customer adoption and retention | `BLOCKED_EXTERNAL`. Requires opted-in customer teams and observed recurring workloads over time. |

Public ACME issuance and renewal, authorized SkyPilot launches and spot recovery, NVIDIA CUDA and multi-GPU inference, gVisor on a remote runner, Firecracker/Kata, a 1,000-worker live soak, and independent review remain `BLOCKED_EXTERNAL`. Provider upgrade boundaries are documented in [LIMITATIONS.md](LIMITATIONS.md).
