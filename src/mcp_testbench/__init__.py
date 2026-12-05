"""mcp-testbench: conformance and contract testing for MCP servers."""

from .client import HTTPClient, MCPClient, MCPError, SSEClient, parse_headers
from .diff import Change, diff_snapshots, has_breaking
from .lint import LintFinding, has_lint_errors, lint_schema
from .replay import replay_calls, replay_file
from .schema import fetch_schema, load_definition, normalize_schema

__version__ = "0.3.1"
__all__ = [
    "HTTPClient",
    "MCPClient",
    "MCPError",
    "SSEClient",
    "parse_headers",
    "Change",
    "diff_snapshots",
    "has_breaking",
    "LintFinding",
    "has_lint_errors",
    "lint_schema",
    "replay_calls",
    "replay_file",
    "fetch_schema",
    "load_definition",
    "normalize_schema",
    "__version__",
]
