from mcp_testbench.diff import diff_snapshots, has_breaking
from mcp_testbench.schema import normalize_schema

BASE = normalize_schema(
    {
        "tools": [
            {
                "name": "echo",
                "description": "Echo text.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "text": {"type": "string"},
                        "loud": {"type": "boolean"},
                    },
                    "required": ["text"],
                },
            }
        ],
        "prompts": [{"name": "greet", "arguments": [{"name": "name", "required": True}]}],
        "resources": [{"uri": "echo://hello", "mimeType": "text/plain"}],
    }
)


def kinds(changes):
    return {(c.severity, c.kind) for c in changes}


def test_identical_snapshots_have_no_changes():
    assert diff_snapshots(BASE, BASE) == []


def test_removed_tool_is_breaking():
    new = normalize_schema({"tools": [], "prompts": BASE["prompts"], "resources": BASE["resources"]})
    changes = diff_snapshots(BASE, new)
    assert has_breaking(changes)
    assert ("breaking", "tool-removed") in kinds(changes)


def test_added_tool_is_non_breaking():
    new = normalize_schema(
        {"tools": BASE["tools"] + [{"name": "add", "inputSchema": {"type": "object", "properties": {}}}],
         "prompts": BASE["prompts"], "resources": BASE["resources"]}
    )
    changes = diff_snapshots(BASE, new)
    assert not has_breaking(changes)
    assert ("non-breaking", "tool-added") in kinds(changes)


def test_optional_param_became_required_is_breaking():
    tool = dict(BASE["tools"][0])
    tool["inputSchema"] = {
        "type": "object",
        "properties": {"text": {"type": "string"}, "loud": {"type": "boolean"}},
        "required": ["text", "loud"],
    }
    new = normalize_schema({"tools": [tool], "prompts": BASE["prompts"], "resources": BASE["resources"]})
    changes = diff_snapshots(BASE, new)
    assert ("breaking", "parameter-became-required") in kinds(changes)


def test_type_change_is_breaking():
    tool = dict(BASE["tools"][0])
    tool["inputSchema"] = {
        "type": "object",
        "properties": {"text": {"type": "integer"}, "loud": {"type": "boolean"}},
        "required": ["text"],
    }
    new = normalize_schema({"tools": [tool], "prompts": BASE["prompts"], "resources": BASE["resources"]})
    changes = diff_snapshots(BASE, new)
    assert ("breaking", "parameter-type-changed") in kinds(changes)


def test_new_optional_param_is_non_breaking():
    tool = dict(BASE["tools"][0])
    tool["inputSchema"] = {
        "type": "object",
        "properties": {
            "text": {"type": "string"},
            "loud": {"type": "boolean"},
            "prefix": {"type": "string"},
        },
        "required": ["text"],
    }
    new = normalize_schema({"tools": [tool], "prompts": BASE["prompts"], "resources": BASE["resources"]})
    changes = diff_snapshots(BASE, new)
    assert not has_breaking(changes)
    assert ("non-breaking", "optional-parameter-added") in kinds(changes)


def test_description_change_is_routing_not_breaking():
    tool = dict(BASE["tools"][0])
    tool["description"] = "Return the text unchanged, verbatim."
    new = normalize_schema({"tools": [tool], "prompts": BASE["prompts"], "resources": BASE["resources"]})
    changes = diff_snapshots(BASE, new)
    assert not has_breaking(changes)
    assert ("routing", "description-changed") in kinds(changes)


def test_removed_prompt_and_resource_are_breaking():
    new = normalize_schema({"tools": BASE["tools"], "prompts": [], "resources": []})
    changes = diff_snapshots(BASE, new)
    assert ("breaking", "prompt-removed") in kinds(changes)
    assert ("breaking", "resource-removed") in kinds(changes)
