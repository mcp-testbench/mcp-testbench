"""Replay recorded tool calls (JSONL) against a server.

Each line of a replay file is one recorded call::

    {"tool": "echo", "arguments": {"text": "hi"}, "expect": {"contains": "hi"}}
    {"tool": "add", "arguments": {"a": 2, "b": 3}, "expect": {"text": "5"}}
    {"tool": "boom", "arguments": {}, "expect": {"is_error": true}}
    {"tool": "add", "arguments": {"a": 2, "b": 3},
     "expect": {"structured": {"result": 5}}}
    {"tool": "add", "arguments": {"a": 2, "b": 3},
     "expect": {"json_path": {"result": 5}}}

``expect`` keys (all optional):

- ``contains``   -- substring of the text result
- ``text``       -- exact text result
- ``is_error``   -- whether the call should report an MCP tool error
- ``structured`` -- a dict matched as a *deep subset* against the result's
  ``structuredContent``: every key/value in the expectation must be present
  and equal (nested dicts are subset-matched recursively; lists must match
  element-for-element, each element subset-matched). Extra keys in the
  actual structured content are ignored.
- ``json_path``  -- a dict of dotted paths to expected values, resolved
  against ``structuredContent`` when present, otherwise against the whole
  result object: ``{"user.address.city": "Paris", "count": 3}``.

With no ``expect``, a call passes if it does not error.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from .client import MCPError, result_text


@dataclass
class ReplayResult:
    tool: str
    passed: bool
    detail: str = ""
    arguments: dict = field(default_factory=dict)


def _subset_match(expected, actual, path="$"):
    """Return (ok, detail). Deep-subset match of expected against actual."""
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return False, f"{path}: expected object, got {type(actual).__name__}"
        for key, value in expected.items():
            if key not in actual:
                return False, f"{path}.{key}: missing from structured content"
            ok, detail = _subset_match(value, actual[key], f"{path}.{key}")
            if not ok:
                return ok, detail
        return True, ""
    if isinstance(expected, list):
        if not isinstance(actual, list) or len(actual) != len(expected):
            return False, f"{path}: expected list of {len(expected)}, got {actual!r:.80}"
        for idx, (exp_item, act_item) in enumerate(zip(expected, actual)):
            ok, detail = _subset_match(exp_item, act_item, f"{path}[{idx}]")
            if not ok:
                return ok, detail
        return True, ""
    if expected != actual:
        return False, f"{path}: expected {expected!r}, got {actual!r}"
    return True, ""


def _lookup_path(obj, dotted):
    current = obj
    for part in dotted.split("."):
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            return False, None
    return True, current


def _check(call, result):
    expect = call.get("expect") or {}
    is_error = bool((result or {}).get("isError"))
    text = result_text(result)
    if "is_error" in expect and bool(expect["is_error"]) != is_error:
        return False, f"expected is_error={expect['is_error']}, got {is_error}: {text[:120]}"
    if "is_error" not in expect and is_error:
        return False, f"tool returned an error: {text[:200]}"
    if "contains" in expect and str(expect["contains"]) not in text:
        return False, f"expected text to contain {expect['contains']!r}, got {text[:200]!r}"
    if "text" in expect and str(expect["text"]) != text:
        return False, f"expected text {expect['text']!r}, got {text[:200]!r}"
    if "structured" in expect:
        structured = (result or {}).get("structuredContent")
        if structured is None:
            return False, "expected structuredContent, result has none"
        ok, detail = _subset_match(expect["structured"], structured)
        if not ok:
            return False, f"structured mismatch: {detail}"
    if "json_path" in expect:
        base = (result or {}).get("structuredContent")
        if base is None:
            base = result or {}
        for dotted, expected_value in (expect["json_path"] or {}).items():
            found, actual = _lookup_path(base, str(dotted))
            if not found:
                return False, f"json_path {dotted!r}: not present in result"
            if actual != expected_value:
                return False, f"json_path {dotted!r}: expected {expected_value!r}, got {actual!r}"
    return True, text[:120]


def replay_calls(client, calls):
    results = []
    for call in calls:
        name = call.get("tool") or call.get("name")
        args = call.get("arguments") or {}
        try:
            result = client.call_tool(name, args)
            passed, detail = _check(call, result)
        except MCPError as exc:
            expect = call.get("expect") or {}
            if expect.get("is_error"):
                passed, detail = True, f"protocol error as expected: {exc}"
            else:
                passed, detail = False, str(exc)
        results.append(ReplayResult(tool=name, passed=passed, detail=detail, arguments=args))
    return results


def load_replay_file(path):
    calls = []
    with open(path, encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                calls.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path}:{lineno}: invalid JSON: {exc}") from exc
    return calls


def replay_file(client, path):
    return replay_calls(client, load_replay_file(path))
