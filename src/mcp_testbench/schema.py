"""Schema capture: from a live server, or from an offline JSON definition."""

from __future__ import annotations

import json

SNAPSHOT_FORMAT = 1


def normalize_schema(raw):
    """Canonical snapshot dict: sorted tools/prompts/resources, stable keys."""
    tools = sorted(raw.get("tools", []) or [], key=lambda t: t.get("name", ""))
    prompts = sorted(raw.get("prompts", []) or [], key=lambda p: p.get("name", ""))
    resources = sorted(
        raw.get("resources", []) or [], key=lambda r: r.get("uri", r.get("name", ""))
    )
    snap = {
        "format": SNAPSHOT_FORMAT,
        "tools": tools,
        "prompts": prompts,
        "resources": resources,
    }
    if raw.get("serverInfo"):
        snap["serverInfo"] = raw["serverInfo"]
    if raw.get("protocolVersion"):
        snap["protocolVersion"] = raw["protocolVersion"]
    return snap


def fetch_schema(client):
    raw = {
        "tools": client.list_tools(),
        "prompts": client.list_prompts(),
        "resources": client.list_resources(),
        "serverInfo": getattr(client, "server_info", {}) or {},
        "protocolVersion": getattr(client, "protocol_version", None),
    }
    return normalize_schema(raw)


def load_definition(path):
    """Load an offline server definition / snapshot from a JSON file.

    Accepts either a mcp-testbench snapshot, or a plain object with any of
    ``tools`` / ``prompts`` / ``resources`` lists (e.g. a saved tools/list
    payload wrapped as ``{"tools": [...]}``).
    """
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"definition file {path} must contain a JSON object")
    return normalize_schema(data)


def save_snapshot(snapshot, path):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(snapshot, fh, indent=2, sort_keys=True)
        fh.write("\n")


def load_snapshot(path):
    with open(path, encoding="utf-8") as fh:
        return normalize_schema(json.load(fh))
