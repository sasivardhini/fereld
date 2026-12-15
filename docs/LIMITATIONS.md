# OpenModal Preview Limitations

OpenModal is currently a **trusted-workload preview** for developers, homelabs, and private clusters.

## Known Technical & Qualification Boundaries
1. **Unverified Multi-Tenant Hostile Code:** While `runsc` (gVisor) + `--internal` Docker networking + proxy filtering are tested locally, bare-metal Firecracker/Kata KVM isolation and an independent penetration test have not been completed.
2. **External GPU & Cloud Hardware:** `nvidia-smi` passthrough and SkyPilot/Ray/Kubernetes adapters exist, but live multi-GPU training, vLLM/SGLang GPU benchmarks, and cloud bursting require external GPU hardware and authorized cloud credentials.
3. **External Temporal & Public ACME TLS:** Local DAG workflow recovery is verified; Temporal supports durable timers on an operator-configured service. External clusters, isolated task dispatch, and public ACME certificate issuance remain unqualified.
4. **Scale & Soak Qualification:** 100,000 PostgreSQL queued task claims are verified locally; a 7-day 1,000-live-worker reliability soak test has not been executed.
5. **Remote CI & Public Launch:** The release gate requires successful GitHub Actions checks and enforced branch protection. GitHub currently denies access to branch protection on this private repository under the existing plan. Public preview requires owner approval.
6. **Provider upgrades:** Existing Temporal and SkyPilot records from user-facing Dict storage are excluded from the new ownership table. Reconcile external resources through the provider console or trusted CLI. Inference child processes can be managed by their launching process. Use an OS supervisor for management across control-plane restarts.
