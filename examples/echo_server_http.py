#!/usr/bin/env python3
"""A tiny MCP echo server over Streamable HTTP, stdlib only.

Same tools/prompts/resources as ``echo_server.py`` (the stdio sample),
served with ``http.server``:

- ``POST /mcp``     -- plain JSON responses
- ``POST /mcp-sse`` -- SSE-framed (``text/event-stream``) responses

``initialize`` responses carry a fresh ``Mcp-Session-Id`` header, which
the server echoes back on later requests (it does not validate it).

Run:  python3 echo_server_http.py [port]        (default port 8765)
Then: mcp-testbench inspect --url http://127.0.0.1:8765/mcp
"""

import json
import sys
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from echo_server import handle  # noqa: E402  (same tools/prompts/resources)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # keep stdout clean
        pass

    def do_GET(self):
        self._send_json(405, {"error": "POST only"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            msg = json.loads(raw.decode("utf-8")) if raw else {}
        except json.JSONDecodeError:
            self._send_json(400, {"error": "invalid JSON"})
            return
        if "id" not in msg:
            # Notification: 202, no body (per Streamable HTTP spec).
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        result = handle(msg)
        if result is None:
            payload = {
                "jsonrpc": "2.0",
                "id": msg["id"],
                "error": {"code": -32601, "message": f"method not found: {msg.get('method')}"},
            }
        else:
            payload = {"jsonrpc": "2.0", "id": msg["id"], "result": result}
        headers = {}
        if msg.get("method") == "initialize":
            headers["Mcp-Session-Id"] = uuid.uuid4().hex
        if self.path.rstrip("/").endswith("mcp-sse"):
            body = f"event: message\ndata: {json.dumps(payload)}\n\n".encode("utf-8")
            self._send(200, body, "text/event-stream", headers)
        else:
            self._send_json(200, payload, headers)

    def _send_json(self, status, obj, headers=None):
        self._send(status, (json.dumps(obj) + "\n").encode("utf-8"),
                   "application/json", headers or {})

    def _send(self, status, body, content_type, headers):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"listening on http://127.0.0.1:{port}/mcp", file=sys.stderr)
    server.serve_forever()


if __name__ == "__main__":
    main()
