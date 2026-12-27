"""Sandbox entrypoint for predicted-forex-week-01.

Runs network-isolated with no secrets. Its only job is to copy the
bind-by-receipt file PREDICTED.json from /bot to /output byte-identically,
so the grader can verify it twice. The live trading bot is bot.py,
which runs on the entrant's own machine against api.predicted.gg.
"""

import os
import sys


def main() -> int:
    src = "/bot/PREDICTED.json"
    dst = "/output/PREDICTED.json"
    if not os.path.isfile(src):
        print(f"missing {src}", file=sys.stderr)
        return 1
    with open(src, "rb") as fh:
        data = fh.read()
    # Write only inside the output directory; never remove the directory
    # itself (in the grader it is a root-owned mount point).
    os.makedirs("/output", exist_ok=True)
    with open(dst, "wb") as fh:
        fh.write(data)
    try:
        os.chmod(dst, 0o644)
    except OSError:
        pass
    print(f"copied {len(data)} bytes to {dst}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
