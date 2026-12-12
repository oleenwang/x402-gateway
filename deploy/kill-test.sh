#!/bin/bash
# Verify the gateway survives a hard kill: systemd must restart it.
OLD=$(systemctl show -p MainPID --value x402)
echo "OLD_PID=$OLD"
kill -9 "$OLD"
sleep 6
NEW=$(systemctl show -p MainPID --value x402)
echo "NEW_PID=$NEW"
echo "is-enabled=$(systemctl is-enabled x402)"
echo "is-active=$(systemctl is-active x402)"
echo "NRestarts=$(systemctl show -p NRestarts --value x402)"
ss -ltnp | grep 8649
tail -3 /root/.hermes/gateway-x402/server.log
