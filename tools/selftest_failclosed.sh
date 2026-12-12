#!/bin/bash
# READ-ONLY proof of the fail-closed behaviour.
#
# A second, ISOLATED gateway instance is started on 127.0.0.1:8650 with its
# OWN config file (the production config.json wins over CLI flags, so the
# isolated instance needs its own config) pointing at an unreachable
# facilitator.  The production instance on :8649 is NOT touched.
#
# No money moves: the facilitator is unreachable, so nothing can settle.
set -u

cat > /tmp/x402-503-config.json <<'JSON'
{
  "publicBaseUrl": "https://47.85.56.25.sslip.io",
  "verifier": "facilitator",
  "facilitatorUrl": "https://127.0.0.1:9/dead",
  "network": "base",
  "asset": "0x833589fCD6eDb6E08f4c7C32D4f71b54bda02913",
  "tls": true,
  "requirePayTo": true,
  "stateDir": ""
}
JSON

PAY=$(python3 - <<'PY'
import base64, json
payload = {
  "x402Version": 1, "scheme": "exact", "network": "base",
  "payload": {
    "signature": "0x" + "11"*32 + "22"*32,
    "authorization": {
      "from": "0x" + "11"*20,
      "to": "0xB6DF7913df4A11346dFDF13F10BC68974B4cca81",
      "value": "20000", "validAfter": "1700000000",
      "validBefore": "1800000000", "nonce": "0x" + "33"*32,
    },
  },
}
print(base64.b64encode(json.dumps(payload).encode()).decode())
PY
)

cd /root/.hermes/gateway-x402
/root/.hermes/tools/python-3.14.9+20261021-linux-x64/bin/python3 server.py \
  --host 127.0.0.1 --port 8650 \
  --config /tmp/x402-503-config.json \
  --pay-to 0xB6DF7913df4A11346dFDF13F10BC68974B4cca81 \
  > /tmp/x402-503.log 2>&1 &
PID=$!
sleep 4

echo '--- 0) isolated instance healthz (facilitator must be unreachable) ---'
curl -s http://127.0.0.1:8650/healthz > /tmp/h503.json
python3 - <<'PY'
import json
d = json.load(open('/tmp/h503.json'))
print(json.dumps({k: d.get(k) for k in ("verifier", "readyForRealPayments", "notReadyBecause", "facilitator")}, indent=2))
PY

echo
echo '--- A) paid endpoint WITH a proof, facilitator unreachable (expect HTTP 503) ---'
curl -s -i -X POST http://127.0.0.1:8650/v1/text/extract \
  -H 'Content-Type: application/json' -H "X-PAYMENT: $PAY" \
  --data '{"contentBase64":"YSxiCjEsMgo="}' | head -20

echo
echo '--- B) mock proof against the same instance (must NOT be 200) ---'
curl -s -o /dev/null -w 'status=%{http_code}\n' -X POST http://127.0.0.1:8650/v1/text/extract \
  -H 'Content-Type: application/json' \
  -H 'X-PAYMENT: x402-mock:20000:abcdef0123456789' \
  --data '{"contentBase64":"YSxiCjEsMgo="}'

kill "$PID" 2>/dev/null
sleep 1
echo
echo '--- C) isolated instance stopped; production service untouched ---'
curl -s -o /dev/null -w 'production healthz status=%{http_code}\n' http://127.0.0.1:8649/healthz
curl -s http://127.0.0.1:8649/healthz | python3 -c "import json,sys; d=json.load(sys.stdin); print('production verifier =', d.get('verifier'), '| readyForRealPayments =', d.get('readyForRealPayments'), '| paidRequests =', d.get('counters',{}).get('paidRequests'))"
