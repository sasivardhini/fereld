# OpenModal Developer Experience

## Onboarding & Diagnostics
- Single-command install: `./install.sh` (supports `amd64` and `arm64`, Python 3.9+, automatic `.venv` setup, and environment diagnostics).
- Upgrade & safe uninstall: `./install.sh --upgrade` and `./install.sh --uninstall` (preserves SQLite database unless `--purge` is passed).
- Diagnostics: `./install.sh --doctor` or `python scripts/doctor.py --json` checks Python, Docker daemon, `runsc`, `nvidia-smi` GPUs, database backend, and control-plane `/health`.
- Five-minute first workload: `./openmodal_up.sh` boots control plane + loopback worker and auto-generates dev credentials at `~/.openmodal/dev-secrets.json`.
