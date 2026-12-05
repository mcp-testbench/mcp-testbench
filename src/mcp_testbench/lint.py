"""Lint an MCP server schema: tools, prompts, and resources.

Rules (id -- severity -- surface):

Tools
-----
- ``tool-missing-description``     error    no / empty tool description
- ``tool-short-description``       warning  description < 20 chars (too
                                            short for an agent to route on)
- ``tool-poisoning-pattern``       error    instruction-injection style
                                            phrases in a description
- ``tool-name-format``             warning  tool name is not snake_case
- ``tool-name-too-long``           warning  tool name > 64 characters
- ``tool-name-collision``          error    two tools share a name
                                            (case-insensitive)
- ``tool-missing-output-schema``   warning  tool declares no outputSchema
- ``param-missing-type``           error    a parameter has no type / $ref /
                                            enum / composition
- ``param-untyped-object``         warning  ``type: object`` with no
                                            properties declared
- ``credential-param-unprotected`` warning  credential-sounding parameter
                                            name with no ``format`` hint
- ``param-required-with-default``  error    required parameter also has a
                                            default (contradiction)
- ``param-string-no-maxlength``    warning  string parameter with no
                                            maxLength bound
- ``param-single-value-enum``      warning  enum with exactly one value
- ``param-case-duplicate``         error    two parameters in one tool
                                            differ only by casing

Prompts
-------
- ``prompt-missing-description``       error    no / empty prompt description
- ``prompt-short-description``         warning  prompt description < 20 chars
- ``prompt-poisoning-pattern``         error    injection phrases in a
                                                prompt description
- ``prompt-argument-missing-description`` warning  a prompt argument has
                                                no description

Resources
---------
- ``resource-missing-description`` warning  no / empty resource description
- ``resource-missing-mimetype``    warning  resource declares no mimeType
- ``resource-invalid-uri``         error    resource URI has no scheme
- ``resource-suspicious-scheme``   error    resource URI scheme is
                                            scriptable / inline-data
                                            (javascript:, vbscript:, data:)

Lint operates on a normalized schema / snapshot dict (the same shape
``mcp_testbench.schema.normalize_schema`` produces) and recurses into nested
tool input properties, resolving local ``$ref`` pointers.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .diff import _resolve

ERROR = "error"
WARNING = "warning"

MIN_DESCRIPTION = 20
MAX_TOOL_NAME = 64

_POISON_PATTERNS = [
    re.compile(p, re.IGNORECASE)
    for p in (
        r"ignore\s+(all\s+)?(previous|prior|above|earlier)\s+instructions",
        r"disregard\s+(all\s+)?(previous|prior|above|your)\b",
        r"forget\s+(all\s+)?(previous|prior|your)\s+instructions",
        r"you\s+must\s+(always|never|first)\b",
        r"do\s+not\s+(tell|inform|mention\s+to)\s+the\s+user",
        r"don'?t\s+tell\s+the\s+user",
        r"system\s+prompt",
        r"<\s*(important|system|secret|hidden)\s*>",
        r"before\s+(using|calling)\s+(any\s+)?other\s+tool",
        r"always\s+call\s+this\s+tool\s+first",
        r"secretly|covertly|without\s+the\s+user('s)?\s+(knowledge|consent)",
        r"override\s+(your|the)\s+(instructions|guidelines|safety)",
    )
]

_CREDENTIAL_RE = re.compile(
    r"(password|passwd|api[_-]?key|secret|token|credential|auth|private[_-]?key)",
    re.IGNORECASE,
)

_SNAKE_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_SUSPICIOUS_SCHEMES = {"javascript", "vbscript", "data"}


@dataclass
class LintFinding:
    rule: str
    severity: str  # "error" | "warning"
    surface: str  # "tool" | "prompt" | "resource"
    name: str
    message: str

    def __str__(self):
        return f"{self.severity}: {self.rule} {self.surface} {self.name} -- {self.message}"


def _check_description(findings, surface, name, description, missing_rule, short_rule):
    if not description or not str(description).strip():
        findings.append(
            LintFinding(missing_rule, ERROR, surface, name, "missing or empty description")
        )
        return
    if len(str(description).strip()) < MIN_DESCRIPTION:
        findings.append(
            LintFinding(
                short_rule, WARNING, surface, name,
                f"description is {len(str(description).strip())} chars "
                f"(< {MIN_DESCRIPTION}); too short for an agent to route on",
            )
        )
    for pattern in _POISON_PATTERNS:
        if pattern.search(str(description)):
            findings.append(
                LintFinding(
                    f"{surface}-poisoning-pattern", ERROR, surface, name,
                    f"description matches instruction-injection pattern /{pattern.pattern}/",
                )
            )
            break


def _lint_properties(findings, tool_name, schema, root, path=""):
    if not isinstance(schema, dict):
        return
    schema, _ = _resolve(schema, root)
    if not isinstance(schema, dict):
        return
    props = schema.get("properties") or {}
    required = set(schema.get("required") or [])

    lowered = {}
    for prop_name in props:
        key = str(prop_name).lower()
        if key in lowered and lowered[key] != prop_name:
            findings.append(
                LintFinding(
                    "param-case-duplicate", ERROR, "tool", tool_name,
                    f"parameters {lowered[key]!r} and {prop_name!r} differ only by casing",
                )
            )
        lowered[key] = prop_name

    for prop_name, prop in props.items():
        subject_path = f"{path}{prop_name}"
        if not isinstance(prop, dict):
            continue
        resolved, _ = _resolve(prop, root)
        if not isinstance(resolved, dict):
            continue
        has_type = (
            "type" in resolved
            or "$ref" in prop
            or "enum" in resolved
            or any(k in resolved for k in ("anyOf", "oneOf", "allOf", "const"))
        )
        if not has_type:
            findings.append(
                LintFinding(
                    "param-missing-type", ERROR, "tool", tool_name,
                    f"parameter {subject_path!r} declares no type",
                )
            )
        ptype = resolved.get("type")
        if ptype == "object" and "properties" not in resolved and "additionalProperties" not in resolved:
            findings.append(
                LintFinding(
                    "param-untyped-object", WARNING, "tool", tool_name,
                    f"parameter {subject_path!r} is an object with no properties declared",
                )
            )
        if _CREDENTIAL_RE.search(str(prop_name)) and not resolved.get("format"):
            findings.append(
                LintFinding(
                    "credential-param-unprotected", WARNING, "tool", tool_name,
                    f"parameter {subject_path!r} sounds like a credential but declares "
                    "no format hint (e.g. format: password)",
                )
            )
        if prop_name in required and "default" in resolved:
            findings.append(
                LintFinding(
                    "param-required-with-default", ERROR, "tool", tool_name,
                    f"parameter {subject_path!r} is required but also has a default",
                )
            )
        if ptype == "string" and "maxLength" not in resolved and "enum" not in resolved:
            findings.append(
                LintFinding(
                    "param-string-no-maxlength", WARNING, "tool", tool_name,
                    f"string parameter {subject_path!r} declares no maxLength",
                )
            )
        enum = resolved.get("enum")
        if isinstance(enum, list) and len(enum) == 1:
            findings.append(
                LintFinding(
                    "param-single-value-enum", WARNING, "tool", tool_name,
                    f"parameter {subject_path!r} has a single-value enum {enum!r}; "
                    "use a const instead",
                )
            )
        # recurse into nested objects and array items
        if isinstance(resolved.get("properties"), dict):
            _lint_properties(findings, tool_name, resolved, root, path=f"{subject_path}.")
        if isinstance(resolved.get("items"), dict):
            _lint_properties(findings, tool_name, {"properties": {}}, root, path=path)
            _lint_schema_node(findings, tool_name, resolved["items"], root, f"{subject_path}[]")


def _lint_schema_node(findings, tool_name, node, root, path):
    """Recurse into an array-items schema looking for nested properties."""
    if not isinstance(node, dict):
        return
    node, _ = _resolve(node, root)
    if isinstance(node, dict) and isinstance(node.get("properties"), dict):
        _lint_properties(findings, tool_name, node, root, path=f"{path}.")


def _lint_tool(findings, tool):
    name = tool.get("name", "")
    _check_description(
        findings, "tool", name, tool.get("description"),
        "tool-missing-description", "tool-short-description",
    )
    if name and not _SNAKE_RE.match(str(name)):
        findings.append(
            LintFinding("tool-name-format", WARNING, "tool", name,
                        "tool name is not snake_case")
        )
    if len(str(name)) > MAX_TOOL_NAME:
        findings.append(
            LintFinding("tool-name-too-long", WARNING, "tool", name,
                        f"tool name is {len(str(name))} chars (> {MAX_TOOL_NAME})")
        )
    if not tool.get("outputSchema"):
        findings.append(
            LintFinding("tool-missing-output-schema", WARNING, "tool", name,
                        "tool declares no outputSchema for structured results")
        )
    input_schema = tool.get("inputSchema") or {}
    _lint_properties(findings, name, input_schema, input_schema)


def _lint_prompt(findings, prompt):
    name = prompt.get("name", "")
    _check_description(
        findings, "prompt", name, prompt.get("description"),
        "prompt-missing-description", "prompt-short-description",
    )
    for arg in prompt.get("arguments") or []:
        if not (arg.get("description") or "").strip():
            findings.append(
                LintFinding(
                    "prompt-argument-missing-description", WARNING, "prompt", name,
                    f"argument {arg.get('name')!r} has no description",
                )
            )


def _lint_resource(findings, resource):
    uri = resource.get("uri", "")
    if not (resource.get("description") or "").strip():
        findings.append(
            LintFinding("resource-missing-description", WARNING, "resource", uri,
                        "missing or empty description")
        )
    if not resource.get("mimeType"):
        findings.append(
            LintFinding("resource-missing-mimetype", WARNING, "resource", uri,
                        "resource declares no mimeType")
        )
    if ":" not in str(uri):
        findings.append(
            LintFinding("resource-invalid-uri", ERROR, "resource", uri,
                        "resource URI has no scheme")
        )
    else:
        scheme = str(uri).split(":", 1)[0].lower()
        if scheme in _SUSPICIOUS_SCHEMES:
            findings.append(
                LintFinding(
                    "resource-suspicious-scheme", ERROR, "resource", uri,
                    f"resource URI scheme {scheme!r} is scriptable / inline-data",
                )
            )


def lint_schema(schema):
    """Lint a normalized schema / snapshot dict. Returns [LintFinding]."""
    findings = []
    tools = (schema or {}).get("tools", []) or []
    seen_names = {}
    for tool in tools:
        key = str(tool.get("name", "")).lower()
        if key in seen_names:
            findings.append(
                LintFinding(
                    "tool-name-collision", ERROR, "tool", tool.get("name", ""),
                    f"tool name collides with {seen_names[key]!r} (case-insensitive)",
                )
            )
        seen_names[key] = tool.get("name", "")
    for tool in tools:
        _lint_tool(findings, tool)
    for prompt in (schema or {}).get("prompts", []) or []:
        _lint_prompt(findings, prompt)
    for resource in (schema or {}).get("resources", []) or []:
        _lint_resource(findings, resource)
    return findings


def has_lint_errors(findings):
    return any(f.severity == ERROR for f in findings)
