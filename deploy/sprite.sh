#!/usr/bin/env bash
#
# Deploy Last Slice onto a Fly.io Sprite.
#
#   SPRITES_TOKEN="org-slug/org-id/token-id/token-value" ./deploy/sprite.sh
#   ./deploy/sprite.sh --dry-run     # print every command, run none
#   ./deploy/sprite.sh --reseed      # wipe the ledger and seed the demo data again
#
# Idempotent: run it again to push a new version of the app. The sprite, the
# service, and the database survive; only the code is replaced.
#
set -euo pipefail

NAME="${SPRITE_NAME:-last-slice}"
REMOTE_DIR="${SPRITE_DIR:-/home/sprite/last-slice}"
PORT="${PORT:-8080}"
SERVICE="last-slice"

DRY_RUN=0
RESEED=0

while [ "$#" -gt 0 ]; do
    case "$1" in
        --dry-run) DRY_RUN=1 ;;
        --reseed) RESEED=1 ;;
        -h|--help) sed -n '2,14p' "$0"; exit 0 ;;
        *) echo "unknown flag: $1" >&2; exit 2 ;;
    esac
    shift
done

say() { printf '> %s\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }
run() {
    if [ "$DRY_RUN" = "1" ]; then
        printf '   [dry-run] %s\n' "$*"
    else
        "$@"
    fi
}
remote() {
    run sprite exec --no-stdin -s "$NAME" -- bash -lc "$1"
}
forwarded_env() {
    printf '%s\n' LAST_SLICE_TOKEN LAST_SLICE_SIGNOFF LAST_SLICE_MODEL \
        LAST_SLICE_CHEAP_MODEL LAST_SLICE_EMAIL_FROM LAST_SLICE_EMAIL_INBOX \
        SPRITE_CONNECTORS SPRITE_GATEWAY_BASE PORT \
        LLMAPI_BASE_URL LLMAPI_API_KEY LLM_API_KEY \
        OPENROUTER_API_KEY OPENROUTER_MODEL PINECONE_API_KEY PINECONE_HOST \
        INKBOX_BASE_URL INKBOX_AGENT_ID INKBOX_MAILBOX LAST_SLICE_PUBLIC_URL INKBOX_OWN_NUMBERS \
        COMPOSIO_BASE_URL COMPOSIO_CONNECTED_ACCOUNT_ID COMPOSIO_USER_ID \
        INBOX_QUERY INBOX_POLL_SECONDS INBOX_OWN_ADDRESSES
}

say "checking the sprites CLI"
if [ "$DRY_RUN" = "0" ]; then
    command -v sprite >/dev/null 2>&1 || die "the sprites CLI is not installed: https://sprites.dev"
fi

say "checking for the sprite '$NAME'"
if [ "$DRY_RUN" = "1" ]; then
    printf '   [dry-run] sprite info %s (sign in and create it if that fails)\n' "$NAME"
elif sprite info "$NAME" >/dev/null 2>&1; then
    echo "   $NAME already exists, reusing it"
else
    [ -n "${SPRITES_TOKEN:-}" ] || die "SPRITES_TOKEN is not set; export the token from the Sprites dashboard"
    say "signing in"
    sprite auth setup --token "$SPRITES_TOKEN"
    say "creating $NAME"
    sprite create --skip-console "$NAME" || {
        sprite info "$NAME" >/dev/null 2>&1 || die "could not create $NAME"
        echo "   create reported an error but $NAME is there, continuing"
    }
fi

say "uploading the app to $REMOTE_DIR"
if [ "$DRY_RUN" = "1" ]; then
    printf '   [dry-run] tar czf - app scripts deploy requirements.txt | sprite exec -s %s -- bash -lc "mkdir -p %s && tar xzf - -C %s"\n' \
        "$NAME" "$REMOTE_DIR" "$REMOTE_DIR"
else
    tar czf - \
        --exclude '__pycache__' --exclude '*.pyc' --exclude '*/data' --exclude '.venv' \
        app scripts deploy requirements.txt |
        sprite exec -s "$NAME" -- bash -lc "mkdir -p '$REMOTE_DIR' && tar xzf - -C '$REMOTE_DIR'"
fi

say "installing dependencies"
remote "cd '$REMOTE_DIR' && (python3 -m pip install --user -r requirements.txt 2>/dev/null || python3 -m pip install --user --break-system-packages -r requirements.txt)"

say "writing the Sprite's environment file"
if [ "$DRY_RUN" = "1" ]; then
    printf '   [dry-run] write %s/.env with: LAST_SLICE_DATA plus %s\n' "$REMOTE_DIR" "$(forwarded_env | tr '\n' ' ')"
else
    ENV_FILE="$(mktemp)"
    trap 'rm -f "$ENV_FILE"' EXIT
    printf "LAST_SLICE_DATA='%s'\n" "$REMOTE_DIR/data" > "$ENV_FILE"
    while IFS= read -r variable; do
        value="${!variable:-}"
        if [ -n "$value" ]; then
            printf "%s='%s'\n" "$variable" "${value//\'/\'\\\'\'}" >> "$ENV_FILE"
        fi
    done < <(forwarded_env)
    sprite exec -s "$NAME" -- bash -lc "umask 077 && cat > '$REMOTE_DIR/.env'" < "$ENV_FILE"
    echo "   wrote $REMOTE_DIR/.env with $(wc -l < "$ENV_FILE") variables"
fi

if [ "$RESEED" = "1" ]; then
    say "reseeding the demo data (this wipes the ledger)"
    remote "cd '$REMOTE_DIR' && python3 scripts/seed.py"
else
    say "seeding the demo data on first deploy only"
    remote "cd '$REMOTE_DIR' && [ -f data/last_slice.db ] || python3 scripts/seed.py"
fi

say "registering the service"
# The service is what makes the app survive the sprite sleeping: sprite-env owns
# the process, restarts it on wake, and routes the public URL to $PORT.
CREATE_SERVICE="sprite-env services create '$SERVICE' --cmd bash --args '-lc,exec bash $REMOTE_DIR/deploy/serve.sh' --http-port '$PORT' --dir '$REMOTE_DIR'"
remote "if sprite-env services get '$SERVICE' >/dev/null 2>&1; then sprite-env services restart '$SERVICE' || { $CREATE_SERVICE; }; else $CREATE_SERVICE; fi"

say "making the Sprite answer on the public internet"
run sprite config update -s "$NAME" --url-auth public

URL=""
if [ "$DRY_RUN" = "0" ]; then
    URL="$(sprite info "$NAME" 2>/dev/null | grep -Eo 'https://[A-Za-z0-9._-]+' | head -1 || true)"
fi

if [ -n "$URL" ]; then
    say "waiting for $URL/healthz"
    for attempt in 1 2 3 4 5 6 7 8 9 10; do
        if body="$(curl -fsS --max-time 5 "$URL/healthz" 2>/dev/null)"; then
            echo "   $body"
            say "up: ledger $URL/  desk $URL/desk"
            exit 0
        fi
        sleep 2
    done
    die "the service did not answer /healthz; check: sprite exec -s $NAME -- bash -lc 'cat /.sprite/logs/services/$SERVICE.log'"
else
    say "done. the Sprite's URL is in the output of: sprite info $NAME"
    echo "   health check: curl <url>/healthz"
fi
