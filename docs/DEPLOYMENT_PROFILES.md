# OpenModal 2.0 Supported Deployment Profiles

1. **Lightweight Local / Trusted Single-Node:**
   - SQLite WAL + Docker Engine (`./install.sh && ./openmodal_up.sh`)
2. **Production HA Cluster:**
   - PostgreSQL 17 (`psycopg_pool`, `FOR UPDATE OF t SKIP LOCKED`) + Multiple Control-Plane Replicas (`scheduler_leases`) + Caddy/Traefik Gateway + gVisor (`runsc`) / Kata Workers (`deploy/docker-compose.postgres.yml` or Kubernetes Helm chart `deploy/k8s/helm/`)
