# Fereld Example Projects

Five starting points for common self-hosted workloads. Each README lists prerequisites, resources, commands, expected output, what has and has not been verified, troubleshooting, cleanup and known limitations.

| Project | What it runs | Fereld features | Verified so far |
|---|---|---|---|
| [01_private_chat](01_private_chat/README.md) | Open WebUI + Ollama chat | `fereld.yaml` (`engine: ollama`, `template: open-webui`) | Manifest parse/plan; `chat.py` against local Ollama |
| [02_fastapi_postgres](02_fastapi_postgres/README.md) | FastAPI notes API with real PostgreSQL create/insert/select | `.remote()`, `.spawn()`, `Secret.from_name`, `Image.pip_install`, `ports=` | API locally against PostgreSQL 17; manifest deploy; worker→DB connectivity. Not run as Fereld tasks yet |
| [03_python_batch_processing](03_python_batch_processing/README.md) | CPU job fanned out over workers, results checked | `RemoteFunction.starmap`, `retries=` | End to end on a local cluster (1 worker) |
| [04_private_rag](04_private_rag/README.md) | Ingest → embed → cosine retrieval → generate, via Ollama | `.remote()`, `Secret.from_dict`, `fereld.yaml` | End to end on a local cluster (1 worker) with local Ollama; manifest deploy (reusing Ollama) |
| [05_gpu_inference_api](05_gpu_inference_api/README.md) | Small Hugging Face model generating text on a GPU | `gpu="any"`, `Image.pip_install` | **Not yet run on an NVIDIA GPU** (or at all) |

"Local cluster" means `./fereld_up.sh` (control plane plus one worker) on macOS arm64 with Docker Desktop. Nothing has been run on Linux workers or across several machines. Each README says exactly what was run and how.

`tests/test_example_projects.py` checks, without Docker, GPUs or Ollama, that every script compiles, every `fereld.yaml` passes `control_plane/manifest.py`, every `fereld` command in these READMEs exists in the CLI, every SDK attribute the scripts use exists, and the examples' pure logic (RAG chunking and retrieval, SQL calls, batch arithmetic, device selection) behaves.

Run the scripts from the repository root as `.venv/bin/python <script>`; that is how they were tested (`fereld run` was not).
