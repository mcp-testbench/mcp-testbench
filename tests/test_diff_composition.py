"""Branch-by-branch composition diff tests: anyOf / oneOf / allOf.

Matching: exact content, then $ref / title keys, then structural
similarity. Union branches follow the enum widening/narrowing rule;
allOf subschemas invert it (an intersection narrows when a branch is
added). Output direction reverses input, as everywhere in the diff.
"""

from mcp_testbench.diff import diff_snapshots, has_breaking
from mcp_testbench.schema import normalize_schema


def snap(tools):
    return normalize_schema({"tools": tools, "prompts": [], "resources": []})


def tool(input_schema=None, output_schema=None):
    t = {"name": "echo", "description": "Echo text for testing purposes."}
    if input_schema is not None:
        t["inputSchema"] = input_schema
    if output_schema is not None:
        t["outputSchema"] = output_schema
    return t


def kinds(changes):
    return {(c.severity, c.kind) for c in changes}


def by_subject(changes):
    return {c.subject: c for c in changes}


STR = {"type": "string"}
INT = {"type": "integer"}
BOOL = {"type": "boolean"}


def wrap(prop_schema):
    return {"type": "object", "properties": {"v": prop_schema}, "required": ["v"]}


def diff(old_prop, new_prop, direction="input"):
    if direction == "input":
        return diff_snapshots(snap([tool(wrap(old_prop))]), snap([tool(wrap(new_prop))]))
    return diff_snapshots(
        snap([tool(None, wrap(old_prop))]), snap([tool(None, wrap(new_prop))])
    )


# -- anyOf -------------------------------------------------------------------


def test_input_anyof_branch_removed_is_breaking():
    changes = diff({"anyOf": [STR, INT]}, {"anyOf": [STR]})
    assert ("breaking", "composition-branch-removed") in kinds(changes)
    assert has_breaking(changes)


def test_input_anyof_branch_added_is_non_breaking():
    changes = diff({"anyOf": [STR]}, {"anyOf": [STR, INT]})
    assert ("non-breaking", "composition-branch-added") in kinds(changes)
    assert not has_breaking(changes)


def test_input_anyof_reorder_is_silent():
    changes = diff({"anyOf": [STR, INT]}, {"anyOf": [INT, STR]})
    assert changes == []


def test_input_anyof_branch_internally_changed_reports_branch_path():
    old = {"anyOf": [{"type": "object",
                      "properties": {"timeout": {"type": "integer"}},
                      "required": ["timeout"]}]}
    new = {"anyOf": [{"type": "object",
                      "properties": {"timeout": {"type": "string"}},
                      "required": ["timeout"]}]}
    changes = diff(old, new)
    change = by_subject(changes)["tool echo.input.v.anyOf[branch 0].timeout"]
    assert (change.severity, change.kind) == ("breaking", "parameter-type-changed")
    assert has_breaking(changes)


def test_anyof_title_matched_branch_reports_nested_change():
    old = {"anyOf": [{"title": "Card", "type": "object",
                      "properties": {"num": {"type": "string"}}}]}
    new = {"anyOf": [{"title": "Card", "type": "object",
                      "properties": {"num": {"type": "integer"}}}]}
    changes = diff(old, new)
    assert "tool echo.input.v.anyOf[title=Card].num" in by_subject(changes)


# -- oneOf -------------------------------------------------------------------


def test_input_oneof_branch_removed_breaking_added_non_breaking():
    removed = diff({"oneOf": [STR, INT, BOOL]}, {"oneOf": [STR, INT]})
    assert ("breaking", "composition-branch-removed") in kinds(removed)
    added = diff({"oneOf": [STR, INT]}, {"oneOf": [STR, INT, BOOL]})
    assert ("non-breaking", "composition-branch-added") in kinds(added)
    assert not has_breaking(added)


def test_oneof_branch_constraint_tightened_inside_branch():
    old = {"oneOf": [{"type": "string", "maxLength": 10}]}
    new = {"oneOf": [{"type": "string", "maxLength": 5}]}
    changes = diff(old, new)
    change = by_subject(changes)["tool echo.input.v.oneOf[branch 0]"]
    assert (change.severity, change.kind) == ("breaking", "constraint-tightened")


# -- output polarity ---------------------------------------------------------


def test_output_anyof_polarity_is_reversed():
    added = diff({"anyOf": [STR]}, {"anyOf": [STR, INT]}, direction="output")
    assert ("breaking", "composition-branch-added") in kinds(added)
    assert has_breaking(added)
    removed = diff({"anyOf": [STR, INT]}, {"anyOf": [STR]}, direction="output")
    assert ("non-breaking", "composition-branch-removed") in kinds(removed)
    assert not has_breaking(removed)


# -- allOf -------------------------------------------------------------------


def test_input_allof_constraint_added_breaking_removed_non_breaking():
    base = {"type": "string"}
    constrained = {"type": "string", "minLength": 3}
    added = diff({"allOf": [base]}, {"allOf": [base, constrained]})
    # the added subschema is identical in type but carries a new
    # constraint, so it cannot exact-match the base branch twice
    assert ("breaking", "composition-constraint-added") in kinds(added) or (
        "breaking",
        "constraint-tightened",
    ) in kinds(added)
    removed = diff({"allOf": [base, constrained]}, {"allOf": [base]})
    assert ("non-breaking", "composition-constraint-removed") in kinds(removed) or (
        "non-breaking",
        "constraint-loosened",
    ) in kinds(removed)
    assert not has_breaking(removed)


def test_input_allof_distinct_constraint_added_and_removed():
    old = {"allOf": [{"type": "string"}, {"type": "string", "pattern": "^a"}]}
    new = {"allOf": [{"type": "string"}, {"type": "integer", "minimum": 1}]}
    changes = diff(old, new)
    ks = kinds(changes)
    assert ("breaking", "composition-constraint-added") in ks
    assert ("non-breaking", "composition-constraint-removed") in ks


def test_output_allof_added_non_breaking_removed_breaking():
    old = {"allOf": [{"type": "string"}]}
    new = {"allOf": [{"type": "string"}, {"type": "integer", "minimum": 1}]}
    added = diff(old, new, direction="output")
    assert ("non-breaking", "composition-constraint-added") in kinds(added)
    assert not has_breaking(added)
    removed = diff(new, old, direction="output")
    assert ("breaking", "composition-constraint-removed") in kinds(removed)
    assert has_breaking(removed)


def test_allof_subschema_internally_tightened():
    old = {"allOf": [{"type": "object",
                      "properties": {"n": {"type": "integer", "minimum": 1}}}]}
    new = {"allOf": [{"type": "object",
                      "properties": {"n": {"type": "integer", "minimum": 5}}}]}
    changes = diff(old, new)
    change = by_subject(changes)["tool echo.input.v.allOf[branch 0].n"]
    assert (change.severity, change.kind) == ("breaking", "constraint-tightened")


# -- $ref branches -----------------------------------------------------------


def _ref_schema(defs, branches):
    schema = wrap({"anyOf": branches})
    schema["$defs"] = defs
    return schema


def test_ref_branches_matched_by_ref_and_diffed_inside():
    old_defs = {
        "Card": {"type": "object", "properties": {"num": {"type": "string"}}},
        "Cash": {"type": "object", "properties": {"amt": {"type": "integer"}}},
    }
    new_defs = {
        "Card": {"type": "object", "properties": {"num": {"type": "integer"}}},
        "Cash": {"type": "object", "properties": {"amt": {"type": "integer"}}},
    }
    old = _ref_schema(old_defs, [{"$ref": "#/$defs/Card"}, {"$ref": "#/$defs/Cash"}])
    new = _ref_schema(new_defs, [{"$ref": "#/$defs/Card"}, {"$ref": "#/$defs/Cash"}])
    # diff the whole input schema (the $defs live at the input root)
    old_tool = {"name": "echo", "description": "d", "inputSchema": old}
    new_tool = {"name": "echo", "description": "d", "inputSchema": new}
    changes = diff_snapshots(snap([old_tool]), snap([new_tool]))
    change = by_subject(changes)["tool echo.input.v.anyOf[ref=Card].num"]
    assert (change.severity, change.kind) == ("breaking", "parameter-type-changed")
    assert ("breaking", "composition-branch-removed") not in kinds(changes)


def test_ref_branch_removed_uses_ref_label():
    defs = {"Card": {"type": "object", "properties": {"num": {"type": "string"}}}}
    old = _ref_schema(defs, [{"$ref": "#/$defs/Card"}, {"type": "boolean"}])
    new = _ref_schema(defs, [{"$ref": "#/$defs/Card"}])
    old_tool = {"name": "echo", "description": "d", "inputSchema": old}
    new_tool = {"name": "echo", "description": "d", "inputSchema": new}
    changes = diff_snapshots(snap([old_tool]), snap([new_tool]))
    removed = [c for c in changes if c.kind == "composition-branch-removed"]
    assert len(removed) == 1
    assert removed[0].severity == "breaking"


# -- fallback ----------------------------------------------------------------


def test_unmatchable_branch_sets_fall_back_to_composition_replaced():
    old = {"anyOf": [{"type": "string", "enum": ["a"]},
                     {"type": "string", "enum": ["b"]}]}
    new = {"anyOf": [{"type": "array", "items": {"type": "number"}},
                     {"type": "null"}]}
    changes = diff(old, new)
    replaced = [c for c in changes if c.kind == "composition-replaced"]
    assert len(replaced) == 1
    assert replaced[0].severity == "breaking"
    assert ("breaking", "composition-branch-removed") not in kinds(changes)


def test_composition_appearing_or_disappearing_is_replaced():
    appeared = diff({"type": "string"}, {"anyOf": [STR, INT]})
    assert ("breaking", "composition-replaced") in kinds(appeared)
    disappeared = diff({"anyOf": [STR, INT]}, {"type": "string"})
    assert ("breaking", "composition-replaced") in kinds(disappeared)


def test_identical_composition_is_silent():
    schema = {"anyOf": [STR, {"allOf": [INT, {"type": "integer", "minimum": 0}]}]}
    assert diff(schema, schema) == []
