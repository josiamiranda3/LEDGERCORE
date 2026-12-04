#!/bin/sh
# Verify behaviour with the AI layer DISABLED (the default configuration).
set -eu

BASE="http://127.0.0.1:8000"
ORG="$1"

echo "== liveness =="
curl -s -o /dev/null -w "  /health -> %{http_code}\n" "$BASE/health"

echo "== login =="
TOKEN=$(curl -s -X POST "$BASE/api/v1/auth/login" \
  -H 'Content-Type: application/json' \
  -d "{\"email\":\"demo@example.com\",\"password\":\"Demo#Ledger2024\",\"organization_id\":\"$ORG\"}" \
  | python -c 'import sys,json; print(json.load(sys.stdin)["access_token"])')
echo "  token length: ${#TOKEN}"

echo "== core endpoints still work =="
for EP in /api/v1/transactions /api/v1/accounts; do
  CODE=$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $TOKEN" "$BASE$EP")
  echo "  $EP -> $CODE"
done

echo "== AI endpoints refuse (expect 422 ai_disabled) =="
for EP in /api/v1/ai/health /api/v1/ai/models /api/v1/ai/retention/status; do
  OUT=$(curl -s -H "Authorization: Bearer $TOKEN" "$BASE$EP")
  CODE=$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $TOKEN" "$BASE$EP")
  echo "  $EP -> $CODE $(echo "$OUT" | head -c 90)"
done
