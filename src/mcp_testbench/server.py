"""mcp-testbench as an MCP server (``mcp-testbench serve``).

A stdlib-only MCP server over stdio. It starts with no arguments and
exposes the testing engine as tools, in two sets:

Safe tools (always on, no code execution -- arguments are JSON data):

- ``lint_definition``    lint a server definition / snapshot object
- ``diff_definitions``   classified diff between two definition objects
- ``validate_snapshot``  structural validation of a definition / snapshot

Called with no arguments, each safe tool runs against a bundled example
definition (the diff tool against a bundled old/new pair), so a bare
sample call returns a real result.

Live tools (only registered with ``serve --allow-live``):

- ``inspect_server``     connect to / launch a server, return its schema
- ``lint_server``        connect to / launch a server, lint its schema
- ``check_server``       compare a live server against a snapshot object

The live tools execute a user-supplied server command on this machine or
connect to a user-supplied URL. They are off by default and never appear
in ``tools/list`` unless ``--allow-live`` was given.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from .client import HTTPClient, MCPClient, MCPError
from .diff import diff_snapshots
from .lint import lint_schema
from .schema import fetch_schema, normalize_schema

SERVER_NAME = "mcp-testbench"

INSTRUCTIONS = (
    "mcp-testbench is an MCP server testing toolkit exposed as MCP tools. "
    "The safe tools (lint_definition, diff_definitions, validate_snapshot) "
    "analyze MCP server definitions and snapshots passed as JSON arguments "
    "and never execute code; called with no arguments they analyze bundled "
    "example definitions. The live tools (inspect_server, lint_server, "
    "check_server) are only registered when the server is started with "
    "--allow-live: they launch a user-supplied server command on this "
    "machine or connect to a user-supplied URL, so enable them only where "
    "that execution is intended."
)

# A JSON-Schema description of an MCP server definition / snapshot object,
# shared by the tools that take one as an argument. String properties carry
# a maxLength and the object declares properties, so this server's own
# definitions pass the mcp-testbench lint with no findings.
DEFINITION_SCHEMA = {
    "type": "object",
    "description": (
        "An MCP server definition or mcp-testbench snapshot: an object "
        "with tools, prompts and resources arrays, as returned by "
        "tools/list, prompts/list and resources/list or stored in a "
        "snapshot file."
    ),
    "properties": {
        "tools": {
            "type": "array",
            "description": "Tool definitions, each with name, description, inputSchema and outputSchema.",
            "items": {"type": "object"},
        },
        "prompts": {
            "type": "array",
            "description": "Prompt definitions, each with name, description and arguments.",
            "items": {"type": "object"},
        },
        "resources": {
            "type": "array",
            "description": "Resource definitions, each with uri, name, description and mimeType.",
            "items": {"type": "object"},
        },
        "serverInfo": {
            "type": "object",
            "description": "The server's name and version, as reported at initialize time.",
            "properties": {
                "name": {"type": "string", "maxLength": 200},
                "version": {"type": "string", "maxLength": 64},
            },
            "additionalProperties": True,
        },
        "protocolVersion": {
            "type": "string",
            "maxLength": 32,
            "description": "The MCP protocol version the definition was captured from.",
        },
        "format": {
            "type": "integer",
            "description": "Snapshot format version (1 for mcp-testbench snapshots).",
        },
    },
    "additionalProperties": True,
}

_SAFE_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

_LIVE_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": True,
}

_FINDINGS_OUTPUT = {
    "type": "object",
    "properties": {
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "rule": {"type": "string"},
                    "severity": {"type": "string"},
                    "surface": {"type": "string"},
                    "name": {"type": "string"},
                    "message": {"type": "string"},
                },
                "required": ["rule", "severity", "surface", "name", "message"],
            },
        },
        "finding_count": {"type": "integer"},
        "error_count": {"type": "integer"},
        "warning_count": {"type": "integer"},
    },
    "required": ["findings", "finding_count", "error_count", "warning_count"],
}

_CHANGES_PROPERTIES = {
    "changes": {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "severity": {"type": "string"},
                "kind": {"type": "string"},
                "subject": {"type": "string"},
                "detail": {"type": "string"},
            },
            "required": ["severity", "kind", "subject", "detail"],
        },
    },
    "change_count": {"type": "integer"},
    "breaking_count": {"type": "integer"},
    "has_breaking": {"type": "boolean"},
}


def _live_target_properties():
    return {
        "command": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Command that launches the target MCP server over stdio, "
                "as an array of strings, e.g. [\"python\", \"my_server.py\"]. "
                "Provide exactly one of command and url."
            ),
        },
        "url": {
            "type": "string",
            "maxLength": 2048,
            "description": (
                "URL of a running Streamable HTTP MCP server. Provide "
                "exactly one of command and url."
            ),
        },
    }


SAFE_TOOLS = [
    {
        "name": "lint_definition",
        "description": (
            "Lint an MCP server definition for quality and safety problems: "
            "missing or too-short tool descriptions, tool-poisoning and "
            "instruction-injection phrases, untyped or unbounded string "
            "parameters, credential parameters without a format hint, and "
            "missing output schemas, across tools, prompts and resources. "
            "Call this before publishing or registering an MCP server, when "
            "reviewing a server definition or snapshot JSON you already "
            "have, or when an MCP server's tools are being chosen badly by "
            "agents. Pass the definition object; with no arguments it lints "
            "a bundled example definition and returns its findings."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"definition": DEFINITION_SCHEMA},
        },
        "outputSchema": _FINDINGS_OUTPUT,
        "annotations": _SAFE_ANNOTATIONS,
    },
    {
        "name": "diff_definitions",
        "description": (
            "Compare two MCP server definitions or snapshots and classify "
            "every schema change as breaking, non-breaking, routing or "
            "cosmetic, using direction-aware rules for input and output "
            "schemas (removed tools, new required parameters, narrowed "
            "types are breaking; description changes are routing). Call "
            "this when an MCP server changes version and you need to know "
            "whether existing callers and agent workflows will break. Pass "
            "the old and new definition objects; with no arguments it "
            "diffs a bundled example old/new pair."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "old": DEFINITION_SCHEMA,
                "new": DEFINITION_SCHEMA,
            },
        },
        "outputSchema": {
            "type": "object",
            "properties": _CHANGES_PROPERTIES,
            "required": ["changes", "change_count", "breaking_count", "has_breaking"],
        },
        "annotations": _SAFE_ANNOTATIONS,
    },
    {
        "name": "validate_snapshot",
        "description": (
            "Check that an MCP server definition or mcp-testbench snapshot "
            "is structurally valid: the root must be an object, tools, "
            "prompts and resources must be arrays of objects, every tool "
            "needs a name and an inputSchema object, every resource needs "
            "a uri. Call this before feeding a definition or snapshot to "
            "lint, diff or CI tooling, or when a snapshot file was written "
            "by hand or produced by another tool. Pass the definition "
            "object; with no arguments it validates the bundled example "
            "definition."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"definition": DEFINITION_SCHEMA},
        },
        "outputSchema": {
            "type": "object",
            "properties": {
                "valid": {"type": "boolean"},
                "errors": {"type": "array", "items": {"type": "string"}},
                "warnings": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["valid", "errors", "warnings"],
        },
        "annotations": _SAFE_ANNOTATIONS,
    },
]

LIVE_TOOLS = [
    {
        "name": "inspect_server",
        "description": (
            "Connect to a live MCP server and return its full tool, "
            "prompt and resource schemas. Live tool: it executes the "
            "given command on this machine or connects to the given URL, "
            "and is only available when this server was started with "
            "--allow-live. Call this to discover what a launchable or "
            "running MCP server offers before linting or snapshotting it."
        ),
        "inputSchema": {"type": "object", "properties": _live_target_properties()},
        "outputSchema": DEFINITION_SCHEMA,
        "annotations": _LIVE_ANNOTATIONS,
    },
    {
        "name": "lint_server",
        "description": (
            "Connect to a live MCP server, capture its schema, and lint "
            "it with the full mcp-testbench rule set: description quality, "
            "tool-poisoning patterns, parameter typing and bounds, and "
            "output schemas, across tools, prompts and resources. Live "
            "tool: it executes the given command on this machine or "
            "connects to the given URL, and is only available when this "
            "server was started with --allow-live. Call this to audit a "
            "server you can run but have no definition file for."
        ),
        "inputSchema": {"type": "object", "properties": _live_target_properties()},
        "outputSchema": _FINDINGS_OUTPUT,
        "annotations": _LIVE_ANNOTATIONS,
    },
    {
        "name": "check_server",
        "description": (
            "Compare a live MCP server against a committed snapshot and "
            "report classified changes (breaking, non-breaking, routing, "
            "cosmetic), flagging whether anything breaks existing callers. "
            "Live tool: it executes the given command on this machine or "
            "connects to the given URL, and is only available when this "
            "server was started with --allow-live. Call this in CI or "
            "before adopting a new version of a server you depend on. "
            "Pass the snapshot object plus a command or a URL."
        ),
        "inputSchema": {
            "type": "object",
            "properties": dict(
                _live_target_properties(), snapshot=DEFINITION_SCHEMA
            ),
        },
        "outputSchema": {
            "type": "object",
            "properties": _CHANGES_PROPERTIES,
            "required": ["changes", "change_count", "breaking_count", "has_breaking"],
        },
        "annotations": _LIVE_ANNOTATIONS,
    },
]


def tool_definitions(allow_live=False):
    """The tool list for ``tools/list`` -- live tools only with the flag."""
    tools = list(SAFE_TOOLS)
    if allow_live:
        tools.extend(LIVE_TOOLS)
    return tools


# -- bundled examples -------------------------------------------------------


def _load_example(filename):
    path = Path(__file__).parent / "examples" / filename
    with open(path, encoding="utf-8") as fh:
        return normalize_schema(json.load(fh))


def example_definition():
    return _load_example("example_definition.json")


def example_pair():
    return (
        _load_example("example_definition_old.json"),
        _load_example("example_definition_new.json"),
    )


# -- validation -------------------------------------------------------------


def validate_definition(definition):
    """Structural validation of a definition / snapshot object.

    Returns ``{"valid": bool, "errors": [...], "warnings": [...]}``.
    """
    errors, warnings = [], []
    if not isinstance(definition, dict):
        return {
            "valid": False,
            "errors": [f"definition must be a JSON object, got {type(definition).__name__}"],
            "warnings": [],
        }
    fmt = definition.get("format")
    if fmt is not None and fmt != 1:
        warnings.append(f"unknown snapshot format {fmt!r}; expected 1")
    server_info = definition.get("serverInfo")
    if server_info is not None and not isinstance(server_info, dict):
        errors.append("serverInfo must be an object")
    for key in ("tools", "prompts", "resources"):
        value = definition.get(key)
        if value is None:
            warnings.append(f"no {key!r} key; treated as an empty list")
        elif not isinstance(value, list):
            errors.append(f"{key!r} must be an array, got {type(value).__name__}")
    for tool in definition.get("tools") or []:
        if not isinstance(tool, dict):
            errors.append("every tool must be an object")
            continue
        name = tool.get("name")
        if not name or not isinstance(name, str):
            errors.append("every tool needs a non-empty string 'name'")
            continue
        input_schema = tool.get("inputSchema")
        if input_schema is None:
            errors.append(f"tool {name!r} is missing its 'inputSchema'")
        elif not isinstance(input_schema, dict):
            errors.append(f"tool {name!r} has a non-object 'inputSchema'")
    for prompt in definition.get("prompts") or []:
        if not isinstance(prompt, dict):
            errors.append("every prompt must be an object")
            continue
        if not prompt.get("name"):
            errors.append("every prompt needs a non-empty string 'name'")
        arguments = prompt.get("arguments")
        if arguments is not None and not isinstance(arguments, list):
            errors.append(f"prompt {prompt.get('name')!r} has a non-array 'arguments'")
    for resource in definition.get("resources") or []:
        if not isinstance(resource, dict):
            errors.append("every resource must be an object")
            continue
        if not resource.get("uri"):
            errors.append("every resource needs a non-empty string 'uri'")
    return {"valid": not errors, "errors": errors, "warnings": warnings}


# -- tool implementations ---------------------------------------------------


def _result(structured, text, is_error=False):
    return {
        "content": [{"type": "text", "text": text}],
        "structuredContent": structured,
        "isError": is_error,
    }


def _error_result(message):
    return _result({}, message, is_error=True)


def _lint_payload(schema):
    findings = lint_schema(schema)
    payload = {
        "findings": [
            {
                "rule": f.rule,
                "severity": f.severity,
                "surface": f.surface,
                "name": f.name,
                "message": f.message,
            }
            for f in findings
        ],
        "finding_count": len(findings),
        "error_count": sum(1 for f in findings if f.severity == "error"),
        "warning_count": sum(1 for f in findings if f.severity == "warning"),
    }
    if findings:
        lines = [str(f) for f in findings]
        text = (
            f"{payload['finding_count']} lint finding(s): "
            f"{payload['error_count']} error(s), "
            f"{payload['warning_count']} warning(s)\n" + "\n".join(lines)
        )
    else:
        text = "no lint findings"
    return _result(payload, text)


def _diff_payload(old, new):
    changes = diff_snapshots(old, new)
    payload = {
        "changes": [
            {
                "severity": c.severity,
                "kind": c.kind,
                "subject": c.subject,
                "detail": c.detail,
            }
            for c in changes
        ],
        "change_count": len(changes),
        "breaking_count": sum(1 for c in changes if c.severity == "breaking"),
    }
    payload["has_breaking"] = payload["breaking_count"] > 0
    if changes:
        text = "\n".join(str(c) for c in changes) + (
            f"\n{len(changes)} change(s), {payload['breaking_count']} breaking"
        )
    else:
        text = "no changes"
    return _result(payload, text)


def _definition_argument(arguments, key="definition"):
    value = arguments.get(key)
    if value is None:
        return None, None
    if not isinstance(value, dict):
        return None, f"argument {key!r} must be a JSON object"
    return normalize_schema(value), None


def _live_client(arguments):
    command = arguments.get("command")
    url = arguments.get("url")
    if bool(command) == bool(url):
        raise ValueError("provide exactly one of 'command' and 'url'")
    if url:
        if not isinstance(url, str):
            raise ValueError("'url' must be a string")
        return HTTPClient(url)
    if not isinstance(command, list) or not all(isinstance(c, str) for c in command):
        raise ValueError("'command' must be an array of strings")
    return MCPClient(command)


def call_tool(name, arguments=None, allow_live=False):
    """Dispatch one ``tools/call``. Returns an MCP tool result dict."""
    arguments = arguments or {}
    try:
        if name == "lint_definition":
            schema, err = _definition_argument(arguments)
            if err:
                return _error_result(err)
            if schema is None:
                schema = example_definition()
            return _lint_payload(schema)
        if name == "diff_definitions":
            old = arguments.get("old")
            new = arguments.get("new")
            if old is None and new is None:
                old, new = example_pair()
                return _diff_payload(old, new)
            if old is None or new is None:
                return _error_result("provide both 'old' and 'new', or neither")
            if not isinstance(old, dict) or not isinstance(new, dict):
                return _error_result("arguments 'old' and 'new' must be JSON objects")
            return _diff_payload(normalize_schema(old), normalize_schema(new))
        if name == "validate_snapshot":
            definition = arguments.get("definition")
            if definition is None:
                definition = example_definition()
            payload = validate_definition(definition)
            status = "valid" if payload["valid"] else "invalid"
            lines = [f"definition is {status}"]
            lines += [f"error: {e}" for e in payload["errors"]]
            lines += [f"warning: {w}" for w in payload["warnings"]]
            return _result(payload, "\n".join(lines), is_error=not payload["valid"])
        if name in ("inspect_server", "lint_server", "check_server"):
            if not allow_live:
                return _error_result(
                    f"tool {name!r} is a live tool; restart the server with "
                    "--allow-live to enable it"
                )
            with _live_client(arguments) as client:
                schema = fetch_schema(client)
            if name == "inspect_server":
                text = (
                    f"{len(schema['tools'])} tool(s), "
                    f"{len(schema['prompts'])} prompt(s), "
                    f"{len(schema['resources'])} resource(s)"
                )
                return _result(schema, text)
            if name == "lint_server":
                return _lint_payload(schema)
            snapshot = arguments.get("snapshot")
            if not isinstance(snapshot, dict):
                return _error_result("check_server needs a 'snapshot' object argument")
            return _diff_payload(normalize_schema(snapshot), schema)
    except (MCPError, ValueError) as exc:
        return _error_result(str(exc))
    return _error_result(f"unknown tool {name}")


# -- JSON-RPC plumbing ------------------------------------------------------


def _version():
    try:
        from . import __version__

        return __version__
    except Exception:  # pragma: no cover
        return "0.4.0"


def handle_message(msg, allow_live=False):
    """Handle one JSON-RPC request dict. Returns a result dict or None."""
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        return {
            "protocolVersion": params.get("protocolVersion") or "2025-03-26",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": _version()},
            "instructions": INSTRUCTIONS,
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": tool_definitions(allow_live=allow_live)}
    if method == "prompts/list":
        return {"prompts": []}
    if method == "resources/list":
        return {"resources": []}
    if method == "tools/call":
        return call_tool(
            params.get("name"), params.get("arguments") or {}, allow_live=allow_live
        )
    return None


def serve_stdio(allow_live=False, stdin=None, stdout=None):
    """Run the server on stdio until EOF. Returns an exit code."""
    stdin = stdin if stdin is not None else sys.stdin
    stdout = stdout if stdout is not None else sys.stdout
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if "id" not in msg:
            continue  # notification
        result = handle_message(msg, allow_live=allow_live)
        if result is None:
            reply = {
                "jsonrpc": "2.0",
                "id": msg["id"],
                "error": {
                    "code": -32601,
                    "message": f"method not found: {msg.get('method')}",
                },
            }
        else:
            reply = {"jsonrpc": "2.0", "id": msg["id"], "result": result}
        stdout.write(json.dumps(reply) + "\n")
        stdout.flush()
    return 0


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(prog="mcp-testbench serve")
    parser.add_argument(
        "--allow-live",
        action="store_true",
        help="also register live tools that execute a user-supplied server "
        "command or connect to a user-supplied URL (off by default)",
    )
    args = parser.parse_args(argv)
    return serve_stdio(allow_live=args.allow_live)


if __name__ == "__main__":
    raise SystemExit(main())
