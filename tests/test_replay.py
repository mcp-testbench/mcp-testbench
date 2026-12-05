from mcp_testbench.client import MCPError
from mcp_testbench.replay import replay_calls


class StubClient:
    def call_tool(self, name, arguments):
        if name == "echo":
            return {"content": [{"type": "text", "text": arguments.get("text", "")}], "isError": False}
        if name == "boom":
            return {"content": [{"type": "text", "text": "it broke"}], "isError": True}
        raise MCPError(f"unknown tool {name}")


def test_replay_pass():
    results = replay_calls(
        StubClient(),
        [{"tool": "echo", "arguments": {"text": "hi"}, "expect": {"contains": "hi"}}],
    )
    assert [r.passed for r in results] == [True]


def test_replay_fail_on_wrong_text():
    results = replay_calls(
        StubClient(),
        [{"tool": "echo", "arguments": {"text": "hi"}, "expect": {"text": "bye"}}],
    )
    assert [r.passed for r in results] == [False]


def test_replay_expected_error_passes_and_unexpected_error_fails():
    results = replay_calls(
        StubClient(),
        [
            {"tool": "boom", "arguments": {}, "expect": {"is_error": True}},
            {"tool": "boom", "arguments": {}},
            {"tool": "missing", "arguments": {}},
        ],
    )
    assert [r.passed for r in results] == [True, False, False]
