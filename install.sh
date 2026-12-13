#!/usr/bin/env bash
set -euo pipefail

echo "Installing OpenModal 2.0..."
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r control_plane/requirements.txt
.venv/bin/pip install -e sdk
echo "OpenModal installed. Run './openmodal_up.sh' to start the control plane and worker."
