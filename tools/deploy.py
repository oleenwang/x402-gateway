#!/usr/bin/env python3
"""Deploy helper: push the gateway files to the Alibaba box and run commands.

Uses the Ekko Studio HTTP file API (PUT /api/studio/files/write) for the file
transfer and the hermes terminal WebSocket for shell commands.  Standard
library only.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import box_shell  # noqa: E402

BASE = "http://47.85.56.25:8648"
ROOT = Path(__file__).resolve().parents[1]


def token() -> str:
    return box_shell.access_token()


def api(method: str, path: str, body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token()}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read()
            return resp.status, raw.decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def upload(local: Path, remote: str) -> None:
    content = local.read_text(encoding="utf-8")
    status, body = api(
        "PUT",
        "/api/studio/files/write",
        {"path": remote, "content": content, "createOnly": False},
    )
    print(f"upload {local.name} -> {remote}: HTTP {status} {body[:200]}")


def run(command: str) -> str:
    return box_shell.run(command)


def write_remote(local: Path, remote: str) -> None:
    """Write an arbitrary file to the box via base64 through the shell."""
    import base64

    blob = base64.b64encode(local.read_bytes()).decode()
    cmd = f"echo {blob} | base64 -d > {remote} && chmod 644 {remote} && ls -l {remote}"
    print(run(cmd))


def main() -> int:
    import argparse

    p = argparse.ArgumentParser()
    p.add_argument("--upload", action="store_true")
    p.add_argument("--run", action="append", default=[])
    p.add_argument("--mkdir", action="store_true")
    p.add_argument("--write-remote", nargs=2, action="append", default=[],
                   metavar=("LOCAL", "REMOTE"))
    args = p.parse_args()

    dest = "gateway-x402"
    remote_dir = "/root/.hermes/gateway-x402"
    if args.mkdir:
        print("mkdir:", api("POST", "/api/studio/files/mkdir", {"path": dest}))
    if args.upload:
        for name in ("server.py", "verify.py", "processors.py", "selftest.py"):
            upload(ROOT / name, f"{dest}/{name}")
    for local, remote in args.write_remote:
        write_remote(Path(local), remote)
    for cmd in args.run:
        print(f"===== $ {cmd}")
        print(run(cmd))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
