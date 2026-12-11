"""dbops-mcp-agent: safe database operations exposed as MCP tools.

Read-only by default. The one write tool is disabled unless an operator
explicitly enables it *and* the caller presents an approval token.
"""

__version__ = "0.1.0"
__all__ = ["__version__"]
