# Fereld

Run Python workloads on Docker workers you control. The package includes the SDK, CLI, control plane and worker.

## Quickstart

On Linux or macOS with Docker running and [uv](https://docs.astral.sh/uv/) installed, start a control plane and a local worker with one command.

```sh
uvx fereld@1.10.0 setup
```

Open [the dashboard](http://127.0.0.1:8080/dashboard). Run `uvx fereld@1.10.0 worker verify` to check Docker execution. Stop with `uvx fereld@1.10.0 stop`.

### Add a second machine

1. On the first machine, run `uvx fereld@1.10.0 worker invite`.
2. On the second machine, run `uvx fereld@1.10.0 worker join --ssh user@machine-a --region remote`. Use a trusted SSH destination with working key access and paste the invitation at the prompt.
3. On the first machine, run `uvx fereld@1.10.0 worker verify --region remote`. Expect 144 from the remote Docker worker.

See [worker enrollment and revocation](https://github.com/sasivardhini/fereld/blob/main/docs/production-operations.md#join-and-revoke-a-trusted-worker) for requirements and the HTTPS option. Use only trusted machines.

## Python SDK

In a Python 3.10+ environment, run `python -m pip install fereld==1.10.0` and start the cluster as above.

```python
import fereld

app = fereld.App(name="my-app")

@app.function(cpu=2.0, memory=512)
def hello(name: str) -> str:
    return f"Hello, {name} from Fereld serverless compute!"

if __name__ == "__main__":
    print(hello.remote("World"))  # runs in a container on one of your workers
```

## What it does

- Run Python functions in containers on your own workers with `.remote()`, `.map()` and `.spawn()`.
- Deploy apps, web endpoints and scheduled functions to the control plane.
- Use the `fereld` command to manage workers, apps, volumes, secrets and logs.

See the [recovery guide](https://github.com/sasivardhini/fereld/blob/main/docs/REHEARSAL.md) for encrypted backup and scheduled rehearsals with Docker Compose and Restic.

Fereld is a developer preview. Read the [support boundaries](https://github.com/sasivardhini/fereld/blob/main/docs/DEPLOYMENT_PROFILES.md) before deployment.
