# Deployment profiles

Support status follows [CAPABILITIES.md](CAPABILITIES.md).

1. **Single node (Beta)**
   - SQLite WAL and Docker Engine (`./install.sh && ./fereld_up.sh`).
   - The recommended setup for a trusted individual or small team.

2. **Single control plane on PostgreSQL (Beta)**
   - PostgreSQL 17 with `psycopg_pool` and `FOR UPDATE SKIP LOCKED` task claims (`deploy/docker-compose.postgres.yml`).
   - Recommended once several people or workers share one cluster.

3. **Multiple control-plane replicas (Experimental)**
   - PostgreSQL 17, several control-plane replicas sharing `scheduler_leases`, a Caddy or Traefik gateway, and gVisor (`runsc`) or Kata workers (`deploy/docker-compose.postgres.yml` or the Helm chart in `deploy/k8s/helm/`).
   - Leader failover has been measured only with two processes on one host. Replicas on separate machines, replicated PostgreSQL, gateway failover and network partitions have not been tested.
   - Do not rely on this profile for availability until you have run those tests yourself.
   - The Helm chart refers to `fereld/control-plane` and `fereld/worker-agent` images that are not published to any registry yet. Build and push your own and set `image.repository`.
