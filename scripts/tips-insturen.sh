#!/bin/sh
# Stuur een lijst tips naar Stroom (POST /inbox/tips). Zie docs/tips-mining.md.
#
#   scripts/tips-insturen.sh lijst.json --dry-run   # alleen kijken wat al bekend is
#   scripts/tips-insturen.sh lijst.json             # opslaan
#
# Token: $STROOM_INBOX_TOKEN, anders de macOS-sleutelhanger. Eenmalig vastleggen:
#   security add-generic-password -a stroom -s stroom-inbox-token -w
# Andere server: STROOM_URL=http://127.0.0.1:8100 (zonder /api achter de proxy om).
set -eu

[ $# -ge 1 ] || { echo "gebruik: $0 lijst.json [--dry-run]" >&2; exit 2; }
FILE=$1
DRY=${2:-}
[ -f "$FILE" ] || { echo "bestand niet gevonden: $FILE" >&2; exit 2; }
case "$DRY" in ""|--dry-run) ;; *) echo "onbekende optie: $DRY" >&2; exit 2 ;; esac

URL=${STROOM_URL:-https://stroom.c4w.nl/api}
TOKEN=${STROOM_INBOX_TOKEN:-}
if [ -z "$TOKEN" ] && command -v security >/dev/null 2>&1; then
    TOKEN=$(security find-generic-password -s stroom-inbox-token -w 2>/dev/null || true)
fi
[ -n "$TOKEN" ] || { echo "geen token: zet STROOM_INBOX_TOKEN of leg hem vast in de sleutelhanger" >&2; exit 2; }

BODY=$(mktemp) RESP=$(mktemp)
trap 'rm -f "$BODY" "$RESP"' EXIT
python3 - "$FILE" "$DRY" > "$BODY" <<'PY'
import json, sys
body = json.load(open(sys.argv[1], encoding="utf-8"))
body["dry_run"] = sys.argv[2] == "--dry-run"
json.dump(body, sys.stdout, ensure_ascii=False)
PY

# Het token gaat via stdin naar curl, zodat het niet in de proceslijst staat.
CODE=$(printf 'header = "X-Stroom-Inbox-Token: %s"\n' "$TOKEN" | curl -sS -K - \
    -H 'Content-Type: application/json' --data-binary "@$BODY" \
    -o "$RESP" -w '%{http_code}' "$URL/inbox/tips")

python3 - "$RESP" "$CODE" <<'PY'
import json, sys
raw = open(sys.argv[1], encoding="utf-8").read()
code = sys.argv[2]
try:
    data = json.loads(raw)
except ValueError:
    data = None
if code != "200" or not isinstance(data, dict):
    detail = data.get("detail") if isinstance(data, dict) else raw[:300]
    sys.exit(f"mislukt ({code}): {detail}")
LABEL = {"new": "nieuw", "known": "stond er al", "other_category": "alleen als iets anders"}
for tip in data["tips"]:
    known = ", ".join(
        f"{k['category']} {k['episodes']}×" + ("" if k["keep"] else " (niet zichtbaar)")
        for k in tip["known"])
    print(f"{LABEL[tip['status']]:<22} {tip['category']:<12} {tip['title']}"
          + (f"  [{known}]" if known else ""))
what = "proef, niets opgeslagen" if data["dry_run"] else (
    "lijst vervangen" if data["replaced"] else "lijst opgeslagen")
print(f"\n{data['list_title']}: {data['total']} tips, {data['new']} nieuw ({what})")
PY
