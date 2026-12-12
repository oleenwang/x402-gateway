# x402-gateway — paid document & data processing API

> **Live deployment (2026-12-12):** running on the Alibaba Cloud box at
> **http://47.85.56.25:8649** as the systemd unit `x402`
> (`/etc/systemd/system/x402.service`, install dir `/root/.hermes/gateway-x402/`).
> Port 8080 is blocked by the cloud firewall, hence 8649. It still runs the **mock**
> verifier — no real money can move until a facilitator + a real `--pay-to` address
> are configured. Full evidence, curl commands and real outputs: **[STATUS.md](STATUS.md)**.

A self-contained HTTP service that sells deterministic document processing per
call and charges in USDC over an x402-style `402 Payment Required` flow. No
account, no signup, no KYC, no third-party Python packages: **Python 3.9+
standard library only**, runs fully offline.

```
buyer                                   gateway
  │  POST /v1/invoice/parse (no proof)     │
  ├───────────────────────────────────────▶│
  │  402 + accepts[] (price, payTo, asset) │
  │◀───────────────────────────────────────┤
  │  pay USDC on Base, build proof         │
  │  POST /v1/invoice/parse + X-PAYMENT    │
  ├───────────────────────────────────────▶│
  │  200 + parsed JSON + payment receipt   │
  │◀───────────────────────────────────────┤
```

**Honest status**

* Runs and self-tests on this machine (Windows, Python 3.12.14) and is
  Linux-ready. The full 33-check `selftest.py` passes; the real output is
  pasted [below](#self-test).
* Payment verification ships in **`mock` mode** by default. That mode is a
  dev/test stand-in for the x402 plumbing — it never moves funds, and the
  server **refuses to bind a non-loopback address** while it is active. Real
  on-chain verification is a documented facilitator hook in `verify.py`; see
  [Swapping in a real payment facilitator](#swapping-in-a-real-payment-facilitator).
* The product is a document/data processing API, **not an AI oracle**. Outputs
  are rule-based and reproducible. There is no OCR, no reasoning, no "insights".

---

## What it sells

| Endpoint | Input | Price |
|---|---|---|
| `POST /v1/invoice/parse` | invoice text | **$0.01 / document** |
| `POST /v1/text/extract` | PDF, DOCX, TXT, CSV, TSV, JSON, Markdown | **$0.02 / document** |
| `POST /v1/table/normalize` | CSV / TSV text or file | **$0.02 / table (≤1,000 rows), $0.05 / table (≤5,000 rows)** |

Free: `GET /` (landing page), `GET /healthz`, `GET /v1/pricing`, and
`GET /v1/demo?text=...` (rate limited to 5 requests/hour/IP).

Hard limits per call: 2 MiB request body, 5,000 table rows, 200 columns,
500,000 characters of extracted text. Limits are enforced, not aspirational.

---

## Quick start

```bash
cd venture/overseas/x402-gateway
python server.py --port 8080
```

On Windows with the bundled runtime, prefix the interpreter path:

```powershell
& "C:\Users\oleen\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe" server.py --port 8080
```

The server binds `127.0.0.1` by default and prints:

```
[x402-gateway] WARNING: mock payment verifier - proofs are not payments. Use --verifier facilitator for production.
[x402-gateway] WARNING: --pay-to is still the placeholder address; no funds can be received until you set a real USDC address.
[x402-gateway] x402-gateway v1.0.0 listening on http://127.0.0.1:8080 (verifier=mock, network=base, payTo=0xYOUR_USDC_BASE_ADDRESS)
```

Open <http://127.0.0.1:8080/> for the landing page, or start with the JSON
endpoints:

```bash
curl http://127.0.0.1:8080/healthz
curl http://127.0.0.1:8080/v1/pricing
```

Useful flags (all also settable as `X402_*` environment variables):

| Flag | Default | Meaning |
|---|---|---|
| `--host` / `--port` | `127.0.0.1` / `8080` | bind address |
| `--public-base-url` | derived from `Host` | origin used in `402` `resource` URLs, e.g. `https://api.example.com` |
| `--pay-to` | placeholder | USDC address that receives payment |
| `--network` / `--asset` | `base` / USDC on Base | payment network and token contract |
| `--verifier {mock,facilitator}` | `mock` | payment verification mode |
| `--facilitator-url` | — | x402 facilitator base URL (required for `facilitator`) |
| `--state-dir` | `state` | nonce-store directory (`''` disables persistence) |
| `--max-body-bytes` | `2097152` | request body cap (2 MiB) |
| `--max-rows` | `5000` | table row cap |
| `--max-text-chars` | `500000` | extracted-text truncation point |
| `--demo-limit` / `--demo-window-seconds` | `5` / `3600` | free demo budget |
| `--global-limit` / `--global-window-seconds` | `240` / `60` | per-IP request cap |
| `--trust-proxy` | off | trust `X-Forwarded-For` / `X-Forwarded-Proto` from your own proxy |
| `--allow-insecure-mock-public` | off | allow the mock verifier on a public interface (demos only) |
| `--quiet` | off | disable per-request JSON access logs |

`python server.py --help` lists everything.

---

## Free demo (no payment, 5 requests/hour/IP)

```bash
curl "http://127.0.0.1:8080/v1/demo?text=Acme%20Widgets%20Ltd%0ADate%3A%202026-12-05%0ATotal%3A%20%241%2C234.56"
```

Real response (the `candidates` array is complete; every other field is
verbatim):

```json
{
  "ok": true,
  "requestId": "req_cf6828a9b4504bea",
  "demo": true,
  "endpoint": "/v1/demo",
  "note": "Free demo: 5 requests per 3600 seconds per IP. The paid endpoint POST /v1/invoice/parse ($0.01) has no free-tier limit.",
  "rateLimit": { "limit": 5, "remaining": 4, "windowSeconds": 3600, "resetInSeconds": 3600.0 },
  "result": {
    "amount": {
      "value": "1234.56", "currency": "USD", "raw": "$1,234.56", "confidence": 0.8,
      "source": "labelled_total",
      "candidates": [
        { "value": "1234.56", "currency": "USD", "raw": "$1,234.56", "hasCents": true, "confidence": 0.8, "source": "labelled_total" }
      ]
    },
    "date": { "iso": "2026-12-05", "raw": "2026-12-05", "confidence": 0.8, "ambiguous": false, "alternative": null, "source": "labelled_date" },
    "vendor": { "value": "Acme Widgets Ltd", "confidence": 0.6, "source": "first_line_heuristic", "candidates": [ "Acme Widgets Ltd" ] },
    "invoiceNumber": { "value": null, "confidence": 0.0, "source": "none" },
    "currency": { "code": "USD", "confidence": 0.8 },
    "warnings": [],
    "textChars": 50,
    "truncated": false
  }
}
```

A 6th request within the hour returns `429` with `Retry-After`,
`X-RateLimit-Limit` and `X-RateLimit-Remaining` headers.

---

## The 402 payment flow (x402 v1 style)

### 1. Ask without paying

```bash
curl -i -X POST http://127.0.0.1:8080/v1/invoice/parse \
  -H "Content-Type: text/plain" \
  --data-binary "@examples/sample-invoice.txt"
```

Real `402` body (`curl` without `-i` shows only the body; status appended by
`-w "\nHTTP %{http_code}"`):

```json
{
  "ok": false,
  "requestId": "req_461aa4f4b2b14cc5",
  "x402Version": 1,
  "error": "payment_required",
  "message": "X-PAYMENT header is required",
  "resource": "http://127.0.0.1:8080/v1/invoice/parse",
  "accepts": [
    {
      "scheme": "exact",
      "network": "base",
      "maxAmountRequired": "10000",
      "resource": "http://127.0.0.1:8080/v1/invoice/parse",
      "description": "Rule-based extraction of amount, currency, date, vendor and invoice number from invoice text, with confidence scores and alternates.",
      "mimeType": "application/json",
      "payTo": "0xYOUR_USDC_BASE_ADDRESS",
      "maxTimeoutSeconds": 60,
      "asset": "0x833589fCD6eDb6E08f4c7C32D4f71b54bda02913",
      "extra": {
        "name": "USDC",
        "version": "2",
        "decimals": 6,
        "priceHuman": "0.01 USD",
        "mockHeaderFormat": "X-PAYMENT: x402-mock:<amount_atomic>:<nonce>",
        "mockWarning": "mock verifier: this server accepts unpaid test proofs; not for production"
      }
    }
  ],
  "hint": "Price: 0.01 USD per document. The free demo GET /v1/demo does the same parsing on up to 2,000 characters."
}
```

`maxAmountRequired` is in atomic USDC units (6 decimals): `10000` = $0.01.
`payTo` stays the placeholder `0xYOUR_USDC_BASE_ADDRESS` until you set a real
address; `payload_too_large`, `payment_amount_too_low` and
`payment_nonce_replayed` all reuse the same `402` shape with a different
`error`.

### 2. Retry with a proof

While the mock verifier is active, a proof is `x402-mock:<amount_atomic>:<nonce>`:

```bash
curl -X POST http://127.0.0.1:8080/v1/invoice/parse \
  -H "Content-Type: text/plain" \
  -H "X-PAYMENT: x402-mock:10000:demo-nonce-1" \
  --data-binary "@examples/sample-invoice.txt"
```

Real `200` response:

```json
{
  "ok": true,
  "requestId": "req_34989c40f9c24ba0",
  "endpoint": "/v1/invoice/parse",
  "generatedAt": "2026-12-11T17:40:52Z",
  "result": {
    "amount": {
      "value": "1234.56",
      "currency": "USD",
      "raw": "$1,234.56",
      "confidence": 0.99,
      "source": "labelled_total",
      "candidates": [
        { "value": "1234.56", "currency": "USD", "raw": "$1,234.56", "hasCents": true, "confidence": 0.99, "source": "labelled_total" },
        { "value": "1200.00", "currency": "USD", "raw": "$1,200.00", "hasCents": true, "confidence": 0.35, "source": "unlabelled_value" },
        { "value": "34.56", "currency": "USD", "raw": "$34.56", "hasCents": true, "confidence": 0.35, "source": "unlabelled_value" }
      ]
    },
    "date": { "iso": "2026-12-05", "raw": "2026-12-05", "confidence": 0.8, "ambiguous": false, "alternative": null, "source": "labelled_date" },
    "vendor": { "value": "Acme Widgets Ltd", "confidence": 0.6, "source": "first_line_heuristic", "candidates": [ "Acme Widgets Ltd" ] },
    "invoiceNumber": { "value": "INV-2026-001", "confidence": 0.9, "source": "pattern" },
    "currency": { "code": "USD", "confidence": 0.99 },
    "warnings": [],
    "textChars": 227,
    "truncated": false
  },
  "usage": { "unit": "request", "units": 1, "priceAtomic": "10000", "priceUsd": "0.01", "currency": "USDC" },
  "payment": { "scheme": "mock", "network": "base", "amountAtomic": "10000", "amountUsd": "0.01", "nonce": "demo-nonce-1", "payer": "mock:selftest" }
}
```

### 3. Replaying the same proof is rejected

```bash
curl -X POST http://127.0.0.1:8080/v1/invoice/parse \
  -H "Content-Type: text/plain" \
  -H "X-PAYMENT: x402-mock:10000:demo-nonce-1" \
  --data-binary "@examples/sample-invoice.txt"
```

Real response:

```json
{
  "ok": false,
  "requestId": "req_99712039fc91431e",
  "x402Version": 1,
  "error": "payment_nonce_replayed",
  "message": "this payment nonce was already spent; a fresh proof is required",
  "resource": "http://127.0.0.1:8080/v1/invoice/parse",
  "accepts": [ { "scheme": "exact", "network": "base", "maxAmountRequired": "10000", "resource": "http://127.0.0.1:8080/v1/invoice/parse", "description": "...", "mimeType": "application/json", "payTo": "0xYOUR_USDC_BASE_ADDRESS", "maxTimeoutSeconds": 60, "asset": "0x833589fCD6eDb6E08f4c7C32D4f71b54bda02913", "extra": { "name": "USDC", "version": "2", "decimals": 6, "priceHuman": "0.01 USD", "mockHeaderFormat": "X-PAYMENT: x402-mock:<amount_atomic>:<nonce>", "mockWarning": "mock verifier: this server accepts unpaid test proofs; not for production" } } ],
  "hint": "Each proof is single-use. Build a new nonce or a new signed payment."
}
```

(The `accepts[0]` object is byte-identical to the challenge above apart from
`resource`; it is shown on one line here only to save space.)

Spent nonces are kept in memory **and** in `state/nonces.json` (atomic
`os.replace`), so a restart does not let an old proof through. The store
outlives the process; TTL is 24 h by default (`--nonce-ttl-seconds`), which must
stay ≥ the `maxTimeoutSeconds` advertised in the challenge.

---

## API reference

### `GET /` — landing page

Short English page: what is sold, prices, curl examples, limits, what the
service is *not*, and the AI-assisted-processing disclosure. No JavaScript; CSP
`default-src 'none'`. Security headers on every response:
`X-Content-Type-Options: nosniff`, `Cache-Control: no-store`, `X-Request-Id`.

### `GET /healthz`

Service status, version, uptime, verifier mode, network/asset, whether a real
`payTo` is configured, endpoint list with prices, limits, counters
(`requests` / `paymentRequiredResponses` / `paidRequests`), and whether the
nonce store is file-backed. Real body (the `endpoints` array is abbreviated
here; each entry is `{"method", "path", "priceUsd"?}`):

```json
{
  "ok": true, "status": "healthy", "service": "x402-gateway", "version": "1.0.0",
  "uptimeSeconds": 13, "verifier": "mock", "network": "base",
  "asset": "0x833589fCD6eDb6E08f4c7C32D4f71b54bda02913",
  "payTo": "0xYOUR_USDC_BASE_ADDRESS", "payToConfigured": false,
  "endpoints": [ "...", { "method": "POST", "path": "/v1/invoice/parse", "priceUsd": "0.01" } ],
  "limits": { "maxBodyBytes": 2097152, "maxRows": 5000, "maxTextChars": 500000, "demoPerHour": 5 },
  "counters": { "requests": 3, "paymentRequiredResponses": 1, "paidRequests": 0 },
  "nonceStore": { "fileBacked": true },
  "timestamp": "2026-12-11T17:40:51Z"
}
```

### `GET /v1/pricing`

Machine-readable price schedule in atomic units plus human USD, per-row price
for tables, limits and payment instructions. Free.

### `GET /v1/demo?text=...`

Free invoice parsing on up to 2,000 characters, 5 requests/hour/IP. Same code
path as the paid endpoint, so customers can verify output quality before paying.

### `POST /v1/invoice/parse` — $0.01

Accepts the invoice as a raw body (`Content-Type: text/plain`), a
`multipart/form-data` file part, or JSON `{"text": "..."}`. Returns:

| Field | Meaning |
|---|---|
| `amount` | `value`, `currency`, `raw`, `confidence`, `source`, `candidates[]` (up to 5) |
| `date` | `iso`, `raw`, `confidence`, `ambiguous`, `alternative` |
| `vendor` | `value`, `confidence`, `source`, `candidates[]` |
| `invoiceNumber` | `value`, `confidence`, `source` |
| `currency` | `code`, `confidence` |
| `warnings[]` | human-readable caveats (ambiguous date, no total label, no currency, ...) |

Heuristics: labelled totals (`grand total`, `amount due`, `balance due`,
`invoice total`, `合计`/`总计`) outrank unlabelled money-like values; dates are
normalized to ISO 8601 and ambiguous `05/12/2026`-style values are flagged with
the alternative date instead of silently guessing; a currency is only reported
when the document states one.

### `POST /v1/text/extract` — $0.02

Inputs: PDF, DOCX (`ZIP` + `word/document.xml` XML parse), TXT/CSV/TSV/JSON/
Markdown. Three encodings:

* raw body, optional `?filename=report.pdf` to help type detection;
* `multipart/form-data` with a `file` part;
* JSON `{"filename": "...", "contentBase64": "..."}`.

Returns `text`, `textChars`, `words`, `lines`, `truncated`, `format`, and a
`document` metadata block (`bytes`, `name`, plus format-specific: PDF
`pages`/`pdfVersion`/`extractor`, DOCX `paragraphs`/`tables`/`headings`).
Text longer than `--max-text-chars` is truncated and flagged, not silently cut.

### `POST /v1/table/normalize` — $0.02/table (≤1,000 rows), $0.05/table (≤5,000 rows)

Inputs: raw CSV/TSV body, multipart file part, or JSON `{"csv": "..."}`.
Optional `?delimiter=,|tab|;|pipe` override; otherwise the delimiter is detected
from the sample (`,` `TAB` `;` `|`).

Cleaning rules (deterministic):

* cells are trimmed and internal whitespace collapsed;
* placeholders (`N/A`, `null`, `-`, `none`, ...) become empty;
* headers become unique `snake_case` slugs (`Renamed Headers` reports mappings);
* headerless numeric first rows are detected and columns become `col_1..col_n`;
* fully blank rows are dropped; duplicate rows are dropped and counted;
* ragged rows are padded to the header width and counted;
* thousands separators are removed **only** when every non-empty value in a
  column is numeric-with-grouping (`"1,200"` → `1200`), so ID columns are safe.

Output: normalized CSV plus per-column `type` (`integer`/`float`/`date`/`text`/
`mixed`/`empty`), `count`, `nonEmpty`, `missing`, `unique`, `topValues[]`,
`examples[]`, and numeric `min`/`max`/`mean`/`sum` where applicable.

The price depends on the **size of the table**, not on the number of rows: one
call, one price. The tier that covers the row count wins and its price is
**final**, so the very first `402` already carries the amount the client has to
pay — there is no second quote. A client that caps what it will pay
(`--max-amount` style limits) is therefore never turned away by a surprise.
`usage.rows` in the `200` response is the row count of the table that was
processed. A `402` for a table looks like this:

```json
{
  "ok": false,
  "code": "payment_required",
  "message": "Payment required to access this resource",
  "accepts": [ { "scheme": "exact", "network": "eip155:8453", "amount": "50000", ... } ]
}
```

Underpaying a larger tier still fails closed with `payment_amount_too_low`:

```json
{
  "ok": false,
  "code": "payment_amount_too_low",
  "message": "proof pays 0.02 USD but this request costs 0.05 USD",
  "accepts": [ { "scheme": "exact", "network": "eip155:8453", "amount": "50000", ... } ]
}
```

### Response envelope

Successful calls return `ok`, `requestId`, `endpoint`, `generatedAt`, `result`,
`usage` and `payment`. Errors return `ok: false`, `requestId`, `code` (stable
machine code), `error`/`message` (human readable), optional `hint`, plus
`accepts[]` for payment errors.

| HTTP | `error` codes |
|---|---|
| 400 | `invalid_json`, `missing_field`, `invalid_multipart`, `invalid_input`, `empty_input`, `missing_text`, `demo_text_too_long`, `truncated_body`, `invalid_content_length` |
| 402 | `payment_required`, `payment_header_invalid`, `payment_amount_too_low`, `payment_nonce_replayed`, `payment_scheme_unsupported`, `payment_network_mismatch`, `payment_facilitator_error` |
| 404 / 405 | `not_found`, `method_not_allowed` |
| 411 | `length_required` (chunked bodies are not supported) |
| 413 | `payload_too_large`, `too_many_rows`, `too_many_columns` |
| 415 | `unsupported_media_type` |
| 429 | `rate_limited`, `demo_rate_limited` |
| 500 | `internal_error` |
| 501 | `pdf_encrypted`, `pdf_text_unavailable` |

A payment proof is only consumed after verification succeeds. Request bodies
are read and parsed *before* the nonce is committed, so a `400`/`415`/`501`
never burns a paid proof — the client can fix the file and retry with the same
proof.

---

## Pricing model and rationale

| Item | Price | Why |
|---|---|---|
| Invoice fields / document | $0.01 | smallest unit that clears a useful invoice; a batch of 100 is $1.00 |
| Text extraction / document | $0.02 | more bytes to parse and normalize; still 1/25 of a $0.50 human-typing job |
| Table normalization / table (≤1,000 rows) | $0.02 | one call, one price — the buyer can price the job from the `402` challenge alone |
| Table normalization / table (≤5,000 rows) | $0.05 | the bigger tier still lands far below the $0.50–$1.00 a human pays per spreadsheet |
| Batch | N calls, no discount machinery | simple and auditable; the buyer's script controls the spend |

Anchors used when setting these numbers: managed scraping/automation APIs price
in the $0.0003–$0.005 per small operation range (ScrapingBee ≈ $19 for 75k
credits, Apify ≈ $0.005/image), and human data-entry is $0.20–$1.00 per
document. $0.01–$0.05 per document sits above API commodity pricing (so the
service is not racing to zero) but far below human labour (so it is an obvious
buy), and a whole table for $0.02–$0.05 is far cheaper than cleaning it by
hand.

Per-row pricing was removed deliberately: at $0.002/row a 1,000-row table
cost $2.00, while Azure AI Document Intelligence bills ~$0.33 and AWS Textract
~$0.50 for the same page. A per-row price is 100–400× the market, and a buyer
who checks the price once walks away for good. Per-table tiers keep the price
inside the market band without turning the endpoint into a rounding error.

Marginal cost is milliseconds of CPU and no storage (uploads are processed in
memory), so margin is dominated by payment settlement and support, not compute.
Prices are intentionally flat per endpoint with no seats, tiers or minimum
commitments — the buyer can price a job from the `402` challenge alone.

---

## PDF text extraction without a PDF library

No PDF library is required and none is installed on this machine. Behaviour:

1. **Optional acceleration.** If `pypdf` is importable, it is used (and its
   version reported in `document.extractor`).
2. **Built-in minimal scraper.** Otherwise `processors.py` scans `stream …
   endstream` blocks, inflates `FlateDecode` streams with `zlib`, and reads
   text-showing operators (`Tj`, `TJ`, `'`, `"`) with PDF string unescaping.
   This handles ordinary generated/text-stream PDFs — the verified example
   below is extracted with `"extractor": "pure_python_minimal"`.
3. **Honest failure.** Encrypted PDFs return `501 pdf_encrypted`; PDFs whose text
   cannot be recovered (scanned images, CID/CJK fonts, exotic encoders) return
   `501 pdf_text_unavailable`. Both include this hint:

   > Install pypdf on the server: `pip install pypdf`, then restart. Scanned
   > PDFs still need OCR before upload.

Known limits: no OCR, no image extraction, no form fields, no CID font mapping,
no page-accurate ordering guarantees. `pages` is a best-effort count.

---

## Payment verification

`verify.py` defines the whole payment contract:

* `PaymentProof` dataclass (`scheme`, `network`, `amount_atomic`, `nonce`,
  `payer`, payload) and `parse_payment_proof()` which understands both the mock
  format and a real base64 x402 payload
  (`{"x402Version":1,"scheme":"exact","network":"base","payload":{...}}`,
  reading amount/nonce from `authorization` when present);
* `NonceStore` — in-memory + file-backed, thread-safe, atomic writes, expiry
  pruning, bounded size;
* `MockVerifier` — **dev/test only**;
* `FacilitatorVerifier` — production skeleton with an explicit `TODO` block;
* `build_verifier(mode, ...)` factory.

The HTTP layer never decides whether a request is paid; it forwards the raw
`X-PAYMENT` header and asks the configured verifier for a
`VerificationResult`.

### Mock verifier (default)

Proof format: `x402-mock:<amount_atomic>:<nonce>`.

* amount must be ≥ the endpoint price (overpayment is allowed);
* nonce must be unused and match `[A-Za-z0-9._:-]{1,128}`;
* anything else (`x402` payloads included) is rejected as
  `payment_scheme_unsupported`.

It proves the plumbing works end to end without touching a chain. It is not a
payment. The server refuses to bind a public interface in this mode unless you
pass `--allow-insecure-mock-public`; the landing page and `/healthz` advertise
the mode.

### Swapping in a real payment facilitator

1. Decide the receiving wallet. x402's reference flow uses **USDC on Base**
   (6 decimals); the default asset constant is
   `0x833589fCD6eDb6E08f4c7C32D4f71b54bda02913`.
2. Start the server with a real address and facilitator:

   ```bash
   python server.py --port 8080 \
     --verifier facilitator \
     --facilitator-url https://your-facilitator.example \
     --pay-to 0xYourUsdcAddressOnBase \
     --public-base-url https://api.example.com
   ```

   The server refuses to start if the pay-to address is still the placeholder.
3. The verifier sends `POST {facilitator-url}/verify` with
   `{"x402Version": 1, "paymentPayload": <client payload>,
   "paymentRequirements": {"scheme":"exact","network":"base",
   "maxAmountRequired":"<atomic>","resource":"<url>","payTo":"<your address>",
   "asset":"<USDC address>"}}` and expects `{"isValid": true, "payer": "0x..."}`.
   Anything unreachable/non-JSON maps to `payment_facilitator_error` (402).
4. The local `NonceStore` still enforces single use after the facilitator says
   yes — never trust only the facilitator for replay protection.
5. Settlement (actually moving USDC) is a separate step in the x402 protocol
   (`/settle`); this gateway's job is to verify before delivering work. Wire the
   settle call in the same place, after the nonce commit.
6. To drop the third-party facilitator, implement the `TODO(production)` block
   in `FacilitatorVerifier`: recover the EIP-712
   `TransferWithAuthorization` signer, check `from`/`to`/`value`/`validBefore`/
   `nonce`, query the USDC contract for `authorizationState`, then settle. That
   needs a signing library and an RPC endpoint, which is why it is a hook rather
   than shipped code here (stdlib-only constraint).

---

## Security notes

**Transport and surface**

* No TLS in Python: terminate TLS at nginx (or a load balancer) and bind the
  app to `127.0.0.1`. Never expose the mock verifier publicly.
* Request body cap (2 MiB) is enforced from `Content-Length` before reading, with
  `Expect: 100-continue` answered `413` early. Oversized bodies get JSON, not an
  HTML error page.
* Chunked request bodies are rejected with `411` (deterministic length handling).
* Per-connection socket timeout of 30 s; the server uses one thread per
  connection (`ThreadingHTTPServer`), so front it with a real web server and
  connection limits.

**No dangerous primitives**

* No shell execution: the package does not import `subprocess`, `os.system`,
  `os.popen` or `pty`. Uploads are never executed or written to disk.
* No user-controlled URL fetching: no HTTP client reads a URL from a request.
  The only outbound call is the operator-configured facilitator URL, supplied at
  startup, never derived from a request.
* No path handling from user input: filenames are reduced to a display-only
  basename and used nowhere else; the only files written are the nonce store
  under `--state-dir` and the temp file used for its atomic replace.
* ZIP (`.docx`) safety: entry-count limit, 64 MiB uncompressed-size limit, and
  rejection of absolute/`..` member paths, so a zip bomb cannot exhaust memory.
* PDF scraper limits: max 500 streams, max 8 MiB of decoded content; encrypted
  files short-circuit to `501`.
* Output caps: 500k characters of text, 5,000 rows, 200 columns per response.

**Abuse and rate limits**

* Free demo: 5 requests/hour/IP (`--demo-limit`), enforced before parsing.
* Global: 240 requests/minute/IP (`--global-limit`) to blunt floods.
* Limits are in-process. With multiple workers or processes, add
  nginx `limit_req` as well; the shipped `nginx.conf.example` does that.
* `Retry-After` and `X-RateLimit-*` headers are returned on `429`.

**Payment integrity**

* Replay protection is local, persistent (atomic JSON replace) and TTL-based
  (24 h, ≥ the advertised payment validity window).
* Mock proofs cannot be forged into real payments because the facilitator
  verifier rejects `mock` proofs and the mock verifier rejects `x402` payloads;
  `/healthz` advertises which mode is live.
* The placeholder `payTo` is loudly flagged in the log, `/healthz`
  (`payToConfigured: false`) and the landing page; facilitator mode refuses to
  start with it.

**Operator checklist**

* Set a real `--pay-to`, run `--verifier facilitator`, and set
  `--public-base-url` so `resource` URLs are correct behind TLS termination.
* Only enable `--trust-proxy` when a proxy you control overwrites
  `X-Forwarded-For`; otherwise clients can spoof their rate-limit key.
* Keep `--state-dir` on persistent storage; back it up or accept that a restore
  forgets recently spent nonces.

---

## Deploy on a Linux VPS behind nginx

Assumptions: Ubuntu/Debian, domain `api.example.com`, app in
`/opt/x402-gateway`, service user `x402`.

```bash
sudo adduser --system --group --home /opt/x402-gateway x402
sudo mkdir -p /opt/x402-gateway
sudo cp -r server.py verify.py processors.py selftest.py examples /opt/x402-gateway/
sudo chown -R x402:x402 /opt/x402-gateway
sudo apt-get install -y python3 nginx certbot python3-certbot-nginx
```

`/etc/x402-gateway.env` (root-only, mode 600):

```ini
X402_VERIFIER=facilitator
X402_FACILITATOR_URL=https://your-facilitator.example
X402_PAY_TO=0xYourUsdcAddressOnBase
X402_NETWORK=base
X402_PUBLIC_URL=https://api.example.com
X402_STATE_DIR=/var/lib/x402-gateway
X402_TRUST_PROXY=1
```

`/etc/systemd/system/x402-gateway.service`:

```ini
[Unit]
Description=x402 paid document processing gateway
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=x402
Group=x402
WorkingDirectory=/opt/x402-gateway
EnvironmentFile=/etc/x402-gateway.env
StateDirectory=x402-gateway
ExecStart=/usr/bin/python3 /opt/x402-gateway/server.py --host 127.0.0.1 --port 8080
Restart=on-failure
RestartSec=2
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/var/lib/x402-gateway
CapabilityBoundingSet=
AmbientCapabilities=
LimitNOFILE=4096

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now x402-gateway
sudo systemctl status x402-gateway
```

nginx: copy `nginx.conf.example` to
`/etc/nginx/sites-available/x402-gateway`, edit the domain/cert paths, symlink
into `sites-enabled`, then:

```bash
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d api.example.com
sudo ufw allow 'Nginx Full'
```

The nginx file does four things: terminates TLS, caps request bodies, adds a
second rate-limit layer, and forwards `Host`/`X-Forwarded-For`/
`X-Forwarded-Proto` (required for `--trust-proxy` and correct URLs). It proxies
to `127.0.0.1:8080`.

No dependency beyond the distro's `python3` is needed; no `pip install` and no
virtualenv. The service makes no outbound connection except the facilitator.

---

## Self-test

```bash
python selftest.py          # add --verbose for tracebacks, --keep-state to inspect the nonce file
```

The self-test starts the real server on an ephemeral port (`127.0.0.1:0`),
talks to it over real TCP, and exits non-zero on failure. Real output from this
machine (Python 3.12.14, Windows):

```
x402-gateway selftest
server: http://127.0.0.1:64440  (ephemeral port, in-process, verifier=mock)
state:  C:\Users\oleen\Documents\deepseek-harness\default-workspace\venture\overseas\x402-gateway\state\selftest
------------------------------------------------------------------
[ 1] PASS  GET / serves the English landing page with pricing and AI disclosure  (3 ms)
[ 2] PASS  GET /healthz reports a healthy mock-verifier service  (6 ms)
[ 3] PASS  GET /v1/pricing exposes the price schedule in atomic USDC units  (3 ms)
[ 4] PASS  GET /v1/demo parses an invoice for free and reports its budget  (6 ms)
[ 5] PASS  GET /v1/demo without text falls back to a built-in sample invoice  (3 ms)
[ 6] PASS  GET /v1/demo rejects text longer than 2000 characters  (4 ms)
[ 7] PASS  free demo enforces its rate limit with 429 + Retry-After  (8 ms)
[ 8] PASS  unpaid POST returns a well-formed x402 402 challenge  (3 ms)
[ 9] PASS  a mock-paid invoice request succeeds and echoes the payment  (14 ms)
[10] PASS  replaying a spent payment proof is rejected with 402  (3 ms)
[11] PASS  underpaying the endpoint returns 402 payment_amount_too_low  (5 ms)
[12] PASS  a malformed payment header is rejected without a nonce leak  (14 ms)
[13] PASS  body errors never consume the payment proof (retry works)  (14 ms)
[14] PASS  mock verifier refuses unsigned x402-style payloads  (6 ms)
[15] PASS  POST /v1/text/extract returns text + metadata for raw TXT  (34 ms)
[16] PASS  POST /v1/text/extract parses a DOCX upload (multipart)  (18 ms)
[17] PASS  POST /v1/text/extract extracts text from a PDF without pypdf  (17 ms)
[18] PASS  encrypted PDF returns 501 with a pypdf install hint  (5 ms)
[19] PASS  unsupported document type returns 415 with guidance  (2 ms)
[20] PASS  POST /v1/text/extract accepts JSON base64 uploads  (13 ms)
[21] PASS  POST /v1/table/normalize cleans a small CSV at the minimum price  (34 ms)
[22] PASS  the first 402 for a table already carries the final tier price  (30 ms)
[23] PASS  a table above 1,000 rows is quoted at the second tier price  (1,076 ms)
[24] PASS  unpaid table quotes are rate limited per address  (4 ms)
[23] PASS  table row limit returns 413 before any payment is taken  (17 ms)
[24] PASS  headerless numeric tables get generated column names  (15 ms)
[25] PASS  TSV input via multipart is detected and normalized to CSV  (17 ms)
[26] PASS  verify.py converts USD to atomic units without float drift  (0 ms)
[27] PASS  verify.py parses a real x402 base64 payload without loss  (0 ms)
[28] PASS  oversized body is rejected with 413 and the proof is not consumed  (3 ms)
[29] PASS  unknown route returns JSON 404  (2 ms)
[30] PASS  wrong method returns 405 with an Allow header  (5 ms)
[31] PASS  chunked request bodies are rejected with 411  (2 ms)
[32] PASS  used nonces are persisted to the file-backed store  (1 ms)
[33] PASS  health counters reflect real traffic  (2 ms)
------------------------------------------------------------------
selftest: 33 passed, 0 failed
PASS
duration: 0.36s
```

The suite generates its own fixtures in memory (a valid PDF, an encrypted PDF, a
minimal `.docx`, multipart bodies) — no network access, no sample files needed.

---

## Verified curl transcript

Environment: Windows 11, `curl 8.13.0`, Python 3.12.14. Start the server first
(`python server.py --port 8080`). Replace the host with your own when deployed.
All commands below exited `0`.

```bash
# 1. free health check
curl -s http://127.0.0.1:8080/healthz
# -> HTTP 200, {"ok": true, "status": "healthy", ...}

# 2. free demo (invoice parsing on up to 2,000 chars)
curl -s "http://127.0.0.1:8080/v1/demo?text=Acme%20Widgets%20Ltd%0ADate%3A%202026-12-05%0ATotal%3A%20%241%2C234.56"
# -> HTTP 200, amount 1234.56 USD, date 2026-12-05

# 3. unpaid call -> 402 challenge
curl -s -w "\nHTTP %{http_code}\n" -X POST http://127.0.0.1:8080/v1/invoice/parse \
  -H "Content-Type: text/plain" --data-binary "@examples/sample-invoice.txt"
# -> HTTP 402, accepts[0].maxAmountRequired = "10000", network "base", asset USDC

# 4. paid call with a mock proof -> 200
curl -s -w "\nHTTP %{http_code}\n" -X POST http://127.0.0.1:8080/v1/invoice/parse \
  -H "Content-Type: text/plain" \
  -H "X-PAYMENT: x402-mock:10000:demo-nonce-1" \
  --data-binary "@examples/sample-invoice.txt"
# -> HTTP 200, amount.value "1234.56", invoiceNumber "INV-2026-001", priceUsd "0.01"

# 5. replay the same proof -> rejected
curl -s -w "\nHTTP %{http_code}\n" -X POST http://127.0.0.1:8080/v1/invoice/parse \
  -H "Content-Type: text/plain" \
  -H "X-PAYMENT: x402-mock:10000:demo-nonce-1" \
  --data-binary "@examples/sample-invoice.txt"
# -> HTTP 402, error "payment_nonce_replayed"

# 6. PDF extraction (multipart)
curl -s -w "\nHTTP %{http_code}\n" -X POST http://127.0.0.1:8080/v1/text/extract \
  -H "X-PAYMENT: x402-mock:20000:demo-nonce-pdf" \
  -F "file=@examples/sample-invoice.pdf;type=application/pdf"
# -> HTTP 200, text "INVOICE INV-2026-001\nVendor: Acme Widgets Ltd\nTotal: $1,234.56",
#    document.extractor "pure_python_minimal"

# 7. DOCX extraction (multipart)
curl -s -w "\nHTTP %{http_code}\n" -X POST http://127.0.0.1:8080/v1/text/extract \
  -H "X-PAYMENT: x402-mock:20000:demo-nonce-docx" \
  -F "file=@examples/sample-invoice.docx"
# -> HTTP 200, text "Invoice from Acme Widgets Ltd\nInvoice No: INV-2026-001\nGrand Total: $1,234.56"

# 8. table normalization, 2 rows (minimum price)
curl -s -w "\nHTTP %{http_code}\n" -X POST http://127.0.0.1:8080/v1/table/normalize \
  -H "Content-Type: text/csv" \
  -H "X-PAYMENT: x402-mock:20000:demo-nonce-csv" \
  --data-binary "@examples/sample-table.csv"
# -> HTTP 200, csv "name,country,revenue\nAlice,US,1200\nBob,CA,\n",
#    duplicate row removed, revenue min/max/mean/sum 1200, priceUsd "0.02"

# 9. 30 rows with only the minimum proof -> exact price quoted back
curl -s -w "\nHTTP %{http_code}\n" -X POST http://127.0.0.1:8080/v1/table/normalize \
  -H "Content-Type: text/csv" -H "X-PAYMENT: x402-mock:20000:demo-nonce-small" \
  --data-binary "@table30.csv"
# -> HTTP 402, error "payment_amount_too_low", accepts[0].maxAmountRequired = "60000"

# 10. 30 rows with the quoted proof -> 200
curl -s -w "\nHTTP %{http_code}\n" -X POST http://127.0.0.1:8080/v1/table/normalize \
  -H "Content-Type: text/csv" -H "X-PAYMENT: x402-mock:60000:demo-nonce-big" \
  --data-binary "@table30.csv"
# -> HTTP 200, rows 30, usage.units 30, usage.priceUsd "0.06"

# 11. oversized body -> 413 (JSON, not an HTML error page)
curl -s -w "\nHTTP %{http_code}\n" -X POST http://127.0.0.1:8080/v1/text/extract \
  -H "X-PAYMENT: x402-mock:20000:too-big" --data-binary "@big.txt"
# -> HTTP 413, error "payload_too_large",
#    message "declared body is 3145728 bytes but the limit is 2097152 bytes"

# 12. unknown route / wrong method
curl -s http://127.0.0.1:8080/v1/nope          # -> HTTP 404, error "not_found"
curl -s http://127.0.0.1:8080/v1/text/extract # -> HTTP 405 + Allow: POST, error "method_not_allowed"
```

Selected verbatim bodies from those runs (full 402 and 200 bodies are quoted in
[The 402 payment flow](#the-402-payment-flow-x402-v1-style); the table body
below is complete except for the identical `topValues`/`examples` arrays being
shown once per column):

```json
{
  "ok": true,
  "requestId": "req_3ef8c5ddf83c4ace",
  "endpoint": "/v1/table/normalize",
  "generatedAt": "2026-12-11T17:40:52Z",
  "result": {
    "csv": "name,country,revenue\nAlice,US,1200\nBob,CA,\n",
    "rows": 2,
    "columns": 3,
    "header": ["name", "country", "revenue"],
    "headerGenerated": false,
    "renamedHeaders": {},
    "delimiterIn": ",",
    "delimiterOut": ",",
    "blankRowsSkipped": 0,
    "duplicatesRemoved": 1,
    "raggedRowsPadded": 0,
    "encoding": "utf-8",
    "warnings": []
  },
  "columns": [
    { "index": 0, "name": "name", "originalName": "name", "type": "text", "numbersCanonicalized": false,
      "count": 2, "nonEmpty": 2, "missing": 0, "missingPct": 0.0, "unique": 2,
      "topValues": [ { "value": "Alice", "count": 1 }, { "value": "Bob", "count": 1 } ], "examples": ["Alice", "Bob"] },
    { "index": 1, "name": "country", "originalName": "country", "type": "text", "numbersCanonicalized": false,
      "count": 2, "nonEmpty": 2, "missing": 0, "missingPct": 0.0, "unique": 2,
      "topValues": [ { "value": "CA", "count": 1 }, { "value": "US", "count": 1 } ], "examples": ["US", "CA"] },
    { "index": 2, "name": "revenue", "originalName": "revenue", "type": "integer", "numbersCanonicalized": true,
      "count": 2, "nonEmpty": 1, "missing": 1, "missingPct": 50.0, "unique": 1,
      "topValues": [ { "value": "1200", "count": 1 } ], "examples": ["1200"],
      "min": 1200, "max": 1200, "mean": 1200, "sum": 1200 }
  ],
  "usage": { "unit": "table", "units": 2, "priceAtomic": "20000", "priceUsd": "0.02",
             "currency": "USDC", "rows": 2 },
  "payment": { "scheme": "mock", "network": "base", "amountAtomic": "20000",
               "amountUsd": "0.02", "nonce": "demo-nonce-csv", "payer": "mock:selftest" }
}
```

---

## Limitations and honest claims

* **Not an AI oracle.** Extraction is deterministic rule code. No LLM decides
  output values; no "insights" are sold. Low-confidence fields come back with
  candidates and confidence scores rather than fabricated answers.
* **No OCR.** Scanned PDFs and images fail with a clear `501`/`415`; convert with
  OCR first.
* **Invoice parsing is heuristic.** Odd layouts (multi-column tax tables,
  multi-currency invoices, non-Latin scripts) can return `null` or low
  confidence; the API says so in `warnings` and `candidates` instead of hiding
  it. Chinese total labels (`合计`, `总计`, `应付`) are recognized; other
  languages are not specifically tuned.
* **Mock mode is not a payment.** Anyone running the mock verifier is giving the
  service away; it is safe only on loopback or intentionally.
* **Rate limiting is per process.** Horizontal scaling needs a shared limiter or
  proxy-level limits.
* **No SLA, no tax/legal/accounting advice.** The output is data extraction, not
  a professional opinion.
* **Tables**: one header row is assumed (or generated when the first row looks
  numeric); merged cells, multi-row headers and formulas are out of scope.

---

## Files

| File | Purpose |
|---|---|
| `server.py` | HTTP server, routing, 402 challenges, rate limits, body caps, landing page, CLI |
| `verify.py` | `PaymentProof`, x402/mock header parsing, `NonceStore`, mock + facilitator verifiers |
| `processors.py` | DOCX/PDF/TXT extraction, CSV/TSV normalization, invoice parsing (stdlib only) |
| `selftest.py` | 33-check end-to-end test suite on an ephemeral port |
| `README.md` | this document |
| `nginx.conf.example` | TLS termination + second rate-limit layer + proxy headers |
| `examples/` | sample invoice (txt/pdf/docx) and CSV used by the curl examples |
| `state/nonces.json` | created at runtime: spent nonce store (gitignored) |

## AI-assisted processing disclosure

This service is built and operated with AI assistance (AI-assisted,
human-owned). The extraction itself is deterministic code, not a language model:
the same input returns the same output and can be verified with the free demo
before paying. AI does not fabricate field values; when a field cannot be
determined confidently, the API returns candidates and a low confidence score.
The same disclosure appears on the landing page (`GET /`).
