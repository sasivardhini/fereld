# ⚡ OpenModal v1.6.0

> **Open-source, self-hosted serverless Python cloud platform for any GPU or CPU node.**  
> Turn your home gaming PC, office workstations, or cheap cloud instances into a private Modal.com.

---

## 🏗️ Architecture (Model B: Bring-Your-Own-Compute / BYOC)

```
[ Developer Laptop / CI / CLI / OpenAI SDK / LangChain / Cursor / AI Agents ]
       │
       ▼  `openmodal run`, `openmodal deploy`, `openmodal.Sandbox`, or `POST /v1/chat/completions`
┌────────────────────────────────────────────────────────┐
│ Control Plane (FastAPI + WebSocket Gateway)            │
│ • Programmatic Agentic Sandboxes (openmodal.Sandbox)   │
│ • Multi-Tenant Dynamic LoRA Swapping (@app.lora)       │
│ • Custom Vanity Domains & Automated TLS Host Routing   │
│ • Interactive Remote Post-Mortem Debugger Session      │
│ • Drop-in OpenAI-Compatible Gateway (/v1/chat/completions)│
│ • Automated Metered Billing & Stripe Credit Wallet     │
│ • Continuous Batching vLLM Inference Hub (@app.llm)    │
│ • Kubernetes (K8s) Operator & Helm Chart Controller    │
│ • Interactive PTY Window Resizing (SHELL_RESIZE/WINCH) │
│ • Manages user API keys & cluster worker tokens        │
│ • Live Dark-Mode Web Dashboard at :8080/dashboard      │
│ • Real-Time Token Streaming Web Endpoints (SSE)        │
│ • Content-Addressable Model Artifact Registry (CAS)    │
│ • High-Availability Multi-Master Clustering (HA)       │
│ • DAG Workflow Orchestrator (@app.workflow, DAG steps) │
│ • Prometheus & OpenTelemetry Engine (/metrics exporter)│
│ • Cloud-Bursting Autoscaler (auto-spawning & reaper)   │
│ • Cross-Region Hybrid Federation (latency routing)     │
│ • Scale-to-Zero Webhooks, ASGI Apps & WebSocket Bridges│
│ • Dispatches tasks & relays real-time log & token streams│
│ • Per-Function Concurrency Limits (concurrency_limit=N)│
│ • Automated Task Retries with exponential backoff      │
│ • Concurrency Queue Buffering when workers are full    │
│ • Heartbeat monitoring & dead worker task re-routing   │
│ • SQLite persistence across restarts                   │
│ • Volume File Manager (ls / put / get / rm)            │
│ • Automated Cron / Period Background Scheduler         │
│ • Distributed Key-Value Store & Distributed Queues     │
│ • Specific GPU Hardware Routing (e.g. 4090, A100, MPS) │
└──────────────────────────┬─────────────────────────────┘
                           │ (Outbound WebSocket - works behind NAT / Wi-Fi)
                           ▼
┌────────────────────────────────────────────────────────┐
│ Worker Node (Customer / User Machine)                  │
│ • Continuous Batching LLM Serving Engine               │
│ • Plasma-Grade Zero-Copy Shared Memory (openmodal.put) │
│ • Memory State Snapshotting & Fast Restore (0.012s)    │
│ • Runs `openmodal worker join --region <name>` daemon  │
│ • Hardened MicroVM Sandbox (cap_drop=ALL, tmpfs=/tmp)  │
│ • Auto-detects NVIDIA GPUs (via nvidia-smi) & Apple MPS│
│ • Fast Container Keep-Warm Pool (0.045s warm latency)  │
│ • Docker resource limits (CPU quotas & Memory ceilings)│
│ • Build-time Python Asset Baking (Image.run_function)  │
│ • Interactive Port Forwarding & Tunnels (ports=[...])  │
│ • Raw shell build commands (Image.run_commands)        │
│ • Local directory code mounting (openmodal.Mount)      │
│ • Interactive PTY container shell (openmodal shell)    │
│ • S3 / MinIO Shared Volume Synchronization             │
│ • Streams stdout/stderr & LLM tokens in real time      │
└────────────────────────────────────────────────────────┘
```

---

## 🚀 Quick Start (One Command)

### Step 1: Start the Entire OpenModal Cluster
```bash
./openmodal_up.sh
```
* **Web Dashboard**: [http://localhost:8080/dashboard](http://localhost:8080/dashboard)
* **API Documentation**: [http://localhost:8080/docs](http://localhost:8080/docs)
* Both the Control Plane and Worker Node boot into the background with PID tracking!

To stop the entire cluster gracefully at any time:
```bash
./openmodal_down.sh
```

### Step 2: Run Remote Functions!
```bash
source .venv/bin/activate
# Run directly with CLI flag casting:
openmodal run examples/22_cli_entrypoint.py --count 5 --tag "Demo"
```

---

## 🌟 Feature Tour & Verified Examples (01 to 53)

| Feature | Example Script | Description |
| :--- | :--- | :--- |
| **Basic Math** | `examples/01_basic_math.py` | Single remote function execution with streaming logs |
| **Parallel Map** | `examples/02_parallel_map.py` | Concurrent fan-out map over multiple workers |
| **Custom Images & Volumes** | `examples/03_image_and_volume.py` | Debian slim + pip packages + persistent local disk |
| **Scale-to-Zero Webhooks** | `examples/04_web_endpoint.py` | `@app.web_endpoint()` public HTTP scale-to-zero API |
| **Automated Cron Jobs** | `examples/05_cron_scheduled_task.py` | Persistent background recurring jobs (`openmodal.Period`) |
| **Distributed State** | `examples/06_distributed_state.py` | `openmodal.Queue` & `openmodal.Dict` across remote containers |
| **Stateful Class Models** | `examples/07_class_model_caching.py`| `@app.cls` with `@openmodal.enter()` model weight warm-loading |
| **LLM Token Streaming** | `examples/08_token_streaming.py` | Generator streaming via `.remote_gen()` over WebSockets |
| **Container Keep-Warm** | `examples/09_keep_warm.py` | `keep_warm=30` container reuse achieving **0.045s warm latency** |
| **Specific GPU Routing** | `examples/10_gpu_filtering.py` | Route to specific hardware (`gpu="apple"`, `gpu="4090"`, etc.) |
| **Shared Cloud Volumes** | `examples/11_shared_cloud_volume.py` | `openmodal.Volume` with automated S3 / MinIO bidirectional sync |
| **Secret Management** | `examples/12_secrets_management.py` | Encrypted named & inline secrets (`openmodal.Secret`) |
| **Custom Dockerfile Image**| `examples/13_dockerfile_image.py` | `Image.from_dockerfile("./Dockerfile")` on-disk builds |
| **Concurrency Queuing** | `examples/14_concurrency_queue_buffering.py` | Automated worker capacity buffering & dispatch |
| **Async Background Jobs** | `examples/15_async_spawn.py` | Non-blocking `.spawn()` and `call.get()` handles |
| **Automatic Retries** | `examples/16_automatic_retries.py` | Automatic fault tolerance with exponential backoff on container crashes |
| **Resource Limits** | `examples/17_resource_constraints.py` | Enforcing Docker `--cpus` quota & `--memory` limits in cgroups |
| **Local Code Mounts** | `examples/18_local_mounts.py` | `openmodal.Mount` syncing local code into `/workspace` without rebuilding |
| **Lifecycle Exit Hooks** | `examples/19_lifecycle_exit.py` | Clean teardown with `@openmodal.exit()` after execution |
| **Production Deployment** | `examples/20_production_deploy_app.py`| `openmodal deploy my_app.py` for 24/7 web endpoints & crons |
| **Webhook Bearer Auth** | `examples/21_webhook_auth.py` | `@app.web_endpoint(auth=True)` Bearer token security |
| **CLI Runner & Entrypoints**| `examples/22_cli_entrypoint.py` | `openmodal run` and `@app.local_entrypoint()` CLI flag casting |
| **Raw Build Commands** | `examples/23_image_run_commands.py` | `Image.run_commands(...)` raw shell execution during image build |
| **Concurrency Throttling** | `examples/24_concurrency_limit.py` | Per-function concurrency limits (`concurrency_limit=N`) |
| **Starmap & Gather** | `examples/25_starmap_and_gather.py` | `fn.starmap(...)` and `openmodal.gather(*calls)` |
| **ASGI FastAPI Apps** | `examples/26_asgi_fastapi_app.py` | `@openmodal.asgi_app()` hosting full FastAPI apps with scale-to-zero |
| **Bake Build Assets** | `examples/27_image_run_function.py` | `Image.run_function(fn)` baking model weights into image layer |
| **Class Method CLI Runner**| `examples/28_cli_class_method.py` | `openmodal run app.py::Class.method` with flags and lifecycles |
| **Port Forwarding Tunnels** | `examples/29_port_forwarding.py` | `ports=[...]` / `@openmodal.forward()` exposing container ports |
| **ASGI WebSockets** | `examples/30_asgi_websockets.py` | Full bidirectional WebSocket streaming through ASGI app proxies |
| **Dynamic Micro-Batching** | `examples/31_dynamic_batching.py` | Dynamic batching with `max_batch_size=16` and `wait_ms=50` |
| **Distributed Workers** | `examples/32_distributed_workers.py` | PyTorch DDP / multi-node `workers=N` synchronization |
| **RBAC & Multi-Tenancy** | `examples/33_rbac_multitenancy.py` | Scoped API keys, organizations, and role permissions |
| **Telemetry & Cost Meter** | `examples/34_compute_telemetry_cost.py`| Microsecond billing, task cost, and cloud savings calculation |
| **MicroVM Sandbox** | `examples/35_microvm_sandbox.py` | Hardened Linux isolation (`cap_drop=ALL`, tmpfs, unprivileged) |
| **Hybrid Federation** | `examples/36_hybrid_federation.py` | Multi-region latency routing (`region="local"`, `region="cloud"`) |
| **DAG Workflows** | `examples/37_dag_workflows.py` | Stateful multi-step pipelines (`@app.workflow`, `.step()`) |
| **Prometheus Exporter** | `examples/38_prometheus_metrics.py` | Prometheus & OpenTelemetry `/metrics` endpoint |
| **Cloud-Burst Autoscaler** | `examples/39_cloud_burst_autoscaler.py`| BYOC worker auto-provisioning and idle scale-to-zero |
| **SSE Streaming Endpoints** | `examples/40_streaming_web_endpoint.py`| Real-time Server-Sent Events HTTP streaming for LLMs |
| **Shared Memory Store** | `examples/41_shared_memory_object_store.py`| Zero-copy POSIX shared memory buffers (`/dev/shm`) |
| **Model Artifact Registry** | `examples/42_model_artifact_registry.py`| Content-addressable chunked artifact storage with SHA-256 |
| **Memory State Snapshots** | `examples/43_memory_snapshots.py` | Freeze and restore runtime memory states (<15ms cold start) |
| **HA Clustering** | `examples/44_ha_control_plane.py` | Active-active multi-master clustering and leader election |
| **OpenAI-Compatible Gateway**| `examples/45_openai_compatible_gateway.py`| Drop-in `/v1/chat/completions` and `/v1/models` SSE/JSON |
| **Metered Billing & Stripe** | `examples/46_metered_billing_wallet.py`| Multi-tenant wallets, Stripe webhooks, and 402 gate |
| **Continuous Batching LLM**| `examples/47_vllm_continuous_batching.py`| `@app.llm(engine="vllm")` high-throughput model serving |
| **K8s Operator & Helm** | `examples/48_k8s_operator.py` | Custom Resource Definitions (CRDs) and Helm deployment |
| **Agentic Sandboxes** | `examples/49_programmatic_sandboxes.py`| Programmatic container creation (`openmodal.Sandbox.create`) |
| **Dynamic LoRA Swapping** | `examples/50_dynamic_lora_swapping.py`| Hot-swapping dynamic LoRA weights on top of base model |
| **Post-Mortem Debugger** | `examples/51_remote_debugger.py` | Interactive remote container exception inspection |
| **Vanity Domains & TLS** | `examples/52_custom_domains_ssl.py` | Custom domain SNI routing & automated ACME TLS certificates |
| **Dashboard DAG Graph & Web Shell**| `examples/53_dashboard_dag_terminal.py`| Visual workflow step graph & in-browser interactive terminal |

---

## 🛠️ CLI Reference

The `openmodal` CLI provides complete developer controls:

```bash
# 1. Ephemeral Execution (with type-cast CLI flags)
openmodal run examples/22_cli_entrypoint.py --count 10 --tag "Batch-1"
openmodal run examples/22_cli_entrypoint.py::square_compute --num 12

# 2. Permanent App Deployment & Lifecycle
openmodal deploy examples/20_production_deploy_app.py
openmodal app list
openmodal app stop ai-service-prod

# 3. Live Cluster & Process Telemetry
openmodal ps
openmodal cancel <task_id>
openmodal logs <task_id> [--follow]
openmodal status

# 4. Volume File Management
openmodal volume put my-weights ./llama3.bin /checkpoints/llama3.bin
openmodal volume ls my-weights --path /checkpoints
openmodal volume get my-weights /checkpoints/llama3.bin ./local_llama3.bin
openmodal volume rm my-weights /checkpoints/llama3.bin

# 5. Interactive Container Terminal Shell
openmodal shell --image python:3.10-slim
openmodal shell --gpu apple

# 6. Interactive Port Forwarding & Tunnels
openmodal tunnel 8000
openmodal tunnel 8080 --image python:3.10-slim

# 7. Worker Node Joiner (Run on any machine with Docker)
openmodal worker join --server http://<ip>:8080 --token cluster-secret-token

# 8. Secrets Management
openmodal secret set huggingface HF_TOKEN=hf_abc123
openmodal secret list
openmodal secret delete huggingface

# 9. Interactive Authentication & Saved Credentials
openmodal login --server http://localhost:8080 --token dev-secret-key
openmodal token set dev-secret-key

# 10. Automated Regression Test Suite Runner
openmodal test                    # Run all 30 examples
openmodal test "01*"              # Filter by pattern
openmodal test --stop-on-fail     # Fast fail on errors

# 11. One-Click GPU Jupyter Lab Launcher
openmodal launch jupyter --port 8888 --gpu apple

# 12. Multi-Tenant Organizations & Scoped RBAC API Keys
openmodal org list
openmodal org create "AI Research Labs"
openmodal token list
openmodal token create "ci-pipeline" --role member
openmodal token create "auditor" --role read_only
openmodal token revoke <key_id>

# 13. Compute Telemetry & Cost Savings Metering
openmodal usage
openmodal usage --app telemetry-demo-app

# 14. Multi-Tenant Wallet & Cloud Metering
openmodal billing status
openmodal billing topup 50.00 --org default-org

# 15. OpenAI-Compatible Model Serving Engines
openmodal llm list

# 16. Programmatic Agentic Sandboxes
openmodal sandbox list

# 17. Dynamic LoRA Adapters
openmodal lora list

# 18. Custom Vanity Domains & TLS
openmodal domain list
openmodal domain add api.company.com --app my-app --endpoint api_fn
openmodal domain remove api.company.com

# 19. Interactive Remote Post-Mortem Debugger
openmodal debug examples/51_remote_debugger.py
```

---

## 💻 Developer Experience (SDK)

### 1. Dynamic Micro-Batching (`batched=True`, `max_batch_size=16`, `wait_ms=50`)
```python
# Automatically groups concurrent single-item callers into batched tensor evaluations
@app.function(batched=True, max_batch_size=4, wait_ms=100)
def embed_batch(texts: list) -> list:
    return [model.encode(t) for t in texts]

# Dispatched across multiple threads:
# Callers call embed_batch.remote("sentence") individually,
# but OpenModal executes them in batches of size 4 on the GPU!
```

### 2. Multi-Worker Distributed Training (`workers=N` / `distributed=True`)
```python
# Auto-injected RANK, WORLD_SIZE, and MASTER rendezvous coordinates
@app.function(workers=4, gpu="apple")
def distributed_trainer(epoch: int):
    import os
    rank = int(os.environ["RANK"])
    world_size = int(os.environ["WORLD_SIZE"])
    # Run distributed training / DDP across 4 nodes
    ...

results = distributed_trainer.remote(epoch=1)
```

### 3. Interactive Real-Time Progress Bar for `.map()` & `.starmap()`
```python
@app.function()
def process_data(val: int):
    return val * 10

# Live ASCII progress bar in your terminal during execution:
# ⚡ [OpenModal Map] [====================] 100/100 tasks (1.82s) 100%
results = list(process_data.map(range(100)))
```

### 2. LLM Token Streaming (`yield` generator)
```python
import openmodal
app = openmodal.App("streaming-app")

@app.function()
def stream_llm(prompt: str):
    for token in ["Hello", " ", "from", " ", "OpenModal!"]:
        yield token

# Consumed in real-time on your laptop:
for token in stream_llm.remote_gen("prompt"):
    print(token, end="", flush=True)
```

### 2. Container Keep-Warm (`keep_warm=300`)
```python
# Keeps container instance alive for 300 seconds (5 min) after call
@app.function(keep_warm=300)
def fast_inference(data: list):
    return [x * 2 for x in data]  # Subsequent warm calls execute in ~0.05s!
```

### 3. Specific GPU Filtering (`gpu="4090"`, `gpu="A100"`, `gpu="apple"`)
```python
@app.function(gpu="4090")  # Only routes to worker nodes with an RTX 4090
def train_model():
    ...
```

### 4. Shared Cloud Storage for Volumes (S3/MinIO Sync)
```python
volume = openmodal.Volume.persisted(
    name="shared-checkpoints",
    s3_bucket="my-model-weights",
    s3_prefix="checkpoints/v1"
)

@app.function(volumes={"/checkpoints": volume})
def save_checkpoint():
    with open("/checkpoints/model.bin", "w") as f:
        f.write("weights")
    # Automatically synced up to S3 upon completion!
```

### 5. Hardened MicroVM Sandbox Isolation (`sandbox="microvm"`)
```python
# Drops all Linux kernel capabilities (cap_drop=ALL), enforces no-new-privileges,
# restricts pids_limit=64, and mounts ephemeral restricted tmpfs on /tmp
@app.function(sandbox="microvm", memory="512MiB")
def execute_untrusted_script(script_code: str):
    import os
    # Safely isolated from host and other container namespaces
    return {"status": "SECURE", "pid": os.getpid()}
```

### 6. Cross-Region Hybrid Worker Federation (`region="name"`)
```python
# Pinned to local edge cluster
@app.function(region="local")
def process_local_stream(data: bytes):
    ...

# Pinned to low-latency cloud GPU region (or 503 fallback if no worker in region)
@app.function(region="us-east-1", gpu="4090")
def cloud_heavy_inference(batch: list):
    ...
```

### 7. DAG Workflow Pipeline Orchestration (`@app.workflow`)
```python
@app.workflow()
def ml_pipeline(dataset_name: str):
    raw = fetch_data.step(dataset_name)
    cleaned = preprocess.step(raw)
    metrics = train_model.step(cleaned)
    return metrics

# Automatically resolves DAG dependencies, executes ready nodes topologically,
# pipes outputs between steps, and handles step-level retries:
res = ml_pipeline.run("customer_churn_q3")
```

### 8. Prometheus & OpenTelemetry Metrics Engine (`/metrics`)
```bash
# Query live Prometheus exposition format:
curl http://localhost:8080/metrics

# CLI terminal dashboard:
openmodal metrics
```

### 9. Cloud-Bursting BYOC Autoscaler
```bash
# View live queue pressure, cloud workers, and scaling events:
openmodal autoscale status

# Trigger immediate queue drain check:
openmodal autoscale trigger
```

### 10. Real-Time Token Streaming Web Endpoints (`stream=True` + SSE)
```python
# Simulates token-by-token LLM generation yielding Server-Sent Events (SSE)
@app.web_endpoint(method="POST", stream=True)
def stream_llm(prompt: str):
    for token in ["Hello", " ", "world", " ", "from", " ", "OpenModal!"]:
        yield {"token": token}

# Client consumes real-time SSE stream via curl or HTTP client:
# curl -N -X POST http://localhost:8080/web/streaming-app/stream_llm -H "Accept: text/event-stream"
```

### 11. Zero-Copy Shared Memory Object Store (`openmodal.put` / `openmodal.get`)
```python
import openmodal, array

# Zero-copy memory buffer allocation in /dev/shm
arr = array.array('d', [1.0, 2.0, 3.0, 4.0])
ref = openmodal.put(arr)

# Microsecond zero-copy read without serialization overhead
view = openmodal.get(ref)
```

### 12. Content-Addressable Model Artifact Registry (`openmodal.Artifact`)
```python
# Versioned model storage with SHA-256 chunk deduplication
art = openmodal.Artifact("mistral-7b", version="v1")
art.upload_file("model.safetensors")
art.upload_file("config.json")

# Download and verify checksum integrity
art.download("./local_cache")

# Mount directly into remote container filesystem
@app.function(volumes=art.mount("/models/mistral"))
def generate_text():
    ...
```

### 13. Memory State Snapshots & Instant Cold-Start Restore (`snapshot=True`)
```python
# Freezes initialized neural network memory state to high-speed disk snapshots,
# cutting cold start initialization latency by 28x+ (from seconds to milliseconds)!
@app.function(snapshot=True)
def run_model():
    if openmodal.Snapshot.exists("llama3_pretrained"):
        model = openmodal.Snapshot.restore("llama3_pretrained")  # < 12ms restore!
    else:
        model = load_heavy_weights()
        openmodal.Snapshot.create("llama3_pretrained", model)
    return model.predict(...)
```

### 14. High-Availability (HA) Control Plane Clustering
```bash
# Inspect active control plane replicas, storage backend, and elected leader:
openmodal cluster ha
```

### 15. Drop-in OpenAI-Compatible Gateway (`/v1/chat/completions`)
```python
# Direct drop-in replacement for OpenAI SDK, LangChain, Cursor, and OpenWebUI:
from openai import OpenAI

client = OpenAI(
    base_url="http://localhost:8080/v1",
    api_key="dev-secret-key"
)

# Real-time token streaming with automatic micro-metering:
stream = client.chat.completions.create(
    model="meta-llama/Meta-Llama-3-8B-Instruct",
    messages=[{"role": "user", "content": "Explain serverless GPU orchestration."}],
    stream=True
)
for chunk in stream:
    print(chunk.choices[0].delta.content or "", end="", flush=True)
```

### 16. Continuous Batching Native LLM Engine (`@app.llm`)
```python
# Automatically provisions high-throughput continuous batching inference
# and registers model into the OpenAI-compatible gateway:
@app.llm(
    model="deepseek-ai/DeepSeek-V3",
    engine="vllm",
    context_length=32768,
    gpu="H100"
)
def serve_deepseek(prompt: str):
    return f"DeepSeek-V3 response to: {prompt}"
```

### 17. Multi-Tenant Metered Billing & Stripe Credit Wallet
```bash
# Check organization wallet balance & transactions:
openmodal billing status --org my-org

# Recharges automatically via Stripe webhook (checkout.session.completed)
# or via CLI top-up:
openmodal billing topup 25.00 --org my-org

# Requests from accounts with $0 balance automatically trigger:
# HTTP 402 Payment Required: Insufficient wallet balance
```

### 18. Kubernetes (K8s) Operator & Helm Chart Deployment
```bash
# Install OpenModal Control Plane and GPU Worker DaemonSet on K8s via Helm:
helm install openmodal ./deploy/k8s/helm -n openmodal-system --create-namespace

# Apply Custom Resource Definitions (CRDs):
kubectl apply -f deploy/k8s/crds/openmodal_crd.yaml
```

### 19. Programmatic Agentic Sandboxes (`openmodal.Sandbox`)
```python
# Programmatic container execution for AI agents (Claude Computer Use, AutoGen, CrewAI):
with openmodal.Sandbox.create(image="python:3.10-slim", cpu=2.0, memory="4GiB") as sb:
    proc = sb.exec("python", "-c", "import sys; print('Output from agent!')")
    print(proc.stdout.read())  # "Output from agent!"
    assert proc.wait() == 0
# Sandbox automatically terminated and cleaned up!
```

### 20. Multi-Tenant Dynamic LoRA Adapter Swapping (`@app.lora`)
```python
# Dynamic LoRA adapter hot-swapping on top of cached base model with zero weight reloading:
@app.lora(base_model="meta-llama/Meta-Llama-3-8B-Instruct", adapter_name="finance-lora-v1")
def serve_finance(prompt: str):
    ...

# Client requests can specify lora_adapter in OpenAI API calls:
# POST /v1/chat/completions {"model": "meta-llama/Meta-Llama-3-8B-Instruct", "lora_adapter": "finance-lora-v1", ...}
```

### 21. Interactive Remote Post-Mortem Debugger (`openmodal debug`)
```bash
# Run remote script with post-mortem debug hook:
openmodal debug examples/51_remote_debugger.py

# When an unhandled exception occurs in a remote container, OpenModal pauses
# the failing container and attaches an interactive remote session to your terminal.
```

### 22. Custom Vanity Domains & Automated Let's Encrypt TLS
```bash
# Map custom subdomain directly to scale-to-zero function or ASGI app:
openmodal domain add api.mycompany.com --app my-app --endpoint api_handler

# Automatic ACME HTTP-01 challenge response & TLS provisioning:
# curl https://api.mycompany.com/ -> routes directly to container!
```

---

## 💰 Monetization Roadmap (Coolify-Style BYOC)

1. **Free / Community Edition**: Users run the agent and control plane self-hosted.
2. **Hosted Cloud Control Plane ($19/month)**:
   - You host the Control Plane web app ($0 server compute cost for you, since customers run the compute).
   - Customers connect their workers with a single command.
   - You provide team management, API keys, persistent log history, and alerts.
