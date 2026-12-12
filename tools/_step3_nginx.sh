#!/bin/bash
set -x
export DEBIAN_FRONTEND=noninteractive

# --- ACME webroot under /var/www (readable by the nginx worker) -------------
mkdir -p /var/www/acme/.well-known/acme-challenge
chmod -R 755 /var/www/acme
echo "acme-probe-ok" > /var/www/acme/.well-known/acme-challenge/probe.txt

# --- nginx: port 80 serves the ACME challenge, everything else 301 -> TLS ---
cat > /etc/nginx/sites-available/x402-sslip <<'EOF'
# x402-gateway TLS front end.
#  * port 80  -> ACME HTTP-01 challenge only, then a 301 to https
#  * port 443 -> TLS termination, reverse proxy to the gateway on 127.0.0.1:8649
server {
    listen 80;
    listen [::]:80;
    server_name 47.85.56.25.sslip.io;

    location ^~ /.well-known/acme-challenge/ {
        root /var/www/acme;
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

echo "=== LOCAL ACME PROBE (Host header)"
curl -s -H 'Host: 47.85.56.25.sslip.io' http://127.0.0.1/.well-known/acme-challenge/probe.txt
echo "=== PUBLIC ACME PROBE (Host header)"
curl -s --max-time 15 -H 'Host: 47.85.56.25.sslip.io' http://47.85.56.25/.well-known/acme-challenge/probe.txt
echo "=== PUBLIC ACME PROBE (no Host header, sslip.io resolves to us)"
curl -s --max-time 15 http://47.85.56.25.sslip.io/.well-known/acme-challenge/probe.txt
echo "=== DEFAULT SITE STILL SERVES (no Host header -> default server)"
curl -s -o /dev/null -w "%{http_code}\n" http://47.85.56.25/
echo "=== EKKO 8648 STILL OK"
curl -s -o /dev/null -w "%{http_code}\n" http://47.85.56.25:8648/healthz
echo "=== GATEWAY 8649 STILL OK"
curl -s -o /dev/null -w "%{http_code}\n" http://47.85.56.25:8649/healthz
echo "=== CERTBOT IN VENV"
/opt/certbot-venv/bin/certbot --version 2>&1 | tail -1
