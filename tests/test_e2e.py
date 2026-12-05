import sys
from pathlib import Path

import pytest

from mcp_testbench.cli import main
from mcp_testbench.client import MCPClient
from mcp_testbench.replay import replay_file
from mcp_testbench.schema import fetch_schema

SERVER = str(Path(__file__).resolve().parent.parent / "examples" / "echo_server.py")
CMD = [sys.executable, SERVER]


@pytest.fixture(scope="module")
def schema():
    with MCPClient(CMD) as client:
        return fetch_schema(client)


def test_e2e_lists_tools_prompts_resources(schema):
    assert [t["name"] for t in schema["tools"]] == ["add", "echo"]
    assert [p["name"] for p in schema["prompts"]] == ["greet"]
    assert [r["uri"] for r in schema["resources"]] == ["echo://hello"]
    assert schema["serverInfo"]["name"] == "mcp-testbench-echo"


def test_e2e_call_tool():
    with MCPClient(CMD) as client:
        result = client.call_tool("add", {"a": 2, "b": 3})
    assert result["content"][0]["text"] == "5"


def test_e2e_replay_file(tmp_path):
    calls = tmp_path / "calls.jsonl"
    calls.write_text(
        '{"tool": "echo", "arguments": {"text": "hello"}, "expect": {"contains": "hello"}}\n'
        '{"tool": "add", "arguments": {"a": 2, "b": 3}, "expect": {"text": "5"}}\n',
        encoding="utf-8",
    )
    with MCPClient(CMD) as client:
        results = replay_file(client, str(calls))
    assert [r.passed for r in results] == [True, True]


def test_e2e_cli_snapshot_then_check(tmp_path):
    snap = str(tmp_path / "snap.json")
    assert main(["snapshot", "-o", snap, "--", sys.executable, SERVER]) == 0
    assert main(["check", snap, "--", sys.executable, SERVER]) == 0


@pytest.fixture
def mcp_server_command():
    return CMD


def test_pytest_plugin_fixtures(mcp_schema, mcp_snapshot, tmp_path):
    # Exercises the shipped pytest plugin against the sample server: the
    # mcp_server_command fixture above points the plugin at it.
    assert [t["name"] for t in mcp_schema["tools"]] == ["add", "echo"]
    assert mcp_snapshot(mcp_schema, str(tmp_path / "plugin-snap.json")) == []
