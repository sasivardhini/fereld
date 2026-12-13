# Migration Guides

## From Modal
- Replace `import modal` with `import openmodal`, keep `@app.function(cpu=..., memory=..., gpu=...)` and `with app.run():` semantics, and point `OPENMODAL_API_URL` at your own control plane.

## From Coolify
- Use `HostingPlatform` / `/v1/hosting/apps` or the Dashboard to register Git URLs, select pinned templates (`postgres`, `redis`, `qdrant`, `ollama`, `open-webui`, `vllm`, `n8n`), and configure custom domains with Caddy routing.

## From Docker Compose
- Use `openmodal release` (`sdk/openmodal/releases.py`) to deploy Git-tracked `compose.yaml` manifests with immutable commit history and explicit rollback (`--yes`).
