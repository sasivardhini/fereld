#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"

if [ -d ".venv" ]; then
    source .venv/bin/activate
fi

export PYTHONPATH="$(pwd)/control_plane:$PYTHONPATH"
echo "🚀 Starting OpenModal Control Plane on http://localhost:8080 ..."
python3 -m uvicorn control_plane.main:app --host 0.0.0.0 --port 8080

