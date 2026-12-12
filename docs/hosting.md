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

The deployment validates the manifest then starts/builds services and waits for healthy/running containers. Define healthchecks for meaningful readiness. A failed deployment can leave partial changes; there is no automatic rollback. Keep the manifest and environment files available for lifecycle commands. Removal retains named volumes by default. Docker contexts and project names determine which containers are affected.

You can host persistent HTTP services, database containers, or multi-service stacks defined by your Compose file. Docker privileges are equivalent to administrative host access; never execute untrusted manifests or expose these operations through a public control-plane API. The command does not implement tenant isolation, a deployment database, GitHub webhooks, automatic public domains, database provisioning UI or multi-host scheduling. Use a separately configured reverse proxy and backup strategy.

For CI/CD, run the deploy command from a trusted release pipeline with access to the Docker host and a reviewed, checked-out commit. Do not execute arbitrary pull-request code on privileged deployment runners. Restrict production credentials, serialize deployments and test rollbacks independently.
