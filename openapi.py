#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成网关的 OpenAPI 3.1 文档（含 x402 的 ``x-payment-info`` 扩展）。

为什么需要这个文件：
  x402 生态的目录（x402scan、Coinbase CDP Bazaar、AgentCash 等）靠**探测**
  ``/openapi.json`` 来判断一个 API 能不能收录。判据是：
    - 每个付费路由必须有 402 响应
    - 路由上要有 ``x-payment-info`` 扩展，声明价格/网络/资产/收款地址
    - 扩展里要有 ``outputSchema.input`` / ``outputSchema.output``
      （x402scan 的 ``SCHEMA_INPUT_MISSING`` / ``SCHEMA_OUTPUT_MISSING``）
  缺了这些，目录不会收录，接口就等于不存在。

本模块只做「文档生成」，不改动收费逻辑：价格、收款地址、网络都从
server.py 的 PRICE_RULES / runtime 状态里读，保证文档与实际一致。

x402 v2 形状（相对 v1 的变化）：
    - ``x-payment-info`` 用 ``price:{mode,currency,amount}`` + ``protocols:[{x402:{}}]``
    - ``maxAmountRequired`` 改名为 ``amount``
    - ``network`` 用 CAIP-2（``eip155:8453``）
    - ``extra`` 只带 EIP-712 域（``{"name": "USD Coin", "version": "2"}``）
"""
from __future__ import annotations

from typing import Any, Dict

#: USDC 在 Base 主网的合约地址（与 server.py 保持一致）
USDC_BASE = "0x833589fCD6eDb6E08f4c7C32D4f71b54bda02913"

#: Base 主网的 EIP-712 域。Circle 主网 USDC 的 token name 是 "USD Coin"
#: （Sepolia 才是 "USDC"）。签名域写错会导致每一笔付款都验不过。
EIP712_NAME = "USD Coin"
EIP712_VERSION = "2"

#: CAIP-2 网络名
CAIP2_BASE = "eip155:8453"

DOC_VERSION = "2.0.0"

#: 每个付费端点的说明与示例，供人和 agent 阅读
SUMMARIES: Dict[str, Dict[str, Any]] = {
    "/v1/text/extract": {
        "summary": "Extract clean text and document structure from a file",
        "description": (
            "Send a PDF, DOCX, PPTX, XLSX, CSV, TSV, JSON, MD or TXT file "
            "(base64 in `contentBase64`, or multipart, or a raw body with "
            "`?filename=`). Returns clean plain text, detected structure "
            "(headings/tables/key-value pairs), byte and page counts.\n\n"
            "Use this when an agent needs readable text out of a document "
            "without opening a PDF library."
        ),
        "example": {"contentBase64": "<base64 of the file bytes>", "filename": "report.pdf"},
        "responseExample": {
            "ok": True,
            "text": "Quarterly revenue grew 12% ...",
            "structure": {"headings": ["Quarterly report"], "tables": 1},
            "meta": {"filename": "report.pdf", "bytes": 48213, "pages": 4},
        },
        "outputSchema": {
            "type": "object",
            "required": ["ok", "text"],
            "properties": {
                "ok": {"type": "boolean", "description": "True when the document was processed."},
                "text": {"type": "string", "description": "Extracted plain text."},
                "structure": {
                    "type": "object",
                    "description": "Detected document structure.",
                    "properties": {
                        "headings": {"type": "array", "items": {"type": "string"}},
                        "tables": {"type": "integer"},
                        "keyValues": {"type": "object"},
                    },
                },
                "meta": {
                    "type": "object",
                    "properties": {
                        "filename": {"type": "string"},
                        "bytes": {"type": "integer"},
                        "pages": {"type": "integer"},
                    },
                },
            },
        },
    },
    "/v1/table/normalize": {
        "summary": "Normalize a messy CSV/TSV into consistent, typed rows",
        "description": (
            "Send CSV/TSV (base64 in `contentBase64`, or the `csv` field as "
            "plain text). The gateway unifies column names, de-duplicates "
            "headers, pads short rows, trims cells and infers a type per "
            "column (integer / number / date / text) with null rates.\n\n"
            "Use this when a spreadsheet export has ragged rows or repeated "
            "header lines and you need machine-usable records."
        ),
        # The example must match ``required`` (``contentBase64``): a prober
        # that follows the schema would otherwise send a field that does not
        # exist in the request.
        "example": {
            "contentBase64": "bmFtZTthbW91bnQKQWNtZTsxIDIzNCw1MAoKQWNtZTsxIDIzNCw1MApCZXRhOw==",
        },
        "responseExample": {
            "ok": True,
            "columns": [{"name": "name", "type": "text", "nullRate": 0.0},
                        {"name": "amount", "type": "number", "nullRate": 0.0}],
            "rows": [["Acme", 1234.5], ["Beta", None]],
            "meta": {"inputRows": 3, "outputRows": 2, "droppedDuplicateRows": 1},
        },
        "outputSchema": {
            "type": "object",
            "required": ["ok", "columns", "rows"],
            "properties": {
                "ok": {"type": "boolean"},
                "columns": {
                    "type": "array",
                    "description": "Normalized column definitions with inferred types.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "type": {"type": "string",
                                     "enum": ["text", "integer", "number", "date", "boolean"]},
                            "nullRate": {"type": "number"},
                        },
                    },
                },
                "rows": {
                    "type": "array",
                    "description": "Normalized rows, aligned to the column order.",
                    "items": {"type": "array", "items": {}},
                },
                "meta": {
                    "type": "object",
                    "properties": {
                        "inputRows": {"type": "integer"},
                        "outputRows": {"type": "integer"},
                        "droppedDuplicateRows": {"type": "integer"},
                    },
                },
            },
        },
    },
    "/v1/invoice/parse": {
        "summary": "Parse an invoice into structured fields",
        "description": (
            "Send an invoice document (text, PDF or base64). Returns vendor, "
            "invoice number, dates, currency, subtotal, tax, total, line "
            "items — plus a `confidence` map that marks fields the parser is "
            "unsure about, so a caller never gets a silently invented number."
        ),
        # Same rule as above: the example uses the primary field
        # ``contentBase64``, which is what ``required`` lists.
        "example": {
            "contentBase64": "SW52b2ljZSBJTlYtMjA0MSBmcm9tIEFjbWUgTHRkLCAyMDI2LTEyLTA1LCB0b3RhbCBcLDIzNC41NiBVU0Q=",
        },
        "responseExample": {
            "ok": True,
            "invoice": {"vendor": "Acme Ltd", "invoiceNumber": "INV-2041",
                        "date": "2026-12-05", "currency": "USD", "total": 1234.56},
            "confidence": {"vendor": 0.98, "total": 0.95},
        },
        "outputSchema": {
            "type": "object",
            "required": ["ok", "invoice"],
            "properties": {
                "ok": {"type": "boolean"},
                "invoice": {
                    "type": "object",
                    "description": "Extracted invoice fields.",
                    "properties": {
                        "vendor": {"type": "string"},
                        "invoiceNumber": {"type": "string"},
                        "date": {"type": "string", "format": "date"},
                        "dueDate": {"type": "string", "format": "date"},
                        "currency": {"type": "string"},
                        "subtotal": {"type": "number"},
                        "tax": {"type": "number"},
                        "total": {"type": "number"},
                        "lineItems": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "description": {"type": "string"},
                                    "quantity": {"type": "number"},
                                    "unitPrice": {"type": "number"},
                                    "amount": {"type": "number"},
                                },
                            },
                        },
                    },
                },
                "confidence": {
                    "type": "object",
                    "description": "Per-field confidence in [0,1]; low values mean review.",
                    "additionalProperties": {"type": "number"},
                },
            },
        },
    },
}


def _usd_from_atomic(atomic: int) -> str:
    return f"{atomic / 1_000_000:.2f}"


def build_openapi(cfg: Any, runtime: Any, price_rules: Dict[str, Any],
                  request_schemas: Dict[str, Any],
                  base_url: str = "",
                  free_routes: tuple[str, ...] = ()) -> Dict[str, Any]:
    """组装 OpenAPI 3.1 文档。

    ``cfg`` 是运行配置（pay_to / network / asset / facilitator_url），
    ``base_url`` 是实际对外 origin —— 两者都与 /healthz 同源，
    保证文档里写的收款地址**就是实际收款地址**。
    """
    def c(name: str, default: Any = None) -> Any:
        return getattr(cfg, name, default)

    def r(name: str, default: Any = None) -> Any:
        return getattr(runtime, name, default)

    pay_to = c("pay_to") or ""
    network = CAIP2_BASE
    asset = c("asset") or USDC_BASE
    base_url = (base_url or "").rstrip("/")
    facilitator = c("facilitator_url") or r("facilitator_url", "") or ""

    paths: Dict[str, Any] = {}

    for endpoint, rule in price_rules.items():
        meta = SUMMARIES.get(endpoint, {})
        min_atomic = int(getattr(rule, "min_atomic", 0))
        schema = request_schemas.get(endpoint, {})
        fields = schema.get("fields", {})
        required = [k for k, v in fields.items() if v.get("required")]

        properties = {}
        for fname, fdef in fields.items():
            properties[fname] = {
                "type": fdef.get("type", "string"),
                "description": fdef.get("description", ""),
            }

        input_schema = {
            "type": "object",
            "properties": properties,
            "required": required,
        }
        output_schema = meta.get("outputSchema", {"type": "object"})

        request_body = {
            "required": True,
            "content": {
                "application/json": {
                    "schema": input_schema,
                    "example": meta.get("example", {}),
                },
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "properties": {"file": {"type": "string", "format": "binary"}},
                        "required": ["file"],
                    },
                },
            },
        }

        paths[endpoint] = {
            "post": {
                "operationId": endpoint.strip("/").replace("/", "_"),
                "summary": meta.get("summary", endpoint),
                "description": meta.get("description", ""),
                # x402 v2 的价格与协议声明。
                "price": {
                    "mode": "fixed",
                    "currency": "USD",
                    "amount": _usd_from_atomic(min_atomic),
                },
                "protocols": [{"x402": {}}],
                # x402 目录靠这个扩展识别付费路由
                "x-payment-info": {
                    # ``protocol`` 是旧消费者的写法，``protocols`` 是 x402scan
                    # 等目录要求的写法（数组）。两个都留着：谁都不会因此坏掉。
                    "protocol": "x402",
                    "protocols": [{"x402": {}}],
                    "version": 2,
                    "scheme": "exact",
                    "network": network,
                    "asset": asset,
                    "assetSymbol": "USDC",
                    "assetDecimals": 6,
                    "payTo": pay_to,
                    "amount": str(min_atomic),
                    "price": {
                        "mode": "fixed",
                        "currency": "USD",
                        "amount": _usd_from_atomic(min_atomic),
                    },
                    "maxTimeoutSeconds": int(getattr(rule, "max_timeout_seconds", 60) or 60),
                    "extra": {"name": EIP712_NAME, "version": EIP712_VERSION},
                    # 价格随规模分档的端点，把档位原样写出来，客户端
                    # 不必再猜。
                    "tiers": [
                        {
                            "maxRows": tier.max_rows,
                            "amount": str(tier.atomic),
                            "price": {
                                "mode": "fixed",
                                "currency": "USD",
                                "amount": _usd_from_atomic(tier.atomic),
                            },
                        }
                        for tier in (getattr(rule, "row_tiers", ()) or ())
                    ] or None,
                    # x402scan 要求 input/output 两段 schema，缺一即判为
                    # SCHEMA_INPUT_MISSING / SCHEMA_OUTPUT_MISSING。
                    "outputSchema": {
                        "input": input_schema,
                        "output": output_schema,
                    },
                },
                "requestBody": request_body,
                "responses": {
                    "200": {
                        "description": "Paid and processed successfully.",
                        "content": {"application/json": {
                            "schema": output_schema,
                            "example": meta.get("responseExample", {"ok": True})}},
                    },
                    "400": {"description": "Invalid input (bad base64, unsupported file type, "
                                           "empty document, body too large)."},
                    "402": {
                        "description": (
                            "Payment required. The body is a `PaymentRequired` document "
                            "(x402Version 2) listing the accepted scheme/network/asset/payTo/"
                            "amount and a `resource` object; the same document is also "
                            "base64-encoded in the `PAYMENT-REQUIRED` header. Retry the same "
                            "request with a valid `PAYMENT-SIGNATURE` header to be served; "
                            "the response then carries `PAYMENT-RESPONSE` with the settlement "
                            "transaction hash."
                        ),
                        "content": {"application/json": {
                            "example": {
                                "x402Version": 2,
                                "error": "PAYMENT-SIGNATURE header is required",
                                "resource": {
                                    "url": f"{base_url}{endpoint}",
                                    "description": meta.get("summary", endpoint),
                                    "mimeType": "application/json",
                                },
                                "accepts": [{
                                    "scheme": "exact",
                                    "network": network,
                                    "amount": str(min_atomic),
                                    "asset": asset,
                                    "payTo": pay_to,
                                    "maxTimeoutSeconds": 60,
                                    "extra": {"name": EIP712_NAME, "version": EIP712_VERSION},
                                }],
                                "extensions": {},
                            }}},
                    },
                    "503": {"description": "Payment verifier unreachable — the gateway fails "
                                           "closed instead of serving unpaid."},
                },
            }
        }

    # 免费端点也写进去，方便目录判断这是一个活的 API。
    # security: [] 明确声明「这条路由不需要任何鉴权/付费」——否则目录会
    # 把它当成付费路由去探测 402，然后判成 invalid。
    if "/v1/pricing" in free_routes:
        paths["/v1/pricing"] = {
            "get": {
                "operationId": "get_pricing",
                "summary": "Machine-readable price list",
                "security": [],
                "responses": {"200": {"description": "Prices per endpoint in USD and atomic units."}},
            }
        }
    if "/v1/demo" in free_routes:
        paths["/v1/demo"] = {
            "get": {
                "operationId": "get_demo",
                "summary": "Free demo of the invoice parser (truncated input, no payment)",
                "security": [],
                "parameters": [{"name": "text", "in": "query", "required": False,
                                "schema": {"type": "string"},
                                "description": ("Up to ~2,000 characters of invoice text. "
                                                "Omit it to parse a built-in sample invoice.")}],
                "responses": {"200": {"description": "Parsed result without payment."}},
            }
        }

    return {
        "openapi": "3.1.0",
        "info": {
            "title": "docsmith x402 document API",
            "version": DOC_VERSION,
            "description": (
                "Pay-per-call document APIs settled in USDC on Base over the "
                "x402 protocol (HTTP 402). No signup, no API key: the payment "
                "is the credential.\n\n"
                "Flow: POST a paid endpoint without a payment header → receive 402 "
                "with payment requirements → sign an EIP-3009 "
                "`TransferWithAuthorization` for the quoted amount → retry with "
                "`PAYMENT-SIGNATURE: <base64 JSON PaymentPayload>` → receive the result "
                "plus `PAYMENT-RESPONSE` carrying the settlement transaction "
                f"hash.\n\n`payTo` of record: `{pay_to}` on `{network}`."
            ),
            "x-guidance": (
                "Payment is optional per request but mandatory for a 200. A 402 body "
                "carries the amount, asset, payTo and the EIP-712 domain "
                f"(`name={EIP712_NAME}`, `version={EIP712_VERSION}`). Sign the "
                "EIP-3009 authorization over the Base mainnet USDC contract "
                f"`{asset}` and resend."
            ),
            "license": {"name": "MIT", "identifier": "MIT"},
            "contact": {
                "name": "docsmith",
                "url": "https://github.com/oleenwang/docsmith",
                "email": "support@docsmith.dev",
            },
        },
        "servers": [{"url": base_url or "http://127.0.0.1:8649",
                     "description": "public gateway"}],
        "x-x402": {
            "version": 2,
            "facilitator": facilitator,
            "discovery": f"{base_url}/.well-known/x402" if base_url else "/.well-known/x402",
            "payTo": pay_to,
            "network": network,
            "asset": asset,
        },
        "paths": paths,
    }


# --------------------------------------------------------------------------- #
# ARD manifest (Agentic Resource Discovery)
# --------------------------------------------------------------------------- #
#
# ARD is an IETF Internet-Draft (draft-jimenez-dawn-ard-initial-contact /
# draft-bu-dawn-ard-discovery), not RFC 9727.  There is no application form:
# registries crawl ``GET https://<domain>/.well-known/ard.json`` (and the
# ``ai-catalog.json`` alias) and read the manifest themselves.  One manifest
# therefore feeds several registries at once -- Neuronto, WellKnown HQ and
# the GitHub Agent Finder all read it.
#
# Hard rules we must respect:
#   * the file lives at the **domain root** -- ``/.well-known/ard.json``;
#   * ``host.identifier`` is a domain-anchored URN, conventionally
#     ``did:web:<domain>``;
#   * every entry ``identifier`` is a domain-anchored URN
#     ``urn:air:<FQDN>:<namespace>:<name>``;
#   * every entry carries **2-5** ``representativeQueries`` -- natural
#     language phrasings an agent might actually use;
#   * ``HEAD /`` should advertise ``Link: </.well-known/ard.json>; rel="ard"``;
#   * ``robots.txt`` should carry ``Agentmap: /.well-known/ard.json``.

ARD_SPEC_VERSION = "1.0"

# namespace + agent name per endpoint, plus the queries an agent would use.
ARD_ENTRIES: Dict[str, Dict[str, Any]] = {
    "/v1/text/extract": {
        "namespace": "api",
        "name": "document-extract",
        "displayName": "Extract text and structure from a document",
        "capabilities": ["DocumentParsing", "TextExtraction", "OCR"],
        "queries": [
            "extract the text from this PDF report",
            "read the text and metadata out of an invoice PDF",
            "parse this DOCX contract and give me plain text",
            "convert a scanned document into text",
        ],
        "tags": ["documents", "ocr", "parsing", "text-extraction", "pdf", "docx"],
    },
    "/v1/table/normalize": {
        "namespace": "api",
        "name": "table-normalize",
        "displayName": "Normalize a messy table into clean typed rows",
        "capabilities": ["TableParsing", "DataNormalization", "CSV"],
        "queries": [
            "clean up this messy CSV table for me",
            "normalize a JSON array of inconsistent records",
            "give this spreadsheet a consistent schema",
        ],
        "tags": ["tables", "csv", "normalization", "data-cleaning"],
    },
    "/v1/invoice/parse": {
        "namespace": "api",
        "name": "invoice-parse",
        "displayName": "Parse an invoice into structured fields",
        "capabilities": ["InvoiceParsing", "DataExtraction"],
        "queries": [
            "parse this invoice and extract the line items",
            "pull the invoice number, date and total from this PDF",
            "read the vendor and tax from an invoice document",
        ],
        "tags": ["invoice", "parsing", "extraction", "documents"],
    },
}


def build_ard_manifest(
    cfg: Any,
    price_rules: Dict[str, Any],
    base_url: str = "",
) -> Dict[str, Any]:
    """Build the ARD manifest for the gateway.

    ``base_url`` must be the public origin (e.g. ``https://47.85.56.25.sslip.io``)
    because ARD identifiers are anchored to the **domain**, and registries
    compare the manifest host against the origin they crawled.
    """
    origin = (base_url or "").rstrip("/")
    domain = origin.split("://", 1)[-1] if origin else "localhost"
    network = getattr(cfg, "network", "base")

    entries = []
    for path, meta in ARD_ENTRIES.items():
        rule = price_rules.get(path)
        if rule is None:
            continue
        amount = getattr(rule, "min_atomic", 0) or 0
        price = f"{amount / 1_000_000:.2f}"
        summary = SUMMARIES.get(path, {}).get("summary", meta["displayName"])
        entries.append(
            {
                "identifier": f"urn:air:{domain}:{meta['namespace']}:{meta['name']}",
                "displayName": meta["displayName"],
                "type": "application/json",
                "url": f"{origin}{path}",
                "description": (
                    f"{summary}. Paid per call: {price} USDC on Base "
                    f"({CAIP2_BASE}) over the x402 protocol (HTTP 402). "
                    f"POST JSON; the 402 response carries the exact payment "
                    f"requirements (asset, payTo, EIP-712 domain)."
                ),
                "capabilities": list(meta["capabilities"]),
                "representativeQueries": list(meta["queries"]),
                "tags": list(meta["tags"]),
                "version": DOC_VERSION,
            }
        )

    return {
        "specVersion": ARD_SPEC_VERSION,
        "host": {
            "displayName": "docsmith x402 document API",
            "identifier": f"did:web:{domain}",
        },
        "entries": entries,
    }


ROBOTS_TXT = (
    "User-agent: *\n"
    "Allow: /\n"
    "Agentmap: /.well-known/ard.json\n"
)


def build_llms_txt(cfg: Any, price_rules: Dict[str, Any], base_url: str = "") -> str:
    """Build ``/llms.txt`` -- the plain-text manifest agents read first.

    Follows the llms.txt convention (https://llmstxt.org): an H1, a short
    summary, then one section per capability with Markdown links.
    """
    origin = (base_url or "").rstrip("/")
    pay_to = getattr(cfg, "pay_to", "") or ""
    lines = [
        "# docsmith x402 document API",
        "",
        "> Pay-per-call document APIs settled in USDC on Base over the x402 "
        "protocol (HTTP 402). No signup and no API key: the payment is the "
        "credential.",
        "",
        f"Payments settle in USDC on Base (`eip155:8453`) to `{pay_to}`. "
        "A paid endpoint answers `402 Payment Required` with the exact "
        "requirements; sign an EIP-3009 `TransferWithAuthorization` and "
        "resend with the `PAYMENT-SIGNATURE` header.",
        "",
        "## Endpoints",
        "",
    ]
    for path, rule in price_rules.items():
        amount = getattr(rule, "min_atomic", 0) or 0
        # A tiered rule (table pricing) has more than one price, so its own
        # human-readable price string is the honest one to publish.
        price = getattr(rule, "human", "") or f"{amount / 1_000_000:.2f}"
        summary = SUMMARIES.get(path, {}).get("summary", "")
        lines.append(f"- [{path}]({origin}{path}): {summary} ({price})")
    lines += [
        "",
        "## Discovery",
        "",
        f"- [OpenAPI document]({origin}/openapi.json)",
        f"- [x402 discovery]({origin}/.well-known/x402)",
        f"- [ARD manifest]({origin}/.well-known/ard.json)",
        f"- [Price list]({origin}/v1/pricing)",
        f"- [Free demo]({origin}/v1/demo)",
        "",
    ]
    return "\n".join(lines)
