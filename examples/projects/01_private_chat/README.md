# Private Chat

A self-hosted ChatGPT-style chat: [Open WebUI](https://github.com/open-webui/open-webui) in front of a local [Ollama](https://ollama.com) model (`qwen2.5:0.5b`). Prompts and replies stay on your machine.

[`fereld.yaml`](fereld.yaml) declares two services:

| Service | Kind | What Fereld does |
|---|---|---|
| `inference` | `engine: ollama` | Reuses a healthy Ollama at `FERELD_OLLAMA_URL`, or runs `ollama serve` on `127.0.0.1:11434` of the control-plane host |
| `webui` | `template: open-webui` | Runs `ghcr.io/open-webui/open-webui:v0.5.10`, port 8080 published on a random `127.0.0.1` port |

[`chat.py`](chat.py) sends one prompt to Ollama's `/api/chat` to check the model independently of the UI.

## Prerequisites

- Docker, and the Fereld control plane started with Docker hosting enabled (from the repository root):
  ```bash
  FERELD_HOSTING_RUNTIME=docker ./fereld_up.sh
  ```
- Ollama installed on the control-plane host, with the model pulled: `ollama pull qwen2.5:0.5b`.
- Docker Desktop (macOS or Windows) for the UI to reach Ollama without extra networking; see Known limitations for Linux.

## Resource requirements

- Ollama with `qwen2.5:0.5b`: about 1 GB RAM, 400 MB disk. No GPU required.
- Open WebUI: about 1 GB RAM and a multi-GB image download on first deploy.

## Commands

Run from the repository root.

```bash
fereld plan examples/projects/01_private_chat/fereld.yaml
fereld deploy examples/projects/01_private_chat/fereld.yaml

# Check the model directly
.venv/bin/python examples/projects/01_private_chat/chat.py "Say hello in five words."

# Find the UI's port
docker ps --filter ancestor=ghcr.io/open-webui/open-webui:v0.5.10 --format '{{.Names}} {{.Ports}}'
```

Open `http://127.0.0.1:<port>` from the `Ports` column. The first account you create becomes the admin.

## Expected output

`fereld plan` prints the order `inference`, then `webui` (`"kind": "inference"`, then `"kind": "managed_service"`). `fereld deploy` should print `"status": "ACTIVE"` with both services (not yet recorded, see Verification). `chat.py` prints:

```json
{
  "ollama": "http://127.0.0.1:11434",
  "model": "qwen2.5:7b",
  "reply": "Hello, how are you?",
  "seconds": 0.61
}
```

(That run used `CHAT_MODEL=qwen2.5:7b`; the default model is `qwen2.5:0.5b`.)

## Verification

1. `chat.py` returns a reply.
2. In Open WebUI, `qwen2.5:0.5b` appears in the model picker and answers a message. If it does not, set the Ollama URL under Admin Panel → Settings → Connections to `http://host.docker.internal:11434`.

What was checked: the manifest parses and plans with `control_plane/manifest.py` (`tests/test_example_projects.py`); `chat.py` against Ollama 0.32.1 on macOS (arm64) with `qwen2.5:7b`. The `inference` service's reuse path (`FERELD_OLLAMA_URL`) was deployed successfully as part of example 04, which uses the same service definition. Not yet checked: `fereld deploy` of this manifest (the multi-GB Open WebUI image was not pulled), and Open WebUI talking to Ollama.

## Troubleshooting

- `fereld deploy` fails with HTTP 500: the reason is in the control-plane log.
  - `provisioning failed with status: PENDING_PROVISION`: start the control plane with `FERELD_HOSTING_RUNTIME=docker`.
  - `listen address 127.0.0.1:11434 is unavailable`: Ollama is already running. Restart the control plane with `FERELD_OLLAMA_URL=http://127.0.0.1:11434` so the manifest reuses it.
  - `has no healthy endpoint or installed local runtime`: install Ollama on the control-plane host.
- `chat.py` says `model ... not found`: `ollama pull qwen2.5:0.5b`.
- The UI page does not load: Open WebUI needs a minute or more on first start. `docker logs <container>`.

## Cleanup

No Fereld command removes a manifest deployment. Remove the UI container (its chats and users go with it) and, if Fereld started it, the Ollama server:

```bash
docker rm -f $(docker ps -aq --filter ancestor=ghcr.io/open-webui/open-webui:v0.5.10)
lsof -nP -iTCP:11434 -sTCP:LISTEN     # PID of `ollama serve`, then: kill <PID>
ollama rm qwen2.5:0.5b                 # optional
```

Fereld also creates an unused `fereld-svc-<id>-data` volume for the UI; `docker volume rm` it.

## Known limitations

- Fereld does not wire services together: `depends_on` only orders startup, and no connection settings are passed to Open WebUI. It relies on Open WebUI's default Ollama address (`http://host.docker.internal:11434`), which reaches the host on Docker Desktop. On Linux, `host.docker.internal` is not defined in that container and Ollama listens only on `127.0.0.1`; you would need to set the connection yourself and make Ollama listen on an address the container can reach.
- Open WebUI's data lives in the container, not in Fereld's volume, so removing the container deletes chats and accounts.
- Fereld does not pull Ollama models, and `policies` (network, recovery) are not enforced by the manifest code, so this manifest declares none.
