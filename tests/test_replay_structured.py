from mcp_testbench.replay import replay_calls


class StructuredStub:
    def call_tool(self, name, arguments):
        if name == "add":
            total = arguments.get("a", 0) + arguments.get("b", 0)
            return {
                "content": [{"type": "text", "text": str(total)}],
                "structuredContent": {"result": total, "meta": {"unit": "count", "tags": ["math"]}},
                "isError": False,
            }
        if name == "whoami":
            return {
                "content": [{"type": "text", "text": "ada"}],
                "result": {"user": {"id": 7, "name": "ada"}},
                "isError": False,
            }
        return {"content": [{"type": "text", "text": "none"}], "isError": False}


def test_structured_subset_pass():
    results = replay_calls(
        StructuredStub(),
        [{"tool": "add", "arguments": {"a": 2, "b": 3},
          "expect": {"structured": {"result": 5, "meta": {"unit": "count"}}}}],
    )
    assert [r.passed for r in results] == [True]


def test_structured_subset_fail():
    results = replay_calls(
        StructuredStub(),
        [{"tool": "add", "arguments": {"a": 2, "b": 3},
          "expect": {"structured": {"result": 6}}}],
    )
    assert [r.passed for r in results] == [False]
    assert "structured mismatch" in results[0].detail


def test_structured_missing_content_fails():
    results = replay_calls(
        StructuredStub(),
        [{"tool": "plain", "arguments": {}, "expect": {"structured": {"x": 1}}}],
    )
    assert [r.passed for r in results] == [False]


def test_json_path_on_structured_content():
    results = replay_calls(
        StructuredStub(),
        [
            {"tool": "add", "arguments": {"a": 1, "b": 2},
             "expect": {"json_path": {"result": 3, "meta.unit": "count"}}},
            {"tool": "add", "arguments": {"a": 1, "b": 2},
             "expect": {"json_path": {"result": 99}}},
            {"tool": "add", "arguments": {"a": 1, "b": 2},
             "expect": {"json_path": {"missing.path": 1}}},
        ],
    )
    assert [r.passed for r in results] == [True, False, False]


def test_json_path_falls_back_to_whole_result():
    results = replay_calls(
        StructuredStub(),
        [{"tool": "whoami", "arguments": {},
          "expect": {"json_path": {"result.user.id": 7, "result.user.name": "ada"}}}],
    )
    assert [r.passed for r in results] == [True]
