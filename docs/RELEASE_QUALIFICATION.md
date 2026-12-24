# Test evidence

This page lists what has been tested and how. The earlier, longer qualification log is in the git history of this file.

## Automated on pull requests and pushes to main

GitHub Actions runs [ci.yml](../.github/workflows/ci.yml) on GitHub-hosted Ubuntu runners. All jobs must pass before a pull request is merged. The jobs are listed in the [README](../README.md#what-is-tested). They use real Docker, PostgreSQL 17, Caddy and gVisor (`runsc`) inside the runner. Nothing is mocked at the container level.

## Off-host result

At [bbfc3dc](https://github.com/sasivardhini/fereld/actions/runs/51470553683) two separate Ubuntu VMs captured and recovered the synthetic private document app. The target used new credentials. Restore and application verification took 18.883 seconds, excluding transfer, image pulls and the subsequent three repetitions of the three AI cases. The standalone decision matched the source approval. This was a single CPU run on GitHub-hosted infrastructure.

## Manual checks

Each of these was a one-off run on the maintainer's own hardware. None is repeated automatically.

| Check | Environment | Result |
| --- | --- | --- |
| README quickstart (`install.sh`, `fereld_up.sh`, `hello.py`) | macOS arm64, Docker Desktop, warm pip cache and cached `python:3.10-slim` image, 15 Dec 2026 | install 23 s, start 3 s, first task returned `144` in 0.8 s |
| Ollama forwarding and token metering | macOS arm64, Ollama 0.32.1, `smollm2:135m` and `qwen2.5:7b` | Completion returned through `/v1/inference/chat/completions`; recorded token count matched the upstream response |
| CUDA hardware check (not a Fereld worker dispatch) | Google Colab, Linux x86_64, one Tesla T4, driver 580.82.07, CUDA 13.0 | `nvidia-smi` detected, PyTorch 1024x1024 matmul ran |
| Scheduler failover | Two control-plane processes on one host sharing PostgreSQL | Leadership moved in 0.62 s, fencing token went from 1 to 2 |
| Enrolled worker | Ubuntu ARM64 control plane and separate worker VM over an SSH tunnel, 17 Dec 2026 | A reused single-use token returned 401. The remote Docker job returned 144. Revocation removed the active worker, closed its socket with 4003 and rejected reconnects with 403. |
| Scheduler VM loss | Two Ubuntu guests sharing PostgreSQL, 17 Dec 2026 | After the active guest stopped, the standby took the lease in 12.982 s and dispatched a Docker job. The database survived. |
| Encrypted [application recovery](REHEARSAL.md) | Two Ubuntu ARM64 VMs on one Mac, PostgreSQL 17 and Restic 0.18.1, 17 Dec 2026 | After transfer of the encrypted repository and shutdown of the source VM, the target restored a row and upload. The RAG example separately retrieved the same reference from recovered documents using the existing host model. No physical HA or model recovery was exercised. |
| Temporal timers | Local Temporal 1.32.3, SDK 1.35.0 | A timer workflow completed; a cancelled timer returned `CANCELED` |

Measured numbers and how to reproduce them are in [BENCHMARK_RESULTS.md](BENCHMARK_RESULTS.md).

## Not tested

Multi-GPU and multi-node GPU work, vLLM and SGLang on GPUs, Firecracker and Kata, SkyPilot provisioning on any cloud, Temporal for anything beyond timers, public ACME certificates, clusters larger than a few workers, long soak tests, and an independent security review.

## Evidence for a release candidate

Keep the full Git SHA, distribution digest, operator, deployment profile, start and end times and failure logs with each result. Treat missing evidence as unqualified. A result from a previous build does not qualify a new release.

1. Run the [off-host workflow](../.github/workflows/off-host-recovery.yml) on the reviewed SHA. Keep the successful capture and restore job URLs and download the decision report. The application verification and the subsequent AI replay are separate checks. Both must pass.
2. Run the [PostgreSQL promotion drill](DISASTER_RECOVERY.md) and save the elapsed time, including rejected stale results. Verify the global audit chain as an administrator using `GET /v1/security/audit-logs/verify`. Preserve periodic independent exports. The internal chain alone cannot establish that the tail was retained.
3. Supply the API key through `FERELD_API_KEY` and run `python scripts/soak_reliability.py --url https://your-control-plane.example --authenticated --duration-seconds 604800 --interval-seconds 5 --out soak.json`. Review failed requests, the longest failure streak and the largest observation gap. Probe success measures sampled readiness and HA API responses. Collect worker job outcomes and traffic independently before claiming workload availability.
4. For a customer evaluation, have a separate reviewer label at least 100 cases before seeing the output. Record accepted and rejected counts separately for each class. Require zero critical false approvals and at most 5% false rejections. Keep source material and credentials private.
5. Recruit ten independent installers. Record their OS, time from a clean environment to a verified response, failures and any assistance. Report the number under five minutes and retain unsuccessful attempts in the denominator. Track paid pilots separately using customer acceptance and payment records. CI runs, downloads and internal demos do not count as customers.
