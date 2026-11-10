#!/bin/bash

DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" >/dev/null 2>&1 && pwd )"
cd "$DIR"

PID_FILE="$DIR/.openmodal.pids"

echo "🛑 Stopping OpenModal Cloud Platform..."

if [ -f "$PID_FILE" ]; then
    PIDS=$(cat "$PID_FILE")
    for pid in $PIDS; do
        if ps -p "$pid" > /dev/null 2>&1; then
            kill "$pid" 2>/dev/null || true
            echo "✔ Stopped process PID $pid"
        fi
    done
    rm -f "$PID_FILE"
fi

# Also kill any leftover processes listening on 8080 or worker python scripts
P8080=$(lsof -ti :8080 2>/dev/null || true)
if [ -n "$P8080" ]; then
    kill -9 $P8080 2>/dev/null || true
fi

pkill -f "agent/worker.py" 2>/dev/null || true

echo "✔ OpenModal cluster stopped cleanly."

