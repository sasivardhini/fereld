# OpenModal release qualification

The 13 December 2026 qualification pass used founder-owned hardware and incurred ₹0 in additional infrastructure expense. The repository remains private. Preview approval and deployment require the release gates below.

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

GitHub recorded zero jobs for [PR #11's latest run](https://github.com/sasivardhini/openmodal/actions/runs/49133405865) and the [main run](https://github.com/sasivardhini/openmodal/actions/runs/49134307147). The repaired workflow has local validation only. The authenticated GitHub API denied branch protection and rules access on the current private plan. The account's Actions overage controls could not be confirmed and the repository has no registered self-hosted runner.

The local suite on `f1099dd01c93afd9e5f6511b0a843af52e170860` ran 149 checks with live Docker, PostgreSQL, and the dashboard browser enabled. It reported 147 passes, one failure, one error, zero skips, and 88% critical-path coverage against a 90% requirement. The two cases still assert the removed implicit Temporal fallback and trust in persisted user-facing inference Dict records. The existing test files are unmodified. Merge qualification remains open.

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
