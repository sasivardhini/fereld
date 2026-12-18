# Migration Guides

## From Modal
- Replace `import modal` with `import fereld`, keep `@app.function(cpu=..., memory=..., gpu=...)` and `@app.local_entrypoint()`. Fereld has no `with app.run():` context manager. and point `FERELD_API_URL` at your own control plane.

## From Coolify
- Use `HostingPlatform` / `/v1/hosting/apps` or the Dashboard to register Git URLs, select pinned templates (`postgres`, `redis`, `qdrant`, `ollama`, `open-webui`, `vllm`, `n8n`), and configure custom domains with Caddy routing.

## From Docker Compose
- Use `fereld host git-deploy`, `fereld host history` and `fereld host rollback --yes` (`sdk/fereld/releases.py`) to deploy Git-tracked `compose.yaml` manifests with commit history and explicit rollback. See [migrating from Docker Compose](migrating-from-docker-compose.md).
