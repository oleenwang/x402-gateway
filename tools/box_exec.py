#!/usr/bin/env python3
"""Upload a shell script to the box and run it there.

Usage:
    python tools/box_exec.py tools/selftest.sh
"""

from __future__ import annotations

import base64
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import box_shell  # noqa: E402

REMOTE = "/root/.hermes/gateway-x402/_uploaded_script.sh"


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    src = Path(sys.argv[1]).resolve()
    payload = base64.b64encode(src.read_bytes()).decode("ascii")
    timeout = float(sys.argv[2]) if len(sys.argv) > 2 else 240.0
    command = (
        f"printf %s {payload} | base64 -d > {REMOTE} && bash {REMOTE}"
    )
    sys.stdout.write(box_shell.run(command, timeout=timeout))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
