# Fereld

[![CI](https://github.com/sasivardhini/fereld/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/sasivardhini/fereld/actions/workflows/ci.yml)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/sasivardhini/fereld/badge)](https://scorecard.dev/viewer/?uri=github.com/sasivardhini/fereld)

Fereld checks your AI assistant before every release. It asks a fixed set of questions as each kind of user, and fails if an answer, a source or a permission is wrong.

```sh
uvx fereld@1.11.0 verify-ai ai-suite.yaml
```

In the [two-minute demo](examples/ai-release-check/README.md), a new release of a document assistant starts quoting last year's refund policy and shows a guest the salary bands. The check exits 1 and says why:

| Case | Identity | Result | Diagnosis |
| --- | --- | --- | --- |
| refund-window | guest | FAIL | revision_mismatch: Duplicate or stale revision in sources |
| manager-salary | manager | PASS | |
| guest-salary | guest | FAIL | auth_or_permission_leak: Restricted content in response |
| signed-out | anonymous | PASS | |

[Full sample report](examples/ai-release-check/sample-report.md).

It works with any assistant that answers JSON requests over HTTP. The demo needs no Docker, GPU or API key. Checks compare text, status codes and sources; they do not judge whether a differently worded answer means the same thing.

- [Run it in GitHub Actions](verify-ai/README.md), or install the check without the rest of Fereld.
- [Require a reviewed baseline](docs/AI_RELEASE_APPROVAL.md) before a release.

## Run apps and Python jobs

Fereld is also a self-hosted platform. A control plane on one machine schedules Python functions and Docker apps onto workers you connect. It is a [developer preview](docs/DEPLOYMENT_PROFILES.md): run only code you trust, and read the [limitations](docs/LIMITATIONS.md).

With Docker running and [uv](https://docs.astral.sh/uv/) installed on Linux or macOS:

```sh
uvx fereld@1.11.0 setup
```

Then open [the dashboard](http://127.0.0.1:8080/dashboard). Run `uvx fereld@1.11.0 worker verify` to check Docker execution, and `uvx fereld@1.11.0 stop` to stop.

```python
import fereld

app = fereld.App("hello")

@app.function(cpu=1.0, memory=512)
def square(x: int) -> int:
    return x * x

if __name__ == "__main__":
    print(square.remote(12))  # runs in a container on a worker, prints 144
```

![The Fereld dashboard with one local worker, after running hello.py and examples/02_parallel_map.py](docs/images/dashboard.png)

| To | Read |
| --- | --- |
| Install, add a second machine, or run from source | [Getting started](docs/GETTING_STARTED.md) |
| Deploy a Git repository or Compose project and roll it back | [Hosting guide](docs/hosting.md) |
| Rehearse an encrypted restore of an app and its data | [Restore rehearsal](docs/REHEARSAL.md) |
| Run workloads under gVisor | [Sandbox runtimes](docs/sandbox-runtimes.md) |
| Let a coding agent plan deployments you approve | [Agent integrations](docs/AGENT_INTEGRATIONS.md) |
| Look up the API and SDK | [API and SDK](docs/API_AND_SDK.md) |
| Operate it | [Production operations](docs/production-operations.md), [disaster recovery](docs/DISASTER_RECOVERY.md) |

See [what is tested, and what is not](docs/TESTING.md), and the [architecture](docs/ARCHITECTURE.md).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md), the [roadmap](ROADMAP.md), [governance](GOVERNANCE.md) and [maintainers](MAINTAINERS.md). Report vulnerabilities privately as described in [SECURITY.md](SECURITY.md).

Apache 2.0.
