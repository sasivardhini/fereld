#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"

if [ -d ".venv" ]; then
    source .venv/bin/activate
fi

echo "🔌 Starting Fereld Worker Agent connecting to http://localhost:8080 ..."
python3 agent/worker.py --server http://localhost:8080 ${FERELD_CLUSTER_TOKEN:+--token "$FERELD_CLUSTER_TOKEN"}

