#!/bin/bash
set -e

DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" >/dev/null 2>&1 && pwd )"
cd "$DIR"

mkdir -p logs

PID_FILE="$DIR/.openmodal.pids"

# Check if already running
if [ -f "$PID_FILE" ]; then
    echo "⚠️ OpenModal appears to be already running (found $PID_FILE)."
    echo "Run ./openmodal_down.sh first to stop the active cluster."
    exit 1
fi

echo "🚀 Starting OpenModal Unified Serverless Platform..."

# 1. Start Control Plane
source "$DIR/.venv/bin/activate"
nohup python -m uvicorn control_plane.main:app --host "${OPENMODAL_HOST:-127.0.0.1}" --port 8080 > "$DIR/logs/control_plane.log" 2>&1 &
CP_PID=$!

# Wait for control plane to come online
echo -n "⏳ Waiting for Control Plane (:8080)..."
for i in {1..30}; do
    if curl -s http://localhost:8080/docs > /dev/null 2>&1; then
        echo " [Ready!]"
        break
    fi
    sleep 0.5
    echo -n "."
done

# 2. Start Worker Agent (loopback connects via env OPENMODAL_CLUSTER_TOKEN or ~/.openmodal/dev-secrets.json)
nohup python -u agent/worker.py --server http://localhost:8080 ${OPENMODAL_CLUSTER_TOKEN:+--token "$OPENMODAL_CLUSTER_TOKEN"} > "$DIR/logs/agent.log" 2>&1 &
WORKER_PID=$!

echo "$CP_PID $WORKER_PID" > "$PID_FILE"
sleep 1.5

echo ""
echo "=================================================================="
echo "⚡ OpenModal Cloud Platform is LIVE & READY!"
echo "=================================================================="
echo "  • Web Dashboard:     http://localhost:8080/dashboard"
echo "  • API Documentation: http://localhost:8080/docs"
echo "  • Dev Credentials:   ~/.openmodal/dev-secrets.json (auto-generated on loopback)"
echo "  • Process Logs:      logs/control_plane.log & logs/agent.log"
echo "  • Control Plane PID: $CP_PID"
echo "  • Worker Node PID:   $WORKER_PID"
echo "=================================================================="
echo "Try running:"
echo "  openmodal status"
echo "  openmodal ps"
echo "  openmodal app list"
echo "  openmodal run examples/22_cli_entrypoint.py --count 5"
echo ""

