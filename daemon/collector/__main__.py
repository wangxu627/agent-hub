"""Module entrypoint for `python -m daemon.collector`."""

from __future__ import annotations

from .daemon_loop import main

if __name__ == "__main__":
    raise SystemExit(main())
