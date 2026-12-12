"""Module entry point for ``python -m magisbot`` and frozen executables."""

from __future__ import annotations

import sys

from magisbot.cli import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
