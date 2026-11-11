# OpenModal Python SDK

Open-source serverless Python compute platform for any GPU or CPU node.

## Installation

```bash
pip install openmodal
```

## Quickstart

```python
import openmodal

app = openmodal.App(name="my-app")

@app.function(cpu=2.0, memory="4GiB")
def hello(name: str) -> str:
    return f"Hello, {name} from OpenModal serverless compute!"

if __name__ == "__main__":
    with app.run():
        print(hello.remote("World"))
```

## Features

- **Any GPU/CPU Node**: Run workloads across local machines, self-hosted servers, or cloud instances.
- **Scale-to-Zero Web Endpoints**: FastAPI/ASGI apps and streaming SSE endpoints.
- **AI/LLM Workloads**: OpenAI-compatible gateway, vLLM continuous batching, and dynamic LoRA swapping.
- **Agentic Sandboxes**: Secure, isolated programmatic environments (`openmodal.Sandbox`).
- **Cluster Federation**: Hybrid scheduling across heterogenous cloud and on-premise compute nodes.

For full documentation and examples, see the [main OpenModal repository](https://github.com/openmodal/openmodal).

