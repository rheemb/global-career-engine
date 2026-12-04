"""``python -m src.ui`` launcher (delegates to :mod:`src.ui.server`)."""

from __future__ import annotations

import sys

from .server import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
