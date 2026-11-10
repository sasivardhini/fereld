# ⚡ OpenModal

> **Open-source, self-hosted serverless Python compute platform for any GPU or CPU node.**  
> Turn your home gaming PC, office workstations, or cloud instances into a private Modal.com.

---

## 🏗️ Architecture (Model B: Bring-Your-Own-Compute)

```
[ Developer Laptop ]
       │
       ▼  `python my_script.py` (via @app.function & .remote())
┌────────────────────────────────────────────────────────┐
│ Control Plane (FastAPI + WebSocket Gateway)            │
│ • Manages user API keys & cluster worker tokens        │
│ • Live Web Dashboard at http://localhost:8080          │
│ • Dispatches tasks & relays real-time log streams      │
└──────────────────────────┬─────────────────────────────┘
                           │ (Outbound WebSocket - works behind NAT / Wi-Fi)
                           ▼
┌────────────────────────────────────────────────────────┐
│ Worker Node (Customer / User Machine)                  │
│ • Runs `openmodal-agent`                               │
│ • Auto-detects NVIDIA GPUs, vCPUs, RAM                 │
│ • Executes functions in isolated Docker containers     │
│ • Streams stdout/stderr back in real time              │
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

### Step 3: Run Your First Remote Serverless Function!
In another terminal:
```bash
source .venv/bin/activate
python examples/01_basic_math.py
```

---

## 💻 Developer Experience (SDK)

Write standard Python with `@app.function`:

```python
import openmodal

app = openmodal.App("my-pipeline")

@app.function(image="python:3.10-slim", gpu=False)
def process_data(limit: int):
    import platform
    print(f"Running remotely on: {platform.system()}")
    return sum(i * i for i in range(limit))

if __name__ == "__main__":
    # Calls remote worker, streams logs, and returns value:
    result = process_data.remote(100_000)
    print("Result:", result)
    
    # Or run in parallel across multiple workers:
    results = process_data.map([10, 20, 30, 40])
    print("Parallel Results:", results)
```

---

## 💰 Monetization Roadmap (Coolify-Style BYOC)

1. **Free / Community Edition**: Users run the agent and control plane self-hosted.
2. **Hosted Cloud Control Plane ($19/month)**:
   - You host the Control Plane web app (zero server cost for you, since customers run the compute).
   - Customers connect their workers with a single command.
   - You provide team management, API keys, persistent log history, and alerts.

