#!/usr/bin/env python3
"""Poll the Alibaba box until its Ekko terminal answers again.

Prints "BOX_UP" as soon as a websocket handshake succeeds, then exits 0.
Prints "BOX_STILL_DOWN" every interval otherwise and keeps going until it
is up (or the timeout elapses, exit 1).
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import box_shell  # noqa: E402


def main() -> int:
    deadline = time.time() + float(sys.argv[1] if len(sys.argv) > 1 else 1800)
    while time.time() < deadline:
        try:
            sock, _ = box_shell.ws_connect(
                f"ws://47.85.56.25:8648/api/hermes/terminal?token="
                f"{box_shell.access_token()}",
                timeout=20.0,
            )
            sock.close()
            print("BOX_UP", flush=True)
            return 0
        except Exception as exc:  # noqa: BLE001
            print(f"BOX_STILL_DOWN {type(exc).__name__}", flush=True)
        time.sleep(20)
    print("BOX_TIMEOUT", flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
