#!/usr/bin/env python3
"""Local acceptance test for the x402 gateway changes.

Covers:
  * the X-PAYMENT-RESPONSE header on a successful paid call,
  * the X-PAYMENT-RESPONSE header on a 402,
  * the 402 body shape (human-readable "error", machine code in "code",
    no mock keys in accepts[0].extra),
  * --require-pay-to failing closed,
  * --verifier auto against the REAL facilitator's /verify endpoint,
  * the config.json overlay (config file vs CLI flag precedence).
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))

import server as srv  # noqa: E402
import verify as payment  # noqa: E402

FAILURES: list[str] = []


def check(cond: bool, name: str, detail: str = "") -> None:
    print(f"[{'ok  ' if cond else 'FAIL'}] {name}" + (f"   <- {detail}" if detail else ""))
    if not cond:
        FAILURES.append(name)


def request(url, method="GET", body=None, headers=None, timeout=25):
    req = urllib.request.Request(
        url, data=body, method=method, headers=headers or {"User-Agent": "local-test/1.0"}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def start_gateway(args, port):
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    proc = subprocess.Popen(
        [sys.executable, str(HERE / "server.py"), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        cwd=str(HERE),
        env=env,
        text=True,
    )
    base = f"http://127.0.0.1:{port}"
    for _ in range(80):
        time.sleep(0.25)
        if proc.poll() is not None:
            break
        try:
            with urllib.request.urlopen(base + "/healthz", timeout=2):
                return proc, base
        except Exception:
            continue
    return proc, base


def stop(proc):
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


def decode(raw):
    return json.loads(base64.b64decode(raw + "=" * (-len(raw) % 4)).decode())


def start_stub_facilitator(tx_hash: str):
    """A local stand-in for the x402 facilitator.

    It answers ``POST /verify`` with ``isValid: true`` and ``POST /settle``
    with ``success: true`` plus the given transaction hash.  No chain is
    touched and no money moves -- this only proves that the gateway reports
    the facilitator's own transaction hash back to the client.
    """
    import http.server
    import threading

    state = {"settle_calls": 0, "verify_calls": 0, "stop": lambda: None}

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):  # noqa: D401 - silence the test output
            pass

        def _send(self, code, doc):
            body = json.dumps(doc).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            if self.path.rstrip("/") == "/supported":
                self._send(200, {"kinds": [{"x402Version": 1, "scheme": "exact",
                                            "network": "base"}]})
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length)
            try:
                doc = json.loads(raw)
            except ValueError:
                doc = {}
            if self.path.rstrip("/") == "/verify":
                state["verify_calls"] += 1
                payer = "0x" + "44" * 20
                self._send(200, {"isValid": True, "payer": payer})
            elif self.path.rstrip("/") == "/settle":
                state["settle_calls"] += 1
                self._send(200, {"success": True, "payer": "0x" + "44" * 20,
                                 "transaction": tx_hash, "network": "base"})
            else:
                self._send(404, {"error": "not found"})

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def shutdown():
        server.shutdown()
        server.server_close()

    state["stop"] = shutdown
    state["url"] = f"http://127.0.0.1:{server.server_address[1]}"
    return state


PAYLOAD = json.dumps(
    {"contentBase64": base64.b64encode(b"a,b\n1,2").decode(), "filename": "t.csv"}
).encode()


def main() -> int:
    port = 18731
    args = [
        "--host", "127.0.0.1",
        "--port", str(port),
        "--verifier", "mock",
        "--allow-insecure-mock-public",
        "--public-base-url", "https://47.85.56.25.sslip.io",
        "--state-dir", "",
    ]
    proc, base = start_gateway(args, port)
    try:
        # -- 1. healthz ---------------------------------------------------- #
        st, _, body = request(base + "/healthz")
        health = json.loads(body)
        check(st == 200, "healthz 200", str(st))
        check("readyForRealPayments" in health, "healthz has readyForRealPayments")
        check(health.get("readyForRealPayments") is False,
              "readyForRealPayments is false in mock mode", repr(health.get("readyForRealPayments")))
        check(health.get("verifier") == "mock", "healthz verifier == mock")
        check("tls" in health and health.get("tls") is False, "healthz tls == false")
        check(health.get("facilitator", {}).get("configured") is False,
              "healthz facilitator not configured")
        check(isinstance(health.get("notReadyBecause"), list),
              "healthz explains why it is not ready")

        # -- 2. 402 without payment --------------------------------------- #
        st, hdrs, body = request(base + "/v1/text/extract", "POST", PAYLOAD,
                                 {"Content-Type": "application/json"})
        check(st == 402, "unpaid POST -> 402", str(st))
        doc = json.loads(body)
        check(doc.get("x402Version") == 1, "402 x402Version == 1")
        check(isinstance(doc.get("error"), str) and doc.get("error") != "payment_required",
              "402 error is human-readable", repr(doc.get("error")))
        check(doc.get("code") == "payment_required",
              "402 machine code in 'code'", repr(doc.get("code")))
        extra = doc["accepts"][0].get("extra") or {}
        check(not [k for k in extra if "mock" in k.lower()],
              "402 accepts[0].extra has no mock keys", repr(list(extra)))
        check(extra.get("name") == "USDC" and str(extra.get("version")) == "2",
              "402 extra keeps the EIP-712 domain", repr(extra))
        raw = hdrs.get("X-PAYMENT-RESPONSE") or hdrs.get("x-payment-response")
        check(bool(raw), "402 carries X-PAYMENT-RESPONSE")
        if raw:
            s = decode(raw)
            check(s.get("success") is False, "402 settlement success == false", repr(s))
            check(s.get("transaction") == "", "402 settlement transaction is empty")
            check("errorReason" in s, "402 settlement carries errorReason", repr(s))
            check(bool(s.get("network")) and bool(s.get("payer")),
                  "402 settlement carries network and payer", repr(s))

        # -- 3. paid success ---------------------------------------------- #
        nonce = os.urandom(16).hex()
        st, hdrs, body = request(
            base + "/v1/text/extract", "POST", PAYLOAD,
            {"Content-Type": "application/json",
             "X-PAYMENT": f"x402-mock:20000:{nonce}"},
        )
        check(st == 200, "paid POST -> 200", str(st))
        raw = hdrs.get("X-PAYMENT-RESPONSE") or hdrs.get("x-payment-response")
        check(bool(raw), "200 carries X-PAYMENT-RESPONSE")
        if raw:
            s = decode(raw)
            check(s.get("success") is True, "200 settlement success == true", repr(s))
            import re
            check(bool(re.fullmatch(r"0x[0-9a-fA-F]{64}", s.get("transaction", ""))),
                  "200 settlement transaction is a 32-byte hash", repr(s.get("transaction")))
            check(bool(re.fullmatch(r"0x[0-9a-fA-F]{40}", s.get("payer", ""))),
                  "200 settlement payer is a 20-byte address", repr(s.get("payer")))
            check(s.get("network") == "base", "200 settlement network == base")

        # -- 4. replay ----------------------------------------------------- #
        st, _, _ = request(
            base + "/v1/text/extract", "POST", PAYLOAD,
            {"Content-Type": "application/json",
             "X-PAYMENT": f"x402-mock:20000:{nonce}"},
        )
        check(st == 402, "replayed proof -> 402", str(st))

        # -- 5. too-low amount --------------------------------------------- #
        st, _, _ = request(
            base + "/v1/text/extract", "POST", PAYLOAD,
            {"Content-Type": "application/json",
             "X-PAYMENT": f"x402-mock:100:{os.urandom(16).hex()}"},
        )
        check(st == 402, "underpayment -> 402", str(st))
    finally:
        stop(proc)

    # -- 6. --require-pay-to fails closed ---------------------------------- #
    port = 18732
    proc, base = start_gateway(
        ["--host", "127.0.0.1", "--port", str(port), "--verifier", "mock",
         "--allow-insecure-mock-public", "--require-pay-to", "--state-dir", ""],
        port,
    )
    try:
        st, _, body = request(base + "/v1/text/extract", "POST", PAYLOAD,
                              {"Content-Type": "application/json"})
        check(st == 503, "--require-pay-to blocks paid endpoints", str(st))
        doc = json.loads(body)
        check(doc.get("code") == "payment_disabled", "blocked reason code", repr(doc.get("code")))
    finally:
        stop(proc)

    # -- 6b. /.well-known/x402 discovery ------------------------------------ #
    port = 18733
    proc, base = start_gateway(
        ["--host", "127.0.0.1", "--port", str(port), "--verifier", "mock",
         "--allow-insecure-mock-public", "--state-dir", "",
         "--public-base-url", "https://47.85.56.25.sslip.io", "--tls"],
        port,
    )
    try:
        st, _, body = request(base + "/.well-known/x402")
        check(st == 200, "GET /.well-known/x402 -> 200", str(st))
        disc = json.loads(body)
        items = disc.get("resources") or []
        check(len(items) == 3, "discovery lists 3 paid resources", str(len(items)))
        for item in items:
            check(item.get("resource", "").startswith("https://47.85.56.25.sslip.io/"),
                  "discovery resource uses the HTTPS origin", item.get("resource"))
            check(item.get("x402Version") == 1, "discovery x402Version == 1")
            check(item.get("scheme") == "exact", "discovery scheme == exact")
            check(item.get("network") == "base", "discovery network == base")
            check(item.get("type") == "http", "discovery type == http")
            check(item.get("mimeType") == "application/json", "discovery mimeType")
            check((item.get("extra") or {}).get("name") == "USDC",
                  "discovery extra.name == USDC")
            check(bool(re.fullmatch(r"[0-9]+", str(item.get("maxAmountRequired")))),
                  "discovery maxAmountRequired is an integer string")
        amounts = {i["resource"].split("/v1/")[-1]: i["maxAmountRequired"]
                   for i in items}
        check(amounts.get("invoice/parse") == "10000",
              "invoice/parse costs 10000 atomic", repr(amounts))
        # The discovery document must agree with the 402 challenge.
        st, _, body = request(base + "/v1/invoice/parse", "POST",
                              json.dumps({"text": "hello"}).encode(),
                              {"Content-Type": "application/json"})
        check(st == 402, "unpaid invoice/parse -> 402", str(st))
        accept = json.loads(body)["accepts"][0]
        check(accept.get("maxAmountRequired") == "10000",
              "402 maxAmountRequired matches discovery", repr(accept))
    finally:
        stop(proc)

    # -- 6c. unified contentBase64 input on all three endpoints ------------- #
    port = 18734
    proc, base = start_gateway(
        ["--host", "127.0.0.1", "--port", str(port), "--verifier", "mock",
         "--allow-insecure-mock-public", "--state-dir", ""],
        port,
    )
    try:
        def paid(path, payload_obj):
            nonce = os.urandom(16).hex()
            return request(base + path, "POST", json.dumps(payload_obj).encode(),
                           {"Content-Type": "application/json",
                            "X-PAYMENT": f"x402-mock:20000:{nonce}"})

        st, _, body = paid("/v1/text/extract", {
            "contentBase64": base64.b64encode(b"hello world").decode(),
            "filename": "notes.txt"})
        check(st == 200, "text/extract accepts contentBase64", str(st))

        st, _, body = paid("/v1/table/normalize", {
            "contentBase64": base64.b64encode(b"a,b\n1,2\n3,4").decode()})
        check(st == 200, "table/normalize accepts contentBase64", str(st))

        st, _, body = paid("/v1/invoice/parse", {
            "contentBase64": base64.b64encode(
                "Total: $1,234.56 USD from Acme Ltd on 2026-12-05".encode()).decode()})
        check(st == 200, "invoice/parse accepts contentBase64", str(st))

        # The convenience aliases still work.
        st, _, body = paid("/v1/invoice/parse", {"text": "Total: $12.00 USD"})
        check(st == 200, "invoice/parse still accepts 'text'", str(st))
        st, _, body = paid("/v1/table/normalize", {"csv": "a,b\n1,2"})
        check(st == 200, "table/normalize still accepts 'csv'", str(st))
    finally:
        stop(proc)

    # -- 7. config file overlay -------------------------------------------- #
    tmpdir = HERE / "state" / "_selftest"
    tmpdir.mkdir(parents=True, exist_ok=True)
    cfg_path = tmpdir / "config.json"
    (tmpdir / "empty-config.json").write_text("{}", encoding="utf-8")
    cfg_path.write_text(json.dumps({
        "payTo": "0xB6DF7913df4A11346dFDF13F10BC68974B4cca81",
        "verifier": "facilitator",
        "facilitatorUrl": "https://facilitator.payai.network",
        "tls": True,
    }), encoding="utf-8")
    cfg = srv.parse_args(["--config", str(cfg_path)])
    check(cfg.pay_to == "0xB6DF7913df4A11346dFDF13F10BC68974B4cca81",
          "config.json sets payTo", cfg.pay_to)
    check(cfg.verifier_mode == "facilitator", "config.json sets verifier")
    check(cfg.facilitator_url == "https://facilitator.payai.network",
          "config.json sets facilitatorUrl")
    check(cfg.tls is True, "config.json sets tls")
    check(cfg.pay_to_configured() is True, "pay_to_configured() true")
    # CLI is only a fallback: the config file is the runtime source of truth.
    cfg2 = srv.parse_args(["--config", str(cfg_path), "--verifier", "mock"])
    check(cfg2.verifier_mode == "facilitator",
          "config.json verifier wins over the CLI flag", cfg2.verifier_mode)
    cfg3 = srv.parse_args(["--config", str(cfg_path), "--pay-to",
                            "0x1111111111111111111111111111111111111111"])
    check(cfg3.pay_to == "0xB6DF7913df4A11346dFDF13F10BC68974B4cca81",
          "config.json payTo wins over the CLI flag", cfg3.pay_to)
    # A key the file does not set still comes from the CLI.
    cfg4 = srv.parse_args(["--config", str(cfg_path), "--port", "18999"])
    check(cfg4.port == 18999, "CLI still fills the gaps the file leaves", cfg4.port)
    # The env var is used when neither the file nor the CLI set the value.
    os.environ["X402_PAY_TO"] = "0x2222222222222222222222222222222222222222"
    try:
        cfg5 = srv.parse_args(["--config", str(cfg_path)])
        check(cfg5.pay_to == "0xB6DF7913df4A11346dFDF13F10BC68974B4cca81",
              "config.json payTo wins over X402_PAY_TO", cfg5.pay_to)
        cfg6 = srv.parse_args(["--config", str(HERE / "state" / "_selftest" /
                                              "empty-config.json")])
        check(cfg6.pay_to == "0x2222222222222222222222222222222222222222",
              "X402_PAY_TO is used when the file has no payTo", cfg6.pay_to)
    finally:
        os.environ.pop("X402_PAY_TO", None)

    # -- 8. --verifier auto against the REAL facilitator -------------------- #
    store = payment.NonceStore(path=None)
    try:
        auto = payment.build_verifier(
            "auto",
            nonce_store=store,
            pay_to="0xB6DF7913df4A11346dFDF13F10BC68974B4cca81",
            network="base",
            facilitator_url="https://facilitator.payai.network",
        )
        check(auto.effective_mode == "facilitator",
              "auto verifier picks the reachable facilitator", auto.effective_mode)
        # A structurally valid but bogus proof must be rejected by the REAL
        # facilitator -- and must not be accepted by the mock fallback.
        body = {
            "x402Version": 1,
            "scheme": "exact",
            "network": "base",
            "payload": {
                "signature": "0x" + "11" * 32 + "22" * 32,
                "authorization": {
                    "from": "0x" + "11" * 20,
                    "to": "0xB6DF7913df4A11346dFDF13F10BC68974B4cca81",
                    "value": "20000",
                    "validAfter": "1700000000",
                    "validBefore": "1800000000",
                    "nonce": "0x" + "33" * 32,
                },
            },
        }
        header = base64.b64encode(json.dumps(body).encode()).decode()
        result = auto.verify(header, 20000, "https://example.test/v1/text/extract")
        check(not result.ok, "facilitator rejects a bogus signature", result.message)
        check("invalid_exact_evm_signature" in result.message,
              "facilitator invalidReason surfaces", result.message)
        check(result.code == payment.CODE_INVALID, "rejection code", result.code)
    except Exception as exc:  # noqa: BLE001
        check(False, "auto verifier against the real facilitator", f"{type(exc).__name__}: {exc}")

    # -- 9. auto refuses to start when the facilitator is down -------------- #
    try:
        payment.build_verifier(
            "auto",
            nonce_store=payment.NonceStore(path=None),
            pay_to="0xB6DF7913df4A11346dFDF13F10BC68974B4cca81",
            network="base",
            facilitator_url="https://127.0.0.1:9/facilitator",
        )
        check(False, "auto refuses to start with an unreachable facilitator")
    except ValueError as exc:
        check("not reachable" in str(exc) or "unreachable" in str(exc),
              "auto refuses to start with an unreachable facilitator", str(exc)[:120])

    # -- 10. §9 error-code normalization ------------------------------------ #
    normalize = payment.normalize_facilitator_reason
    check(normalize("invalid_exact_evm_signature") ==
          "invalid_exact_evm_payload_signature",
          "invalid_exact_evm_signature -> invalid_exact_evm_payload_signature",
          normalize("invalid_exact_evm_signature"))
    check(normalize("invalid_exact_evm_payload_signature") ==
          "invalid_exact_evm_payload_signature",
          "the spec spelling is kept as is")
    check(normalize("insufficient_funds") == "insufficient_funds",
          "insufficient_funds is kept as is")
    check(normalize("invalid_exact_evm_recipient_mismatch") ==
          "invalid_exact_evm_payload_recipient_mismatch",
          "recipient mismatch is normalized")
    check(normalize("totally_made_up") == "unexpected_verify_error",
          "unknown reasons become unexpected_verify_error",
          normalize("totally_made_up"))
    check(normalize("", phase="settle") == "unexpected_settle_error",
          "an empty settle reason becomes unexpected_settle_error")
    for reason in payment.SPEC_ERROR_REASONS:
        check(normalize(reason) == reason, f"§9 code {reason} is stable")

    # -- 11. facilitator mode: wrong signature -> 402 (read-only) ------------ #
    # Nothing is settled here: the facilitator rejects the bogus signature
    # before any transfer happens.
    bogus_payload = {
        "x402Version": 1,
        "scheme": "exact",
        "network": "base",
        "payload": {
            "signature": "0x" + "11" * 32 + "22" * 32,
            "authorization": {
                "from": "0x" + "11" * 20,
                "to": "0xB6DF7913df4A11346dFDF13F10BC68974B4cca81",
                "value": "20000",
                "validAfter": "1700000000",
                "validBefore": "1800000000",
                "nonce": "0x" + "33" * 32,
            },
        },
    }
    bogus_header = base64.b64encode(json.dumps(bogus_payload).encode()).decode()
    port = 18735
    proc, base = start_gateway(
        ["--host", "127.0.0.1", "--port", str(port), "--verifier", "facilitator",
         "--facilitator-url", "https://facilitator.payai.network",
         "--pay-to", "0xB6DF7913df4A11346dFDF13F10BC68974B4cca81",
         "--public-base-url", "https://47.85.56.25.sslip.io", "--tls",
         "--require-pay-to", "--state-dir", ""],
        port,
    )
    try:
        st, _, body = request(base + "/healthz")
        health = json.loads(body)
        check(st == 200 and health.get("verifier") == "facilitator",
              "facilitator mode: healthz verifier == facilitator",
              repr(health.get("verifier")))
        check(health.get("readyForRealPayments") is True,
              "facilitator mode: readyForRealPayments is true",
              repr(health.get("readyForRealPayments")))
        check(health.get("facilitator", {}).get("reachable") is True,
              "facilitator mode: /healthz reports the facilitator reachable",
              repr(health.get("facilitator")))

        st, hdrs, body = request(
            base + "/v1/text/extract", "POST", PAYLOAD,
            {"Content-Type": "application/json", "X-PAYMENT": bogus_header},
        )
        check(st == 402, "wrong signature -> 402", str(st))
        raw = hdrs.get("X-PAYMENT-RESPONSE") or hdrs.get("x-payment-response")
        check(bool(raw), "wrong signature: 402 carries X-PAYMENT-RESPONSE")
        if raw:
            s = decode(raw)
            check(s.get("success") is False, "wrong signature: success == false", repr(s))
            check(s.get("errorReason") == "invalid_exact_evm_payload_signature",
                  "wrong signature: errorReason is the §9 signature code",
                  repr(s.get("errorReason")))
            check(s.get("transaction") == "", "wrong signature: no transaction", repr(s))
            check(bool(re.fullmatch(r"0x[0-9a-fA-F]{40}", s.get("payer", ""))),
                  "wrong signature: payer is the claimed payer address", repr(s.get("payer")))
        doc = json.loads(body)
        check(doc.get("code") == payment.CODE_INVALID,
              "wrong signature: 402 body code", repr(doc.get("code")))
        check(not any(k in (doc.get("accepts", [{}])[0].get("extra") or {})
                      for k in ("mockHeaderFormat", "mockWarning")),
              "wrong signature: no mock fields in the challenge")
    except Exception as exc:  # noqa: BLE001
        check(False, "facilitator mode self-test", f"{type(exc).__name__}: {exc}")
    finally:
        stop(proc)

    # -- 12. facilitator unreachable -> 503 (fail closed, never mock) -------- #
    port = 18736
    proc, base = start_gateway(
        ["--host", "127.0.0.1", "--port", str(port), "--verifier", "facilitator",
         "--facilitator-url", "https://127.0.0.1:9/facilitator",
         "--pay-to", "0xB6DF7913df4A11346dFDF13F10BC68974B4cca81",
         "--require-pay-to", "--state-dir", ""],
        port,
    )
    try:
        st, hdrs, body = request(
            base + "/v1/text/extract", "POST", PAYLOAD,
            {"Content-Type": "application/json", "X-PAYMENT": bogus_header},
        )
        check(st == 503, "unreachable facilitator -> 503", str(st))
        doc = json.loads(body)
        check(doc.get("code") == payment.CODE_FACILITATOR_UNAVAILABLE,
              "unreachable facilitator: error code", repr(doc.get("code")))
        check("result" not in doc and "text" not in doc,
              "unreachable facilitator: no paid content is served", list(doc))
        raw = hdrs.get("X-PAYMENT-RESPONSE") or hdrs.get("x-payment-response")
        if raw:
            s = decode(raw)
            check(s.get("success") is not True,
                  "unreachable facilitator: no successful settlement", repr(s))
        # The mock verifier must never take over: a mock proof must not buy
        # anything (it is rejected, and never served).
        st, _, _ = request(
            base + "/v1/text/extract", "POST", PAYLOAD,
            {"Content-Type": "application/json",
             "X-PAYMENT": f"x402-mock:20000:{os.urandom(16).hex()}"},
        )
        check(st != 200, "unreachable facilitator: a mock proof buys nothing",
              str(st))
    finally:
        stop(proc)

    # -- 13. a successful settlement reports the facilitator's tx hash ------ #
    # A stub facilitator stands in for PayAI so that the *success* path can be
    # proven without a wallet and without moving money.  The real chain is
    # never touched: the stub just answers /verify and /settle.
    stub_tx = "0x" + "ab" * 32
    stub = start_stub_facilitator(stub_tx)
    port = 18737
    proc, base = start_gateway(
        ["--host", "127.0.0.1", "--port", str(port), "--verifier", "facilitator",
         "--facilitator-url", stub["url"],
         "--pay-to", "0xB6DF7913df4A11346dFDF13F10BC68974B4cca81",
         "--settle-after-verify", "--require-pay-to", "--state-dir", ""],
        port,
    )
    try:
        good_payload = {
            "x402Version": 1,
            "scheme": "exact",
            "network": "base",
            "payload": {
                "signature": "0x" + "11" * 32 + "22" * 32,
                "authorization": {
                    "from": "0x" + "44" * 20,
                    "to": "0xB6DF7913df4A11346dFDF13F10BC68974B4cca81",
                    "value": "20000",
                    "validAfter": "1700000000",
                    "validBefore": "1800000000",
                    "nonce": "0x" + "55" * 32,
                },
            },
        }
        good_header = base64.b64encode(json.dumps(good_payload).encode()).decode()
        st, hdrs, body = request(
            base + "/v1/text/extract", "POST", PAYLOAD,
            {"Content-Type": "application/json", "X-PAYMENT": good_header},
        )
        check(st == 200, "settled request -> 200", str(st))
        raw = hdrs.get("X-PAYMENT-RESPONSE") or hdrs.get("x-payment-response")
        check(bool(raw), "settled request carries X-PAYMENT-RESPONSE")
        if raw:
            s = decode(raw)
            check(s.get("success") is True, "settlement: success == true", repr(s))
            check(s.get("transaction") == stub_tx,
                  "settlement: transaction is the facilitator's tx hash",
                  repr(s.get("transaction")))
            check(bool(re.fullmatch(r"0x[0-9a-fA-F]{64}", s.get("transaction", ""))),
                  "settlement: transaction is 0x + 64 hex", repr(s.get("transaction")))
            check(s.get("payer") == "0x" + "44" * 20,
                  "settlement: payer comes from the facilitator", repr(s.get("payer")))
            check(s.get("network") == "base", "settlement: network is base", repr(s.get("network")))
        check(stub["settle_calls"] >= 1, "the gateway really called /settle",
              str(stub["settle_calls"]))
    except Exception as exc:  # noqa: BLE001
        check(False, "settlement self-test", f"{type(exc).__name__}: {exc}")
    finally:
        stop(proc)
        stub["stop"]()

    print("-" * 60)
    if FAILURES:
        print(f"FAILED {len(FAILURES)}: {FAILURES}")
        return 1
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
