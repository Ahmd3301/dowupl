#!/bin/bash
set -uo pipefail
CF="$(cat /home/sandbox/.vault/cloudflare-api-token-677521/password)"
TG="$(cat /home/sandbox/.vault/telegram-bot-token-dowuplbot-14a039/password)"
ACC=030186fe84be4761d5dbba6592bf00b3
API="https://api.cloudflare.com/client/v4/accounts/$ACC/workers/scripts"
MODE="${1:-all}"

if [ ! -f kv.id ]; then
  curl -s -X POST "https://api.cloudflare.com/client/v4/accounts/$ACC/storage/kv/namespaces" \
    -H "Authorization: Bearer $CF" -H 'content-type: application/json' \
    -d '{"title":"DOWUPL_EDGE"}' | jq -r '.result.id' > kv.id
  echo "kv namespace: $(cat kv.id)"
fi
KV="$(cat kv.id)"
PLAN=$(curl -s -H "Authorization: Bearer $CF" "https://api.cloudflare.com/client/v4/accounts/$ACC/subscriptions" | jq -r '[.result[]?|select(.rate_plan.id=="workers_paid" or .rate_plan.id=="workers_standard")]|length' )
if [ "${PLAN:-0}" -gt 0 ]; then PLAN=paid; else PLAN=free; fi
echo "plan detected: $PLAN"
if [ -n "${PLAN_OVERRIDE:-}" ]; then PLAN="$PLAN_OVERRIDE"; echo "plan override: $PLAN"; fi
if [ ! -f secret.txt ]; then python3 -c "import secrets;print(secrets.token_hex(24))" > secret.txt; chmod 600 secret.txt; echo "new webhook secret generated"; fi
SECRET="$(cat secret.txt)"

if [ "$MODE" = "all" ] || [ "$MODE" = "runners" ]; then
for n in 1 2 3; do
  python3 - "$TG" "$KV" "$PLAN" > meta-runner.json <<'PY'
import json,sys
tg,kv,plan=sys.argv[1],sys.argv[2],sys.argv[3]
print(json.dumps({
 "main_module":"edge.js",
 "compatibility_date":"2026-11-01",
 "bindings":[
   {"type":"kv_namespace","name":"DOWUPL_EDGE","namespace_id":kv},
   {"type":"secret_text","name":"TELEGRAM_BOT_TOKEN","text":tg},
   {"type":"plain_text","name":"ROLE","text":"runner"},
   {"type":"plain_text","name":"WORKERS_PLAN","text":plan}
 ]}))
PY
  out=$(curl -s -X PUT "$API/dowupl-edge-$n" -H "Authorization: Bearer $CF" \
    -F "metadata=@meta-runner.json;type=application/json" \
    -F "edge.js=@edge.js;type=application/javascript+module" -F "mux-bundle.js=@mux-bundle.js;type=application/javascript+module")
  echo "runner $n: $(echo "$out" | jq -c '{success,errors,result:.result.id}')"
done
fi

if [ "$MODE" = "all" ] || [ "$MODE" = "main" ]; then
python3 - "$TG" "$KV" "$SECRET" "$PLAN" > meta-main.json <<'PY'
import json,sys
tg,kv,secret,plan=sys.argv[1],sys.argv[2],sys.argv[3],sys.argv[4]
print(json.dumps({
 "main_module":"edge.js",
 "compatibility_date":"2026-11-01",
 "bindings":[
   {"type":"kv_namespace","name":"DOWUPL_EDGE","namespace_id":kv},
   {"type":"secret_text","name":"TELEGRAM_BOT_TOKEN","text":tg},
   {"type":"secret_text","name":"TELEGRAM_SECRET","text":secret},
   {"type":"plain_text","name":"ROLE","text":"main"},
   {"type":"plain_text","name":"WORKERS_PLAN","text":plan},
   {"type":"durable_object_namespace","name":"JOB","class_name":"Job"},
   {"type":"service","name":"R1","service":"dowupl-edge-1"},
   {"type":"service","name":"R2","service":"dowupl-edge-2"},
   {"type":"service","name":"R3","service":"dowupl-edge-3"}
 ],
 "migrations":{"new_tag":"v1","new_sqlite_classes":["Job"]}
}))
PY
out=$(curl -s -X PUT "$API/dowupl-edge" -H "Authorization: Bearer $CF" \
  -F "metadata=@meta-main.json;type=application/json" \
  -F "edge.js=@edge.js;type=application/javascript+module" -F "mux-bundle.js=@mux-bundle.js;type=application/javascript+module")
# The DO migration tag is applied once; later uploads must not repeat it.
if [ "$(echo "$out" | jq -r '.success')" != "true" ] && echo "$out" | grep -q 'migration tag'; then
  jq 'del(.migrations)' meta-main.json > meta-main2.json
  out=$(curl -s -X PUT "$API/dowupl-edge" -H "Authorization: Bearer $CF" \
    -F "metadata=@meta-main2.json;type=application/json" \
    -F "edge.js=@edge.js;type=application/javascript+module" -F "mux-bundle.js=@mux-bundle.js;type=application/javascript+module")
  rm -f meta-main2.json
fi
echo "main: $(echo "$out" | jq -c '{success,errors,result:.result.id}')"
fi
rm -f meta-runner.json meta-main.json
