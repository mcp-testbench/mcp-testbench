#!/usr/bin/env python3
"""A tiny MCP echo server, stdlib only, JSON-RPC over stdio.

Tools: ``echo`` (returns its ``text`` argument), ``add`` (adds ``a`` + ``b``).
Prompts: ``greet``. Resources: ``echo://hello``.
Run:  python3 echo_server.py     (then speak MCP on stdin/stdout)
"""

import json
import sys

TOOLS = [
    {
        "name": "echo",
        "description": "Echo back the given text exactly as it was provided.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": "Text to echo.",
                    "maxLength": 10000,
                }
            },
            "required": ["text"],
        },
        "outputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "add",
        "description": "Add two numbers together and return the total sum.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "a": {"type": "number"},
                "b": {"type": "number"},
            },
            "required": ["a", "b"],
        },
        "outputSchema": {
            "type": "object",
            "properties": {"result": {"type": "number"}},
            "required": ["result"],
        },
    },
]
PROMPTS = [
    {
        "name": "greet",
        "description": "A greeting prompt that says hello to someone by name.",
        "arguments": [{"name": "name", "description": "Who to greet.", "required": True}],
    }
]
RESOURCES = [
    {
        "uri": "echo://hello",
        "name": "hello",
        "description": "A hello resource containing a friendly greeting.",
        "mimeType": "text/plain",
    }
]


def handle(msg):
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        return {
            "protocolVersion": (params.get("protocolVersion") or "2025-03-26"),
            "capabilities": {"tools": {}, "prompts": {}, "resources": {}},
            "serverInfo": {"name": "mcp-testbench-echo", "version": "0.1.0"},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "prompts/list":
        return {"prompts": PROMPTS}
    if method == "resources/list":
        return {"resources": RESOURCES}
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if name == "echo":
            text = str(args.get("text", ""))
            return {
                "content": [{"type": "text", "text": text}],
                "structuredContent": {"text": text},
                "isError": False,
            }
        if name == "add":
            total = args.get("a", 0) + args.get("b", 0)
            text = str(int(total)) if float(total).is_integer() else str(total)
            return {
                "content": [{"type": "text", "text": text}],
                "structuredContent": {"result": total},
                "isError": False,
            }
        return {
            "content": [{"type": "text", "text": f"unknown tool {name}"}],
            "isError": True,
        }
    if method == "prompts/get":
        who = (params.get("arguments") or {}).get("name", "world")
        return {
            "description": "A greeting prompt.",
            "messages": [
                {"role": "user", "content": {"type": "text", "text": f"Say hello to {who}."}}
            ],
        }
    if method == "resources/read":
        return {"contents": [{"uri": params.get("uri", ""), "mimeType": "text/plain", "text": "hello"}]}
    return None  # unknown method: error only if it was a request


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if "id" not in msg:
            continue  # notification
        result = handle(msg)
        if result is None:
            reply = {
                "jsonrpc": "2.0",
                "id": msg["id"],
                "error": {"code": -32601, "message": f"method not found: {msg.get('method')}"},
            }
        else:
            reply = {"jsonrpc": "2.0", "id": msg["id"], "result": result}
        sys.stdout.write(json.dumps(reply) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
