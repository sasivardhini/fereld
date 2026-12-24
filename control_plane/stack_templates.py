"""Built-in application stacks offered by `fereld init` and the dashboard."""
from __future__ import annotations

from typing import Any, Dict

STACK_TEMPLATES: Dict[str, Dict[str, Any]] = {
    "private-chatgpt": {
        "title": "Private ChatGPT Alternative",
        "target_users": "Local AI enthusiasts",
        "yaml": """version: "1"
name: private-chatgpt
services:
  database:
    template: postgres
  inference:
    engine: ollama
    model: qwen2.5:0.5b
  webui:
    template: open-webui
    depends_on: [database, inference]
policies:
  network: private
  auto_recovery: true
  cloud_spending: disabled
""",
    },
    "private-rag": {
        "title": "Private Document RAG",
        "target_users": "Businesses handling confidential data",
        "yaml": """version: "1"
name: private-rag
services:
  database:
    template: postgres
  vectors:
    template: qdrant
  inference:
    engine: ollama
    model: qwen2.5:0.5b
  api:
    template: fastapi
    depends_on: [database, vectors, inference]
policies:
  network: private
  auto_recovery: true
  cloud_spending: disabled
""",
    },
    "coding-agent-workspace": {
        "title": "AI Coding-Agent Workspace",
        "target_users": "Software developers",
        "yaml": """version: "1"
name: coding-agent-workspace
services:
  database:
    template: postgres
  cache:
    template: redis
  worker:
    runtime: python
    cpu: 2
  api:
    template: fastapi
    depends_on: [database, cache, worker]
policies:
  network: private
  auto_recovery: true
  cloud_spending: disabled
""",
    },
    "multi-gpu-inference": {
        "title": "Multi-GPU Inference Cluster",
        "target_users": "AI startups",
        "yaml": """version: "1"
name: multi-gpu-inference
services:
  vllm_primary:
    engine: vllm
    model: meta-llama/Llama-3.1-8B-Instruct
  sglang_secondary:
    engine: sglang
    model: Qwen/Qwen2.5-7B-Instruct
  observability:
    template: langfuse
    depends_on: [vllm_primary, sglang_secondary]
policies:
  network: private
  auto_recovery: true
  cloud_spending: disabled
""",
    },
    "ai-image-gen": {
        "title": "AI Image Generation Platform",
        "target_users": "Creators",
        "yaml": """version: "1"
name: ai-image-gen
services:
  artifacts:
    template: minio
  studio:
    template: comfyui
    depends_on: [artifacts]
policies:
  network: private
  auto_recovery: true
  cloud_spending: disabled
""",
    },
    "private-voice-ai": {
        "title": "Private Voice AI Application",
        "target_users": "AI developers",
        "yaml": """version: "1"
name: private-voice-ai
services:
  cache:
    template: redis
  inference:
    engine: ollama
    model: qwen2.5:0.5b
  voice_api:
    template: fastapi
    depends_on: [cache, inference]
policies:
  network: private
  auto_recovery: true
  cloud_spending: disabled
""",
    },
    "ai-automation-n8n": {
        "title": "AI Automation with n8n",
        "target_users": "Small businesses",
        "yaml": """version: "1"
name: ai-automation-n8n
services:
  database:
    template: postgres
  inference:
    engine: ollama
    model: qwen2.5:0.5b
  automation:
    template: n8n
    depends_on: [database, inference]
policies:
  network: private
  auto_recovery: true
  cloud_spending: disabled
""",
    },
    "distributed-python": {
        "title": "Distributed Python Execution",
        "target_users": "Python engineers",
        "yaml": """version: "1"
name: distributed-python
services:
  database:
    template: postgres
  broker:
    template: redis
  worker:
    runtime: python
    cpu: 4
    depends_on: [database, broker]
policies:
  network: private
  auto_recovery: true
  cloud_spending: disabled
""",
    },
    "nextjs-ai-saas": {
        "title": "Full-Stack Next.js AI SaaS",
        "target_users": "Startup founders",
        "yaml": """version: "1"
name: nextjs-ai-saas
services:
  database:
    template: pgvector
  cache:
    template: valkey
  backend:
    template: fastapi
    depends_on: [database, cache]
  frontend:
    template: nextjs
    depends_on: [backend]
policies:
  network: private
  auto_recovery: true
  cloud_spending: disabled
""",
    },
    "ai-research-lab": {
        "title": "Private AI Research Environment",
        "target_users": "Researchers",
        "yaml": """version: "1"
name: ai-research-lab
services:
  vectors:
    template: qdrant
  artifacts:
    template: minio
  observability:
    template: langfuse
  worker:
    runtime: python
    cpu: 4
    depends_on: [vectors, artifacts, observability]
policies:
  network: private
  auto_recovery: true
  cloud_spending: disabled
""",
    },
}
