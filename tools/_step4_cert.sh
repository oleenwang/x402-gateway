#!/bin/bash
set -x
export DEBIAN_FRONTEND=noninteractive

echo "=== DRY RUN"
/opt/certbot-venv/bin/certbot certonly \
  --webroot -w /var/www/acme \
  -d 47.85.56.25.sslip.io \
  --register-unsafely-without-email \
  --non-interactive --agree-tos \
  --dry-run 2>&1 | tail -30
echo "=== DRY RUN EXIT: $?"

echo "=== REAL ISSUE"
/opt/certbot-venv/bin/certbot certonly \
  --webroot -w /var/www/acme \
  -d 47.85.56.25.sslip.io \
  --register-unsafely-without-email \
  --non-interactive --agree-tos 2>&1 | tail -30
echo "=== ISSUE EXIT: $?"

echo "=== CERT INFO"
/opt/certbot-venv/bin/certbot certificates 2>&1 | tail -20
ls -l /etc/letsencrypt/live/47.85.56.25.sslip.io/ 2>&1
