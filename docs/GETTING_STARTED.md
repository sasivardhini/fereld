# Getting started

On Linux or macOS with Docker running and [uv](https://docs.astral.sh/uv/) installed, start a control plane and a local worker:

```sh
uvx fereld@latest setup
```

Open [the dashboard](http://127.0.0.1:8080/dashboard). Run `uvx fereld@latest worker verify` to check Docker execution. Stop with `uvx fereld@latest stop`.

On Linux with rootless Docker, CPU and memory limits need cgroup v2 with those controllers delegated to your user. Without that, a task or sandbox that asks for a limit fails with an error instead of running without it. See [sandbox runtimes](sandbox-runtimes.md).

## Add a second machine

1. On the first machine, run `uvx fereld@latest worker invite`.
2. On the second machine, run `uvx fereld@latest worker join --ssh user@machine-a --region remote`. Use a trusted SSH destination with working key access and paste the invitation at the prompt.
3. On the first machine, run `uvx fereld@latest worker verify --region remote`. Expect 144 from the remote Docker worker.

See [worker enrollment and revocation](https://github.com/sasivardhini/fereld/blob/main/docs/production-operations.md#join-and-revoke-a-trusted-worker) for requirements and the HTTPS option. Use only trusted machines.

## Run from source

Use Python 3.10 or later and Docker. Stop the packaged instance before starting from a checkout.

```bash
git clone https://github.com/sasivardhini/fereld.git
cd fereld
./install.sh
(cd dashboard-ui && npm ci && npm run build)
./fereld_up.sh
```

This starts the control plane and one local worker on `http://127.0.0.1:8080`. The dashboard is at `http://127.0.0.1:8080/dashboard`.

Save this as `hello.py` and run it with `.venv/bin/python hello.py`:

```python
import fereld

app = fereld.App("hello")

@app.function(cpu=1.0, memory=512)
def square(x: int) -> int:
    return x * x

if __name__ == "__main__":
    print(square.remote(12))  # runs in a container on a worker, prints 144
```

Stop everything with `./fereld_down.sh`.

On a MacBook (arm64) with the pip cache and the Python image already present, `install.sh` took 23 seconds, `fereld_up.sh` took 3 seconds, and `hello.py` returned in under a second. A first run on a fresh machine also downloads Python packages and the Docker image, so it takes longer.

## What it does

- Remote Python functions: decorate a function with `@app.function` and call `.remote()`, `.map()` or `.spawn()`. Examples are in [examples/](../examples/).
- Workers: connect another machine with `fereld worker join`. Workers open an outbound WebSocket to the control plane, so they can sit behind NAT.
- Application hosting: deploy a Git repository or Docker Compose project, keep a release history, and roll back to an earlier image digest. See the [hosting guide](hosting.md).
- Managed services: Postgres, Redis and other templates run as containers next to your apps.
- Sandboxes: run trusted workloads with additional gVisor (`runsc`) isolation and restricted networking. Hostile multi-tenant workloads are not qualified. See [sandbox runtimes](sandbox-runtimes.md).
- Inference forwarding: an OpenAI-compatible `/v1/inference/chat/completions` route that forwards to a local Ollama, llama.cpp, vLLM or SGLang server and records token usage per organization.
- Coding agents: an MCP server (`fereld-mcp`) that lets an agent plan deployments, with a human approval required before changes run. See [agent integrations](AGENT_INTEGRATIONS.md).
- Access control: API keys stored hashed, organizations, roles and an audit log.
