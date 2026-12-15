# Changelog

## 1.7.0 (Python SDK) / 2.1.0 (TypeScript SDK)

- Renamed OpenModal to Fereld across the code, CLI, docs, examples and deploy files.
- Old names still work for now: `import openmodal`, the `openmodal` and `openmodal-mcp` commands, `openmodal_up.sh` / `openmodal_down.sh`, `OPENMODAL_*` environment variables, an existing `~/.openmodal` directory, `openmodal.db` and `.openmodal.pids`, and `OpenModalClient` in the TypeScript SDK.
- Changed without an alias: Prometheus metric names (`openmodal_*` is now `fereld_*`), the Kubernetes CRD group (`compute.fereld.com`), the Compose volume name, the Temporal workflow type and the MCP tool names. Update dashboards, CRDs and MCP client configs that use the old names.
- Fixed the dashboard, which did not load any data because of a syntax error in its script.
- Removed the "estimated cloud savings" figure; it was a fixed multiple of the self-hosted cost, not a measurement.
- Plain console output (no emoji or banners).

## Unreleased (Mainline Preview)
- Added universal `openmodal.yaml` manifest parsing and dependency planning (`control_plane/manifest.py`), 10 AI stack templates, `fereld plan`, and `reconcile_manifest` / `rollback_manifest` for `managed_service` + Docker-backed `app` services (`FERELD_HOSTING_RUNTIME=docker`, failing closed for unprovisionable services).
- Enforced default server-side, action-bound, single-use approvals for agent identities across deploy, rollback, and manifest mutations, with full deployment parameter hash binding.
- Added tenant-scoped (`org_id`) ownership for Temporal workflows and SkyPilot clusters, eliminated host shell execution in Temporal activities, and verified inference PID command ownership before signaling.
- Added `install.sh` (`--upgrade`, `--uninstall`, `--doctor`), `scripts/doctor.py`, `scripts/setup_wizard.py`, `scripts/qualify_cuda.py`, and static GitHub Pages site (`docs/index.html`).
