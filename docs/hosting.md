# OpenModal Host (operator-side preview)

OpenModal now includes a local Docker Compose lifecycle CLI for trusted operators, separate from Python serverless execution. It requires Docker Engine and a recent Docker Compose v2 plugin supporting up --wait and --wait-timeout. Run on the host that owns the Docker daemon, or with an intentionally configured trusted Docker context.

```sh
openmodal host validate --project demo --file examples/hosting/compose.yaml
openmodal host deploy --project demo --file examples/hosting/compose.yaml
openmodal host status --project demo --file examples/hosting/compose.yaml
openmodal host logs --project demo --file examples/hosting/compose.yaml --tail 100
openmodal host stop --project demo --file examples/hosting/compose.yaml
openmodal host remove --project demo --file examples/hosting/compose.yaml --yes
```

The deployment validates the manifest then starts/builds services and waits for healthy/running containers. Define healthchecks for meaningful readiness. A failed deployment can leave partial changes; there is no automatic rollback; versioned releases support an explicit source/configuration rollback as described below. Keep the manifest and environment files available for lifecycle commands. Removal retains named volumes by default. Docker contexts and project names determine which containers are affected.

You can host persistent HTTP services, database containers, or multi-service stacks defined by your Compose file. Docker privileges are equivalent to administrative host access; never execute untrusted manifests or expose these operations through a public control-plane API. The command does not implement tenant isolation, a deployment database, GitHub webhooks, automatic public domains, database provisioning UI or multi-host scheduling. Use a separately configured reverse proxy and backup strategy.

For CI/CD, run the deploy command from a trusted release pipeline with access to the Docker host and a reviewed, checked-out commit. Do not execute arbitrary pull-request code on privileged deployment runners. Restrict production credentials, serialize deployments and test rollbacks independently.

## Git-based releases and rollback (Linux/macOS)

Deploy only from a trusted local Git repository. The source must already be checked out or fetched by the operator or a trusted CI pipeline. No remote URLs or unreviewed pull-request code are accepted by this workflow.

```sh
openmodal host git-deploy --project demo --repo ./app --ref HEAD --file compose.yaml
openmodal host history --project demo
openmodal host rollback --project demo --release RELEASE_ID --yes
```

A separate checkout of the resolved commit is retained for every deployment. Uncommitted source changes are excluded. The manifest must be tracked and inside the checkout. Release operations use a local filesystem lock, store history atomically, and are scoped to the selected Docker context and endpoint. By default the state is under ~/.local/state/openmodal/hosting; set OPENMODAL_HOST_STATE_DIR to use a persistent, private directory. Use the same account, state directory and Docker context across release operations. This does not coordinate independent operators or multiple hosts.

Use a dedicated Compose project name: release upgrades and rollbacks remove orphan service containers belonging to that project, but do not delete named volumes. Do not mix direct host lifecycle commands or independent deployment pipelines with release operations on the same project. Failed or interrupted releases may have partially changed Docker state. History's current field means the last successful release, not a guarantee that live containers match it. Inspect live state before retrying or explicitly roll back to a previous successful release ID.

Rollback reapplies the previous tracked source and Compose configuration; it is not a data restore, immutable image rollback or zero-downtime guarantee. Pin image digests and build dependencies for reproducibility. Keep persistent application data outside release checkouts; tracked bind mounts should be read-only. Do not commit secrets. External environment values, ignored files, mutable images and database migrations are not versioned or reversed. Submodules and Git LFS content are not automatically provisioned. Retained checkouts consume disk and must be managed with care because running containers may mount them.

For GitHub Actions, a trusted release pipeline can check out the approved commit and call git-deploy on the deployment host. This is a CLI integration, not a GitHub App or webhook receiver. Do not expose the Docker socket to untrusted jobs.
