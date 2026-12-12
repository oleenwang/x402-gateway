#!/bin/sh
# Start the x402 gateway without systemd (fallback launcher).
# Survives the calling shell: setsid + nohup + detached stdio.
set -e
DIR=/root/.hermes/gateway-x402
PY=/root/.hermes/tools/python-3.14.9+20261021-linux-x64/bin/python3
cd "$DIR"
mkdir -p "$DIR/state"
if [ -f "$DIR/server.pid" ] && kill -0 "$(cat "$DIR/server.pid")" 2>/dev/null; then
  echo "already running: pid $(cat "$DIR/server.pid")"
  exit 0
fi
setsid nohup "$PY" "$DIR/server.py" \
  --host 0.0.0.0 \
  --port 8649 \
  --public-base-url http://47.85.56.25:8649 \
  --verifier mock \
  --allow-insecure-mock-public \
  --state-dir "$DIR/state" \
  >> "$DIR/server.log" 2>&1 < /dev/null &
echo $! > "$DIR/server.pid"
sleep 1
echo "started pid $(cat "$DIR/server.pid")"
