#!/bin/bash
# Capture the exact request the gateway sends to the facilitator and the
# facilitator's answer, for the documentation.  READ-ONLY: the signature is
# deliberately wrong, so the facilitator rejects it and nothing settles.
set -u

FAC="https://facilitator.payai.network"

echo '=== GET /supported ==='
curl -s "$FAC/supported" | python3 -c "
import json,sys
d=json.load(sys.stdin)
base=[k for k in d.get('kinds',[]) if k.get('network')=='base']
print(json.dumps({'kinds': base, 'extensions': d.get('extensions')}, indent=2))
"

echo
echo '=== POST /verify (wrong signature) ==='
curl -s -i -X POST "$FAC/verify" \
  -H 'Content-Type: application/json' \
  --data '{"x402Version":1,"paymentPayload":{"x402Version":1,"scheme":"exact","network":"base","payload":{"signature":"0x11111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111112222222222222222222222222222222222222222222222222222222222","authorization":{"from":"0x1111111111111111111111111111111111111111","to":"0xB6DF7913df4A11346dFDF13F10BC68974B4cca81","value":"20000","validAfter":"1700000000","validBefore":"1800000000","nonce":"0x3333333333333333333333333333333333333333333333333333333333333333"}}},"paymentRequirements":{"scheme":"exact","network":"base","maxAmountRequired":"20000","resource":"https://47.85.56.25.sslip.io/v1/text/extract","description":"Extract plain text plus document metadata from PDF, DOCX, TXT, CSV, TSV, JSON or Markdown (max 2 MiB, max 500k characters returned).","mimeType":"application/json","payTo":"0xB6DF7913df4A11346dFDF13F10BC68974B4cca81","maxTimeoutSeconds":60,"asset":"0x833589fCD6eDb6E08f4c7C32D4f71b54bda02913","extra":{"name":"USDC","version":"2"}}}' \
  | tail -3

echo
echo '=== POST /verify {} (no requirements) ==='
curl -s -X POST "$FAC/verify" -H 'Content-Type: application/json' --data '{}'; echo

echo
echo '=== POST /settle (wrong signature) ==='
curl -s -X POST "$FAC/settle" \
  -H 'Content-Type: application/json' \
  --data '{"x402Version":1,"paymentPayload":{"x402Version":1,"scheme":"exact","network":"base","payload":{"signature":"0x11111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111111112222222222222222222222222222222222222222222222222222222222","authorization":{"from":"0x1111111111111111111111111111111111111111","to":"0xB6DF7913df4A11346dFDF13F10BC68974B4cca81","value":"20000","validAfter":"1700000000","validBefore":"1800000000","nonce":"0x3333333333333333333333333333333333333333333333333333333333333333"}}},"paymentRequirements":{"scheme":"exact","network":"base","maxAmountRequired":"20000","resource":"https://47.85.56.25.sslip.io/v1/text/extract","description":"Extract plain text plus document metadata from PDF, DOCX, TXT, CSV, TSV, JSON or Markdown (max 2 MiB, max 500k characters returned).","mimeType":"application/json","payTo":"0xB6DF7913df4A11346dFDF13F10BC68974B4cca81","maxTimeoutSeconds":60,"asset":"0x833589fCD6eDb6E08f4c7C32D4f71b54bda02913","extra":{"name":"USDC","version":"2"}}}'; echo
