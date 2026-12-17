#!/usr/bin/env bash
set -eu
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export FERELD_HOME="$DIR"
exec "$DIR/.venv/bin/fereld" setup
