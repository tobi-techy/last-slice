#!/usr/bin/env bash
#
# A sixty-second tour of Last Slice against a running instance.
#
#   .venv/bin/python scripts/seed.py && ./scripts/demo.sh                     # local
#   BASE_URL=https://last-slice.sprites.dev ./scripts/demo.sh                  # on the Sprite
#
# Three asks come in through the public door. The agent scores each one against
# this person's history and this week's limits, then the desk decides two and
# leaves one for a human. Every line printed here is the agent's own output.
#
set -euo pipefail

BASE="${BASE_URL:-http://127.0.0.1:8080}"
TOKEN="${LAST_SLICE_TOKEN:-}"
AUTH=()
if [ -n "$TOKEN" ]; then
    AUTH=(-H "X-Last-Slice-Token: $TOKEN")
fi

say() { printf '\n== %s\n' "$*"; }

summarise() {
    python3 -c '
import json, sys
d = json.load(sys.stdin)
if not d.get("ok"):
    print("   refused: " + json.dumps(d))
    sys.exit(1)
print("   {:.1f}  {}  {}  {}".format(d["score"], d["verdict"], d["status"], d["category"]))
print("   why:     " + d["reason"])
print("   draft:   " + d["draft"].splitlines()[0])
print("   channel: " + str(d.get("delivery")))
'
}

file_ask() {
    curl -fsS ${AUTH[@]+"${AUTH[@]}"} -H 'content-type: application/json' -d "$1" "$BASE/api/intake/manual"
}

claim_id_of() {
    python3 -c 'import json,sys; print(json.load(sys.stdin)["claim_id"])'
}

decide() {
    curl -sS -o /dev/null -w '%{http_code}' ${AUTH[@]+"${AUTH[@]}"} \
        -d "action=$1" --data-urlencode "reply=$3" "$BASE/desk/decide/$2"
}

say "what the agent is holding"
curl -fsS "$BASE/healthz" | python3 -c '
import json, sys
d = json.load(sys.stdin)
s, w = d["stats"], d["week"]
print("   week {}: {} of {} slices left, {:.1f}h of {:.1f}h committed".format(
    w["week"], w["slices_left"], w["slices_per_week"], w["hours_committed"], w["capacity_hours"]))
print("   {} claimants, {} asks, {} held, {} granted, {} declined, {} ledger rows".format(
    s["claimants"], s["claims"], s["held"], s["granted"], s["denied"], s["ledger"]))
'

BEFORE="$(curl -fsS "$BASE/ledger.json?since=0" | python3 -c 'import json,sys; print(json.load(sys.stdin)["version"])')"

say "a co-founder who has taken the last slice three times this month"
file_ask '{"name":"Tunde Bakare","relationship":"cofounder","stake":"high","category":"work",
  "text":"Can you look at the deck before my pitch tomorrow? Fifteen minutes, honestly."}' | summarise

say "a teammate asking for something that costs hours, not minutes"
file_ask '{"name":"Bisi Adeleke","relationship":"team","stake":"medium","category":"work",
  "email":"bisi@example.com","text":"Would you refer me for the platform role on the infrastructure team? Applications close Friday."}' > /tmp/last-slice-bisi.json
summarise < /tmp/last-slice-bisi.json
BISI="$(claim_id_of < /tmp/last-slice-bisi.json)"

say "a recruiter with nothing shared between you"
file_ask '{"name":"Kola Martins","relationship":"recruiter","stake":"low",
  "text":"Hi! I have a role I think is a perfect fit. Do you have 30 minutes this week for a quick intro call?"}' > /tmp/last-slice-kola.json
summarise < /tmp/last-slice-kola.json
KOLA="$(claim_id_of < /tmp/last-slice-kola.json)"

say "the desk says yes to the teammate"
STATUS="$(decide grant "$BISI" "Bisi - yes. Send me the listing tonight and I will write it in the morning.")"
echo "   POST /desk/decide/$BISI grant -> $STATUS"

say "the desk says no to the recruiter"
STATUS="$(decide refuse "$KOLA" "Not this quarter, thank you for thinking of me.")"
echo "   POST /desk/decide/$KOLA refuse -> $STATUS"

say "what a stranger sees on the ledger now"
curl -fsS "$BASE/ledger.json?since=$BEFORE" | python3 -c '
import json, sys
d = json.load(sys.stdin)
for entry in reversed(d["entries"]):
    print("   #{:<3} {:<6} {:>5.1f}  {}".format(entry["id"], entry["verdict"], entry["score"], entry["public_label"]))
    print("         " + entry["reason"])
print("\n   no names, no addresses, no ask text: that is the contract.")
'

say "the desk and the ledger"
echo "   ledger  $BASE/"
echo "   desk    $BASE/desk"
echo "   the co-founder is still held: the agent proposed, a human decides that one."
