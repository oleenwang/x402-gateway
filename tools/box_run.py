#!/usr/bin/env python3
"""Run a local shell script on the Alibaba box without quoting problems.

Usage:
    python box_run.py script.sh [args...]

The script is base64-encoded locally and decoded on the box, so arbitrary
shell quoting survives the trip.  The remote script runs as root via the
Ekko Studio hermes terminal WebSocket (see box_shell.py).
"""

from __future__ import annotations

import base64
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import box_shell  # noqa: E402


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: box_run.py <script.sh> [args...]", file=sys.stderr)
        return 2
    script_path = Path(sys.argv[1])
    blob = base64.b64encode(script_path.read_bytes()).decode()
    remote = "/tmp/box_run.sh"
    cmd = (
        f"echo {blob} | base64 -d > {remote} && chmod +x {remote} && "
        f"bash {remote} 2>&1; echo __EXIT__$?"
    )
    out = box_shell.run(cmd, timeout=600)
    sys.stdout.write(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
