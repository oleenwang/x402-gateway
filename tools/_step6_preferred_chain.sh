#!/bin/bash
set -x
echo "=== current renewal config"
cat /etc/letsencrypt/renewal/47.85.56.25.sslip.io.conf 2>/dev/null | head -40

echo "=== certbot version"
/opt/certbot-venv/bin/certbot --version

echo "=== current chain"
echo | openssl s_client -connect 127.0.0.1:443 -servername 47.85.56.25.sslip.io 2>/dev/null \
  | grep -E '^ *[0-9] s:|^ *[0-9] i:'

echo "=== stored ISRG Root X2 in the box trust store"
openssl x509 -in /usr/share/ca-certificates/mozilla/ISRG_Root_X2.crt -noout -subject -dates

echo "=== try preferred chain ISRG Root X1 (dry run first)"
/opt/certbot-venv/bin/certbot certonly \
  --webroot -w /var/www/acme \
  -d 47.85.56.25.sslip.io \
  --preferred-chain "ISRG Root X1" \
  --cert-name 47.85.56.25.sslip.io \
  --keep-until-expiring \
  --non-interactive --agree-tos --register-unsafely-without-email \
  --cert-path /etc/letsencrypt/live/47.85.56.25.sslip.io/cert.pem \
  --key-path /etc/letsencrypt/live/47.85.56.25.sslip.io/privkey.pem \
  --fullchain-path /etc/letsencrypt/live/47.85.56.25.sslip.io/fullchain.pem

echo "exit=$?"

echo "=== new chain"
grep -c 'BEGIN CERTIFICATE' /etc/letsencrypt/live/47.85.56.25.sslip.io/fullchain.pem
python3 - <<'PY'
import re
pem = open('/etc/letsencrypt/live/47.85.56.25.sslip.io/fullchain.pem').read()
for i, b in enumerate(re.findall(r'-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----', pem, re.S)):
    open(f'/tmp/nc{i}.pem','w').write(b)
PY
for f in /tmp/nc*.pem; do
  echo "--- $f"
  openssl x509 -in "$f" -noout -subject -issuer -dates
done

echo "=== reload nginx and re-verify"
nginx -t && systemctl reload nginx
sleep 1
echo | openssl s_client -connect 127.0.0.1:443 -servername 47.85.56.25.sslip.io -verify_return_error 2>&1 \
  | grep -E 'Verify return code|verify error'
