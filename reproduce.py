#!/usr/bin/env python3
"""Thin CLI entrypoint for offline benchmark reproduction and verification."""

from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent
_SRC = _ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from transfer_restriction_reconstruction.cli import reproduce_main  # noqa: E402

if __name__ == "__main__":
    argv = list(sys.argv[1:])
    skip_defaults = any(a in ("-h", "--help", "--version") for a in argv)
    if not skip_defaults:
        has_out_dir = any(a == "--out-dir" or a.startswith("--out-dir=") for a in argv)
        has_tests_dir = any(a == "--tests-dir" or a.startswith("--tests-dir=") for a in argv)
        has_no_tests = "--no-tests" in argv
        if not has_out_dir:
            argv.extend(["--out-dir", str(_ROOT / "results")])
        if not has_tests_dir and not has_no_tests:
            argv.extend(["--tests-dir", str(_ROOT / "tests")])
    raise SystemExit(reproduce_main(argv))
