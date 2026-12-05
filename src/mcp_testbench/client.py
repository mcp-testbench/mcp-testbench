"""Stdlib-only MCP clients: stdio, Streamable HTTP, and legacy SSE.

All three clients expose the same surface -- ``start`` / ``close`` (or use
as a context manager), ``request``, ``notify``, ``list_tools``,
``list_prompts``, ``list_resources``, ``call_tool`` -- and carry
``server_info`` / ``protocol_version`` after ``start()``. No dependency on
the official ``mcp`` package, so an SDK upgrade on the server side can
never break the tests.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request

PROTOCOL_VERSION = "2025-03-26"
CLIENT_VERSION = "0.3.0"


class MCPError(RuntimeError):
    pass


def parse_headers(header_list):
    """Turn ``["Authorization: Bearer x", ...]`` (or pairs) into a dict."""
    headers = {}
    for item in header_list or []:
        if isinstance(item, (tuple, list)) and len(item) == 2:
            key, value = item
        else:
            if ":" not in str(item):
                raise MCPError(f"header must be 'Name: value', got {item!r}")
            key, value = str(item).split(":", 1)
        headers[str(key).strip()] = str(value).strip()
    return headers


class _BaseClient:
    """JSON-RPC plumbing shared by every transport."""

    def __init__(self, timeout=30):
        self.timeout = timeout
        self._next_id = 0
        self.server_info = {}
        self.protocol_version = None

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    # transport hooks ------------------------------------------------------
    def _roundtrip(self, payload):  # pragma: no cover - overridden
        raise NotImplementedError

    def _send_notification(self, payload):  # pragma: no cover - overridden
        raise NotImplementedError

    # wire -----------------------------------------------------------------
    def notify(self, method, params=None):
        self._send_notification(
            {"jsonrpc": "2.0", "method": method, "params": params or {}}
        )

    def request(self, method, params=None):
        self._next_id += 1
        req_id = self._next_id
        msg = self._roundtrip(
            {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}}
        )
        if msg is None:
            raise MCPError(f"{method}: empty response")
        if msg.get("error"):
            err = msg["error"] or {}
            raise MCPError(f"{method}: {err.get('code')} {err.get('message')}")
        return msg.get("result") or {}

    def _initialize(self):
        result = self.request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "mcp-testbench", "version": CLIENT_VERSION},
            },
        )
        self.server_info = result.get("serverInfo", {}) if isinstance(result, dict) else {}
        self.protocol_version = (
            result.get("protocolVersion") if isinstance(result, dict) else None
        )
        try:
            self.notify("notifications/initialized", {})
        except Exception:
            pass
        return self

    # protocol -------------------------------------------------------------
    def _list(self, method, key):
        items, cursor = [], None
        while True:
            params = {"cursor": cursor} if cursor else {}
            result = self.request(method, params)
            items.extend(result.get(key, []) or [])
            cursor = result.get("nextCursor")
            if not cursor:
                return items

    def list_tools(self):
        return self._list("tools/list", "tools")

    def list_prompts(self):
        try:
            return self._list("prompts/list", "prompts")
        except MCPError:
            return []

    def list_resources(self):
        try:
            return self._list("resources/list", "resources")
        except MCPError:
            return []

    def call_tool(self, name, arguments=None):
        return self.request("tools/call", {"name": name, "arguments": arguments or {}})


class MCPClient(_BaseClient):
    """MCP over stdio: the server is a subprocess speaking JSON-RPC lines."""

    def __init__(self, command, env=None, cwd=None, timeout=30):
        super().__init__(timeout=timeout)
        if isinstance(command, str):
            import shlex

            command = shlex.split(command)
        self.command = list(command)
        self._env = env
        self._cwd = cwd
        self._proc = None

    def start(self):
        env = None
        if self._env is not None:
            env = dict(os.environ)
            env.update(self._env)
        self._proc = subprocess.Popen(
            self.command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=env,
            cwd=self._cwd,
        )
        return self._initialize()

    def close(self):
        if self._proc is not None:
            try:
                if self._proc.stdin:
                    self._proc.stdin.close()
            except Exception:
                pass
            try:
                self._proc.wait(timeout=5)
            except Exception:
                self._proc.kill()
            self._proc = None

    def _send(self, payload):
        if self._proc is None or self._proc.stdin is None:
            raise MCPError("client is not started")
        self._proc.stdin.write(json.dumps(payload) + "\n")
        self._proc.stdin.flush()

    def _send_notification(self, payload):
        self._send(payload)

    def _roundtrip(self, payload):
        self._send(payload)
        req_id = payload.get("id")
        while True:
            line = self._proc.stdout.readline() if self._proc.stdout else ""
            if not line:
                stderr = ""
                try:
                    stderr = self._proc.stderr.read() if self._proc.stderr else ""
                except Exception:
                    pass
                raise MCPError(
                    f"server closed stdout during request id={req_id} "
                    f"(exit={self._proc.poll()}) stderr: {stderr[-500:]}"
                )
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                raise MCPError(
                    f"server wrote non-JSON to stdout (breaks stdio transport): {line[:200]}"
                )
            if msg.get("id") != req_id:
                continue  # notification or unrelated message
            return msg


def _parse_http_body(body, content_type, req_id):
    """Extract the JSON-RPC message for ``req_id`` from an HTTP body.

    Handles a plain JSON body and an SSE-framed (``text/event-stream``)
    body of ``data:`` events, as Streamable HTTP servers may return
    either.
    """
    text = body.decode("utf-8", "replace") if isinstance(body, bytes) else body
    if "text/event-stream" in (content_type or ""):
        fallback = None
        data_lines = []
        messages = []
        for raw_line in text.splitlines() + [""]:
            line = raw_line.strip()
            if line.startswith("data:"):
                data_lines.append(line[5:].strip())
            elif line == "" and data_lines:
                messages.append("\n".join(data_lines))
                data_lines = []
        for data in messages:
            if not data:
                continue
            try:
                msg = json.loads(data)
            except json.JSONDecodeError:
                continue
            if isinstance(msg, dict):
                if msg.get("id") == req_id:
                    return msg
                fallback = fallback or msg
        if fallback is not None:
            return fallback
        raise MCPError("SSE response contained no JSON-RPC message")
    text = text.strip()
    if not text:
        return None
    return json.loads(text)


class HTTPClient(_BaseClient):
    """MCP over Streamable HTTP: one POST per JSON-RPC message.

    - Sends ``Accept: application/json, text/event-stream`` and parses
      either a plain JSON response or an SSE-framed one.
    - Captures the ``Mcp-Session-Id`` response header on initialize and
      sends it back on every later request.
    - ``headers`` (dict, or list of ``"Name: value"`` strings) are sent on
      every request -- e.g. ``{"Authorization": "Bearer ..."}``.
    """

    def __init__(self, url, headers=None, timeout=30):
        super().__init__(timeout=timeout)
        self.url = url
        if headers and not isinstance(headers, dict):
            headers = parse_headers(headers)
        self.headers = dict(headers or {})
        self.session_id = None
        self._started = False

    def start(self):
        self._started = True
        return self._initialize()

    def close(self):
        self._started = False

    def _post(self, payload, expect_response=True):
        body = json.dumps(payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        headers.update(self.headers)
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        req = urllib.request.Request(self.url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                session = resp.headers.get("Mcp-Session-Id")
                if session:
                    self.session_id = session
                raw = resp.read()
                if not expect_response or resp.status in (202, 204) or not raw:
                    return None
                return _parse_http_body(raw, resp.headers.get("Content-Type"), payload.get("id"))
        except urllib.error.HTTPError as exc:
            try:
                raw = exc.read()
            except Exception:
                raw = b""
            if not expect_response:
                return None  # notifications may legitimately fail on strict servers
            detail = raw.decode("utf-8", "replace")[:300] if raw else ""
            raise MCPError(f"HTTP {exc.code} from {self.url}: {detail}") from exc
        except urllib.error.URLError as exc:
            if not expect_response:
                return None
            raise MCPError(f"cannot reach {self.url}: {exc.reason}") from exc

    def _roundtrip(self, payload):
        if not self._started:
            raise MCPError("client is not started")
        return self._post(payload, expect_response=True)

    def _send_notification(self, payload):
        if self._started:
            self._post(payload, expect_response=False)


class SSEClient(_BaseClient):
    """Legacy (2024-11-05) SSE transport: GET stream + POST endpoint.

    Opens the GET stream, waits for the server's ``endpoint`` event, POSTs
    JSON-RPC messages to that endpoint, and matches responses arriving as
    ``message`` events on the GET stream by id.
    """

    def __init__(self, url, headers=None, timeout=30):
        super().__init__(timeout=timeout)
        self.url = url
        if headers and not isinstance(headers, dict):
            headers = parse_headers(headers)
        self.headers = dict(headers or {})
        self._resp = None
        self._thread = None
        self._closed = False
        self._endpoint = None
        self._endpoint_ready = threading.Event()
        self._pending = {}
        self._cond = threading.Condition()

    def start(self):
        headers = {"Accept": "text/event-stream"}
        headers.update(self.headers)
        req = urllib.request.Request(self.url, headers=headers, method="GET")
        try:
            self._resp = urllib.request.urlopen(req)  # long-lived stream
        except (urllib.error.HTTPError, urllib.error.URLError) as exc:
            raise MCPError(f"cannot open SSE stream {self.url}: {exc}") from exc
        # Keep the raw socket: shutdown() is the only reliable way to wake
        # the reader thread out of readline() from another thread --
        # HTTPResponse.close() blocks on the buffered reader's lock.
        try:
            self._socket = self._resp.fp.raw._sock
        except Exception:
            self._socket = None
        self._thread = threading.Thread(target=self._reader, daemon=True)
        self._thread.start()
        if not self._endpoint_ready.wait(timeout=self.timeout):
            self.close()
            raise MCPError(f"SSE server at {self.url} sent no endpoint event")
        return self._initialize()

    def _reader(self):
        event, data_lines = None, []
        try:
            while not self._closed:
                raw = self._resp.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if line == "":
                    if data_lines:
                        self._dispatch(event, "\n".join(data_lines))
                    event, data_lines = None, []
                elif line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].strip())
        except Exception:
            pass

    def _dispatch(self, event, data):
        if event == "endpoint":
            self._endpoint = urllib.parse.urljoin(self.url, data.strip())
            self._endpoint_ready.set()
            return
        try:
            msg = json.loads(data)
        except (json.JSONDecodeError, TypeError):
            return
        if isinstance(msg, dict) and msg.get("id") is not None:
            with self._cond:
                self._pending[msg["id"]] = msg
                self._cond.notify_all()

    def _post(self, payload):
        headers = {"Content-Type": "application/json"}
        headers.update(self.headers)
        req = urllib.request.Request(
            self._endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                resp.read()
        except urllib.error.HTTPError as exc:
            raise MCPError(f"HTTP {exc.code} posting to SSE endpoint") from exc
        except urllib.error.URLError as exc:
            raise MCPError(f"cannot reach SSE endpoint: {exc.reason}") from exc

    def _roundtrip(self, payload):
        req_id = payload.get("id")
        self._post(payload)
        with self._cond:
            found = self._cond.wait_for(
                lambda: req_id in self._pending or self._closed, timeout=self.timeout
            )
            if not found or req_id not in self._pending:
                raise MCPError(f"timed out waiting for SSE response id={req_id}")
            return self._pending.pop(req_id)

    def _send_notification(self, payload):
        try:
            self._post(payload)
        except MCPError:
            pass

    def close(self):
        self._closed = True
        with self._cond:
            self._cond.notify_all()
        if getattr(self, "_socket", None) is not None:
            try:
                import socket as _socket_module

                self._socket.shutdown(_socket_module.SHUT_RDWR)
            except Exception:
                pass
            self._socket = None
        if self._resp is not None:
            try:
                self._resp.close()
            except Exception:
                pass
            self._resp = None


def result_text(result):
    """Join the text content blocks of a tools/call result."""
    parts = []
    for block in (result or {}).get("content", []) or []:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(str(block.get("text", "")))
    return "\n".join(parts)


def main_server_command(argv):
    return [sys.executable] + list(argv)
