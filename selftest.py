#!/usr/bin/env python3
"""End-to-end self-test for the x402 gateway.

Starts the real HTTP server in-process on an ephemeral port (127.0.0.1:0), then
exercises every endpoint over a real TCP connection, including:

  * the free landing page, health and pricing endpoints;
  * the rate-limited free demo and its 429 path;
  * the x402 402 challenge shape;
  * mock-paid calls on all three paid endpoints;
  * replay rejection of a spent nonce;
  * underpayment rejection;
  * per-row dynamic pricing for /v1/table/normalize;
  * DOCX and PDF extraction with generated fixtures (plus the 501 degradation
    path for an encrypted PDF);
  * oversized-body rejection (413), row-limit rejection, 404 and 405;
  * nonce-store persistence to disk.

Usage:
    python selftest.py            # run everything
    python selftest.py --verbose  # also dump response bodies for failures

Exit status: 0 when every check passes, 1 otherwise.
"""

from __future__ import annotations

import argparse
import base64
import http.client
import io
import json
import os
import shutil
import sys
import threading
import time
import traceback
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import processors  # noqa: F401  (imported for the package import check below)
import server as gateway  # noqa: E402
import verify as payment  # noqa: E402

HOST = "127.0.0.1"
STATE_DIR = os.path.join(HERE, "state", "selftest")
# The body limit has to fit a 1,200-row table so the second price tier can
# be exercised end to end.
MAX_BODY = 262_144
MAX_ROWS = 2_000
DEMO_LIMIT = 10


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #

INVOICE_TEXT = """INVOICE
Acme Widgets Ltd
123 Industrial Way, Springfield

Invoice No: INV-2026-001
Date: 2026-12-05
Due Date: 2027-01-04

Description        Amount
Consulting hour    $1,200.00
Support retainer   $34.56

Grand Total: $1,234.56
"""


def _pdf_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def make_minimal_pdf(lines) -> bytes:
    """Build a small but structurally valid single-page PDF (uncompressed)."""
    content_lines = ["BT", "/F1 14 Tf", "72 720 Td"]
    for index, line in enumerate(lines):
        if index:
            content_lines.append("0 -20 Td")
        content_lines.append(f"({_pdf_escape(line)}) Tj")
    content_lines.append("ET")
    content = ("\n".join(content_lines) + "\n").encode("latin-1", "replace")

    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"endstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref_offset = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref_offset}\n%%EOF\n"
    ).encode()
    return bytes(out)


def make_encrypted_pdf() -> bytes:
    """A PDF whose trailer declares /Encrypt, so the extractor must return 501."""
    body = make_minimal_pdf(["secret"]).replace(
        b"trailer\n<< /Size 6 /Root 1 0 R >>",
        b"trailer\n<< /Size 7 /Root 1 0 R /Encrypt 6 0 R >>",
    )
    return body


def make_docx(paragraphs) -> bytes:
    """Build a minimal valid .docx (ZIP + WordprocessingML)."""
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body>"
        + "".join(
            f'<w:p><w:pPr><w:pStyle w:val="{"Heading1" if index == 0 else "Normal"}"/></w:pPr>'
            f'<w:r><w:t xml:space="preserve">{_xml_escape(text)}</w:t></w:r></w:p>'
            for index, text in enumerate(paragraphs)
        )
        + "</w:body></w:document>"
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-'
        'officedocument.wordprocessingml.document.main+xml"/>'
        "</Types>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
        'relationships/officeDocument" Target="word/document.xml"/>'
        "</Relationships>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("_rels/.rels", rels)
        archive.writestr("word/document.xml", document)
    return buffer.getvalue()


def _xml_escape(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def make_multipart(filename: str, data: bytes, content_type: str) -> tuple[bytes, str]:
    boundary = "----x402selftestboundary7f3a"
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode("utf-8")
    body = head + data + f"\r\n--{boundary}--\r\n".encode("utf-8")
    return body, f"multipart/form-data; boundary={boundary}"


# --------------------------------------------------------------------------- #
# Test harness
# --------------------------------------------------------------------------- #


class CheckFailure(AssertionError):
    pass


def expect(condition, message: str) -> None:
    if not condition:
        raise CheckFailure(message)


class Harness:
    def __init__(self, port: int, verbose: bool = False) -> None:
        self.port = port
        self.verbose = verbose
        self.results: list[tuple[str, bool, str]] = []
        self.current = ""

    def request(self, method: str, path: str, body=None, headers=None):
        connection = http.client.HTTPConnection(HOST, self.port, timeout=20)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            data = response.read()
            header_map = {key.lower(): value for key, value in response.getheaders()}
            return response.status, header_map, data
        finally:
            connection.close()

    def json_request(self, method: str, path: str, body=None, headers=None):
        status, header_map, data = self.request(method, path, body, headers)
        try:
            payload = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            payload = None
        return status, header_map, payload, data

    def check(self, name: str, function) -> None:
        self.current = name
        started = time.perf_counter()
        try:
            function()
        except CheckFailure as exc:
            self.results.append((name, False, str(exc)))
            print(f"[{len(self.results):2d}] FAIL  {name}")
            print(f"       {exc}")
        except Exception as exc:  # noqa: BLE001 - report, keep going
            self.results.append((name, False, f"{type(exc).__name__}: {exc}"))
            print(f"[{len(self.results):2d}] FAIL  {name}")
            print(f"       {type(exc).__name__}: {exc}")
            if self.verbose:
                traceback.print_exc()
        else:
            elapsed = (time.perf_counter() - started) * 1000.0
            self.results.append((name, True, ""))
            print(f"[{len(self.results):2d}] PASS  {name}  ({elapsed:.0f} ms)")

    def summary(self) -> int:
        passed = sum(1 for _, ok, _ in self.results if ok)
        failed = len(self.results) - passed
        print("-" * 66)
        if failed:
            print(f"selftest: {passed} passed, {failed} FAILED")
            for name, ok, detail in self.results:
                if not ok:
                    print(f"  FAILED: {name} -> {detail}")
            print("FAIL")
            return 1
        print(f"selftest: {passed} passed, 0 failed")
        print("PASS")
        return 0


# --------------------------------------------------------------------------- #
# Checks
# --------------------------------------------------------------------------- #


def build_checks(harness: Harness, runtime: gateway.Runtime):
    checks: list[tuple[str, object]] = []

    def check(name):
        def decorator(function):
            checks.append((name, function))
            return function

        return decorator

    # -- free endpoints ---------------------------------------------------- #

    @check("GET / serves the English landing page with pricing and AI disclosure")
    def _landing():
        status, headers, data = harness.request("GET", "/")
        expect(status == 200, f"status {status}")
        expect("text/html" in headers.get("content-type", ""), headers.get("content-type"))
        page = data.decode("utf-8")
        for needle in (
            "Document and data processing API",
            "AI-assisted processing disclosure",
            "USDC",
            "X-PAYMENT",
            "$0.02 per document",
            "$0.02 per table",
            "HTTP 402",
            "curl",
        ):
            expect(needle in page, f"landing page is missing {needle!r}")
        expect("content-security-policy" in headers, "missing CSP header")
        expect("javascript" not in page.lower(), "landing page must not ship scripts")

    @check("GET /healthz reports a healthy mock-verifier service")
    def _healthz():
        status, _, payload, _ = harness.json_request("GET", "/healthz")
        expect(status == 200, f"status {status}")
        expect(payload["ok"] is True, "ok flag")
        expect(payload["status"] == "healthy", payload["status"])
        expect(payload["verifier"] == "mock", payload["verifier"])
        expect(payload["network"] == "base", payload["network"])
        expect(payload["payToConfigured"] is False, "placeholder pay-to must be flagged")
        expect(payload["limits"]["maxBodyBytes"] == MAX_BODY, payload["limits"])
        expect(len(payload["endpoints"]) == 7, len(payload["endpoints"]))

    @check("GET /v1/pricing exposes the price schedule in atomic USDC units")
    def _pricing():
        status, _, payload, _ = harness.json_request("GET", "/v1/pricing")
        expect(status == 200, f"status {status}")
        by_endpoint = {item["endpoint"]: item for item in payload["endpoints"]}
        expect(len(by_endpoint) == 3, len(by_endpoint))
        expect(by_endpoint["/v1/invoice/parse"]["minUsd"] == "0.01", "invoice price")
        expect(by_endpoint["/v1/text/extract"]["minUsd"] == "0.02", "extract price")
        table = by_endpoint["/v1/table/normalize"]
        # Table pricing is per table, tiered by row count -- never per row.
        expect(table["perRowUsd"] is None, table["perRowUsd"])
        expect(table["minUsd"] == "0.02", table["minUsd"])
        expect(
            table["tiers"]
            == [
                {"maxRows": 1_000, "atomic": "20000", "usd": "0.02"},
                {"maxRows": 5_000, "atomic": "50000", "usd": "0.05"},
            ],
            table["tiers"],
        )
        expect(payload["currency"] == "USDC", payload["currency"])
        expect(payload["payTo"], "payTo missing")

    @check("GET /v1/demo parses an invoice for free and reports its budget")
    def _demo():
        text = "Acme Widgets Ltd\nDate: 2026-12-05\nTotal: $1,234.56 USD"
        from urllib.parse import quote

        status, headers, payload, _ = harness.json_request(
            "GET", f"/v1/demo?text={quote(text)}"
        )
        expect(status == 200, f"status {status}")
        expect(payload["demo"] is True, "demo flag")
        result = payload["result"]
        expect(result["amount"]["value"] == "1234.56", result["amount"])
        expect(result["amount"]["currency"] == "USD", result["amount"])
        expect(result["date"]["iso"] == "2026-12-05", result["date"])
        expect("Acme" in (result["vendor"]["value"] or ""), result["vendor"])
        expect(payload["rateLimit"]["remaining"] >= 0, payload["rateLimit"])
        expect(headers.get("x-ratelimit-limit") == str(DEMO_LIMIT), headers)

    @check("GET /v1/demo without text falls back to a built-in sample invoice")
    def _demo_missing_text():
        status, _, payload, _ = harness.json_request("GET", "/v1/demo")
        # A blind probe must get a usable answer, not a 400: the demo falls
        # back to a built-in sample invoice.
        expect(status == 200, f"status {status}")
        expect(payload["demoDefaultSample"] is True, payload.get("demoDefaultSample"))
        expect(payload["result"]["amount"]["value"], payload["result"]["amount"])

    @check("GET /v1/demo rejects text longer than 2000 characters")
    def _demo_too_long():
        status, _, payload, _ = harness.json_request(
            "GET", "/v1/demo?text=" + "a" * 2001
        )
        expect(status == 400, f"status {status}")
        expect(payload["code"] == "demo_text_too_long", payload.get("code"))

    @check("free demo enforces its rate limit with 429 + Retry-After")
    def _demo_rate_limit():
        # Swap in a tiny limiter so the limit can be reached immediately.
        runtime.demo_limiter = gateway.RateLimiter(2, 3600)
        statuses = []
        for _ in range(3):
            status, headers, _ = harness.request("GET", "/v1/demo?text=Total%3A%20%241.00")
            statuses.append(status)
            if status == 429:
                expect("retry-after" in headers, "429 must carry Retry-After")
                expect(statuses[:2] == [200, 200], f"first two must pass, got {statuses}")
        expect(statuses[-1] == 429, f"expected 429, got {statuses}")
        expect(statuses.count(429) == 1, statuses)

    # -- payment plumbing --------------------------------------------------- #

    @check("unpaid POST returns a well-formed x402 402 challenge")
    def _challenge():
        status, headers, payload, _ = harness.json_request(
            "POST",
            "/v1/invoice/parse",
            body=INVOICE_TEXT.encode(),
            headers={"Content-Type": "text/plain"},
        )
        expect(status == 402, f"status {status}")
        expect("application/json" in headers.get("content-type", ""), headers)
        expect(payload["x402Version"] == 2, payload["x402Version"])
        expect(payload["code"] == "payment_required", payload.get("code"))
        accepts = payload["accepts"]
        expect(isinstance(accepts, list) and len(accepts) == 1, accepts)
        requirement = accepts[0]
        expect(requirement["scheme"] == "exact", requirement["scheme"])
        # x402 v2: CAIP-2 chain id and "amount" (v1 used "base" and
        # "maxAmountRequired").
        expect(requirement["network"] == "eip155:8453", requirement["network"])
        expect(requirement["amount"] == "10000", requirement)
        expect("maxAmountRequired" not in requirement, requirement)
        expect(payload["resource"]["url"].endswith("/v1/invoice/parse"), payload["resource"])
        expect(requirement["payTo"], "payTo missing")
        expect(requirement["payTo"] != "", "payTo must not be empty")
        expect(requirement["asset"] == payment.USDC_BASE_ADDRESS, requirement["asset"])
        expect(requirement["maxTimeoutSeconds"] == 60, requirement["maxTimeoutSeconds"])
        # The EIP-712 domain of Base USDC is ("USD Coin", "2").
        expect(requirement["extra"] == {"name": "USD Coin", "version": "2"}, requirement["extra"])
        expect(payload.get("paymentHeaderFormat"), "mock header hint missing")

    @check("402 challenge resource object carries iconUrl and docsUrl")
    def _challenge_resource_links():
        status, headers, payload, _ = harness.json_request(
            "POST",
            "/v1/invoice/parse",
            body=INVOICE_TEXT.encode(),
            headers={"Content-Type": "text/plain"},
        )
        expect(status == 402, f"status {status}")
        resource = payload["resource"]
        expect("iconUrl" in resource, f"resource missing iconUrl: {resource}")
        expect("docsUrl" in resource, f"resource missing docsUrl: {resource}")
        expect(
            resource["iconUrl"] == "https://oleenwang.github.io/docsmith/assets/logo.svg",
            f"iconUrl mismatch: {resource['iconUrl']}",
        )
        expect(
            resource["docsUrl"] == "https://oleenwang.github.io/docsmith/",
            f"docsUrl mismatch: {resource['docsUrl']}",
        )

    @check("a mock-paid invoice request succeeds and echoes the payment")
    def _invoice_paid():
        header = {"Content-Type": "text/plain", "X-PAYMENT": "x402-mock:10000:selftest-n1"}
        status, _, payload, _ = harness.json_request(
            "POST", "/v1/invoice/parse", body=INVOICE_TEXT.encode(), headers=header
        )
        expect(status == 200, f"status {status}: {payload}")
        result = payload["result"]
        expect(result["amount"]["value"] == "1234.56", result["amount"])
        expect(result["amount"]["confidence"] >= 0.9, result["amount"])
        expect(result["currency"]["code"] == "USD", result["currency"])
        expect(result["date"]["iso"] == "2026-12-05", result["date"])
        expect(result["vendor"]["value"] == "Acme Widgets Ltd", result["vendor"])
        expect(result["invoiceNumber"]["value"] == "INV-2026-001", result["invoiceNumber"])
        expect(payload["usage"]["priceUsd"] == "0.01", payload["usage"])
        expect(payload["usage"]["priceAtomic"] == "10000", payload["usage"])
        expect(payload["payment"]["scheme"] == "mock", payload["payment"])
        expect(payload["payment"]["nonce"] == "selftest-n1", payload["payment"])

    @check("replaying a spent payment proof is rejected with 402")
    def _replay():
        header = {"Content-Type": "text/plain", "X-PAYMENT": "x402-mock:10000:selftest-n1"}
        status, _, payload, _ = harness.json_request(
            "POST", "/v1/invoice/parse", body=INVOICE_TEXT.encode(), headers=header
        )
        expect(status == 402, f"status {status}")
        expect(payload["code"] == "payment_nonce_replayed", payload.get("code"))
        expect("single-use" in payload.get("hint", ""), payload.get("hint"))

    @check("underpaying the endpoint returns 402 payment_amount_too_low")
    def _underpay():
        header = {"Content-Type": "text/plain", "X-PAYMENT": "x402-mock:5000:selftest-n2"}
        status, _, payload, _ = harness.json_request(
            "POST", "/v1/invoice/parse", body=INVOICE_TEXT.encode(), headers=header
        )
        expect(status == 402, f"status {status}")
        expect(payload["code"] == "payment_amount_too_low", payload.get("code"))
        expect(payload["accepts"][0]["amount"] == "10000", payload["accepts"])

    @check("a malformed payment header is rejected without a nonce leak")
    def _bad_header():
        for bad in ("not-a-proof", "x402-mock:abc:n1", "x402-mock:10000:bad nonce!"):
            status, _, payload, _ = harness.json_request(
                "POST",
                "/v1/invoice/parse",
                body=INVOICE_TEXT.encode(),
                headers={"Content-Type": "text/plain", "X-PAYMENT": bad},
            )
            expect(status == 402, f"{bad!r} -> status {status}")
            expect(payload["code"] == "payment_header_invalid", payload.get("code"))

    @check("body errors never consume the payment proof (retry works)")
    def _nonce_not_burned_on_bad_body():
        header = {"Content-Type": "text/plain", "X-PAYMENT": "x402-mock:10000:selftest-n3"}
        status, _, payload, _ = harness.json_request(
            "POST", "/v1/invoice/parse", body=b"", headers=header
        )
        expect(status == 400, f"status {status}")
        expect(payload["code"] == "empty_input", payload.get("code"))
        status, _, payload, _ = harness.json_request(
            "POST", "/v1/invoice/parse", body=INVOICE_TEXT.encode(), headers=header
        )
        expect(status == 200, f"retry status {status}: {payload}")
        expect(payload["result"]["amount"]["value"] == "1234.56", payload["result"])

    @check("mock verifier refuses unsigned x402-style payloads")
    def _reject_real_payload_in_mock_mode():
        payload = {
            "x402Version": 1,
            "scheme": "exact",
            "network": "base",
            "payload": {"authorization": {"value": "10000", "nonce": "0xdeadbeef"}},
        }
        encoded = base64.b64encode(json.dumps(payload).encode()).decode()
        status, _, body, _ = harness.json_request(
            "POST",
            "/v1/invoice/parse",
            body=INVOICE_TEXT.encode(),
            headers={"Content-Type": "text/plain", "X-PAYMENT": encoded},
        )
        expect(status == 402, f"status {status}")
        expect(body["code"] == "payment_scheme_unsupported", body.get("code"))

    # -- document extraction ------------------------------------------------ #

    @check("POST /v1/text/extract returns text + metadata for raw TXT")
    def _extract_txt():
        text = "Hello from the x402 gateway.\nSecond line of the document."
        header = {"Content-Type": "text/plain", "X-PAYMENT": "x402-mock:20000:selftest-n4"}
        status, _, payload, _ = harness.json_request(
            "POST", "/v1/text/extract?filename=note.txt", body=text.encode(), headers=header
        )
        expect(status == 200, f"status {status}: {payload}")
        result = payload["result"]
        expect(result["text"] == text, result["text"])
        expect(result["format"] == "text", result["format"])
        expect(result["words"] == 10, result["words"])
        expect(result["document"]["bytes"] == len(text), result["document"])
        expect(result["document"]["name"] == "note.txt", result["document"])
        expect(payload["usage"]["priceUsd"] == "0.02", payload["usage"])

    @check("POST /v1/text/extract parses a DOCX upload (multipart)")
    def _extract_docx():
        paragraphs = [
            "Invoice from Acme Widgets Ltd",
            "Invoice No: INV-2026-001",
            "Grand Total: $1,234.56",
        ]
        body, content_type = make_multipart(
            "invoice.docx",
            make_docx(paragraphs),
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )
        header = {"Content-Type": content_type, "X-PAYMENT": "x402-mock:20000:selftest-n5"}
        status, _, payload, _ = harness.json_request(
            "POST", "/v1/text/extract", body=body, headers=header
        )
        expect(status == 200, f"status {status}: {payload}")
        result = payload["result"]
        expect(result["format"] == "docx", result["format"])
        for paragraph in paragraphs:
            expect(paragraph in result["text"], f"missing paragraph {paragraph!r}")
        expect(result["document"]["paragraphs"] == 3, result["document"])
        expect(result["document"]["headings"] == ["Invoice from Acme Widgets Ltd"], result["document"])
        expect(result["document"]["name"] == "invoice.docx", result["document"])

    @check("POST /v1/text/extract extracts text from a PDF without pypdf")
    def _extract_pdf():
        lines = ["INVOICE INV-2026-001", "Vendor: Acme Widgets Ltd", "Total: $1,234.56"]
        pdf = make_minimal_pdf(lines)
        body, content_type = make_multipart("invoice.pdf", pdf, "application/pdf")
        header = {"Content-Type": content_type, "X-PAYMENT": "x402-mock:20000:selftest-n6"}
        status, _, payload, _ = harness.json_request(
            "POST", "/v1/text/extract", body=body, headers=header
        )
        expect(status == 200, f"status {status}: {payload}")
        result = payload["result"]
        expect(result["format"] == "pdf", result["format"])
        for line in lines:
            expect(line in result["text"], f"missing PDF line {line!r} in {result['text']!r}")
        document = result["document"]
        expect(document["extractor"] == "pure_python_minimal", document)
        expect(document["pages"] >= 1, document)
        expect(document["pdfVersion"].startswith("%PDF-1.4"), document)

    @check("encrypted PDF returns 501 with a pypdf install hint")
    def _extract_pdf_encrypted():
        body, content_type = make_multipart(
            "secret.pdf", make_encrypted_pdf(), "application/pdf"
        )
        header = {"Content-Type": content_type, "X-PAYMENT": "x402-mock:20000:selftest-n7"}
        status, _, payload, _ = harness.json_request(
            "POST", "/v1/text/extract", body=body, headers=header
        )
        expect(status == 501, f"status {status}: {payload}")
        expect(payload["code"] == "pdf_encrypted", payload.get("code"))
        expect("pypdf" in payload.get("hint", ""), payload.get("hint"))

    @check("unsupported document type returns 415 with guidance")
    def _extract_unsupported():
        header = {"X-PAYMENT": "x402-mock:20000:selftest-n8"}
        status, _, payload, _ = harness.json_request(
            "POST",
            "/v1/text/extract?filename=book.xlsx",
            body=b"PK\x03\x04 not really a spreadsheet",
            headers=header,
        )
        expect(status == 415, f"status {status}: {payload}")
        expect(payload["code"] == "unsupported_media_type", payload.get("code"))
        expect("csv" in payload.get("hint", "").lower(), payload.get("hint"))

    @check("POST /v1/text/extract accepts JSON base64 uploads")
    def _extract_json_upload():
        content = "JSON upload path works."
        payload_in = {
            "filename": "note.txt",
            "contentBase64": base64.b64encode(content.encode()).decode(),
        }
        header = {"Content-Type": "application/json", "X-PAYMENT": "x402-mock:20000:selftest-n9"}
        status, _, payload, _ = harness.json_request(
            "POST", "/v1/text/extract", body=json.dumps(payload_in).encode(), headers=header
        )
        expect(status == 200, f"status {status}: {payload}")
        expect(payload["result"]["text"] == content, payload["result"]["text"])

    # -- tables ------------------------------------------------------------- #

    @check("POST /v1/table/normalize cleans a small CSV at the minimum price")
    def _table_small():
        csv_text = (
            "Name , Country ,Revenue\n"
            " Alice , US ,\"1,200\"\n"
            "Bob,CA,N/A\n"
            "Alice,US,\"1,200\"\n"
            ",,\n"
        )
        header = {"Content-Type": "text/csv", "X-PAYMENT": "x402-mock:20000:selftest-t1"}
        status, _, payload, _ = harness.json_request(
            "POST", "/v1/table/normalize", body=csv_text.encode(), headers=header
        )
        expect(status == 200, f"status {status}: {payload}")
        result = payload["result"]
        expect(result["rows"] == 2, result["rows"])
        expect(result["columns"] == 3, result["columns"])
        expect(result["header"] == ["name", "country", "revenue"], result["header"])
        expect(result["duplicatesRemoved"] == 1, result)
        expect(result["blankRowsSkipped"] == 1, result)
        expect(result["csv"].startswith("name,country,revenue\n"), result["csv"])
        expect("N/A" not in result["csv"], result["csv"])
        expect("Alice,US,1200" in result["csv"], result["csv"])
        stats = {column["name"]: column for column in payload["columns"]}
        expect(stats["name"]["type"] == "text", stats["name"])
        expect(stats["country"]["missing"] == 0, stats["country"])
        expect(stats["revenue"]["missing"] == 1, stats["revenue"])
        expect(stats["revenue"]["type"] == "integer", stats["revenue"])
        expect(stats["revenue"]["min"] == 1200, stats["revenue"])
        expect(stats["revenue"]["numbersCanonicalized"] is True, stats["revenue"])
        expect(payload["usage"]["units"] == 2, payload["usage"])
        expect(payload["usage"]["priceUsd"] == "0.02", payload["usage"])

    @check("the first 402 for a table already carries the final tier price")
    def _table_tier_price():
        rows = "\n".join(f"id-{index},{index}" for index in range(30))
        csv_text = "id,value\n" + rows
        # No payment header: the very first challenge must quote the real
        # price (30 rows -> tier 1 -> $0.02).  A client that caps what it
        # pays must not be turned away by a second, higher quote.
        status, _, payload, _ = harness.json_request(
            "POST", "/v1/table/normalize", body=csv_text.encode(),
            headers={"Content-Type": "text/csv"},
        )
        expect(status == 402, f"status {status}: {payload}")
        expect(payload["code"] == "payment_required", payload.get("code"))
        expect(payload["accepts"][0]["amount"] == "20000", payload["accepts"])

        header = {"Content-Type": "text/csv", "X-PAYMENT": "x402-mock:20000:selftest-t3"}
        status, _, payload, _ = harness.json_request(
            "POST", "/v1/table/normalize", body=csv_text.encode(), headers=header
        )
        expect(status == 200, f"status {status}: {payload}")
        expect(payload["result"]["rows"] == 30, payload["result"]["rows"])
        expect(payload["usage"]["units"] == 30, payload["usage"])
        expect(payload["usage"]["rows"] == 30, payload["usage"])
        expect(payload["usage"]["priceUsd"] == "0.02", payload["usage"])
        expect(payload["usage"]["priceAtomic"] == "20000", payload["usage"])
        # There is no per-row surcharge any more.
        expect("perRowAtomic" not in payload["usage"], payload["usage"])

    @check("a table above 1,000 rows is quoted at the second tier price")
    def _table_tier_two():
        rows = "\n".join(f"id-{index},{index}" for index in range(1_200))
        csv_text = "id,value\n" + rows
        status, _, payload, _ = harness.json_request(
            "POST", "/v1/table/normalize", body=csv_text.encode(),
            headers={"Content-Type": "text/csv"},
        )
        expect(status == 402, f"status {status}: {payload}")
        expect(payload["accepts"][0]["amount"] == "50000", payload["accepts"])

        # Paying the first tier is not enough for a 1,200-row table.
        header = {"Content-Type": "text/csv", "X-PAYMENT": "x402-mock:20000:selftest-t6"}
        status, _, payload, _ = harness.json_request(
            "POST", "/v1/table/normalize", body=csv_text.encode(), headers=header
        )
        expect(status == 402, f"status {status}: {payload}")
        expect(payload["code"] == "payment_amount_too_low", payload.get("code"))

        header = {"Content-Type": "text/csv", "X-PAYMENT": "x402-mock:50000:selftest-t7"}
        status, _, payload, _ = harness.json_request(
            "POST", "/v1/table/normalize", body=csv_text.encode(), headers=header
        )
        expect(status == 200, f"status {status}: {payload}")
        expect(payload["result"]["rows"] == 1_200, payload["result"]["rows"])
        expect(payload["usage"]["priceUsd"] == "0.05", payload["usage"])

    @check("unpaid table quotes are rate limited per address")
    def _table_quote_limit():
        runtime.quote_limiter = gateway.RateLimiter(1, 3600)
        csv_text = "id,value\n1,2\n"
        status, _, _, _ = harness.json_request(
            "POST", "/v1/table/normalize", body=csv_text.encode(),
            headers={"Content-Type": "text/csv"},
        )
        expect(status == 402, f"first quote status {status}")
        status, _, payload, _ = harness.json_request(
            "POST", "/v1/table/normalize", body=csv_text.encode(),
            headers={"Content-Type": "text/csv"},
        )
        expect(status == 429, f"second quote status {status}")
        expect(payload["code"] == "too_many_quotes", payload.get("code"))
        runtime.quote_limiter = gateway.RateLimiter(10_000, 60)

    @check("table row limit returns 413 before any payment is taken")
    def _table_too_many_rows():
        rows = "\n".join(f"id-{index},{index}" for index in range(MAX_ROWS + 5))
        csv_text = "id,value\n" + rows
        header = {"Content-Type": "text/csv", "X-PAYMENT": "x402-mock:20000:selftest-t4"}
        status, _, payload, _ = harness.json_request(
            "POST", "/v1/table/normalize", body=csv_text.encode(), headers=header
        )
        expect(status == 413, f"status {status}: {payload}")
        expect(payload["code"] == "too_many_rows", payload.get("code"))
        # The rejected proof was never consumed: the same nonce still works.
        status, _, payload, _ = harness.json_request(
            "POST",
            "/v1/table/normalize",
            body=b"id,value\n1,2\n",
            headers={"Content-Type": "text/csv", "X-PAYMENT": "x402-mock:20000:selftest-t4"},
        )
        expect(status == 200, f"retry status {status}: {payload}")

    @check("headerless numeric tables get generated column names")
    def _table_generated_header():
        csv_text = "1,2,3\n4,5,6\n7,8,9\n"
        header = {"Content-Type": "text/csv", "X-PAYMENT": "x402-mock:20000:selftest-t5"}
        status, _, payload, _ = harness.json_request(
            "POST", "/v1/table/normalize", body=csv_text.encode(), headers=header
        )
        expect(status == 200, f"status {status}: {payload}")
        result = payload["result"]
        expect(result["headerGenerated"] is True, result)
        expect(result["header"] == ["col_1", "col_2", "col_3"], result["header"])
        expect(result["rows"] == 3, result["rows"])

    @check("TSV input via multipart is detected and normalized to CSV")
    def _table_tsv_multipart():
        tsv = "city\tpopulation\nBerlin\t3600000\nParis\t2100000\n"
        body, content_type = make_multipart("cities.tsv", tsv.encode(), "text/tab-separated-values")
        header = {"Content-Type": content_type, "X-PAYMENT": "x402-mock:20000:selftest-t6"}
        status, _, payload, _ = harness.json_request(
            "POST", "/v1/table/normalize", body=body, headers=header
        )
        expect(status == 200, f"status {status}: {payload}")
        expect(payload["result"]["delimiterIn"] == "TAB", payload["result"])
        expect(payload["result"]["csv"] == "city,population\nBerlin,3600000\nParis,2100000\n",
               payload["result"]["csv"])

    @check("verify.py converts USD to atomic units without float drift")
    def _atomic_math():
        for usd, expected in (
            ("0.01", 10_000),
            ("0.02", 20_000),
            ("0.002", 2_000),
            ("1.234567", 1_234_567),
        ):
            expect(
                payment.usd_to_atomic(usd) == expected,
                f"{usd} -> {payment.usd_to_atomic(usd)}",
            )
        expect(payment.atomic_to_usd_str(60_000) == "0.06", payment.atomic_to_usd_str(60_000))
        expect(payment.atomic_to_usd_str(2_000) == "0.002", payment.atomic_to_usd_str(2_000))

    @check("verify.py parses a real x402 base64 payload without loss")
    def _parse_x402_payload():
        raw = {
            "x402Version": 1,
            "scheme": "exact",
            "network": "base",
            "payload": {
                "authorization": {
                    "value": "20000",
                    "nonce": "0xabc123",
                    "from": "0x1111111111111111111111111111111111111111",
                }
            },
        }
        header = base64.b64encode(json.dumps(raw).encode()).decode()
        proof = payment.parse_payment_proof(header)
        expect(proof.kind == "x402", proof.kind)
        expect(proof.network == "base", proof.network)
        expect(proof.amount_atomic == 20_000, proof.amount_atomic)
        expect(proof.nonce == "0xabc123", proof.nonce)
        expect((proof.payer or "").startswith("0x1111"), proof.payer)

    # -- transport guards --------------------------------------------------- #

    @check("oversized body is rejected with 413 and the proof is not consumed")
    def _oversized_body():
        big = b"x" * (MAX_BODY + 1024)
        header = {"Content-Type": "text/plain", "X-PAYMENT": "x402-mock:20000:selftest-big"}
        status, _, payload, _ = harness.json_request(
            "POST", "/v1/text/extract", body=big, headers=header
        )
        expect(status == 413, f"status {status}: {payload}")
        expect(payload["code"] == "payload_too_large", payload.get("code"))
        expect(str(MAX_BODY) in payload["message"], payload["message"])

    @check("unknown route returns JSON 404")
    def _not_found():
        status, _, payload, _ = harness.json_request("GET", "/v1/nope")
        expect(status == 404, f"status {status}")
        expect(payload["code"] == "not_found", payload.get("code"))

    @check("wrong method returns 405 with an Allow header")
    def _method_not_allowed():
        status, headers, payload, _ = harness.json_request("GET", "/v1/text/extract")
        expect(status == 405, f"status {status}")
        expect(payload["code"] == "method_not_allowed", payload.get("code"))
        expect(headers.get("allow") == "POST", headers.get("allow"))
        status, _, payload, _ = harness.json_request("PUT", "/healthz")
        expect(status == 405, f"PUT status {status}")
        expect(payload["code"] == "method_not_allowed", payload.get("code"))

    @check("chunked request bodies are rejected with 411")
    def _requires_content_length():
        connection = http.client.HTTPConnection(HOST, harness.port, timeout=10)
        try:
            connection.putrequest("POST", "/v1/invoice/parse")
            connection.putheader("Transfer-Encoding", "chunked")
            connection.putheader("Content-Type", "text/plain")
            connection.putheader("X-PAYMENT", "x402-mock:10000:selftest-chunked")
            connection.endheaders()
            connection.send(b"5\r\nhello\r\n0\r\n\r\n")
            response = connection.getresponse()
            data = response.read()
            status = response.status
        finally:
            connection.close()
        expect(status == 411, f"status {status}")
        payload = json.loads(data.decode())
        expect(payload["code"] == "length_required", payload.get("code"))

    # -- state / persistence ------------------------------------------------ #

    @check("used nonces are persisted to the file-backed store")
    def _nonce_persistence():
        path = runtime.nonces.path
        expect(path is not None, "nonce store is not file-backed")
        expect(os.path.exists(path), f"nonce store not written: {path}")
        with open(path, "r", encoding="utf-8") as handle:
            stored = json.load(handle)
        expect(stored.get("version") == 1, stored.get("version"))
        expect("selftest-n1" in stored["nonces"], "spent nonce missing from disk")
        expect("selftest-t3" in stored["nonces"], "table nonce missing from disk")

    @check("health counters reflect real traffic")
    def _counters():
        status, _, payload, _ = harness.json_request("GET", "/healthz")
        expect(status == 200, status)
        counters = payload["counters"]
        expect(counters["paidRequests"] >= 8, counters)
        expect(counters["paymentRequiredResponses"] >= 3, counters)
        expect(counters["requests"] >= 25, counters)
        expect(payload["nonceStore"]["fileBacked"] is True, payload["nonceStore"])

    return checks


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="x402-gateway end-to-end selftest")
    parser.add_argument("--verbose", action="store_true", help="print extra detail on failures")
    parser.add_argument("--keep-state", action="store_true", help="keep the temp nonce store")
    args = parser.parse_args(argv)

    if os.path.isdir(STATE_DIR):
        shutil.rmtree(STATE_DIR, ignore_errors=True)
    os.makedirs(STATE_DIR, exist_ok=True)

    config = gateway.Config(
        host=HOST,
        port=0,
        state_dir=STATE_DIR,
        max_body_bytes=MAX_BODY,
        max_rows=MAX_ROWS,
        demo_limit=DEMO_LIMIT,
        demo_window_seconds=3600,
        global_limit=10_000,
        quote_limit=10_000,
        quote_window_seconds=3600,
        # The mock verifier is the only verifier available in the test
        # harness, so paid endpoints have to be allowed to serve it.
        allow_insecure_mock_public=True,
        quiet=True,
    )
    try:
        server = gateway.build_server(config)
    except (OSError, ValueError) as exc:
        print(f"selftest: cannot start server: {exc}")
        return 1

    port = server.server_address[1]
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
    )
    thread.start()
    runtime = server.runtime

    print("x402-gateway selftest")
    print(f"server: http://{HOST}:{port}  (ephemeral port, in-process, verifier=mock)")
    print(f"state:  {STATE_DIR}")
    print("-" * 66)

    harness = Harness(port, verbose=args.verbose)
    started = time.perf_counter()
    try:
        for name, function in build_checks(harness, runtime):
            harness.check(name, function)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        elapsed = time.perf_counter() - started
        code = harness.summary()
        if not args.keep_state:
            shutil.rmtree(STATE_DIR, ignore_errors=True)
            state_parent = os.path.dirname(STATE_DIR)
            if os.path.isdir(state_parent) and not os.listdir(state_parent):
                os.rmdir(state_parent)
    print(f"duration: {elapsed:.2f}s")
    return code


if __name__ == "__main__":
    sys.exit(main())
