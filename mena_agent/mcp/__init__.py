"""Zero-dependency MCP (Model Context Protocol) stdio server for mena-agent (Stage 3).

Exposes the 8 verified read-only TON blockchain analytics tools (and optionally the 5
local SQLite Shadow Mode paper-trading journal tools) over JSON-RPC 2.0 stdin/stdout.
Zero blockchain write tools exist at this layer.
"""

from .server import McpServer, SERVER_NAME, SERVER_VERSION

__all__ = ["McpServer", "SERVER_NAME", "SERVER_VERSION"]
