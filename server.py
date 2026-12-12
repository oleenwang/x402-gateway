#!/usr/bin/env python3
"""x402-gateway: a paid document/data-processing API over HTTP 402.

A single-file, standard-library-only HTTP service that sells deterministic
document processing per call. Payment is per request: the client gets a ``402``
with an x402-v1-style payment challenge, pays in USDC on Base, and retries with
an ``X-PAYMENT`` proof header. There is no account, session or KYC layer.

Run:
    python server.py --port 8080
    python server.py --help

Dependencies: Python 3.9+ standard library only. Optional: ``pypdf`` improves
PDF text extraction (the service degrades gracefully without it).

Security posture (see README "Security notes"):
    * no shell execution and no ``subprocess`` import anywhere in this package;
    * no fetch of user-supplied URLs (the only outbound call is the operator's
      configured payment facilitator);
    * hard body-size cap, row cap, column cap and column-count limits;
    * per-IP rate limiting for the free demo and globally;
    * the mock payment verifier refuses to bind a public interface by default.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import html
import json
import os
import re
import socket
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from email import policy as email_policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

import processors
import verify as payment
import openapi as openapi_doc

VERSION = "1.0.0"
#: The one and only service name this gateway advertises.  The x402 v2
#: ``resource`` object (the 402 challenge), the discovery manifest and the
#: OpenAPI document must all use the *same* string: a directory crawler that
#: sees two different service names cannot tell which one is authoritative.
SERVICE_NAME = "docsmith x402 document API"

# Where a buyer can read about the service and see the logo. Both are
# surfaced in the x402 v2 ``resource`` object so that directories which
# list paid endpoints can turn a bare 402 into a clickable listing.
DOCS_URL = "https://oleenwang.github.io/docsmith/"
DOCS_ICON_URL = "https://oleenwang.github.io/docsmith/assets/logo.svg"
#: The HTTP ``Server:`` product token.  It identifies the software, not the
#: service, so it stays a bare token without spaces.
SERVER_TOKEN = "x402-gateway"
DEFAULT_PORT = 8080
DEFAULT_MAX_BODY_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_ROWS = 5000
DEFAULT_MAX_TEXT_CHARS = 500_000
DEFAULT_DEMO_LIMIT = 5
DEFAULT_DEMO_WINDOW = 3600
DEFAULT_GLOBAL_LIMIT = 240
DEFAULT_GLOBAL_WINDOW = 60
DEFAULT_QUOTE_LIMIT = 60
DEFAULT_QUOTE_WINDOW = 60
DEMO_TEXT_LIMIT = 2000
#: Sample used when GET /v1/demo is called without a "text" parameter, so a
#: blind probe of the free route gets a real parsed document instead of a 400.
DEMO_SAMPLE_TEXT = (
    "INVOICE #INV-2026-0042\n"
    "Acme Industrial Ltd\n"
    "Total: $1,234.56 USD\n"
    "Due 2026-12-05\n"
    "Tax: $123.46\n"
    "Subtotal: $1,111.10\n"
    "Items:\n"
    "Widget A x2 $500.00\n"
    "Service fee $611.10\n"
)
MAX_COLUMNS = 200
PAYMENT_TIMEOUT_SECONDS = 60

MOCK_HEADER_FORMAT = "X-PAYMENT: x402-mock:<amount_atomic>:<nonce>"

#: x402 v1 HTTP transport: the settlement result is delivered in this header.
SETTLEMENT_HEADER = "X-PAYMENT-RESPONSE"

#: x402 v2 HTTP transport: the settlement result is delivered in this header.
SETTLEMENT_HEADER_V2 = "PAYMENT-RESPONSE"

#: x402 v2 HTTP transport: the payment challenge is *also* delivered in this
#: header, base64-encoded, so that a client can read the requirement without
#: parsing the JSON body.
PAYMENT_REQUIRED_HEADER = "PAYMENT-REQUIRED"


#: x402 v1 §9 facilitator error codes.  The gateway's internal codes are
#: mapped onto these before they go into the ``errorReason`` member of the
#: ``X-PAYMENT-RESPONSE`` header, so that standard clients see a code they
#: already know how to branch on.  Only codes that exist in the §9 set are
#: emitted -- no invented codes.
SPEC_ERROR_REASONS = {
    payment.CODE_MISSING: "invalid_payload",
    payment.CODE_INVALID: "invalid_exact_evm_payload_signature",
    payment.CODE_UNSUPPORTED: "invalid_scheme",
    payment.CODE_AMOUNT: "insufficient_funds",
    payment.CODE_REPLAY: "invalid_transaction_state",
    payment.CODE_NETWORK: "invalid_network",
    payment.CODE_PAYEE: "invalid_exact_evm_payload_recipient_mismatch",
    payment.CODE_UPSTREAM: "unexpected_settle_error",
    payment.CODE_FACILITATOR_UNAVAILABLE: "unexpected_verify_error",
    "payment_required": "invalid_payload",
}


def spec_error_reason(code: str) -> str:
    """Map a gateway error code onto an x402 v1 §9 facilitator error code.

    Unknown codes fall back to ``invalid_payload`` so that the value that
    reaches a client is always a code from the §9 set.
    """
    return SPEC_ERROR_REASONS.get(code) or "invalid_payload"


def settlement_header(
    *,
    success: bool,
    network: str,
    transaction: str = "",
    payer: str = "",
    error_reason: str = "",
) -> str:
    """Build the ``X-PAYMENT-RESPONSE`` header value.

    x402 v1 ``SettlementResponse`` (spec §5.3)::

        {"success": true,  "transaction": "0x<64hex>", "network": "base",
         "payer": "0x<40hex>"}
        {"success": false, "transaction": "",         "network": "base",
         "payer": "0x<40hex>", "errorReason": "<code>"}

    The value is base64-encoded JSON.
    """
    doc: Dict[str, Any] = {
        "success": bool(success),
        "transaction": transaction or "",
        "network": network,
        "payer": payer or "",
    }
    if not success:
        doc["errorReason"] = error_reason or "invalid_payload"
    return base64.b64encode(
        json.dumps(doc, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).decode("ascii")


def payment_required_header(doc: Dict[str, Any]) -> str:
    """Build the x402 v2 ``PAYMENT-REQUIRED`` header value.

    The header carries the same JSON document the 402 body carries, base64
    encoded, so a client can read the requirement straight from the headers.
    """
    return base64.b64encode(
        json.dumps(doc, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).decode("ascii")


# --------------------------------------------------------------------------- #
# Pricing
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class PriceTier:
    """One size tier of a size-based price.

    ``max_rows`` is the inclusive upper bound of the tier and ``atomic`` is
    the price of the whole table in atomic USDC units.  A rule that carries
    tiers is priced **per table**, not per row: the tier that covers the row
    count wins and its price is final.  There is no per-row surcharge and no
    second quote.
    """

    max_rows: int
    atomic: int


@dataclass(frozen=True)
class PriceRule:
    endpoint: str
    unit: str
    human: str
    min_atomic: int
    description: str
    per_row_atomic: int = 0
    per_document_atomic: int = 0
    demo_note: str = ""
    row_tiers: Tuple[PriceTier, ...] = ()


def _usd(atomic: int) -> str:
    return payment.atomic_to_usd_str(atomic)


PRICE_RULES: Dict[str, PriceRule] = {
    "/v1/text/extract": PriceRule(
        endpoint="/v1/text/extract",
        unit="document",
        human="$0.02 per document",
        min_atomic=20_000,
        per_document_atomic=20_000,
        description=(
            "Extract plain text plus document metadata from PDF, DOCX, TXT, CSV, "
            "TSV, JSON or Markdown (max 2 MiB, max 500k characters returned)."
        ),
    ),
    "/v1/table/normalize": PriceRule(
        endpoint="/v1/table/normalize",
        unit="table",
        human="$0.02 per table (up to 1,000 rows), $0.05 per table (up to 5,000 rows)",
        min_atomic=20_000,
        row_tiers=(
            PriceTier(max_rows=1_000, atomic=20_000),
            PriceTier(max_rows=5_000, atomic=50_000),
        ),
        description=(
            "Clean and normalize a CSV/TSV table: trimmed cells, snake_case "
            "headers, placeholder values emptied, duplicate rows dropped, plus "
            "per-column type and distribution statistics. Max 5,000 rows. "
            "Priced per table, not per row: one call, one price."
        ),
    ),
    "/v1/invoice/parse": PriceRule(
        endpoint="/v1/invoice/parse",
        unit="request",
        human="$0.01 per document",
        min_atomic=10_000,
        per_document_atomic=10_000,
        description=(
            "Rule-based extraction of amount, currency, date, vendor and invoice "
            "number from invoice text, with confidence scores and alternates."
        ),
    ),
}

FREE_ROUTES = (
    "/",
    "/healthz",
    "/v1/pricing",
    "/v1/demo",
    "/.well-known/x402",
    "/.well-known/ard.json",
    "/.well-known/ai-catalog.json",
    "/robots.txt",
    "/llms.txt",
    "/openapi.json",
)


#: Request schema of every paid endpoint.  The PRIMARY input field is always
#: ``contentBase64`` (the raw file bytes, base64 encoded) because these are
#: document APIs and a file is the natural payload.  The convenience fields
#: (``csv`` / ``text``) stay accepted for quick manual calls.
REQUEST_SCHEMAS: Dict[str, Dict[str, Any]] = {
    "/v1/text/extract": {
        "method": "POST",
        "contentType": "application/json",
        "primaryField": "contentBase64",
        "fields": {
            "contentBase64": {
                "type": "string",
                "required": True,
                "description": "base64 of the raw document bytes (PDF, DOCX, TXT, CSV, TSV, JSON, MD). Primary input.",
            },
            "filename": {
                "type": "string",
                "required": False,
                "description": "original filename, used to pick the parser (e.g. 'invoice.pdf').",
            },
            "contentType": {
                "type": "string",
                "required": False,
                "description": "MIME type of the document, e.g. 'application/pdf'.",
            },
        },
        "alternativeInputs": [
            "multipart/form-data with a single file part",
            "raw request body with the file bytes and ?filename= in the query string",
        ],
        "example": {
            "contentBase64": "<base64 of the file bytes>",
            "filename": "invoice.pdf",
        },
    },
    "/v1/table/normalize": {
        "method": "POST",
        "contentType": "application/json",
        "primaryField": "contentBase64",
        "fields": {
            "contentBase64": {
                "type": "string",
                "required": True,
                "description": "base64 of the raw CSV/TSV bytes. Primary input.",
            },
            "csv": {
                "type": "string",
                "required": False,
                "description": "convenience: the CSV/TSV text directly instead of base64.",
            },
            "text": {
                "type": "string",
                "required": False,
                "description": "convenience: alias of 'csv'.",
            },
            "data": {
                "type": "string",
                "required": False,
                "description": "convenience: alias of 'csv'.",
            },
        },
        "alternativeInputs": [
            "multipart/form-data with a single file part",
            "raw request body with the CSV/TSV bytes",
            "text/csv request body",
        ],
        "query": {
            "delimiter": "comma (default) | tab | semicolon | pipe",
        },
        "example": {"contentBase64": "<base64 of the CSV bytes>"},
    },
    "/v1/invoice/parse": {
        "method": "POST",
        "contentType": "application/json",
        "primaryField": "contentBase64",
        "fields": {
            "contentBase64": {
                "type": "string",
                "required": True,
                "description": "base64 of the raw invoice bytes (PDF image/text). Primary input.",
            },
            "text": {
                "type": "string",
                "required": False,
                "description": "convenience: the invoice text directly instead of base64.",
            },
        },
        "alternativeInputs": [
            "multipart/form-data with a single text part",
            "raw request body with the invoice text (text/plain)",
        ],
        "example": {"contentBase64": "<base64 of the invoice bytes>"},
    },
}


def required_atomic_for(path: str, rows: Optional[int] = None) -> int:
    """Price in atomic USDC units (6 decimals) for one call.

    A rule may price by size (``row_tiers``).  The tier that covers the row
    count wins and its price is **final**: the first 402 already carries the
    amount the client has to pay.  A client that caps what it will pay
    (agentcash and friends) walks away when the first challenge quotes the
    minimum and the real price only shows up in a second 402.
    """
    rule = PRICE_RULES[path]
    if rule.row_tiers and rows is not None:
        count = max(0, int(rows))
        for tier in rule.row_tiers:
            if count <= tier.max_rows:
                return tier.atomic
        return rule.row_tiers[-1].atomic
    if rule.per_row_atomic and rows is not None:
        return max(rule.min_atomic, rule.per_row_atomic * int(rows))
    return rule.min_atomic


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #


def _env(name: str, fallback: str = "") -> str:
    value = os.environ.get(name, "")
    return value if value != "" else fallback


def _env_int(name: str, fallback: int) -> int:
    raw = os.environ.get(name, "")
    if raw == "":
        return fallback
    try:
        return int(raw)
    except ValueError:
        return fallback


@dataclass
class Config:
    """Runtime configuration. Every field is overridable from the CLI/env."""

    host: str = "127.0.0.1"
    port: int = DEFAULT_PORT
    public_base_url: Optional[str] = None
    pay_to: str = payment.PLACEHOLDER_PAY_TO
    network: str = payment.BASE_NETWORK
    asset: str = payment.USDC_BASE_ADDRESS
    verifier_mode: str = "mock"
    facilitator_url: Optional[str] = None
    facilitator_timeout: float = 10.0
    settle_after_verify: bool = False
    state_dir: str = "state"
    nonce_ttl_seconds: int = payment.DEFAULT_NONCE_TTL_SECONDS
    nonce_max_entries: int = 200_000
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES
    max_rows: int = DEFAULT_MAX_ROWS
    max_text_chars: int = DEFAULT_MAX_TEXT_CHARS
    demo_limit: int = DEFAULT_DEMO_LIMIT
    demo_window_seconds: int = DEFAULT_DEMO_WINDOW
    global_limit: int = DEFAULT_GLOBAL_LIMIT
    global_window_seconds: int = DEFAULT_GLOBAL_WINDOW
    quote_limit: int = DEFAULT_QUOTE_LIMIT
    quote_window_seconds: int = DEFAULT_QUOTE_WINDOW
    trust_proxy: bool = False
    allow_insecure_mock_public: bool = False
    require_pay_to: bool = False
    tls: bool = False
    config_path: Optional[str] = None
    quiet: bool = False

    # -- derived state ----------------------------------------------------- #

    def pay_to_configured(self) -> bool:
        """True when ``pay_to`` is a real EVM address (not the placeholder)."""
        return bool(
            self.pay_to
            and self.pay_to != payment.PLACEHOLDER_PAY_TO
            and re.fullmatch(r"0x[0-9a-fA-F]{40}", self.pay_to)
        )


# --------------------------------------------------------------------------- #
# Rate limiting
# --------------------------------------------------------------------------- #


class RateLimiter:
    """Fixed-window, per-key, in-memory limiter (thread-safe).

    Memory is bounded: when the number of tracked keys exceeds ``max_keys`` the
    oldest windows are dropped. For multi-process deployments put a limiter in
    front (nginx ``limit_req``) as well; see README.
    """

    def __init__(
        self,
        limit: int,
        window_seconds: float,
        *,
        max_keys: int = 50_000,
        clock=time.monotonic,
    ) -> None:
        self.limit = max(1, int(limit))
        self.window = max(1.0, float(window_seconds))
        self.max_keys = max(16, int(max_keys))
        self._clock = clock
        self._lock = threading.Lock()
        self._windows: Dict[str, List[float]] = {}

    def hit(self, key: str) -> Tuple[bool, Dict[str, Any]]:
        with self._lock:
            now = self._clock()
            if len(self._windows) > self.max_keys:
                self._sweep(now)
            entry = self._windows.get(key)
            if entry is None or now - entry[0] >= self.window:
                entry = [now, 0.0]
                self._windows[key] = entry
            entry[1] += 1
            allowed = entry[1] <= self.limit
            remaining = max(0, int(self.limit - entry[1]))
            reset_in = max(0.0, entry[0] + self.window - now)
            return allowed, {
                "limit": self.limit,
                "remaining": remaining,
                "windowSeconds": int(self.window),
                "resetInSeconds": round(reset_in, 1),
            }

    def peek(self, key: str) -> Tuple[bool, Dict[str, Any]]:
        """Report the current window state **without** counting this call.

        Used where the request must not be charged against the quota yet --
        for example a paid route that still has to answer with a 402
        challenge.  The matching ``hit()`` happens later, once the request
        is allowed to do real work.
        """
        with self._lock:
            now = self._clock()
            entry = self._windows.get(key)
            if entry is None or now - entry[0] >= self.window:
                return True, {
                    "limit": self.limit,
                    "remaining": self.limit,
                    "windowSeconds": int(self.window),
                    "resetInSeconds": round(self.window, 1),
                }
            count = int(entry[1])
            allowed = count <= self.limit
            remaining = max(0, int(self.limit - count))
            reset_in = max(0.0, entry[0] + self.window - now)
            return allowed, {
                "limit": self.limit,
                "remaining": remaining,
                "windowSeconds": int(self.window),
                "resetInSeconds": round(reset_in, 1),
            }

    def _sweep(self, now: float) -> None:
        stale = [key for key, entry in self._windows.items() if now - entry[0] >= self.window]
        for key in stale:
            del self._windows[key]
        if len(self._windows) > self.max_keys:
            ordered = sorted(self._windows.items(), key=lambda kv: kv[1][0])
            for key, _ in ordered[: len(self._windows) - self.max_keys + 16]:
                del self._windows[key]


# --------------------------------------------------------------------------- #
# Runtime state
# --------------------------------------------------------------------------- #


class Runtime:
    """Shared, thread-safe service state."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.started_at = time.time()
        self.version = VERSION
        nonce_path = Path(cfg.state_dir) / "nonces.json" if cfg.state_dir else None
        self.nonces = payment.NonceStore(
            nonce_path,
            ttl_seconds=cfg.nonce_ttl_seconds,
            max_entries=cfg.nonce_max_entries,
        )
        self.verifier = payment.build_verifier(
            cfg.verifier_mode,
            nonce_store=self.nonces,
            pay_to=cfg.pay_to,
            network=cfg.network,
            asset=cfg.asset,
            facilitator_url=cfg.facilitator_url,
            timeout_seconds=cfg.facilitator_timeout,
            settle_after_verify=cfg.settle_after_verify,
            description="x402 paid API call",
            allow_mock_fallback=cfg.allow_insecure_mock_public,
        )
        self.demo_limiter = RateLimiter(
            cfg.demo_limit, cfg.demo_window_seconds, max_keys=50_000
        )
        self.global_limiter = RateLimiter(
            cfg.global_limit, cfg.global_window_seconds, max_keys=50_000
        )
        # Unpaid price quotes cost a bounded parse, so they get their own
        # per-IP budget on top of the global one.
        self.quote_limiter = RateLimiter(
            cfg.quote_limit, cfg.quote_window_seconds, max_keys=50_000
        )
        self._lock = threading.Lock()
        self._requests = 0
        self._payment_required_responses = 0
        self._paid_requests = 0
        self._facilitator_status: Optional[Dict[str, Any]] = None
        self._facilitator_status_at = 0.0

    # -- facilitator reachability ------------------------------------------ #

    def facilitator_status(self, max_age: float = 30.0) -> Dict[str, Any]:
        """Cached reachability probe of the configured facilitator.

        Never raises: ``/healthz`` must stay up even when the facilitator is
        down.  The probe is a plain ``GET {facilitator}/supported``.  It is
        performed against the configured URL even in mock mode, so that an
        operator can see, before switching the verifier over, whether the
        facilitator that is going to be used is actually reachable.
        """
        cfg = self.cfg
        if not cfg.facilitator_url:
            return {"configured": False, "reachable": None}
        now = time.time()
        with self._lock:
            cached = self._facilitator_status
            cached_at = self._facilitator_status_at
        if cached is not None and now - cached_at < max_age:
            return cached
        probe = getattr(self.verifier, "probe", None)
        if probe is None:
            # The mock verifier has no probe(): talk to the facilitator
            # ourselves so /healthz can still report reachability.
            status = self._probe_facilitator_url(cfg.facilitator_url, cfg.network)
        else:
            try:
                status = dict(probe())
            except Exception as exc:  # noqa: BLE001 - health must not explode
                status = {"reachable": False, "error": f"{type(exc).__name__}: {exc}"}
        status["configured"] = True
        status["url"] = cfg.facilitator_url
        with self._lock:
            self._facilitator_status = status
            self._facilitator_status_at = now
        return status

    @staticmethod
    def _probe_facilitator_url(url: str, network: str) -> Dict[str, Any]:
        """``GET {url}/supported`` -> reachability + supported networks."""
        base = url.rstrip("/")
        try:
            with urllib.request.urlopen(f"{base}/supported", timeout=8.0) as resp:
                raw = resp.read()
                code = resp.status
        except urllib.error.HTTPError as exc:
            return {"reachable": False, "error": f"HTTP {exc.code}"}
        except Exception as exc:  # noqa: BLE001
            return {"reachable": False, "error": f"{type(exc).__name__}: {exc}"}
        if code != 200:
            return {"reachable": False, "error": f"HTTP {code}"}
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            return {"reachable": True, "error": f"unparsable /supported: {exc}"}
        kinds = doc.get("kinds") if isinstance(doc, dict) else None
        networks: list = []
        if isinstance(kinds, list):
            for kind in kinds:
                if isinstance(kind, dict):
                    net = kind.get("network")
                    if isinstance(net, str) and net not in networks:
                        networks.append(net)
        supports = bool(network) and network in networks
        return {
            "reachable": True,
            "supportsNetwork": supports,
            "networks": networks,
        }

    def effective_verifier_mode(self) -> str:
        """The verifier that actually decides right now."""
        mode = getattr(self.verifier, "effective_mode", None)
        if mode:
            return str(mode)
        return getattr(self.verifier, "mode", self.cfg.verifier_mode)

    def paid_endpoints_blocked_reason(self) -> Optional[str]:
        """Why paid endpoints must refuse to serve, or ``None`` to serve.

        Two independent fail-closed rules:

        1. ``--require-pay-to``: an unset / placeholder pay-to address means no
           money can be received, so paid endpoints must not answer at all.
        2. Mock mode without ``--allow-insecure-mock-public``: a mock proof is
           not a payment, so the endpoint must not pretend to be paid.
        """
        cfg = self.cfg
        if cfg.require_pay_to and not cfg.pay_to_configured():
            return (
                "paid endpoints are disabled: --require-pay-to is set but no real "
                f"pay-to address is configured (current value: {cfg.pay_to!r})"
            )
        if self.effective_verifier_mode() == "mock" and not cfg.allow_insecure_mock_public:
            return (
                "paid endpoints are disabled: the mock verifier is active without "
                "--allow-insecure-mock-public, so no payment can be verified"
            )
        return None

    def note_request(self) -> int:
        with self._lock:
            self._requests += 1
            return self._requests

    def note_402(self) -> None:
        with self._lock:
            self._payment_required_responses += 1

    def note_paid(self) -> None:
        with self._lock:
            self._paid_requests += 1

    @property
    def uptime_seconds(self) -> int:
        return int(time.time() - self.started_at)

    def counters(self) -> Dict[str, int]:
        with self._lock:
            return {
                "requests": self._requests,
                "paymentRequiredResponses": self._payment_required_responses,
                "paidRequests": self._paid_requests,
            }


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #


class HttpError(Exception):
    """An error that maps directly onto an HTTP response."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        hint: Optional[str] = None,
        headers: Optional[Dict[str, str]] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.status = int(status)
        self.code = code
        self.message = message
        self.hint = hint
        self.headers = headers or {}
        self.extra = extra or {}


class PaymentRequired(Exception):
    """Raised when a paid endpoint needs (a different) payment proof."""

    def __init__(
        self,
        code: str,
        message: str,
        required_atomic: int,
        *,
        hint: Optional[str] = None,
        payer: str = "",
        error_reason: str = "",
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.required_atomic = int(required_atomic)
        self.hint = hint
        self.payer = payer
        #: An x402 v1 §9 error code that overrides the generic mapping of
        #: ``code`` (e.g. the facilitator's own verdict).
        self.error_reason = error_reason


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _json_bytes(payload: Any) -> bytes:
    return (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _parse_multipart(body: bytes, content_type: str) -> Dict[str, Any]:
    """Extract the first file/text part from a multipart/form-data body."""
    match = re.search(r'boundary="?([^";,]+)"?', content_type, re.IGNORECASE)
    if not match:
        raise HttpError(
            400,
            "invalid_multipart",
            "multipart/form-data request has no boundary parameter",
        )
    boundary = match.group(1)
    blob = (
        b"Content-Type: "
        + content_type.encode("latin-1", "replace")
        + b"\r\nMIME-Version: 1.0\r\n\r\n"
        + body
    )
    try:
        message = BytesParser(policy=email_policy.default).parsebytes(blob)
    except Exception as exc:  # noqa: BLE001 - parser raises many types
        raise HttpError(
            400, "invalid_multipart", f"cannot parse multipart body: {exc}"
        ) from None
    if not message.is_multipart():
        raise HttpError(400, "invalid_multipart", "body is not a multipart message")

    fallback: Optional[Dict[str, Any]] = None
    for part in message.walk():
        if part.get_content_maintype() == "multipart":
            continue
        data = part.get_payload(decode=True)
        if data is None:
            payload = part.get_payload()
            data = payload.encode("utf-8", "replace") if isinstance(payload, str) else b""
        filename = part.get_filename()
        name = part.get_param("name", header="content-disposition") or ""
        part_type = part.get_content_type()
        record = {
            "filename": processors.safe_filename(filename),
            "data": data,
            "content_type": part_type,
            "field": str(name),
        }
        if filename:
            return record
        if fallback is None and str(name).lower() in {
            "file",
            "document",
            "upload",
            "data",
            "csv",
            "text",
        }:
            fallback = record
        elif fallback is None:
            fallback = record
    if fallback is None:
        raise HttpError(400, "invalid_multipart", "multipart body contains no parts")
    return fallback


def build_bazaar_extension(
    path: str, resource: str, rule: PriceRule
) -> Dict[str, Any]:
    """Build the ``bazaar`` protocol extension for the 402 challenge.

    Why this matters: a facilitator only *catalogs* a resource when the
    **PaymentPayload** carries the echoed declaration
    (specs/extensions/bazaar.md).  A server-side declaration alone catalogs
    nothing -- so if we do not advertise it in ``PaymentRequired.extensions``,
    no compliant client will ever echo it, and the endpoint stays invisible
    in the Bazaar / discovery layers even though it works.

    The shape the facilitator validates::

        {"bazaar": {"info": {
            "input":  {"type": "http", "method": "POST", "bodyType": "json",
                       "body": {...}, "inputSchema": {...}},
            "output": {"type": "json", "example": {...}}}}}

    ``info.input.type`` and ``info.output.type`` are required -- a missing
    one is silently dropped by the facilitator ("invalid fields are
    soft-dropped individually"), so the listing would lose its schema.
    """
    meta = openapi_doc.SUMMARIES.get(path, {})
    schema = REQUEST_SCHEMAS.get(path, {})
    fields = schema.get("fields", {})
    properties = {
        name: {
            "type": fdef.get("type", "string"),
            "description": fdef.get("description", ""),
        }
        for name, fdef in fields.items()
    }
    input_schema = {
        "type": "object",
        "properties": properties,
        "required": [k for k, v in fields.items() if v.get("required")],
    }
    return {
        "bazaar": {
            "info": {
                "input": {
                    "type": "http",
                    "method": "POST",
                    "bodyType": "json",
                    "body": meta.get("example", {}),
                    "inputSchema": input_schema,
                },
                "output": {
                    "type": "json",
                    "example": meta.get("responseExample", {"ok": True}),
                },
            }
        }
    }


def build_resource_object(cfg: Config, resource: str, rule: PriceRule) -> Dict[str, Any]:
    """Build the x402 v2 ``ResourceInfo`` object.

    x402 v2 changed ``resource`` from a bare URL string into an object that
    carries the human-facing description and the media type::

        {"url": "https://...", "description": "...", "mimeType": "application/json"}
    """
    return {
        "url": resource,
        "description": rule.description,
        "mimeType": "application/json",
        "serviceName": SERVICE_NAME,
        "tags": ["documents", "ocr", "parsing"],
        "iconUrl": DOCS_ICON_URL,
        "docsUrl": DOCS_URL,
    }


def build_challenge(
    cfg: Config, resource: str, required_atomic: int, rule: PriceRule
) -> Dict[str, Any]:
    """Build one x402 **v2** payment requirement object.

    The v2 shape of a requirement::

        {"scheme": "exact", "network": "eip155:8453", "amount": "20000",
         "asset": "0x833589fCD6eDb6E08f4c7C32D4f71b54bda02913",
         "payTo": "0x...", "maxTimeoutSeconds": 60,
         "extra": {"name": "USD Coin", "version": "2"}}

    Compared to v1:

    * ``maxAmountRequired`` was renamed to ``amount``;
    * ``network`` must be a CAIP-2 chain id (``eip155:8453``), not ``base``;
    * ``resource``/``description``/``mimeType`` moved out of the requirement
      and into the sibling ``resource`` object;
    * ``extra`` carries only the EIP-712 domain -- no ``decimals`` and no
      ``priceHuman``.
    """
    return {
        "scheme": "exact",
        "network": payment.caip2_network(cfg.network),
        "amount": str(required_atomic),
        "asset": cfg.asset,
        "payTo": cfg.pay_to,
        "maxTimeoutSeconds": PAYMENT_TIMEOUT_SECONDS,
        "extra": dict(payment.eip712_asset_extra(cfg.network)),
    }


def build_challenge_v1(
    cfg: Config, resource: str, required_atomic: int, rule: PriceRule
) -> Dict[str, Any]:
    """Build one x402 **v1** payment requirement object.

    Kept so that the gateway can keep serving legacy v1 clients while the
    v2 shape is the primary one.
    """
    extra: Dict[str, Any] = {
        # extra.name / extra.version are the EIP-712 domain of the "exact"
        # scheme.  They are NOT optional: a client that cannot see them
        # falls back to the default domain and produces an invalid signature.
        "name": "USDC",
        "version": "2",
        "decimals": 6,
        "priceHuman": f"{_usd(required_atomic)} USD",
    }
    return {
        "scheme": "exact",
        "network": cfg.network,
        "maxAmountRequired": str(required_atomic),
        "resource": resource,
        "description": rule.description,
        "mimeType": "application/json",
        "payTo": cfg.pay_to,
        "maxTimeoutSeconds": PAYMENT_TIMEOUT_SECONDS,
        "asset": cfg.asset,
        "extra": extra,
    }


def _public_base_url(cfg: Config) -> Optional[str]:
    if not cfg.public_base_url:
        return None
    return cfg.public_base_url.rstrip("/")


# --------------------------------------------------------------------------- #
# Landing page
# --------------------------------------------------------------------------- #


def landing_page(cfg: Config) -> str:
    esc = html.escape
    rows = []
    for rule in PRICE_RULES.values():
        demo_ok = "free demo" if rule.endpoint == "/v1/invoice/parse" else "&mdash;"
        rows.append(
            f"<tr><td><code>POST {esc(rule.endpoint)}</code></td>"
            f"<td>{esc(rule.human)}</td><td>{demo_ok}</td></tr>"
        )
    pricing_rows = "\n".join(rows)
    pay_to = esc(cfg.pay_to)
    network = esc(cfg.network)
    mock_note = ""
    if cfg.verifier_mode == "mock":
        mock_note = (
            '<p class="warn"><strong>Status:</strong> running the mock payment '
            "verifier. Payment plumbing is live and testable end to end, but "
            "on-chain settlement is not enabled on this instance.</p>"
        )
    base = esc(_public_base_url(cfg) or "")
    example_origin = base or "http://127.0.0.1:%d" % cfg.port
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Document and data processing API &mdash; pay per call in USDC</title>
<style>
  :root {{ color-scheme: light dark; }}
  body {{ font-family: -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
         max-width: 46rem; margin: 2.5rem auto; padding: 0 1.25rem; line-height: 1.55; }}
  h1 {{ font-size: 1.6rem; margin-bottom: .25rem; }}
  h2 {{ font-size: 1.1rem; margin-top: 2rem; border-bottom: 1px solid #8884; padding-bottom: .25rem; }}
  .sub {{ font-size: 1.02rem; margin-top: .35rem; }}
  table {{ border-collapse: collapse; width: 100%; font-size: .95rem; }}
  th, td {{ text-align: left; padding: .4rem .5rem; border-bottom: 1px solid #8883; vertical-align: top; }}
  th {{ font-weight: 600; }}
  pre {{ background: #8881; padding: .75rem; overflow-x: auto; font-size: .85rem; border-radius: 6px; }}
  code {{ font-size: .9em; }}
  .warn {{ border-left: 3px solid #d08700; padding: .5rem .75rem; background: #d0870014; }}
  .note {{ font-size: .9rem; opacity: .85; }}
  footer {{ margin-top: 2.5rem; font-size: .85rem; opacity: .75; border-top: 1px solid #8883; padding-top: .75rem; }}
  ul {{ padding-left: 1.2rem; }}
</style>
</head>
<body>
<header>
  <h1>Document and data processing API</h1>
  <p class="sub">Send a document or some text, get clean text, normalized CSV or
  structured JSON back. No account, no signup, no KYC &mdash; pay per call in
  USDC on {network} and retry with an <code>X-PAYMENT</code> proof.</p>
</header>

<main>
<section>
<h2>What you can buy</h2>
<table>
<thead><tr><th>Endpoint</th><th>Price</th><th>Free demo</th></tr></thead>
<tbody>
{pricing_rows}
</tbody>
</table>
<p class="note">All prices are per call. Hard limits per request: 2&nbsp;MiB body,
5,000 table rows, 500,000 characters of extracted text. A malformed request is
rejected before any payment proof is consumed. The 402 you get back already
carries the final price &mdash; there is no second quote and no per-row
surcharge.</p>
</section>

<section>
<h2>How paying works</h2>
<p>Request the endpoint without a payment header. You get
<code>HTTP 402</code> with a JSON body whose <code>accepts[]</code> array holds
the price, <code>payTo</code> address, network, asset and a unique
<code>resource</code>. Pay, then repeat the exact same request with
<code>X-PAYMENT</code>. Every proof is single-use: reusing a nonce returns
<code>402 payment_nonce_replayed</code>.</p>
<pre># 1. see the price
curl -i -X POST {example_origin}/v1/invoice/parse \\
  -H 'Content-Type: text/plain' -d 'Total: $1,234.56'

# 2. that answer was 402; a valid proof turns it into 200
curl -s -X POST {example_origin}/v1/invoice/parse \\
  -H 'Content-Type: text/plain' \\
  -H 'X-PAYMENT: x402-mock:10000:demo-nonce-1' \\
  -d 'Total: $1,234.56'</pre>
<p class="note">The <code>x402-mock:</code> proof above only works while the mock
verifier is enabled. On a real deployment the header carries a signed x402 USDC
payment payload and verification runs through a facilitator.</p>
</section>

<section>
<h2>What this is</h2>
<ul>
  <li><strong>Deterministic</strong> rule-based parsing: the same input returns
  the same output, and low-confidence fields come back in a
  <code>candidates</code> array instead of being guessed.</li>
  <li><strong>Stateless</strong>: uploaded bytes are processed in memory and
  never written to disk. Only used payment nonces are stored.</li>
  <li><strong>Honest</strong>: no OCR, no handwriting, no scanned-image support,
  no arbitrary URL fetching, no spreadsheet formulas.</li>
</ul>
</section>

<section>
<h2>AI-assisted processing disclosure</h2>
<p>This service is built and operated with AI assistance (AI-assisted,
human-owned). The extraction itself is deterministic code, not a language
model: outputs are reproducible and testable with the free demo. AI is used for
the service's development and operations, and it does not invent values &mdash;
when a field cannot be determined confidently the API returns candidates and a
low confidence score rather than a fabricated answer.</p>
{mock_note}
</section>
</main>

<footer>
<p>Status: <a href="/healthz">/healthz</a> &middot; Pricing JSON:
<a href="/v1/pricing">/v1/pricing</a> &middot; Free demo:
<a href="/v1/demo?text=Total%3A%20%241%2C234.56%20USD%20due%202026-12-05%20from%20Acme%20Ltd">/v1/demo</a></p>
<p>Registered payee: <code>{pay_to}</code> on <code>{network}</code> &middot;
asset <code>USDC</code> &middot; verifier mode
<code>{esc(cfg.verifier_mode)}</code> &middot; service {SERVICE_NAME} v{VERSION}</p>
</footer>
</body>
</html>
"""


# --------------------------------------------------------------------------- #
# HTTP server
# --------------------------------------------------------------------------- #


class GatewayServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, address: Tuple[str, int], runtime: Runtime) -> None:
        self.runtime = runtime
        super().__init__(address, GatewayHandler)


class GatewayHandler(BaseHTTPRequestHandler):
    # The HTTP product token stays a bare token (no spaces); the *public*
    # service name is SERVICE_NAME and is what every discovery document
    # advertises.
    server_version = f"{SERVER_TOKEN}/{VERSION}"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = 30

    # -- plumbing ---------------------------------------------------------- #

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._started = time.perf_counter()
        self._body_consumed = True
        self._request_id: Optional[str] = None
        self._rate_info: Dict[str, Any] = {}
        super().__init__(*args, **kwargs)

    @property
    def request_id(self) -> str:
        if self._request_id is None:
            self._request_id = "req_" + uuid.uuid4().hex[:16]
        return self._request_id

    @property
    def runtime(self) -> Runtime:
        return self.server.runtime  # type: ignore[attr-defined]

    def _client_ip(self) -> str:
        cfg = self.runtime.cfg
        if cfg.trust_proxy:
            forwarded = self.headers.get("X-Forwarded-For")
            if forwarded:
                candidate = forwarded.split(",")[0].strip()
                if candidate:
                    return candidate[:64]
            real_ip = self.headers.get("X-Real-IP")
            if real_ip:
                return real_ip.strip()[:64]
        return self.client_address[0]

    def _resource_url(self, path: str) -> str:
        cfg = self.runtime.cfg
        base = _public_base_url(cfg)
        if base:
            return base + path
        host = self.headers.get("Host", "")
        if not re.fullmatch(r"[A-Za-z0-9.\-:\[\]]{1,255}", host):
            host = f"{self.server.server_address[0]}:{self.server.server_address[1]}"
        scheme = "http"
        if cfg.trust_proxy and (self.headers.get("X-Forwarded-Proto") or "").lower() == "https":
            scheme = "https"
        return f"{scheme}://{host}{path}"

    # -- logging ----------------------------------------------------------- #

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Suppress the default per-line chatter; _log_access emits one JSON line.
        return

    def log_request(self, code: Any = "-", size: Any = "-") -> None:
        # Replaced by _log_access, called once per response with the real size.
        return

    def _log_access(self, status: int, size: int) -> None:
        if self.runtime.cfg.quiet:
            return
        elapsed = (time.perf_counter() - self._started) * 1000.0
        entry = {
            "ts": iso_now(),
            "ip": self._client_ip(),
            "method": getattr(self, "command", "-"),
            "path": getattr(self, "path", "-"),
            "status": status,
            "bytes": size,
            "ms": round(elapsed, 1),
            "requestId": self.request_id,
        }
        print(json.dumps(entry, ensure_ascii=False), file=sys.stderr, flush=True)

    # -- responses --------------------------------------------------------- #

    def _send(
        self,
        status: int,
        body: bytes,
        content_type: str = "application/json; charset=utf-8",
        headers: Optional[Dict[str, str]] = None,
    ) -> None:
        if not self._body_consumed:
            # We answered before draining the request body; the connection can no
            # longer be reused safely.
            self.close_connection = True
            headers = dict(headers or {})
            headers.setdefault("Connection", "close")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Request-Id", self.request_id)
        self.send_header("Cache-Control", "no-store")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass
        self._log_access(status, len(body))

    def _send_json(
        self,
        status: int,
        payload: Any,
        headers: Optional[Dict[str, str]] = None,
    ) -> None:
        self._send(status, _json_bytes(payload), headers=headers)

    def _error(
        self,
        status: int,
        code: str,
        message: str,
        *,
        hint: Optional[str] = None,
        headers: Optional[Dict[str, str]] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        payload: Dict[str, Any] = {
            "ok": False,
            "requestId": self.request_id,
            # "error" is the human-readable message; the machine code lives in
            # "code" so that clients can branch on it.
            "error": message,
            "code": code,
            "message": message,
        }
        if hint:
            payload["hint"] = hint
        if extra:
            payload.update(extra)
        self._send_json(status, payload, headers=headers)

    def _send_landing(self) -> None:
        body = landing_page(self.runtime.cfg).encode("utf-8")
        self._send(
            200,
            body,
            content_type="text/html; charset=utf-8",
            headers={
                "Content-Security-Policy": (
                    "default-src 'none'; style-src 'unsafe-inline'; "
                    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
                ),
                "Referrer-Policy": "no-referrer",
                "Cache-Control": "public, max-age=60",
                # ARD convention: point agents at the discovery manifest.
                "Link": (
                    '</.well-known/ard.json>; rel="ard", '
                    '</.well-known/x402>; rel="x402"'
                ),
            },
        )

    def _send_payment_required(
        self,
        path: str,
        required_atomic: int,
        *,
        code: str,
        message: str,
        hint: Optional[str] = None,
        payer: str = "",
        error_reason: str = "",
    ) -> None:
        cfg = self.runtime.cfg
        rule = PRICE_RULES[path]
        resource = self._resource_url(path)
        accepts = [build_challenge(cfg, resource, required_atomic, rule)]
        resource_obj = build_resource_object(cfg, resource, rule)
        body: Dict[str, Any] = {
            "ok": False,
            "requestId": self.request_id,
            "x402Version": 2,
            # x402 v2: "error" is the human-readable message.
            "error": message,
            "code": code,
            "message": message,
            # v2: "resource" is an object, not a URL string.
            "resource": resource_obj,
            "accepts": accepts,
            # Advertise the bazaar extension so a compliant client echoes it
            # back in its PaymentPayload -- that echo is what makes the
            # facilitator catalogue us in the discovery layer.
            "extensions": build_bazaar_extension(path, resource, rule),
        }
        if hint:
            body["hint"] = hint
        if cfg.verifier_mode == "mock":
            body["paymentHeaderFormat"] = MOCK_HEADER_FORMAT
        self.runtime.note_402()
        headers: Dict[str, str] = {
            PAYMENT_REQUIRED_HEADER: payment_required_header(body),
        }
        # The settlement headers carry the *outcome* of a payment attempt.
        # A plain challenge (no PAYMENT-SIGNATURE was sent) has no outcome
        # yet, so we must not emit them: a fabricated payer address would
        # mislead the client and pollute directory rankings, which count
        # settled transactions and unique payers.
        if payer:
            settlement = settlement_header(
                success=False,
                network=payment.caip2_network(cfg.network),
                transaction="",
                payer=payer,
                error_reason=error_reason or spec_error_reason(code),
            )
            headers[SETTLEMENT_HEADER] = settlement
            headers[SETTLEMENT_HEADER_V2] = settlement
        self._send_json(402, body, headers=headers)

    # -- request body ------------------------------------------------------ #

    def _read_body(self) -> bytes:
        # The body is read at most once per request.  Some handlers need it
        # before they can price the call and still call _drain_body() on the
        # way out; without the cache the second read would block on a socket
        # that has nothing left to give.
        cached = getattr(self, "_body_data", None)
        if cached is not None:
            return cached
        cfg = self.runtime.cfg
        transfer_encoding = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in transfer_encoding:
            raise HttpError(
                411,
                "length_required",
                "chunked request bodies are not supported",
                hint="Send a Content-Length header.",
            )
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            raise HttpError(
                411, "length_required", "a Content-Length header is required"
            )
        try:
            length = int(raw_length)
        except ValueError:
            raise HttpError(400, "invalid_content_length", "Content-Length is not an integer") from None
        if length < 0:
            raise HttpError(400, "invalid_content_length", "Content-Length is negative")
        if length > cfg.max_body_bytes:
            raise HttpError(
                413,
                "payload_too_large",
                f"request body is {length} bytes but the limit is "
                f"{cfg.max_body_bytes} bytes (2 MiB default)",
                hint="Split the document or raise --max-body-bytes on the server.",
            )
        chunks: List[bytes] = []
        remaining = length
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 256 * 1024))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        self._body_consumed = True
        if len(data) != length:
            raise HttpError(
                400,
                "truncated_body",
                f"received {len(data)} of {length} declared bytes",
            )
        self._body_data = data
        return data

    def handle_expect_100(self) -> bool:  # noqa: N802 - stdlib API name
        raw_length = self.headers.get("Content-Length") or "0"
        try:
            length = int(raw_length)
        except ValueError:
            length = 0
        if length > self.runtime.cfg.max_body_bytes:
            self.close_connection = True
            self._send_json(
                413,
                {
                    "ok": False,
                    "requestId": self.request_id,
                    "error": "payload_too_large",
                    "message": (
                        f"declared body is {length} bytes but the limit is "
                        f"{self.runtime.cfg.max_body_bytes} bytes"
                    ),
                },
                headers={"Connection": "close"},
            )
            return False
        return super().handle_expect_100()

    # -- dispatch ---------------------------------------------------------- #

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch("HEAD")

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch("PUT")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def do_PATCH(self) -> None:  # noqa: N802
        self._dispatch("PATCH")

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._dispatch("OPTIONS")

    def _dispatch(self, method: str) -> None:
        self._started = time.perf_counter()
        self._body_consumed = not (
            self.headers.get("Content-Length") or self.headers.get("Transfer-Encoding")
        )
        self._rate_info: Dict[str, Any] = {}
        self._settlement: Dict[str, Any] = {}
        self.runtime.note_request()
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query, keep_blank_values=True)

        allowed = {
            "/": ("GET", "HEAD"),
            "/healthz": ("GET", "HEAD"),
            "/v1/pricing": ("GET", "HEAD"),
            "/v1/demo": ("GET", "HEAD"),
            "/.well-known/x402": ("GET", "HEAD"),
            "/.well-known/ard.json": ("GET", "HEAD"),
            "/.well-known/ai-catalog.json": ("GET", "HEAD"),
            "/robots.txt": ("GET", "HEAD"),
            "/llms.txt": ("GET", "HEAD"),
            "/openapi.json": ("GET", "HEAD"),
            "/v1/text/extract": ("POST", "GET", "HEAD"),
            "/v1/table/normalize": ("POST", "GET", "HEAD"),
            "/v1/invoice/parse": ("POST", "GET", "HEAD"),
        }
        try:
            if path not in allowed:
                raise HttpError(
                    404,
                    "not_found",
                    f"no route for {path}",
                    hint="Routes: /, /healthz, /v1/pricing, /v1/demo, "
                    "/.well-known/x402, /.well-known/ard.json, "
                    "/.well-known/ai-catalog.json, /robots.txt, /llms.txt, "
                    "/openapi.json, "
                    "/v1/text/extract, /v1/table/normalize, "
                    "/v1/invoice/parse",
                )
            if method not in allowed[path]:
                raise HttpError(
                    405,
                    "method_not_allowed",
                    f"{method} is not allowed on {path}",
                    headers={"Allow": ", ".join(allowed[path])},
                )

            self._apply_rate_limit(path, method)

            if path == "/":
                self._send_landing()
            elif path == "/healthz":
                self._handle_healthz()
            elif path == "/v1/pricing":
                self._handle_pricing()
            elif path == "/.well-known/x402":
                self._handle_x402_discovery()
            elif path == "/.well-known/ard.json":
                self._handle_ard()
            elif path == "/.well-known/ai-catalog.json":
                self._handle_ai_catalog()
            elif path == "/robots.txt":
                self._handle_robots()
            elif path == "/llms.txt":
                self._handle_llms()
            elif path == "/openapi.json":
                self._handle_openapi()
            elif path == "/v1/demo":
                self._handle_demo(query)
            elif path == "/v1/text/extract":
                if method in ("GET", "HEAD"):
                    self._challenge_only(path)
                else:
                    self._handle_text_extract()
            elif path == "/v1/table/normalize":
                if method in ("GET", "HEAD"):
                    self._challenge_only(path)
                else:
                    self._handle_table_normalize(query)
            elif path == "/v1/invoice/parse":
                if method in ("GET", "HEAD"):
                    self._challenge_only(path)
                else:
                    self._handle_invoice_parse()
        except PaymentRequired as exc:
            self._send_payment_required(
                path,
                exc.required_atomic,
                code=exc.code,
                message=exc.message,
                hint=exc.hint,
                payer=exc.payer,
                error_reason=exc.error_reason,
            )
        except HttpError as exc:
            self._error(
                exc.status,
                exc.code,
                exc.message,
                hint=exc.hint,
                headers=exc.headers,
                extra=exc.extra,
            )
        except processors.ProcessorError as exc:
            self._error(
                exc.status,
                exc.code,
                exc.message,
                hint=exc.hint,
                extra=exc.extra or None,
            )
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except (socket.timeout, TimeoutError):
            self.close_connection = True
            if not self.runtime.cfg.quiet:
                print(
                    f"[x402-gateway] client timeout on {method} {path}",
                    file=sys.stderr,
                )
        except Exception as exc:  # noqa: BLE001 - last-resort guard
            print(
                f"[x402-gateway] unhandled error on {method} {path}: "
                f"{type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
            traceback.print_exc()
            self._error(
                500,
                "internal_error",
                "the server hit an unexpected error; retry or report it with the requestId",
            )

    def _apply_rate_limit(self, path: str, method: str) -> None:
        runtime = self.runtime
        # A **paid** route must always be able to answer with a 402 challenge.
        # The challenge is a constant-size JSON document: it costs no CPU, no
        # upstream call and no storage, so rate-limiting it would only make
        # the endpoint undiscoverable (directory crawlers probe until they get
        # a 402). The real work happens *after* the payment is verified, and
        # that is where the global limiter still applies.
        if path in PRICE_RULES:
            # A **paid** route must always be able to answer with a 402
            # challenge. The challenge is a constant-size JSON document: it
            # costs no CPU, no upstream call and no storage, so rate-limiting
            # it would only make the endpoint undiscoverable (directory
            # crawlers probe until they get a 402, and a 429 looks like a
            # broken endpoint).
            #
            # The request only does real work when it carries a payment
            # proof, so that is where the quota is charged -- and that is
            # decided *before* the body is read.
            if not payment.get_payment_header(self.headers):
                _allowed, self._rate_info = runtime.global_limiter.peek(
                    self._client_ip()
                )
                return
            allowed, info = runtime.global_limiter.hit(self._client_ip())
            self._rate_info = info
            if not allowed:
                raise HttpError(
                    429,
                    "rate_limited",
                    "too many requests from this IP; slow down",
                    headers={
                        "Retry-After": str(max(1, int(info["resetInSeconds"]))),
                        "X-RateLimit-Limit": str(info["limit"]),
                        "X-RateLimit-Remaining": "0",
                    },
                    extra={"rateLimit": info},
                )
            return
        allowed, info = runtime.global_limiter.hit(self._client_ip())
        if not allowed:
            raise HttpError(
                429,
                "rate_limited",
                "too many requests from this IP; slow down",
                headers={
                    "Retry-After": str(max(1, int(info["resetInSeconds"]))),
                    "X-RateLimit-Limit": str(info["limit"]),
                    "X-RateLimit-Remaining": "0",
                },
                extra={"rateLimit": info},
            )
        if path == "/v1/demo":
            # A demo request without the "text" parameter does no work -- the
            # handler answers 400. It must not consume the caller's free
            # quota, otherwise a crawler probing the endpoint burns it.
            if not (query_text := self._query_param("text")):
                return
            allowed, info = runtime.demo_limiter.hit(f"demo:{self._client_ip()}")
            self._rate_info = info
            if not allowed:
                raise HttpError(
                    429,
                    "demo_rate_limited",
                    f"the free demo allows {info['limit']} requests per "
                    f"{info['windowSeconds']} seconds per IP",
                    hint="Paid endpoints have no free-tier limit: POST "
                    "/v1/invoice/parse costs $0.01 with a valid payment proof.",
                    headers={
                        "Retry-After": str(max(1, int(info["resetInSeconds"]))),
                        "X-RateLimit-Limit": str(info["limit"]),
                        "X-RateLimit-Remaining": "0",
                    },
                    extra={"rateLimit": info},
                )

    def _query_param(self, name: str) -> str:
        """Return a query-string parameter, or the empty string."""
        try:
            query = parse_qs(urlparse(self.path).query)
        except Exception:  # noqa - a malformed query must not 500
            return ""
        values = query.get(name) or []
        return values[0] if values else ""

    # -- payment plumbing -------------------------------------------------- #

    def _drain_body(self) -> None:
        """Consume a bounded request body so a 402 can be answered cleanly.

        Replying before reading the body forces a connection reset, which some
        clients surface as a write error instead of the 402. Reading the body
        first is bounded by ``max_body_bytes`` and keeps the response clean; an
        oversized body still gets a 413 (which is the honest answer).
        """
        if getattr(self, "_body_data", None) is not None:
            return
        if not (self.headers.get("Content-Length") or self.headers.get("Transfer-Encoding")):
            return
        self._read_body()  # raises 411/413 as appropriate; discards the data

    def _challenge_only(self, path: str) -> None:
        """Answer a price probe (GET/HEAD) on a paid route with the 402 challenge.

        A crawler that probes a paid endpoint with GET or HEAD used to get
        ``405 Method Not Allowed`` and therefore concluded "this resource is
        not paid / has no price".  Several x402 directories work exactly that
        way, so the paid routes answered a probe with a method they do not
        support and the listing was silently dropped.

        The probe carries no request body, so there is nothing to validate:
        the only honest answer is the price.  The amount quoted is the
        endpoint's minimum tier -- the same amount the first 402 of a real
        POST would carry, so a crawler that copies this challenge into a
        payment request produces a valid one.
        """
        rule = PRICE_RULES[path]
        required = required_atomic_for(path)
        self._reject_unpaid(
            path,
            required,
            hint=(
                f"Price: {_usd(required)} USD ({rule.human}). This endpoint accepts "
                f"POST with a JSON body; GET and HEAD only return the price."
            ),
        )
    def _reject_unpaid(self, path: str, required_atomic: int, hint: str) -> None:
        self._drain_body()
        blocked = self.runtime.paid_endpoints_blocked_reason()
        if blocked:
            raise HttpError(
                503,
                "payment_disabled",
                blocked,
                hint="A paid endpoint refuses to serve while the instance is not "
                "ready to take real payments.",
            )
        raise PaymentRequired(
            "payment_required",
            "Payment required to access this resource",
            required_atomic, hint=hint
        )

    def _require_payment(self, path: str, required_atomic: int) -> payment.PaymentProof:
        header = payment.get_payment_header(self.headers)
        rule = PRICE_RULES[path]
        if not header:
            raise PaymentRequired(
                "payment_required",
                "Payment required to access this resource",
                required_atomic,
                hint=f"Pay {_usd(required_atomic)} USD ({rule.human}) in USDC on "
                f"{self.runtime.cfg.network} to {self.runtime.cfg.pay_to} and "
                "retry with a single-use proof.",
            )
        result = self.runtime.verifier.verify(
            header, required_atomic, self._resource_url(path)
        )
        if not result.ok:
            if result.code in (
                payment.CODE_FACILITATOR_UNAVAILABLE,
                payment.CODE_UPSTREAM,
            ):
                # Fail closed.  The payment facilitator is our side of the
                # contract: if it cannot be reached we cannot tell whether the
                # proof is good.  Answering 402 would tell the client to pay
                # again for a payment that may already have been accepted, and
                # degrading to the mock verifier would hand the service away
                # for free.  Refuse service instead (HTTP 503).
                raise HttpError(
                    503,
                    result.code,
                    result.message,
                    hint="The payment facilitator is unavailable, so the gateway "
                    "cannot verify payments right now. It refuses to serve "
                    "paid endpoints instead of guessing. Retry shortly.",
                )
            hint = None
            if result.code == payment.CODE_REPLAY:
                hint = "Each proof is single-use. Build a new nonce or a new signed payment."
            elif result.code == payment.CODE_AMOUNT:
                hint = (
                    f"This request needs {_usd(required_atomic)} USD "
                    f"({rule.human})."
                )
            elif result.code == payment.CODE_UNSUPPORTED:
                hint = "Check the verifier mode this instance runs (/healthz) and use a matching proof."
            raise PaymentRequired(
                result.code, result.message, required_atomic, hint=hint,
                payer=str(result.detail.get("payer") or ""),
                error_reason=str(result.detail.get("errorReason") or ""),
            )
        self.runtime.note_paid()
        proof = result.proof
        assert proof is not None  # verifier always returns one on success
        # The per-IP quota was already charged in _apply_rate_limit, at the
        # moment we saw the payment proof -- before any real work started.
        self._settlement = dict(result.detail)
        self._settlement["nonce"] = proof.nonce
        return proof

    def _settlement_headers(self) -> Dict[str, str]:
        """The ``X-PAYMENT-RESPONSE`` header for a successful paid response.

        x402 v1 HTTP transport: the settlement result is delivered as a
        base64-encoded ``SettlementResponse`` in this header.  Clients
        (@x402/fetch, x402-python, ...) read it to confirm the payment
        actually settled.
        """
        cfg = self.runtime.cfg
        detail = getattr(self, "_settlement", None) or {}
        transaction = str(detail.get("transaction") or "")
        payer = str(detail.get("payer") or "")
        if not transaction:
            # The mock verifier never touches a chain, so there is no real
            # transaction; clients still expect a well-formed 32-byte hash, so
            # derive a deterministic one from the nonce.  A *facilitator*
            # verifier must never have a hash invented for it: either it
            # settled the payment (real hash) or the settlement failed and the
            # request was refused with 503.
            nonce = str(detail.get("nonce") or "")
            if not nonce:
                nonce = self.request_id
            if self.runtime.effective_verifier_mode() == "mock":
                transaction = payment.mock_transaction(nonce)
        if not payer:
            payer = payment.MOCK_PAYER
        settlement = settlement_header(
            success=True,
            network=payment.caip2_network(cfg.network),
            transaction=transaction,
            payer=payer,
        )
        return {
            SETTLEMENT_HEADER: settlement,
            SETTLEMENT_HEADER_V2: settlement,
        }

    # -- upload / input extraction ----------------------------------------- #

    def _extract_upload(self, body: bytes) -> Tuple[Optional[str], bytes, Optional[str]]:
        """Return ``(filename, data, content_type)`` from raw / multipart / JSON."""
        content_type = self.headers.get("Content-Type", "") or ""
        lowered = content_type.lower()
        if lowered.startswith("multipart/form-data"):
            part = _parse_multipart(body, content_type)
            return part["filename"], part["data"], part["content_type"]
        if lowered.startswith("application/json"):
            try:
                payload = json.loads(body.decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as exc:
                raise HttpError(
                    400, "invalid_json", f"request body is not valid JSON: {exc}"
                ) from None
            if not isinstance(payload, dict):
                raise HttpError(400, "invalid_json", "JSON body must be an object")
            encoded = payload.get("contentBase64") or payload.get("fileBase64")
            if not isinstance(encoded, str) or not encoded:
                raise HttpError(
                    400,
                    "missing_content",
                    "JSON uploads must carry the file bytes in 'contentBase64'",
                    hint="Or use multipart/form-data with a file part.",
                )
            try:
                data = base64.b64decode(encoded, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise HttpError(
                    400, "invalid_base64", f"contentBase64 is not valid base64: {exc}"
                ) from None
            filename = payload.get("filename")
            return (
                processors.safe_filename(filename if isinstance(filename, str) else None),
                data,
                payload.get("contentType") if isinstance(payload.get("contentType"), str) else None,
            )
        # Raw body: filename may ride along in the query string.
        query = parse_qs(urlparse(self.path).query)
        filename = (query.get("filename") or [None])[0]
        return (
            processors.safe_filename(filename),
            body,
            content_type.split(";", 1)[0].strip() or None,
        )

    def _input_text(self, body: bytes, json_field: str = "text") -> str:
        """Return text input from raw body, multipart part or JSON field.

        The primary JSON input is ``contentBase64`` (the raw document bytes,
        base64 encoded) -- the same field name every paid endpoint accepts.
        ``text`` stays available as the convenience form.
        """
        content_type = (self.headers.get("Content-Type", "") or "").lower()
        if content_type.startswith("multipart/form-data"):
            part = _parse_multipart(body, self.headers.get("Content-Type", ""))
            data = part["data"]
            if processors.looks_binary(data):
                raise HttpError(
                    415, "unsupported_media_type", "multipart part is not text"
                )
            return data.decode("utf-8", "replace")
        if content_type.startswith("application/json"):
            try:
                payload = json.loads(body.decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as exc:
                raise HttpError(
                    400, "invalid_json", f"request body is not valid JSON: {exc}"
                ) from None
            if not isinstance(payload, dict):
                raise HttpError(400, "invalid_json", "JSON body must be an object")
            encoded = payload.get("contentBase64") or payload.get("fileBase64")
            if isinstance(encoded, str) and encoded:
                raw = self._decode_base64(encoded)
                if processors.looks_binary(raw):
                    raise HttpError(
                        415,
                        "unsupported_media_type",
                        "contentBase64 looks like binary data; this endpoint "
                        "expects a text document (send text/plain or the "
                        "'text' JSON field instead)",
                    )
                return raw.decode("utf-8", "replace")
            value = payload.get(json_field)
            if not isinstance(value, str):
                raise HttpError(
                    400,
                    "missing_field",
                    f"JSON body needs the file bytes in 'contentBase64' (or a "
                    f"string field named {json_field!r})",
                )
            return value
        if processors.looks_binary(body):
            raise HttpError(
                415,
                "unsupported_media_type",
                "body looks binary; send text/plain, text/csv or JSON",
            )
        return body.decode("utf-8", "replace")

    @staticmethod
    def _decode_base64(encoded: str) -> bytes:
        try:
            return base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise HttpError(
                400, "invalid_base64", f"contentBase64 is not valid base64: {exc}"
            ) from None

    def _table_input(self, body: bytes) -> bytes | str:
        """Return CSV/TSV input from a raw, multipart or JSON request body.

        ``contentBase64`` (the raw CSV bytes, base64 encoded) is the primary
        JSON input; ``csv`` / ``text`` / ``data`` stay accepted as convenience
        forms.
        """
        content_type = (self.headers.get("Content-Type", "") or "").lower()
        if content_type.startswith("multipart/form-data"):
            part = _parse_multipart(body, self.headers.get("Content-Type", ""))
            return part["data"]
        if content_type.startswith("application/json"):
            try:
                payload = json.loads(body.decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as exc:
                raise HttpError(
                    400, "invalid_json", f"request body is not valid JSON: {exc}"
                ) from None
            if not isinstance(payload, dict):
                raise HttpError(400, "invalid_json", "JSON body must be an object")
            encoded = payload.get("contentBase64") or payload.get("fileBase64")
            if isinstance(encoded, str) and encoded:
                return self._decode_base64(encoded)
            for key in ("csv", "text", "data"):
                value = payload.get(key)
                if isinstance(value, str):
                    return value
            raise HttpError(
                400,
                "missing_field",
                "JSON body needs the file bytes in 'contentBase64' (or a "
                "string field named 'csv')",
            )
        return body

    # -- free endpoints ---------------------------------------------------- #

    def _handle_healthz(self) -> None:
        cfg = self.runtime.cfg
        effective = self.runtime.effective_verifier_mode()
        pay_to_ok = cfg.pay_to_configured()
        facilitator = self.runtime.facilitator_status()
        facilitator_reachable = facilitator.get("reachable")
        tls_on = bool(cfg.tls)
        # readyForRealPayments is TRUE only when money can actually move:
        #   1. the verifier is the facilitator (not mock),
        #   2. payTo is a real, non-placeholder address,
        #   3. TLS is on (a payment service must not run over plaintext HTTP).
        ready = bool(
            effective == "facilitator"
            and pay_to_ok
            and tls_on
        )
        payload = {
            "ok": True,
            "status": "healthy",
            "service": SERVICE_NAME,
            "version": VERSION,
            "uptimeSeconds": self.runtime.uptime_seconds,
            "verifier": effective,
            "verifierConfigured": cfg.verifier_mode,
            "network": cfg.network,
            "asset": cfg.asset,
            "payTo": cfg.pay_to,
            "payToConfigured": pay_to_ok,
            "tls": tls_on,
            "tlsMode": "on" if tls_on else "off",
            "publicBaseUrl": cfg.public_base_url,
            "facilitator": {
                "url": cfg.facilitator_url,
                "configured": bool(cfg.facilitator_url),
                "reachable": facilitator_reachable,
                "supportsNetwork": facilitator.get("supportsNetwork"),
                "error": facilitator.get("error"),
            },
            "readyForRealPayments": ready,
            "endpoints": [
                {"method": "GET", "path": "/"},
                {"method": "GET", "path": "/healthz"},
                {"method": "GET", "path": "/v1/pricing"},
                {"method": "GET", "path": "/v1/demo"},
                {"method": "POST", "path": "/v1/text/extract", "priceUsd": _usd(PRICE_RULES["/v1/text/extract"].min_atomic)},
                {"method": "POST", "path": "/v1/table/normalize", "priceUsd": _usd(PRICE_RULES["/v1/table/normalize"].min_atomic)},
                {"method": "POST", "path": "/v1/invoice/parse", "priceUsd": _usd(PRICE_RULES["/v1/invoice/parse"].min_atomic)},
            ],
            "limits": {
                "maxBodyBytes": cfg.max_body_bytes,
                "maxRows": cfg.max_rows,
                "maxTextChars": cfg.max_text_chars,
                "demoPerHour": cfg.demo_limit,
            },
            "counters": self.runtime.counters(),
            "nonceStore": {"fileBacked": self.runtime.nonces.path is not None},
            "timestamp": iso_now(),
        }
        if not ready:
            blockers = []
            if effective != "facilitator":
                blockers.append(
                    f"verifier is {effective!r}, not 'facilitator' -- payments are not verified"
                )
            if not pay_to_ok:
                blockers.append(
                    "payTo is not a real USDC address -- funds cannot be received"
                )
            if not tls_on:
                blockers.append("TLS is off -- the public endpoint is plaintext HTTP")
            payload["notReadyBecause"] = blockers
        self._send_json(200, payload)

    def _base_url(self) -> str:
        """The externally visible origin, without a trailing slash."""
        cfg = self.runtime.cfg
        if cfg.public_base_url:
            return cfg.public_base_url.rstrip("/")
        # Fall back to the forwarded host when a reverse proxy is in front.
        proto = self.headers.get("X-Forwarded-Proto") if cfg.trust_proxy else None
        host = self.headers.get("X-Forwarded-Host") if cfg.trust_proxy else None
        host = host or self.headers.get("Host")
        if not host:
            return f"http://{cfg.host}:{cfg.port}"
        if proto:
            scheme = proto.split(",")[0].strip()
        else:
            scheme = "https" if cfg.tls else "http"
        return f"{scheme}://{host}"

    def _handle_openapi(self) -> None:
        """``GET /openapi.json`` —— OpenAPI 3.1 描述，含 x402 付费扩展。

        x402 目录（x402scan / CDP Bazaar / AgentCash）靠探测本文件判断能否收录：
        每个付费路由必须带 402 响应 + ``x-payment-info`` 扩展。
        """
        cfg = self.runtime.cfg
        doc = openapi_doc.build_openapi(
            cfg,
            self.runtime,
            PRICE_RULES,
            REQUEST_SCHEMAS,
            base_url=self._base_url(),
            free_routes=FREE_ROUTES,
        )
        self._send_json(
            200,
            doc,
            headers={"Cache-Control": "public, max-age=300"},
        )

    def _handle_ard(self) -> None:
        """``GET /.well-known/ard.json`` -- ARD manifest.

        Agentic Resource Discovery (an IETF Internet-Draft) has no
        application form: registries crawl this file on the domain root and
        read it themselves.  Neuronto refused our submission with
        ``no_manifest`` precisely because the path did not exist.
        """
        cfg = self.runtime.cfg
        doc = openapi_doc.build_ard_manifest(
            cfg, PRICE_RULES, base_url=self._base_url()
        )
        self._send(
            200,
            _json_bytes(doc),
            content_type="application/ard+json",
            headers={
                "Cache-Control": "public, max-age=3600",
                "Link": '</.well-known/ard.json>; rel="ard"',
            },
        )

    def _handle_ai_catalog(self) -> None:
        """``GET /.well-known/ai-catalog.json`` -- alias of the ARD manifest.

        PayAI serves an identical document under both names, so registries
        that crawl either path find us.
        """
        cfg = self.runtime.cfg
        doc = openapi_doc.build_ard_manifest(
            cfg, PRICE_RULES, base_url=self._base_url()
        )
        self._send(
            200,
            _json_bytes(doc),
            content_type="application/json",
            headers={
                "Cache-Control": "public, max-age=3600",
                "Link": '</.well-known/ard.json>; rel="ard"',
            },
        )

    def _handle_robots(self) -> None:
        """``GET /robots.txt`` -- points agents at the ARD manifest."""
        self._send(
            200,
            openapi_doc.ROBOTS_TXT.encode("utf-8"),
            content_type="text/plain; charset=utf-8",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    def _handle_llms(self) -> None:
        """``GET /llms.txt`` -- plain-text manifest for agents."""
        cfg = self.runtime.cfg
        text = openapi_doc.build_llms_txt(cfg, PRICE_RULES, base_url=self._base_url())
        self._send(
            200,
            text.encode("utf-8"),
            content_type="text/plain; charset=utf-8",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    def _handle_x402_discovery(self) -> None:
        """``GET /.well-known/x402`` -- x402 v1 discovery (spec section 8).

        Bazaar / agentic.market / 402index.io crawl this endpoint to learn
        which resources this server sells and how to pay for them.  The
        ``resource`` URLs are derived from the configured public base URL so
        that the discovery document always advertises the HTTPS origin.

        The entry shape follows the Bazaar index format::

            {"accepts": [{asset, extra, payTo, amount, scheme, network,
                          maxTimeoutSeconds}],
             "resource": "https://...", "type": "http", "x402Version": 2}

        ``accepts[0]`` is built with :func:`build_challenge`, i.e. it carries
        exactly the same field set as the ``accepts[0]`` of the live 402
        challenge -- a crawler that copies the entry into a payment request
        therefore produces a valid one.
        """
        cfg = self.runtime.cfg
        base = self._base_url()
        resources: List[Dict[str, Any]] = []
        for rule in PRICE_RULES.values():
            url = f"{base}{rule.endpoint}"
            resources.append(
                {
                    "resource": url,
                    "type": "http",
                    "x402Version": 2,
                    "accepts": [build_challenge(cfg, url, rule.min_atomic, rule)],
                    "description": rule.description,
                    "mimeType": "application/json",
                    "serviceName": SERVICE_NAME,
                    "tags": ["documents", "ocr", "parsing"],
                    "iconUrl": DOCS_ICON_URL,
                    "docsUrl": DOCS_URL,
                    "priceHuman": rule.human,
                    "tiers": [
                        {
                            "maxRows": tier.max_rows,
                            "amount": str(tier.atomic),
                            "priceHuman": _usd(tier.atomic) + " USD",
                        }
                        for tier in rule.row_tiers
                    ] or None,
                }
            )
        payload = {
            "x402Version": 2,
            "resources": resources,
            # ``items`` is a *pointer* list, not a second copy of the payment
            # data: shipping the full entries twice doubled the size of this
            # manifest and left a crawler unable to tell which copy was
            # authoritative.  A crawler that only knows ``items`` still gets
            # every endpoint and its service name; a crawler that needs the
            # payment details reads ``resources``.
            "items": [
                {
                    "url": entry["resource"],
                    "serviceName": entry["serviceName"],
                    "type": entry["type"],
                    "x402Version": entry["x402Version"],
                }
                for entry in resources
            ],
            "service": SERVICE_NAME,
            "serviceName": SERVICE_NAME,
            "version": VERSION,
            "network": payment.caip2_network(cfg.network),
            "asset": cfg.asset,
            "payTo": cfg.pay_to,
            "verifier": self.runtime.effective_verifier_mode(),
            "facilitator": cfg.facilitator_url,
            "readyForRealPayments": bool(
                self.runtime.effective_verifier_mode() == "facilitator"
                and cfg.pay_to_configured()
                and cfg.tls
            ),
            "timestamp": iso_now(),
        }
        self._send_json(200, payload)

    def _handle_pricing(self) -> None:
        cfg = self.runtime.cfg
        base = self._base_url()
        endpoints = []
        for rule in PRICE_RULES.values():
            schema = dict(REQUEST_SCHEMAS.get(rule.endpoint, {}))
            endpoints.append(
                {
                    "endpoint": rule.endpoint,
                    "url": f"{base}{rule.endpoint}",
                    "method": schema.get("method", "POST"),
                    "contentType": schema.get("contentType", "application/json"),
                    "unit": rule.unit,
                    "human": rule.human,
                    "minAtomic": str(rule.min_atomic),
                    "minUsd": _usd(rule.min_atomic),
                    "perRowAtomic": str(rule.per_row_atomic) if rule.per_row_atomic else None,
                    "perRowUsd": _usd(rule.per_row_atomic) if rule.per_row_atomic else None,
                    "tiers": [
                        {
                            "maxRows": tier.max_rows,
                            "atomic": str(tier.atomic),
                            "usd": _usd(tier.atomic),
                        }
                        for tier in rule.row_tiers
                    ] or None,
                    "description": rule.description,
                    "howToPay": (
                        "POST once to get HTTP 402 -- the challenge already "
                        "carries the final price -- then retry with X-PAYMENT"
                    ),
                    "requestSchema": schema,
                }
            )
        payload = {
            "ok": True,
            "requestId": self.request_id,
            "service": SERVICE_NAME,
            "version": VERSION,
            "baseUrl": base,
            "currency": "USDC",
            "decimals": 6,
            "network": cfg.network,
            "asset": cfg.asset,
            "payTo": cfg.pay_to,
            "verifier": cfg.verifier_mode,
            "endpoints": endpoints,
            "freeEndpoints": list(FREE_ROUTES),
            "discovery": {"url": f"{base}/.well-known/x402"},
            "limits": {
                "maxBodyBytes": cfg.max_body_bytes,
                "maxRows": cfg.max_rows,
                "maxColumns": MAX_COLUMNS,
                "maxTextChars": cfg.max_text_chars,
                "demoRequestsPerHour": cfg.demo_limit,
            },
            "notes": [
                "Prices are per call. Table pricing is per table, tiered by row "
                "count ($0.02 up to 1,000 rows, $0.05 up to 5,000 rows) -- there "
                "is no per-row surcharge and the first 402 already carries the "
                "final price.",
                "A payment proof is consumed only when verification succeeds.",
                "Atomic units: 1 USDC = 1,000,000.",
                "Every paid endpoint accepts the file bytes in 'contentBase64'; "
                "'csv'/'text' are convenience aliases.",
            ],
        }
        self._send_json(200, payload)

    def _handle_demo(self, query: Dict[str, List[str]]) -> None:
        text = (query.get("text") or [""])[0]
        # A free demo that answers 400 when a client just opens the URL is
        # useless to the directories and agents that probe it blind, so an
        # empty request falls back to a built-in sample invoice.
        used_default = False
        if not text.strip():
            text = DEMO_SAMPLE_TEXT
            used_default = True
        if len(text) > DEMO_TEXT_LIMIT:
            raise HttpError(
                400,
                "demo_text_too_long",
                f"demo text is capped at {DEMO_TEXT_LIMIT} characters "
                f"(got {len(text)})",
                hint="Use POST /v1/invoice/parse for full-size documents ($0.01).",
            )
        result = processors.parse_invoice(text)
        info = self._rate_info or {"limit": self.runtime.cfg.demo_limit, "remaining": 0}
        payload = {
            "ok": True,
            "requestId": self.request_id,
            "demo": True,
            "endpoint": "/v1/demo",
            "note": (
                f"Free demo: {self.runtime.cfg.demo_limit} requests per "
                f"{self.runtime.cfg.demo_window_seconds} seconds per IP. The paid "
                "endpoint POST /v1/invoice/parse ($0.01) has no free-tier limit."
            ),
            "demoDefaultSample": used_default,
            "rateLimit": info,
            "result": result,
        }
        self._send_json(200, payload, headers={"X-RateLimit-Limit": str(info["limit"]),
                                               "X-RateLimit-Remaining": str(info["remaining"])})

    # -- paid endpoints ---------------------------------------------------- #

    def _handle_text_extract(self) -> None:
        cfg = self.runtime.cfg
        path = "/v1/text/extract"
        required = required_atomic_for(path)
        if not payment.get_payment_header(self.headers):
            self._reject_unpaid(
                path,
                required,
                hint=f"Price: {_usd(required)} USD per document. Post the file "
                "again with a valid proof after paying.",
            )
        body = self._read_body()
        filename, data, content_type = self._extract_upload(body)
        # Parse before consuming the proof: a failed extraction (415/501) must
        # not burn a paid nonce, so the client can retry the same proof on a
        # readable file. Work is bounded by MAX_BODY_BYTES and rate limits.
        result = processors.extract_text(
            data,
            name=filename,
            content_type=content_type,
            max_chars=cfg.max_text_chars,
        )
        proof = self._require_payment(path, required)
        self._send_json(
            200,
            {
                "ok": True,
                "requestId": self.request_id,
                "endpoint": path,
                "generatedAt": iso_now(),
                "result": result,
                "usage": {
                    "unit": PRICE_RULES[path].unit,
                    "units": 1,
                    "priceAtomic": str(required),
                    "priceUsd": _usd(required),
                    "currency": "USDC",
                },
                "payment": proof.as_public_dict(),
            },
            headers=self._settlement_headers(),
        )

    def _handle_table_normalize(self, query: Dict[str, List[str]]) -> None:
        cfg = self.runtime.cfg
        path = "/v1/table/normalize"
        # The price depends on the row count, so the body has to be seen
        # before the challenge can be built.  Read and parse *first*, then
        # quote once: the very first 402 already carries the final amount.
        # The old flow answered a minimum-price 402 and only revealed the
        # real price in a follow-up 402, which turned away every client
        # that pays up to a fixed cap (agentcash and friends).
        if not payment.get_payment_header(self.headers):
            # An unpaid request costs a bounded parse, so keep the number of
            # free quotes per IP in check.  Past the cap we answer 429
            # instead of burning CPU on tables nobody is paying for.
            allowed, info = self.runtime.quote_limiter.hit(self._client_ip())
            if not allowed:
                self._drain_body()
                raise HttpError(
                    429,
                    "too_many_quotes",
                    f"Too many unpaid quotes from this address "
                    f"({info['limit']} per {info['windowSeconds']}s). "
                    "Pay for a call to skip the queue.",
                    hint="Wait for the window to reset, or send a payment proof "
                    "with the request.",
                )
        # A body that cannot be read or parsed must NOT be answered with
        # 400/411 *before* the challenge: a crawler that probes the endpoint
        # with an empty or malformed body would then see "no price here" and
        # drop the endpoint.  The parse error is therefore *deferred*: the
        # client always gets the 402 challenge first, and the body is only
        # rejected once a valid payment has been presented.
        deferred: Optional[BaseException] = None
        table: Optional[Dict[str, Any]] = None
        chunked = "chunked" in (self.headers.get("Transfer-Encoding") or "").lower()
        try:
            body = self._read_body()

            delimiter = (query.get("delimiter") or [None])[0]
            if delimiter in {"comma", ","}:
                delimiter = ","
            elif delimiter in {"tab", "\\t"}:
                delimiter = "\t"
            elif delimiter in {"semicolon", ";"}:
                delimiter = ";"
            elif delimiter in {"pipe", "|"}:
                delimiter = "|"

            # Parse first (bounded, cheap) so the price can be quoted for the
            # actual table.
            table = processors.normalize_table(
                self._table_input(body),
                max_rows=cfg.max_rows,
                max_columns=MAX_COLUMNS,
                delimiter=delimiter,
            )
        except HttpError as exc:
            if exc.status == 413 or (exc.status == 411 and chunked) or exc.status >= 500:
                # A hard limit (413), a transport problem (chunked 411) and
                # a server-side failure are answered straight away; only
                # *body validation* errors are deferred.
                raise
            deferred = exc
        except processors.ProcessorError as exc:
            if exc.status == 413 or exc.status >= 500:
                # e.g. "too_many_rows": the table is too big, the call is
                # refused before any payment is taken.
                raise
            deferred = exc

        if deferred is not None:
            # The row count is unknown, so the entry tier is quoted; the
            # body itself is validated only after the payment is verified.
            required = required_atomic_for(path)
            if not payment.get_payment_header(self.headers):
                self._reject_unpaid(
                    path,
                    required,
                    hint=(
                        f"Price: {_usd(required)} USD "
                        f"({PRICE_RULES[path].human}). The request body is "
                        "validated after a valid payment is presented."
                    ),
                )
            # A payment was presented: verify it first, then report the
            # body problem.
            self._require_payment(path, required)
            raise deferred

        assert table is not None
        rows = int(table["rows"])
        required = required_atomic_for(path, rows)
        if not payment.get_payment_header(self.headers):
            self._reject_unpaid(
                path,
                required,
                hint=(
                    f"Price: {_usd(required)} USD for this table ({rows} rows). "
                    "Priced per table, not per row -- one call, one price, and "
                    "no second quote."
                ),
            )
        proof = self._require_payment(path, required)
        stats = table.pop("stats")
        self._send_json(
            200,
            {
                "ok": True,
                "requestId": self.request_id,
                "endpoint": path,
                "generatedAt": iso_now(),
                "result": table,
                "columns": stats,
                "usage": {
                    "unit": PRICE_RULES[path].unit,
                    "units": rows,
                    "priceAtomic": str(required),
                    "priceUsd": _usd(required),
                    "currency": "USDC",
                    "rows": rows,
                },
                "payment": proof.as_public_dict(),
            },
            headers=self._settlement_headers(),
        )

    def _handle_invoice_parse(self) -> None:
        path = "/v1/invoice/parse"
        required = required_atomic_for(path)
        if not payment.get_payment_header(self.headers):
            self._reject_unpaid(
                path,
                required,
                hint=f"Price: {_usd(required)} USD per document. The free demo "
                "GET /v1/demo does the same parsing on up to 2,000 characters.",
            )
        body = self._read_body()
        text = self._input_text(body)
        # Parse before consuming the proof so a 400 never burns a paid nonce.
        result = processors.parse_invoice(text)
        proof = self._require_payment(path, required)
        self._send_json(
            200,
            {
                "ok": True,
                "requestId": self.request_id,
                "endpoint": path,
                "generatedAt": iso_now(),
                "result": result,
                "usage": {
                    "unit": PRICE_RULES[path].unit,
                    "units": 1,
                    "priceAtomic": str(required),
                    "priceUsd": _usd(required),
                    "currency": "USDC",
                },
                "payment": proof.as_public_dict(),
            },
            headers=self._settlement_headers(),
        )


# --------------------------------------------------------------------------- #
# Server lifecycle
# --------------------------------------------------------------------------- #


def build_server(cfg: Config) -> GatewayServer:
    """Create the HTTP server (does not call serve_forever)."""
    runtime = Runtime(cfg)
    server = GatewayServer((cfg.host, cfg.port), runtime)
    return server


def _preflight(cfg: Config) -> List[str]:
    """Return fatal configuration problems (empty list == OK)."""
    problems: List[str] = []
    loopback = cfg.host in {"127.0.0.1", "localhost", "::1"}
    if cfg.verifier_mode == "mock" and not loopback and not cfg.allow_insecure_mock_public:
        problems.append(
            "refusing to bind a non-loopback address with the mock verifier: "
            "mock proofs are not payments. Pass --verifier facilitator for a real "
            "deployment, or --allow-insecure-mock-public if you really want a "
            "public unpaid demo."
        )
    if cfg.verifier_mode in ("facilitator", "auto"):
        if not cfg.facilitator_url:
            problems.append(f"--verifier {cfg.verifier_mode} requires --facilitator-url")
        if cfg.pay_to == payment.PLACEHOLDER_PAY_TO:
            problems.append(
                f"--verifier {cfg.verifier_mode} requires a real --pay-to USDC "
                "address (set X402_PAY_TO, --pay-to, or payTo in the config file)"
            )
        elif not re.fullmatch(r"0x[0-9a-fA-F]{40}", cfg.pay_to):
            problems.append("--pay-to must be a 0x-prefixed 20-byte EVM address")
    if cfg.require_pay_to and not cfg.pay_to_configured():
        # NOT fatal: the service starts, but every paid endpoint fails closed
        # with 503 payment_disabled.  A half-configured instance must not
        # crash-loop, but it must also not serve paid content.
        pass
    if cfg.public_base_url and not re.fullmatch(
        r"https?://[A-Za-z0-9.\-:\[\]]{1,255}", cfg.public_base_url
    ):
        problems.append("--public-base-url must look like https://api.example.com")
    if cfg.max_body_bytes < 1024:
        problems.append("--max-body-bytes must be at least 1024")
    if cfg.max_rows < 1:
        problems.append("--max-rows must be positive")
    return problems


# --------------------------------------------------------------------------- #
# Runtime configuration file
# --------------------------------------------------------------------------- #

#: Keys accepted in the JSON config file, mapped to the Config field name.
CONFIG_KEYS = {
    "host": "host",
    "port": "port",
    "publicBaseUrl": "public_base_url",
    "payTo": "pay_to",
    "network": "network",
    "asset": "asset",
    "verifier": "verifier_mode",
    "facilitatorUrl": "facilitator_url",
    "facilitatorTimeout": "facilitator_timeout",
    "settleAfterVerify": "settle_after_verify",
    "stateDir": "state_dir",
    "tls": "tls",
    "requirePayTo": "require_pay_to",
    "allowInsecureMockPublic": "allow_insecure_mock_public",
    "trustProxy": "trust_proxy",
    "maxBodyBytes": "max_body_bytes",
    "maxRows": "max_rows",
    "maxTextChars": "max_text_chars",
    "demoLimit": "demo_limit",
    "globalLimit": "global_limit",
    "quoteLimit": "quote_limit",
    "nonceTtlSeconds": "nonce_ttl_seconds",
}

#: Where the gateway looks for a JSON config file when --config is not given.
DEFAULT_CONFIG_PATHS = (
    "/root/.hermes/gateway-x402/config.json",
    "/etc/x402-gateway/config.json",
)


def load_config_file(path: str) -> Dict[str, Any]:
    """Read the JSON config file. Raises ValueError on a broken file."""
    text = Path(path).read_text(encoding="utf-8")
    try:
        doc = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"config file {path} is not valid JSON: {exc}") from None
    if not isinstance(doc, dict):
        raise ValueError(f"config file {path} must contain a JSON object")
    return doc


def apply_config_file(cfg: Config, doc: Dict[str, Any], path: str) -> Tuple[List[str], set]:
    """Overlay a config file onto ``cfg``.

    Returns ``(unknown_keys, applied_keys)``.  The config file is the
    RUNTIME source of truth: a key that the file sets wins over a command
    line flag, so that swapping the pay-to address or the verifier is a
    one-line edit plus ``systemctl restart``.  Keys the file does not set fall
    back to the command line, then to the built-in defaults.
    """
    unknown: List[str] = []
    applied: set = set()
    for key, value in doc.items():
        field = CONFIG_KEYS.get(key)
        if field is None:
            unknown.append(key)
            continue
        current = getattr(cfg, field)
        if isinstance(current, bool):
            setattr(cfg, field, bool(value))
        elif isinstance(current, int) and not isinstance(current, bool):
            setattr(cfg, field, int(value))
        elif isinstance(current, float):
            setattr(cfg, field, float(value))
        else:
            setattr(cfg, field, None if value is None else str(value))
        applied.add(key)
    cfg.config_path = path
    return unknown, applied


def parse_args(argv: Optional[List[str]] = None) -> Config:
    parser = argparse.ArgumentParser(
        prog="server.py",
        description="x402-style paid document/data processing API (stdlib only).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--config",
        default=None,
        help="path to a JSON config file (default: /root/.hermes/gateway-x402/config.json)",
    )
    parser.add_argument("--host", default=_env("X402_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=_env_int("X402_PORT", DEFAULT_PORT))
    parser.add_argument(
        "--public-base-url",
        default=_env("X402_PUBLIC_URL") or None,
        help="externally visible origin used in 402 resource URLs",
    )
    parser.add_argument(
        "--pay-to",
        default=_env("X402_PAY_TO", payment.PLACEHOLDER_PAY_TO),
        help="USDC address that receives payment (overrides the config file)",
    )
    parser.add_argument("--network", default=_env("X402_NETWORK", payment.BASE_NETWORK))
    parser.add_argument("--asset", default=_env("X402_ASSET", payment.USDC_BASE_ADDRESS))
    parser.add_argument(
        "--verifier",
        default=_env("X402_VERIFIER", "mock"),
        choices=("mock", "facilitator", "auto"),
        help="mock = local dev proofs; facilitator = real x402 verification; "
             "auto = facilitator, falling back to mock only with "
             "--allow-insecure-mock-public",
    )
    parser.add_argument("--facilitator-url", default=_env("X402_FACILITATOR_URL") or None)
    parser.add_argument("--facilitator-timeout", type=float, default=10.0)
    parser.add_argument(
        "--settle-after-verify",
        action="store_true",
        default=False,
        help="call the facilitator's /settle after a successful /verify "
             "(moves real money -- only enable with a funded wallet)",
    )
    parser.add_argument(
        "--tls",
        action="store_true",
        default=False,
        help="declare that the public endpoint is served over TLS (the proxy "
             "terminates TLS); reported in /healthz and required for "
             "readyForRealPayments",
    )
    parser.add_argument(
        "--require-pay-to",
        action="store_true",
        default=False,
        help="fail closed on paid endpoints unless a real pay-to address is set",
    )
    parser.add_argument(
        "--state-dir",
        default=_env("X402_STATE_DIR", "state"),
        help="directory for the file-backed nonce store ('' disables persistence)",
    )
    parser.add_argument(
        "--nonce-ttl-seconds", type=int, default=payment.DEFAULT_NONCE_TTL_SECONDS
    )
    parser.add_argument("--nonce-max-entries", type=int, default=200_000)
    parser.add_argument(
        "--max-body-bytes", type=int, default=_env_int("X402_MAX_BODY_BYTES", DEFAULT_MAX_BODY_BYTES)
    )
    parser.add_argument("--max-rows", type=int, default=_env_int("X402_MAX_ROWS", DEFAULT_MAX_ROWS))
    parser.add_argument("--max-text-chars", type=int, default=DEFAULT_MAX_TEXT_CHARS)
    parser.add_argument("--demo-limit", type=int, default=_env_int("X402_DEMO_LIMIT", DEFAULT_DEMO_LIMIT))
    parser.add_argument("--demo-window-seconds", type=int, default=DEFAULT_DEMO_WINDOW)
    parser.add_argument("--global-limit", type=int, default=DEFAULT_GLOBAL_LIMIT)
    parser.add_argument("--global-window-seconds", type=int, default=DEFAULT_GLOBAL_WINDOW)
    parser.add_argument("--quote-limit", type=int, default=DEFAULT_QUOTE_LIMIT)
    parser.add_argument("--quote-window-seconds", type=int, default=DEFAULT_QUOTE_WINDOW)
    parser.add_argument(
        "--trust-proxy",
        action="store_true",
        default=os.environ.get("X402_TRUST_PROXY", "").lower() in {"1", "true", "yes"},
        help="trust X-Forwarded-For / X-Forwarded-Proto from your reverse proxy",
    )
    parser.add_argument(
        "--allow-insecure-mock-public",
        action="store_true",
        help="allow the mock verifier on a public interface (dev demos only)",
    )
    parser.add_argument("--quiet", action="store_true", help="disable access logs")
    args = parser.parse_args(argv)

    cfg = Config(
        host=args.host,
        port=args.port,
        public_base_url=args.public_base_url,
        pay_to=args.pay_to,
        network=args.network,
        asset=args.asset,
        verifier_mode=args.verifier,
        facilitator_url=args.facilitator_url,
        facilitator_timeout=args.facilitator_timeout,
        settle_after_verify=args.settle_after_verify,
        state_dir=args.state_dir,
        nonce_ttl_seconds=args.nonce_ttl_seconds,
        nonce_max_entries=args.nonce_max_entries,
        max_body_bytes=args.max_body_bytes,
        max_rows=args.max_rows,
        max_text_chars=args.max_text_chars,
        demo_limit=args.demo_limit,
        demo_window_seconds=args.demo_window_seconds,
        global_limit=args.global_limit,
        global_window_seconds=args.global_window_seconds,
        trust_proxy=args.trust_proxy,
        allow_insecure_mock_public=args.allow_insecure_mock_public,
        require_pay_to=args.require_pay_to,
        tls=args.tls,
        quiet=args.quiet,
    )

    # -- config file overlay ------------------------------------------------ #
    # Precedence: explicit CLI flag > config file > argparse default.
    # The file is therefore applied to the argparse defaults FIRST, and every
    # flag the operator actually typed is then re-applied on top.
    typed = set()
    for token in (argv if argv is not None else sys.argv[1:]):
        if token.startswith("--"):
            typed.add(token.split("=", 1)[0])

    config_path = args.config
    if config_path is None:
        for candidate in DEFAULT_CONFIG_PATHS:
            if Path(candidate).is_file():
                config_path = candidate
                break
    if config_path:
        if not Path(config_path).is_file():
            if args.config:
                raise ValueError(f"config file not found: {config_path}")
        else:
            doc = load_config_file(config_path)
            unknown, applied = apply_config_file(cfg, doc, config_path)
            for key in unknown:
                print(
                    f"[x402-gateway] warning: unknown config key {key!r} in "
                    f"{config_path} (ignored)",
                    file=sys.stderr,
                )
            # The config file wins for every key it sets; the command line
            # only fills the gaps.
            overrides = {
                "--host": ("host", args.host),
                "--port": ("port", args.port),
                "--public-base-url": ("public_base_url", args.public_base_url),
                "--pay-to": ("pay_to", args.pay_to),
                "--network": ("network", args.network),
                "--asset": ("asset", args.asset),
                "--verifier": ("verifier_mode", args.verifier),
                "--facilitator-url": ("facilitator_url", args.facilitator_url),
                "--facilitator-timeout": ("facilitator_timeout", args.facilitator_timeout),
                "--settle-after-verify": ("settle_after_verify", args.settle_after_verify),
                "--state-dir": ("state_dir", args.state_dir),
                "--nonce-ttl-seconds": ("nonce_ttl_seconds", args.nonce_ttl_seconds),
                "--max-body-bytes": ("max_body_bytes", args.max_body_bytes),
                "--max-rows": ("max_rows", args.max_rows),
                "--max-text-chars": ("max_text_chars", args.max_text_chars),
                "--demo-limit": ("demo_limit", args.demo_limit),
                "--global-limit": ("global_limit", args.global_limit),
                "--quote-limit": ("quote_limit", args.quote_limit),
                "--tls": ("tls", args.tls),
                "--require-pay-to": ("require_pay_to", args.require_pay_to),
                "--allow-insecure-mock-public": (
                    "allow_insecure_mock_public",
                    args.allow_insecure_mock_public,
                ),
                "--trust-proxy": ("trust_proxy", args.trust_proxy),
                "--quiet": ("quiet", args.quiet),
            }
            file_keys = {
                "--host": "host",
                "--port": "port",
                "--public-base-url": "publicBaseUrl",
                "--pay-to": "payTo",
                "--network": "network",
                "--asset": "asset",
                "--verifier": "verifier",
                "--facilitator-url": "facilitatorUrl",
                "--facilitator-timeout": "facilitatorTimeout",
                "--settle-after-verify": "settleAfterVerify",
                "--state-dir": "stateDir",
                "--nonce-ttl-seconds": "nonceTtlSeconds",
                "--max-body-bytes": "maxBodyBytes",
                "--max-rows": "maxRows",
                "--max-text-chars": "maxTextChars",
                "--demo-limit": "demoLimit",
                "--global-limit": "globalLimit",
                "--quote-limit": "quoteLimit",
                "--tls": "tls",
                "--require-pay-to": "requirePayTo",
                "--allow-insecure-mock-public": "allowInsecureMockPublic",
                "--trust-proxy": "trustProxy",
                "--quiet": "quiet",
            }
            for flag, (field, value) in overrides.items():
                if flag in typed and file_keys.get(flag) not in applied:
                    setattr(cfg, field, value)
    return cfg


def main(argv: Optional[List[str]] = None) -> int:
    try:
        cfg = parse_args(argv)
    except ValueError as exc:
        print(f"[x402-gateway] configuration error: {exc}", file=sys.stderr)
        return 2
    problems = _preflight(cfg)
    if problems:
        for problem in problems:
            print(f"[x402-gateway] configuration error: {problem}", file=sys.stderr)
        return 2
    try:
        server = build_server(cfg)
    except (OSError, ValueError) as exc:
        print(f"[x402-gateway] cannot start: {exc}", file=sys.stderr)
        return 1

    host, port = server.server_address[0], server.server_address[1]
    if cfg.config_path:
        print(
            f"[x402-gateway] configuration file: {cfg.config_path}",
            file=sys.stderr,
        )
    if cfg.verifier_mode == "mock":
        print(
            "[x402-gateway] WARNING: mock payment verifier - proofs are not "
            "payments. Use --verifier facilitator (or auto) for production.",
            file=sys.stderr,
            flush=True,
        )
    if cfg.verifier_mode == "auto":
        print(
            "[x402-gateway] verifier=auto: the facilitator is the source of "
            "truth; mock is only a fallback when --allow-insecure-mock-public "
            "is set.",
            file=sys.stderr,
            flush=True,
        )
    if not cfg.pay_to_configured():
        print(
            "[x402-gateway] WARNING: --pay-to is not a real USDC address "
            f"(current value: {cfg.pay_to!r}); no funds can be received until "
            "you set one. Paid endpoints fail closed when --require-pay-to is set.",
            file=sys.stderr,
            flush=True,
        )
    if not cfg.tls:
        print(
            "[x402-gateway] WARNING: TLS is not declared (--tls). The public "
            "endpoint is plaintext HTTP and readyForRealPayments stays false.",
            file=sys.stderr,
            flush=True,
        )
    print(
        f"[x402-gateway] {SERVICE_NAME} v{VERSION} listening on "
        f"http://{host}:{port} (verifier={cfg.verifier_mode}, "
        f"network={cfg.network}, payTo={cfg.pay_to}, tls={cfg.tls})",
        file=sys.stderr,
        flush=True,
    )
    if cfg.verifier_mode in ("facilitator", "auto"):
        # The service starts either way: a facilitator outage must not take
        # /healthz down.  But say it loudly -- every paid endpoint answers
        # HTTP 503 while the facilitator is unreachable.
        status = server.runtime.facilitator_status(max_age=0.0)
        if not status.get("reachable"):
            print(
                "[x402-gateway] WARNING: the payment facilitator "
                f"{cfg.facilitator_url} is NOT reachable "
                f"({status.get('error') or 'unknown error'}). Paid endpoints "
                "will fail closed with HTTP 503 until it answers again; they "
                "will NOT fall back to the mock verifier.",
                file=sys.stderr,
                flush=True,
            )
        else:
            networks = ", ".join(status.get("networks") or []) or "?"
            print(
                f"[x402-gateway] payment facilitator {cfg.facilitator_url} "
                f"reachable (supported networks: {networks}; "
                f"network {cfg.network} supported: "
                f"{status.get('supportsNetwork')})",
                file=sys.stderr,
                flush=True,
            )
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        print("[x402-gateway] shutting down", file=sys.stderr)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
