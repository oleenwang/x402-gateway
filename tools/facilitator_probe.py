#!/usr/bin/env python3
"""Probe x402 facilitator endpoints to learn their real request/response schema.

No money is moved: every payload uses a fake signature, so /verify and even
/settle can only ever fail the signature check.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "https://facilitator.payai.network"

FAKE_SIG = "0x" + "11" * 32 + "22" * 32
FAKE_FROM = "0x" + "11" * 20
FAKE_TO = "0x" + "22" * 20
NONCE = "0x" + "33" * 32

PAYLOAD_V1 = {
    "x402Version": 1,
    "scheme": "exact",
    "network": "base",
    "payload": {
        "signature": FAKE_SIG,
        "authorization": {
            "from": FAKE_FROM,
            "to": FAKE_TO,
            "value": "1000",
            "validAfter": "1700000000",
            "validBefore": "1800000000",
            "nonce": NONCE,
        },
    },
}

REQUIREMENTS_V1 = {
    "scheme": "exact",
    "network": "base",
    "maxAmountRequired": "1000",
    "resource": "https://47.85.56.25.sslip.io/v1/invoice/parse",
    "description": "probe",
    "mimeType": "application/json",
    "payTo": FAKE_TO,
    "maxTimeoutSeconds": 60,
    "asset": "0x833589fCD6eDb6E08f4c7C32D4f71b54bda02913",
    "extra": {"name": "USDC", "version": "2"},
}


def call(path: str, body: dict, headers: dict | None = None) -> None:
    url = BASE.rstrip("/") + path
    data = json.dumps(body).encode()
    hdrs = {"Content-Type": "application/json"}
    hdrs.update(headers or {})
    req = urllib.request.Request(url, data=data, method="POST", headers=hdrs)
    print("=" * 70)
    print("POST", url)
    print("BODY:", json.dumps(body)[:600])
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            print("HTTP", resp.status)
            print("BODY:", resp.read().decode("utf-8", "replace")[:1500])
    except urllib.error.HTTPError as exc:
        print("HTTP", exc.code)
        print("BODY:", exc.read().decode("utf-8", "replace")[:1500])
    except Exception as exc:  # noqa: BLE001
        print("ERROR:", type(exc).__name__, exc)


def get(path: str) -> None:
    url = BASE.rstrip("/") + path
    print("=" * 70)
    print("GET", url)
    try:
        with urllib.request.urlopen(url, timeout=30) as resp:
            print("HTTP", resp.status)
            print("BODY:", resp.read().decode("utf-8", "replace")[:1200])
    except urllib.error.HTTPError as exc:
        print("HTTP", exc.code)
        print("BODY:", exc.read().decode("utf-8", "replace")[:1200])
    except Exception as exc:  # noqa: BLE001
        print("ERROR:", type(exc).__name__, exc)


get("/supported")
call("/verify", {"paymentPayload": PAYLOAD_V1, "paymentRequirements": REQUIREMENTS_V1})
call(
    "/verify",
    {
        "x402Version": 1,
        "paymentPayload": PAYLOAD_V1,
        "paymentRequirements": REQUIREMENTS_V1,
        "facilitator": {
            "url": BASE,
            "verify": "/verify",
            "settle": "/settle",
            "maxAmountRequired": "1000",
            "maxTimeoutSeconds": 60,
        },
    },
)
call("/verify", {"paymentPayload": PAYLOAD_V1})
call("/verify", {})
# Dry settle attempt: the signature is fake, so no funds can move.
call("/settle", {"paymentPayload": PAYLOAD_V1, "paymentRequirements": REQUIREMENTS_V1})
