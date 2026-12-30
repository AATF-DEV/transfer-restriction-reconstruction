#!/usr/bin/env python3
"""Thin CLI entrypoint for single-query historical transfer-capacity reconstruction."""

from __future__ import annotations

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from transfer_restriction_reconstruction.cli import explain_main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(explain_main())
