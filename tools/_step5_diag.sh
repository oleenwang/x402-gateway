#!/bin/bash
echo "=== fullchain.pem cert count"
grep -c 'BEGIN CERTIFICATE' /etc/letsencrypt/live/47.85.56.25.sslip.io/fullchain.pem

echo "=== each cert in fullchain.pem"
python3 - <<'PY'
import re
pem = open('/etc/letsencrypt/live/47.85.56.25.sslip.io/fullchain.pem').read()
blocks = re.findall(r'-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----', pem, re.S)
print('blocks:', len(blocks))
for i, b in enumerate(blocks):
    open(f'/tmp/chain{i}.pem','w').write(b)
PY
for f in /tmp/chain*.pem; do
  echo "--- $f"
  openssl x509 -in "$f" -noout -subject -issuer -dates
done

echo "=== served chain (how many certs nginx sends)"
echo | openssl s_client -connect 127.0.0.1:443 -servername 47.85.56.25.sslip.io -showcerts 2>/dev/null \
  | grep -E 'BEGIN CERTIFICATE|subject=|issuer='

echo "=== verify served chain against the system trust store (from the box)"
echo | openssl s_client -connect 127.0.0.1:443 -servername 47.85.56.25.sslip.io -verify_return_error -verify 5 2>&1 \
  | grep -E 'Verify return code|Verification|verify error|depth'

echo "=== nginx config actually loaded for 443"
nginx -T 2>/dev/null | grep -n -A3 'listen 443' | head -30
echo "=== ssl_certificate lines"
nginx -T 2>/dev/null | grep -n 'ssl_certificate' | head -10
