# OpenModal Preview Limitations

OpenModal is currently a **trusted-workload preview** for developers, homelabs, and private clusters.

## Known Technical & Qualification Boundaries
1. **Unverified Multi-Tenant Hostile Code:** While `runsc` (gVisor) + `--internal` Docker networking + proxy filtering are tested locally, bare-metal Firecracker/Kata KVM isolation and an independent penetration test have not been completed.
2. **External GPU & Cloud Hardware:** `nvidia-smi` passthrough and SkyPilot/Ray/Kubernetes adapters exist, but live multi-GPU training, vLLM/SGLang GPU benchmarks, and cloud bursting require external GPU hardware and authorized cloud credentials.
3. **External Temporal & Public ACME TLS:** Local DAG workflow recovery is verified; live external Temporal cluster workers and public ACME DNS-01/HTTP-01 certificate issuance require external infrastructure.
4. **Scale & Soak Qualification:** 100,000 PostgreSQL queued task claims are verified locally; a 7-day 1,000-live-worker reliability soak test has not been executed.
5. **Remote CI & Public Launch:** GitHub Actions runs and branch protection must be verified in the GitHub UI before switching the repository from Private to Public.
