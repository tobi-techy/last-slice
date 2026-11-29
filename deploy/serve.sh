#!/usr/bin/env bash
# The one process a Sprite runs. Everything else is a file on disk.
set -euo pipefail

cd "$(dirname "$0")/.."

if [ -f .env ]; then
    set -a
    # shellcheck disable=SC1091
    . ./.env
    set +a
fi

exec python3 -m uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8080}"
