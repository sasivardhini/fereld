#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"

if [ -d ".venv" ]; then
    source .venv/bin/activate
fi

echo "🔌 Starting OpenModal Worker Agent connecting to http://localhost:8080 ..."
python3 agent/worker.py --server http://localhost:8080 ${OPENMODAL_CLUSTER_TOKEN:+--token "$OPENMODAL_CLUSTER_TOKEN"}

