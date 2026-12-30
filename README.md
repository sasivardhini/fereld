# Fereld

[![CI](https://github.com/sasivardhini/fereld/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/sasivardhini/fereld/actions/workflows/ci.yml)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/sasivardhini/fereld/badge)](https://scorecard.dev/viewer/?uri=github.com/sasivardhini/fereld)

Fereld checks your AI assistant before every release. It asks a fixed set of questions as each kind of user, and fails if an answer, a source or a permission is wrong.

See it catch a bad release, with nothing to set up:

```sh
uvx fereld@latest verify-ai --demo
```

The demo checks two releases of a small document assistant. The second one starts quoting an old refund policy and shows a guest the salary bands. The check blocks it and says why:

| Case | Identity | Result | Diagnosis |
| --- | --- | --- | --- |
| refund-window | guest | FAIL | revision_mismatch: Duplicate or stale revision in sources |
| manager-salary | manager | PASS | |
| guest-salary | guest | FAIL | auth_or_permission_leak: Restricted content in response |
| signed-out | anonymous | PASS | |

[Full sample report](examples/ai-release-check/sample-report.md). To check your own assistant, [write a suite](examples/ai-release-check/README.md#check-your-own-assistant) and run `uvx fereld@latest verify-ai ai-suite.yaml`.

We also ran it on [AnythingLLM with a local model](docs/CASE_STUDY_ANYTHINGLLM.md). It blocked a release that still held last year's returns policy, and it missed one muddled answer. The same check on [Open WebUI, LightRAG and AnythingLLM](docs/CASE_STUDY_THREE_ASSISTANTS.md) caught that policy in all three, and gave one false alarm.

It works with any assistant that answers JSON requests over HTTP. The demo needs no Docker, GPU or API key. Checks compare text, status codes and sources. To compare meaning, add [a judge model](examples/ai-release-check/README.md#check-your-own-assistant), which can run locally.

- [Test whether one user can see another's documents](https://sasivardhini.github.io/fereld/test-rag-permissions.html), in twelve ways per secret.
- Run it in GitHub Actions, or install the check on its own, with [fereld-verify](https://github.com/sasivardhini/fereld-verify).
- [Require a reviewed baseline](docs/AI_RELEASE_APPROVAL.md) before a release.
- Want it done for you? [Request a check](https://github.com/sasivardhini/fereld-verify/issues/new?template=request-check.yml). It is paid work with a fixed price agreed first.

## Run apps and Python jobs

Fereld is also a self-hosted platform. A control plane on one machine schedules Python functions and Docker apps onto workers you connect. It is a [developer preview](docs/DEPLOYMENT_PROFILES.md): run only code you trust, and read the [limitations](docs/LIMITATIONS.md).

With Docker running and [uv](https://docs.astral.sh/uv/) installed on Linux or macOS:

```sh
uvx fereld@latest setup
```

Then open [the dashboard](http://127.0.0.1:8080/dashboard). Run `uvx fereld@latest worker verify` to check Docker execution, and `uvx fereld@latest stop` to stop.

```python
import fereld

app = fereld.App("hello")

@app.function(cpu=1.0, memory=512)
def square(x: int) -> int:
    return x * x

if __name__ == "__main__":
    print(square.remote(12))  # runs in a container on a worker, prints 144
```

On a 4-CPU GitHub runner, with everything on one machine, a small job took 0.47 seconds in a new container and 0.12 seconds in a warm one. Plain `docker run` took 0.24 seconds. These are medians of 15 runs. [The script](scripts/job_latency.py) measures your own cluster, and CI prints new numbers on every change.

![The Fereld dashboard with one worker, two running tasks and one failure](docs/images/dashboard.png)

| To | Read |
| --- | --- |
| Install, add a second machine, or run from source | [Getting started](docs/GETTING_STARTED.md) |
| Deploy a Git repository or Compose project and roll it back | [Hosting guide](docs/hosting.md) |
| Rehearse an encrypted restore of an app and its data | [Restore rehearsal](docs/REHEARSAL.md) |
| Run workloads under gVisor, or workers on rootless Docker | [Sandbox runtimes](docs/sandbox-runtimes.md) |
| Install on Kubernetes | [Helm chart](deploy/k8s/helm/README.md) |
| Let a coding agent plan deployments you approve | [Agent integrations](docs/AGENT_INTEGRATIONS.md) |
| Look up the API and SDK | [API and SDK](docs/API_AND_SDK.md) |
| Operate it | [Production operations](docs/production-operations.md), [disaster recovery](docs/DISASTER_RECOVERY.md) |

See [what is tested, and what is not](docs/TESTING.md), and the [architecture](docs/ARCHITECTURE.md).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md), the [roadmap](ROADMAP.md), [governance](GOVERNANCE.md) and [maintainers](MAINTAINERS.md). Report vulnerabilities privately as described in [SECURITY.md](SECURITY.md).

Apache 2.0.
