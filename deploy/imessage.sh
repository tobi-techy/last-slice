#!/usr/bin/env bash
#
# Start the iMessage door for Last Slice on this Mac.
#
# It reads ~/Library/Messages/chat.db (read-only) and files each new message
# from someone else through the app's intake, so an ask that arrives by text
# lands on the desk exactly like one that arrives by email.
#
#   ./deploy/imessage.sh --dry-run            # print what it would post, post nothing
#   ./deploy/imessage.sh --once               # deliver new messages once and exit
#   ./deploy/imessage.sh                      # watch forever (same as --watch)
#   ./deploy/imessage.sh --watch --interval 10
#
#   LAST_SLICE_URL=https://last-slice-app-bnchn.sprites.app ./deploy/imessage.sh --once
#
# Full Disk Access is required, and it is the only setup step. macOS protects
# chat.db, so the *program that runs this script* must be granted access:
#
#   System Settings → Privacy & Security → Full Disk Access → + → add
#   /usr/bin/python3 (or whichever python3 this script picks, or the terminal
#   app you launch it from), then quit and reopen that terminal.
#
# Without it the script prints "operation not permitted" for chat.db and does
# nothing else: it never crashes and never falls back to a copy.
#
# Environment:
#   LAST_SLICE_URL    app base URL (default http://127.0.0.1:8080, i.e. local)
#   LAST_SLICE_TOKEN  sent as X-Last-Slice-Token when the app asks for one
#   IMESSAGE_DB       alternate chat.db (a synthetic database, for a rehearsed demo)
#   IMESSAGE_STATE    alternate watermark file (default ~/.local/state/last-slice/)
#
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
BRIDGE="$HERE/../tools/imessage_bridge.py"

if [ ! -f "$BRIDGE" ]; then
    echo "error: $BRIDGE not found; run this from the repository" >&2
    exit 1
fi

PYTHON="${PYTHON:-}"
if [ -z "$PYTHON" ]; then
    if [ -x "$HERE/../.venv/bin/python" ]; then
        PYTHON="$HERE/../.venv/bin/python"
    else
        PYTHON="$(command -v python3 || true)"
    fi
fi
if [ -z "$PYTHON" ]; then
    echo "error: python3 not found" >&2
    exit 1
fi

MODE="--watch"
case "${1:-}" in
    --once|--dry-run|--watch)
        MODE="$1"
        shift
        ;;
    -h|--help)
        sed -n '2,34p' "$0"
        exit 0
        ;;
esac

exec "$PYTHON" "$BRIDGE" "$MODE" "$@"
