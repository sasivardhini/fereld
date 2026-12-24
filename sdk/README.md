# Fereld

Run Python workloads on Docker workers you control. The package includes the SDK, CLI, control plane and worker.

## Quickstart

On Linux or macOS with Docker running and [uv](https://docs.astral.sh/uv/) installed, start a control plane and a local worker with one command.

```sh
uvx fereld@latest setup
```

Open [the dashboard](http://127.0.0.1:8080/dashboard). Run `uvx fereld@latest worker verify` to check Docker execution. Stop with `uvx fereld@latest stop`.

### Add a second machine

1. On the first machine, run `uvx fereld@latest worker invite`.
2. On the second machine, run `uvx fereld@latest worker join --ssh user@machine-a --region remote`. Use a trusted SSH destination with working key access and paste the invitation at the prompt.
3. On the first machine, run `uvx fereld@latest worker verify --region remote`. Expect 144 from the remote Docker worker.

See [worker enrollment and revocation](https://github.com/sasivardhini/fereld/blob/main/docs/production-operations.md#join-and-revoke-a-trusted-worker) for requirements and the HTTPS option. Use only trusted machines.

## Python SDK

In a Python 3.10+ environment, run `python -m pip install --upgrade fereld` and start the cluster as above.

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

## Resume interrupted downloads

On Linux and macOS, repeat the original command with the same account and destination.

```sh
fereld volume get models checkpoints/model.bin ./model.bin
```

The CLI, `Artifact.download()` and `Artifact.restore()` keep unfinished bytes in a private `.fereld-*.part` directory beside the destination. They request only the remaining bytes when the server confirms the same SHA-256 ETag. A changed file starts at byte zero. The client checks the completed digest before replacing a file. An interrupted restore may fetch previously completed files again. If a partial file is corrupt, the client discards it and reports the mismatch. Repeat the command to start clean.

Authenticated volume and artifact downloads support `HEAD`, single byte ranges, `If-Range` with a strong ETag, `If-Match` and `If-None-Match`. A valid range returns 206. Invalid, unsatisfiable and multipart ranges return 416. The server reads the file to verify its digest even for a small range. Use a matching server and client.

See the [recovery guide](https://github.com/sasivardhini/fereld/blob/main/docs/REHEARSAL.md) for encrypted backup and scheduled rehearsals with Docker Compose and Restic.

Fereld is a developer preview. Read the [support boundaries](https://github.com/sasivardhini/fereld/blob/main/docs/DEPLOYMENT_PROFILES.md) before deployment.
