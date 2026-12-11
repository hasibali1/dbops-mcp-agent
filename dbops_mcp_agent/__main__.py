"""Entry point: `python -m dbops_mcp_agent [--demo]`."""

from __future__ import annotations

import argparse
import dataclasses
import sys

from . import __version__
from .config import Config
from .demo import run_demo
from .server import serve


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="dbops-mcp-agent",
        description="Safe database operations as MCP tools. Read-only by "
                    "default; demo mode (seeded SQLite) when no DSN is set.",
    )
    parser.add_argument("--demo", action="store_true",
                        help="exercise every tool against demo data and exit")
    parser.add_argument("--backend", choices=["demo", "postgres", "sqlserver"],
                        help="override DBOPS_BACKEND")
    parser.add_argument("--transport", choices=["auto", "jsonrpc"], default="auto",
                        help="auto = official mcp SDK if installed, else "
                             "built-in JSON-RPC stdio; jsonrpc forces the fallback")
    parser.add_argument("--version", action="version",
                        version=f"dbops-mcp-agent {__version__}")
    args = parser.parse_args(argv)

    if args.demo:
        return run_demo()

    config = Config.from_env()
    if args.backend:
        config = dataclasses.replace(config, backend=args.backend)
        if args.backend == "demo":
            config = dataclasses.replace(config, dsn=None)
    if args.transport == "jsonrpc":
        config = dataclasses.replace(config, force_jsonrpc=True)

    try:
        serve(config)
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
