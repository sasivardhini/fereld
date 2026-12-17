# Fereld Python SDK

Open-source serverless Python compute platform for any GPU or CPU node.

## Installation

```bash
pip install fereld
```

## Application recovery

See the [operator guide](https://github.com/sasivardhini/fereld/blob/main/docs/REHEARSAL.md) for encrypted backup, verified restore and scheduled rehearsals with Docker Compose and Restic.

## Quickstart

```python
import fereld

app = fereld.App(name="my-app")

@app.function(cpu=2.0, memory="4GiB")
def hello(name: str) -> str:
    return f"Hello, {name} from Fereld serverless compute!"

if __name__ == "__main__":
    print(hello.remote("World"))  # runs in a container on one of your workers
```

## What it does

- Run Python functions in containers on your own workers with `.remote()`, `.map()` and `.spawn()`.
- Deploy apps, web endpoints and scheduled functions to the control plane.
- Use the `fereld` command to manage workers, apps, volumes, secrets and logs.

This package is the client. You also need a running Fereld control plane and at least one worker; see the quickstart in the [Fereld repository](https://github.com/sasivardhini/fereld).

Fereld is a developer preview. What is tested, and what is not, is listed in the repository README.
