"""Offline sandbox: deliver the existing signed receipt, without interpreting it."""

import os
from pathlib import Path
import shutil
import sys


def main() -> int:
    source = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot")) / "PREDICTED.json"
    destination = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output")) / "PREDICTED.json"
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
    except OSError as exc:
        print(f"Receipt copy failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
