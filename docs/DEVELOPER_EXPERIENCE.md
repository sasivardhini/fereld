# OpenModal Developer Experience

## Onboarding & Diagnostics
- Single-command install: `./install.sh` (supports `amd64` and `arm64`, Python 3.9+, automatic `.venv` setup, and environment diagnostics).
- Upgrade & safe uninstall: `./install.sh --upgrade` and `./install.sh --uninstall` (preserves SQLite database unless `--purge` is passed).
- Diagnostics: `./install.sh --doctor` or `python scripts/doctor.py --json` checks Python, Docker daemon, `runsc`, `nvidia-smi` GPUs, database backend, and control-plane `/health`.
- Start the control plane and loopback worker with `./openmodal_up.sh`. Startup succeeds after database readiness and worker registration. Loopback development credentials are generated at `~/.openmodal/dev-secrets.json`.
- Stop this checkout’s services with `./openmodal_down.sh`. Stop any services started by a prior checkout before upgrading to the new launcher.
