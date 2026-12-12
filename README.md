# x402-gateway

Single source of truth for the docsmith x402 document API gateway.

The running instance is `/root/.hermes/gateway-x402/server.py` on the
Alibaba production host. Changes flow one way:

    production  ->  this repo  ->  production

Every commit must carry the self-check output that proved it works.
