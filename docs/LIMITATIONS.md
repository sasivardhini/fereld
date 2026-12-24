# Limitations

Fereld is a developer preview for developers, homelabs, and private clusters. The status of each feature is in [DEPLOYMENT_PROFILES.md](DEPLOYMENT_PROFILES.md).

## Known Technical & Qualification Boundaries
1. **Unverified Multi-Tenant Hostile Code:** While `runsc` (gVisor) + `--internal` Docker networking + proxy filtering are tested locally, an independent penetration test for hostile public workloads has not been completed.
2. **External GPU & Cloud Hardware:** `nvidia-smi` passthrough and Kubernetes Helm deployment exist, but live multi-GPU training and vLLM/SGLang GPU benchmarks require external GPU hardware.
3. **Public ACME TLS:** Local DAG workflow recovery is verified; public ACME certificate issuance remains unqualified.
4. **Scale & Soak Qualification:** 100,000 PostgreSQL queued task claims are verified locally; a 7-day 1,000-live-worker reliability soak test has not been executed.
5. **No independent review:** No external security review or penetration test has been done. CI runs on GitHub-hosted runners only.
6. **Inference child processes:** Inference child processes can be managed by their launching process. Use an OS supervisor for management across control-plane restarts.
