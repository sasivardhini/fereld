# Changelog

## Unreleased (Mainline Preview)
- Added universal `openmodal.yaml` manifest engine (`control_plane/manifest.py`), 10 complete multi-service AI stack templates, and `openmodal init --template` / `plan` / `deploy` / `destroy` CLI support.
- Enforced default server-side, action-bound, single-use approvals for agent identities across deploy, rollback, and manifest mutations, with full deployment parameter hash binding.
- Added tenant-scoped (`org_id`) ownership for Temporal workflows and SkyPilot clusters, eliminated host shell execution in Temporal activities, and verified inference PID command ownership before signaling.
- Added `install.sh` (`--upgrade`, `--uninstall`, `--doctor`), `scripts/doctor.py`, `scripts/setup_wizard.py`, `scripts/qualify_cuda.py`, and static GitHub Pages site (`docs/index.html`).
