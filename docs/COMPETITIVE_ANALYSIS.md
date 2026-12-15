# OpenModal 2.0 — Competitive Analysis

This document compares OpenModal's **verified current capabilities** (at `f3058bf+`) against established platforms, clearly separating implemented self-hosted functionality from unverified cloud/GPU/scale gates.

| Domain | OpenModal Status | Competing Platforms | Honest Gap Summary |
| --- | --- | --- | --- |
| Application Hosting | Git checkout, bounded `deque` builds, Caddy deploy/health-check/immutable rollback, managed Redis/PostgreSQL verified locally | Coolify, Dokploy, Railway | Lacks live public ACME TLS test, GitLab/Bitbucket live webhook E2E, and multi-server remote provisioning |
| Serverless Compute | Remote Python functions, Docker worker execution (`cold=2085.86ms`, `warm=83.27ms`), queues/KV/volumes/webhooks | Modal, OpenFaaS | Lacks hosted multi-tenant GPU fleet, cold-start image streaming, and live Ray/Kubernetes cluster validation |
| GPU & Cloud Infra | Exact `0`-free-VRAM accounting, SkyPilot YAML planner | Runpod, SkyPilot, Ray | Live SkyPilot cloud launch/termination and real NVIDIA CUDA/multi-GPU benchmarks remain pending |
| AI Inference | OpenAI-compatible APIs, LoRA registry, token metering, fail-closed `InferenceEngineAdapter` | vLLM, SGLang, BentoML | Live vLLM/SGLang/llama.cpp GPU serving and TTFT/TPOT benchmarks remain pending |
| Agent Sandboxes | Exact `gVisor`/`Kata`/`Firecracker` runtime matching, out-of-process browser sandbox with DNS/redirect/fail-closed egress | E2B, Daytona | Live CI `runsc` Playwright run, Firecracker/Kata MicroVM validation, and memory snapshots remain pending |
| Durable Workflows | Persistent SQL/PostgreSQL DAG engine and separate Temporal timer workflows | Temporal | Local Temporal completion and cancellation verified. Isolated task and DAG activities and external Temporal deployments remain unqualified |
| Enterprise Security & HA | Fail-closed RBAC hierarchy, cross-tenant isolation, audit hash chain, multi-process `scheduler_leader` takeover (`1.754s`), `pg_dump`/`psql` DR | Enterprise K8s / PaaS | Worker mTLS enforcement, remote CI verification, 7-day 1,000-worker soak, and independent pen-test remain pending |
