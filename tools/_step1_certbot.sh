#!/bin/bash
set -x
export DEBIAN_FRONTEND=noninteractive
dpkg --configure -a 2>&1 | tail -5
apt-get install -y certbot 2>&1 | tail -6
echo "=== CERTBOT"
certbot --version 2>&1
echo "=== WEBROOT"
mkdir -p /root/www/acme/.well-known/acme-challenge
echo "acme-probe-ok" > /root/www/acme/.well-known/acme-challenge/probe.txt

cat > /etc/nginx/sites-available/x402-sslip <<'EOF'
# HTTP-01 challenge endpoint for the x402 gateway certificate.
# Everything else on port 80 is redirected to the TLS endpoint.
server {
    listen 80;
    listen [::]:80;
    server_name 47.85.56.25.sslip.io;

    location ^~ /.well-known/acme-challenge/ {
        root /root/www/acme;
        default_type "text/plain";
    }

    location / {
        return 301 https://$host$request_uri;
    }
}
EOF
ln -sf /etc/nginx/sites-available/x402-sslip /etc/nginx/sites-enabled/x402-sslip
nginx -t 2>&1
systemctl reload nginx 2>&1
sleep 1
echo "=== LOCAL ACME PROBE"
curl -s http://127.0.0.1/.well-known/acme-challenge/probe.txt
echo "=== PUBLIC ACME PROBE"
curl -s --max-time 15 http://47.85.56.25/.well-known/acme-challenge/probe.txt
echo "=== DEFAULT SITE STILL OK"
curl -s -o /dev/null -w "%{http_code}\n" http://47.85.56.25/
echo "=== EKKO 8648 STILL OK"
curl -s -o /dev/null -w "%{http_code}\n" http://47.85.56.25:8648/healthz
