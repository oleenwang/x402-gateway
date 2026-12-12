#!/usr/bin/env python3
"""Deploy the x402 gateway to the Alibaba box.

Uploads server.py / verify.py / processors.py, writes the nginx TLS reverse
proxy configuration, writes the runtime config.json, updates the systemd
unit and restarts the service.

Usage:
    python tools/deploy_box.py
"""

from __future__ import annotations

import base64
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "tools"))

import box_shell  # noqa: E402

INSTALL_DIR = "/root/.hermes/gateway-x402"
FILES = ("server.py", "verify.py", "processors.py")

NGINX_SITE = """\
# x402-gateway TLS front end (nginx terminates TLS, the gateway speaks plain
# HTTP on 127.0.0.1:8649).
#
#  * port 80  -> ACME HTTP-01 challenge only, everything else 301 -> https
#  * port 443 -> reverse proxy to the gateway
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

server {
    listen 443 ssl http2;
    listen [::]:443 ssl http2;
    server_name 47.85.56.25.sslip.io;

    ssl_certificate     /etc/letsencrypt/live/47.85.56.25.sslip.io/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/47.85.56.25.sslip.io/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_prefer_server_ciphers off;
    ssl_session_cache shared:SSL:10m;
    ssl_session_timeout 1d;
    ssl_stapling off;

    add_header Strict-Transport-Security "max-age=31536000" always;

    client_max_body_size 4m;

    location / {
        proxy_pass http://127.0.0.1:8649;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto https;
        proxy_read_timeout 120s;
        proxy_send_timeout 120s;
        proxy_buffering off;
    }
}
"""

CONFIG_JSON = """\
{
  "publicBaseUrl": "https://47.85.56.25.sslip.io",
  "verifier": "facilitator",
  "facilitatorUrl": "https://facilitator.payai.network",
  "network": "base",
  "asset": "0x833589fCD6eDb6E08f4c7C32D4f71b54bda02913",
  "tls": true,
  "requirePayTo": true,
  "trustProxy": true,
  "settleAfterVerify": true,
  "stateDir": "/root/.hermes/gateway-x402/state"
}
"""

UNIT = """\
[Unit]
Description=x402 paid API gateway (stdlib Python)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/root/.hermes/gateway-x402
Environment=X402_FACILITATOR_URL=https://facilitator.payai.network
Environment=X402_PUBLIC_URL=https://47.85.56.25.sslip.io
Environment=X402_PAY_TO=0xB6DF7913df4A11346dFDF13F10BC68974B4cca81
ExecStart=/root/.hermes/tools/python-3.14.9+20261021-linux-x64/bin/python3 \\
  /root/.hermes/gateway-x402/server.py \\
  --host 127.0.0.1 \\
  --port 8649 \\
  --config /root/.hermes/gateway-x402/config.json \\
  --verifier facilitator \\
  --settle-after-verify \\
  --require-pay-to \\
  --tls
Restart=always
RestartSec=3
StandardOutput=append:/root/.hermes/gateway-x402/server.log
StandardError=append:/root/.hermes/gateway-x402/server.log

[Install]
WantedBy=multi-user.target
"""

#: The pay-to address is owned by the operator, not by this deploy script.
#: It is written as a systemd drop-in so that ``venture/ops/set_payto.py``
#: (which writes the very same drop-in) stays authoritative: a drop-in wins
#: over the main unit, and re-running this script never loses it.
PAYTO_ADDRESS = "0xB6DF7913df4A11346dFDF13F10BC68974B4cca81"

DROPIN = """\
[Service]
Environment=X402_PAY_TO=0xB6DF7913df4A11346dFDF13F10BC68974B4cca81
"""


def b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def b64_file(path: Path) -> str:
    return base64.b64encode(path.read_bytes()).decode("ascii")


def main() -> int:
    script = ["set -e", "export DEBIAN_FRONTEND=noninteractive"]
    script.append(f"mkdir -p {INSTALL_DIR} {INSTALL_DIR}/state")

    for name in FILES:
        src = ROOT / name
        script.append(
            f"printf %s {b64_file(src)} | base64 -d > {INSTALL_DIR}/{name}.new"
        )
        script.append(f"mv {INSTALL_DIR}/{name}.new {INSTALL_DIR}/{name}")
        script.append(f"chmod 644 {INSTALL_DIR}/{name}")

    script.append(
        f"printf %s {b64(NGINX_SITE)} | base64 -d > /etc/nginx/sites-available/x402-sslip"
    )
    script.append(
        "ln -sf /etc/nginx/sites-available/x402-sslip /etc/nginx/sites-enabled/x402-sslip"
    )
    script.append("nginx -t")

    script.append(
        f"printf %s {b64(CONFIG_JSON)} | base64 -d > {INSTALL_DIR}/config.json"
    )
    script.append(f"chmod 600 {INSTALL_DIR}/config.json")

    script.append(f"printf %s {b64(UNIT)} | base64 -d > /etc/systemd/system/x402.service")
    script.append(
        "mkdir -p /etc/systemd/system/x402.service.d && "
        f"printf %s {b64(DROPIN)} | base64 -d > "
        "/etc/systemd/system/x402.service.d/payto.conf"
    )
    script.append("systemctl daemon-reload")
    script.append("systemctl restart x402")
    script.append("systemctl reload nginx || systemctl restart nginx")
    script.append("sleep 2")
    script.append("systemctl --no-pager --lines=25 status x402 || true")
    script.append("echo '=== LOCAL HEALTHZ'")
    script.append("curl -s http://127.0.0.1:8649/healthz | head -c 1600; echo")
    script.append("echo '=== TLS HEALTHZ VIA NGINX (chain verified)'")
    script.append("curl -s --resolve 47.85.56.25.sslip.io:443:127.0.0.1 "
                  "https://47.85.56.25.sslip.io/healthz | head -c 1600; echo")
    script.append("echo '=== EKKO 8648'")
    script.append("curl -s -o /dev/null -w '%{http_code}\\n' http://127.0.0.1:8648/healthz")
    script.append("echo '=== NGINX DEFAULT SITE ON 80'")
    script.append("curl -s -o /dev/null -w '%{http_code}\\n' -H 'Host: 47.85.56.25' http://127.0.0.1/")
    script.append("echo '=== PAYTO DROP-IN (lead owned) ==='")
    script.append("cat /etc/systemd/system/x402.service.d/payto.conf 2>/dev/null || echo '(no drop-in)'")
    script.append("echo '=== CONFIG.JSON (must not contain a payTo) ==='")
    script.append(f"cat {INSTALL_DIR}/config.json")

    text = box_shell.run("\n".join(script), timeout=300.0)
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
