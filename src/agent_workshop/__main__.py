"""Module entrypoint for `python -m agent_workshop`."""

from __future__ import annotations

import sys

from agent_workshop.cli import main

if __name__ == "__main__":
    sys.exit(main())
