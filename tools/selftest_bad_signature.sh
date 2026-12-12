#!/bin/bash
# READ-ONLY self-test: a deliberately wrong signature must be rejected with
# HTTP 402 and X-PAYMENT-RESPONSE.errorReason=invalid_exact_evm_payload_signature.
# No settlement happens: the facilitator rejects the bogus signature before any
# transfer.  No money is moved by this script.
set -u

BASE="https://47.85.56.25.sslip.io"

PAY=$(python3 - <<'PY'
import base64, json
payload = {
  "x402Version": 1,
  "scheme": "exact",
  "network": "base",
  "payload": {
    "signature": "0x" + "11"*32 + "22"*32,
    "authorization": {
      "from": "0x" + "11"*20,
      "to": "0xB6DF7913df4A11346dFDF13F10BC68974B4cca81",
      "value": "20000",
      "validAfter": "1700000000",
      "validBefore": "1800000000",
      "nonce": "0x" + "33"*32,
    },
  },
}
print(base64.b64encode(json.dumps(payload).encode()).decode())
PY
)

echo "=== 1) WRONG SIGNATURE -> expect HTTP/2 402 + X-PAYMENT-RESPONSE ==="
curl -si --http2 -X POST "$BASE/v1/text/extract" \
  -H 'Content-Type: application/json' \
  -H "X-PAYMENT: $PAY" \
  --data '{"contentBase64":"YSxiCjEsMgo="}' \
  | sed -n '1,25p'

echo
echo "=== 2) DECODED X-PAYMENT-RESPONSE ==="
HDR=$(curl -si -X POST "$BASE/v1/text/extract" \
  -H 'Content-Type: application/json' \
  -H "X-PAYMENT: $PAY" \
  --data '{"contentBase64":"YSxiCjEsMgo="}' \
  | grep -i '^x-payment-response:' | sed 's/^[Xx]-[Pp]ayment-[Rr]esponse: //' | tr -d '\r')
printf '%s' "$HDR" | base64 -d; echo

echo
echo "=== 3) NO PAYMENT -> expect 402 challenge ==="
curl -s -o /dev/null -w 'status=%{http_code}\n' -X POST "$BASE/v1/text/extract" \
  -H 'Content-Type: application/json' --data '{"contentBase64":"YSxiCjEsMgo="}'

echo
echo "=== 4) MOCK PROOF -> must NOT be accepted in facilitator mode ==="
curl -s -o /dev/null -w 'status=%{http_code}\n' -X POST "$BASE/v1/text/extract" \
  -H 'Content-Type: application/json' \
  -H "X-PAYMENT: x402-mock:20000:$(head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n')" \
  --data '{"contentBase64":"YSxiCjEsMgo="}'

echo
echo "=== 5) HEALTHZ ==="
curl -s "$BASE/healthz" | python3 -c "
import json,sys
d=json.load(sys.stdin)
for k in ('verifier','payTo','payToConfigured','tls','publicBaseUrl','readyForRealPayments'):
    print(f'{k} = {d.get(k)}')
print('facilitator =', json.dumps(d.get('facilitator'), ensure_ascii=False))
print('counters =', json.dumps(d.get('counters')))
"

echo
echo "=== 6) SETTLED COUNTER MUST STILL BE 0 (no money moved) ==="
curl -s "$BASE/healthz" | python3 -c "
import json,sys
c=json.load(sys.stdin).get('counters',{})
print('paidRequests =', c.get('paidRequests'))
"
