# ⚡ OpenModal v0.4.0

> **Open-source, self-hosted serverless Python cloud platform for any GPU or CPU node.**  
> Turn your home gaming PC, office workstations, or cheap cloud instances into a private Modal.com.

---

## 🏗️ Architecture (Model B: Bring-Your-Own-Compute / BYOC)

```
[ Developer Laptop ]
       │
       ▼  `python my_script.py` (via @app.function & .remote() / .remote_gen())
┌────────────────────────────────────────────────────────┐
│ Control Plane (FastAPI + WebSocket Gateway)            │
│ • Manages user API keys & cluster worker tokens        │
│ • Live Dark-Mode Web Dashboard at :8080/dashboard      │
│ • Dispatches tasks & relays real-time log & token streams│
│ • SQLite persistence across restarts                   │
│ • Automated Cron / Period Background Scheduler         │
│ • Distributed Key-Value Store & Distributed Queues     │
│ • Specific GPU Hardware Routing (e.g. 4090, A100, MPS) │
└──────────────────────────┬─────────────────────────────┘
                           │ (Outbound WebSocket - works behind NAT / Wi-Fi)
                           ▼
┌────────────────────────────────────────────────────────┐
│ Worker Node (Customer / User Machine)                  │
│ • Runs `openmodal-agent` daemon                        │
│ • Auto-detects NVIDIA GPUs (via nvidia-smi) & Apple MPS│
│ • Fast Container Keep-Warm Pool (0ms warm latency)    │
│ • S3 / MinIO Shared Volume Synchronization             │
│ • Executes functions in isolated Docker containers     │
│ • Streams stdout/stderr & LLM tokens in real time      │
└────────────────────────────────────────────────────────┘
```

---

## 🚀 Quick Start (Running in 3 Steps)

### Step 1: Start the Control Plane
```bash
./run_control_plane.sh
```
* **Web Dashboard**: [http://localhost:8080/dashboard](http://localhost:8080/dashboard)
* **API Documentation**: [http://localhost:8080/docs](http://localhost:8080/docs)

### Step 2: Start a Worker Agent Node
On any machine with Docker installed (local Mac, gaming PC, or cloud VM):
```bash
./run_agent.sh
```
The agent automatically connects outbound to the Control Plane and reports hardware specifications (CPUs, RAM, GPUs). You will see it appear live on the dashboard!

### Step 3: Run Remote Functions!
```bash
source .venv/bin/activate
python examples/08_token_streaming.py
```

---

## 🌟 Feature Tour & Verified Examples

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
| **Container Keep-Warm** | `examples/09_keep_warm.py` | `keep_warm=30` container reuse achieving **0.05s warm latency** |
| **Specific GPU Routing** | `examples/10_gpu_filtering.py` | Route to specific hardware (`gpu="apple"`, `gpu="4090"`, etc.) |
| **Shared Cloud Volumes** | `examples/11_shared_cloud_volume.py` | `openmodal.Volume` with automated S3 / MinIO bidirectional sync |
| **Secret Management** | `examples/12_secrets_management.py` | Encrypted named & inline secrets (`openmodal.Secret`) |
| **Custom Dockerfile Image**| `examples/13_dockerfile_image.py` | `Image.from_dockerfile("./Dockerfile")` on-disk builds |
| **Concurrency Queuing** | `examples/14_concurrency_queue_buffering.py` | Automated worker capacity buffering & dispatch |
| **Interactive Shell CLI** | `openmodal shell --image=python:3.10-slim` | Live interactive terminal inside remote container |

---

## 💻 Developer Experience (SDK)

### 1. LLM Token Streaming (`yield` generator)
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

---

## 💰 Monetization Roadmap (Coolify-Style BYOC)

1. **Free / Community Edition**: Users run the agent and control plane self-hosted.
2. **Hosted Cloud Control Plane ($19/month)**:
   - You host the Control Plane web app ($0 server compute cost for you, since customers run the compute).
   - Customers connect their workers with a single command.
   - You provide team management, API keys, persistent log history, and alerts.
