"""Tests for the MCP server mode (``mcp-testbench serve``)."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from mcp_testbench.client import MCPClient
from mcp_testbench.lint import lint_schema
from mcp_testbench.schema import normalize_schema
from mcp_testbench.server import (
    call_tool,
    example_definition,
    handle_message,
    tool_definitions,
    validate_definition,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SAFE_NAMES = {"lint_definition", "diff_definitions", "validate_snapshot"}
LIVE_NAMES = {"inspect_server", "lint_server", "check_server"}

CLEAN_DEFINITION = {
    "tools": [
        {
            "name": "echo",
            "description": "Echo back the given text exactly as it was provided.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "maxLength": 1000},
                },
                "required": ["text"],
            },
            "outputSchema": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
        }
    ],
    "prompts": [],
    "resources": [],
}


def _serve_command(*extra):
    return [sys.executable, "-m", "mcp_testbench.server", *extra]


# -- registry / handshake ---------------------------------------------------


def test_tool_registry_safe_by_default():
    names = [t["name"] for t in tool_definitions()]
    assert names == ["lint_definition", "diff_definitions", "validate_snapshot"]


def test_tool_registry_live_only_with_flag():
    names = {t["name"] for t in tool_definitions(allow_live=True)}
    assert names == SAFE_NAMES | LIVE_NAMES


def test_initialize_handshake_includes_instructions():
    result = handle_message(
        {"method": "initialize", "params": {"protocolVersion": "2025-03-26"}}
    )
    assert result["serverInfo"]["name"] == "mcp-testbench"
    assert result["protocolVersion"] == "2025-03-26"
    assert "--allow-live" in result["instructions"]
    assert "never execute code" in result["instructions"]


def test_ping_and_empty_lists():
    assert handle_message({"method": "ping"}) == {}
    assert handle_message({"method": "prompts/list"}) == {"prompts": []}
    assert handle_message({"method": "resources/list"}) == {"resources": []}


def test_subprocess_stdio_default_lists_safe_tools_only():
    with MCPClient(_serve_command()) as client:
        assert client.server_info["name"] == "mcp-testbench"
        names = {t["name"] for t in client.list_tools()}
    assert names == SAFE_NAMES


def test_subprocess_stdio_allow_live_lists_six_tools():
    with MCPClient(_serve_command("--allow-live")) as client:
        names = {t["name"] for t in client.list_tools()}
    assert names == SAFE_NAMES | LIVE_NAMES


def test_subprocess_raw_jsonrpc_and_no_arg_lint():
    proc = subprocess.Popen(
        _serve_command(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        def rpc(req_id, method, params=None):
            proc.stdin.write(
                json.dumps(
                    {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}}
                )
                + "\n"
            )
            proc.stdin.flush()
            return json.loads(proc.stdout.readline())

        init = rpc(1, "initialize", {"protocolVersion": "2025-03-26"})
        assert init["result"]["serverInfo"]["name"] == "mcp-testbench"
        listing = rpc(2, "tools/list")
        assert {t["name"] for t in listing["result"]["tools"]} == SAFE_NAMES
        called = rpc(3, "tools/call", {"name": "lint_definition", "arguments": {}})
        structured = called["result"]["structuredContent"]
        assert structured["finding_count"] >= 2
        assert structured["error_count"] == 0
    finally:
        proc.stdin.close()
        proc.wait(timeout=10)


# -- safe tools ---------------------------------------------------------------


def test_lint_definition_no_args_returns_bundled_findings():
    result = call_tool("lint_definition", {})
    structured = result["structuredContent"]
    assert result["isError"] is False
    assert structured["finding_count"] == 3
    assert structured["error_count"] == 0
    assert structured["warning_count"] == 3
    rules = {f["rule"] for f in structured["findings"]}
    assert rules == {
        "param-string-no-maxlength",
        "param-single-value-enum",
        "prompt-argument-missing-description",
    }


def test_lint_definition_clean_definition_has_zero_errors():
    result = call_tool("lint_definition", {"definition": CLEAN_DEFINITION})
    structured = result["structuredContent"]
    assert structured["error_count"] == 0
    assert structured["finding_count"] == 0


def test_lint_definition_rejects_non_object():
    result = call_tool("lint_definition", {"definition": ["not", "an", "object"]})
    assert result["isError"] is True


def test_diff_definitions_classifies_breaking_change():
    old = {
        "tools": [
            {
                "name": "echo",
                "description": "Echo back the given text exactly as provided.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"text": {"type": "string"}},
                    "required": ["text"],
                },
            },
            {
                "name": "legacy_ping",
                "description": "Ping the legacy endpoint and report latency.",
                "inputSchema": {"type": "object", "properties": {}},
            },
        ]
    }
    new = {"tools": [old["tools"][0]]}
    result = call_tool("diff_definitions", {"old": old, "new": new})
    structured = result["structuredContent"]
    assert structured["has_breaking"] is True
    assert structured["breaking_count"] >= 1
    assert any(
        c["kind"] == "tool-removed" and c["severity"] == "breaking"
        for c in structured["changes"]
    )


def test_diff_definitions_no_args_uses_bundled_pair():
    result = call_tool("diff_definitions", {})
    structured = result["structuredContent"]
    assert structured["has_breaking"] is True
    assert structured["breaking_count"] == 2


def test_diff_definitions_one_side_only_is_an_error():
    result = call_tool("diff_definitions", {"old": {"tools": []}})
    assert result["isError"] is True


def test_validate_snapshot_catches_malformed_definition():
    result = call_tool("validate_snapshot", {"definition": {"tools": "nope"}})
    structured = result["structuredContent"]
    assert structured["valid"] is False
    assert any("tools" in e for e in structured["errors"])
    assert result["isError"] is True


def test_validate_snapshot_tool_missing_input_schema():
    payload = validate_definition({"tools": [{"name": "echo"}]})
    assert payload["valid"] is False
    assert any("inputSchema" in e for e in payload["errors"])


def test_validate_snapshot_bundled_example_is_valid():
    payload = validate_definition(example_definition())
    assert payload == {"valid": True, "errors": [], "warnings": []}


def test_unknown_tool_is_an_error():
    result = call_tool("no_such_tool", {})
    assert result["isError"] is True


# -- live gating --------------------------------------------------------------


def test_live_tools_refused_without_flag():
    for name in LIVE_NAMES:
        result = call_tool(name, {"command": ["python", "-V"]}, allow_live=False)
        assert result["isError"] is True
        assert "--allow-live" in result["content"][0]["text"]


def test_live_inspect_and_lint_against_echo_server():
    echo = str(REPO_ROOT / "examples" / "echo_server.py")
    command = [sys.executable, echo]
    inspected = call_tool("inspect_server", {"command": command}, allow_live=True)
    assert inspected["isError"] is False
    tool_names = {t["name"] for t in inspected["structuredContent"]["tools"]}
    assert tool_names == {"echo", "add"}
    linted = call_tool("lint_server", {"command": command}, allow_live=True)
    assert linted["structuredContent"]["error_count"] == 0


def test_live_check_server_against_own_snapshot():
    echo = str(REPO_ROOT / "examples" / "echo_server.py")
    command = [sys.executable, echo]
    inspected = call_tool("inspect_server", {"command": command}, allow_live=True)
    snapshot = inspected["structuredContent"]
    checked = call_tool(
        "check_server",
        {"command": command, "snapshot": snapshot},
        allow_live=True,
    )
    assert checked["structuredContent"]["has_breaking"] is False
    assert checked["structuredContent"]["change_count"] == 0


def test_live_target_requires_exactly_one_of_command_and_url():
    result = call_tool("inspect_server", {}, allow_live=True)
    assert result["isError"] is True


# -- dogfood: our own server passes our own lint -------------------------------


@pytest.mark.parametrize("allow_live", [False, True])
def test_own_server_tools_lint_with_zero_findings(allow_live):
    schema = normalize_schema({"tools": tool_definitions(allow_live=allow_live)})
    findings = lint_schema(schema)
    assert findings == []


# -- registry asset -------------------------------------------------------------


def test_server_json_structure():
    import mcp_testbench

    data = json.loads((REPO_ROOT / "server.json").read_text(encoding="utf-8"))
    assert data["name"] == "io.github.mcp-testbench/mcp-testbench"
    assert data["version"] == mcp_testbench.__version__ == "0.3.0"
    assert len(data["description"]) <= 100
    (package,) = data["packages"]
    assert package["registryType"] == "pypi"
    assert package["identifier"] == "mcp-testbench"
    assert package["version"] == data["version"]
    assert package["runtimeHint"] == "uvx"
    assert package["transport"] == {"type": "stdio"}
    assert package["packageArguments"] == [{"type": "positional", "value": "serve"}]
