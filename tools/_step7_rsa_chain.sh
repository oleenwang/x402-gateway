#!/bin/bash
set -x
echo "=== BEFORE: current chain"
echo | openssl s_client -connect 127.0.0.1:443 -servername 47.85.56.25.sslip.io 2>/dev/null \
  | grep -E '^ *[0-9] s:|^ *[0-9] i:'

echo "=== re-issue with an RSA key so the chain terminates at ISRG Root X1"
/opt/certbot-venv/bin/certbot certonly \
  --webroot -w /var/www/acme \
  -d 47.85.56.25.sslip.io \
  --key-type rsa --rsa-key-size 2048 \
  --preferred-chain "ISRG Root X1" \
  --cert-name 47.85.56.25.sslip.io \
  --force-renewal \
  --non-interactive --agree-tos --register-unsafely-without-email \
  --cert-path /etc/letsencrypt/live/47.85.56.25.sslip.io/cert.pem \
  --key-path /etc/letsencrypt/live/47.85.56.25.sslip.io/privkey.pem \
  --fullchain-path /etc/letsencrypt/live/47.85.56.25.sslip.io/fullchain.pem
echo "certbot exit=$?"

echo "=== NEW chain contents"
grep -c 'BEGIN CERTIFICATE' /etc/letsencrypt/live/47.85.56.25.sslip.io/fullchain.pem
python3 - <<'PY'
import re
pem = open('/etc/letsencrypt/live/47.85.56.25.sslip.io/fullchain.pem').read()
for i, b in enumerate(re.findall(r'-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----', pem, re.S)):
    open(f'/tmp/rc{i}.pem','w').write(b)
PY
for f in /tmp/rc*.pem; do
  echo "--- $f"
  openssl x509 -in "$f" -noout -subject -issuer -dates
done

echo "=== reload nginx"
nginx -t && systemctl reload nginx
sleep 1

echo "=== verify from the box (no -k)"
curl -sS -o /tmp/h2.json -w 'HTTP %{http_code}\n' https://47.85.56.25.sslip.io/healthz
curl -v https://47.85.56.25.sslip.io/healthz 2>&1 | grep -E 'subject:|issuer:|start date|expire date|SSL certificate verify|HTTP/2 200'

echo "=== chain as seen by a client"
echo | openssl s_client -connect 47.85.56.25:443 -servername 47.85.56.25.sslip.io 2>/dev/null \
  | grep -E '^ *[0-9] s:|^ *[0-9] i:'
echo | openssl s_client -connect 47.85.56.25:443 -servername 47.85.56.25.sslip.io -verify_return_error 2>&1 \
  | grep -E 'Verify return code|verify error'
