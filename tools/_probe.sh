#!/bin/bash
set -x
export DEBIAN_FRONTEND=noninteractive
apt-get install -y certbot 2>&1 | tail -8
echo "=== CERTBOT VERSION"
certbot --version 2>&1
echo "=== NGINX VERSION"
nginx -v 2>&1
echo "=== 443 LISTENER TEST (background, 40s)"
nohup python3 -c "
import socket, time
s = socket.socket()
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(('0.0.0.0', 443))
s.listen(5)
time.sleep(40)
" > /tmp/443test.log 2>&1 &
sleep 3
ss -ltn | grep -E ':443' || echo "no 443 listener"
echo "=== DISK"
df -h / | tail -1
echo "=== FREE"
free -m | head -2
