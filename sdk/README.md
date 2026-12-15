# Fereld Python SDK

Open-source serverless Python compute platform for any GPU or CPU node.

## Installation

```bash
pip install fereld
```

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

## Features

- **Any GPU/CPU Node**: Run workloads across local machines, self-hosted servers, or cloud instances.
- **Scale-to-Zero Web Endpoints**: FastAPI/ASGI apps and streaming SSE endpoints.
- **AI/LLM Workloads**: OpenAI-compatible gateway, vLLM continuous batching, and dynamic LoRA swapping.
- **Agentic Sandboxes**: Secure, isolated programmatic environments (`fereld.Sandbox`).
- **Cluster Federation**: Hybrid scheduling across heterogenous cloud and on-premise compute nodes.

For full documentation and examples, see the [main Fereld repository](https://github.com/fereld/fereld).

