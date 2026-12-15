"""CLI entry point for the mena-agent MCP stdio server.

Usage:
    python -m mena_agent.mcp                      # 8 read-only TON tools + 5 local Shadow Mode journal tools
    python -m mena_agent.mcp --readonly-only      # strictly the 8 read-only TON tools (no journal)
    python -m mena_agent.mcp --journal-db PATH    # custom SQLite path for paper journal
"""

from __future__ import annotations

import argparse
from pathlib import Path

from dotenv import load_dotenv

from mena_agent.journal import DEFAULT_PATH as DEFAULT_JOURNAL_PATH

from .server import McpServer

_ROOT = Path(__file__).resolve().parents[2]


def main(argv: list[str] | None = None) -> None:
    load_dotenv(_ROOT / ".env")
    ap = argparse.ArgumentParser(description="mena-agent MCP stdio server (read-only TON + optional Shadow Mode journal)")
    ap.add_argument("--readonly-only", action="store_true", help="Expose only the 8 read-only TON tools (disable paper journal)")
    ap.add_argument("--journal-db", default=str(DEFAULT_JOURNAL_PATH), help="SQLite path for the local paper-trading journal")
    args = ap.parse_args(argv)
    with McpServer(include_journal=not args.readonly_only, journal_path=args.journal_db) as server:
        server.serve()


if __name__ == "__main__":
    main()
