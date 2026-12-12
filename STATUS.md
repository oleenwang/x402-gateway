# x402-gateway — deployment STATUS

Date: 2026-12-12 (Asia/Shanghai)
Box: Alibaba Cloud `47.85.56.25` (Debian 12, systemd 252), root via the Ekko Studio hermes terminal.
Owner of the pay-to address: the operator (lead), via the systemd drop-in `X402_PAY_TO`.

---

## 1. Public URL

**`https://47.85.56.25.sslip.io`** — the x402 paid-API gateway, live with the **real facilitator**.

| Layer | Where it runs |
|---|---|
| TLS + reverse proxy | nginx 1.22.1 on `:80` / `:443` (public) |
| Gateway (plain HTTP, loopback only) | `127.0.0.1:8649`, stdlib Python 3.14.9, systemd unit `x402` |
| Certificate | Let's Encrypt, `/etc/letsencrypt/live/47.85.56.25.sslip.io/` |
| Install path | `/root/.hermes/gateway-x402/` (`server.py`, `verify.py`, `processors.py`, `config.json`, `server.log`, `state/`) |

* Port **8648** (Ekko Studio) is **untouched** — `GET http://127.0.0.1:8648/healthz` → `200`.
* Port **80** serves the ACME HTTP-01 webroot (`/var/www/acme`) and 301-redirects everything else to HTTPS.
* The nginx site must keep the `location ^~ /.well-known/acme-challenge/` block, otherwise certbot renewal breaks.

### Certificate (measured on the box, `openssl s_client`)

```
subject=CN = 47.85.56.25.sslip.io
issuer=C = US, O = Let's Encrypt, CN = YR2
notBefore=Dec 12 04:34:19 2026 GMT
notAfter=Mar 12 04:34:18 2027 GMT
X509v3 Subject Alternative Name:
    DNS:47.85.56.25.sslip.io
```

Chain as served:

```
 0 s:CN = 47.85.56.25.sslip.io            i:C = US, O = Let's Encrypt, CN = YR2
 1 s:C = US, O = Let's Encrypt, CN = YR2   i:C = US, O = ISRG, CN = Root YR
 2 s:C = US, O = ISRG, CN = Root YR        i:C = US, O = Internet Security Research Group, CN = ISRG Root X1
```

**Why RSA and not ECDSA:** the first certificate was issued with an ECDSA key and its chain
terminated at *ISRG Root X2*. This workstation's Windows trust store still ships an **expired**
ISRG Root X2 (notAfter Sep 15 2025), which shadowed the new chain and made every client fail with
`certificate has expired`. The certificate was therefore re-issued with an RSA key
(`certbot --key-type rsa --rsa-key-size 2048 --preferred-chain "ISRG Root X1" --force-renewal`),
so the chain terminates at **ISRG Root X1** (notAfter Sep 2 2032) and verifies with the default
Windows store — no `--cacert`, no `-k`.

---

## 2. Current configuration (on the box)

`/root/.hermes/gateway-x402/config.json`:

```json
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
```

`/etc/systemd/system/x402.service` (mirrored in `deploy/x402.service`):

```
[Service]
Type=simple
WorkingDirectory=/root/.hermes/gateway-x402
Environment=X402_FACILITATOR_URL=https://facilitator.payai.network
Environment=X402_PUBLIC_URL=https://47.85.56.25.sslip.io
Environment=X402_PAY_TO=0xB6DF7913df4A11346dFDF13F10BC68974B4cca81
ExecStart=/root/.hermes/tools/python-3.14.9+20261021-linux-x64/bin/python3 \
  /root/.hermes/gateway-x402/server.py \
  --host 127.0.0.1 --port 8649 \
  --config /root/.hermes/gateway-x402/config.json \
  --verifier facilitator --settle-after-verify --require-pay-to --tls
Restart=always
RestartSec=3
```

`/etc/systemd/system/x402.service.d/payto.conf` (operator-owned, written by
`venture/ops/set_payto.py`):

```
[Service]
Environment=X402_PAY_TO=0xB6DF7913df4A11346dFDF13F10BC68974B4cca81
```

**Configuration precedence (implemented, do not change):**

```
config.json key  >  CLI flag  >  argparse default  >  X402_PAY_TO environment variable
```

Consequences: `config.json` must **not** contain `payTo` (it would shadow the drop-in); the
environment variable name `X402_PAY_TO` is fixed; switching verifier is a one-line config edit +
`systemctl restart x402`, no rebuild. See `deploy/SET-PAYTO.md`.

---

## 3. `GET /healthz` over public HTTPS — real output

```
$ curl -s https://47.85.56.25.sslip.io/healthz
{
  "ok": true,
  "status": "healthy",
  "service": "x402-gateway",
  "version": "1.0.0",
  "uptimeSeconds": 45,
  "verifier": "facilitator",
  "verifierConfigured": "facilitator",
  "network": "base",
  "asset": "0x833589fCD6eDb6E08f4c7C32D4f71b54bda02913",
  "payTo": "0xB6DF7913df4A11346dFDF13F10BC68974B4cca81",
  "payToConfigured": true,
  "tls": true,
  "tlsMode": "on",
  "publicBaseUrl": "https://47.85.56.25.sslip.io",
  "facilitator": {
    "url": "https://facilitator.payai.network",
    "configured": true,
    "reachable": true,
    "supportsNetwork": true,
    "error": null
  },
  "readyForRealPayments": true,
  "endpoints": [ ... ],
  "limits": { "maxBodyBytes": 2097152, "maxRows": 5000, "maxTextChars": 500000, "demoPerHour": 5 },
  "counters": { "requests": 9, "paymentRequiredResponses": 4, "paidRequests": 0 },
  "nonceStore": { "fileBacked": true },
  "timestamp": "2026-12-12T05:49:31Z"
}
```

### `readyForRealPayments` logic

`true` **only** when all three hold (exactly the operator's rule):

1. the effective verifier is `facilitator` (not `mock`, not a degraded `auto`);
2. `payTo` is a real, non-placeholder EVM address (`payToConfigured == true`);
3. TLS is on (`tls == true`).

When it is `false`, `/healthz` also returns `notReadyBecause: [...]` naming the missing condition.

Note: the facilitator's own reachability is reported separately as `facilitator.reachable` /
`facilitator.error`. While the facilitator is down, paid endpoints answer **HTTP 503**
(see §6) — the three-condition rule above is deliberately unchanged.

---

## 4. The facilitator: `https://facilitator.payai.network`

No self-hosting needed — PayAI's public facilitator is used.

### `GET /supported`

```json
{
  "kinds": [ { "x402Version": 1, "scheme": "exact", "network": "base" } ],
  "extensions": [ "bazaar", "eip2612GasSponsoring", "erc20ApprovalGasSponsoring", "builder-code" ]
}
```

It supports `base` (and `eip155:8453`, which is the same chain by CAIP-2 alias).

### `POST /verify` — request the gateway sends

```json
{
  "x402Version": 1,
  "paymentPayload": {
    "x402Version": 1,
    "scheme": "exact",
    "network": "base",
    "payload": {
      "signature": "0x<64 hex>",
      "authorization": {
        "from": "0x…", "to": "0x…", "value": "20000",
        "validAfter": "…", "validBefore": "…", "nonce": "0x…"
      }
    }
  },
  "paymentRequirements": {
    "scheme": "exact",
    "network": "base",
    "maxAmountRequired": "20000",
    "resource": "https://47.85.56.25.sslip.io/v1/text/extract",
    "description": "…",
    "mimeType": "application/json",
    "payTo": "0xB6DF7913df4A11346dFDF13F10BC68974B4cca81",
    "maxTimeoutSeconds": 60,
    "asset": "0x833589fCD6eDb6E08f4c7C32D4f71b54bda02913",
    "extra": { "name": "USDC", "version": "2" }
  }
}
```

### Live answers (wrong signature — nothing settles)

```
POST /verify      → 200 {"isValid":false,"invalidReason":"invalid_exact_evm_signature","payer":"0x1111111111111111111111111111111111111111"}
POST /verify {}   → 400 {"isValid":false,"invalidReason":"invalid_payment_requirements","invalidMessage":": Invalid input"}
POST /settle      → 200 {"success":false,"network":"base","transaction":"","errorReason":"invalid_exact_evm_signature","payer":"0x1111111111111111111111111111111111111111"}
```

Note the spelling difference: the facilitator answers `invalid_exact_evm_signature` while x402 v1
§9 spells it `invalid_exact_evm_payload_signature`. `verify.py` normalises it
(`normalize_facilitator_reason()`), so clients always see a §9 code. **No invented codes are ever
emitted**; the emitted set is:

```
insufficient_funds, invalid_exact_evm_payload_authorization_valid_after,
invalid_exact_evm_payload_authorization_valid_before, invalid_exact_evm_payload_value,
invalid_exact_evm_payload_signature, invalid_exact_evm_payload_recipient_mismatch,
invalid_network, invalid_payload, invalid_payment_requirements, invalid_scheme,
unsupported_scheme, invalid_x402_version, invalid_transaction_state,
unexpected_verify_error, unexpected_settle_error
```

---

## 5. Read-only self-test against the live gateway (no money moved)

Wrong signature → **HTTP 402** with the §9 signature code in `X-PAYMENT-RESPONSE`.

```
$ curl -si -X POST https://47.85.56.25.sslip.io/v1/text/extract \
    -H 'Content-Type: application/json' \
    -H "X-PAYMENT: <base64 payload with signature 0x1111…2222>" \
    --data '{"contentBase64":"YSxiCjEsMgo="}'

HTTP/2 402
server: nginx/1.22.1
content-type: application/json; charset=utf-8
x-request-id: req_359b49ef616b450d
x-payment-response: eyJzdWNjZXNzIjpmYWxzZSwidHJhbnNhY3Rpb24iOiIiLCJuZXR3b3JrIjoiYmFzZSIsInBheWVyIjoiMHgxMTExMTExMTExMTExMTExMTExMTExMTExMTExMTExMTExMTExMTExIiwiZXJyb3JSZWFzb24iOiJpbnZhbGlkX2V4YWN0X2V2bV9wYXlsb2FkX3NpZ25hdHVyZSJ9

{
  "ok": false,
  "requestId": "req_359b49ef616b450d",
  "x402Version": 1,
  "error": "facilitator rejected the payment: invalid_exact_evm_signature",
  "code": "payment_header_invalid",
  "message": "facilitator rejected the payment: invalid_exact_evm_signature",
  "resource": "https://47.85.56.25.sslip.io/v1/text/extract",
  "accepts": [ { "scheme": "exact", "network": "base", "maxAmountRequired": "20000", … } ]
}
```

Decoded `X-PAYMENT-RESPONSE`:

```json
{"success":false,"transaction":"","network":"base","payer":"0x1111111111111111111111111111111111111111","errorReason":"invalid_exact_evm_payload_signature"}
```

Other checks from the same run:

```
no payment header          → 402 (challenge)
mock proof (x402-mock:…)   → 402 (rejected; the mock verifier never takes over in facilitator mode)
/healthz paidRequests      → 0      (no money moved)
```

**Nothing was settled and no funds moved.** The facilitator rejects a bogus signature during
signature verification, before any transfer.

### The success path (transaction hash) is proven mechanically, not with money

A local **stub facilitator** (`tools/local_test.py`) answers `/verify` with `isValid: true` and
`/settle` with a known hash. The gateway then reports exactly that hash:

```
[ok] settled request -> 200
[ok] settlement: success == true   <- {'success': True, 'transaction': '0xabab…abab', 'network': 'base', 'payer': '0x4444…4444'}
[ok] settlement: transaction is the facilitator's tx hash
[ok] settlement: transaction is 0x + 64 hex
[ok] the gateway really called /settle   <- 1
```

So `X-PAYMENT-RESPONSE.transaction` is the **real facilitator transaction hash**
(`^0x[0-9a-fA-F]{64}$`); the mock hash is only ever synthesised in mock mode.
The real end-to-end settlement with a wallet is still untested (see §7).

---

## 6. Fail-closed behaviour (facilitator down → 503, never free service)

Proven live on the box with an **isolated second instance** on `127.0.0.1:8650` that has its own
config file pointing at a dead facilitator. The production instance on `:8649` was not touched.

```
--- isolated instance healthz ---
{ "verifier": "facilitator",
  "facilitator": { "url": "https://127.0.0.1:9/dead", "reachable": false,
                   "error": "URLError: <urlopen error [Errno 111] Connection refused>" } }

--- paid endpoint WITH a proof, facilitator unreachable ---
HTTP/1.1 503 Service Unavailable
{
  "ok": false,
  "requestId": "req_74ec221c76984404",
  "error": "payment facilitator unreachable: URLError: <urlopen error [Errno 111] Connection refused>",
  "code": "payment_facilitator_unavailable",
  "hint": "The payment facilitator is unavailable, so the gateway cannot verify payments right now. It refuses to serve paid endpoints instead of guessing. Retry shortly."
}

--- mock proof against the same instance ---
status=402          (rejected, never 200)

--- production service after the test ---
production healthz status=200
production verifier = facilitator | readyForRealPayments = True | paidRequests = 0
```

Failure matrix:

| Situation | Behaviour |
|---|---|
| Facilitator unreachable | **HTTP 503** `payment_facilitator_unavailable` — no content served, **never** a mock fallback |
| Facilitator rejects the proof | **HTTP 402**, `X-PAYMENT-RESPONSE.success=false` + §9 `errorReason` |
| `--require-pay-to` and no pay-to address | **HTTP 503** `payment_disabled` (the service still starts, `/healthz` still works) |
| Mock mode without `--allow-insecure-mock-public` | **HTTP 503** `payment_disabled` |
| `--verifier auto` and the facilitator is down at startup | refuses to start unless `--allow-insecure-mock-public` is given |

---

## 7. x402 v1 specification check (operator's checker, run from this workstation)

```
$ python venture/ops/x402_spec_check.py https://47.85.56.25.sslip.io
...
合计 90 项：PASS 86 / FAIL 0 / NOTE 4
```

The 4 NOTEs are expected in facilitator mode (the checker notes that the *mock* payment-header
format is absent because the verifier is now the real facilitator):

```
[ note ] healthz: verifier=facilitator …
[ note ] /v1/text/extract: mock 支持头格式 …
[ note ] /v1/table/normalize: mock 支持头格式 …
[ note ] /v1/invoice/parse: mock 支持头格式 …
```

**FAIL 0.**

---

## 8. What still blocks real money

1. **No real settlement has been executed.** The facilitator is reachable and the `/verify` and
   `/settle` code paths are implemented and proven (mechanically, with a stub), but a genuine
   end-to-end payment — a wallet signing an EIP-3009 `transferWithAuthorization` over Base mainnet
   USDC (domain `USDC` / `2`) — has **not** been run, because that moves real money and needs an
   explicit go-ahead plus a funded wallet.
2. **The pay-to address is the operator's**, not invented by the gateway: `0xB6DF7913df4A11346dFDF13F10BC68974B4cca81`,
   injected by the systemd drop-in. Change it with `venture/ops/set_payto.py <address>`
   (see `deploy/SET-PAYTO.md`).
3. **The service is unauthenticated.** Any client may hit the paid endpoints; the payment itself
   is the only gate. Add an API key / rate limit per key before selling it.
4. **The box is small and was loaded** (load average 15 at one point) — the Ekko Studio terminal
   on `:8648` became unresponsive for ~10 minutes while the box was saturated. The gateway itself
   was fine. Watch the load if more agents deploy to the same box.
5. **Certificate renewal** depends on the port-80 ACME webroot staying in the nginx site.
   Certbot lives in `/opt/certbot-venv/bin/certbot` (5.11.0), not the Debian package
   (the distro 2.1.0 crashes on import). A staging dry-run passes on the box:

   ```
   $ /opt/certbot-venv/bin/certbot renew --dry-run --cert-name 47.85.56.25.sslip.io
   Simulating renewal of an existing certificate for 47.85.56.25.sslip.io
   Congratulations, all simulated renewals succeeded:
     /etc/letsencrypt/live/47.85.56.25.sslip.io/fullchain.pem (success)
   ```

   The webroot is `/var/www/acme` and the challenge path is
   `/var/www/acme/.well-known/acme-challenge/` (a write-and-fetch probe returns 200).

---

## 9. Local-tool caveats (this workstation)

* **`curl.exe` is broken machine-wide**: every request fails with
  `schannel: AcquireCredentialsHandle failed: SEC_E_NO_CREDENTIALS (0x8009030E)` — including
  `example.com` and `letsencrypt.org`. It is a Windows/Schannel fault, not a gateway problem.
  Use Python's `urllib`/`ssl`, or run `curl` on the box, for evidence.
* The Windows trust store's expired ISRG Root X2 is why the certificate was re-issued with an RSA
  key (§1).
* The DSH sandbox does not allow writes to the system temp directories — local tests use
  `venture/overseas/x402-gateway/state/_selftest`.

---

## 10. Tooling in this directory

| File | Purpose |
|---|---|
| `server.py` | the gateway (stdlib only) |
| `verify.py` | proof parsing, nonce store, mock + facilitator verifiers, §9 error-code normalisation |
| `processors.py` | the three paid document processors |
| `deploy/x402.service` | the systemd unit as deployed |
| `deploy/nginx-x402-sslip.conf` | the nginx TLS site as deployed |
| `deploy/SET-PAYTO.md` | **pay-to + verifier switch runbook** |
| `tools/deploy_box.py` | full deploy: upload code, nginx site, config.json, unit, restart, verify |
| `tools/box_shell.py` | stdlib WebSocket client for the Ekko Studio / hermes terminal |
| `tools/box_exec.py` | upload a shell script to the box and run it |
| `tools/local_test.py` | the end-to-end acceptance test (mock + facilitator + stub facilitator) |
| `tools/facilitator_probe.py` | probe a facilitator's `/supported`, `/verify`, `/settle` |
| `tools/selftest_bad_signature.sh` | live read-only self-test (wrong signature → 402) |
| `tools/selftest_failclosed.sh` | live proof that a dead facilitator yields 503, not free service |
| `tools/selftest_facilitator_capture.sh` | capture the facilitator's live answers for the docs |
| `tools/wait_for_box.py` | poll until the (sometimes overloaded) box answers again |
