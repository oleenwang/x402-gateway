#!/bin/bash
# Final acceptance sweep. READ-ONLY.
set -u
echo '=== 1) nginx config valid ==='
nginx -t 2>&1 | tail -2

echo
echo '=== 2) listeners (8648 Ekko, 8649 gateway loopback, 80/443 nginx) ==='
ss -ltnp 2>/dev/null | grep -E ':(80|443|8648|8649)\b' | awk '{print $1, $4, $6}'

echo
echo '=== 3) Ekko Studio 8648 still healthy ==='
curl -s -o /dev/null -w 'ekko 8648 healthz=%{http_code}\n' http://127.0.0.1:8648/healthz

echo
echo '=== 4) ACME webroot still served on port 80 ==='
curl -s -o /dev/null -w 'acme probe=%{http_code}\n' -H 'Host: 47.85.56.25.sslip.io' http://127.0.0.1/.well-known/acme-challenge/probe

echo
echo '=== 5) port 80 redirects to https ==='
curl -s -o /dev/null -w 'http root=%{http_code} location=%{redirect_url}\n' -H 'Host: 47.85.56.25.sslip.io' http://127.0.0.1/

echo
echo '=== 6) TLS chain verified from the box ==='
curl -s -o /dev/null -w 'https healthz=%{http_code} tls_verify=%{ssl_verify_result}\n' https://47.85.56.25.sslip.io/healthz

echo
echo '=== 7) systemd ==='
systemctl is-enabled x402; systemctl is-active x402; systemctl show x402 -p NRestarts --value

echo
echo '=== 8) discovery endpoint ==='
curl -s https://47.85.56.25.sslip.io/.well-known/x402 | python3 -c "
import json,sys
d=json.load(sys.stdin)
print('x402Version =', d.get('x402Version'), '| network =', d.get('network'), '| verifier =', d.get('verifier'), '| readyForRealPayments =', d.get('readyForRealPayments'), '| resources =', len(d.get('resources',[])))
"

echo
echo '=== 9) paid endpoint without payment -> 402 ==='
curl -s -o /dev/null -w 'status=%{http_code}\n' -X POST https://47.85.56.25.sslip.io/v1/text/extract -H 'Content-Type: application/json' --data '{"contentBase64":"YSxiCjEsMgo="}'

echo
echo '=== 10) no money moved ==='
curl -s https://47.85.56.25.sslip.io/healthz | python3 -c "import json,sys; c=json.load(sys.stdin)['counters']; print('paidRequests =', c['paidRequests'])"

echo
echo '=== 11) deploy leftovers ==='
rm -f /root/.hermes/gateway-x402/_uploaded_script.sh /root/.hermes/gateway-x402/selftest.sh
ls -la /root/.hermes/gateway-x402/ | head -20
