#!/bin/sh
# In-container smoke test for the AI endpoints.
# Run with: docker exec ledgercore-api sh /tmp/smoke.sh
set -eu

BASE="http://127.0.0.1:8000"
ORG="7490fa48-07fd-49b4-a38c-6ffeed4eb92c"

echo "== liveness =="
curl -s -o /dev/null -w "  /health -> %{http_code}\n" "$BASE/health"

echo "== login =="
TOKEN=$(curl -s -X POST "$BASE/api/v1/auth/login" \
  -H 'Content-Type: application/json' \
  -d "{\"email\":\"demo@example.com\",\"password\":\"Demo#Ledger2024\",\"organization_id\":\"$ORG\"}" \
  | python -c 'import sys,json; print(json.load(sys.stdin)["access_token"])')
echo "  token length: ${#TOKEN}"

echo "== AI endpoints =="
for EP in /api/v1/ai/health /api/v1/ai/models /api/v1/ai/retention/status \
          /api/v1/ai/forecast-accuracy /api/v1/ai/copilot/tools; do
  CODE=$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $TOKEN" "$BASE$EP")
  echo "  $EP -> $CODE"
done

echo "== ai/health payload =="
curl -s -H "Authorization: Bearer $TOKEN" "$BASE/api/v1/ai/health" | head -c 700
echo
