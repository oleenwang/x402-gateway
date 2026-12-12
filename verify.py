"""Payment-proof parsing and verification for the x402-style paid API gateway.

Design rules
------------
1. ``server.py`` never decides whether a request is paid. It forwards the raw
   ``X-PAYMENT`` header to a ``Verifier`` implementation and only asks
   "is this proof good for N atomic units?".
2. Two verifiers ship here:

   ``MockVerifier``
       Development / self-test only. A proof is the literal header value
       ``x402-mock:<amount_atomic>:<nonce>``. It proves the *plumbing* works
       (402 challenge -> proof -> verify -> replay reject) without touching a
       chain. Never expose this verifier on a public IP.

   ``FacilitatorVerifier``
       Production skeleton. It delegates the cryptographic / on-chain check to
       an x402 facilitator and keeps a documented ``TODO`` block showing what a
       self-hosted (no third-party facilitator) implementation has to do.

3. Replay protection is enforced *locally* for both verifiers by ``NonceStore``.
   Never rely on the facilitator to deduplicate: a compromised or buggy
   facilitator would otherwise let one signed transfer buy unlimited calls.

4. No third-party imports. Python 3.9+ standard library only.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, Optional

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #

#: USDC on Base mainnet (6 decimals). x402's reference "exact" scheme uses this.
USDC_BASE_ADDRESS = "0x833589fCD6eDb6E08f4c7C32D4f71b54bda02913"

#: Base mainnet chain id. x402 v1 spells the network as the short name.
BASE_NETWORK = "base"

#: Base mainnet as a CAIP-2 chain id. x402 **v2** requires CAIP-2 everywhere
#: (``accepts[].network``, the payment payload, the settlement response).
#: v1 uses the short name "base"; both spellings are accepted on the wire but
#: the challenge we emit is v2, so the CAIP-2 form is the canonical one.
BASE_NETWORK_CAIP2 = "eip155:8453"

#: Maps the x402 v1 short network names onto their CAIP-2 equivalents.
#: Used when a client sends a v1-shaped payload to a v2 server.
NETWORK_ALIASES = {
    "base": BASE_NETWORK_CAIP2,
    "base-mainnet": BASE_NETWORK_CAIP2,
    "base-sepolia": "eip155:84532",
    "ethereum": "eip155:1",
    "arbitrum": "eip155:42161",
    "polygon": "eip155:137",
    "optimism": "eip155:10",
    "avalanche": "eip155:43114",
}


def caip2_network(network: str) -> str:
    """Normalize a network string to CAIP-2 (``eip155:8453``).

    Accepts the v1 short names ("base") and already-CAIP-2 strings.  Unknown
    values are passed through unchanged so that a server configured for an
    exotic network still works.
    """
    value = (network or "").strip()
    if not value:
        return BASE_NETWORK_CAIP2
    if ":" in value:
        return value
    return NETWORK_ALIASES.get(value.lower(), value)


#: EIP-712 domain of the canonical USDC deployments.
#:
#: The EIP-712 domain of an ERC-20 is ``name`` + ``version`` of the *token*,
#: not the ticker.  Circle's mainnet USDC uses ``name="USD Coin"`` while the
#: Sepolia deployment uses ``name="USDC"``.  A signature produced against the
#: wrong domain fails verification, so this is derived from the network.
EIP712_ASSET_EXTRA = {
    "eip155:8453": {"name": "USD Coin", "version": "2"},
    "eip155:84532": {"name": "USDC", "version": "2"},
}


def eip712_asset_extra(network: str) -> Dict[str, str]:
    """Return the ``extra`` object carrying the asset's EIP-712 domain."""
    chain = caip2_network(network)
    return dict(EIP712_ASSET_EXTRA.get(chain, {"name": "USD Coin", "version": "2"}))


def _rebuild_authorization_payload(
    inner: Dict[str, Any], authorization: Dict[str, Any]
) -> Dict[str, Any]:
    """Rebuild the inner ``payload`` member field by field.

    Doing this drops unexpected members the client may have added and fills in
    the optional ones it may have omitted, so the facilitator always receives
    a well-formed EIP-3009 authorization.
    """
    return {
        "signature": str(inner.get("signature") or ""),
        "authorization": {
            "from": authorization.get("from", ""),
            "to": authorization.get("to", ""),
            "value": authorization.get("value", "0"),
            "validAfter": authorization.get("validAfter", 0),
            "validBefore": authorization.get("validBefore", 0),
            "nonce": authorization.get("nonce", ""),
        },
    }


#: Header the client must send the payment proof in (x402 v1 convention).
PAYMENT_HEADER = "X-PAYMENT"

#: x402 v2 renamed the payment header.  We accept both so that v1 and v2
#: clients can talk to the same server.
PAYMENT_HEADER_V2 = "PAYMENT-SIGNATURE"

#: Accepted header spellings. HTTP header lookup is case-insensitive but a
#: reverse proxy or a hand-rolled client may forward a different casing.
PAYMENT_HEADER_NAMES = (
    PAYMENT_HEADER_V2,
    "Payment-Signature",
    PAYMENT_HEADER,
    "X-Payment",
    "X-PAYMENT-PROOF",
)

#: Placeholder pay-to address. It is *not* a valid transfer target: the server
#: refuses to start in facilitator mode while it is still set.
PLACEHOLDER_PAY_TO = "0xYOUR_USDC_BASE_ADDRESS"

#: Payer address reported by the mock verifier. The mock verifier does not move
#: money, so there is no real payer; this is a syntactically valid placeholder
#: so that clients see a well-formed settlement record.
MOCK_PAYER = "0x1111111111111111111111111111111111111111"

#: How long a used nonce is remembered. Must be >= the payment authorization
#: validity window advertised in the 402 challenge (``maxTimeoutSeconds``),
#: otherwise a proof becomes replayable after expiry.
DEFAULT_NONCE_TTL_SECONDS = 24 * 60 * 60

MOCK_PREFIX = "x402-mock:"

_NONCE_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_AMOUNT_RE = re.compile(r"^[0-9]{1,15}$")
#: A settled transaction hash: 0x + 64 hex digits.
_TX_HASH_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")


# --------------------------------------------------------------------------- #
# Error codes (stable strings: agents branch on these)
# --------------------------------------------------------------------------- #

CODE_OK = "ok"
CODE_MISSING = "payment_header_missing"
CODE_INVALID = "payment_header_invalid"
CODE_UNSUPPORTED = "payment_scheme_unsupported"
CODE_AMOUNT = "payment_amount_too_low"
CODE_REPLAY = "payment_nonce_replayed"
CODE_NETWORK = "payment_network_mismatch"
CODE_PAYEE = "payment_payto_mismatch"
CODE_UPSTREAM = "payment_facilitator_error"
#: The facilitator could not be reached / answered unusably.  This is NOT a
#: payment rejection: the gateway must fail closed (HTTP 503) instead of
#: pretending the client owes money (HTTP 402) and it must NEVER degrade to
#: the mock verifier, because a mock pass-through hands the service away.
CODE_FACILITATOR_UNAVAILABLE = "payment_facilitator_unavailable"


#: The complete set of x402 v1 §9 facilitator error codes.  Only these are
#: ever emitted in the ``errorReason`` member of ``X-PAYMENT-RESPONSE``; a
#: facilitator reason outside the set is mapped onto ``unexpected_*_error``.
SPEC_ERROR_REASONS = frozenset(
    {
        "insufficient_funds",
        "invalid_exact_evm_payload_authorization_valid_after",
        "invalid_exact_evm_payload_authorization_valid_before",
        "invalid_exact_evm_payload_value",
        "invalid_exact_evm_payload_signature",
        "invalid_exact_evm_payload_recipient_mismatch",
        "invalid_network",
        "invalid_payload",
        "invalid_payment_requirements",
        "invalid_scheme",
        "unsupported_scheme",
        "invalid_x402_version",
        "invalid_transaction_state",
        "unexpected_verify_error",
        "unexpected_settle_error",
    }
)


#: Facilitator-specific spellings that mean exactly one of the §9 codes.
#: Facilitators are free to add detail to a rejection reason; these are the
#: ones we have observed in the wild and can map losslessly.
FACILITATOR_REASON_ALIASES = {
    # PayAI facilitator spells "payer has no USDC" as insufficient_balance.
    "invalid_exact_evm_insufficient_balance": "insufficient_funds",
    "invalid_exact_evm_insufficient_funds": "insufficient_funds",
    "insufficient_balance": "insufficient_funds",
    "insufficient_funds": "insufficient_funds",
    # Spelling drift on the EIP-3009 payload errors.
    "invalid_exact_evm_authorization_valid_after": (
        "invalid_exact_evm_payload_authorization_valid_after"
    ),
    "invalid_exact_evm_authorization_valid_before": (
        "invalid_exact_evm_payload_authorization_valid_before"
    ),
    "invalid_exact_evm_recipient_mismatch": (
        "invalid_exact_evm_payload_recipient_mismatch"
    ),
}


def normalize_facilitator_reason(reason: str, *, phase: str = "verify") -> str:
    """Map a facilitator's ``invalidReason`` / ``errorReason`` onto a §9 code.

    Facilitators in the wild spell the EVM payload errors without the
    ``payload`` infix (``invalid_exact_evm_signature``) even though the spec
    defines ``invalid_exact_evm_payload_signature``.  Both spellings are
    accepted here and normalized onto the spec spelling; anything unknown
    becomes ``unexpected_verify_error`` / ``unexpected_settle_error`` so that
    no invented code ever reaches a client.
    """
    raw = str(reason or "").strip()
    fallback = "unexpected_settle_error" if phase == "settle" else "unexpected_verify_error"
    if not raw:
        return fallback
    if raw in SPEC_ERROR_REASONS:
        return raw
    aliased = FACILITATOR_REASON_ALIASES.get(raw)
    if aliased:
        return aliased
    candidate = raw.replace("invalid_exact_evm_", "invalid_exact_evm_payload_", 1)
    if candidate in SPEC_ERROR_REASONS:
        return candidate
    return fallback


class ProofParseError(ValueError):
    """The ``X-PAYMENT`` header could not be parsed at all."""


class FacilitatorUnavailable(RuntimeError):
    """The facilitator could not be reached or answered unusably.

    Distinct from a *rejection*: a rejection is an HTTP 402 with a §9
    ``errorReason``; an outage is an HTTP 503 that refuses service.
    """


# --------------------------------------------------------------------------- #
# Payment proof
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class PaymentProof:
    """A parsed, *unverified* payment proof.

    ``amount_atomic`` is denominated in the asset's smallest unit: USDC has 6
    decimals, so 1 USDC == 1_000_000 atomic units and $0.02 == 20_000.
    """

    raw: str
    kind: str  # "mock" | "x402"
    scheme: str
    network: str
    amount_atomic: int
    nonce: str
    payer: Optional[str] = None
    payload: Dict[str, Any] = field(default_factory=dict)

    def as_public_dict(self) -> Dict[str, Any]:
        """Fields safe to echo back to the client in a 200 response.

        The raw header and the signature payload are deliberately omitted.
        """
        out: Dict[str, Any] = {
            "scheme": self.scheme,
            "network": self.network,
            "amountAtomic": str(self.amount_atomic),
            "amountUsd": atomic_to_usd_str(self.amount_atomic),
            "nonce": self.nonce,
        }
        if self.payer:
            out["payer"] = self.payer
        return out


@dataclass(frozen=True)
class VerificationResult:
    """Outcome of a verifier check."""

    ok: bool
    code: str
    message: str
    required_atomic: int = 0
    proof: Optional[PaymentProof] = None
    detail: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def success(
        cls, proof: PaymentProof, required_atomic: int, **detail: Any
    ) -> "VerificationResult":
        return cls(
            ok=True,
            code=CODE_OK,
            message="payment proof accepted",
            required_atomic=required_atomic,
            proof=proof,
            detail=detail,
        )

    @classmethod
    def failure(
        cls,
        code: str,
        message: str,
        required_atomic: int = 0,
        proof: Optional[PaymentProof] = None,
        **detail: Any,
    ) -> "VerificationResult":
        return cls(
            ok=False,
            code=code,
            message=message,
            required_atomic=required_atomic,
            proof=proof,
            detail=detail,
        )


def atomic_to_usd_str(atomic: int, decimals: int = 6) -> str:
    """Render atomic units as a decimal USD string, e.g. 20000 -> '0.02'."""
    atomic = int(atomic)
    sign = "-" if atomic < 0 else ""
    atomic = abs(atomic)
    whole, frac = divmod(atomic, 10**decimals)
    frac_str = f"{frac:0{decimals}d}".rstrip("0") or "0"
    return f"{sign}{whole}.{frac_str}"


def usd_to_atomic(usd: str | float, decimals: int = 6) -> int:
    """Parse a decimal amount into atomic units without floats for money math."""
    if isinstance(usd, (int, float)):
        usd = f"{usd:.{decimals}f}"
    text = str(usd).strip()
    if not re.fullmatch(r"[0-9]+(\.[0-9]{1,%d})?" % decimals, text):
        raise ValueError(f"invalid USD amount: {usd!r}")
    whole, _, frac = text.partition(".")
    frac = (frac + "0" * decimals)[:decimals]
    return int(whole) * 10**decimals + int(frac)


# --------------------------------------------------------------------------- #
# Header parsing
# --------------------------------------------------------------------------- #


def get_payment_header(headers: Any) -> Optional[str]:
    """Return the payment proof header value from a header mapping, if present."""
    for name in PAYMENT_HEADER_NAMES:
        value = headers.get(name)
        if value:
            return value.strip()
    return None


def parse_payment_proof(header_value: str) -> PaymentProof:
    """Parse a raw ``X-PAYMENT`` header value into a :class:`PaymentProof`.

    Two wire formats are understood:

    * ``x402-mock:<amount_atomic>:<nonce>`` -- synthetic proof for the mock
      verifier and the self-test. Dev / CI only.
    * Any x402 payment payload: base64 (standard or URL-safe, padded or not) of
      a JSON object ``{"x402Version": 1, "scheme": "exact", "network": "base",
      "payload": {...}}``. The amount and nonce are read from the payload when
      present; when they are not present a stable digest of the payload is used
      as the nonce so replay protection still works.
    """
    if not header_value or not header_value.strip():
        raise ProofParseError("empty X-PAYMENT header")
    raw = header_value.strip()

    if raw.lower().startswith(MOCK_PREFIX):
        return _parse_mock_proof(raw)

    return _parse_x402_proof(raw)


def _parse_mock_proof(raw: str) -> PaymentProof:
    parts = raw.split(":")
    if len(parts) != 3:
        raise ProofParseError(
            "mock proof must be 'x402-mock:<amount_atomic>:<nonce>'"
        )
    _, amount_text, nonce = parts
    if not _AMOUNT_RE.match(amount_text):
        raise ProofParseError("mock proof amount must be a positive integer")
    if not _NONCE_RE.match(nonce):
        raise ProofParseError(
            "mock proof nonce must be 1-128 chars of [A-Za-z0-9._:-]"
        )
    amount = int(amount_text)
    if amount <= 0:
        raise ProofParseError("mock proof amount must be greater than zero")
    return PaymentProof(
        raw=raw,
        kind="mock",
        scheme="mock",
        network="",  # mock proofs are network-agnostic by design
        amount_atomic=amount,
        nonce=nonce,
        payer="mock:selftest",
        payload={"mock": True, "amountAtomic": amount, "nonce": nonce},
    )


def _b64decode_loose(text: str) -> bytes:
    cleaned = re.sub(r"\s+", "", text)
    if not cleaned:
        raise ValueError("empty base64 payload")
    cleaned = cleaned.replace("-", "+").replace("_", "/")
    padding = (-len(cleaned)) % 4
    try:
        return base64.b64decode(cleaned + "=" * padding, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ProofParseError(f"X-PAYMENT is neither a mock proof nor base64: {exc}")


def _parse_x402_proof(raw: str) -> PaymentProof:
    try:
        decoded = _b64decode_loose(raw)
        obj = json.loads(decoded.decode("utf-8"))
    except ProofParseError:
        raise
    except (ValueError, UnicodeDecodeError) as exc:
        raise ProofParseError(f"X-PAYMENT payload is not valid JSON: {exc}")

    if not isinstance(obj, dict):
        raise ProofParseError("X-PAYMENT payload must be a JSON object")

    # -- v2 vs v1 shape --------------------------------------------------- #
    # v1: {"x402Version":1,"scheme":"exact","network":"base","payload":{...}}
    # v2: {"x402Version":2,"resource":{...},"accepted":{scheme,network,amount,
    #      ...},"payload":{"signature","authorization":{...}}}
    # v2 renamed "accepts" -> "accepted" (singular) and moved the payment
    # requirement fields into that object, and renamed
    # "maxAmountRequired" -> "amount".
    accepted = obj.get("accepted")
    accepted = dict(accepted) if isinstance(accepted, dict) else {}
    is_v2 = bool(accepted) or int(obj.get("x402Version") or 1) >= 2

    payload = obj.get("payload")
    if not isinstance(payload, dict):
        raise ProofParseError("X-PAYMENT payload is missing the 'payload' object")

    # The "requirement-ish" view: v2 reads it from `accepted`, v1 from the
    # top level. Everything downstream (amount, network, scheme) uses this.
    req = accepted if is_v2 else obj

    scheme = str(req.get("scheme") or obj.get("scheme") or "exact")
    network = str(req.get("network") or obj.get("network") or "")

    amount_atomic, amount_source = _extract_amount(req, payload)
    nonce, nonce_source = _extract_nonce(req, payload)
    payer = None
    auth = payload.get("authorization")
    for candidate in (
        obj.get("payer"),
        payload.get("payer"),
        auth.get("from") if isinstance(auth, dict) else None,
    ):
        if isinstance(candidate, str) and candidate:
            payer = candidate[:128]
            break

    digest = hashlib.sha256(
        json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return PaymentProof(
        raw=raw,
        kind="x402",
        scheme=scheme,
        network=network,
        amount_atomic=amount_atomic,
        nonce=nonce,
        payer=payer,
        payload={
            "x402Version": 2 if is_v2 else int(obj.get("x402Version") or 1),
            "payloadDigest": digest,
            "amountSource": amount_source,
            "nonceSource": nonce_source,
            # The *whole* decoded header object. This is the x402
            # ``PaymentPayload`` that a facilitator expects to receive.
            "paymentPayload": obj,
            # The inner ``payload`` member (signature + authorization), kept
            # for convenience.
            "rawPayload": payload,
            # True when the client used the v2 `accepted` shape.
            "isV2": is_v2,
        },
    )


def _extract_amount(req: Dict[str, Any], payload: Dict[str, Any]) -> tuple[int, str]:
    auth = payload.get("authorization")
    candidates: list[tuple[Any, str]] = [
        # v2 uses "amount"; v1 used "maxAmountRequired".
        (req.get("amount"), "amount"),
        (req.get("maxAmountRequired"), "maxAmountRequired"),
        (payload.get("value"), "payload.value"),
        (auth.get("value") if isinstance(auth, dict) else None, "authorization.value"),
        (payload.get("maxAmountRequired"), "payload.maxAmountRequired"),
        (payload.get("amountAtomic"), "amountAtomic"),
    ]
    for value, source in candidates:
        if value is None:
            continue
        text = str(value).strip()
        if _AMOUNT_RE.match(text):
            return int(text), source
        # Allow a decimal USDC amount as a convenience for hand-written tests.
        try:
            return usd_to_atomic(text), source + "(decimal)"
        except ValueError:
            continue
    raise ProofParseError("X-PAYMENT payload does not declare a payable amount")


def _extract_nonce(req: Dict[str, Any], payload: Dict[str, Any]) -> tuple[str, str]:
    auth = payload.get("authorization")
    candidates: list[tuple[Any, str]] = [
        (req.get("nonce"), "nonce"),
        (payload.get("nonce"), "payload.nonce"),
        (auth.get("nonce") if isinstance(auth, dict) else None, "authorization.nonce"),
    ]
    for value, source in candidates:
        if isinstance(value, str) and _NONCE_RE.match(value):
            return value, source
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return f"digest:{digest[:48]}", "sha256(payload)"


# --------------------------------------------------------------------------- #
# Replay protection
# --------------------------------------------------------------------------- #


class NonceStore:
    """In-memory nonce set with optional file-backed persistence.

    Semantics: ``check_and_commit`` returns ``True`` the *first* time a nonce is
    seen and ``False`` on every later attempt, until the entry expires.

    * The in-memory dict is authoritative while the process runs.
    * When ``path`` is given, the set is reloaded from disk at startup and
      rewritten atomically (write temp file, ``os.replace``) after every commit,
      so a process restart does not forget what was already spent.
    * Expired entries are pruned on write. ``max_entries`` guards against
      unbounded growth: if the store is still full after pruning, the oldest
      entries are evicted (with a warning) -- replay protection is a security
      control, so the default cap is deliberately large.

    For high request volume, replace this with SQLite/Redis. The interface is
    intentionally tiny so that swap is a one-file change.
    """

    def __init__(
        self,
        path: Optional[os.PathLike[str] | str] = None,
        ttl_seconds: int = DEFAULT_NONCE_TTL_SECONDS,
        max_entries: int = 200_000,
        clock=time.time,
    ) -> None:
        self._lock = threading.Lock()
        self._path = Path(path) if path else None
        self._ttl = max(1, int(ttl_seconds))
        self._max = max(16, int(max_entries))
        self._clock = clock
        self._seen: Dict[str, float] = {}
        self._persist_errors = 0
        self._evicted = 0
        if self._path is not None:
            self._load()

    # -- public API -------------------------------------------------------- #

    @property
    def path(self) -> Optional[Path]:
        return self._path

    def check_and_commit(self, nonce: str, now: Optional[float] = None) -> bool:
        """Consume ``nonce``. Returns False if it was already used (replay)."""
        if not nonce:
            return False
        now = self._clock() if now is None else now
        with self._lock:
            self._prune(now)
            if nonce in self._seen:
                return False
            self._seen[nonce] = now + self._ttl
            self._enforce_capacity(now)
            self._persist()
            return True

    def is_used(self, nonce: str, now: Optional[float] = None) -> bool:
        """Read-only check (does not consume the nonce)."""
        now = self._clock() if now is None else now
        with self._lock:
            expiry = self._seen.get(nonce)
            return expiry is not None and expiry > now

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "entries": len(self._seen),
                "ttlSeconds": self._ttl,
                "maxEntries": self._max,
                "fileBacked": self._path is not None,
                "path": str(self._path) if self._path else None,
                "persistErrors": self._persist_errors,
                "evicted": self._evicted,
            }

    # -- internals --------------------------------------------------------- #

    def _load(self) -> None:
        assert self._path is not None
        try:
            text = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except OSError as exc:  # unreadable file: start empty, but say so
            print(
                f"[verify] warning: cannot read nonce store {self._path}: {exc}",
                file=sys.stderr,
            )
            return
        try:
            data = json.loads(text)
        except ValueError as exc:
            print(
                f"[verify] warning: corrupt nonce store {self._path} ({exc}); "
                "starting with an empty store",
                file=sys.stderr,
            )
            return
        nonces = data.get("nonces") if isinstance(data, dict) else None
        now = self._clock()
        if isinstance(nonces, dict):
            for key, expiry in nonces.items():
                if (
                    isinstance(key, str)
                    and isinstance(expiry, (int, float))
                    and expiry > now
                ):
                    self._seen[key] = float(expiry)

    def _prune(self, now: float) -> None:
        if not self._seen:
            return
        expired = [k for k, exp in self._seen.items() if exp <= now]
        for key in expired:
            del self._seen[key]

    def _enforce_capacity(self, now: float) -> None:
        if len(self._seen) <= self._max:
            return
        # Drop the entries closest to expiry first; those are the oldest.
        ordered = sorted(self._seen.items(), key=lambda kv: kv[1])
        drop = len(self._seen) - self._max + max(1, self._max // 20)
        for key, _ in ordered[:drop]:
            del self._seen[key]
            self._evicted += 1
        print(
            f"[verify] warning: nonce store at capacity ({self._max}); evicted "
            f"{drop} oldest nonces. Raise --nonce-max-entries or move to "
            "SQLite/Redis for production volume.",
            file=sys.stderr,
        )

    def _persist(self) -> None:
        if self._path is None:
            return
        tmp = self._path.with_name(f"{self._path.name}.tmp-{os.getpid()}")
        payload = {
            "version": 1,
            "ttlSeconds": self._ttl,
            "savedAt": self._clock(),
            "nonces": self._seen,
        }
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, separators=(",", ":"), sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self._path)
        except OSError as exc:
            self._persist_errors += 1
            if self._persist_errors == 1:
                print(
                    f"[verify] warning: cannot persist nonce store to "
                    f"{self._path}: {exc}. Replay protection still works in "
                    "memory, but a restart would forget spent nonces.",
                    file=sys.stderr,
                )
            try:
                os.unlink(tmp)
            except OSError:
                pass


# --------------------------------------------------------------------------- #
# Verifiers
# --------------------------------------------------------------------------- #


class MockVerifier:
    """Dev/CI verifier: accepts ``x402-mock:<amount>:<nonce>``.

    This does **not** verify anything cryptographic -- it only proves that the
    gateway's payment plumbing (challenge, parse, amount check, replay guard)
    works. The server refuses to bind a non-loopback address in this mode unless
    explicitly overridden.
    """

    mode = "mock"

    def __init__(self, nonce_store: NonceStore, network: str = BASE_NETWORK) -> None:
        self._nonces = nonce_store
        self._network = network

    def verify(
        self, header_value: Optional[str], required_atomic: int, resource: str
    ) -> VerificationResult:
        if not header_value:
            return VerificationResult.failure(
                CODE_MISSING,
                "X-PAYMENT header is required",
                required_atomic,
            )
        try:
            proof = parse_payment_proof(header_value)
        except ProofParseError as exc:
            return VerificationResult.failure(
                CODE_INVALID, str(exc), required_atomic
            )

        if proof.kind != "mock":
            return VerificationResult.failure(
                CODE_UNSUPPORTED,
                "this server runs the mock verifier; only x402-mock:<amount>:"
                "<nonce> proofs are accepted here",
                required_atomic,
                proof,
            )
        if proof.amount_atomic < required_atomic:
            return VerificationResult.failure(
                CODE_AMOUNT,
                f"proof pays {atomic_to_usd_str(proof.amount_atomic)} USD but this "
                f"request costs {atomic_to_usd_str(required_atomic)} USD",
                required_atomic,
                proof,
            )
        if not self._nonces.check_and_commit(proof.nonce):
            return VerificationResult.failure(
                CODE_REPLAY,
                "this payment nonce was already spent; a fresh proof is required",
                required_atomic,
                proof,
            )
        # Mock proofs are network-agnostic; echo the server's configured network
        # so clients see a consistent payment record.
        return VerificationResult.success(
            replace(proof, network=self._network, payer=MOCK_PAYER),
            required_atomic,
            verifiedBy="mock",
            resource=resource,
            transaction=mock_transaction(proof.nonce),
            payer=MOCK_PAYER,
        )


class FacilitatorVerifier:
    """Production verifier that asks an x402 facilitator to validate a payload.

    Wire format (x402 v1): the client sends ``X-PAYMENT: <base64 JSON>`` with
    ``{x402Version, scheme, network, payload}``. We forward that object to the
    facilitator's ``POST {facilitator_url}/verify`` together with our payment
    requirements and expect ``{"isValid": true, "payer": "0x..."}``.

    TODO(production): to self-host without a third-party facilitator, replace
    ``_call_facilitator`` with an in-process implementation:

      1. Decode the EIP-712 ``TransferWithAuthorization`` struct from
         ``payload.payload.signature`` + ``authorization`` and recover the signer
         with secp256k1 (``eth_account.Account.recover_typed_data``).
      2. Check ``from``/``to``/``value``/``validAfter``/``validBefore``/``nonce``
         against our requirement, and that ``to`` == the configured pay-to
         address (that is what actually determines who gets paid).
      3. Query the USDC contract on Base for ``authorizationState(payer, nonce)``
         to reject already-settled authorizations (belt and braces on top of
         ``NonceStore``), then settle via ``transferWithAuthorization``.
      4. Only then return ``(True, payer)``.

    That path needs a signature library and a JSON-RPC endpoint; both are out of
    scope for a stdlib-only deployment, which is why the facilitator hop exists.
    """

    mode = "facilitator"

    def __init__(
        self,
        facilitator_url: str,
        pay_to: str,
        network: str,
        asset: str,
        nonce_store: NonceStore,
        timeout_seconds: float = 10.0,
        settle_after_verify: bool = False,
        description: str = "",
        mime_type: str = "application/json",
        max_timeout_seconds: int = 60,
    ) -> None:
        if not facilitator_url.startswith(("http://", "https://")):
            raise ValueError("facilitator URL must start with http:// or https://")
        if pay_to == PLACEHOLDER_PAY_TO or not pay_to:
            raise ValueError(
                "refusing to start facilitator mode without a real --pay-to address"
            )
        self._url = facilitator_url.rstrip("/")
        self._pay_to = pay_to
        self._network = network
        self._asset = asset
        self._nonces = nonce_store
        self._timeout = float(timeout_seconds)
        self._settle = bool(settle_after_verify)
        self._description = description or "x402 paid API call"
        self._mime_type = mime_type
        self._max_timeout = int(max_timeout_seconds)

    # -- wire format ------------------------------------------------------- #

    def build_payment_payload(
        self, proof: PaymentProof, resource: str = ""
    ) -> Dict[str, Any]:
        """Return the ``PaymentPayload`` to hand to the facilitator.

        The client's header decodes to a PaymentPayload.  We rebuild the inner
        ``payload`` member field by field so that a client that omits an
        optional member still produces a payload the facilitator can validate
        (and so that no unexpected extra field from the client leaks into the
        request).

        x402 **v1** shape::

            {"x402Version": 1, "scheme": "exact", "network": "base",
             "payload": {"signature": "0x<64hex>",
                         "authorization": {"from": ..., "to": ..., "value": ...,
                                           "validAfter": ..., "validBefore": ...,
                                           "nonce": ...}}}

        x402 **v2** shape (the requirement moved into ``accepted``, singular,
        and the amount field was renamed)::

            {"x402Version": 2, "resource": {...},
             "accepted": {"scheme": "exact", "network": "eip155:8453",
                          "amount": "20000", "asset": "0x...",
                          "payTo": "0x...", "maxTimeoutSeconds": 60,
                          "extra": {"name": "USD Coin", "version": "2"}},
             "payload": {"signature": "0x...", "authorization": {...}}}

        The version is taken from the client so the facilitator sees a payload
        whose shape matches the requirements we send next to it.
        """
        source = dict((proof.payload or {}).get("paymentPayload") or {})
        inner = source.get("payload")
        inner = dict(inner) if isinstance(inner, dict) else {}
        authorization = inner.get("authorization")
        authorization = dict(authorization) if isinstance(authorization, dict) else {}
        accepted = source.get("accepted")
        accepted = dict(accepted) if isinstance(accepted, dict) else {}

        version = int(source.get("x402Version") or 1)
        # Protocol extensions must survive the round trip.  The client echoes
        # what the server advertised in ``PaymentRequired.extensions``; the
        # facilitator only catalogs a resource when the *payload* carries the
        # echoed declaration (see specs/extensions/bazaar.md).  Dropping it
        # here would verify the payment but silently publish nothing.
        extensions = source.get("extensions")
        extensions = dict(extensions) if isinstance(extensions, dict) else {}

        if version < 2 and not accepted:
            # v1 path.
            out = {
                "x402Version": version,
                "scheme": str(source.get("scheme") or "exact"),
                "network": str(source.get("network") or self._network),
                "payload": _rebuild_authorization_payload(inner, authorization),
            }
            if extensions:
                out["extensions"] = extensions
            return out

        # v2 path.
        network = str(accepted.get("network") or source.get("network") or self._network)
        amount = str(
            accepted.get("amount")
            or accepted.get("maxAmountRequired")
            or authorization.get("value")
            or "0"
        )
        resource_obj = source.get("resource")
        if not isinstance(resource_obj, dict):
            resource_obj = {
                "url": resource or self._description,
                "mimeType": self._mime_type,
            }
        out = {
            "x402Version": 2,
            "resource": {
                "url": str(resource_obj.get("url") or resource or ""),
                "description": str(
                    resource_obj.get("description") or self._description
                ),
                "mimeType": str(resource_obj.get("mimeType") or self._mime_type),
            },
            "accepted": {
                "scheme": str(accepted.get("scheme") or "exact"),
                "network": network,
                "amount": amount,
                "asset": str(accepted.get("asset") or self._asset),
                "payTo": str(accepted.get("payTo") or self._pay_to),
                "maxTimeoutSeconds": int(
                    accepted.get("maxTimeoutSeconds") or self._max_timeout
                ),
                "extra": dict(accepted.get("extra") or {}),
            },
            "payload": _rebuild_authorization_payload(inner, authorization),
        }
        if extensions:
            out["extensions"] = extensions
        return out

    def build_requirements(
        self, required_atomic: int, resource: str
    ) -> Dict[str, Any]:
        """Return the x402 ``PaymentRequirements`` for this request."""
        return {
            "scheme": "exact",
            "network": self._network,
            "maxAmountRequired": str(required_atomic),
            "resource": resource,
            "description": self._description,
            "mimeType": self._mime_type,
            "payTo": self._pay_to,
            "maxTimeoutSeconds": self._max_timeout,
            "asset": self._asset,
            "extra": {"name": "USDC", "version": "2"},
        }

    def build_requirements_v2(
        self, required_atomic: int, resource: str
    ) -> Dict[str, Any]:
        """Return the x402 **v2** ``PaymentRequirements`` for this request.

        v2 renames ``maxAmountRequired`` to ``amount``, requires the CAIP-2
        network id, and the EIP-712 domain of the asset is carried in
        ``extra.name``.  That name is *not* the ticker: on Base mainnet the
        USDC token's EIP-712 domain is ``name="USD Coin"``, while on Base
        Sepolia it is ``name="USDC"``.  Getting this wrong makes every
        signature fail verification, so it is derived from the network rather
        than hard-coded.
        """
        return {
            "scheme": "exact",
            "network": caip2_network(self._network),
            "amount": str(required_atomic),
            "asset": self._asset,
            "payTo": self._pay_to,
            "maxTimeoutSeconds": self._max_timeout,
            "extra": dict(eip712_asset_extra(self._network)),
        }

    def verify(
        self, header_value: Optional[str], required_atomic: int, resource: str
    ) -> VerificationResult:
        if not header_value:
            return VerificationResult.failure(
                CODE_MISSING, "X-PAYMENT header is required", required_atomic
            )
        try:
            proof = parse_payment_proof(header_value)
        except ProofParseError as exc:
            return VerificationResult.failure(CODE_INVALID, str(exc), required_atomic)

        if proof.kind != "x402":
            return VerificationResult.failure(
                CODE_UNSUPPORTED,
                "mock proofs are not accepted in facilitator mode",
                required_atomic,
                proof,
            )
        if proof.scheme != "exact":
            return VerificationResult.failure(
                CODE_UNSUPPORTED,
                f"unsupported payment scheme {proof.scheme!r}; expected 'exact'",
                required_atomic,
                proof,
            )
        if proof.network and caip2_network(proof.network) != caip2_network(self._network):
            return VerificationResult.failure(
                CODE_NETWORK,
                f"proof network {proof.network!r} does not match this server "
                f"({self._network!r})",
                required_atomic,
                proof,
            )
        if proof.amount_atomic < required_atomic:
            return VerificationResult.failure(
                CODE_AMOUNT,
                f"proof pays {atomic_to_usd_str(proof.amount_atomic)} USD but this "
                f"request costs {atomic_to_usd_str(required_atomic)} USD",
                required_atomic,
                proof,
            )
        payment_payload = self.build_payment_payload(proof, resource)
        if int((proof.payload or {}).get("x402Version") or 1) >= 2:
            requirements = self.build_requirements_v2(required_atomic, resource)
        else:
            requirements = self.build_requirements(required_atomic, resource)
        try:
            answer = self._call_facilitator("/verify", payment_payload, requirements)
        except FacilitatorUnavailable as exc:
            # Fail closed: the gateway must refuse service (HTTP 503) rather
            # than pretend the client has to pay again (HTTP 402), and it must
            # never fall back to the mock verifier here.
            return VerificationResult.failure(
                CODE_FACILITATOR_UNAVAILABLE,
                f"payment facilitator unreachable: {exc}",
                required_atomic,
                proof,
                facilitatorUnreachable=True,
            )
        if not answer.get("isValid"):
            reason = str(answer.get("invalidReason") or "")
            spec_reason = normalize_facilitator_reason(reason, phase="verify")
            return VerificationResult.failure(
                CODE_INVALID,
                f"facilitator rejected the payment: {reason or spec_reason}",
                required_atomic,
                proof,
                facilitatorReason=reason,
                errorReason=spec_reason,
                payer=str(answer.get("payer") or ""),
            )
        if not self._nonces.check_and_commit(proof.nonce):
            return VerificationResult.failure(
                CODE_REPLAY,
                "this payment nonce was already spent; a fresh proof is required",
                required_atomic,
                proof,
            )
        payer = answer.get("payer")
        transaction = ""
        if self._settle:
            try:
                settled = self._call_facilitator("/settle", payment_payload, requirements)
            except FacilitatorUnavailable as exc:
                return VerificationResult.failure(
                    CODE_FACILITATOR_UNAVAILABLE,
                    f"payment facilitator could not settle the payment: {exc}",
                    required_atomic,
                    proof,
                    facilitatorUnreachable=True,
                )
            if not settled.get("success"):
                reason = str(settled.get("errorReason") or "")
                spec_reason = normalize_facilitator_reason(reason, phase="settle")
                return VerificationResult.failure(
                    CODE_INVALID,
                    f"facilitator failed to settle the payment: {reason or spec_reason}",
                    required_atomic,
                    proof,
                    facilitatorReason=reason,
                    errorReason=spec_reason,
                    payer=str(settled.get("payer") or ""),
                )
            transaction = str(settled.get("transaction") or "")
            if not _TX_HASH_RE.match(transaction):
                # A successful settlement without a real transaction hash is
                # not a settlement we can report to the client.
                return VerificationResult.failure(
                    CODE_UPSTREAM,
                    "facilitator reported a settlement without a usable "
                    f"transaction hash: {transaction!r}",
                    required_atomic,
                    proof,
                    errorReason="unexpected_settle_error",
                    payer=str(settled.get("payer") or ""),
                )
        if isinstance(payer, str) and payer:
            proof = PaymentProof(
                raw=proof.raw,
                kind=proof.kind,
                scheme=proof.scheme,
                network=proof.network,
                amount_atomic=proof.amount_atomic,
                nonce=proof.nonce,
                payer=payer[:128],
                payload=proof.payload,
            )
        return VerificationResult.success(
            proof,
            required_atomic,
            verifiedBy="facilitator",
            resource=resource,
            transaction=transaction,
            payer=str(payer or ""),
        )

    def _call_facilitator(
        self,
        path: str,
        payment_payload: Dict[str, Any],
        requirements: Dict[str, Any],
    ) -> Dict[str, Any]:
        """POST to the facilitator and return the parsed JSON object.

        The x402 facilitator API takes::

            {"x402Version": 2,
             "paymentPayload": {...},
             "paymentRequirements": {...}}

        and answers ``{"isValid": bool, "payer": "0x...", "invalidReason": str}``
        on ``/verify`` and a ``SettlementResponse`` on ``/settle``.

        The envelope's ``x402Version`` follows the client's payment payload so
        that a v1 client is verified through a v1 envelope and a v2 client
        through a v2 envelope -- a facilitator routes on that field.

        A facilitator may answer with a non-2xx status *and* a meaningful
        JSON body (e.g. HTTP 400 + ``{"isValid": false, "invalidReason":
        "invalid_payment_requirements"}``).  Such a body is a *rejection*, not
        an outage, so it is returned as the answer.  Only a transport failure
        or an unusable answer raises :class:`FacilitatorUnavailable`.
        """
        version = int((payment_payload or {}).get("x402Version") or 1)
        body = json.dumps(
            {
                "x402Version": version,
                "paymentPayload": payment_payload,
                "paymentRequirements": requirements,
            }
        ).encode("utf-8")
        request = urllib.request.Request(
            f"{self._url}{path}",
            data=body,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                raw = response.read(256 * 1024)
        except urllib.error.HTTPError as exc:
            detail = exc.read(2048).decode("utf-8", "replace")
            try:
                parsed = json.loads(detail)
            except (ValueError, UnicodeDecodeError):
                parsed = None
            if isinstance(parsed, dict) and ("isValid" in parsed or "success" in parsed):
                # A structured rejection: the facilitator understood us and
                # refused the payment.  Not an outage.
                return parsed
            raise FacilitatorUnavailable(
                f"HTTP {exc.code} from {path}: {detail[:400]}"
            ) from exc
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise FacilitatorUnavailable(f"{type(exc).__name__}: {exc}") from exc
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise FacilitatorUnavailable(f"invalid JSON from {path}: {exc}") from exc
        if not isinstance(parsed, dict):
            raise FacilitatorUnavailable(f"non-object JSON body from {path}")
        return parsed

    def probe(self) -> Dict[str, Any]:
        """Check that the facilitator is reachable; never raises.

        Used by ``/healthz`` so an operator can see whether the configured
        facilitator answers, without making the health endpoint depend on it.
        """
        request = urllib.request.Request(f"{self._url}/supported", method="GET")
        try:
            with urllib.request.urlopen(request, timeout=min(self._timeout, 5.0)) as resp:
                raw = resp.read(256 * 1024)
            parsed = json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return {"reachable": False, "error": f"HTTP {exc.code}"}
        except Exception as exc:  # noqa: BLE001 - health must never explode
            return {"reachable": False, "error": f"{type(exc).__name__}: {exc}"}
        kinds = parsed.get("kinds") if isinstance(parsed, dict) else None
        networks = []
        if isinstance(kinds, list):
            networks = sorted(
                {
                    str(k.get("network"))
                    for k in kinds
                    if isinstance(k, dict) and k.get("network")
                }
            )
        return {
            "reachable": True,
            "supportsNetwork": self._network in networks,
            "networks": networks,
        }


# --------------------------------------------------------------------------- #
# Factory
# --------------------------------------------------------------------------- #


def mock_transaction(nonce: str) -> str:
    """Deterministic fake 32-byte transaction hash for the mock verifier.

    The mock verifier never touches a chain, so there is no real transaction.
    Clients still expect a well-formed ``0x<64 hex>`` hash, so we derive one
    from the proof nonce.
    """
    return "0x" + hashlib.sha256(("x402-mock:" + nonce).encode("utf-8")).hexdigest()


class AutoVerifier:
    """``--verifier auto``: prefer the facilitator, never silently fall back.

    * The facilitator is probed at start-up.  If it answers, every payment is
      verified by the facilitator.
    * If the facilitator is unreachable at start-up *and*
      ``--allow-insecure-mock-public`` was given, the verifier degrades to the
      mock verifier and says so loudly (in the log, in ``/healthz`` and in the
      402 challenge).  Without that flag the service refuses to start: an
      unpaid service must not masquerade as a paid one.
    * If the facilitator becomes unreachable at run time, the same rule applies
      -- mock fallback only with the explicit opt-in flag.
    """

    mode = "auto"

    def __init__(
        self,
        facilitator: Any,
        mock: Any,
        *,
        allow_mock_fallback: bool = False,
    ) -> None:
        self._facilitator = facilitator
        self._mock = mock
        self._allow_mock_fallback = bool(allow_mock_fallback)
        self.effective_mode = "facilitator"
        self.fallback_reason: Optional[str] = None
        self._warned = False

    def verify(
        self, header_value: Optional[str], required_atomic: int, resource: str
    ) -> VerificationResult:
        result = self._facilitator.verify(header_value, required_atomic, resource)
        if result.ok:
            self.effective_mode = "facilitator"
            return result
        upstream = result.code in (CODE_UPSTREAM, CODE_FACILITATOR_UNAVAILABLE)
        if upstream and self._allow_mock_fallback:
            self.effective_mode = "mock"
            self.fallback_reason = result.message
            if not self._warned:
                self._warned = True
                print(
                    "[verify] WARNING: the payment facilitator is unreachable and "
                    "--allow-insecure-mock-public is set, so this instance is "
                    "falling back to the MOCK verifier: proofs are NOT payments.",
                    file=sys.stderr,
                    flush=True,
                )
            return self._mock.verify(header_value, required_atomic, resource)
        return result

    def probe(self) -> Dict[str, Any]:
        return self._facilitator.probe()


def build_verifier(
    mode: str,
    *,
    nonce_store: NonceStore,
    pay_to: str,
    network: str = BASE_NETWORK,
    asset: str = USDC_BASE_ADDRESS,
    facilitator_url: Optional[str] = None,
    timeout_seconds: float = 10.0,
    settle_after_verify: bool = False,
    description: str = "",
    allow_mock_fallback: bool = False,
) -> Any:
    """Build the configured verifier. Raises ValueError on bad configuration."""
    mode = (mode or "mock").strip().lower()
    if mode == "mock":
        return MockVerifier(nonce_store, network=network)
    if mode in ("facilitator", "auto"):
        if not facilitator_url:
            raise ValueError(
                f"{mode} mode requires --facilitator-url "
                "(e.g. https://facilitator.payai.network)"
            )
        facilitator = FacilitatorVerifier(
            facilitator_url=facilitator_url,
            pay_to=pay_to,
            network=network,
            asset=asset,
            nonce_store=nonce_store,
            timeout_seconds=timeout_seconds,
            settle_after_verify=settle_after_verify,
            description=description,
        )
        if mode == "facilitator":
            return facilitator
        # mode == "auto": probe the facilitator before accepting traffic.
        status = facilitator.probe()
        if not status.get("reachable"):
            reason = str(status.get("error") or "unreachable")
            if not allow_mock_fallback:
                raise ValueError(
                    "--verifier auto: the payment facilitator is not reachable "
                    f"({reason}). Refusing to start, because an unpaid mock "
                    "service must not masquerade as a paid one. Fix the "
                    "facilitator URL/network, or pass "
                    "--allow-insecure-mock-public to deliberately fall back to "
                    "the mock verifier."
                )
            print(
                "[verify] WARNING: --verifier auto found no reachable facilitator "
                f"({reason}); falling back to the MOCK verifier because "
                "--allow-insecure-mock-public is set. Proofs are NOT payments.",
                file=sys.stderr,
                flush=True,
            )
            return AutoVerifier(
                facilitator, MockVerifier(nonce_store, network=network),
                allow_mock_fallback=True,
            )
        return AutoVerifier(
            facilitator, MockVerifier(nonce_store, network=network),
            allow_mock_fallback=allow_mock_fallback,
        )
    raise ValueError(
        f"unknown verifier mode {mode!r}; expected 'mock', 'facilitator' or 'auto'"
    )


__all__ = [
    "AutoVerifier",
    "BASE_NETWORK",
    "CODE_AMOUNT",
    "CODE_FACILITATOR_UNAVAILABLE",
    "CODE_INVALID",
    "CODE_MISSING",
    "CODE_NETWORK",
    "CODE_PAYEE",
    "CODE_REPLAY",
    "CODE_UNSUPPORTED",
    "CODE_UPSTREAM",
    "DEFAULT_NONCE_TTL_SECONDS",
    "FacilitatorUnavailable",
    "FacilitatorVerifier",
    "MOCK_PAYER",
    "MOCK_PREFIX",
    "MockVerifier",
    "NonceStore",
    "PAYMENT_HEADER",
    "PAYMENT_HEADER_NAMES",
    "PLACEHOLDER_PAY_TO",
    "PaymentProof",
    "ProofParseError",
    "SPEC_ERROR_REASONS",
    "USDC_BASE_ADDRESS",
    "VerificationResult",
    "atomic_to_usd_str",
    "build_verifier",
    "get_payment_header",
    "mock_transaction",
    "normalize_facilitator_reason",
    "FACILITATOR_REASON_ALIASES",
    "parse_payment_proof",
    "usd_to_atomic",
]
