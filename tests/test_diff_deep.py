"""Deep, direction-aware diff tests (v0.2): $ref resolution, nested paths,
input vs output direction, annotation hints, constraints."""

from mcp_testbench.diff import diff_snapshots, has_breaking
from mcp_testbench.schema import normalize_schema


def snap(tools):
    return normalize_schema({"tools": tools, "prompts": [], "resources": []})


def tool(input_schema=None, output_schema=None, **kw):
    t = {"name": "echo", "description": "Echo text for testing purposes."}
    if input_schema is not None:
        t["inputSchema"] = input_schema
    if output_schema is not None:
        t["outputSchema"] = output_schema
    t.update(kw)
    return t


def kinds(changes):
    return {(c.severity, c.kind) for c in changes}


def by_subject(changes):
    return {c.subject: c for c in changes}


REF_INPUT_OLD = {
    "type": "object",
    "$defs": {
        "Config": {
            "type": "object",
            "properties": {
                "timeout": {"type": "integer"},
                "mode": {"type": "string", "enum": ["fast", "slow"]},
            },
            "required": ["timeout"],
        }
    },
    "properties": {"config": {"$ref": "#/$defs/Config"}},
    "required": ["config"],
}
REF_INPUT_NEW = {
    "type": "object",
    "$defs": {
        "Config": {
            "type": "object",
            "properties": {
                "timeout": {"type": "string"},
                "mode": {"type": "string", "enum": ["fast"]},
            },
            "required": ["timeout"],
        }
    },
    "properties": {"config": {"$ref": "#/$defs/Config"}},
    "required": ["config"],
}


def test_nested_ref_type_change_has_dotted_path():
    changes = diff_snapshots(snap([tool(REF_INPUT_OLD)]), snap([tool(REF_INPUT_NEW)]))
    subjects = by_subject(changes)
    assert "tool echo.input.config.timeout" in subjects
    change = subjects["tool echo.input.config.timeout"]
    assert (change.severity, change.kind) == ("breaking", "parameter-type-changed")
    assert has_breaking(changes)


def test_nested_ref_enum_narrowed_is_breaking():
    changes = diff_snapshots(snap([tool(REF_INPUT_OLD)]), snap([tool(REF_INPUT_NEW)]))
    change = by_subject(changes)["tool echo.input.config.mode"]
    assert (change.severity, change.kind) == ("breaking", "enum-values-removed")


def test_components_schemas_ref_resolves():
    old = {
        "type": "object",
        "components": {"schemas": {"Cfg": {"type": "object",
                                           "properties": {"n": {"type": "integer"}}}}},
        "properties": {"cfg": {"$ref": "#/components/schemas/Cfg"}},
    }
    new = {
        "type": "object",
        "components": {"schemas": {"Cfg": {"type": "object",
                                           "properties": {"n": {"type": "string"}}}}},
        "properties": {"cfg": {"$ref": "#/components/schemas/Cfg"}},
    }
    changes = diff_snapshots(snap([tool(old)]), snap([tool(new)]))
    assert by_subject(changes)["tool echo.input.cfg.n"].severity == "breaking"


def test_input_type_widening_non_breaking_output_widening_breaking():
    old_in = {"type": "object", "properties": {"v": {"type": "string"}}}
    new_in = {"type": "object", "properties": {"v": {"type": ["string", "null"]}}}
    changes = diff_snapshots(snap([tool(old_in)]), snap([tool(new_in)]))
    assert (("non-breaking", "parameter-type-changed") in kinds(changes))
    assert not has_breaking(changes)

    old_out = {"type": "object", "properties": {"v": {"type": "string"}}}
    new_out = {"type": "object", "properties": {"v": {"type": ["string", "null"]}}}
    changes = diff_snapshots(
        snap([tool(None, old_out)]), snap([tool(None, new_out)])
    )
    assert has_breaking(changes)


def test_integer_to_number_is_input_widening():
    old = {"type": "object", "properties": {"v": {"type": "integer"}}}
    new = {"type": "object", "properties": {"v": {"type": "number"}}}
    changes = diff_snapshots(snap([tool(old)]), snap([tool(new)]))
    assert not has_breaking(changes)
    assert ("non-breaking", "parameter-type-changed") in kinds(changes)


def test_output_field_removed_breaking_added_non_breaking():
    old_out = {"type": "object", "properties": {"a": {"type": "string"}, "b": {"type": "string"}}}
    new_out = {"type": "object", "properties": {"a": {"type": "string"}, "c": {"type": "string"}}}
    changes = diff_snapshots(snap([tool(None, old_out)]), snap([tool(None, new_out)]))
    ks = kinds(changes)
    assert ("breaking", "parameter-removed") in ks
    assert ("non-breaking", "optional-parameter-added") in ks


def test_output_required_direction_is_reversed():
    old_out = {"type": "object", "properties": {"a": {"type": "string"}}, "required": []}
    new_out = {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]}
    changes = diff_snapshots(snap([tool(None, old_out)]), snap([tool(None, new_out)]))
    assert not has_breaking(changes)
    assert ("non-breaking", "output-field-became-required") in kinds(changes)

    changes = diff_snapshots(snap([tool(None, new_out)]), snap([tool(None, old_out)]))
    assert has_breaking(changes)
    assert ("breaking", "output-field-no-longer-required") in kinds(changes)


def test_output_enum_added_is_breaking_removed_is_not():
    old_out = {"type": "object", "properties": {"s": {"type": "string", "enum": ["a", "b"]}}}
    new_out = {"type": "object", "properties": {"s": {"type": "string", "enum": ["a", "b", "c"]}}}
    changes = diff_snapshots(snap([tool(None, old_out)]), snap([tool(None, new_out)]))
    assert ("breaking", "enum-values-added") in kinds(changes)

    changes = diff_snapshots(snap([tool(None, new_out)]), snap([tool(None, old_out)]))
    assert ("non-breaking", "enum-values-removed") in kinds(changes)
    assert not has_breaking(changes)


def test_constraint_tightening_input_breaking_output_non_breaking():
    old = {"type": "object", "properties": {"v": {"type": "string", "maxLength": 10}}}
    new = {"type": "object", "properties": {"v": {"type": "string", "maxLength": 5}}}
    changes = diff_snapshots(snap([tool(old)]), snap([tool(new)]))
    assert ("breaking", "constraint-tightened") in kinds(changes)

    changes = diff_snapshots(snap([tool(None, old)]), snap([tool(None, new)]))
    assert ("non-breaking", "constraint-tightened") in kinds(changes)
    assert not has_breaking(changes)

    # loosening an input is safe; loosening an output breaks consumers
    changes = diff_snapshots(snap([tool(new)]), snap([tool(old)]))
    assert ("non-breaking", "constraint-loosened") in kinds(changes)
    changes = diff_snapshots(snap([tool(None, new)]), snap([tool(None, old)]))
    assert ("breaking", "constraint-loosened") in kinds(changes)


def test_additional_properties_tightening():
    old = {"type": "object", "properties": {"a": {"type": "string"}}}
    new = {"type": "object", "properties": {"a": {"type": "string"}},
           "additionalProperties": False}
    changes = diff_snapshots(snap([tool(old)]), snap([tool(new)]))
    assert ("breaking", "additional-properties-tightened") in kinds(changes)
    changes = diff_snapshots(snap([tool(new)]), snap([tool(old)]))
    assert ("non-breaking", "additional-properties-loosened") in kinds(changes)


def test_annotation_hint_flip_is_routing():
    old = tool({"type": "object", "properties": {}},
               annotations={"destructiveHint": False, "readOnlyHint": True})
    new = tool({"type": "object", "properties": {}},
               annotations={"destructiveHint": True, "readOnlyHint": True})
    changes = diff_snapshots(snap([old]), snap([new]))
    assert ("routing", "annotation-hint-changed") in kinds(changes)
    assert not has_breaking(changes)
    assert "destructiveHint" in str(changes[0])


def test_title_change_is_cosmetic():
    old = tool({"type": "object", "properties": {}}, title="Echo")
    new = tool({"type": "object", "properties": {}}, title="Echo Tool")
    changes = diff_snapshots(snap([old]), snap([new]))
    assert kinds(changes) == {("cosmetic", "title-changed")}
