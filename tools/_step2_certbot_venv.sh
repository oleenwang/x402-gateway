#!/bin/bash
set -x
export DEBIAN_FRONTEND=noninteractive
apt-get install -y python3.11-venv 2>&1 | tail -3
python3 -m venv /opt/certbot-venv 2>&1 | tail -3
/opt/certbot-venv/bin/pip install --upgrade pip setuptools wheel 2>&1 | tail -3
/opt/certbot-venv/bin/pip install certbot 2>&1 | tail -5
echo "=== CERTBOT VERSION"
/opt/certbot-venv/bin/certbot --version 2>&1
echo "=== ACME PATH TEST WITH CORRECT HOST"
curl -s -H 'Host: 47.85.56.25.sslip.io' http://127.0.0.1/.well-known/acme-challenge/probe.txt
echo "=== PUBLIC WITH HOST HEADER"
curl -s --max-time 15 -H 'Host: 47.85.56.25.sslip.io' http://47.85.56.25/.well-known/acme-challenge/probe.txt
