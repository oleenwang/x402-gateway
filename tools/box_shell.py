#!/usr/bin/env python3
"""Minimal WebSocket client for the Ekko Studio / hermes terminal endpoint.

Usage:
    python box_shell.py "<shell command>"

Connects to ws://HOST:8648/api/hermes/terminal?token=TOKEN, sends the command
plus a unique sentinel, and prints everything received until the sentinel is
seen (or a timeout expires).  Standard library only.
"""

from __future__ import annotations

import base64
import json
import os
import re
import socket
import struct
import sys
import time
import urllib.parse
from pathlib import Path

TOKENS = Path(__file__).resolve().parents[3] / "collab" / ".tokens.json"
BASE = "http://47.85.56.25:8648"


def access_token() -> str:
    data = json.loads(TOKENS.read_text(encoding="utf-8-sig"))
    return data["alibaba"]["access_token"]


def ws_connect(url: str, timeout: float = 20.0) -> socket.socket:
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname
    port = parts.port or 80
    path = parts.path + ("?" + parts.query if parts.query else "")
    sock = socket.create_connection((host, port), timeout=timeout)
    key = base64.b64encode(os.urandom(16)).decode()
    req = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n\r\n"
    )
    sock.sendall(req.encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            raise RuntimeError("connection closed during handshake")
        buf += chunk
    head, _, rest = buf.partition(b"\r\n\r\n")
    if b"101" not in head.split(b"\r\n")[0]:
        raise RuntimeError("handshake failed: " + head.decode("utf-8", "replace")[:400])
    return sock, rest


def ws_send(sock: socket.socket, payload: bytes) -> None:
    header = bytearray([0x81])
    mask = os.urandom(4)
    length = len(payload)
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header += struct.pack(">H", length)
    else:
        header.append(0x80 | 127)
        header += struct.pack(">Q", length)
    header += mask
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    sock.sendall(bytes(header) + masked)


def ws_recv(sock: socket.socket, buf: bytes, timeout: float) -> tuple[bytes, bytes]:
    sock.settimeout(timeout)
    while True:
        # try to parse a frame out of buf
        if len(buf) >= 2:
            b1, b2 = buf[0], buf[1]
            length = b2 & 0x7F
            offset = 2
            if length == 126:
                if len(buf) < 4:
                    length = None
                else:
                    length = struct.unpack(">H", buf[2:4])[0]
                    offset = 4
            elif length == 127:
                if len(buf) < 10:
                    length = None
                else:
                    length = struct.unpack(">Q", buf[2:10])[0]
                    offset = 10
            if length is not None:
                masked = bool(b2 & 0x80)
                mask_off = offset
                if masked:
                    offset += 4
                if len(buf) >= offset + length:
                    data = buf[offset:offset + length]
                    if masked:
                        mask = buf[mask_off:mask_off + 4]
                        data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
                    rest = buf[offset + length:]
                    opcode = b1 & 0x0F
                    return opcode, data, rest
        chunk = sock.recv(65536)
        if not chunk:
            raise RuntimeError("connection closed")
        buf += chunk


def run(command: str, timeout: float = 90.0) -> str:
    """Run one shell command on the box and return its output as text."""
    token = access_token()
    url = f"ws://47.85.56.25:8648/api/hermes/terminal?token={urllib.parse.quote(token)}"
    sock, rest = ws_connect(url)
    sentinel = "DSHDONE42"
    time.sleep(0.6)
    ws_send(sock, (command + f"\nprintf 'DSHDONE%s\\n' 42\n").encode())
    out = bytearray(rest)
    collected = bytearray()
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            opcode, data, rest = ws_recv(sock, out, 10)
        except socket.timeout:
            continue
        except OSError as exc:
            print(f"[ws error] {exc}", file=sys.stderr)
            break
        out = bytearray(rest)
        if opcode == 0x8:
            break
        collected += data
        if data and sentinel.encode() in data:
            break
    try:
        sock.close()
    except OSError:
        pass
    text = bytes(collected).decode("utf-8", "replace")
    text = text.replace(sentinel, "")
    text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text)
    text = text.replace("\r", "")
    return text


def main() -> int:
    command = sys.argv[1]
    text = run(command)
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
