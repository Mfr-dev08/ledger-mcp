"""Entrypoint for the accounting MCP server.

Claude Desktop starts this file with ``--db PATH`` when you run from source, and talks
to it over standard input and output. The tools are in ``ledger_mcp/server.py``.
"""

from ledger_mcp.server import main

if __name__ == "__main__":
    raise SystemExit(main())
