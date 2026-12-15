#!/usr/bin/env bash
set -euo pipefail

DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" >/dev/null 2>&1 && pwd )"
cd "$DIR"

MODE="install"
PURGE=0
for arg in "$@"; do
    case "$arg" in
        --upgrade) MODE="upgrade" ;;
        --uninstall) MODE="uninstall" ;;
        --doctor) MODE="doctor" ;;
        --purge) PURGE=1 ;;
        -h|--help)
            echo "Usage: ./install.sh [--upgrade | --uninstall [--purge] | --doctor]"
            exit 0
            ;;
        *)
            echo "Unknown option: $arg" >&2
            exit 2
            ;;
    esac
done

ARCH="$(uname -m)"
OS="$(uname -s)"
case "$ARCH" in
    x86_64|amd64) ARCH_NORM="amd64" ;;
    arm64|aarch64) ARCH_NORM="arm64" ;;
    *)
        echo "Unsupported CPU architecture: $ARCH (expected amd64 or arm64)" >&2
        exit 1
        ;;
esac

if [ "$MODE" = "uninstall" ]; then
    echo "Stopping Fereld services if running..."
    if [ -x "$DIR/fereld_down.sh" ] && [ -f "$DIR/.fereld.pids" ]; then
        "$DIR/fereld_down.sh"
    fi
    rm -rf "$DIR/.venv"
    if [ "$PURGE" -eq 1 ]; then
        rm -f "$DIR/fereld.db" "$DIR/fereld.db-shm" "$DIR/fereld.db-wal" "$DIR/openmodal.db" "$DIR/openmodal.db-shm" "$DIR/openmodal.db-wal"
        rm -rf "$DIR/logs"
        echo "Fereld uninstalled and local state purged."
    else
        echo "Fereld virtual environment removed (database preserved; pass --purge to remove local SQLite DB)."
    fi
    exit 0
fi

if ! command -v python3 >/dev/null 2>&1; then
    echo "Error: python3 (>=3.9) is required." >&2
    exit 1
fi

PY_OK="$(python3 -c 'import sys; print(int(sys.version_info >= (3, 9)))')"
if [ "$PY_OK" != "1" ]; then
    echo "Error: Python 3.9+ is required (found $(python3 --version))." >&2
    exit 1
fi

if [ "$MODE" = "doctor" ]; then
    PY_BIN="python3"
    [ -x "$DIR/.venv/bin/python" ] && PY_BIN="$DIR/.venv/bin/python"
    exec "$PY_BIN" "$DIR/scripts/doctor.py"
fi

echo "Installing Fereld ($OS/$ARCH_NORM) [mode=$MODE]..."
if [ "$MODE" = "upgrade" ] && [ -d "$DIR/.git" ]; then
    git pull --ff-only || echo "Warning: git pull skipped (local modifications or detached HEAD)."
fi

if [ ! -d "$DIR/.venv" ]; then
    python3 -m venv "$DIR/.venv"
fi
"$DIR/.venv/bin/pip" install --upgrade pip
"$DIR/.venv/bin/pip" install -r "$DIR/control_plane/requirements.txt" -r "$DIR/agent/requirements.txt"
"$DIR/.venv/bin/pip" install -e "$DIR/sdk"

echo ""
echo "Running environment diagnostics..."
"$DIR/.venv/bin/python" "$DIR/scripts/doctor.py" || true
echo ""
echo "Fereld ready. Run './fereld_up.sh' to start the control plane and local worker."
